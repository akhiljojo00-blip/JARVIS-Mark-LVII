"""
actions/vision_task.py — Single bounded Mode 2 (ULTRON RESTRICTED) action interface.

Design:
  - Disabled by default unless config `ultron_enabled` is True.
  - Lazy double-checked singleton `_get_ultron_engine()`: zero startup overhead
    when running pure Mode 1 JARVIS.
  - Always passes `manual_hardware_verified=False` (restricted mode enforced;
    unrestricted autonomy is NOT authorized).
  - Single-flight managed worker thread with explicit task_id, completion event,
    bounded redirect/shutdown waits, throttled HUD status callbacks, and
    deterministic 10-step shutdown cleanup.
  - Zero Qt imports. Zero AirControl imports. No arbitrary Python/shell exec.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Optional

from core import confirm, input_arbitrator, outcome

MAX_GOAL_CHARS = 500
WORKER_JOIN_TIMEOUT_S = 3.0

_init_lock = threading.Lock()
_state_lock = threading.Lock()

_engine: Any = None
_engine_router: Any = None
_engine_snap: Any = None
_engine_stop: Any = None
_engine_audit: Any = None
_shutting_down: bool = False

_active_task_id: str = ""
_active_worker: Optional[threading.Thread] = None
_active_done: Optional[threading.Event] = None
_last_status_emit: float = 0.0
_last_state_snapshot: dict[str, str] = {
    "mode": "JARVIS",
    "state": "IDLE",
    "detail": "",
    "task_id": "",
}
_last_actual_route: dict[str, Any] = {"has_data": False}

# Optional test overrides (never weaken production safety flags).
_engine_factory_override: Optional[Callable[[], Any]] = None
_enabled_override: Optional[Callable[[], bool]] = None


def is_ultron_enabled() -> bool:
    """True only when user explicitly enabled Mode 2 (default False)."""
    if _enabled_override is not None:
        return bool(_enabled_override())
    try:
        from memory.config_manager import get_ultron_enabled
        return bool(get_ultron_enabled())
    except Exception:
        return False


def _emit_status(player: Any, mode: str, state: str, detail: str, *, force: bool = False) -> None:
    """Push throttled, thread-safe status updates to the HUD via JarvisUI signals."""
    global _last_status_emit
    now = time.monotonic()
    with _state_lock:
        if not force and (now - _last_status_emit) < 0.08:
            return
        _last_status_emit = now
        _last_state_snapshot.update(mode=mode, state=state, detail=str(detail or "")[:120])
    fn = getattr(player, "set_ultron_status", None) if player is not None else None
    if callable(fn):
        try:
            fn(mode, state, str(detail or "")[:120])
        except Exception:
            pass


def current_status() -> dict[str, str]:
    with _state_lock:
        return dict(_last_state_snapshot)


def credential_status() -> dict[str, Any]:
    """Boolean-only credential & per-mode budget snapshot (NEVER returns secret values)."""
    try:
        from memory import config_manager as cm
        from core.ultron import usage as _umod
        ut = _umod.get_usage_tracker()
        return {
            "jarvis_gemini_key_set": bool(cm.get_gemini_key()),
            "ultron_gemini_key_set": bool(cm.get_ultron_gemini_key()),
            "fallback_policy": cm.get_ultron_fallback_policy(),
            "budgets": cm.get_usage_budgets(),
            "usage": {
                "jarvis": ut.summary("jarvis"),
                "ultron": ut.summary("ultron"),
            },
            "quota_note": (
                "A second API key in the same Google Cloud project shares project quota; "
                "use a separate Google Cloud project for independent ULTRON quota."
            ),
        }
    except Exception:
        return {
            "jarvis_gemini_key_set": False,
            "ultron_gemini_key_set": False,
            "fallback_policy": {"allow_jarvis_key": False, "allow_live_tail": False, "allowed_providers": []},
            "budgets": {},
            "usage": {},
        }


def last_route_info() -> dict[str, Any]:
    """Return actual last execution route (fastpath or ModelRouter) with no invented values."""
    with _state_lock:
        rtr = _engine_router
        recorded = dict(_last_actual_route)
    lm = getattr(rtr, "last_metrics", None) if rtr is not None else None
    if recorded.get("has_data") and (lm is None or recorded.get("source") == "fastpath" or recorded.get("task_id")):
        # Prefer router metrics when the recorded run wasn't a fastpath and router has newer data.
        if recorded.get("source") == "fastpath":
            return recorded
    if lm is None:
        return recorded if recorded.get("has_data") else {"has_data": False}
    return {
        "has_data": True,
        "source": "router",
        "mode": getattr(lm, "mode", "ultron"),
        "tier": getattr(lm, "tier", ""),
        "provider": getattr(lm, "provider", ""),
        "model": getattr(lm, "model", ""),
        "routing_reason": getattr(lm, "routing_reason", ""),
        "ttft_ms": float(getattr(lm, "ttft_ms", 0.0) or 0.0),
        "total_ms": float(getattr(lm, "total_ms", 0.0) or 0.0),
        "input_tokens": getattr(lm, "input_tokens", None),
        "output_tokens": getattr(lm, "output_tokens", None),
        "estimated_cost_usd": getattr(lm, "estimated_cost_usd", None),
        "cost_is_estimate": bool(getattr(lm, "cost_is_estimate", False)),
        "fallback_used": bool(getattr(lm, "fallback_used", False)),
        "budget_blocked": bool(getattr(lm, "budget_blocked", False)),
        "cancelled": bool(getattr(lm, "cancelled", False)),
        "error": str(getattr(lm, "error", "") or "")[:160],
        "task_id": getattr(lm, "task_id", "") or recorded.get("task_id", ""),
    }


def routing_preview(text: str = "") -> dict[str, Any]:
    """Pure local, ZERO-LLM preview of how VISION would route `text`.

    Never makes network requests and never invents model availability or metrics.
    """
    raw = str(text or "").strip()
    low = raw.lower()

    try:
        from memory import config_manager as cm
        ultron_key_set = bool(cm.get_ultron_gemini_key())
        jarvis_key_set = bool(cm.get_gemini_key())
        fb_pol = cm.get_ultron_fallback_policy()
        prov_mode = cm.get_provider_mode()
    except Exception:
        ultron_key_set = False
        jarvis_key_set = False
        fb_pol = {"allow_jarvis_key": False, "allow_live_tail": False, "allowed_providers": []}
        prov_mode = "gemini"

    fast_pick = ""
    smart_pick = ""
    try:
        from core.ultron.model_select import ModelSelector
        rec = ModelSelector().record
        if rec is not None:
            fast_pick = str(rec.primary_fast or "")
            smart_pick = str(rec.primary_smart or "")
    except Exception:
        pass

    # 1. Exact deterministic fastpath check (0 LLM calls).
    if raw:
        try:
            from core.ultron import fastpath
            fa = fastpath.match(raw)
            if fa is not None:
                return {
                    "route": f"Local fastpath ({fa.kind})",
                    "provider": "local",
                    "model": "deterministic",
                    "complexity": "trivial",
                    "execution": "Local (0 LLM calls)",
                    "credential_pool": "none",
                    "reason": "Matched anchored single-command fastpath",
                    "ready": True,
                }
        except Exception:
            pass

    # 2. Classify task complexity locally using simple transparent rules.
    has_screen = any(k in low for k in ("screen", "screenshot", "what is on", "look at", "visible"))
    has_multistep = any(k in low for k in (" and ", " then ", "click ", "type ", "write ", "fill ", "navigate ", "open "))
    has_complex = any(k in low for k in ("analyz", "debug", "architect", "compare", "plan ", "refactor", "why "))
    has_summary = any(k in low for k in ("summar", "tl;dr", "brief", "outline"))

    ultron_ready = ultron_key_set or bool(fb_pol.get("allow_jarvis_key")) or bool(fb_pol.get("allowed_providers"))
    pool_label = (
        "ultron_gemini_api_key"
        if ultron_key_set
        else ("jarvis (explicit opt-in)" if fb_pol.get("allow_jarvis_key") else "ultron_gemini_api_key (unset)")
    )

    if has_multistep and raw:
        return {
            "route": "ULTRON planner (ExecutionEngine)",
            "provider": "ultron_router",
            "model": fast_pick or "FAST ladder (escalates to SMART on recovery)",
            "complexity": "multistep",
            "execution": "Cloud planner + local UIA/OCR",
            "credential_pool": pool_label,
            "reason": "Multi-step desktop control requires observe/plan/verify loop",
            "ready": ultron_ready,
        }
    if has_screen:
        return {
            "route": "Vision-capable FAST/SMART",
            "provider": "gemini" if prov_mode == "gemini" else prov_mode,
            "model": fast_pick or "FAST vision ladder",
            "complexity": "vision",
            "execution": "Cloud vision + local UIA/OCR",
            "credential_pool": "gemini_api_key" if jarvis_key_set else "unset",
            "reason": "Screen understanding requires multimodal + local perception",
            "ready": jarvis_key_set or prov_mode != "gemini",
        }
    if has_complex:
        return {
            "route": "SMART reasoning ladder",
            "provider": "gemini" if prov_mode == "gemini" else prov_mode,
            "model": smart_pick or "SMART ladder",
            "complexity": "complex",
            "execution": "Cloud reasoning",
            "credential_pool": "gemini_api_key" if jarvis_key_set else "unset",
            "reason": "Complex analysis routes to SMART tier",
            "ready": jarvis_key_set or prov_mode != "gemini",
        }
    if has_summary:
        return {
            "route": "FAST summary ladder",
            "provider": "gemini" if prov_mode == "gemini" else prov_mode,
            "model": fast_pick or "FAST ladder",
            "complexity": "moderate",
            "execution": "Cloud FAST tier",
            "credential_pool": "gemini_api_key" if jarvis_key_set else "unset",
            "reason": "Summarization uses lower-latency FAST tier",
            "ready": jarvis_key_set or prov_mode != "gemini",
        }
    return {
        "route": "JARVIS Gemini Live / FAST" if prov_mode == "gemini" else f"Pipeline ({prov_mode})",
        "provider": "gemini" if prov_mode == "gemini" else prov_mode,
        "model": fast_pick or ("gemini-3.1-flash-live-preview" if prov_mode == "gemini" else "configured pipeline"),
        "complexity": "conversational",
        "execution": "Cloud voice/text",
        "credential_pool": "gemini_api_key" if jarvis_key_set else "unset",
        "reason": "Default conversational route (zero extra LLM calls for preview)",
        "ready": jarvis_key_set or prov_mode != "gemini",
    }


def _get_ultron_engine() -> tuple[Optional[Any], str]:
    """Thread-safe lazy singleton factory. Explicitly enforces manual_hardware_verified=False."""
    global _engine, _engine_router, _engine_snap, _engine_stop, _engine_audit

    if _engine is not None:
        return _engine, ""

    with _init_lock:
        if _engine is not None:
            return _engine, ""
        if _shutting_down:
            return None, "application is shutting down"

        created_snap = None
        try:
            if _engine_factory_override is not None:
                eng = _engine_factory_override()
                _engine = eng
                _engine_router = getattr(eng, "_router", None)
                _engine_snap = getattr(eng, "_snap", None)
                _engine_stop = getattr(eng, "_stop", None)
                _engine_audit = getattr(eng, "_audit", None)
                return _engine, ""

            from core.ultron import (
                audit,
                loop as lmod,
                model_select,
                perception,
                router as rmod,
                stop as stop_mod,
            )

            selector = model_select.ModelSelector()
            rtr = rmod.ModelRouter(selector=selector, mode="ultron")
            created_snap = perception.Snapshotter()
            stp = stop_mod.get_stop_controller()
            aud = audit.get_audit_log()

            eng = lmod.ExecutionEngine(
                router=rtr,
                snapshotter=created_snap,
                stop_ctrl=stp,
                audit_log=aud,
                manual_hardware_verified=False,  # Mandatory restricted mode!
            )
            _engine = eng
            _engine_router = rtr
            _engine_snap = created_snap
            _engine_stop = stp
            _engine_audit = aud
            return _engine, ""
        except Exception as exc:
            # Release any partially constructed resource cleanly.
            if created_snap is not None:
                try:
                    created_snap.close()
                except Exception:
                    pass
            _engine = None
            return None, f"ULTRON engine initialization failed: {type(exc).__name__}: {exc}"


def _validate_goal(goal: Any) -> tuple[str, str]:
    if not isinstance(goal, str):
        return "", "goal must be a string"
    cleaned = goal.strip()
    if not cleaned:
        return "", "goal cannot be empty"
    if "\x00" in cleaned:
        return "", "goal contains invalid null byte"
    if len(cleaned) > MAX_GOAL_CHARS:
        return "", f"goal exceeds maximum length ({MAX_GOAL_CHARS} chars)"
    return cleaned, ""


def _active_running() -> bool:
    with _state_lock:
        done = _active_done
        th = _active_worker
    return bool(th is not None and th.is_alive() and (done is None or not done.is_set()))


def cancel_active_task(reason: str = "hud_stop", *, player: Any = None) -> bool:
    """Idempotent single convergence point for HUD STOP, voice stop, and shutdown."""
    with _state_lock:
        eng = _engine
        stp = _engine_stop
        rtr = _engine_router
        had_active = bool(_active_done is not None and not _active_done.is_set())

    if eng is not None:
        try:
            eng.cancel(reason)
        except Exception:
            pass
    if rtr is not None:
        try:
            rtr.cancel_active(reason)
        except Exception:
            pass
    if stp is not None:
        try:
            stp.trigger(reason)
        except Exception:
            pass

    # Cancel any queued/pending confirmations raised for ULTRON tasks.
    try:
        info = confirm.pending_info()
        if info and (str(info.get("key", "")).startswith(("ultron_", "fastpath_")) or reason == "app_shutdown"):
            confirm.clear_all() if reason == "app_shutdown" else confirm.cancel_request(info["request_id"])
    except Exception:
        pass

    if had_active or eng is not None:
        _emit_status(player, "JARVIS", "CANCELLED", f"stopped ({reason})", force=True)
    return had_active or (eng is not None)


def run_desktop_task(
    goal: str,
    redirect: bool = False,
    *,
    player: Any = None,
    session_memory: Any = None,
) -> str:
    """Validate and dispatch a bounded Mode 2 desktop task to the managed worker thread."""
    global _active_task_id, _active_worker, _active_done

    if _shutting_down:
        return outcome.failed("vision_task", "application is shutting down")

    if not is_ultron_enabled():
        _emit_status(player, "JARVIS", "DISABLED", "ultron_enabled=false", force=True)
        return outcome.failed(
            "vision_task",
            "ULTRON mode is disabled (set ultron_enabled=true to enable restricted mode)",
        )

    cleaned_goal, err = _validate_goal(goal)
    if err:
        return outcome.failed("vision_task", err)

    if _active_running() and not redirect:
        with _state_lock:
            cur_id = _active_task_id
        return outcome.failed(
            "vision_task",
            f"task {cur_id} is already running; pass redirect=true to supersede it",
            task_id=cur_id,
        )

    eng, init_err = _get_ultron_engine()
    if eng is None:
        _emit_status(player, "JARVIS", "ERROR", init_err, force=True)
        return outcome.failed("vision_task", init_err)

    task_id = uuid.uuid4().hex[:10]
    done_ev = threading.Event()

    with _state_lock:
        _active_task_id = task_id
        _active_done = done_ev
        _last_state_snapshot["task_id"] = task_id
        _last_actual_route.clear()
        _last_actual_route["has_data"] = False

    _emit_status(player, "ULTRON RESTRICTED", "STARTING", cleaned_goal[:60], force=True)

    def _on_prog(state_name: str, detail_text: str) -> None:
        _emit_status(player, "ULTRON RESTRICTED", state_name, detail_text)

    if hasattr(eng, "_on_progress"):
        eng._on_progress = _on_prog

    def _worker() -> None:
        try:
            _emit_status(player, "ULTRON RESTRICTED", "RUNNING", cleaned_goal[:60], force=True)
            import inspect
            fn = eng.redirect if redirect else eng.run
            try:
                sig = inspect.signature(fn)
                accepts_tid = ("task_id" in sig.parameters) or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except Exception:
                accepts_tid = False
            res = fn(cleaned_goal, task_id=task_id) if accepts_tid else fn(cleaned_goal)

            provider_model = ""
            res_metrics = getattr(res, "metrics", None)
            used_fp = bool(getattr(res_metrics, "fastpath_used", False)) if res_metrics is not None else False
            rtr = getattr(eng, "_router", None)
            lm = getattr(rtr, "last_metrics", None) if rtr is not None else None
            if used_fp:
                provider_model = " [local:fastpath]"
                with _state_lock:
                    _last_actual_route.clear()
                    _last_actual_route.update({
                        "has_data": True,
                        "source": "fastpath",
                        "mode": "ultron",
                        "tier": "deterministic",
                        "provider": "local",
                        "model": "fastpath",
                        "routing_reason": "matched deterministic zero-LLM fastpath",
                        "ttft_ms": 0.0,
                        "total_ms": float(getattr(res_metrics, "total_ms", 0.0) or 0.0),
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "estimated_cost_usd": 0.0,
                        "cost_is_estimate": False,
                        "fallback_used": False,
                        "budget_blocked": False,
                        "cancelled": str(getattr(res, "status", "")).lower() == "cancelled",
                        "error": str(getattr(res, "error", "") or "")[:160],
                        "task_id": task_id,
                    })
            elif lm and (lm.provider or lm.model):
                provider_model = f" [{lm.provider}:{lm.model}]"
                with _state_lock:
                    _last_actual_route.clear()
                    _last_actual_route.update({
                        "has_data": True,
                        "source": "router",
                        "mode": getattr(lm, "mode", "ultron"),
                        "tier": getattr(lm, "tier", ""),
                        "provider": getattr(lm, "provider", ""),
                        "model": getattr(lm, "model", ""),
                        "routing_reason": getattr(lm, "routing_reason", ""),
                        "ttft_ms": float(getattr(lm, "ttft_ms", 0.0) or 0.0),
                        "total_ms": float(getattr(lm, "total_ms", 0.0) or 0.0),
                        "input_tokens": getattr(lm, "input_tokens", None),
                        "output_tokens": getattr(lm, "output_tokens", None),
                        "estimated_cost_usd": getattr(lm, "estimated_cost_usd", None),
                        "cost_is_estimate": bool(getattr(lm, "cost_is_estimate", False)),
                        "fallback_used": bool(getattr(lm, "fallback_used", False)),
                        "budget_blocked": bool(getattr(lm, "budget_blocked", False)),
                        "cancelled": bool(getattr(lm, "cancelled", False)),
                        "error": str(getattr(lm, "error", "") or "")[:160],
                        "task_id": task_id,
                    })

            state_label = str(getattr(res, "status", "failed")).upper()
            summary = f"{getattr(res, 'summary', '')}{provider_model}".strip()[:120]
            _emit_status(player, "JARVIS", state_label, summary, force=True)

            say = getattr(player, "request_say", None) if player is not None else None
            if callable(say):
                try:
                    say(f"Task {task_id} finished with status {state_label.lower()}: {summary}")
                except Exception:
                    pass
        except Exception as exc:
            _emit_status(player, "JARVIS", "FAILED", f"{type(exc).__name__}: {exc}", force=True)
        finally:
            done_ev.set()

    th = threading.Thread(target=_worker, daemon=True, name=f"ultron-task-{task_id}")
    with _state_lock:
        _active_worker = th
    th.start()

    return outcome.started(
        "vision_task",
        task_id=task_id,
        mode="ultron_restricted",
        redirect=bool(redirect),
    )


def shutdown_ultron(timeout_s: float = WORKER_JOIN_TIMEOUT_S) -> dict[str, Any]:
    """Deterministic, idempotent 10-step ULTRON shutdown sequence."""
    global _shutting_down, _engine, _engine_router, _engine_snap, _engine_stop, _engine_audit

    errors: list[str] = []
    active_resources: list[str] = []

    # 1. Disable new dispatch.
    with _init_lock:
        _shutting_down = True
        eng = _engine
        rtr = _engine_router
        snap = _engine_snap
        stp = _engine_stop
        aud = _engine_audit

    # 2. Cancel active execution + 3. clear pending/queued confirmations.
    try:
        cancel_active_task("app_shutdown")
    except Exception as exc:
        errors.append(f"cancel: {exc}")
    try:
        confirm.clear_all()
    except Exception as exc:
        errors.append(f"confirm: {exc}")

    # 4. Bounded worker termination wait.
    with _state_lock:
        th = _active_worker
        done = _active_done
    timed_out = False
    if th is not None and th.is_alive():
        th.join(timeout=max(0.1, float(timeout_s)))
        if th.is_alive():
            timed_out = True
            active_resources.append(th.name)

    # 5. Close perception/snapshotter resources (UIA + OCR sidecar).
    if snap is not None and hasattr(snap, "close"):
        try:
            snap.close()
        except Exception as exc:
            errors.append(f"snapshotter: {exc}")

    # 6. Cancel any remaining router stream.
    if rtr is not None and hasattr(rtr, "cancel_active"):
        try:
            rtr.cancel_active("app_shutdown")
        except Exception as exc:
            errors.append(f"router: {exc}")

    # 7. Release input arbitrator lease.
    try:
        input_arbitrator.release(input_arbitrator.OWNER_ULTRON)
    except Exception as exc:
        errors.append(f"arbitrator: {exc}")

    # 8. Stop/release StopController watcher.
    if stp is not None:
        try:
            stp.stop_watching()
        except Exception as exc:
            errors.append(f"stop_watcher: {exc}")

    # 9. Close audit DB ONLY when worker has safely exited.
    if not timed_out and aud is not None and hasattr(aud, "close"):
        try:
            aud.close()
        except Exception as exc:
            errors.append(f"audit: {exc}")
    elif timed_out and aud is not None:
        active_resources.append("audit_db_kept_open_for_active_worker")

    # 10. Reset cached engine refs so reinitialization is clean if re-enabled in tests.
    with _init_lock:
        _engine = None
        _engine_router = None
        _engine_snap = None
        _engine_stop = None
        _engine_audit = None

    return {
        "ok": (not timed_out and not errors),
        "timed_out": timed_out,
        "active_resources": active_resources,
        "errors": errors,
    }


def _reset_for_tests() -> None:
    """Test helper to allow fresh lazy-init checks across isolated tests."""
    global _shutting_down, _active_worker, _active_done, _active_task_id
    shutdown_ultron(timeout_s=1.0)
    with _init_lock:
        _shutting_down = False
    with _state_lock:
        _active_worker = None
        _active_done = None
        _active_task_id = ""
        _last_actual_route.clear()
        _last_actual_route["has_data"] = False


def _handler(parameters: dict, response=None, player=None, session_memory=None) -> str:
    params = parameters or {}
    return run_desktop_task(
        params.get("goal", ""),
        redirect=bool(params.get("redirect", False)),
        player=player,
        session_memory=session_memory,
    )


TOOL = {
    "name": "vision_task",
    "description": (
        "Run a bounded multi-step desktop task in ULTRON RESTRICTED mode (disabled "
        "by default unless ultron_enabled=true). Never blocks voice conversation; "
        "requires confirmation for risky actions and supports redirect=true."
    ),
    "brief": "Run a bounded desktop task in ULTRON restricted mode.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "goal": {
                "type": "STRING",
                "description": "Natural-language desktop goal (max 500 chars).",
            },
            "redirect": {
                "type": "BOOLEAN",
                "description": "If true, cancel any active task and redirect to the new goal.",
            },
        },
        "required": ["goal"],
    },
    "handler": _handler,
}
