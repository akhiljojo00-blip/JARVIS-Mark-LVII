"""
core/ultron/verify.py — Lightweight screen-change verification and stale guards.

Provides:
  - 64x40 grayscale box-average thumbnail creation and mean-absolute-difference.
  - Settle detection with dual thresholds (changed / still) and early give_up_ms.
  - Digit-masked 16 px grid settle_signature() for UIA views.
  - Unexpected foreground-window change and modal dialog detection.
  - Stale-element revalidation before clicking cached/earlier coordinates.

A changed screen is explicitly reported as 'changed_unverified', NEVER as
automatic proof that the user's goal succeeded.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import numpy as np

from core.appidentity import fold
from core.screenview import ROLE_DIALOG, Element, View

THUMB_W = 64
THUMB_H = 40
CHANGE_THRESHOLD = 4.0       # mean gray abs diff (0..255) = visible change
STILL_THRESHOLD = 1.5        # mean gray abs diff between frames = settled
SETTLE_INTERVAL_MS = 100
SETTLE_TIMEOUT_MS = 1500
GIVE_UP_MS = 650

_DIGITS_RE = re.compile(r"\d+")


@dataclass(frozen=True)
class SettleResult:
    """Outcome of waiting for the screen to react and settle after an action."""
    status: str              # "changed_unverified" | "no_change" | "halted" | "timeout_changing"
    changed: bool
    settled: bool
    gave_up: bool
    halted: bool
    frames: int
    elapsed_ms: float
    last_diff: float = 0.0


@dataclass(frozen=True)
class WindowChange:
    changed: bool
    before_hwnd: int
    after_hwnd: int
    before_title: str
    after_title: str


@dataclass(frozen=True)
class RevalidationResult:
    ok: bool
    element: Optional[Element]
    reason: str = ""
    drift_px: float = 0.0


def gray_thumb(image: Any, tw: int = THUMB_W, th: int = THUMB_H) -> np.ndarray:
    """Convert a PIL Image or RGB numpy array into a (th, tw) uint8 grayscale thumbnail."""
    if hasattr(image, "convert") and hasattr(image, "resize"):
        import PIL.Image
        small = image.convert("L").resize((tw, th), PIL.Image.BILINEAR)
        return np.asarray(small, dtype=np.uint8)
    arr = np.asarray(image)
    if arr.ndim == 3:
        # Standard Rec.601 luminance weights.
        gray = (0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]).astype(np.uint8)
    else:
        gray = arr.astype(np.uint8)
    if gray.shape == (th, tw):
        return gray
    # Pure numpy nearest/strided resize fallback without requiring cv2.
    ys = np.linspace(0, max(0, gray.shape[0] - 1), th).astype(np.int32)
    xs = np.linspace(0, max(0, gray.shape[1] - 1), tw).astype(np.int32)
    return gray[np.ix_(ys, xs)]


def thumb_diff(a: Optional[np.ndarray], b: Optional[np.ndarray]) -> float:
    """Mean absolute grayscale difference (0..255). Incompatible/missing returns 255.0."""
    if a is None or b is None:
        return 255.0
    if a.shape != b.shape or a.size == 0:
        return 255.0
    return float(np.mean(np.abs(a.astype(np.int16) - b.astype(np.int16))))


def screen_changed(
    before: Optional[np.ndarray],
    after: Optional[np.ndarray],
    *,
    threshold: float = CHANGE_THRESHOLD,
) -> bool:
    """True when mean absolute grayscale change meets or exceeds threshold."""
    return thumb_diff(before, after) >= threshold


def settle_signature(view: Optional[View], *, grid: int = 16) -> str:
    """Stable UIA fingerprint ignoring ticking digits and minor pixel jitter."""
    if view is None:
        return ""
    g = max(1, int(grid))
    rows: list[str] = []
    for el in view.elements:
        masked = _DIGITS_RE.sub("#", el.name or "").strip().lower()
        rx = round(el.left / g)
        ry = round(el.top / g)
        rows.append(f"{el.role}|{masked}|{rx},{ry}|{1 if el.enabled else 0}")
    rows.sort()
    return "\n".join(rows)


def wait_for_settle(
    grab_thumb: Callable[[], Optional[np.ndarray]],
    baseline: Optional[np.ndarray] = None,
    *,
    timeout_ms: int = SETTLE_TIMEOUT_MS,
    interval_ms: int = SETTLE_INTERVAL_MS,
    change_threshold: float = CHANGE_THRESHOLD,
    still_threshold: float = STILL_THRESHOLD,
    give_up_ms: Optional[int] = GIVE_UP_MS,
    halt_fn: Optional[Callable[[], bool]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> SettleResult:
    """Poll thumbnails until the screen reacts to an action and settles.

    Exits early via give_up_ms when nothing changes at all, and exits
    immediately if halt_fn() returns True.
    """
    t0 = clock_fn()
    deadline = t0 + max(0.05, timeout_ms / 1000.0)
    give_up_at = (t0 + give_up_ms / 1000.0) if (give_up_ms and give_up_ms > 0) else None
    interval_s = max(0.01, interval_ms / 1000.0)

    base = baseline
    prev = baseline
    moved = False
    frames = 0
    last_diff = 0.0

    def _elapsed() -> float:
        return round((clock_fn() - t0) * 1000.0, 2)

    while clock_fn() < deadline:
        if halt_fn is not None and halt_fn():
            return SettleResult("halted", moved, False, False, True, frames, _elapsed(), last_diff)
        if give_up_at is not None and not moved and frames > 0 and clock_fn() >= give_up_at:
            return SettleResult("no_change", False, True, True, False, frames, _elapsed(), last_diff)

        try:
            frame = grab_thumb()
        except Exception:
            frame = None
        frames += 1

        if frame is not None:
            if base is None:
                base = frame
                prev = frame
            else:
                if not moved:
                    last_diff = thumb_diff(base, frame)
                    if last_diff >= change_threshold:
                        moved = True
                else:
                    step_diff = thumb_diff(prev, frame)
                    last_diff = step_diff
                    if step_diff <= still_threshold:
                        return SettleResult(
                            "changed_unverified", True, True, False, False,
                            frames, _elapsed(), last_diff,
                        )
                prev = frame

        rem = deadline - clock_fn()
        if rem > 0:
            sleep_fn(min(interval_s, rem))

    status = "changed_unverified" if moved else "no_change"
    if moved:
        status = "timeout_changing"
    return SettleResult(status, moved, not moved, False, False, frames, _elapsed(), last_diff)


def detect_window_change(
    before_hwnd: int,
    before_title: str,
    after_hwnd: int,
    after_title: str,
) -> WindowChange:
    """Detect whether the foreground window or its title changed unexpectedly."""
    changed = (int(before_hwnd or 0) != int(after_hwnd or 0)) or (
        fold(before_title or "") != fold(after_title or "")
    )
    return WindowChange(
        changed=changed,
        before_hwnd=int(before_hwnd or 0),
        after_hwnd=int(after_hwnd or 0),
        before_title=str(before_title or ""),
        after_title=str(after_title or ""),
    )


def detect_new_dialogs(before: Optional[View], after: Optional[View]) -> list[str]:
    """Return titles/labels of newly appeared dialogs or top-level windows."""
    if after is None:
        return []
    old_dialogs = {
        fold(el.label) for el in (before.elements if before else [])
        if el.role == ROLE_DIALOG and el.label
    }
    old_windows = {fold(t) for _p, t in (before.windows if before else []) if t}
    found: list[str] = []
    for el in after.elements:
        if el.role == ROLE_DIALOG and el.label and fold(el.label) not in old_dialogs:
            found.append(el.label)
    for _p, title in after.windows:
        if title and fold(title) not in old_windows and title not in found:
            found.append(title)
    return found


def revalidate_element(
    expected: Element,
    current_view: Optional[View],
    *,
    max_drift_px: int = 12,
) -> RevalidationResult:
    """Verify an earlier Element still exists, is enabled, and hasn't drifted."""
    if current_view is None or not current_view.elements:
        return RevalidationResult(False, None, "no current screen elements")

    exp_cx, exp_cy = expected.center
    exp_name = fold(expected.name)
    best: Optional[tuple[float, Element]] = None

    for el in current_view.elements:
        if el.role != expected.role:
            continue
        if fold(el.name) != exp_name:
            continue
        cx, cy = el.center
        drift = math.hypot(cx - exp_cx, cy - exp_cy)
        if best is None or drift < best[0]:
            best = (drift, el)

    if best is None:
        return RevalidationResult(False, None, f"element {expected.label!r} disappeared or changed role")

    drift, match = best
    if not match.enabled:
        return RevalidationResult(False, match, f"element {match.label!r} is now disabled", drift)
    if drift > max_drift_px:
        return RevalidationResult(
            False, match,
            f"element {match.label!r} drifted {drift:.1f} px (limit {max_drift_px})",
            drift,
        )
    return RevalidationResult(True, match, "ok", drift)
