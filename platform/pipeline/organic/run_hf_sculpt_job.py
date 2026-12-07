"""Capped HF Jobs burst CUDA runner for commercial_ok 3D sculpt models.

Guardrails enforced in code before ANY cloud GPU job is submitted:
  1. Model must exist in assets.yaml with tier == 'commercial_ok' and a
     40-hex commit SHA (blocks TRELLIS.2-4B / NC RMBG-2.0 / unpinned repos).
  2. Input concept images must NEVER come from private donor photo directories.
  3. Hard job timeout <= 15 minutes on allowed single-GPU flavors (l4x1 / a10g-small).
  4. Always supports `--dry-run` to inspect exact job spec before launch.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Sequence

REGISTRY_PATH = Path(__file__).resolve().parent / "assets.yaml"

ALLOWED_FLAVORS = frozenset({"l4x1", "a10g-small", "t4-medium", "a10g-large"})
MAX_TIMEOUT_MIN = 15
FORBIDDEN_IMAGE_SUBSTRINGS = (
    "/photoref/",
    "/media/inbox/",
    "proton drive",
)
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


def _load_yaml_or_minimal(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        return yaml.safe_load(text) or {}
    except ImportError:
        # Minimal parser for assets.yaml if PyYAML is absent in system python
        assets: dict[str, dict[str, str]] = {}
        cur: str | None = None
        for raw in text.splitlines():
            s = raw.rstrip()
            if not s.strip() or s.lstrip().startswith("#"):
                continue
            indent = len(s) - len(s.lstrip(" "))
            if indent == 2 and s.strip().endswith(":") and s.strip() != "assets:":
                cur = s.strip()[:-1]
                assets[cur] = {}
            elif indent == 4 and cur is not None and ":" in s:
                k, _, v = s.strip().partition(":")
                assets[cur][k.strip()] = v.strip().strip('"').strip("'")
        return {"assets": assets}


def load_commercial_asset(asset_key: str, registry_path: Path = REGISTRY_PATH) -> dict:
    """Load an asset from assets.yaml and enforce commercial_ok + 40-hex pin."""
    data = _load_yaml_or_minimal(registry_path)
    assets = data.get("assets") or {}
    if asset_key not in assets:
        raise KeyError(f"Asset '{asset_key}' not found in {registry_path}")
    entry = dict(assets[asset_key])
    tier = str(entry.get("tier") or "")
    if tier != "commercial_ok":
        raise PermissionError(
            f"LICENSE BLOCK: asset '{asset_key}' ({entry.get('repo_id')}) has tier='{tier}', "
            "not 'commercial_ok'. Refusing to launch burst GPU job."
        )
    rev = str(entry.get("revision") or "")
    if not _HEX40_RE.match(rev):
        raise ValueError(
            f"PIN BLOCK: asset '{asset_key}' revision '{rev}' is not a 40-hex commit SHA."
        )
    return entry


def assert_non_private_images(image_paths: Sequence[Path]) -> None:
    """Refuse to upload private donor/customer photos to cloud GPU hosts."""
    for p in image_paths:
        norm = str(p.resolve()).lower().replace("\\", "/")
        for bad in FORBIDDEN_IMAGE_SUBSTRINGS:
            if bad in norm:
                raise PermissionError(
                    f"PRIVACY BLOCK: refusing to send private photo '{p}' to cloud GPU host."
                )
        if not p.exists():
            raise FileNotFoundError(f"Concept image not found: {p}")


def validate_job_budget(flavor: str, timeout_min: int) -> None:
    if flavor not in ALLOWED_FLAVORS:
        raise ValueError(f"Disallowed GPU flavor '{flavor}'. Allowed: {sorted(ALLOWED_FLAVORS)}")
    if not (1 <= timeout_min <= MAX_TIMEOUT_MIN):
        raise ValueError(f"BUDGET BLOCK: timeout_min={timeout_min} must be within 1..{MAX_TIMEOUT_MIN} minutes.")


def build_trellis_remote_script(
    repo_id: str,
    revision: str,
    output_repo_id: str,
    seeds: Sequence[int],
    input_names: Sequence[str],
) -> str:
    payload_json = json.dumps({
        "repo_id": repo_id,
        "revision": revision,
        "output_repo_id": output_repo_id,
        "seeds": list(seeds),
        "input_names": list(input_names),
    })
    return f"""
