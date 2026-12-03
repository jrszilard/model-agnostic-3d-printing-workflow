"""mesh_verify.py — deterministic mesh integrity, scalar observation, and box/section probes
for explicitly declared ``geometry_kind: implicit-mesh`` parts.

Pure Python + NumPy (no FreeCAD or SciPy required), so it runs identically under system python3
(unit tests), freecadcmd (verify.py), and cadquery-env (build_provenance.py).

Design contract (mirrors AGENTS.md / spec_check.py):
  - Only exact, deterministic topological/geometric checks belong in the blocking set:
      stl_present · mesh_finite · mesh_closed · mesh_manifold · mesh_oriented · mesh_positive_volume
  - Connected-component count (`single_component`) is advisory, mirroring `single_solid` for B-rep
    multi-piece exports.
  - Box probes (`inside`, `outside`, `clear`) use exact Separating Axis Theorem triangle-AABB
    intersection + exact Moller-Trumbore ray parity when the open box is boundary-free (exact
    0 or full region volume), and deterministic vertical ray-slab integration when boundary faces
    pierce the open box.
"""
from __future__ import annotations

import math
import os
import struct
import numpy as np


_MESH_CACHE = {}


def _read_stl_uncached(path):
    """Read a binary or ASCII STL into float64 triangle array of shape (N, 3, 3)."""
    if not path or not os.path.isfile(path):
        raise FileNotFoundError(f"missing STL: {path}")
    size = os.path.getsize(path)
    if size == 0:
        raise ValueError(f"empty STL: {path}")
    with open(path, "rb") as f:
        raw = f.read()

    if len(raw) >= 84:
        n_tris = struct.unpack("<I", raw[80:84])[0]
        if n_tris > 0 and len(raw) == 84 + 50 * n_tris:
            dtype = np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")])
            arr = np.frombuffer(raw, dtype=dtype, offset=84, count=n_tris)
            tris = arr["v"].astype(np.float64, copy=True)
            return tris

    # ASCII fallback
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError(f"corrupt binary STL (size {len(raw)}): {path}") from exc
    verts = []
    for line in text.splitlines():
        s = line.strip()
        if s.lower().startswith("vertex "):
            parts = s.split()
            if len(parts) != 4:
                raise ValueError(f"malformed ASCII STL vertex line: {s!r}")
            verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
    if len(verts) < 3 or len(verts) % 3 != 0:
        raise ValueError(f"invalid ASCII STL vertex count ({len(verts)}): {path}")
    return np.asarray(verts, dtype=np.float64).reshape(-1, 3, 3)


def read_stl_triangles(path):
    """Cached STL triangle reader keyed by (realpath, mtime_ns, size)."""
    real = os.path.realpath(path)
    st = os.stat(real)
    key = (real, st.st_mtime_ns, st.st_size)
    cached = _MESH_CACHE.get(key)
    if cached is None:
        tris = _read_stl_uncached(real)
        cached = tris
        _MESH_CACHE[key] = cached
    return cached


def _count_components(n_verts, faces):
    """Exact connected components over shared vertices (iterative union-find, pure Python/NumPy)."""
    if len(faces) == 0 or n_verts == 0:
        return 0
    parent = list(range(n_verts))
    f0 = faces[:, 0].tolist()
    f1 = faces[:, 1].tolist()
    f2 = faces[:, 2].tolist()
    for a, b, c in zip(f0, f1, f2):
        ra = a
        while parent[ra] != ra:
            parent[ra] = parent[parent[ra]]
            ra = parent[ra]
        rb = b
        while parent[rb] != rb:
            parent[rb] = parent[parent[rb]]
            rb = parent[rb]
        if ra != rb:
            parent[rb] = ra
        rc = c
        while parent[rc] != rc:
            parent[rc] = parent[parent[rc]]
            rc = parent[rc]
        if ra != rc:
            parent[rc] = ra
    roots = set()
    for a in f0:
        ra = a
        while parent[ra] != ra:
            parent[ra] = parent[parent[ra]]
            ra = parent[ra]
        roots.add(ra)
    return len(roots)


