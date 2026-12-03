"""Unit & integration tests for deterministic implicit-mesh verification (mesh_verify.py,
spec_check.py geometry_kind, source_scope.py, spec_primary_check.py, and verify.sh)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

import numpy as np

import mesh_verify
import probe_check
import source_scope
from spec_check import CAD_HARD_MESH, evaluate_cad, geometry_kind_of
import spec_primary_check


HERE = Path(__file__).resolve().parent


def _box_tris(x0, x1, y0, y1, z0, z1):
    """Outward-oriented watertight 12-triangle closed box."""
    v = np.array([
        [x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
        [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1],
    ], dtype=np.float64)
    idx = np.array([
        [0, 2, 1], [0, 3, 2],  # bottom (-Z)
        [4, 5, 6], [4, 6, 7],  # top (+Z)
        [0, 1, 5], [0, 5, 4],  # front (-Y)
        [2, 3, 7], [2, 7, 6],  # back (+Y)
        [0, 4, 7], [0, 7, 3],  # left (-X)
        [1, 2, 6], [1, 6, 5],  # right (+X)
    ], dtype=np.int32)
    return v[idx]


def _write_binary_stl(path, tris):
    tris = np.asarray(tris, dtype=np.float32)
    e1 = tris[:, 1] - tris[:, 0]
    e2 = tris[:, 2] - tris[:, 0]
    n = np.cross(e1, e2)
    ln = np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)
    n = n / ln
    data = np.zeros(len(tris), dtype=np.dtype([
        ("n", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")
    ]))
    data["n"] = n
    data["v"] = tris
    with open(path, "wb") as f:
        f.write(b"unit-test-stl".ljust(80, b"\0"))
        f.write(struct.pack("<I", len(tris)))
        f.write(data.tobytes())


def _write_ascii_stl(path, tris):
    lines = ["solid cube"]
    for t in tris:
        n = np.cross(t[1] - t[0], t[2] - t[0])
        ln = np.linalg.norm(n)
        if ln > 0:
            n = n / ln
        lines.append(f"  facet normal {n[0]:.6f} {n[1]:.6f} {n[2]:.6f}")
        lines.append("    outer loop")
        for p in t:
            lines.append(f"      vertex {p[0]:.6f} {p[1]:.6f} {p[2]:.6f}")
        lines.append("    endloop")
        lines.append("  endfacet")
    lines.append("endsolid cube")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestMeshAnalyze(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mesh-verify-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_watertight_cube_binary_and_ascii(self):
        tris = _box_tris(0, 10, 0, 10, 0, 10)
        for name, writer in (("bin.stl", _write_binary_stl), ("asc.stl", _write_ascii_stl)):
            with self.subTest(name=name):
                p = self.tmp / name
                writer(p, tris)
                info = mesh_verify.analyze_mesh(str(p))
                for k in CAD_HARD_MESH:
                    self.assertTrue(info["checks"][k], f"expected {k}=True")
                self.assertTrue(info["checks"]["single_component"])
                self.assertAlmostEqual(info["scalars"]["volume_mm3"], 1000.0, places=3)
                self.assertEqual(info["scalars"]["bbox_mm"], (10.0, 10.0, 10.0))
                for c in info["scalars"]["center_of_mass"]:
                    self.assertAlmostEqual(c, 5.0, places=3)
                rep = evaluate_cad(info["checks"], geometry_kind="implicit-mesh")
                self.assertTrue(rep["passed"])
                self.assertTrue(rep["proven"])

    def test_open_mesh_fails_closed_gate(self):
        tris = _box_tris(0, 10, 0, 10, 0, 10)[:-1]  # drop 1 face
        p = self.tmp / "open.stl"
        _write_binary_stl(p, tris)
        info = mesh_verify.analyze_mesh(str(p))
        self.assertFalse(info["checks"]["mesh_closed"])
        self.assertGreater(info["diagnostics"]["open_edges"], 0)
        self.assertFalse(evaluate_cad(info["checks"], geometry_kind="implicit-mesh")["passed"])

    def test_inverted_winding_fails_positive_volume(self):
        tris = _box_tris(0, 10, 0, 10, 0, 10)[:, [0, 2, 1], :]
        p = self.tmp / "inv.stl"
        _write_binary_stl(p, tris)
        info = mesh_verify.analyze_mesh(str(p))
        self.assertTrue(info["checks"]["mesh_closed"])
        self.assertFalse(info["checks"]["mesh_positive_volume"])
        self.assertFalse(evaluate_cad(info["checks"], geometry_kind="implicit-mesh")["passed"])

    def test_single_flipped_face_fails_orientation(self):
        tris = _box_tris(0, 10, 0, 10, 0, 10).copy()
        tris[0] = tris[0, [0, 2, 1]]
        p = self.tmp / "flip.stl"
        _write_binary_stl(p, tris)
        info = mesh_verify.analyze_mesh(str(p))
        self.assertFalse(info["checks"]["mesh_oriented"])
        self.assertFalse(evaluate_cad(info["checks"], geometry_kind="implicit-mesh")["passed"])

    def test_non_manifold_edge_fails_manifold_gate(self):
        tris = _box_tris(0, 10, 0, 10, 0, 10)
        fin = np.array([[[0, 0, 0], [10, 0, 0], [5, -5, 5]]], dtype=np.float64)
        p = self.tmp / "nm.stl"
        _write_binary_stl(p, np.concatenate([tris, fin], axis=0))
        info = mesh_verify.analyze_mesh(str(p))
        self.assertFalse(info["checks"]["mesh_manifold"])
        self.assertFalse(evaluate_cad(info["checks"], geometry_kind="implicit-mesh")["passed"])

    def test_degenerate_triangle_fails_finite_gate(self):
        tris = _box_tris(0, 10, 0, 10, 0, 10)
        degen = np.array([[[0, 0, 0], [5, 0, 0], [10, 0, 0]]], dtype=np.float64)
        p = self.tmp / "degen.stl"
        _write_binary_stl(p, np.concatenate([tris, degen], axis=0))
        info = mesh_verify.analyze_mesh(str(p))
        self.assertFalse(info["checks"]["mesh_finite"])
        self.assertFalse(evaluate_cad(info["checks"], geometry_kind="implicit-mesh")["passed"])

    def test_two_disjoint_closed_boxes_pass_with_advisory_component_warn(self):
        tris = np.concatenate([_box_tris(0, 10, 0, 10, 0, 10),
                               _box_tris(20, 30, 0, 10, 0, 10)], axis=0)
        p = self.tmp / "two.stl"
        _write_binary_stl(p, tris)
        info = mesh_verify.analyze_mesh(str(p))
        self.assertFalse(info["checks"]["single_component"])
        self.assertEqual(info["scalars"]["solids"], 2)
        rep = evaluate_cad(info["checks"], geometry_kind="implicit-mesh")
        self.assertTrue(rep["passed"])
        self.assertIn("single_component", rep["advisory"])

    def test_geometry_kind_validation_fails_closed(self):
        self.assertEqual(geometry_kind_of({}), "brep")
        self.assertEqual(geometry_kind_of({"geometry_kind": "brep"}), "brep")
        self.assertEqual(geometry_kind_of({"geometry_kind": "implicit-mesh"}), "implicit-mesh")
        with self.assertRaises(ValueError):
            geometry_kind_of({"geometry_kind": "mesh"})
        # Default brep remains strictly unproven without STEP
        rep = evaluate_cad({"step_present": False, "manifold": True})
        self.assertFalse(rep["proven"])


class TestMeshProbesAndSlice(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mesh-probe-test-"))
        # Two vertical pillars: [0,4]x[0,10]x[0,20] and [16,20]x[0,10]x[0,20]
        # (open 12 mm slot between x=4 and x=16)
        tris = np.concatenate([
            _box_tris(0, 4, 0, 10, 0, 20),
            _box_tris(16, 20, 0, 10, 0, 20),
        ], axis=0)
        self.stl = self.tmp / "pillars.stl"
        _write_binary_stl(self.stl, tris)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_inside_outside_partial_clear_and_spans(self):
        probes = [
            {"id": "left-wall", "expect": "inside",
             "region": {"shape": "box", "xmin": 0.5, "xmax": 3.5, "ymin": 1, "ymax": 9, "zmin": 2, "zmax": 18}},
            {"id": "open-slot", "expect": "outside",
             "region": {"shape": "box", "xmin": 5, "xmax": 15, "ymin": 1, "ymax": 9, "zmin": 2, "zmax": 18}},
            {"id": "straddle-fails-inside", "expect": "inside",
             "region": {"shape": "box", "xmin": 2, "xmax": 6, "ymin": 1, "ymax": 9, "zmin": 2, "zmax": 18}},
            {"id": "straddle-fails-outside", "expect": "outside",
             "region": {"shape": "box", "xmin": 2, "xmax": 6, "ymin": 1, "ymax": 9, "zmin": 2, "zmax": 18}},
            {"id": "clear-in-slot", "expect": "clear",
             "region": {"shape": "box", "xmin": 5, "xmax": 15, "ymin": 0, "ymax": 10, "zmin": 0, "zmax": 20},
             "of": {"region": {"shape": "box", "xmin": 6, "xmax": 14, "ymin": 2, "ymax": 8, "zmin": 5, "zmax": 15}}},
            {"id": "clear-in-wall-fails", "expect": "clear",
             "region": {"shape": "box", "xmin": 0, "xmax": 10, "ymin": 0, "ymax": 10, "zmin": 0, "zmax": 20},
             "of": {"region": {"shape": "box", "xmin": 1, "xmax": 3, "ymin": 2, "ymax": 8, "zmin": 5, "zmax": 15}}},
            {"id": "two-pillars-span", "expect": "spans_axis", "axis": "z", "at": 10.0, "count": 2,
             "region": {"shape": "box", "xmin": -1, "xmax": 21, "ymin": -1, "ymax": 11, "zmin": 0, "zmax": 20}},
            {"id": "one-pillar-span", "expect": "spans_axis", "axis": "z", "at": 10.0, "count": 1,
             "region": {"shape": "box", "xmin": -1, "xmax": 10, "ymin": -1, "ymax": 11, "zmin": 0, "zmax": 20}},
        ]
        geom = mesh_verify.evaluate_mesh_probes(str(self.stl), probes)
        rows = {r["id"]: r for r in probe_check.evaluate_probes(probes, geom)}
        self.assertEqual(rows["left-wall"]["status"], "PASS")
        self.assertEqual(rows["open-slot"]["status"], "PASS")
        self.assertEqual(rows["straddle-fails-inside"]["status"], "FAIL")
        self.assertEqual(rows["straddle-fails-outside"]["status"], "FAIL")
        self.assertEqual(rows["clear-in-slot"]["status"], "PASS")
        self.assertEqual(rows["clear-in-wall-fails"]["status"], "FAIL")
        self.assertEqual(rows["two-pillars-span"]["status"], "PASS")
        self.assertEqual(rows["one-pillar-span"]["status"], "PASS")

    def test_slice_extent_on_stl(self):
        val, err = mesh_verify.slice_extent(str(self.stl), "z", 10.0, ring="outer")
        self.assertIsNone(err)
        self.assertAlmostEqual(val, 10.0, places=3)


class TestImplicitMeshEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="implicit-e2e-"))
        subprocess.run(["git", "-C", str(self.tmp), "init", "-q"], check=True)
        self.part = self.tmp / "parts" / "test" / "coral-demo"
        (self.part / "stl").mkdir(parents=True)
        (self.part / "src").mkdir(parents=True)
        (self.part / "src" / "coral-demo.py").write_text("# dummy\n", encoding="utf-8")
        _write_binary_stl(self.part / "stl" / "coral-demo.stl", _box_tris(0, 20, 0, 10, 0, 12))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_spec(self, geometry_kind):
        gk = f"geometry_kind: {geometry_kind}\n" if geometry_kind else ""
        (self.part / "spec.yaml").write_text(
            f"part_id: test/coral-demo\n"
            f"status: draft\n"
            f"{gk}"
            f"primary_stl: stl/coral-demo.stl\n"
            f"design:\n"
            f"  mode: originate\n"
            f"build:\n"
            f"  source: src/coral-demo.py\n"
            f"dimensions:\n"
            f"  - name: width\n"
            f"    nominal: 20.0\n"
            f"    tol: 0.2\n"
            f"    provenance: standard\n"
            f"    fit_critical: true\n"
            f"    measure: {{method: bbox, file: stl/coral-demo.stl, axis: x}}\n"
            f"probes:\n"
            f"  - id: body-solid\n"
            f"    expect: inside\n"
            f"    region: {{shape: box, xmin: 2, xmax: 18, ymin: 2, ymax: 8, zmin: 2, zmax: 10}}\n"
            f"  - id: outside-air\n"
            f"    expect: outside\n"
            f"    region: {{shape: box, xmin: 25, xmax: 30, ymin: 2, ymax: 8, zmin: 2, zmax: 10}}\n",
            encoding="utf-8",
        )

    def test_source_scope_and_primary_check(self):
        self._write_spec("implicit-mesh")
        import yaml
        spec = yaml.safe_load((self.part / "spec.yaml").read_text())
        outs = source_scope.outputs(self.part, spec)
        self.assertEqual(outs, [(self.part / "stl" / "coral-demo.stl").resolve()])
        res = spec_primary_check.evaluate(str(self.part))
        self.assertTrue(res["passed"], res)

        # Default brep still refuses missing primary_step in source_scope.outputs
        self._write_spec(None)
        spec_b = yaml.safe_load((self.part / "spec.yaml").read_text())
        with self.assertRaises(ValueError):
            source_scope.outputs(self.part, spec_b)

    @unittest.skipUnless(shutil.which("freecadcmd"), "freecadcmd not installed")
    def test_verify_sh_passes_implicit_mesh_and_keeps_brep_unproven(self):
        self._write_spec("implicit-mesh")
        env = dict(os.environ, DFM="0")
        p = subprocess.run([str(HERE / "verify.sh"), str(self.part)],
                           capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("VERIFY_RESULT: PASS", p.stdout)
        stamp = (self.part / "verify.stamp").read_text()
        self.assertIn("verdict=PASS", stamp)
        self.assertIn("geometry_kind=implicit-mesh", stamp)
        self.assertIn("sha256=", stamp)
        # Ensure sha256 line is non-empty (bound to primary STL)
        sha_line = [ln for ln in stamp.splitlines() if ln.startswith("sha256=")][0]
        self.assertEqual(len(sha_line.split("=", 1)[1]), 64)

        # Same STL WITHOUT geometry_kind: implicit-mesh MUST NOT pass verify.stamp!
        self._write_spec(None)
        p2 = subprocess.run([str(HERE / "verify.sh"), str(self.part)],
                            capture_output=True, text=True, env=env)
        self.assertNotEqual(p2.returncode, 0)  # probes fail with no STEP
        stamp2 = (self.part / "verify.stamp").read_text()
        self.assertNotIn("verdict=PASS", stamp2)


if __name__ == "__main__":
    unittest.main()
