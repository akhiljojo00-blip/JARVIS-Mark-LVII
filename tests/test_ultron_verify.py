"""tests/test_ultron_verify.py — Tests for core.ultron.verify."""
from __future__ import annotations

import unittest

import numpy as np

from core.screenview import ROLE_BUTTON, ROLE_DIALOG, Element, View
from core.ultron import verify


class TestThumbAndSettle(unittest.TestCase):
    def test_thumb_diff_and_change_detection(self):
        a = np.full((80, 128, 3), 100, dtype=np.uint8)
        b = np.full((80, 128, 3), 100, dtype=np.uint8)
        c = np.full((80, 128, 3), 160, dtype=np.uint8)
        ta, tb, tc = verify.gray_thumb(a), verify.gray_thumb(b), verify.gray_thumb(c)
        self.assertEqual(ta.shape, (40, 64))
        self.assertEqual(verify.thumb_diff(ta, tb), 0.0)
        self.assertFalse(verify.screen_changed(ta, tb))
        self.assertGreater(verify.thumb_diff(ta, tc), 50.0)
        self.assertTrue(verify.screen_changed(ta, tc))

    def test_wait_for_settle_changed_then_still(self):
        base = np.full((40, 64), 10, dtype=np.uint8)
        moved = np.full((40, 64), 90, dtype=np.uint8)
        frames = iter([base, moved, moved])
        now = {"t": 0.0}
        res = verify.wait_for_settle(
            lambda: next(frames, moved),
            baseline=base,
            timeout_ms=2000,
            interval_ms=50,
            sleep_fn=lambda s: now.__setitem__("t", now["t"] + s),
            clock_fn=lambda: now["t"],
        )
        # Honest status: changed_unverified (NOT claimed as task success!)
        self.assertEqual(res.status, "changed_unverified")
        self.assertTrue(res.changed)
        self.assertTrue(res.settled)

    def test_wait_for_settle_give_up_fast_on_no_change(self):
        base = np.full((40, 64), 50, dtype=np.uint8)
        now = {"t": 0.0}
        res = verify.wait_for_settle(
            lambda: base,
            baseline=base,
            timeout_ms=5000,
            give_up_ms=300,
            interval_ms=100,
            sleep_fn=lambda s: now.__setitem__("t", now["t"] + s),
            clock_fn=lambda: now["t"],
        )
        self.assertEqual(res.status, "no_change")
        self.assertTrue(res.gave_up)
        self.assertLess(res.elapsed_ms, 1000.0)

    def test_wait_for_settle_respects_halt(self):
        base = np.full((40, 64), 50, dtype=np.uint8)
        res = verify.wait_for_settle(lambda: base, baseline=base, halt_fn=lambda: True)
        self.assertEqual(res.status, "halted")
        self.assertTrue(res.halted)


class TestDialogsAndStaleRevalidation(unittest.TestCase):
    def test_settle_signature_masks_digits_and_grid_snaps(self):
        v1 = View(elements=[Element(0, ROLE_BUTTON, "Inbox 3", "", 10, 10, 60, 24)])
        v2 = View(elements=[Element(0, ROLE_BUTTON, "Inbox 42", "", 14, 12, 60, 24)])
        self.assertEqual(verify.settle_signature(v1), verify.settle_signature(v2))

    def test_detect_window_change_and_new_dialogs(self):
        wc = verify.detect_window_change(1, "Doc", 2, "Save As")
        self.assertTrue(wc.changed)
        self.assertFalse(verify.detect_window_change(1, "Doc", 1, "doc").changed)

        before = View(windows=[("notepad.exe", "Untitled")], elements=[])
        after = View(
            windows=[("notepad.exe", "Untitled"), ("notepad.exe", "Save As")],
            elements=[Element(0, ROLE_DIALOG, "Confirm Save", "", 10, 10, 200, 100)],
        )
        found = verify.detect_new_dialogs(before, after)
        self.assertIn("Confirm Save", found)
        self.assertIn("Save As", found)

    def test_revalidate_element_catches_drift_disabled_missing(self):
        exp = Element(0, ROLE_BUTTON, "Save", "", 100, 100, 60, 30, enabled=True)
        # Valid (3px drift)
        ok_view = View(elements=[Element(1, ROLE_BUTTON, "Save", "", 103, 100, 60, 30, enabled=True)])
        self.assertTrue(verify.revalidate_element(exp, ok_view).ok)
        # Drifted (>12px)
        drift_view = View(elements=[Element(1, ROLE_BUTTON, "Save", "", 140, 100, 60, 30, enabled=True)])
        self.assertFalse(verify.revalidate_element(exp, drift_view).ok)
        # Disabled
        dis_view = View(elements=[Element(1, ROLE_BUTTON, "Save", "", 100, 100, 60, 30, enabled=False)])
        self.assertFalse(verify.revalidate_element(exp, dis_view).ok)
        # Missing
        self.assertFalse(verify.revalidate_element(exp, View(elements=[])).ok)


if __name__ == "__main__":
    unittest.main()
