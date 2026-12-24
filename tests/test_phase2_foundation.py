"""
tests/test_phase2_foundation.py — Unit tests for Phase 2 ULTRON foundation.

Verifies:
  - Shared Input Arbitrator lease priority, preemption, yield callbacks, emergency stop.
  - AirControl yields actuation immediately when ULTRON holds the lease.
  - screenact halt_fn aborts click/hover/drag/press/type_text immediately.
  - screenact fast_mode skips hover/travel delay.
  - screenact post-paste readback verification helper.
  - computer_control routes input actions through core.screenact (no raw bypass).
  - screenview bulk-cached UIA fallback & public helper contracts.
  - screen_processor direct RGB -> JPEG capture skips intermediate PNG round-trip.
"""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from core import input_arbitrator as arb
from core import screenact, screenview
from core.gesture_controller import GestureController
from core.gesture_recognizer import GestureEvent


class TestInputArbitrator(unittest.TestCase):
    def setUp(self):
        arb.trigger_emergency_stop("test reset")
        arb.unregister_yield_callback(arb.OWNER_AIRCONTROL)
        arb.unregister_stop_hook("test_hook")

    def tearDown(self):
        arb.trigger_emergency_stop("test cleanup")
        arb.unregister_yield_callback(arb.OWNER_AIRCONTROL)
        arb.unregister_stop_hook("test_hook")

    def test_idle_and_basic_lease(self):
        self.assertEqual(arb.current_owner(), arb.OWNER_IDLE)
        self.assertTrue(arb.can_act(arb.OWNER_AIRCONTROL))
        self.assertFalse(arb.can_act(arb.OWNER_ULTRON))

        with arb.lease(arb.OWNER_ULTRON) as ok:
            self.assertTrue(ok)
            self.assertEqual(arb.current_owner(), arb.OWNER_ULTRON)
            self.assertTrue(arb.can_act(arb.OWNER_ULTRON))
            self.assertFalse(arb.can_act(arb.OWNER_AIRCONTROL))
            # Lower priority cannot preempt ULTRON
            self.assertFalse(arb.acquire(arb.OWNER_AIRCONTROL))

        self.assertEqual(arb.current_owner(), arb.OWNER_IDLE)
        self.assertTrue(arb.can_act(arb.OWNER_AIRCONTROL))

    def test_ultron_preempts_aircontrol_and_invokes_yield(self):
        yielded = []
        arb.register_yield_callback(arb.OWNER_AIRCONTROL, yielded.append)
        self.assertTrue(arb.acquire(arb.OWNER_AIRCONTROL))
        self.assertTrue(arb.acquire(arb.OWNER_ULTRON))
        self.assertEqual(yielded, [arb.OWNER_ULTRON])
        self.assertEqual(arb.current_owner(), arb.OWNER_ULTRON)

    def test_emergency_stop_broadcasts_and_resets(self):
        stopped = []
        arb.register_stop_hook("test_hook", lambda: stopped.append(True))
        arb.acquire(arb.OWNER_ULTRON)
        arb.trigger_emergency_stop("double esc")
        self.assertEqual(stopped, [True])
        self.assertEqual(arb.current_owner(), arb.OWNER_IDLE)

    @patch("pyautogui.click")
    @patch("pyautogui.mouseUp")
    def test_aircontrol_yields_when_ultron_holds_lease(self, mock_up, mock_click):
        ctrl = GestureController()
        arb.acquire(arb.OWNER_ULTRON)
        ev = GestureEvent(event_type="CLICK", x=0.5, y=0.5, button="left")
        ctrl._actuate(ev)
        mock_click.assert_not_called()
        mock_up.assert_any_call(button="left")


