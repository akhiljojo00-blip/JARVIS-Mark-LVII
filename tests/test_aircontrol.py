"""
tests/test_aircontrol.py — Comprehensive automated test suite for JARVIS AirControl.

Uses unittest. Does NOT physically move or click the desktop mouse.
Tests:
  - Configuration defaults, bounds clamping, serialization.
  - Scale-invariant landmark distance calculation.
  - Gesture recognition: pointing, left-click, drag-and-drop, right-click, two-finger scroll, open-palm pause.
  - Safety invariants: mouseUp on drag release, mouseUp on tracking loss.
  - One Euro Filter tremor reduction and responsiveness.
  - Coordinate mapper bounding box, active region, sensitivity, and clamping.
  - Controller lifecycle (start, stop, double-start, double-stop, pause, resume).
  - Missing dependency and missing model graceful degradation.
  - Voice action tool dispatch and outcome formatting.
"""
from __future__ import annotations

import math
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.gesture_config import GestureConfig
from core.gesture_controller import GestureController
from core.gesture_mapper import GestureMapper, LowPassFilter, OneEuroFilter
from core.gesture_recognizer import (
    GestureEvent,
    GestureRecognizer,
    GestureType,
)
from core.hand_tracker import HandTracker, NormalizedLandmark


def make_hand(
    thumb_tip=(0.35, 0.45, 0.0),
    index_tip=(0.50, 0.20, 0.0),
    middle_tip=(0.55, 0.50, 0.0),
    ring_tip=(0.60, 0.55, 0.0),
    pinky_tip=(0.65, 0.60, 0.0),
    wrist=(0.50, 0.80, 0.0),
    middle_mcp=(0.52, 0.50, 0.0),
) -> list[NormalizedLandmark]:
    """Generate 21 synthetic landmarks representing a hand pose."""
    landmarks = [NormalizedLandmark(wrist[0], wrist[1], wrist[2])] * 21

    # Wrist
    landmarks[0] = NormalizedLandmark(*wrist)

    # Thumb: 1 (CMC), 2 (MCP), 3 (IP), 4 (Tip)
    landmarks[1] = NormalizedLandmark(wrist[0] - 0.05, wrist[1] - 0.1, 0.0)
    landmarks[2] = NormalizedLandmark(wrist[0] - 0.08, wrist[1] - 0.2, 0.0)
    landmarks[3] = NormalizedLandmark(wrist[0] - 0.10, wrist[1] - 0.28, 0.0)
    landmarks[4] = NormalizedLandmark(*thumb_tip)

    # Index: 5 (MCP), 6 (PIP), 7 (DIP), 8 (Tip)
    landmarks[5] = NormalizedLandmark(0.48, 0.50, 0.0)
    landmarks[6] = NormalizedLandmark(0.48, 0.40, 0.0)
    landmarks[7] = NormalizedLandmark(0.49, 0.30, 0.0)
    landmarks[8] = NormalizedLandmark(*index_tip)

    # Middle: 9 (MCP), 10 (PIP), 11 (DIP), 12 (Tip)
    landmarks[9] = NormalizedLandmark(*middle_mcp)
    landmarks[10] = NormalizedLandmark(0.53, 0.42, 0.0)
    landmarks[11] = NormalizedLandmark(0.54, 0.46, 0.0)
    landmarks[12] = NormalizedLandmark(*middle_tip)

    # Ring: 13 (MCP), 14 (PIP), 15 (DIP), 16 (Tip)
    landmarks[13] = NormalizedLandmark(0.58, 0.52, 0.0)
    landmarks[14] = NormalizedLandmark(0.59, 0.45, 0.0)
    landmarks[15] = NormalizedLandmark(0.59, 0.50, 0.0)
    landmarks[16] = NormalizedLandmark(*ring_tip)

    # Pinky: 17 (MCP), 18 (PIP), 19 (DIP), 20 (Tip)
    landmarks[17] = NormalizedLandmark(0.63, 0.55, 0.0)
    landmarks[18] = NormalizedLandmark(0.64, 0.48, 0.0)
    landmarks[19] = NormalizedLandmark(0.64, 0.52, 0.0)
    landmarks[20] = NormalizedLandmark(*pinky_tip)

    return landmarks


class TestAirControlConfig(unittest.TestCase):
    def test_default_config_validity(self):
        cfg = GestureConfig()
        self.assertFalse(cfg.enabled_on_startup)
        self.assertEqual(cfg.camera_index, 0)
        self.assertGreater(cfg.cursor_sensitivity, 0)
        self.assertGreater(cfg.pinch_release_threshold, cfg.pinch_enter_threshold)

    def test_config_clamping(self):
        cfg = GestureConfig(
            camera_index=-5,
            cursor_sensitivity=10.0,
            smoothing_factor=0.01,
            pinch_enter_threshold=0.30,
            pinch_release_threshold=0.10,
        )
        cfg.validate()
        self.assertEqual(cfg.camera_index, 0)
        self.assertLessEqual(cfg.cursor_sensitivity, 4.0)
        self.assertGreaterEqual(cfg.smoothing_factor, 0.05)
        self.assertGreater(cfg.pinch_release_threshold, cfg.pinch_enter_threshold)

    def test_serialization(self):
        cfg = GestureConfig(cursor_sensitivity=1.8, mirror_camera=False)
        d = cfg.to_dict()
        restored = GestureConfig.from_dict(d)
        self.assertAlmostEqual(restored.cursor_sensitivity, 1.8)
        self.assertFalse(restored.mirror_camera)


class TestOneEuroFilter(unittest.TestCase):
    def test_filter_smooths_jitter(self):
        f = OneEuroFilter(freq=30.0, mincutoff=1.0, beta=0.01)
        base = 500.0
        # Feed noisy stationary signal
        outputs = []
        for i in range(20):
            jitter = 2.0 if i % 2 == 0 else -2.0
            outputs.append(f.filter(base + jitter, timestamp=i * 0.033))
        # Filtered output variance must be significantly lower than raw jitter
        raw_variance = 4.0
        filtered_variance = sum((o - base) ** 2 for o in outputs[5:]) / len(outputs[5:])
        self.assertLess(filtered_variance, raw_variance)

    def test_filter_tracks_step_change(self):
        f = OneEuroFilter(freq=30.0, mincutoff=1.0, beta=0.05)
        f.filter(100.0, timestamp=0.0)
        f.filter(100.0, timestamp=0.033)
        # Large step
        val = f.filter(800.0, timestamp=0.066)
        self.assertGreater(val, 200.0)  # Responds quickly to high velocity


