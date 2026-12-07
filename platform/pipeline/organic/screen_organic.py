"""Track C1 Stage 2: Deterministic FDM printability pre-screen for organic meshes."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
import trimesh


def screen_mesh_fdm(
    mesh: trimesh.Trimesh,
    overhang_angles_deg: tuple[float, ...] = (45.0, 55.0, 65.0),
    bed_tol_mm: float = 0.15,
) -> dict:
    """Compute FDM printability metrics (bed contact, overhang %, watertightness)."""
    bmin, bmax = mesh.bounds
    normals = np.asarray(mesh.face_normals, dtype=np.float64)
    areas = np.asarray(mesh.area_faces, dtype=np.float64)
    centers = np.asarray(mesh.triangles_center, dtype=np.float64)
    total_area = float(np.sum(areas)) if len(areas) else 0.0

    # Bed-contact faces: near z_min and pointing straight down
    bed_mask = (centers[:, 2] <= bmin[2] + bed_tol_mm) & (normals[:, 2] < -0.95)
    bed_contact_mm2 = float(np.sum(areas[bed_mask]))

    # Overhang angle from vertical: vertical wall has nz=0 (0 deg overhang),
    # horizontal ceiling has nz=-1 (90 deg overhang).
    # For downward-facing non-bed faces: angle_deg = degrees(arcsin(clip(-nz, 0, 1)))
    non_bed_down = (~bed_mask) & (normals[:, 2] < 0.0)
    nz_clamped = np.clip(-normals[non_bed_down, 2], 0.0, 1.0)
    angles_deg = np.degrees(np.arcsin(nz_clamped))
    down_areas = areas[non_bed_down]

    overhangs = {}
    for deg in overhang_angles_deg:
        a = float(np.sum(down_areas[angles_deg > deg]))
        pct = (100.0 * a / total_area) if total_area > 0 else 0.0
        overhangs[f"gt_{int(deg)}deg"] = {
            "area_mm2": round(a, 2),
            "pct_surface": round(pct, 2),
        }

    vol = float(mesh.volume)
    sa_to_vol = (total_area / vol) if vol > 1e-6 else float("inf")
    components = len(mesh.split(only_watertight=False))

    warnings = []
    if not mesh.is_watertight:
        warnings.append("mesh_not_watertight")
    if components != 1:
        warnings.append(f"multiple_components:{components}")
    if bed_contact_mm2 < 25.0:
        warnings.append(f"small_bed_contact:{bed_contact_mm2:.1f}mm2")
    if overhangs.get("gt_65deg", {}).get("pct_surface", 0.0) > 10.0:
        warnings.append("heavy_steep_overhangs_gt65")
    if sa_to_vol > 1.5:
        warnings.append(f"high_surface_to_volume_thin_features:{sa_to_vol:.2f}")

    return {
        "watertight": bool(mesh.is_watertight),
        "winding_consistent": bool(mesh.is_winding_consistent),
        "components": int(components),
        "triangles": int(len(mesh.faces)),
        "volume_mm3": round(vol, 2),
        "surface_area_mm2": round(total_area, 2),
        "surface_to_volume": round(sa_to_vol, 4),
        "bed_contact_area_mm2": round(bed_contact_mm2, 2),
        "overhangs": overhangs,
        "warnings": warnings,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="FDM printability pre-screen for an organic STL")
    ap.add_argument("--stl", required=True)
    args = ap.parse_args(argv)
    mesh = trimesh.load(str(Path(args.stl)), force="mesh")
    print(json.dumps(screen_mesh_fdm(mesh), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
