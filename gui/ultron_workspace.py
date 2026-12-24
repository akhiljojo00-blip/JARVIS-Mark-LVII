"""gui/ultron_workspace.py — Dual-mode UI components recreated natively in PyQt6.

Design inspiration (clean-room PyQt6 recreation; zero code or assets copied):
  - OpenUltron (Apache License 2.0, Copyright 2026 Nitish / OpenJarvis):
    * 3 px top SystemPulse hairline indicating assistant/agent activity.
    * Compact persistent navigation rail with 2 px active left bar indicator.
    * Focused ULTRON workspace with ordered lifecycle stepper, live routing
      readout, independent usage/budget summary, prominent STOP, and redacted
      audit feed.

Strict rules:
  - Uses ONLY gui.theme.C palette hex values and gui.style fonts so live
    accent re-theming works seamlessly.
  - Zero Qt calls off the main thread; background dispatch uses existing
    actions/vision_task.py managed worker.
  - Never displays secrets, API keys, or unredacted prompts.
  - Never enables unrestricted autonomy or sets manual_hardware_verified=True.
"""
from __future__ import annotations

import datetime
import math
from typing import Any, Callable, Optional

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from gui.style import btn_css, px_font, scroll_css, with_alpha
from gui.theme import C

_LIFECYCLE_LABELS = (
    ("OBSERVE", "Observe"),
    ("UNDERSTAND", "Analyze"),
    ("PLAN", "Plan"),
    ("STREAM", "Stream"),
    ("EXECUTE", "Execute"),
    ("VERIFY", "Verify"),
    ("COMPLETE", "Done"),
)

_PROVIDER_BADGES = (
    ("JARVIS", "primary_gemini"),
    ("ULTRON", "ultron_gemini"),
    ("xAI", "openai_compat@xai"),
    ("OpenRouter", "openai_compat@openrouter"),
    ("NVIDIA", "openai_compat@nvidia"),
    ("HF", "openai_compat@huggingface"),
)


def _bool_provider_ready(config_key: str) -> bool:
    """Boolean readiness only — NEVER returns or logs secret values."""
    try:
        from memory import config_manager as cm
        if config_key == "primary_gemini":
            return bool(cm.get_gemini_key())
        if config_key == "ultron_gemini":
            return bool(cm.get_ultron_gemini_key())
        cfg = cm.get_provider_config(config_key)
        return bool(str((cfg or {}).get("api_key", "") or "").strip())
    except Exception:
        return False


