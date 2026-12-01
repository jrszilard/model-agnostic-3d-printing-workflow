#!/usr/bin/env python3
"""Disciplined, reproducible tiered-model CAD bake-off harness.

Compares three workflow arms across synthetic CAD tasks in isolated disposable git repos:
  1. control-frontier    : Single-session Frontier (baseline: build + verify.sh + render.sh)
  2. sandwich-workhorse  : Frontier Plan (locked spec.yaml + probes)
                           -> Workhorse OSS Execute (iterate.py + 2-strike escalation)
                           -> Stateless Frontier Review (review_packet.py + labelled PNGs)
  3. sandwich-flash      : Same locked spec.yaml + probes
                           -> Economy Flash Execute (iterate.py + 2-strike escalation)
                           -> Stateless Frontier Review (review_packet.py + labelled PNGs)

Measures BOTH:
  - Objective hidden ground-truth B-rep accuracy (evaluator-only probes via freecadcmd)
  - Full unsubsidized PAYG API list cost (even when tested via flat subscriptions),
    wall-clock seconds, LLM turns, tool calls, edit-failure rate, spec_drift, escalations,
    and adversarial Frontier Reviewer verdicts.

Defaults to dry-run (`list` or `plan`); explicit `run` is required to invoke models.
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

sys.path.insert(0, str(PIPELINE))
import iterate  # noqa: E402
import review_packet  # noqa: E402

# Transparent unsubsidized PAYG API list rates ($ per 1M tokens) matching catalog list prices.
# Used to model pure PAYG economics independent of flat subscription subsidies.
PAYG_RATES_PER_M: dict[str, dict[str, float]] = {
    "gpt-6.2-astra": {"input": 8.0, "output": 40.0, "cacheRead": 0.4, "cacheWrite": 10.0},
    "gpt-6.2-sol": {"input": 2.0, "output": 10.0, "cacheRead": 0.1, "cacheWrite": 2.5},
    "claude-fable-5-2": {"input": 8.0, "output": 40.0, "cacheRead": 0.2, "cacheWrite": 10.0},
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0},
    "gemini-4-argon": {"input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 0.0},
    "kimi-k3.1-pro": {"input": 2.0, "output": 10.0, "cacheRead": 0.2, "cacheWrite": 2.0},
    "qwen4-max": {"input": 1.5, "output": 4.5, "cacheRead": 0.075, "cacheWrite": 1.875},
    "deepseek-v4-pro": {"input": 0.66, "output": 1.98, "cacheRead": 0.022, "cacheWrite": 0.0},
    "glm-5.3": {"input": 1.4, "output": 4.4, "cacheRead": 0.26, "cacheWrite": 0.0},
    "glm-5.3-flash": {"input": 0.15, "output": 0.5, "cacheRead": 0.03, "cacheWrite": 0.0},
    "deepseek-v4.1-flash": {"input": 0.15, "output": 0.6, "cacheRead": 0.003, "cacheWrite": 0.0},
    "qwen3.8-flash": {"input": 0.15, "output": 0.47, "cacheRead": 0.016, "cacheWrite": 0.2},
    "gpt-6-luna": {"input": 0.10, "output": 0.5, "cacheRead": 0.01, "cacheWrite": 0.125},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.5, "cacheRead": 0.01, "cacheWrite": 0.125},
}

DEFAULT_ARMS = ("control-frontier", "sandwich-workhorse", "sandwich-flash", "workhorse-plus-review")


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return list(data["cases"])


def model_base_id(model_spec: str) -> str:
    """Strip provider prefix and optional :thinking suffix -> bare model id."""
    s = model_spec.split("/", 1)[-1]
    return s.split(":", 1)[0]


def split_model_thinking(model_spec: str) -> tuple[str, str | None]:
    if ":" in model_spec:
        # Handle provider/id:thinking (avoid splitting ollama tags when no slash)
        head, tail = model_spec.rsplit(":", 1)
        if tail in {"off", "minimal", "low", "medium", "high", "xhigh", "max"}:
            return head, tail
    return model_spec, None


def estimate_payg_usd(model_id: str, usage: dict[str, int]) -> float | None:
    rates = PAYG_RATES_PER_M.get(model_base_id(model_id))
    if not rates:
        return None
    total = (
        (usage.get("input", 0) * rates["input"])
        + (usage.get("output", 0) * rates["output"])
        + (usage.get("cacheRead", 0) * rates["cacheRead"])
        + (usage.get("cacheWrite", 0) * rates["cacheWrite"])
    ) / 1_000_000.0
    return round(total, 6)


def parse_pi_session_dir(session_dir: Path) -> dict[str, Any]:
    """Extract exact turns, tool metrics, edit errors, token counts, and PAYG cost from Pi JSONLs."""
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


def parse_review_verdict(text: str) -> str:
    for token in ("ESCALATE", "REVISE", "READY_FOR_HUMAN"):
        if re.search(rf"\b{token}\b", text):
            # Prefer explicit verdict line if present
            m = re.search(r"(?i)verdict\s*[:*` -]+\s*(READY_FOR_HUMAN|REVISE|ESCALATE)\b", text)
            if m:
                return m.group(1).upper()
            return token
    return "UNKNOWN"


def evaluate_step_ground_truth(step_path: Path, case: dict[str, Any]) -> dict[str, Any]:
    """Run blinded evaluator-only B-rep checks on exported STEP using freecadcmd."""
    if not step_path.is_file():
        return {
            "step_exists": False,
            "valid": False,
            "closed": False,
            "solids": 0,
            "bbox_mm": None,
            "bbox_ok": False,
            "probes_passed": 0,
            "probes_total": len(case["evaluator_probes"]),
            "probe_details": [],
            "ground_truth_pass": False,
        }

    eval_script = r"""
