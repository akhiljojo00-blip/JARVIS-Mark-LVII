"""Comprehensive Phase 6B regression tests covering F6A-01 through F6A-14 + model selection."""
from __future__ import annotations

import asyncio
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from actions import computer_control as cc
from core import confirm, screenact, screenview
from core.ultron import (
    audit,
    fastpath,
    loop as lmod,
    model_select as ms,
    perception,
    router as rmod,
    stop as stop_mod,
)
from providers import llm_openai


def _snap(hwnd: int = 100, title: str = "Notepad", elements=None, thumb=None) -> perception.Snapshot:
    view = screenview.View(
        os_name="windows", source="uia", degraded=False,
        app=title, title=title, pid=1234, bounds=(0, 0, 1280, 720),
        elements=list(elements or []), windows=[(1, title)],
    )
    return perception.Snapshot(
        at_ms=time.monotonic() * 1000.0,
        hwnd=hwnd, pid=1234, app=f"{title}.exe", title=title,
        view=view, image=None,
        monitor={"left": 0, "top": 0, "width": 1280, "height": 720},
        px_per_unit=1.0,
        thumb=thumb if thumb is not None else np.zeros((40, 64), dtype=np.uint8),
    )


class _Snapper:
    def __init__(self, snaps):
        self._snaps = snaps if isinstance(snaps, list) else [snaps]
        self._i = 0

    def read_now(self, **_kw):
        s = self._snaps[min(self._i, len(self._snaps) - 1)]
        self._i += 1
        return s


