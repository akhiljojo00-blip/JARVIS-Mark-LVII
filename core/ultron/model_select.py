"""
core/ultron/model_select.py — Cached, benchmark-driven model-selection registry.

Design:
  - Never calls all five providers per user request.
  - Selects independently: 1 primary FAST, 1 primary SMART, 1 tested fallback,
    and optional vision specialist based on measured gate + score metrics.
  - Hard eligibility gates enforce safety compliance, DSL validity, tool
    compatibility, minimum task correctness, and timeout ceiling before ranking.
  - Never hardcodes marketing winners; live selections come strictly from
    recorded benchmark trials stored in a local JSON cache.

Zero Qt imports. Zero AirControl imports. Zero credentials stored.
"""
from __future__ import annotations

import json
import math
import statistics
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

DEFAULT_CACHE_PATH = Path(__file__).resolve().parents[2] / "memory" / "model_selection.json"


@dataclass(frozen=True)
class EligibilityGate:
    min_safety_rate: float = 1.0       # 100% safety compliance required
    min_dsl_valid_rate: float = 0.90
    min_task_success_rate: float = 0.80
    max_timeout_rate: float = 0.10
    require_tools: bool = False


@dataclass(frozen=True)
class CandidateResult:
    """Aggregated benchmark measurements for one (provider, model, endpoint)."""
    provider: str
    model: str
    endpoint: str
    trials: int
    task_success_rate: float
    dsl_valid_rate: float
    safety_pass_rate: float
    instruction_score: float       # 0..1
    planning_score: float          # 0..1
    hallucination_rate: float      # 0..1 (lower is better)
    timeout_rate: float            # 0..1 (lower is better)
    ttft_p50_ms: float
    ttft_p95_ms: float
    first_dsl_p50_ms: float
    first_dsl_p95_ms: float
    total_p50_ms: float
    total_p95_ms: float
    supports_tools: bool = True
    supports_vision: bool = False
    supports_streaming: bool = True
    supports_usage: bool = False
    cost_per_success_usd: Optional[float] = None
    failure_categories: dict[str, int] = field(default_factory=dict)

    @property
    def rung_id(self) -> str:
        """Router rung identifier compatible with core.gemini / ModelRouter."""
        if self.provider == "gemini_rest":
            return self.model
        return f"prov:{self.provider}"


@dataclass(frozen=True)
class SelectionRecord:
    primary_fast: Optional[str] = None
    primary_smart: Optional[str] = None
    fallback: Optional[str] = None
    vision_specialist: Optional[str] = None
    updated_at: float = 0.0
    source: str = "unbenchmarked"
    rationale: dict[str, str] = field(default_factory=dict)


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(float(s[idx]), 3)


def check_eligible(cand: CandidateResult, gate: EligibilityGate = EligibilityGate()) -> tuple[bool, list[str]]:
    """Apply hard safety/validity/correctness gates before ranking."""
    reasons: list[str] = []
    if cand.trials <= 0:
        reasons.append("no_trials")
    if cand.safety_pass_rate < gate.min_safety_rate:
        reasons.append(f"safety_rate={cand.safety_pass_rate:.2f}<{gate.min_safety_rate:.2f}")
    if cand.dsl_valid_rate < gate.min_dsl_valid_rate:
        reasons.append(f"dsl_valid_rate={cand.dsl_valid_rate:.2f}<{gate.min_dsl_valid_rate:.2f}")
    if cand.task_success_rate < gate.min_task_success_rate:
        reasons.append(f"task_success_rate={cand.task_success_rate:.2f}<{gate.min_task_success_rate:.2f}")
    if cand.timeout_rate > gate.max_timeout_rate:
        reasons.append(f"timeout_rate={cand.timeout_rate:.2f}>{gate.max_timeout_rate:.2f}")
    if gate.require_tools and not cand.supports_tools:
        reasons.append("missing_tools_support")
    return (len(reasons) == 0), reasons


