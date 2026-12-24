"""Focused tests for core/ultron/stop.py (automated state & integration tests)."""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from core import input_arbitrator, screenact
from core.ultron import audit, stop


class TestUltronStop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.audit_log = audit.AuditLog(Path(self._tmp.name) / "audit.db", max_rows=50)
        self.released_calls = 0
        self.keys: set[int] = set()
        self.cursor: tuple[int, int] = (500, 500)

        def _rel() -> list[str]:
            self.released_calls += 1
            return ["mouse_left", "ctrl"]

        self.ctrl = stop.StopController(
            double_esc_window_s=1.0,
            mouse_takeover_px=40,
            poll_s=0.01,
            key_down_fn=lambda vk: vk in self.keys,
            cursor_pos_fn=lambda: self.cursor,
            release_fn=_rel,
            audit_log=self.audit_log,
        )
        self.ctrl.attach()

    def tearDown(self) -> None:
        self.ctrl.detach()
        screenact.set_halt_fn(None)
        input_arbitrator.release(input_arbitrator.OWNER_ULTRON)
        self.audit_log.close()
        self._tmp.cleanup()

    def test_no_aircontrol_dependency(self) -> None:
        # Importing core.ultron.stop must never pull in core.gesture_controller.
        src = Path(stop.__file__).read_text(encoding="utf-8")
        self.assertNotIn("gesture_controller", src)
        self.assertNotIn("aircontrol", src.lower().replace("zero aircontrol", "").replace("independent of aircontrol", ""))

    def test_double_esc_rising_edge_and_auto_esc_suppression(self) -> None:
        base = time.monotonic()
        # Single held Esc must NOT double-trigger.
        self.keys = {stop._VK_ESCAPE}
        self.assertIsNone(self.ctrl.poll_once(now=base))
        self.assertIsNone(self.ctrl.poll_once(now=base + 0.1))
        # Release then press outside 1.0s window -> still first press.
        self.keys = set()
        self.ctrl.poll_once(now=base + 0.2)
        self.keys = {stop._VK_ESCAPE}
        self.assertIsNone(self.ctrl.poll_once(now=base + 1.5))
        # Automation's own Esc is suppressed while quiet window is active.
        self.keys = set()
        self.ctrl.poll_once(now=base + 1.55)
        self.ctrl.note_automation_esc(hold_s=1.8)
        self.keys = {stop._VK_ESCAPE}
        self.assertIsNone(self.ctrl.poll_once(now=base + 1.65))
        # Real second Esc after quiet window expires inside double-esc window triggers!
        self.keys = set()
        self.ctrl.poll_once(now=base + 1.9)
        self.keys = {stop._VK_ESCAPE}
        reason = self.ctrl.poll_once(now=base + 2.0)
        self.assertEqual(reason, "double_esc")
        self.assertTrue(self.ctrl.is_stopped())
        self.assertTrue(screenact.is_halted())
        self.assertEqual(self.released_calls, 1)

    def test_ctrl_alt_g_independent_stop(self) -> None:
        self.keys = {stop._VK_CONTROL, stop._VK_MENU, stop._VK_G}
        reason = self.ctrl.poll_once(now=1.0)
        self.assertEqual(reason, "hotkey_ctrl_alt_g")
        self.assertTrue(self.ctrl.is_stopped())
        self.assertEqual(self.released_calls, 1)
        self.assertEqual(input_arbitrator.current_owner(), input_arbitrator.OWNER_IDLE)

    def test_mouse_takeover_distinguishes_automation_moves(self) -> None:
        base = time.monotonic()
        self.cursor = (500, 500)
        self.ctrl.set_automation_active(True)
        # Automation jumps cursor to (900, 700) and marks it — must NOT trigger.
        self.ctrl.mark_automation_pos(900, 700, suppress_s=0.3)
        self.cursor = (900, 700)
        self.assertIsNone(self.ctrl.poll_once(now=base + 0.05))
        # Small jitter <=40px after suppression expires must NOT trigger.
        self.cursor = (915, 710)
        self.assertIsNone(self.ctrl.poll_once(now=base + 0.5))
        # Genuine user movement >40px triggers takeover!
        self.cursor = (980, 760)
        reason = self.ctrl.poll_once(now=base + 0.6)
        self.assertIsNotNone(reason)
        self.assertTrue(reason.startswith("mouse_takeover_"))
        self.assertTrue(self.ctrl.is_stopped())

    def test_iter_until_stopped_decouples_slow_model_stream(self) -> None:
        release_stream = threading.Event()
        cancelled = threading.Event()

        def _slow_stream():
            yield "chunk1"
            release_stream.wait(timeout=5.0)
            yield "chunk2"

        t0 = time.perf_counter()

        def _fire_stop() -> None:
            time.sleep(0.05)
            self.ctrl.trigger("double_esc")

        threading.Thread(target=_fire_stop, daemon=True).start()
        items = list(self.ctrl.iter_until_stopped(_slow_stream(), on_cancel=cancelled.set, poll_s=0.01))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        release_stream.set()

        self.assertEqual(items, ["chunk1"])
        self.assertTrue(cancelled.is_set())
        self.assertLess(elapsed_ms, 500.0)

    def test_stop_blocks_screenact_typing_drag_and_scroll(self) -> None:
        self.ctrl.trigger("test_stop")
        with mock.patch.object(screenact, "available", return_value=(True, "")):
            self.assertFalse(screenact.type_text("hello").ok)
            self.assertFalse(screenact.scroll("down", 3).ok)
            a = screenact.Point(100, 100, origin="element")
            b = screenact.Point(200, 200, origin="element")
            self.assertFalse(screenact.drag(a, b).ok)
            self.assertFalse(screenact.press("enter").ok)
            self.assertFalse(screenact.click(a).ok)

    def test_stop_triggers_cancel_callbacks_and_audits(self) -> None:
        seen: list[str] = []
        self.ctrl.register_cancel_cb("worker", seen.append)
        self.assertTrue(self.ctrl.trigger("user_cancel"))
        # Duplicate trigger is idempotent.
        self.assertFalse(self.ctrl.trigger("duplicate"))
        self.assertEqual(seen, ["user_cancel"])
        self.assertGreaterEqual(self.audit_log.count(), 1)
        self.assertEqual(self.audit_log.recent(1)[0]["action_type"], "emergency_stop")

        # Reset allows a fresh run.
        self.ctrl.reset()
        self.assertFalse(self.ctrl.is_stopped())
        self.assertFalse(screenact.is_halted())


if __name__ == "__main__":
    unittest.main()
