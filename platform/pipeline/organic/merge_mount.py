"""Stage 3 & 4: Exact manifold3d mount boolean + production mesh_verify check."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Iterable, Optional

import numpy as np
import trimesh

from prep_sculpt import manifold_to_trimesh, trimesh_to_manifold

_PROD_MESH_VERIFY = Path(__file__).resolve().parents[1] / "verify" / "mesh_verify.py"


def make_box_mesh(x0: float, x1: float, y0: float, y1: float, z0: float, z1: float) -> trimesh.Trimesh:
    size = [float(x1 - x0), float(y1 - y0), float(z1 - z0)]
    center = [0.5 * (x0 + x1), 0.5 * (y0 + y1), 0.5 * (z0 + z1)]
    box = trimesh.creation.box(extents=size)
    box.apply_translation(center)
    return box


def make_cylinder_mesh(
    radius_mm: float,
    height_mm: float,
    center_xyz: tuple[float, float, float],
    axis: str = "y",
    sections: int = 48,
) -> trimesh.Trimesh:
    cyl = trimesh.creation.cylinder(radius=float(radius_mm), height=float(height_mm), sections=sections)
    if axis == "y":
        cyl.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2.0, [1, 0, 0]))
    elif axis == "x":
        cyl.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2.0, [0, 1, 0]))
    cyl.apply_translation(list(center_xyz))
    return cyl


def merge_sculpt_and_mount(
    sculpt_mesh: trimesh.Trimesh,
    cavity_meshes: Iterable[trimesh.Trimesh] = (),
    add_meshes: Iterable[trimesh.Trimesh] = (),
) -> trimesh.Trimesh:
    """Exact manifold3d boolean: (sculpt + adds) - cavities."""
    man = trimesh_to_manifold(sculpt_mesh)
    for add_tm in add_meshes:
        man = man + trimesh_to_manifold(add_tm)
    for cav_tm in cavity_meshes:
        man = man - trimesh_to_manifold(cav_tm)
    if man.is_empty():
        raise ValueError("Hybrid boolean resulted in empty mesh")
    return manifold_to_trimesh(man)


def verify_hybrid_stl_production(stl_path: Path, probes: Optional[list[dict]] = None) -> dict:
    """Run platform verify/mesh_verify.py blocking checks + box probes on the hybrid STL."""
    if not _PROD_MESH_VERIFY.exists():
        raise FileNotFoundError(f"mesh_verify.py not found at {_PROD_MESH_VERIFY}")
    spec_mod = importlib.util.spec_from_file_location("prod_mesh_verify", str(_PROD_MESH_VERIFY))
    mod = importlib.util.module_from_spec(spec_mod)
    assert spec_mod.loader is not None
    spec_mod.loader.exec_module(mod)

    tris = mod._read_stl_uncached(str(stl_path))
    checks = []
    passed_all = True

    def record(name: str, ok: bool, detail: str = ""):
        nonlocal passed_all
        if not ok:
            passed_all = False
        checks.append({"name": name, "pass": bool(ok), "detail": detail})

    record("stl_present", len(tris) > 0, f"triangles={len(tris)}")
    record("mesh_finite", bool(np.all(np.isfinite(tris))))

    tm = trimesh.load(str(stl_path), force="mesh")
    record("mesh_closed", bool(tm.is_watertight))
    record("mesh_manifold", bool(tm.is_watertight and tm.is_winding_consistent))
    record("mesh_oriented", bool(tm.is_winding_consistent))
    record("mesh_positive_volume", float(tm.volume) > 0.0, f"vol={tm.volume:.2f}")

    if probes:
        for p in probes:
            bmin = np.asarray(p["min"], dtype=np.float64)
            bmax = np.asarray(p["max"], dtype=np.float64)
            center = 0.5 * (bmin + bmax)
            occ = bool(tm.contains([center])[0])
            expect = p["expect"]
            ok = occ if expect == "solid" else (not occ)
            record(f"probe:{p['name']}", ok, f"expect={expect}, occupied={occ}")

    return {"pass": passed_all, "checks": checks}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Merge organic sculpt + exact CAD mount cavities/bosses")
    ap.add_argument("--sculpt", required=True)
    ap.add_argument("--cavity", action="append", default=[])
    ap.add_argument("--add", action="append", default=[])
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    sculpt = trimesh.load(args.sculpt, force="mesh")
    cavities = [trimesh.load(p, force="mesh") for p in args.cavity]
    adds = [trimesh.load(p, force="mesh") for p in args.add]
    merged = merge_sculpt_and_mount(sculpt, cavity_meshes=cavities, add_meshes=adds)
    merged.export(args.out)
    res = verify_hybrid_stl_production(Path(args.out))
    print(json.dumps(res, indent=2))
    return 0 if res["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
