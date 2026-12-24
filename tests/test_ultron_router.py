"""Focused tests for core/ultron/router.py."""
from __future__ import annotations

import threading
import time
import unittest

from core import gemini
from core.ultron import router as rmod


class TestUltronRouter(unittest.TestCase):
    def test_streams_chunks_and_records_metrics(self) -> None:
        def _fake(_model, _sys, _prompt, _cancel):
            time.sleep(0.01)
            yield 'say "hi"\n'
            yield 'done "ok"\n'

        r = rmod.ModelRouter(stream_fn=_fake)
        out = list(r.stream_text("goal", state_key="s1"))
        self.assertEqual(out, ['say "hi"\n', 'done "ok"\n'])
        self.assertIsNotNone(r.last_metrics)
        self.assertGreater(r.last_metrics.ttft_ms, 0.0)
        self.assertEqual(r.last_metrics.chunks, 2)
        self.assertFalse(r.last_metrics.cancelled)

    def test_cancels_active_stream(self) -> None:
        def _slow(_model, _sys, _prompt, cancel_ev):
            yield "first\n"
            for _ in range(50):
                if cancel_ev.is_set():
                    return
                time.sleep(0.01)
            yield "never\n"

        r = rmod.ModelRouter(stream_fn=_slow)
        got = []
        for ch in r.stream_text("goal", state_key="c1"):
            got.append(ch)
            r.cancel_active("redirect")
        self.assertEqual(got, ["first\n"])
        self.assertTrue(r.last_metrics.cancelled)

    def test_deduplicates_concurrent_same_state_key(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def _hold(_model, _sys, _prompt, _cancel):
            started.set()
            release.wait(timeout=2.0)
            yield "done\n"

        r = rmod.ModelRouter(stream_fn=_hold)
        box1: list[str] = []
        t1 = threading.Thread(target=lambda: box1.extend(r.stream_text("g", state_key="dup")))
        t1.start()
        self.assertTrue(started.wait(timeout=1.0))

        box2 = list(r.stream_text("g", state_key="dup"))
        self.assertEqual(box2, [])
        self.assertTrue(r.last_metrics.dedup_skipped)

        release.set()
        t1.join(timeout=2.0)
        self.assertEqual(box1, ["done\n"])

    def test_ladder_reuses_gemini_verified_models_and_keeps_live_tail(self) -> None:
        r = rmod.ModelRouter()
        fast = r._build_ladder(rmod.TIER_FAST)
        smart = r._build_ladder(rmod.TIER_SMART)
        self.assertTrue(len(fast) > 1)
        self.assertTrue(len(smart) > 1)
        # REST rungs sit ahead of LIVE tail for low-latency streaming.
        if gemini.LIVE in fast:
            self.assertEqual(fast[-1], gemini.LIVE)
        if gemini.LIVE in smart:
            self.assertEqual(smart[-1], gemini.LIVE)


if __name__ == "__main__":
    unittest.main()