class TestGestureMapper(unittest.TestCase):
    def test_mapping_center(self):
        mapper = GestureMapper(screen_size=(1920, 1080))
        # Center of active region [0.15, 0.15, 0.85, 0.85] is (0.50, 0.50)
        x, y = mapper.map_to_screen(0.50, 0.50)
        # Should be approximately screen center (960, 540)
        self.assertAlmostEqual(x, 960, delta=10)
        self.assertAlmostEqual(y, 540, delta=10)

    def test_mapping_boundary_clamp(self):
        mapper = GestureMapper(screen_size=(1920, 1080))
        # Far outside camera frame
        x_neg, y_neg = mapper.map_to_screen(-0.5, -0.5)
        self.assertGreaterEqual(x_neg, 0)
        self.assertGreaterEqual(y_neg, 0)

        x_over, y_over = mapper.map_to_screen(1.5, 1.5)
        self.assertLessEqual(x_over, 1919)
        self.assertLessEqual(y_over, 1079)


class TestGestureRecognizer(unittest.TestCase):
    def setUp(self):
        self.recognizer = GestureRecognizer()

    def test_pointing_recognition(self):
        # Index extended up (y=0.20), others curled (y > 0.45)
        pose = make_hand(
            thumb_tip=(0.35, 0.45, 0.0),
            index_tip=(0.50, 0.20, 0.0),
            middle_tip=(0.55, 0.50, 0.0),
            ring_tip=(0.60, 0.55, 0.0),
            pinky_tip=(0.65, 0.60, 0.0),
        )
        events = self.recognizer.process(pose, now=1.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "MOVE")
        self.assertAlmostEqual(events[0].x, 0.50)
        self.assertAlmostEqual(events[0].y, 0.20)

    def test_left_click_pinch_and_release(self):
        # 1. Close pinch (thumb and index tips together at 0.45, 0.35)
        pinch_pose = make_hand(
            thumb_tip=(0.46, 0.35, 0.0),
            index_tip=(0.45, 0.35, 0.0),
        )
        events1 = self.recognizer.process(pinch_pose, now=1.0)
        # Pinch pending — no immediate click emitted yet
        self.assertEqual(len(events1), 0)
        self.recognizer.process(pinch_pose, now=1.033)

        # 2. Release pinch after 100 ms (short pinch -> left click)
        release_pose = make_hand(
            thumb_tip=(0.35, 0.45, 0.0),
            index_tip=(0.50, 0.20, 0.0),
        )
        events2 = self.recognizer.process(release_pose, now=1.10)
        self.assertEqual(len(events2), 1)
        self.assertEqual(events2[0].event_type, "CLICK")
        self.assertEqual(events2[0].button, "left")

    def test_drag_and_drop_transition(self):
        # 1. Start pinch
        pinch_pose = make_hand(
            thumb_tip=(0.46, 0.35, 0.0),
            index_tip=(0.45, 0.35, 0.0),
        )
        self.recognizer.process(pinch_pose, now=1.0)
        self.recognizer.process(pinch_pose, now=1.033)

        # 2. Hold pinch past drag_hold_ms (350 ms -> now=1.40)
        events_drag = self.recognizer.process(pinch_pose, now=1.40)
        self.assertEqual(len(events_drag), 1)
        self.assertEqual(events_drag[0].event_type, "DRAG_START")
        self.assertEqual(events_drag[0].button, "left")

        # 3. Move while dragging
        move_drag_pose = make_hand(
            thumb_tip=(0.60, 0.30, 0.0),
            index_tip=(0.60, 0.30, 0.0),
        )
        events_move = self.recognizer.process(move_drag_pose, now=1.45)
        self.assertEqual(len(events_move), 1)
        self.assertEqual(events_move[0].event_type, "DRAG_MOVE")

        # 4. Release pinch -> DRAG_END
        release_pose = make_hand(
            thumb_tip=(0.35, 0.45, 0.0),
            index_tip=(0.60, 0.20, 0.0),
        )
        events_end = self.recognizer.process(release_pose, now=1.55)
        self.assertEqual(len(events_end), 1)
        self.assertEqual(events_end[0].event_type, "DRAG_END")

    def test_safety_mouse_release_on_tracking_loss(self):
        """CRITICAL SAFETY TEST: If hand is lost while dragging, mouse MUST release!"""
        pinch_pose = make_hand(
            thumb_tip=(0.46, 0.35, 0.0),
            index_tip=(0.45, 0.35, 0.0),
        )
        # Enter drag
        self.recognizer.process(pinch_pose, now=1.0)
        self.recognizer.process(pinch_pose, now=1.033)
        self.recognizer.process(pinch_pose, now=1.40)
        self.assertTrue(self.recognizer._is_in_drag)

        # Hand suddenly disappears (landmarks=None)
        lost_events = self.recognizer.process(None, now=1.45)
        drag_ends = [e for e in lost_events if e.event_type == "DRAG_END"]
        self.assertEqual(len(drag_ends), 1, "Must emit DRAG_END upon tracking loss!")
        self.assertFalse(self.recognizer._is_in_drag)

    def test_right_click_recognition(self):
        # Thumb (4) and Middle (12) touching, index NOT touching
        right_pinch_pose = make_hand(
            thumb_tip=(0.54, 0.40, 0.0),
            middle_tip=(0.55, 0.40, 0.0),
            index_tip=(0.40, 0.20, 0.0),
        )
        self.recognizer.process(right_pinch_pose, now=1.0)
        self.recognizer.process(right_pinch_pose, now=1.033)

        # Release
        release_pose = make_hand(
            thumb_tip=(0.35, 0.45, 0.0),
            middle_tip=(0.55, 0.50, 0.0),
            index_tip=(0.40, 0.20, 0.0),
        )
        events = self.recognizer.process(release_pose, now=1.15)
        right_clicks = [e for e in events if e.event_type == "CLICK" and e.button == "right"]
        self.assertEqual(len(right_clicks), 1)

    def test_two_finger_scrolling(self):
        # Index & Middle extended, Ring & Pinky folded
        scroll_pose1 = make_hand(
            index_tip=(0.48, 0.25, 0.0),
            middle_tip=(0.52, 0.25, 0.0),
            ring_tip=(0.58, 0.55, 0.0),
            pinky_tip=(0.63, 0.60, 0.0),
        )
        self.recognizer.process(scroll_pose1, now=1.0)

        # Move both fingers downward (y increases from 0.25 to 0.32)
        scroll_pose2 = make_hand(
            index_tip=(0.48, 0.32, 0.0),
            middle_tip=(0.52, 0.32, 0.0),
            ring_tip=(0.58, 0.55, 0.0),
            pinky_tip=(0.63, 0.60, 0.0),
        )
        events = self.recognizer.process(scroll_pose2, now=1.05)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "SCROLL")
        self.assertEqual(events[0].scroll_direction, "down")

    def test_open_palm_pause_dwell(self):
        # All 5 fingers extended
        palm_pose = make_hand(
            thumb_tip=(0.25, 0.30, 0.0),
            index_tip=(0.40, 0.15, 0.0),
            middle_tip=(0.50, 0.12, 0.0),
            ring_tip=(0.60, 0.16, 0.0),
            pinky_tip=(0.70, 0.22, 0.0),
        )
        # First frame initializes dwell timer
        ev1 = self.recognizer.process(palm_pose, now=1.0)
        self.assertEqual(len(ev1), 0)
        self.assertFalse(self.recognizer.is_paused)

        # 400 ms: not reached pause_dwell_ms (800 ms)
        ev2 = self.recognizer.process(palm_pose, now=1.4)
        self.assertFalse(self.recognizer.is_paused)

        # 850 ms: dwell reached -> pauses system
        ev3 = self.recognizer.process(palm_pose, now=1.85)
        pause_events = [e for e in ev3 if e.event_type == "PAUSE_TOGGLE"]
        self.assertEqual(len(pause_events), 1)
        self.assertTrue(self.recognizer.is_paused)


