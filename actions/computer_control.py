#computer_control.py
import io
import json
import platform
import re
import string
import subprocess
import sys

if platform.system() == "Windows":
    _WIN_HIDE: dict = {"creationflags": subprocess.CREATE_NO_WINDOW}
else:
    _WIN_HIDE: dict = {}
import time
import random
from pathlib import Path

from core import appidentity, outcome
from core.lazyimport import LazyModule, installed

# pyautogui and pyperclip are imported on first USE, not at launch — see
# core/lazyimport.py for why and for what stays the same. The flags still mean
# "is it installed?" and still answer without importing anything.
_PYAUTOGUI = installed("pyautogui")
_PYPERCLIP = installed("pyperclip")


def _configure_pyautogui(module) -> None:
    """Settings that used to sit beside the import, run once when it happens."""
    module.FAILSAFE = True
    module.PAUSE    = 0.05


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


_BASE         = _base_dir()
_CONFIG_PATH  = _BASE / "config" / "api_keys.json"
_MEMORY_PATH  = _BASE / "memory" / "long_term.json"

def _load_config() -> dict:
    try:
        from memory.config_manager import load_api_keys
        return load_api_keys()
    except Exception:
        return {}

def _platform_os() -> str:
    return {"Windows": "windows", "Darwin": "mac", "Linux": "linux"}.get(
        platform.system(), "linux"
    )

def _get_os() -> str:
    return _load_config().get("os_system", _platform_os()).lower()


def _get_api_key() -> str:
    try:
        from memory.config_manager import get_gemini_key
        return get_gemini_key() or ""
    except Exception:
        return ""

_SAFE_SCREENSHOT_ROOTS = (
    Path.home(),
)

def _safe_screenshot_path(requested: str | None) -> Path:
    fallback = Path.home() / "Desktop" / "jarvis_screenshot.png"
    if not requested:
        return fallback
    try:
        p = Path(requested).expanduser().resolve()
        for root in _SAFE_SCREENSHOT_ROOTS:
            if p.is_relative_to(root.resolve()):
                p.parent.mkdir(parents=True, exist_ok=True)
                return p
    except Exception:
        pass
    return fallback

def _require_pyautogui():
    """Refuse early, with the sentence that says what to install.

    The import itself is the module `__getattr__`'s job; this stays exactly
    what it was — the check that turns a missing optional dependency into an
    instruction rather than a traceback.
    """
    if not _PYAUTOGUI:
        raise RuntimeError("PyAutoGUI not installed. Run: pip install pyautogui")


def _require_pyperclip() -> bool:
    """Is the clipboard usable? Returns a bool rather than raising, because
    every caller already has a hotkey fallback written for the case where it
    is not — turning that into an exception would break the path built to
    survive it."""
    return _PYPERCLIP

_FIRST_NAMES = [
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Drew", "Quinn",
    "Avery", "Blake", "Cameron", "Dakota", "Emerson", "Finley", "Harper",
]
_LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Wilson", "Moore", "Taylor", "Anderson", "Thomas", "Jackson",
]
_DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "proton.me", "mail.com"]


def _random_data(data_type: str) -> str:
    dt = data_type.lower().strip()

    if dt == "first_name":
        return random.choice(_FIRST_NAMES)

    if dt == "last_name":
        return random.choice(_LAST_NAMES)

    if dt == "name":
        return f"{random.choice(_FIRST_NAMES)} {random.choice(_LAST_NAMES)}"

    if dt == "email":
        first = random.choice(_FIRST_NAMES).lower()
        last  = random.choice(_LAST_NAMES).lower()
        num   = random.randint(10, 999)
        return f"{first}.{last}{num}@{random.choice(_DOMAINS)}"

    if dt == "username":
        return f"{random.choice(_FIRST_NAMES).lower()}{random.randint(100, 9999)}"

    if dt == "password":
        chars = string.ascii_letters + string.digits + "!@#$%"
        raw   = (
            random.choice(string.ascii_uppercase)
            + random.choice(string.digits)
            + random.choice("!@#$%")
            + "".join(random.choices(chars, k=9))
        )
        return "".join(random.sample(raw, len(raw)))

    if dt == "phone":
        return f"+1{random.randint(200,999)}{random.randint(1_000_000, 9_999_999)}"

    if dt == "birthday":
        y = random.randint(1980, 2000)
        m = random.randint(1, 12)
        d = random.randint(1, 28)
        return f"{m:02d}/{d:02d}/{y}"

    if dt == "address":
        num    = random.randint(100, 9999)
        street = random.choice(["Main St", "Oak Ave", "Park Blvd", "Elm St", "Cedar Ln"])
        return f"{num} {street}"

    if dt == "zip_code":
        return str(random.randint(10000, 99999))

    if dt == "city":
        return random.choice(["New York", "Los Angeles", "Chicago", "Houston", "Phoenix"])

    return f"random_{data_type}_{random.randint(1000, 9999)}"

