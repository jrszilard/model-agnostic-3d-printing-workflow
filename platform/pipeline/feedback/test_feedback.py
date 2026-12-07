"""Unittest suite for deterministic CAD feedback primitives."""

from __future__ import annotations

import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from worker_assist import strike1_hint  # noqa: E402

try:
    import cadquery as cq
    from step_diff_summary import diff_steps, format_compact_diff
    from feature_inventory import inspect_step, diff_inventory, format_compact_inventory
    from checked_cut import MissedCutError, checked_cut
    _HAS_CQ = True
except ImportError:
    _HAS_CQ = False


class TestStrike1Hints(unittest.TestCase):
    def test_strike1_hint(self):
        for sig in (
            "BRep_API", "faces_gt_z", "SPEC_DRIFT", "probe_fail",
            "cylinder_lost", "missed_cut", "non_manifold", "fillet_fail",
        ):
            hint = strike1_hint(sig)
            self.assertIsNotNone(hint, f"missing hint for {sig}")
            self.assertLessEqual(len(hint.splitlines()), 15)

        self.assertIsNotNone(strike1_hint("unknown_tag", "Standard_Failure: BRep_API: command not done"))
        self.assertIsNone(strike1_hint("completely_novel_error_xyz", "nothing matched"))


@unittest.skipUnless(_HAS_CQ, "requires cadquery-env")
class TestCadQueryFeedbackPrimitives(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _export(self, wp, name: str) -> Path:
        p = self.tmp / name
        cq.exporters.export(wp, str(p))
        return p

    def test_diff_steps_identical_and_shifted_hole_with_fit_core(self):
        base = cq.Workplane("XY").box(40, 20, 10)
        hole_a = cq.Workplane("XY").center(-10, 0).circle(3.0).extrude(20, both=True)
        hole_b = cq.Workplane("XY").center(10, 0).circle(3.0).extrude(20, both=True)

        p_old = self._export(base.cut(hole_a), "old.step")
        p_same = self._export(base.cut(hole_a), "same.step")
        p_new = self._export(base.cut(hole_b), "new.step")

        same = diff_steps(p_old, p_same)
        self.assertTrue(same["unchanged"])
        self.assertIsNone(same["changed_bbox"])

        fit_boxes = [
            {"name": "center_datum", "x": [-4, 4], "y": [-10, 10], "z": [-5, 5]},
            {"name": "right_zone", "x": [5, 16], "y": [-10, 10], "z": [-5, 5]},
        ]
        moved = diff_steps(p_old, p_new, fit_core_boxes=fit_boxes)
        expected_vol = math.pi * 3.0 * 3.0 * 10.0
        self.assertAlmostEqual(moved["only_in_old_mm3"], expected_vol, delta=1.5)
        self.assertAlmostEqual(moved["fit_core_drift_mm3"]["center_datum"], 0.0, delta=1e-4)
        self.assertAlmostEqual(moved["fit_core_drift_mm3"]["right_zone"], expected_vol, delta=1.5)
        self.assertLessEqual(len(format_compact_diff(moved).splitlines()), 6)

    def test_feature_inventory_counterbore_and_resize(self):
        base = cq.Workplane("XY").box(30, 30, 12)
        through = cq.Workplane("XY").circle(2.5).extrude(20, both=True)
        cbore = cq.Workplane("XY").workplane(offset=2).circle(5.0).extrude(10)
        p_cb = self._export(base.cut(through).cut(cbore), "cbore.step")

        cbore_small = cq.Workplane("XY").workplane(offset=2).circle(4.0).extrude(10)
        p_edit = self._export(base.cut(cbore_small), "cbore_edit.step")

        inv_old = inspect_step(p_cb)
        inv_new = inspect_step(p_edit)
        self.assertEqual(sorted(c["radius_mm"] for c in inv_old["cylinders"]), [2.5, 5.0])
        inv_diff = diff_inventory(inv_old, inv_new)
        self.assertEqual(sorted(c["radius_mm"] for c in inv_diff["removed"]), [2.5, 5.0])
        self.assertEqual(sorted(c["radius_mm"] for c in inv_diff["added"]), [4.0])
        self.assertLessEqual(len(format_compact_inventory(inv_diff).splitlines()), 10)

    def test_checked_cut_hits_and_misses(self):
        block = cq.Workplane("XY").box(20, 20, 10)
        hit_tool = cq.Workplane("XY").circle(3.0).extrude(20, both=True)
        miss_tool = cq.Workplane("XY").center(50, 0).circle(3.0).extrude(20, both=True)

        cut_ok = checked_cut(block, hit_tool, label="center_bore")
        self.assertLess(cut_ok.val().Volume(), block.val().Volume() - 200.0)
        with self.assertRaises(MissedCutError):
            checked_cut(block, miss_tool, label="off_part_bore")


if __name__ == "__main__":
    unittest.main()
