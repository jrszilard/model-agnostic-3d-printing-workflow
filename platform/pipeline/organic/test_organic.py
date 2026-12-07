"""End-to-end test for hybrid organic mount + watertight relief (requires trimesh + manifold3d)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import manifold3d  # noqa: F401
    import numpy as np
    import trimesh
    from prep_sculpt import prep_sculpt_mesh
    from screen_organic import screen_mesh_fdm
    from merge_mount import make_box_mesh, make_cylinder_mesh, merge_sculpt_and_mount, verify_hybrid_stl_production
    from depth_to_relief import depth_to_watertight_relief
    _HAS_MESH_DEPS = True
except ImportError:
    _HAS_MESH_DEPS = False


@unittest.skipUnless(_HAS_MESH_DEPS, "requires trimesh + manifold3d (analysis-env)")
class TestOrganicHybridPipeline(unittest.TestCase):
    def test_sculpt_mount_and_prod_mesh_verify(self):
        sphere = trimesh.creation.icosphere(subdivisions=3, radius=30.0)
        prepped, info = prep_sculpt_mesh(sphere, target_height_mm=70.0, bed_cut_mm=3.0, back_cut_y_mm=-18.0)
        self.assertTrue(info["watertight"])
        screen = screen_mesh_fdm(prepped)
        self.assertEqual(screen["components"], 1)
        self.assertGreater(screen["bed_contact_area_mm2"], 100.0)

        cav = make_box_mesh(-10.0, 10.0, -20.0, -8.0, 20.0, 46.0)
        hybrid = merge_sculpt_and_mount(prepped, cavity_meshes=[cav])
        with tempfile.TemporaryDirectory() as td:
            out_stl = Path(td) / "hybrid.stl"
            hybrid.export(str(out_stl))
            verdict = verify_hybrid_stl_production(
                out_stl,
                probes=[
                    {"name": "cleat_cavity_open", "min": [-6.0, -16.0, 24.0], "max": [6.0, -10.0, 42.0], "expect": "empty"},
                    {"name": "front_skin_solid", "min": [-4.0, 5.0, 28.0], "max": [4.0, 14.0, 40.0], "expect": "solid"},
                ],
            )
            self.assertTrue(verdict["pass"], str(verdict))

    def test_relief_with_hang_socket(self):
        yy, xx = np.mgrid[-1:1:32j, -1:1:32j]
        h01 = np.clip(1.0 - (xx * xx + yy * yy), 0.0, 1.0) ** 1.5
        plaque = depth_to_watertight_relief(h01, width_mm=80.0, depth_mm=80.0, base_thick_mm=4.0, relief_mm=8.0)
        sock = make_cylinder_mesh(radius_mm=3.5, height_mm=4.0, center_xyz=(0.0, 20.0, 1.0), axis="z")
        hybrid = merge_sculpt_and_mount(plaque, cavity_meshes=[sock])
        with tempfile.TemporaryDirectory() as td:
            out_stl = Path(td) / "relief.stl"
            hybrid.export(str(out_stl))
            verdict = verify_hybrid_stl_production(
                out_stl,
                probes=[{"name": "hang_socket_open", "min": [-2.0, 18.0, 0.2], "max": [2.0, 22.0, 2.2], "expect": "empty"}],
            )
            self.assertTrue(verdict["pass"], str(verdict))


if __name__ == "__main__":
    unittest.main()
