"""
core/ultron/router.py — Streaming model router reusing core/gemini.py & providers/.

Design:
  - Preserves existing Gemini Live conversation and core/gemini.py behavior.
  - Reuses the exact verified model ladders from core.gemini (_LADDERS[FAST],
    _LADDERS[SMART]), preferring streaming REST / configured provider rungs
    for low time-to-first-action while keeping LIVE as a quota-preserving tail
    fallback.
  - Supports fast control tier ("fast"), stronger reasoning escalation ("smart"),
    and cached benchmark-driven model selections via core.ultron.model_select.
  - Real streaming cancellation: cancels active asyncio.Task and closes httpx
    SSE response contexts immediately (target <200 ms), instead of only exiting
    the consumer queue loop.
  - Deduplicates concurrent requests for the same execution state_key.
  - Records optional token/usage metrics when the endpoint provides them
    (never invents token counts or costs).

Zero Qt imports. Zero AirControl imports. No new dependencies.
"""
from __future__ import annotations

import asyncio
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

from core import gemini

TIER_FAST = gemini.FAST
TIER_SMART = gemini.SMART
DEFAULT_STREAM_TIMEOUT_MS = 15_000


@dataclass
class RouteMetrics:
    tier: str = TIER_FAST
    mode: str = "ultron"
    task_id: str = ""
    provider: str = ""
    model: str = ""
    ttft_ms: float = 0.0
    first_cmd_ms: float = 0.0
    total_ms: float = 0.0
    chunks: int = 0
    chars: int = 0
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    estimated_cost_usd: Optional[float] = None
    cost_is_estimate: bool = False
    retry_count: int = 0
    fallback_count: int = 0
    routing_reason: str = ""
    cancelled: bool = False
    timed_out: bool = False
    dedup_skipped: bool = False
    budget_blocked: bool = False
    fallback_used: bool = False
    cancel_cleanup_ms: float = 0.0
    error: str = ""


