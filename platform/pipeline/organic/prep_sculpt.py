"""Stage 1: Import, orient, scale, bed-clip, speck-filter, and watertight-remesh organic sculpts."""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import manifold3d
import numpy as np
import trimesh


def trimesh_to_manifold(mesh: trimesh.Trimesh) -> manifold3d.Manifold:
    verts = np.ascontiguousarray(mesh.vertices, dtype=np.float32)
    faces = np.ascontiguousarray(mesh.faces, dtype=np.uint32)
    return manifold3d.Manifold(manifold3d.Mesh(vert_properties=verts, tri_verts=faces))


def manifold_to_trimesh(m: manifold3d.Manifold) -> trimesh.Trimesh:
    out = m.to_mesh()
    verts = np.asarray(out.vert_properties[:, :3], dtype=np.float64)
    faces = np.asarray(out.tri_verts, dtype=np.int64)
    tm = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
    tm.fix_normals()
    return tm


def blender_voxel_remesh(
    in_path: Path,
    out_path: Path,
    voxel_size_mm: float = 0.30,
    blender_bin: Optional[str] = None,
) -> None:
    """Run headless Blender voxel remesh to guarantee a watertight manifold mesh."""
    exe = blender_bin or shutil.which("blender") or "blender"
    script = f"""
import bpy, os
bpy.ops.wm.read_factory_settings(use_empty=True)
ext = os.path.splitext({str(in_path)!r})[1].lower()
if ext == '.stl':
    bpy.ops.wm.stl_import(filepath={str(in_path)!r})
elif ext in ('.glb', '.gltf'):
    bpy.ops.import_scene.gltf(filepath={str(in_path)!r})
elif ext == '.obj':
    bpy.ops.wm.obj_import(filepath={str(in_path)!r})
else:
    raise RuntimeError(f'Unsupported mesh extension: {{ext}}')

meshes = [o for o in bpy.context.scene.objects if o.type == 'MESH']
if not meshes:
    raise RuntimeError('No mesh objects imported')
bpy.ops.object.select_all(action='DESELECT')
for o in meshes:
    o.select_set(True)
bpy.context.view_layer.objects.active = meshes[0]
if len(meshes) > 1:
    bpy.ops.object.join()
obj = bpy.context.view_layer.objects.active
bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
mod = obj.modifiers.new(name='Remesh', type='REMESH')
mod.mode = 'VOXEL'
mod.voxel_size = {float(voxel_size_mm)}
mod.use_smooth_shade = False
bpy.ops.object.modifier_apply(modifier=mod.name)
bpy.ops.wm.stl_export(filepath={str(out_path)!r}, export_selected_objects=True)
"""
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tf:
        tf.write(script)
        script_path = Path(tf.name)
    try:
        res = subprocess.run(
            [exe, "--background", "--python", str(script_path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if res.returncode != 0 or not out_path.exists():
            raise RuntimeError(f"Blender voxel remesh failed (rc={res.returncode}): {res.stderr[-500:]}")
    finally:
        script_path.unlink(missing_ok=True)


def load_mesh_any(path: Path) -> trimesh.Trimesh:
    loaded = trimesh.load(str(path), force=None)
    if isinstance(loaded, trimesh.Scene):
        geoms = [g for g in loaded.geometry.values() if isinstance(g, trimesh.Trimesh)]
        if not geoms:
            raise ValueError(f"No triangle meshes found in scene: {path}")
        return trimesh.util.concatenate(geoms)
    if isinstance(loaded, trimesh.Trimesh):
        return loaded.copy()
    raise TypeError(f"Unsupported trimesh object: {type(loaded).__name__}")


def prep_sculpt_mesh(
    mesh: trimesh.Trimesh,
    target_height_mm: float = 80.0,
    rot_deg: tuple[float, float, float] = (0.0, 0.0, 0.0),
    bed_cut_mm: float = 0.0,
    back_cut_y_mm: Optional[float] = None,
    blender_voxel_mm: Optional[float] = None,
) -> tuple[trimesh.Trimesh, dict]:
    """Normalize pose/scale, optionally voxel-remesh, clip flat bed/back planes, keep largest solid."""
    m_tm = mesh.copy()

    if any(abs(a) > 1e-9 for a in rot_deg):
        rad = [math.radians(a) for a in rot_deg]
        mat = trimesh.transformations.euler_matrix(rad[0], rad[1], rad[2], axes="sxyz")
        m_tm.apply_transform(mat)

    ext = m_tm.extents
    if ext[2] <= 1e-9:
        raise ValueError("Sculpt mesh has zero Z height")
    m_tm.apply_scale(float(target_height_mm) / float(ext[2]))

    bmin, bmax = m_tm.bounds
    cx = 0.5 * (bmin[0] + bmax[0])
    cy = 0.5 * (bmin[1] + bmax[1])
    m_tm.apply_translation([-cx, -cy, -bmin[2] - float(bed_cut_mm)])

    if blender_voxel_mm is not None and blender_voxel_mm > 0:
        with tempfile.TemporaryDirectory() as td:
            in_p = Path(td) / "in.stl"
            out_p = Path(td) / "remeshed.stl"
            m_tm.export(str(in_p))
            blender_voxel_remesh(in_p, out_p, voxel_size_mm=blender_voxel_mm)
            m_tm = load_mesh_any(out_p)

    man = trimesh_to_manifold(m_tm)
    if man.is_empty():
        raise ValueError("Manifold conversion yielded empty mesh (try --blender-voxel-mm 0.30)")

    bmin, bmax = m_tm.bounds
    pad = max(float(np.max(m_tm.extents)), 50.0) * 2.0
    if bmin[2] < -1e-6 or bed_cut_mm > 0:
        keep_z = manifold3d.Manifold.cube([pad, pad, pad], center=False).translate([-pad / 2, -pad / 2, 0.0])
        man = man ^ keep_z

    if back_cut_y_mm is not None:
        keep_y = manifold3d.Manifold.cube([pad, pad, pad], center=False).translate(
            [-pad / 2, float(back_cut_y_mm), -pad / 2]
        )
        man = man ^ keep_y

    out_tm = manifold_to_trimesh(man)
    parts = out_tm.split(only_watertight=False)
    if len(parts) > 1:
        out_tm = max(parts, key=lambda p: abs(float(p.volume)))
    bmin, bmax = out_tm.bounds
    if abs(bmin[2]) < 1e-4:
        out_tm.apply_translation([0.0, 0.0, -bmin[2]])
        bmin, bmax = out_tm.bounds

    info = {
        "watertight": bool(out_tm.is_watertight),
        "volume_mm3": round(float(out_tm.volume), 2),
        "triangles": int(len(out_tm.faces)),
        "bbox_mm": {
            "min": [round(float(v), 3) for v in bmin],
            "max": [round(float(v), 3) for v in bmax],
            "extents": [round(float(v), 3) for v in (bmax - bmin)],
        },
    }
    return out_tm, info


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Normalize & bed-clip an organic sculpt mesh")
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--height-mm", type=float, default=80.0)
    ap.add_argument("--bed-cut-mm", type=float, default=1.0)
    ap.add_argument("--back-cut-y", type=float, default=None)
    ap.add_argument("--blender-voxel-mm", type=float, default=None)
    args = ap.parse_args(argv)

    mesh = load_mesh_any(Path(args.inp))
    out, info = prep_sculpt_mesh(
        mesh,
        target_height_mm=args.height_mm,
        bed_cut_mm=args.bed_cut_mm,
        back_cut_y_mm=args.back_cut_y,
        blender_voxel_mm=args.blender_voxel_mm,
    )
    out.export(args.out)
    print(json.dumps(info, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
