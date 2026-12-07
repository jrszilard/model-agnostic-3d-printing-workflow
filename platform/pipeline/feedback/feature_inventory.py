"""Topology + cylinder inventory for STEP files, with inventory diffing.

inspect_step(step_path) -> dict with solids/shells/faces counts, volume,
bbox, and grouped cylindrical faces (split coaxial half-cylinders merged).
diff_inventory(old_inv, new_inv) -> added/removed/changed cylinders +
solid-count delta.
"""

from __future__ import annotations

from typing import Optional

import cadquery as cq
from cadquery import importers
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.GeomAbs import GeomAbs_SurfaceType
from OCP.TopAbs import TopAbs_ShapeEnum
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS


def _canonical_axis(direction) -> tuple:
    """Unit axis as (x, y, z) rounded to 2 decimals, sign-canonicalized so
    the first non-zero component is positive (i.e. (0,0,-1) -> (0,0,1))."""
    v = [round(direction.X(), 2), round(direction.Y(), 2), round(direction.Z(), 2)]
    for c in v:
        if abs(c) > 1e-9:
            if c < 0:
                v = [-x for x in v]
            break
    return tuple(v)


def _cylinder_key(entry: dict) -> tuple:
    return (entry["radius_mm"], tuple(entry["axis"]))


def _count_shapes(shape: cq.Shape, enum_type) -> int:
    exp = TopExp_Explorer(shape.wrapped, enum_type)
    n = 0
    seen = set()
    while exp.More():
        cur = exp.Current()
        if cur.TShape() not in seen:
            seen.add(cur.TShape())
            n += 1
        exp.Next()
    return n


def _cylinders_of(shape: cq.Shape) -> list:
    """Extract every cylindrical face, merged by coaxial bore identity."""
    groups: dict = {}
    exp = TopExp_Explorer(shape.wrapped, TopAbs_ShapeEnum.TopAbs_FACE)
    while exp.More():
        face_ocp = TopoDS.Face_s(exp.Current())
        adaptor = BRepAdaptor_Surface(face_ocp)
        if adaptor.GetType() == GeomAbs_SurfaceType.GeomAbs_Cylinder:
            cyl = adaptor.Cylinder()
            radius = round(cyl.Radius(), 2)
            axis = _canonical_axis(cyl.Axis().Direction())
            loc = cyl.Axis().Location()
            # point on the axis line closest to the origin (canonical center)
            d = (axis[0], axis[1], axis[2])
            dot = loc.X() * d[0] + loc.Y() * d[1] + loc.Z() * d[2]
            center = [round(loc.X() - d[0] * dot, 1),
                      round(loc.Y() - d[1] * dot, 1),
                      round(loc.Z() - d[2] * dot, 1)]
            # axis-direction span of this face via its bbox corners
            bb = cq.Face(face_ocp).BoundingBox()
            ts = []
            for x in (bb.xmin, bb.xmax):
                for y in (bb.ymin, bb.ymax):
                    for z in (bb.zmin, bb.zmax):
                        ts.append(x * d[0] + y * d[1] + z * d[2])
            span = (min(ts), max(ts))
            key = (radius, axis, tuple(center))
            if key not in groups:
                groups[key] = {"radius_mm": radius, "axis": list(axis),
                               "center_mm": center, "span": list(span),
                               "face_count": 0}
            g = groups[key]
            g["face_count"] += 1
            g["span"] = [min(g["span"][0], span[0]), max(g["span"][1], span[1])]
        exp.Next()

    entries = []
    for g in groups.values():
        entries.append({
            "radius_mm": g["radius_mm"],
            "axis": g["axis"],
            "center_mm": g["center_mm"],
            "height_mm": round(g["span"][1] - g["span"][0], 2),
            "face_count": g["face_count"],
        })
    entries.sort(key=lambda e: (-e["radius_mm"], e["axis"]))
    return entries


def inspect_step(step_path) -> dict:
    """Inventory a STEP file: topology counts, volume, bbox, cylinders."""
    shape = importers.importStep(str(step_path)).val()
    bb = shape.BoundingBox()
    return {
        "solids": len(shape.Solids()),
        "shells": _count_shapes(shape, TopAbs_ShapeEnum.TopAbs_SHELL),
        "faces": _count_shapes(shape, TopAbs_ShapeEnum.TopAbs_FACE),
        "volume_mm3": shape.Volume(),
        "bbox_mm": {"xmin": bb.xmin, "ymin": bb.ymin, "zmin": bb.zmin,
                    "xmax": bb.xmax, "ymax": bb.ymax, "zmax": bb.zmax},
        "cylinders": _cylinders_of(shape),
    }


def _entry_key(e: dict) -> tuple:
    return (e["radius_mm"], tuple(e["axis"]), tuple(e["center_mm"]))


def diff_inventory(old_inv: dict, new_inv: dict) -> dict:
    """Diff two inventories: added/removed/changed cylinders + solid delta."""
    old_by_key = {_entry_key(e): e for e in old_inv.get("cylinders", [])}
    new_by_key = {_entry_key(e): e for e in new_inv.get("cylinders", [])}

    added = [new_by_key[k] for k in new_by_key if k not in old_by_key]
    removed = [old_by_key[k] for k in old_by_key if k not in new_by_key]
    changed = []
    for k, oe in old_by_key.items():
        ne = new_by_key.get(k)
        if ne is None:
            continue
        if (abs(oe["height_mm"] - ne["height_mm"]) > 0.01
                or any(abs(a - b) > 0.05
                       for a, b in zip(oe["center_mm"], ne["center_mm"]))):
            changed.append({"old": oe, "new": ne})

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "solid_count_delta": new_inv.get("solids", 0) - old_inv.get("solids", 0),
    }


def format_compact_inventory(diff: dict) -> str:
    """Return <= 10 concise text lines summarizing an inventory diff."""
    lines = []
    for e in diff.get("removed", []):
        lines.append(f"cylinder removed: r={e['radius_mm']} axis={tuple(e['axis'])} "
                     f"h={e['height_mm']}")
    for e in diff.get("added", []):
        lines.append(f"cylinder added:   r={e['radius_mm']} axis={tuple(e['axis'])} "
                     f"h={e['height_mm']}")
    for c in diff.get("changed", []):
        lines.append(f"cylinder changed: r={c['old']['radius_mm']} "
                     f"h {c['old']['height_mm']} -> {c['new']['height_mm']}, "
                     f"center {c['old']['center_mm']} -> {c['new']['center_mm']}")
    lines.append(f"solid_count_delta={diff.get('solid_count_delta', 0)}")
    return "\n".join(lines[:10])