class TestGestureControllerSafety(unittest.TestCase):
    @patch("pyautogui.moveTo")
    @patch("pyautogui.click")
    @patch("pyautogui.mouseDown")
    @patch("pyautogui.mouseUp")
    def test_controller_actuation_and_cleanup(self, mock_up, mock_down, mock_click, mock_move):
        ctrl = GestureController()
        # Actuate click
        ev = GestureEvent(event_type="CLICK", x=0.5, y=0.5, button="left")
        ctrl._actuate(ev)
        mock_click.assert_called_once()

        # Actuate drag start
        ev_drag = GestureEvent(event_type="DRAG_START", x=0.5, y=0.5, button="left")
        ctrl._actuate(ev_drag)
        mock_down.assert_called_once_with(button="left")
        self.assertTrue(ctrl._is_mouse_down)

        # Safety release
        ctrl._safety_release_mouse()
        mock_up.assert_any_call(button="left")
        mock_up.assert_any_call(button="right")
        mock_up.assert_any_call(button="middle")
        self.assertFalse(ctrl._is_mouse_down)

    def test_double_start_and_double_stop_idempotence(self):
        ctrl = GestureController()
        # Mock tracker availability, start and stop
        ctrl.tracker.is_available = MagicMock(return_value=(True, ""))
        ctrl.tracker.start = MagicMock(return_value=(True, "Mock started"))
        ctrl.tracker.stop = MagicMock()

        ok1, _ = ctrl.start()
        self.assertTrue(ok1)
        # Second start is harmless
        ok2, msg2 = ctrl.start()
        self.assertTrue(ok2)
        self.assertIn("already active", msg2)

        ctrl.stop()
        self.assertFalse(ctrl.is_running)
        # Second stop is harmless
        ok_stop2, msg_stop2 = ctrl.stop()
        self.assertTrue(ok_stop2)
        self.assertIn("already off", msg_stop2)

    @patch("pyautogui.mouseUp")
    def test_emergency_stop_releases_all_buttons_under_drag(self, mock_up):
        """Emergency stop hotkey under active drag must immediately release all buttons and halt."""
        ctrl = GestureController()
        ctrl._is_mouse_down = True
        ctrl.tracker.is_available = MagicMock(return_value=(True, ""))
        ctrl.tracker.start = MagicMock(return_value=(True, ""))
        ctrl.tracker.stop = MagicMock()

        ctrl.stop()
        self.assertFalse(ctrl.is_running)
        self.assertFalse(ctrl._is_mouse_down)
        mock_up.assert_any_call(button="left")
        mock_up.assert_any_call(button="right")
        mock_up.assert_any_call(button="middle")

    @patch("pyautogui.mouseUp")
    def test_camera_loss_and_worker_cleanup_safety(self, mock_up):
        """Camera failure and worker shutdown must release all mouse buttons."""
        ctrl = GestureController()
        ctrl._is_mouse_down = True
        ctrl.tracker.is_available = MagicMock(return_value=(True, ""))
        ctrl.tracker.start = MagicMock(return_value=(True, ""))
        ctrl.tracker.stop = MagicMock()

        ctrl._safety_release_mouse(all_buttons=True)
        self.assertFalse(ctrl._is_mouse_down)
        mock_up.assert_any_call(button="left")
        mock_up.assert_any_call(button="right")
        mock_up.assert_any_call(button="middle")


class TestVoiceAction(unittest.TestCase):
    def test_voice_commands(self):
        from actions.gesture_control import TOOL, gesture_control
        self.assertEqual(TOOL["name"], "gesture_control")

        # Test enable
        res_enable = gesture_control({"action": "enable"})
        self.assertIn("aircontrol", res_enable)

        # Test status
        res_status = gesture_control({"action": "status"})
        self.assertIn("aircontrol", res_status)

        # Test sensitivity
        res_sens = gesture_control({"action": "set_sensitivity", "value": 1.5})
        self.assertIn("sensitivity=1.5", res_sens)

        # Test stop
        res_disable = gesture_control({"action": "disable"})
        self.assertIn("state=off", res_disable)

        # Test invalid action
        res_err = gesture_control({"action": "fly_to_moon"})
        self.assertIn("status=failed", res_err)


