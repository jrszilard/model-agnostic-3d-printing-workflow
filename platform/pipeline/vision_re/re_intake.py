"""LAN-only multimodal photo + caliper reverse-engineering intake helper.

Sends 1..6 workshop photos + partial caliper measurements strictly to a local
or private-LAN OpenAI-compatible vision endpoint (e.g. Ollama) and emits:
  - feature_graph (named mechanical features + occluded regions)
  - spec.draft.yaml (kind: prototype, deterministically enforcing provenance)
  - measurement_checklist.md (minimal remaining caliper/sweep readings)

AUTHORITY INVARIANT: An LLM may never mark an unmeasured dimension as
`provenance: measured`. `sanitize_provenance()` deterministically downgrades
any dimension not backed by a human-supplied caliper key.
"""

from __future__ import annotations

import argparse
import base64
import io
import ipaddress
import json
import os
import re
import time
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

DEFAULT_ENDPOINT_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434/v1/chat/completions")
DEFAULT_MODEL = os.environ.get("RE_VISION_MODEL", "qwen4:35b-a3b-64k")


def assert_local_or_lan_url(url: str) -> None:
    """Refuse public/cloud hosts so unpublished donor photos never leave local/LAN."""
    m = re.match(r"^https?://(\[[^\]]+\]|[^/:]+)", url.strip().lower())
    if not m:
        raise ValueError(f"Invalid endpoint URL: {url}")
    host = m.group(1).strip("[]")
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith((".lan", ".local")):
        return
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return
    except ValueError:
        pass
    raise PermissionError(
        f"PRIVACY BLOCK: refusing to send private donor photos to non-LAN host '{host}'"
    )


def encode_photo_b64(path: Path, max_side: int = 1024) -> str:
    """Load a local photo, downscale cleanly to <= max_side px, return JPEG data URL."""
    from PIL import Image  # type: ignore

    with Image.open(path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        scale = min(1.0, float(max_side) / float(max(w, h)))
        if scale < 1.0:
            rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=88)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"