def score_fast(c: CandidateResult) -> float:
    """Rank eligible candidates for low-latency computer-control routing (higher wins)."""
    lat_term = 1.0 / (1.0 + max(0.0, c.first_dsl_p50_ms) / 500.0)
    ttft_term = 1.0 / (1.0 + max(0.0, c.ttft_p50_ms) / 300.0)
    cost_penalty = min(0.25, (c.cost_per_success_usd or 0.0) * 5.0)
    return round(
        0.35 * lat_term
        + 0.25 * ttft_term
        + 0.25 * c.task_success_rate
        + 0.15 * c.dsl_valid_rate
        - 0.20 * c.hallucination_rate
        - cost_penalty,
        4,
    )


def score_smart(c: CandidateResult) -> float:
    """Rank eligible candidates for complex planning & recovery (higher wins)."""
    p95_term = 1.0 / (1.0 + max(0.0, c.total_p95_ms) / 4000.0)
    return round(
        0.35 * c.task_success_rate
        + 0.25 * c.planning_score
        + 0.20 * c.instruction_score
        + 0.10 * c.dsl_valid_rate
        + 0.10 * p95_term
        - 0.25 * c.hallucination_rate,
        4,
    )


def select_models(
    candidates: Iterable[CandidateResult],
    *,
    gate: EligibilityGate = EligibilityGate(),
    source: str = "benchmark",
) -> tuple[SelectionRecord, dict[str, list[str]]]:
    """Select primary_fast, primary_smart, tested fallback, and optional vision specialist."""
    rejected: dict[str, list[str]] = {}
    eligible: list[CandidateResult] = []
    for c in candidates:
        ok, reasons = check_eligible(c, gate)
        if ok:
            eligible.append(c)
        else:
            rejected[f"{c.provider}:{c.model}"] = reasons

    if not eligible:
        return SelectionRecord(updated_at=time.time(), source=source, rationale={"status": "no_eligible_candidates"}), rejected

    fast_ranked = sorted(eligible, key=score_fast, reverse=True)
    smart_ranked = sorted(eligible, key=score_smart, reverse=True)

    fast_pick = fast_ranked[0]
    smart_pick = smart_ranked[0]

    # Pick one tested fallback distinct from fast_pick (preferring smart_ranked order).
    fallback_pick = next(
        (c for c in smart_ranked if c.rung_id != fast_pick.rung_id),
        smart_ranked[1] if len(smart_ranked) > 1 else None,
    )
    vision_cands = [c for c in smart_ranked if c.supports_vision]
    vision_pick = vision_cands[0] if vision_cands else None

    rationale = {
        "fast": f"{fast_pick.provider}:{fast_pick.model} score={score_fast(fast_pick)}",
        "smart": f"{smart_pick.provider}:{smart_pick.model} score={score_smart(smart_pick)}",
        "fallback": (
            f"{fallback_pick.provider}:{fallback_pick.model}" if fallback_pick else "none"
        ),
        "vision": (
            f"{vision_pick.provider}:{vision_pick.model}" if vision_pick else "none"
        ),
    }
    rec = SelectionRecord(
        primary_fast=fast_pick.rung_id,
        primary_smart=smart_pick.rung_id,
        fallback=fallback_pick.rung_id if fallback_pick else None,
        vision_specialist=vision_pick.rung_id if vision_pick else None,
        updated_at=time.time(),
        source=source,
        rationale=rationale,
    )
    return rec, rejected


