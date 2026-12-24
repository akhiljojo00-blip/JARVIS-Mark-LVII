"""tests/test_ultron_fastpath.py — Tests for core.ultron.fastpath."""
from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from core import input_arbitrator as arb
from core import screenact
from core.ultron import audit, fastpath


class TestFastpathMatching(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._audit_ctx = audit.use_temp_audit_log(self._tmp.name, filename="fp_match.db")
        self._audit_ctx.__enter__()

    def tearDown(self):
        self._audit_ctx.__exit__(None, None, None)
        self._tmp.cleanup()
    def test_predictable_matches(self):
        self.assertEqual(fastpath.match("open notepad").kind, "open_app")
        self.assertEqual(fastpath.match("Please launch Calculator.").kind, "open_app")
        self.assertEqual(fastpath.match("scroll down 5").args, {"direction": "down", "amount": 5})
        self.assertEqual(fastpath.match("page up").args, {"direction": "up", "amount": 5})
        self.assertEqual(fastpath.match("next tab").kind, "next_tab")
        self.assertEqual(fastpath.match("previous tab").kind, "prev_tab")
        self.assertEqual(fastpath.match("new tab").kind, "new_tab")
        self.assertEqual(fastpath.match("switch window").kind, "switch_window")
        self.assertEqual(fastpath.match("pause").kind, "media_play_pause")
        self.assertEqual(fastpath.match("next song").kind, "media_next")
        self.assertEqual(fastpath.match("mute").kind, "volume_mute")
        self.assertEqual(fastpath.match("set volume to 45%").args, {"level": 45})
        self.assertEqual(fastpath.match("volume 150").args, {"level": 100})

    def test_close_tab_requires_confirm(self):
        act = fastpath.match("close this tab")
        self.assertIsNotNone(act)
        self.assertTrue(act.requires_confirm)
        res = fastpath.execute(act)
        self.assertTrue(res.handled)
        self.assertFalse(res.ok)
        self.assertTrue(res.requires_confirm)

    def test_rejects_ambiguous_prose_and_unsafe_targets(self):
        for text in (
            "I opened notepad yesterday",
            "don't scroll down yet",
            "can you tell me how to open notepad and write a poem",
            "open Chrome and go to YouTube",
            "open github.com",
            "open notepad & whoami",
            "open C:/Windows/System32/cmd.exe",
            "open zzz_nonexistent_app_12345",
            "why is the volume so loud",
            "remember to pause and breathe",
        ):
            self.assertIsNone(fastpath.match(text), f"Must NOT fastpath: {text!r}")


class TestFastpathExecution(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._audit_ctx = audit.use_temp_audit_log(self._tmp.name, filename="fp_exec.db")
        self._audit_ctx.__enter__()

    def tearDown(self):
        screenact.set_halt_fn(None)
        arb.trigger_emergency_stop("cleanup")
        self._audit_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_respects_halt_signal(self):
        screenact.set_halt_fn(lambda: True)
        with patch.object(screenact, "scroll") as m_scroll:
            res = fastpath.try_dispatch("scroll down")
            self.assertIsNotNone(res)
            self.assertTrue(res.handled)
            self.assertFalse(res.ok)
            self.assertIn("emergency stop", res.detail.lower())
            m_scroll.assert_not_called()

    def test_scroll_dispatches_via_screenact(self):
        ok_act = screenact.Act(ok=True, action="scroll", detail="down x3")
        with patch.object(screenact, "scroll", return_value=ok_act) as m_scroll:
            res = fastpath.try_dispatch("scroll down 3")
            self.assertIsNotNone(res)
            self.assertTrue(res.ok)
            self.assertGreaterEqual(res.latency_ms, 0.0)
            m_scroll.assert_called_once_with(direction="down", amount=3)

    def test_open_app_reuses_existing_handler(self):
        with patch("actions.open_app.open_app", return_value="status=started action=open_app app=notepad") as m_open:
            res = fastpath.try_dispatch("open notepad")
            self.assertIsNotNone(res)
            self.assertTrue(res.ok)
            m_open.assert_called_once()


if __name__ == "__main__":
    unittest.main()