def parse_calipers_arg(text: str) -> dict[str, str]:
    """Parse 'key=val, key2=val2' caliper notes into a normalized dict."""
    out: dict[str, str] = {}
    if not text:
        return out
    for chunk in re.split(r"[,;\n]+", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" in chunk:
            k, v = chunk.split("=", 1)
            out[k.strip().lower().replace(" ", "_")] = v.strip()
        elif ":" in chunk:
            k, v = chunk.split(":", 1)
            out[k.strip().lower().replace(" ", "_")] = v.strip()
    return out


def sanitize_provenance(intake: dict[str, Any], supplied_calipers: Mapping[str, str]) -> dict[str, Any]:
    """Deterministically enforce provenance rules: LLM may NEVER fabricate `measured`."""
    supplied_keys = {k.strip().lower().replace("-", "_") for k in supplied_calipers.keys()}
    dims = intake.get("dimensions")
    if not isinstance(dims, list):
        intake["dimensions"] = []
        return intake

    cleaned = []
    downgraded = 0
    for d in dims:
        if not isinstance(d, dict):
            continue
        item = dict(d)
        name_norm = str(item.get("name") or item.get("id") or "").strip().lower().replace("-", "_")
        prov = str(item.get("provenance") or "estimated").strip().lower()
        fit_crit = bool(item.get("fit_critical", False))

        if prov == "measured":
            if name_norm not in supplied_keys:
                item["provenance"] = "pending-measurement" if fit_crit else "estimated"
                item["provenance_note"] = "auto-downgraded: not in human-supplied calipers"
                downgraded += 1
        elif prov not in ("estimated", "pending-measurement"):
            item["provenance"] = "pending-measurement" if fit_crit else "estimated"
        cleaned.append(item)

    intake["dimensions"] = cleaned
    intake["_provenance_audit"] = {
        "supplied_caliper_keys": sorted(supplied_keys),
        "downgraded_fabricated_measured": downgraded,
    }
    return intake


def extract_json_object(text: str) -> dict[str, Any]:
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    m = re.search(r"```(?:json)?\s*\n(.*?)```", cleaned, flags=re.DOTALL)
    raw = m.group(1).strip() if m else cleaned
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        raw = raw[start : end + 1]
    return json.loads(raw)


def run_local_intake(
    photos: Sequence[Path],
    calipers: Mapping[str, str],
    mode: str = "restore",
    model: str = DEFAULT_MODEL,
    endpoint_url: str = DEFAULT_ENDPOINT_URL,
) -> dict[str, Any]:
    assert_local_or_lan_url(endpoint_url)
    if not photos:
        raise ValueError("At least one photo path is required")

    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"Mode: {mode} (recreate original geometry first unless FDM deviation is required).\n"
                f"Human-supplied caliper measurements (ONLY these may be tagged provenance='measured'):\n"
                f"{json.dumps(dict(calipers), indent=2)}\n\n"
                "Inspect the attached workshop photo(s) of this mechanical part and return ONLY "
                "a single valid JSON object with these keys:\n"
                "{\n"
                '  "part_summary": "concise 1-2 sentence description",\n'
                '  "symmetry": "none | mirror-x | mirror-y | rotational",\n'
                '  "print_orientation_hint": "recommended bed-flat face and why",\n'
                '  "features": [{"id": "...", "type": "body|flange|bore|boss|clip|rib|slot|hook|tab", "notes": "...", "occluded": false}],\n'
                '  "dimensions": [{"name": "...", "nominal_mm": 0.0, "provenance": "measured|estimated|pending-measurement", "fit_critical": true, "reference": "replicate|deviate"}],\n'
                '  "measurement_checklist": ["minimal remaining caliper/gauge readings needed before prototype print"]\n'
                "}\n"
                "Never fabricate `measured` for any dimension not explicitly in the caliper list."
            ),
        }
    ]
    for p in photos[:6]:
        content.append({"type": "image_url", "image_url": {"url": encode_photo_b64(p)}})

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You are a precise mechanical reverse-engineering assistant. Return ONLY valid JSON."},
            {"role": "user", "content": content},
        ],
        "temperature": 0.0,
        "max_tokens": 4096,
        "reasoning_effort": "low",
    }
    req = urllib.request.Request(
        endpoint_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    dt = round(time.monotonic() - t0, 2)
    raw_text = data["choices"][0]["message"]["content"] or ""
    parsed = extract_json_object(raw_text)
    parsed = sanitize_provenance(parsed, calipers)
    parsed["_meta"] = {
        "model": model,
        "photo_count": len(photos[:6]),
        "elapsed_s": dt,
        "mode": mode,
    }
    return parsed


def build_spec_draft_yaml(part_id: str, intake: dict[str, Any]) -> str:
    import yaml  # type: ignore

    spec = {
        "part_id": part_id,
        "kind": "prototype",
        "mode": intake.get("_meta", {}).get("mode", "restore"),
        "summary": intake.get("part_summary", ""),
        "symmetry": intake.get("symmetry", "none"),
        "print_orientation_hint": intake.get("print_orientation_hint", ""),
        "features": intake.get("features", []),
        "dimensions": intake.get("dimensions", []),
    }
    return yaml.safe_dump(spec, sort_keys=False)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Private LAN photo+caliper RE intake")
    ap.add_argument("--part-id", required=True)
    ap.add_argument("--photos", nargs="+", required=True)
    ap.add_argument("--calipers", default="", help="comma-separated key=value caliper notes")
    ap.add_argument("--mode", choices=("restore", "originate"), default="restore")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT_URL)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args(argv)

    calipers = parse_calipers_arg(args.calipers)
    photos = [Path(p) for p in args.photos]
    intake = run_local_intake(photos, calipers, mode=args.mode, model=args.model, endpoint_url=args.endpoint)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "intake.json").write_text(json.dumps(intake, indent=2), encoding="utf-8")
    (out_dir / "spec.draft.yaml").write_text(build_spec_draft_yaml(args.part_id, intake), encoding="utf-8")
    checklist = intake.get("measurement_checklist") or []
    md = [f"# Measurement Checklist — `{args.part_id}`", ""] + [f"- [ ] {item}" for item in checklist]
    (out_dir / "measurement_checklist.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print(json.dumps({
        "part_id": args.part_id,
        "features": len(intake.get("features", [])),
        "dimensions": len(intake.get("dimensions", [])),
        "checklist_items": len(checklist),
        "provenance_audit": intake.get("_provenance_audit"),
        "elapsed_s": intake.get("_meta", {}).get("elapsed_s"),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