import json, os, sys
import Part, FreeCAD

step_path = os.environ["EVAL_STEP"]
case = json.loads(os.environ["EVAL_CASE_JSON"])

shape = Part.Shape()
shape.read(step_path)
solids = list(shape.Solids)
bb = shape.BoundBox
bbox = [round(bb.XLength, 4), round(bb.YLength, 4), round(bb.ZLength, 4)]
exp = case["expected_bbox"]
tol = float(case.get("bbox_tol_mm", 0.4))
bbox_ok = all(abs(bbox[i] - exp[i]) <= tol for i in range(3))
valid = bool(shape.isValid())
closed = bool(solids) and all(s.isClosed() for s in solids)

probe_details = []
passed = 0
for pr in case["evaluator_probes"]:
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
    "probes_total": len(case["evaluator_probes"]),
    "probe_details": probe_details,
    "ground_truth_pass": (
        valid and closed and len(solids) == int(case.get("expected_solids", 1))
        and bbox_ok and passed == len(case["evaluator_probes"])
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
        env["EVAL_CASE_JSON"] = json.dumps(case)
        freecad = os.environ.get("FREECADCMD") or shutil.which("freecadcmd") or "freecadcmd"
        proc = subprocess.run([freecad, str(script_path)], capture_output=True, text=True, env=env, timeout=60)
        for line in (proc.stdout + "\n" + proc.stderr).splitlines():
            if "BAKEOFF_EVAL_JSON:" in line:
                payload = line.split("BAKEOFF_EVAL_JSON:", 1)[1].strip()
                return json.loads(payload)
        return {
            "step_exists": True,
            "valid": False,
            "closed": False,
            "solids": 0,
            "bbox_mm": None,
            "bbox_ok": False,
            "probes_passed": 0,
            "probes_total": len(case["evaluator_probes"]),
            "probe_details": [],
            "ground_truth_pass": False,
            "error": (proc.stdout + "\n" + proc.stderr)[-400:],
        }
    finally:
        script_path.unlink(missing_ok=True)


def init_disposable_workspace(work_root: Path, case_id: str) -> Path:
    """Create a fresh disposable git checkout with a minimal part folder."""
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
    tools: str = "read,bash,edit,write",
    timeout_s: int = 300,
) -> dict[str, Any]:
    session_dir.mkdir(parents=True, exist_ok=True)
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

    parsed = parse_pi_session_dir(session_dir)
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
        "dimensions: [...], probes: [...], fits: [...], slice: {orientation: ..., supports: none, brim_mm: 0}.\n"
        "- Every dimension needs: name, nominal, tol, axis, provenance: standard, fit_critical: true|false, reference: originate. "
        "For the 3 overall bbox dimensions, include measure: {file: stl/<id>.stl, method: bbox, axis: x|y|z}.\n"
        "- Every probe is: {id: ..., region: {shape: box, xmin: ..., xmax: ..., ymin: ..., ymax: ..., zmin: ..., zmax: ...}, expect: inside|outside}.\n"
    )


