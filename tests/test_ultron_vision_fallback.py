"""Focused tests for core/ultron/vision_fallback.py."""
from __future__ import annotations

import unittest

import numpy as np
from PIL import Image

from core.ultron import vision_fallback as vf


class TestVisionFallback(unittest.TestCase):
    def _mon(self) -> dict[str, int]:
        return {"left": 0, "top": 0, "width": 800, "height": 600}

    def test_validate_box_rejects_invalid_and_out_of_bounds(self) -> None:
        mon = self._mon()
        self.assertIsNotNone(vf.validate_box(10, 20, 100, 40, monitor=mon))
        self.assertIsNone(vf.validate_box(float("nan"), 10, 50, 50, monitor=mon))
        self.assertIsNone(vf.validate_box(10, 10, 2, 2, monitor=mon))
        self.assertIsNone(vf.validate_box(-50, 10, 40, 40, monitor=mon))
        self.assertIsNone(vf.validate_box(780, 10, 100, 40, monitor=mon))

    def test_build_mark_map_draws_badges_and_filters_protected(self) -> None:
        img = Image.new("RGB", (800, 600), (240, 240, 240))
        cands = [
            {"label": "Save", "left": 20, "top": 30, "width": 100, "height": 40, "source": "uia"},
            {"label": "Password", "left": 20, "top": 90, "width": 200, "height": 32, "protected": True},
            {"label": "userPasswordInput", "left": 20, "top": 140, "width": 200, "height": 32},
            {"label": "OutOfBounds", "left": 900, "top": 10, "width": 50, "height": 30},
            {"label": "Save Dup", "left": 22, "top": 31, "width": 98, "height": 38},  # IoU > 0.7
        ]
        mm = vf.build_mark_map(
            img, cands, hwnd=101, title="Editor", monitor=self._mon(), created_ms=1000.0
        )
        self.assertEqual(len(mm.marks), 1)
        self.assertEqual(mm.skipped_protected, 2)
        self.assertEqual(mm.skipped_invalid, 1)
        self.assertIsNotNone(mm.annotated_image)
        self.assertEqual(mm.marks[1].label, "Save")

        # Valid resolution works with matching context.
        pt, why = mm.resolve(1, current_hwnd=101, current_title="Editor", now_ms=1500.0)
        self.assertIsNotNone(pt)
        self.assertEqual((pt.x, pt.y, pt.origin), (70, 50, "vision"))
        self.assertEqual(why, "ok")

    def test_resolve_rejects_stale_window_title_and_screen_drift(self) -> None:
        base_thumb = np.zeros((40, 64), dtype=np.uint8)
        changed_thumb = np.full((40, 64), 120, dtype=np.uint8)
        mm = vf.build_mark_map(
            None,
            [{"label": "Open", "left": 50, "top": 50, "width": 80, "height": 30}],
            hwnd=101,
            title="Docs",
            monitor=self._mon(),
            thumb=base_thumb,
            created_ms=1000.0,
        )
        # Stale age.
        pt, why = mm.resolve(1, current_hwnd=101, current_title="Docs", now_ms=9000.0)
        self.assertIsNone(pt)
        self.assertIn("stale", why)
        # Wrong hwnd.
        pt, why = mm.resolve(1, current_hwnd=999, current_title="Docs", now_ms=1100.0)
        self.assertIsNone(pt)
        self.assertIn("window changed", why)
        # Wrong title.
        pt, why = mm.resolve(1, current_hwnd=101, current_title="Other", now_ms=1100.0)
        self.assertIsNone(pt)
        self.assertIn("title changed", why)
        # Significant screen drift.
        pt, why = mm.resolve(
            1, current_hwnd=101, current_title="Docs", current_thumb=changed_thumb, now_ms=1100.0
        )
        self.assertIsNone(pt)
        self.assertIn("changed significantly", why)


if __name__ == "__main__":
    unittest.main()
