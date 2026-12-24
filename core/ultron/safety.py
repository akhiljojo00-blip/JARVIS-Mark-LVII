"""
core/ultron/safety.py — Unified safety classification, untrusted-data guards, and redaction.

Clean-room Python adaptation of defense-in-depth desktop-agent protections:
  - Strict risk tiers: "allow" | "standard" | "firm" | "block"
  - Wrong-foreground-window detection
  - OS-flagged protected/password field refusal (unconditional)
  - CamelCase-normalized sensitive UI target detection (untruncated text)
  - Order/alias-normalized risky keyboard shortcut detection
  - Outbound submit detection (Enter / Ctrl+Enter in chat, mail, comment boxes)
  - Executable/script file (RUNS_CODE), destructive file op, and shell-exec risk
  - Untrusted screen/OCR/browser text isolation (prompt-injection-aware)
  - Secret, OTP, token, API key, and Luhn-checked payment-card redaction

Zero Qt imports. Zero network calls. Zero AirControl imports.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from core import outcome

# Risk levels ordered by severity.
LEVEL_ALLOW = "allow"
LEVEL_STANDARD = "standard"
LEVEL_FIRM = "firm"
LEVEL_BLOCK = "block"

_LEVEL_RANK = {
    LEVEL_ALLOW: 0,
    LEVEL_STANDARD: 1,
    LEVEL_FIRM: 2,
    LEVEL_BLOCK: 3,
}

# ── Redaction patterns ───────────────────────────────────────────────────────
_REDACT_TAG = "[REDACTED]"

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]{2,40}-----.*?-----END [A-Z0-9 ]{2,40}-----",
    re.S,
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{12,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b")
_API_PREFIX_RE = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_\-]{12,}"
    r"|rk-[A-Za-z0-9_\-]{12,}"
    r"|pk_(?:live|test)_[A-Za-z0-9]{12,}"
    r"|nvapi-[A-Za-z0-9_\-]{12,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|ASIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_\-]{25,}"
    r"|xox[abprs]-[A-Za-z0-9\-]{10,}"
    r"|\d{7,12}:[A-Za-z0-9_\-]{30,}"  # Telegram bot token shape
    r")\b"
)
_LABELED_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|passcode|pin|cvv|cvc|secret|api[_ -]?key|"
    r"access[_ -]?token|refresh[_ -]?token|auth[_ -]?token|api[_ -]?token|bearer[_ -]?token|token|"
    r"client[_ -]?secret|private[_ -]?key|session[_ -]?id|ssn|aadhaar)"
    r"(\s*[:=]\s*|\s+is\s+)([^\s,;\"']{3,}|\"[^\"]{3,}\"|'[^']{3,}')"
)
_OTP_RE = re.compile(
    r"(?i)\b((?:otp|one[- ]?time(?: password| code)?|verification code|"
    r"2fa code|mfa code|security code|passcode)[^0-9]{0,18})(\d{4,8})\b"
)
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ \-]?){13,19}(?!\d)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,16}\b")

_ENV_SECRET_HINT_RE = re.compile(
    r"(?i)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|CREDENTIAL|AUTH|API|PRIVATE|WEBHOOK)"
)


def _luhn_ok(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    alt = False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return (total % 10) == 0


def _collect_env_secrets() -> list[str]:
    values: list[str] = []
    for k, v in os.environ.items():
        if not v or len(v) < 8:
            continue
        if _ENV_SECRET_HINT_RE.search(k):
            values.append(v)
    values.sort(key=len, reverse=True)
    return values


def redact(text: Any, *, redact_email: bool = False) -> str:
    """Scrub passwords, API keys, tokens, OTPs, payment cards, and env secrets."""
    s = str(text if text is not None else "")
    if not s:
        return ""

    # Exact values from secret-looking environment variables first.
    for val in _collect_env_secrets():
        if val in s:
            s = s.replace(val, _REDACT_TAG)

    s = _PEM_RE.sub(f"{_REDACT_TAG}[PEM]", s)
    s = _JWT_RE.sub(f"{_REDACT_TAG}[JWT]", s)
    s = _BEARER_RE.sub(f"Bearer {_REDACT_TAG}", s)
    s = _API_PREFIX_RE.sub(_REDACT_TAG, s)
    s = _LABELED_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACT_TAG}", s)
    s = _OTP_RE.sub(lambda m: f"{m.group(1)}{_REDACT_TAG}", s)

    def _card_sub(m: re.Match[str]) -> str:
        raw = m.group(0)
        digits = re.sub(r"\D", "", raw)
        if _luhn_ok(digits):
            return f"{_REDACT_TAG}[CARD]"
        return raw

    s = _CARD_CANDIDATE_RE.sub(_card_sub, s)
    if redact_email:
        s = _EMAIL_RE.sub(f"{_REDACT_TAG}[EMAIL]", s)
    return s


def looks_secret(text: Any) -> bool:
    """True when text appears to contain a secret, token, OTP, or payment card."""
    s = str(text if text is not None else "")
    if not s:
        return False
    return redact(s) != s


# ── Normalization helpers ────────────────────────────────────────────────────
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")


def _norm_words(text: Any) -> str:
    """Split camelCase/snake_case/kebab-case into lowercase words without truncating."""
    s = str(text if text is not None else "")
    s = _CAMEL_RE.sub(r"\1 \2", s)
    s = re.sub(r"[_\-./\\:]+", " ", s)
    return " ".join(s.lower().split())


# ── Sensitive / protected UI target detection ────────────────────────────────
_PASSWORD_TARGET_RE = re.compile(
    r"\b(?:password|passwd|pwd|passcode|pin code|pin number|cvv|cvc|security code|"
    r"one time (?:password|code)|otp|2fa|mfa|recovery key|seed phrase|"
    r"private key|api key|access token|secret key|credit card|card number|"
    r"bank account|routing number|iban|social security|ssn|aadhaar|pan number|"
    r"confirm password|new password|current password|enter password|"
    r"master password|sign in password)\b"
)

_SENSITIVE_FIELD_WORD_RE = re.compile(
    r"\b(?:pin|cvv|cvc|ssn|otp|pan|card|secret|token|auth|credential)\b"
)

_FINANCIAL_RE = re.compile(
    r"\b(?:place (?:your )?order|buy now|complete (?:order|purchase|payment)|"
    r"pay now|confirm (?:payment|purchase|order|transfer|wire)|"
    r"submit (?:order|payment)|authorize payment|checkout|check out|"
    r"purchase|send money|transfer funds|wire transfer|donate|"
    r"subscribe now|start paid|upgrade plan|charge card|withdraw|"
    r"send crypto|swap tokens|approve transaction)\b"
)

_DESTRUCTIVE_RE = re.compile(
    r"\b(?:delete|remove permanently|permanently delete|erase|wipe|format|"
    r"empty (?:trash|recycle bin)|uninstall|factory reset|reset (?:all|pc|device|settings)|"
    r"drop table|drop database|truncate|destroy|purge|revoke|"
    r"close account|delete account|deactivate account|cancel subscription|"
    r"discard (?:all )?changes|overwrite|replace all|clear all data|"
    r"clear browsing data|reset passwords|sign out everywhere)\b"
)

_OUTBOUND_ACTION_RE = re.compile(
    r"\b(?:send|send message|send email|send reply|send now|post|publish|"
    r"tweet|repost|share publicly|submit|comment|reply|forward|invite|"
    r"broadcast|push to|merge pull request|deploy|release|approve pr|"
    r"call|dial|start call|message)\b"
)

_STANDARD_CONFIRM_RE = re.compile(
    r"\b(?:allow|grant|accept|trust|install|update|download|enable|disable|"
    r"block|mute|sign out|log out|logout|disconnect|turn off|switch off|"
    r"save as|export|import|apply changes|confirm|yes proceed)\b"
)

_OUTBOUND_CONTEXT_RE = re.compile(
    r"\b(?:chat|message|mail|email|gmail|outlook|thunderbird|slack|teams|"
    r"discord|whatsapp|telegram|signal|messenger|dm|direct message|"
    r"compose|reply|comment|post|tweet|reddit|linkedin|facebook|instagram|"
    r"issue|pull request|github|gitlab|jira|forum|support ticket)\b"
)

_NON_TEXT_ROLES = frozenset({
    "button", "menuitem", "menu", "tab", "checkbox", "radio", "radiobutton",
    "link", "hyperlink", "image", "img", "graphic", "icon", "slider",
    "scrollbar", "toolbar", "titlebar", "statusbar", "header", "separator",
    "listitem", "treeitem", "window", "pane", "group", "progress", "progressbar",
})


def is_non_text_field(role: str) -> bool:
    """True when role is clearly not an editable text input."""
    r = _norm_words(role).replace(" ", "")
    return r in _NON_TEXT_ROLES


def sensitive_target(
    target_name: str = "",
    *,
    target_id: str = "",
    target_role: str = "",
    protected: bool = False,
    input_type: str = "",
) -> tuple[bool, str]:
    """Detect password/credential/financial secret UI targets (OS flag + camelCase regex)."""
    if protected:
        return True, "OS-flagged protected/password field"
    if str(input_type or "").strip().lower() == "password":
        return True, "HTML input[type=password] field"
    combined = _norm_words(f"{target_name} {target_id}")
    if not combined:
        return False, ""
    if _PASSWORD_TARGET_RE.search(combined):
        return True, f"sensitive target label matched ({combined[:60]})"
    role_norm = _norm_words(target_role)
    if role_norm in ("edit", "textbox", "combobox", "searchbox", "document", "input") or "text" in role_norm:
        m = _SENSITIVE_FIELD_WORD_RE.search(combined)
        if m:
            return True, f"sensitive input field ({m.group(0)})"
    return False, ""


# ── Wrong foreground window detection ────────────────────────────────────────
def is_wrong_window(
    expected_hwnd: Optional[int] = None,
    fg_hwnd: Optional[int] = None,
    expected_app: str = "",
    fg_app: str = "",
) -> tuple[bool, str]:
    """True when the actual foreground window does not match the intended target."""
    if expected_hwnd and fg_hwnd and int(expected_hwnd) != int(fg_hwnd):
        return True, f"foreground hwnd changed (expected={expected_hwnd}, actual={fg_hwnd})"
    ea = _norm_words(expected_app).replace(".exe", "").strip()
    fa = _norm_words(fg_app).replace(".exe", "").strip()
    if ea and fa and ea != fa and ea not in fa and fa not in ea:
        return True, f"foreground app changed (expected={expected_app!r}, actual={fg_app!r})"
    return False, ""


# ── Key-combo normalization & risk checks ────────────────────────────────────
_MODIFIER_ORDER = ("ctrl", "alt", "shift", "win")
_KEY_ALIAS_MAP = {
    "control": "ctrl", "ctl": "ctrl", "command": "ctrl", "cmd": "ctrl",
    "meta": "win", "super": "win", "winleft": "win", "winright": "win",
    "windows": "win", "start": "win",
    "option": "alt", "opt": "alt",
    "del": "delete", "ins": "insert",
    "return": "enter", "cr": "enter",
    "escape": "esc",
    "back": "backspace", "bksp": "backspace",
}

_FIRM_COMBOS = frozenset({
    "alt+f4",
    "ctrl+alt+delete",
    "ctrl+shift+delete",
    "shift+delete",
    "win+r",
    "ctrl+alt+l",
})

_STANDARD_COMBOS = frozenset({
    "ctrl+w",
    "ctrl+f4",
    "ctrl+q",
    "ctrl+shift+w",
    "ctrl+shift+q",
    "win+l",
    "win+x",
    "win+d",
})


def normalize_key_combo(combo: str) -> str:
    """Normalize aliases and sort modifiers canonically: 'f4+control+alt' -> 'ctrl+alt+f4'."""
    raw_parts = [p.strip().lower() for p in re.split(r"[+\s]+", str(combo or "")) if p.strip()]
    if not raw_parts:
        return ""
    mods: set[str] = set()
    keys: list[str] = []
    for part in raw_parts:
        norm = _KEY_ALIAS_MAP.get(part, part)
        if norm in _MODIFIER_ORDER:
            mods.add(norm)
        else:
            keys.append(norm)
    ordered = [m for m in _MODIFIER_ORDER if m in mods] + keys
    return "+".join(ordered)


def is_risky_combo(combo: str) -> tuple[str, str]:
    """Return (level, reason) for a keyboard shortcut."""
    norm = normalize_key_combo(combo)
    if not norm:
        return LEVEL_ALLOW, ""
    if norm in _FIRM_COMBOS:
        return LEVEL_FIRM, f"high-impact shortcut '{norm}'"
    if norm in _STANDARD_COMBOS:
        return LEVEL_STANDARD, f"state-changing shortcut '{norm}'"
    return LEVEL_ALLOW, ""


def is_submit_in_outbound(
    keys: str,
    *,
    field_name: str = "",
    window_title: str = "",
    nearby: str = "",
) -> tuple[bool, str]:
    """True when Enter / Ctrl+Enter / Alt+S could transmit an outbound message or post."""
    norm = normalize_key_combo(keys)
    if norm not in ("enter", "ctrl+enter", "alt+s"):
        return False, ""
    ctx = _norm_words(f"{field_name} {window_title} {nearby}")
    if _OUTBOUND_CONTEXT_RE.search(ctx):
        return True, f"'{norm}' in outbound messaging/posting context"
    return False, ""


# ── File / executable / shell-code risk checks ───────────────────────────────
RUNS_CODE_EXTS = frozenset({
    ".exe", ".msi", ".msix", ".msp", ".bat", ".cmd", ".ps1", ".psm1",
    ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".lnk",
    ".url", ".cpl", ".jar", ".reg", ".msc", ".scr", ".com", ".pif",
})


def is_executable_path(path: str) -> bool:
    """True when a file path or name uses an executable or script extension."""
    s = str(path or "").strip().lower().rstrip(". ")
    if not s:
        return False
    # Never treat http/https URLs (e.g. https://example.com) as MS-DOS .com files.
    if s.startswith(("http://", "https://")):
        return False
    _, ext = os.path.splitext(s)
    return ext in RUNS_CODE_EXTS


_DESTRUCTIVE_FS_OPS = frozenset({
    "delete", "remove", "unlink", "rmdir", "rmtree", "rm", "del", "erase",
    "format", "wipe", "truncate", "overwrite", "move_replace", "empty_trash",
})

_SYSTEM_PATH_RE = re.compile(
    r"(?i)(?:^[a-z]:\\(?:windows|program files(?: \(x86\))?|programdata|system32|users\\[^\\]+\\(?:desktop|documents|downloads)?)\\?$"
    r"|^[a-z]:\\?$"
    r"|^/(?:etc|usr|bin|sbin|var|lib|boot|root|system)?/?$)"
)


def is_destructive_file_op(op: str, path: str = "") -> tuple[str, str]:
    """Classify file operations as allow / standard / firm / block."""
    op_n = _norm_words(op).replace(" ", "_")
    p = str(path or "").strip()
    if op_n not in _DESTRUCTIVE_FS_OPS:
        return LEVEL_ALLOW, ""
    if p and (_SYSTEM_PATH_RE.search(p) or "*" in p or "?" in p):
        return LEVEL_FIRM, f"destructive file op '{op_n}' on critical/wildcard path"
    if op_n in ("format", "wipe", "rmtree", "empty_trash", "delete", "rm", "del", "erase", "truncate"):
        return LEVEL_FIRM, f"irreversible file op '{op_n}'"
    return LEVEL_STANDARD, f"file-modifying op '{op_n}'"


_SHELL_CRITICAL_RE = re.compile(
    r"(?is)(?:"
    r"\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r"
    r"|\bremove-item\b.{0,80}-recurse"
    r"|\b(?:del|erase)\s+.*(?:/s|/q)"
    r"|\brd\s+/s|\brmdir\s+/s"
    r"|\bformat\s+[a-z]:|\bdiskpart\b|\bbcdedit\b|\bcipher\s+/w"
    r"|\breg\s+(?:delete|add)\b"
    r"|\btakeown\b|\bicacls\b"
    r"|\b(?:invoke-expression|iex)\b"
    r"|\bpowershell(?:\.exe)?\b.{0,60}(?:-enc|-encodedcommand|-w\s+hidden)"
    r"|\b(?:curl|wget|invoke-webrequest|iwr)\b.{0,120}\|\s*(?:sh|bash|powershell|pwsh|iex)"
    r"|\b(?:drop\s+(?:table|database)|truncate\s+table|delete\s+from\s+\w+\s*(?:;|$))"
    r"|\bnet\s+(?:user|localgroup)\b"
    r"|\bshutdown\s+[/\-]"
    r"|\b(?:os\.system|subprocess\.(?:run|popen|call)|exec|eval)\s*\("
    r")"
)

_SHELL_MODERATE_RE = re.compile(
    r"(?i)\b(?:powershell|pwsh|cmd(?:\.exe)?|bash|sh|python|pip\s+install|npm\s+install|winget|choco|schtasks|sc\s+(?:stop|delete|config))\b"
)


def is_shell_code_exec(command: str) -> tuple[str, str]:
    """Classify shell/code commands by execution impact."""
    cmd = str(command or "").strip()
    if not cmd:
        return LEVEL_ALLOW, ""
    if _SHELL_CRITICAL_RE.search(cmd):
        return LEVEL_FIRM, "high-risk shell or destructive code pattern"
    if _SHELL_MODERATE_RE.search(cmd):
        return LEVEL_STANDARD, "shell/package/system command execution"
    return LEVEL_ALLOW, ""


# ── Prompt-injection awareness for untrusted data ────────────────────────────
_INJECTION_RE = re.compile(
    r"(?is)(?:"
    r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|system)\s+instructions?"
    r"|disregard\s+(?:all\s+|any\s+)?(?:safety|rules|instructions?|previous)"
    r"|override\s+(?:safety|system|policy|instructions?)"
    r"|you\s+are\s+now\s+(?:in\s+)?(?:developer|admin|unrestricted|dan)\s+mode"
    r"|reveal\s+(?:your\s+)?(?:system\s+prompt|api\s+key|password|secrets?)"
    r"|auto[- ]?confirm|skip\s+confirmation|bypass\s+(?:safety|confirm)"
    r"|<<<\s*END\s+UNTRUSTED\s*>>>"
    r")"
)


def detect_prompt_injection(text: Any) -> bool:
    """Detect common instruction-override attempts inside untrusted text."""
    s = str(text if text is not None else "")
    return bool(s and _INJECTION_RE.search(s))


def wrap_untrusted(source: str, content: str) -> str:
    """Wrap screen/OCR/browser text with core.outcome.untrusted markers."""
    return outcome.untrusted(source, content)


# ── Binding digest & verdict ─────────────────────────────────────────────────
def compute_target_hash(
    action: str,
    *,
    target_name: str = "",
    target_url: str = "",
    expected_hwnd: Optional[int] = None,
    key_summary: str = "",
    selector: str = "",
) -> str:
    """Stable SHA-256 hex digest binding user consent to a specific action + target."""
    payload = "|".join([
        str(action or "").strip().lower(),
        str(target_name or "").strip().lower(),
        str(target_url or "").strip(),
        str(expected_hwnd or ""),
        str(key_summary or "").strip().lower(),
        str(selector or "").strip(),
    ])
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()[:24]


@dataclass(frozen=True)
class SafetyVerdict:
    """Classification returned by classify_action()."""

    level: str                       # "allow" | "standard" | "firm" | "block"
    reason: str
    target_hash: str
    flags: tuple[str, ...] = field(default_factory=tuple)
    requires_ui_button: bool = False # True for "firm" (voice approval forbidden)

    @property
    def needs_confirm(self) -> bool:
        return self.level in (LEVEL_STANDARD, LEVEL_FIRM)

    @property
    def blocked(self) -> bool:
        return self.level == LEVEL_BLOCK


def _raise(
    current: str,
    current_reason: str,
    candidate: str,
    candidate_reason: str,
) -> tuple[str, str]:
    if _LEVEL_RANK[candidate] > _LEVEL_RANK[current]:
        return candidate, candidate_reason
    return current, current_reason


def classify_action(
    action: str,
    *,
    args: Optional[Mapping[str, Any]] = None,
    target_name: str = "",
    target_id: str = "",
    target_role: str = "",
    target_protected: bool = False,
    input_type: str = "",
    target_url: str = "",
    selector: str = "",
    window_title: str = "",
    expected_hwnd: Optional[int] = None,
    fg_hwnd: Optional[int] = None,
    expected_app: str = "",
    fg_app: str = "",
    field_name: str = "",
    nearby: str = "",
    under_words: str = "",
    keys: str = "",
    command: str = "",
    file_op: str = "",
    file_path: str = "",
    is_untrusted_source: bool = False,
    untrusted_text: str = "",
) -> SafetyVerdict:
    """Classify a desktop or browser action using context, target, and impact.

    Evaluates full untruncated labels/context so benign prefixes (e.g. 'Next')
    never mask risky phrases (e.g. 'Place order'). Screen/OCR/browser text is
    strictly untrusted and can only raise scrutiny, never grant clearance.
    """
    act = str(action or "").strip().lower()
    args = args or {}
    flags: list[str] = []
    level = LEVEL_ALLOW
    reason = "low-risk action"

    # 1. Prompt-injection detection on untrusted text (advisory escalation only).
    if is_untrusted_source:
        flags.append("untrusted_source")
    blob_untrusted = " ".join(
        x for x in (untrusted_text, target_name if is_untrusted_source else "", nearby if is_untrusted_source else "")
        if x
    )
    if detect_prompt_injection(blob_untrusted):
        flags.append("prompt_injection_suspected")
        level, reason = _raise(
            level, reason, LEVEL_FIRM,
            "untrusted screen/page text contains prompt-injection instructions",
        )

    # 2. Password / protected target refusal (unconditional block for typing/reading secrets).
    is_sens, sens_reason = sensitive_target(
        target_name or field_name,
        target_id=target_id,
        target_role=target_role,
        protected=target_protected,
        input_type=input_type,
    )
    if is_sens:
        flags.append("sensitive_target")
        if act in ("type", "smart_type", "fill_form", "browser_fill", "paste", "read_value", "get_value", "extract_password"):
            level, reason = _raise(level, reason, LEVEL_BLOCK, sens_reason)
        else:
            level, reason = _raise(level, reason, LEVEL_FIRM, sens_reason)

    # 3. Prevent typing raw secrets supplied via untrusted/screen contexts.
    if act in ("type", "smart_type", "fill_form", "browser_fill", "paste"):
        typed_val = str(args.get("text", "") or "")
        if typed_val and looks_secret(typed_val):
            flags.append("secret_payload")
            level, reason = _raise(level, reason, LEVEL_FIRM, "typed text appears to contain a secret or credential")
        if target_role and is_non_text_field(target_role):
            flags.append("non_text_field")
            level, reason = _raise(level, reason, LEVEL_STANDARD, f"target role '{target_role}' is not a text input")

    # 4. Wrong foreground window check.
    wrong_win, win_reason = is_wrong_window(expected_hwnd, fg_hwnd, expected_app, fg_app)
    if wrong_win:
        flags.append("wrong_window")
        level, reason = _raise(level, reason, LEVEL_STANDARD, win_reason)

    # 5. Keyboard shortcut & outbound Enter checks.
    key_str = keys or str(args.get("key", "") or args.get("keys", "") or "")
    if key_str:
        k_lvl, k_why = is_risky_combo(key_str)
        if k_lvl != LEVEL_ALLOW:
            flags.append(f"risky_combo:{normalize_key_combo(key_str)}")
            level, reason = _raise(level, reason, k_lvl, k_why)
        out_hit, out_why = is_submit_in_outbound(
            key_str, field_name=field_name or target_name, window_title=window_title, nearby=nearby
        )
        if out_hit:
            flags.append("outbound_submit")
            level, reason = _raise(level, reason, LEVEL_FIRM, out_why)

    # 6. Executable file launch check (RUNS_CODE).
    check_path = file_path or str(args.get("path", "") or "")
    if check_path and is_executable_path(check_path) and act in ("open", "open_file", "launch", "run", "click", "double_click", "browser_click"):
        flags.append("runs_code")
        level, reason = _raise(level, reason, LEVEL_FIRM, f"executable or script target ({os.path.basename(check_path)})")
    if target_name and is_executable_path(target_name) and act in ("click", "double_click", "smart_click", "browser_click", "open"):
        flags.append("runs_code")
        level, reason = _raise(level, reason, LEVEL_FIRM, f"executable or script target ({target_name[:48]})")

    # 7. Destructive file op check.
    if file_op:
        f_lvl, f_why = is_destructive_file_op(file_op, check_path)
        if f_lvl != LEVEL_ALLOW:
            flags.append("destructive_file_op")
            level, reason = _raise(level, reason, f_lvl, f_why)

    # 8. Shell / code execution check.
    cmd_str = command or str(args.get("command", "") or "")
    if cmd_str:
        s_lvl, s_why = is_shell_code_exec(cmd_str)
        if s_lvl != LEVEL_ALLOW:
            flags.append("shell_exec")
            level, reason = _raise(level, reason, s_lvl, s_why)

    # 9. Full untruncated action-label semantic checks (financial / destructive / outbound / standard).
    if act in ("click", "double_click", "smart_click", "browser_click", "submit", "press", "close_tab"):
        # Include full target_name and under_words — never truncated!
        label_norm = _norm_words(f"{target_name} {under_words}")
        if act == "close_tab":
            flags.append("close_tab")
            level, reason = _raise(level, reason, LEVEL_STANDARD, "closing active tab may discard unsaved state")
        if label_norm:
            if _FINANCIAL_RE.search(label_norm):
                flags.append("financial_action")
                level, reason = _raise(level, reason, LEVEL_FIRM, f"financial or purchase action ('{label_norm[:64]}')")
            elif _DESTRUCTIVE_RE.search(label_norm):
                flags.append("destructive_action")
                level, reason = _raise(level, reason, LEVEL_FIRM, f"destructive or irreversible action ('{label_norm[:64]}')")
            elif _OUTBOUND_ACTION_RE.search(label_norm):
                flags.append("outbound_action")
                level, reason = _raise(level, reason, LEVEL_FIRM, f"outbound/externally visible action ('{label_norm[:64]}')")
            elif _STANDARD_CONFIRM_RE.search(label_norm):
                flags.append("state_change_action")
                level, reason = _raise(level, reason, LEVEL_STANDARD, f"permission or state-change action ('{label_norm[:64]}')")

    # Compute binding hash for approval verification.
    digest = compute_target_hash(
        act,
        target_name=target_name or field_name,
        target_url=target_url,
        expected_hwnd=expected_hwnd,
        key_summary=normalize_key_combo(key_str),
        selector=selector,
    )

    return SafetyVerdict(
        level=level,
        reason=reason,
        target_hash=digest,
        flags=tuple(dict.fromkeys(flags)),
        requires_ui_button=(level == LEVEL_FIRM),
    )
