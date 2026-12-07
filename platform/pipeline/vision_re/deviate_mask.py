"""Track B3: automatic 3D->2D deviate-region overlay masking.

Projects the optional ``deviations:`` / ``dimensions: [reference: deviate]``
entries of a ``spec.yaml`` (3D ROI in part/mm coordinates) into render-pixel
exclusion boxes ``(x0, y0, x1, y1)`` that can be handed straight to
``photoref.py`` (``--exclude x0,y0,x1,y1`` / ``exclusion_keep_mask()``).

Pure Python 3 standard library only.  ``yaml`` is used when importable,
otherwise the input is parsed as JSON (a strict subset of YAML).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Iterable, Mapping, Sequence

__all__ = [
    'VIEW_AXES',
    'VIEWS',
    'extract_deviate_rois',
    'project_roi_to_box',
    'project_spec_deviations',
    'format_photoref_excludes',
    'exclusion_keep_mask',
    'load_spec',
    'main',
]

# (image_x_axis, image_y_axis) -> STL axis indices (X=0, Y=1, Z=2).
# front : looking along +Y, image shows X (horizontal) and Z (vertical)
# top   : looking down -Z, image shows X (horizontal) and Y (vertical)
# side  : looking along +X, image shows Y (horizontal) and Z (vertical)
VIEW_AXES = {'front': (0, 2), 'top': (0, 1), 'side': (1, 2)}

VIEWS = ('front', 'top', 'side')

_AXES = ('x', 'y', 'z')


# --------------------------------------------------------------------------- #
# spec loading (yaml if available, else json / yaml-subset)
# --------------------------------------------------------------------------- #
def _parse_minimal_yaml(text: str):
    """Very small block-mapping / block-sequence parser (stdlib fallback)."""
    lines = []
    for raw in text.splitlines():
        stripped = raw.split('#', 1)[0].rstrip() if not _in_quotes(raw, '#') else raw.rstrip()
        if not stripped.strip():
            continue
        lines.append(stripped)

    def parse_scalar(token: str):
        token = token.strip()
        if not token:
            return None
        if token[0] in '[{':
            try:
                return json.loads(token)
            except json.JSONDecodeError:
                quoted = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_-]*)\s*:', r'\1"\2":', token)
                return json.loads(quoted)
        if (token[0] == '"' and token[-1] == '"') or (token[0] == "'" and token[-1] == "'"):
            return token[1:-1]
        low = token.lower()
        if low in ('true', 'yes'):
            return True
        if low in ('false', 'no'):
            return False
        if low in ('null', 'none', '~', ''):
            return None
        try:
            return int(token)
        except ValueError:
            pass
        try:
            return float(token)
        except ValueError:
            pass
        return token

    def indent_of(line: str) -> int:
        return len(line) - len(line.lstrip(' '))

    pos = [0]

    def parse_block(level: int):
        # sequence?
        if pos[0] < len(lines) and lines[pos[0]].lstrip().startswith('- ') or (
            pos[0] < len(lines) and lines[pos[0]].strip() == '-'
        ):
            seq = []
            while pos[0] < len(lines):
                cur = lines[pos[0]]
                ind = indent_of(cur)
                body = cur.strip()
                if ind < level or not body.startswith('-'):
                    break
                if ind > level:
                    raise ValueError('unexpected indent in yaml fallback: %r' % cur)
                pos[0] += 1
                inline = body[1:].strip()
                if inline and ':' in inline and not inline.startswith(('[', '{')):
                    # inline first key of a mapping item: re-inject and parse nested
                    pad = ' ' * (ind + 2)
                    lines.insert(pos[0], pad + inline)
                    seq.append(parse_block(ind + 2))
                elif inline:
                    seq.append(parse_scalar(inline))
                else:
                    seq.append(parse_block(ind + 2) if pos[0] < len(lines) and indent_of(lines[pos[0]]) > ind else None)
            return seq
        mapping = {}
        while pos[0] < len(lines):
            cur = lines[pos[0]]
            ind = indent_of(cur)
            if ind < level:
                break
            body = cur.strip()
            if ':' not in body:
                pos[0] += 1
                continue
            key, _, rest = body.partition(':')
            key = key.strip()
            rest = rest.strip()
            pos[0] += 1
            if rest:
                mapping[key] = parse_scalar(rest)
            elif pos[0] < len(lines) and indent_of(lines[pos[0]]) > ind:
                mapping[key] = parse_block(indent_of(lines[pos[0]]))
            elif pos[0] < len(lines) and lines[pos[0]].strip().startswith('-'):
                mapping[key] = parse_block(ind)
            else:
                mapping[key] = None
        return mapping

    out = parse_block(0)
    return out


def _in_quotes(line: str, char: str) -> bool:
    return char in line and line.count(char) % 2 == 1 and line.count(char) >= 1 and '"' in line


def load_spec(path: str):
    """Load a spec file.  Uses ``yaml.safe_load`` when available, else JSON."""
    with open(path, 'r', encoding='utf-8') as fh:
        text = fh.read()
    try:
        import yaml  # type: ignore
    except Exception:
        yaml = None
    if yaml is not None:
        try:
            data = yaml.safe_load(text)
        except Exception:
            data = _parse_minimal_yaml(text)
    else:
        try:
            data = json.loads(text)
        except Exception:
            data = _parse_minimal_yaml(text)
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        raise ValueError('spec must be a mapping at top level: %s' % path)
    return dict(data)


# --------------------------------------------------------------------------- #
# ROI extraction / normalization
# --------------------------------------------------------------------------- #
def _norm_pair(value, name: str) -> tuple[float, float]:
    if value is None:
        raise ValueError('missing roi_mm.%s bounds' % name)
    if isinstance(value, (int, float)):
        lo = hi = float(value)
        return (lo, hi)
    seq = list(value)
    if len(seq) == 1:
        v = float(seq[0])
        return (v, v)
    if len(seq) != 2:
        raise ValueError('roi_mm.%s must be [min, max], got %r' % (name, value))
    lo, hi = float(seq[0]), float(seq[1])
    if lo > hi:
        lo, hi = hi, lo
    return (lo, hi)


def _normalize_roi(entry: Mapping, default_id: str) -> dict:
    """Normalize one raw spec entry into ``{id, kind, roi_mm, pad_mm}``."""
    roi = entry.get('roi_mm')
    if roi is None:
        # tolerate roi_mm spelled with full axis names / nesting variants
        for alt in ('roi', 'roi_mm_', 'bbox_mm'):
            if entry.get(alt) is not None:
                roi = entry[alt]
                break
    if roi is None:
        raise ValueError('deviate entry %r declares no roi_mm' % (entry.get('id', default_id),))
    if not isinstance(roi, Mapping):
        raise ValueError('roi_mm must be a mapping for %r' % (entry.get('id', default_id),))
    roi_mm = {}
    for key in _AXES:
        val = None
        for cand in (key, key.upper(), 'mm_' + key):
            if cand in roi:
                val = roi[cand]
                break
        roi_mm[key] = _norm_pair(val, key)
    pad = entry.get('pad_mm', entry.get('pad', 0.0))
    if pad is None:
        pad = 0.0
    ident = entry.get('id')
    if ident is None:
        ident = default_id
    return {
        'id': str(ident),
        'kind': str(entry.get('kind', 'deviate')),
        'roi_mm': roi_mm,
        'pad_mm': float(pad),
    }


def extract_deviate_rois(spec_data: Mapping) -> list[dict]:
    """Return normalized deviate ROIs from ``deviations:`` and ``dimensions:``."""
    out: list[dict] = []
    seen = set()

    for idx, entry in enumerate(spec_data.get('deviations') or []):
        if not isinstance(entry, Mapping):
            continue
        if not any(entry.get(k) is not None for k in ('roi_mm', 'roi', 'roi_mm_', 'bbox_mm')):
            continue
        norm = _normalize_roi(entry, 'deviate-%d' % idx)
        if norm['id'] in seen:
            norm['id'] = '%s#%d' % (norm['id'], idx)
        seen.add(norm['id'])
        out.append(norm)

    for idx, entry in enumerate(spec_data.get('dimensions') or []):
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get('reference', '')).lower() != 'deviate':
            continue
        if entry.get('roi_mm') is None:
            continue
        norm = _normalize_roi(entry, 'deviate-%d' % idx)
        if norm['id'] in seen:
            norm['id'] = '%s#%d' % (norm['id'], idx)
        seen.add(norm['id'])
        out.append(norm)

    return out


# --------------------------------------------------------------------------- #
# projection
# --------------------------------------------------------------------------- #
def _affine(v: float, src_lo: float, src_hi: float, dst_lo: float, dst_hi: float) -> float:
    span = src_hi - src_lo
    if span == 0.0:
        return float(dst_lo)
    return dst_lo + (float(v) - src_lo) * (dst_hi - dst_lo) / span


def project_roi_to_box(roi: Mapping,
                       view: str,
                       stl_min: Sequence[float],
                       stl_max: Sequence[float],
                       cad_px_bbox: Sequence[float],
                       flip_x: bool = False,
                       y_up: bool = True,
                       img_size: tuple[int, int] | None = None) -> tuple[float, float, float, float]:
    """Project one 3D deviate ROI into an image-space exclusion box.

    ``roi`` may be a normalized ROI dict (``{'roi_mm': {...}, 'pad_mm': ...}``)
    or a bare mapping ``{'x': [min, max], 'y': [...], 'z': [...]}``.
    """
    if view not in VIEW_AXES:
        raise ValueError('unknown view %r (expected one of %s)' % (view, ', '.join(VIEWS)))
    ax, ay = VIEW_AXES[view]

    if isinstance(roi, Mapping) and 'roi_mm' in roi:
        roi_mm = roi['roi_mm']
        pad = float(roi.get('pad_mm', 0.0) or 0.0)
    else:
        roi_mm = roi
        pad = float(roi.get('pad_mm', 0.0) or 0.0) if isinstance(roi, Mapping) else 0.0

    bounds = {}
    for key, axis in (('x', 0), ('y', 1), ('z', 2)):
        lo, hi = _norm_pair(roi_mm[key], key)
        bounds[axis] = (lo - pad, hi + pad)

    px_xmin, px_xmax, px_ymin, px_ymax = (float(cad_px_bbox[0]), float(cad_px_bbox[1]),
                                           float(cad_px_bbox[2]), float(cad_px_bbox[3]))
    src_min = (float(stl_min[0]), float(stl_min[1]), float(stl_min[2]))
    src_max = (float(stl_max[0]), float(stl_max[1]), float(stl_max[2]))

    lo_x, hi_x = bounds[ax]
    lo_y, hi_y = bounds[ay]

    if flip_x:
        x0 = _affine(lo_x, src_min[ax], src_max[ax], px_xmax, px_xmin)
        x1 = _affine(hi_x, src_min[ax], src_max[ax], px_xmax, px_xmin)
    else:
        x0 = _affine(lo_x, src_min[ax], src_max[ax], px_xmin, px_xmax)
        x1 = _affine(hi_x, src_min[ax], src_max[ax], px_xmin, px_xmax)

    if y_up:
        y0 = _affine(lo_y, src_min[ay], src_max[ay], px_ymax, px_ymin)
        y1 = _affine(hi_y, src_min[ay], src_max[ay], px_ymax, px_ymin)
    else:
        y0 = _affine(lo_y, src_min[ay], src_max[ay], px_ymin, px_ymax)
        y1 = _affine(hi_y, src_min[ay], src_max[ay], px_ymin, px_ymax)

    bx0, bx1 = sorted((x0, x1))
    by0, by1 = sorted((y0, y1))

    if img_size is not None:
        w, h = int(img_size[0]), int(img_size[1])
        if w <= 0 or h <= 0:
            raise ValueError('img_size must be positive: %r' % (img_size,))
        bx0 = min(max(bx0, 0.0), float(w))
        bx1 = min(max(bx1, 0.0), float(w))
        by0 = min(max(by0, 0.0), float(h))
        by1 = min(max(by1, 0.0), float(h))
        bx0, bx1 = sorted((bx0, bx1))
        by0, by1 = sorted((by0, by1))

    return (bx0, by0, bx1, by1)


# --------------------------------------------------------------------------- #
# spec -> photoref exclude args
# --------------------------------------------------------------------------- #
def _fmt_num(v: float) -> str:
    r = round(float(v))
    if abs(float(v) - r) < 1e-9:
        return str(int(r))
    return ('%.6f' % float(v)).rstrip('0').rstrip('.')


def _fmt_box(box: Iterable[float]) -> str:
    return ','.join(_fmt_num(v) for v in box)


def project_spec_deviations(spec_data: Mapping,
                            view: str,
                            stl_min: Sequence[float],
                            stl_max: Sequence[float],
                            cad_px_bbox: Sequence[float],
                            flip_x: bool = False,
                            y_up: bool = True,
                            img_size: tuple[int, int] | None = None) -> list[dict]:
    """Project every deviate ROI in ``spec_data`` for ``view``."""
    out = []
    for roi in extract_deviate_rois(spec_data):
        box = project_roi_to_box(roi, view, stl_min, stl_max, cad_px_bbox,
                                 flip_x=flip_x, y_up=y_up, img_size=img_size)
        out.append({'id': roi['id'], 'box': box, 'cli_arg': _fmt_box(box)})
    return out


def format_photoref_excludes(projected: Sequence[Mapping]) -> list[str]:
    """``['--exclude', 'x0,y0,x1,y1', ...]`` for photoref.py's CLI."""
    args: list[str] = []
    for entry in projected:
        box = entry['box'] if isinstance(entry, Mapping) and 'box' in entry else entry
        args.extend(['--exclude', _fmt_box(box)])
    return args


