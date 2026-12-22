"""
core/gesture_mapper.py — Coordinate mapping, One Euro adaptive smoothing, and calibration (AirControl 1.1).

Maps normalized camera landmarks [0.0 .. 1.0] to desktop screen coordinates:
  1. 4-Corner Homography Calibration: maps arbitrary physical camera quadrilaterals (TL, TR, BR, BL)
     smoothly to full desktop dimensions [0, 0, W, H].
  2. Active Region transformation: fallback bounding-box sub-region when 4-corner calibration is unset.
  3. One Euro Filter: adaptive low-pass filter providing jitter-free stability at low velocity
     (precise button targeting) and low latency during rapid cursor movements.
  4. Presets: Precise (micro-aiming), Balanced (everyday), Fast (rapid flick/gaming).
  5. Deadzone filtering: eliminates micro-jitter below configurable pixel threshold.
  6. Display boundary clamping: ensures coordinates never exceed monitor boundaries.
"""
from __future__ import annotations

import math
import time
from typing import List, Optional, Tuple

import pyautogui

from core.gesture_config import GestureConfig

try:
    import cv2
    import numpy as np
    _HAS_CV2 = True
except ImportError:
    _HAS_CV2 = False


class LowPassFilter:
    """Single-pole low-pass filter for 1D signals."""

    def __init__(self, alpha: float = 1.0):
        self._alpha = alpha
        self._s: Optional[float] = None

    def filter(self, value: float, alpha: Optional[float] = None) -> float:
        if alpha is not None:
            self._alpha = alpha
        if self._s is None:
            self._s = value
        else:
            self._s = self._alpha * value + (1.0 - self._alpha) * self._s
        return self._s

    def reset(self) -> None:
        self._s = None


class OneEuroFilter:
    """1D One Euro Filter for low-latency, jitter-free signal smoothing."""

    def __init__(
        self,
        freq: float = 30.0,
        mincutoff: float = 0.8,
        beta: float = 0.015,
        dcutoff: float = 1.0,
    ):
        self._freq = max(1.0, freq)
        self._mincutoff = mincutoff
        self._beta = beta
        self._dcutoff = dcutoff
        self._x_filter = LowPassFilter()
        self._dx_filter = LowPassFilter()
        self._last_time: Optional[float] = None

    def update_parameters(self, mincutoff: float, beta: float) -> None:
        self._mincutoff = max(0.01, mincutoff)
        self._beta = max(0.0001, beta)

    def _alpha(self, cutoff: float) -> float:
        te = 1.0 / self._freq
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / te)

    def filter(self, x: float, timestamp: Optional[float] = None) -> float:
        if self._last_time is not None and timestamp is not None:
            dt = timestamp - self._last_time
            if dt > 0.0001:
                self._freq = 1.0 / dt
        self._last_time = timestamp

        prev_x = self._x_filter._s
        dx = 0.0 if prev_x is None else (x - prev_x) * self._freq
        edx = self._dx_filter.filter(dx, self._alpha(self._dcutoff))
        cutoff = self._mincutoff + self._beta * abs(edx)
        return self._x_filter.filter(x, self._alpha(cutoff))

    def reset(self) -> None:
        self._x_filter.reset()
        self._dx_filter.reset()
        self._last_time = None