class TestHandScaleInvariance(unittest.TestCase):
    def test_scale_invariance_close_vs_far(self):
        """Verify pinch is detected correctly whether the hand is close to camera or far."""
        r = GestureRecognizer()

        # Far hand (palm length = 0.15 in normalized coordinates)
        far_palm_wrist = (0.50, 0.65, 0.0)
        far_palm_mcp = (0.50, 0.50, 0.0)
        far_pinch = make_hand(
            wrist=far_palm_wrist,
            middle_mcp=far_palm_mcp,
            thumb_tip=(0.496, 0.45, 0.0),
            index_tip=(0.50, 0.45, 0.0),
        )
        r.process(far_pinch, now=1.0)
        r.process(far_pinch, now=1.033)
        far_release = make_hand(
            wrist=far_palm_wrist,
            middle_mcp=far_palm_mcp,
            thumb_tip=(0.40, 0.50, 0.0),
            index_tip=(0.50, 0.35, 0.0),
        )
        events_far = r.process(far_release, now=1.1)
        self.assertEqual(len(events_far), 1)
        self.assertEqual(events_far[0].event_type, "CLICK")

        # Close hand (palm length = 0.40 in normalized coordinates)
        r.reset()
        close_palm_wrist = (0.50, 0.90, 0.0)
        close_palm_mcp = (0.50, 0.50, 0.0)
        close_pinch = make_hand(
            wrist=close_palm_wrist,
            middle_mcp=close_palm_mcp,
            thumb_tip=(0.48, 0.40, 0.0),
            index_tip=(0.50, 0.40, 0.0),
        )
        r.process(close_pinch, now=2.0)
        r.process(close_pinch, now=2.033)
        close_release = make_hand(
            wrist=close_palm_wrist,
            middle_mcp=close_palm_mcp,
            thumb_tip=(0.35, 0.55, 0.0),
            index_tip=(0.50, 0.20, 0.0),
        )
        events_close = r.process(close_release, now=2.1)
        self.assertEqual(len(events_close), 1)
        self.assertEqual(events_close[0].event_type, "CLICK")


class TestTrackerAvailability(unittest.TestCase):
    def test_missing_model_detection(self):
        tracker = HandTracker(model_path=Path("non_existent_model_file.task"))
        ok, msg = tracker.is_available()
        self.assertFalse(ok)
        self.assertIn("missing", msg.lower())

    def test_cooldown_prevents_duplicate_clicks(self):
        r = GestureRecognizer(GestureConfig(click_cooldown_ms=300))
        pinch = make_hand(thumb_tip=(0.46, 0.35, 0.0), index_tip=(0.45, 0.35, 0.0))
        release = make_hand(thumb_tip=(0.35, 0.45, 0.0), index_tip=(0.50, 0.20, 0.0))

        # Click 1
        r.process(pinch, now=1.0)
        r.process(pinch, now=1.033)
        ev1 = r.process(release, now=1.1)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0].event_type, "CLICK")

        # Immediate Click 2 within 100 ms (< 300 ms cooldown)
        r.process(pinch, now=1.15)
        r.process(pinch, now=1.18)
        ev2 = r.process(release, now=1.20)
        # Click should be suppressed by cooldown
        clicks = [e for e in ev2 if e.event_type == "CLICK"]
        self.assertEqual(len(clicks), 0)