def _user_profile() -> dict:
    """Read identity fields from long-term memory."""
    try:
        if _MEMORY_PATH.exists():
            data     = json.loads(_MEMORY_PATH.read_text(encoding="utf-8"))
            identity = data.get("identity", {})
            return {k: v.get("value", "") for k, v in identity.items()}
    except Exception:
        pass
    return {}

def _type(text: str, interval: float = 0.03) -> str:
    from core import screenact
    res = screenact.type_text(text)
    if not res.ok:
        return str(res)
    return f"Typed: {text[:60]}{'…' if len(text) > 60 else ''}"


def _smart_type(text: str, clear_first: bool = True) -> str:
    from core import screenact
    if clear_first:
        _clear_field()
        time.sleep(0.05)
    res = screenact.type_text(text)
    if not res.ok:
        return str(res)
    return f"Smart-typed: {text[:60]}{'…' if len(text) > 60 else ''}"


def _click(x=None, y=None, button: str = "left", clicks: int = 1) -> str:
    from core import screenact
    if x is not None and y is not None:
        pt = screenact.Point(int(x), int(y), origin="legacy", label="computer_control")
        res = screenact.click(pt, button=button, clicks=clicks)
        if not res.ok:
            return str(res)
        return f"{'Double-c' if clicks == 2 else 'C'}licked ({x}, {y}) [{button}]"
    if screenact.is_halted():
        return str(screenact._fail("click", "aborted by emergency stop"))
    _require_pyautogui()
    cx, cy = pyautogui.position()
    if screenact._lands_on_self(int(cx), int(cy)):
        return str(screenact._fail("click", screenact.SELF_POINT,
                                   origin="legacy", point=(int(cx), int(cy))))
    pyautogui.click(button=button, clicks=clicks)
    return f"Clicked at current position [{button}]"


def _hotkey(*keys) -> str:
    from core import screenact
    chord = "+".join(str(k).strip() for k in keys if str(k).strip())
    res = screenact.press(chord)
    if not res.ok:
        return str(res)
    return f"Hotkey: {'+'.join(keys)}"


def _press(key: str) -> str:
    from core import screenact
    res = screenact.press(key)
    if not res.ok:
        return str(res)
    return f"Pressed: {key}"


def _scroll(direction: str = "down", amount: int = 3) -> str:
    from core import screenact
    amount = max(1, min(20, abs(int(amount))))
    res = screenact.scroll(direction=direction, amount=amount)
    if not res.ok:
        return str(res)
    return f"Scrolled {direction} ×{amount}"


def _move(x: int, y: int, duration: float = 0.3) -> str:
    from core import screenact
    pt = screenact.Point(int(x), int(y), origin="legacy", label="computer_control")
    res = screenact.hover(pt)
    if not res.ok:
        return str(res)
    return f"Mouse → ({x}, {y})"


def _drag(x1: int, y1: int, x2: int, y2: int, duration: float = 0.5) -> str:
    from core import screenact
    start = screenact.Point(int(x1), int(y1), origin="legacy", label="drag_start")
    end = screenact.Point(int(x2), int(y2), origin="legacy", label="drag_end")
    res = screenact.drag(start, end, duration=duration)
    if not res.ok:
        return str(res)
    return f"Dragged ({x1},{y1}) → ({x2},{y2})"


