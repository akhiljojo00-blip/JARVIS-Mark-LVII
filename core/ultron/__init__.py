"""
core/ultron — Fast perception, deterministic dispatch, verification, safety, and execution.

Phase 3:
  - dsl.py             Minimal typed command DSL & streaming prose/command splitter.
  - fastpath.py        Deterministic handlers for predictable desktop commands.
  - perception.py      Timed UIA worker, speculative snapshotter, resident Windows OCR.
  - verify.py          Lightweight 64x40 diff, settle watcher, dialog/stale-element guards.

Phase 4:
  - safety.py          Unified risk classification, untrusted-data guards, secret redaction.
  - audit.py           Redacted SQLite rolling audit log (max 5,000 rows).
  - stop.py            Independent emergency stop (double-Esc, mouse takeover, Ctrl+Alt+G).

Phase 5:
  - router.py          Streaming model router reusing core/gemini.py & providers/.
  - vision_fallback.py Optional Set-of-Marks visual annotation fallback.
  - loop.py            Unified autonomous execution loop with budgets & recovery.

Phase 6B:
  - model_select.py    Cached, benchmark-driven FAST/SMART/fallback selection.

Zero Qt imports. Zero AirControl imports. Safe to import from any worker thread.
"""
from __future__ import annotations

__all__ = [
    "dsl", "fastpath", "perception", "verify",
    "safety", "audit", "stop",
    "router", "vision_fallback", "loop", "model_select", "usage",
]