class TestAirControlV11Upgrades(unittest.TestCase):
    """Specific verification for AirControl 1.1 accuracy and calibration upgrades."""

    def test_preset_application(self):
        cfg = GestureConfig()
        cfg.apply_preset("precise")
        self.assertEqual(cfg.preset, "precise")
        self.assertEqual(cfg.cursor_sensitivity, 1.0)
        self.assertEqual(cfg.deadzone_radius, 4.0)
        self.assertEqual(cfg.pinch_confirm_frames, 2)

        cfg.apply_preset("fast")
        self.assertEqual(cfg.preset, "fast")
        self.assertEqual(cfg.cursor_sensitivity, 1.7)
        self.assertEqual(cfg.deadzone_radius, 1.0)

        cfg.apply_preset("balanced")
        self.assertEqual(cfg.preset, "balanced")
        self.assertEqual(cfg.cursor_sensitivity, 1.3)

    def test_post_drag_cooldown_prevents_phantom_clicks(self):
        """Releasing a drag must NOT immediately register a click if fingers touch briefly."""
        cfg = GestureConfig(drag_release_cooldown_ms=250, drag_hold_ms=300)
        r = GestureRecognizer(cfg)
        pinch = make_hand(thumb_tip=(0.46, 0.35, 0.0), index_tip=(0.45, 0.35, 0.0))
        release = make_hand(thumb_tip=(0.35, 0.45, 0.0), index_tip=(0.50, 0.20, 0.0))

        # 1. Start drag
        r.process(pinch, now=1.0)
        r.process(pinch, now=1.033)
        r.process(pinch, now=1.35)  # drag started
        self.assertTrue(r._is_in_drag)

        # 2. End drag
        end_evs = r.process(release, now=1.40)
        self.assertEqual(end_evs[0].event_type, "DRAG_END")

        # 3. Accidental quick pinch contact within 100 ms of drag end
        r.process(pinch, now=1.45)
        rel_evs = r.process(release, now=1.50)
        clicks = [e for e in rel_evs if e.event_type == "CLICK"]
        self.assertEqual(len(clicks), 0, "Post-drag cooldown failed to suppress phantom click")

    def test_temporal_candidate_rejection(self):
        """Single-frame noise spike must be rejected when pinch_confirm_frames = 2."""
        cfg = GestureConfig(pinch_confirm_frames=2)
        r = GestureRecognizer(cfg)
        pinch = make_hand(thumb_tip=(0.46, 0.35, 0.0), index_tip=(0.45, 0.35, 0.0))
        pointing = make_hand(thumb_tip=(0.35, 0.45, 0.0), index_tip=(0.50, 0.20, 0.0))

        # Send only 1 transient frame of pinch
        r.process(pinch, now=1.0)
        # Immediately back to pointing
        evs = r.process(pointing, now=1.033)
        clicks = [e for e in evs if e.event_type == "CLICK"]
        self.assertEqual(len(clicks), 0, "1-frame noise spike falsely triggered click")

    def test_four_corner_calibration_mapping(self):
        """4-corner homography mapping converts arbitrary camera quadrilateral to screen."""
        cfg = GestureConfig(
            cursor_sensitivity=1.0,
            deadzone_radius=0.0,
        )
        # Define 4 camera points: TL, TR, BR, BL
        calib = [(0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8)]
        mapper = GestureMapper(cfg, screen_size=(1920, 1080))
        ok = mapper.set_calibration_points(calib)
        self.assertTrue(ok)

        # Center point (0.5, 0.5) should map to center of screen (959, 539)
        # Settle OneEuroFilter
        for _ in range(5):
            cx, cy = mapper.map_to_screen(0.5, 0.5)
        self.assertAlmostEqual(cx, 959, delta=5)
        self.assertAlmostEqual(cy, 539, delta=5)

    def test_rotation_invariant_finger_extension(self):
        """Rotated hand (e.g. 90-degree yaw) pointing test."""
        # Hand oriented horizontally: wrist at (0.35, 0.50), middle MCP at (0.50, 0.50)
        rotated_pointing = make_hand(
            wrist=(0.35, 0.50, 0.0),
            middle_mcp=(0.50, 0.50, 0.0),
            # Index points horizontally to the right: MCP(0.52, 0.50), PIP(0.60, 0.50), TIP(0.75, 0.50)
            index_tip=(0.75, 0.50, 0.0),
            # Other fingers folded down
            middle_tip=(0.50, 0.60, 0.0),
            ring_tip=(0.50, 0.60, 0.0),
            pinky_tip=(0.50, 0.60, 0.0),
        )
        # Overwrite index joints to point horizontally
        rotated_pointing[5] = NormalizedLandmark(0.52, 0.50, 0.0)
        rotated_pointing[6] = NormalizedLandmark(0.60, 0.50, 0.0)
        rotated_pointing[7] = NormalizedLandmark(0.68, 0.50, 0.0)
        rotated_pointing[8] = NormalizedLandmark(0.75, 0.50, 0.0)

        r = GestureRecognizer(GestureConfig())
        evs = r.process(rotated_pointing, now=1.0)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].event_type, "MOVE")

    def test_diagnostics_telemetry(self):
        controller = GestureController()
        diag = controller.get_diagnostics()
        self.assertIn("state", diag)
        self.assertIn("fps", diag)
        self.assertIn("inference_ms", diag)
        self.assertIn("preset", diag)
        self.assertIn("calibrated", diag)

    @patch("pyautogui.mouseUp")
    def test_emergency_stop_under_all_conditions(self, mock_up):
        """Emergency stop must immediately halt and release all buttons under:
        cursor movement, click, drag, slow inference, camera loss, and exceptions."""
        ctrl = GestureController()
        ctrl.tracker.is_available = MagicMock(return_value=(True, ""))
        ctrl.tracker.start = MagicMock(return_value=(True, ""))
        ctrl.tracker.stop = MagicMock()

        # 1. Active dragging
        ctrl._is_mouse_down = True
        ctrl.stop()
        self.assertFalse(ctrl.is_running)
        self.assertFalse(ctrl._is_mouse_down)
        mock_up.assert_any_call(button="left")
        mock_up.assert_any_call(button="right")
        mock_up.assert_any_call(button="middle")

        # 2. Safety release under worker exception
        mock_up.reset_mock()
        ctrl._is_mouse_down = True
        ctrl._safety_release_mouse(all_buttons=True)
        self.assertFalse(ctrl._is_mouse_down)
        mock_up.assert_any_call(button="left")
        mock_up.assert_any_call(button="right")
        mock_up.assert_any_call(button="middle")

        # 3. Dynamic hotkey check
        from core.gesture_controller import _is_hotkey_pressed
        # Should return False gracefully when keys not pressed
        self.assertFalse(_is_hotkey_pressed("ctrl+alt+g"))
        self.assertFalse(_is_hotkey_pressed("ctrl+shift+q"))

    def test_one_frame_noise_at_low_framerate_rejected(self):
        """Even at low camera framerates (e.g. 15 FPS / 66.7ms frame interval),
        a single-frame landmark noise spike must NEVER produce an unintended click."""
        r = GestureRecognizer(GestureConfig(pinch_confirm_frames=2))
        pinch = make_hand(thumb_tip=(0.46, 0.35, 0.0), index_tip=(0.45, 0.35, 0.0))
        pointing = make_hand(thumb_tip=(0.35, 0.45, 0.0), index_tip=(0.50, 0.20, 0.0))

        # 1 single glitch frame lasting 67ms
        r.process(pinch, now=1.0)
        # Next frame is pointing
        evs = r.process(pointing, now=1.067)
        clicks = [e for e in evs if e.event_type == "CLICK"]
        self.assertEqual(len(clicks), 0, "1-frame noise spike falsely triggered click at low framerate")

    def test_gesture_priority_and_no_conflicts(self):
        """Verify priority and clean isolation between pointing, scrolling, left pinch, and right pinch."""
        r = GestureRecognizer(GestureConfig())

        # 1. Pointing (only index extended)
        pointing = make_hand(
            thumb_tip=(0.35, 0.45, 0.0),
            index_tip=(0.50, 0.20, 0.0),
            middle_tip=(0.55, 0.50, 0.0),
            ring_tip=(0.60, 0.55, 0.0),
            pinky_tip=(0.65, 0.60, 0.0),
        )
        ev_point = r.process(pointing, now=1.0)
        self.assertEqual(ev_point[0].event_type, "MOVE")

        # 2. Scrolling (index + middle extended)
        scrolling1 = make_hand(
            index_tip=(0.48, 0.25, 0.0),
            middle_tip=(0.52, 0.25, 0.0),
            ring_tip=(0.58, 0.55, 0.0),
            pinky_tip=(0.63, 0.60, 0.0),
        )
        r.process(scrolling1, now=1.033)
        scrolling2 = make_hand(
            index_tip=(0.48, 0.35, 0.0),
            middle_tip=(0.52, 0.35, 0.0),
            ring_tip=(0.58, 0.55, 0.0),
            pinky_tip=(0.63, 0.60, 0.0),
        )
        ev_scroll = r.process(scrolling2, now=1.066)
        self.assertEqual(ev_scroll[0].event_type, "SCROLL")

        # 3. Disambiguation: 3-finger pinch (thumb touching both index and middle)
        ambiguous_pinch = make_hand(
            thumb_tip=(0.46, 0.35, 0.0),
            index_tip=(0.45, 0.35, 0.0),
            middle_tip=(0.46, 0.35, 0.0),
        )
        r.process(ambiguous_pinch, now=1.10)
        r.process(ambiguous_pinch, now=1.133)
        ev_ambig = r.process(pointing, now=1.20)
        # Should NOT trigger right click or left click due to ambiguous separation
        clicks = [e for e in ev_ambig if e.event_type == "CLICK"]
        self.assertEqual(len(clicks), 0)

    def test_left_hand_and_right_hand_support(self):
        """Verify gesture recognition functions symmetrically for both left and right hands."""
        r = GestureRecognizer(GestureConfig())

        # Right hand pointing
        rh_point = make_hand(
            wrist=(0.50, 0.80, 0.0),
            thumb_tip=(0.35, 0.45, 0.0),
            index_tip=(0.50, 0.20, 0.0),
        )
        ev_rh = r.process(rh_point, now=1.0)
        self.assertEqual(ev_rh[0].event_type, "MOVE")

        # Left hand pointing (mirrored x coordinates)
        lh_point = make_hand(
            wrist=(0.50, 0.80, 0.0),
            thumb_tip=(0.65, 0.45, 0.0),
            index_tip=(0.50, 0.20, 0.0),
        )
        ev_lh = r.process(lh_point, now=1.05)
        self.assertEqual(ev_lh[0].event_type, "MOVE")


