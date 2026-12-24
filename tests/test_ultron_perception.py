"""tests/test_ultron_perception.py — Tests for core.ultron.perception."""
from __future__ import annotations

import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import PIL.Image

from core import screenview
from core.ultron.perception import Snapshotter, TimedUiaWorker, WinOcrWorker


class TestTimedUiaWorker(unittest.TestCase):
    def test_returns_view_normally(self):
        fake = screenview.View(source="uia", degraded=False, app="notepad.exe", title="Untitled")
        w = TimedUiaWorker(look_fn=lambda budget_s=1.0, allow_ocr=False: fake)
        try:
            view, timed_out, ms = w.look_timed(timeout_s=1.0)
            self.assertFalse(timed_out)
            self.assertIs(view, fake)
            self.assertGreaterEqual(ms, 0.0)
        finally:
            w.close()

    def test_times_out_and_recovers(self):
        def slow_look(budget_s=1.0, allow_ocr=False):
            time.sleep(0.35)
            return screenview.View(source="uia", degraded=False, app="hung.exe", title="Hung")

        w = TimedUiaWorker(look_fn=slow_look)
        try:
            view, timed_out, _ms = w.look_timed(timeout_s=0.08)
            self.assertIsNone(view)
            self.assertTrue(timed_out)
            self.assertEqual(w.timeouts, 1)
            # While busy, refuses to queue a second blocked call.
            view2, timed_out2, _ = w.look_timed(timeout_s=0.05)
            self.assertIsNone(view2)
            self.assertTrue(timed_out2)
            # After hung call finishes, worker recovers cleanly.
            time.sleep(0.38)
            w._look_fn = lambda budget_s=1.0, allow_ocr=False: screenview.View(source="uia", degraded=False)
            view3, timed_out3, _ = w.look_timed(timeout_s=1.0)
            self.assertIsNotNone(view3)
            self.assertFalse(timed_out3)
        finally:
            w.close()


class TestWinOcrWorkerFallback(unittest.TestCase):
    def test_graceful_fallback_when_script_missing(self):
        w = WinOcrWorker(script_path=Path("Z:/nonexistent_ocr_worker.ps1"))
        try:
            self.assertFalse(w.available)
            img = PIL.Image.new("RGB", (100, 40), "white")
            res = w.ocr_image(img)
            self.assertFalse(res.available)
            self.assertFalse(res.ok)
            self.assertEqual(res.text, "")
        finally:
            w.close()


class TestSnapshotter(unittest.TestCase):
    def test_kick_take_fresh_and_stale_window_check(self):
        clock = {"t": 1000.0}
        fg = {"val": (111, 10, "notepad.exe", "Doc A")}
        img = PIL.Image.fromarray(np.full((80, 120, 3), 200, dtype=np.uint8))
        uia_w = TimedUiaWorker(look_fn=lambda budget_s=1.0, allow_ocr=False: screenview.View(source="uia", degraded=False))
        snapper = Snapshotter(
            uia_worker=uia_w,
            ocr_worker=WinOcrWorker(script_path=Path("Z:/missing.ps1")),
            capture_fn=lambda: (img, {"left": 0, "top": 0, "width": 120, "height": 80}, 1.0),
            fg_fn=lambda: fg["val"],
            clock_ms=lambda: clock["t"],
        )
        try:
            self.assertTrue(snapper.kick("test"))
            snap = snapper.take()
            self.assertIsNotNone(snap)
            self.assertEqual(snap.title, "Doc A")
            self.assertEqual(snap.thumb.shape, (40, 64))

            # Single-use: second take returns None.
            self.assertIsNone(snapper.take())

            # After fresh_ms, changed foreground window drops snapshot.
            self.assertTrue(snapper.kick("stale"))
            time.sleep(0.05)
            clock["t"] += 2000.0
            fg["val"] = (222, 20, "chrome.exe", "Other")
            self.assertIsNone(snapper.take())
        finally:
            snapper.close()

    def test_dedup_skips_repeated_capture(self):
        calls = {"cap": 0}
        clock = {"t": 5000.0}
        img = PIL.Image.fromarray(np.full((40, 64, 3), 128, dtype=np.uint8))

        def cap():
            calls["cap"] += 1
            return img, {"left": 0, "top": 0, "width": 64, "height": 40}, 1.0

        uia_w = TimedUiaWorker(look_fn=lambda budget_s=1.0, allow_ocr=False: screenview.View(source="uia", degraded=False))
        snapper = Snapshotter(
            uia_worker=uia_w,
            ocr_worker=WinOcrWorker(script_path=Path("Z:/missing.ps1")),
            capture_fn=cap,
            fg_fn=lambda: (1, 1, "app.exe", "Title"),
            clock_ms=lambda: clock["t"],
        )
        try:
            s1 = snapper.read_now()
            s2 = snapper.read_now()
            self.assertEqual(calls["cap"], 1)
            self.assertFalse(s1.reused_frame)
            self.assertTrue(s2.reused_frame)
        finally:
            snapper.close()


if __name__ == "__main__":
    unittest.main()