def analyze_mesh(path):
    """Return deterministic mesh integrity checks and exact scalar metrics for an STL."""
    base_fail = {
        "stl_present": False,
        "mesh_finite": False,
        "mesh_closed": False,
        "mesh_manifold": False,
        "mesh_oriented": False,
        "mesh_positive_volume": False,
        "single_component": False,
    }
    if not path or not os.path.isfile(path):
        return {"checks": base_fail, "scalars": None, "diagnostics": {"error": "missing STL"}}
    try:
        tris = read_stl_triangles(path)
    except (OSError, ValueError) as exc:
        return {"checks": base_fail, "scalars": None, "diagnostics": {"error": str(exc)}}

    n_tris = int(len(tris))
    if n_tris == 0:
        return {"checks": base_fail, "scalars": None, "diagnostics": {"error": "zero facets"}}

    all_finite = bool(np.all(np.isfinite(tris)))
    if not all_finite:
        checks = dict(base_fail, stl_present=True)
        return {"checks": checks, "scalars": None,
                "diagnostics": {"error": "non-finite vertex coordinates"}}

    # Area / degenerate triangle check
    e1 = tris[:, 1] - tris[:, 0]
    e2 = tris[:, 2] - tris[:, 0]
    cross = np.cross(e1, e2)
    areas = 0.5 * np.linalg.norm(cross, axis=1)
    zero_area = int(np.sum(areas <= 1e-12))

    # Quantize to 1e-5 mm (10 nm) to weld identical STL triangle corners deterministically
    flat = tris.reshape(-1, 3)
    q = np.round(flat * 1e5).astype(np.int64)
    # Pack 3x int64 rows via structured view for fast exact unique
    q_view = np.ascontiguousarray(q).view(np.dtype((np.void, q.dtype.itemsize * 3))).ravel()
    _, first_idx, inv = np.unique(q_view, return_index=True, return_inverse=True)
    n_verts = int(len(first_idx))
    faces = inv.reshape(-1, 3)
    degen_idx = int(np.sum((faces[:, 0] == faces[:, 1]) |
                           (faces[:, 1] == faces[:, 2]) |
                           (faces[:, 2] == faces[:, 0])))
    mesh_finite = (zero_area == 0 and degen_idx == 0)

    # Exact directed & undirected half-edge topology
    a = np.concatenate([faces[:, 0], faces[:, 1], faces[:, 2]]).astype(np.int64)
    b = np.concatenate([faces[:, 1], faces[:, 2], faces[:, 0]]).astype(np.int64)
    n_v64 = np.int64(n_verts)
    dkey = a * n_v64 + b
    rkey = b * n_v64 + a
    lo_e = np.minimum(a, b)
    hi_e = np.maximum(a, b)
    ukey = lo_e * n_v64 + hi_e

    _, u_cnt = np.unique(ukey, return_counts=True)
    open_edges = int(np.sum(u_cnt < 2))
    non_manifold_edges = int(np.sum(u_cnt > 2))

    d_uniq, d_cnt = np.unique(dkey, return_counts=True)
    dup_directed = int(np.sum(d_cnt > 1))
    missing_reverse = int(np.sum(~np.isin(rkey, d_uniq)))

    mesh_closed = (open_edges == 0)
    mesh_manifold = (non_manifold_edges == 0)
    mesh_oriented = (dup_directed == 0 and missing_reverse == 0)

    # Exact signed volume and center of mass (shifted for floating-point precision)
    p0 = tris[0, 0]
    v0 = tris[:, 0] - p0
    v1 = tris[:, 1] - p0
    v2 = tris[:, 2] - p0
    tet6 = np.sum(np.cross(v0, v1) * v2, axis=1)
    vol6 = float(np.sum(tet6))
    volume_mm3 = vol6 / 6.0
    mesh_positive_volume = bool(math.isfinite(volume_mm3) and volume_mm3 > 0.0)
    if abs(vol6) > 1e-12:
        com = p0 + np.sum(tet6[:, None] * (v0 + v1 + v2) * 0.25, axis=0) / vol6
        com_tuple = (float(com[0]), float(com[1]), float(com[2]))
    else:
        com_tuple = None

    bmin = flat.min(axis=0)
    bmax = flat.max(axis=0)
    bbox_mm = (float(bmax[0] - bmin[0]), float(bmax[1] - bmin[1]), float(bmax[2] - bmin[2]))
    components = _count_components(n_verts, faces)

    checks = {
        "stl_present": True,
        "mesh_finite": mesh_finite,
        "mesh_closed": mesh_closed,
        "mesh_manifold": mesh_manifold,
        "mesh_oriented": mesh_oriented,
        "mesh_positive_volume": mesh_positive_volume,
        "single_component": (components == 1),
    }
    scalars = {
        "volume_mm3": float(volume_mm3),
        "bbox_mm": bbox_mm,
        "bbox_min": (float(bmin[0]), float(bmin[1]), float(bmin[2])),
        "bbox_max": (float(bmax[0]), float(bmax[1]), float(bmax[2])),
        "center_of_mass": com_tuple,
        "solids": components,
        "faces": n_tris,
        "edges": int(len(u_cnt)),
        "vertices": n_verts,
    }
    diagnostics = {
        "zero_area_facets": zero_area,
        "degenerate_index_facets": degen_idx,
        "open_edges": open_edges,
        "non_manifold_edges": non_manifold_edges,
        "duplicate_directed_edges": dup_directed,
        "missing_reverse_edges": missing_reverse,
        "components": components,
    }
    return {"checks": checks, "scalars": scalars, "diagnostics": diagnostics}