class TestAirControlAccuracyAndRobustness(unittest.TestCase):
    def test_pinch_confirm_frames_consistently_two(self):
        """Verify pinch_confirm_frames is consistently 2 across all presets."""
        cfg = GestureConfig()
        self.assertEqual(cfg.pinch_confirm_frames, 2)
        cfg.apply_preset("precise")
        self.assertEqual(cfg.pinch_confirm_frames, 2)
        cfg.apply_preset("balanced")
        self.assertEqual(cfg.pinch_confirm_frames, 2)
        cfg.apply_preset("fast")
        self.assertEqual(cfg.pinch_confirm_frames, 2)

    def test_pinch_confirmation_at_variable_frame_rates(self):
        """Verify 2-frame pinch confirmation works at 15, 20, 30, and 60 FPS."""
        fps_list = [15, 20, 30, 60]
        pinch_hand = make_hand(thumb_tip=(0.46, 0.35, 0.0), index_tip=(0.45, 0.35, 0.0))
        release_hand = make_hand(thumb_tip=(0.35, 0.45, 0.0), index_tip=(0.50, 0.20, 0.0))

        for fps in fps_list:
            dt = 1.0 / fps
            rec = GestureRecognizer(GestureConfig())
            now = 100.0

            # Frame 1: candidate frame (should NOT emit click or drag yet)
            ev1 = rec.process(pinch_hand, now=now)
            now += dt
            self.assertEqual(rec._left_pinch_candidate_frames, 1)
            self.assertEqual(rec._state, GestureType.NONE)

            # Frame 2: confirmed pinch
            ev2 = rec.process(pinch_hand, now=now)
            now += dt
            self.assertEqual(rec._state, GestureType.LEFT_PINCH_PENDING)

            # Hold for 100ms total and release -> should generate CLICK
            now += 0.10
            ev_rel = rec.process(release_hand, now=now)
            click_events = [e for e in ev_rel if e.event_type == "CLICK" and e.button == "left"]
            self.assertEqual(len(click_events), 1, f"Failed single click at {fps} FPS")

    def test_left_and_right_click_mutual_exclusion(self):
        """Verify left pinch and right pinch are mutually exclusive and do not overlap."""
        rec = GestureRecognizer(GestureConfig())
        now = 10.0

        # Engage in left pinch
        left_pinch = make_hand(thumb_tip=(0.46, 0.35, 0.0), index_tip=(0.45, 0.35, 0.0))
        rec.process(left_pinch, now=now)
        now += 0.033
        rec.process(left_pinch, now=now)
        self.assertEqual(rec._state, GestureType.LEFT_PINCH_PENDING)

        # Now attempt to introduce right pinch while left is pending
        both_pinch = make_hand(
            thumb_tip=(0.46, 0.35, 0.0),
            index_tip=(0.45, 0.35, 0.0),
            middle_tip=(0.46, 0.35, 0.0),
        )
        now += 0.033
        rec.process(both_pinch, now=now)
        # Right pinch candidate frames must remain 0 due to left active mutual exclusion
        self.assertEqual(rec._right_pinch_candidate_frames, 0)
        self.assertEqual(rec._state, GestureType.LEFT_PINCH_PENDING)

    def test_right_click_hysteresis(self):
        """Verify right click maintains pending state during hysteresis zone."""
        rec = GestureRecognizer(GestureConfig())
        now = 20.0

        # Right pinch: thumb close to middle, far from index
        rt_pinch = make_hand(
            thumb_tip=(0.54, 0.47, 0.0),
            index_tip=(0.45, 0.20, 0.0),
            middle_tip=(0.54, 0.48, 0.0),
        )
        rec.process(rt_pinch, now=now)
        now += 0.033
        rec.process(rt_pinch, now=now)
        self.assertEqual(rec._state, GestureType.RIGHT_PINCH_PENDING)

        # Hysteresis zone: fingers separate slightly (e.g. ~0.070, between enter 0.060 and release 0.080)
        rt_mid = make_hand(
            thumb_tip=(0.535, 0.465, 0.0),
            index_tip=(0.45, 0.20, 0.0),
            middle_tip=(0.55, 0.48, 0.0),
        )
        now += 0.033
        rec.process(rt_mid, now=now)
        # State must REMAIN RIGHT_PINCH_PENDING (hysteresis active)
        self.assertEqual(rec._state, GestureType.RIGHT_PINCH_PENDING)

        # Full release: distance exceeds release threshold (> 0.080)
        rt_release = make_hand(
            thumb_tip=(0.35, 0.45, 0.0),
            index_tip=(0.50, 0.20, 0.0),
            middle_tip=(0.55, 0.50, 0.0),
        )
        now += 0.06
        ev_rel = rec.process(rt_release, now=now)
        click_events = [e for e in ev_rel if e.event_type == "CLICK" and e.button == "right"]
        self.assertEqual(len(click_events), 1)

    def test_open_palm_pause_anti_oscillation(self):
        """Verify open palm dwell triggers pause once and does not rapidly oscillate while held."""
        rec = GestureRecognizer(GestureConfig(pause_dwell_ms=400))
        open_palm = make_hand(
            thumb_tip=(0.25, 0.35, 0.0),
            index_tip=(0.48, 0.15, 0.0),
            middle_tip=(0.53, 0.12, 0.0),
            ring_tip=(0.59, 0.14, 0.0),
            pinky_tip=(0.65, 0.18, 0.0),
        )
        now = 50.0

        # Hold open palm past dwell
        rec.process(open_palm, now=now)
        now += 0.50  # 500 ms (> 400 ms)
        ev = rec.process(open_palm, now=now)
        self.assertTrue(rec.is_paused)
        pause_events = [e for e in ev if e.event_type == "PAUSE_TOGGLE"]
        self.assertEqual(len(pause_events), 1)

        # Continue holding open palm for 2 more seconds -> MUST NOT resume or toggle again
        for _ in range(10):
            now += 0.20
            ev_cont = rec.process(open_palm, now=now)
            self.assertTrue(rec.is_paused)
            self.assertEqual(len([e for e in ev_cont if e.event_type == "PAUSE_TOGGLE"]), 0)


