#!/usr/bin/env python3
"""Unit tests for arc-aware island_check.py and --perimeters overhang detection."""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import island_check  # noqa: E402


class TestIslandCheck(unittest.TestCase):
    def _run(self, gcode: str, **kw) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "plate_1.gcode"
            p.write_text(gcode, encoding="utf-8")
            return island_check.check_gcode(str(p), **kw)

    def test_single_layer_fixture_passes_cleanly(self):
        gc = "M83\nG1 Z0.2\n;TYPE:External perimeter\nG0 X10 Y10\nG1 X20 Y10 E0.5\n"
        res = self._run(gc, perimeters_only=True, near_mm=1.2)
        self.assertTrue(res["passed"])
        self.assertEqual(res["layers"], 1)

    def test_vertical_cylinder_g2_g3_arcs_have_zero_false_positives(self):
        # Circle of radius 20 mm centred at (50, 50) printed with G3 half-arcs on two layers.
        # Straight-chord sampling puts chord midpoints 20 mm from the arc, which used to
        # trigger false mid-air starts when the next layer started at the arc midpoint (50, 70).
        gc = "\n".join([
            "M83",
            "G1 Z0.200",
            ";TYPE:External perimeter",
            "G0 X70.000 Y50.000",
            "G3 X30.000 Y50.000 I-20.000 J0.000 E2.0",
            "G3 X70.000 Y50.000 I20.000 J0.000 E2.0",
            "G1 Z0.400",
            ";TYPE:External perimeter",
            "G0 X50.000 Y70.000",
            "G3 X50.000 Y30.000 I0.000 J-20.000 E2.0",
            "G3 X50.000 Y70.000 I0.000 J20.000 E2.0",
        ]) + "\n"
        res = self._run(gc, perimeters_only=True, near_mm=1.2)
        self.assertTrue(res["passed"], res)
        self.assertEqual(res["findings"], [])

    def test_clean_45_degree_ramp_passes(self):
        lines = ["M83"]
        for layer in range(6):
            z = 0.2 * (layer + 1)
            x1 = 20.0 + 0.2 * layer
            lines += [
                f"G1 Z{z:.3f}",
                ";TYPE:Overhang perimeter" if layer > 0 else ";TYPE:External perimeter",
                "G0 X10.0 Y10.0",
                f"G1 X{x1:.2f} Y10.0 E0.5",
                f"G1 X{x1:.2f} Y20.0 E0.5",
                "G1 X10.0 Y20.0 E0.5",
                "G1 X10.0 Y10.0 E0.5",
            ]
        res = self._run("\n".join(lines) + "\n", perimeters_only=True, near_mm=1.2)
        self.assertTrue(res["passed"], res)

    def test_cantilevered_tab_and_ledge_are_flagged(self):
        # Layer 1: narrow stem X=10..15, Y=10..20.
        # Layer 2: KC1-style pull tab jumping 7.5 mm out in mid-air + 3.0 mm ledge.
        gc = "\n".join([
            "M83",
            "G1 Z0.200",
            ";TYPE:External perimeter",
            "G0 X10.0 Y10.0",
            "G1 X15.0 Y10.0 E0.3",
            "G1 X15.0 Y20.0 E0.5",
            "G1 X10.0 Y20.0 E0.3",
            "G1 X10.0 Y10.0 E0.5",
            "G1 Z0.400",
            ";TYPE:Overhang perimeter",
            "G0 X22.5 Y10.0",
            "G1 X22.5 Y20.0 E0.5",
            "G0 X15.0 Y10.0",
            "G1 X18.0 Y10.0 E0.2",
        ]) + "\n"
        res = self._run(gc, perimeters_only=True, near_mm=1.2, overhang_mm=2.0)
        self.assertFalse(res["passed"])
        self.assertGreaterEqual(res["max_distance_mm"], 7.4)
        dists = [f["distance_mm"] for f in res["findings"]]
        self.assertTrue(any(d >= 7.4 for d in dists), res)
        self.assertTrue(any(2.9 <= d <= 3.1 for d in dists), res)


if __name__ == "__main__":
    unittest.main()