class SystemPulseBar(QWidget):
    """3 px top-edge activity strip (0 CPU when idle)."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(3)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._mode = "idle"
        self._phase = 0.0
        self._tmr = QTimer(self)
        self._tmr.setInterval(45)
        self._tmr.timeout.connect(self._tick)

    def set_activity(self, mode: str) -> None:
        """mode: 'idle' | 'listening' | 'speaking' | 'thinking' | 'ultron_active' | 'error'."""
        m = str(mode or "idle").lower()
        if m == self._mode:
            return
        self._mode = m
        if m in ("thinking", "ultron_active", "speaking"):
            if not self._tmr.isActive():
                self._tmr.start()
        else:
            self._tmr.stop()
            self._phase = 0.0
        self.update()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.035) % 1.0
        self.update()

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QColor(C.BG))
        if self._mode == "idle":
            p.fillRect(0, 0, w, h, with_alpha(C.PRI, 0.22))
        elif self._mode == "listening":
            p.fillRect(0, 0, w, h, with_alpha(C.GREEN, 0.75))
        elif self._mode == "error":
            p.fillRect(0, 0, w, h, QColor(C.RED))
        elif self._mode == "speaking":
            a = 0.55 + 0.40 * math.sin(self._phase * math.tau)
            p.fillRect(0, 0, w, h, with_alpha(C.PRI, a))
        else:
            base = QColor(C.ACC if self._mode == "ultron_active" else C.PRI)
            p.fillRect(0, 0, w, h, with_alpha(base, 0.18))
            grad = QLinearGradient(w * (self._phase * 1.4 - 0.4), 0, w * (self._phase * 1.4), 0)
            grad.setColorAt(0.0, with_alpha(base, 0.0))
            grad.setColorAt(0.5, base)
            grad.setColorAt(1.0, with_alpha(base, 0.0))
            p.fillRect(0, 0, w, h, grad)
        p.end()


class _RailButton(QPushButton):
    def __init__(self, glyph: str, label: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._glyph = glyph
        self._label = label
        self._active = False
        self._accent = C.PRI
        self.setFixedSize(64, 52)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip(label)
        self._apply_css()

    def set_active(self, active: bool, accent: Optional[str] = None) -> None:
        self._active = bool(active)
        if accent:
            self._accent = accent
        self._apply_css()
        self.update()

    def _apply_css(self) -> None:
        fg = C.WHITE if self._active else C.TEXT_DIM
        bg = C.BAR_BG if self._active else "transparent"
        self.setStyleSheet(
            f"QPushButton {{ background: {bg}; color: {fg}; border: none; border-radius: 4px; }}"
            f"QPushButton:hover {{ background: {C.PANEL2}; color: {C.WHITE}; }}"
        )

    def paintEvent(self, ev) -> None:  # noqa: N802
        super().paintEvent(ev)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._active:
            p.fillRect(0, 10, 3, self.height() - 20, QColor(self._accent))
        fg = QColor(self._accent if self._active else C.TEXT_MED)
        p.setPen(fg)
        p.setFont(px_font(16, QFont.Weight.DemiBold))
        p.drawText(0, 6, self.width(), 24, Qt.AlignmentFlag.AlignCenter, self._glyph)
        p.setPen(QColor(C.WHITE if self._active else C.TEXT_DIM))
        p.setFont(px_font(9, QFont.Weight.DemiBold if self._active else QFont.Weight.Normal))
        p.drawText(0, 30, self.width(), 16, Qt.AlignmentFlag.AlignCenter, self._label)
        p.end()


class NavRail(QWidget):
    """Persistent left mode & utility navigation rail."""

    mode_selected = pyqtSignal(int)         # 0 = JARVIS, 1 = ULTRON
    console_requested = pyqtSignal()
    providers_requested = pyqtSignal()
    settings_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedWidth(72)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            f"NavRail {{ background: {C.PANEL}; border-right: 1px solid {C.BORDER}; }}"
        )

        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 10, 4, 10)
        lay.setSpacing(6)

        self._btn_jarvis = _RailButton("◉", "JARVIS", self)
        self._btn_jarvis.clicked.connect(lambda: self.mode_selected.emit(0))
        lay.addWidget(self._btn_jarvis, 0, Qt.AlignmentFlag.AlignHCenter)

        self._btn_ultron = _RailButton("◈", "ULTRON", self)
        self._btn_ultron.clicked.connect(lambda: self.mode_selected.emit(1))
        lay.addWidget(self._btn_ultron, 0, Qt.AlignmentFlag.AlignHCenter)

        lay.addSpacing(8)
        sep = QFrame(self)
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background: {C.BORDER}; border: none;")
        lay.addWidget(sep)
        lay.addSpacing(8)

        self._btn_console = _RailButton("≡", "Console", self)
        self._btn_console.clicked.connect(self.console_requested.emit)
        lay.addWidget(self._btn_console, 0, Qt.AlignmentFlag.AlignHCenter)

        self._btn_providers = _RailButton("⇄", "Models", self)
        self._btn_providers.clicked.connect(self.providers_requested.emit)
        lay.addWidget(self._btn_providers, 0, Qt.AlignmentFlag.AlignHCenter)

        lay.addStretch(1)

        self._btn_settings = _RailButton("⚙", "Setup", self)
        self._btn_settings.clicked.connect(self.settings_requested.emit)
        lay.addWidget(self._btn_settings, 0, Qt.AlignmentFlag.AlignHCenter)

        self.set_active_mode(0)

    def set_active_mode(self, idx: int) -> None:
        self._btn_jarvis.set_active(idx == 0, C.PRI)
        self._btn_ultron.set_active(idx == 1, C.ACC)


class LifecycleStepper(QWidget):
    """Real sequential pipeline stepper driven strictly by ExecutionEngine callbacks."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(48)
        self._stage = "IDLE"
        self._is_error = False

    def set_stage(self, stage: str) -> None:
        s = str(stage or "IDLE").upper()
        self._is_error = s in ("FAILED", "CANCELLED", "BLOCKED", "ERROR", "TIMEOUT")
        self._stage = s
        self.update()

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        n = len(_LIFECYCLE_LABELS)
        w = max(1, self.width())
        step_w = w / n
        y_dot = 16

        active_idx = -1
        for i, (name, _lbl) in enumerate(_LIFECYCLE_LABELS):
            if self._stage == name:
                active_idx = i
                break
        if self._stage in ("STARTING", "RUNNING"):
            active_idx = 0
        elif self._stage == "RECOVER":
            active_idx = 2
        elif self._stage == "CONTINUE":
            active_idx = 4
        elif self._stage == "SUCCESS":
            active_idx = n - 1

        # Connecting track
        p.setPen(QPen(QColor(C.BORDER), 2))
        x_start = int(step_w * 0.5)
        x_end = int(step_w * (n - 0.5))
        p.drawLine(x_start, y_dot, x_end, y_dot)

        if active_idx > 0:
            col = QColor(C.RED if self._is_error else C.ACC)
            p.setPen(QPen(col, 2))
            p.drawLine(x_start, y_dot, int(step_w * (active_idx + 0.5)), y_dot)

        for i, (name, label) in enumerate(_LIFECYCLE_LABELS):
            cx = int(step_w * (i + 0.5))
            if i == active_idx:
                dot_col = QColor(C.RED if self._is_error else (C.GREEN if name == "COMPLETE" else C.ACC))
                r = 6
            elif i < active_idx:
                dot_col = QColor(C.GREEN_D)
                r = 4
            else:
                dot_col = QColor(C.BORDER_B)
                r = 4
            p.setBrush(dot_col)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(cx - r, y_dot - r, r * 2, r * 2)

            p.setPen(QColor(C.WHITE if i == active_idx else C.TEXT_DIM))
            p.setFont(px_font(9, QFont.Weight.DemiBold if i == active_idx else QFont.Weight.Normal))
            p.drawText(int(i * step_w) + 2, 28, int(step_w) - 4, 16, Qt.AlignmentFlag.AlignCenter, label)
        p.end()


