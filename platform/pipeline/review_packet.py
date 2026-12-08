#!/usr/bin/env python3
"""Stateless, read-only adversarial review packet builder for part or plate handoffs.

Assembles a compact (~10k-18k token), self-contained evidence packet so ANY frontier model
can audit a CAD build or print handoff in a single stateless turn without re-reading a
200k-token execution transcript.

Advisory only (per platform/AGENTS.md Rule #8): never satisfies a failed deterministic
gate, physical qualification, or human APPROVED=1. Strictly read-only.

Usage:
  python3 platform/pipeline/review_packet.py <part_or_plate_dir> [options]
    --part <dir>          Explicit part directory (optional for plates if resolvable)
    --photoref <dir>      Optional directory containing ground-truth reference photos
    --state-dir <dir>     Override iterate.py state directory for spec_lock checking
    --max-source-lines N  Bound included source code lines (default: 350)
    --json                Emit structured JSON packet
    --markdown            Emit prompt-ready Markdown packet (default)
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "verify")]

import island_check  # noqa: E402
import iterate  # noqa: E402
import next_action  # noqa: E402
import plate_inventory  # noqa: E402
from qualification_check import evaluate_part  # noqa: E402
import versions as version_ledger  # noqa: E402

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
AUTHORITY_NOTICE = (
    "Advisory review packet only; never satisfies a failed deterministic gate, "
    "physical qualification (CONFIRMED=1), or human transfer approval (APPROVED=1)."
)


def file_info(path: Path) -> dict[str, Any]:
    exists = path.is_file()
    return {
        "path": str(path),
        "exists": exists,
        "size_bytes": path.stat().st_size if exists else 0,
    }


def parse_stamp(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {}
    out: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out.setdefault(k.strip(), []).append(v.strip())
    return out


def resolve_part_from_plate(plate_dir: Path) -> Path | None:
    """Derive owning part dir from plate_geom.txt or qualification_manifest.json."""
    geom_txt = plate_dir / "plate_geom.txt"
    if geom_txt.is_file():
        for line in geom_txt.read_text(encoding="utf-8", errors="replace").splitlines():
            for token in line.split():
                if token.endswith(".stl"):
                    candidate = Path(token)
                    if not candidate.is_absolute():
                        candidate = (plate_dir / candidate).resolve()
                    for parent in [candidate.parent, *candidate.parents]:
                        if (parent / "spec.yaml").is_file():
                            return parent
    manifest = plate_dir / "qualification_manifest.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            for part_entry in data.get("parts", []):
                p = part_entry.get("part_dir") or part_entry.get("dir")
                if p and (Path(p) / "spec.yaml").is_file():
                    return Path(p).resolve()
        except (OSError, ValueError, TypeError):
            pass
    return None


def find_photoref_images(part_dir: Path, explicit_dir: Path | None, limit: int = 4) -> list[dict[str, Any]]:
    search_dirs: list[Path] = []
    if explicit_dir and explicit_dir.is_dir():
        search_dirs.append(explicit_dir.resolve())
    else:
        # Look for sibling photoref/<part-name> under repo root if present.
        for anc in part_dir.parents:
            pr = anc / "photoref" / part_dir.name
            if pr.is_dir():
                search_dirs.append(pr)
                break
    found: list[Path] = []
    for d in search_dirs:
        for p in sorted(d.rglob("*")):
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                found.append(p)
                if len(found) >= limit:
                    break
        if len(found) >= limit:
            break
    return [file_info(p) for p in found]


def _summarize_qa_file(path: Path, max_lines: int = 120) -> dict[str, Any]:
    """Extract human outcomes, checks, learning, and verbatim reports without 2000-line font hash tables."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()
    try:
        parsed = yaml.safe_load(raw)
    except Exception:
        parsed = None
    if isinstance(parsed, dict) and any(k in parsed for k in ("outcome", "reports", "objective", "learning")):
        slim: dict[str, Any] = {}
        for k in ("iteration_id", "part_id", "attempt_kind", "objective", "outcome", "learning", "reports", "attestation"):
            if k in parsed and parsed[k] is not None:
                slim[k] = parsed[k]
        # Keep brief plate/source IDs without dumping producer.record.interpreter.fonts.
        art = parsed.get("artifact")
        if isinstance(art, dict):
            slim_art = {}
            for k in ("models", "estimate", "profiles", "overrides", "support_requested"):
                if k in art and art[k] is not None:
                    slim_art[k] = art[k]
            if slim_art:
                slim["artifact_summary"] = slim_art
        dumped = yaml.safe_dump(slim, sort_keys=False, width=100)
        dumped_lines = dumped.splitlines()
        bounded = "\n".join(dumped_lines[:max_lines])
        if len(dumped_lines) > max_lines:
            bounded += f"\n... ({len(dumped_lines) - max_lines} more lines truncated)"
        has_reports = bool(parsed.get("reports")) or (
            isinstance(parsed.get("outcome"), dict) and parsed["outcome"].get("state") not in (None, "planned")
        )
        return {
            "path": str(path),
            "exists": True,
            "line_count": len(lines),
            "has_reports": has_reports,
            "content": bounded,
        }
    bounded = "\n".join(lines[:max_lines])
    if len(lines) > max_lines:
        bounded += f"\n... ({len(lines) - max_lines} more lines truncated)"
    return {
        "path": str(path),
        "exists": True,
        "line_count": len(lines),
        "has_reports": True,
        "content": bounded,
    }


