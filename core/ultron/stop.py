"""
core/ultron/stop.py — Independent emergency-stop infrastructure for VISION/ULTRON.

Triggers (all independent of AirControl — ZERO AirControl imports):
  1. Double-Esc within 1.0 s (rising-edge latched, ignores automation's own Esc).
  2. Mouse takeover (>40 px Manhattan drift while automation is active, with
     explicit suppression window/position marking for automation-generated moves).
  3. Dedicated Ctrl+Alt+G hotkey (GetAsyncKeyState, rising-edge latched).
  4. Programmatic trigger(reason) or input_arbitrator.trigger_emergency_stop().

Guarantees:
  - Flips stop_event immediately (sub-millisecond) and blocks new actions until reset().
  - Releases held mouse buttons (left/right/middle) and modifier keys (Ctrl/Alt/Shift/Win).
  - Invokes registered cancel callbacks (model requests, workers, SSE streams).
  - iter_until_stopped() and run_with_cancel() decouple blocking network I/O on a
    daemon thread so emergency stop never waits for a slow LLM stream.

Zero Qt imports. Zero AirControl imports.
"""
from __future__ import annotations

import os
import queue
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Optional, TypeVar

from core import input_arbitrator, screenact
from core.ultron import audit

T = TypeVar("T")

DOUBLE_ESC_WINDOW_S = 1.0
MOUSE_TAKEOVER_PX = 40
DEFAULT_POLL_S = 0.025  # 25 ms poll cadence (well below 100 ms target)

_VK_ESCAPE = 0x1B
_VK_CONTROL = 0x11
_VK_MENU = 0x12      # Alt
_VK_SHIFT = 0x10
_VK_LWIN = 0x5B
_VK_RWIN = 0x5C
_VK_G = 0x47

_KEYEVENTF_KEYUP = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEUP = 0x0040


def _win32_key_down(vk: int) -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.user32.GetAsyncKeyState(int(vk)) & 0x8000)
    except Exception:
        return False


def _win32_cursor_pos() -> Optional[tuple[int, int]]:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        pt = wintypes.POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    except Exception:
        pass
    return None


def release_all_inputs() -> list[str]:
    """Best-effort immediate release of held mouse buttons and modifier keys."""
    released: list[str] = []
    if os.name == "nt":
        try:
            import ctypes
            u32 = ctypes.windll.user32
            for label, flag in (
                ("mouse_left", _MOUSEEVENTF_LEFTUP),
                ("mouse_right", _MOUSEEVENTF_RIGHTUP),
                ("mouse_middle", _MOUSEEVENTF_MIDDLEUP),
            ):
                u32.mouse_event(flag, 0, 0, 0, 0)
                released.append(label)
            for label, vk in (
                ("shift", _VK_SHIFT),
                ("ctrl", _VK_CONTROL),
                ("alt", _VK_MENU),
                ("lwin", _VK_LWIN),
                ("rwin", _VK_RWIN),
            ):
                u32.keybd_event(vk, 0, _KEYEVENTF_KEYUP, 0)
                released.append(label)
            return released
        except Exception:
            pass

    # Portable fallback via pyautogui if already installed.
    try:
        for btn in ("left", "right", "middle"):
            screenact.pyautogui.mouseUp(button=btn)
            released.append(f"mouse_{btn}")
        for key in ("shift", "ctrl", "alt"):
            screenact.pyautogui.keyUp(key)
            released.append(key)
    except Exception:
        pass
    return released


