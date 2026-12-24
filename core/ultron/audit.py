"""
core/ultron/audit.py — Redacted, SQLite-backed rolling audit log (max 5,000 rows).

Guarantees:
  - Thread-safe concurrent writes via threading.Lock + SQLite WAL mode.
  - Strict rolling retention cap (default 5,000 rows).
  - Never stores raw screenshots, images, clipboard contents, raw HTML, or secrets.
  - Passes text fields through core.ultron.safety.redact().
  - Database/IO errors are caught, logged, and counted — never disable safety checks.

Zero Qt imports. Zero AirControl imports.
"""
from __future__ import annotations

import atexit
from contextlib import contextmanager
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from core.ultron import safety

_log = logging.getLogger("ultron.audit")

DEFAULT_MAX_ROWS = 5_000
DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "memory" / "ultron_audit.db"

_FORBIDDEN_ARG_KEYS = frozenset({
    "screenshot", "image", "frame", "pixels", "raw_image",
    "clipboard", "raw_html", "html", "dom_dump", "page_source",
    "password", "passwd", "pwd", "passcode", "secret", "token",
    "api_key", "apikey", "access_token", "refresh_token", "auth_token",
    "private_key", "otp", "cvv", "cvc", "pin", "card_number", "ssn",
})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS audit_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL    NOT NULL,
    mode            TEXT    NOT NULL,
    session_id      TEXT    NOT NULL,
    action_type     TEXT    NOT NULL,
    origin          TEXT    NOT NULL,
    safety_level    TEXT    NOT NULL,
    confirm_tier    TEXT    NOT NULL,
    confirm_outcome TEXT    NOT NULL,
    target_summary  TEXT    NOT NULL,
    redacted_args   TEXT    NOT NULL,
    outcome         TEXT    NOT NULL,
    latency_ms      REAL    NOT NULL,
    error           TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts);
