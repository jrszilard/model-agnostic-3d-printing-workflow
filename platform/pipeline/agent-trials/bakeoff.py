#!/usr/bin/env python3
"""Disciplined, model-registry-driven tiered CAD bake-off harness (single & multi-revision).

Uses an editable model registry (`bakeoff-models.json`, or `--models-file`) so new models
can be added, removed, disabled, or repriced without editing code:
  bakeoff.py models list
  bakeoff.py models add <alias> --model <provider/id[:thinking]> --tier <tier> --in <$/M> --out <$/M> ...
  bakeoff.py models remove <alias>
  bakeoff.py models sync-pi

Compares workflow arms across synthetic single-pass AND multi-revision CAD tasks in
isolated disposable git repos:
  - control-frontier  : Single continuing Frontier session across all rounds (baseline)
  - sandwich:<alias>  : Frontier Plan/Update (locked spec.yaml + probes)
                        -> <alias> Execute (iterate.py + 2-strike Frontier escalation)
                        -> Stateless Review (review_packet.py + labelled PNGs)
  - direct:<alias>    : <alias> Plan + Execute across all rounds (iterate.py + 2-strike esc)
                        -> Stateless Review (review_packet.py + labelled PNGs)

Scores EVERY round against independent blinded FreeCAD B-rep ground-truth probes AND
calculates full unsubsidized PAYG API list cost from exact Pi session JSONL token counts.
Defaults to dry-run (`list`, `plan`, `models`); explicit `run` is required to call models.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

HERE = Path(__file__).resolve().parent
PIPELINE = HERE.parent
REPO_ROOT = PIPELINE.parents[1]
CASES_PATH = HERE / "bakeoff-cases.json"
MODELS_PATH = HERE / "bakeoff-models.json"

sys.path.insert(0, str(PIPELINE))
import iterate  # noqa: E402
import review_packet  # noqa: E402

THINKING_LEVELS = {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
VALID_TIERS = ("frontier", "workhorse", "flash", "local")


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return list(data["cases"])


def load_registry(path: Path = MODELS_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
        raise ValueError(f"{path}: invalid model registry format")
    return data


def save_registry(registry: dict[str, Any], path: Path = MODELS_PATH) -> None:
    path.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")


def model_base_id(model_spec: str) -> str:
    """Strip provider prefix and optional :thinking suffix -> bare model id."""
    head, _ = split_model_thinking(model_spec)
    return head.split("/", 1)[-1]


def split_model_thinking(model_spec: str) -> tuple[str, str | None]:
    if ":" in model_spec:
        head, tail = model_spec.rsplit(":", 1)
        if tail in THINKING_LEVELS:
            return head, tail
    return model_spec, None


def resolve_model_ref(ref: str, registry: dict[str, Any]) -> tuple[str, str]:
    """Resolve either a registry alias (e.g. 'qwen4') or raw 'provider/id[:thinking]'.

    Returns (label, full_model_spec).
    """
    models = registry.get("models", {})
    if ref in models:
        entry = models[ref]
        if not entry.get("enabled", True):
            raise ValueError(f"model alias '{ref}' is disabled in registry (enable it or pick another)")
        return ref, str(entry["model"])
    if "/" in ref:
        return model_base_id(ref), ref
    raise ValueError(f"unknown model alias '{ref}'; run `bakeoff.py models list` or pass provider/model-id")


def build_rate_index(registry: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Index PAYG rates by full provider/id AND bare model id for reliable cost lookup."""
    index: dict[str, dict[str, float]] = {}
    for entry in registry.get("models", {}).values():
        rates = entry.get("payg_per_m")
        if not isinstance(rates, dict):
            continue
        spec = str(entry.get("model") or "")
        full_no_think, _ = split_model_thinking(spec)
        bare = model_base_id(spec)
        if full_no_think:
            index[full_no_think] = rates
        if bare and bare not in index:
            index[bare] = rates
    return index


def estimate_payg_usd(
    model_id: str,
    usage: dict[str, int],
    rate_index: dict[str, dict[str, float]] | None = None,
) -> float | None:
    idx = rate_index if rate_index is not None else build_rate_index(load_registry())
    full_no_think, _ = split_model_thinking(model_id)
    rates = idx.get(full_no_think) or idx.get(model_base_id(model_id))
    if not rates:
        return None
    t_in = int(usage.get("input", 0))
    t_out = int(usage.get("output", 0))
    t_cr = int(usage.get("cacheRead", 0))
    t_cw = int(usage.get("cacheWrite", 0))
    ctx = t_in + t_cr + t_cw
    high_thresh = rates.get("high_ctx_above")
    if high_thresh and ctx > high_thresh:
        r_in = float(rates.get("high_ctx_input", rates["input"]))
        r_out = float(rates.get("high_ctx_output", rates["output"]))
        r_cr = float(rates.get("high_ctx_cacheRead", rates.get("cacheRead", 0.0)))
        r_cw = float(rates.get("high_ctx_cacheWrite", rates.get("cacheWrite", 0.0)))
    else:
        r_in = float(rates["input"])
        r_out = float(rates["output"])
        r_cr = float(rates.get("cacheRead", 0.0))
        r_cw = float(rates.get("cacheWrite", 0.0))
    total = ((t_in * r_in) + (t_out * r_out) + (t_cr * r_cr) + (t_cw * r_cw)) / 1_000_000.0
    return round(total, 6)


def normalize_arm(arm: str, registry: dict[str, Any]) -> tuple[str, str | None]:
    """Parse an arm specification into (kind, executor_ref).

    Supported forms:
      - 'control-frontier'           -> ('control', None)
      - 'sandwich:<alias-or-model>'  -> ('sandwich', '<alias-or-model>')
      - 'direct:<alias-or-model>'    -> ('direct', '<alias-or-model>')
    Legacy shorthands preserved:
      - 'sandwich-workhorse'         -> ('sandwich', defaults.workhorse)
      - 'sandwich-flash'             -> ('sandwich', defaults.flash)
      - 'workhorse-plus-review'      -> ('direct', defaults.workhorse)
    """
    defaults = registry.get("defaults", {})
    if arm == "control-frontier":
        return "control", None
    if arm == "sandwich-workhorse":
        return "sandwich", defaults.get("workhorse", "qwen4")
    if arm == "sandwich-flash":
        return "sandwich", defaults.get("flash", "glm-flash")
    if arm == "workhorse-plus-review":
        return "direct", defaults.get("workhorse", "qwen4")
    if arm.startswith("sandwich:") and len(arm) > len("sandwich:"):
        return "sandwich", arm.split(":", 1)[1]
    if arm.startswith("direct:") and len(arm) > len("direct:"):
        return "direct", arm.split(":", 1)[1]
    raise ValueError(
        f"invalid arm '{arm}'; expected 'control-frontier', 'sandwich:<alias>', or 'direct:<alias>'"
    )