def find_latest_qa(part_dir: Path) -> dict[str, Any] | None:
    qa_dir = part_dir / "qa" / "iterations"
    if not qa_dir.is_dir():
        return None
    yamls = sorted(list(qa_dir.glob("*.yaml")) + list(qa_dir.glob("*.yml")))
    if not yamls:
        return None
    latest = _summarize_qa_file(yamls[-1])
    if not latest.get("has_reports") and len(yamls) > 1:
        for older in reversed(yamls[:-1]):
            cand = _summarize_qa_file(older)
            if cand.get("has_reports"):
                latest["previous_reported"] = cand
                break
    return latest


def collect_visuals(
    part_dir: Path | None,
    plate_dir: Path | None,
    photoref_dir: Path | None,
    *,
    primary_stem: str | None = None,
) -> dict[str, Any]:
    labelled: list[dict[str, Any]] = []
    views: list[dict[str, Any]] = []
    docs_maps: list[dict[str, Any]] = []
    supports_plot: dict[str, Any] | None = None
    diff_views: list[dict[str, Any]] = []

    if part_dir and (part_dir / "preview").is_dir():
        pdir = part_dir / "preview"
        all_labelled = sorted(pdir.glob("*_labelled.png"))
        all_views = [p for p in sorted(pdir.glob("*.png")) if not p.name.endswith("_labelled.png")]
        if primary_stem:
            prefix = f"{primary_stem}_"
            cur_labelled = [p for p in all_labelled if p.name.startswith(prefix)]
            cur_views = [p for p in all_views if p.name.startswith(prefix)]
            if cur_labelled:
                all_labelled = cur_labelled
            if cur_views:
                all_views = cur_views
        labelled = [file_info(p) for p in all_labelled]
        views = [file_info(p) for p in all_views]

    if part_dir and (part_dir / "docs").is_dir():
        ddir = part_dir / "docs"
        maps = sorted(ddir.glob("*parts-map*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in maps[:2]:
            docs_maps.append(file_info(p))

    if plate_dir:
        sp = plate_dir / "supports.png"
        supports_plot = file_info(sp)
        for p in sorted(plate_dir.glob("diff_*_was_*.png")):
            diff_views.append(file_info(p))

    photorefs = find_photoref_images(part_dir, photoref_dir) if part_dir else []
    return {
        "labelled_drawings": labelled,
        "views": views,
        "parts_maps": docs_maps,
        "supports_plot": supports_plot,
        "baseline_diff_views": diff_views,
        "photoref": photorefs,
    }


def _inspect_motion_audit(spec: dict[str, Any] | None, src_raw: str | None) -> dict[str, Any]:
    comps = (spec or {}).get("components") or []
    needs_motion = bool(
        (spec or {}).get("joints")
        or (spec or {}).get("fits")
        or (isinstance(comps, list) and len(comps) > 1)
    )
    src = src_raw or ""
    uses_motion = bool(re.search(r"\b(from\s+motion\b|import\s+motion\b|motion\.(slide|must_stop|free_turn|sweep)\b)", src))
    return {
        "recommended": needs_motion,
        "detected_in_source": uses_motion,
        "note": (
            "PASS: source invokes motion.py kinematic checks."
            if uses_motion
            else (
                "ADVISORY: multi-piece / mating part has no motion.py (slide/must_stop/free_turn) check in generator — "
                "verify escape paths, lateral slide-out, rocking/tilt, and stacked-key clearance explicitly."
                if needs_motion
                else "Single static body; motion.py checks not required."
            )
        ),
    }


def build_rubric(
    spec: dict[str, Any] | None,
    spec_drift: bool,
    has_plate: bool,
    has_photoref: bool,
    has_qa: bool,
    *,
    island_warn: bool = False,
    missing_object_labels: bool = False,
    version_audit_warnings: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    mode = ((spec or {}).get("design") or {}).get("mode", "unknown")
    has_fasteners = bool((spec or {}).get("fasteners"))
    has_joints = bool((spec or {}).get("joints"))
    has_fits = bool((spec or {}).get("fits"))

    bed_extras = []
    if island_warn:
        bed_extras.append("CRITICAL: island_check flagged unanchored perimeter/overhang starts in G-code — inspect every flagged Z/XY ledge for unsupported droop before approving.")
    if missing_object_labels:
        bed_extras.append("Plate has multiple parts without --label-pieces; flag whether individual object cancellation is needed.")

    rubric = [
        {
            "id": "spec_integrity",
            "title": "Spec-Gaming & Probe Integrity",
            "check": (
                "CRITICAL: spec_lock reports SPEC_DRIFT — audit every line of the spec diff for weakened tolerances, "
                "downgraded provenance, removed probes, or loosened keepouts before approving anything."
                if spec_drift
                else "Verify declared probes actually guard the fit-critical bores, walls, and clearances (no trivial probes that a defective solid could pass)."
            ),
        },
        {
            "id": "bed_and_supports",
            "title": "Bed Stability, Overhangs & Support Access",
            "check": (
                "Inspect supports.png, island_check overhang warnings, plate orientation, and --brim 0 compliance: confirm broad flat bed contact, "
                "no unstable line/point contact, no unsupported horizontal ledges, and no supports trapped inside fit-critical bores, threads, or snap lips."
                + (" " + " ".join(bed_extras) if bed_extras else "")
                if has_plate
                else "Inspect declared slice orientation and geometry underside: verify broad flat bed contact, printable overhangs (<=45 deg or bridged/supported), and whether print orientation traps supports on fit surfaces."
            ),
        },
        {
            "id": "layer_strength",
            "title": "Layer-Direction Strength & FDM DFM",
            "check": (
                "Check whether snap arms, hooks, tabs, pins, or thin walls are oriented to shear across Z layer lines, "
                "and inspect DFM/thin-wall margins against nozzle width."
            ),
        },
        {
            "id": "assembly_clearance",
            "title": "Physical Mating, Kinematics & Escape Paths",
            "check": (
                "Verify realistic assembly clearance AND kinematic motion (entry, seated lock, lateral slide-out, rocking/tilt, and stacked-key/neighbor interference — not just static seated pose) for "
                + ", ".join(
                    x
                    for x, cond in [
                        ("declared fasteners & driver access", has_fasteners),
                        ("registry printed joints", has_joints),
                        ("declared mating fits", has_fits),
                    ]
                    if cond
                )
                if (has_fasteners or has_joints or has_fits)
                else "Check mating clearances, kinematic assembly/escape paths (slide-out, tilt, stacked interference), lead-in chamfers, and physical tool/hand access."
            ),
        },
        {
            "id": "visual_ground_truth",
            "title": f"Visual Ground-Truth Match (mode={mode})",
            "check": (
                "Compare labelled drawings against design.purpose"
                + (" AND the ground-truth photoref/ images" if has_photoref else "")
                + (" AND the latest physical QA iteration verbatim bench reports" if has_qa else "")
                + ": hunt for missing features, mirrored text/polarity, prose misreads (e.g. flat vs sloped surfaces or superseded concepts), or unintended regressions."
                + (
                    " VERSION LEDGER ADVISORY: "
                    + "; ".join(f"[{w['code']}] {w['message']}" for w in (version_audit_warnings or [])[:3])
                    if version_audit_warnings
                    else ""
                )
            ),
        },
    ]
    return rubric


def build_packet(
    target: Path,
    *,
    part_dir: Path | None = None,
    photoref_dir: Path | None = None,
    state_dir: Path | None = None,
    max_source_lines: int = 350,
) -> dict[str, Any]:
    target = target.resolve()
    if not target.is_dir():
        raise FileNotFoundError(f"target directory not found: {target}")

    na = next_action.inspect(target)
    is_plate = na.get("kind") == "plate"
    plate_dir = target if is_plate else None

    resolved_part: Path | None = None
    if part_dir is not None:
        resolved_part = part_dir.resolve()
    elif (target / "spec.yaml").is_file():
        resolved_part = target
    elif is_plate:
        resolved_part = resolve_part_from_plate(target)

    packet: dict[str, Any] = {
        "schema": 1,
        "authority": AUTHORITY_NOTICE,
        "target": str(target),
        "target_kind": na.get("kind"),
        "next_action": {
            "action": na.get("action"),
            "state": na.get("state"),
            "stop": na.get("stop"),
            "blockers": na.get("blockers", []),
            "unknown": na.get("unknown", []),
            "next": na.get("next", []),
        },
        "spec_audit": None,
        "source": None,
        "geometry": None,
        "plate": None,
        "qa_latest": None,
        "visual_artifacts": {},
        "adversarial_rubric": [],
        "response_contract": {
            "verdict_values": ["READY_FOR_HUMAN", "REVISE", "ESCALATE"],
            "rule": (
                "Separate blocking geometry/print/safety defects (REVISE) from non-blocking probe or "
                "spec-hardening suggestions (READY_FOR_HUMAN with ADVISORY notes). Cite exact face IDs "
                "(F01..), probe IDs, or exact verified disk paths for every finding. Do not rubber-stamp; "
                "if a required view/supports plot is missing or unseen, mark ESCALATE/missing-evidence."
            ),
        },
    }

    spec: dict[str, Any] | None = None
    spec_drift = False

    if resolved_part and (resolved_part / "spec.yaml").is_file():
        spec, spec_raw, spec_sha = iterate.load_spec(resolved_part)
        sdir = state_dir.resolve() if state_dir else iterate.default_state_dir(resolved_part)
        lock_status = iterate.check_spec_lock(resolved_part, sdir)
        spec_drift = bool(lock_status["spec_drift"])

        try:
            qual = evaluate_part(str(resolved_part))
            qual_summary = {
                "errors": qual.get("errors", []),
                "warnings": qual.get("warnings", []),
            }
        except Exception as exc:
            qual_summary = {"errors": [f"qualification_check error: {exc}"], "warnings": []}

        packet["spec_audit"] = {
            "part_dir": str(resolved_part),
            "part_id": spec.get("part_id"),
            "spec_path": str(resolved_part / "spec.yaml"),
            "spec_sha256": spec_sha,
            "spec_lock": lock_status,
            "qualification": qual_summary,
            "spec_yaml": spec_raw,
        }

        # Source code (bounded)
        src = iterate.resolve_build_source(resolved_part, spec)
        src_raw_full: str | None = None
        if src and src.is_file():
            src_raw_full = src.read_text(encoding="utf-8", errors="replace")
            src_lines = src_raw_full.splitlines()
            bounded_src = "\n".join(src_lines[:max_source_lines])
            truncated = len(src_lines) > max_source_lines
            if truncated:
                bounded_src += f"\n# ... ({len(src_lines) - max_source_lines} more lines truncated)"
            packet["source"] = {
                "path": str(src),
                "sha256": iterate.sha256_file(src),
                "line_count": len(src_lines),
                "truncated": truncated,
                "motion_audit": _inspect_motion_audit(spec, src_raw_full),
                "content": bounded_src,
            }

        # Geometry summary (verify.stamp + labelmap.json)
        vstamp = parse_stamp(resolved_part / "verify.stamp")
        stl = iterate.resolve_primary_stl(resolved_part, spec)
        primary_stem = stl.stem if stl else None
        labelmap = None
        if stl is not None:
            labelmap = iterate.summarize_labelmap(resolved_part / "preview" / f"{stl.stem}.labelmap.json", max_faces=12)
        packet["geometry"] = {
            "verify_stamp": {
                "exists": (resolved_part / "verify.stamp").is_file(),
                "verdict": (vstamp.get("verdict") or [None])[0],
                "step": (vstamp.get("step") or [None])[0],
                "geom": (vstamp.get("geom") or [None])[0],
                "version": (vstamp.get("version") or [None])[0],
            },
            "primary_stl": file_info(stl) if stl else None,
            "labelmap": labelmap,
        }

        packet["qa_latest"] = find_latest_qa(resolved_part)
    else:
        primary_stem = None

    island_warn = False
    missing_object_labels = False
    if plate_dir is not None:
        handoff_fields = parse_stamp(plate_dir / "handoff.txt")
        vslice_path = plate_dir / "verify_slice.txt"
        diff_txts = sorted(plate_dir.glob("diff_*.txt"))
        diff_summary = None
        if diff_txts:
            diff_summary = {
                "path": str(diff_txts[0]),
                "content": diff_txts[0].read_text(encoding="utf-8", errors="replace")[:4000],
            }
        inv_summary = None
        try:
            inv_req = plate_inventory.load(plate_dir / plate_inventory.REQUEST)
            inv_summary = {"requested": plate_inventory.counts(inv_req)}
        except Exception:
            pass

        # Overhang / island advisory telemetry (from island_check.txt or quick G-code check).
        island_summary: dict[str, Any] | None = None
        ic_txt = plate_dir / "island_check.txt"
        gcode_p = plate_dir / "plate_1.gcode"
        if ic_txt.is_file():
            raw_ic = ic_txt.read_text(encoding="utf-8", errors="replace").strip()
            island_warn = "WARN" in raw_ic
            island_summary = {"path": str(ic_txt), "passed": not island_warn, "summary": "\n".join(raw_ic.splitlines()[:10])}
        elif gcode_p.is_file():
            try:
                ic_res = island_check.check_gcode(str(gcode_p), perimeters_only=True, near_mm=1.2)
                island_warn = not ic_res["passed"]
                island_summary = {
                    "path": str(gcode_p),
                    "passed": ic_res["passed"],
                    "max_distance_mm": ic_res["max_distance_mm"],
                    "findings_count": len(ic_res["findings"]),
                    "top_findings": ic_res["findings"][:6],
                }
            except Exception:
                pass

        # Per-object cancel-label check (--label-pieces) on multi-part plates.
        obj_labels_info: dict[str, Any] | None = None
        smeta_p = plate_dir / "slice_meta.json"
        if smeta_p.is_file():
            try:
                smeta = json.loads(smeta_p.read_text(encoding="utf-8"))
                has_ol = bool(smeta.get("object_labels"))
                pparts = plate_dir / "plate_parts.txt"
                n_parts = len([ln for ln in pparts.read_text(encoding="utf-8").splitlines() if ln.strip()]) if pparts.is_file() else 0
                if inv_summary:
                    n_parts = max(n_parts, sum((inv_summary.get("requested") or {}).values()))
                missing_object_labels = n_parts > 1 and not has_ol
                obj_labels_info = {"enabled": has_ol, "piece_count": n_parts}
            except Exception:
                pass

        packet["plate"] = {
            "plate_dir": str(plate_dir),
            "handoff_txt": file_info(plate_dir / "handoff.txt"),
            "plate_3mf": file_info(plate_dir / "plate.3mf"),
            "plate_gcode": file_info(gcode_p),
            "binary_transport": (file_info(plate_dir / 'plate_1.bgcode')
                                 if handoff_fields.get('transport_file') == ['plate_1.bgcode'] else None),
            "qualification_manifest": file_info(plate_dir / "qualification_manifest.json"),
            "verify_slice": vslice_path.read_text(encoding="utf-8", errors="replace").strip() if vslice_path.is_file() else None,
            "island_check": island_summary,
            "object_labels": obj_labels_info,
            "handoff_fields": {k: (v[0] if len(v) == 1 else v) for k, v in handoff_fields.items()},
            "inventory": inv_summary,
            "geom_diff": diff_summary,
        }

    visuals = collect_visuals(resolved_part, plate_dir, photoref_dir, primary_stem=primary_stem)
    plated_geoms: list[str] = []
    if plate_dir is not None and resolved_part is not None and (plate_dir / "plate_geom.txt").is_file():
        rp_str = str(resolved_part.resolve())
        for ln in (plate_dir / "plate_geom.txt").read_text(encoding="utf-8", errors="replace").splitlines():
            parts_tok = ln.strip().split()
            if len(parts_tok) < 2 or not re.fullmatch(r"[0-9a-f]{8,64}", parts_tok[0]):
                continue
            mp = Path(parts_tok[-1])
            try:
                if not str(mp.resolve()).startswith(rp_str + "/"):
                    continue
            except OSError:
                continue
            plated_geoms.append(parts_tok[0])
    packet["version_ledger"] = version_ledger.summarize_current(resolved_part) if resolved_part else None
    packet["version_audit"] = (
        version_ledger.audit_part(resolved_part, plated_geoms=plated_geoms or None)
        if resolved_part
        else None
    )
    packet["visual_artifacts"] = visuals
    packet["adversarial_rubric"] = build_rubric(
        spec,
        spec_drift=spec_drift,
        has_plate=plate_dir is not None,
        has_photoref=bool(visuals["photoref"]),
        has_qa=packet["qa_latest"] is not None,
        island_warn=island_warn,
        missing_object_labels=missing_object_labels,
        version_audit_warnings=(packet["version_audit"] or {}).get("warnings") if packet["version_audit"] else None,
    )

    # Estimate text token size cleanly (excluding image tokens).
    rough_chars = len(json.dumps(packet))
    packet["budget_estimate"] = {
        "text_chars": rough_chars,
        "approx_text_tokens": rough_chars // 4,
        "image_count_available": (
            len(visuals["labelled_drawings"])
            + len(visuals["views"])
            + len(visuals.get("parts_maps") or [])
            + (1 if visuals["supports_plot"] and visuals["supports_plot"]["exists"] else 0)
            + len(visuals["photoref"])
        ),
    }
    return packet


def format_markdown(packet: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# Stateless Adversarial CAD Review Packet")
    lines.append("")
    lines.append(f"> **Authority:** {packet['authority']}")
    lines.append("")

    na = packet["next_action"]
    lines.append("## 1. Target & Deterministic State")
    lines.append(f"- Target: `{packet['target']}` (`kind={packet['target_kind']}`)")
    vl = packet.get("version_ledger")
    va = packet.get("version_audit")
    if vl:
        lines.append(
            f"- Version ledger: `{vl['handle']} {vl['label']}` "
            f"({vl['version_count']} version(s); `{vl['ledger_path']}`)"
            + (f" · contact sheet: `{vl['contact_sheet']}`" if vl.get("contact_sheet") else "")
        )
        for rv in vl.get("recent") or []:
            alias = f" alias=`{rv['legacy_code']}`" if rv.get("legacy_code") else ""
            lines.append(
                f"  - `{rv.get('id')}` ({rv.get('slug')}) deboss=`{rv.get('deboss')}`{alias} "
                f"[{rv.get('status')}] {rv.get('date') or ''}"
            )
    if va and va.get("warnings"):
        lines.append("- **Version ledger (ADVISORY WARN):**")
        for w in va["warnings"]:
            lines.append(f"  - `[{w['code']}]` {w['message']}")
            if w.get("fix"):
                lines.append(f"    - Fix: `{w['fix']}`")
    lines.append(f"- `next_action`: `{na['action']}` · `state={na['state']}` · `stop={na['stop']}`")
    if na["blockers"]:
        lines.append("- **Blockers:**")
        for b in na["blockers"]:
            lines.append(f"  - {b}")
    if na["unknown"]:
        lines.append("- **Unknowns:**")
        for u in na["unknown"]:
            lines.append(f"  - {u}")

    sa = packet.get("spec_audit")
    if sa:
        lines.append("")
        lines.append("## 2. Spec Audit & Anti-Gaming Lock")
        sl = sa["spec_lock"]
        if sl["spec_drift"]:
            lines.append(
                f"- **SPEC_DRIFT: TRUE** (locked `{sl['locked_sha256'][:12]}` != current `{sl['current_sha256'][:12]}`)"
            )
            lines.append("```diff")
            lines.append(sl["diff"])
            lines.append("```")
        elif sl["locked"]:
            lines.append(f"- `spec_lock`: **INTACT** (`{sl['current_sha256'][:12]}` — executor did not modify `spec.yaml`)")
        else:
            lines.append(f"- `spec_lock`: unlocked (`sha256={sa['spec_sha256'][:12]}`)")
        q = sa["qualification"]
        lines.append(f"- `qualification_check`: {len(q['errors'])} error(s), {len(q['warnings'])} warning(s)")
        for e in q["errors"][:8]:
            lines.append(f"  - ERROR: {e}")
        lines.append("")
        lines.append(f"### `spec.yaml` (`{sa['spec_path']}`)")
        lines.append("```yaml")
        lines.append(sa["spec_yaml"].rstrip())
        lines.append("```")

    geo = packet.get("geometry")
    if geo:
        lines.append("")
        lines.append("## 3. Geometry & Face Telemetry")
        vs = geo["verify_stamp"]
        lines.append(f"- `verify.stamp`: exists={vs['exists']} verdict=`{vs['verdict']}` geom=`{vs['geom']}` step=`{vs['step']}`")
        lm = geo.get("labelmap")
        if lm:
            kinds = ", ".join(f"{k}:{v}" for k, v in sorted(lm["kinds"].items()))
            lines.append(f"- `labelmap.json`: `{lm['path']}` ({lm['total_faces']} faces: {kinds})")
            for f in lm.get("top_faces", [])[:10]:
                rad = f" r={f['radius_mm']}mm" if "radius_mm" in f else ""
                lines.append(
                    f"  - `{f['id']}` {f['kind']} {f['area_mm2']}mm²{rad} centroid={f.get('centroid')} normal={f.get('normal')}"
                )

    pl = packet.get("plate")
    if pl:
        lines.append("")
        lines.append("## 4. Plate & Handoff Artifacts (Exact Disk Paths)")
        for key in ("handoff_txt", "plate_3mf", "plate_gcode", "qualification_manifest"):
            fi = pl[key]
            lines.append(f"- `{fi['path']}` (exists={fi['exists']}, {fi['size_bytes']} bytes)")
        if pl.get('binary_transport'):
            fi = pl['binary_transport']
            lines.append(f"- Selected upload: `{fi['path']}` (exists={fi['exists']}, {fi['size_bytes']} bytes)")
        lines.append(f"- `verify_slice.txt`: `{pl['verify_slice']}`")
        if pl.get("island_check"):
            ic = pl["island_check"]
            if ic.get("passed"):
                lines.append("- `island_check` (overhang/mid-air perimeters): **PASS**")
            elif "summary" in ic:
                lines.append(f"- `island_check` (**ADVISORY WARN** — `{ic['path']}`):")
                lines.append("```text")
                lines.append(ic["summary"])
                lines.append("```")
            else:
                lines.append(
                    f"- `island_check` (**ADVISORY WARN**): {ic.get('findings_count', 0)} unanchored spot(s), max `{ic.get('max_distance_mm', 0):.2f} mm`"
                )
                for row in ic.get("top_findings") or []:
                    lines.append(f"  - z={row['z']:.3f} ({row['x']:.1f},{row['y']:.1f}) nearest_below={row['distance_mm']}mm ({row['type']})")
        if pl.get("object_labels") is not None:
            ol = pl["object_labels"]
            lines.append(
                f"- `object_labels` (`--label-pieces`): enabled=`{ol['enabled']}` (pieces={ol['piece_count']})"
                + (" **WARNING: multi-piece plate without per-object cancel labels**" if (ol["piece_count"] > 1 and not ol["enabled"]) else "")
            )
        if pl.get("inventory"):
            lines.append(f"- `plate_inventory` requested: `{pl['inventory']['requested']}`")
        if pl.get("geom_diff"):
            lines.append(f"### Geometry Diff (`{pl['geom_diff']['path']}`)")
            lines.append("```text")
            lines.append(pl["geom_diff"]["content"].rstrip())
            lines.append("```")

    vis = packet["visual_artifacts"]
    lines.append("")
    lines.append("## 5. Visual Artifacts to Inspect (Exact Verified Disk Paths)")
    for label, key in (
        ("Labelled orthographic drawings", "labelled_drawings"),
        ("5-view renders", "views"),
        ("Coded parts maps", "parts_maps"),
        ("Ground-truth photoref", "photoref"),
        ("Baseline diff renders", "baseline_diff_views"),
    ):
        items = vis.get(key) or []
        if items:
            lines.append(f"- **{label}:**")
            for fi in items:
                lines.append(f"  - `{fi['path']}` (exists={fi['exists']}, {fi['size_bytes']} bytes)")
    sp = vis.get("supports_plot")
    if sp:
        lines.append(f"- **Support plot:** `{sp['path']}` (exists={sp['exists']}, {sp['size_bytes']} bytes)")

    qa = packet.get("qa_latest")
    if qa:
        lines.append("")
        lines.append(f"## 6. Physical QA Iterations (`{qa['path']}`)")
        lines.append("```yaml")
        lines.append(qa["content"].rstrip())
        lines.append("```")
        prev_qa = qa.get("previous_reported")
        if prev_qa:
            lines.append(f"### Most Recent Reported Bench Result (`{prev_qa['path']}`)")
            lines.append("```yaml")
            lines.append(prev_qa["content"].rstrip())
            lines.append("```")

    src = packet.get("source")
    if src:
        lines.append("")
        lines.append(f"## 7. Generator Source (`{src['path']}`, {src['line_count']} lines, sha256={src['sha256'][:12]})")
        ma = src.get("motion_audit")
        if ma:
            lines.append(f"- **Kinematic motion audit (`motion.py`):** {ma['note']}")
        lines.append("```python")
        lines.append(src["content"].rstrip())
        lines.append("```")

    lines.append("")
    lines.append("## 8. Adversarial Audit Rubric (Required — Hunt for Defects, Do Not Rubber-Stamp)")
    for idx, item in enumerate(packet["adversarial_rubric"], start=1):
        lines.append(f"{idx}. **{item['title']} (`{item['id']}`):** {item['check']}")

    lines.append("")
    lines.append("## 9. Required Output Format")
    lines.append("- Return a concise structured review with verdict `READY_FOR_HUMAN`, `REVISE`, or `ESCALATE`.")
    lines.append("- Use `REVISE` ONLY for blocking solid geometry, orientation/support, printability, spec-drift, or failed-gate defects.")
    lines.append("- If the exported solid and orientation match the brief and gates pass, use `READY_FOR_HUMAN` and list any optional probe-tightening ideas as `ADVISORY` (do not trigger rework solely for probe polish).")
    lines.append("- For every finding, cite the exact face ID (`F01..`), probe ID, line number, or exact disk path.")
    lines.append("- List each of the 5 rubric checks as `PASS`, `ADVISORY`, `DEFECT`, or `UNVERIFIED` (if an image was not inspected).")
    b = packet["budget_estimate"]
    lines.append("")
    lines.append(f"<!-- text_chars={b['text_chars']} approx_text_tokens={b['approx_text_tokens']} images={b['image_count_available']} -->")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a stateless adversarial review packet for a part or plate.")
    parser.add_argument("target", help="Part directory or plate directory")
    parser.add_argument("--part", help="Explicit owning part directory")
    parser.add_argument("--photoref", help="Explicit ground-truth photoref directory")
    parser.add_argument("--state-dir", help="Override iterate.py state directory for spec_lock checking")
    parser.add_argument("--max-source-lines", type=int, default=350, help="Max generator source lines to include")
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="Output structured JSON")
    fmt.add_argument("--markdown", action="store_true", help="Output prompt-ready Markdown (default)")
    args = parser.parse_args(argv)

    try:
        packet = build_packet(
            Path(args.target),
            part_dir=Path(args.part) if args.part else None,
            photoref_dir=Path(args.photoref) if args.photoref else None,
            state_dir=Path(args.state_dir) if args.state_dir else None,
            max_source_lines=max(20, args.max_source_lines),
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"review_packet: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(packet, indent=2))
    else:
        print(format_markdown(packet), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
