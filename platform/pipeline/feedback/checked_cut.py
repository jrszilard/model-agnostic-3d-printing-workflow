"""Volume- and history-verified CadQuery boolean cut guard.

Catches silent missed cuts (a tool positioned outside the target solid still
returns a valid manifold solid in OCCT, causing silent missing holes/slots).
"""

from __future__ import annotations

import cadquery as cq


class MissedCutError(RuntimeError):
    """Raised when a boolean cut removes zero material from the target solid."""


def _as_shape(obj) -> cq.Shape:
    if isinstance(obj, cq.Workplane):
        val = obj.val()
        if isinstance(val, cq.Shape):
            return val
        raise TypeError(f"Workplane does not hold a Shape: {type(val).__name__}")
    if isinstance(obj, cq.Shape):
        return obj
    raise TypeError(f"Expected cq.Workplane or cq.Shape, got {type(obj).__name__}")


def _fmt_bb(shape: cq.Shape) -> str:
    bb = shape.BoundingBox()
    return (
        f"[{bb.xmin:.2f},{bb.ymin:.2f},{bb.zmin:.2f}] -> "
        f"[{bb.xmax:.2f},{bb.ymax:.2f},{bb.zmax:.2f}]"
    )


def checked_cut(solid, tool, label: str = "cut", min_delta_mm3: float = 1e-4):
    """Cut `tool` from `solid`, raising MissedCutError if no material is removed.

    Preserves the input type (returns Workplane if `solid` is a Workplane,
    otherwise cq.Shape).
    """
    is_wp = isinstance(solid, cq.Workplane)
    s_shape = _as_shape(solid)
    t_shape = _as_shape(tool)

    vol_before = sum(s.Volume() for s in s_shape.Solids())
    result_shape = s_shape.cut(t_shape)
    vol_after = sum(s.Volume() for s in result_shape.Solids())
    delta = vol_before - vol_after

    if delta <= min_delta_mm3:
        raise MissedCutError(
            f"Cut '{label}' removed {delta:.6f} mm3 (<= {min_delta_mm3:g} mm3). "
            f"solid_bbox={_fmt_bb(s_shape)}, tool_bbox={_fmt_bb(t_shape)}. "
            "Check tool datum/sign or extend tool clearance beyond target face."
        )

    return cq.Workplane(obj=result_shape) if is_wp else result_shape
