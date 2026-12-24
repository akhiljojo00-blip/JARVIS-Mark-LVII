"""Focused tests for core/ultron/audit.py."""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from core.ultron import audit


class TestUltronAudit(unittest.TestCase):
    def test_schema_redaction_and_forbidden_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = audit.AuditLog(Path(tmp) / "audit.db", max_rows=100)
            try:
                ok = log.record(
                    "browser:type",
                    mode="browser",
                    session_id="s1",
                    origin="browser_control",
                    safety_level="firm",
                    confirm_tier="firm",
                    confirm_outcome="blocked",
                    target_summary="Login password=mysecretpw sk-1234567890abcdef",
                    args={
                        "selector": "#user",
                        "text": "otp is 554433",
                        "screenshot": b"\x89PNGfakepixels",
                        "clipboard": "private clipboard",
                        "password": "secret-value",
                        "raw_html": "<html>secret</html>",
                    },
                    outcome="blocked",
                    latency_ms=1.25,
                    error="failed with token=abcdef123456",
                )
                self.assertTrue(ok)
                rows = log.recent(5)
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertNotIn("mysecretpw", row["target_summary"])
                self.assertNotIn("sk-1234567890abcdef", row["target_summary"])
                self.assertNotIn("554433", row["redacted_args"])
                self.assertNotIn("fakepixels", row["redacted_args"])
                self.assertNotIn("private clipboard", row["redacted_args"])
                self.assertNotIn("secret-value", row["redacted_args"])
                self.assertNotIn("<html>secret</html>", row["redacted_args"])
                self.assertNotIn("abcdef123456", row["error"])
                self.assertIn("[OMITTED]", row["redacted_args"])
            finally:
                log.close()

    def test_rolling_cap_and_concurrent_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = audit.AuditLog(Path(tmp) / "cap.db", max_rows=50)
            try:
                def _writer(tid: int) -> None:
                    for i in range(25):
                        log.record(f"act_{tid}_{i}", target_summary=f"row {tid}-{i}")

                threads = [threading.Thread(target=_writer, args=(t,)) for t in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                log.enforce_retention()
                self.assertEqual(log.count(), 50)
                self.assertEqual(log.write_errors, 0)
            finally:
                log.close()

    def test_default_max_rows_is_5000(self) -> None:
        self.assertEqual(audit.DEFAULT_MAX_ROWS, 5_000)

    def test_db_error_does_not_raise_or_break_caller(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = audit.AuditLog(Path(tmp) / "err.db", max_rows=50)
            log.close()  # Simulate closed/unavailable DB.
            ok = log.record("click", target_summary="button")
            self.assertFalse(ok)
            self.assertGreaterEqual(log.write_errors, 1)


if __name__ == "__main__":
    unittest.main()