def _clipboard_get() -> str:
    if _require_pyperclip():
        return pyperclip.paste()
    _hotkey("ctrl", "c")
    time.sleep(0.2)
    return "(copied — pyperclip unavailable for read)"


def _clipboard_paste(text: str) -> str:
    from core import screenact
    if screenact.is_halted():
        return str(screenact._fail("paste", "aborted by emergency stop"))
    if screenact._self_has_keyboard():
        return str(screenact._fail("paste", screenact.SELF_FOCUS))
    if not _require_pyperclip():
        return "pyperclip not available"
    pyperclip.copy(text)
    time.sleep(0.1)
    res = screenact.press("ctrl+v")
    if not res.ok:
        return str(res)
    return f"Pasted: {text[:60]}{'…' if len(text) > 60 else ''}"


def _screenshot(save_path: str | None = None) -> str:
    _require_pyautogui()
    path = _safe_screenshot_path(save_path)
    img  = pyautogui.screenshot()
    img.save(str(path))
    return f"Screenshot saved: {path}"


def _clear_field() -> str:
    from core import screenact
    res_sel = screenact.press("ctrl+a")
    if not res_sel.ok:
        return str(res_sel)
    time.sleep(0.05)
    res_del = screenact.press("delete")
    if not res_del.ok:
        return str(res_del)
    return "Field cleared"

def _focus_window(title: str) -> str:
    os_name = _get_os()

    if os_name == "windows":
        try:
            # 1. Native Win32 API window activation (fast, zero subprocess, zero injection risk)
            try:
                import win32gui
                import win32con
                target_hwnd = None
                title_clean = str(title).strip()
                title_low = title_clean.lower()

                def _enum_win_cb(hwnd, _):
                    nonlocal target_hwnd
                    if win32gui.IsWindowVisible(hwnd):
                        w_text = win32gui.GetWindowText(hwnd)
                        if w_text and title_low in w_text.lower():
                            target_hwnd = hwnd
                            return False
                    return True

                win32gui.EnumWindows(_enum_win_cb, None)
                if target_hwnd:
                    win32gui.ShowWindow(target_hwnd, win32con.SW_RESTORE)
                    win32gui.SetForegroundWindow(target_hwnd)
                    time.sleep(0.3)
                    return f"Focused window: {title}"
            except Exception:
                pass

            # 2. Safe PowerShell fallback via stdin (never command-string interpolation)
            ps_script = "$t = [Console]::In.ReadLine(); if ($t) { (New-Object -ComObject WScript.Shell).AppActivate($t) }"
            clean_title = "".join(c for c in str(title) if c not in "\r\n")
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                input=clean_title + "\n",
                text=True,
                capture_output=True, timeout=5, **_WIN_HIDE,
            )
            time.sleep(0.3)
            return f"Focused window: {title}"
        except Exception as e:
            return f"focus_window (Windows) failed: {e}"

    if os_name == "mac":
        safe_title = str(title).replace("\\", "\\\\").replace('"', '\\"')
        script = (
            f'tell application "System Events" to '
            f'set frontmost of (first process whose name contains "{safe_title}") to true'
        )
        try:
            subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, timeout=5,
            )
            time.sleep(0.3)
            return f"Focused window: {title}"
        except Exception as e:
            return f"focus_window (macOS) failed: {e}"

    if os_name == "linux":
        try:
            result = subprocess.run(
                ["wmctrl", "-a", title],
                capture_output=True, timeout=5,
            )
            if result.returncode == 0:
                time.sleep(0.3)
                return f"Focused window: {title}"
        except FileNotFoundError:
            pass
        try:
            result = subprocess.run(
                ["xdotool", "search", "--name", title, "windowactivate"],
                capture_output=True, timeout=5,
            )
            time.sleep(0.3)
            return f"Focused window: {title}"
        except FileNotFoundError:
            return "focus_window (Linux) requires wmctrl or xdotool"
        except Exception as e:
            return f"focus_window (Linux) failed: {e}"

    return f"focus_window: unknown OS '{os_name}'"

