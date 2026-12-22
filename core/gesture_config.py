"""
core/gesture_config.py — Configuration and calibration settings for JARVIS AirControl.

Integrates with memory.config_manager to persist user settings safely in config/api_keys.json
under the 'plugin_config.aircontrol' namespace, ensuring atomic file operations and
mutex protection.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Tuple


@dataclass
class GestureConfig:
    """Configuration for JARVIS AirControl gesture recognition and desktop actuation."""

    # Startup & Hardware
    enabled_on_startup: bool = False
    camera_index: int = 0
    camera_width: int = 640
    camera_height: int = 480
    target_fps: int = 30
    mirror_camera: bool = True

    # Tracking & Mapping
    cursor_sensitivity: float = 1.3
    smoothing_factor: float = 0.65  # 0.0: maximum lag/smooth, 1.0: raw
    deadzone_radius: float = 2.5     # screen pixels
    preset: str = "balanced"        # "precise" | "balanced" | "fast"
    one_euro_min_cutoff: float = 0.8
    one_euro_beta: float = 0.015
    # Active camera box [x_min, y_min, x_max, y_max] mapped to 0..1 screen coordinates
    active_region: Tuple[float, float, float, float] = (0.15, 0.15, 0.85, 0.85)
    # Optional 4-corner calibration points: [TL, TR, BR, BL] as [(x, y), ...]
    calibration_points: list[Tuple[float, float]] = field(default_factory=list)

    # Click & Drag Thresholds (normalized relative to palm length)
    pinch_enter_threshold: float = 0.060
    pinch_release_threshold: float = 0.080
    pinch_confirm_frames: int = 2
    right_click_enter_threshold: float = 0.060
    right_click_release_threshold: float = 0.080
    right_click_separation_ratio: float = 1.35
    drag_hold_ms: int = 350
    drag_release_cooldown_ms: int = 200
    click_cooldown_ms: int = 250

    # Scrolling
    scroll_dead_zone: float = 0.012
    scroll_sensitivity: float = 1.0

    # Pause & Safety
    pause_dwell_ms: int = 800
    emergency_hotkey: str = "ctrl+alt+g"

    # UI Feedback
    show_preview: bool = False

    def validate(self) -> GestureConfig:
        """Clamp parameters within safe operational bounds."""
        self.camera_index = max(0, min(10, int(self.camera_index)))
        self.camera_width = max(320, min(1920, int(self.camera_width)))
        self.camera_height = max(240, min(1080, int(self.camera_height)))
        self.target_fps = max(15, min(60, int(self.target_fps)))
        self.cursor_sensitivity = max(0.2, min(4.0, float(self.cursor_sensitivity)))
        self.smoothing_factor = max(0.05, min(0.95, float(self.smoothing_factor)))
        self.deadzone_radius = max(0.0, min(30.0, float(self.deadzone_radius)))

        self.preset = self.preset.lower() if self.preset in ("precise", "balanced", "fast") else "balanced"
        self.one_euro_min_cutoff = max(0.1, min(5.0, float(self.one_euro_min_cutoff)))
        self.one_euro_beta = max(0.0001, min(0.2, float(self.one_euro_beta)))
        self.pinch_confirm_frames = max(1, min(5, int(self.pinch_confirm_frames)))
        self.right_click_separation_ratio = max(1.1, min(2.5, float(self.right_click_separation_ratio)))
        self.drag_release_cooldown_ms = max(50, min(800, int(self.drag_release_cooldown_ms)))

        # Validate active region bounds
        xmin, ymin, xmax, ymax = self.active_region
        xmin = max(0.0, min(0.40, float(xmin)))
        ymin = max(0.0, min(0.40, float(ymin)))
        xmax = max(0.60, min(1.0, float(xmax)))
        ymax = max(0.60, min(1.0, float(ymax)))
        self.active_region = (xmin, ymin, xmax, ymax)

        # Validate calibration points if provided (must be 4 points in [0..1] range)
        valid_calib: list[Tuple[float, float]] = []
        if isinstance(self.calibration_points, (list, tuple)) and len(self.calibration_points) == 4:
            for pt in self.calibration_points:
                if isinstance(pt, (list, tuple)) and len(pt) == 2:
                    valid_calib.append((max(0.0, min(1.0, float(pt[0]))), max(0.0, min(1.0, float(pt[1])))))
        self.calibration_points = valid_calib

        self.pinch_enter_threshold = max(0.02, min(0.15, float(self.pinch_enter_threshold)))
        self.pinch_release_threshold = max(
            self.pinch_enter_threshold + 0.005,
            min(0.20, float(self.pinch_release_threshold)),
        )
        self.right_click_enter_threshold = max(0.02, min(0.15, float(self.right_click_enter_threshold)))
        self.right_click_release_threshold = max(
            self.right_click_enter_threshold + 0.005,
            min(0.20, float(self.right_click_release_threshold)),
        )

        self.drag_hold_ms = max(150, min(1200, int(self.drag_hold_ms)))
        self.click_cooldown_ms = max(100, min(1000, int(self.click_cooldown_ms)))
        self.scroll_dead_zone = max(0.002, min(0.08, float(self.scroll_dead_zone)))
        self.scroll_sensitivity = max(0.2, min(5.0, float(self.scroll_sensitivity)))
        self.pause_dwell_ms = max(300, min(2500, int(self.pause_dwell_ms)))
        return self

    def apply_preset(self, name: str) -> GestureConfig:
        """Apply a pre-tuned responsiveness / stability preset."""
        name = name.lower()
        if name == "precise":
            self.preset = "precise"
            self.cursor_sensitivity = 1.0
            self.smoothing_factor = 0.85
            self.deadzone_radius = 4.0
            self.one_euro_min_cutoff = 0.4
            self.one_euro_beta = 0.005
            self.pinch_confirm_frames = 2
        elif name == "fast":
            self.preset = "fast"
            self.cursor_sensitivity = 1.7
            self.smoothing_factor = 0.45
            self.deadzone_radius = 1.0
            self.one_euro_min_cutoff = 1.5
            self.one_euro_beta = 0.040
            self.pinch_confirm_frames = 2
        else:  # balanced
            self.preset = "balanced"
            self.cursor_sensitivity = 1.3
            self.smoothing_factor = 0.65
            self.deadzone_radius = 2.5
            self.one_euro_min_cutoff = 0.8
            self.one_euro_beta = 0.015
            self.pinch_confirm_frames = 2
        return self.validate()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["active_region"] = list(self.active_region)
        d["calibration_points"] = [list(pt) for pt in self.calibration_points]
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> GestureConfig:
        if not data or not isinstance(data, dict):
            return cls()
        fields = cls.__dataclass_fields__
        kwargs = {}
        for k, f_info in fields.items():
            if k in data:
                val = data[k]
                if k == "active_region" and isinstance(val, (list, tuple)) and len(val) == 4:
                    kwargs[k] = (float(val[0]), float(val[1]), float(val[2]), float(val[3]))
                elif k == "calibration_points" and isinstance(val, (list, tuple)):
                    calib = []
                    for pt in val:
                        if isinstance(pt, (list, tuple)) and len(pt) == 2:
                            calib.append((float(pt[0]), float(pt[1])))
                    kwargs[k] = calib
                else:
                    default_val = getattr(f_info, "default", None)
                    if default_val is not None and not isinstance(default_val, (list, tuple)) and type(default_val).__name__ != "_MISSING_TYPE":
                        try:
                            kwargs[k] = type(default_val)(val)
                        except Exception:
                            kwargs[k] = val
                    else:
                        kwargs[k] = val
        inst = cls(**kwargs)
        return inst.validate()


def load_gesture_config() -> GestureConfig:
    """Load configuration from config/api_keys.json via memory.config_manager."""
    try:
        from memory.config_manager import get_plugin_config
        raw = get_plugin_config("aircontrol")
        cfg = GestureConfig.from_dict(raw)
        return cfg
    except Exception as e:
        print(f"[AirControl] Warning: Failed to load config ({e}), using defaults")
        return GestureConfig()


def save_gesture_config(cfg: GestureConfig) -> None:
    """Persist validated configuration via memory.config_manager."""
    try:
        from memory.config_manager import save_plugin_config
        cfg.validate()
        save_plugin_config("aircontrol", cfg.to_dict())
    except Exception as e:
        print(f"[AirControl] Error saving config: {e}")
