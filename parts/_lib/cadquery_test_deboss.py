"""CadQuery regression tests for parts/_lib/deboss.py top/bottom face guards."""
import os
import sys
import unittest

import cadquery as cq

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from deboss import legible_deboss  # noqa: E402
from probe import intersection, volume  # noqa: E402


def _box(x0, x1, y0, y1, z0, z1):
    return (cq.Workplane("XY")
            .box(x1 - x0, y1 - y0, z1 - z0, centered=(False, False, False))
            .translate((x0, y0, z0)).val())


class TestLegibleDebossFaceGuard(unittest.TestCase):
    def _plate(self, w=40.0, d=20.0, h=10.0):
        return cq.Workplane("XY").box(w, d, h, centered=(True, True, False)).val()

    def test_bottom_face_default_cuts_upward_and_mirrors(self):
        solid = self._plate()
        marked = legible_deboss(solid, "L", z_face=0.0, x=0.0, y=0.0)
        removed = solid.cut(marked)
        bb = removed.BoundingBox()
        self.assertGreater(volume(removed), 1.0)
        self.assertAlmostEqual(bb.zmin, 0.0, places=2)
        self.assertAlmostEqual(bb.zmax, 1.0, places=2)
        # An upright "L" has its horizontal base at -Y; mirrored in XZ for a bed face,
        # the horizontal bar sits at +Y (more removed volume on +Y half than -Y half).
        pos_y = volume(intersection(removed, _box(-10, 10, 0.5, 10, -1, 2)))
        neg_y = volume(intersection(removed, _box(-10, 10, -10, -0.5, -1, 2)))
        self.assertGreater(pos_y, neg_y)

    def test_bottom_face_call_on_top_face_is_rejected(self):
        solid = self._plate(h=10.0)
        with self.assertRaises(RuntimeError) as ctx:
            legible_deboss(solid, "K10", z_face=10.0, x=0.0, y=0.0)
        msg = str(ctx.exception)
        self.assertIn("MIRRORED", msg)
        self.assertIn("face='top'", msg)

    def test_top_face_cuts_downward_and_is_unmirrored(self):
        solid = self._plate(h=10.0)
        marked = legible_deboss(solid, "L", z_face=10.0, x=0.0, y=0.0, face="top")
        removed = solid.cut(marked)
        bb = removed.BoundingBox()
        self.assertGreater(volume(removed), 1.0)
        self.assertAlmostEqual(bb.zmin, 9.0, places=2)
        self.assertAlmostEqual(bb.zmax, 10.0, places=2)
        # Unmirrored upright "L" viewed from +Z has its horizontal base bar at -Y
        # (more removed volume on -Y half than +Y half).
        pos_y = volume(intersection(removed, _box(-10, 10, 0.5, 10, 8, 11)))
        neg_y = volume(intersection(removed, _box(-10, 10, -10, -0.5, 8, 11)))
        self.assertGreater(neg_y, pos_y)

    def test_top_face_call_on_bottom_face_is_rejected(self):
        solid = self._plate(h=10.0)
        with self.assertRaises(RuntimeError) as ctx:
            legible_deboss(solid, "FA", z_face=0.0, x=0.0, y=0.0, face="top")
        self.assertIn("face='bottom'", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