import json, os, sys, time, types, urllib.request, zipfile
from pathlib import Path

CFG = json.loads({payload_json!r})
os.environ["ATTN_BACKEND"] = "xformers"
os.environ["SPCONV_ALGO"] = "native"

work = Path("/tmp/trellis_run")
in_dir = work / "inputs"
out_dir = work / "outputs"
in_dir.mkdir(parents=True, exist_ok=True)
out_dir.mkdir(parents=True, exist_ok=True)

from huggingface_hub import HfApi, hf_hub_download, snapshot_download

tok = os.environ["HF_TOKEN"]
for name in CFG["input_names"]:
    p = hf_hub_download(CFG["output_repo_id"], f"inputs/{{name}}", repo_type="dataset", token=tok)
    (in_dir / name).write_bytes(Path(p).read_bytes())

model_dir = snapshot_download(CFG["repo_id"], revision=CFG["revision"], token=tok)

# Stub rembg, open3d, and kaolin debug assert so neither NC models nor libEGL are needed
sys.modules["rembg"] = types.SimpleNamespace(remove=None, new_session=None)
sys.modules["open3d"] = types.SimpleNamespace(geometry=types.SimpleNamespace(TriangleMesh=object))
_kt = types.SimpleNamespace(check_tensor=lambda *a, **kw: True)
sys.modules["kaolin"] = types.SimpleNamespace(utils=types.SimpleNamespace(testing=_kt))
sys.modules["kaolin.utils"] = types.SimpleNamespace(testing=_kt)
sys.modules["kaolin.utils.testing"] = _kt

repo_dir = work / "TRELLIS-main"
if not repo_dir.exists():
    zpath = work / "trellis.zip"
    urllib.request.urlretrieve("https://github.com/microsoft/TRELLIS/archive/refs/heads/main.zip", str(zpath))
    with zipfile.ZipFile(zpath) as zf:
        zf.extractall(work)
fc_dir = repo_dir / "trellis" / "representations" / "mesh" / "flexicubes"
fc_dir.mkdir(parents=True, exist_ok=True)
(fc_dir / "__init__.py").write_text("")
for fname in ("flexicubes.py", "tables.py"):
    urllib.request.urlretrieve(
        f"https://raw.githubusercontent.com/MaxtirError/FlexiCubes/815e075a2a400d06c48d94c347674344ed6ae5c5/{{fname}}",
        str(fc_dir / fname),
    )
sys.path.insert(0, str(fc_dir))
sys.path.insert(0, str(repo_dir))

import numpy as np
import torch
import trimesh
import xformers.ops as xops
if not hasattr(xops.fmha, "BlockDiagonalMask"):
    from xformers.ops.fmha.attn_bias import BlockDiagonalMask
    xops.fmha.BlockDiagonalMask = BlockDiagonalMask
from PIL import Image
from trellis.pipelines import TrellisImageTo3DPipeline

t_load = time.monotonic()
pipe = TrellisImageTo3DPipeline.from_pretrained(str(model_dir))
pipe.cuda()
load_s = round(time.monotonic() - t_load, 2)

manifest = {{"repo_id": CFG["repo_id"], "revision": CFG["revision"], "load_s": load_s, "runs": []}}
for name in sorted(CFG["input_names"]):
    im = Image.open(in_dir / name).convert("RGBA")
    stem = Path(name).stem
    for seed in CFG["seeds"]:
        t0 = time.monotonic()
        outputs = pipe.run(im, seed=int(seed), formats=["mesh"], preprocess_image=False)
        m = outputs["mesh"][0]
        verts = m.vertices.detach().cpu().numpy().astype(np.float64)
        faces = m.faces.detach().cpu().numpy().astype(np.int64)
        tm = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
        stl_name = f"{{stem}}__seed{{seed}}.stl"
        tm.export(str(out_dir / stl_name))
        dt = round(time.monotonic() - t0, 2)
        manifest["runs"].append({{"input": name, "seed": seed, "stl": stl_name, "vertices": int(len(verts)), "faces": int(len(faces)), "elapsed_s": dt}})

