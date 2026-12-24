"""
core/gesture_controller.py — Central AirControl orchestrator, worker thread, and safety boundary.

Features:
  1. Dedicated background worker thread — camera processing & inference NEVER touch the Qt main thread.
  2. Integration with core.screenact / pyautogui for cursor movement, clicking, dragging, and scrolling.
  3. Absolute safety guarantees:
     - Always issues mouseUp('left') upon tracking loss, pause, stop, exception, or shutdown.
     - Preserves PyAutoGUI failsafe (top-left mouse corner abort).
     - Protects assistant HUD from accidental click injection (_lands_on_self).
     - Global emergency hotkey hook (Ctrl+Alt+G).
     - atexit registration ensures camera hardware is always released.
  4. Thread-safe status notifications and throttled preview frame emissions for the PyQt6 UI.
"""
from __future__ import annotations

import atexit
import ctypes
import os
import platform
import threading
import time
from typing import Any, Callable, Optional, Tuple

import cv2
import pyautogui

from core import input_arbitrator
from core.gesture_config import GestureConfig, load_gesture_config, save_gesture_config
from core.gesture_mapper import GestureMapper
from core.gesture_recognizer import GestureEvent, GestureRecognizer, GestureType
from core.hand_tracker import HandTracker

_OS = platform.system()


_VK_NAMES: dict[str, int] = {
    "ctrl": 0x11, "control": 0x11,
    "alt": 0x12, "menu": 0x12,
    "shift": 0x10,
    "win": 0x5B, "windows": 0x5B,
    "esc": 0x1B, "escape": 0x1B,
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D, "return": 0x0D,
}


def _is_hotkey_pressed(chord: str = "ctrl+alt+g") -> bool:
    """Windows global hotkey check via GetAsyncKeyState without external libraries."""
    if _OS != "Windows":
        return False
    try:
        user32 = ctypes.windll.user32
        parts = [p.strip().lower() for p in chord.split("+") if p.strip()]
        if not parts:
            return False
        for part in parts:
            if part in _VK_NAMES:
                vk = _VK_NAMES[part]
            elif len(part) == 1 and part.isalnum():
                vk = ord(part.upper())
            elif part.startswith("f") and part[1:].isdigit():
                f_num = int(part[1:])
                if 1 <= f_num <= 12:
                    vk = 0x70 + (f_num - 1)
                else:
                    return False
            else:
                return False
            if not bool(user32.GetAsyncKeyState(vk) & 0x8000):
                return False
        return True
    except Exception:
        return False


