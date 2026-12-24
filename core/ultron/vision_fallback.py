"""
core/ultron/vision_fallback.py — Optional Set-of-Marks visual annotation fallback.

Used ONLY when Windows UI Automation or Playwright DOM cannot locate a reliable
control. Every mark is strictly validated against image/monitor bounds, age,
foreground window identity, screen drift, and protected/password-target rules.

Never allows visual fallback to bypass password, sensitive-target, or safety checks.
Zero Qt imports. Zero AirControl imports. Uses only Pillow + numpy (already installed).
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

import numpy as np
from PIL import Image, ImageDraw

from core import screenact
from core.ultron import safety, verify

DEFAULT_MAX_MARKS = 40
DEFAULT_MAX_AGE_MS = 3500
DEFAULT_DRIFT_THRESHOLD = 12.0  # mean grayscale abs diff indicating stale layout

# High-contrast, colorblind-friendly badge palette.
_BADGE_COLORS = (
    (220, 38, 38),   # red
    (37, 99, 235),   # blue
    (22, 163, 74),   # green
    (217, 119, 6),   # amber
    (124, 58, 237),  # violet
    (13, 148, 136),  # teal
)


@dataclass(frozen=True)
class Mark:
    mark_id: int
    label: str
    left: int       # logical desktop coordinates
    top: int
    width: int
    height: int
    source: str = "uia"     # "uia" | "ocr" | "bbox"
    protected: bool = False

    @property
    def center(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height


@dataclass
class MarkMap:
    """Annotated image plus validated logical-coordinate mark lookup bound to one snapshot."""
    annotated_image: Optional[Image.Image]
    marks: dict[int, Mark]
    created_ms: float
    hwnd: int
    title: str
    monitor: dict[str, int]
    px_per_unit: float
    thumb: Optional[np.ndarray] = None
    skipped_protected: int = 0
    skipped_invalid: int = 0

    def describe(self) -> str:
        """Compact text listing for untrusted planner context."""
        lines = []
        for mid in sorted(self.marks):
            m = self.marks[mid]
            lines.append(f"[{mid}] {m.label} ({m.left},{m.top},{m.width}x{m.height})")
        return "\n".join(lines)

    def resolve(
        self,
        mark_id: int,
        *,
        current_hwnd: int,
        current_title: str,
        current_thumb: Optional[np.ndarray] = None,
        now_ms: Optional[float] = None,
        max_age_ms: int = DEFAULT_MAX_AGE_MS,
        drift_threshold: float = DEFAULT_DRIFT_THRESHOLD,
    ) -> tuple[Optional[screenact.Point], str]:
        """Validate mark freshness, window match, bounds, drift, and secret rules."""
        mark = self.marks.get(int(mark_id))
        if mark is None:
            return None, f"mark #{mark_id} does not exist"

        # Never allow visual fallback to bypass password or sensitive-target protection.
        is_sens, sens_reason = safety.sensitive_target(mark.label, protected=mark.protected)
        if is_sens:
            return None, f"visual target refused: {sens_reason}"

        now = float(now_ms if now_ms is not None else time.monotonic() * 1000.0)
        if (now - self.created_ms) > max_age_ms:
            return None, f"mark #{mark_id} is stale (age {now - self.created_ms:.0f} ms)"

        if self.hwnd and current_hwnd and int(self.hwnd) != int(current_hwnd):
            return None, "foreground window changed since marks were drawn"

        if self.title and current_title and self.title != current_title:
            return None, "window title changed since marks were drawn"

        if self.thumb is not None and current_thumb is not None:
            diff = verify.thumb_diff(self.thumb, current_thumb)
            if diff >= drift_threshold:
                return None, f"screen changed significantly since marks were drawn (diff={diff:.1f})"

        cx, cy = mark.center
        mon_l = int(self.monitor.get("left", 0))
        mon_t = int(self.monitor.get("top", 0))
        mon_w = int(self.monitor.get("width", 0))
        mon_h = int(self.monitor.get("height", 0))
        if mon_w > 0 and mon_h > 0:
            if not (mon_l <= cx < mon_l + mon_w and mon_t <= cy < mon_t + mon_h):
                return None, f"mark #{mark_id} center ({cx},{cy}) is outside monitor bounds"

        return screenact.Point(cx, cy, origin="vision", label=mark.label), "ok"


def validate_box(
    left: Any,
    top: Any,
    width: Any,
    height: Any,
    *,
    monitor: dict[str, int],
) -> Optional[tuple[int, int, int, int]]:
    """Return validated integer (left, top, width, height) inside monitor, or None."""
    try:
        vals = (float(left), float(top), float(width), float(height))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in vals):
        return None
    l, t, w, h = (int(round(vals[0])), int(round(vals[1])), int(round(vals[2])), int(round(vals[3])))
    if w < 4 or h < 4:
        return None
    mon_l = int(monitor.get("left", 0))
    mon_t = int(monitor.get("top", 0))
    mon_w = int(monitor.get("width", 0))
    mon_h = int(monitor.get("height", 0))
    if mon_w > 0 and mon_h > 0:
        if l < mon_l - 2 or t < mon_t - 2 or (l + w) > (mon_l + mon_w + 2) or (t + h) > (mon_t + mon_h + 2):
            return None
        # Clamp 2px rounding slop inside monitor bounds.
        l = max(mon_l, l)
        t = max(mon_t, t)
        w = min(mon_l + mon_w - l, w)
        h = min(mon_t + mon_h - t, h)
        if w < 4 or h < 4:
            return None
    return l, t, w, h


def _iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    al, at, aw, ah = a
    bl, bt, bw, bh = b
    ix1, iy1 = max(al, bl), max(at, bt)
    ix2, iy2 = min(al + aw, bl + bw), min(at + ah, bt + bh)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / float(union) if union > 0 else 0.0


def build_mark_map(
    image: Optional[Image.Image],
    candidates: Iterable[dict[str, Any]],
    *,
    hwnd: int,
    title: str,
    monitor: dict[str, int],
    px_per_unit: float = 1.0,
    thumb: Optional[np.ndarray] = None,
    max_marks: int = DEFAULT_MAX_MARKS,
    created_ms: Optional[float] = None,
) -> MarkMap:
    """Validate candidates, filter protected targets, and draw Set-of-Marks badges."""
    marks: dict[int, Mark] = {}
    accepted_boxes: list[tuple[int, int, int, int]] = []
    skipped_protected = 0
    skipped_invalid = 0
    next_id = 1

    for cand in candidates:
        if len(marks) >= max_marks:
            break
        label = str(cand.get("label", "") or "").strip()
        protected = bool(cand.get("protected", False))
        # Do not place clickable visual marks on password/protected controls.
        is_sens, _ = safety.sensitive_target(label, protected=protected)
        if is_sens:
            skipped_protected += 1
            continue
        box = validate_box(
            cand.get("left"), cand.get("top"), cand.get("width"), cand.get("height"),
            monitor=monitor,
        )
        if box is None:
            skipped_invalid += 1
            continue
        if any(_iou(box, prev) >= 0.7 for prev in accepted_boxes):
            continue
        accepted_boxes.append(box)
        marks[next_id] = Mark(
            mark_id=next_id,
            label=label or f"region_{next_id}",
            left=box[0],
            top=box[1],
            width=box[2],
            height=box[3],
            source=str(cand.get("source", "bbox")),
            protected=False,
        )
        next_id += 1

    annotated: Optional[Image.Image] = None
    if image is not None:
        annotated = image.copy()
        draw = ImageDraw.Draw(annotated)
        ox = int(monitor.get("left", 0))
        oy = int(monitor.get("top", 0))
        scale = float(px_per_unit if px_per_unit > 0 else 1.0)
        for mid, m in marks.items():
            color = _BADGE_COLORS[(mid - 1) % len(_BADGE_COLORS)]
            x1 = int(round((m.left - ox) * scale))
            y1 = int(round((m.top - oy) * scale))
            x2 = int(round((m.right - ox) * scale))
            y2 = int(round((m.bottom - oy) * scale))
            draw.rectangle((x1, y1, x2, y2), outline=color, width=2)
            badge_txt = str(mid)
            bw = 8 + 7 * len(badge_txt)
            bh = 16
            bx1 = max(0, x1)
            by1 = max(0, y1 - bh if y1 >= bh else y1)
            draw.rectangle((bx1, by1, bx1 + bw, by1 + bh), fill=color)
            draw.text((bx1 + 4, by1 + 2), badge_txt, fill=(255, 255, 255))

    return MarkMap(
        annotated_image=annotated,
        marks=marks,
        created_ms=float(created_ms if created_ms is not None else time.monotonic() * 1000.0),
        hwnd=int(hwnd or 0),
        title=str(title or ""),
        monitor=dict(monitor),
        px_per_unit=float(px_per_unit if px_per_unit > 0 else 1.0),
        thumb=thumb,
        skipped_protected=skipped_protected,
        skipped_invalid=skipped_invalid,
    )