def _close_app(app_name: str, confirmed_index: int | None = None) -> str:
    """Close the application the user named — that one, and never this one.

    THE BUG THIS REPLACES
        `computer_settings.close_app` was two lines:

            if _OS == "Darwin": pyautogui.hotkey("command", "q")
            else:               pyautogui.hotkey("alt", "f4")

        No target. It sent Alt+F4 to whatever window had focus, and while
        somebody is talking to the assistant the window with focus is very
        often the assistant — which is why people reported that asking it to
        close an app closed JARVIS itself. It also returned nothing at all, so
        the model announced a success it had no information about.

        The keystroke is not fixable by aiming it better. "The focused window"
        is the wrong idea: the user named an application, so the application is
        what should be found and asked to close.

    HOW THIS ONE BEHAVES
        * The name is matched against what is actually RUNNING — no list of
          applications, so anything on any machine in any country works.
        * The assistant's own process tree is never a candidate. When the only
          thing matching is the assistant, that is said out loud rather than
          obeyed.
        * Two equally good matches is a question, not a coin toss. Closing the
          wrong window loses somebody's unsaved work.
        * It asks politely — WM_CLOSE on Windows, SIGTERM elsewhere — so an
          application with unsaved changes gets to say so, and it NEVER
          escalates to a kill.
        * It then checks whether the process is gone, and answers `done` only
          if it is.
    """
    app_name = (app_name or "").strip()
    if not app_name:
        return outcome.failed("close_app", "no application name was given")

    if not appidentity._PSUTIL:
        return outcome.failed(
            "close_app",
            "psutil is not installed, so running applications cannot be found "
            "- run: pip install psutil",
            app=app_name,
        )

    matches = appidentity.running(app_name)

    if not matches:
        # Nothing, or nothing that is not us. Telling those two apart matters:
        # "it is not running" and "the only thing by that name is me" need
        # completely different sentences.
        including_self = appidentity.running(app_name, include_self=True)
        if any(m.is_self for m in including_self):
            return outcome.failed(
                "close_app",
                "the only thing matching that name is the assistant itself, "
                "and it will not close itself - if the user really wants the "
                "assistant closed they should close its window themselves",
                app=app_name,
            )
        return outcome.failed(
            "close_app",
            "no running application matches that name - it may already be "
            "closed, or be running under a different name",
            app=app_name,
        )

    # Group by process NAME, because twenty `opera.exe` are one application
    # with nineteen helpers, not twenty applications — and closing "Opera"
    # means all of them. `matches` is already best-first, so insertion order
    # here ranks the groups.
    by_name: dict[str, list] = {}
    for match in matches:
        by_name.setdefault(match.label, []).append(match)

    ranked = list(by_name.items())          # [(name, [matches...]), ...]
    target_name, group = ranked[0]

    # Two DIFFERENT applications that answer equally well is a question, not a
    # coin toss. Only when they tie: "discord" beating "discordcanary" on an
    # exact match is a clear winner and interrupting the user to confirm it
    # would be the assistant refusing to do an unambiguous thing.
    if len(ranked) > 1 and not confirmed_index:
        best_score = group[0].score
        tied = [name for name, ms in ranked if ms[0].score == best_score]
        if len(tied) > 1:
            return outcome.ask(
                "close_app",
                f"more than one application matches '{app_name}' equally well: "
                f"{', '.join(tied[:4])} - which one should be closed?",
                app=app_name, candidates=len(tied),
            )
        print(f"[ComputerControl] close_app: '{app_name}' -> {target_name} "
              f"(also matched: {', '.join(n for n, _ in ranked[1:5])})")

    closed, still_open, reason = 0, 0, ""
    for match in group:
        gone, detail = appidentity.request_close(match)
        if gone:
            closed += 1
        else:
            still_open += 1
            reason = reason or detail

    if closed and not still_open:
        return outcome.done(
            "close_app", app=app_name, closed=target_name,
            processes=closed, verified=True,
        )

    if closed and still_open:
        # Partly gone. Common and benign for multi-process applications: the
        # window is shut and a background helper is taking its time. Said as
        # `unverified` because that is exactly what it is.
        return outcome.unverified(
            "close_app",
            f"{closed} of {closed + still_open} processes closed; the rest are "
            f"still running - {reason}",
            app=app_name, closed=target_name,
        )

    return outcome.failed(
        "close_app", reason or "the application did not close",
        app=app_name, matched=target_name,
    )