class StopController:
    """Thread-safe emergency-stop coordinator with polling watcher and input cleanup."""

    def __init__(
        self,
        *,
        double_esc_window_s: float = DOUBLE_ESC_WINDOW_S,
        mouse_takeover_px: int = MOUSE_TAKEOVER_PX,
        poll_s: float = DEFAULT_POLL_S,
        key_down_fn: Optional[Callable[[int], bool]] = None,
        cursor_pos_fn: Optional[Callable[[], Optional[tuple[int, int]]]] = None,
        release_fn: Optional[Callable[[], list[str]]] = None,
        audit_log: Optional[audit.AuditLog] = None,
    ) -> None:
        self.double_esc_window_s = float(double_esc_window_s)
        self.mouse_takeover_px = int(mouse_takeover_px)
        self.poll_s = max(0.005, float(poll_s))
        self._key_down_fn = key_down_fn or _win32_key_down
        self._cursor_pos_fn = cursor_pos_fn or _win32_cursor_pos
        self._release_fn = release_fn or release_all_inputs
        self._audit = audit_log

        self._lock = threading.Lock()
        self.stop_event = threading.Event()
        self.why: str = ""
        self.triggered_at: float = 0.0
        self.last_stop_latency_ms: float = 0.0

        # Automation self-suppression state (prevents false self-triggers).
        self._automation_active = False
        self._quiet_esc_until = 0.0
        self._suppress_mouse_until = 0.0
        self._expected_mouse_pos: Optional[tuple[int, int]] = None
        self._prev_mouse_pos: Optional[tuple[int, int]] = None

        # Rising-edge key latches.
        self._esc_was_down = False
        self._esc_first_at = 0.0
        self._hotkey_was_down = False

        # Cleanup / cancellation hooks.
        self._cancel_cbs: dict[str, Callable[[str], None]] = {}
        self._thread: Optional[threading.Thread] = None
        self._watch_exit = threading.Event()
        self._watch_refs = 0
        self._attached = False
        self._in_trigger = False

    # ── Status & lifecycle ───────────────────────────────────────────────────
    def is_stopped(self) -> bool:
        return self.stop_event.is_set()

    def set_automation_active(self, active: bool) -> None:
        """Enable/disable mouse-takeover monitoring while automation moves the pointer."""
        with self._lock:
            self._automation_active = bool(active)
            if active:
                self._prev_mouse_pos = self._safe_cursor()
                self._expected_mouse_pos = self._prev_mouse_pos
            else:
                self._prev_mouse_pos = None
                self._expected_mouse_pos = None

    def note_automation_esc(self, hold_s: float = 0.35) -> None:
        """Ignore Esc presses emitted by automation itself for hold_s seconds."""
        with self._lock:
            self._quiet_esc_until = max(self._quiet_esc_until, time.monotonic() + float(hold_s))

    def mark_automation_pos(self, x: int, y: int, suppress_s: float = 0.30) -> None:
        """Record an automation-generated mouse target so it never triggers takeover."""
        pos = (int(x), int(y))
        with self._lock:
            self._expected_mouse_pos = pos
            self._prev_mouse_pos = pos
            self._suppress_mouse_until = max(self._suppress_mouse_until, time.monotonic() + float(suppress_s))

    def register_cancel_cb(self, name: str, cb: Callable[[str], None]) -> None:
        with self._lock:
            self._cancel_cbs[str(name)] = cb

    def unregister_cancel_cb(self, name: str) -> None:
        with self._lock:
            self._cancel_cbs.pop(str(name), None)

    def reset(self) -> None:
        """Clear stop state before starting a fresh user-approved run."""
        with self._lock:
            self.stop_event.clear()
            self.why = ""
            self.triggered_at = 0.0
            self._esc_first_at = 0.0
            self._esc_was_down = False
            self._hotkey_was_down = False
            self._prev_mouse_pos = self._safe_cursor()
            self._expected_mouse_pos = self._prev_mouse_pos

    def attach(self) -> None:
        """Connect to screenact.set_halt_fn and input_arbitrator stop hook."""
        with self._lock:
            if self._attached:
                return
            self._attached = True
        screenact.set_halt_fn(self.is_stopped)
        input_arbitrator.register_stop_hook("ultron_stop", self._on_arbitrator_stop)

    def detach(self) -> None:
        """Stop watcher thread and unregister global hooks."""
        self.stop_watching()
        with self._lock:
            if not self._attached:
                return
            self._attached = False
        input_arbitrator.unregister_stop_hook("ultron_stop")
        if getattr(screenact, "_halt_fn", None) == self.is_stopped:
            screenact.set_halt_fn(None)

    def _on_arbitrator_stop(self) -> None:
        # Called from input_arbitrator.trigger_emergency_stop() — do not re-broadcast.
        self.trigger("arbitrator_emergency_stop", broadcast_arbitrator=False)

    # ── Trigger & cleanup ────────────────────────────────────────────────────
    def trigger(self, reason: str, *, broadcast_arbitrator: bool = True) -> bool:
        """Immediately halt automation, release held inputs, and run cancel hooks.

        Returns True if this call transitioned from running -> stopped.
        """
        t0 = time.perf_counter()
        with self._lock:
            if self._in_trigger or self.stop_event.is_set():
                return False
            self._in_trigger = True
            self.why = str(reason or "emergency_stop")
            self.triggered_at = time.time()
            self.stop_event.set()
            self._automation_active = False
            cbs = list(self._cancel_cbs.values())

        try:
            # Release held mouse/keyboard inputs FIRST before slow cancel hooks.
            try:
                self._release_fn()
            except Exception:
                pass

            self.last_stop_latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            for cb in cbs:
                try:
                    cb(self.why)
                except Exception:
                    pass

            if broadcast_arbitrator:
                try:
                    input_arbitrator.trigger_emergency_stop(self.why)
                except Exception:
                    pass

            log = self._audit or audit.get_audit_log()
            if log is not None:
                log.record(
                    "emergency_stop",
                    origin="stop_controller",
                    safety_level="firm",
                    outcome="stopped",
                    target_summary=self.why,
                    latency_ms=self.last_stop_latency_ms,
                )
        finally:
            with self._lock:
                self._in_trigger = False
        return True

    # ── Polling watcher (double-Esc, Ctrl+Alt+G, mouse takeover) ─────────────
    def _safe_cursor(self) -> Optional[tuple[int, int]]:
        try:
            return self._cursor_pos_fn()
        except Exception:
            return None

    def poll_once(self, now: Optional[float] = None) -> Optional[str]:
        """Execute one deterministic poll step. Returns stop reason if triggered."""
        if self.stop_event.is_set():
            return None
        t = float(now if now is not None else time.monotonic())

        # 1. Dedicated Ctrl+Alt+G emergency stop (independent of AirControl).
        try:
            combo_down = bool(
                self._key_down_fn(_VK_CONTROL)
                and self._key_down_fn(_VK_MENU)
                and self._key_down_fn(_VK_G)
            )
        except Exception:
            combo_down = False

        if combo_down and not self._hotkey_was_down:
            self._hotkey_was_down = True
            self.trigger("hotkey_ctrl_alt_g")
            return "hotkey_ctrl_alt_g"
        self._hotkey_was_down = combo_down

        # 2. Double-Esc detection (rising-edge latched, skips automation Esc).
        try:
            esc_down = bool(self._key_down_fn(_VK_ESCAPE))
        except Exception:
            esc_down = False

        with self._lock:
            esc_quiet = t < self._quiet_esc_until

        if esc_down and not self._esc_was_down:
            self._esc_was_down = True
            if not esc_quiet:
                with self._lock:
                    if self._esc_first_at and (t - self._esc_first_at) <= self.double_esc_window_s:
                        self._esc_first_at = 0.0
                        second = True
                    else:
                        self._esc_first_at = t
                        second = False
                if second:
                    self.trigger("double_esc")
                    return "double_esc"
        elif not esc_down:
            self._esc_was_down = False

        # 3. Mouse-takeover detection (only while automation is actively driving).
        with self._lock:
            active = self._automation_active
            suppressed = t < self._suppress_mouse_until
            expected = self._expected_mouse_pos
            prev = self._prev_mouse_pos

        if active:
            pos = self._safe_cursor()
            if pos is not None:
                if suppressed or (expected is not None and abs(pos[0] - expected[0]) + abs(pos[1] - expected[1]) <= 8):
                    with self._lock:
                        self._prev_mouse_pos = pos
                elif prev is not None:
                    dist = abs(pos[0] - prev[0]) + abs(pos[1] - prev[1])
                    if dist > self.mouse_takeover_px:
                        self.trigger(f"mouse_takeover_{dist}px")
                        return f"mouse_takeover_{dist}px"
                    with self._lock:
                        self._prev_mouse_pos = pos
                else:
                    with self._lock:
                        self._prev_mouse_pos = pos
        return None

    def acquire_watcher(self) -> int:
        """Increment watcher refcount and ensure the polling thread is running."""
        with self._lock:
            self._watch_refs += 1
            refs = self._watch_refs
        self.start_watching()
        return refs

    def release_watcher(self) -> int:
        """Decrement watcher refcount; stop polling thread only when count hits 0."""
        with self._lock:
            if self._watch_refs > 0:
                self._watch_refs -= 1
            refs = self._watch_refs
        if refs == 0:
            self.stop_watching()
        return refs

    @property
    def watcher_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start_watching(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._watch_exit.clear()
            t = threading.Thread(
                target=self._watch_loop,
                daemon=True,
                name="ultron-stop-watcher",
            )
            self._thread = t
            t.start()

    def stop_watching(self) -> None:
        self._watch_exit.set()
        with self._lock:
            t = self._thread
            self._thread = None
            self._watch_refs = 0
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)

    def _watch_loop(self) -> None:
        while not self._watch_exit.is_set():
            if not self.stop_event.is_set():
                self.poll_once()
            self._watch_exit.wait(self.poll_s)

    # ── Non-blocking stream / worker cancellation helpers ────────────────────
    def iter_until_stopped(
        self,
        source: Iterable[T],
        *,
        on_cancel: Optional[Callable[[], None]] = None,
        poll_s: float = 0.02,
    ) -> Iterator[T]:
        """Yield items from a blocking iterator on a daemon thread, stopping on stop_event."""
        sentinel = object()
        q: "queue.Queue[Any]" = queue.Queue()

        def _pump() -> None:
            try:
                for item in source:
                    if self.stop_event.is_set():
                        break
                    q.put(("item", item))
            except Exception as e:
                q.put(("err", e))
            finally:
                q.put(("done", sentinel))

        threading.Thread(target=_pump, daemon=True, name="ultron-stream-pump").start()
        while True:
            if self.stop_event.is_set():
                if on_cancel:
                    try:
                        on_cancel()
                    except Exception:
                        pass
                return
            try:
                kind, payload = q.get(timeout=max(0.005, float(poll_s)))
            except queue.Empty:
                continue
            if kind == "item":
                yield payload
            elif kind == "err":
                raise payload
            else:
                return

    def run_with_cancel(
        self,
        fn: Callable[..., T],
        *args: Any,
        cancel_fn: Optional[Callable[[], None]] = None,
        timeout_s: Optional[float] = None,
        **kwargs: Any,
    ) -> tuple[bool, Optional[T], Optional[str]]:
        """Run fn on a daemon thread; returns (completed, value, cancel_or_error_reason)."""
        done_ev = threading.Event()
        box: dict[str, Any] = {"val": None, "err": None}

        def _work() -> None:
            try:
                box["val"] = fn(*args, **kwargs)
            except Exception as e:
                box["err"] = e
            finally:
                done_ev.set()

        threading.Thread(target=_work, daemon=True, name="ultron-cancellable").start()
        deadline = (time.monotonic() + float(timeout_s)) if timeout_s is not None else None
        while not done_ev.is_set():
            if self.stop_event.is_set():
                if cancel_fn:
                    try:
                        cancel_fn()
                    except Exception:
                        pass
                return False, None, self.why or "stopped"
            if deadline is not None and time.monotonic() >= deadline:
                if cancel_fn:
                    try:
                        cancel_fn()
                    except Exception:
                        pass
                return False, None, "timeout"
            done_ev.wait(timeout=0.02)

        if box["err"] is not None:
            return False, None, f"{type(box['err']).__name__}: {box['err']}"
        return True, box["val"], None


_default_stop_lock = threading.Lock()
_default_stop: Optional[StopController] = None


def get_stop_controller() -> StopController:
    """Return the process-wide lazy StopController singleton."""
    global _default_stop
    with _default_stop_lock:
        if _default_stop is None:
            _default_stop = StopController()
        return _default_stop