class TestScreenActUpgrades(unittest.TestCase):
    def tearDown(self):
        screenact.set_halt_fn(None)

    def test_halt_fn_blocks_all_input_actions(self):
        screenact.set_halt_fn(lambda: True)
        pt = screenact.Point(100, 100, origin="element", label="Test")
        for res in (
            screenact.click(pt),
            screenact.hover(pt),
            screenact.drag(pt, pt),
            screenact.press("enter"),
            screenact.type_text("hello"),
        ):
            self.assertFalse(res.ok)
            self.assertIn("emergency stop", res.error.lower())

    @patch.object(screenact, "_lands_on_self", return_value=False)
    @patch.object(screenact, "_on_screen", return_value=True)
    @patch.object(screenact, "available", return_value=(True, ""))
    def test_fast_mode_skips_move_duration(self, _avail, _on, _self):
        mock_pag = MagicMock()
        with patch.object(screenact, "pyautogui", mock_pag):
            pt = screenact.Point(200, 200, origin="element", label="OK")
            res = screenact.click(pt, fast_mode=True)
            self.assertTrue(res.ok)
            mock_pag.moveTo.assert_called_once_with(200, 200, duration=0.0)

    def test_verify_typed_reads_value_pattern(self):
        el = screenview.Element(1, screenview.ROLE_EDIT, "Search", "", 10, 10, 100, 30)
        with patch.object(screenview, "read_element_value", return_value="hello world"):
            self.assertTrue(screenact._verify_typed(el, "hello"))
            self.assertFalse(screenact._verify_typed(el, "goodbye"))
        with patch.object(screenview, "read_element_value", return_value=None):
            self.assertIsNone(screenact._verify_typed(el, "hello"))


class TestComputerControlRouting(unittest.TestCase):
    def test_actions_route_through_screenact(self):
        import actions.computer_control as cc
        ok_act = screenact.Act(ok=True, action="click", detail="ok")
        with patch.object(screenact, "click", return_value=ok_act) as m_click, \
             patch.object(screenact, "type_text", return_value=ok_act) as m_type, \
             patch.object(screenact, "press", return_value=ok_act) as m_press, \
             patch.object(screenact, "scroll", return_value=ok_act) as m_scroll:
            self.assertIn("Clicked (10, 20)", cc._click(10, 20))
            m_click.assert_called_once()
            self.assertEqual(m_click.call_args[0][0].origin, "legacy")

            self.assertIn("Typed:", cc._type("hello"))
            m_type.assert_called_once_with("hello")

            self.assertIn("Pressed:", cc._press("enter"))
            m_press.assert_called_once_with("enter")

            self.assertIn("Scrolled down", cc._scroll("down", 3))
            m_scroll.assert_called_once_with(direction="down", amount=3)


class TestScreenViewUpgrades(unittest.TestCase):
    def test_scan_windows_falls_back_to_bfs_on_cache_error(self):
        sentinel = [screenview.Element(0, screenview.ROLE_BUTTON, "OK", "", 1, 1, 20, 20)]
        with patch.object(screenview, "_scan_windows_cached", side_effect=RuntimeError("COM error")), \
             patch.object(screenview, "_scan_windows_bfs", return_value=sentinel) as m_bfs:
            out = screenview._scan_windows(12345, 1.0, 999999999.0)
            self.assertEqual(out, sentinel)
            m_bfs.assert_called_once()

    def test_focused_caret_returns_expected_keys(self):
        info = screenview.focused_caret()
        for k in ("hwnd", "caret_hwnd", "focus_hwnd", "rect"):
            self.assertIn(k, info)

    def test_read_element_value_returns_none_for_protected(self):
        secret = screenview.Element(0, screenview.ROLE_EDIT, "Pass", "ignored", 1, 1, 100, 20, protected=True)
        with patch.object(screenview, "element_at", return_value=secret):
            self.assertIsNone(screenview.read_element_value(10, 10))


class TestScreenProcessorDirectCapture(unittest.TestCase):
    def test_capture_screen_returns_valid_jpeg_without_png_roundtrip(self):
        from actions import screen_processor as sp
        with patch("mss.tools.to_png") as m_png:
            data, mime = sp._capture_screen()
            m_png.assert_not_called()
            self.assertEqual(mime, "image/jpeg")
            self.assertTrue(data.startswith(b"\xff\xd8"))


