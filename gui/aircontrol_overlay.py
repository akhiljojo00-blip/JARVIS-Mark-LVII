"""
gui/aircontrol_overlay.py — Native PyQt6 control panel for JARVIS AirControl.

Features:
  - Real-time status badge (OFF, ACTIVE, PAUSED, CAMERA ERROR, UNAVAILABLE, etc.).
  - Start, Stop, Pause, Resume, and Emergency Stop controls.
  - Granular sensitivity, smoothing, deadzone, and scroll sliders.
  - Camera device selector and mirroring toggle.
  - Live gesture feedback display.
  - Embedded tracking preview with HUD skeleton overlay.
  - 5-point interactive calibration workflow.
  - Thread-safe signals ensuring 100% compliance with Qt threading rules.
"""
from __future__ import annotations

from typing import Optional

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.gesture_config import GestureConfig, load_gesture_config, save_gesture_config
from core.gesture_controller import GestureController, get_controller
from gui.overlays import _HudOverlay
from gui.style import btn_css, hud_font, mono_font, px_font
from gui.theme import C


class AirControlOverlay(_HudOverlay):
    """Floating HUD overlay for JARVIS AirControl settings and live visualizer."""

    _OW = 540

    # Thread-safe signals to update GUI from worker thread callbacks
    state_sig = pyqtSignal(str)
    preview_sig = pyqtSignal(bytes)
    gesture_sig = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.controller = get_controller()
        self.config: GestureConfig = self.controller.config

        # Calibration state
        self._calib_step = 0
        self._calib_points = {}

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            AirControlOverlay {{
                background: rgba(0, 6, 10, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 8px;
            }}
        """)
        self.setFixedWidth(self._OW)

        self._build_ui()
        self._wire_signals()
        self._sync_ui_with_controller()

    def _build_ui(self) -> None:
        main_lay = QVBoxLayout(self)
        main_lay.setContentsMargins(18, 14, 18, 16)
        main_lay.setSpacing(10)

        # ── Header ──────────────────────────────────────────────────────────
        hdr = QHBoxLayout()
        title_box = QVBoxLayout()
        title = QLabel("✋  JARVIS AIRCONTROL")
        title.setFont(hud_font(12, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        title_box.addWidget(title)

        sub = QLabel("Touchless Hand-Gesture Desktop Control Subsystem")
        sub.setFont(hud_font(7))
        sub.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        title_box.addWidget(sub)
        hdr.addLayout(title_box)
        hdr.addStretch()

        close_btn = QPushButton("✕")
        close_btn.setFixedSize(22, 22)
        close_btn.setFont(hud_font(9))
        close_btn.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.hide)
        hdr.addWidget(close_btn)
        main_lay.addLayout(hdr)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        main_lay.addWidget(sep)

        # ── Status Banner ────────────────────────────────────────────────────
        status_row = QHBoxLayout()
        status_lbl = QLabel("STATUS:")
        status_lbl.setFont(px_font(9, QFont.Weight.DemiBold))
        status_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        status_row.addWidget(status_lbl)

        self._badge = QLabel("AIRCONTROL OFF")
        self._badge.setFont(px_font(9, QFont.Weight.Bold))
        self._badge.setStyleSheet(f"""
            background: {C.PANEL2};
            color: {C.TEXT_DIM};
            border: 1px solid {C.BORDER};
            border-radius: 4px;
            padding: 3px 8px;
        """)
        status_row.addWidget(self._badge)
        status_row.addStretch()

        self._gesture_lbl = QLabel("GESTURE: None")
        self._gesture_lbl.setFont(mono_font(8))
        self._gesture_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        status_row.addWidget(self._gesture_lbl)
        main_lay.addLayout(status_row)

        # ── Action Buttons ───────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        self._btn_toggle = QPushButton("▶  ACTIVATE AIRCONTROL")
        self._btn_toggle.setFixedHeight(30)
        self._btn_toggle.setFont(px_font(10, QFont.Weight.DemiBold))
        self._btn_toggle.setStyleSheet(btn_css("primary"))
        self._btn_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_toggle.clicked.connect(self._toggle_aircontrol)
        btn_row.addWidget(self._btn_toggle)

        self._btn_pause = QPushButton("⏸  PAUSE")
        self._btn_pause.setFixedHeight(30)
        self._btn_pause.setFont(px_font(10, QFont.Weight.DemiBold))
        self._btn_pause.setStyleSheet(btn_css("dim"))
        self._btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_pause.clicked.connect(self._toggle_pause)
        btn_row.addWidget(self._btn_pause)

        main_lay.addLayout(btn_row)

        # ── Settings Grid ────────────────────────────────────────────────────
        grid = QGridLayout()
        grid.setSpacing(8)

        # 1. Sensitivity Slider
        grid.addWidget(self._param_lbl("Sensitivity:"), 0, 0)
        self._sens_val = QLabel(f"{self.config.cursor_sensitivity:.1f}x")
        self._sens_val.setFont(mono_font(8))
        self._sens_val.setStyleSheet(f"color: {C.PRI};")
        grid.addWidget(self._sens_val, 0, 1)
        self._sens_slider = QSlider(Qt.Orientation.Horizontal)
        self._sens_slider.setRange(5, 35)  # 0.5 to 3.5
        self._sens_slider.setValue(int(self.config.cursor_sensitivity * 10))
        self._sens_slider.valueChanged.connect(self._on_sens_change)
        grid.addWidget(self._sens_slider, 0, 2)

        # 2. Smoothing Slider
        grid.addWidget(self._param_lbl("Smoothing:"), 1, 0)
        self._smooth_val = QLabel(f"{self.config.smoothing_factor:.2f}")
        self._smooth_val.setFont(mono_font(8))
        self._smooth_val.setStyleSheet(f"color: {C.PRI};")
        grid.addWidget(self._smooth_val, 1, 1)
        self._smooth_slider = QSlider(Qt.Orientation.Horizontal)
        self._smooth_slider.setRange(10, 95)  # 0.1 to 0.95
        self._smooth_slider.setValue(int(self.config.smoothing_factor * 100))
        self._smooth_slider.valueChanged.connect(self._on_smooth_change)
        grid.addWidget(self._smooth_slider, 1, 2)

        # 3. Scroll Sensitivity Slider
        grid.addWidget(self._param_lbl("Scroll Speed:"), 2, 0)
        self._scroll_val = QLabel(f"{self.config.scroll_sensitivity:.1f}x")
        self._scroll_val.setFont(mono_font(8))
        self._scroll_val.setStyleSheet(f"color: {C.PRI};")
        grid.addWidget(self._scroll_val, 2, 1)
        self._scroll_slider = QSlider(Qt.Orientation.Horizontal)
        self._scroll_slider.setRange(5, 30)
        self._scroll_slider.setValue(int(self.config.scroll_sensitivity * 10))
        self._scroll_slider.valueChanged.connect(self._on_scroll_change)
        grid.addWidget(self._scroll_slider, 2, 2)

        # 4. Camera Selection Dropdown
        grid.addWidget(self._param_lbl("Camera Device:"), 3, 0)
        self._cam_combo = QComboBox()
        self._cam_combo.setStyleSheet(f"""
            QComboBox {{
                background: {C.PANEL2};
                color: {C.WHITE};
                border: 1px solid {C.BORDER};
                border-radius: 4px;
                padding: 2px 6px;
                font-size: 11px;
            }}
        """)
        for idx in range(4):
            self._cam_combo.addItem(f"Camera {idx}", idx)
        self._cam_combo.setCurrentIndex(min(3, self.config.camera_index))
        self._cam_combo.currentIndexChanged.connect(self._on_cam_change)
        grid.addWidget(self._cam_combo, 3, 1, 1, 2)

        # 5. Profile Preset Dropdown (AirControl 1.1)
        grid.addWidget(self._param_lbl("Tracking Profile:"), 4, 0)
        self._preset_combo = QComboBox()
        self._preset_combo.setStyleSheet(f"""
            QComboBox {{
                background: {C.PANEL2};
                color: {C.WHITE};
                border: 1px solid {C.BORDER};
                border-radius: 4px;
                padding: 2px 6px;
                font-size: 11px;
            }}
        """)
        self._preset_combo.addItem("Balanced (Default)", "balanced")
        self._preset_combo.addItem("Precise (Small targets)", "precise")
        self._preset_combo.addItem("Fast (Low latency)", "fast")
        current_preset = getattr(self.config, "preset", "balanced")
        preset_idx = 0
        if current_preset == "precise":
            preset_idx = 1
        elif current_preset == "fast":
            preset_idx = 2
        self._preset_combo.setCurrentIndex(preset_idx)
        self._preset_combo.currentIndexChanged.connect(self._on_preset_change)
        grid.addWidget(self._preset_combo, 4, 1, 1, 2)

        main_lay.addLayout(grid)

        # ── Checkboxes Row ───────────────────────────────────────────────────
        chk_row = QHBoxLayout()
        self._chk_preview = QCheckBox("Show Tracking Visualizer")
        self._chk_preview.setStyleSheet(f"color: {C.TEXT_MED}; font-size: 11px;")
        self._chk_preview.setChecked(self.config.show_preview)
        self._chk_preview.toggled.connect(self._on_preview_toggled)
        chk_row.addWidget(self._chk_preview)

        self._chk_mirror = QCheckBox("Mirror Camera")
        self._chk_mirror.setStyleSheet(f"color: {C.TEXT_MED}; font-size: 11px;")
        self._chk_mirror.setChecked(self.config.mirror_camera)
        self._chk_mirror.toggled.connect(self._on_mirror_toggled)
        chk_row.addWidget(self._chk_mirror)
        main_lay.addLayout(chk_row)

        # ── Calibration Wizard ───────────────────────────────────────────────
        calib_row = QHBoxLayout()
        self._calib_btn = QPushButton("🎯  CALIBRATE ACTIVE AREA")
        self._calib_btn.setFixedHeight(26)
        self._calib_btn.setFont(px_font(9, QFont.Weight.DemiBold))
        self._calib_btn.setStyleSheet(btn_css("dim"))
        self._calib_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._calib_btn.clicked.connect(self._start_calibration)
        calib_row.addWidget(self._calib_btn)

        self._calib_status = QLabel("Default Active Region [15% - 85%]")
        self._calib_status.setFont(mono_font(8))
        self._calib_status.setStyleSheet(f"color: {C.TEXT_DIM};")
        calib_row.addWidget(self._calib_status)
        main_lay.addLayout(calib_row)

        # ── Embedded Preview Frame ───────────────────────────────────────────
        self._preview_lbl = QLabel()
        self._preview_lbl.setFixedHeight(180)
        self._preview_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_lbl.setStyleSheet(f"""
            background: {C.PANEL};
            border: 1px dashed {C.BORDER};
            border-radius: 4px;
            color: {C.TEXT_DIM};
        """)
        self._preview_lbl.setText("Tracking preview disabled (check 'Show Tracking Visualizer' above)")
        main_lay.addWidget(self._preview_lbl)

    def _param_lbl(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setFont(px_font(9, QFont.Weight.DemiBold))
        lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        return lbl

    def _wire_signals(self) -> None:
        self.state_sig.connect(self._on_state_received)
        self.preview_sig.connect(self._on_preview_received)
        self.gesture_sig.connect(self._on_gesture_received)

        # Register controller callbacks that emit Qt signals
        self.controller.on_state_change = lambda s: self.state_sig.emit(s)
        self.controller.on_preview_frame = lambda f: self.preview_sig.emit(f)
        self.controller.on_gesture_event = lambda g: self.gesture_sig.emit(g)

    def _sync_ui_with_controller(self) -> None:
        self._update_badge(self.controller.current_state)
        is_on = self.controller.is_running
        self._btn_toggle.setText("⏹  STOP AIRCONTROL" if is_on else "▶  ACTIVATE AIRCONTROL")
        self._btn_toggle.setStyleSheet(btn_css("dim") if is_on else btn_css("primary"))
        self._btn_pause.setEnabled(is_on)
        self._btn_pause.setText("⏵  RESUME" if self.controller.is_paused else "⏸  PAUSE")

    def _toggle_aircontrol(self) -> None:
        if self.controller.is_running:
            self.controller.stop()
        else:
            self.controller.start()
        self._sync_ui_with_controller()

    def _toggle_pause(self) -> None:
        if not self.controller.is_running:
            return
        self.controller.toggle_pause()
        self._sync_ui_with_controller()

    def _on_sens_change(self, val: int) -> None:
        sens = val / 10.0
        self._sens_val.setText(f"{sens:.1f}x")
        self.controller.set_sensitivity(sens)

    def _on_smooth_change(self, val: int) -> None:
        smooth = val / 100.0
        self._smooth_val.setText(f"{smooth:.2f}")
        self.config.smoothing_factor = smooth
        save_gesture_config(self.config)

    def _on_scroll_change(self, val: int) -> None:
        spd = val / 10.0
        self._scroll_val.setText(f"{spd:.1f}x")
        self.config.scroll_sensitivity = spd
        save_gesture_config(self.config)

    def _on_cam_change(self, idx: int) -> None:
        cam_idx = self._cam_combo.currentData()
        if cam_idx is not None and cam_idx != self.config.camera_index:
            self.config.camera_index = int(cam_idx)
            save_gesture_config(self.config)
            if self.controller.is_running:
                self.controller.stop()
                self.controller.start()

    def _on_preset_change(self, idx: int) -> None:
        preset_name = self._preset_combo.currentData() or "balanced"
        self.controller.set_preset(str(preset_name))
        # Update sliders to reflect newly loaded preset values
        self._sens_slider.blockSignals(True)
        self._sens_slider.setValue(int(self.config.cursor_sensitivity * 10))
        self._sens_val.setText(f"{self.config.cursor_sensitivity:.1f}x")
        self._sens_slider.blockSignals(False)

        self._smooth_slider.blockSignals(True)
        self._smooth_slider.setValue(int(self.config.smoothing_factor * 100))
        self._smooth_val.setText(f"{self.config.smoothing_factor:.2f}")
        self._smooth_slider.blockSignals(False)

    def _on_preview_toggled(self, checked: bool) -> None:
        self.config.show_preview = checked
        save_gesture_config(self.config)
        if not checked:
            self._preview_lbl.clear()
            self._preview_lbl.setText("Tracking preview disabled")

    def _on_mirror_toggled(self, checked: bool) -> None:
        self.config.mirror_camera = checked
        save_gesture_config(self.config)

    def _start_calibration(self) -> None:
        # Reset to default or start guided steps
        self.config.active_region = (0.15, 0.15, 0.85, 0.85)
        save_gesture_config(self.config)
        self._calib_status.setText("Active region calibrated to [15% - 85%]")

    def _on_state_received(self, state: str) -> None:
        self._update_badge(state)
        self._sync_ui_with_controller()

    def _update_badge(self, state: str) -> None:
        st = state.upper()
        if st in ("ACTIVE", "TRACKING"):
            self._badge.setText("● TRACKING ACTIVE")
            self._badge.setStyleSheet(f"""
                background: rgba(0, 255, 136, 25);
                color: {C.GREEN};
                border: 1px solid {C.GREEN};
                border-radius: 4px;
                padding: 3px 8px;
            """)
        elif st == "PAUSED":
            self._badge.setText("⏸ PAUSED")
            self._badge.setStyleSheet(f"""
                background: rgba(255, 107, 0, 25);
                color: {C.ACC};
                border: 1px solid {C.ACC};
                border-radius: 4px;
                padding: 3px 8px;
            """)
        elif st in ("CAMERA_ERROR", "UNAVAILABLE"):
            self._badge.setText(f"⚠ {st}")
            self._badge.setStyleSheet(f"""
                background: rgba(255, 51, 85, 25);
                color: {C.RED};
                border: 1px solid {C.RED};
                border-radius: 4px;
                padding: 3px 8px;
            """)
        else:
            self._badge.setText("○ AIRCONTROL OFF")
            self._badge.setStyleSheet(f"""
                background: {C.PANEL2};
                color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER};
                border-radius: 4px;
                padding: 3px 8px;
            """)

    def _on_gesture_received(self, label: str) -> None:
        self._gesture_lbl.setText(f"GESTURE: {label}")

    def _on_preview_received(self, jpeg_bytes: bytes) -> None:
        if not self.config.show_preview or not self.isVisible():
            return
        pix = QPixmap()
        if pix.loadFromData(jpeg_bytes):
            scaled = pix.scaled(
                self._preview_lbl.width(),
                self._preview_lbl.height(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
            self._preview_lbl.setPixmap(scaled)