"""


def _sanitize_args(args: Optional[Mapping[str, Any]]) -> str:
    if not args:
        return "{}"
    cleaned: dict[str, Any] = {}
    for k, v in args.items():
        ks = str(k)
        if ks.strip().lower() in _FORBIDDEN_ARG_KEYS:
            cleaned[ks] = "[OMITTED]"
            continue
        if isinstance(v, (bytes, bytearray)):
            cleaned[ks] = f"[OMITTED_BYTES:{len(v)}]"
            continue
        if isinstance(v, dict):
            cleaned[ks] = json.loads(_sanitize_args(v))
            continue
        if isinstance(v, (int, float, bool)) or v is None:
            cleaned[ks] = v
        else:
            cleaned[ks] = safety.redact(str(v)[:240])
    try:
        raw = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        raw = safety.redact(str(cleaned)[:512])
    return raw[:1024]


class AuditLog:
    """Thread-safe rolling SQLite audit log with automatic secret redaction."""

    def __init__(
        self,
        db_path: Optional[Path | str] = None,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self.max_rows = max(10, int(max_rows))
        self.write_errors = 0
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._last_warn_at = 0.0
        self._trim_counter = 0
        self._open()

    def _warn(self, msg: str, exc: Exception) -> None:
        now = time.monotonic()
        if now - self._last_warn_at > 10.0:
            self._last_warn_at = now
            _log.warning("%s: %s", msg, exc)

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
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA busy_timeout=2000;")
                conn.executescript(_SCHEMA_SQL)
                conn.commit()
                self._conn = conn
                atexit.register(self.close)
            except Exception as e:
                self.write_errors += 1
                self._warn("audit DB open failed (safety controls remain active)", e)
                self._conn = None

    def record(
        self,
        action_type: str,
        *,
        mode: str = "ultron",
        session_id: str = "",
        origin: str = "",
        safety_level: str = "allow",
        confirm_tier: str = "none",
        confirm_outcome: str = "none",
        target_summary: str = "",
        args: Optional[Mapping[str, Any]] = None,
        outcome: str = "ok",
        latency_ms: float = 0.0,
        error: str = "",
        ts: Optional[float] = None,
    ) -> bool:
        """Append one redacted audit record. Never raises; returns False on DB error."""
        now = float(ts if ts is not None else time.time())
        t_sum = safety.redact(str(target_summary or "")[:200])
        r_args = _sanitize_args(args)
        err_s = safety.redact(str(error or "")[:300])

        with self._lock:
            if self._conn is None:
                self.write_errors += 1
                return False
            try:
                self._conn.execute(
                    """
                    INSERT INTO audit_events (
                        ts, mode, session_id, action_type, origin,
                        safety_level, confirm_tier, confirm_outcome,
                        target_summary, redacted_args, outcome, latency_ms, error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        str(mode or "ultron")[:24],
                        str(session_id or "")[:64],
                        str(action_type or "")[:64],
                        str(origin or "")[:32],
                        str(safety_level or "allow")[:16],
                        str(confirm_tier or "none")[:16],
                        str(confirm_outcome or "none")[:32],
                        t_sum,
                        r_args,
                        str(outcome or "")[:40],
                        round(float(latency_ms or 0.0), 3),
                        err_s,
                    ),
                )
                self._trim_counter += 1
                # Trim strictly when we might exceed max_rows (check every 50 writes or near small caps).
                trim_step = 1 if self.max_rows <= 200 else 50
                if self._trim_counter >= trim_step:
                    self._trim_counter = 0
                    self._conn.execute(
                        """
                        DELETE FROM audit_events
                        WHERE id NOT IN (
                            SELECT id FROM audit_events ORDER BY id DESC LIMIT ?
                        )
                        """,
                        (self.max_rows,),
                    )
                self._conn.commit()
                return True
            except Exception as e:
                self.write_errors += 1
                self._warn("audit DB write failed (safety controls remain active)", e)
                return False

    def enforce_retention(self) -> int:
        """Immediately enforce max_rows cap and return rows deleted."""
        with self._lock:
            if self._conn is None:
                return 0
            try:
                cur = self._conn.execute(
                    """
                    DELETE FROM audit_events
                    WHERE id NOT IN (
                        SELECT id FROM audit_events ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (self.max_rows,),
                )
                self._conn.commit()
                return max(0, int(cur.rowcount or 0))
            except Exception as e:
                self.write_errors += 1
                self._warn("audit retention trim failed", e)
                return 0

    def count(self) -> int:
        with self._lock:
            if self._conn is None:
                return 0
            try:
                row = self._conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()
                return int(row[0]) if row else 0
            except Exception as e:
                self.write_errors += 1
                self._warn("audit count failed", e)
                return 0

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit or 50)))
        with self._lock:
            if self._conn is None:
                return []
            try:
                cur = self._conn.execute(
                    """
                    SELECT id, ts, mode, session_id, action_type, origin,
                           safety_level, confirm_tier, confirm_outcome,
                           target_summary, redacted_args, outcome, latency_ms, error
                    FROM audit_events ORDER BY id DESC LIMIT ?
                    """,
                    (lim,),
                )
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
            except Exception as e:
                self.write_errors += 1
                self._warn("audit read failed", e)
                return []

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None


_default_lock = threading.Lock()
_default_log: Optional[AuditLog] = None


def get_audit_log() -> AuditLog:
    """Return the process-wide lazy AuditLog singleton."""
    global _default_log
    with _default_lock:
        if _default_log is None:
            _default_log = AuditLog()
        return _default_log


@contextmanager
def use_temp_audit_log(
    tmp_path: Path | str,
    *,
    filename: str = "test_ultron_audit.db",
    max_rows: int = DEFAULT_MAX_ROWS,
) -> Iterator[AuditLog]:
    """Redirect the global AuditLog singleton to a temporary DB for tests.

    Guarantees production memory/ultron_audit.db is never mutated during tests
    (including indirect writes from core.confirm).
    """
    global _default_log
    db_path = Path(tmp_path) / filename
    temp_log = AuditLog(db_path, max_rows=max_rows)
    with _default_lock:
        prev = _default_log
        _default_log = temp_log
    try:
        yield temp_log
    finally:
        with _default_lock:
            _default_log = prev
        temp_log.close()