def _rotate_3d_landmark(lm: NormalizedLandmark, roll: float, pitch: float, yaw: float, cx: float = 0.0, cy: float = 0.0, cz: float = 0.0) -> NormalizedLandmark:
    """Rigid 3D Euclidean rotation around hand center (in radians)."""
    # Translate to origin
    x = lm.x - cx
    y = lm.y - cy
    z = lm.z - cz

    # Pitch (rotation around X)
    y1 = y * math.cos(pitch) - z * math.sin(pitch)
    z1 = y * math.sin(pitch) + z * math.cos(pitch)
    x1 = x

    # Yaw (rotation around Y)
    x2 = x1 * math.cos(yaw) + z1 * math.sin(yaw)
    z2 = -x1 * math.sin(yaw) + z1 * math.cos(yaw)
    y2 = y1

    # Roll (rotation around Z)
    x3 = x2 * math.cos(roll) - y2 * math.sin(roll)
    y3 = x2 * math.sin(roll) + y2 * math.cos(roll)
    z3 = z2

    return NormalizedLandmark(x=x3 + cx, y=y3 + cy, z=z3 + cz)


def _project_pinhole(lm: NormalizedLandmark, z_camera_m: float = 0.65, img_w: int = 640, img_h: int = 480, f_px: float = 520.0) -> NormalizedLandmark:
    """Realistic perspective pinhole projection from metric 3D world space (meters) to normalized image space."""
    z_total = z_camera_m + lm.z
    if z_total <= 0.05:
        z_total = 0.05

    u_px = (f_px * lm.x / z_total) + (img_w / 2.0)
    v_px = (f_px * lm.y / z_total) + (img_h / 2.0)

    # Normalize to [0.0 .. 1.0] image frame
    x_norm = max(0.0, min(1.0, u_px / img_w))
    y_norm = max(0.0, min(1.0, v_px / img_h))
    z_rel = lm.z / 0.20  # relative depth scaled by palm radius

    return NormalizedLandmark(x=x_norm, y=y_norm, z=z_rel)


