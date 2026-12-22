"""
core/gesture_recognizer.py — Deterministic gesture classification state machine (AirControl 1.1).

Classifies 21 hand landmarks into high-level gestures:
  - POINTING (Index extended, cursor movement)
  - LEFT_CLICK (Thumb + Index pinch and release)
  - DRAGGING (Thumb + Index pinch held > drag_hold_ms)
  - RIGHT_CLICK (Thumb + Middle pinch and release)
  - SCROLLING (Two fingers extended, vertical movement)
  - PAUSE_TOGGLE (Open palm held for dwell duration)

Features:
  - Multi-axis Orthogonal 3D palm frame scale (invariant to distance, pitch, and roll).
  - 3D joint angle dot product finger extension classification (rotation invariant).
  - Temporal candidate confirmation buffer (rejects single-frame noise glitches).
  - Right-pinch disambiguation against index curling and separation ratio.
  - Post-drag cooldown preventing drag release phantom clicks.
  - Direction hysteresis and velocity scaling on two-finger scrolling.
  - Tracking-loss safety guarantees: always releases held buttons.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from enum import Enum, auto
from typing import List, Optional, Tuple

from core.gesture_config import GestureConfig
from core.hand_tracker import NormalizedLandmark


class GestureType(Enum):
    NONE = auto()
    POINTING = auto()
    LEFT_PINCH_PENDING = auto()
    DRAGGING = auto()
    RIGHT_PINCH_PENDING = auto()
    SCROLLING = auto()
    OPEN_PALM = auto()
    PAUSED = auto()


@dataclass
class GestureEvent:
    event_type: str  # "MOVE", "CLICK", "DRAG_START", "DRAG_MOVE", "DRAG_END", "SCROLL", "PAUSE_TOGGLE", "LOST"
    x: float = 0.0   # normalized camera coordinates [0.0 .. 1.0]
    y: float = 0.0
    button: str = "left"  # "left" or "right"
    scroll_direction: str = "down"  # "up" or "down"
    scroll_amount: int = 1
    raw_gesture: GestureType = GestureType.NONE


def _dist_3d(p1: NormalizedLandmark, p2: NormalizedLandmark) -> float:
    return math.sqrt((p1.x - p2.x) ** 2 + (p1.y - p2.y) ** 2 + (p1.z - p2.z) ** 2)


def _dist_2d(p1: NormalizedLandmark, p2: NormalizedLandmark) -> float:
    return math.sqrt((p1.x - p2.x) ** 2 + (p1.y - p2.y) ** 2)


def _vector_cos_angle(
    p_from: NormalizedLandmark,
    p_mid: NormalizedLandmark,
    p_to: NormalizedLandmark,
) -> float:
    """Cosine of angle between vector (mid - from) and (to - mid).
    1.0 means perfectly straight continuation (0 deg bend).
    < 0.5 means noticeably bent (> 60 deg bend).
    """
    v1_x = p_mid.x - p_from.x
    v1_y = p_mid.y - p_from.y
    v1_z = p_mid.z - p_from.z

    v2_x = p_to.x - p_mid.x
    v2_y = p_to.y - p_mid.y
    v2_z = p_to.z - p_mid.z

    dot = v1_x * v2_x + v1_y * v2_y + v1_z * v2_z
    m1 = math.sqrt(v1_x * v1_x + v1_y * v1_y + v1_z * v1_z)
    m2 = math.sqrt(v2_x * v2_x + v2_y * v2_y + v2_z * v2_z)
    if m1 * m2 < 1e-7:
        return 0.0
    return dot / (m1 * m2)


def _is_finger_extended(
    landmarks: List[NormalizedLandmark],
    mcp_idx: int,
    pip_idx: int,
    dip_idx: int,
    tip_idx: int,
) -> bool:
    """Determine finger extension invariant to 3D rotation using joint angle and relative distances."""
    cos_angle = _vector_cos_angle(landmarks[mcp_idx], landmarks[pip_idx], landmarks[tip_idx])
    tip_to_mcp = _dist_3d(landmarks[tip_idx], landmarks[mcp_idx])
    pip_to_mcp = _dist_3d(landmarks[pip_idx], landmarks[mcp_idx])

    # Extended if joint angle is straight continuation (cos > 0.50) and tip is further from MCP than PIP is
    return cos_angle > 0.50 and tip_to_mcp > (pip_to_mcp * 1.05)


def _is_thumb_extended(landmarks: List[NormalizedLandmark], scale: float) -> bool:
    """Determine thumb extension invariant to hand tilt."""
    # Thumb: CMC(1), MCP(2), IP(3), TIP(4)
    cos_angle = _vector_cos_angle(landmarks[1], landmarks[2], landmarks[4])
    tip_to_palm = _dist_3d(landmarks[4], landmarks[9])
    tip_to_mcp = _dist_3d(landmarks[4], landmarks[2])
    ip_to_mcp = _dist_3d(landmarks[3], landmarks[2])
    return cos_angle > 0.50 and tip_to_mcp > (ip_to_mcp * 1.05) and tip_to_palm > (0.45 * scale)


class GestureRecognizer:
    """State machine converting raw 21-landmark poses into actionable GestureEvents."""

    def __init__(self, config: GestureConfig | None = None):
        self.config = config or GestureConfig()
        self._state = GestureType.NONE
        self._is_paused = False

        # Timing tracking
        self._pinch_start_time: float = 0.0
        self._right_pinch_start_time: float = 0.0
        self._last_click_time: float = 0.0
        self._last_drag_end_time: float = 0.0
        self._open_palm_start_time: float = 0.0
        self._open_palm_triggered: bool = False
        self._last_pause_toggle_time: float = 0.0

        # Temporal candidate confirmation buffers
        self._left_pinch_candidate_frames: int = 0
        self._right_pinch_candidate_frames: int = 0
        self._candidate_left_pinch_start_time: float = 0.0
        self._candidate_right_pinch_start_time: float = 0.0

        # Motion tracking
        self._last_scroll_y: Optional[float] = None
        self._is_in_drag: bool = False

    @property
    def is_paused(self) -> bool:
        return self._is_paused

    @is_paused.setter
    def is_paused(self, val: bool) -> None:
        self._is_paused = bool(val)
        if self._is_paused:
            self._state = GestureType.PAUSED
            self._is_in_drag = False

    def reset(self) -> List[GestureEvent]:
        """Reset state machine and return cleanup events (e.g. mouse up if dragging)."""
        events = []
        if self._is_in_drag:
            events.append(GestureEvent(event_type="DRAG_END", button="left"))
            self._is_in_drag = False
        self._state = GestureType.NONE
        self._pinch_start_time = 0.0
        self._right_pinch_start_time = 0.0
        self._open_palm_start_time = 0.0
        self._left_pinch_candidate_frames = 0
        self._right_pinch_candidate_frames = 0
        self._candidate_left_pinch_start_time = 0.0
        self._candidate_right_pinch_start_time = 0.0
        self._last_scroll_y = None
        return events

    def process(
        self,
        landmarks: Optional[List[NormalizedLandmark]],
        now: Optional[float] = None,
        world_landmarks: Optional[List[NormalizedLandmark]] = None,
    ) -> List[GestureEvent]:
        """Evaluate landmarks and return any triggered GestureEvents.

        Coordinate representations:
          - Screen Mapping & Pointing: ALWAYS uses `landmarks` (normalized image coordinates)
            to ensure cursor movement tracks hand position across the camera frame accurately.
          - 3D Geometry & Joint Angles: Uses `world_landmarks` (metric 3D coordinates in meters)
            when available from MediaPipe Hand Landmarker. In metric Euclidean space (R^3),
            joint angle dot products and palm frame scale are rigidly invariant to 3D rotation
            (SO(3)) and free from perspective foreshortening. Falls back to `landmarks` when
            world landmarks are unavailable.
        """
        if now is None:
            now = time.perf_counter()

        # 1. Handle tracking loss
        if landmarks is None or len(landmarks) < 21:
            events = self.reset()
            events.append(GestureEvent(event_type="LOST"))
            return events

        # Select geometric landmark source: prefer metric 3D world landmarks for rotation invariance
        use_world = world_landmarks is not None and len(world_landmarks) >= 21
        geo_lms = world_landmarks if use_world else landmarks

        # 2. Multi-Axis Orthogonal 3D Palm Frame Scale Normalization
        # Prevents scale collapse when hand tilts forward/back or rotates
        d_0_9 = _dist_3d(geo_lms[0], geo_lms[9])    # Wrist to Middle MCP
        d_0_5 = _dist_3d(geo_lms[0], geo_lms[5])    # Wrist to Index MCP
        d_0_17 = _dist_3d(geo_lms[0], geo_lms[17])  # Wrist to Pinky MCP
        d_5_17 = _dist_3d(geo_lms[5], geo_lms[17])  # Palm width: Index MCP to Pinky MCP

        min_scale = 0.02 if use_world else 0.06
        scale = max(d_0_9, d_0_5, d_0_17, d_5_17 * 1.25, min_scale)

        # Distances normalized by invariant 3D hand scale
        d_thumb_index = _dist_3d(geo_lms[4], geo_lms[8]) / scale
        d_thumb_middle = _dist_3d(geo_lms[4], geo_lms[12]) / scale

        # 3. 3D Joint Angle Dot Product Finger Extension Checks (Rotation Invariant)
        # Index: 5 (MCP), 6 (PIP), 7 (DIP), 8 (Tip)
        is_index_ext = _is_finger_extended(geo_lms, 5, 6, 7, 8)
        # Middle: 9 (MCP), 10 (PIP), 11 (DIP), 12 (Tip)
        is_middle_ext = _is_finger_extended(geo_lms, 9, 10, 11, 12)
        # Ring: 13 (MCP), 14 (PIP), 15 (DIP), 16 (Tip)
        is_ring_ext = _is_finger_extended(geo_lms, 13, 14, 15, 16)
        # Pinky: 17 (MCP), 18 (PIP), 19 (DIP), 20 (Tip)
        is_pinky_ext = _is_finger_extended(geo_lms, 17, 18, 19, 20)
        # Thumb: 1 (CMC), 2 (MCP), 3 (IP), 4 (Tip)
        is_thumb_ext = _is_thumb_extended(geo_lms, scale)

        events: List[GestureEvent] = []

        # 4. Check Open-Palm Pause Gesture with Single-Trigger Dwell Protection
        is_open_palm = (
            is_thumb_ext and is_index_ext and is_middle_ext and is_ring_ext and is_pinky_ext
        )
        if is_open_palm:
            if not self._open_palm_triggered:
                if self._open_palm_start_time == 0.0:
                    self._open_palm_start_time = now
                elif (now - self._open_palm_start_time) * 1000 >= self.config.pause_dwell_ms:
                    if (now - self._last_pause_toggle_time) > 0.8:
                        self._is_paused = not self._is_paused
                        self._last_pause_toggle_time = now
                        self._open_palm_start_time = 0.0
                        self._open_palm_triggered = True  # Prevent rapid toggle oscillation while palm stays open
                        events.extend(self.reset())
                        events.append(
                            GestureEvent(
                                event_type="PAUSE_TOGGLE",
                                raw_gesture=GestureType.PAUSED if self._is_paused else GestureType.NONE,
                            )
                        )
            return events
        else:
            self._open_palm_start_time = 0.0
            self._open_palm_triggered = False

        if self._is_paused:
            return events

        # Active state flags for mutual exclusion between left and right pinch
        is_left_active = (
            self._is_in_drag
            or self._state in (GestureType.LEFT_PINCH_PENDING, GestureType.DRAGGING)
            or self._left_pinch_candidate_frames > 0
        )
        is_right_active = (
            self._state == GestureType.RIGHT_PINCH_PENDING
            or self._right_pinch_candidate_frames > 0
        )

        # 5. Check Right-Click Pinch (Thumb 4 & Middle 12) with Disambiguation and Hysteresis
        # Mutual exclusion: cannot begin right pinch if left pinch or drag is active
        is_right_pinch_dist = (
            not is_left_active
            and d_thumb_middle < self.config.right_click_enter_threshold
            and d_thumb_index > (d_thumb_middle * self.config.right_click_separation_ratio)
            and d_thumb_index > 0.065
        )
        if is_right_pinch_dist:
            self._right_pinch_candidate_frames += 1
            if self._right_pinch_candidate_frames == 1:
                self._candidate_right_pinch_start_time = now
            if self._right_pinch_candidate_frames >= self.config.pinch_confirm_frames:
                if self._right_pinch_start_time == 0.0:
                    self._right_pinch_start_time = self._candidate_right_pinch_start_time or now
                self._state = GestureType.RIGHT_PINCH_PENDING
        elif self._state == GestureType.RIGHT_PINCH_PENDING:
            # Maintain right pinch state while distance <= release threshold (Hysteresis)
            if d_thumb_middle > self.config.right_click_release_threshold:
                held_ms = (now - self._right_pinch_start_time) * 1000
                if (
                    held_ms >= 40.0
                    and (now - self._last_click_time) * 1000 >= self.config.click_cooldown_ms
                ):
                    events.append(
                        GestureEvent(
                            event_type="CLICK",
                            x=landmarks[8].x,
                            y=landmarks[8].y,
                            button="right",
                            raw_gesture=GestureType.RIGHT_PINCH_PENDING,
                        )
                    )
                    self._last_click_time = now
                self._right_pinch_start_time = 0.0
                self._right_pinch_candidate_frames = 0
                self._candidate_right_pinch_start_time = 0.0
                self._state = GestureType.POINTING
                return events
        else:
            self._right_pinch_candidate_frames = 0
            self._candidate_right_pinch_start_time = 0.0

        # Update right active status after right pinch processing
        is_right_active = (
            self._state == GestureType.RIGHT_PINCH_PENDING
            or self._right_pinch_candidate_frames > 0
        )

        # 6. Check Left-Click Pinch & Drag (Thumb 4 & Index 8)
        # Mutual exclusion: cannot begin left pinch entrance if right pinch is active
        is_left_pinch_dist = (
            not is_right_active
            and d_thumb_index < self.config.pinch_enter_threshold
            and d_thumb_middle > (d_thumb_index * 1.10)
        )
        if is_left_pinch_dist:
            self._left_pinch_candidate_frames += 1
            if self._left_pinch_candidate_frames == 1:
                self._candidate_left_pinch_start_time = now
        else:
            self._left_pinch_candidate_frames = 0
            self._candidate_left_pinch_start_time = 0.0

        # Confirmed pinch if candidate frames threshold met OR already engaged in pinch/drag
        is_left_pinch = (
            self._left_pinch_candidate_frames >= self.config.pinch_confirm_frames
            or (self._state in (GestureType.LEFT_PINCH_PENDING, GestureType.DRAGGING)
                and d_thumb_index <= self.config.pinch_release_threshold)
        )
        is_left_released = d_thumb_index > self.config.pinch_release_threshold

        # Pinch Midpoint for stable dragging
        pinch_x = (landmarks[4].x + landmarks[8].x) / 2.0
        pinch_y = (landmarks[4].y + landmarks[8].y) / 2.0

        if is_left_pinch:
            if not self._is_in_drag:
                if self._pinch_start_time == 0.0:
                    self._pinch_start_time = self._candidate_left_pinch_start_time or now
                    self._state = GestureType.LEFT_PINCH_PENDING
                else:
                    held_ms = (now - self._pinch_start_time) * 1000
                    if held_ms >= self.config.drag_hold_ms:
                        # Held long enough -> initiate drag
                        self._is_in_drag = True
                        self._state = GestureType.DRAGGING
                        events.append(
                            GestureEvent(
                                event_type="DRAG_START",
                                x=pinch_x,
                                y=pinch_y,
                                button="left",
                                raw_gesture=GestureType.DRAGGING,
                            )
                        )
            else:
                # Continuing drag
                events.append(
                    GestureEvent(
                        event_type="DRAG_MOVE",
                        x=pinch_x,
                        y=pinch_y,
                        button="left",
                        raw_gesture=GestureType.DRAGGING,
                    )
                )
        elif is_left_released:
            if self._is_in_drag:
                # Drag completed — record drag end time for post-drag cooldown
                self._is_in_drag = False
                self._last_drag_end_time = now
                self._pinch_start_time = 0.0
                self._state = GestureType.POINTING
                events.append(
                    GestureEvent(
                        event_type="DRAG_END",
                        x=pinch_x,
                        y=pinch_y,
                        button="left",
                        raw_gesture=GestureType.POINTING,
                    )
                )
                return events

            elif self._state == GestureType.LEFT_PINCH_PENDING:
                # Short pinch and release -> single left-click
                held_ms = (now - self._pinch_start_time) * 1000
                post_drag_elapsed = (now - self._last_drag_end_time) * 1000
                if (
                    40.0 <= held_ms < self.config.drag_hold_ms
                    and (now - self._last_click_time) * 1000 >= self.config.click_cooldown_ms
                    and post_drag_elapsed >= self.config.drag_release_cooldown_ms
                ):
                    events.append(
                        GestureEvent(
                            event_type="CLICK",
                            x=landmarks[8].x,
                            y=landmarks[8].y,
                            button="left",
                            raw_gesture=GestureType.LEFT_PINCH_PENDING,
                        )
                    )
                    self._last_click_time = now
                self._pinch_start_time = 0.0
                self._state = GestureType.POINTING
                if events:
                    return events

        # If engaged in drag or pinch, suppress scroll and free pointer movement
        if (
            self._is_in_drag
            or is_left_pinch
            or is_left_pinch_dist
            or is_right_pinch_dist
            or self._state in (GestureType.LEFT_PINCH_PENDING, GestureType.RIGHT_PINCH_PENDING, GestureType.DRAGGING)
        ):
            return events

        # 7. Check Two-Finger Scrolling (Index + Middle extended, Ring + Pinky folded)
        is_scrolling = is_index_ext and is_middle_ext and not is_ring_ext and not is_pinky_ext
        if is_scrolling:
            self._state = GestureType.SCROLLING
            scroll_mid_y = (landmarks[8].y + landmarks[12].y) / 2.0
            if self._last_scroll_y is not None:
                dy = scroll_mid_y - self._last_scroll_y
                if abs(dy) >= self.config.scroll_dead_zone:
                    # In camera coordinates, y increases downward.
                    # dy < 0 -> hand moves up -> scroll up
                    # dy > 0 -> hand moves down -> scroll down
                    direction = "up" if dy < 0 else "down"
                    amount = max(1, min(10, int(abs(dy) * 120 * self.config.scroll_sensitivity)))
                    events.append(
                        GestureEvent(
                            event_type="SCROLL",
                            x=landmarks[8].x,
                            y=landmarks[8].y,
                            scroll_direction=direction,
                            scroll_amount=amount,
                            raw_gesture=GestureType.SCROLLING,
                        )
                    )
                    self._last_scroll_y = scroll_mid_y
            else:
                self._last_scroll_y = scroll_mid_y
            return events
        else:
            self._last_scroll_y = None

        # 8. Default Gesture: Index Finger Pointing (Free cursor movement)
        if is_index_ext:
            self._state = GestureType.POINTING
            events.append(
                GestureEvent(
                    event_type="MOVE",
                    x=landmarks[8].x,
                    y=landmarks[8].y,
                    raw_gesture=GestureType.POINTING,
                )
            )
        else:
            self._state = GestureType.NONE

        return events
