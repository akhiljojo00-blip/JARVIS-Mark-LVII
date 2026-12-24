"""
core/ultron/browser_adapter.py — Unified safe browser DOM adapter for ULTRON.

Delegates ALL browser operations through actions/browser_control.py so DOM
actions share the exact same:
  - Safety classifier (core.ultron.safety)
  - Confirmation & HUD-only FIRM approval (core.confirm)
  - Emergency stop (core.screenact.is_halted)
  - Redacted audit logging (core.ultron.audit)
  - Password/OTP refusal & SPA element-fingerprint revalidation

Zero Qt imports. Zero parallel browser execution engine. Zero AirControl imports.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from core.ultron import safety

_log = logging.getLogger("ultron.browser_adapter")

ALLOWED_SCHEMES = frozenset({"http", "https"})

# Input types whose values must NEVER be exposed to the model or logged.
_SENSITIVE_INPUT_TYPES = frozenset({"password", "hidden"})
_SENSITIVE_AUTOCOMPLETE = frozenset({
    "current-password", "new-password", "one-time-code", "cc-number", "cc-csc", "cc-exp",
})


def validate_url(url: str) -> tuple[bool, str]:
    """Allow only well-formed http/https URLs (blocks file://, javascript:, data:, etc.)."""
    raw = str(url or "").strip()
    if not raw:
        return False, "empty URL"
    if len(raw) > 2048:
        return False, "URL exceeds maximum length"
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        return False, "URL contains control characters"
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False, f"disallowed URL scheme: {parsed.scheme or 'none'!r}"
    if not parsed.netloc:
        return False, "URL is missing host"
    return True, ""


def _default_browser_call(action: str, params: dict[str, Any]) -> str:
    from actions.browser_control import browser_control
    payload = {"action": action}
    payload.update(params)
    return str(browser_control(payload))


def _is_sensitive_descriptor(el: dict[str, Any]) -> bool:
    itype = str(el.get("type", "") or "").lower()
    ac = str(el.get("autocomplete", "") or "").lower()
    if itype in _SENSITIVE_INPUT_TYPES or ac in _SENSITIVE_AUTOCOMPLETE:
        return True
    name_blob = " ".join(str(el.get(k, "") or "") for k in ("name", "id", "label", "aria_label", "placeholder"))
    sens, _why = safety.sensitive_target(name_blob, input_type=itype)
    return sens


def sanitize_dom_elements(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip password/OTP/secret values and mark protected fields before model exposure."""
    safe_list: list[dict[str, Any]] = []
    for raw in elements[:80]:
        if not isinstance(raw, dict):
            continue
        protected = _is_sensitive_descriptor(raw)
        entry: dict[str, Any] = {
            "role": str(raw.get("role") or raw.get("tag") or "element")[:32],
            "selector": str(raw.get("selector") or "")[:180],
            "name": "[PROTECTED]" if protected else safety.redact(str(raw.get("name") or raw.get("label") or raw.get("text") or "")[:120]),
            "protected": protected,
            "enabled": bool(raw.get("enabled", True)),
        }
        if not protected and raw.get("type"):
            entry["input_type"] = str(raw["type"])[:24]
        safe_list.append(entry)
    return safe_list


class BrowserAdapter:
    """Thin safe adapter delegating browser DOM verbs to actions/browser_control.py."""

    def __init__(
        self,
        *,
        browser_fn: Optional[Callable[[str, dict[str, Any]], str]] = None,
    ) -> None:
        self._call = browser_fn or _default_browser_call

    def navigate(self, url: str) -> str:
        ok, err = validate_url(url)
        if not ok:
            return f"status=failed reason={err}"
        return self._call("go_to", {"url": url.strip()})

    def click(
        self,
        *,
        selector: Optional[str] = None,
        text: Optional[str] = None,
        description: Optional[str] = None,
    ) -> str:
        if selector:
            return self._call("click", {"selector": selector, "text": text or ""})
        if description:
            return self._call("smart_click", {"description": description})
        if text:
            return self._call("click", {"text": text})
        return "status=failed reason=missing click target"

    def fill(
        self,
        *,
        selector: Optional[str] = None,
        description: Optional[str] = None,
        text: str = "",
        clear_first: bool = True,
    ) -> str:
        # Defense-in-depth: refuse obvious password/OTP selectors before even calling browser_control.
        target_label = str(selector or description or "")
        sens, why = safety.sensitive_target(target_label)
        if sens:
            return f"status=blocked reason={why}"
        if text and safety.looks_secret(text):
            return "status=blocked reason=refused to type secret/credential value into browser field"
        if selector:
            return self._call("type", {"selector": selector, "text": text, "clear_first": bool(clear_first)})
        if description:
            return self._call("smart_type", {"description": description, "text": text})
        return "status=failed reason=missing fill target"

    def scroll(self, direction: str = "down", amount: int = 500) -> str:
        d = direction.lower() if direction.lower() in ("up", "down", "left", "right") else "down"
        return self._call("scroll", {"direction": d, "amount": max(50, min(3000, int(amount)))})

    def wait(self, ms: int, *, cancel_ev: Optional[threading.Event] = None) -> str:
        deadline = time.monotonic() + max(0.01, min(int(ms), 3000) / 1000.0)
        while time.monotonic() < deadline:
            if cancel_ev is not None and cancel_ev.is_set():
                return "status=cancelled reason=wait interrupted"
            time.sleep(0.02)
        return f"status=done waited={int(ms)}ms"

    def get_url(self) -> str:
        return self._call("get_url", {})

    def read_page(self, *, max_chars: int = 3000) -> str:
        """Read visible page text, redact secrets, and wrap as untrusted data."""
        raw = self._call("get_text", {})
        low = str(raw or "").strip().lower()
        if low.startswith(("status=failed", "status=blocked", "error:")):
            return raw
        return safety.wrap_untrusted("browser", safety.redact(raw[:max_chars]))

    def discover_elements(self) -> list[dict[str, Any]]:
        """Discover visible interactive DOM elements from the active Playwright session.

        Returns an empty list cleanly if no Playwright session is currently active.
        Never returns password, hidden, OTP, or payment-card field values.
        """
        try:
            from actions import browser_control as bc
            if not bc._registry.has():
                return []
            sess = bc._registry.get()
            if sess is None:
                return []

            async def _query():
                page = await sess._get_page()
                return await page.evaluate("""() => {
                    const out = [];
                    const els = document.querySelectorAll('a,button,input,textarea,select,[role="button"],[role="link"],[role="textbox"]');
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        const id = el.id ? '#' + el.id : '';
                        const name = el.getAttribute('name') || '';
                        const aria = el.getAttribute('aria-label') || '';
                        const type = (el.getAttribute('type') || '').toLowerCase();
                        const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
                        const role = el.getAttribute('role') || el.tagName.toLowerCase();
                        const label = aria || el.getAttribute('placeholder') || name || (el.innerText || '').trim().slice(0, 80);
                        const sel = id || (name ? `${el.tagName.toLowerCase()}[name="${name}"]` : '');
                        out.push({role, selector: sel, name: label, id: el.id || '', type, autocomplete: ac, enabled: !el.disabled});
                        if (out.length >= 80) break;
                    }
                    return out;
                }""")

            raw_items = sess.run(_query(), timeout=5)
            if isinstance(raw_items, list):
                return sanitize_dom_elements(raw_items)
        except Exception as exc:
            _log.warning(
                "discover_elements failed (%s): %s",
                type(exc).__name__,
                safety.redact(str(exc)),
            )
            return []
        return []