# ------------------------------------------------------------------ exact mesh probes
def _tris_intersect_open_box(tris, lo, hi, eps=1e-6):
    """Exact Separating Axis Theorem test: return subset of tris intersecting open box (lo, hi)."""
    lo_s = np.asarray(lo, dtype=np.float64) + eps
    hi_s = np.asarray(hi, dtype=np.float64) - eps
    if np.any(lo_s >= hi_s):
        return tris[:0]
    tmin = tris.min(axis=1)
    tmax = tris.max(axis=1)
    cand = (tmax[:, 0] > lo_s[0]) & (tmin[:, 0] < hi_s[0]) & \
           (tmax[:, 1] > lo_s[1]) & (tmin[:, 1] < hi_s[1]) & \
           (tmax[:, 2] > lo_s[2]) & (tmin[:, 2] < hi_s[2])
    sub = tris[cand]
    if len(sub) == 0:
        return sub

    center = 0.5 * (lo_s + hi_s)
    half = 0.5 * (hi_s - lo_s)
    v = sub - center[None, None, :]  # (M, 3, 3)
    e0 = v[:, 1] - v[:, 0]
    e1 = v[:, 2] - v[:, 1]
    e2 = v[:, 0] - v[:, 2]

    alive = np.ones(len(sub), dtype=bool)

    def _sat_axis(ax):
        # ax: (M, 3)
        nonlocal alive
        norm2 = np.sum(ax * ax, axis=1)
        valid = norm2 > 1e-24
        p0 = np.sum(v[:, 0] * ax, axis=1)
        p1 = np.sum(v[:, 1] * ax, axis=1)
        p2 = np.sum(v[:, 2] * ax, axis=1)
        pmin = np.minimum(p0, np.minimum(p1, p2))
        pmax = np.maximum(p0, np.maximum(p1, p2))
        r = half[0] * np.abs(ax[:, 0]) + half[1] * np.abs(ax[:, 1]) + half[2] * np.abs(ax[:, 2])
        sep = valid & ((pmin >= r) | (pmax <= -r))
        alive &= ~sep

    # 1. Triangle normal axis
    _sat_axis(np.cross(e0, v[:, 2] - v[:, 0]))
    # 2. 9 edge x box-axis cross products
    for e in (e0, e1, e2):
        # (1,0,0) x e = (0, -ez, ey)
        _sat_axis(np.stack([np.zeros_like(e[:, 0]), -e[:, 2], e[:, 1]], axis=1))
        # (0,1,0) x e = (ez, 0, -ex)
        _sat_axis(np.stack([e[:, 2], np.zeros_like(e[:, 0]), -e[:, 0]], axis=1))
        # (0,0,1) x e = (-ey, ex, 0)
        _sat_axis(np.stack([-e[:, 1], e[:, 0], np.zeros_like(e[:, 0])], axis=1))

    return sub[alive]