class TestPhase2BSafetyClosure(unittest.TestCase):
    def tearDown(self):
        screenact.set_halt_fn(None)

    def test_f01_clear_field_routes_through_screenact(self):
        import actions.computer_control as cc
        ok_act = screenact.Act(ok=True, action="press", detail="ok")
        with patch.object(screenact, "press", return_value=ok_act) as m_press:
            res = cc._clear_field()
            self.assertEqual(res, "Field cleared")
            self.assertEqual(
                [c[0][0] for c in m_press.call_args_list],
                ["ctrl+a", "delete"],
            )

    def test_f01_click_no_coords_respects_halt_and_self_guard(self):
        import actions.computer_control as cc
        screenact.set_halt_fn(lambda: True)
        res_halt = cc._click(None, None)
        self.assertIn("emergency stop", res_halt.lower())

        screenact.set_halt_fn(None)
        mock_pag = MagicMock()
        mock_pag.position.return_value = (100, 100)
        with patch.object(cc, "pyautogui", mock_pag), \
             patch.object(cc, "_PYAUTOGUI", True), \
             patch.object(screenact, "_lands_on_self", return_value=True):
            res_self = cc._click(None, None)
            self.assertIn("assistant's own window", res_self.lower())
            mock_pag.click.assert_not_called()

    def test_f01_clipboard_paste_respects_halt_and_self_focus(self):
        import actions.computer_control as cc
        mock_clip = MagicMock()
        screenact.set_halt_fn(lambda: True)
        with patch.object(cc, "pyperclip", mock_clip), patch.object(cc, "_PYPERCLIP", True):
            res_halt = cc._clipboard_paste("never-copy")
            self.assertIn("emergency stop", res_halt.lower())
            mock_clip.copy.assert_not_called()

        screenact.set_halt_fn(None)
        with patch.object(cc, "pyperclip", mock_clip), \
             patch.object(cc, "_PYPERCLIP", True), \
             patch.object(screenact, "_self_has_keyboard", return_value=True):
            res_self = cc._clipboard_paste("never-copy")
            self.assertIn("assistant's own window", res_self.lower())
            mock_clip.copy.assert_not_called()

    def test_f02_scroll_respects_halt_at_entry_and_after_move(self):
        screenact.set_halt_fn(lambda: True)
        res = screenact.scroll("down", 3)
        self.assertFalse(res.ok)
        self.assertIn("emergency stop", res.error.lower())

        halted = {"flag": False}
        screenact.set_halt_fn(lambda: halted["flag"])
        mock_pag = MagicMock()

        def flip_on_move(*_a, **_kw):
            halted["flag"] = True

        mock_pag.moveTo.side_effect = flip_on_move
        with patch.object(screenact, "pyautogui", mock_pag), \
             patch.object(screenact, "_on_screen", return_value=True), \
             patch.object(screenact, "_lands_on_self", return_value=False), \
             patch.object(screenact, "available", return_value=(True, "")), \
             patch.object(screenact, "_wheel") as m_wheel:
            pt = screenact.Point(100, 100, origin="element", label="List")
            res2 = screenact.scroll("down", 3, target=pt)
            self.assertFalse(res2.ok)
            self.assertIn("emergency stop", res2.error.lower())
            m_wheel.assert_not_called()

    def test_f03_drag_halts_before_mousedown_and_releases_on_error(self):
        halted = {"flag": False}
        screenact.set_halt_fn(lambda: halted["flag"])
        mock_pag = MagicMock()

        def flip_on_move(*_a, **_kw):
            halted["flag"] = True

        mock_pag.moveTo.side_effect = flip_on_move
        a = screenact.Point(50, 50, origin="element", label="A")
        b = screenact.Point(200, 200, origin="element", label="B")
        with patch.object(screenact, "pyautogui", mock_pag), \
             patch.object(screenact, "_on_screen", return_value=True), \
             patch.object(screenact, "_lands_on_self", return_value=False), \
             patch.object(screenact, "available", return_value=(True, "")):
            res = screenact.drag(a, b)
            self.assertFalse(res.ok)
            self.assertIn("emergency stop", res.error.lower())
            mock_pag.dragTo.assert_not_called()

        screenact.set_halt_fn(None)
        mock_pag.reset_mock()
        mock_pag.moveTo.side_effect = None
        mock_pag.dragTo.side_effect = RuntimeError("mid-drag failure")
        with patch.object(screenact, "pyautogui", mock_pag), \
             patch.object(screenact, "_on_screen", return_value=True), \
             patch.object(screenact, "_lands_on_self", return_value=False), \
             patch.object(screenact, "available", return_value=(True, "")):
            res2 = screenact.drag(a, b)
            self.assertFalse(res2.ok)
            mock_pag.mouseUp.assert_called_once_with(button="left")

    def test_f04_value_property_excluded_from_bulk_uia_cache(self):
        self.assertNotIn(screenview._PROP_VALUE_VALUE, screenview._CACHE_PROPS)


if __name__ == "__main__":
    unittest.main()