class GestureController:
    """Master controller managing the AirControl background worker and desktop actuation."""

    def __init__(self, config: Optional[GestureConfig] = None):
        self.config = config or load_gesture_config()
        self.tracker = HandTracker(self.config)
        self.recognizer = GestureRecognizer(self.config)
        self.mapper = GestureMapper(self.config)

        self._lock = threading.Lock()
        self._worker_thread: Optional[threading.Thread] = None
        self._emergency_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._is_running = False
        self._is_mouse_down = False
        self._current_state = "OFF"

        # Listeners / callbacks for GUI updates
        self.on_state_change: Optional[Callable[[str], None]] = None
        self.on_preview_frame: Optional[Callable[[bytes], None]] = None
        self.on_gesture_event: Optional[Callable[[str], None]] = None

        # Diagnostics & Performance Tracking
        self._fps_measured: float = 0.0
        self._frame_count: int = 0
        self._last_fps_calc_time: float = time.perf_counter()
        self._last_inference_ms: float = 0.0
        self._last_landmarks_detected: bool = False
        self._last_gesture: str = "NONE"

        # Preview throttle (max ~20 FPS preview)
        self._last_preview_time = 0.0

        # Safety: auto cleanup at exit + yield cleanly when ULTRON preempts pointer
        input_arbitrator.register_yield_callback(
            input_arbitrator.OWNER_AIRCONTROL,
            lambda _new_owner: self._safety_release_mouse(all_buttons=True),
        )
        atexit.register(self.stop)

    @property
    def is_running(self) -> bool:
        return self._is_running

    @property
    def is_paused(self) -> bool:
        return self.recognizer.is_paused

    @property
    def current_state(self) -> str:
        return self._current_state

    def _set_state(self, state: str) -> None:
        self._current_state = state
        if self.on_state_change:
            try:
                self.on_state_change(state)
            except Exception as e:
                print(f"[AirControl] Callback error: {e}")

    def start(self) -> Tuple[bool, str]:
        """Start AirControl background processing. Idempotent and thread-safe."""
        with self._lock:
            if self._is_running:
                return True, "AirControl is already active"

            self._set_state("STARTING")

            # Verify availability
            ok, why = self.tracker.is_available()
            if not ok:
                self._set_state("UNAVAILABLE")
                return False, why

            # Start camera & detector
            ok, why = self.tracker.start()
            if not ok:
                self._set_state("CAMERA_ERROR")
                return False, why

            # Configure PyAutoGUI safety
            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = 0.0

            self._stop_event.clear()
            self.recognizer.reset()
            self.mapper.reset()
            self._is_mouse_down = False
            self._is_running = True

            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="AirControlWorker",
                daemon=True,
            )
            self._emergency_thread = threading.Thread(
                target=self._emergency_watcher_loop,
                name="AirControlEmergencyWatcher",
                daemon=True,
            )
            self._worker_thread.start()
            self._emergency_thread.start()
            self._set_state("ACTIVE")
            return True, "AirControl activated"

    def stop(self) -> Tuple[bool, str]:
        """Stop AirControl immediately and release all camera and mouse resources."""
        with self._lock:
            if not self._is_running:
                self._safety_release_mouse(all_buttons=True)
                return True, "AirControl is already off"

            self._is_running = False
            self._stop_event.set()

        # Release mouse immediately
        self._safety_release_mouse(all_buttons=True)

        # Wait for worker thread outside the lock
        if self._worker_thread and self._worker_thread.is_alive():
            if threading.current_thread() != self._worker_thread:
                self._worker_thread.join(timeout=1.5)

        if self._emergency_thread and self._emergency_thread.is_alive():
            if threading.current_thread() != self._emergency_thread:
                self._emergency_thread.join(timeout=0.5)

        with self._lock:
            self._worker_thread = None
            self._emergency_thread = None
            # Release mouse if held
            self._safety_release_mouse(all_buttons=True)
            self.tracker.stop()
            self.recognizer.reset()
            self.mapper.reset()
            self._set_state("OFF")
            return True, "AirControl deactivated"

    def pause(self) -> Tuple[bool, str]:
        """Pause gesture processing while keeping camera open."""
        with self._lock:
            if not self._is_running:
                return False, "AirControl is not active"
            self.recognizer.is_paused = True
            self._safety_release_mouse()
            self._set_state("PAUSED")
            return True, "AirControl paused"

    def resume(self) -> Tuple[bool, str]:
        """Resume gesture processing from paused state."""
        with self._lock:
            if not self._is_running:
                return False, "AirControl is not active"
            self.recognizer.is_paused = False
            self.recognizer.reset()
            self.mapper.reset()
            self._set_state("ACTIVE")
            return True, "AirControl resumed"

    def toggle_pause(self) -> Tuple[bool, str]:
        if self.is_paused:
            return self.resume()
        return self.pause()

    def set_sensitivity(self, value: float) -> float:
        """Adjust cursor sensitivity and persist configuration."""
        self.config.cursor_sensitivity = max(0.2, min(4.0, float(value)))
        save_gesture_config(self.config)
        return self.config.cursor_sensitivity

    def set_preset(self, preset_name: str) -> str:
        """Switch performance preset ('precise', 'balanced', 'fast') and retune filters."""
        self.mapper.update_preset(preset_name)
        save_gesture_config(self.config)
        return self.config.preset

    def calibrate_corners(self, points: list[Tuple[float, float]]) -> bool:
        """Calibrate using 4 corner points in camera space [TL, TR, BR, BL]."""
        ok = self.mapper.set_calibration_points(points)
        if ok:
            save_gesture_config(self.config)
        return ok

    def clear_calibration(self) -> None:
        """Clear 4-corner calibration and revert to default active region."""
        self.mapper.clear_calibration()
        save_gesture_config(self.config)

    def get_diagnostics(self) -> dict[str, Any]:
        """Return real-time telemetry and tracking metrics."""
        return {
            "state": self._current_state,
            "running": self._is_running,
            "paused": self.is_paused,
            "fps": round(self._fps_measured, 1),
            "inference_ms": round(self._last_inference_ms, 2),
            "hand_detected": self._last_landmarks_detected,
            "active_gesture": self._last_gesture,
            "preset": self.config.preset,
            "calibrated": len(self.config.calibration_points) == 4,
            "sensitivity": self.config.cursor_sensitivity,
        }

    def _safety_release_mouse(self, all_buttons: bool = True) -> None:
        """Guarantee all mouse buttons are released. Never raises."""
        if all_buttons:
            for btn in ("left", "right", "middle"):
                try:
                    pyautogui.mouseUp(button=btn)
                except Exception:
                    pass
        elif self._is_mouse_down:
            try:
                pyautogui.mouseUp(button="left")
            except Exception:
                pass
        self._is_mouse_down = False

    def _emergency_watcher_loop(self) -> None:
        """Dedicated low-latency hotkey polling loop independent of inference or camera latency."""
        while not self._stop_event.is_set():
            if _is_hotkey_pressed(self.config.emergency_hotkey):
                print("[AirControl] Emergency hotkey triggered via dedicated watcher!")
                self._safety_release_mouse(all_buttons=True)
                input_arbitrator.trigger_emergency_stop("Ctrl+Alt+G")
                threading.Thread(target=self.stop, daemon=True).start()
                break
            time.sleep(0.02)

    def _actuate(self, event: GestureEvent) -> None:
        """Deliver computer control action using screenact / pyautogui."""
        # Yield immediately if ULTRON holds the exclusive pointer lease.
        if event.event_type in ("MOVE", "CLICK", "DRAG_START", "DRAG_MOVE", "SCROLL"):
            if not input_arbitrator.can_act(input_arbitrator.OWNER_AIRCONTROL):
                self._safety_release_mouse(all_buttons=True)
                return
        try:
            if event.event_type == "MOVE":
                sx, sy = self.mapper.map_to_screen(event.x, event.y)
                pyautogui.moveTo(sx, sy)

            elif event.event_type == "CLICK":
                sx, sy = self.mapper.map_to_screen(event.x, event.y)
                # Check HUD avoidance
                from core import screenact
                if screenact._lands_on_self(sx, sy):
                    return
                pyautogui.click(x=sx, y=sy, button=event.button)
                if self.on_gesture_event:
                    self.on_gesture_event(f"Click ({event.button})")

            elif event.event_type == "DRAG_START":
                sx, sy = self.mapper.map_to_screen(event.x, event.y)
                from core import screenact
                if screenact._lands_on_self(sx, sy):
                    return
                pyautogui.moveTo(sx, sy)
                pyautogui.mouseDown(button="left")
                self._is_mouse_down = True
                if self.on_gesture_event:
                    self.on_gesture_event("Drag Start")

            elif event.event_type == "DRAG_MOVE":
                sx, sy = self.mapper.map_to_screen(event.x, event.y)
                pyautogui.moveTo(sx, sy)

            elif event.event_type == "DRAG_END":
                self._safety_release_mouse()
                if self.on_gesture_event:
                    self.on_gesture_event("Drag End")

            elif event.event_type == "SCROLL":
                # Up is positive in pyautogui.scroll
                amount = event.scroll_amount if event.scroll_direction == "up" else -event.scroll_amount
                pyautogui.scroll(amount)
                if self.on_gesture_event:
                    self.on_gesture_event(f"Scroll {event.scroll_direction}")

            elif event.event_type == "PAUSE_TOGGLE":
                new_state = "PAUSED" if self.recognizer.is_paused else "ACTIVE"
                self._set_state(new_state)
                if self.on_gesture_event:
                    self.on_gesture_event(f"State: {new_state}")

            elif event.event_type == "LOST":
                self._safety_release_mouse()
                self.mapper.reset()

        except Exception as e:
            if type(e).__name__ == "FailSafeException":
                print("[AirControl] PyAutoGUI FailSafeException — stopping AirControl")
                threading.Thread(target=self.stop, daemon=True).start()
            else:
                print(f"[AirControl] Actuation error: {e}")

    def _worker_loop(self) -> None:
        """Dedicated background loop capturing frames, recognizing gestures, and acting."""
        frame_interval = 1.0 / max(15, self.config.target_fps)
        last_hotkey_check = 0.0

        try:
            while not self._stop_event.is_set():
                loop_start = time.perf_counter()

                # 1. Global emergency stop hotkey check (polled in worker in addition to watcher thread)
                if loop_start - last_hotkey_check > 0.1:
                    last_hotkey_check = loop_start
                    if _is_hotkey_pressed(self.config.emergency_hotkey):
                        print("[AirControl] Emergency hotkey triggered!")
                        self._safety_release_mouse(all_buttons=True)
                        threading.Thread(target=self.stop, daemon=True).start()
                        break

                # 2. Capture and infer frame
                infer_start = time.perf_counter()
                try:
                    ok, frame, landmarks = self.tracker.read_frame()
                except Exception as e:
                    print(f"[AirControl] Tracker read error: {e}")
                    self._safety_release_mouse(all_buttons=True)
                    self.recognizer.reset()
                    time.sleep(0.01)
                    continue

                self._last_inference_ms = (time.perf_counter() - infer_start) * 1000.0
                self._last_landmarks_detected = bool(ok and landmarks and len(landmarks) >= 21)

                if not ok or frame is None:
                    # Camera loss or frame failure — immediately ensure mouse is released
                    self._safety_release_mouse(all_buttons=True)
                    self.recognizer.reset()
                    time.sleep(0.01)
                    continue

                # 3. Process Gesture State Machine
                try:
                    world_lms = self.tracker.get_world_landmarks()
                    events = self.recognizer.process(landmarks, loop_start, world_landmarks=world_lms)
                except Exception as e:
                    print(f"[AirControl] Gesture recognition error: {e}")
                    self._safety_release_mouse()
                    self.recognizer.reset()
                    events = []

                self._last_gesture = events[0].event_type if events else "NONE"

                # 4. Actuate Desktop
                for ev in events:
                    self._actuate(ev)

                # FPS Tracking
                self._frame_count += 1
                if loop_start - self._last_fps_calc_time >= 1.0:
                    self._fps_measured = self._frame_count / (loop_start - self._last_fps_calc_time)
                    self._frame_count = 0
                    self._last_fps_calc_time = loop_start

                # 5. UI Preview Streaming (throttled to ~20 FPS)
                if self.config.show_preview and self.on_preview_frame is not None:
                    if loop_start - self._last_preview_time >= 0.05:
                        self._last_preview_time = loop_start
                        gesture_str = events[0].event_type if events else ""
                        annotated = self.tracker.annotate_frame(
                            frame,
                            landmarks,
                            gesture_label=gesture_str,
                            is_paused=self.recognizer.is_paused,
                        )
                        # Encode to JPEG
                        ret, jpeg = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 75])
                        if ret:
                            try:
                                self.on_preview_frame(jpeg.tobytes())
                            except Exception:
                                pass

                # 6. Regulate frame rate
                elapsed = time.perf_counter() - loop_start
                sleep_time = frame_interval - elapsed
                if sleep_time > 0.001:
                    time.sleep(sleep_time)

        except Exception as e:
            print(f"[AirControl] Fatal worker loop exception: {e}")
            self._safety_release_mouse(all_buttons=True)
        finally:
            self._safety_release_mouse(all_buttons=True)


# Global singleton instance
_controller: Optional[GestureController] = None
_controller_lock = threading.Lock()


def get_controller() -> GestureController:
    """Access the application-wide GestureController singleton."""
    global _controller
    with _controller_lock:
        if _controller is None:
            _controller = GestureController()
        return _controller