def _ray_hits(origin, direction, tris):
    """Vectorized Moller-Trumbore ray-triangle intersections (returns sorted hit distances t > 0)."""
    d = np.asarray(direction, dtype=np.float64)
    d = d / np.linalg.norm(d)
    o = np.asarray(origin, dtype=np.float64)

    # Fast conservative AABB culling along the dominant positive ray axis
    dom = int(np.argmax(np.abs(d)))
    if d[dom] > 0:
        mask = tris[:, :, dom].max(axis=1) >= o[dom] - 1e-9
    else:
        mask = tris[:, :, dom].min(axis=1) <= o[dom] + 1e-9
    sub = tris[mask]
    if len(sub) == 0:
        return np.empty(0, dtype=np.float64)

    v0 = sub[:, 0]
    e1 = sub[:, 1] - v0
    e2 = sub[:, 2] - v0
    h = np.cross(d[None, :], e2)
    a = np.sum(e1 * h, axis=1)
    ok = np.abs(a) > 1e-12
    if not np.any(ok):
        return np.empty(0, dtype=np.float64)
    v0, e1, e2, h, a = v0[ok], e1[ok], e2[ok], h[ok], a[ok]
    f = 1.0 / a
    s = o[None, :] - v0
    u = f * np.sum(s * h, axis=1)
    ok = (u >= -1e-10) & (u <= 1.0 + 1e-10)
    if not np.any(ok):
        return np.empty(0, dtype=np.float64)
    e1, e2, f, s, u = e1[ok], e2[ok], f[ok], s[ok], u[ok]
    q = np.cross(s, e1)
    v = f * np.sum(d[None, :] * q, axis=1)
    ok = (v >= -1e-10) & (u + v <= 1.0 + 1e-10)
    if not np.any(ok):
        return np.empty(0, dtype=np.float64)
    t = f[ok] * np.sum(e2[ok] * q[ok], axis=1)
    t = t[t > 1e-9]
    return np.sort(t)


def point_inside_mesh(pt, tris):
    """Exact deterministic odd-even point-in-solid test via three irrational ray directions (majority vote)."""
    dirs = (
        (0.999987, 0.00314159, 0.00412345),
        (0.0047123, 0.999979, 0.00441234),
        (0.0039123, 0.0048231, 0.999981),
    )
    votes = 0
    for d in dirs:
        hits = _ray_hits(pt, d, tris)
        # Deduplicate near-identical t (shared-edge hits)
        if len(hits) > 1:
            keep = np.concatenate([[True], np.diff(hits) > 1e-7])
            hits = hits[keep]
        if (len(hits) % 2) == 1:
            votes += 1
    return votes >= 2


