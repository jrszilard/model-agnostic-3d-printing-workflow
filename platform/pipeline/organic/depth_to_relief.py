"""Track C2: Watertight bas-relief plaque generator from 2D depth maps (MoGe-2 / heightfields).

Converts a normalized 2D relief depth map (0..1) into a guaranteed watertight,
manifold, bed-flat (z=0) STL ready for Track C1 mount booleans and production
`mesh_verify.py` verification.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional

import numpy as np
import trimesh

MOGE2_REPO_ID = "Ruicheng/moge-2-vitl-normal"
MOGE2_REVISION = "cb0e8bbd6b1e243589717c78e750b1ba4c093acf"


def depth_to_watertight_relief(
    height01: np.ndarray,
    width_mm: float = 80.0,
    depth_mm: Optional[float] = None,
    base_thick_mm: float = 3.0,
    relief_mm: float = 6.0,
) -> trimesh.Trimesh:
    """Build an exact closed, outward-oriented triangle mesh from a 2D [0,1] height grid.

    Bottom face sits dead-flat on Z = 0.0; top surface sits at
    Z = base_thick_mm + height01 * relief_mm.
    """
    h01 = np.clip(np.asarray(height01, dtype=np.float64), 0.0, 1.0)
    if h01.ndim != 2 or h01.shape[0] < 2 or h01.shape[1] < 2:
        raise ValueError(f"height01 must be 2D (>=2x2), got {h01.shape}")

    ny, nx = h01.shape
    h_mm = float(depth_mm) if depth_mm is not None else float(width_mm) * (ny / float(nx))

    xs = np.linspace(-0.5 * width_mm, 0.5 * width_mm, nx)
    ys = np.linspace(0.5 * h_mm, -0.5 * h_mm, ny)  # row 0 = +Y (top of image)
    gx, gy = np.meshgrid(xs, ys)
    gz_top = float(base_thick_mm) + h01 * float(relief_mm)
    gz_bot = np.zeros_like(gz_top)

    n_grid = ny * nx
    top_verts = np.column_stack([gx.ravel(), gy.ravel(), gz_top.ravel()])
    bot_verts = np.column_stack([gx.ravel(), gy.ravel(), gz_bot.ravel()])
    verts = np.vstack([top_verts, bot_verts])

    def tid(r, c):
        return r * nx + c

    def bid(r, c):
        return n_grid + r * nx + c

    faces: list[tuple[int, int, int]] = []

    # Top surface (outward +Z) and bottom surface (outward -Z)
    for r in range(ny - 1):
        for c in range(nx - 1):
            t00, t01 = tid(r, c), tid(r, c + 1)
            t10, t11 = tid(r + 1, c), tid(r + 1, c + 1)
            # In our grid: r+1 is -Y, c+1 is +X -> (t00, t10, t11) has +Z normal
            faces.append((t00, t10, t11))
            faces.append((t00, t11, t01))

            b00, b01 = bid(r, c), bid(r, c + 1)
            b10, b11 = bid(r + 1, c), bid(r + 1, c + 1)
            # Bottom face has -Z normal
            faces.append((b00, b11, b10))
            faces.append((b00, b01, b11))

    # 4 perimeter side walls
    # Top edge (r = 0, +Y normal)
    for c in range(nx - 1):
        faces.append((tid(0, c), tid(0, c + 1), bid(0, c + 1)))
        faces.append((tid(0, c), bid(0, c + 1), bid(0, c)))
    # Bottom edge (r = ny - 1, -Y normal)
    r = ny - 1
    for c in range(nx - 1):
        faces.append((tid(r, c), bid(r, c + 1), tid(r, c + 1)))
        faces.append((tid(r, c), bid(r, c), bid(r, c + 1)))
    # Left edge (c = 0, -X normal)
    for r in range(ny - 1):
        faces.append((tid(r, 0), bid(r + 1, 0), tid(r + 1, 0)))
        faces.append((tid(r, 0), bid(r, 0), bid(r + 1, 0)))
    # Right edge (c = nx - 1, +X normal)
    c = nx - 1
    for r in range(ny - 1):
        faces.append((tid(r, c), tid(r + 1, c), bid(r + 1, c)))
        faces.append((tid(r, c), bid(r + 1, c), bid(r, c)))

    mesh = trimesh.Trimesh(vertices=verts, faces=np.asarray(faces, dtype=np.int64), process=False)
    mesh.fix_normals()
    return mesh


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Convert 2D grayscale/depth PNG into watertight relief STL")
    ap.add_argument("--depth-png", required=True)
    ap.add_argument("--out-stl", required=True)
    ap.add_argument("--width-mm", type=float, default=80.0)
    ap.add_argument("--base-mm", type=float, default=3.0)
    ap.add_argument("--relief-mm", type=float, default=6.0)
    ap.add_argument("--max-grid", type=int, default=160)
    args = ap.parse_args(argv)

    from PIL import Image

    im = Image.open(args.depth_png).convert("L")
    w, h = im.size
    scale = min(1.0, float(args.max_grid) / float(max(w, h)))
    if scale < 1.0:
        im = im.resize((max(2, int(w * scale)), max(2, int(h * scale))), Image.Resampling.BILINEAR)
    arr = np.asarray(im, dtype=np.float64) / 255.0
    mesh = depth_to_watertight_relief(arr, width_mm=args.width_mm, base_thick_mm=args.base_mm, relief_mm=args.relief_mm)
    mesh.export(args.out_stl)
    print(json.dumps({
        "watertight": bool(mesh.is_watertight),
        "triangles": int(len(mesh.faces)),
        "volume_mm3": round(float(mesh.volume), 2),
        "extents_mm": [round(float(x), 2) for x in mesh.extents],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