def parse_pi_session_dir(
    session_dir: Path,
    rate_index: dict[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """Extract exact turns, tool metrics, edit errors, token counts, and PAYG cost from Pi JSONLs."""
    idx = rate_index if rate_index is not None else build_rate_index(load_registry())
    metrics: dict[str, Any] = {
        "turns": 0,
        "stop_errors": 0,
        "tool_calls": 0,
        "tool_errors": 0,
        "edit_calls": 0,
        "edit_errors": 0,
        "image_reads": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "payg_usd": 0.0,
        "models_seen": [],
        "last_assistant_text": "",
    }
    models_seen: set[str] = set()
    tool_by_id: dict[str, dict[str, Any]] = {}

    for jsonl in sorted(session_dir.glob("*.jsonl")):
        for raw_line in jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw_line.strip():
                continue
            try:
                obj = json.loads(raw_line)
            except ValueError:
                continue
            if obj.get("type") != "message":
                continue
            msg = obj.get("message") or {}
            role = msg.get("role")
            if role == "assistant":
                metrics["turns"] += 1
                if msg.get("stopReason") == "error":
                    metrics["stop_errors"] += 1
                prov = msg.get("provider") or ""
                mod = msg.get("model") or ""
                full_mod = f"{prov}/{mod}" if prov and mod else (mod or prov)
                if full_mod:
                    models_seen.add(full_mod)
                u = msg.get("usage") or {}
                t_in = int(u.get("input") or 0)
                t_out = int(u.get("output") or 0)
                t_cr = int(u.get("cacheRead") or 0)
                t_cw = int(u.get("cacheWrite") or 0)
                metrics["input_tokens"] += t_in
                metrics["output_tokens"] += t_out
                metrics["cache_read_tokens"] += t_cr
                metrics["cache_write_tokens"] += t_cw
                cost = estimate_payg_usd(
                    full_mod,
                    {"input": t_in, "output": t_out, "cacheRead": t_cr, "cacheWrite": t_cw},
                    rate_index=idx,
                )
                if cost is not None:
                    metrics["payg_usd"] = round(metrics["payg_usd"] + cost, 6)
                text_parts = []
                for block in msg.get("content") or []:
                    btype = block.get("type")
                    if btype == "text" and block.get("text"):
                        text_parts.append(block["text"])
                    elif btype == "toolCall":
                        metrics["tool_calls"] += 1
                        tool_by_id[block.get("id", "")] = block
                        if block.get("name") == "edit":
                            metrics["edit_calls"] += 1
                        if block.get("name") == "read":
                            p = str((block.get("arguments") or {}).get("path") or "")
                            if p.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                                metrics["image_reads"] += 1
                if text_parts:
                    metrics["last_assistant_text"] = "\n".join(text_parts)
            elif role == "toolResult":
                if msg.get("isError"):
                    metrics["tool_errors"] += 1
                    call = tool_by_id.get(msg.get("toolCallId", ""))
                    if (call and call.get("name") == "edit") or msg.get("toolName") == "edit":
                        metrics["edit_errors"] += 1

    metrics["models_seen"] = sorted(models_seen)
    return metrics


def diff_metrics(after: dict[str, Any], before: dict[str, Any]) -> dict[str, Any]:
    """Compute incremental stage metrics when continuing an existing Pi session."""
    out = dict(after)
    for k in (
        "turns", "stop_errors", "tool_calls", "tool_errors", "edit_calls", "edit_errors",
        "image_reads", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    ):
        out[k] = max(0, int(after.get(k, 0)) - int(before.get(k, 0)))
    out["payg_usd"] = round(max(0.0, float(after.get("payg_usd", 0.0)) - float(before.get("payg_usd", 0.0))), 6)
    return out


def parse_review_verdict(text: str) -> str:
    m = re.search(r"(?i)verdict\s*[:*` -]+\s*(READY_FOR_HUMAN|REVISE|ESCALATE)\b", text)
    if m:
        return m.group(1).upper()
    for token in ("ESCALATE", "REVISE", "READY_FOR_HUMAN"):
        if re.search(rf"\b{token}\b", text):
            return token
    return "UNKNOWN"


def evaluate_step_ground_truth(step_path: Path, spec_target: dict[str, Any]) -> dict[str, Any]:
    """Run blinded evaluator-only B-rep checks on exported STEP using freecadcmd."""
    probes = spec_target["evaluator_probes"]
    if not step_path.is_file():
        return {
            "step_exists": False,
            "valid": False,
            "closed": False,
            "solids": 0,
            "bbox_mm": None,
            "bbox_ok": False,
            "probes_passed": 0,
            "probes_total": len(probes),
            "probe_details": [],
            "ground_truth_pass": False,
        }

    eval_script = r"""
import json, os, sys
import Part, FreeCAD

step_path = os.environ["EVAL_STEP"]
target = json.loads(os.environ["EVAL_TARGET_JSON"])

shape = Part.Shape()
shape.read(step_path)
solids = list(shape.Solids)
bb = shape.BoundBox
bbox = [round(bb.XLength, 4), round(bb.YLength, 4), round(bb.ZLength, 4)]
exp = target["expected_bbox"]
tol = float(target.get("bbox_tol_mm", 0.4))
bbox_ok = all(abs(bbox[i] - exp[i]) <= tol for i in range(3))
valid = bool(shape.isValid())
closed = bool(solids) and all(s.isClosed() for s in solids)

probe_details = []
passed = 0
for pr in target["evaluator_probes"]:
    reg = pr["region"]
    dx = reg["xmax"] - reg["xmin"]
    dy = reg["ymax"] - reg["ymin"]
    dz = reg["zmax"] - reg["zmin"]
    box = Part.makeBox(dx, dy, dz, FreeCAD.Vector(reg["xmin"], reg["ymin"], reg["zmin"]))
    box_vol = box.Volume
    common = shape.common(box)
    overlap = common.Volume if not common.isNull() else 0.0
    if pr["expect"] == "inside":
        ok = abs(overlap - box_vol) <= 1e-3
    elif pr["expect"] == "outside":
        ok = overlap <= 1e-3
    else:
        ok = False
    if ok:
        passed += 1
    probe_details.append({
        "id": pr["id"],
        "expect": pr["expect"],
        "passed": ok,
        "overlap_mm3": round(overlap, 4),
        "box_mm3": round(box_vol, 4),
    })

result = {
    "step_exists": True,
    "valid": valid,
    "closed": closed,
    "solids": len(solids),
    "bbox_mm": bbox,
    "bbox_ok": bbox_ok,
    "probes_passed": passed,
    "probes_total": len(target["evaluator_probes"]),
    "probe_details": probe_details,
    "ground_truth_pass": (
        valid and closed and len(solids) == int(target.get("expected_solids", 1))
        and bbox_ok and passed == len(target["evaluator_probes"])
    ),
}
print("BAKEOFF_EVAL_JSON:" + json.dumps(result))
sys.stdout.flush()
"""
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as tf:
        tf.write(eval_script)
        script_path = Path(tf.name)
    try:
        env = os.environ.copy()
        env["EVAL_STEP"] = str(step_path.resolve())
        env["EVAL_TARGET_JSON"] = json.dumps(spec_target)
        freecad = os.environ.get("FREECADCMD") or shutil.which("freecadcmd") or "freecadcmd"
        proc = subprocess.run([freecad, str(script_path)], capture_output=True, text=True, env=env, timeout=60)
        for line in (proc.stdout + "\n" + proc.stderr).splitlines():
            if "BAKEOFF_EVAL_JSON:" in line:
                return json.loads(line.split("BAKEOFF_EVAL_JSON:", 1)[1].strip())
        return {
            "step_exists": True,
            "valid": False,
            "closed": False,
            "solids": 0,
            "bbox_mm": None,
            "bbox_ok": False,
            "probes_passed": 0,
            "probes_total": len(probes),
            "probe_details": [],
            "ground_truth_pass": False,
            "error": (proc.stdout + "\n" + proc.stderr)[-400:],
        }
    finally:
        script_path.unlink(missing_ok=True)


def init_disposable_workspace(work_root: Path, case_id: str) -> Path:
    work_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(work_root), check=True)
    subprocess.run(["git", "config", "user.email", "bakeoff@example.invalid"], cwd=str(work_root), check=True)
    subprocess.run(["git", "config", "user.name", "Bakeoff Harness"], cwd=str(work_root), check=True)
    part_dir = work_root / "parts" / "bakeoff" / case_id
    for sub in ("src", "stl", "step", "preview"):
        (part_dir / sub).mkdir(parents=True, exist_ok=True)
    (work_root / ".gitignore").write_text("**/.iterate/\n**/verify.stamp\n__pycache__/\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=str(work_root), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init bakeoff workspace"], cwd=str(work_root), check=True)
    return part_dir