def box_occupancy_mm3(tris, lo, hi, grid_n=16):
    """Occupancy volume of a closed triangle mesh inside box [lo, hi].

    Exact (0.0 or full box volume) whenever no boundary triangle pierces the open box.
    Deterministic ray-slab integration along Z when boundary faces cross the open box.
    """
    lo = np.asarray(lo, dtype=np.float64)
    hi = np.asarray(hi, dtype=np.float64)
    dims = hi - lo
    if np.any(dims <= 0.0):
        return 0.0
    region_vol = float(dims[0] * dims[1] * dims[2])

    piercing = _tris_intersect_open_box(tris, lo, hi)
    if len(piercing) == 0:
        center = 0.5 * (lo + hi)
        return region_vol if point_inside_mesh(center, tris) else 0.0

    # Boundary triangles pierce the open box -> deterministic Z-column ray-slab integration
    tmin_xy = tris[:, :, :2].min(axis=1)
    tmax_xy = tris[:, :, :2].max(axis=1)
    xy_mask = (tmax_xy[:, 0] >= lo[0]) & (tmin_xy[:, 0] <= hi[0]) & \
              (tmax_xy[:, 1] >= lo[1]) & (tmin_xy[:, 1] <= hi[1])
    sub = tris[xy_mask]
    if len(sub) == 0:
        return 0.0

    dx = dims[0] / grid_n
    dy = dims[1] / grid_n
    cell_area = dx * dy
    xs = lo[0] + (np.arange(grid_n) + 0.5) * dx + 1.37e-5 * min(dx, 1.0)
    ys = lo[1] + (np.arange(grid_n) + 0.5) * dy + 2.71e-5 * min(dy, 1.0)

    v0 = sub[:, 0]
    v1 = sub[:, 1]
    v2 = sub[:, 2]
    ax, ay = v0[:, 0], v0[:, 1]
    bx, by = v1[:, 0], v1[:, 1]
    cx, cy = v2[:, 0], v2[:, 1]
    denom = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
    valid = np.abs(denom) > 1e-14
    v0, v1, v2, ax, ay, bx, by, cx, cy, denom = (
        arr[valid] for arr in (v0, v1, v2, ax, ay, bx, by, cx, cy, denom)
    )
    inv_d = 1.0 / denom
    z0_t, z1_t, z2_t = v0[:, 2], v1[:, 2], v2[:, 2]
    sub_min_x = np.minimum(ax, np.minimum(bx, cx))
    sub_max_x = np.maximum(ax, np.maximum(bx, cx))
    sub_min_y = np.minimum(ay, np.minimum(by, cy))
    sub_max_y = np.maximum(ay, np.maximum(by, cy))

    total_vol = 0.0
    for rx in xs:
        mx = (sub_min_x <= rx) & (sub_max_x >= rx)
        if not np.any(mx):
            continue
        for ry in ys:
            m = mx & (sub_min_y <= ry) & (sub_max_y >= ry)
            if not np.any(m):
                continue
            w0 = ((by[m] - cy[m]) * (rx - cx[m]) + (cx[m] - bx[m]) * (ry - cy[m])) * inv_d[m]
            w1 = ((cy[m] - ay[m]) * (rx - cx[m]) + (ax[m] - cx[m]) * (ry - cy[m])) * inv_d[m]
            w2 = 1.0 - w0 - w1
            hit = (w0 >= 0.0) & (w1 >= 0.0) & (w2 >= 0.0)
            if not np.any(hit):
                continue
            zs = np.sort(w0[hit] * z0_t[m][hit] + w1[hit] * z1_t[m][hit] + w2[hit] * z2_t[m][hit])
            if len(zs) > 1:
                zs = zs[np.concatenate([[True], np.diff(zs) > 1e-7])]
            # Pair entry/exit intervals [z_{2k}, z_{2k+1}]
            n_pairs = len(zs) // 2
            for k in range(n_pairs):
                za = max(lo[2], float(zs[2 * k]))
                zb = min(hi[2], float(zs[2 * k + 1]))
                if zb > za:
                    total_vol += (zb - za) * cell_area

    # Because boundary triangles genuinely pierce the open box, clamp away from exact 0/full
    # so strict zero-tolerance inside/outside probes never misreport partial overlap as exact.
    eps_v = min(1e-4 * region_vol, 1e-3)
    if total_vol <= 0.0:
        return eps_v
    if total_vol >= region_vol:
        return region_vol - eps_v
    return float(total_vol)


def _slice_segments_2d(tris, axis_idx, at):
    """Exact 2D line segments where a triangle mesh intersects plane coord[axis_idx] = at."""
    other = [i for i in (0, 1, 2) if i != axis_idx]
    vals = tris[:, :, axis_idx] - at
    # Tiny deterministic plane nudge if any vertex sits literally on the slice plane
    if np.any(np.abs(vals) < 1e-9):
        vals = tris[:, :, axis_idx] - (at + 1.37e-6)
    pos = vals > 0.0
    n_pos = pos.sum(axis=1)
    straddle = (n_pos == 1) | (n_pos == 2)
    sub = tris[straddle]
    if len(sub) == 0:
        return np.empty((0, 2, 2), dtype=np.float64)
    sv = vals[straddle]
    sp = pos[straddle]

    # Identify the lone vertex on one side of the plane for each straddling triangle
    lone = np.where(n_pos[straddle] == 1, np.argmax(sp, axis=1), np.argmin(sp, axis=1))
    idx = np.arange(len(sub))
    i0 = lone
    i1 = (lone + 1) % 3
    i2 = (lone + 2) % 3

    p0 = sub[idx, i0]
    p1 = sub[idx, i1]
    p2 = sub[idx, i2]
    d0 = sv[idx, i0]
    d1 = sv[idx, i1]
    d2 = sv[idx, i2]

    t1 = d0 / (d0 - d1)
    t2 = d0 / (d0 - d2)
    q1 = p0 + t1[:, None] * (p1 - p0)
    q2 = p0 + t2[:, None] * (p2 - p0)
    segs = np.stack([q1[:, other], q2[:, other]], axis=1)  # (K, 2, 2)
    return segs