def _screen_find(description: str) -> tuple[int, int] | None:
    api_key = _get_api_key()
    if not api_key:
        print("[ComputerControl] ⚠️ No API key for screen_find")
        return None

    try:
        from google import genai
        from google.genai import types as gtypes

        _require_pyautogui()
        w, h  = pyautogui.size()
        img   = pyautogui.screenshot()
        buf   = io.BytesIO()
        img.save(buf, format="PNG")
        image_bytes = buf.getvalue()

        prompt = (
            f"This is a screenshot of a {w}×{h} pixel screen. "
            f"Locate the UI element described as: '{description}'. "
            f"Reply with ONLY the center coordinates as: x,y "
            f"If the element is not visible, reply: NOT_FOUND"
        )

        from core import gemini
        response = gemini.call(
            [gtypes.Part.from_bytes(data=image_bytes, mime_type="image/png"), prompt],
            tier=gemini.FAST, timeout_ms=20_000,
        )
        if response is None:
            return None

        text = (response.text or "").strip()
        if "NOT_FOUND" in text.upper():
            return None

        match = re.search(r"(\d+)\s*,\s*(\d+)", text)
        if match:
            return int(match.group(1)), int(match.group(2))

    except Exception as e:
        print(f"[ComputerControl] ⚠️ screen_find failed: {e}")

    return None

def _cc_audit(action: str, safety_level: str, result: str, *,
              target_summary: str = "", args: dict | None = None,
              confirm_tier: str = "none", confirm_outcome: str = "none",
              error: str = "") -> None:
    try:
        from core.ultron import audit
        audit.get_audit_log().record(
            f"computer_control:{action}",
            mode="jarvis",
            origin="computer_control",
            safety_level=safety_level,
            confirm_tier=confirm_tier,
            confirm_outcome=confirm_outcome,
            target_summary=target_summary or action,
            args=args,
            outcome=result[:40],
            error=error,
        )
    except Exception:
        pass


def _cc_fg_title() -> str:
    try:
        from core import screenview
        _app, title, _pid, _hwnd = screenview._foreground()
        return str(title or "")
    except Exception:
        return ""


def _cc_fg_hwnd() -> int:
    try:
        from core import screenview
        _app, _title, _pid, hwnd = screenview._foreground()
        return int(hwnd) if isinstance(hwnd, int) else 0
    except Exception:
        return 0


def _cc_safety_gate(action: str, params: dict) -> str | None:
    """Shared Phase 4 safety/consent/audit gate for legacy computer_control actions (F6A-03).

    Returns None when safe to run immediately, or a refusal/[CONFIRMATION_PENDING] string.
    """
    from core import confirm, screenact
    from core.ultron import safety

    gated_actions = (
        "type", "smart_type", "click", "left_click", "double_click", "right_click",
        "drag", "hotkey", "press", "paste", "clear_field", "screen_click",
    )
    if action not in gated_actions:
        return None

    if screenact.is_halted():
        _cc_audit(action, "firm", "cancelled", error="aborted by emergency stop")
        return outcome.failed("computer_control", "aborted by emergency stop")

    fg_title = _cc_fg_title()
    fg_hwnd = _cc_fg_hwnd()

    raw_keys = params.get("keys", "")
    key_str = (
        "+".join(str(k).strip() for k in raw_keys)
        if isinstance(raw_keys, list) else str(raw_keys or "")
    )
    if action == "press":
        key_str = str(params.get("key", "enter") or "enter")
    elif action == "clear_field":
        key_str = "ctrl+a"

    target_name = str(params.get("description", "") or "")
    norm_action = (
        "click" if action in ("left_click", "double_click", "right_click", "screen_click")
        else ("press" if action in ("hotkey", "clear_field") else action)
    )

    verdict = safety.classify_action(
        norm_action,
        args=params,
        target_name=target_name,
        window_title=fg_title,
        expected_hwnd=fg_hwnd or None,
        fg_hwnd=fg_hwnd or None,
        keys=key_str,
        is_untrusted_source=bool(target_name),
    )

    if verdict.blocked:
        _cc_audit(action, verdict.level, "blocked", target_summary=target_name or key_str,
                  args=params, error=verdict.reason)
        return outcome.failed("computer_control", verdict.reason)

    if not verdict.needs_confirm:
        return None

    params_copy = dict(params)
    expected_hwnd = fg_hwnd

    def _revalidate() -> bool:
        if screenact.is_halted():
            return False
        if expected_hwnd:
            now_hwnd = _cc_fg_hwnd()
            if now_hwnd and now_hwnd != expected_hwnd:
                return False
        return True

    def _run_approved() -> str:
        if not _revalidate():
            _cc_audit(action, verdict.level, "stale_rejected",
                      target_summary=target_name or key_str,
                      confirm_tier=verdict.level, confirm_outcome="stale_rejected")
            return outcome.failed("computer_control", "foreground window changed after confirmation; cancelled")
        res = _dispatch_computer_action(action, params_copy)
        _cc_audit(action, verdict.level, "executed",
                  target_summary=target_name or key_str, args=params_copy,
                  confirm_tier=verdict.level, confirm_outcome="executed")
        return res

    title = f"Computer {action}: {safety.redact((key_str or target_name or fg_title or action)[:56])}"
    detail = f"Window: {safety.redact(fg_title[:80]) or '(unknown)'}\nReason: {verdict.reason}"
    msg = confirm.request(
        f"cc_{action}",
        title,
        detail,
        _run_approved,
        tier=verdict.level,
        target_hash=verdict.target_hash,
        revalidate=_revalidate,
    )
    _cc_audit(action, verdict.level, "confirm_pending",
              target_summary=target_name or key_str, args=params_copy,
              confirm_tier=verdict.level, confirm_outcome="pending")
    return msg


