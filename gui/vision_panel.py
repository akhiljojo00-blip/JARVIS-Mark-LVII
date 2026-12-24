"""gui/vision_panel.py — Integrated VISION Mode Control, Provider Readiness & Redacted Activity.

Uses existing gui.overlays._HudOverlay, gui.theme.C, and gui.style fonts so
live accent re-theming works cleanly. Never displays secrets, API keys, or
unredacted payloads. Never enables unrestricted autonomy or sets
manual_hardware_verified=True.
"""
from __future__ import annotations

import datetime
from typing import Any, Callable, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from gui.overlays import _HudOverlay
from gui.style import btn_css, hud_font, px_font, scroll_css
from gui.theme import C

_FIVE_PROVIDERS = (
    ("gemini", "JARVIS Gemini", "primary_gemini"),
    ("ultron_gemini", "ULTRON Gemini", "ultron_gemini"),
    ("xai", "xAI", "openai_compat@xai"),
    ("openrouter", "OpenRouter", "openai_compat@openrouter"),
    ("nvidia", "NVIDIA", "openai_compat@nvidia"),
    ("huggingface", "HF", "openai_compat@huggingface"),
)


def _provider_configured(pid: str, config_key: str) -> bool:
    """Return boolean only — NEVER returns or logs any secret value."""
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


def _usage_summary_text(tracker: Any = None) -> str:
    """Return compact per-mode usage & budget line without secrets or prompts."""
    try:
        from memory import config_manager as cm
        from core.ultron import usage as _umod
        ut = tracker if tracker is not None else _umod.get_usage_tracker()
        jb = cm.get_mode_budget("jarvis")
        ub = cm.get_mode_budget("ultron")
        js = ut.summary("jarvis")
        us = ut.summary("ultron")
        fb = cm.get_ultron_fallback_policy()
        fb_txt = "JARVIS-fallback=ON" if fb.get("allow_jarvis_key") else "no silent fallback"
        return (
            f"JARVIS: {js['requests_last_day']}/{jb['max_requests_per_day'] or '∞'} req/d  ·  "
            f"ULTRON: {us['requests_last_day']}/{ub['max_requests_per_day'] or '∞'} req/d "
            f"(~${us['estimated_cost_usd_last_day']:.4f}/${ub['max_estimated_cost_usd_per_day']:.2f} est.) "
            f"· {fb_txt}"
        )
    except Exception:
        return "Usage & budgets: unavailable"


def _selection_summary() -> str:
    try:
        from core.ultron.model_select import ModelSelector
        rec = ModelSelector().record
        if rec is None or not (rec.primary_fast or rec.primary_smart):
            return "Model selection: unbenchmarked (defaults to configured Gemini ladder)"
        return (
            f"FAST: {rec.primary_fast or 'default'}  |  "
            f"SMART: {rec.primary_smart or 'default'}  |  "
            f"Fallback: {rec.fallback or 'none'}"
        )
    except Exception:
        return "Model selection: unavailable"