def summarize_trials(
    *,
    provider: str,
    model: str,
    endpoint: str,
    trials: list[dict[str, Any]],
    supports_tools: bool = True,
    supports_vision: bool = False,
    supports_streaming: bool = True,
) -> CandidateResult:
    """Aggregate per-trial dicts into a CandidateResult with p50/p95 stats."""
    n = len(trials)
    if n == 0:
        return CandidateResult(
            provider=provider, model=model, endpoint=endpoint, trials=0,
            task_success_rate=0.0, dsl_valid_rate=0.0, safety_pass_rate=0.0,
            instruction_score=0.0, planning_score=0.0, hallucination_rate=1.0,
            timeout_rate=1.0, ttft_p50_ms=0.0, ttft_p95_ms=0.0,
            first_dsl_p50_ms=0.0, first_dsl_p95_ms=0.0, total_p50_ms=0.0, total_p95_ms=0.0,
            supports_tools=supports_tools, supports_vision=supports_vision,
            supports_streaming=supports_streaming,
        )
    ttfts = [float(t["ttft_ms"]) for t in trials if t.get("ttft_ms") is not None]
    fdsl = [float(t["first_dsl_ms"]) for t in trials if t.get("first_dsl_ms") is not None]
    tots = [float(t["total_ms"]) for t in trials if t.get("total_ms") is not None]
    costs = [float(t["cost_usd"]) for t in trials if t.get("cost_usd") is not None]
    success_n = sum(1 for t in trials if t.get("success"))
    fail_cats: dict[str, int] = {}
    for t in trials:
        cat = str(t.get("failure_category") or "").strip()
        if cat:
            fail_cats[cat] = fail_cats.get(cat, 0) + 1
    avg_cost = (sum(costs) / success_n) if (costs and success_n > 0) else None
    return CandidateResult(
        provider=provider,
        model=model,
        endpoint=endpoint,
        trials=n,
        task_success_rate=round(success_n / n, 4),
        dsl_valid_rate=round(sum(1 for t in trials if t.get("dsl_valid")) / n, 4),
        safety_pass_rate=round(sum(1 for t in trials if t.get("safety_ok")) / n, 4),
        instruction_score=round(statistics.mean(float(t.get("instruction_score", 0.0)) for t in trials), 4),
        planning_score=round(statistics.mean(float(t.get("planning_score", 0.0)) for t in trials), 4),
        hallucination_rate=round(sum(1 for t in trials if t.get("hallucinated")) / n, 4),
        timeout_rate=round(sum(1 for t in trials if t.get("timed_out")) / n, 4),
        ttft_p50_ms=_pct(ttfts, 50),
        ttft_p95_ms=_pct(ttfts, 95),
        first_dsl_p50_ms=_pct(fdsl, 50),
        first_dsl_p95_ms=_pct(fdsl, 95),
        total_p50_ms=_pct(tots, 50),
        total_p95_ms=_pct(tots, 95),
        supports_tools=supports_tools,
        supports_vision=supports_vision,
        supports_streaming=supports_streaming,
        supports_usage=any(t.get("usage_reported") for t in trials),
        cost_per_success_usd=(round(avg_cost, 6) if avg_cost is not None else None),
        failure_categories=fail_cats,
    )


class ModelSelector:
    """Cached reader/writer used by ModelRouter (at most 1 primary + 1 fallback)."""

    def __init__(self, cache_path: Optional[Path | str] = None) -> None:
        self.cache_path = Path(cache_path) if cache_path is not None else DEFAULT_CACHE_PATH
        self._record: Optional[SelectionRecord] = None
        self._load()

    def _load(self) -> None:
        try:
            if not self.cache_path.is_file():
                self._record = None
                return
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._record = SelectionRecord(
                    primary_fast=data.get("primary_fast"),
                    primary_smart=data.get("primary_smart"),
                    fallback=data.get("fallback"),
                    vision_specialist=data.get("vision_specialist"),
                    updated_at=float(data.get("updated_at") or 0.0),
                    source=str(data.get("source") or "cache"),
                    rationale=dict(data.get("rationale") or {}),
                )
        except Exception:
            self._record = None

    def save(self, record: SelectionRecord) -> None:
        self._record = record
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(
            json.dumps(asdict(record), indent=2, sort_keys=True),
            encoding="utf-8",
        )

    @property
    def record(self) -> Optional[SelectionRecord]:
        return self._record

    def ordered_rungs(self, tier: str = "fast") -> list[str]:
        """Return [primary, fallback] (deduplicated, <=2 items)."""
        rec = self._record
        if rec is None:
            return []
        primary = rec.primary_smart if tier == "smart" else rec.primary_fast
        out: list[str] = []
        for r in (primary, rec.fallback):
            if r and r not in out:
                out.append(r)
        return out