@dataclass
class _Generation:
    gen_id: int
    state_key: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    abort_cbs: list[Callable[[], None]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    cancelled_at: float = 0.0

    def add_abort(self, fn: Callable[[], None]) -> None:
        fire = False
        with self.lock:
            if self.cancel_event.is_set():
                fire = True
            else:
                self.abort_cbs.append(fn)
        if fire:
            try:
                fn()
            except Exception:
                pass

    def cancel(self) -> bool:
        with self.lock:
            already = self.cancel_event.is_set()
            if not already:
                self.cancelled_at = time.perf_counter()
            self.cancel_event.set()
            cbs = list(self.abort_cbs)
            self.abort_cbs.clear()
        for fn in cbs:
            try:
                fn()
            except Exception:
                pass
        return not already


def _provider_label(model: str) -> str:
    if model == gemini.LIVE:
        return "gemini_live"
    if model.startswith(gemini.PROVIDER_PREFIX):
        return model[len(gemini.PROVIDER_PREFIX):]
    if model.startswith("mock:"):
        return "mock"
    return "gemini_rest"


def _apply_usage(metrics: RouteMetrics, usage: Any) -> None:
    """Populate token counts from Gemini usage_metadata or OpenAI usage dict."""
    if not usage:
        return
    if isinstance(usage, dict):
        inp = usage.get("prompt_tokens", usage.get("input_tokens"))
        out = usage.get("completion_tokens", usage.get("output_tokens"))
        tot = usage.get("total_tokens")
    else:
        inp = getattr(usage, "prompt_token_count", None)
        out = getattr(usage, "candidates_token_count", None)
        tot = getattr(usage, "total_token_count", None)
    if inp is not None:
        metrics.input_tokens = int(inp)
    if out is not None:
        metrics.output_tokens = int(out)
    if tot is not None:
        metrics.total_tokens = int(tot)
    elif metrics.input_tokens is not None and metrics.output_tokens is not None:
        metrics.total_tokens = metrics.input_tokens + metrics.output_tokens


class ModelRouter:
    """Thread-safe streaming router over Mark LVII's existing Gemini/provider ladders."""

    def __init__(
        self,
        *,
        preferred_model: str = "",
        timeout_ms: int = DEFAULT_STREAM_TIMEOUT_MS,
        stream_fn: Optional[Callable[[str, str, str, threading.Event], Iterator[str]]] = None,
        selector: Any = None,
        mode: str = "ultron",
        usage_tracker: Any = None,
        fallback_policy: Optional[dict[str, Any]] = None,
        budget_fn: Optional[Callable[[], dict[str, Any]]] = None,
        key_fn: Optional[Callable[[dict[str, Any]], str]] = None,
    ) -> None:
        self.preferred_model = str(preferred_model or "").strip()
        self.timeout_ms = max(gemini.MIN_TIMEOUT_MS, int(timeout_ms))
        self.mode = "ultron" if str(mode or "ultron").strip().lower() == "ultron" else "jarvis"
        self._stream_fn = stream_fn
        self._selector = selector
        self._usage_tracker = usage_tracker
        self._fallback_policy = fallback_policy
        self._budget_fn = budget_fn
        self._key_fn = key_fn
        self._lock = threading.Lock()
        self._gen_seq = 0
        self._active: Optional[_Generation] = None
        self._inflight_keys: set[str] = set()
        self.last_metrics: Optional[RouteMetrics] = None

    def _resolve_policy(self) -> dict[str, Any]:
        if self._fallback_policy is not None:
            pol = self._fallback_policy
        elif self.mode == "ultron":
            try:
                from memory.config_manager import get_ultron_fallback_policy
                pol = get_ultron_fallback_policy()
            except Exception:
                pol = {}
        else:
            return {"allow_jarvis_key": True, "allow_live_tail": True, "allowed_providers": None}
        provs = pol.get("allowed_providers")
        return {
            "allow_jarvis_key": bool(pol.get("allow_jarvis_key", False)),
            "allow_live_tail": bool(pol.get("allow_live_tail", False)),
            "allowed_providers": [str(p).strip() for p in provs if str(p).strip()]
            if isinstance(provs, (list, tuple, set)) else [],
        }

    def _resolve_key(self, policy: dict[str, Any]) -> str:
        if self._key_fn is not None:
            return str(self._key_fn(policy) or "")
        return gemini.resolve_key_for_mode(
            self.mode,
            allow_jarvis_fallback=bool(policy.get("allow_jarvis_key", False)),
        )

    def _resolve_budget(self) -> Optional[dict[str, Any]]:
        if self._budget_fn is not None:
            return self._budget_fn()
        try:
            from memory.config_manager import get_mode_budget
            return get_mode_budget(self.mode)
        except Exception:
            return None

    def _get_tracker(self) -> Any:
        if self._usage_tracker is not None:
            return self._usage_tracker
        # Never write mock stream_fn unit tests into the production usage DB.
        if self._stream_fn is not None:
            return None
        try:
            from core.ultron import usage as _umod
            return _umod.get_usage_tracker()
        except Exception:
            return None

    def _record_usage(self, metrics: RouteMetrics) -> None:
        tracker = self._get_tracker()
        if tracker is None:
            return
        try:
            from core.ultron import usage as _umod
            est_cost, is_est = _umod.estimate_cost_usd(
                metrics.model, metrics.input_tokens, metrics.output_tokens,
            )
            metrics.estimated_cost_usd = est_cost
            metrics.cost_is_estimate = is_est
            tracker.record(
                mode=metrics.mode,
                task_id=metrics.task_id,
                provider=metrics.provider,
                model=metrics.model,
                input_tokens=metrics.input_tokens,
                output_tokens=metrics.output_tokens,
                total_tokens=metrics.total_tokens,
                latency_ms=metrics.total_ms,
                estimated_cost_usd=est_cost,
                cost_is_estimate=is_est,
                retry_count=metrics.retry_count,
                fallback_count=metrics.fallback_count,
                routing_reason=metrics.routing_reason,
                cancelled=metrics.cancelled,
                error=metrics.error,
            )
        except Exception:
            pass

    def _build_ladder(
        self,
        tier: str,
        *,
        escalate: bool = False,
        policy: Optional[dict[str, Any]] = None,
    ) -> list[str]:
        """Return ordered verified rungs respecting mode credential/fallback isolation."""
        pol = policy if policy is not None else self._resolve_policy()
        use_tier = TIER_SMART if (escalate or tier == TIER_SMART) else TIER_FAST
        base = list(gemini._LADDERS.get(use_tier, gemini._LADDERS[TIER_FAST]))
        streaming = [m for m in base if m != gemini.LIVE]
        live_tail = [m for m in base if m == gemini.LIVE] if pol.get("allow_live_tail") else []

        allowed_provs = pol.get("allowed_providers")
        raw_prov_rungs = list(gemini._provider_rungs(use_tier))
        if allowed_provs is None:
            prov_rungs = raw_prov_rungs
        else:
            prov_rungs = [
                r for r in raw_prov_rungs
                if r[len(gemini.PROVIDER_PREFIX):] in allowed_provs
            ]
            # Also include explicitly permitted providers even if not set as global sidecar.
            for pid in allowed_provs:
                tag = gemini.PROVIDER_PREFIX + pid
                if tag not in prov_rungs:
                    prov_rungs.append(tag)

        if prov_rungs:
            if gemini._provider_first():
                ordered = prov_rungs + streaming + live_tail
            else:
                ordered = streaming + prov_rungs + live_tail
        else:
            ordered = streaming + live_tail

        # Honor cached benchmark-driven selection when configured (1 winner + 1 fallback),
        # while still respecting explicit provider/LIVE isolation policy.
        if self._selector is not None:
            try:
                chosen = [
                    r for r in self._selector.ordered_rungs(use_tier)
                    if (r != gemini.LIVE or pol.get("allow_live_tail"))
                    and (
                        not r.startswith(gemini.PROVIDER_PREFIX)
                        or allowed_provs is None
                        or r[len(gemini.PROVIDER_PREFIX):] in allowed_provs
                    )
                ]
                if chosen:
                    ordered = chosen + [m for m in ordered if m not in chosen]
            except Exception:
                pass

        if self.preferred_model:
            if self.preferred_model != gemini.LIVE or pol.get("allow_live_tail"):
                ordered = [self.preferred_model] + [m for m in ordered if m != self.preferred_model]
        return gemini.usable_rungs(ordered)

    def cancel_active(self, reason: str = "") -> bool:
        """Cancel the currently streaming generation and abort its network task."""
        with self._lock:
            gen = self._active
        if gen is None:
            return False
        return gen.cancel()

    def _begin_generation(self, state_key: str) -> Optional[_Generation]:
        old: Optional[_Generation] = None
        with self._lock:
            if state_key and state_key in self._inflight_keys:
                return None
            old = self._active
            self._gen_seq += 1
            gen = _Generation(gen_id=self._gen_seq, state_key=state_key)
            self._active = gen
            if state_key:
                self._inflight_keys.add(state_key)
        # Cancel obsolete generation outside lock so abort callbacks cannot deadlock.
        if old is not None:
            old.cancel()
        return gen

    def _end_generation(self, gen: _Generation) -> None:
        with self._lock:
            if gen.state_key:
                self._inflight_keys.discard(gen.state_key)
            if self._active is gen:
                self._active = None

    def _stream_gemini_rest(
        self,
        model: str,
        system: str,
        prompt: Any,
        gen: _Generation,
        metrics: RouteMetrics,
        *,
        api_key: str,
    ) -> Iterator[str]:
        from google.genai import types as gtypes

        cl = gemini.client(timeout_ms=self.timeout_ms, key=api_key, mode=self.mode)
        cfg = gtypes.GenerateContentConfig(
            system_instruction=system or None,
            temperature=0.1,
        )
        stream = cl.models.generate_content_stream(
            model=model,
            contents=prompt,
            config=cfg,
        )
        close_fn = getattr(stream, "close", None)
        if callable(close_fn):
            gen.add_abort(close_fn)
        try:
            for chunk in stream:
                if gen.cancel_event.is_set():
                    return
                um = getattr(chunk, "usage_metadata", None)
                if um is not None:
                    _apply_usage(metrics, um)
                txt = getattr(chunk, "text", None)
                if txt:
                    yield str(txt)
        finally:
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def stream_async_provider(
        self,
        llm: Any,
        messages: list[dict],
        gen: _Generation,
        metrics: RouteMetrics,
        *,
        temperature: float = 0.1,
    ) -> Iterator[str]:
        """Bridge an async `llm.chat(..., stream=True)` generator with TRUE task cancellation."""
        q: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        state: dict[str, Any] = {"loop": None, "task": None, "done": threading.Event()}

        def _abort() -> None:
            loop = state.get("loop")
            task = state.get("task")
            if loop is not None and task is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(task.cancel)
                except Exception:
                    pass

        gen.add_abort(_abort)

        def _pump() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            state["loop"] = loop

            async def _consume() -> None:
                ait = llm.chat(messages, tools=None, stream=True, temperature=temperature)
                try:
                    async for ev in ait:
                        if gen.cancel_event.is_set():
                            break
                        if isinstance(ev, dict):
                            if ev.get("usage"):
                                _apply_usage(metrics, ev["usage"])
                            t = ev.get("text")
                            if t:
                                q.put(("chunk", str(t)))
                finally:
                    aclose = getattr(ait, "aclose", None)
                    if callable(aclose):
                        try:
                            await aclose()
                        except Exception:
                            pass

            task = loop.create_task(_consume())
            state["task"] = task
            # If cancel fired during loop startup, cancel immediately before waiting.
            if gen.cancel_event.is_set():
                task.cancel()
            try:
                loop.run_until_complete(task)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                q.put(("err", exc))
            finally:
                try:
                    loop.close()
                except Exception:
                    pass
                state["done"].set()
                q.put(("done", None))

        th = threading.Thread(target=_pump, daemon=True, name="ultron-prov-stream")
        th.start()
        try:
            while True:
                if gen.cancel_event.is_set():
                    tc = gen.cancelled_at or time.perf_counter()
                    _abort()
                    th.join(timeout=0.5)
                    metrics.cancel_cleanup_ms = round((time.perf_counter() - tc) * 1000.0, 3)
                    return
                try:
                    kind, payload = q.get(timeout=0.02)
                except queue.Empty:
                    continue
                if kind == "chunk":
                    yield payload
                elif kind == "err":
                    raise payload
                else:
                    return
        finally:
            if gen.cancel_event.is_set():
                if not state["done"].is_set():
                    _abort()
                    th.join(timeout=0.25)
                if metrics.cancel_cleanup_ms == 0.0 and gen.cancelled_at:
                    metrics.cancel_cleanup_ms = round((time.perf_counter() - gen.cancelled_at) * 1000.0, 3)

    def _stream_provider(
        self,
        model: str,
        system: str,
        prompt: Any,
        gen: _Generation,
        metrics: RouteMetrics,
        *,
        policy: dict[str, Any],
    ) -> Iterator[str]:
        from memory.config_manager import get_provider_config
        from providers import registry

        pid = model[len(gemini.PROVIDER_PREFIX):]
        cfg = dict(get_provider_config(pid) or {})
        missing = registry.missing_fields(pid, cfg)
        if missing:
            raise RuntimeError(f"404 not configured: {', '.join(missing)}")

        # Explicitly forbid silent borrowing of JARVIS's Gemini key unless opted in.
        cfg["allow_jarvis_fallback"] = bool(policy.get("allow_jarvis_key", False))
        llm = registry.build(pid, cfg)
        messages, _temp = gemini._to_openai_messages(
            prompt,
            {"system_instruction": system, "temperature": 0.1},
        )
        yield from self.stream_async_provider(llm, messages, gen, metrics, temperature=0.1)

    def _stream_live_tail(
        self,
        system: str,
        prompt: Any,
        gen: _Generation,
        *,
        api_key: str,
    ) -> Iterator[str]:
        if gen.cancel_event.is_set():
            return
        reply = gemini._live_call(
            prompt,
            {"system_instruction": system},
            self.timeout_ms,
            api_key,
        )
        if gen.cancel_event.is_set():
            return
        txt = getattr(reply, "text", None) if reply is not None else None
        if txt:
            yield str(txt)

    def stream_text(
        self,
        prompt: Any,
        *,
        system: str = "",
        tier: str = TIER_FAST,
        escalate: bool = False,
        state_key: str = "",
        task_id: str = "",
        external_cancel: Optional[threading.Event] = None,
        on_metrics: Optional[Callable[[RouteMetrics], None]] = None,
    ) -> Iterator[str]:
        """Stream response chunks with credential isolation, budgets, real cancel, & usage logging."""
        use_tier = TIER_SMART if (escalate or tier == TIER_SMART) else TIER_FAST
        metrics = RouteMetrics(
            tier=use_tier,
            mode=self.mode,
            task_id=str(task_id or "")[:40],
            routing_reason=f"tier:{use_tier}" + ("+escalate" if escalate else ""),
        )
        t0 = time.perf_counter()

        gen = self._begin_generation(state_key)
        if gen is None:
            metrics.dedup_skipped = True
            metrics.routing_reason = "dedup_skipped"
            metrics.total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            self.last_metrics = metrics
            if on_metrics:
                on_metrics(metrics)
            return

        def _is_cancelled() -> bool:
            if external_cancel is not None and external_cancel.is_set():
                gen.cancel()
                return True
            return gen.cancel_event.is_set()

        should_record = True
        try:
            # Independent per-mode budget enforcement before dispatching any call.
            budget = self._resolve_budget()
            tracker = self._get_tracker()
            if tracker is not None and budget is not None:
                ok_b, b_why, _ = tracker.check_budget(self.mode, budget)
                if not ok_b:
                    metrics.budget_blocked = True
                    metrics.routing_reason = "budget_blocked"
                    metrics.error = f"budget_exceeded: {b_why}"
                    return

            policy = self._resolve_policy()
            mode_key = "" if self._stream_fn else self._resolve_key(policy)
            ladder = (
                [self.preferred_model or f"mock:{use_tier}"]
                if self._stream_fn
                else self._build_ladder(use_tier, escalate=escalate, policy=policy)
            )
            if not ladder:
                metrics.error = "no available models on ladder"
                metrics.routing_reason = "no_models"
                return

            if not self._stream_fn:
                has_prov = any(m.startswith(gemini.PROVIDER_PREFIX) for m in ladder)
                if not mode_key and not has_prov:
                    metrics.routing_reason = "credential_missing"
                    if self.mode == "ultron":
                        metrics.error = (
                            "ULTRON Gemini credential is not configured (ultron_gemini_api_key). "
                            "No silent fallback to JARVIS key. Create a key in a separate Google Cloud "
                            "project or configure an explicit allowed provider."
                        )
                    else:
                        metrics.error = "no Gemini API key or provider configured"
                    return
                if not mode_key:
                    # Only explicitly allowed non-Gemini provider rungs may run.
                    ladder = [m for m in ladder if m.startswith(gemini.PROVIDER_PREFIX)]
                    if not ladder:
                        metrics.routing_reason = "credential_missing"
                        metrics.error = "ULTRON Gemini credential unset and no allowed provider configured"
                        return

            last_err = ""
            for idx, model in enumerate(ladder):
                if _is_cancelled():
                    metrics.cancelled = True
                    return
                if model == gemini.LIVE and (not mode_key or not policy.get("allow_live_tail")):
                    continue
                if (
                    not self._stream_fn
                    and not model.startswith(gemini.PROVIDER_PREFIX)
                    and not mode_key
                ):
                    continue

                metrics.model = model
                metrics.provider = _provider_label(model)
                metrics.fallback_used = idx > 0
                metrics.fallback_count = idx
                # Publish actual selected route immediately when execution begins.
                self.last_metrics = metrics
                emitted_any = False
                try:
                    if self._stream_fn is not None:
                        it = self._stream_fn(model, system, prompt, gen.cancel_event)
                    elif model == gemini.LIVE:
                        it = self._stream_live_tail(system, prompt, gen, api_key=mode_key)
                    elif model.startswith(gemini.PROVIDER_PREFIX):
                        it = self._stream_provider(model, system, prompt, gen, metrics, policy=policy)
                    else:
                        it = self._stream_gemini_rest(model, system, prompt, gen, metrics, api_key=mode_key)

                    for piece in it:
                        if _is_cancelled():
                            metrics.cancelled = True
                            return
                        if not piece:
                            continue
                        if not emitted_any:
                            emitted_any = True
                            metrics.ttft_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                        metrics.chunks += 1
                        metrics.chars += len(piece)
                        yield piece

                    if _is_cancelled():
                        metrics.cancelled = True
                        return
                    if emitted_any:
                        return
                    last_err = "empty response"
                except Exception as exc:
                    msg = str(exc)
                    last_err = f"{type(exc).__name__}: {msg[:140]}"
                    if "timeout" in msg.lower() or "timed out" in msg.lower():
                        metrics.timed_out = True
                    if not self._stream_fn:
                        if gemini.is_quota_error(msg):
                            gemini._cool(model)
                        elif gemini.is_gone_error(msg):
                            gemini._cool(model, gemini._GONE_SECONDS)
                        elif gemini.is_unavailable_error(msg):
                            gemini._cool(model, gemini._UNAVAILABLE_SECONDS)
                        if gemini.is_key_error(msg) and not model.startswith(gemini.PROVIDER_PREFIX):
                            continue
                    # Never retry onto another model after emitting partial output.
                    if emitted_any:
                        metrics.error = last_err
                        return

            metrics.error = last_err or "all rungs failed"
        finally:
            metrics.total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            self.last_metrics = metrics
            if should_record:
                self._record_usage(metrics)
            self._end_generation(gen)
            if on_metrics:
                try:
                    on_metrics(metrics)
                except Exception:
                    pass
