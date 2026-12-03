"""Pure spec checks: geometry conformance plus the independent dimension-truth gate.
No FreeCAD/geometry here — that lives in verify.py. This part is unit-tested."""

from dim_provenance import evaluate_provenance, evaluate_reference

# CAD integrity splits along the line AGENTS.md already draws: deterministic checks may BLOCK,
# sampled/heuristic ones may only WARN. These three are exact kernel facts about the B-rep —
# OCCT either reports the shape valid, its solids closed and its faces sound, or it does not.
CAD_HARD = ("step_valid", "closed", "no_bad_faces")

# Explicit opt-in geometry kind for equation/SDF-generated triangle meshes (`geometry_kind:
# implicit-mesh` in spec.yaml) that have no B-rep STEP by construction. Every check here is an
# exact topological/geometric fact over the exported STL's triangles (mesh_verify.py):
#   stl_present · mesh_finite · mesh_closed · mesh_manifold · mesh_oriented · mesh_positive_volume
# Normal parts default to `brep` and keep the strict STEP gate (no STEP -> UNPROVEN -> exit 14).
GEOMETRY_KINDS = ("brep", "implicit-mesh")
CAD_HARD_MESH = (
    "stl_present",
    "mesh_finite",
    "mesh_closed",
    "mesh_manifold",
    "mesh_oriented",
    "mesh_positive_volume",
)


def geometry_kind_of(spec):
    """Return validated geometry kind ('brep' default, or 'implicit-mesh'). Fail closed on typos."""
    raw = (spec or {}).get("geometry_kind", "brep")
    if raw is None:
        return "brep"
    if not isinstance(raw, str) or raw not in GEOMETRY_KINDS:
        raise ValueError(
            "geometry_kind must be one of %s (got %r)" % (", ".join(GEOMETRY_KINDS), raw)
        )
    return raw


# Everything else is advisory ON PURPOSE, and each for its own reason:
#   single_solid /         — a legitimate multi-part export has one solid/component per part
#   single_component         (iris-circle-jig 11, photo-calibration-corner 89).
#   manifold /             — mesh heuristics on B-rep parts. This project's hand-rolled twist-extruded
#   no_self_intersection     threads are self-intersecting by construction and print fine; see
#                            mesh_check.py's header and parts/tools/radius-gauge/README.md.
#   step_present           — three legacy parts are OpenSCAD-only and cannot export STEP at all.


def evaluate_cad(checks, geometry_kind="brep"):
    """Split raw CAD integrity checks into the blocking set and the advisory set.

    `passed` is the verdict: it depends ONLY on the hard set. `proven` is false when there is no
    primary solid to check — for `brep`, no STEP means the hard set is vacuously true, which is
    not the same as proven, and the report must say so rather than printing a bare PASS.
    For `implicit-mesh`, all six deterministic STL checks are required and blocking.
    """
    if geometry_kind not in GEOMETRY_KINDS:
        raise ValueError("unknown geometry_kind: %r" % (geometry_kind,))
    if geometry_kind == "implicit-mesh":
        hard = {k: checks[k] for k in CAD_HARD_MESH if k in checks}
        advisory = {k: v for k, v in checks.items() if k not in CAD_HARD_MESH}
        complete = len(hard) == len(CAD_HARD_MESH) and bool(checks.get("stl_present"))
        return {"hard": hard, "advisory": advisory,
                "passed": bool(complete) and all(hard.values()),
                "proven": bool(complete)}
    hard = {k: v for k, v in checks.items() if k in CAD_HARD}
    advisory = {k: v for k, v in checks.items() if k not in CAD_HARD}
    # A part with NO artifact at all — no STEP and no STL — must not pass. Before the split the
    # verdict was `all(cad.values()) if cad else False`, so an empty check set failed; after it,
    # `checks` always contains step_present, so a bare `all(hard.values())` on an empty hard set
    # returned True and a part with nothing to check acquired a green CAD verdict.
    examined = bool(hard) or "manifold" in checks
    return {"hard": hard, "advisory": advisory,
            "passed": bool(examined) and all(hard.values()), "proven": bool(hard)}


# Chosen from measurement, not taste. Across every part in both repos that has both exports,
# tessellation noise tops out at 0.0118 mm — a curved face's bbox shrinks by the sagitta when it is
# triangulated — while the smallest REAL divergence is 0.5743 mm. A ~50x gap; 0.10 mm sits between
# them with room on both sides.
STEP_STL_TOL_MM = 0.10


def bbox_divergence(step_bbox, stl_bbox, tol=STEP_STL_TOL_MM):
    """Do a part's two exports describe the same solid?

    Nothing compared them until 2026-08-22, which is how parts/vent/k1c-elbow reached
    `status: released` with its STEP 9.887 mm larger than its STL on two axes — the archival master
    does not describe the thing that was printed and fitted.
    """
    delta = tuple(abs(a - b) for a, b in zip(step_bbox, stl_bbox))
    return {"delta_mm": delta, "worst_mm": max(delta), "agree": max(delta) <= tol, "tol_mm": tol}


def check_value(nominal, tol, measured):
    """Return (passed, deviation). passed if |measured - nominal| <= tol (inclusive)."""
    deviation = measured - nominal
    return (abs(deviation) <= tol, deviation)


def evaluate(dimensions, measured):
    """Evaluate a list of spec dimensions against measured values.

    dimensions: [{name, nominal, tol}, ...]
    measured:   {name: value_or_None}  (missing/None -> SKIP, not FAIL)
    Returns conformance rows plus `provenance`. `passed` requires both measured geometry
    conformance and trusted provenance for every dimension marked fit_critical.
    """
    rows = []
    measured_count = 0
    any_fail = False
    for d in dimensions:
        name = d["name"]
        val = measured.get(name)
        # A derived/string dimension may document a requirement without a numeric tolerance
        # or machine measurement recipe. It remains a deliberate SKIP rather than crashing verify.
        tol = d.get("tol")
        row = {"name": name, "nominal": d["nominal"], "tol": tol,
               "measured": val, "deviation": None, "status": "SKIP"}
        if val is not None and tol is not None:
            measured_count += 1
            ok, dev = check_value(d["nominal"], tol, val)
            row["deviation"] = dev
            row["status"] = "PASS" if ok else "FAIL"
            any_fail = any_fail or not ok
        rows.append(row)
    provenance = evaluate_provenance(dimensions)
    reference = evaluate_reference(dimensions)
    return {"passed": not any_fail and provenance["passed"] and reference["passed"],
            "dimensions_passed": not any_fail,
            "measured_count": measured_count, "rows": rows,
            "provenance": provenance, "reference": reference}
