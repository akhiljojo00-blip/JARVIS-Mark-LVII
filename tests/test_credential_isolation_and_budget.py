"""
tests/test_credential_isolation_and_budget.py

Verifies independent JARVIS vs ULTRON credentials, default-deny fallback policy,
OpenAICompatLLM key isolation, SQLite per-mode usage ledger & budget limits,
non-invention of tokens/costs, secret redaction, fastpath zero-LLM guarantee,
and GUI/status zero-secret exposure.

All tests use temporary config, temporary AuditLog, and temporary UsageTracker.
Production config/api_keys.json, memory/ultron_audit.db, and memory/vision_usage.db
are NEVER touched.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import gemini
from core.ultron import audit, fastpath, router as rmod, usage
from memory import config_manager as cm


def _reset_gemini_key_caches() -> None:
    with gemini._key_lock:
        gemini._cached_key = None
        gemini._cached_ultron_key = None


class TestCredentialIsolationAndBudget(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="vision_cred_test_")
        self.tmp = Path(self._td.name)
        self._cfg_cm = cm.use_temp_config(self.tmp / "api_keys.json")
        self._cfg_cm.__enter__()
        self.tracker = usage.UsageTracker(self.tmp / "usage.db", max_rows=200)
        self._prev_tracker = usage.set_usage_tracker(self.tracker)
        self.aud = audit.AuditLog(self.tmp / "audit.db", max_rows=200)
        self._prev_aud = audit._default_log
        audit._default_log = self.aud
        _reset_gemini_key_caches()

    def tearDown(self) -> None:
        audit._default_log = self._prev_aud
        usage.set_usage_tracker(self._prev_tracker)
        self.aud.close()
        self.tracker.close()
        self._cfg_cm.__exit__(None, None, None)
        _reset_gemini_key_caches()
        self._td.cleanup()

    def test_fresh_config_defaults_safe(self) -> None:
        self.assertFalse(cm.get_ultron_enabled())
        self.assertIsNone(cm.get_ultron_gemini_key())
        pol = cm.get_ultron_fallback_policy()
        self.assertFalse(pol["allow_jarvis_key"])
        self.assertFalse(pol["allow_live_tail"])
        self.assertEqual(pol["allowed_providers"], [])

    def test_dpapi_and_independent_keys(self) -> None:
        j_secret = "AIzaSyFAKE_JARVIS_KEY_1234567890"
        u_secret = "AIzaSyFAKE_ULTRON_KEY_0987654321"
        cm.save_api_keys(j_secret)
        cm.set_ultron_gemini_key(u_secret)

        # Encrypted on disk on Windows (no plaintext).
        raw_disk = (self.tmp / "api_keys.json").read_text(encoding="utf-8")
        self.assertNotIn(j_secret, raw_disk)
        self.assertNotIn(u_secret, raw_disk)
        disk_obj = json.loads(raw_disk)
        self.assertTrue(str(disk_obj["ultron_gemini_api_key"]).startswith("DPAPI:"))

        _reset_gemini_key_caches()
        self.assertEqual(gemini.resolve_key_for_mode("jarvis"), j_secret)
        self.assertEqual(gemini.resolve_key_for_mode("ultron"), u_secret)
        self.assertNotEqual(gemini.api_key(), gemini.ultron_api_key())

    def test_missing_ultron_key_never_falls_back_to_jarvis(self) -> None:
        j_secret = "AIzaSyFAKE_JARVIS_ONLY_1234567890"
        cm.save_api_keys(j_secret)
        _reset_gemini_key_caches()

        # resolve_key_for_mode returns empty for ultron.
        self.assertEqual(gemini.resolve_key_for_mode("jarvis"), j_secret)
        self.assertEqual(gemini.resolve_key_for_mode("ultron"), "")
        self.assertEqual(
            gemini.resolve_key_for_mode("ultron", allow_jarvis_fallback=True),
            j_secret,
        )

        # client(mode="ultron") refuses loudly.
        with self.assertRaises(RuntimeError) as ctx:
            gemini.client(mode="ultron")
        self.assertIn("ultron_gemini_api_key", str(ctx.exception))

        # gemini.call(mode="ultron") returns None and records credential_missing.
        resp = gemini.call("hello", mode="ultron")
        self.assertIsNone(resp)
        rows = self.tracker.recent(5, mode="ultron")
        self.assertTrue(rows)
        self.assertEqual(rows[0]["routing_reason"], "credential_missing")
        # JARVIS ledger untouched.
        self.assertEqual(self.tracker.summary("jarvis")["requests_last_day"], 0)

        # ModelRouter(mode="ultron") excludes LIVE and refuses without touching JARVIS.
        rtr = rmod.ModelRouter(mode="ultron", usage_tracker=self.tracker)
        ladder = rtr._build_ladder(rmod.TIER_FAST)
        self.assertNotIn(gemini.LIVE, ladder)
        chunks = list(rtr.stream_text("hi", task_id="t_missing"))
        self.assertEqual(chunks, [])
        self.assertIn("ultron_gemini_api_key", rtr.last_metrics.error)
        self.assertEqual(rtr.last_metrics.routing_reason, "credential_missing")

    def test_openai_compat_respects_allow_jarvis_fallback_false(self) -> None:
        j_secret = "AIzaSyFAKE_JARVIS_OAI_1234567890"
        cm.save_api_keys(j_secret)
        from providers.llm_openai import OpenAICompatLLM, PRESETS

        llm_j = OpenAICompatLLM({"base_url": PRESETS["Google Gemini"], "model": "gemini-2.5-flash", "api_key": ""})
        self.assertEqual(llm_j.key, j_secret)

        llm_u = OpenAICompatLLM({
            "base_url": PRESETS["Google Gemini"],
            "model": "gemini-2.5-flash",
            "api_key": "",
            "allow_jarvis_fallback": False,
        })
        self.assertEqual(llm_u.key, "")

    def test_explicit_fallback_policy_opts_in_only_when_saved(self) -> None:
        j_secret = "AIzaSyFAKE_JARVIS_OPTIN_1234567890"
        cm.save_api_keys(j_secret)
        _reset_gemini_key_caches()
        cm.save_ultron_fallback_policy({
            "allow_jarvis_key": True,
            "allow_live_tail": True,
            "allowed_providers": ["openai_compat@xai"],
        })
        rtr = rmod.ModelRouter(mode="ultron", usage_tracker=self.tracker)
        pol = rtr._resolve_policy()
        self.assertTrue(pol["allow_jarvis_key"])
        self.assertTrue(pol["allow_live_tail"])
        self.assertIn("openai_compat@xai", pol["allowed_providers"])
        self.assertEqual(rtr._resolve_key(pol), j_secret)
        ladder = rtr._build_ladder(rmod.TIER_FAST, policy=pol)
        self.assertIn(gemini.LIVE, ladder)
        self.assertIn("prov:openai_compat@xai", ladder)

    def test_independent_budget_enforcement_and_no_invented_tokens(self) -> None:
        # Unknown model -> cost is None (never invented).
        self.assertEqual(usage.estimate_cost_usd("gemini-3.5-flash-lite", 1000, 500), (None, False))
        # Missing tokens -> cost is None.
        self.assertEqual(usage.estimate_cost_usd("gemini-2.5-flash", None, 500), (None, False))
        # Known model + reported tokens -> clearly labeled estimate.
        c, is_est = usage.estimate_cost_usd("gemini-2.5-flash", 1_000_000, 1_000_000)
        self.assertTrue(is_est)
        self.assertAlmostEqual(c, 2.80, places=5)

        # Configure tight ULTRON daily request cap (2) while JARVIS remains open (100).
        cm.save_mode_budget("ultron", {"enabled": True, "max_requests_per_min": 50, "max_requests_per_day": 2, "max_tokens_per_day": 0, "max_estimated_cost_usd_per_day": 0.0})
        cm.save_mode_budget("jarvis", {"enabled": True, "max_requests_per_min": 50, "max_requests_per_day": 100, "max_tokens_per_day": 0, "max_estimated_cost_usd_per_day": 0.0})

        calls = {"n": 0}
        def _fake_stream(_m, _s, _p, _ev):
            calls["n"] += 1
            yield 'done "ok"\n'

        rtr = rmod.ModelRouter(mode="ultron", stream_fn=_fake_stream, usage_tracker=self.tracker)
        self.assertEqual("".join(rtr.stream_text("1", task_id="u1")), 'done "ok"\n')
        self.assertEqual("".join(rtr.stream_text("2", task_id="u2")), 'done "ok"\n')
        # 3rd request blocked before calling _fake_stream.
        out3 = "".join(rtr.stream_text("3", task_id="u3"))
        self.assertEqual(out3, "")
        self.assertEqual(calls["n"], 2)
        self.assertTrue(rtr.last_metrics.budget_blocked)

        # Tokens omitted -> stored as NULL in SQLite (never invented as 0).
        u_rows = [r for r in self.tracker.recent(10, mode="ultron") if r["routing_reason"] != "budget_blocked"]
        self.assertEqual(len(u_rows), 2)
        self.assertIsNone(u_rows[0]["input_tokens"])
        self.assertIsNone(u_rows[0]["output_tokens"])
        self.assertIsNone(u_rows[0]["total_tokens"])
        self.assertIsNone(u_rows[0]["estimated_cost_usd"])

        # JARVIS budget is completely unaffected by ULTRON hitting its limit.
        ok_j, _, _ = self.tracker.check_budget("jarvis", cm.get_mode_budget("jarvis"))
        self.assertTrue(ok_j)

    def test_token_and_cost_limits_enforced(self) -> None:
        self.tracker.record(
            mode="ultron", task_id="t1", provider="gemini_rest", model="gemini-2.5-flash",
            input_tokens=400_000, output_tokens=200_000, latency_ms=100.0, routing_reason="test",
        )
        ok_t, why_t, _ = self.tracker.check_budget("ultron", {
            "enabled": True, "max_requests_per_min": 0, "max_requests_per_day": 0,
            "max_tokens_per_day": 500_000, "max_estimated_cost_usd_per_day": 0.0,
        })
        self.assertFalse(ok_t)
        self.assertIn("daily_token_limit", why_t)

        ok_c, why_c, _ = self.tracker.check_budget("ultron", {
            "enabled": True, "max_requests_per_min": 0, "max_requests_per_day": 0,
            "max_tokens_per_day": 0, "max_estimated_cost_usd_per_day": 0.50,
        })
        self.assertFalse(ok_c)
        self.assertIn("daily_estimated_cost_limit", why_c)

    def test_errors_cancellations_and_secret_redaction_recorded(self) -> None:
        leak = "AIzaSySUPER_SECRET_LEAK_TOKEN_987654321"
        def _err_stream(_m, _s, _p, _ev):
            raise RuntimeError(f"upstream failed with key={leak}")
            yield ""  # pragma: no cover

        rtr = rmod.ModelRouter(mode="ultron", stream_fn=_err_stream, usage_tracker=self.tracker)
        list(rtr.stream_text("boom", task_id="t_err"))
        rows = self.tracker.recent(5, mode="ultron")
        self.assertTrue(rows)
        self.assertNotIn(leak, rows[0]["error"])
        self.assertIn("[REDACTED", rows[0]["error"])

        # Cancelled stream recorded.
        def _cancel_stream(_m, _s, _p, ev: threading.Event):
            ev.set()
            yield "partial"

        list(rmod.ModelRouter(mode="ultron", stream_fn=_cancel_stream, usage_tracker=self.tracker).stream_text("stop", task_id="t_can"))
        c_rows = [r for r in self.tracker.recent(10, mode="ultron") if r["task_id"] == "t_can"]
        self.assertTrue(c_rows and c_rows[0]["cancelled"])

    def test_fastpath_zero_llm_calls(self) -> None:
        act = fastpath.match("scroll down 3")
        self.assertIsNotNone(act)
        # Matching does not write to usage ledger or invoke any LLM.
        self.assertEqual(self.tracker.summary("ultron")["requests_last_day"], 0)
        self.assertEqual(self.tracker.summary("jarvis")["requests_last_day"], 0)

    def test_credential_status_exposes_no_secrets_and_no_aircontrol_or_qt_imports(self) -> None:
        j_secret = "AIzaSyTOP_SECRET_JARVIS_STATUS_999"
        u_secret = "AIzaSyTOP_SECRET_ULTRON_STATUS_888"
        cm.save_api_keys(j_secret)
        cm.set_ultron_gemini_key(u_secret)

        from actions import vision_task as vt
        snap = vt.credential_status()
        blob = json.dumps(snap)
        self.assertTrue(snap["jarvis_gemini_key_set"])
        self.assertTrue(snap["ultron_gemini_key_set"])
        self.assertNotIn(j_secret, blob)
        self.assertNotIn(u_secret, blob)

        src_usage = (ROOT / "core" / "ultron" / "usage.py").read_text(encoding="utf-8")
        self.assertNotIn("PyQt", src_usage)
        self.assertNotIn("gesture_controller", src_usage)
        self.assertNotIn("aircontrol", src_usage.lower().replace("zero aircontrol", ""))

        src_vt = (ROOT / "actions" / "vision_task.py").read_text(encoding="utf-8")
        self.assertIn("manual_hardware_verified=False", src_vt)


if __name__ == "__main__":
    unittest.main()