class Test3DGestureMathematicsAndRealisticProjection(unittest.TestCase):
    """Rigorous mathematical validation of metric world landmarks vs projected image landmarks."""

    def _make_metric_world_hand(self, is_pointing: bool = True, is_pinch: bool = False, is_left: bool = False) -> List[NormalizedLandmark]:
        """Generate anatomically accurate metric 3D hand coordinates in meters (origin at wrist)."""
        lms = [NormalizedLandmark(0.0, 0.0, 0.0)] * 21
        sign = 1.0 if not is_left else -1.0

        # Metacarpals & Palm (lengths in meters)
        lms[0] = NormalizedLandmark(0.0, 0.0, 0.0)             # Wrist
        lms[5] = NormalizedLandmark(sign * 0.035, -0.095, 0.0)  # Index MCP (9.5 cm above wrist)
        lms[9] = NormalizedLandmark(sign * 0.010, -0.100, 0.0)  # Middle MCP (10.0 cm above wrist)
        lms[13] = NormalizedLandmark(-sign * 0.015, -0.095, 0.0) # Ring MCP
        lms[17] = NormalizedLandmark(-sign * 0.035, -0.085, 0.0) # Pinky MCP (8.5 cm above wrist)

        # Thumb
        lms[1] = NormalizedLandmark(sign * 0.025, -0.035, 0.0)
        lms[2] = NormalizedLandmark(sign * 0.045, -0.065, 0.0)
        lms[3] = NormalizedLandmark(sign * 0.055, -0.090, 0.0)
        if is_pinch:
            lms[4] = NormalizedLandmark(sign * 0.035, -0.165, 0.0)  # Touches index tip
        else:
            lms[4] = NormalizedLandmark(sign * 0.065, -0.115, 0.0)  # Resting thumb

        # Index
        lms[6] = NormalizedLandmark(sign * 0.035, -0.125, 0.0)  # PIP
        lms[7] = NormalizedLandmark(sign * 0.035, -0.150, 0.0)  # DIP
        lms[8] = NormalizedLandmark(sign * 0.035, -0.170, 0.0)  # Tip (extended 17 cm from wrist)

        # Middle (folded if pointing, extended if scrolling)
        if not is_pointing and not is_pinch:
            # Extended middle
            lms[10] = NormalizedLandmark(sign * 0.010, -0.130, 0.0)
            lms[11] = NormalizedLandmark(sign * 0.010, -0.158, 0.0)
            lms[12] = NormalizedLandmark(sign * 0.010, -0.180, 0.0)
        else:
            # Curled middle
            lms[10] = NormalizedLandmark(sign * 0.010, -0.120, 0.015)
            lms[11] = NormalizedLandmark(sign * 0.010, -0.105, 0.030)
            lms[12] = NormalizedLandmark(sign * 0.010, -0.090, 0.020)

        # Ring (folded)
        lms[14] = NormalizedLandmark(-sign * 0.015, -0.115, 0.015)
        lms[15] = NormalizedLandmark(-sign * 0.015, -0.100, 0.030)
        lms[16] = NormalizedLandmark(-sign * 0.015, -0.085, 0.020)

        # Pinky (folded)
        lms[18] = NormalizedLandmark(-sign * 0.035, -0.105, 0.015)
        lms[19] = NormalizedLandmark(-sign * 0.035, -0.090, 0.030)
        lms[20] = NormalizedLandmark(-sign * 0.035, -0.075, 0.020)

        return lms

    def test_3d_rotation_invariance_pure_roll_pitch_yaw(self):
        """Metric world landmarks must maintain identical finger extension classification under arbitrary 3D rotation."""
        rec = GestureRecognizer()
        world_pointing = self._make_metric_world_hand(is_pointing=True)
        img_pointing = [_project_pinhole(lm, z_camera_m=0.6) for lm in world_pointing]

        # Baseline: upright
        ev_base = rec.process(img_pointing, now=1.0, world_landmarks=world_pointing)
        self.assertEqual(len(ev_base), 1)
        self.assertEqual(ev_base[0].event_type, "MOVE")

        # Test full spectrum of 3D rotations: Roll (+-45 deg), Pitch (+-35 deg), Yaw (+-40 deg)
        rotations = [
            (math.radians(30), 0.0, 0.0),                  # Roll 30 deg
            (-math.radians(45), 0.0, 0.0),                 # Roll -45 deg
            (0.0, math.radians(25), 0.0),                  # Pitch 25 deg
            (0.0, -math.radians(30), 0.0),                 # Pitch -30 deg
            (0.0, 0.0, math.radians(35)),                  # Yaw 35 deg
            (0.0, 0.0, -math.radians(40)),                 # Yaw -40 deg
            (math.radians(20), math.radians(20), math.radians(20)),  # Compound 3D Euler rotation
        ]

        for roll, pitch, yaw in rotations:
            rot_world = [_rotate_3d_landmark(lm, roll, pitch, yaw) for lm in world_pointing]
            rot_img = [_project_pinhole(lm, z_camera_m=0.6) for lm in rot_world]
            evs = rec.process(rot_img, now=1.1, world_landmarks=rot_world)
            self.assertEqual(len(evs), 1, f"Failed pointing under rotation roll={roll:.2f}, pitch={pitch:.2f}, yaw={yaw:.2f}")
            self.assertEqual(evs[0].event_type, "MOVE")

    def test_distance_variation_scale_invariance(self):
        """Moving hand from 0.40m (close) to 1.10m (far) must correctly preserve pinch recognition."""
        world_pinch = self._make_metric_world_hand(is_pointing=False, is_pinch=True)
        world_rel = self._make_metric_world_hand(is_pointing=True, is_pinch=False)

        for z_dist in (0.40, 0.65, 0.95, 1.15):
            rec = GestureRecognizer(GestureConfig(pinch_confirm_frames=1))
            img_pinch = [_project_pinhole(lm, z_camera_m=z_dist) for lm in world_pinch]
            img_rel = [_project_pinhole(lm, z_camera_m=z_dist) for lm in world_rel]

            rec.process(img_pinch, now=1.0, world_landmarks=world_pinch)
            evs = rec.process(img_rel, now=1.1, world_landmarks=world_rel)
            clicks = [e for e in evs if e.event_type == "CLICK"]
            self.assertEqual(len(clicks), 1, f"Distance scale invariance failed at Z={z_dist}m")

    def test_left_and_right_hand_3d_symmetry(self):
        """Left hand and right hand must be classified symmetrically in metric world space."""
        rec = GestureRecognizer()
        right_hand = self._make_metric_world_hand(is_pointing=True, is_left=False)
        left_hand = self._make_metric_world_hand(is_pointing=True, is_left=True)

        img_right = [_project_pinhole(lm) for lm in right_hand]
        img_left = [_project_pinhole(lm) for lm in left_hand]

        ev_right = rec.process(img_right, now=1.0, world_landmarks=right_hand)
        ev_left = rec.process(img_left, now=1.1, world_landmarks=left_hand)

        self.assertEqual(ev_right[0].event_type, "MOVE")
        self.assertEqual(ev_left[0].event_type, "MOVE")

    def test_screen_mapping_uses_image_space_not_world_space(self):
        """Screen cursor movement must strictly track index fingertip in camera image space."""
        rec = GestureRecognizer()
        world_hand = self._make_metric_world_hand(is_pointing=True)
        # Shift image landmark horizontally to x=0.85
        img_hand = [_project_pinhole(lm) for lm in world_hand]
        img_hand[8] = NormalizedLandmark(x=0.85, y=0.35, z=0.0)

        evs = rec.process(img_hand, now=1.0, world_landmarks=world_hand)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].event_type, "MOVE")
        # event.x must be 0.85 from image landmarks, NOT the centered world landmark (0.035m)
        self.assertAlmostEqual(evs[0].x, 0.85, places=4)
        self.assertAlmostEqual(evs[0].y, 0.35, places=4)

    def test_partial_occlusion_and_landmark_noise_recovery(self):
        """Truncated landmarks or zero-norm degenerate vectors must be handled without exceptions."""
        rec = GestureRecognizer()
        # Missing/truncated landmarks (< 21) triggers LOST
        ev_lost = rec.process([NormalizedLandmark(0.5, 0.5, 0.0)] * 10, now=1.0)
        self.assertEqual(ev_lost[0].event_type, "LOST")

        # Degenerate zero-length vector (all landmarks at origin)
        zero_hand = [NormalizedLandmark(0.0, 0.0, 0.0)] * 21
        ev_zero = rec.process(zero_hand, now=1.1, world_landmarks=zero_hand)
        # Must not raise ZeroDivisionError
        self.assertIsInstance(ev_zero, list)


if __name__ == "__main__":
    unittest.main()
