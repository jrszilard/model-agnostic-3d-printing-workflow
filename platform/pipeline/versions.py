#!/usr/bin/env python3
"""Human-first part version ledger, resolver, and visual contact-sheet renderer.

Maintains a small, Git-tracked `<part>/versions.yaml` (plural — intentionally distinct from any
downstream catalog `version.yaml`) mapping universal monotonic version IDs (`v1`, `v2`, `v3a`,
print attempts `v3.p1`) to 2–4 word human memory slugs, short physical bed-face deboss marks
(`V1`, `V4`, `V4B`), optional legacy aliases (`fa23`, `kc6`, `r104`, `k72b`), Git commits/tags,
STL geometry IDs, and QA iteration paths.

Renders a regenerable, git-ignored visual contact sheet at `<part>/VERSIONS.png` (using compact
cached thumbnails under `<part>/.versions/`, outside `preview/` so it never collides with
`handoff.sh` preview stamps or `source_scope.py` build inputs).

Authority boundary:
  - This tool NEVER grants physical qualification or print approval.
  - Status `passed` requires an explicit verified `passed/*` tag or a human-attested QA record.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from typing import Any

import yaml

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
except ImportError:  # pragma: no cover - Pillow is a declared workflow dependency
    Image = ImageDraw = ImageFont = ImageOps = None  # type: ignore[assignment]


SCHEMA = 1
LEDGER_NAME = "versions.yaml"
SHEET_NAME = "VERSIONS.png"
CACHE_DIR_NAME = ".versions"

VERSION_ID_RE = re.compile(r"^v([1-9][0-9]*)([a-z])?$")
PRINT_ID_RE = re.compile(r"^v([1-9][0-9]*)([a-z])?\.p([1-9][0-9]*)$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
LEGACY_CODE_RE = re.compile(
    r"(?:^|[-_])(fa\d+|kc\d+|k\d+[a-z]?|r\d+[a-z]?|gd\d+|gr\d+|wc\d+|ol\d+|td\d+|sf\d+|ab\d+|fb\d+|"
    r"sc\d+|tr\d+|tf\d+|tc\d+|cb\d+|cbt\d+|v\d+[a-z]?)(?:[-_]|$)",
    re.I,
)
# Ad-hoc legacy acronym codes ONLY (excludes universal v<N> / v<N><letter>).
AD_HOC_CODE_RE = re.compile(
    r"(?:^|[-_])(fa\d+|kc\d+|k\d+[a-z]?|r\d+[a-z]?|gd\d+|gr\d+|wc\d+|ol\d+|td\d+|sf\d+|ab\d+|fb\d+|"
    r"sc\d+|tr\d+|tf\d+|tc\d+|cb\d+|cbt\d+)(?:[-_]|$)",
    re.I,
)

VALID_STATUSES = (
    "draft",
    "digital",
    "green",
    "planned",
    "reported",
    "printed",
    "failed",
    "passed",
    "archived",
)
MUTABLE_RECORD_STATUSES = tuple(s for s in VALID_STATUSES if s != "passed")

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "before", "but", "by", "can", "check",
    "confirm", "does", "for", "from", "have", "in", "into", "is", "it", "its", "just", "make",
    "more", "new", "not", "of", "on", "one", "only", "or", "part", "plate", "print", "printed",
    "prototype", "test", "testing", "that", "the", "their", "this", "to", "trial", "try", "use",
    "verify", "version", "whether", "with", "without", "work", "works",
}

_STATUS_COLORS: dict[str, tuple[str, str]] = {
    "passed": ("#1B7F3A", "#FFFFFF"),
    "green": ("#00796B", "#FFFFFF"),
    "reported": ("#1565C0", "#FFFFFF"),
    "printed": ("#283593", "#FFFFFF"),
    "failed": ("#C62828", "#FFFFFF"),
    "planned": ("#546E7A", "#FFFFFF"),
    "digital": ("#455A64", "#FFFFFF"),
    "draft": ("#607D8B", "#FFFFFF"),
    "archived": ("#757575", "#FFFFFF"),
}

_FONT_CANDIDATES_REGULAR = (
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)
_FONT_CANDIDATES_BOLD = (
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------


def normalize_slug(raw: str, max_len: int = 40) -> str:
    """Turn free text into a compact 2-4 word kebab-case memory slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    if not cleaned:
        return "initial"
    parts = [p for p in cleaned.split("-") if p]
    out: list[str] = []
    total = 0
    for token in parts:
        extra = len(token) + (1 if out else 0)
        if out and total + extra > max_len:
            break
        out.append(token)
        total += extra
        if len(out) >= 4:
            break
    slug = "-".join(out) or cleaned[:max_len].strip("-")
    return slug or "initial"


def slug_from_phrase(text: str, fallback: str = "revision") -> str:
    """Distill a plain-English objective or title into a 2-4 word memory slug."""
    if not text:
        return normalize_slug(fallback)
    # Strip leading dates / codes like "2026-12-06 —" or "FA23:"
    cleaned = re.sub(r"\b20\d{2}-\d{2}-\d{2}\b", " ", text)
    words = re.findall(r"[a-zA-Z0-9]+", cleaned.lower())
    chosen: list[str] = []
    for w in words:
        if len(w) <= 1 and not w.isdigit():
            continue
        if w in _STOPWORDS:
            continue
        if w not in chosen:
            chosen.append(w)
        if len(chosen) >= 3:
            break
    if not chosen:
        return normalize_slug(fallback)
    return normalize_slug("-".join(chosen))


def validate_version_id(vid: str) -> str:
    s = (vid or "").strip().lower()
    if not VERSION_ID_RE.fullmatch(s):
        raise ValueError(f"invalid version id {vid!r}: expected v<N> or v<N><a-z> (e.g. v1, v4, v4b)")
    return s


def validate_print_id(pid: str) -> str:
    s = (pid or "").strip().lower()
    if not PRINT_ID_RE.fullmatch(s):
        raise ValueError(f"invalid print attempt id {pid!r}: expected v<N>[a-z].p<M> (e.g. v4.p1)")
    return s


def version_sort_key(vid: str) -> tuple[int, str]:
    m = VERSION_ID_RE.fullmatch((vid or "").strip().lower())
    if not m:
        return (10**9, vid or "")
    return (int(m.group(1)), m.group(2) or "")


def default_deboss(vid: str) -> str:
    return validate_version_id(vid).upper()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def geom_id_of(stl_path: Path) -> str | None:
    if not stl_path.is_file():
        return None
    return _sha256_file(stl_path)[:8]


def _load_yaml(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except yaml.YAMLError:
        return None


def _dump_yaml(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str, binary: bool = False) -> tuple[int, Any]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=not binary,
        env=_git_env(),
    )
    out = proc.stdout if binary else proc.stdout.strip()
    return proc.returncode, out


def find_repo_root(start: Path) -> Path:
    cur = start.resolve()
    if cur.is_file():
        cur = cur.parent
    rc, out = _git(cur, "rev-parse", "--show-toplevel")
    if rc == 0 and out:
        return Path(out).resolve()
    for p in (cur, *cur.parents):
        if (p / "platform.consumer.yaml").is_file() or (p / "parts").is_dir():
            return p
    return cur


