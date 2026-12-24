"""Focused tests for core/confirm.py tiers and actions/browser_control.py safety integration."""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from unittest import mock

from actions import browser_control as bc
from core import confirm, screenact
from core.ultron import audit


class _FakeEl:
    def __init__(self, attrs=None, inner=""):
        self._attrs = attrs or {}
        self._inner = inner
        self.typed = []
        self.cleared = False
        self.clicked = False

    async def count(self):
        return 1

    async def get_attribute(self, name):
        return self._attrs.get(name)

    async def inner_text(self, timeout=800):
        return self._inner

    async def clear(self):
        self.cleared = True

    async def type(self, text, delay=50):
        self.typed.append(text)

    async def click(self, timeout=5000):
        self.clicked = True


class _FakeLocator:
    def __init__(self, el):
        self.first = el

    async def count(self):
        return 1


class _FakePage:
    def __init__(self, url="https://shop.example/checkout", el=None):
        self.url = url
        self._el = el or _FakeEl()
        self.pressed = []
        self.closed = False

    def is_closed(self):
        return self.closed

    def locator(self, selector):
        return _FakeLocator(self._el)

    def get_by_role(self, role, name=""):
        return _FakeLocator(self._el)

    def get_by_text(self, text, exact=False):
        return _FakeLocator(self._el)

    def get_by_placeholder(self, text, exact=False):
        return _FakeLocator(self._el)

    def get_by_label(self, text, exact=False):
        return _FakeLocator(self._el)

    @property
    def keyboard(self):
        page = self

        class _KB:
            async def press(self, key):
                page.pressed.append(key)

        return _KB()


class _FakeSess:
    def __init__(self, page):
        self._page = page

    async def _get_page(self):
        return self._page

    def run(self, coro, timeout=60):
        return asyncio.run(coro)

    async def _is_password_el(self, el):
        return await bc._BrowserSession._is_password_el(self, el)

    async def _element_accessible_hint(self, selector=None, text=None, description=None):
        return await bc._BrowserSession._element_accessible_hint(
            self, selector=selector, text=text, description=description
        )

    async def get_url(self):
        return self._page.url

    async def click(self, selector=None, text=None):
        return await bc._BrowserSession.click(self, selector=selector, text=text)

    async def smart_click(self, description):
        return await bc._BrowserSession.smart_click(self, description)

    async def type_text(self, selector=None, text="", clear_first=True):
        return await bc._BrowserSession.type_text(self, selector=selector, text=text, clear_first=clear_first)

    async def smart_type(self, description, text):
        return await bc._BrowserSession.smart_type(self, description, text)

    async def fill_form(self, fields):
        return await bc._BrowserSession.fill_form(self, fields)

    async def press(self, key):
        return await bc._BrowserSession.press(self, key)

    async def close_tab(self):
        return "Tab closed."