class VisionConsoleOverlay(_HudOverlay):
    """Focused VISION desktop console: Mode gate, Provider readiness, Redacted activity."""

    mode_changed = pyqtSignal(bool)
    open_providers_requested = pyqtSignal()
    stop_requested = pyqtSignal()
    closed = pyqtSignal()

    _OW = 700
    _OH = 540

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
        self._confirming_enable = False

        self.setFixedSize(self._OW, self._OH)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            f"VisionConsoleOverlay {{ background: {C.PANEL}; "
            f"border: 1px solid {C.BORDER_B}; border-radius: 8px; }}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        # Header
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        t_lbl = QLabel("VISION Console", self)
        t_lbl.setFont(px_font(15, QFont.Weight.DemiBold, spacing=0.6))
        t_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent; border: none;")
        s_lbl = QLabel("Mode control, provider readiness, and redacted task activity.", self)
        s_lbl.setFont(px_font(10))
        s_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        title_col.addWidget(t_lbl)
        title_col.addWidget(s_lbl)
        hdr.addLayout(title_col, 1)

        close_btn = QPushButton("Close", self)
        close_btn.setFixedHeight(28)
        close_btn.setFont(px_font(10, QFont.Weight.DemiBold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(btn_css("dim"))
        close_btn.clicked.connect(self._close)
        hdr.addWidget(close_btn)
        root.addLayout(hdr)

        # ── Mode & Safety Gate Card ──────────────────────────────────────────
        self._mode_card = QFrame(self)
        mc_lay = QVBoxLayout(self._mode_card)
        mc_lay.setContentsMargins(14, 12, 14, 12)
        mc_lay.setSpacing(8)

        mc_top = QHBoxLayout()
        self._mode_badge = QLabel("JARVIS", self._mode_card)
        self._mode_badge.setFont(px_font(10, QFont.Weight.DemiBold, mono=True))
        self._mode_badge.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        mc_top.addWidget(self._mode_badge)
        mc_top.addStretch()

        self._stop_btn = QPushButton("Stop active task", self._mode_card)
        self._stop_btn.setFixedHeight(26)
        self._stop_btn.setFont(px_font(9, QFont.Weight.DemiBold))
        self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stop_btn.setStyleSheet(
            f"QPushButton {{ background: {C.BAR_BG}; color: {C.RED}; "
            f"border: 1px solid {C.RED}; border-radius: 4px; padding: 2px 10px; }}"
            f"QPushButton:hover {{ background: {C.RED}; color: {C.BG}; }}"
        )
        self._stop_btn.clicked.connect(self.stop_requested.emit)
        mc_top.addWidget(self._stop_btn)

        self._toggle_btn = QPushButton("Enable restricted mode", self._mode_card)
        self._toggle_btn.setFixedHeight(26)
        self._toggle_btn.setFont(px_font(9, QFont.Weight.DemiBold))
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.clicked.connect(self._on_toggle_clicked)
        mc_top.addWidget(self._toggle_btn)
        mc_lay.addLayout(mc_top)

        self._mode_desc = QLabel("", self._mode_card)
        self._mode_desc.setWordWrap(True)
        self._mode_desc.setFont(px_font(10))
        self._mode_desc.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent; border: none;")
        mc_lay.addWidget(self._mode_desc)

        # Inline explicit enable confirmation (shown only after clicking Enable)
        self._confirm_row = QFrame(self._mode_card)
        self._confirm_row.setStyleSheet(
            f"QFrame {{ background: {C.BAR_BG}; border: 1px solid {C.ACC}; border-radius: 4px; }}"
        )
        cr_lay = QHBoxLayout(self._confirm_row)
        cr_lay.setContentsMargins(10, 6, 10, 6)
        cr_lay.setSpacing(8)
        cr_lbl = QLabel(
            "Physical safety validation is still pending. Confirm enabling restricted mode?",
            self._confirm_row,
        )
        cr_lbl.setWordWrap(True)
        cr_lbl.setFont(px_font(9))
        cr_lbl.setStyleSheet(f"color: {C.WHITE}; border: none; background: transparent;")
        cr_lay.addWidget(cr_lbl, 1)

        self._confirm_enable_btn = QPushButton("Confirm enable", self._confirm_row)
        self._confirm_enable_btn.setFixedHeight(24)
        self._confirm_enable_btn.setFont(px_font(9, QFont.Weight.DemiBold))
        self._confirm_enable_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._confirm_enable_btn.setStyleSheet(
            f"QPushButton {{ background: {C.ACC}; color: {C.BG}; border: none; "
            f"border-radius: 4px; padding: 2px 10px; }}"
        )
        self._confirm_enable_btn.clicked.connect(self._confirm_enable)
        cr_lay.addWidget(self._confirm_enable_btn)

        cancel_enable_btn = QPushButton("Cancel", self._confirm_row)
        cancel_enable_btn.setFixedHeight(24)
        cancel_enable_btn.setFont(px_font(9))
        cancel_enable_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_enable_btn.setStyleSheet(btn_css("dim"))
        cancel_enable_btn.clicked.connect(self._cancel_enable)
        cr_lay.addWidget(cancel_enable_btn)
        self._confirm_row.hide()
        mc_lay.addWidget(self._confirm_row)
        root.addWidget(self._mode_card)

        # ── Provider Readiness ───────────────────────────────────────────────
        prov_box = QFrame(self)
        prov_box.setStyleSheet(
            f"QFrame {{ background: {C.BAR_BG}; border: 1px solid {C.BORDER}; border-radius: 6px; }}"
        )
        pb_lay = QVBoxLayout(prov_box)
        pb_lay.setContentsMargins(14, 10, 14, 10)
        pb_lay.setSpacing(6)

        pb_hdr = QHBoxLayout()
        p_title = QLabel("Provider readiness", prov_box)
        p_title.setFont(px_font(10, QFont.Weight.DemiBold))
        p_title.setStyleSheet(f"color: {C.WHITE}; border: none; background: transparent;")
        pb_hdr.addWidget(p_title)
        pb_hdr.addStretch()
        open_p = QPushButton("Configure providers", prov_box)
        open_p.setFixedHeight(24)
        open_p.setFont(px_font(9, QFont.Weight.DemiBold))
        open_p.setCursor(Qt.CursorShape.PointingHandCursor)
        open_p.setStyleSheet(btn_css("dim"))
        open_p.clicked.connect(self.open_providers_requested.emit)
        pb_hdr.addWidget(open_p)
        pb_lay.addLayout(pb_hdr)

        self._prov_row_lay = QHBoxLayout()
        self._prov_row_lay.setSpacing(10)
        self._prov_labels: list[tuple[str, str, QLabel]] = []
        for pid, label, key in _FIVE_PROVIDERS:
            lbl = QLabel(f"{label}: —", prov_box)
            lbl.setFont(px_font(9, QFont.Weight.DemiBold, mono=True))
            lbl.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
            self._prov_row_lay.addWidget(lbl)
            self._prov_labels.append((label, key, lbl))
        self._prov_row_lay.addStretch()
        pb_lay.addLayout(self._prov_row_lay)

        self._sel_lbl = QLabel("", prov_box)
        self._sel_lbl.setFont(px_font(9))
        self._sel_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
        pb_lay.addWidget(self._sel_lbl)

        self._usage_lbl = QLabel("", prov_box)
        self._usage_lbl.setWordWrap(True)
        self._usage_lbl.setFont(px_font(9, mono=True))
        self._usage_lbl.setStyleSheet(f"color: {C.TEXT_MED}; border: none; background: transparent;")
        pb_lay.addWidget(self._usage_lbl)

        quota_note = QLabel(
            "Quota note: separate ULTRON quota requires a key from a separate Google Cloud project.",
            prov_box,
        )
        quota_note.setWordWrap(True)
        quota_note.setFont(px_font(8))
        quota_note.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
        pb_lay.addWidget(quota_note)
        root.addWidget(prov_box)

        # ── Redacted Activity History ────────────────────────────────────────
        act_hdr = QHBoxLayout()
        a_title = QLabel("Recent activity (redacted audit log)", self)
        a_title.setFont(px_font(10, QFont.Weight.DemiBold))
        a_title.setStyleSheet(f"color: {C.WHITE}; border: none; background: transparent;")
        act_hdr.addWidget(a_title)
        act_hdr.addStretch()
        ref_btn = QPushButton("Refresh", self)
        ref_btn.setFixedHeight(24)
        ref_btn.setFont(px_font(9))
        ref_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        ref_btn.setStyleSheet(btn_css("dim"))
        ref_btn.clicked.connect(self.refresh)
        act_hdr.addWidget(ref_btn)
        root.addLayout(act_hdr)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(scroll_css() + f" QScrollArea {{ background: {C.BAR_BG}; border: 1px solid {C.BORDER}; border-radius: 6px; }}")
        self._act_container = QWidget()
        self._act_container.setStyleSheet(f"background: {C.BAR_BG};")
        self._act_lay = QVBoxLayout(self._act_container)
        self._act_lay.setContentsMargins(10, 8, 10, 8)
        self._act_lay.setSpacing(4)
        scroll.setWidget(self._act_container)
        root.addWidget(scroll, 1)

        # Safety footer
        foot = QLabel(
            "Default ultron_enabled=False · manual_hardware_verified=False · "
            "AirControl frozen · No secrets are displayed in this panel.",
            self,
        )
        foot.setFont(px_font(9))
        foot.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
        root.addWidget(foot)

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

    def _on_toggle_clicked(self) -> None:
        if self._read_enabled():
            self._confirming_enable = False
            self._confirm_row.hide()
            self._write_enabled(False)
            self.stop_requested.emit()
            self.mode_changed.emit(False)
            self.refresh()
        else:
            self._confirming_enable = True
            self._confirm_row.show()

    def _confirm_enable(self) -> None:
        self._confirming_enable = False
        self._confirm_row.hide()
        self._write_enabled(True)
        self.mode_changed.emit(True)
        self.refresh()

    def _cancel_enable(self) -> None:
        self._confirming_enable = False
        self._confirm_row.hide()

    def refresh(self) -> None:
        enabled = self._read_enabled()
        if enabled:
            self._mode_card.setStyleSheet(
                f"QFrame {{ background: {C.BAR_BG}; border: 1px solid {C.ACC}; border-radius: 6px; }}"
            )
            self._mode_badge.setText("ULTRON · RESTRICTED")
            self._mode_badge.setStyleSheet(f"color: {C.ACC}; background: transparent; border: none;")
            self._mode_desc.setText(
                "Restricted desktop tasks are enabled. Risky actions require HUD confirmation, "
                "password fields stay blocked, and physical validation is still pending."
            )
            self._toggle_btn.setText("Disable ULTRON")
            self._toggle_btn.setStyleSheet(btn_css("dim"))
        else:
            self._mode_card.setStyleSheet(
                f"QFrame {{ background: {C.BAR_BG}; border: 1px solid {C.BORDER}; border-radius: 6px; }}"
            )
            self._mode_badge.setText("JARVIS · DEFAULT")
            self._mode_badge.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
            self._mode_desc.setText(
                "ULTRON is disabled by default. JARVIS handles voice, text, and desktop tools "
                "normally. Enabling turns on restricted multi-step tasks; unrestricted autonomy stays off."
            )
            self._toggle_btn.setText("Enable restricted mode")
            self._toggle_btn.setStyleSheet(btn_css("primary"))

        # Providers (boolean configured state only)
        for label, key, lbl in self._prov_labels:
            ok = _provider_configured(key, key)
            short = label.replace(" Gemini", "")
            lbl.setText(f"{short}: {'ready' if ok else 'unset'}")
            lbl.setStyleSheet(
                f"color: {C.GREEN if ok else C.TEXT_DIM}; border: none; background: transparent;"
            )
        self._sel_lbl.setText(_selection_summary())
        self._usage_lbl.setText(_usage_summary_text(self._usage_tracker))

        # Audit rows (redacted by core.ultron.audit)
        while self._act_lay.count():
            item = self._act_lay.takeAt(0)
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
            empty = QLabel("No task activity recorded yet.", self._act_container)
            empty.setFont(px_font(10))
            empty.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
            self._act_lay.addWidget(empty)
        else:
            for r in rows:
                try:
                    ts = datetime.datetime.fromtimestamp(float(r.get("ts", 0))).strftime("%H:%M:%S")
                except Exception:
                    ts = "--:--:--"
                act = str(r.get("action_type", ""))[:26]
                lvl = str(r.get("safety_level", "allow"))
                out = str(r.get("outcome", ""))[:22]
                ms = float(r.get("latency_ms", 0.0) or 0.0)
                line = QLabel(f"{ts}  {act:<26} [{lvl:<8}] {out:<18} {ms:>6.1f} ms", self._act_container)
                line.setFont(px_font(9, mono=True))
                clr = C.RED if out in ("blocked", "cancelled", "stopped", "failed") else (
                    C.ACC if lvl == "firm" else C.TEXT_MED
                )
                line.setStyleSheet(f"color: {clr}; border: none; background: transparent;")
                self._act_lay.addWidget(line)
        self._act_lay.addStretch()

    def _close(self) -> None:
        self.hide()
        self.closed.emit()
