#!/usr/bin/env python3
"""island_check.py — does every extrusion run start over material already laid down?

WHY THIS IS IN THE REPO. A "0% support" or "support-free" claim is about the G-CODE, not the
model: verify-slice counts support segments, which says nothing about an overhang that got no
support and no bridge either. This checker has now been written from scratch in a session
scratchpad TWICE (2026-09-11 on the StackDrawer frame, 2026-09-17 on 12gaplusone) and lost both
times. It lives here now.

    island_check.py <gcode> [z_window_mm] [near_mm]
    island_check.py --perimeters [--overhang-mm 2.0] [--json] <gcode> [z_window_mm] [near_mm]
    exit 0 = every checked run starts anchored · exit 1 = mid-air / unsupported starts listed

THREE THINGS IT GETS RIGHT THAT A NAIVE VERSION DOES NOT:

1. It looks back by a Z WINDOW, not by layer index. PrusaSlicer support layers are not
   synchronised with object layers (7.441 vs 7.738 on the StackDrawer drawer), so "two layers
   down" misses the support sitting under the overhang.

2. It ignores runs that BELONG to support (;TYPE:), while still counting support as material
   that anchors the model. A tree's own stems start unanchored constantly; counting those as
   defects made every support strategy look worse the more support it added, and on 2026-09-17
   that inverted a recommendation — organic looked like it had 15 defects when the model had 9.

3. It samples G2/G3 arcs along the true circular arc (via I/J center) rather than straight chords.
   Core One arc fitting emits long circular perimeter arcs; chord sampling placed points >2 mm
   inside vertical cylinder walls and produced false mid-air alarms on clean vertical sockets.

In `--perimeters` mode (used by verify-slice.sh as an advisory overhang/island detector), sparse
infill rasters over hollow interiors are skipped, while:
  - perimeter runs (`;TYPE:*erimeter*`) starting > `near_mm` (default 1.2 mm) from prior material
    flag unanchored floating islands / cantilevered tabs (KC1 K10 tab: 7.52 mm), and
  - `;TYPE:Overhang perimeter` segment endpoints extending > `overhang_mm` (default 2.0 mm) past
    prior material flag unsupported horizontal ledges (KC1 FB rim ledge: 2.56 mm).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys

import numpy as np

_NUM_RE = {k: re.compile(k + r"(-?[\d.]+)") for k in ("X", "Y", "Z", "E", "I", "J")}


def _num(s: str, k: str) -> float | None:
    m = _NUM_RE[k].search(s)
    return float(m.group(1)) if m else None


def _sample_segment(code: str, x0: float, y0: float, x1: float, y1: float, line: str, out: list[tuple[float, float]]) -> None:
    if code in ("G2", "G3"):
        ci = _num(line, "I")
        cj = _num(line, "J")
        if ci is not None or cj is not None:
            cx = x0 + (ci or 0.0)
            cy = y0 + (cj or 0.0)
            r = math.hypot(x0 - cx, y0 - cy)
            if r > 1e-6:
                a0 = math.atan2(y0 - cy, x0 - cx)
                a1 = math.atan2(y1 - cy, x1 - cx)
                da = a1 - a0
                if code == "G2":  # clockwise
                    if da >= 0:
                        da -= 2.0 * math.pi
                else:  # counter-clockwise
                    if da <= 0:
                        da += 2.0 * math.pi
                if abs(x1 - x0) < 1e-6 and abs(y1 - y0) < 1e-6:
                    da = -2.0 * math.pi if code == "G2" else 2.0 * math.pi
                n = max(2, int(abs(da) * r / 0.4))
                for i in range(n + 1):
                    a = a0 + da * i / n
                    out.append((cx + r * math.cos(a), cy + r * math.sin(a)))
                return
    d = math.hypot(x1 - x0, y1 - y0)
    n = max(1, int(d / 0.4))
    for i in range(n + 1):
        out.append((x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n))


def check_gcode(
    gc_path: str,
    *,
    z_window: float = 0.45,
    near_mm: float = 0.60,
    perimeters_only: bool = False,
    overhang_mm: float = 2.0,
) -> dict:
    x = y = z = 0.0
    e = 0.0
    kind = ""
    abs_e = True
    layers: dict[float, list[tuple[float, float]]] = {}
    starts: list[tuple[float, float, float, str, float]] = []  # (z, x, y, kind, threshold)
    travelled = True

    with open(gc_path, "r", errors="replace") as fh:
        for line in fh:
            if line.startswith(";TYPE:"):
                kind = line.strip()[6:]
                continue
            if line.startswith(";"):
                continue
            code = line[:3].strip()
            if code == "G92" and "E" in line:
                e = _num(line, "E") or 0.0
                continue
            if code in ("M82", "M83"):
                abs_e = code == "M82"
                continue
            if code not in ("G0", "G1", "G2", "G3"):
                continue
            nx, ny, nz, ne = _num(line, "X"), _num(line, "Y"), _num(line, "Z"), _num(line, "E")
            x1 = nx if nx is not None else x
            y1 = ny if ny is not None else y
            if nz is not None:
                z = nz
            de = (ne - e) if (ne is not None and abs_e) else (ne if ne is not None else 0.0)
            if ne is not None:
                e = ne if abs_e else e + ne
            moved = (x1 != x) or (y1 != y) or (code in ("G2", "G3"))
            extruding = de > 1e-9 and moved
            if extruding:
                zr = round(z, 3)
                pts = layers.setdefault(zr, [])
                if perimeters_only:
                    if travelled and "erimeter" in kind:
                        starts.append((zr, x, y, kind, near_mm))
                    if "Overhang" in kind:
                        starts.append((zr, x1, y1, kind, overhang_mm))
                else:
                    if travelled and "upport" not in kind:
                        starts.append((zr, x, y, kind, near_mm))
                _sample_segment(code, x, y, x1, y1, line, pts)
                travelled = False
            elif x1 != x or y1 != y:
                travelled = True
            x, y = x1, y1

    zs = sorted(layers)
    if len(zs) <= 1:
        return {
            "layers": len(zs),
            "checked": len(starts),
            "z_window": z_window,
            "near_mm": near_mm,
            "overhang_mm": overhang_mm if perimeters_only else None,
            "perimeters_only": perimeters_only,
            "max_distance_mm": 0.0,
            "findings": [],
            "passed": True,
        }

    trees = {zz: np.array(layers[zz], dtype=float) for zz in zs}
    first = zs[0]
    seen_buckets: set[tuple[float, int, int, str]] = set()
    bad: list[dict] = []
    max_d = 0.0

    for sz, sx, sy, k, thresh in starts:
        if sz <= first + 1e-6:
            continue
        below = [trees[zz] for zz in zs if sz - z_window - 1e-6 <= zz < sz - 1e-6]
        if not below:
            bad.append({"z": sz, "x": round(sx, 2), "y": round(sy, 2), "distance_mm": None, "type": k or "unknown"})
            continue
        pts = np.vstack(below)
        d = float(np.min(np.hypot(pts[:, 0] - sx, pts[:, 1] - sy)))
        if d > thresh:
            bucket = (sz, round(sx), round(sy), k)
            if perimeters_only and bucket in seen_buckets:
                if d > max_d:
                    max_d = d
                continue
            seen_buckets.add(bucket)
            if d > max_d:
                max_d = d
            bad.append({"z": sz, "x": round(sx, 2), "y": round(sy, 2), "distance_mm": round(d, 2), "type": k or "unknown"})

    bad.sort(key=lambda r: (-(r["distance_mm"] if r["distance_mm"] is not None else 9999.0), r["z"]))
    return {
        "layers": len(zs),
        "checked": len(starts),
        "z_window": z_window,
        "near_mm": near_mm,
        "overhang_mm": overhang_mm if perimeters_only else None,
        "perimeters_only": perimeters_only,
        "max_distance_mm": round(max_d, 2),
        "findings": bad,
        "passed": len(bad) == 0,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check G-code extrusion runs for mid-air starts and unsupported overhangs.")
    ap.add_argument("gcode", help="Path to G-code file")
    ap.add_argument("z_window", nargs="?", type=float, default=0.45, help="Z lookback window in mm (default 0.45)")
    ap.add_argument("near_mm", nargs="?", type=float, default=None, help="Max anchor distance in mm (default 0.60, or 1.20 with --perimeters)")
    ap.add_argument("--perimeters", action="store_true", help="Check perimeter mid-air starts and Overhang perimeter excursions only")
    ap.add_argument("--overhang-mm", type=float, default=2.0, help="Max Overhang perimeter excursion in mm under --perimeters (default 2.0)")
    ap.add_argument("--json", action="store_true", help="Emit JSON summary")
    args = ap.parse_args(argv)

    near = args.near_mm if args.near_mm is not None else (1.20 if args.perimeters else 0.60)
    res = check_gcode(
        args.gcode,
        z_window=args.z_window,
        near_mm=near,
        perimeters_only=args.perimeters,
        overhang_mm=args.overhang_mm,
    )
    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res["passed"] else 1

    scope = "PERIMETER/OVERHANG" if args.perimeters else "MODEL"
    print(f"{res['layers']} layers, {res['checked']} {scope} check point(s), z window {res['z_window']}, near {res['near_mm']} mm"
          + (f", overhang {res['overhang_mm']} mm" if args.perimeters else ""))
    if res["passed"]:
        print("ISLAND CHECK: PASS — every checked run starts anchored within the z window")
        return 0
    print(f"ISLAND CHECK: WARN — {len(res['findings'])} unanchored start/overhang spot(s) (max {res['max_distance_mm']:.2f} mm)")
    for row in res["findings"][:25]:
        dist = "none" if row["distance_mm"] is None else f"{row['distance_mm']:.2f} mm"
        print(f"  z={row['z']:.3f}  x={row['x']:.2f} y={row['y']:.2f}  nearest below {dist}  ({row['type']})")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