class GestureMapper:
    """Transforms normalized camera coordinates to smoothed desktop screen pixels."""

    def __init__(
        self,
        config: GestureConfig | None = None,
        screen_size: Optional[Tuple[int, int]] = None,
    ):
        self.config = config or GestureConfig()
        if screen_size is not None:
            self._screen_w, self._screen_h = screen_size
        else:
            try:
                w, h = pyautogui.size()
                self._screen_w, self._screen_h = int(w), int(h)
            except Exception:
                self._screen_w, self._screen_h = 1920, 1080

        # One Euro filters for X and Y coordinates
        self._filter_x = OneEuroFilter(
            freq=30.0,
            mincutoff=self.config.one_euro_min_cutoff,
            beta=self.config.one_euro_beta,
        )
        self._filter_y = OneEuroFilter(
            freq=30.0,
            mincutoff=self.config.one_euro_min_cutoff,
            beta=self.config.one_euro_beta,
        )

        self._homography_matrix: Optional[Any] = None
        self._recompute_homography()

        self._last_smoothed_x: Optional[float] = None
        self._last_smoothed_y: Optional[float] = None

    @property
    def screen_size(self) -> Tuple[int, int]:
        return self._screen_w, self._screen_h

    def update_screen_size(self, width: int, height: int) -> None:
        self._screen_w = max(320, int(width))
        self._screen_h = max(240, int(height))

    def update_preset(self, preset_name: str) -> None:
        """Switch operational preset (precise, balanced, fast) and retune filters."""
        self.config.apply_preset(preset_name)
        self._filter_x.update_parameters(self.config.one_euro_min_cutoff, self.config.one_euro_beta)
        self._filter_y.update_parameters(self.config.one_euro_min_cutoff, self.config.one_euro_beta)

    def set_calibration_points(self, points: List[Tuple[float, float]]) -> bool:
        """Set 4-corner calibration points: [TL, TR, BR, BL] in normalized camera space."""
        if len(points) == 4:
            self.config.calibration_points = list(points)
            self._recompute_homography()
            return True
        return False

    def clear_calibration(self) -> None:
        """Clear 4-corner calibration and revert to standard active_region bounding box."""
        self.config.calibration_points = []
        self._homography_matrix = None

    def _recompute_homography(self) -> None:
        """Compute 3x3 homography matrix mapping camera quadrilateral to [0,1] screen box."""
        if _HAS_CV2 and len(self.config.calibration_points) == 4:
            try:
                src_pts = np.array(self.config.calibration_points, dtype=np.float32)
                # Map TL=(0,0), TR=(1,0), BR=(1,1), BL=(0,1)
                dst_pts = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]], dtype=np.float32)
                self._homography_matrix = cv2.getPerspectiveTransform(src_pts, dst_pts)
                return
            except Exception as e:
                print(f"[AirControl] Failed to compute homography ({e}), falling back to box")
        self._homography_matrix = None

    def reset(self) -> None:
        """Reset filters upon tracking loss to avoid leap jumps when re-detected."""
        self._filter_x.reset()
        self._filter_y.reset()
        self._last_smoothed_x = None
        self._last_smoothed_y = None

    def map_to_screen(
        self,
        norm_x: float,
        norm_y: float,
        timestamp: Optional[float] = None,
    ) -> Tuple[int, int]:
        """Convert normalized camera landmark (0..1) to clamped screen pixel coordinates."""
        if timestamp is None:
            timestamp = time.perf_counter()

        # 1. Normalize against 4-Corner Calibration or Active Region box
        if self._homography_matrix is not None and _HAS_CV2:
            try:
                pt = np.array([[[norm_x, norm_y]]], dtype=np.float32)
                warped = cv2.perspectiveTransform(pt, self._homography_matrix)
                u = float(warped[0][0][0])
                v = float(warped[0][0][1])
            except Exception:
                xmin, ymin, xmax, ymax = self.config.active_region
                u = (norm_x - xmin) / max(0.05, xmax - xmin)
                v = (norm_y - ymin) / max(0.05, ymax - ymin)
        else:
            xmin, ymin, xmax, ymax = self.config.active_region
            rx_range = max(0.05, xmax - xmin)
            ry_range = max(0.05, ymax - ymin)
            u = (norm_x - xmin) / rx_range
            v = (norm_y - ymin) / ry_range

        # Clamp normalized values to [0.0 .. 1.0]
        u = max(0.0, min(1.0, u))
        v = max(0.0, min(1.0, v))

        # 2. Map to Raw Desktop Pixels
        raw_x = u * (self._screen_w - 1)
        raw_y = v * (self._screen_h - 1)

        # 3. Apply Sensitivity scaling around screen center
        center_x = self._screen_w / 2.0
        center_y = self._screen_h / 2.0
        sens = self.config.cursor_sensitivity
        scaled_x = center_x + (raw_x - center_x) * sens
        scaled_y = center_y + (raw_y - center_y) * sens

        # Clamp to screen boundary
        scaled_x = max(0.0, min(float(self._screen_w - 1), scaled_x))
        scaled_y = max(0.0, min(float(self._screen_h - 1), scaled_y))

        # 4. Adaptive One Euro Filter Smoothing
        smooth_x = self._filter_x.filter(scaled_x, timestamp)
        smooth_y = self._filter_y.filter(scaled_y, timestamp)

        # 5. Deadzone Threshold (suppress micro-tremor when aiming/clicking)
        if self._last_smoothed_x is not None and self._last_smoothed_y is not None:
            dist = math.hypot(smooth_x - self._last_smoothed_x, smooth_y - self._last_smoothed_y)
            if dist < self.config.deadzone_radius:
                smooth_x = self._last_smoothed_x
                smooth_y = self._last_smoothed_y

        self._last_smoothed_x = smooth_x
        self._last_smoothed_y = smooth_y

        target_x = int(round(smooth_x))
        target_y = int(round(smooth_y))

        # Final screen boundary safety clamp
        target_x = max(0, min(self._screen_w - 1, target_x))
        target_y = max(0, min(self._screen_h - 1, target_y))

        return target_x, target_y