def slice_extent(path, axis, at, ring="outer"):
    """Section extent at `axis=at`, matching verify.py `_measure(..., method='slice')`."""
    axis_idx = {"x": 0, "y": 1, "z": 2}[axis]
    tris = read_stl_triangles(path)
    segs = _slice_segments_2d(tris, axis_idx, float(at))
    if len(segs) == 0:
        return None, f"empty section at {axis}={at}"

    # Group segments into connected 2D contour loops to distinguish outer vs inner ring
    pts = segs.reshape(-1, 2)
    q = np.round(pts * 1e4).astype(np.int64)
    q_view = np.ascontiguousarray(q).view(np.dtype((np.void, q.dtype.itemsize * 2))).ravel()
    _, _, inv = np.unique(q_view, return_index=True, return_inverse=True)
    edges = inv.reshape(-1, 2)
    n_v = int(inv.max()) + 1
    parent = list(range(n_v))
    for u, v in edges.tolist():
        ru = u
        while parent[ru] != ru:
            parent[ru] = parent[parent[ru]]
            ru = parent[ru]
        rv = v
        while parent[rv] != rv:
            parent[rv] = parent[parent[rv]]
            rv = parent[rv]
        if ru != rv:
            parent[rv] = ru

    loops = {}
    for seg_idx, u in enumerate(edges[:, 0].tolist()):
        ru = u
        while parent[ru] != ru:
            parent[ru] = parent[parent[ru]]
            ru = parent[ru]
        loops.setdefault(ru, []).append(segs[seg_idx])

    exts = []
    for seg_list in loops.values():
        arr = np.asarray(seg_list).reshape(-1, 2)
        exts.append(float(max(arr[:, 0].max() - arr[:, 0].min(),
                              arr[:, 1].max() - arr[:, 1].min())))
    exts.sort()
    return (exts[-1] if ring == "outer" else exts[0]), None


def count_section_spans(tris, axis, at, lo, hi, res=96):
    """Count connected 2D solid regions at plane `axis=at` inside box `[lo, hi]`."""
    axis_idx = {"x": 0, "y": 1, "z": 2}[axis]
    if at < lo[axis_idx] or at > hi[axis_idx]:
        return 0
    other = [i for i in (0, 1, 2) if i != axis_idx]
    segs = _slice_segments_2d(tris, axis_idx, float(at))
    if len(segs) == 0:
        return 0

    u0, u1 = float(lo[other[0]]), float(hi[other[0]])
    v0, v1 = float(lo[other[1]]), float(hi[other[1]])
    du = (u1 - u0) / res
    dv = (v1 - v0) / res
    us = u0 + (np.arange(res) + 0.5) * du + 1.37e-5 * min(du, 1.0)
    vs = v0 + (np.arange(res) + 0.5) * dv + 2.71e-5 * min(dv, 1.0)

    p0 = segs[:, 0]
    p1 = segs[:, 1]
    sy_lo = np.minimum(p0[:, 1], p1[:, 1])
    sy_hi = np.maximum(p0[:, 1], p1[:, 1])

    grid = np.zeros((res, res), dtype=bool)
    for j, vv in enumerate(vs):
        m = (sy_lo <= vv) & (sy_hi > vv)
        if not np.any(m):
            continue
        a = p0[m]
        b = p1[m]
        t = (vv - a[:, 1]) / (b[:, 1] - a[:, 1])
        xs = np.sort(a[:, 0] + t * (b[:, 0] - a[:, 0]))
        # Parity along each horizontal scanline
        idx = np.searchsorted(xs, us, side="right")
        grid[:, j] = (idx % 2) == 1

    # 4-connected component flood fill
    visited = np.zeros_like(grid)
    count = 0
    for i in range(res):
        for j in range(res):
            if grid[i, j] and not visited[i, j]:
                count += 1
                stack = [(i, j)]
                visited[i, j] = True
                while stack:
                    ci, cj = stack.pop()
                    for ni, nj in ((ci - 1, cj), (ci + 1, cj), (ci, cj - 1), (ci, cj + 1)):
                        if 0 <= ni < res and 0 <= nj < res and grid[ni, nj] and not visited[ni, nj]:
                            visited[ni, nj] = True
                            stack.append((ni, nj))
    return count