def exclusion_keep_mask(points_xy: Sequence[Sequence[float]],
                        boxes: Sequence[Sequence[float]]) -> list[bool]:
    """photoref.py semantics: True = keep, False = inside any exclusion box."""
    keep: list[bool] = []
    for pt in points_xy:
        x, y = float(pt[0]), float(pt[1])
        inside = False
        for box in boxes:
            bx0, bx1 = sorted((float(box[0]), float(box[2])))
            by0, by1 = sorted((float(box[1]), float(box[3])))
            if bx0 <= x <= bx1 and by0 <= y <= by1:
                inside = True
                break
        keep.append(not inside)
    return keep


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _parse_num_tuple(text: str, count: int) -> tuple[float, ...]:
    parts = [p for p in text.replace(',', ' ').split() if p]
    if len(parts) != count:
        raise argparse.ArgumentTypeError('expected %d comma separated numbers, got %r' % (count, text))
    return tuple(float(p) for p in parts)


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--spec', required=True, help='path to spec.yaml / spec.json')
    ap.add_argument('--view', required=True, choices=sorted(VIEW_AXES))
    ap.add_argument('--stl-bbox', required=True, type=lambda s: _parse_num_tuple(s, 6),
                    metavar='XMIN,YMIN,ZMIN,XMAX,YMAX,ZMAX')
    ap.add_argument('--cad-px', required=True, type=lambda s: _parse_num_tuple(s, 4),
                    metavar='PX_XMIN,PX_XMAX,PX_YMIN,PX_YMAX')
    ap.add_argument('--flip-x', action='store_true', help='mirror the image X axis')
    ap.add_argument('--y-up', dest='y_up', action='store_true', default=True,
                    help='image Y grows upward (default)')
    ap.add_argument('--y-down', dest='y_up', action='store_false')
    ap.add_argument('--img-size', type=lambda s: _parse_num_tuple(s, 2), default=None,
                    metavar='W,H', help='clamp boxes to the image extent')
    ap.add_argument('--json', action='store_true', help='emit JSON instead of photoref CLI args')
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    spec_data = load_spec(args.spec)
    projected = project_spec_deviations(
        spec_data, args.view, tuple(args.stl_bbox[:3]), tuple(args.stl_bbox[3:]),
        tuple(args.cad_px), flip_x=args.flip_x, y_up=args.y_up,
        img_size=tuple(int(v) for v in args.img_size) if args.img_size else None)
    if args.json:
        json.dump(projected, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write('\n')
    else:
        print(' '.join(format_photoref_excludes(projected)))
    return 0


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