class UltronWorkspace(QWidget):
    """Docked Mode 2 workspace backed by existing vision_task / router / usage / audit."""

    mode_changed = pyqtSignal(bool)
    stop_requested = pyqtSignal()
    open_providers_requested = pyqtSignal()
    open_console_requested = pyqtSignal()
    task_dispatch_requested = pyqtSignal(str, bool)   # (goal, redirect)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        audit_log: Any = None,
        usage_tracker: Any = None,
        get_enabled_fn: Optional[Callable[[], bool]] = None,
        set_enabled_fn: Optional[Callable[[bool], None]] = None,
    ) -> None:
        super().__init__(parent)
        self._audit_log = audit_log
        self._usage_tracker = usage_tracker
        self._get_enabled = get_enabled_fn
        self._set_enabled = set_enabled_fn
        self._active_state = "IDLE"
        self._active_detail = ""
        self._active_running = False

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"UltronWorkspace {{ background: {C.BG}; }}")

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        # ── Top Mode Status Bar ──────────────────────────────────────────────
        top_card = QFrame(self)
        self._top_card = top_card
        tc_lay = QVBoxLayout(top_card)
        tc_lay.setContentsMargins(14, 10, 14, 10)
        tc_lay.setSpacing(6)

        tc_row = QHBoxLayout()
        tc_row.setSpacing(10)
        self._status_title = QLabel("ULTRON desktop control", top_card)
        self._status_title.setFont(px_font(15, QFont.Weight.DemiBold, spacing=0.4))
        self._status_title.setStyleSheet(f"color: {C.WHITE}; border: none; background: transparent;")
        tc_row.addWidget(self._status_title)

        self._state_badge = QLabel("Disabled", top_card)
        self._state_badge.setFont(px_font(10, QFont.Weight.DemiBold, mono=True))
        self._state_badge.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: {C.BAR_BG}; border: 1px solid {C.BORDER}; "
            f"border-radius: 4px; padding: 2px 8px;"
        )
        tc_row.addWidget(self._state_badge)
        tc_row.addStretch(1)

        self._stop_btn = QPushButton("Stop task", top_card)
        self._stop_btn.setFixedHeight(28)
        self._stop_btn.setFont(px_font(10, QFont.Weight.DemiBold))
        self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stop_btn.setStyleSheet(
            f"QPushButton {{ background: {C.BAR_BG}; color: {C.RED}; border: 1px solid {C.RED}; "
            f"border-radius: 4px; padding: 2px 14px; }}"
            f"QPushButton:hover {{ background: {C.RED}; color: {C.BG}; }}"
        )
        self._stop_btn.clicked.connect(self.stop_requested.emit)
        tc_row.addWidget(self._stop_btn)

        self._enable_btn = QPushButton("Enable restricted mode", top_card)
        self._enable_btn.setFixedHeight(28)
        self._enable_btn.setFont(px_font(10, QFont.Weight.DemiBold))
        self._enable_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._enable_btn.clicked.connect(self._on_toggle_mode)
        tc_row.addWidget(self._enable_btn)
        tc_lay.addLayout(tc_row)

        self._safety_sub = QLabel(
            "Restricted mode keeps confirmation gates on, password fields blocked, "
            "AirControl frozen, and manual hardware validation pending.",
            top_card,
        )
        self._safety_sub.setWordWrap(True)
        self._safety_sub.setFont(px_font(10))
        self._safety_sub.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
        tc_lay.addWidget(self._safety_sub)

        # Inline confirm banner for enabling restricted mode
        self._confirm_bar = QFrame(top_card)
        self._confirm_bar.setStyleSheet(
            f"QFrame {{ background: {C.BAR_BG}; border: 1px solid {C.ACC}; border-radius: 4px; }}"
        )
        cb_lay = QHBoxLayout(self._confirm_bar)
        cb_lay.setContentsMargins(10, 6, 10, 6)
        cb_lbl = QLabel(
            "Physical STOP validation is still pending. Confirm enabling restricted mode?",
            self._confirm_bar,
        )
        cb_lbl.setFont(px_font(10))
        cb_lbl.setStyleSheet(f"color: {C.WHITE}; border: none; background: transparent;")
        cb_lay.addWidget(cb_lbl, 1)
        yes_btn = QPushButton("Confirm enable", self._confirm_bar)
        yes_btn.setFixedHeight(24)
        yes_btn.setFont(px_font(9, QFont.Weight.DemiBold))
        yes_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        yes_btn.setStyleSheet(
            f"QPushButton {{ background: {C.ACC}; color: {C.BG}; border: none; border-radius: 4px; padding: 2px 10px; }}"
        )
        yes_btn.clicked.connect(self._confirm_enable)
        cb_lay.addWidget(yes_btn)
        no_btn = QPushButton("Cancel", self._confirm_bar)
        no_btn.setFixedHeight(24)
        no_btn.setFont(px_font(9))
        no_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        no_btn.setStyleSheet(btn_css("dim"))
        no_btn.clicked.connect(self._confirm_bar.hide)
        cb_lay.addWidget(no_btn)
        self._confirm_bar.hide()
        tc_lay.addWidget(self._confirm_bar)
        root.addWidget(top_card)

        # ── Middle 2-Column Workspace ────────────────────────────────────────
        mid = QHBoxLayout()
        mid.setSpacing(12)

        # Left column: Task input + Lifecycle stepper + Perception
        left_card = QFrame(self)
        left_card.setStyleSheet(
            f"QFrame {{ background: {C.PANEL}; border: 1px solid {C.BORDER}; border-radius: 6px; }}"
        )
        lc_lay = QVBoxLayout(left_card)
        lc_lay.setContentsMargins(14, 12, 14, 12)
        lc_lay.setSpacing(10)

        gt = QLabel("Run a desktop task", left_card)
        gt.setFont(px_font(12, QFont.Weight.DemiBold))
        gt.setStyleSheet(f"color: {C.WHITE}; border: none; background: transparent;")
        lc_lay.addWidget(gt)

        in_row = QHBoxLayout()
        in_row.setSpacing(8)
        self._goal_input = QLineEdit(left_card)
        self._goal_input.setPlaceholderText("e.g. Open Notepad, or type a multi-step desktop goal...")
        self._goal_input.setFixedHeight(34)
        self._goal_input.setFont(px_font(11))
        self._goal_input.setStyleSheet(
            f"QLineEdit {{ background: {C.BAR_BG}; color: {C.WHITE}; border: 1px solid {C.BORDER_B}; "
            f"border-radius: 4px; padding: 0 10px; }}"
            f"QLineEdit:focus {{ border-color: {C.ACC}; }}"
        )
        self._goal_input.textChanged.connect(self._refresh_route_preview)
        self._goal_input.returnPressed.connect(self._on_run_clicked)
        in_row.addWidget(self._goal_input, 1)

        self._run_btn = QPushButton("Run", left_card)
        self._run_btn.setFixedHeight(34)
        self._run_btn.setFixedWidth(74)
        self._run_btn.setFont(px_font(11, QFont.Weight.DemiBold))
        self._run_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._run_btn.setStyleSheet(btn_css("primary", align="center"))
        self._run_btn.clicked.connect(self._on_run_clicked)
        in_row.addWidget(self._run_btn)
        lc_lay.addLayout(in_row)

        self._redirect_chk = QCheckBox("Redirect active task if one is already running", left_card)
        self._redirect_chk.setFont(px_font(10))
        self._redirect_chk.setStyleSheet(f"color: {C.TEXT_MED}; border: none; background: transparent;")
        lc_lay.addWidget(self._redirect_chk)

        lc_sep = QFrame(left_card)
        lc_sep.setFixedHeight(1)
        lc_sep.setStyleSheet(f"background: {C.BORDER}; border: none;")
        lc_lay.addWidget(lc_sep)

        lt = QLabel("Execution lifecycle", left_card)
        lt.setFont(px_font(11, QFont.Weight.DemiBold))
        lt.setStyleSheet(f"color: {C.WHITE}; border: none; background: transparent;")
        lc_lay.addWidget(lt)

        self._stepper = LifecycleStepper(left_card)
        lc_lay.addWidget(self._stepper)

        self._detail_lbl = QLabel("Idle. Waiting for a task.", left_card)
        self._detail_lbl.setWordWrap(True)
        self._detail_lbl.setFont(px_font(10, mono=True))
        self._detail_lbl.setStyleSheet(f"color: {C.TEXT_MED}; border: none; background: transparent;")
        lc_lay.addWidget(self._detail_lbl)

        self._perc_lbl = QLabel(
            "Perception: snapshot + speculative kick (Windows UI Automation + Windows OCR sidecar)",
            left_card,
        )
        self._perc_lbl.setWordWrap(True)
        self._perc_lbl.setFont(px_font(9))
        self._perc_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
        lc_lay.addWidget(self._perc_lbl)
        lc_lay.addStretch(1)
        mid.addWidget(left_card, 4)

        # Right column: Automatic routing + Usage/Budget + Provider readiness
        right_card = QFrame(self)
        right_card.setStyleSheet(
            f"QFrame {{ background: {C.PANEL}; border: 1px solid {C.BORDER}; border-radius: 6px; }}"
        )
        rc_lay = QVBoxLayout(right_card)
        rc_lay.setContentsMargins(14, 12, 14, 12)
        rc_lay.setSpacing(6)

        rt = QLabel("Model routing & budget", right_card)
        rt.setFont(px_font(12, QFont.Weight.DemiBold))
        rt.setStyleSheet(f"color: {C.WHITE}; border: none; background: transparent;")
        rc_lay.addWidget(rt)

        self._route_lbl = QLabel("", right_card)
        self._route_lbl.setWordWrap(True)
        self._route_lbl.setMinimumHeight(88)
        self._route_lbl.setFont(px_font(10, mono=True))
        self._route_lbl.setStyleSheet(f"color: {C.WHITE}; border: none; background: transparent;")
        rc_lay.addWidget(self._route_lbl)

        self._last_route_lbl = QLabel("Actual route: none yet in this session.", right_card)
        self._last_route_lbl.setWordWrap(True)
        self._last_route_lbl.setFont(px_font(9, mono=True))
        self._last_route_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
        rc_lay.addWidget(self._last_route_lbl)

        rc_sep = QFrame(right_card)
        rc_sep.setFixedHeight(1)
        rc_sep.setStyleSheet(f"background: {C.BORDER}; border: none;")
        rc_lay.addWidget(rc_sep)

        self._budget_lbl = QLabel("", right_card)
        self._budget_lbl.setWordWrap(True)
        self._budget_lbl.setFont(px_font(9, mono=True))
        self._budget_lbl.setStyleSheet(f"color: {C.TEXT_MED}; border: none; background: transparent;")
        rc_lay.addWidget(self._budget_lbl)

        self._prov_row = QHBoxLayout()
        self._prov_row.setSpacing(8)
        self._prov_labels: list[tuple[str, str, QLabel]] = []
        for short, key in _PROVIDER_BADGES:
            lbl = QLabel(f"{short}: —", right_card)
            lbl.setFont(px_font(9, QFont.Weight.DemiBold, mono=True))
            lbl.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
            self._prov_row.addWidget(lbl)
            self._prov_labels.append((short, key, lbl))
        self._prov_row.addStretch(1)
        rc_lay.addLayout(self._prov_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        pbtn = QPushButton("Manage providers", right_card)
        pbtn.setFixedHeight(26)
        pbtn.setFont(px_font(9, QFont.Weight.DemiBold))
        pbtn.setCursor(Qt.CursorShape.PointingHandCursor)
        pbtn.setStyleSheet(btn_css("dim"))
        pbtn.clicked.connect(self.open_providers_requested.emit)
        btn_row.addWidget(pbtn)

        cbtn = QPushButton("Open console", right_card)
        cbtn.setFixedHeight(26)
        cbtn.setFont(px_font(9, QFont.Weight.DemiBold))
        cbtn.setCursor(Qt.CursorShape.PointingHandCursor)
        cbtn.setStyleSheet(btn_css("dim"))
        cbtn.clicked.connect(self.open_console_requested.emit)
        btn_row.addWidget(cbtn)
        btn_row.addStretch(1)
        rc_lay.addLayout(btn_row)
        rc_lay.addStretch(1)
        mid.addWidget(right_card, 3)

        root.addLayout(mid, 2)

        # ── Bottom Redacted Audit Activity ───────────────────────────────────
        aud_hdr = QHBoxLayout()
        at = QLabel("Recent activity (redacted audit log)", self)
        at.setFont(px_font(11, QFont.Weight.DemiBold))
        at.setStyleSheet(f"color: {C.WHITE}; background: transparent;")
        aud_hdr.addWidget(at)
        aud_hdr.addStretch(1)
        ref = QPushButton("Refresh", self)
        ref.setFixedHeight(24)
        ref.setFont(px_font(9))
        ref.setCursor(Qt.CursorShape.PointingHandCursor)
        ref.setStyleSheet(btn_css("dim"))
        ref.clicked.connect(self.refresh)
        aud_hdr.addWidget(ref)
        root.addLayout(aud_hdr)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(
            scroll_css()
            + f" QScrollArea {{ background: {C.BAR_BG}; border: 1px solid {C.BORDER}; border-radius: 6px; }}"
        )
        self._aud_container = QWidget()
        self._aud_container.setStyleSheet(f"background: {C.BAR_BG};")
        self._aud_lay = QVBoxLayout(self._aud_container)
        self._aud_lay.setContentsMargins(14, 12, 14, 12)
        self._aud_lay.setSpacing(6)
        self._aud_lay.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(self._aud_container)
        root.addWidget(scroll, 2)

        self.refresh()

    def _read_enabled(self) -> bool:
        if self._get_enabled is not None:
            return bool(self._get_enabled())
        try:
            from memory.config_manager import get_ultron_enabled
            return bool(get_ultron_enabled())
        except Exception:
            return False

    def _write_enabled(self, val: bool) -> None:
        if self._set_enabled is not None:
            self._set_enabled(bool(val))
            return
        try:
            from memory.config_manager import set_ultron_enabled
            set_ultron_enabled(bool(val))
        except Exception:
            pass

    def _on_toggle_mode(self) -> None:
        if self._read_enabled():
            self._confirm_bar.hide()
            self._write_enabled(False)
            self.stop_requested.emit()
            self.mode_changed.emit(False)
            self.refresh()
        else:
            self._confirm_bar.show()

    def _confirm_enable(self) -> None:
        self._confirm_bar.hide()
        self._write_enabled(True)
        self.mode_changed.emit(True)
        self.refresh()

    def _on_run_clicked(self) -> None:
        goal = self._goal_input.text().strip()
        if not goal:
            self._detail_lbl.setText("Enter a desktop task before pressing Run.")
            return
        self.task_dispatch_requested.emit(goal, bool(self._redirect_chk.isChecked()))

    def update_status(self, mode: str, state: str, detail: str = "") -> None:
        """Called on the Qt main thread from MainWindow._update_ultron_status."""
        s = str(state or "IDLE").upper()
        m = str(mode or "JARVIS").upper()
        self._active_state = s
        self._active_detail = str(detail or "").strip()
        self._active_running = m.startswith("ULTRON") and s in (
            "STARTING", "RUNNING", "OBSERVE", "UNDERSTAND", "PLAN", "STREAM", "EXECUTE", "VERIFY", "RECOVER", "CONTINUE"
        )
        self._stepper.set_stage(s)
        msg = f"{m} · {s}" + (f" — {self._active_detail[:120]}" if self._active_detail else "")
        self._detail_lbl.setText(msg)
        self._refresh_header_state()
        self._refresh_last_route()

    def _refresh_header_state(self) -> None:
        enabled = self._read_enabled()
        if self._active_running:
            self._top_card.setStyleSheet(
                f"QFrame {{ background: {C.PANEL}; border: 1px solid {C.ACC}; border-radius: 6px; }}"
            )
            self._state_badge.setText("Executing")
            self._state_badge.setStyleSheet(
                f"color: {C.ACC}; background: {C.BAR_BG}; border: 1px solid {C.ACC}; border-radius: 4px; padding: 2px 8px;"
            )
            self._enable_btn.setText("Disable ULTRON")
            self._enable_btn.setStyleSheet(btn_css("dim"))
            self._run_btn.setEnabled(enabled)
        elif enabled:
            self._top_card.setStyleSheet(
                f"QFrame {{ background: {C.PANEL}; border: 1px solid {C.BORDER_B}; border-radius: 6px; }}"
            )
            self._state_badge.setText("Ready (restricted)")
            self._state_badge.setStyleSheet(
                f"color: {C.GREEN}; background: {C.BAR_BG}; border: 1px solid {C.GREEN_D}; border-radius: 4px; padding: 2px 8px;"
            )
            self._enable_btn.setText("Disable ULTRON")
            self._enable_btn.setStyleSheet(btn_css("dim"))
            self._run_btn.setEnabled(True)
        else:
            self._top_card.setStyleSheet(
                f"QFrame {{ background: {C.PANEL}; border: 1px solid {C.BORDER}; border-radius: 6px; }}"
            )
            self._state_badge.setText("Disabled")
            self._state_badge.setStyleSheet(
                f"color: {C.TEXT_DIM}; background: {C.BAR_BG}; border: 1px solid {C.BORDER}; border-radius: 4px; padding: 2px 8px;"
            )
            self._enable_btn.setText("Enable restricted mode")
            self._enable_btn.setStyleSheet(btn_css("primary"))
            self._run_btn.setEnabled(False)

    def _refresh_route_preview(self) -> None:
        try:
            from actions import vision_task as vt
            info = vt.routing_preview(self._goal_input.text())
            self._route_lbl.setText(
                f"Preview (0-LLM estimate): {info['route']}\n"
                f"Target: {info['model']}  ({info['provider']})\n"
                f"Complexity: {info['complexity']} · {info['execution']}\n"
                f"Keys: {info['credential_pool']}\n"
                f"Reason: {info['reason']}"
            )
        except Exception:
            self._route_lbl.setText("Route preview unavailable.")

    def _refresh_last_route(self) -> None:
        try:
            from actions import vision_task as vt
            lm = vt.last_route_info()
            if not lm.get("has_data"):
                self._last_route_lbl.setText("Actual route: none yet in this session.")
                return
            tok_txt = (
                f"{lm['input_tokens']}in/{lm['output_tokens']}out"
                if lm.get("input_tokens") is not None and lm.get("output_tokens") is not None
                else "tokens unreported"
            )
            cost_txt = (
                f"~${lm['estimated_cost_usd']:.5f} est."
                if lm.get("estimated_cost_usd") is not None
                else "cost n/a"
            )
            fb_tag = " [fallback]" if lm.get("fallback_used") else ""
            src_tag = "fastpath" if lm.get("source") == "fastpath" else lm.get("mode", "ultron")
            self._last_route_lbl.setText(
                f"Actual route ({src_tag}): {lm['provider']}:{lm['model']}{fb_tag} · {lm['total_ms']:.0f} ms · {tok_txt} · {cost_txt}"
            )
        except Exception:
            self._last_route_lbl.setText("Actual route: unavailable.")

    def refresh(self) -> None:
        self._refresh_header_state()
        self._refresh_route_preview()
        self._refresh_last_route()

        # Boolean-only provider badges (zero secrets)
        for short, key, lbl in self._prov_labels:
            ok = _bool_provider_ready(key)
            lbl.setText(f"{short}: {'ready' if ok else 'unset'}")
            lbl.setStyleSheet(
                f"color: {C.GREEN if ok else C.TEXT_DIM}; border: none; background: transparent;"
            )

        # Independent usage & budget lines
        try:
            from memory import config_manager as cm
            from core.ultron import usage as _umod
            ut = self._usage_tracker if self._usage_tracker is not None else _umod.get_usage_tracker()
            jb = cm.get_mode_budget("jarvis")
            ub = cm.get_mode_budget("ultron")
            js = ut.summary("jarvis")
            us = ut.summary("ultron")
            fb = cm.get_ultron_fallback_policy()
            fb_txt = "JARVIS fallback opt-in ON" if fb.get("allow_jarvis_key") else "No silent fallback"
            self._budget_lbl.setText(
                f"JARVIS: {js['requests_last_day']}/{jb['max_requests_per_day'] or '∞'} req/d\n"
                f"ULTRON: {us['requests_last_day']}/{ub['max_requests_per_day'] or '∞'} req/d "
                f"· ~${us['estimated_cost_usd_last_day']:.4f}/${ub['max_estimated_cost_usd_per_day']:.2f} est.\n"
                f"Policy: {fb_txt} (separate GCP project required for separate quota)"
            )
        except Exception:
            self._budget_lbl.setText("Usage & budgets: unavailable.")

        # Redacted audit feed
        while self._aud_lay.count():
            item = self._aud_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        rows: list[dict[str, Any]] = []
        try:
            log = self._audit_log
            if log is None:
                from core.ultron import audit
                log = audit.get_audit_log()
            rows = log.recent(30)
        except Exception:
            rows = []

        if not rows:
            empty = QLabel("No task activity recorded yet.", self._aud_container)
            empty.setFont(px_font(10))
            empty.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
            self._aud_lay.addWidget(empty)
        else:
            for r in rows:
                try:
                    ts = datetime.datetime.fromtimestamp(float(r.get("ts", 0))).strftime("%H:%M:%S")
                except Exception:
                    ts = "--:--:--"
                act = str(r.get("action_type", ""))[:26]
                lvl = str(r.get("safety_level", "allow"))
                out = str(r.get("outcome", ""))[:18]
                ms = float(r.get("latency_ms", 0.0) or 0.0)
                line = QLabel(f"{ts}  {act:<24} [{lvl:<8}] {out:<18} {ms:>6.1f} ms", self._aud_container)
                line.setFixedHeight(18)
                line.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                line.setFont(px_font(10, mono=True))
                clr = C.RED if out in ("blocked", "cancelled", "stopped", "failed") else (
                    C.ACC if lvl == "firm" else C.TEXT_MED
                )
                line.setStyleSheet(f"color: {clr}; border: none; background: transparent;")
                self._aud_lay.addWidget(line)
        self._aud_lay.addStretch(1)