def _dispatch_computer_action(action: str, params: dict) -> str:
    if action == "type":
        return _type(params.get("text", ""))

    if action == "smart_type":
        return _smart_type(
            params.get("text", ""),
            clear_first=params.get("clear_first", True),
        )

    if action in ("click", "left_click"):
        return _click(params.get("x"), params.get("y"), "left", 1)

    if action == "double_click":
        return _click(params.get("x"), params.get("y"), "left", 2)

    if action == "right_click":
        return _click(params.get("x"), params.get("y"), "right", 1)

    if action == "move":
        return _move(int(params.get("x", 0)), int(params.get("y", 0)))

    if action == "drag":
        return _drag(
            int(params.get("x1", 0)), int(params.get("y1", 0)),
            int(params.get("x2", 0)), int(params.get("y2", 0)),
        )

    if action == "hotkey":
        raw  = params.get("keys", "")
        keys = [k.strip() for k in raw.split("+")] if isinstance(raw, str) else raw
        return _hotkey(*keys)

    if action == "press":
        return _press(params.get("key", "enter"))

    if action == "scroll":
        return _scroll(
            direction=params.get("direction", "down"),
            amount=int(params.get("amount", 3)),
        )

    if action == "copy":
        return _clipboard_get()

    if action == "paste":
        return _clipboard_paste(params.get("text", ""))

    if action == "screenshot":
        return _screenshot(params.get("path"))

    if action == "screen_find":
        coords = _screen_find(params.get("description", ""))
        return f"{coords[0]},{coords[1]}" if coords else "NOT_FOUND"

    if action == "screen_click":
        desc   = params.get("description", "")
        coords = _screen_find(desc)
        if coords:
            time.sleep(0.2)
            click_res = _click(x=coords[0], y=coords[1])
            if "FAILED" in str(click_res) or "aborted" in str(click_res).lower():
                return click_res
            return f"Clicked '{desc}' at {coords}"
        return f"Element not found on screen: '{desc}'"

    if action == "wait":
        secs = float(params.get("seconds", 1.0))
        secs = min(secs, 30.0)
        time.sleep(secs)
        return f"Waited {secs}s"

    if action == "clear_field":
        return _clear_field()

    if action == "focus_window":
        return _focus_window(params.get("title", ""))

    if action in ("close_app", "close_application", "quit_app"):
        return _close_app(
            params.get("app_name") or params.get("text") or "",
            confirmed_index=params.get("confirmed"),
        )

    if action == "random_data":
        dt     = params.get("type", "name")
        result = _random_data(dt)
        print(f"[ComputerControl] 🎲 random {dt} → {result}")
        return result

    if action == "user_data":
        field   = params.get("field", "name")
        profile = _user_profile()
        value   = profile.get(field, "")
        if not value:
            value = _random_data(field)
            print(f"[ComputerControl] ⚠️ No '{field}' in memory, using random: {value}")
        return value

    return f"Unknown action: '{action}'"


