"""Strike-1 error-to-fix recipe lookup for lower-tier CAD workers.

Maps compact iterate.py failure signatures to <=15-line verified CadQuery fix
idioms injected before strike-2 triggers frontier escalation.
"""

from __future__ import annotations

from typing import Optional

_RECIPES: dict[str, str] = {
    "BRep_API": (
        "FIX (BRep_API: command not done):\n"
        "- A fillet/chamfer radius likely exceeds the smallest adjacent edge or\n"
        "  crosses a tangent seam. Reduce radius or apply fillet BEFORE boolean cut.\n"
        "- For shells/offsets, verify wall thickness < min local radius.\n"
        "- For lofts, keep matching vertex counts and non-coplanar wires."
    ),
    "fillet_fail": (
        "FIX (fillet_fail):\n"
        "- Select only explicit edges (e.g. `.edges('|Z')` or bbox-filtered edges)\n"
        "  instead of `.edges()` across boolean seams.\n"
        "- Apply large exterior fillets before cutting small holes/slots.\n"
        "- Keep fillet radius <= 0.45 * local wall/step height."
    ),
    "faces_gt_z": (
        "FIX (faces('>Z') datum drift):\n"
        "- Never chain features off `.faces('>Z').workplane()` after a taller boss\n"
        "  or rib was added—`>Z` shifts silently to the new tallest face.\n"
        "- Use an explicit datum plane: `cq.Workplane('XY').workplane(offset=Z_TOP)`."
    ),
    "SPEC_DRIFT": (
        "FIX (SPEC_DRIFT):\n"
        "- `spec.yaml` is locked during CAD edits; do not modify it.\n"
        "- Read locked dimensions from `spec.yaml` and adjust only `src/*.py`."
    ),
    "probe_fail": (
        "FIX (probe_fail — solid/empty box assertion failed):\n"
        "- Check coordinate origin and sign (e.g. centered vs corner-referenced).\n"
        "- For `empty_box_occupied`, extend cutting tool +0.5 mm past both faces.\n"
        "- For `solid_box_empty`, verify union actually fused the boss/rib."
    ),
    "cylinder_lost": (
        "FIX (cylinder_lost — expected bore disappeared or changed radius):\n"
        "- A later union/fillet likely filled or truncated the bore.\n"
        "- Move all through-hole/counterbore cuts to the FINAL step after unions.\n"
        "- Verify radius vs diameter (`circle(d / 2)` takes RADIUS, not diameter)."
    ),
    "missed_cut": (
        "FIX (missed_cut — boolean cut removed 0 mm3):\n"
        "- Compare `tool_bbox` against `solid_bbox` in the error message.\n"
        "- Check extrude sign (`both=True` or negative distance when cutting down)\n"
        "  and explicit `workplane(offset=...)` Z height."
    ),
    "non_manifold": (
        "FIX (non_manifold / multi-solid):\n"
        "- Ensure adjacent features overlap by >= 0.05 mm before `.union()`\n"
        "  (zero-gap touching faces produce fragile/non-manifold shells in OCCT).\n"
        "- Avoid coplanar boolean tool faces; overshoot cuts by >= 0.5 mm."
    ),
}

_ALIASES: tuple[tuple[str, str], ...] = (
    ("brep_api", "BRep_API"),
    ("command not done", "BRep_API"),
    ("fillet", "fillet_fail"),
    ("faces('>z')", "faces_gt_z"),
    ('faces(">z")', "faces_gt_z"),
    ("faces_gt_z", "faces_gt_z"),
    ("spec_drift", "SPEC_DRIFT"),
    ("probe_fail", "probe_fail"),
    ("empty_box_occupied", "probe_fail"),
    ("solid_box_empty", "probe_fail"),
    ("cylinder_lost", "cylinder_lost"),
    ("missed_cut", "missed_cut"),
    ("missedcuterror", "missed_cut"),
    ("non_manifold", "non_manifold"),
    ("multi_solid", "non_manifold"),
)


def strike1_hint(failure_signature: str, stderr_text: str = "") -> Optional[str]:
    """Return a concise <=15-line CadQuery fix recipe for a known signature."""
    sig = (failure_signature or "").strip()
    if sig in _RECIPES:
        return _RECIPES[sig]
    haystack = f"{sig}\n{stderr_text or ''}".lower()
    for needle, key in _ALIASES:
        if needle in haystack:
            return _RECIPES[key]
    return None
