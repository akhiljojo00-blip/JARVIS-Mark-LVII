"""
core/input_arbitrator.py — shared pointer & keyboard lease between AirControl and ULTRON.

Only one autonomous input driver may hold the desktop pointer/keyboard at a time:
  - "idle"        nobody holds an exclusive lease (normal Mode 1 JARVIS operation)
  - "aircontrol"  hand-gesture controller owns the pointer
  - "ultron"      autonomous computer-use engine owns pointer + keyboard

Priority rule:
  ULTRON can preempt AirControl (after safety-releasing mouse buttons); AirControl
  yields automatically while ULTRON holds the lease and resumes once released.
  An emergency stop broadcasts to ALL registered stop listeners regardless of owner.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

OWNER_IDLE = "idle"
OWNER_AIRCONTROL = "aircontrol"
OWNER_ULTRON = "ultron"

# Owners ranked by preemption priority (higher wins).
_PRIORITY = {
    OWNER_IDLE: 0,
    OWNER_AIRCONTROL: 1,
    OWNER_ULTRON: 2,
}

_lock = threading.RLock()
_owner: str = OWNER_IDLE
_since: float = 0.0
_listeners: dict[str, Callable[[str], None]] = {}
_stop_hooks: dict[str, Callable[[], None]] = {}


def current_owner() -> str:
    """Return the current lease owner ('idle', 'aircontrol', or 'ultron')."""
    with _lock:
        return _owner


def owner_duration_s() -> float:
    """Seconds the current non-idle lease has been held, or 0.0 when idle."""
    with _lock:
        return (time.monotonic() - _since) if _owner != OWNER_IDLE else 0.0


def register_yield_callback(name: str, cb: Callable[[str], None]) -> None:
    """Register a callback invoked when `name` is preempted by a higher-priority owner.

    The callback receives the new owner name and must be fast and non-raising
    (e.g., release mouse buttons and pause actuation).
    """
    with _lock:
        _listeners[str(name)] = cb


def unregister_yield_callback(name: str) -> None:
    with _lock:
        _listeners.pop(str(name), None)


def register_stop_hook(name: str, cb: Callable[[], None]) -> None:
    """Register an emergency-stop hook invoked on trigger_emergency_stop()."""
    with _lock:
        _stop_hooks[str(name)] = cb


def unregister_stop_hook(name: str) -> None:
    with _lock:
        _stop_hooks.pop(str(name), None)


def acquire(owner: str, *, allow_preempt: bool = True) -> bool:
    """Acquire the input lease for `owner`. Returns True if granted.

    - Re-entrant for the same owner.
    - Higher-priority owner may preempt a lower-priority owner when allow_preempt=True;
      the displaced owner's yield callback is invoked outside the lock.
    """
    global _owner, _since
    if owner not in _PRIORITY or owner == OWNER_IDLE:
        return False

    preempted_cb: Optional[Callable[[str], None]] = None
    with _lock:
        if _owner == owner:
            return True
        if _owner == OWNER_IDLE:
            _owner = owner
            _since = time.monotonic()
            return True
        if allow_preempt and _PRIORITY[owner] > _PRIORITY[_owner]:
            prev = _owner
            _owner = owner
            _since = time.monotonic()
            preempted_cb = _listeners.get(prev)
        else:
            return False

    if preempted_cb is not None:
        try:
            preempted_cb(owner)
        except Exception:
            pass
    return True


def release(owner: str) -> None:
    """Release the lease if currently held by `owner`."""
    global _owner, _since
    with _lock:
        if _owner == owner:
            _owner = OWNER_IDLE
            _since = 0.0


def can_act(owner: str) -> bool:
    """True if `owner` is allowed to deliver pointer/keyboard input right now.

    AirControl may act when idle or when it holds the lease; it must NOT act
    while ULTRON holds the lease.
    """
    with _lock:
        if _owner == owner:
            return True
        if owner == OWNER_AIRCONTROL and _owner == OWNER_IDLE:
            return True
        return False


def trigger_emergency_stop(reason: str = "emergency hotkey") -> None:
    """Broadcast emergency stop to all registered hooks and reset lease to idle."""
    global _owner, _since
    with _lock:
        hooks = list(_stop_hooks.values())
        _owner = OWNER_IDLE
        _since = 0.0
    for hook in hooks:
        try:
            hook()
        except Exception:
            pass


@contextmanager
def lease(owner: str, *, allow_preempt: bool = True) -> Iterator[bool]:
    """Context manager yielding True if the lease was acquired."""
    acquired = acquire(owner, allow_preempt=allow_preempt)
    try:
        yield acquired
    finally:
        if acquired:
            release(owner)
