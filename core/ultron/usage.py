"""
core/ultron/usage.py — Independent per-mode LLM usage ledger and budget enforcement.

Design:
  - SQLite WAL rolling ledger (memory/vision_usage.db; injectable path for tests).
  - Tracks JARVIS and ULTRON independently: requests, provider, model, reported
    input/output/total tokens (nullable — NEVER invented), latency, estimated cost
    ONLY when pricing is explicitly known (labeled cost_is_estimate=True), task_id,
    retry_count, fallback_count, routing_reason, cancelled, and redacted error.
  - Enforces configurable per-mode limits (req/min, req/day, tokens/day,
    estimated USD/day) with an in-memory sliding-window fallback if SQLite errors.
  - Never stores prompts, responses, screenshots, API keys, or secret values.

Zero Qt imports. Zero AirControl imports.
"""
from __future__ import annotations

import atexit
import logging
import sqlite3
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from core.ultron import safety

_log = logging.getLogger("ultron.usage")

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "memory" / "vision_usage.db"
DEFAULT_MAX_ROWS = 20_000

# Published approximate USD per 1M tokens (input, output).
# ONLY models with verified published rates belong here; unlisted models return
# (None, False) so we NEVER invent costs for unknown or preview aliases.
_PRICING_PER_1M_USD: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-2.0-flash-lite": (0.075, 0.30),
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS usage_events (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                 REAL    NOT NULL,
    mode               TEXT    NOT NULL,
    task_id            TEXT    NOT NULL,
    provider           TEXT    NOT NULL,
    model              TEXT    NOT NULL,
    input_tokens       INTEGER,
    output_tokens      INTEGER,
    total_tokens       INTEGER,
    latency_ms         REAL    NOT NULL,
    estimated_cost_usd REAL,
    cost_is_estimate   INTEGER NOT NULL DEFAULT 0,
    retry_count        INTEGER NOT NULL DEFAULT 0,
    fallback_count     INTEGER NOT NULL DEFAULT 0,
    routing_reason     TEXT    NOT NULL,
    cancelled          INTEGER NOT NULL DEFAULT 0,
    error              TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_mode_ts ON usage_events(mode, ts);
"""


def estimate_cost_usd(
    model: str,
    input_tokens: Optional[int],
    output_tokens: Optional[int],
) -> tuple[Optional[float], bool]:
    """Return (estimated_usd, is_estimate) ONLY when both pricing & token counts are known."""
    if input_tokens is None or output_tokens is None:
        return None, False
    name = str(model or "").strip().lower()
    if name.startswith("models/"):
        name = name[7:]
    rates = _PRICING_PER_1M_USD.get(name)
    if rates is None:
        return None, False
    in_rate, out_rate = rates
    cost = (max(0, int(input_tokens)) * in_rate + max(0, int(output_tokens)) * out_rate) / 1_000_000.0
    return round(cost, 8), True


@dataclass(frozen=True)
class UsageEvent:
    ts: float
    mode: str
    task_id: str
    provider: str
    model: str
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    total_tokens: Optional[int]
    latency_ms: float
    estimated_cost_usd: Optional[float]
    cost_is_estimate: bool
    retry_count: int
    fallback_count: int
    routing_reason: str
    cancelled: bool
    error: str


class UsageTracker:
    """Thread-safe per-mode usage ledger and rate/token/spend budget enforcer."""

    def __init__(
        self,
        db_path: Optional[Path | str] = None,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self.max_rows = max(50, int(max_rows))
        self.write_errors = 0
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._trim_counter = 0
        # In-memory fallback window per mode so limits keep working even on DB error.
        self._mem_events: dict[str, deque[tuple[float, int, float]]] = {
            "jarvis": deque(maxlen=5000),
            "ultron": deque(maxlen=5000),
        }
        self._open()

    def _open(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            try:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(
                    str(self.db_path),
                    timeout=2.0,
                    check_same_thread=False,
                )
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript(_SCHEMA_SQL)
                conn.commit()
                self._conn = conn
            except Exception as exc:
                self.write_errors += 1
                _log.warning("usage DB open failed (%s); using in-memory fallback", exc)
                self._conn = None

    @staticmethod
    def _norm_mode(mode: str) -> str:
        m = str(mode or "jarvis").strip().lower()
        return m if m in ("jarvis", "ultron") else "jarvis"

    def record(
        self,
        *,
        mode: str = "jarvis",
        task_id: str = "",
        provider: str = "",
        model: str = "",
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        total_tokens: Optional[int] = None,
        latency_ms: float = 0.0,
        estimated_cost_usd: Optional[float] = None,
        cost_is_estimate: Optional[bool] = None,
        retry_count: int = 0,
        fallback_count: int = 0,
        routing_reason: str = "",
        cancelled: bool = False,
        error: str = "",
        ts: Optional[float] = None,
        count_against_quota: bool = True,
    ) -> UsageEvent:
        """Persist one redacted usage event. Never raises."""
        now = float(ts if ts is not None else time.time())
        norm_mode = self._norm_mode(mode)
        inp = int(input_tokens) if input_tokens is not None else None
        out = int(output_tokens) if output_tokens is not None else None
        tot = int(total_tokens) if total_tokens is not None else (
            (inp + out) if (inp is not None and out is not None) else None
        )
        if estimated_cost_usd is None and cost_is_estimate is None:
            est_cost, is_est = estimate_cost_usd(model, inp, out)
        else:
            est_cost = float(estimated_cost_usd) if estimated_cost_usd is not None else None
            is_est = bool(cost_is_estimate) if cost_is_estimate is not None else (est_cost is not None)

        clean_err = safety.redact(str(error or "")[:260])
        clean_reason = str(routing_reason or "")[:80]
        ev = UsageEvent(
            ts=now,
            mode=norm_mode,
            task_id=str(task_id or "")[:40],
            provider=str(provider or "")[:40],
            model=str(model or "")[:80],
            input_tokens=inp,
            output_tokens=out,
            total_tokens=tot,
            latency_ms=round(max(0.0, float(latency_ms or 0.0)), 3),
            estimated_cost_usd=est_cost,
            cost_is_estimate=is_est,
            retry_count=max(0, int(retry_count or 0)),
            fallback_count=max(0, int(fallback_count or 0)),
            routing_reason=clean_reason,
            cancelled=bool(cancelled),
            error=clean_err,
        )

        if count_against_quota:
            self._mem_events.setdefault(norm_mode, deque(maxlen=5000)).append(
                (now, int(tot or 0), float(est_cost or 0.0))
            )

        with self._lock:
            conn = self._conn
            if conn is None:
                return ev
            try:
                conn.execute(
                    """INSERT INTO usage_events (
                        ts, mode, task_id, provider, model,
                        input_tokens, output_tokens, total_tokens,
                        latency_ms, estimated_cost_usd, cost_is_estimate,
                        retry_count, fallback_count, routing_reason, cancelled, error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ev.ts, ev.mode, ev.task_id, ev.provider, ev.model,
                        ev.input_tokens, ev.output_tokens, ev.total_tokens,
                        ev.latency_ms, ev.estimated_cost_usd, 1 if ev.cost_is_estimate else 0,
                        ev.retry_count, ev.fallback_count, ev.routing_reason,
                        1 if ev.cancelled else 0, ev.error,
                    ),
                )
                self._trim_counter += 1
                if self._trim_counter >= 100:
                    self._trim_counter = 0
                    conn.execute(
                        """DELETE FROM usage_events WHERE id NOT IN (
                            SELECT id FROM usage_events ORDER BY id DESC LIMIT ?
                        )""",
                        (self.max_rows,),
                    )
                conn.commit()
            except Exception as exc:
                self.write_errors += 1
                _log.warning("usage DB write failed (%s)", exc)
        return ev

    def _window_stats(self, mode: str, *, now: Optional[float] = None) -> dict[str, Any]:
        norm_mode = self._norm_mode(mode)
        t_now = float(now if now is not None else time.time())
        t_min = t_now - 60.0
        t_day = t_now - 86_400.0

        with self._lock:
            conn = self._conn
            if conn is not None:
                try:
                    # Exclude non-dispatched budget/credential rejections from quota counts.
                    base_where = (
                        "mode = ? AND ts >= ? "
                        "AND routing_reason NOT IN ('budget_blocked', 'credential_missing')"
                    )
                    req_min = int(conn.execute(
                        f"SELECT COUNT(*) FROM usage_events WHERE {base_where}",
                        (norm_mode, t_min),
                    ).fetchone()[0])
                    row_day = conn.execute(
                        f"""SELECT COUNT(*),
                                   SUM(CASE WHEN total_tokens IS NOT NULL THEN total_tokens ELSE 0 END),
                                   SUM(CASE WHEN total_tokens IS NOT NULL THEN 1 ELSE 0 END),
                                   SUM(CASE WHEN estimated_cost_usd IS NOT NULL THEN estimated_cost_usd ELSE 0 END),
                                   SUM(CASE WHEN estimated_cost_usd IS NOT NULL THEN 1 ELSE 0 END),
                                   SUM(CASE WHEN error != '' THEN 1 ELSE 0 END),
                                   SUM(CASE WHEN cancelled = 1 THEN 1 ELSE 0 END),
                                   SUM(fallback_count),
                                   SUM(retry_count)
                            FROM usage_events WHERE {base_where}""",
                        (norm_mode, t_day),
                    ).fetchone()
                    return {
                        "mode": norm_mode,
                        "requests_last_min": req_min,
                        "requests_last_day": int(row_day[0] or 0),
                        "reported_tokens_last_day": int(row_day[1] or 0),
                        "token_reported_requests": int(row_day[2] or 0),
                        "estimated_cost_usd_last_day": round(float(row_day[3] or 0.0), 6),
                        "cost_estimated_requests": int(row_day[4] or 0),
                        "errors_last_day": int(row_day[5] or 0),
                        "cancelled_last_day": int(row_day[6] or 0),
                        "fallbacks_last_day": int(row_day[7] or 0),
                        "retries_last_day": int(row_day[8] or 0),
                        "source": "sqlite",
                    }
                except Exception as exc:
                    self.write_errors += 1
                    _log.warning("usage DB read failed (%s); falling back to memory", exc)

        dq = self._mem_events.get(norm_mode, deque())
        req_min = sum(1 for ts, _, _ in dq if ts >= t_min)
        req_day = sum(1 for ts, _, _ in dq if ts >= t_day)
        tok_day = sum(tok for ts, tok, _ in dq if ts >= t_day)
        cost_day = sum(c for ts, _, c in dq if ts >= t_day)
        return {
            "mode": norm_mode,
            "requests_last_min": req_min,
            "requests_last_day": req_day,
            "reported_tokens_last_day": tok_day,
            "token_reported_requests": 0,
            "estimated_cost_usd_last_day": round(cost_day, 6),
            "cost_estimated_requests": 0,
            "errors_last_day": 0,
            "cancelled_last_day": 0,
            "fallbacks_last_day": 0,
            "retries_last_day": 0,
            "source": "memory_fallback",
        }

    def check_budget(
        self,
        mode: str,
        budget: Optional[dict[str, Any]],
        *,
        now: Optional[float] = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        """Return (allowed, reason, stats_snapshot) for this mode's independent budget."""
        stats = self._window_stats(mode, now=now)
        if not budget or not budget.get("enabled", True):
            return True, "budget_disabled", stats

        rpm = int(budget.get("max_requests_per_min", 0) or 0)
        rpd = int(budget.get("max_requests_per_day", 0) or 0)
        tpd = int(budget.get("max_tokens_per_day", 0) or 0)
        cpd = float(budget.get("max_estimated_cost_usd_per_day", 0.0) or 0.0)

        if rpm > 0 and stats["requests_last_min"] >= rpm:
            return False, f"rate_limit_rpm ({stats['requests_last_min']}/{rpm})", stats
        if rpd > 0 and stats["requests_last_day"] >= rpd:
            return False, f"daily_request_limit ({stats['requests_last_day']}/{rpd})", stats
        if tpd > 0 and stats["reported_tokens_last_day"] >= tpd:
            return False, f"daily_token_limit ({stats['reported_tokens_last_day']}/{tpd})", stats
        if cpd > 0.0 and stats["estimated_cost_usd_last_day"] >= cpd:
            return False, (
                f"daily_estimated_cost_limit "
                f"(${stats['estimated_cost_usd_last_day']:.4f}/${cpd:.4f})"
            ), stats
        return True, "ok", stats

    def summary(self, mode: str, *, now: Optional[float] = None) -> dict[str, Any]:
        return self._window_stats(mode, now=now)

    def recent(self, limit: int = 50, *, mode: Optional[str] = None) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        with self._lock:
            conn = self._conn
            if conn is None:
                return []
            try:
                if mode:
                    rows = conn.execute(
                        """SELECT ts, mode, task_id, provider, model,
                                  input_tokens, output_tokens, total_tokens,
                                  latency_ms, estimated_cost_usd, cost_is_estimate,
                                  retry_count, fallback_count, routing_reason, cancelled, error
                           FROM usage_events WHERE mode = ? ORDER BY id DESC LIMIT ?""",
                        (self._norm_mode(mode), lim),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """SELECT ts, mode, task_id, provider, model,
                                  input_tokens, output_tokens, total_tokens,
                                  latency_ms, estimated_cost_usd, cost_is_estimate,
                                  retry_count, fallback_count, routing_reason, cancelled, error
                           FROM usage_events ORDER BY id DESC LIMIT ?""",
                        (lim,),
                    ).fetchall()
            except Exception as exc:
                self.write_errors += 1
                _log.warning("usage DB recent() failed (%s)", exc)
                return []
        cols = (
            "ts", "mode", "task_id", "provider", "model",
            "input_tokens", "output_tokens", "total_tokens",
            "latency_ms", "estimated_cost_usd", "cost_is_estimate",
            "retry_count", "fallback_count", "routing_reason", "cancelled", "error",
        )
        out = []
        for r in rows:
            d = dict(zip(cols, r))
            d["cost_is_estimate"] = bool(d["cost_is_estimate"])
            d["cancelled"] = bool(d["cancelled"])
            out.append(d)
        return out

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


_global_lock = threading.Lock()
_global_tracker: Optional[UsageTracker] = None


def get_usage_tracker() -> UsageTracker:
    global _global_tracker
    with _global_lock:
        if _global_tracker is None:
            _global_tracker = UsageTracker()
        return _global_tracker


def set_usage_tracker(tracker: Optional[UsageTracker]) -> Optional[UsageTracker]:
    """Inject a temporary UsageTracker (for isolated tests). Returns previous instance."""
    global _global_tracker
    with _global_lock:
        prev = _global_tracker
        _global_tracker = tracker
        return prev


def _close_global() -> None:
    global _global_tracker
    with _global_lock:
        t, _global_tracker = _global_tracker, None
    if t is not None:
        t.close()


atexit.register(_close_global)