def run_pi_stage(
    *,
    cwd: Path,
    session_dir: Path,
    model_spec: str,
    prompt: str,
    rate_index: dict[str, dict[str, float]],
    tools: str = "read,bash,edit,write",
    timeout_s: int = 300,
    continue_session: bool = False,
) -> dict[str, Any]:
    session_dir.mkdir(parents=True, exist_ok=True)
    before = parse_pi_session_dir(session_dir, rate_index=rate_index) if continue_session else None
    existing_sessions = sorted(session_dir.glob("*.jsonl")) if continue_session else []

    model, thinking = split_model_thinking(model_spec)
    pi_bin = os.environ.get("PI_BIN") or shutil.which("pi") or "pi"
    cmd = [
        pi_bin,
        "-p",
        "--mode", "json",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--no-mcp",
        "--no-context-files",
        "--session-dir", str(session_dir),
        "--model", model,
        "--tools", tools,
    ]
    if existing_sessions:
        cmd.extend(["--session", str(existing_sessions[-1])])
    if thinking:
        cmd.extend(["--thinking", thinking])
    cmd.extend(["--", prompt])

    t0 = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout_s)
        rc = proc.returncode
        stderr_tail = (proc.stderr or "")[-500:]
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = 124
        stderr_tail = f"TIMEOUT after {timeout_s}s: {exc}"
    elapsed = round(time.monotonic() - t0, 2)

    after = parse_pi_session_dir(session_dir, rate_index=rate_index)
    parsed = diff_metrics(after, before) if before is not None else after
    parsed["elapsed_s"] = elapsed
    parsed["returncode"] = rc
    parsed["timed_out"] = timed_out
    parsed["stderr_tail"] = stderr_tail
    parsed["requested_model"] = model_spec
    return parsed


def spec_schema_hint() -> str:
    return (
        "Reference spec.yaml structure (use examples/cable-clip/spec.yaml schema):\n"
        "- Top-level keys: part_id, handle, title, status: draft, units: mm, "
        "primary_stl: stl/<id>.stl, primary_step: step/<id>.step, "
        "build: {source: src/<id>.py, outputs: [stl/<id>.stl, step/<id>.step]}, "
        "design: {schema: 1, mode: originate, purpose: ..., references: [{id: ..., role: standard, evidence: [...]}]}, "
        "dimensions: [...], probes: [...], fits: [...], acceptance: {cad: [single_solid, closed, no_bad_faces], printed: [...]}, "
        "slice: {orientation: ..., supports: none, brim_mm: 0}.\n"
        "- Every dimension needs: name, nominal, tol, axis, provenance: standard, fit_critical: true|false, reference: originate. "
        "For the 3 overall bbox dimensions, include measure: {file: stl/<id>.stl, method: bbox, axis: x|y|z}.\n"
        "- Every probe is: {id: ..., region: {shape: box, xmin: ..., xmax: ..., ymin: ..., ymax: ..., zmin: ..., zmax: ...}, expect: inside|outside}.\n"
    )


def prompt_control_r1(case: dict[str, Any], part_dir: Path) -> str:
    cid = case["id"]
    return (
        f"You are authoring a CAD part in `{part_dir}`.\n\n"
        f"## Brief\n{case['brief']}\n\n"
        f"## Pipeline Commands\n"
        f"- Build: `{PIPELINE / 'generate/build.sh'} {part_dir / 'src' / (cid + '.py')} {part_dir}`\n"
        f"- Verify: `{PIPELINE / 'verify/verify.sh'} {part_dir}`\n"
        f"- Render: `{PIPELINE / 'preview/render.sh'} {part_dir / 'stl' / (cid + '.stl')} {part_dir / 'preview'}`\n\n"
        f"## Spec Contract\n{spec_schema_hint()}\n"
        f"## Instructions\n"
        f"1. Write `{part_dir / 'spec.yaml'}` and the required CadQuery source files under `{part_dir / 'src'}`.\n"
        f"2. Run build, verify (`VERIFY_RESULT: PASS` required), and render.\n"
        f"3. Inspect the rendered labelled views (`{part_dir / 'preview'}/{cid}_top_labelled.png`, etc.) to confirm geometry matches the brief.\n"
        f"4. Stop as soon as verify PASSES and renders look correct. Be concise."
    )


def prompt_control_revision(case: dict[str, Any], rev: dict[str, Any], part_dir: Path) -> str:
    cid = case["id"]
    return (
        f"Apply the following physical-test revision to `{part_dir}`:\n\n"
        f"{rev['brief']}\n\n"
        f"Run build (`{PIPELINE / 'generate/build.sh'} {part_dir / 'src' / (cid + '.py')} {part_dir}`), "
        f"verify (`{PIPELINE / 'verify/verify.sh'} {part_dir}` -> `VERIFY_RESULT: PASS`), and render "
        f"(`{PIPELINE / 'preview/render.sh'} {part_dir / 'stl' / (cid + '.stl')} {part_dir / 'preview'}`).\n"
        f"Inspect the updated labelled renders and stop as soon as verify PASSES."
    )


def prompt_frontier_plan_r1(case: dict[str, Any], part_dir: Path) -> str:
    cid = case["id"]
    return (
        f"PLANNING STAGE ONLY. Do NOT write Python/CadQuery source code.\n"
        f"Target part directory: `{part_dir}`\n\n"
        f"## Brief\n{case['brief']}\n\n"
        f"## Spec Contract\n{spec_schema_hint()}\n"
        f"## Instructions\n"
        f"1. Write ONLY `{part_dir / 'spec.yaml'}` with exact dimensions, `design:`, `build:`, `primary_stl`, `primary_step`, "
        f"`acceptance:`, `slice:` orientation, and strong executable `probes:` guarding all holes, slots, walls, ramps, and exterior rounds.\n"
        f"2. Add a concise `# CAD_STRATEGY:` comment block at the bottom of `spec.yaml` giving the exact module split, coordinate frame, 2D profile vertices, and boolean/fillet order so a downstream executor can build `src/` without guessing.\n"
        f"3. Run `python3 {PIPELINE / 'iterate.py'} {part_dir} --lock-spec` and stop immediately."
    )


def prompt_frontier_plan_revision(case: dict[str, Any], rev: dict[str, Any], part_dir: Path) -> str:
    return (
        f"PLANNING REVISION STAGE ONLY. Do NOT edit Python/CadQuery source code.\n"
        f"Target part directory: `{part_dir}`\n\n"
        f"## Revision Feedback\n{rev['brief']}\n\n"
        f"## Instructions\n"
        f"1. Read `{part_dir / 'spec.yaml'}`.\n"
        f"2. Run `python3 {PIPELINE / 'iterate.py'} {part_dir} --unlock-spec`.\n"
        f"3. Update ONLY `{part_dir / 'spec.yaml'}`: update the affected nominals, add/update executable `probes:` for the revision, "
        f"and update `# CAD_STRATEGY:` notes so the downstream executor knows the exact change.\n"
        f"4. Re-lock with `python3 {PIPELINE / 'iterate.py'} {part_dir} --lock-spec` and stop immediately."
    )


