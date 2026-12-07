#!/usr/bin/env python3
"""Single-call deterministic digital iteration loop with spec-lock & 2-strike circuit breaker.

Collapses `build.sh -> verify.sh -> render.sh -> labelmap summary` into one compact,
deterministic command so any model (frontier, open-weight, or local) spends 1 tool turn
instead of 4-6 turns per CAD revision while enforcing:

  1. Anti-gaming spec lock (`--lock-spec`): detects if an execution step modified spec.yaml
     (tolerances, probes, provenance, orientation) and returns SPEC_DRIFT (exit 21) + diff.
  2. Structured numeric feedback: parses verify verdict, failed dims/probes, DFM warnings,
     and STEP face telemetry (`labelmap.json`) so models can debug geometry in <40 lines
     without loading 5-8 preview PNGs on every pass.
  3. 2-strike circuit breaker: tracks consecutive failures on the same normalized error
     signature and returns ESCALATE (exit 20) so low-cost execution loops stop thrashing
     and hand a compact failure packet back for diagnosis.

Never supplies approval, physical qualification, or a gate bypass.

Exit codes:
  0  - PASS (or DEBT with no spec drift)
  1  - FAIL / ERROR (repairable, below strike limit)
  2  - usage / missing spec.yaml
  20 - ESCALATE (consecutive failures reached --max-strikes on the same signature)
  21 - SPEC_DRIFT (locked spec.yaml was modified during execution)
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
DEFAULT_MAX_STRIKES = 2

VERDICT_RE = re.compile(r"^VERIFY_RESULT:\s*(\S+)\s*$", re.MULTILINE)
GEOM_ID_RE = re.compile(r"\[geom\s+([0-9a-f]{6,16})\]")
SCALARS_RE = re.compile(
    r"volume\s+([0-9.]+)\s+mm3\s+·\s+bbox\s+([0-9.]+)\s+x\s+([0-9.]+)\s+x\s+([0-9.]+)"
    r"\s+·\s+solids\s+(\d+)\s+·\s+faces\s+(\d+)"
)
EXC_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)|OCP\.[\w.]+|BRep[\w.]*):\s*(.+)$")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def default_state_dir(part_dir: Path) -> Path:
    return part_dir / ".iterate"


def load_spec(part_dir: Path) -> tuple[dict[str, Any], str, str]:
    spec_path = part_dir / "spec.yaml"
    if not spec_path.is_file():
        raise FileNotFoundError(f"missing spec.yaml in {part_dir}")
    raw = spec_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"{spec_path}: spec.yaml must be a YAML mapping")
    return parsed, raw, sha256_bytes(raw.encode("utf-8"))


def lock_spec(part_dir: Path, state_dir: Path) -> dict[str, Any]:
    _, raw, digest = load_spec(part_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "spec_lock.json"
    record = {
        "schema": 1,
        "spec_path": str((part_dir / "spec.yaml").resolve()),
        "sha256": digest,
        "locked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "content": raw,
    }
    lock_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"locked": True, "sha256": digest, "lock_file": str(lock_path)}


def unlock_spec(state_dir: Path) -> dict[str, Any]:
    lock_path = state_dir / "spec_lock.json"
    existed = lock_path.is_file()
    if existed:
        lock_path.unlink()
    return {"locked": False, "removed": existed, "lock_file": str(lock_path)}


def check_spec_lock(part_dir: Path, state_dir: Path) -> dict[str, Any]:
    _, current_raw, current_sha = load_spec(part_dir)
    lock_path = state_dir / "spec_lock.json"
    if not lock_path.is_file():
        return {
            "locked": False,
            "spec_drift": False,
            "current_sha256": current_sha,
            "locked_sha256": None,
            "diff": "",
        }
    record = json.loads(lock_path.read_text(encoding="utf-8"))
    locked_sha = record.get("sha256")
    locked_raw = record.get("content", "")
    drift = current_sha != locked_sha
    diff_text = ""
    if drift:
        diff_lines = list(
            difflib.unified_diff(
                locked_raw.splitlines(),
                current_raw.splitlines(),
                fromfile="spec.yaml (locked)",
                tofile="spec.yaml (current)",
                lineterm="",
                n=2,
            )
        )
        diff_text = "\n".join(diff_lines[:80])
        if len(diff_lines) > 80:
            diff_text += f"\n... ({len(diff_lines) - 80} more diff lines truncated)"
    return {
        "locked": True,
        "spec_drift": drift,
        "current_sha256": current_sha,
        "locked_sha256": locked_sha,
        "locked_at": record.get("locked_at"),
        "diff": diff_text,
    }


def load_strikes(state_dir: Path) -> dict[str, Any]:
    path = state_dir / "strikes.json"
    if not path.is_file():
        return {"signature": None, "count": 0, "history": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "signature": data.get("signature"),
                "count": int(data.get("count", 0)),
                "history": list(data.get("history", [])),
            }
    except (OSError, ValueError, TypeError):
        pass
    return {"signature": None, "count": 0, "history": []}


def save_strikes(state_dir: Path, state: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "strikes.json"
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def reset_strikes(state_dir: Path) -> dict[str, Any]:
    state = {"signature": None, "count": 0, "history": []}
    save_strikes(state_dir, state)
    return state


def update_strikes(state_dir: Path, signature: str | None) -> dict[str, Any]:
    if not signature:
        return reset_strikes(state_dir)
    prev = load_strikes(state_dir)
    if prev["signature"] == signature:
        count = prev["count"] + 1
    else:
        count = 1
    history = (prev["history"] + [{"signature": signature, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}])[-10:]
    updated = {"signature": signature, "count": count, "history": history}
    save_strikes(state_dir, updated)
    return updated


def extract_build_error(output: str) -> tuple[str, list[str]]:
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    tail = lines[-15:]
    # Scan backwards for the most informative exception or OCCT failure line.
    for line in reversed(tail):
        if "BRep" in line or "StdFail" in line or "OCCT" in line:
            token = re.sub(r"[^A-Za-z0-9_.-]+", "_", line[:60]).strip("_")
            return f"build:occ:{token}", tail
        m = EXC_LINE_RE.match(line.strip())
        if m:
            exc_type = m.group(1)
            msg_head = re.sub(r"[^A-Za-z0-9_.-]+", "_", m.group(2)[:40]).strip("_")
            return f"build:{exc_type}:{msg_head}" if msg_head else f"build:{exc_type}", tail
    return "build:exit_nonzero", tail


def parse_verify_output(output: str) -> dict[str, Any]:
    verdict_match = VERDICT_RE.search(output)
    verdict = verdict_match.group(1) if verdict_match else "ERROR"

    scalars = None
    m_sc = SCALARS_RE.search(output)
    if m_sc:
        scalars = {
            "volume_mm3": float(m_sc.group(1)),
            "bbox_mm": [float(m_sc.group(2)), float(m_sc.group(3)), float(m_sc.group(4))],
            "solids": int(m_sc.group(5)),
            "faces": int(m_sc.group(6)),
        }

    failed_dims: list[str] = []
    failed_probes: list[str] = []
    failed_checks: list[str] = []
    dfm_warnings: list[str] = []

    section = "header"
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("Dimensions ("):
            section = "dims"
            continue
        elif line.startswith("Dimension provenance"):
            section = "provenance"
            continue
        elif line.startswith("Reference relationship"):
            section = "reference"
            continue
        elif line.startswith("Fasteners ("):
            section = "fasteners"
            continue
        elif line.startswith("Joints ("):
            section = "joints"
            continue
        elif line.startswith("Fit core ("):
            section = "fitcore"
            continue
        elif line.startswith("Probes ("):
            section = "probes"
            continue
        elif line.startswith("verdict recorded:"):
            section = "dfm"
            continue

        if section == "dims" and re.search(r"\bFAIL\b", line):
            failed_dims.append(line)
        elif section == "probes" and line.startswith("[FAIL]"):
            failed_probes.append(line)
        elif section in {"header", "provenance", "reference", "fasteners", "joints", "fitcore"}:
            if line.startswith("[FAIL]") or line.startswith("[fail]"):
                failed_checks.append(f"{section}: {line}")
        elif section == "dfm":
            if "WARN" in line or "FAIL" in line or line.startswith("!"):
                dfm_warnings.append(line)

    return {
        "verdict": verdict,
        "scalars": scalars,
        "failed_dims": failed_dims,
        "failed_probes": failed_probes,
        "failed_checks": failed_checks,
        "dfm_warnings": dfm_warnings[:12],
    }


def classify_verify_failure(parsed: dict[str, Any]) -> str:
    if parsed["failed_probes"]:
        m = re.match(r"\[FAIL\]\s+(\S+)", parsed["failed_probes"][0])
        pid = m.group(1) if m else "unknown"
        return f"verify:probe:{pid}"
    if parsed["failed_dims"]:
        name = parsed["failed_dims"][0].split()[0]
        return f"verify:dim:{name}"
    if parsed["failed_checks"]:
        first = re.sub(r"[^A-Za-z0-9_:.-]+", "_", parsed["failed_checks"][0][:50]).strip("_")
        return f"verify:{first}"
    return f"verify:{parsed['verdict'].lower()}"


def summarize_labelmap(labelmap_path: Path, max_faces: int = 10) -> dict[str, Any] | None:
    if not labelmap_path.is_file():
        return None
    try:
        data = json.loads(labelmap_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    faces = data.get("faces")
    if not isinstance(faces, list):
        return None
    kinds: dict[str, int] = {}
    for f in faces:
        k = str(f.get("kind", "unknown"))
        kinds[k] = kinds.get(k, 0) + 1
    labelled = [f for f in faces if f.get("labelled")]
    labelled.sort(key=lambda r: float(r.get("area_mm2") or 0.0), reverse=True)
    top_faces = []
    for f in labelled[:max_faces]:
        entry: dict[str, Any] = {
            "id": f.get("id"),
            "kind": f.get("kind"),
            "area_mm2": round(float(f.get("area_mm2") or 0.0), 2),
        }
        if f.get("radius_mm"):
            entry["radius_mm"] = round(float(f["radius_mm"]), 3)
        if f.get("centroid"):
            entry["centroid"] = [round(float(x), 2) for x in f["centroid"]]
        if f.get("normal"):
            entry["normal"] = [round(float(x), 2) for x in f["normal"]]
        top_faces.append(entry)
    return {
        "path": str(labelmap_path),
        "total_faces": len(faces),
        "labelled_faces": len(labelled),
        "kinds": kinds,
        "top_faces": top_faces,
    }


def resolve_primary_stl(part_dir: Path, spec: dict[str, Any]) -> Path | None:
    rel = spec.get("primary_stl")
    if isinstance(rel, str) and rel.strip():
        candidate = part_dir / rel.strip()
        if candidate.is_file():
            return candidate
    stl_dir = part_dir / "stl"
    if stl_dir.is_dir():
        stls = sorted(p for p in stl_dir.glob("*.stl") if "--draft-" not in p.name)
        if stls:
            return stls[0]
    return None


def resolve_build_source(part_dir: Path, spec: dict[str, Any]) -> Path | None:
    build_cfg = spec.get("build")
    if isinstance(build_cfg, dict) and isinstance(build_cfg.get("source"), str):
        p = part_dir / build_cfg["source"]
        return p
    src_dir = part_dir / "src"
    if src_dir.is_dir():
        pys = sorted(p for p in src_dir.glob("*.py") if not p.name.startswith("test_"))
        if len(pys) == 1:
            return pys[0]
    return None


def run_iterate(
    part_dir: Path,
    *,
    state_dir: Path | None = None,
    no_build: bool = False,
    no_render: bool = False,
    no_dfm: bool = False,
    max_strikes: int = DEFAULT_MAX_STRIKES,
    build_sh: Path | None = None,
    verify_sh: Path | None = None,
    render_sh: Path | None = None,
) -> tuple[dict[str, Any], int]:
    part_dir = part_dir.resolve()
    sdir = (state_dir or default_state_dir(part_dir)).resolve()
    spec, _, _ = load_spec(part_dir)

    build_cmd = build_sh or Path(os.environ.get("ITERATE_BUILD_SH") or (HERE / "generate/build.sh"))
    verify_cmd = verify_sh or Path(os.environ.get("ITERATE_VERIFY_SH") or (HERE / "verify/verify.sh"))
    render_cmd = render_sh or Path(os.environ.get("ITERATE_RENDER_SH") or (HERE / "preview/render.sh"))

    report: dict[str, Any] = {
        "schema": 1,
        "part_dir": str(part_dir),
        "part_id": spec.get("part_id"),
        "result": "ERROR",
        "authority": "digital iteration digest only; never satisfies physical qualification or human APPROVED=1",
        "spec_lock": check_spec_lock(part_dir, sdir),
        "timings_s": {},
        "build": {"status": "skipped"},
        "verify": {"status": "skipped"},
        "render": {"status": "skipped"},
        "labelmap": None,
        "strikes": {"signature": None, "count": 0, "max": max_strikes, "escalate": False},
        "failure_signature": None,
    }

    # 1. Anti-gaming spec lock check BEFORE wasting build/verify compute.
    if report["spec_lock"]["spec_drift"]:
        st = update_strikes(sdir, "spec_drift")
        report["failure_signature"] = "spec_drift"
        report["strikes"] = {
            "signature": st["signature"],
            "count": st["count"],
            "max": max_strikes,
            "escalate": True,
            "reason": "locked spec.yaml was modified during execution; revert or return to Plan to unlock",
        }
        report["result"] = "SPEC_DRIFT"
        return report, 21

    # 2. Build stage
    if not no_build:
        src = resolve_build_source(part_dir, spec)
        if src is None:
            report["build"] = {"status": "skipped", "reason": "no build.source declared or single src/*.py found"}
        elif not src.is_file():
            sig = f"build:missing_source:{src.name}"
            st = update_strikes(sdir, sig)
            esc = st["count"] >= max_strikes
            report["build"] = {"status": "fail", "source": str(src), "error": f"missing source file: {src}"}
            report["failure_signature"] = sig
            report["strikes"] = {
                "signature": st["signature"],
                "count": st["count"],
                "max": max_strikes,
                "escalate": esc,
                "reason": f"{st['count']} consecutive failures on {sig}" if esc else None,
            }
            report["result"] = "ESCALATE" if esc else "FAIL"
            return report, (20 if esc else 1)
        else:
            t0 = time.monotonic()
            proc = subprocess.run(
                [str(build_cmd), str(src), str(part_dir / "stl")],
                capture_output=True,
                text=True,
            )
            dt = round(time.monotonic() - t0, 2)
            report["timings_s"]["build"] = dt
            combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            if proc.returncode != 0:
                sig, tail = extract_build_error(combined)
                st = update_strikes(sdir, sig)
                esc = st["count"] >= max_strikes
                report["build"] = {
                    "status": "fail",
                    "source": str(src),
                    "returncode": proc.returncode,
                    "error_tail": tail,
                }
                report["failure_signature"] = sig
                report["strikes"] = {
                    "signature": st["signature"],
                    "count": st["count"],
                    "max": max_strikes,
                    "escalate": esc,
                    "reason": (
                        f"{st['count']}/{max_strikes} consecutive failures on {sig}; "
                        "stop execution loop and escalate diagnosis"
                        if esc
                        else None
                    ),
                }
                report["result"] = "ESCALATE" if esc else "FAIL"
                return report, (20 if esc else 1)
            report["build"] = {"status": "ok", "source": str(src)}

    # 3. Verify stage
    env = os.environ.copy()
    if no_dfm:
        env["DFM"] = "0"
    t0 = time.monotonic()
    vproc = subprocess.run([str(verify_cmd), str(part_dir)], capture_output=True, text=True, env=env)
    report["timings_s"]["verify"] = round(time.monotonic() - t0, 2)
    vout = (vproc.stdout or "") + ("\n" + vproc.stderr if vproc.stderr else "")
    vparsed = parse_verify_output(vout)
    vparsed["returncode"] = vproc.returncode
    report["verify"] = vparsed

    # 4. Render + Labelmap stage (run whenever primary STL exists and not --no-render)
    stl = resolve_primary_stl(part_dir, spec)
    if not no_render and stl is not None:
        preview_dir = part_dir / "preview"
        t0 = time.monotonic()
        rproc = subprocess.run([str(render_cmd), str(stl), str(preview_dir)], capture_output=True, text=True)
        report["timings_s"]["render"] = round(time.monotonic() - t0, 2)
        rout = (rproc.stdout or "") + ("\n" + rproc.stderr if rproc.stderr else "")
        geom_match = GEOM_ID_RE.search(rout)
        stem = stl.stem
        views_present = [
            str(preview_dir / name)
            for name in (
                f"{stem}_iso.png",
                f"{stem}_iso_back.png",
                f"{stem}_top.png",
                f"{stem}_front.png",
                f"{stem}_back.png",
            )
            if (preview_dir / name).is_file()
        ]
        labelled_present = [
            str(preview_dir / name)
            for name in (
                f"{stem}_top_labelled.png",
                f"{stem}_front_labelled.png",
                f"{stem}_side_labelled.png",
            )
            if (preview_dir / name).is_file()
        ]
        report["render"] = {
            "status": "ok" if rproc.returncode == 0 else "fail",
            "stl": str(stl),
            "geom_id": geom_match.group(1) if geom_match else None,
            "views": views_present,
            "labelled_drawings": labelled_present,
        }
        if rproc.returncode != 0:
            report["render"]["error_tail"] = [l for l in rout.splitlines() if l.strip()][-8:]
        report["labelmap"] = summarize_labelmap(preview_dir / f"{stem}.labelmap.json")
    elif no_render:
        report["render"] = {"status": "skipped", "reason": "--no-render"}
    else:
        report["render"] = {"status": "skipped", "reason": "no primary STL found"}

    # 5. Final verdict & strike accounting
    verdict = vparsed["verdict"]
    if verdict in {"PASS", "DEBT"} and vproc.returncode == 0:
        reset_strikes(sdir)
        report["result"] = verdict
        report["strikes"] = {"signature": None, "count": 0, "max": max_strikes, "escalate": False}
        return report, 0

    sig = classify_verify_failure(vparsed)
    st = update_strikes(sdir, sig)
    esc = st["count"] >= max_strikes
    report["failure_signature"] = sig
    report["strikes"] = {
        "signature": st["signature"],
        "count": st["count"],
        "max": max_strikes,
        "escalate": esc,
        "reason": (
            f"{st['count']}/{max_strikes} consecutive failures on {sig}; "
            "stop execution loop and escalate diagnosis"
            if esc
            else None
        ),
    }
    report["result"] = "ESCALATE" if esc else ("ERROR" if verdict == "ERROR" else "FAIL")
    if not esc:
        try:
            from feedback.worker_assist import strike1_hint
            hint = strike1_hint(sig, "\n".join(vparsed.get("failures", [])))
            if hint:
                report["strike1_hint"] = hint
        except Exception:
            pass
    return report, (20 if esc else 1)


def format_text(report: dict[str, Any]) -> str:
    lines: list[str] = []
    part_label = report.get("part_id") or Path(report["part_dir"]).name
    timings = " ".join(f"{k}={v:.2f}s" for k, v in report.get("timings_s", {}).items())
    lines.append(f"=== iterate: {part_label} ({timings or '0.00s'}) ===")

    sl = report["spec_lock"]
    if sl["spec_drift"]:
        lines.append(f"spec_lock: DRIFT DETECTED (locked {sl['locked_sha256'][:12]} != current {sl['current_sha256'][:12]})")
        if sl.get("diff"):
            lines.append(sl["diff"])
    elif sl["locked"]:
        lines.append(f"spec_lock: OK ({sl['current_sha256'][:12]})")

    b = report["build"]
    if b.get("status") == "fail":
        lines.append(f"build: FAIL ({b.get('source', '')})")
        for t in b.get("error_tail", [])[-8:]:
            lines.append(f"  {t}")
    elif b.get("status") == "ok":
        lines.append(f"build: OK ({Path(b['source']).name})")

    v = report["verify"]
    if v.get("status") != "skipped":
        sc = v.get("scalars")
        if sc:
            bb = "x".join(f"{x:.2f}" for x in sc["bbox_mm"])
            lines.append(f"verify: {v['verdict']} | vol={sc['volume_mm3']:.1f}mm3 bbox={bb} solids={sc['solids']} faces={sc['faces']}")
        else:
            lines.append(f"verify: {v['verdict']}")
        for d in v.get("failed_dims", [])[:6]:
            lines.append(f"  dim FAIL: {d}")
        for p in v.get("failed_probes", [])[:6]:
            lines.append(f"  probe: {p}")
        for c in v.get("failed_checks", [])[:6]:
            lines.append(f"  check: {c}")
        if v.get("dfm_warnings"):
            lines.append(f"dfm warnings ({len(v['dfm_warnings'])}): " + "; ".join(v["dfm_warnings"][:3]))

    r = report["render"]
    if r.get("status") == "ok":
        lines.append(
            f"render: OK [geom {r.get('geom_id') or '?'}] views={len(r.get('views', []))} "
            f"labelled={len(r.get('labelled_drawings', []))}"
        )
    elif r.get("status") == "fail":
        lines.append("render: FAIL")

    lm = report.get("labelmap")
    if lm:
        kinds_str = ", ".join(f"{k}:{v}" for k, v in sorted(lm["kinds"].items()))
        lines.append(f"labelmap: {lm['total_faces']} faces ({kinds_str}); top labelled:")
        for f in lm.get("top_faces", [])[:6]:
            rad = f" r={f['radius_mm']}" if "radius_mm" in f else ""
            c = f" c={f['centroid']}" if "centroid" in f else ""
            n = f" n={f['normal']}" if "normal" in f else ""
            lines.append(f"  {f['id']:<4} {f['kind']:<8} {f['area_mm2']:>7.1f}mm2{rad}{c}{n}")

    st = report["strikes"]
    if st["count"]:
        lines.append(f"strikes: {st['count']}/{st['max']} signature={st['signature']}")
        if st.get("escalate") and st.get("reason"):
            lines.append(f"ESCALATE: {st['reason']}")

    if report.get("strike1_hint"):
        lines.append(report["strike1_hint"])

    lines.append(f"ITERATE_RESULT: {report['result']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Single-call CAD digital iteration with spec-lock & 2-strike escalation.")
    parser.add_argument("part_dir", help="Part directory containing spec.yaml")
    parser.add_argument("--state-dir", help="Directory for spec_lock.json and strikes.json (default: <part>/.iterate)")
    parser.add_argument("--lock-spec", action="store_true", help="Lock current spec.yaml SHA-256 before execution")
    parser.add_argument("--unlock-spec", action="store_true", help="Remove spec_lock.json")
    parser.add_argument("--check-lock", action="store_true", help="Check spec_lock without building/verifying")
    parser.add_argument("--reset-strikes", action="store_true", help="Reset consecutive failure strikes to 0")
    parser.add_argument("--no-build", action="store_true", help="Skip running build.sh")
    parser.add_argument("--no-render", action="store_true", help="Skip running render.sh")
    parser.add_argument("--no-dfm", action="store_true", help="Pass DFM=0 to verify.sh")
    parser.add_argument("--max-strikes", type=int, default=DEFAULT_MAX_STRIKES, help="Consecutive same-signature failures before ESCALATE (default: 2)")
    parser.add_argument("--json", action="store_true", help="Emit JSON digest")
    args = parser.parse_args(argv)

    part_dir = Path(args.part_dir).resolve()
    sdir = Path(args.state_dir).resolve() if args.state_dir else default_state_dir(part_dir)

    try:
        if args.lock_spec:
            res = lock_spec(part_dir, sdir)
            print(json.dumps(res, indent=2) if args.json else f"spec locked: {res['sha256'][:12]} -> {res['lock_file']}")
            return 0
        if args.unlock_spec:
            res = unlock_spec(sdir)
            print(json.dumps(res, indent=2) if args.json else f"spec unlocked: removed={res['removed']}")
            return 0
        if args.check_lock:
            res = check_spec_lock(part_dir, sdir)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                status = "DRIFT" if res["spec_drift"] else ("OK" if res["locked"] else "UNLOCKED")
                print(f"spec_lock: {status} (sha256={res['current_sha256'][:12]})")
                if res["diff"]:
                    print(res["diff"])
            return 21 if res["spec_drift"] else 0
        if args.reset_strikes:
            res = reset_strikes(sdir)
            print(json.dumps(res, indent=2) if args.json else "strikes reset to 0")
            return 0

        report, rc = run_iterate(
            part_dir,
            state_dir=sdir,
            no_build=args.no_build,
            no_render=args.no_render,
            no_dfm=args.no_dfm,
            max_strikes=max(1, args.max_strikes),
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"iterate: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_text(report))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
