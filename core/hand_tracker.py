"""
core/hand_tracker.py — Webcam acquisition and MediaPipe Hand Landmarker integration.

Responsible for:
  1. Opening and managing the camera via OpenCV (CAP_DSHOW on Windows).
  2. Initializing Google MediaPipe Hand Landmarker using the official Tasks Python API.
  3. Extracting 21 normalized hand landmarks per frame with low latency (< 15 ms).
  4. Rendering HUD-styled hand skeleton annotations for the preview stream.
  5. Providing clean, idempotent start/stop resource cleanup.
"""
from __future__ import annotations

import platform
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Tuple

import cv2
import numpy as np

from core.gesture_config import GestureConfig

# Hand skeleton connections (standard MediaPipe Hand topology)
HAND_CONNECTIONS = (
    # Palm
    (0, 1), (1, 2), (2, 3), (3, 4),        # Thumb
    (0, 5), (5, 6), (6, 7), (7, 8),        # Index
    (5, 9), (9, 10), (10, 11), (11, 12),   # Middle
    (9, 13), (13, 14), (14, 15), (15, 16), # Ring
    (13, 17), (17, 18), (18, 19), (19, 20),# Pinky
    (0, 17),                               # Base palm closure
)

# HUD Palette for annotations (BGR for OpenCV)
HUD_CYAN = (235, 206, 135)   # #87CEEB in BGR -> (235, 206, 135)
HUD_BLUE = (255, 144, 30)    # Active cyan/blue
HUD_GOLD = (0, 215, 255)     # Pinch / active gesture highlight
HUD_WHITE = (240, 240, 240)
HUD_RED = (80, 80, 255)      # Warning / paused


@dataclass(frozen=True)
class NormalizedLandmark:
    x: float
    y: float
    z: float


def get_default_model_path() -> Path:
    base = Path(__file__).resolve().parent.parent
    return base / "assets" / "models" / "hand_landmarker.task"