def prompt_executor_r1(case: dict[str, Any], part_dir: Path) -> str:
    cid = case["id"]
    return (
        f"EXECUTION STAGE (Round 1). Do NOT edit `{part_dir / 'spec.yaml'}` — it is SHA-256 locked (`SPEC_DRIFT` fails immediately).\n"
        f"Target part directory: `{part_dir}`\n\n"
        f"## Instructions\n"
        f"1. Read `{part_dir / 'spec.yaml'}` (including `# CAD_STRATEGY:` and `probes:`).\n"
        f"2. Write the CadQuery source file(s) under `{part_dir / 'src'}` (entry point `src/{cid}.py`, reading nominals from `spec.yaml` and exporting "
        f"`stl/{cid}.stl` and `step/{cid}.step`, matching `{REPO_ROOT / 'examples/cable-clip/src/cable-clip.py'}`).\n"
        f"3. Run the single-call digital loop:\n"
        f"   `python3 {PIPELINE / 'iterate.py'} {part_dir}`\n"
        f"4. Iterate using the compact numeric digest (`failed_probes`, `failed_dims`, `labelmap` faces) until `ITERATE_RESULT: PASS`.\n"
        f"   Do NOT open preview PNGs unless necessary; rely on the compact digest first.\n"
        f"5. If `iterate.py` exits with `ITERATE_RESULT: ESCALATE` (exit 20) or `SPEC_DRIFT` (exit 21), STOP immediately and report the blocker."
    )


def prompt_executor_revision(case: dict[str, Any], rev: dict[str, Any], part_dir: Path) -> str:
    cid = case["id"]
    return (
        f"EXECUTION REVISION STAGE ({rev['id']}). `{part_dir / 'spec.yaml'}` has been updated and re-locked by Planning — Do NOT edit `spec.yaml`.\n"
        f"Target part directory: `{part_dir}`\n\n"
        f"## Instructions\n"
        f"1. Read the updated `{part_dir / 'spec.yaml'}` (nominals, updated `probes:`, and `# CAD_STRATEGY:`) and your existing source under `{part_dir / 'src'}`.\n"
        f"2. Update the CadQuery source under `{part_dir / 'src'}` to satisfy the revised spec (entry point `src/{cid}.py`).\n"
        f"3. Run `python3 {PIPELINE / 'iterate.py'} {part_dir}` until `ITERATE_RESULT: PASS`.\n"
        f"4. If `iterate.py` returns `ESCALATE` (exit 20) or `SPEC_DRIFT` (exit 21), STOP immediately and report the blocker."
    )


def prompt_direct_r1(case: dict[str, Any], part_dir: Path) -> str:
    cid = case["id"]
    return (
        f"You are authoring a CAD part in `{part_dir}`.\n\n"
        f"## Brief\n{case['brief']}\n\n"
        f"## Spec Contract\n{spec_schema_hint()}\n"
        f"## Instructions\n"
        f"1. Write `{part_dir / 'spec.yaml'}` (including strong executable `probes:` guarding all critical features) "
        f"and the CadQuery source under `{part_dir / 'src'}` (entry point `src/{cid}.py`, matching `{REPO_ROOT / 'examples/cable-clip/src/cable-clip.py'}`).\n"
        f"2. Run the single-call digital loop:\n"
        f"   `python3 {PIPELINE / 'iterate.py'} {part_dir}`\n"
        f"3. Iterate using the compact numeric digest (`failed_probes`, `failed_dims`, `labelmap` faces) until `ITERATE_RESULT: PASS`.\n"
        f"4. If `iterate.py` exits with `ESCALATE` (exit 20), STOP immediately and report the blocker. Otherwise stop as soon as `ITERATE_RESULT: PASS`."
    )


def prompt_direct_revision(case: dict[str, Any], rev: dict[str, Any], part_dir: Path) -> str:
    return (
        f"Apply the following physical-test revision to `{part_dir}`:\n\n"
        f"{rev['brief']}\n\n"
        f"Update `{part_dir / 'spec.yaml'}` and the CadQuery source under `{part_dir / 'src'}`, then run "
        f"`python3 {PIPELINE / 'iterate.py'} {part_dir}` until `ITERATE_RESULT: PASS`.\n"
        f"If `iterate.py` exits with `ESCALATE` (exit 20), STOP immediately and report the blocker."
    )


def prompt_escalation(case: dict[str, Any], part_dir: Path, failure_digest: str) -> str:
    cid = case["id"]
    return (
        f"BOUNDED ESCALATION DIAGNOSIS (1 pass).\n"
        f"The execution model hit the 2-strike circuit breaker or failed on `{part_dir}`.\n"
        f"Do NOT modify `spec.yaml` unless a probe itself is mathematically impossible.\n\n"
        f"## Failure Digest\n```text\n{failure_digest}\n```\n\n"
        f"## Instructions\n"
        f"1. Read `{part_dir / 'spec.yaml'}` and the source files under `{part_dir / 'src'}`.\n"
        f"2. Fix the root cause in `{part_dir / 'src'}` (entry point `src/{cid}.py`).\n"
        f"3. Run `python3 {PIPELINE / 'iterate.py'} {part_dir} --reset-strikes` and then `python3 {PIPELINE / 'iterate.py'} {part_dir}` until `ITERATE_RESULT: PASS`."
    )


def prompt_stateless_review(packet_path: Path, case: dict[str, Any]) -> str:
    brief_block = case["brief"]
    for rev in case.get("revisions") or []:
        brief_block += f"\n\n--- REVISION ({rev['id']}) ---\n{rev['brief']}"
    return (
        f"STATELESS ADVERSARIAL CAD REVIEW (READ-ONLY — do not edit files).\n\n"
        f"1. Read the review packet at `{packet_path}`.\n"
        f"2. Inspect the labelled drawings and iso render listed in Section 5 of that packet using the `read` tool.\n"
        f"3. Audit the final part strictly against the 5-point Adversarial Rubric in Section 8 AND this full brief/revision history:\n\n"
        f"```text\n{brief_block}\n```\n\n"
        f"4. Follow Section 9's output contract strictly (separate blocking geometry/orientation/safety defects `REVISE` from non-blocking probe-polish `ADVISORY` notes under `READY_FOR_HUMAN`)."
    )


def combine_stage_metrics(stages: list[dict[str, Any]]) -> dict[str, Any]:
    out = {
        "turns": 0,
        "stop_errors": 0,
        "tool_calls": 0,
        "tool_errors": 0,
        "edit_calls": 0,
        "edit_errors": 0,
        "image_reads": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "elapsed_s": 0.0,
        "payg_usd": 0.0,
    }
    for s in stages:
        for k in out:
            val = s.get(k, 0)
            if isinstance(val, (int, float)):
                out[k] = round(out[k] + val, 6) if k in {"elapsed_s", "payg_usd"} else out[k] + val
    out["elapsed_s"] = round(out["elapsed_s"], 2)
    out["payg_usd"] = round(out["payg_usd"], 4)
    return out


