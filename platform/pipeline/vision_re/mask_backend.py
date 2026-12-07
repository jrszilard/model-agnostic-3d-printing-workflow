"""Track B1: Drop-in silhouette mask backend for photoref.py (SAM 2.1 / mask-file / threshold).

Replaces photoref.py's brittle RGB thresholding with a clean pluggable interface:
  - backend='sam2': facebook/sam2.1-hiera-tiny @ de431c4043854a71d8101e17995dfe596bf101a5 (Apache-2.0)
  - backend='mask_file': loads a precomputed binary PNG mask (white=foreground)
  - backend='threshold': preserves legacy photoref.py max-channel RGB thresholding

Also exports COLMAP/OpenMVS-compatible binary masks (`<image>.png`, 255=keep, 0=exclude).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional, Sequence

import numpy as np
from PIL import Image

SAM2_REPO_ID = "facebook/sam2.1-hiera-tiny"
SAM2_REVISION = "de431c4043854a71d8101e17995dfe596bf101a5"


def _largest_component_bool(mask: np.ndarray) -> np.ndarray:
    """Keep only the largest 4-connected foreground component (pure NumPy BFS fallback if scipy absent)."""
    if not np.any(mask):
        return mask
    try:
        from scipy import ndimage  # type: ignore

        lbl, n = ndimage.label(mask)
        if n <= 1:
            return mask
        sizes = ndimage.sum(np.ones_like(lbl), lbl, range(1, n + 1))
        return lbl == (int(np.argmax(sizes)) + 1)
    except Exception:
        # Pure-NumPy fallback for small test masks
        h, w = mask.shape
        visited = np.zeros_like(mask, dtype=bool)
        best_pts: list[tuple[int, int]] = []
        ys, xs = np.nonzero(mask)
        for y0, x0 in zip(ys.tolist(), xs.tolist()):
            if visited[y0, x0]:
                continue
            stack = [(y0, x0)]
            visited[y0, x0] = True
            comp = []
            while stack:
                cy, cx = stack.pop()
                comp.append((cy, cx))
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not visited[ny, nx]:
                        visited[ny, nx] = True
                        stack.append((ny, nx))
            if len(comp) > len(best_pts):
                best_pts = comp
        out = np.zeros_like(mask, dtype=bool)
        for cy, cx in best_pts:
            out[cy, cx] = True
        return out


def threshold_mask(rgb: np.ndarray, thresh: int = 80, light_part: bool = False) -> np.ndarray:
    """Legacy photoref.py RGB max-channel threshold."""
    mx = rgb.max(axis=2)
    raw = (mx > 255 - thresh) if light_part else (mx < thresh)
    return _largest_component_bool(raw)


def load_mask_file(mask_path: Path, expected_shape: Optional[tuple[int, int]] = None) -> np.ndarray:
    """Load a binary mask PNG (white >= 128 = foreground)."""
    im = Image.open(mask_path).convert("L")
    if expected_shape is not None and (im.height, im.width) != expected_shape:
        im = im.resize((expected_shape[1], expected_shape[0]), Image.Resampling.NEAREST)
    return np.asarray(im) >= 128


def sam2_mask(
    rgb: np.ndarray,
    prompt_box: Optional[Sequence[float]] = None,
    prompt_point: Optional[tuple[float, float]] = None,
    device: str = "cpu",
) -> np.ndarray:
    """Run pinned Apache-2.0 facebook/sam2.1-hiera-tiny on an RGB numpy array."""
    import torch  # type: ignore
    from transformers import Sam2Model, Sam2Processor  # type: ignore

    h, w = rgb.shape[:2]
    im = Image.fromarray(rgb)

    processor = Sam2Processor.from_pretrained(SAM2_REPO_ID, revision=SAM2_REVISION)
    model = Sam2Model.from_pretrained(SAM2_REPO_ID, revision=SAM2_REVISION).to(device)
    model.eval()

    if prompt_box is not None:
        box = [list(map(float, prompt_box))]
        inputs = processor(images=im, input_boxes=[[box[0]]], return_tensors="pt").to(device)
    else:
        # Default: center foreground point + inner 10%-90% box
        px, py = prompt_point if prompt_point is not None else (w * 0.5, h * 0.5)
        inputs = processor(
            images=im,
            input_points=[[[[float(px), float(py)]]]],
            input_labels=[[[1]]],
            return_tensors="pt",
        ).to(device)

    with torch.no_grad():
        outputs = model(**inputs)
    masks = processor.post_process_masks(
        outputs.pred_masks.cpu(), inputs["original_sizes"].cpu()
    )[0]
    scores = outputs.iou_scores.cpu().numpy().reshape(-1)
    best_idx = int(np.argmax(scores))
    best_mask = np.asarray(masks[0, best_idx] > 0.0, dtype=bool)
    return _largest_component_bool(best_mask)


def extract_part_mask(
    image_path: Path,
    backend: str = "threshold",
    thresh: int = 80,
    light_part: bool = False,
    crop: Optional[tuple[int, int, int, int]] = None,
    mask_file: Optional[Path] = None,
    prompt_box: Optional[Sequence[float]] = None,
    prompt_point: Optional[tuple[float, float]] = None,
) -> np.ndarray:
    """Unified drop-in replacement for photoref.py:part_mask()."""
    im = Image.open(image_path).convert("RGB")
    if crop:
        im = im.crop(crop)
    rgb = np.asarray(im)

    if mask_file is not None or backend == "mask_file":
        if mask_file is None:
            raise ValueError("--mask-file is required when backend='mask_file'")
        return _largest_component_bool(load_mask_file(mask_file, expected_shape=rgb.shape[:2]))
    if backend == "threshold":
        return threshold_mask(rgb, thresh=thresh, light_part=light_part)
    if backend == "sam2":
        return sam2_mask(rgb, prompt_box=prompt_box, prompt_point=prompt_point)
    raise ValueError(f"Unknown mask backend: {backend!r}")


def mask_iou(mask_a: np.ndarray, mask_b: np.ndarray) -> float:
    """Intersection-over-Union between two boolean masks."""
    a = np.asarray(mask_a, dtype=bool)
    b = np.asarray(mask_b, dtype=bool)
    inter = int(np.sum(a & b))
    union = int(np.sum(a | b))
    return (float(inter) / float(union)) if union > 0 else 1.0


def save_colmap_mask(mask: np.ndarray, out_path: Path) -> None:
    """Save COLMAP/OpenMVS mask PNG (uint8: 255=keep foreground, 0=exclude)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    arr = (np.asarray(mask, dtype=bool).astype(np.uint8)) * 255
    Image.fromarray(arr, mode="L").save(out_path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Extract part silhouette mask (SAM 2.1 / mask_file / threshold)")
    ap.add_argument("--photo", required=True)
    ap.add_argument("--backend", choices=("sam2", "threshold", "mask_file"), default="threshold")
    ap.add_argument("--thresh", type=int, default=80)
    ap.add_argument("--light-part", action="store_true")
    ap.add_argument("--mask-file", default=None)
    ap.add_argument("--out-mask", required=True)
    args = ap.parse_args(argv)

    mask = extract_part_mask(
        Path(args.photo),
        backend=args.backend,
        thresh=args.thresh,
        light_part=args.light_part,
        mask_file=Path(args.mask_file) if args.mask_file else None,
    )
    save_colmap_mask(mask, Path(args.out_mask))
    print(json.dumps({
        "backend": args.backend,
        "shape": list(mask.shape),
        "fg_pixels": int(np.sum(mask)),
        "fg_pct": round(100.0 * float(np.mean(mask)), 2),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