def _rel_to(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _spec_meta(part_dir: Path) -> dict[str, Any]:
    spec = _load_yaml(part_dir / "spec.yaml")
    if not isinstance(spec, dict):
        spec = {}
    repo = find_repo_root(part_dir)
    rel = _rel_to(part_dir, repo)
    default_id = rel[len("parts/"):] if rel.startswith("parts/") else part_dir.name
    return {
        "part_id": str(spec.get("part_id") or default_id),
        "handle": str(spec.get("handle") or part_dir.name),
        "title": str(spec.get("title") or part_dir.name),
        "primary_stl": spec.get("primary_stl"),
        "status": str(spec.get("status") or "draft"),
        "raw": spec,
    }


def load_ledger(part_dir: Path) -> dict[str, Any] | None:
    """Load `<part>/versions.yaml` if present; returns None if absent."""
    path = part_dir / LEDGER_NAME
    if not path.is_file():
        return None
    doc = _load_yaml(path)
    if not isinstance(doc, dict):
        return None
    versions = doc.get("versions")
    if not isinstance(versions, list):
        doc["versions"] = []
    return doc


def summarize_current(part_dir: Path) -> dict[str, Any] | None:
    """Lightweight read-only summary for review_packet.py and next_action.py."""
    doc = load_ledger(part_dir)
    if not doc:
        return None
    versions = [v for v in doc.get("versions", []) if isinstance(v, dict)]
    cur_id = str(doc.get("current") or "").strip().lower()
    cur = next((v for v in versions if str(v.get("id", "")).lower() == cur_id), None)
    if cur is None and versions:
        cur = versions[-1]
        cur_id = str(cur.get("id") or "")
    sheet = part_dir / SHEET_NAME
    return {
        "ledger_path": str(part_dir / LEDGER_NAME),
        "contact_sheet": str(sheet) if sheet.is_file() else None,
        "handle": doc.get("handle") or part_dir.name,
        "part_id": doc.get("part_id"),
        "version_count": len(versions),
        "current_id": cur_id or None,
        "current": cur,
        "label": (
            f"{cur.get('id')} ({cur.get('slug')})"
            if cur and cur.get("slug")
            else (cur.get("id") if cur else None)
        ),
        "recent": [
            {
                "id": v.get("id"),
                "slug": v.get("slug"),
                "deboss": v.get("deboss"),
                "legacy_code": v.get("legacy_code"),
                "status": v.get("status"),
                "date": v.get("date"),
                "geom_id": v.get("geom_id"),
            }
            for v in versions[-5:]
        ],
    }


def audit_part(
    part_dir: Path,
    *,
    plated_geoms: list[str] | None = None,
) -> dict[str, Any]:
    """Read-only advisory audit of `<part>/versions.yaml` and `VERSIONS.png`.

    Flags:
      - MISSING_LEDGER: no versions.yaml in the part directory
      - UNRECORDED_GEOM: primary STL or plated geom_id is not recorded in versions.yaml
      - STALE_CURRENT_GEOM: primary/plated geom_id matches an older version, not `current`
      - MISSING_CONTACT_SHEET / STALE_CONTACT_SHEET: VERSIONS.png missing or older than versions.yaml
      - LEGACY_ACRONYM_STEM: primary STL uses an un-grandfathered ad-hoc acronym (e.g. --r2-, --fa16-)

    Advisory only; never modifies files or blocks deterministic gates.
    """
    part_dir = part_dir.resolve()
    meta = _spec_meta(part_dir)
    handle = str(meta.get("handle") or part_dir.name)
    ledger_path = part_dir / LEDGER_NAME
    sheet_path = part_dir / SHEET_NAME
    primary_stl_rel = meta.get("primary_stl")
    primary_stl_path = (part_dir / str(primary_stl_rel)) if primary_stl_rel else None
    primary_geom = geom_id_of(primary_stl_path) if (primary_stl_path and primary_stl_path.is_file()) else None

    doc = load_ledger(part_dir)
    versions = [v for v in (doc.get("versions") or []) if isinstance(v, dict)] if doc else []
    cur_id = str(doc.get("current") or "").strip().lower() if doc else ""
    cur_entry = next((v for v in versions if str(v.get("id") or "").lower() == cur_id), None)
    if cur_entry is None and versions:
        cur_entry = versions[-1]
        cur_id = str(cur_entry.get("id") or "").lower()

    warnings: list[dict[str, str]] = []
    record_hint = f"scripts/platform/versions.sh record {part_dir} --slug <2-4-word-slug>"
    backfill_hint = f"scripts/platform/versions.sh backfill {part_dir} --write --render"
    render_hint = f"scripts/platform/versions.sh render {part_dir}"

    if not doc:
        warnings.append(
            {
                "code": "MISSING_LEDGER",
                "message": f"{handle}: no versions.yaml — this part has no human version ledger or VERSIONS.png yet.",
                "fix": f"Record v1 ({record_hint}) or seed existing history ({backfill_hint}).",
            }
        )
    else:
        known_geoms: dict[str, str] = {}
        for v in versions:
            g = str(v.get("geom_id") or "").strip().lower()
            if g:
                known_geoms[g] = str(v.get("id") or "")

        check_geoms: list[tuple[str, str]] = []
        if primary_geom:
            check_geoms.append(("primary STL", primary_geom.lower()))
        for pg in plated_geoms or []:
            pgl = str(pg or "").strip().lower()
            if pgl and all(g != pgl for _, g in check_geoms):
                check_geoms.append(("plated STL", pgl))

        cur_geom = str((cur_entry or {}).get("geom_id") or "").strip().lower()
        for src_label, g in check_geoms:
            if g not in known_geoms:
                cur_desc = f"{cur_id} ({cur_entry.get('slug')})" if cur_entry else "none"
                warnings.append(
                    {
                        "code": "UNRECORDED_GEOM",
                        "message": (
                            f"{handle}: {src_label} geom {g} is not recorded in versions.yaml "
                            f"(current recorded: {cur_desc})."
                        ),
                        "fix": record_hint,
                    }
                )
            elif cur_geom and g != cur_geom:
                matched_id = known_geoms[g]
                warnings.append(
                    {
                        "code": "STALE_CURRENT_GEOM",
                        "message": (
                            f"{handle}: {src_label} geom {g} matches older {matched_id}, "
                            f"not versions.yaml current ({cur_id}, geom {cur_geom})."
                        ),
                        "fix": (
                            f"Confirm whether you intend to reprint {matched_id}, or record the new geometry with {record_hint}."
                        ),
                    }
                )

        if not sheet_path.is_file():
            warnings.append(
                {
                    "code": "MISSING_CONTACT_SHEET",
                    "message": f"{handle}: VERSIONS.png contact sheet has not been rendered yet.",
                    "fix": render_hint,
                }
            )
        else:
            try:
                if sheet_path.stat().st_mtime + 1.0 < ledger_path.stat().st_mtime:
                    warnings.append(
                        {
                            "code": "STALE_CONTACT_SHEET",
                            "message": f"{handle}: VERSIONS.png is older than versions.yaml.",
                            "fix": render_hint,
                        }
                    )
            except OSError:
                pass

    # Check whether primary_stl uses a new ad-hoc acronym stem (e.g. --r2-six-socket.stl)
    if primary_stl_rel and "--" in Path(str(primary_stl_rel)).stem:
        variant_part = Path(str(primary_stl_rel)).stem.split("--", 1)[1]
        m_adhoc = AD_HOC_CODE_RE.search(variant_part)
        if m_adhoc:
            code = m_adhoc.group(1).lower()
            grandfathered = any(
                code in [a.lower() for a in _entry_aliases(v)]
                and str(v.get("geom_id") or "").lower() == (primary_geom or "").lower()
                for v in versions
            )
            if not grandfathered:
                warnings.append(
                    {
                        "code": "LEGACY_ACRONYM_STEM",
                        "message": (
                            f"{handle}: primary_stl '{primary_stl_rel}' uses ad-hoc code '{code.upper()}' "
                            "instead of universal v<N>-<slug> (or --coupon-<slug>)."
                        ),
                        "fix": (
                            "Avoid inventing new acronym prefixes (R1/R2/FA/KC/OL); "
                            "use `<handle>--v<N>-<slug>.stl` on the next geometry revision and record legacy_code if keeping history."
                        ),
                    }
                )

    return {
        "part_dir": str(part_dir),
        "handle": handle,
        "ledger_exists": bool(doc),
        "ledger_path": str(ledger_path),
        "contact_sheet_exists": sheet_path.is_file(),
        "contact_sheet_path": str(sheet_path),
        "primary_stl": str(primary_stl_rel) if primary_stl_rel else None,
        "primary_geom_id": primary_geom,
        "recorded_current_id": cur_id or None,
        "recorded_current_geom_id": str((cur_entry or {}).get("geom_id") or "") or None,
        "status": "WARN" if warnings else "OK",
        "warnings": warnings,
    }


def _format_audit(audit: dict[str, Any]) -> str:
    handle = audit["handle"]
    if audit["status"] == "OK":
        cur = audit.get("recorded_current_id") or "?"
        geom = audit.get("primary_geom_id") or audit.get("recorded_current_geom_id") or "-"
        return f"OK  {handle} {cur} · geom {geom} · versions.yaml + VERSIONS.png current"
    lines: list[str] = []
    for w in audit["warnings"]:
        lines.append(f"WARN [{w['code']}] {w['message']}")
        if w.get("fix"):
            lines.append(f"     Fix: {w['fix']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Resolution (human-friendly lookup of non-latest versions)
# ---------------------------------------------------------------------------


def _entry_aliases(entry: dict[str, Any]) -> list[str]:
    out: list[str] = []
    lc = entry.get("legacy_code")
    if isinstance(lc, str) and lc.strip():
        out.append(lc.strip())
    elif isinstance(lc, list):
        out.extend(str(x).strip() for x in lc if str(x).strip())
    als = entry.get("aliases")
    if isinstance(als, list):
        out.extend(str(x).strip() for x in als if str(x).strip())
    return list(dict.fromkeys(out))


def resolve_in_part(part_dir: Path, ref: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[dict[str, Any]]]:
    """Resolve `ref` inside one part's ledger.

    Returns (matched_version, matched_print_attempt, candidates_if_ambiguous).
    """
    doc = load_ledger(part_dir)
    if not doc:
        return None, None, []
    versions = [v for v in doc.get("versions", []) if isinstance(v, dict)]
    if not versions:
        return None, None, []
    q = (ref or "").strip().lower()
    if q in ("latest", "current", "head", "@latest"):
        cur_id = str(doc.get("current") or "").lower()
        cur = next((v for v in versions if str(v.get("id", "")).lower() == cur_id), versions[-1])
        return cur, None, []

    # Exact print attempt (e.g. v4.p1)
    if PRINT_ID_RE.fullmatch(q):
        for v in versions:
            for p in v.get("prints") or []:
                if isinstance(p, dict) and str(p.get("id", "")).lower() == q:
                    return v, p, []
        return None, None, []

    # Tier 1: exact match on id, deboss, legacy_code/aliases, slug, or geom_id
    exact: list[dict[str, Any]] = []
    for v in versions:
        fields = {
            str(v.get("id") or "").lower(),
            str(v.get("deboss") or "").lower(),
            str(v.get("slug") or "").lower(),
            str(v.get("geom_id") or "").lower(),
            *(a.lower() for a in _entry_aliases(v)),
        }
        fields.discard("")
        if q in fields:
            exact.append(v)
    if len(exact) == 1:
        return exact[0], None, []
    if len(exact) > 1:
        return None, None, exact

    # Tier 2: commit prefix or substring match on slug / aliases / note
    partial: list[dict[str, Any]] = []
    for v in versions:
        hay = " ".join(
            [
                str(v.get("id") or ""),
                str(v.get("slug") or ""),
                str(v.get("deboss") or ""),
                str(v.get("note") or ""),
                str(v.get("commit") or ""),
                " ".join(_entry_aliases(v)),
            ]
        ).lower()
        if q in hay:
            partial.append(v)
    if len(partial) == 1:
        return partial[0], None, []
    return None, None, partial


def discover_ledgers(root: Path, match: str | None = None) -> list[tuple[Path, dict[str, Any]]]:
    parts_root = root / "parts" if (root / "parts").is_dir() else root
    found: list[tuple[Path, dict[str, Any]]] = []
    needle = (match or "").strip().lower()
    for path in sorted(parts_root.rglob(LEDGER_NAME)):
        if "_TEMPLATE" in path.parts or ".git" in path.parts:
            continue
        doc = load_ledger(path.parent)
        if not doc:
            continue
        if needle:
            hay = " ".join(
                [
                    str(doc.get("part_id") or ""),
                    str(doc.get("handle") or ""),
                    str(doc.get("title") or ""),
                    path.parent.as_posix(),
                ]
            ).lower()
            if needle not in hay:
                continue
        found.append((path.parent, doc))
    return found


def resolve_across_repo(root: Path, query: str, part_dir: Path | None = None) -> list[dict[str, Any]]:
    """Resolve a human query like 'mirror-bolt v16' or 'rack-key four-clip-braces' across a repo."""
    q = (query or "").strip()
    if not q:
        return []
    if part_dir is not None:
        v, p, cands = resolve_in_part(part_dir, q)
        doc = load_ledger(part_dir) or {}
        if v:
            return [{"part_dir": str(part_dir), "part_id": doc.get("part_id"), "handle": doc.get("handle"), "version": v, "print": p, "score": 100}]
        return [
            {"part_dir": str(part_dir), "part_id": doc.get("part_id"), "handle": doc.get("handle"), "version": c, "print": None, "score": 50}
            for c in cands
        ]

    tokens = [t.lower() for t in re.split(r"[\s:/]+", q) if t]
    ledgers = discover_ledgers(root)
    scored: list[dict[str, Any]] = []

    for pdir, doc in ledgers:
        p_handle = str(doc.get("handle") or pdir.name).lower()
        p_id = str(doc.get("part_id") or "").lower()
        p_name = pdir.name.lower()
        p_title = str(doc.get("title") or "").lower()
        part_hay = f"{p_handle} {p_id} {p_name} {p_title}"

        for v in doc.get("versions", []):
            if not isinstance(v, dict):
                continue
            vid = str(v.get("id") or "").lower()
            slug = str(v.get("slug") or "").lower()
            deb = str(v.get("deboss") or "").lower()
            aliases = [a.lower() for a in _entry_aliases(v)]
            geom = str(v.get("geom_id") or "").lower()
            note = str(v.get("note") or "").lower()
            prints = [p for p in (v.get("prints") or []) if isinstance(p, dict)]

            # Check print attempts first
            matched_print = None
            for pr in prints:
                if str(pr.get("id") or "").lower() in tokens:
                    matched_print = pr
                    break

            score = 0
            all_matched = True
            matched_version_field = False

            for tok in tokens:
                tok_score = 0
                if tok in (vid, deb) or tok in aliases or (matched_print and tok == str(matched_print.get("id") or "").lower()):
                    tok_score = 40
                    matched_version_field = True
                elif tok == slug:
                    tok_score = 35
                    matched_version_field = True
                elif tok == p_handle or tok == p_name or tok == p_id:
                    tok_score = 30
                elif tok in p_handle or tok in p_name or tok in p_id:
                    tok_score = 18
                elif tok in slug or any(tok in a for a in aliases) or (geom and geom.startswith(tok) and len(tok) >= 6):
                    tok_score = 22
                    matched_version_field = True
                elif tok in p_title:
                    tok_score = 10
                elif tok in note:
                    tok_score = 8
                    matched_version_field = True
                else:
                    all_matched = False
                    break
                score += tok_score

            if all_matched and score > 0:
                if not matched_version_field and str(doc.get("current") or "").lower() == vid:
                    score += 5
                scored.append(
                    {
                        "part_dir": str(pdir),
                        "part_id": doc.get("part_id"),
                        "handle": doc.get("handle"),
                        "version": v,
                        "print": matched_print,
                        "score": score,
                    }
                )

    if not scored:
        return []
    scored.sort(key=lambda r: (-r["score"], str(r["part_id"] or ""), version_sort_key(str(r["version"].get("id") or ""))))
    best = scored[0]["score"]
    return [r for r in scored if r["score"] == best]


# ---------------------------------------------------------------------------
# Recording & tag synchronization
# ---------------------------------------------------------------------------


def _next_version_id(versions: list[dict[str, Any]], variant: str | None = None) -> str:
    max_n = 0
    for v in versions:
        m = VERSION_ID_RE.fullmatch(str(v.get("id") or "").lower())
        if m:
            max_n = max(max_n, int(m.group(1)))
    if variant:
        var = variant.strip().lower()
        if not re.fullmatch(r"[a-z]", var):
            raise ValueError(f"--variant must be a single letter a-z (got {variant!r})")
        # If there is already a variant at max_n (e.g. v4a), share max_n unless var already taken
        base_n = max_n if max_n > 0 else 1
        existing_ids = {str(v.get("id") or "").lower() for v in versions}
        has_variants_at_max = any(
            (m := VERSION_ID_RE.fullmatch(x)) and int(m.group(1)) == base_n and m.group(2)
            for x in existing_ids
        )
        target_n = base_n if (has_variants_at_max and f"v{base_n}{var}" not in existing_ids) else (max_n + 1)
        return f"v{target_n}{var}"
    return f"v{max_n + 1}"


def _next_print_id(entry: dict[str, Any]) -> str:
    vid = str(entry.get("id") or "v1").lower()
    prints = [p for p in (entry.get("prints") or []) if isinstance(p, dict)]
    max_p = 0
    for p in prints:
        m = PRINT_ID_RE.fullmatch(str(p.get("id") or "").lower())
        if m:
            max_p = max(max_p, int(m.group(3)))
    return f"{vid}.p{max_p + 1}"


def _find_preview_image(
    part_dir: Path,
    stl_rel: str | None = None,
    aliases: list[str] | None = None,
    *,
    allow_generic_fallback: bool = True,
) -> Path | None:
    """Locate an existing iso render or parts-map PNG for thumbnail capture."""
    preview_dir = part_dir / "preview"
    stems: list[str] = []
    if stl_rel:
        stems.append(Path(stl_rel).stem)
    for a in aliases or []:
        if a:
            stems.append(a.lower())

    if preview_dir.is_dir():
        for stem in stems:
            for suffix in ("_iso.png", "_iso_back.png", "_front.png"):
                cand = preview_dir / f"{stem}{suffix}"
                if cand.is_file():
                    return cand
        for alias in (aliases or []):
            al = alias.lower()
            matches = sorted(preview_dir.glob(f"*{al}*_iso.png"))
            if matches:
                return matches[0]
        if allow_generic_fallback:
            isos = sorted(preview_dir.glob("*_iso.png"), key=lambda p: p.stat().st_mtime, reverse=True)
            if isos:
                return isos[0]

    docs_dir = part_dir / "docs"
    if docs_dir.is_dir():
        for alias in (aliases or []):
            al = alias.lower()
            for pat in (f"*{al}*parts-map*.png", f"*{al}*.png"):
                matches = sorted(docs_dir.glob(pat))
                if matches:
                    return matches[0]
        if allow_generic_fallback:
            maps = sorted(docs_dir.glob("*parts-map*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
            if maps:
                return maps[0]
    return None


def _save_thumbnail(src_image: Path, dst_thumb: Path, size: tuple[int, int] = (320, 200)) -> bool:
    if Image is None or not src_image.is_file():
        return False
    dst_thumb.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_image) as im:
        rgb = im.convert("RGB")
        contained = ImageOps.contain(rgb, size, method=Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", size, "#FFFFFF")
        x = (size[0] - contained.width) // 2
        y = (size[1] - contained.height) // 2
        canvas.paste(contained, (x, y))
        canvas.save(dst_thumb, format="PNG", optimize=True)
    return True


def _render_stl_thumbnail(stl_path: Path, dst_thumb: Path) -> bool:
    """Optional OpenSCAD iso render when no preview PNG exists."""
    osc = shutil.which(os.environ.get("OPENSCAD", "openscad"))
    if not osc or not stl_path.is_file():
        return False
    dst_thumb.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="versions-thumb-") as td:
        scad = Path(td) / "view.scad"
        raw_png = Path(td) / "iso.png"
        scad.write_text(f'import("{stl_path.resolve().as_posix()}");\n', encoding="utf-8")
        proc = subprocess.run(
            [
                osc,
                "-o",
                str(raw_png),
                "--imgsize=480,300",
                "--viewall",
                "--autocenter",
                "--camera=0,0,0,55,0,25,0",
                "--colorscheme=Tomorrow",
                str(scad),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0 or not raw_png.is_file() or raw_png.stat().st_size == 0:
            return False
        return _save_thumbnail(raw_png, dst_thumb)


def _render_git_stl_thumbnail(repo_root: Path, commit: str, repo_rel_stl: str, dst_thumb: Path) -> bool:
    """Optional OpenSCAD iso render from a historical Git commit."""
    osc = shutil.which(os.environ.get("OPENSCAD", "openscad"))
    if not osc or not commit or not repo_rel_stl:
        return False
    rc, blob = _git(repo_root, "show", f"{commit}:{repo_rel_stl}", binary=True)
    if rc != 0 or not blob:
        return False
    with tempfile.TemporaryDirectory(prefix="versions-git-stl-") as td:
        tmp_stl = Path(td) / Path(repo_rel_stl).name
        tmp_stl.write_bytes(blob)
        return _render_stl_thumbnail(tmp_stl, dst_thumb)


def record_version(
    part_dir: Path,
    *,
    slug: str,
    version_id: str | None = None,
    variant: str | None = None,
    deboss: str | None = None,
    status: str = "draft",
    note: str = "",
    stl: str | None = None,
    qa: str | None = None,
    legacy_code: str | None = None,
    aliases: list[str] | None = None,
    print_attempt: bool = False,
    plate: str | None = None,
    date_str: str | None = None,
    render_sheet: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Record a new geometry version (`vN` / `vNa`) or a print attempt (`vN.pM`)."""
    part_dir = part_dir.resolve()
    if status not in MUTABLE_RECORD_STATUSES:
        raise ValueError(
            f"status {status!r} cannot be set directly by `record`; physical `passed` requires "
            "`CONFIRMED=1 bench.sh passed` or `sync-tag --passed-tag ...` with a human-attested QA record."
        )
    meta = _spec_meta(part_dir)
    repo = find_repo_root(part_dir)
    doc = load_ledger(part_dir) or {
        "schema": SCHEMA,
        "part_id": meta["part_id"],
        "handle": meta["handle"],
        "title": meta["title"],
        "current": None,
        "versions": [],
    }
    versions: list[dict[str, Any]] = [v for v in doc.get("versions", []) if isinstance(v, dict)]
    today = date_str or dt.date.today().isoformat()

    if print_attempt:
        target_id = validate_version_id(version_id) if version_id else str(doc.get("current") or "").lower()
        target = next((v for v in versions if str(v.get("id") or "").lower() == target_id), None)
        if target is None:
            raise ValueError("cannot record a print attempt before a geometry version exists; record a v1 first")
        pid = _next_print_id(target)
        p_entry: dict[str, Any] = {
            "id": pid,
            "date": today,
            "status": status,
        }
        if plate:
            p_entry["plate"] = plate
        if qa:
            p_entry["qa"] = qa
        if slug:
            p_entry["slug"] = normalize_slug(slug)
        if note:
            p_entry["note"] = note.strip()
        target.setdefault("prints", []).append(p_entry)
        doc["versions"] = versions
        _dump_yaml(part_dir / LEDGER_NAME, doc)
        if render_sheet:
            render_contact_sheet(part_dir)
        return doc, p_entry

    norm_slug = normalize_slug(slug)
    vid = validate_version_id(version_id) if version_id else _next_version_id(versions, variant=variant)
    if any(str(v.get("id") or "").lower() == vid for v in versions):
        raise ValueError(f"version {vid} already exists in {part_dir / LEDGER_NAME}")

    stl_rel = stl or meta.get("primary_stl")
    stl_path = (part_dir / stl_rel) if stl_rel else None
    if stl_path and not stl_path.is_file():
        stl_path = None
    gid = geom_id_of(stl_path) if stl_path else None

    rc, commit = _git(repo, "rev-parse", "HEAD")
    commit_sha = commit if rc == 0 and commit else None

    entry: dict[str, Any] = {
        "id": vid,
        "slug": norm_slug,
        "deboss": (deboss or default_deboss(vid)).strip().upper(),
        "date": today,
        "status": status,
    }
    if legacy_code:
        entry["legacy_code"] = legacy_code.strip()
    if aliases:
        entry["aliases"] = [a.strip() for a in aliases if a.strip()]
    if note:
        entry["note"] = note.strip()
    if commit_sha:
        entry["commit"] = commit_sha
    if stl_rel:
        entry["stl"] = stl_rel
    if gid:
        entry["geom_id"] = gid
    if qa:
        entry["qa"] = qa

    thumb_rel = f"{CACHE_DIR_NAME}/{vid}.png"
    thumb_dst = part_dir / thumb_rel
    src_img = _find_preview_image(part_dir, stl_rel, _entry_aliases(entry))
    captured = False
    if src_img:
        captured = _save_thumbnail(src_img, thumb_dst)
    elif stl_path:
        captured = _render_stl_thumbnail(stl_path, thumb_dst)
    if captured:
        entry["thumbnail"] = thumb_rel

    versions.append(entry)
    versions.sort(key=lambda r: version_sort_key(str(r.get("id") or "")))
    doc["part_id"] = meta["part_id"]
    doc["handle"] = meta["handle"]
    doc["title"] = meta["title"]
    doc["current"] = vid
    doc["versions"] = versions
    _dump_yaml(part_dir / LEDGER_NAME, doc)
    if render_sheet:
        render_contact_sheet(part_dir)
    return doc, entry


def _is_human_attested_passed(qa_path: Path) -> bool:
    doc = _load_yaml(qa_path)
    if not isinstance(doc, dict):
        return False
    outcome = doc.get("outcome")
    att = doc.get("attestation")
    if not isinstance(outcome, dict) or outcome.get("state") != "passed":
        return False
    if not isinstance(att, dict):
        return False
    return bool(att.get("by") and att.get("at") and att.get("method") == "physical-observation")


def sync_tag(
    part_dir: Path,
    *,
    tag: str,
    status: str,
    version_ref: str | None = None,
    qa_path: str | None = None,
    note: str | None = None,
    render_sheet: bool = True,
) -> dict[str, Any] | None:
    """Sync a `green/*` or human-attested `passed/*` tag into `<part>/versions.yaml` if present."""
    part_dir = part_dir.resolve()
    doc = load_ledger(part_dir)
    if not doc:
        return None
    if status not in ("green", "passed"):
        raise ValueError("sync-tag status must be 'green' or 'passed'")
    repo = find_repo_root(part_dir)
    rc, tag_commit = _git(repo, "rev-list", "-n", "1", f"refs/tags/{tag}")
    if rc != 0 or not tag_commit:
        raise ValueError(f"git tag does not exist: {tag}")
    if status == "passed":
        if not tag.startswith("passed/"):
            raise ValueError(f"passed status requires a passed/* tag (got {tag!r})")
        if not qa_path:
            raise ValueError("passed status requires --qa pointing to the human-attested QA record")
        qa_full = Path(qa_path) if Path(qa_path).is_absolute() else (part_dir / qa_path)
        if not qa_full.is_file():
            qa_full = repo / qa_path
        if not _is_human_attested_passed(qa_full):
            raise ValueError(f"QA record is not human-attested outcome.state=passed: {qa_path}")

    ref = version_ref or "current"
    entry, _, _ = resolve_in_part(part_dir, ref)
    if entry is None:
        return None
    entry["status"] = status
    entry["tag"] = tag
    entry["commit"] = tag_commit
    if qa_path:
        qa_full = Path(qa_path) if Path(qa_path).is_absolute() else (repo / qa_path)
        if qa_full.is_file():
            entry["qa"] = _rel_to(qa_full, part_dir)
    if note:
        entry["note"] = note.strip()
    _dump_yaml(part_dir / LEDGER_NAME, doc)
    if render_sheet:
        render_contact_sheet(part_dir)
    return entry


# ---------------------------------------------------------------------------
# Visual contact-sheet renderer (`<part>/VERSIONS.png`)
# ---------------------------------------------------------------------------


def _load_font(size: int, bold: bool = False) -> Any:
    if ImageFont is None:
        return None
    paths = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REGULAR
    for p in paths:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _truncate_lines(text: str, width: int, max_lines: int) -> list[str]:
    if not text:
        return []
    lines = textwrap.wrap(text.strip(), width=width)
    if len(lines) <= max_lines:
        return lines
    clipped = lines[:max_lines]
    clipped[-1] = clipped[-1][: max(1, width - 1)].rstrip(" .,;:-") + "…"
    return clipped


def _resolve_thumbnail(
    part_dir: Path,
    entry: dict[str, Any],
    *,
    is_current: bool = False,
    render_missing: bool = False,
) -> Path | None:
    vid = str(entry.get("id") or "v1").lower()
    thumb_rel = entry.get("thumbnail") or f"{CACHE_DIR_NAME}/{vid}.png"
    thumb_path = part_dir / thumb_rel
    if thumb_path.is_file():
        return thumb_path

    aliases = _entry_aliases(entry)
    stl_rel = entry.get("stl") if isinstance(entry.get("stl"), str) else None
    disk_stl = (part_dir / stl_rel) if stl_rel else None
    disk_matches_geom = bool(
        disk_stl
        and disk_stl.is_file()
        and (not entry.get("geom_id") or geom_id_of(disk_stl) == entry.get("geom_id"))
    )

    # 1. Exact stem/alias preview only when on-disk STL matches this version's geom (or it is current)
    if is_current or disk_matches_geom:
        src = _find_preview_image(part_dir, stl_rel, aliases, allow_generic_fallback=is_current)
        if src and _save_thumbnail(src, thumb_path):
            return thumb_path

    # 2. Render exact geometry: disk STL if matching, otherwise exact historical commit STL
    if render_missing:
        if disk_matches_geom and disk_stl is not None:
            if _render_stl_thumbnail(disk_stl, thumb_path):
                return thumb_path
        commit = entry.get("commit")
        if isinstance(commit, str) and stl_rel:
            repo = find_repo_root(part_dir)
            repo_rel_stl = _rel_to(part_dir / stl_rel, repo)
            if _render_git_stl_thumbnail(repo, commit, repo_rel_stl, thumb_path):
                return thumb_path
        if disk_stl is not None and disk_stl.is_file():
            if _render_stl_thumbnail(disk_stl, thumb_path):
                return thumb_path

    # 3. Alias-specific preview/parts-map fallback (never steal another version's generic preview)
    src = _find_preview_image(part_dir, stl_rel if disk_matches_geom else None, aliases, allow_generic_fallback=is_current)
    if src and _save_thumbnail(src, thumb_path):
        return thumb_path
    return None


def _draw_pill(draw: Any, x: int, y: int, text: str, font: Any, bg: str, fg: str, align_right: bool = False) -> int:
    """Draw a properly measured rounded badge pill; returns pill width."""
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad_x, pad_y = 9, 5
    w = tw + pad_x * 2
    h = max(22, th + pad_y * 2)
    x0 = (x - w) if align_right else x
    draw.rounded_rectangle([x0, y, x0 + w, y + h], radius=5, fill=bg)
    tx = x0 + pad_x - bbox[0]
    ty = y + (h - th) // 2 - bbox[1]
    draw.text((tx, ty), text, fill=fg, font=font)
    return w


def _fit_text(draw: Any, text: str, font: Any, max_w: int) -> str:
    """Truncate text cleanly to fit inside max_w pixels."""
    if not text:
        return ""
    bbox = draw.textbbox((0, 0), text, font=font)
    if (bbox[2] - bbox[0]) <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand = text[:mid].rstrip() + "…"
        cb = draw.textbbox((0, 0), cand, font=font)
        if (cb[2] - cb[0]) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return (text[:lo].rstrip() + "…") if lo > 0 else "…"


def render_contact_sheet(
    part_dir: Path,
    *,
    out_path: Path | None = None,
    render_missing: bool = False,
) -> Path:
    """Stitch `<part>/VERSIONS.png` from `<part>/versions.yaml` and thumbnails."""
    if Image is None:
        raise RuntimeError("Pillow (PIL) is required to render VERSIONS.png")
    part_dir = part_dir.resolve()
    doc = load_ledger(part_dir)
    if not doc:
        raise FileNotFoundError(f"no {LEDGER_NAME} found in {part_dir}")

    versions = [v for v in doc.get("versions", []) if isinstance(v, dict)]
    cur_id = str(doc.get("current") or "").lower()
    dst = out_path or (part_dir / SHEET_NAME)

    cols = min(4, max(1, len(versions)))
    rows = max(1, math.ceil(max(1, len(versions)) / cols))
    card_w, card_h = 340, 336
    gap = 18
    margin = 24
    header_h = 84

    width = margin * 2 + cols * card_w + (cols - 1) * gap
    height = header_h + margin + rows * card_h + (rows - 1) * gap + margin

    img = Image.new("RGB", (width, height), "#F4F6F9")
    draw = ImageDraw.Draw(img)

    f_title = _load_font(22, bold=True)
    f_sub = _load_font(13, bold=False)
    f_badge = _load_font(12, bold=True)
    f_card_title = _load_font(15, bold=True)
    f_meta = _load_font(11, bold=False)
    f_note = _load_font(12, bold=False)
    f_placeholder = _load_font(14, bold=True)

    # Header band
    draw.rectangle([0, 0, width, header_h], fill="#1C2530")
    handle = str(doc.get("handle") or part_dir.name)
    title = str(doc.get("title") or handle)
    max_header_w = width - margin * 2
    header_title = _fit_text(draw, f"{title}  [{handle}]", f_title, max_header_w)
    draw.text((margin, 16), header_title, fill="#FFFFFF", font=f_title)

    cur_entry = next((v for v in versions if str(v.get("id") or "").lower() == cur_id), versions[-1] if versions else None)
    cur_desc = f"{cur_entry.get('id')} ({cur_entry.get('slug')})" if cur_entry else "none"
    subtitle = _fit_text(
        draw,
        f"part_id: {doc.get('part_id') or part_dir.name}   ·   "
        f"{len(versions)} version{'s' if len(versions) != 1 else ''}   ·   "
        f"current: {cur_desc}   ·   point by: \"{handle} vN\"",
        f_sub,
        max_header_w,
    )
    draw.text((margin, 50), subtitle, fill="#C7D2E0", font=f_sub)

    if not versions:
        draw.text((margin, header_h + 24), "No versions recorded yet.", fill="#455A64", font=f_card_title)
        dst.parent.mkdir(parents=True, exist_ok=True)
        img.save(dst, format="PNG", optimize=True)
        return dst

    for idx, entry in enumerate(versions):
        row = idx // cols
        col = idx % cols
        x0 = margin + col * (card_w + gap)
        y0 = header_h + margin + row * (card_h + gap)
        x1 = x0 + card_w
        y1 = y0 + card_h

        vid = str(entry.get("id") or f"v{idx + 1}").lower()
        is_current = vid == cur_id
        border_col = "#1565C0" if is_current else "#D4DCE6"
        border_w = 3 if is_current else 1

        draw.rounded_rectangle([x0, y0, x1, y1], radius=10, fill="#FFFFFF", outline=border_col, width=border_w)

        # Thumbnail box
        tx0, ty0 = x0 + 12, y0 + 12
        tw, th = card_w - 24, 192
        tx1, ty1 = tx0 + tw, ty0 + th
        draw.rounded_rectangle([tx0, ty0, tx1, ty1], radius=6, fill="#EDF1F5", outline="#E1E7EF", width=1)

        thumb = _resolve_thumbnail(part_dir, entry, is_current=is_current, render_missing=render_missing)
        if thumb and thumb.is_file():
            try:
                with Image.open(thumb) as tim:
                    fitted = ImageOps.contain(tim.convert("RGB"), (tw - 4, th - 4), method=Image.Resampling.LANCZOS)
                    px = tx0 + (tw - fitted.width) // 2
                    py = ty0 + (th - fitted.height) // 2
                    img.paste(fitted, (px, py))
            except OSError:
                thumb = None
        if not thumb:
            deb = str(entry.get("deboss") or vid.upper())
            draw.text((tx0 + 18, ty0 + 72), deb, fill="#78909C", font=f_title)
            geom = entry.get("geom_id") or "no cached render"
            draw.text((tx0 + 18, ty0 + 104), f"geom: {geom}", fill="#90A4AE", font=f_meta)

        # Top-left pill: version ID (+ CURRENT)
        deb_label = str(entry.get("deboss") or vid.upper())
        pill_text = f"{vid.upper()}" + (f" · {deb_label}" if deb_label.lower() != vid else "")
        pill_w = _draw_pill(draw, tx0 + 8, ty0 + 8, pill_text, f_badge, "#1C2530", "#FFFFFF")

        if is_current:
            _draw_pill(draw, tx0 + 8 + pill_w + 6, ty0 + 8, "CURRENT", f_badge, "#1565C0", "#FFFFFF")

        # Top-right pill: status
        status = str(entry.get("status") or "draft").lower()
        bg, fg = _STATUS_COLORS.get(status, ("#607D8B", "#FFFFFF"))
        _draw_pill(draw, tx1 - 8, ty0 + 8, status.upper(), f_badge, bg, fg, align_right=True)

        # Body text
        by = ty1 + 10
        slug = str(entry.get("slug") or "")
        card_heading = f"{vid} — {slug}" if slug else vid
        if len(card_heading) > 36:
            card_heading = card_heading[:35] + "…"
        draw.text((x0 + 14, by), card_heading, fill="#102027", font=f_card_title)

        meta_bits: list[str] = []
        if entry.get("date"):
            meta_bits.append(str(entry["date"]))
        aliases = _entry_aliases(entry)
        if aliases:
            meta_bits.append("alias: " + ",".join(aliases[:2]))
        if entry.get("commit"):
            meta_bits.append("#" + str(entry["commit"])[:7])
        elif entry.get("geom_id"):
            meta_bits.append("geom " + str(entry["geom_id"]))
        prints = entry.get("prints") or []
        if prints:
            meta_bits.append(f"{len(prints)} print{'s' if len(prints) != 1 else ''}")
        meta_line = " · ".join(meta_bits)
        if len(meta_line) > 50:
            meta_line = meta_line[:49] + "…"
        draw.text((x0 + 14, by + 22), meta_line, fill="#546E7A", font=f_meta)

        note_text = str(entry.get("note") or "")
        note_lines = _truncate_lines(note_text, width=42, max_lines=3)
        for li, line in enumerate(note_lines):
            draw.text((x0 + 14, by + 42 + li * 16), line, fill="#263238", font=f_note)

    dst.parent.mkdir(parents=True, exist_ok=True)
    img.save(dst, format="PNG", optimize=True)
    return dst


# ---------------------------------------------------------------------------
# Backfill from existing QA / STL / version.yaml / Git tags
# ---------------------------------------------------------------------------


def _extract_legacy_code(text: str) -> str | None:
    m = LEGACY_CODE_RE.search(text or "")
    return m.group(1).lower() if m else None


def _date_from_text(text: str) -> str | None:
    m = DATE_RE.search(text or "")
    return m.group(1) if m else None


def _read_qa_summary(qa_file: Path) -> dict[str, Any]:
    doc = _load_yaml(qa_file)
    raw = qa_file.read_text(encoding="utf-8", errors="replace") if qa_file.is_file() else ""
    if not isinstance(doc, dict):
        # Fallback for unparsed YAML notes (e.g. historical founder notes with unquoted colons)
        d = _date_from_text(qa_file.name) or _date_from_text(raw) or ""
        return {
            "date": d,
            "code": _extract_legacy_code(qa_file.stem),
            "status": "reported",
            "note": raw.strip().splitlines()[0][:140] if raw.strip() else qa_file.stem,
            "objective": "",
            "commit": None,
            "geom_id": None,
            "stl": None,
            "passed_attested": False,
        }

    # Structured iteration record
    it_id = str(doc.get("iteration_id") or qa_file.stem)
    code = _extract_legacy_code(it_id) or _extract_legacy_code(qa_file.stem)
    date = _date_from_text(it_id) or _date_from_text(qa_file.name) or str(doc.get("date") or "")[:10]
    objective = str(doc.get("objective") or doc.get("summary") or doc.get("title") or "").strip()

    outcome = doc.get("outcome") if isinstance(doc.get("outcome"), dict) else {}
    raw_state = str(outcome.get("state") or doc.get("state") or "").strip().lower()
    passed_attested = _is_human_attested_passed(qa_file)

    reports = doc.get("reports") if isinstance(doc.get("reports"), list) else []
    report_words = ""
    reading = ""
    for r in reversed(reports):
        if isinstance(r, dict):
            if r.get("reading") and not reading:
                reading = str(r.get("reading")).strip()
            w = r.get("words") or r.get("verbatim") or r.get("summary")
            if w and not report_words:
                report_words = str(w).strip()

    if passed_attested:
        status = "passed"
    elif raw_state in ("failed", "fail"):
        status = "failed"
    elif raw_state in ("reported", "printed"):
        status = raw_state
    elif raw_state == "planned":
        status = "planned"
    elif reports or doc.get("verdict") or doc.get("findings") or doc.get("fit"):
        status = "reported"
    else:
        status = "reported" if "founder-" in qa_file.name else "planned"

    artifact = doc.get("artifact") if isinstance(doc.get("artifact"), dict) else {}
    source = artifact.get("source") if isinstance(artifact.get("source"), dict) else {}
    commit = source.get("commit") if isinstance(source.get("commit"), str) else None
    models = artifact.get("models") if isinstance(artifact.get("models"), list) else []
    geom_id = None
    stl_rel = None
    if models and isinstance(models[0], dict):
        geom_id = models[0].get("geom_id")
        mp = models[0].get("path")
        if isinstance(mp, str) and "/stl/" in mp:
            stl_rel = "stl/" + mp.split("/stl/", 1)[1]

    note_bits: list[str] = []
    if reading:
        note_bits.append(f"[{reading}]")
    if report_words:
        note_bits.append(report_words.replace("\n", " "))
    elif objective:
        note_bits.append(objective.replace("\n", " "))
    elif isinstance(doc.get("notes"), str):
        note_bits.append(doc["notes"].replace("\n", " "))
    note = " ".join(note_bits).strip()
    if len(note) > 150:
        note = note[:149].rstrip() + "…"

    return {
        "iteration_id": it_id,
        "date": date,
        "code": code,
        "status": status,
        "note": note,
        "objective": objective,
        "commit": commit,
        "geom_id": geom_id,
        "stl": stl_rel,
        "passed_attested": passed_attested,
    }


def _git_passed_tags(repo: Path) -> list[tuple[str, str]]:
    rc, out = _git(repo, "for-each-ref", "--format=%(refname:short)\t%(objectname)", "refs/tags/passed/*")
    if rc != 0 or not out:
        return []
    rows = []
    for line in out.splitlines():
        if "\t" in line:
            tag, sha = line.split("\t", 1)
            rows.append((tag.strip(), sha.strip()))
    return rows


def backfill_part(
    part_dir: Path,
    *,
    write: bool = False,
    force: bool = False,
    render_sheet: bool = False,
    render_missing: bool = False,
) -> dict[str, Any]:
    """Build a `<part>/versions.yaml` proposal from existing QA/STL/spec/version.yaml evidence."""
    part_dir = part_dir.resolve()
    meta = _spec_meta(part_dir)
    repo = find_repo_root(part_dir)

    # Read optional car-venture singular version.yaml as read-only hint (never modified)
    car_ver = _load_yaml(part_dir / "version.yaml")
    car_ver = car_ver if isinstance(car_ver, dict) else {}

    # Collect structured iterations + legacy founder notes + STL variants
    qa_iter_dir = part_dir / "qa" / "iterations"
    iter_files = sorted(qa_iter_dir.glob("*.yaml")) if qa_iter_dir.is_dir() else []

    qa_dir = part_dir / "qa"
    founder_files = sorted(qa_dir.glob("founder-*.yaml")) if qa_dir.is_dir() else []

    stl_dir = part_dir / "stl"
    stl_files = sorted(stl_dir.glob("*.stl")) if stl_dir.is_dir() else []

    # Group evidence by legacy revision code when present; otherwise by iteration / STL stem.
    buckets: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def ensure_bucket(key: str, *, date: str, code: str | None) -> dict[str, Any]:
        if key not in buckets:
            buckets[key] = {
                "key": key,
                "code": code,
                "date": date or "",
                "status": "draft",
                "notes": [],
                "objectives": [],
                "commits": [],
                "geoms": [],
                "stls": [],
                "qas": [],
                "prints": [],
                "passed_attested": False,
                "aliases": [],
            }
            order.append(key)
        b = buckets[key]
        if date and (not b["date"] or date < b["date"]):
            b["date"] = date
        return b

    # 1. Structured qa/iterations/*.yaml (authoritative print/iteration log)
    for qf in iter_files:
        info = _read_qa_summary(qf)
        code = info.get("code")
        key = f"code:{code}" if code else f"iter:{qf.stem}"
        b = ensure_bucket(key, date=info.get("date") or "", code=code)
        rel_qa = _rel_to(qf, part_dir)
        b["qas"].append(rel_qa)
        if info.get("iteration_id") and info["iteration_id"] != code:
            b["aliases"].append(info["iteration_id"])
        if info.get("note"):
            b["notes"].append(info["note"])
        if info.get("objective"):
            b["objectives"].append(info["objective"])
        if info.get("commit"):
            b["commits"].append(info["commit"])
        if info.get("geom_id"):
            b["geoms"].append(info["geom_id"])
        if info.get("stl"):
            b["stls"].append(info["stl"])
        if info.get("passed_attested"):
            b["passed_attested"] = True
            b["status"] = "passed"
        elif b["status"] != "passed":
            b["status"] = info["status"]
        b["prints"].append(
            {
                "date": info.get("date") or "",
                "qa": rel_qa,
                "status": info["status"],
                "note": info.get("note") or "",
            }
        )

    # 2. Supplementary founder-*.yaml notes (fill gaps for legacy revisions without qa/iterations)
    for ff in founder_files:
        code = _extract_legacy_code(ff.stem)
        if not code:
            continue
        key = f"code:{code}"
        info = _read_qa_summary(ff)
        b = ensure_bucket(key, date=info.get("date") or "", code=code)
        rel_qa = _rel_to(ff, part_dir)
        if rel_qa not in b["qas"]:
            b["qas"].append(rel_qa)
        if info.get("note") and not b["notes"]:
            b["notes"].append(info["note"])
        if b["status"] == "draft":
            b["status"] = info["status"]

    # 3. Distinct variant STLs (e.g. --gd4, --gd5, --gd6, --gd7, --kc6-r52, --wc1)
    for sf in stl_files:
        stem = sf.stem
        rel_stl = _rel_to(sf, part_dir)
        gid = geom_id_of(sf)
        code = _extract_legacy_code(stem)
        # Recover real git commit date for undated STLs when available
        rc_d, git_date = _git(repo, "log", "-1", "--format=%cs", "--", _rel_to(sf, repo))
        stl_date = git_date.splitlines()[0].strip() if (rc_d == 0 and git_date.strip()) else ""
        if "--" in stem:
            suffix = stem.split("--", 1)[1]
            key = f"code:{code}" if code else f"stl:{suffix}"
            b = ensure_bucket(key, date=stl_date, code=code or suffix)
            if rel_stl not in b["stls"]:
                b["stls"].append(rel_stl)
            if gid and gid not in b["geoms"]:
                b["geoms"].append(gid)
            if suffix not in b["aliases"] and suffix != code:
                b["aliases"].append(suffix)
        elif not buckets:
            # Single-STL part with no QA iterations yet
            key = f"stl:{stem}"
            b = ensure_bucket(key, date=stl_date, code=code)
            b["stls"].append(rel_stl)
            if gid:
                b["geoms"].append(gid)

    # Ensure primary STL is attached to the latest bucket if missing
    if not buckets:
        key = f"part:{part_dir.name}"
        b = ensure_bucket(key, date=str(car_ver.get("created") or dt.date.today().isoformat()), code=_extract_legacy_code(part_dir.name))
        if meta.get("primary_stl"):
            ps = part_dir / str(meta["primary_stl"])
            b["stls"].append(str(meta["primary_stl"]))
            if ps.is_file():
                b["geoms"].append(geom_id_of(ps))

    # Sort buckets naturally: when entries share a numeric code series (e.g. kc1..kc6, gd4..gd7,
    # fa1..fa23), preserve numeric revision order even if one STL has no QA date; otherwise sort
    # chronologically by date.
    prefix_counts: dict[str, int] = {}
    for k in order:
        code = (buckets[k].get("code") or "").lower()
        m = re.fullmatch(r"([a-z]+)(\d+)([a-z]?)", code)
        if m:
            prefix_counts[m.group(1)] = prefix_counts.get(m.group(1), 0) + 1
    dominant_prefix = max(prefix_counts, key=prefix_counts.get) if prefix_counts else None

    def _bucket_sort_key(k: str) -> tuple[Any, ...]:
        b = buckets[k]
        code = (b.get("code") or "").lower()
        m = re.fullmatch(r"([a-z]+)(\d+)([a-z]?)", code)
        if m and dominant_prefix and m.group(1) == dominant_prefix and prefix_counts[dominant_prefix] >= 2:
            return (0, int(m.group(2)), m.group(3), b["date"] or "9999-99-99", k)
        return (1, b["date"] or "9999-99-99", m.group(1) if m else "", int(m.group(2)) if m else 0, m.group(3) if m else "", k)

    sorted_keys = sorted(order, key=_bucket_sort_key)

    # Check git passed/* tags for matching commit SHAs
    passed_by_commit = {sha: tag for tag, sha in _git_passed_tags(repo)}
    rc, head_sha = _git(repo, "rev-parse", "HEAD")
    head_sha = head_sha if rc == 0 and head_sha else None

    entries: list[dict[str, Any]] = []
    for idx, k in enumerate(sorted_keys, start=1):
        b = buckets[k]
        vid = f"v{idx}"
        code = b.get("code")
        # Derive a clean memory slug from objective / filename / title
        phrase = (
            (b["objectives"][0] if b["objectives"] else "")
            or (b["notes"][0] if b["notes"] else "")
            or meta["title"]
        )
        # Prefer descriptive filename hints when available (e.g. 2026-12-03-starter-a-i1 -> starter-a)
        fallback = code or part_dir.name
        if b["qas"]:
            qstem = Path(b["qas"][0]).stem
            qstem = re.sub(r"^20\d{2}-\d{2}-\d{2}-?", "", qstem)
            qstem = re.sub(r"-i\d+$", "", qstem)
            if qstem and qstem.lower() != (code or "").lower() and not LEGACY_CODE_RE.fullmatch(qstem):
                fallback = qstem
        slug = slug_from_phrase(phrase, fallback=fallback)

        # Preserve real historical physical deboss if legacy code existed; otherwise V<N>
        deboss_mark = code.upper() if code and len(code) <= 6 else default_deboss(vid)
        commit_sha = b["commits"][-1] if b["commits"] else None
        stl_rel = b["stls"][-1] if b["stls"] else None
        geom = b["geoms"][-1] if b["geoms"] else None

        if idx == len(sorted_keys):
            if not stl_rel and meta.get("primary_stl"):
                stl_rel = str(meta["primary_stl"])
            if not geom and stl_rel and (part_dir / stl_rel).is_file():
                geom = geom_id_of(part_dir / stl_rel)
            if not commit_sha and head_sha:
                commit_sha = head_sha

        entry: dict[str, Any] = {
            "id": vid,
            "slug": slug,
            "deboss": deboss_mark,
            "date": b["date"] or str(car_ver.get("created") or dt.date.today().isoformat()),
            "status": b["status"],
        }
        if code:
            entry["legacy_code"] = code
        extra_aliases = [a for a in dict.fromkeys(b["aliases"]) if a.lower() not in {vid, (code or "").lower()}]
        if extra_aliases:
            entry["aliases"] = extra_aliases[:6]
        if b["notes"]:
            entry["note"] = b["notes"][-1]
        elif b["objectives"]:
            entry["note"] = b["objectives"][-1][:150]
        if commit_sha:
            entry["commit"] = commit_sha
            if commit_sha in passed_by_commit and b["passed_attested"]:
                entry["tag"] = passed_by_commit[commit_sha]
        if stl_rel:
            entry["stl"] = stl_rel
        if geom:
            entry["geom_id"] = geom
        if b["qas"]:
            entry["qa"] = b["qas"][-1]
        if len(b["prints"]) > 1:
            entry["prints"] = [
                {
                    "id": f"{vid}.p{pi}",
                    **{pk: pv for pk, pv in pr.items() if pv},
                }
                for pi, pr in enumerate(b["prints"], start=1)
            ]
        entries.append(entry)

    doc: dict[str, Any] = {
        "schema": SCHEMA,
        "part_id": meta["part_id"],
        "handle": meta["handle"],
        "title": meta["title"],
        "current": entries[-1]["id"] if entries else None,
        "versions": entries,
    }

    ledger_path = part_dir / LEDGER_NAME
    if write:
        if ledger_path.is_file() and not force:
            raise FileExistsError(f"{ledger_path} already exists (pass --force to overwrite)")
        _dump_yaml(ledger_path, doc)
        if render_sheet:
            render_contact_sheet(part_dir, render_missing=render_missing)
    return doc


# ---------------------------------------------------------------------------
# CLI formatting
# ---------------------------------------------------------------------------


def _format_table(part_dir: Path, doc: dict[str, Any]) -> str:
    handle = doc.get("handle") or part_dir.name
    title = doc.get("title") or handle
    cur = str(doc.get("current") or "").lower()
    sheet = part_dir / SHEET_NAME
    lines = [
        f"{title}  ({handle} · {doc.get('part_id') or part_dir.name})",
        f"  ledger: {part_dir / LEDGER_NAME}",
        f"  sheet:  {sheet if sheet.is_file() else '(not rendered yet — run: versions.py render ' + str(part_dir) + ')'}",
        "",
        f"  {'CUR':<3} {'ID':<5} {'DEBOSS':<7} {'MEMORY SLUG':<26} {'STATUS':<9} {'DATE':<10} {'ALIAS':<10} {'COMMIT/GEOM':<10} NOTE",
        f"  {'-'*3} {'-'*5} {'-'*7} {'-'*26} {'-'*9} {'-'*10} {'-'*10} {'-'*10} {'-'*28}",
    ]
    for v in doc.get("versions", []):
        if not isinstance(v, dict):
            continue
        vid = str(v.get("id") or "")
        mark = "*" if vid.lower() == cur else ""
        deb = str(v.get("deboss") or "")[:7]
        slug = str(v.get("slug") or "")[:26]
        st = str(v.get("status") or "")[:9]
        dt_s = str(v.get("date") or "")[:10]
        al = ",".join(_entry_aliases(v))[:10]
        ptr = str(v.get("commit") or "")[:7] or str(v.get("geom_id") or "")[:8]
        note = str(v.get("note") or "")
        if len(note) > 60:
            note = note[:59] + "…"
        lines.append(f"  {mark:<3} {vid:<5} {deb:<7} {slug:<26} {st:<9} {dt_s:<10} {al:<10} {ptr:<10} {note}")
        for pr in v.get("prints") or []:
            if isinstance(pr, dict):
                pid = str(pr.get("id") or "")
                pst = str(pr.get("status") or "")[:9]
                pdt = str(pr.get("date") or "")[:10]
                pnote = str(pr.get("note") or "")[:55]
                lines.append(f"      └─ {pid:<8} {'':<29} {pst:<9} {pdt:<10} {'':<21} {pnote}")
    return "\n".join(lines)


def _cmd_list(args: argparse.Namespace) -> int:
    target = Path(args.target).resolve() if args.target else None
    if target and ((target / LEDGER_NAME).is_file() or (target / "spec.yaml").is_file()):
        doc = load_ledger(target)
        if not doc:
            print(f"No {LEDGER_NAME} in {target}. Run: versions.py backfill {target} --write", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"part_dir": str(target), **doc}, indent=2))
        else:
            print(_format_table(target, doc))
        return 0

    root = Path(args.root).resolve() if args.root else (target or find_repo_root(Path.cwd()))
    ledgers = discover_ledgers(root, match=args.match)
    if args.json:
        print(json.dumps([{"part_dir": str(p), **d} for p, d in ledgers], indent=2))
        return 0
    if not ledgers:
        print(f"No {LEDGER_NAME} files found under {root}" + (f" matching {args.match!r}" if args.match else ""))
        return 0
    blocks = [_format_table(p, d) for p, d in ledgers]
    print("\n\n".join(blocks))
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    part_dir = Path(args.part).resolve()
    doc = load_ledger(part_dir)
    if not doc:
        print(f"No {LEDGER_NAME} in {part_dir}", file=sys.stderr)
        return 1
    v, pr, cands = resolve_in_part(part_dir, args.ref)
    if cands:
        print(f"Ambiguous version reference {args.ref!r} in {part_dir}:", file=sys.stderr)
        for c in cands:
            print(f"  - {c.get('id')} ({c.get('slug')}) alias={c.get('legacy_code')} [{c.get('status')}]", file=sys.stderr)
        return 2
    if not v:
        print(f"No version matching {args.ref!r} in {part_dir}", file=sys.stderr)
        return 1
    payload = {
        "part_dir": str(part_dir),
        "part_id": doc.get("part_id"),
        "handle": doc.get("handle"),
        "version": v,
        "print": pr,
        "contact_sheet": str(part_dir / SHEET_NAME) if (part_dir / SHEET_NAME).is_file() else None,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0
    print(f"{doc.get('handle')} {v.get('id')} ({v.get('slug')})")
    print(f"  part_dir:  {part_dir}")
    print(f"  deboss:    {v.get('deboss')}")
    if _entry_aliases(v):
        print(f"  aliases:   {', '.join(_entry_aliases(v))}")
    print(f"  status:    {v.get('status')}  (date: {v.get('date')})")
    if v.get("note"):
        print(f"  note:      {v.get('note')}")
    if v.get("commit"):
        print(f"  commit:    {v.get('commit')}")
    if v.get("tag"):
        print(f"  tag:       {v.get('tag')}")
    if v.get("stl"):
        print(f"  stl:       {v.get('stl')}  (geom: {v.get('geom_id') or 'unknown'})")
    if v.get("qa"):
        print(f"  qa:        {v.get('qa')}")
    if pr:
        print(f"  print:     {pr.get('id')} [{pr.get('status')}] {pr.get('qa') or pr.get('plate') or ''}")
    if v.get("tag"):
        print(f"  restore:   bench.sh back {v['tag']}")
    elif v.get("commit") and v.get("stl"):
        repo = find_repo_root(part_dir)
        rel_stl = _rel_to(part_dir / str(v["stl"]), repo)
        print(f"  inspect:   git show {str(v['commit'])[:12]}:{rel_stl} > /tmp/{v.get('id')}.stl")
    return 0


def _cmd_resolve(args: argparse.Namespace) -> int:
    part_dir = Path(args.part).resolve() if args.part else None
    root = Path(args.root).resolve() if args.root else find_repo_root(part_dir or Path.cwd())
    matches = resolve_across_repo(root, args.query, part_dir=part_dir)
    if args.json:
        print(json.dumps({"query": args.query, "matches": matches}, indent=2))
    if not matches:
        if not args.json:
            print(f"No version matched query: {args.query!r}", file=sys.stderr)
        return 1
    if len(matches) > 1:
        if not args.json:
            print(f"Multiple versions matched {args.query!r} — clarify which one:", file=sys.stderr)
            for m in matches:
                v = m["version"]
                print(
                    f"  - {m['handle']} {v.get('id')} ({v.get('slug')}) "
                    f"[{v.get('status')}] alias={v.get('legacy_code')}  ({m['part_dir']})",
                    file=sys.stderr,
                )
        return 2
    if not args.json:
        m = matches[0]
        v = m["version"]
        print(f"{m['handle']} {v.get('id')} ({v.get('slug')})")
        print(f"  part_dir: {m['part_dir']}")
        print(f"  deboss:   {v.get('deboss')}   status: {v.get('status')}   date: {v.get('date')}")
        if v.get("commit"):
            print(f"  commit:   {v.get('commit')}")
        if v.get("stl"):
            print(f"  stl:      {v.get('stl')}   geom: {v.get('geom_id') or '-'}")
        if v.get("qa"):
            print(f"  qa:       {v.get('qa')}")
    return 0


def _cmd_record(args: argparse.Namespace) -> int:
    doc, entry = record_version(
        Path(args.part),
        slug=args.slug,
        version_id=args.id,
        variant=args.variant,
        deboss=args.deboss,
        status=args.status,
        note=args.note or "",
        stl=args.stl,
        qa=args.qa,
        legacy_code=args.legacy_code,
        aliases=args.alias or [],
        print_attempt=args.print_attempt,
        plate=args.plate,
        date_str=args.date,
        render_sheet=not args.no_render,
    )
    if args.json:
        print(json.dumps({"recorded": entry, "current": doc.get("current")}, indent=2))
    else:
        print(f"Recorded {doc.get('handle')} {entry.get('id')} ({entry.get('slug') or args.slug}) -> {Path(args.part).resolve() / LEDGER_NAME}")
        if not args.no_render:
            print(f"Contact sheet: {Path(args.part).resolve() / SHEET_NAME}")
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    part_dir = Path(args.part).resolve()
    out = Path(args.out).resolve() if args.out else None
    dst = render_contact_sheet(part_dir, out_path=out, render_missing=args.render_missing)
    print(f"Rendered contact sheet: {dst}")
    return 0


def _cmd_backfill(args: argparse.Namespace) -> int:
    part_dir = Path(args.part).resolve()
    doc = backfill_part(
        part_dir,
        write=args.write,
        force=args.force,
        render_sheet=args.render,
        render_missing=args.render_missing,
    )
    if args.json:
        print(json.dumps(doc, indent=2))
    elif args.write:
        print(f"Backfilled {len(doc['versions'])} version(s) -> {part_dir / LEDGER_NAME}")
        if args.render:
            print(f"Contact sheet: {part_dir / SHEET_NAME}")
    else:
        print(f"# Dry run (pass --write to save {part_dir / LEDGER_NAME})")
        print(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    return 0


def _cmd_sync_tag(args: argparse.Namespace) -> int:
    updated = sync_tag(
        Path(args.part),
        tag=args.tag,
        status=args.status,
        version_ref=args.ref,
        qa_path=args.qa,
        note=args.note,
        render_sheet=not args.no_render,
    )
    if updated is None:
        return 0
    print(f"Synced {args.tag} ({args.status}) -> {updated.get('id')} in {Path(args.part).resolve() / LEDGER_NAME}")
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    geoms: list[str] = []
    for raw in args.geom or []:
        for tok in str(raw).split():
            if tok.strip():
                geoms.append(tok.strip())
    if args.geoms:
        for tok in str(args.geoms).split():
            if tok.strip():
                geoms.append(tok.strip())
    res = audit_part(Path(args.part), plated_geoms=geoms or None)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(_format_audit(res))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Human-first part version ledger (versions.yaml), resolver, and VERSIONS.png contact sheet."
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("list", help="List versions for one part or across a repo")
    pl.add_argument("target", nargs="?", help="Part directory or repo root (optional)")
    pl.add_argument("--root", help="Repository root for multi-part listing")
    pl.add_argument("--match", help="Filter parts by substring (handle/part_id/title)")
    pl.add_argument("--json", action="store_true")
    pl.set_defaults(func=_cmd_list)

    ps = sub.add_parser("show", help="Show full details for one version of a part")
    ps.add_argument("part", help="Part directory")
    ps.add_argument("ref", help="Version ID (v3, v4b, v4.p1), slug, deboss, legacy alias, or latest")
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(func=_cmd_show)

    pr = sub.add_parser("resolve", help="Resolve a human query (e.g. 'mirror-bolt v16') across the repo")
    pr.add_argument("query", help="Human version pointer (e.g. 'rack-key v2', 'open-coral', 'mirror-bolt fa16')")
    pr.add_argument("--root", help="Repository root")
    pr.add_argument("--part", help="Restrict lookup to one part directory")
    pr.add_argument("--json", action="store_true")
    pr.set_defaults(func=_cmd_resolve)

    prec = sub.add_parser("record", help="Record a new version (vN / vNa) or print attempt (vN.pM)")
    prec.add_argument("part", help="Part directory")
    prec.add_argument("--slug", required=True, help="2-4 word human memory slug (e.g. four-clip-braces)")
    prec.add_argument("--id", help="Explicit version ID (e.g. v4, v4b); auto-increments if omitted")
    prec.add_argument("--variant", help="Same-plate variant letter (a, b, c) -> vNa/vNb")
    prec.add_argument("--deboss", help="Bed-face deboss mark (default: V4 / V4B)")
    prec.add_argument("--status", default="draft", choices=MUTABLE_RECORD_STATUSES)
    prec.add_argument("--note", help="Short plain-English note on what changed or happened")
    prec.add_argument("--stl", help="Part-relative STL path (default: spec.yaml primary_stl)")
    prec.add_argument("--qa", help="Part-relative QA iteration path")
    prec.add_argument("--legacy-code", help="Optional legacy alias (e.g. fa23, kc6)")
    prec.add_argument("--alias", action="append", help="Optional extra alias (repeatable)")
    prec.add_argument("--print-attempt", action="store_true", help="Record vN.pM print attempt under an existing geometry version")
    prec.add_argument("--plate", help="Plate dir for a print attempt")
    prec.add_argument("--date", help="Override YYYY-MM-DD date")
    prec.add_argument("--no-render", action="store_true", help="Skip stitching VERSIONS.png")
    prec.add_argument("--json", action="store_true")
    prec.set_defaults(func=_cmd_record)

    pren = sub.add_parser("render", help="Render <part>/VERSIONS.png contact sheet")
    pren.add_argument("part", help="Part directory")
    pren.add_argument("--out", help="Override output PNG path (default: <part>/VERSIONS.png)")
    pren.add_argument("--render-missing", action="store_true", help="Render missing thumbnails from STL/git via OpenSCAD")
    pren.set_defaults(func=_cmd_render)

    pbf = sub.add_parser("backfill", help="Seed <part>/versions.yaml from existing QA/STL/spec history")
    pbf.add_argument("part", help="Part directory")
    pbf.add_argument("--write", action="store_true", help="Write <part>/versions.yaml (dry-run without this)")
    pbf.add_argument("--force", action="store_true", help="Overwrite an existing versions.yaml")
    pbf.add_argument("--render", action="store_true", help="Also render <part>/VERSIONS.png after writing")
    pbf.add_argument("--render-missing", action="store_true", help="Use OpenSCAD to render missing thumbnails")
    pbf.add_argument("--json", action="store_true")
    pbf.set_defaults(func=_cmd_backfill)

    pst = sub.add_parser("sync-tag", help="Sync a green/* or human-attested passed/* git tag into versions.yaml")
    pst.add_argument("part", help="Part directory")
    pst.add_argument("--tag", required=True)
    pst.add_argument("--status", required=True, choices=("green", "passed"))
    pst.add_argument("--ref", help="Version ref to update (default: current)")
    pst.add_argument("--qa", help="Committed human-attested QA record path (required for passed)")
    pst.add_argument("--note", help="Optional note update")
    pst.add_argument("--no-render", action="store_true")
    pst.set_defaults(func=_cmd_sync_tag)

    paud = sub.add_parser("audit", help="Read-only advisory check of versions.yaml + VERSIONS.png freshness")
    paud.add_argument("part", help="Part directory")
    paud.add_argument("--geom", action="append", help="Plated geom_id (repeatable)")
    paud.add_argument("--geoms", help="Whitespace-separated plated geom_ids")
    paud.add_argument("--json", action="store_true")
    paud.set_defaults(func=_cmd_audit)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, FileNotFoundError, FileExistsError, RuntimeError) as exc:
        print(f"versions.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
