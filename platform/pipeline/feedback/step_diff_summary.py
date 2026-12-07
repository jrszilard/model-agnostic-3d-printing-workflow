"""STEP-vs-STEP revision diff using CadQuery import + OCCT boolean cuts.

diff_steps(old_step, new_step, fit_core_boxes=None) -> dict:
  - only_in_old_mm3: material present in old revision but absent in new.
  - only_in_new_mm3: material present in new revision but absent in old.
  - changed_bbox: union bounding box of added+removed diff solids
    ({"xmin","ymin","zmin","xmax","ymax","zmax"}) or None if unchanged.
  - fit_core_drift_mm3: {name: mm3} of diff material intersecting each
    declared fit-core box (empty dict when no boxes supplied).

CLI: python -m ... --old a.step --new b.step [--json] [--fit-core boxes.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

import cadquery as cq
from cadquery import importers


def _import_shape(step_path) -> cq.Shape:
    """Import a STEP file into a single cq.Shape (fused if multi-solid)."""
    wp = importers.importStep(str(step_path))
    solids = wp.vals()
    if not solids:
        raise ValueError(f"no geometry found in STEP file: {step_path}")
    shape = solids[0]
    for extra in solids[1:]:
        shape = shape.fuse(extra)
    return shape


def _bbox_union(boxes) -> Optional[dict]:
    if not boxes:
        return None
    xs_min = min(b.xmin for b in boxes)
    ys_min = min(b.ymin for b in boxes)
    zs_min = min(b.zmin for b in boxes)
    xs_max = max(b.xmax for b in boxes)
    ys_max = max(b.ymax for b in boxes)
    zs_max = max(b.zmax for b in boxes)
    return {
        "xmin": xs_min, "ymin": ys_min, "zmin": zs_min,
        "xmax": xs_max, "ymax": ys_max, "zmax": zs_max,
    }


def _make_fit_box(spec) -> cq.Shape:
    x0, x1 = spec["x"]
    y0, y1 = spec["y"]
    z0, z1 = spec["z"]
    return cq.Solid.makeBox(
        float(x1 - x0), float(y1 - y0), float(z1 - z0),
        cq.Vector(float(x0), float(y0), float(z0)),
    )


def diff_steps(old_step, new_step, fit_core_boxes=None) -> dict:
    """Deterministic STEP-vs-STEP revision diff via OCCT booleans."""
    old_shape = _import_shape(old_step)
    new_shape = _import_shape(new_step)

    removed_shape = old_shape.cut(new_shape)  # in old, not in new
    added_shape = new_shape.cut(old_shape)    # in new, not in old

    removed_solids = removed_shape.Solids()
    added_solids = added_shape.Solids()

    only_old = sum(s.Volume() for s in removed_solids)
    only_new = sum(s.Volume() for s in added_solids)

    diff_solids = removed_solids + added_solids
    changed_bbox = _bbox_union([s.BoundingBox() for s in diff_solids])

    fit_core_drift = {}
    if fit_core_boxes:
        for spec in fit_core_boxes:
            box = _make_fit_box(spec)
            drift = 0.0
            for solid in diff_solids:
                try:
                    inter = solid.intersect(box)
                except Exception:
                    inter = None
                if inter is not None:
                    vol = sum(s.Volume() for s in inter.Solids())
                    drift += vol
            fit_core_drift[spec["name"]] = drift

    return {
        "only_in_old_mm3": only_old,
        "only_in_new_mm3": only_new,
        "changed_bbox": changed_bbox,
        "fit_core_drift_mm3": fit_core_drift,
        "unchanged": only_old <= 1e-9 and only_new <= 1e-9,
    }


def format_compact_diff(result: dict) -> str:
    """Return <= 6 concise text lines summarizing a diff_steps result."""
    lines = []
    lines.append(
        f"only_in_old={result['only_in_old_mm3']:.3f} mm3, "
        f"only_in_new={result['only_in_new_mm3']:.3f} mm3"
    )
    bb = result.get("changed_bbox")
    if bb is None:
        lines.append("changed_bbox=none (geometry unchanged)")
    else:
        lines.append(
            "changed_bbox="
            f"[{bb['xmin']:.2f},{bb['ymin']:.2f},{bb['zmin']:.2f}] -> "
            f"[{bb['xmax']:.2f},{bb['ymax']:.2f},{bb['zmax']:.2f}]"
        )
    drift = result.get("fit_core_drift_mm3") or {}
    for name, vol in drift.items():
        lines.append(f"fit_core[{name}]_drift={vol:.3f} mm3")
    return "\n".join(lines[:6])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="STEP-vs-STEP revision diff")
    parser.add_argument("--old", required=True, help="old revision STEP file")
    parser.add_argument("--new", required=True, help="new revision STEP file")
    parser.add_argument("--fit-core", default=None,
                        help="optional JSON file with fit_core_boxes list")
    parser.add_argument("--json", action="store_true",
                        help="print full result as JSON")
    args = parser.parse_args(argv)

    boxes = None
    if args.fit_core:
        with open(args.fit_core, "r", encoding="utf-8") as fh:
            boxes = json.load(fh)

    result = diff_steps(args.old, args.new, fit_core_boxes=boxes)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_compact_diff(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