def _resolve_box(region, bmin, bmax):
    if not isinstance(region, dict) or region.get("shape") != "box":
        return None
    raw = (
        region.get("xmin", bmin[0]), region.get("xmax", bmax[0]),
        region.get("ymin", bmin[1]), region.get("ymax", bmax[1]),
        region.get("zmin", bmin[2]), region.get("zmax", bmax[2]),
    )
    try:
        x0, x1, y0, y1, z0, z1 = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x0, x1, y0, y1, z0, z1)):
        return None
    if x0 >= x1 or y0 >= y1 or z0 >= z1:
        return None
    return np.array([x0, y0, z0], dtype=np.float64), np.array([x1, y1, z1], dtype=np.float64)


def evaluate_mesh_probes(path, probes):
    """Return probe geometry map for probe_check.evaluate_probes() over a watertight STL."""
    geometry = {}
    if not probes or not isinstance(probes, list):
        return geometry
    if not path or not os.path.isfile(path):
        for p in probes:
            if isinstance(p, dict) and p.get("id"):
                geometry[p["id"]] = {"measured": None, "detail": "no STL to probe"}
        return geometry
    tris = read_stl_triangles(path)
    flat = tris.reshape(-1, 3)
    bmin = flat.min(axis=0)
    bmax = flat.max(axis=0)

    for probe in probes:
        if not isinstance(probe, dict):
            continue
        pid = probe.get("id")
        if not pid:
            continue
        box = _resolve_box(probe.get("region"), bmin, bmax)
        if box is None:
            geometry[pid] = {"measured": None, "detail": "region could not be built"}
            continue
        lo, hi = box
        reg_vol = float(np.prod(hi - lo))
        expect = probe.get("expect")
        if expect in ("inside", "outside"):
            occ = box_occupancy_mm3(tris, lo, hi)
            geometry[pid] = {"occupied_mm3": occ, "region_volume_mm3": reg_vol}
        elif expect == "clear":
            other = _resolve_box((probe.get("of") or {}).get("region"), bmin, bmax)
            if other is None:
                geometry[pid] = {"measured": None, "detail": "other region could not be built"}
            else:
                olo, ohi = other
                flo = np.maximum(lo, olo)
                fhi = np.minimum(hi, ohi)
                overlap = 0.0 if np.any(flo >= fhi) else box_occupancy_mm3(tris, flo, fhi)
                geometry[pid] = {"measured": overlap,
                                 "detail": "mesh volume in region intersection"}
        elif expect == "spans_axis":
            axis = probe.get("axis", "z")
            try:
                at = float(probe.get("at"))
            except (TypeError, ValueError):
                geometry[pid] = {"measured": None, "detail": "station is not numeric"}
                continue
            if axis not in ("x", "y", "z") or not math.isfinite(at):
                geometry[pid] = {"measured": None, "detail": "station or axis is invalid"}
                continue
            spans = count_section_spans(tris, axis, at, lo, hi)
            geometry[pid] = {"measured": spans,
                             "detail": "mesh section at %s=%.3f inside declared region" % (axis, at)}
        else:
            geometry[pid] = {"measured": None, "detail": "unsupported expect"}
    return geometry