class HandTracker:
    """Manages OpenCV webcam capture and MediaPipe HandLandmarker inference."""

    def __init__(self, config: GestureConfig | None = None, model_path: Path | None = None):
        self.config = config or GestureConfig()
        self.model_path = model_path or get_default_model_path()
        self._cap: Optional[cv2.VideoCapture] = None
        self._detector: Any = None
        self._lock = threading.Lock()
        self._is_running = False
        self._last_timestamp_ms = 0

    @property
    def is_running(self) -> bool:
        return self._is_running

    def is_available(self) -> Tuple[bool, str]:
        """Check if MediaPipe library and model asset are ready."""
        try:
            from mediapipe.tasks import python
            from mediapipe.tasks.python import vision
        except (ImportError, AttributeError):
            return False, "MediaPipe is not installed. Run: pip install -r requirements-gesture.txt"

        if not self.model_path.exists():
            return False, (
                f"MediaPipe model asset missing at {self.model_path}. "
                "Run: py -3.13 assets/models/download_model.py"
            )
        if self.model_path.stat().st_size < 1_000_000:
            return False, f"Model file is corrupted or empty ({self.model_path.stat().st_size} bytes)."
        return True, ""

    def start(self) -> Tuple[bool, str]:
        """Initialize camera and detector. Thread-safe and idempotent."""
        with self._lock:
            if self._is_running:
                return True, "Already running"

            ok, why = self.is_available()
            if not ok:
                return False, why

            # 1. Initialize MediaPipe Detector
            try:
                from mediapipe.tasks import python
                from mediapipe.tasks.python import vision

                base_options = python.BaseOptions(
                    model_asset_path=str(self.model_path)
                )
                options = vision.HandLandmarkerOptions(
                    base_options=base_options,
                    running_mode=vision.RunningMode.VIDEO,
                    num_hands=1,
                    min_hand_detection_confidence=0.55,
                    min_hand_presence_confidence=0.55,
                    min_tracking_confidence=0.55,
                )
                self._detector = vision.HandLandmarker.create_from_options(options)
            except Exception as e:
                self.stop()
                return False, f"Failed to initialize MediaPipe detector: {e}"

            # 2. Initialize Camera
            backend = cv2.CAP_DSHOW if platform.system() == "Windows" else cv2.CAP_ANY
            cap = cv2.VideoCapture(self.config.camera_index, backend)
            if not cap.isOpened():
                # Fallback to index 0 with generic backend
                cap.release()
                cap = cv2.VideoCapture(0)

            if not cap.isOpened():
                self.stop()
                return False, f"Could not open camera at index {self.config.camera_index}"

            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.config.camera_width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.config.camera_height)
            cap.set(cv2.CAP_PROP_FPS, self.config.target_fps)

            # Warmup camera (read and discard first few auto-exposure frames)
            for _ in range(3):
                cap.read()

            self._cap = cap
            self._is_running = True
            self._last_timestamp_ms = int(time.time() * 1000)
            return True, "AirControl hand tracker started"

    def stop(self) -> None:
        """Release camera and detector resources cleanly. Idempotent."""
        with self._lock:
            self._is_running = False
            if self._cap is not None:
                try:
                    self._cap.release()
                except Exception:
                    pass
                self._cap = None

            if self._detector is not None:
                try:
                    self._detector.close()
                except Exception:
                    pass
                self._detector = None

    def read_frame(
        self,
    ) -> Tuple[bool, Optional[np.ndarray], Optional[List[NormalizedLandmark]]]:
        """Capture a frame, mirror if configured, and extract hand landmarks.
        
        Returns:
            (success, frame_bgr, landmarks_list)
        """
        with self._lock:
            if not self._is_running or self._cap is None or self._detector is None:
                return False, None, None

            ret, frame = self._cap.read()
            if not ret or frame is None:
                return False, None, None

            if self.config.mirror_camera:
                frame = cv2.flip(frame, 1)

            # Convert BGR to RGB for MediaPipe
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

            import mediapipe as mp

            mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)

            # Ensure monotonically increasing timestamp for VIDEO mode
            now_ms = int(time.time() * 1000)
            if now_ms <= self._last_timestamp_ms:
                now_ms = self._last_timestamp_ms + 1
            self._last_timestamp_ms = now_ms

            try:
                result = self._detector.detect_for_video(mp_image, now_ms)
            except Exception as e:
                # Handle occasional frame drop / timestamp hiccup gracefully
                return True, frame, None

            landmarks = None
            self._last_world_landmarks = None
            if result.hand_landmarks and len(result.hand_landmarks) > 0:
                raw_landmarks = result.hand_landmarks[0]
                landmarks = [
                    NormalizedLandmark(x=lm.x, y=lm.y, z=lm.z)
                    for lm in raw_landmarks
                ]
            if hasattr(result, "hand_world_landmarks") and result.hand_world_landmarks and len(result.hand_world_landmarks) > 0:
                raw_world = result.hand_world_landmarks[0]
                self._last_world_landmarks = [
                    NormalizedLandmark(x=lm.x, y=lm.y, z=lm.z)
                    for lm in raw_world
                ]

            return True, frame, landmarks

    def get_world_landmarks(self) -> Optional[List[NormalizedLandmark]]:
        """Return real-world 3D metric landmarks (in meters) from the most recent detection, if available."""
        return self._last_world_landmarks

    def annotate_frame(
        self,
        frame: np.ndarray,
        landmarks: Optional[List[NormalizedLandmark]],
        gesture_label: str = "",
        is_paused: bool = False,
    ) -> np.ndarray:
        """Render HUD-style skeleton and landmark visualization onto frame."""
        h, w = frame.shape[:2]
        annotated = frame.copy()

        # 1. Draw Active Region Box
        xmin, ymin, xmax, ymax = self.config.active_region
        rx1, ry1 = int(xmin * w), int(ymin * h)
        rx2, ry2 = int(xmax * w), int(ymax * h)
        box_color = (60, 60, 100) if not is_paused else (40, 40, 120)
        cv2.rectangle(annotated, (rx1, ry1), (rx2, ry2), box_color, 1, cv2.LINE_AA)

        if landmarks is not None and len(landmarks) >= 21:
            coords = [(int(lm.x * w), int(lm.y * h)) for lm in landmarks]

            # 2. Draw Skeleton Bones
            bone_color = HUD_CYAN if not is_paused else (120, 120, 120)
            for idx1, idx2 in HAND_CONNECTIONS:
                pt1, pt2 = coords[idx1], coords[idx2]
                cv2.line(annotated, pt1, pt2, bone_color, 1, cv2.LINE_AA)

            # 3. Draw Landmark Joints
            joint_color = HUD_BLUE if not is_paused else (90, 90, 90)
            for i, (cx, cy) in enumerate(coords):
                r = 3
                if i in (4, 8, 12):  # Thumb, Index, Middle tips
                    r = 5
                cv2.circle(annotated, (cx, cy), r, joint_color, -1, cv2.LINE_AA)
                cv2.circle(annotated, (cx, cy), r, HUD_WHITE, 1, cv2.LINE_AA)

            # 4. Highlight Primary Pointer (Index Fingertip #8)
            ix, iy = coords[8]
            cv2.circle(annotated, (ix, iy), 8, HUD_GOLD, 2, cv2.LINE_AA)

        # 5. Overlay Gesture Status Text
        status_text = f"AIRCONTROL: {gesture_label}" if gesture_label else "AIRCONTROL"
        if is_paused:
            status_text = "AIRCONTROL: PAUSED"
            text_color = HUD_RED
        else:
            text_color = HUD_CYAN

        cv2.putText(
            annotated,
            status_text,
            (12, 28),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            text_color,
            2,
            cv2.LINE_AA,
        )
        return annotated
