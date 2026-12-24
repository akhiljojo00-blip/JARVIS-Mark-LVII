"""Phase 6C integration tests: config isolation, real local HTTP SSE cancellation,
lazy engine singleton, bounded vision_task dispatch, unified cancellation,
deterministic shutdown, and Qt signal wiring."""
from __future__ import annotations

import hashlib
import http.server
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from actions import vision_task as vt
from core import confirm, input_arbitrator
from core.ultron import audit, router as rmod
from memory import config_manager as cm
from providers.llm_openai import OpenAICompatLLM


class _BlockingSSEServer:
    """Real TCP HTTP SSE server on 127.0.0.1:0 that sends 1 chunk then blocks."""

    def __init__(self, *, hold_s: float = 15.0) -> None:
        self.hold_s = hold_s
        self.release = threading.Event()
        self.client_disconnected = threading.Event()
        self.chunk1_sent = threading.Event()
        self.requests = 0

        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length:
                    self.rfile.read(length)
                outer.requests += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                first = json.dumps({"choices": [{"delta": {"content": "hello "}}]})
                try:
                    self.wfile.write(f"data: {first}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    outer.chunk1_sent.set()
                    # Block emitting heartbeat probes until client closes socket or release fires.
                    deadline = time.monotonic() + outer.hold_s
                    while time.monotonic() < deadline and not outer.release.is_set():
                        time.sleep(0.05)
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    outer.client_disconnected.set()

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=1.0)


class TestPhase6CRealSSECancellation(unittest.TestCase):
    def test_real_local_http_sse_cancellation_closes_connection(self) -> None:
        srv = _BlockingSSEServer(hold_s=10.0)
        srv.start()
        try:
            llm = OpenAICompatLLM({"base_url": srv.base_url, "model": "test-sse", "api_key": ""})
            r = rmod.ModelRouter()
            gen = r._begin_generation("real_sse_1")
            assert gen is not None
            metrics = rmod.RouteMetrics(tier="fast", provider="local_sse", model="test-sse")

            def _cancel_after_chunk() -> None:
                if srv.chunk1_sent.wait(timeout=3.0):
                    time.sleep(0.03)
                    gen.cancel()

            canceller = threading.Thread(target=_cancel_after_chunk, daemon=True)
            canceller.start()

            t0 = time.perf_counter()
            chunks = list(r.stream_async_provider(
                llm, [{"role": "user", "content": "stream test"}], gen, metrics
            ))
            total_ms = (time.perf_counter() - t0) * 1000.0
            canceller.join(timeout=1.0)
            r._end_generation(gen)

            self.assertEqual(chunks, ["hello "])
            self.assertTrue(gen.cancel_event.is_set())
            self.assertGreater(metrics.cancel_cleanup_ms, 0.0)
            self.assertLess(metrics.cancel_cleanup_ms, 500.0)
            self.assertLess(total_ms, 1500.0)
            self.assertTrue(srv.client_disconnected.wait(timeout=1.5),
                            "Server did not observe socket disconnect after SSE cancellation")
            # No leaked ultron-prov-stream threads.
            leaked = [t.name for t in threading.enumerate() if t.name == "ultron-prov-stream" and t.is_alive()]
            self.assertEqual(leaked, [])
            # Record measured latency visibly for audit logs.
            print(f"[6C SSE] cancel_cleanup_ms={metrics.cancel_cleanup_ms:.3f} total_ms={total_ms:.3f} disconnected=True")
        finally:
            srv.stop()

    def test_repeated_cancellation_is_idempotent(self) -> None:
        srv = _BlockingSSEServer(hold_s=5.0)
        srv.start()
        try:
            llm = OpenAICompatLLM({"base_url": srv.base_url, "model": "test-sse", "api_key": ""})
            r = rmod.ModelRouter()
            for i in range(3):
                srv.chunk1_sent.clear()
                srv.client_disconnected.clear()
                gen = r._begin_generation(f"rep_{i}")
                assert gen is not None
                m = rmod.RouteMetrics()
                t = threading.Thread(target=lambda g=gen: (srv.chunk1_sent.wait(2.0), g.cancel()), daemon=True)
                t.start()
                list(r.stream_async_provider(llm, [{"role": "user", "content": "x"}], gen, m))
                self.assertFalse(gen.cancel())  # second cancel is idempotent False
                t.join(timeout=1.0)
                r._end_generation(gen)
        finally:
            srv.stop()


class TestPhase6CConfigIsolationAndFlag(unittest.TestCase):
    def test_temp_config_preserves_production_api_keys_and_default_disabled(self) -> None:
        real_cfg = Path(__file__).resolve().parent.parent / "config" / "api_keys.json"
        h_before = hashlib.sha256(real_cfg.read_bytes()).hexdigest() if real_cfg.exists() else None
        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "api_keys.json"
            with cm.use_temp_config(tmp_cfg):
                self.assertFalse(cm.get_ultron_enabled())
                cm.set_ultron_enabled(True)
                self.assertTrue(cm.get_ultron_enabled())
                cm.set_ultron_enabled(False)
                self.assertFalse(cm.get_ultron_enabled())
                cm._patch_config(gemini_api_key="synthetic-test-only-value")
                raw = tmp_cfg.read_text(encoding="utf-8")
                self.assertIn("DPAPI:", raw)
                self.assertNotIn("synthetic-test-only-value", raw)
        h_after = hashlib.sha256(real_cfg.read_bytes()).hexdigest() if real_cfg.exists() else None
        self.assertEqual(h_before, h_after)