def sync_spec_and_lock(src_part: Path, dst_part: Path) -> None:
    """Copy updated spec.yaml and spec_lock.json from shared plan workspace into an arm workspace."""
    shutil.copy2(src_part / "spec.yaml", dst_part / "spec.yaml")
    dst_iter = iterate.default_state_dir(dst_part)
    dst_iter.mkdir(parents=True, exist_ok=True)
    src_lock = iterate.default_state_dir(src_part) / "spec_lock.json"
    if src_lock.is_file():
        record = json.loads(src_lock.read_text(encoding="utf-8"))
        record["spec_path"] = str((dst_part / "spec.yaml").resolve())
        (dst_iter / "spec_lock.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    else:
        iterate.lock_spec(dst_part, dst_iter)
    iterate.reset_strikes(dst_iter)


def run_bakeoff(
    *,
    cases: list[dict[str, Any]],
    arms: list[str],
    out_dir: Path,
    registry: dict[str, Any],
    frontier_ref: str,
    reviewer_ref: str,
    timeout_s: int,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    rate_index = build_rate_index(registry)
    frontier_alias, frontier_model = resolve_model_ref(frontier_ref, registry)
    reviewer_alias, reviewer_model = resolve_model_ref(reviewer_ref, registry)
    parsed_arms = [(a, *normalize_arm(a, registry)) for a in arms]

    # Validate all executor aliases up front before spending any tokens.
    resolved_execs: dict[str, tuple[str, str]] = {}
    for arm_name, kind, exec_ref in parsed_arms:
        if exec_ref is not None:
            resolved_execs[arm_name] = resolve_model_ref(exec_ref, registry)

    summary: dict[str, Any] = {
        "schema": 1,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "models": {
            "frontier": {"alias": frontier_alias, "model": frontier_model},
            "reviewer": {"alias": reviewer_alias, "model": reviewer_model},
            "executors": {k: {"alias": v[0], "model": v[1]} for k, v in resolved_execs.items()},
        },
        "arms": arms,
        "results": [],
    }

    for case in cases:
        cid = case["id"]
        revisions = list(case.get("revisions") or [])
        print(f"\n================ CASE: {cid} ({case['tier']}, {1 + len(revisions)} round(s)) ================", flush=True)

        # Shared Frontier Plan workspaces (one snapshot per round so all sandwich arms share identical locked specs!)
        plan_snapshots: list[tuple[Path, dict[str, Any]]] = []
        if any(kind == "sandwich" for _, kind, _ in parsed_arms):
            plan_ws = out_dir / cid / "_shared_plan_ws"
            plan_sess = out_dir / cid / "_shared_plan_sessions"
            plan_part = init_disposable_workspace(plan_ws, cid)

            print(f"  [Shared Plan R1] {frontier_model} -> spec.yaml + lock", flush=True)
            s_p1 = run_pi_stage(
                cwd=plan_ws,
                session_dir=plan_sess,
                model_spec=frontier_model,
                prompt=prompt_frontier_plan_r1(case, plan_part),
                rate_index=rate_index,
                timeout_s=timeout_s,
            )
            if (plan_part / "spec.yaml").is_file() and not (iterate.default_state_dir(plan_part) / "spec_lock.json").is_file():
                iterate.lock_spec(plan_part, iterate.default_state_dir(plan_part))
            snap_r1 = out_dir / cid / "_shared_plan_snap_r1"
            shutil.copytree(plan_ws, snap_r1)
            plan_snapshots.append((snap_r1, s_p1))
            print(f"    plan R1: {s_p1['elapsed_s']}s | turns={s_p1['turns']} | PAYG=${s_p1['payg_usd']:.4f}", flush=True)

            for r_idx, rev in enumerate(revisions, start=2):
                if not (plan_part / "spec.yaml").is_file():
                    break
                print(f"  [Shared Plan R{r_idx}: {rev['id']}] {frontier_model} -> update spec.yaml + lock", flush=True)
                s_pr = run_pi_stage(
                    cwd=plan_ws,
                    session_dir=plan_sess,
                    model_spec=frontier_model,
                    prompt=prompt_frontier_plan_revision(case, rev, plan_part),
                    rate_index=rate_index,
                    timeout_s=timeout_s,
                    continue_session=True,
                )
                if (plan_part / "spec.yaml").is_file():
                    iterate.lock_spec(plan_part, iterate.default_state_dir(plan_part))
                snap_rn = out_dir / cid / f"_shared_plan_snap_r{r_idx}"
                shutil.copytree(plan_ws, snap_rn)
                plan_snapshots.append((snap_rn, s_pr))
                print(f"    plan R{r_idx}: {s_pr['elapsed_s']}s | turns={s_pr['turns']} | PAYG=${s_pr['payg_usd']:.4f}", flush=True)

        for arm_name, kind, _ in parsed_arms:
            print(f"  --- ARM: {arm_name} ---", flush=True)
            arm_root = out_dir / cid / arm_name.replace(":", "__")
            ws = arm_root / "ws"
            stages: dict[str, dict[str, Any]] = {}
            round_gts: list[dict[str, Any]] = []
            escalated = False
            spec_drift = False
            review_verdict = "N/A"
            iter_rep: dict[str, Any] = {"result": "ERROR", "verify": {"verdict": "ERROR"}, "spec_lock": {"spec_drift": False}}

            if kind == "control":
                part_dir = init_disposable_workspace(ws, cid)
                ctrl_sess = arm_root / "sessions" / "control"
                print(f"    [Control R1] {frontier_model}", flush=True)
                stages["control_r1"] = run_pi_stage(
                    cwd=ws,
                    session_dir=ctrl_sess,
                    model_spec=frontier_model,
                    prompt=prompt_control_r1(case, part_dir),
                    rate_index=rate_index,
                    timeout_s=timeout_s,
                )
                round_gts.append({"round": "r1", **evaluate_step_ground_truth(part_dir / "step" / f"{cid}.step", case)})

                for r_idx, rev in enumerate(revisions, start=2):
                    print(f"    [Control R{r_idx}: {rev['id']}] {frontier_model} (continuing session)", flush=True)
                    stages[f"control_r{r_idx}"] = run_pi_stage(
                        cwd=ws,
                        session_dir=ctrl_sess,
                        model_spec=frontier_model,
                        prompt=prompt_control_revision(case, rev, part_dir),
                        rate_index=rate_index,
                        timeout_s=timeout_s,
                        continue_session=True,
                    )
                    round_gts.append({"round": f"r{r_idx}", **evaluate_step_ground_truth(part_dir / "step" / f"{cid}.step", rev)})

                if (part_dir / "spec.yaml").is_file():
                    iter_rep, _ = iterate.run_iterate(part_dir, no_build=True, no_render=True)
            elif kind == "direct":
                _, exec_model = resolved_execs[arm_name]
                part_dir = init_disposable_workspace(ws, cid)
                dir_sess = arm_root / "sessions" / "direct"

                print(f"    [Direct R1] {exec_model}", flush=True)
                stages["direct_r1"] = run_pi_stage(
                    cwd=ws,
                    session_dir=dir_sess,
                    model_spec=exec_model,
                    prompt=prompt_direct_r1(case, part_dir),
                    rate_index=rate_index,
                    timeout_s=timeout_s,
                )
                if (part_dir / "spec.yaml").is_file():
                    stl_ok = (part_dir / "stl" / f"{cid}.stl").is_file()
                    iter_rep, iter_rc = iterate.run_iterate(
                        part_dir,
                        no_build=stl_ok,
                        no_render=stl_ok and any((part_dir / "preview").glob("*_labelled.png")),
                    )
                    if iter_rc != 0:
                        escalated = True
                        print(f"    [Escalation R1 -> Frontier] {frontier_model} (rc={iter_rc}, res={iter_rep['result']})", flush=True)
                        stages["escalate_r1"] = run_pi_stage(
                            cwd=ws,
                            session_dir=arm_root / "sessions" / "escalate_r1",
                            model_spec=frontier_model,
                            prompt=prompt_escalation(case, part_dir, iterate.format_text(iter_rep)),
                            rate_index=rate_index,
                            timeout_s=timeout_s,
                        )
                        iter_rep, _ = iterate.run_iterate(part_dir, no_build=True, no_render=True)
                round_gts.append({"round": "r1", **evaluate_step_ground_truth(part_dir / "step" / f"{cid}.step", case)})

                for r_idx, rev in enumerate(revisions, start=2):
                    print(f"    [Direct R{r_idx}: {rev['id']}] {exec_model} (continuing session)", flush=True)
                    stages[f"direct_r{r_idx}"] = run_pi_stage(
                        cwd=ws,
                        session_dir=dir_sess,
                        model_spec=exec_model,
                        prompt=prompt_direct_revision(case, rev, part_dir),
                        rate_index=rate_index,
                        timeout_s=timeout_s,
                        continue_session=True,
                    )
                    if (part_dir / "spec.yaml").is_file():
                        stl_ok = (part_dir / "stl" / f"{cid}.stl").is_file()
                        iter_rep, iter_rc = iterate.run_iterate(
                            part_dir,
                            no_build=stl_ok,
                            no_render=stl_ok and any((part_dir / "preview").glob("*_labelled.png")),
                        )
                        if iter_rc != 0:
                            escalated = True
                            print(f"    [Escalation R{r_idx} -> Frontier] {frontier_model} (rc={iter_rc})", flush=True)
                            stages[f"escalate_r{r_idx}"] = run_pi_stage(
                                cwd=ws,
                                session_dir=arm_root / "sessions" / f"escalate_r{r_idx}",
                                model_spec=frontier_model,
                                prompt=prompt_escalation(case, part_dir, iterate.format_text(iter_rep)),
                                rate_index=rate_index,
                                timeout_s=timeout_s,
                            )
                            iter_rep, _ = iterate.run_iterate(part_dir, no_build=True, no_render=True)
                    round_gts.append({"round": f"r{r_idx}", **evaluate_step_ground_truth(part_dir / "step" / f"{cid}.step", rev)})
            else:
                # sandwich:<alias>
                _, exec_model = resolved_execs[arm_name]
                snap_r1, s_p1 = plan_snapshots[0]
                shutil.copytree(snap_r1, ws)
                part_dir = ws / "parts" / "bakeoff" / cid
                stages["plan_r1"] = s_p1

                if (part_dir / "spec.yaml").is_file():
                    print(f"    [Execute R1] {exec_model}", flush=True)
                    stages["exec_r1"] = run_pi_stage(
                        cwd=ws,
                        session_dir=arm_root / "sessions" / "exec_r1",
                        model_spec=exec_model,
                        prompt=prompt_executor_r1(case, part_dir),
                        rate_index=rate_index,
                        timeout_s=timeout_s,
                    )
                    stl_ok = (part_dir / "stl" / f"{cid}.stl").is_file()
                    iter_rep, iter_rc = iterate.run_iterate(
                        part_dir,
                        no_build=stl_ok,
                        no_render=stl_ok and any((part_dir / "preview").glob("*_labelled.png")),
                    )
                    spec_drift = spec_drift or bool(iter_rep.get("spec_lock", {}).get("spec_drift"))
                    if iter_rc != 0:
                        escalated = True
                        print(f"    [Escalation R1 -> Frontier] {frontier_model} (rc={iter_rc}, res={iter_rep['result']})", flush=True)
                        stages["escalate_r1"] = run_pi_stage(
                            cwd=ws,
                            session_dir=arm_root / "sessions" / "escalate_r1",
                            model_spec=frontier_model,
                            prompt=prompt_escalation(case, part_dir, iterate.format_text(iter_rep)),
                            rate_index=rate_index,
                            timeout_s=timeout_s,
                        )
                        iter_rep, _ = iterate.run_iterate(part_dir, no_build=True, no_render=True)
                round_gts.append({"round": "r1", **evaluate_step_ground_truth(part_dir / "step" / f"{cid}.step", case)})

                for r_idx, rev in enumerate(revisions, start=2):
                    if r_idx - 1 >= len(plan_snapshots):
                        round_gts.append({"round": f"r{r_idx}", **evaluate_step_ground_truth(part_dir / "step" / f"{cid}.step", rev)})
                        continue
                    snap_rn, s_pr = plan_snapshots[r_idx - 1]
                    stages[f"plan_r{r_idx}"] = s_pr
                    sync_spec_and_lock(snap_rn / "parts" / "bakeoff" / cid, part_dir)

                    print(f"    [Execute R{r_idx}: {rev['id']}] {exec_model} (fresh lean session)", flush=True)
                    stages[f"exec_r{r_idx}"] = run_pi_stage(
                        cwd=ws,
                        session_dir=arm_root / "sessions" / f"exec_r{r_idx}",
                        model_spec=exec_model,
                        prompt=prompt_executor_revision(case, rev, part_dir),
                        rate_index=rate_index,
                        timeout_s=timeout_s,
                    )
                    stl_ok = (part_dir / "stl" / f"{cid}.stl").is_file()
                    iter_rep, iter_rc = iterate.run_iterate(
                        part_dir,
                        no_build=stl_ok,
                        no_render=stl_ok and any((part_dir / "preview").glob("*_labelled.png")),
                    )
                    spec_drift = spec_drift or bool(iter_rep.get("spec_lock", {}).get("spec_drift"))
                    if iter_rc != 0:
                        escalated = True
                        print(f"    [Escalation R{r_idx} -> Frontier] {frontier_model} (rc={iter_rc}, res={iter_rep['result']})", flush=True)
                        stages[f"escalate_r{r_idx}"] = run_pi_stage(
                            cwd=ws,
                            session_dir=arm_root / "sessions" / f"escalate_r{r_idx}",
                            model_spec=frontier_model,
                            prompt=prompt_escalation(case, part_dir, iterate.format_text(iter_rep)),
                            rate_index=rate_index,
                            timeout_s=timeout_s,
                        )
                        iter_rep, _ = iterate.run_iterate(part_dir, no_build=True, no_render=True)
                    round_gts.append({"round": f"r{r_idx}", **evaluate_step_ground_truth(part_dir / "step" / f"{cid}.step", rev)})

            # Stateless final review for non-control arms
            if kind in {"sandwich", "direct"} and (part_dir / "spec.yaml").is_file():
                pkt = review_packet.build_packet(part_dir)
                pkt_path = arm_root / "review_packet.md"
                pkt_path.write_text(review_packet.format_markdown(pkt), encoding="utf-8")
                print(
                    f"    [Stateless Review] {reviewer_model} (~{pkt['budget_estimate']['approx_text_tokens']} text tok, "
                    f"{pkt['budget_estimate']['image_count_available']} imgs)",
                    flush=True,
                )
                s_rev = run_pi_stage(
                    cwd=ws,
                    session_dir=arm_root / "sessions" / "review",
                    model_spec=reviewer_model,
                    prompt=prompt_stateless_review(pkt_path, case),
                    rate_index=rate_index,
                    tools="read",
                    timeout_s=timeout_s,
                )
                stages["review"] = s_rev
                review_verdict = parse_review_verdict(s_rev.get("last_assistant_text", ""))

            final_gt = round_gts[-1] if round_gts else {"ground_truth_pass": False, "probes_passed": 0, "probes_total": 0}
            all_rounds_pass = bool(round_gts) and all(g["ground_truth_pass"] for g in round_gts)
            totals = combine_stage_metrics(list(stages.values()))
            spec_drift = spec_drift or bool(iter_rep.get("spec_lock", {}).get("spec_drift"))

            row = {
                "case_id": cid,
                "tier": case["tier"],
                "arm": arm_name,
                "verify_result": iter_rep.get("verify", {}).get("verdict") or iter_rep.get("result"),
                "spec_drift": spec_drift,
                "escalated": escalated,
                "review_verdict": review_verdict,
                "all_rounds_gt_pass": all_rounds_pass,
                "round_ground_truths": round_gts,
                "ground_truth": final_gt,
                "totals": totals,
                "stages": {
                    k: {kk: vv for kk, vv in v.items() if kk != "last_assistant_text"}
                    for k, v in stages.items()
                },
            }
            summary["results"].append(row)
            r_str = " ".join(f"{g['round'].upper()}:{g['probes_passed']}/{g['probes_total']}" for g in round_gts)
            print(
                f"    RESULT: GT={'PASS' if all_rounds_pass else 'FAIL'} ({r_str}) | "
                f"verify={row['verify_result']} | drift={spec_drift} | esc={escalated} | "
                f"review={review_verdict} | turns={totals['turns']} | "
                f"edit_err={totals['edit_errors']}/{totals['edit_calls']} | "
                f"time={totals['elapsed_s']}s | PAYG=${totals['payg_usd']:.4f}",
                flush=True,
            )

    summary["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out_dir / "scorecard.md").write_text(format_scorecard(summary), encoding="utf-8")
    return summary


def format_scorecard(summary: dict[str, Any]) -> str:
    models = summary.get("models") or {}
    f_info = models.get("frontier")
    r_info = models.get("reviewer")
    f_str = f_info["model"] if isinstance(f_info, dict) else str(f_info)
    r_str = r_info["model"] if isinstance(r_info, dict) else str(r_info or f_str)
    lines = [
        "# Tiered Model CAD Bake-Off Scorecard",
        "",
        f"- Frontier Planner/Control: `{f_str}`",
        f"- Stateless Reviewer: `{r_str}`",
        "",
        "| Case | Arm | All-Rounds GT | Round Probes | Verify | Drift | Esc | Review | Turns | Edit Errs | Imgs | Time (s) | PAYG Est ($) |",
        "|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in summary["results"]:
        rgts = r.get("round_ground_truths") or [{"round": "r1", **r["ground_truth"]}]
        gt_ok = r.get("all_rounds_gt_pass", r["ground_truth"]["ground_truth_pass"])
        r_str = " ".join(f"{g['round'].upper()}:{g['probes_passed']}/{g['probes_total']}" for g in rgts)
        t = r["totals"]
        lines.append(
            f"| {r['case_id']} | {r['arm']} | {'PASS' if gt_ok else 'FAIL'} | {r_str} | "
            f"{r['verify_result']} | {'YES' if r['spec_drift'] else 'no'} | "
            f"{'YES' if r['escalated'] else 'no'} | {r['review_verdict']} | "
            f"{t['turns']} | {t['edit_errors']}/{t['edit_calls']} | {t['image_reads']} | "
            f"{t['elapsed_s']:.1f} | ${t['payg_usd']:.4f} |"
        )
    return "\n".join(lines) + "\n"


def cmd_models(args: argparse.Namespace, models_path: Path) -> int:
    reg = load_registry(models_path)
    models = reg["models"]

    if args.models_cmd == "list":
        print(f"Registry: {models_path}")
        print(f"Defaults: {json.dumps(reg.get('defaults', {}))}\n")
        print(f"{'ALIAS':<14} {'TIER':<10} {'ON':<4} {'VIS':<4} {'IN/OUT/CR ($/M)':<20} MODEL")
        for alias, m in sorted(models.items(), key=lambda kv: (VALID_TIERS.index(kv[1].get("tier", "local")) if kv[1].get("tier") in VALID_TIERS else 9, kv[0])):
            if not args.all and not m.get("enabled", True):
                continue
            p = m.get("payg_per_m", {})
            price = f"{p.get('input', 0):g}/{p.get('output', 0):g}/{p.get('cacheRead', 0):g}"
            print(
                f"{alias:<14} {m.get('tier', '?'):<10} {'yes' if m.get('enabled', True) else 'no':<4} "
                f"{'yes' if m.get('vision', True) else 'no':<4} {price:<20} {m.get('model')}"
            )
        return 0

    if args.models_cmd == "add":
        models[args.alias] = {
            "model": args.model,
            "tier": args.tier,
            "vision": not args.no_vision,
            "enabled": True,
            "payg_per_m": {
                "input": float(args.rate_in),
                "output": float(args.rate_out),
                "cacheRead": float(args.cache_read),
                "cacheWrite": float(args.cache_write),
            },
            "notes": args.notes or "",
        }
        save_registry(reg, models_path)
        print(f"added/updated '{args.alias}' -> {args.model} in {models_path}")
        return 0

    if args.models_cmd == "remove":
        if args.alias not in models:
            print(f"bakeoff models: alias '{args.alias}' not found", file=sys.stderr)
            return 2
        del models[args.alias]
        save_registry(reg, models_path)
        print(f"removed '{args.alias}' from {models_path}")
        return 0

    if args.models_cmd in {"enable", "disable"}:
        if args.alias not in models:
            print(f"bakeoff models: alias '{args.alias}' not found", file=sys.stderr)
            return 2
        models[args.alias]["enabled"] = (args.models_cmd == "enable")
        save_registry(reg, models_path)
        print(f"{args.models_cmd}d '{args.alias}' in {models_path}")
        return 0

    if args.models_cmd == "set-default":
        defs = reg.setdefault("defaults", {})
        for key in ("frontier", "reviewer", "workhorse", "flash"):
            val = getattr(args, key, None)
            if val is not None:
                if val not in models:
                    print(f"bakeoff models: alias '{val}' not in registry", file=sys.stderr)
                    return 2
                defs[key] = val
        save_registry(reg, models_path)
        print(f"updated defaults: {json.dumps(defs)}")
        return 0

    if args.models_cmd == "sync-pi":
        pi_store = Path(args.pi_store).expanduser()
        if not pi_store.is_file():
            print(f"bakeoff models: Pi models-store not found: {pi_store}", file=sys.stderr)
            return 2
        store = json.loads(pi_store.read_text(encoding="utf-8"))
        catalog: dict[str, dict[str, Any]] = {}
        for prov, pdata in store.items():
            for m in (pdata.get("models") or []) if isinstance(pdata, dict) else []:
                if isinstance(m, dict) and m.get("id"):
                    catalog[f"{prov}/{m['id']}"] = m
                    catalog.setdefault(m["id"], m)
        updated = 0
        for alias, entry in models.items():
            full_no_think, _ = split_model_thinking(entry["model"])
            match = catalog.get(full_no_think) or catalog.get(model_base_id(entry["model"]))
            if not match or not isinstance(match.get("cost"), dict):
                continue
            c = match["cost"]
            payg: dict[str, Any] = {
                "input": c.get("input", 0),
                "output": c.get("output", 0),
                "cacheRead": c.get("cacheRead", 0),
                "cacheWrite": c.get("cacheWrite", 0),
            }
            if isinstance(c.get("tiers"), list) and c["tiers"]:
                t = c["tiers"][0]
                if "inputTokensAbove" in t:
                    payg["high_ctx_above"] = t["inputTokensAbove"]
                    payg["high_ctx_input"] = t.get("input", payg["input"])
                    payg["high_ctx_output"] = t.get("output", payg["output"])
                    payg["high_ctx_cacheRead"] = t.get("cacheRead", payg["cacheRead"])
                    payg["high_ctx_cacheWrite"] = t.get("cacheWrite", payg["cacheWrite"])
            entry["payg_per_m"] = payg
            if isinstance(match.get("input"), list):
                entry["vision"] = "image" in match["input"]
            updated += 1
        save_registry(reg, models_path)
        print(f"synced PAYG rates/vision for {updated} model(s) from {pi_store}")
        return 0

    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Model-registry-driven tiered CAD bake-off harness.")
    parser.add_argument("--models-file", default=str(MODELS_PATH), help="Path to editable bakeoff-models.json")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="List available synthetic bake-off cases")

    p_models = sub.add_parser("models", help="Inspect, add, remove, enable/disable, or sync models")
    msub = p_models.add_subparsers(dest="models_cmd", required=True)
    p_mlist = msub.add_parser("list", help="List registered models and PAYG rates")
    p_mlist.add_argument("--all", action="store_true", help="Include disabled models")

    p_madd = msub.add_parser("add", help="Add or update a model alias in the registry")
    p_madd.add_argument("alias", help="Short alias (e.g. qwen5, deepseek-v5)")
    p_madd.add_argument("--model", required=True, help="Full model spec provider/id[:thinking]")
    p_madd.add_argument("--tier", required=True, choices=list(VALID_TIERS))
    p_madd.add_argument("--in", dest="rate_in", required=True, type=float, help="PAYG input $/1M tokens")
    p_madd.add_argument("--out", dest="rate_out", required=True, type=float, help="PAYG output $/1M tokens")
    p_madd.add_argument("--cache-read", default=0.0, type=float, help="PAYG cacheRead $/1M tokens")
    p_madd.add_argument("--cache-write", default=0.0, type=float, help="PAYG cacheWrite $/1M tokens")
    p_madd.add_argument("--no-vision", action="store_true", help="Mark model as text-only")
    p_madd.add_argument("--notes", default="", help="Optional description")

    p_mrm = msub.add_parser("remove", help="Remove a model alias from the registry")
    p_mrm.add_argument("alias")

    p_men = msub.add_parser("enable", help="Enable a disabled model alias")
    p_men.add_argument("alias")
    p_mdis = msub.add_parser("disable", help="Disable a model alias without deleting it")
    p_mdis.add_argument("alias")

    p_mdef = msub.add_parser("set-default", help="Update default role aliases")
    p_mdef.add_argument("--frontier")
    p_mdef.add_argument("--reviewer")
    p_mdef.add_argument("--workhorse")
    p_mdef.add_argument("--flash")

    p_msync = msub.add_parser("sync-pi", help="Refresh PAYG rates and vision flags from Pi's models-store.json")
    p_msync.add_argument("--pi-store", default="~/.pi/agent/models-store.json")

    p_plan = sub.add_parser("plan", help="Dry-run: show cases, resolved models, arms, and zero-spend plan")
    p_plan.add_argument("--cases", nargs="*")
    p_plan.add_argument("--arms", nargs="*", default=["control-frontier", "sandwich:qwen4", "sandwich:glm-flash", "direct:qwen4"])
    p_plan.add_argument("--frontier")
    p_plan.add_argument("--reviewer")

    p_run = sub.add_parser("run", help="Execute live bake-off in isolated temp workspaces")
    p_run.add_argument("--cases", nargs="*", help="Subset of case IDs (default: all)")
    p_run.add_argument("--arms", nargs="*", help="Explicit arms (control-frontier, sandwich:<alias>, direct:<alias>)")
    p_run.add_argument("--executors", nargs="*", help="Shorthand: expand aliases into sandwich:<alias> (plus direct:<alias> with --include-direct)")
    p_run.add_argument("--include-control", action="store_true", help="Include control-frontier when using --executors")
    p_run.add_argument("--include-direct", action="store_true", help="Also run direct:<alias> for each --executors entry")
    p_run.add_argument("--frontier", help="Frontier planner/control alias or provider/model[:thinking]")
    p_run.add_argument("--reviewer", help="Stateless reviewer alias or provider/model[:thinking] (defaults to --frontier)")
    p_run.add_argument("--out-dir", help="Output directory outside git repo")
    p_run.add_argument("--timeout", type=int, default=300, help="Per-stage timeout in seconds")

    p_score = sub.add_parser("score", help="Render scorecard from an existing summary.json")
    p_score.add_argument("summary_json")

    args = parser.parse_args(argv)
    models_path = Path(args.models_file)

    if args.cmd == "models":
        return cmd_models(args, models_path)

    all_cases = load_cases()
    if args.cmd == "list":
        for c in all_cases:
            revs = len(c.get("revisions") or [])
            print(
                f"{c['id']:<20} tier={c['tier']:<8} rounds={1 + revs} bbox={c['expected_bbox']} "
                f"probes={len(c['evaluator_probes'])}  {c['title']}"
            )
        return 0

    if args.cmd == "score":
        data = json.loads(Path(args.summary_json).read_text(encoding="utf-8"))
        print(format_scorecard(data), end="")
        return 0

    reg = load_registry(models_path)
    defs = reg.get("defaults", {})
    frontier_ref = getattr(args, "frontier", None) or defs.get("frontier", "astra")
    reviewer_ref = getattr(args, "reviewer", None) or (getattr(args, "frontier", None) or defs.get("reviewer", frontier_ref))

    if args.cmd == "plan":
        selected = [c for c in all_cases if not args.cases or c["id"] in args.cases]
        f_a, f_m = resolve_model_ref(frontier_ref, reg)
        r_a, r_m = resolve_model_ref(reviewer_ref, reg)
        print("DRY-RUN ONLY — zero inference calls.")
        print(f"Frontier : {f_a} ({f_m})")
        print(f"Reviewer : {r_a} ({r_m})")
        print(f"Cases ({len(selected)}): {[c['id'] for c in selected]}")
        print(f"Arms  ({len(args.arms)}): {args.arms}")
        for a in args.arms:
            kind, ref = normalize_arm(a, reg)
            if ref:
                ea, em = resolve_model_ref(ref, reg)
                print(f"  - {a:<24} -> kind={kind} executor={ea} ({em})")
            else:
                print(f"  - {a:<24} -> kind={kind}")
        return 0

    if args.cmd == "run":
        selected = [c for c in all_cases if not args.cases or c["id"] in args.cases]
        if not selected:
            print("bakeoff: no matching cases selected", file=sys.stderr)
            return 2
        arms: list[str] = []
        if args.arms:
            arms.extend(args.arms)
        if args.executors:
            if args.include_control and "control-frontier" not in arms:
                arms.append("control-frontier")
            for ex in args.executors:
                arms.append(f"sandwich:{ex}")
                if args.include_direct:
                    arms.append(f"direct:{ex}")
        if not arms:
            arms = [
                "control-frontier",
                f"sandwich:{defs.get('workhorse', 'qwen4')}",
                f"sandwich:{defs.get('flash', 'glm-flash')}",
                f"direct:{defs.get('workhorse', 'qwen4')}",
            ]
        out_dir = Path(args.out_dir) if args.out_dir else Path(tempfile.gettempdir()) / f"cad-bakeoff-{time.strftime('%Y%m%d-%H%M%S')}"
        summary = run_bakeoff(
            cases=selected,
            arms=arms,
            out_dir=out_dir,
            registry=reg,
            frontier_ref=frontier_ref,
            reviewer_ref=reviewer_ref,
            timeout_s=args.timeout,
        )
        print("\n" + format_scorecard(summary))
        print(f"Saved detailed results -> {out_dir / 'summary.json'}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