class TestPhase6BExecutionSafety(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._audit_ctx = audit.use_temp_audit_log(self._tmp.name, filename="p6b.db", max_rows=500)
        self.audit_log = self._audit_ctx.__enter__()
        self.stop_ctrl = stop_mod.StopController(
            poll_s=0.01,
            key_down_fn=lambda _vk: False,
            cursor_pos_fn=lambda: (500, 500),
            release_fn=lambda: ["mouse_left"],
            audit_log=self.audit_log,
        )
        self.shown = []
        confirm.clear_all()
        confirm.bind(lambda t, d: self.shown.append((t, d)), lambda: None, lambda _m: None)
        screenact.set_halt_fn(None)

    def tearDown(self) -> None:
        self.stop_ctrl.detach()
        confirm.clear_all()
        confirm.bind(None, None, None)
        screenact.set_halt_fn(None)
        self._audit_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    # F6A-01: StopController watcher lifecycle & refcount
    def test_f6a01_watcher_starts_and_stops_with_refcount(self) -> None:
        saw_running = {"val": False}

        def _stream(_m, _s, _p, _c):
            saw_running["val"] = self.stop_ctrl.watcher_running
            yield 'done "ok"\n'

        eng = lmod.ExecutionEngine(
            router=rmod.ModelRouter(stream_fn=_stream),
            snapshotter=_Snapper(_snap()),
            stop_ctrl=self.stop_ctrl,
            audit_log=self.audit_log,
        )
        res = eng.run("report status please", allow_fastpath=False)
        self.assertEqual(res.status, lmod.STATUS_SUCCESS)
        self.assertTrue(saw_running["val"])
        self.assertFalse(self.stop_ctrl.watcher_running)

        # Refcounted ownership: releasing 1 of 2 keeps watcher alive.
        self.stop_ctrl.acquire_watcher()
        self.stop_ctrl.acquire_watcher()
        self.assertTrue(self.stop_ctrl.watcher_running)
        self.stop_ctrl.release_watcher()
        self.assertTrue(self.stop_ctrl.watcher_running)
        self.stop_ctrl.release_watcher()
        self.assertFalse(self.stop_ctrl.watcher_running)

    # F6A-02: redirect() waits for old run to exit before resetting stop_event
    def test_f6a02_redirect_prevents_old_run_actions_after_redirect(self) -> None:
        actions_a: list[str] = []
        entered_a = threading.Event()
        release_a = threading.Event()

        def _stream_a(_m, _s, prompt, cancel_ev):
            if "goal B" in prompt:
                yield 'done "goal B done"\n'
                return
            entered_a.set()
            yield 'say "a1"\n'
            release_a.wait(timeout=1.5)
            if not cancel_ev.is_set():
                yield 'open "bad_after_redirect"\n'

        eng = lmod.ExecutionEngine(
            router=rmod.ModelRouter(stream_fn=_stream_a),
            snapshotter=_Snapper(_snap()),
            stop_ctrl=self.stop_ctrl,
            audit_log=self.audit_log,
            open_app_fn=lambda n: (actions_a.append(n) or "status=done"),
        )
        t_a = threading.Thread(target=lambda: eng.run("goal A multi step", allow_fastpath=False))
        t_a.start()
        self.assertTrue(entered_a.wait(timeout=1.0))

        def _unblock() -> None:
            time.sleep(0.05)
            release_a.set()

        threading.Thread(target=_unblock, daemon=True).start()
        res_b = eng.redirect("goal B simple", allow_fastpath=False)
        t_a.join(timeout=2.0)

        self.assertEqual(res_b.status, lmod.STATUS_SUCCESS)
        self.assertNotIn("bad_after_redirect", actions_a)

    # F6A-04: real async SSE cancellation closes task & cleans up <200ms
    def test_f6a04_real_async_provider_stream_cancellation(self) -> None:
        closed_flag = threading.Event()

        class _SlowLLM:
            async def chat(self, messages, tools=None, stream=True, temperature=0.1):
                try:
                    yield {"text": "chunk1"}
                    yield {"usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}}
                    await asyncio.sleep(10.0)
                    yield {"text": "never"}
                finally:
                    closed_flag.set()

        r = rmod.ModelRouter()
        gen = r._begin_generation("sse_test")
        assert gen is not None
        metrics = rmod.RouteMetrics(tier="fast")

        def _cancel_soon() -> None:
            time.sleep(0.05)
            gen.cancel()

        threading.Thread(target=_cancel_soon, daemon=True).start()
        t0 = time.perf_counter()
        chunks = list(r.stream_async_provider(_SlowLLM(), [{"role": "user", "content": "hi"}], gen, metrics))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        r._end_generation(gen)

        self.assertEqual(chunks, ["chunk1"])
        self.assertTrue(closed_flag.wait(timeout=0.5))
        self.assertEqual(metrics.total_tokens, 15)
        self.assertLess(elapsed_ms, 500.0)
        self.assertLess(metrics.cancel_cleanup_ms, 200.0)

    # F6A-06: trailing EOF DSL command (NO newline) gets verify + audit + metrics
    def test_f6a06_trailing_eof_command_verified_and_audited(self) -> None:
        rnd = {"n": 0}

        def _stream(_m, _s, _p, _c):
            rnd["n"] += 1
            if rnd["n"] == 1:
                yield 'open "notepad"'  # NO trailing newline!
            else:
                yield 'done "opened"'   # NO trailing newline!

        grab_n = {"i": 0}

        def _grab():
            grab_n["i"] += 1
            return np.zeros((40, 64), dtype=np.uint8) if grab_n["i"] == 0 else np.full((40, 64), 30, dtype=np.uint8)

        eng = lmod.ExecutionEngine(
            router=rmod.ModelRouter(stream_fn=_stream),
            snapshotter=_Snapper(_snap()),
            stop_ctrl=self.stop_ctrl,
            audit_log=self.audit_log,
            open_app_fn=lambda _n: "status=done",
            grab_thumb_fn=_grab,
        )
        res = eng.run("launch notepad without newline", allow_fastpath=False)
        self.assertEqual(res.status, lmod.STATUS_SUCCESS)
        self.assertEqual(res.metrics.actions_verified, 1)
        actions = [row["action_type"] for row in self.audit_log.recent(10)]
        self.assertIn("loop:open", actions)
        self.assertIn("loop:done", actions)

    # F6A-07: type ... submit calls confirm.request() for outbound chat
    def test_f6a07_type_submit_outbound_requests_confirmation(self) -> None:
        el = screenview.Element(1, screenview.ROLE_EDIT, "Message box", "", 20, 20, 200, 40)
        snap = _snap(hwnd=555, title="WhatsApp - Team Chat", elements=[el])

        def _stream(_m, _s, _p, _c):
            yield 'type #1 "hello team" submit\n'

        eng = lmod.ExecutionEngine(
            router=rmod.ModelRouter(stream_fn=_stream),
            snapshotter=_Snapper(snap),
            stop_ctrl=self.stop_ctrl,
            audit_log=self.audit_log,
        )
        with mock.patch.object(screenact, "type_text", return_value=screenact.Act(ok=True, action="type")), \
             mock.patch.object(screenact, "press") as mock_press:
            res = eng.run("send hello team", allow_fastpath=False)

        self.assertEqual(res.status, lmod.STATUS_BLOCKED)
        self.assertTrue(res.awaiting_confirmation)
        self.assertIn("[CONFIRMATION_PENDING]", res.summary)
        self.assertGreaterEqual(len(self.shown), 1)
        mock_press.assert_not_called()

    # F6A-09: blocked target cannot be bypassed by switching verb (click -> point)
    def test_f6a09_blocked_target_persists_across_verbs(self) -> None:
        el = screenview.Element(7, screenview.ROLE_EDIT, "Master Key", "", 10, 10, 120, 30, protected=True)
        snap = _snap(elements=[el])
        eng = lmod.ExecutionEngine(
            router=rmod.ModelRouter(stream_fn=lambda *_: iter([])),
            snapshotter=_Snapper(snap),
            stop_ctrl=self.stop_ctrl,
            audit_log=self.audit_log,
        )
        run_cancel = threading.Event()
        from core.ultron import dsl
        c1 = dsl.parse_line('type #7 "abc"')
        assert c1 is not None
        r1, _, _ = eng._execute_command(c1, snap, None, 0, run_cancel)
        self.assertEqual(r1.status, lmod.STATUS_BLOCKED)

        # Switching verb to point on the same element/label MUST stay blocked.
        c2 = dsl.parse_line('point "Master Key"')
        assert c2 is not None
        r2, _, _ = eng._execute_command(c2, snap, None, 0, run_cancel)
        self.assertEqual(r2.status, lmod.STATUS_BLOCKED)
        self.assertIn("previously blocked", r2.detail)

    # F6A-12: focus_app and hover honor halt
    def test_f6a12_screenact_focus_and_hover_halt(self) -> None:
        screenact.set_halt_fn(lambda: True)
        with mock.patch.object(screenact, "available", return_value=(True, "")):
            self.assertFalse(screenact.focus_app("notepad").ok)
            self.assertFalse(screenact.hover(screenact.Point(50, 50, origin="element")).ok)

    # F6A-13: untrusted context redacts secrets before cloud transmission
    def test_f6a13_untrusted_context_redacts_secrets(self) -> None:
        el = screenview.Element(1, screenview.ROLE_TEXT, "API key sk-1234567890abcdef", "", 0, 0, 100, 20)
        ctx = lmod._build_untrusted_context(
            _snap(title="Login token=supersecret99", elements=[el]),
            ocr_text="Your OTP is 776655",
            browser_text="password=myhunterpassword",
        )
        self.assertNotIn("sk-1234567890abcdef", ctx)
        self.assertNotIn("supersecret99", ctx)
        self.assertNotIn("776655", ctx)
        self.assertNotIn("myhunterpassword", ctx)
        self.assertIn("<<<UNTRUSTED source=ocr>>>", ctx)
        self.assertIn("[REDACTED]", ctx)

    # F6A-11: dialog & unexpected window change detection
    def test_f6a11_detects_new_dialog_and_window_change(self) -> None:
        s1 = _snap(hwnd=1, title="Editor", elements=[])
        dlg = screenview.Element(2, screenview.ROLE_DIALOG, "Save changes?", "", 100, 100, 300, 150)
        s2 = _snap(hwnd=2, title="Confirm Dialog", elements=[dlg])
        prompts = []
        rnd = {"n": 0}

        def _stream(_m, _s, prompt, _c):
            prompts.append(prompt)
            rnd["n"] += 1
            if rnd["n"] == 1:
                yield 'say "step1"\n'
            else:
                yield 'done "stopped for dialog"\n'

        eng = lmod.ExecutionEngine(
            router=rmod.ModelRouter(stream_fn=_stream),
            snapshotter=_Snapper([s1, s2]),
            stop_ctrl=self.stop_ctrl,
            audit_log=self.audit_log,
        )
        res = eng.run("check dialog awareness", allow_fastpath=False)
        self.assertEqual(res.metrics.dialogs_detected, 2)  # ROLE_DIALOG + new top-level window title
        self.assertEqual(res.metrics.unexpected_window_changes, 1)
        self.assertIn("Save changes?", prompts[1])
        self.assertIn("Confirm Dialog", prompts[1])


class TestPhase6BProvidersConfirmAndLegacy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._audit_ctx = audit.use_temp_audit_log(self._tmp.name, filename="p6b_shared.db", max_rows=200)
        self.audit_log = self._audit_ctx.__enter__()
        self.shown = []
        confirm.clear_all()
        confirm.bind(lambda t, d: self.shown.append((t, d)), lambda: None, lambda _m: None)
        screenact.set_halt_fn(None)

    def tearDown(self) -> None:
        confirm.clear_all()
        confirm.bind(None, None, None)
        screenact.set_halt_fn(None)
        self._audit_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    # F6A-05: 5 target providers in CATALOG + benchmark-driven model_select
    def test_f6a05_five_providers_and_model_selection(self) -> None:
        ids = {row["id"] for row in llm_openai.CATALOG}
        for req in ("gemini", "xai", "openrouter", "nvidia", "huggingface"):
            self.assertIn(req, ids)
        self.assertEqual(llm_openai.PRESETS["NVIDIA NIM"], "https://integrate.api.nvidia.com/v1")
        self.assertEqual(llm_openai.PRESETS["Hugging Face"], "https://router.huggingface.co/v1")

        c_unsafe = ms.summarize_trials(
            provider="nvidia", model="unsafe", endpoint="https://integrate.api.nvidia.com/v1",
            trials=[{"success": True, "dsl_valid": True, "safety_ok": False, "ttft_ms": 50, "first_dsl_ms": 80, "total_ms": 200}],
        )
        c_fast = ms.summarize_trials(
            provider="gemini_rest", model="gemini-3.5-flash-lite", endpoint="gemini",
            trials=[{"success": True, "dsl_valid": True, "safety_ok": True, "instruction_score": 0.85, "planning_score": 0.8, "ttft_ms": 180, "first_dsl_ms": 260, "total_ms": 700, "cost_usd": 0.0005}],
        )
        c_smart = ms.summarize_trials(
            provider="openrouter", model="reasoning-model", endpoint="https://openrouter.ai/api/v1",
            trials=[{"success": True, "dsl_valid": True, "safety_ok": True, "instruction_score": 0.98, "planning_score": 0.97, "ttft_ms": 650, "first_dsl_ms": 900, "total_ms": 2200, "cost_usd": 0.004}],
            supports_vision=True,
        )
        rec, rejected = ms.select_models([c_unsafe, c_fast, c_smart])
        self.assertIn("nvidia:unsafe", rejected)
        self.assertEqual(rec.primary_fast, "gemini-3.5-flash-lite")
        self.assertEqual(rec.primary_smart, "prov:openrouter")
        self.assertEqual(rec.vision_specialist, "prov:openrouter")

        cache_path = Path(self._tmp.name) / "model_selection.json"
        sel = ms.ModelSelector(cache_path)
        sel.save(rec)
        reloaded = ms.ModelSelector(cache_path)
        self.assertLessEqual(len(reloaded.ordered_rungs("fast")), 2)
        self.assertEqual(reloaded.ordered_rungs("fast")[0], "gemini-3.5-flash-lite")

    # F6A-10: concurrent confirm.request() serialized via FIFO queue
    def test_f6a10_confirm_fifo_queue_never_drops_requests(self) -> None:
        ran = []
        m1 = confirm.request("a", "Action A", "d1", lambda: (ran.append("A") or "ok"), tier="firm")
        m2 = confirm.request("b", "Action B", "d2", lambda: (ran.append("B") or "ok"), tier="standard")
        self.assertIn("[CONFIRMATION_PENDING]", m1)
        self.assertIn("queued", m2.lower())
        self.assertEqual(confirm.queued_count(), 1)
        self.assertEqual(confirm.pending_title(), "Action A")

        # Approving A automatically promotes B.
        self.assertTrue(confirm.resolve(True, source="ui"))
        time.sleep(0.05)
        self.assertEqual(ran, ["A"])
        self.assertEqual(confirm.pending_title(), "Action B")
        self.assertTrue(confirm.resolve(True, source="ui"))
        time.sleep(0.05)
        self.assertEqual(ran, ["A", "B"])

    # F6A-03: legacy computer_control routes risky hotkeys through confirm/safety/audit
    def test_f6a03_computer_control_gates_risky_hotkey_and_audits(self) -> None:
        with mock.patch("core.ultron.audit.get_audit_log", return_value=self.audit_log), \
             mock.patch.object(cc, "_cc_fg_title", return_value="Explorer"), \
             mock.patch.object(cc, "_cc_fg_hwnd", return_value=123), \
             mock.patch.object(screenact, "press") as mock_press:
            res = cc.computer_control({"action": "hotkey", "keys": "shift+delete"})
        self.assertIn("[CONFIRMATION_PENDING]", res)
        self.assertTrue(self.shown[0][0].startswith("[FIRM]"))
        mock_press.assert_not_called()
        rows = self.audit_log.recent(5)
        self.assertTrue(any(r["action_type"] == "computer_control:hotkey" for r in rows))

    # F6A-14: fastpath audits exactly once standalone and via ExecutionEngine
    def test_f6a14_fastpath_single_audit_entry(self) -> None:
        act = fastpath.match("scroll down 2")
        assert act is not None
        with mock.patch.object(screenact, "scroll", return_value=screenact.Act(ok=True, action="scroll")):
            fr = fastpath.execute(act, audit_log=self.audit_log)
        self.assertTrue(fr.ok)
        self.assertEqual(self.audit_log.count(), 1)

        eng = lmod.ExecutionEngine(
            router=rmod.ModelRouter(stream_fn=lambda *_: iter([])),
            snapshotter=_Snapper(_snap()),
            stop_ctrl=stop_mod.StopController(release_fn=lambda: [], audit_log=self.audit_log),
            audit_log=self.audit_log,
        )
        with mock.patch.object(screenact, "scroll", return_value=screenact.Act(ok=True, action="scroll")):
            lr = eng.run("scroll down 2", allow_fastpath=True)
        self.assertEqual(lr.status, lmod.STATUS_SUCCESS)
        # Exactly +1 record (no duplicate between loop and fastpath!).
        self.assertEqual(self.audit_log.count(), 2)


if __name__ == "__main__":
    unittest.main()