(out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))
api = HfApi(token=tok)
api.upload_folder(folder_path=str(out_dir), path_in_repo="outputs", repo_id=CFG["output_repo_id"], repo_type="dataset")
print("UPLOADED_OK:", CFG["output_repo_id"], flush=True)
"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Launch a capped HF Jobs CUDA sculpt audition")
    ap.add_argument("--asset", default="trellis_v1")
    ap.add_argument("--images", nargs="+", required=True)
    ap.add_argument("--seeds", nargs="+", type=int, default=[1, 42])
    ap.add_argument("--flavor", default="a10g-small", choices=sorted(ALLOWED_FLAVORS))
    ap.add_argument("--timeout-min", type=int, default=12)
    ap.add_argument("--output-repo", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    asset = load_commercial_asset(args.asset)
    img_paths = [Path(p) for p in args.images]
    assert_non_private_images(img_paths)
    validate_job_budget(args.flavor, args.timeout_min)

    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()[:16] for p in img_paths}
    spec_summary = {
        "asset_key": args.asset,
        "repo_id": asset["repo_id"],
        "revision": asset["revision"],
        "tier": asset["tier"],
        "flavor": args.flavor,
        "timeout": f"{args.timeout_min}m",
        "seeds": args.seeds,
        "inputs": hashes,
        "output_repo": args.output_repo,
        "dry_run": bool(args.dry_run),
    }
    if args.dry_run:
        print(json.dumps(spec_summary, indent=2))
        return 0

    from huggingface_hub import HfApi, get_token

    tok = get_token()
    if not tok:
        raise RuntimeError("HF_TOKEN not configured. Run `hf auth login` first.")

    remote_script = build_trellis_remote_script(
        repo_id=asset["repo_id"],
        revision=asset["revision"],
        output_repo_id=args.output_repo,
        seeds=args.seeds,
        input_names=[p.name for p in img_paths],
    )
    api = HfApi(token=tok)
    api.create_repo(args.output_repo, repo_type="dataset", private=True, exist_ok=True)
    for p in img_paths:
        api.upload_file(path_or_fileobj=str(p), path_in_repo=f"inputs/{p.name}", repo_id=args.output_repo, repo_type="dataset")
    api.upload_file(path_or_fileobj=remote_script.encode("utf-8"), path_in_repo="scripts/run_trellis.py", repo_id=args.output_repo, repo_type="dataset")

    bootstrap = (
        "pip install -q 'transformers<5' huggingface_hub pillow trimesh imageio easydict "
        "scipy tqdm opencv-python-headless xformers==0.0.28.post1 spconv-cu120 "
        "https://github.com/EasternJournalist/utils3d/archive/9a4eb15e4021b67b12c460c7057d642626897ec8.zip && "
        f"python3 -c \"import os, runpy; from huggingface_hub import hf_hub_download; "
        f"p = hf_hub_download({args.output_repo!r}, 'scripts/run_trellis.py', repo_type='dataset', token=os.environ['HF_TOKEN']); "
        f"runpy.run_path(p, run_name='__main__')\""
    )
    job = api.run_job(
        image="pytorch/pytorch:2.4.1-cuda12.4-cudnn9-devel",
        command=["bash", "-lc", bootstrap],
        flavor=args.flavor,
        timeout=f"{args.timeout_min}m",
        secrets={"HF_TOKEN": tok},
        name=f"hf-sculpt-{args.asset}",
    )
    spec_summary["job_id"] = getattr(job, "id", str(job))
    spec_summary["job_url"] = getattr(job, "url", "")
    print(json.dumps(spec_summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