def computer_control(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = params.get("action", "").lower().strip()

    if not action:
        return "No action specified for computer_control."

    if player:
        print(f"[ComputerControl] {action}")

    print(f"[ComputerControl] ▶ {action}")

    try:
        gate = _cc_safety_gate(action, params)
        if gate is not None:
            return gate
        res = _dispatch_computer_action(action, params)
        if action in (
            "type", "smart_type", "click", "left_click", "double_click", "right_click",
            "drag", "hotkey", "press", "paste", "clear_field", "screen_click", "close_app",
            "close_application", "quit_app",
        ):
            _cc_audit(action, "allow", "executed", args=params)
        return res
    except Exception as e:
        print(f"[ComputerControl] ❌ {action}: {e}")
        _cc_audit(action, "allow", "failed", error=str(e))
        return f"computer_control '{action}' failed: {e}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "computer_control",
    "description": (
        "Direct computer control: type, click, hotkeys, scroll, move mouse, "
        "screenshots, find elements on screen, and CLOSE an application. "
        "Use action='close_app' with 'app_name' whenever the user asks to "
        "close, quit or exit a program - 'close Spotify', 'quit Chrome'. "
        "Always name the application in 'app_name'; there is no action that "
        "closes 'whatever is in front', because that is usually the assistant. "
        "To OPEN an application use the open_app tool instead. "
        "Read the status the tool returns: 'done' means it was confirmed, "
        "'unverified' means it was requested and could NOT be confirmed - say "
        "so rather than claiming success - and 'ask' means nothing was done "
        "and the question must go to the user first."
    ),
    # Used in place of `description` only when a small model is on a tool
    # budget - Gemini still gets the full text. See providers/schema.py.
    "brief": (
        "Controls the computer: type, click, hotkeys, scroll, screenshots, and close_app to close a named application (put its name in 'app_name'). Use open_app to open one."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "type | smart_type | click | double_click | right_click | hotkey | press | scroll | move | copy | paste | screenshot | wait | clear_field | focus_window | close_app | screen_find | screen_click | random_data | user_data"
            },
            "app_name": {
                "type": "STRING",
                "description": (
                    "For close_app: the application to close, named as the "
                    "user said it. Any application running on the machine "
                    "works - there is no fixed list. Never leave this empty."
                )
            },
            "confirmed": {
                "type": "BOOLEAN",
                "description": (
                    "For close_app: set true only after the tool asked which "
                    "application was meant AND the user answered. Pass their "
                    "answer in 'app_name'."
                )
            },
            "text": {
                "type": "STRING",
                "description": "Text to type or paste"
            },
            "x": {
                "type": "INTEGER",
                "description": "X coordinate"
            },
            "y": {
                "type": "INTEGER",
                "description": "Y coordinate"
            },
            "keys": {
                "type": "STRING",
                "description": "Key combination e.g. 'ctrl+c'"
            },
            "key": {
                "type": "STRING",
                "description": "Single key e.g. 'enter'"
            },
            "direction": {
                "type": "STRING",
                "description": "up | down | left | right"
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll amount (default: 3)"
            },
            "seconds": {
                "type": "NUMBER",
                "description": "Seconds to wait"
            },
            "title": {
                "type": "STRING",
                "description": "Window title for focus_window"
            },
            "description": {
                "type": "STRING",
                "description": "Element description for screen_find/screen_click"
            },
            "type": {
                "type": "STRING",
                "description": "Data type for random_data"
            },
            "field": {
                "type": "STRING",
                "description": "Field for user_data: name|email|city"
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Clear field before typing (default: true)"
            },
            "path": {
                "type": "STRING",
                "description": "Save path for screenshot"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": computer_control,
}