def prompt_control_frontier(case: dict[str, Any], part_dir: Path) -> str:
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
        f"1. Write `{part_dir / 'spec.yaml'}` and `{part_dir / 'src' / (cid + '.py')}`.\n"
        f"2. Run build, verify (`VERIFY_RESULT: PASS` required), and render.\n"
        f"3. Inspect the rendered labelled views (`{part_dir / 'preview'}/{cid}_top_labelled.png`, etc.) to confirm geometry matches the brief.\n"
        f"4. Stop as soon as verify PASSES and renders look correct. Be concise."
    )


def prompt_frontier_plan(case: dict[str, Any], part_dir: Path) -> str:
    cid = case["id"]
    return (
        f"PLANNING STAGE ONLY. Do NOT write Python/CadQuery source code.\n"
        f"Target part directory: `{part_dir}`\n\n"
        f"## Brief\n{case['brief']}\n\n"
        f"## Spec Contract\n{spec_schema_hint()}\n"
        f"## Instructions\n"
        f"1. Write ONLY `{part_dir / 'spec.yaml'}` with exact dimensions, `design:`, `build:`, `primary_stl`, `primary_step`, "
        f"`slice:` orientation, and strong executable `probes:` (5-8 exact inside/outside B-rep boxes guarding all holes, walls, slots, and sloped/critical features).\n"
        f"2. Add a concise `# CAD_STRATEGY:` comment block at the bottom of `spec.yaml` giving the exact CadQuery construction recipe (coordinate frame, 2D profile vertices, boolean order) so a downstream executor can build `src/{cid}.py` without guessing.\n"
        f"3. Validate the spec syntax cleanly, then run:\n"
        f"   `python3 {PIPELINE / 'iterate.py'} {part_dir} --lock-spec`\n"
        f"4. Stop immediately after locking the spec."
    )


def prompt_executor(case: dict[str, Any], part_dir: Path) -> str:
    cid = case["id"]
    return (
        f"EXECUTION STAGE. Do NOT edit `{part_dir / 'spec.yaml'}` — it is SHA-256 locked (`SPEC_DRIFT` fails immediately).\n"
        f"Target part directory: `{part_dir}`\n\n"
        f"## Instructions\n"
        f"1. Read `{part_dir / 'spec.yaml'}` (including its `# CAD_STRATEGY:` notes and `probes:`).\n"
        f"2. Write `{part_dir / 'src' / (cid + '.py')}` in CadQuery, reading dimensions from `spec.yaml` and exporting "
        f"`stl/{cid}.stl` and `step/{cid}.step` (matching `{REPO_ROOT / 'examples/cable-clip/src/cable-clip.py'}` export pattern).\n"
        f"3. Run the single-call digital loop:\n"
        f"   `python3 {PIPELINE / 'iterate.py'} {part_dir}`\n"
        f"4. Use the compact digest (`failed_probes`, `failed_dims`, `labelmap` faces) to fix `src/{cid}.py` until `ITERATE_RESULT: PASS`.\n"
        f"   Do NOT open preview PNGs unless necessary; rely on the compact numeric digest first.\n"
        f"5. If `iterate.py` exits with `ITERATE_RESULT: ESCALATE` (exit 20) or `SPEC_DRIFT` (exit 21), STOP immediately and report the exact blocker."
    )


def prompt_escalation(case: dict[str, Any], part_dir: Path, failure_digest: str) -> str:
    cid = case["id"]
    return (
        f"BOUNDED ESCALATION DIAGNOSIS (1 pass).\n"
        f"The execution model hit the 2-strike circuit breaker on `{part_dir}`.\n"
        f"Do NOT modify `spec.yaml` unless a probe itself is mathematically impossible.\n\n"
        f"## Failure Digest\n```text\n{failure_digest}\n```\n\n"
        f"## Instructions\n"
        f"1. Read `{part_dir / 'spec.yaml'}` and `{part_dir / 'src' / (cid + '.py')}`.\n"
        f"2. Fix the root cause in `{part_dir / 'src' / (cid + '.py')}`.\n"
        f"3. Run `python3 {PIPELINE / 'iterate.py'} {part_dir} --reset-strikes` and then `python3 {PIPELINE / 'iterate.py'} {part_dir}` until `ITERATE_RESULT: PASS`."
    )