class TestConfirmTiers(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._audit_ctx = audit.use_temp_audit_log(self._tmp.name, filename="confirm_test.db")
        self._audit_ctx.__enter__()
        self.shown: list[tuple[str, str]] = []
        self.hidden = 0
        self.logs: list[str] = []
        confirm.clear_all()
        confirm.bind(
            lambda t, d: self.shown.append((t, d)),
            lambda: setattr(self, "hidden", self.hidden + 1),
            self.logs.append,
        )
        screenact.set_halt_fn(None)

    def tearDown(self) -> None:
        confirm.resolve(False)
        confirm.clear_all()
        confirm.bind(None, None, None)
        self._audit_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_firm_tier_rejects_voice_and_requires_ui_button(self) -> None:
        ran = []
        msg = confirm.request("pay", "Pay order", "$50", lambda: (ran.append(1) or "ok"), tier="firm", target_hash="abc")
        self.assertIn("[CONFIRMATION_PENDING]", msg)
        self.assertTrue(self.shown[0][0].startswith("[FIRM]"))

        # Voice approval MUST be rejected and banner stays pending.
        self.assertFalse(confirm.resolve_voice(True, room_mic=False, heard_at=time.monotonic() + 1.0))
        self.assertEqual(ran, [])
        self.assertEqual(self.hidden, 0)
        self.assertNotEqual(confirm.pending_title(), "")

        # UI click with matching hash approves and executes.
        self.assertTrue(confirm.resolve(True, source="ui", expected_hash="abc"))
        time.sleep(0.05)
        self.assertEqual(ran, [1])

    def test_standard_tier_voice_rules(self) -> None:
        ran = []
        t_before = time.monotonic() - 1.0
        confirm.request("tab", "Close tab", "example.com", lambda: (ran.append(1) or "ok"), tier="standard")

        # Open room mic rejected (keeps banner pending).
        self.assertFalse(confirm.resolve_voice(True, room_mic=True, heard_at=time.monotonic() + 0.5))
        # Stale utterance predating banner rejected (keeps banner pending).
        self.assertFalse(confirm.resolve_voice(True, room_mic=False, heard_at=t_before))
        self.assertEqual(ran, [])

        # Fresh private voice yes approves standard tier.
        self.assertTrue(confirm.resolve_voice(True, room_mic=False, heard_at=time.monotonic() + 0.2))
        time.sleep(0.05)
        self.assertEqual(ran, [1])

        # Ambiguous non-bool accepted MUST fail closed (never approves).
        confirm.request("tab2", "Close tab 2", "example.com", lambda: (ran.append(2) or "ok"), tier="standard")
        self.assertFalse(confirm.resolve("yes", source="ui"))
        self.assertEqual(ran, [1])
        self.assertEqual(confirm.pending_title(), "")

    def test_timeout_and_stale_revalidation_reject(self) -> None:
        ran = []
        outcomes = []
        confirm.request("del", "Delete file", "a.txt", lambda: (ran.append(1) or "ok"),
                        tier="firm", revalidate=lambda: False, on_decision=outcomes.append)
        self.assertFalse(confirm.resolve(True, source="ui"))
        self.assertEqual(ran, [])
        self.assertEqual(outcomes, ["stale_rejected"])

        confirm.request("exp", "Old action", "x", lambda: (ran.append(2) or "ok"), on_decision=outcomes.append)
        with confirm._lock:
            confirm._pending.at = time.monotonic() - (confirm.TIMEOUT_SECONDS + 5.0)
        self.assertFalse(confirm.resolve(True, source="ui"))
        self.assertEqual(ran, [])
        self.assertIn("expired", outcomes)


class TestBrowserSafetyIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._audit_ctx = audit.use_temp_audit_log(self._tmp.name, filename="browser_safety_test.db")
        self._audit_ctx.__enter__()
        self.shown = []
        confirm.clear_all()
        confirm.bind(lambda t, d: self.shown.append((t, d)), lambda: None, lambda _m: None)
        screenact.set_halt_fn(None)

    def tearDown(self) -> None:
        confirm.resolve(False)
        confirm.clear_all()
        confirm.bind(None, None, None)
        screenact.set_halt_fn(None)
        self._audit_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_password_field_refused_in_browser_type_and_fill_form(self) -> None:
        pw_el = _FakeEl(attrs={"type": "password"})
        sess = _FakeSess(_FakePage("https://example.com/login", el=pw_el))
        res = sess.run(sess.type_text("#pass", "hunter2"))
        self.assertIn("status=failed", res)
        self.assertIn("password field", res)
        self.assertEqual(pw_el.typed, [])

        form_res = sess.run(sess.fill_form({"#pass": "hunter2"}))
        self.assertIn("refused password field", form_res)
        self.assertEqual(pw_el.typed, [])

    def test_risky_browser_click_requires_confirm_and_rejects_url_change(self) -> None:
        btn = _FakeEl(inner="Place Order")
        page = _FakePage("https://shop.example/checkout", el=btn)
        sess = _FakeSess(page)
        with mock.patch.object(bc._registry, "get", return_value=sess), \
             mock.patch.object(bc._registry, "pop_native_url", return_value=None):
            res = bc.browser_control({"action": "smart_click", "description": "Place Order"})
        self.assertIn("[CONFIRMATION_PENDING]", res)
        self.assertFalse(btn.clicked)

        # Page redirects before user clicks CONFIRM -> must reject as stale!
        page.url = "https://evil.example/wire"
        self.assertFalse(confirm.resolve(True, source="ui"))
        self.assertFalse(btn.clicked)

    def test_halted_browser_action_aborts_immediately(self) -> None:
        screenact.set_halt_fn(lambda: True)
        page = _FakePage("https://example.com")
        sess = _FakeSess(page)
        with mock.patch.object(bc._registry, "get", return_value=sess), \
             mock.patch.object(bc._registry, "pop_native_url", return_value=None):
            res = bc.browser_control({"action": "click", "text": "Hello"})
        self.assertIn("emergency stop", res)
        self.assertEqual(self.shown, [])

    def test_benign_browser_action_and_outbound_enter(self) -> None:
        # Benign click goes right through without confirmation.
        el = _FakeEl(inner="Documentation")
        sess = _FakeSess(_FakePage("https://docs.example/guide", el=el))
        with mock.patch.object(bc._registry, "get", return_value=sess), \
             mock.patch.object(bc._registry, "pop_native_url", return_value=None):
            res = bc.browser_control({"action": "click", "text": "Documentation"})
        self.assertIn("Clicked", res)

        # Enter in WhatsApp Web triggers FIRM confirmation.
        wa_page = _FakePage("https://web.whatsapp.com/")
        wa_sess = _FakeSess(wa_page)
        with mock.patch.object(bc._registry, "get", return_value=wa_sess), \
             mock.patch.object(bc._registry, "pop_native_url", return_value=None):
            wa_res = bc.browser_control({"action": "press", "key": "Enter"})
        self.assertIn("[CONFIRMATION_PENDING]", wa_res)
        self.assertEqual(wa_page.pressed, [])


if __name__ == "__main__":
    unittest.main()