class TestPhase6CVisionTaskLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._audit_ctx = audit.use_temp_audit_log(self._tmp.name, filename="p6c_lifecycle.db")
        self._audit_ctx.__enter__()
        vt._reset_for_tests()
        vt._engine_factory_override = None
        vt._enabled_override = None
        confirm.clear_all()
        confirm.bind(lambda _t, _d: None, lambda: None, lambda _m: None)

    def tearDown(self) -> None:
        vt._engine_factory_override = None
        vt._enabled_override = None
        vt._reset_for_tests()
        confirm.clear_all()
        confirm.bind(None, None, None)
        self._audit_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_disabled_by_default_does_not_initialize_engine(self) -> None:
        vt._enabled_override = lambda: False
        res = vt.run_desktop_task("open notepad")
        self.assertIn("status=failed", res)
        self.assertIn("disabled", res)
        self.assertIsNone(vt._engine)

    def test_lazy_singleton_under_concurrent_calls(self) -> None:
        vt._enabled_override = lambda: True
        calls = {"n": 0}
        lock = threading.Lock()

        class _FakeEng:
            manual_hardware_verified = False

            def run(self, goal):
                return type("R", (), {"status": "success", "summary": goal})()

            def redirect(self, goal):
                return self.run(goal)

            def cancel(self, reason=""):
                pass

        def _factory():
            time.sleep(0.03)
            with lock:
                calls["n"] += 1
            return _FakeEng()

        vt._engine_factory_override = _factory
        results = []
        threads = [threading.Thread(target=lambda: results.append(vt._get_ultron_engine()[0])) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=2.0)

        self.assertEqual(calls["n"], 1)
        self.assertEqual(len({id(x) for x in results}), 1)

    def test_init_failure_keeps_engine_none_and_reports_error(self) -> None:
        vt._enabled_override = lambda: True

        def _boom():
            raise RuntimeError("boom init")

        vt._engine_factory_override = _boom
        res = vt.run_desktop_task("open calc")
        self.assertIn("status=failed", res)
        self.assertIn("boom init", res)
        self.assertIsNone(vt._engine)

    def test_goal_validation_and_duplicate_conflict_and_redirect(self) -> None:
        vt._enabled_override = lambda: True
        self.assertIn("status=failed", vt.run_desktop_task(""))
        self.assertIn("status=failed", vt.run_desktop_task("bad\x00goal"))
        self.assertIn("status=failed", vt.run_desktop_task("x" * 501))

        started = threading.Event()
        release = threading.Event()
        seen = []

        class _SlowEng:
            manual_hardware_verified = False

            def run(self, goal):
                seen.append(("run", goal))
                started.set()
                release.wait(timeout=2.0)
                return type("R", (), {"status": "cancelled", "summary": "stopped"})()

            def redirect(self, goal):
                seen.append(("redirect", goal))
                release.set()
                return type("R", (), {"status": "success", "summary": "redir ok"})()

            def cancel(self, reason=""):
                release.set()

        vt._engine_factory_override = _SlowEng
        r1 = vt.run_desktop_task("first long task")
        self.assertIn("status=started", r1)
        self.assertTrue(started.wait(timeout=1.0))

        # Conflicting non-redirect dispatch rejected cleanly.
        r_dup = vt.run_desktop_task("second competing task", redirect=False)
        self.assertIn("status=failed", r_dup)
        self.assertIn("already running", r_dup)

        # Redirect supersedes safely using the same engine.
        r_redir = vt.run_desktop_task("redirected goal", redirect=True)
        self.assertIn("status=started", r_redir)
        time.sleep(0.1)
        self.assertTrue(any(k == "redirect" and g == "redirected goal" for k, g in seen))

    def test_shutdown_ultron_is_idempotent_and_cleans_resources(self) -> None:
        vt._enabled_override = lambda: True
        closed = {"snap": 0, "aud": 0, "stop": 0}

        class _FakeSnap:
            def close(self):
                closed["snap"] += 1

        class _FakeAud:
            def close(self):
                closed["aud"] += 1

        class _FakeStop:
            def trigger(self, reason=""):
                closed["stop"] += 1

            def stop_watching(self):
                closed["stop"] += 1

        class _FakeEng:
            manual_hardware_verified = False
            _snap = _FakeSnap()
            _audit = _FakeAud()
            _stop = _FakeStop()
            _router = None

            def run(self, goal):
                return type("R", (), {"status": "success", "summary": "ok"})()

            def cancel(self, reason=""):
                pass

        vt._engine_factory_override = _FakeEng
        vt._get_ultron_engine()
        rep1 = vt.shutdown_ultron(timeout_s=1.0)
        rep2 = vt.shutdown_ultron(timeout_s=1.0)  # idempotent second call
        self.assertTrue(rep1["ok"])
        self.assertTrue(rep2["ok"])
        self.assertEqual(closed["snap"], 1)
        self.assertEqual(closed["aud"], 1)
        self.assertEqual(input_arbitrator.current_owner(), input_arbitrator.OWNER_IDLE)


if __name__ == "__main__":
    unittest.main()