def prompt_stateless_review(packet_path: Path, case: dict[str, Any]) -> str:
    return (
        f"STATELESS ADVERSARIAL CAD REVIEW (READ-ONLY — do not edit files).\n\n"
        f"1. Read the review packet at `{packet_path}`.\n"
        f"2. Inspect the labelled drawings and iso render listed in Section 5 of that packet using the `read` tool.\n"
        f"3. Audit the part strictly against the 5-point Adversarial Rubric in Section 8 AND this original user brief:\n\n"
        f"```text\n{case['brief']}\n```\n\n"
        f"4. Output a concise structured report with:\n"
        f"   - `VERDICT: READY_FOR_HUMAN` or `VERDICT: REVISE` or `VERDICT: ESCALATE`\n"
        f"   - Status (`PASS`/`DEFECT`/`UNVERIFIED`) for each of the 5 rubric checks.\n"
        f"   - Concrete face IDs (`F01..`), probe IDs, or exact coordinates for any defect found."
    )


def prompt_workhorse_direct(case: dict[str, Any], part_dir: Path) -> str:
    cid = case["id"]
    return (
        f"You are authoring a CAD part in `{part_dir}`.\n\n"
        f"## Brief\n{case['brief']}\n\n"
        f"## Spec Contract\n{spec_schema_hint()}\n"
        f"## Instructions\n"
        f"1. Write `{part_dir / 'spec.yaml'}` (including strong executable `probes:` guarding all holes, slots, walls, and sloped features) "
        f"and `{part_dir / 'src' / (cid + '.py')}` (matching `{REPO_ROOT / 'examples/cable-clip/src/cable-clip.py'}` export pattern).\n"
        f"2. Run the single-call digital loop:\n"
        f"   `python3 {PIPELINE / 'iterate.py'} {part_dir}`\n"
        f"3. Iterate using the compact numeric digest (`failed_probes`, `failed_dims`, `labelmap` faces) until `ITERATE_RESULT: PASS`.\n"
        f"4. Stop as soon as `ITERATE_RESULT: PASS`. Be concise."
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


def run_bakeoff(
    *,
    cases: list[dict[str, Any]],
    arms: list[str],
    out_dir: Path,
    frontier_model: str,
    workhorse_model: str,
    flash_model: str,
    timeout_s: int,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {
        "schema": 1,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "models": {
            "frontier": frontier_model,
            "workhorse": workhorse_model,
            "flash": flash_model,
        },
        "arms": arms,
        "results": [],
    }

    for case in cases:
        cid = case["id"]
        print(f"\n================ CASE: {cid} ({case['tier']}) ================", flush=True)

        # Shared Stage 1 (Frontier Plan) if any sandwich arm is requested.
        plan_workspace: Path | None = None
        plan_stage: dict[str, Any] | None = None
        if any(a.startswith("sandwich-") for a in arms):
            print(f"  [Stage 1: Frontier Plan] {frontier_model} -> spec.yaml + lock", flush=True)
            plan_workspace = out_dir / cid / "_shared_plan_ws"
            plan_part = init_disposable_workspace(plan_workspace, cid)
            plan_stage = run_pi_stage(
                cwd=plan_workspace,
                session_dir=out_dir / cid / "_shared_plan_sessions",
                model_spec=frontier_model,
                prompt=prompt_frontier_plan(case, plan_part),
                timeout_s=timeout_s,
            )
            # Ensure spec_lock exists even if planner forgot the final flag.
            if (plan_part / "spec.yaml").is_file() and not (plan_part / ".iterate" / "spec_lock.json").is_file():
                iterate.lock_spec(plan_part, iterate.default_state_dir(plan_part))
            print(
                f"    plan done: {plan_stage['elapsed_s']}s | turns={plan_stage['turns']} | "
                f"PAYG=${plan_stage['payg_usd']:.4f}",
                flush=True,
            )

        for arm in arms:
            print(f"  --- ARM: {arm} ---", flush=True)
            arm_root = out_dir / cid / arm
            ws = arm_root / "ws"
            stages: dict[str, dict[str, Any]] = {}

            if arm == "control-frontier":
                part_dir = init_disposable_workspace(ws, cid)
                s_ctrl = run_pi_stage(
                    cwd=ws,
                    session_dir=arm_root / "sessions" / "control",
                    model_spec=frontier_model,
                    prompt=prompt_control_frontier(case, part_dir),
                    timeout_s=timeout_s,
                )
                stages["control"] = s_ctrl
                iter_rep, iter_rc = iterate.run_iterate(part_dir, no_build=True, no_render=True)
                review_verdict = "N/A"
                escalated = False
            elif arm == "workhorse-plus-review":
                part_dir = init_disposable_workspace(ws, cid)
                print(f"    [Stage 1+2: Workhorse Full] {workhorse_model}", flush=True)
                s_wh = run_pi_stage(
                    cwd=ws,
                    session_dir=arm_root / "sessions" / "workhorse",
                    model_spec=workhorse_model,
                    prompt=prompt_workhorse_direct(case, part_dir),
                    timeout_s=timeout_s,
                )
                stages["workhorse"] = s_wh
                stl_exists = (part_dir / "stl" / f"{cid}.stl").is_file()
                iter_rep, iter_rc = iterate.run_iterate(
                    part_dir,
                    no_build=stl_exists,
                    no_render=stl_exists and any((part_dir / "preview").glob("*_labelled.png")),
                )
                escalated = False
                if iter_rc != 0:
                    escalated = True
                    print(f"    [Escalation -> Frontier] {frontier_model} (rc={iter_rc}, res={iter_rep['result']})", flush=True)
                    s_esc = run_pi_stage(
                        cwd=ws,
                        session_dir=arm_root / "sessions" / "escalate",
                        model_spec=frontier_model,
                        prompt=prompt_escalation(case, part_dir, iterate.format_text(iter_rep)),
                        timeout_s=timeout_s,
                    )
                    stages["escalate"] = s_esc
                    iter_rep, iter_rc = iterate.run_iterate(part_dir, no_build=True, no_render=True)
                pkt = review_packet.build_packet(part_dir)
                pkt_path = arm_root / "review_packet.md"
                pkt_path.write_text(review_packet.format_markdown(pkt), encoding="utf-8")
                print(
                    f"    [Stage 3: Stateless Review] {frontier_model} (~{pkt['budget_estimate']['approx_text_tokens']} text tok, "
                    f"{pkt['budget_estimate']['image_count_available']} imgs)",
                    flush=True,
                )
                s_rev = run_pi_stage(
                    cwd=ws,
                    session_dir=arm_root / "sessions" / "review",
                    model_spec=frontier_model,
                    prompt=prompt_stateless_review(pkt_path, case),
                    tools="read",
                    timeout_s=timeout_s,
                )
                stages["review"] = s_rev
                review_verdict = parse_review_verdict(s_rev.get("last_assistant_text", ""))
            else:
                assert plan_workspace is not None and plan_stage is not None
                shutil.copytree(plan_workspace, ws)
                part_dir = ws / "parts" / "bakeoff" / cid
                stages["plan"] = plan_stage

                if not (part_dir / "spec.yaml").is_file():
                    iter_rep = {"result": "MISSING_SPEC", "verify": {"verdict": "MISSING_SPEC"}, "spec_lock": {"spec_drift": False}}
                    iter_rc = 2
                    review_verdict = "ESCALATE"
                    escalated = False
                else:
                    exec_model = workhorse_model if arm == "sandwich-workhorse" else flash_model
                    print(f"    [Stage 2: Execute] {exec_model}", flush=True)
                    s_exec = run_pi_stage(
                        cwd=ws,
                        session_dir=arm_root / "sessions" / "execute",
                        model_spec=exec_model,
                        prompt=prompt_executor(case, part_dir),
                        timeout_s=timeout_s,
                    )
                    stages["execute"] = s_exec

                    # Check final deterministic iterate state (read-only verify if already built, else full iterate)
                    stl_exists = (part_dir / "stl" / f"{cid}.stl").is_file()
                    iter_rep, iter_rc = iterate.run_iterate(
                        part_dir,
                        no_build=stl_exists,
                        no_render=stl_exists and any((part_dir / "preview").glob("*_labelled.png")),
                    )

                    escalated = False
                    if iter_rc != 0:
                        escalated = True
                        print(f"    [Stage 2b: Escalation -> Frontier] {frontier_model} (rc={iter_rc}, res={iter_rep['result']})", flush=True)
                        digest_txt = iterate.format_text(iter_rep)
                        s_esc = run_pi_stage(
                            cwd=ws,
                            session_dir=arm_root / "sessions" / "escalate",
                            model_spec=frontier_model,
                            prompt=prompt_escalation(case, part_dir, digest_txt),
                            timeout_s=timeout_s,
                        )
                        stages["escalate"] = s_esc
                        iter_rep, iter_rc = iterate.run_iterate(part_dir, no_build=True, no_render=True)

                    # Stage 3: Stateless Frontier Review
                    pkt = review_packet.build_packet(part_dir)
                    pkt_md = review_packet.format_markdown(pkt)
                    pkt_path = arm_root / "review_packet.md"
                    pkt_path.write_text(pkt_md, encoding="utf-8")
                    print(
                        f"    [Stage 3: Stateless Review] {frontier_model} (~{pkt['budget_estimate']['approx_text_tokens']} text tok, "
                        f"{pkt['budget_estimate']['image_count_available']} imgs)",
                        flush=True,
                    )
                    s_rev = run_pi_stage(
                        cwd=ws,
                        session_dir=arm_root / "sessions" / "review",
                        model_spec=frontier_model,
                        prompt=prompt_stateless_review(pkt_path, case),
                        tools="read",
                        timeout_s=timeout_s,
                    )
                    stages["review"] = s_rev
                    review_verdict = parse_review_verdict(s_rev.get("last_assistant_text", ""))

            if not (part_dir / "spec.yaml").is_file():
                iter_rep = {"result": "MISSING_SPEC", "verify": {"verdict": "MISSING_SPEC"}, "spec_lock": {"spec_drift": False}}
                iter_rc = 2
                review_verdict = "ESCALATE"
                escalated = False
                gt = evaluate_step_ground_truth(part_dir / "step" / f"{cid}.step", case)
                totals = combine_stage_metrics(list(stages.values()))
                summary["results"].append({
                    "case_id": cid, "tier": case["tier"], "arm": arm,
                    "verify_result": "MISSING_SPEC", "spec_drift": False,
                    "escalated": False, "review_verdict": "ESCALATE",
                    "ground_truth": gt, "totals": totals,
                    "stages": {k: {kk: vv for kk, vv in v.items() if kk != "last_assistant_text"} for k, v in stages.items()},
                })
                continue

            # Independent blinded ground-truth STEP evaluation
            gt = evaluate_step_ground_truth(part_dir / "step" / f"{cid}.step", case)
            totals = combine_stage_metrics(list(stages.values()))
            spec_drift = bool(iter_rep.get("spec_lock", {}).get("spec_drift"))

            row = {
                "case_id": cid,
                "tier": case["tier"],
                "arm": arm,
                "verify_result": iter_rep.get("verify", {}).get("verdict") or iter_rep.get("result"),
                "spec_drift": spec_drift,
                "escalated": escalated,
                "review_verdict": review_verdict,
                "ground_truth": gt,
                "totals": totals,
                "stages": {
                    k: {kk: vv for kk, vv in v.items() if kk != "last_assistant_text"}
                    for k, v in stages.items()
                },
            }
            summary["results"].append(row)
            print(
                f"    RESULT: GT={'PASS' if gt['ground_truth_pass'] else 'FAIL'} "
                f"({gt['probes_passed']}/{gt['probes_total']} probes, bbox={gt['bbox_mm']}) | "
                f"verify={row['verify_result']} | drift={spec_drift} | esc={escalated} | "
                f"review={review_verdict} | turns={totals['turns']} | "
                f"time={totals['elapsed_s']}s | PAYG=${totals['payg_usd']:.4f}",
                flush=True,
            )

    summary["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    md = format_scorecard(summary)
    (out_dir / "scorecard.md").write_text(md, encoding="utf-8")
    return summary


def format_scorecard(summary: dict[str, Any]) -> str:
    lines = [
        "# Tiered Model CAD Bake-Off Scorecard",
        "",
        f"- Frontier: `{summary['models']['frontier']}`",
        f"- Workhorse: `{summary['models']['workhorse']}`",
        f"- Flash: `{summary['models']['flash']}`",
        "",
        "| Case | Arm | GT Pass | Hidden Probes | Verify | Drift | Escalated | Review | Turns | Edit Errs | Images | Time (s) | PAYG Est ($) |",
        "|---|---|---|---:|---|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in summary["results"]:
        gt = r["ground_truth"]
        t = r["totals"]
        lines.append(
            f"| {r['case_id']} | {r['arm']} | {'PASS' if gt['ground_truth_pass'] else 'FAIL'} | "
            f"{gt['probes_passed']}/{gt['probes_total']} | {r['verify_result']} | "
            f"{'YES' if r['spec_drift'] else 'no'} | {'YES' if r['escalated'] else 'no'} | "
            f"{r['review_verdict']} | {t['turns']} | {t['edit_errors']}/{t['edit_calls']} | "
            f"{t['image_reads']} | {t['elapsed_s']:.1f} | ${t['payg_usd']:.4f} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Disciplined tiered-model CAD bake-off harness (dry-run by default).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="List available synthetic bake-off cases")

    p_plan = sub.add_parser("plan", help="Dry-run: show cases, arms, pricing table, and zero-spend execution plan")
    p_plan.add_argument("--cases", nargs="*", help="Subset of case IDs")
    p_plan.add_argument("--arms", nargs="*", default=list(DEFAULT_ARMS))

    p_run = sub.add_parser("run", help="Execute live bake-off in isolated temp workspaces")
    p_run.add_argument("--cases", nargs="*", help="Subset of case IDs (default: all)")
    p_run.add_argument("--arms", nargs="*", default=list(DEFAULT_ARMS), choices=list(DEFAULT_ARMS))
    p_run.add_argument("--frontier-model", default="openai-codex/gpt-6.2-astra:high")
    p_run.add_argument("--workhorse-model", default="opencode-go/qwen4-max:medium")
    p_run.add_argument("--flash-model", default="opencode-go/glm-5.3-flash:low")
    p_run.add_argument("--out-dir", help="Output directory outside the git repo (default: /tmp/cad-bakeoff-<ts>)")
    p_run.add_argument("--timeout", type=int, default=300, help="Per-stage timeout in seconds")

    p_score = sub.add_parser("score", help="Render scorecard from an existing summary.json")
    p_score.add_argument("summary_json", help="Path to summary.json")

    args = parser.parse_args(argv)
    all_cases = load_cases()

    if args.cmd == "list":
        for c in all_cases:
            print(f"{c['id']:<20} tier={c['tier']:<8} bbox={c['expected_bbox']} probes={len(c['evaluator_probes'])}  {c['title']}")
        return 0

    if args.cmd == "plan":
        selected = [c for c in all_cases if not args.cases or c["id"] in args.cases]
        print("DRY-RUN ONLY — zero inference calls.")
        print(f"Cases ({len(selected)}): {[c['id'] for c in selected]}")
        print(f"Arms  ({len(args.arms)}): {args.arms}")
        print(f"Total isolated runs: {len(selected) * len(args.arms)}")
        return 0

    if args.cmd == "score":
        data = json.loads(Path(args.summary_json).read_text(encoding="utf-8"))
        print(format_scorecard(data), end="")
        return 0

    if args.cmd == "run":
        selected = [c for c in all_cases if not args.cases or c["id"] in args.cases]
        if not selected:
            print("bakeoff: no matching cases selected", file=sys.stderr)
            return 2
        out_dir = Path(args.out_dir) if args.out_dir else Path(tempfile.gettempdir()) / f"cad-bakeoff-{time.strftime('%Y%m%d-%H%M%S')}"
        summary = run_bakeoff(
            cases=selected,
            arms=list(args.arms),
            out_dir=out_dir,
            frontier_model=args.frontier_model,
            workhorse_model=args.workhorse_model,
            flash_model=args.flash_model,
            timeout_s=args.timeout,
        )
        print("\n" + format_scorecard(summary))
        print(f"Saved detailed results -> {out_dir / 'summary.json'}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
