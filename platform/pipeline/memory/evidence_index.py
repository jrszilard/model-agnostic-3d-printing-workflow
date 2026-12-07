#!/usr/bin/env python3
"""Deterministic SQLite + FTS5 derived index over lossless 3D-printing workflow records.

Architecture inspired by Arjun Kumar / Hatchery's "The Bitter Lesson for Agent Memory":
https://hatchery.build/blog/the-bitter-lesson-for-agent-memory

Indexes files on disk into a disposable, git-ignored SQLite database:
  - parts/**/spec.yaml               -> parts
  - parts/**/qa/**/*.yaml            -> print_evidence (+ print_evidence_fts)
  - research/results/measurements.csv -> print_evidence (+ print_evidence_fts)
  - media/photos.jsonl (optional)    -> print_evidence (+ print_evidence_fts)
  - build/**/sent.json               -> sends
  - parts/**/README.md & --notes-dir -> docs_sections (+ docs_sections_fts, doc_links)

Source files remain the lossless source of truth (L2). This DB is a pure derived
L1 index rebuilt incrementally from file mtime/size with zero LLM calls.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any

import yaml

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
SCHEMA_VERSION = "1"
DEFAULT_DB_REL = Path(".cache/evidence-index.db")

_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_LAYER_RE = re.compile(r"\b(0\.\d{2})\s*mm\b", re.I)
_NOZZLE_RE = re.compile(r"\b(HF\s*0\.\d+|0\.\d+)\s*(?:mm|nozzle)?\b", re.I)
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|([^\]]+))?\]\]")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_MATERIAL_PATTERNS = [
    (re.compile(r"\bPETG[\s-]?CF\b", re.I), "PETG-CF"),
    (re.compile(r"\bASA[\s-]?CF\b", re.I), "ASA-CF"),
    (re.compile(r"\bPLA[\s-]?CF\b", re.I), "PLA-CF"),
    (re.compile(r"\bPA\d*[\s-]?CF\b", re.I), "PA-CF"),
    (re.compile(r"\bTPU(?:\s*\d+A)?\b", re.I), "TPU"),
    (re.compile(r"\bPETG\b", re.I), "PETG"),
    (re.compile(r"\bASA\b", re.I), "ASA"),
    (re.compile(r"\bPLA\+?\b", re.I), "PLA"),
    (re.compile(r"\bABS\b", re.I), "ABS"),
    (re.compile(r"\bPC\b"), "PC"),
    (re.compile(r"\bNYLON\b|\bPA12\b|\bPA6\b", re.I), "PA"),
]
_PRINTER_PATTERNS = [
    (re.compile(r"core[\s_-]*one|coreone", re.I), "core-one"),
    (re.compile(r"\bk1c\b|creality\s*k1", re.I), "k1c"),
    (re.compile(r"\bmk4s?\b", re.I), "mk4"),
    (re.compile(r"\bprusa\s*mini\b", re.I), "mini"),
    (re.compile(r"\bbambu\b|\bx1c\b|\bp1s\b|\ba1\b", re.I), "bambu"),
]
_RETIRED_PRINTERS = {"k1c"}


def normalize_material(text: Any) -> str:
    if not text:
        return ""
    s = str(text)
    for pat, canon in _MATERIAL_PATTERNS:
        if pat.search(s):
            return canon
    return ""


def normalize_printer(text: Any) -> str:
    if not text:
        return ""
    s = str(text)
    for pat, canon in _PRINTER_PATTERNS:
        if pat.search(s):
            return canon
    return ""


def extract_nozzle(text: Any) -> str:
    if not text:
        return ""
    s = str(text)
    m = re.search(r"\b(HF\s*0\.\d+)\b", s, re.I)
    if m:
        return re.sub(r"\s+", "", m.group(1).upper())
    m = _NOZZLE_RE.search(s)
    if m:
        return m.group(1).upper()
    return ""


def extract_layer_h(text: Any) -> float | None:
    if not text:
        return None
    m = _LAYER_RE.search(str(text))
    if not m:
        return None
    try:
        val = float(m.group(1))
        return val if 0.04 <= val <= 1.2 else None
    except ValueError:
        return None


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _extract_date(*candidates: Any, fallback_mtime: float | None = None) -> str:
    for c in candidates:
        if not c:
            continue
        m = _DATE_RE.search(str(c))
        if m:
            return m.group(1)
    if fallback_mtime is not None:
        return time.strftime("%Y-%m-%d", time.gmtime(fallback_mtime))
    return ""


def _infer_part_id(path: Path, repo_root: Path, doc: dict[str, Any] | None = None) -> str:
    if isinstance(doc, dict) and doc.get("part_id"):
        return str(doc["part_id"]).strip()
    try:
        rel = path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        rel = path
    parts = rel.parts
    if "parts" in parts:
        idx = parts.index("parts")
        if idx + 2 < len(parts):
            return f"{parts[idx + 1]}/{parts[idx + 2]}"
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


def _join_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, (int, float, bool)):
        return str(val)
    if isinstance(val, list):
        items = [_join_text(v) for v in val]
        return " | ".join(x for x in items if x)
    if isinstance(val, dict):
        parts = [f"{k}: {_join_text(v)}" for k, v in val.items() if v is not None and v != ""]
        return "; ".join(parts)
    return str(val).strip()


def _rel_display(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path.resolve())


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA synchronous = NORMAL;

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS file_state (
            source_path TEXT PRIMARY KEY,
            repo TEXT NOT NULL,
            kind TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            row_count INTEGER NOT NULL DEFAULT 0,
            parse_error TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS parts (
            part_id TEXT NOT NULL,
            repo TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            geometry_kind TEXT NOT NULL DEFAULT 'brep',
            design_mode TEXT NOT NULL DEFAULT '',
            material TEXT NOT NULL DEFAULT '',
            printer TEXT NOT NULL DEFAULT '',
            primary_stl TEXT NOT NULL DEFAULT '',
            support_required INTEGER,
            probes_count INTEGER NOT NULL DEFAULT 0,
            fit_critical_count INTEGER NOT NULL DEFAULT 0,
            purpose TEXT NOT NULL DEFAULT '',
            source_path TEXT NOT NULL,
            PRIMARY KEY (repo, part_id)
        );

        CREATE TABLE IF NOT EXISTS print_evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            date TEXT NOT NULL DEFAULT '',
            part_id TEXT NOT NULL DEFAULT '',
            iteration_id TEXT NOT NULL DEFAULT '',
            attempt_kind TEXT NOT NULL DEFAULT '',
            material TEXT NOT NULL DEFAULT '',
            material_raw TEXT NOT NULL DEFAULT '',
            printer TEXT NOT NULL DEFAULT '',
            nozzle TEXT NOT NULL DEFAULT '',
            layer_h_mm REAL,
            support_requested INTEGER,
            filament_g REAL,
            print_time TEXT NOT NULL DEFAULT '',
            overrides TEXT NOT NULL DEFAULT '',
            feature TEXT NOT NULL DEFAULT '',
            nominal_mm REAL,
            measured_mm REAL,
            deviation_mm REAL,
            reading TEXT NOT NULL DEFAULT '',
            failure_class TEXT NOT NULL DEFAULT '',
            objective TEXT NOT NULL DEFAULT '',
            verbatim_text TEXT NOT NULL DEFAULT '',
            next_change TEXT NOT NULL DEFAULT '',
            gcode_sha256 TEXT NOT NULL DEFAULT '',
            photo_paths TEXT NOT NULL DEFAULT '',
            is_historical INTEGER NOT NULL DEFAULT 0,
            source_path TEXT NOT NULL,
            line_no INTEGER NOT NULL DEFAULT 1
        );

        CREATE INDEX IF NOT EXISTS idx_pe_source ON print_evidence(source_path);
        CREATE INDEX IF NOT EXISTS idx_pe_part ON print_evidence(part_id, date DESC);
        CREATE INDEX IF NOT EXISTS idx_pe_cond ON print_evidence(printer, material, is_historical, date DESC);
        CREATE INDEX IF NOT EXISTS idx_pe_reading ON print_evidence(reading, date DESC);

        CREATE VIRTUAL TABLE IF NOT EXISTS print_evidence_fts USING fts5(
            part_id,
            iteration_id,
            material,
            material_raw,
            printer,
            nozzle,
            feature,
            reading,
            failure_class,
            objective,
            verbatim_text,
            next_change,
            overrides,
            tokenize = 'porter unicode61'
        );

        CREATE TABLE IF NOT EXISTS docs_sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            note_type TEXT NOT NULL DEFAULT 'note',
            date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            supersedes TEXT NOT NULL DEFAULT '',
            hardware_scope TEXT NOT NULL DEFAULT 'general',
            tags TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            heading TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            source_path TEXT NOT NULL,
            start_line INTEGER NOT NULL DEFAULT 1,
            end_line INTEGER NOT NULL DEFAULT 1
        );

        CREATE INDEX IF NOT EXISTS idx_ds_source ON docs_sections(source_path);
        CREATE INDEX IF NOT EXISTS idx_ds_proj ON docs_sections(project, note_type, status, date DESC);

        CREATE VIRTUAL TABLE IF NOT EXISTS docs_sections_fts USING fts5(
            project,
            note_type,
            status,
            hardware_scope,
            tags,
            title,
            heading,
            body,
            tokenize = 'porter unicode61'
        );

        CREATE TABLE IF NOT EXISTS doc_links (
            from_path TEXT NOT NULL,
            to_target TEXT NOT NULL,
            link_text TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_dl_from ON doc_links(from_path);
        CREATE INDEX IF NOT EXISTS idx_dl_to ON doc_links(to_target);

        CREATE TABLE IF NOT EXISTS sends (
            source_path TEXT PRIMARY KEY,
            repo TEXT NOT NULL,
            sent_at TEXT NOT NULL DEFAULT '',
            plate_dir TEXT NOT NULL DEFAULT '',
            gcode_name TEXT NOT NULL DEFAULT '',
            gcode_sha256 TEXT NOT NULL DEFAULT '',
            host TEXT NOT NULL DEFAULT '',
            started INTEGER,
            job_id TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_sends_at ON sends(sent_at DESC);
        """
    )


def ensure_schema(conn: sqlite3.Connection, *, force_rebuild: bool = False) -> bool:
    """Ensure schema matches SCHEMA_VERSION; returns True if recreated."""
    recreated = False
    if force_rebuild:
        for tbl in (
            "print_evidence_fts",
            "docs_sections_fts",
            "print_evidence",
            "docs_sections",
            "doc_links",
            "parts",
            "sends",
            "file_state",
            "meta",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        recreated = True
    else:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone()
        if row:
            ver = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
            if not ver or ver[0] != SCHEMA_VERSION:
                return ensure_schema(conn, force_rebuild=True)
    init_schema(conn)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
        (SCHEMA_VERSION,),
    )
    return recreated


def _delete_for_source(conn: sqlite3.Connection, source_path: str, kind: str) -> None:
    if kind == "spec":
        conn.execute("DELETE FROM parts WHERE source_path = ?", (source_path,))
    elif kind in ("qa", "measurements", "photos"):
        rows = conn.execute(
            "SELECT id FROM print_evidence WHERE source_path = ?", (source_path,)
        ).fetchall()
        for (rid,) in rows:
            conn.execute("DELETE FROM print_evidence_fts WHERE rowid = ?", (rid,))
        conn.execute("DELETE FROM print_evidence WHERE source_path = ?", (source_path,))
    elif kind in ("doc", "versions"):
        rows = conn.execute(
            "SELECT id FROM docs_sections WHERE source_path = ?", (source_path,)
        ).fetchall()
        for (rid,) in rows:
            conn.execute("DELETE FROM docs_sections_fts WHERE rowid = ?", (rid,))
        conn.execute("DELETE FROM docs_sections WHERE source_path = ?", (source_path,))
        conn.execute("DELETE FROM doc_links WHERE from_path = ?", (source_path,))
    elif kind == "send":
        conn.execute("DELETE FROM sends WHERE source_path = ?", (source_path,))


def _insert_evidence_row(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    cur = conn.execute(
        """
        INSERT INTO print_evidence (
            repo, source_kind, date, part_id, iteration_id, attempt_kind,
            material, material_raw, printer, nozzle, layer_h_mm,
            support_requested, filament_g, print_time, overrides,
            feature, nominal_mm, measured_mm, deviation_mm,
            reading, failure_class, objective, verbatim_text, next_change,
            gcode_sha256, photo_paths, is_historical, source_path, line_no
        ) VALUES (
            :repo, :source_kind, :date, :part_id, :iteration_id, :attempt_kind,
            :material, :material_raw, :printer, :nozzle, :layer_h_mm,
            :support_requested, :filament_g, :print_time, :overrides,
            :feature, :nominal_mm, :measured_mm, :deviation_mm,
            :reading, :failure_class, :objective, :verbatim_text, :next_change,
            :gcode_sha256, :photo_paths, :is_historical, :source_path, :line_no
        )
        """,
        row,
    )
    rid = cur.lastrowid
    conn.execute(
        """
        INSERT INTO print_evidence_fts (
            rowid, part_id, iteration_id, material, material_raw, printer, nozzle,
            feature, reading, failure_class, objective, verbatim_text, next_change, overrides
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rid,
            row["part_id"],
            row["iteration_id"],
            row["material"],
            row["material_raw"],
            row["printer"],
            row["nozzle"],
            row["feature"],
            row["reading"],
            row["failure_class"],
            row["objective"],
            row["verbatim_text"],
            row["next_change"],
            row["overrides"],
        ),
    )


def _index_spec(conn: sqlite3.Connection, path: Path, repo_root: Path, repo_name: str, src_key: str) -> tuple[int, str]:
    try:
        doc = yaml.load(path.read_text(encoding="utf-8", errors="replace"), Loader=YAML_LOADER)
    except Exception as exc:
        return 0, f"{exc.__class__.__name__}: {exc}"
    if not isinstance(doc, dict):
        return 0, ""

    part_id = _infer_part_id(path, repo_root, doc)
    if not part_id:
        return 0, ""

    design = doc.get("design") if isinstance(doc.get("design"), dict) else {}
    sl = doc.get("slice") if isinstance(doc.get("slice"), dict) else {}
    sup = sl.get("support") if isinstance(sl.get("support"), dict) else {}
    sup_req = None
    if "required" in sup and sup["required"] is not None:
        sup_req = 1 if bool(sup["required"]) else 0

    dims = doc.get("dimensions")
    fit_crit = 0
    if isinstance(dims, dict):
        for dv in dims.values():
            if isinstance(dv, dict) and dv.get("fit_critical"):
                fit_crit += 1
    elif isinstance(dims, list):
        for dv in dims:
            if isinstance(dv, dict) and dv.get("fit_critical"):
                fit_crit += 1

    probes = doc.get("probes")
    probes_count = len(probes) if isinstance(probes, (list, dict)) else 0

    mat_raw = doc.get("material") or sl.get("material") or sl.get("filament") or ""
    printer_raw = doc.get("printer") or sl.get("printer") or sl.get("machine") or ""

    conn.execute(
        """
        INSERT OR REPLACE INTO parts (
            part_id, repo, title, status, geometry_kind, design_mode,
            material, printer, primary_stl, support_required,
            probes_count, fit_critical_count, purpose, source_path
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            part_id,
            repo_name,
            str(doc.get("title") or doc.get("name") or ""),
            str(doc.get("status") or ""),
            str(doc.get("geometry_kind") or "brep"),
            str(design.get("mode") or doc.get("design_mode") or ""),
            normalize_material(mat_raw) or str(mat_raw),
            normalize_printer(printer_raw) or str(printer_raw),
            str(doc.get("primary_stl") or ""),
            sup_req,
            probes_count,
            fit_crit,
            str(design.get("purpose") or doc.get("purpose") or "")[:1200],
            src_key,
        ),
    )
    return 1, ""


def _fallback_parse_qa_text(raw: str, path: Path, repo_root: Path, repo_name: str, src_key: str) -> list[dict[str, Any]]:
    """Graceful line extractor when a legacy QA YAML has unescaped colons."""
    part_id = _infer_part_id(path, repo_root, None)
    date = _extract_date(path.name, raw[:600], fallback_mtime=path.stat().st_mtime)
    mat = normalize_material(raw[:4000])
    printer = normalize_printer(raw[:4000])
    snippet = re.sub(r"\s+", " ", raw[:1600]).strip()
    return [
        {
            "repo": repo_name,
            "source_kind": "qa_note",
            "date": date,
            "part_id": part_id,
            "iteration_id": path.stem,
            "attempt_kind": "note",
            "material": mat,
            "material_raw": mat,
            "printer": printer,
            "nozzle": extract_nozzle(raw[:2000]),
            "layer_h_mm": extract_layer_h(raw[:2000]),
            "support_requested": None,
            "filament_g": None,
            "print_time": "",
            "overrides": "",
            "feature": "",
            "nominal_mm": None,
            "measured_mm": None,
            "deviation_mm": None,
            "reading": "unparsed-yaml",
            "failure_class": "",
            "objective": "",
            "verbatim_text": snippet,
            "next_change": "",
            "gcode_sha256": "",
            "photo_paths": "",
            "is_historical": 1 if printer in _RETIRED_PRINTERS else 0,
            "source_path": src_key,
            "line_no": 1,
        }
    ]


def _index_qa(conn: sqlite3.Connection, path: Path, repo_root: Path, repo_name: str, src_key: str) -> tuple[int, str]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    parse_err = ""
    try:
        doc = yaml.load(raw, Loader=YAML_LOADER)
    except Exception as exc:
        parse_err = f"{exc.__class__.__name__}: {exc}"
        rows = _fallback_parse_qa_text(raw, path, repo_root, repo_name, src_key)
        for r in rows:
            _insert_evidence_row(conn, r)
        return len(rows), parse_err

    if not isinstance(doc, dict):
        return 0, ""

    part_id = _infer_part_id(path, repo_root, doc)
    iteration_id = str(doc.get("iteration_id") or doc.get("revision") or doc.get("coupon") or path.stem)
    attempt_kind = str(doc.get("attempt_kind") or doc.get("record_type") or "")

    art = doc.get("artifact") if isinstance(doc.get("artifact"), dict) else {}
    profiles = art.get("profiles") if isinstance(art.get("profiles"), dict) else {}
    est = art.get("estimate") if isinstance(art.get("estimate"), dict) else {}
    overrides_raw = art.get("overrides")
    overrides = _join_text(overrides_raw) if overrides_raw else ""

    mat_raw = str(
        profiles.get("filament")
        or doc.get("actual_filament")
        or doc.get("material")
        or ""
    )
    machine_raw = str(profiles.get("machine") or doc.get("printer") or "")
    process_raw = str(profiles.get("process") or "")

    # Also infer material/printer from objective/filename/process if profiles omitted
    hint_blob = " ".join([mat_raw, machine_raw, process_raw, str(doc.get("objective") or ""), path.name])
    material = normalize_material(mat_raw) or normalize_material(hint_blob)
    printer = normalize_printer(machine_raw) or normalize_printer(hint_blob)
    nozzle = extract_nozzle(f"{machine_raw} {process_raw} {mat_raw}")
    layer_h = extract_layer_h(process_raw)
    sup_req = None
    if "support_requested" in art and art["support_requested"] is not None:
        sup_req = 1 if bool(art["support_requested"]) else 0

    filament_g = _to_float(est.get("filament_g"))
    print_time = str(est.get("print_time") or "")
    gcode_sha = str(art.get("gcode_sha256") or doc.get("gcode_sha256") or doc.get("actual_printed_gcode_sha256") or "")

    learning = doc.get("learning") if isinstance(doc.get("learning"), dict) else {}
    attest = doc.get("attestation") if isinstance(doc.get("attestation"), dict) else {}
    failure_class = str(learning.get("failure_class") or "")
    objective = str(doc.get("objective") or doc.get("context") or doc.get("scope") or "")
    date = _extract_date(
        doc.get("date"),
        doc.get("reported_at"),
        doc.get("at"),
        attest.get("at") if isinstance(attest, dict) else "",
        iteration_id,
        path.name,
        fallback_mtime=path.stat().st_mtime,
    )
    is_hist = 1 if printer in _RETIRED_PRINTERS else 0

    rows_added = 0
    reports = doc.get("reports")
    if isinstance(reports, list) and reports:
        for rep in reports:
            if not isinstance(rep, dict):
                continue
            r_date = _extract_date(rep.get("at"), date, fallback_mtime=path.stat().st_mtime)
            r_reading = str(rep.get("reading") or "reported").lower()
            r_text = _join_text(rep.get("said") or rep.get("verbatim") or rep.get("summary") or "")
            r_next = _join_text(rep.get("next_change") or learning.get("next_change") or "")
            r_src = str(rep.get("source") or "")
            photos = re.findall(r"photoref/[^\s,;)\"']+", f"{r_src} {r_text}")
            _insert_evidence_row(
                conn,
                {
                    "repo": repo_name,
                    "source_kind": "qa_report",
                    "date": r_date,
                    "part_id": part_id,
                    "iteration_id": iteration_id,
                    "attempt_kind": attempt_kind or "report",
                    "material": material,
                    "material_raw": mat_raw,
                    "printer": printer,
                    "nozzle": nozzle,
                    "layer_h_mm": layer_h,
                    "support_requested": sup_req,
                    "filament_g": filament_g,
                    "print_time": print_time,
                    "overrides": overrides,
                    "feature": "",
                    "nominal_mm": None,
                    "measured_mm": None,
                    "deviation_mm": None,
                    "reading": r_reading,
                    "failure_class": failure_class,
                    "objective": objective,
                    "verbatim_text": r_text,
                    "next_change": r_next,
                    "gcode_sha256": gcode_sha,
                    "photo_paths": "; ".join(photos),
                    "is_historical": is_hist,
                    "source_path": src_key,
                    "line_no": 1,
                },
            )
            rows_added += 1

    # Also emit canonical iteration/founder-note row when no reports OR when attestation/learning/verbatim fields exist
    outcome_raw = doc.get("outcome")
    outcome_state = ""
    check_obs: list[str] = []
    if isinstance(outcome_raw, dict):
        outcome_state = str(outcome_raw.get("state") or "")
        for chk in outcome_raw.get("checks") or []:
            if isinstance(chk, dict) and chk.get("observation"):
                cid = chk.get("id") or ""
                cres = chk.get("result") or ""
                check_obs.append(f"{cid} ({cres}): {chk['observation']}")
    elif outcome_raw:
        outcome_state = str(outcome_raw)

    verbatim_fields = [
        doc.get("verbatim"),
        doc.get("statement_verbatim"),
        doc.get("said"),
        doc.get("observations"),
        doc.get("observations_as_reported"),
        doc.get("assessment"),
        doc.get("statement_summary"),
        doc.get("answers_verbatim"),
        doc.get("followup_verbatim"),
        learning.get("observation"),
        *check_obs,
    ]
    verbatim_text = " | ".join(x for x in (_join_text(v) for v in verbatim_fields) if x)
    next_change = _join_text(
        learning.get("next_change") or doc.get("next") or doc.get("requested_change") or ""
    )
    reading = str(
        (attest.get("verdict") if isinstance(attest, dict) else "")
        or doc.get("physical_verdict")
        or outcome_state
        or ("attested" if attest else ("reported" if verbatim_text else "planned"))
    ).lower()
    photos = _join_text(doc.get("photos") or doc.get("reference_photo") or "")

    if rows_added == 0 or verbatim_text or attest or failure_class:
        _insert_evidence_row(
            conn,
            {
                "repo": repo_name,
                "source_kind": "qa_iteration" if doc.get("schema") else "qa_note",
                "date": date,
                "part_id": part_id,
                "iteration_id": iteration_id,
                "attempt_kind": attempt_kind,
                "material": material,
                "material_raw": mat_raw,
                "printer": printer,
                "nozzle": nozzle,
                "layer_h_mm": layer_h,
                "support_requested": sup_req,
                "filament_g": filament_g,
                "print_time": print_time,
                "overrides": overrides,
                "feature": "",
                "nominal_mm": None,
                "measured_mm": None,
                "deviation_mm": None,
                "reading": reading,
                "failure_class": failure_class,
                "objective": objective,
                "verbatim_text": verbatim_text,
                "next_change": next_change,
                "gcode_sha256": gcode_sha,
                "photo_paths": photos,
                "is_historical": is_hist,
                "source_path": src_key,
                "line_no": 1,
            },
        )
        rows_added += 1

    return rows_added, parse_err


def _index_measurements_csv(conn: sqlite3.Connection, path: Path, repo_name: str, src_key: str) -> tuple[int, str]:
    count = 0
    try:
        with path.open(encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            for idx, r in enumerate(reader, start=2):
                printer_raw = r.get("printer") or ""
                printer = normalize_printer(printer_raw) or printer_raw.strip().lower()
                mat_raw = r.get("material") or ""
                material = normalize_material(mat_raw) or mat_raw.strip()
                nozzle = extract_nozzle(r.get("nozzle_mm") or "")
                is_hist = 1 if printer in _RETIRED_PRINTERS else 0
                _insert_evidence_row(
                    conn,
                    {
                        "repo": repo_name,
                        "source_kind": "measurement",
                        "date": (r.get("date") or "").strip(),
                        "part_id": (r.get("part_id") or "").strip(),
                        "iteration_id": (r.get("sample") or "").strip(),
                        "attempt_kind": (r.get("tool") or "measurement").strip(),
                        "material": material,
                        "material_raw": mat_raw.strip(),
                        "printer": printer,
                        "nozzle": nozzle,
                        "layer_h_mm": _to_float(r.get("layer_h_mm")),
                        "support_requested": None,
                        "filament_g": None,
                        "print_time": "",
                        "overrides": f"infill_pct={r.get('infill_pct')}" if r.get("infill_pct") else "",
                        "feature": (r.get("feature") or "").strip(),
                        "nominal_mm": _to_float(r.get("nominal_mm")),
                        "measured_mm": _to_float(r.get("measured_mm")),
                        "deviation_mm": _to_float(r.get("deviation_mm")),
                        "reading": (r.get("fit_result") or "").strip().lower(),
                        "failure_class": "",
                        "objective": "",
                        "verbatim_text": (r.get("notes") or "").strip(),
                        "next_change": "",
                        "gcode_sha256": "",
                        "photo_paths": "",
                        "is_historical": is_hist,
                        "source_path": src_key,
                        "line_no": idx,
                    },
                )
                count += 1
    except Exception as exc:
        return count, f"{exc.__class__.__name__}: {exc}"
    return count, ""


def _index_photos_jsonl(conn: sqlite3.Connection, path: Path, repo_name: str, src_key: str) -> tuple[int, str]:
    count = 0
    try:
        for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if not isinstance(rec, dict):
                continue
            proj = str(rec.get("project") or repo_name)
            notes_txt = _join_text(rec.get("notes"))
            shows = str(rec.get("shows") or "")
            verbatim = " | ".join(x for x in (shows, notes_txt) if x)
            tags = _join_text(rec.get("tags"))
            mat = normalize_material(verbatim)
            _insert_evidence_row(
                conn,
                {
                    "repo": proj,
                    "source_kind": "photo",
                    "date": _extract_date(rec.get("taken"), rec.get("folder"), rec.get("file")),
                    "part_id": str(rec.get("part") or rec.get("subject") or ""),
                    "iteration_id": str(rec.get("version") or ""),
                    "attempt_kind": "photo",
                    "material": mat,
                    "material_raw": mat,
                    "printer": normalize_printer(verbatim),
                    "nozzle": "",
                    "layer_h_mm": None,
                    "support_requested": None,
                    "filament_g": None,
                    "print_time": "",
                    "overrides": "",
                    "feature": tags,
                    "nominal_mm": None,
                    "measured_mm": None,
                    "deviation_mm": None,
                    "reading": str(rec.get("post") or "photo"),
                    "failure_class": "",
                    "objective": str(rec.get("subject") or ""),
                    "verbatim_text": verbatim,
                    "next_change": "",
                    "gcode_sha256": "",
                    "photo_paths": str(rec.get("path") or ""),
                    "is_historical": 0,
                    "source_path": src_key,
                    "line_no": idx,
                },
            )
            count += 1
    except Exception as exc:
        return count, f"{exc.__class__.__name__}: {exc}"
    return count, ""


def _index_send(conn: sqlite3.Connection, path: Path, repo_root: Path, repo_name: str, src_key: str) -> tuple[int, str]:
    try:
        rec = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return 0, f"{exc.__class__.__name__}: {exc}"
    if not isinstance(rec, dict):
        return 0, ""
    plate_dir = _rel_display(path.parent, repo_root)
    started = None
    if "started" in rec and rec["started"] is not None:
        started = 1 if bool(rec["started"]) else 0
    conn.execute(
        """
        INSERT OR REPLACE INTO sends (
            source_path, repo, sent_at, plate_dir, gcode_name, gcode_sha256, host, started, job_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            src_key,
            repo_name,
            str(rec.get("sent_at") or ""),
            plate_dir,
            str(rec.get("name") or rec.get("gcode") or ""),
            str(rec.get("gcode_sha256") or ""),
            str(rec.get("host") or ""),
            started,
            str(rec.get("job_id") or ""),
        ),
    )
    return 1, ""


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], int]:
    """Return (frontmatter_dict, body_start_line_1indexed)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, 1
    end_idx = None
    for i in range(1, min(len(lines), 120)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, 1
    fm_text = "\n".join(lines[1:end_idx])
    try:
        fm = yaml.load(fm_text, Loader=YAML_LOADER)
        return (fm if isinstance(fm, dict) else {}), end_idx + 2
    except Exception:
        # Lightweight key: value fallback if prose inside last_session broke YAML
        fm: dict[str, Any] = {}
        for ln in lines[1:end_idx]:
            m = re.match(r"^([a-zA-Z0-9_-]+):\s*(.+)$", ln)
            if m:
                fm[m.group(1)] = m.group(2).strip().strip("\"'")
        return fm, end_idx + 2


def _classify_markdown(path: Path, fm: dict[str, Any], title: str, sample: str) -> tuple[str, str, str, str]:
    """Return (project, note_type, status, hardware_scope)."""
    parts = [p.lower() for p in path.parts]
    fname = path.name.lower()

    project = str(fm.get("project") or "")
    if not project and "projects" in parts:
        idx = parts.index("projects")
        if idx + 1 < len(parts):
            project = path.parts[idx + 1]
    elif not project and "shared" in parts:
        project = "shared"

    note_type = str(fm.get("type") or "").lower()
    if fname == "_index.md":
        note_type = "index"
    elif fname in ("_log.md", "_state-archive.md") or "archive" in parts or ".archived" in "/".join(parts):
        note_type = "archive"
    elif not note_type:
        if "decisions" in parts:
            note_type = "decision"
        elif "sessions" in parts:
            note_type = "session"
        elif "wiki" in parts:
            note_type = "wiki"
        elif "patterns" in parts:
            note_type = "pattern"
        elif "stack-references" in parts:
            note_type = "stack-ref"
        elif "debugging" in parts:
            note_type = "debugging"
        elif fname == "readme.md":
            note_type = "readme"
        else:
            note_type = "note"

    status = str(fm.get("status") or "").lower()
    if note_type == "archive":
        status = "archive"
    elif not status:
        if re.search(r"\b(?:superseded|obsolete|deprecated|retired)\b", f"{title} {sample[:400]}", re.I):
            status = "superseded"
        else:
            status = "active"

    hw_blob = f"{fname} {title} {fm.get('tags', '')} {sample[:500]}"
    has_k1c = bool(re.search(r"\bk1c\b|orcaslicer|fluidd|moonraker", hw_blob, re.I))
    has_c1 = bool(re.search(r"core[\s_-]*one|coreone|prusaslicer|prusalink", hw_blob, re.I))
    if has_k1c and not has_c1:
        hardware_scope = "k1c"
        if status == "active" and note_type in ("decision", "wiki", "session"):
            status = "historical"
    elif has_c1:
        hardware_scope = "core-one"
    else:
        hardware_scope = "general"

    return project, note_type, status, hardware_scope


def index_markdown_file(
    conn: sqlite3.Connection,
    path: Path,
    repo_name: str,
    src_key: str,
    default_project: str = "",
) -> tuple[int, str]:
    """Parse one Markdown file into docs_sections (+ FTS5) and doc_links."""
    text = path.read_text(encoding="utf-8", errors="replace")
    fm, body_start = _parse_frontmatter(text)
    lines = text.splitlines()

    # Extract wikilinks across entire document
    seen_links: set[tuple[str, str]] = set()
    for m in _WIKILINK_RE.finditer(text):
        target = m.group(1).strip()
        label = (m.group(2) or "").strip()
        if target and (target, label) not in seen_links:
            seen_links.add((target, label))
            conn.execute(
                "INSERT INTO doc_links(from_path, to_target, link_text) VALUES(?, ?, ?)",
                (src_key, target, label),
            )

    # Split into heading sections (H1/H2; keep sections bounded to ~8 KB each)
    title = str(fm.get("title") or "")
    sections: list[tuple[str, int, int, list[str]]] = []
    cur_heading = "(intro)"
    cur_start = body_start
    cur_buf: list[str] = []

    for lineno in range(body_start, len(lines) + 1):
        line = lines[lineno - 1]
        hm = _HEADING_RE.match(line)
        if hm:
            hashes, htext = hm.group(1), hm.group(2).strip()
            if len(hashes) == 1 and not title:
                title = htext
            if len(hashes) <= 2:
                if any(x.strip() for x in cur_buf):
                    sections.append((cur_heading, cur_start, lineno - 1, cur_buf))
                cur_heading = htext
                cur_start = lineno
                cur_buf = [line]
                continue
        cur_buf.append(line)
    if any(x.strip() for x in cur_buf):
        sections.append((cur_heading, cur_start, len(lines), cur_buf))

    if not title:
        title = path.stem

    sample = "\n".join(lines[body_start - 1 : body_start + 30])
    project, note_type, status, hw_scope = _classify_markdown(path, fm, title, sample)
    if not project:
        project = default_project
    date = _extract_date(fm.get("date"), path.name, fallback_mtime=path.stat().st_mtime)
    tags = _join_text(fm.get("tags"))
    supersedes = _join_text(fm.get("supersedes"))

    rows_added = 0
    for heading, sline, eline, buf in sections:
        body = "\n".join(buf).strip()
        if not body:
            continue
        # Chunk very large sections (>12 KB) cleanly by line windows so FTS snippets stay sharp
        chunks: list[tuple[int, int, str]] = []
        if len(body) <= 12000:
            chunks.append((sline, eline, body))
        else:
            acc: list[str] = []
            acc_len = 0
            c_start = sline
            for offset, ln in enumerate(buf):
                if acc and acc_len + len(ln) > 10000:
                    chunks.append((c_start, sline + offset - 1, "\n".join(acc)))
                    acc = []
                    acc_len = 0
                    c_start = sline + offset
                acc.append(ln)
                acc_len += len(ln) + 1
            if acc:
                chunks.append((c_start, eline, "\n".join(acc)))

        for cs, ce, cbody in chunks:
            cur = conn.execute(
                """
                INSERT INTO docs_sections (
                    repo, project, note_type, date, status, supersedes,
                    hardware_scope, tags, title, heading, body, source_path, start_line, end_line
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    repo_name,
                    project,
                    note_type,
                    date,
                    status,
                    supersedes,
                    hw_scope,
                    tags,
                    title,
                    heading,
                    cbody,
                    src_key,
                    cs,
                    ce,
                ),
            )
            conn.execute(
                """
                INSERT INTO docs_sections_fts (
                    rowid, project, note_type, status, hardware_scope, tags, title, heading, body
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cur.lastrowid,
                    project,
                    note_type,
                    status,
                    hw_scope,
                    tags,
                    title,
                    heading,
                    cbody,
                ),
            )
            rows_added += 1

    return rows_added, ""


def _index_versions_ledger(
    conn: sqlite3.Connection,
    path: Path,
    repo_root: Path,
    repo_name: str,
    src_key: str,
) -> tuple[int, str]:
    """Index `<part>/versions.yaml` into docs_sections (+ FTS5) so queries by vN, slug, deboss, or legacy alias work."""
    try:
        doc = yaml.load(path.read_text(encoding="utf-8", errors="replace"), Loader=YAML_LOADER)
    except Exception as exc:
        return 0, f"yaml parse error: {exc}"
    if not isinstance(doc, dict):
        return 0, ""
    part_id = str(doc.get("part_id") or _infer_part_id(path, repo_root, doc))
    handle = str(doc.get("handle") or path.parent.name)
    title = f"{doc.get('title') or handle} — version lineup ({handle})"
    versions = [v for v in (doc.get("versions") or []) if isinstance(v, dict)]
    if not versions:
        return 0, ""
    lines = [f"part_id: {part_id} | handle: {handle} | current: {doc.get('current') or ''}"]
    latest_date = ""
    for v in versions:
        d = str(v.get("date") or "")
        if d > latest_date:
            latest_date = d
        aliases = []
        if v.get("legacy_code"):
            aliases.append(str(v["legacy_code"]))
        if isinstance(v.get("aliases"), list):
            aliases.extend(str(a) for a in v["aliases"] if a)
        alias_str = f" alias={' '.join(aliases)}" if aliases else ""
        lines.append(
            f"{v.get('id')} {v.get('slug') or ''} deboss={v.get('deboss') or ''}{alias_str} "
            f"[{v.get('status') or ''}] {d} commit={str(v.get('commit') or '')[:12]} "
            f"geom={v.get('geom_id') or ''} {v.get('note') or ''}".strip()
        )
    body = "\n".join(lines)
    tags = ",".join(dict.fromkeys([handle, part_id, "versions"]))
    cur = conn.execute(
        """
        INSERT INTO docs_sections (
            repo, project, note_type, date, status, hardware_scope,
            tags, title, heading, body, source_path, start_line, end_line
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            repo_name,
            repo_name,
            "versions",
            latest_date,
            "active",
            "general",
            tags,
            title,
            f"Versions ({len(versions)})",
            body,
            src_key,
            1,
            len(lines),
        ),
    )
    conn.execute(
        """
        INSERT INTO docs_sections_fts (
            rowid, project, note_type, status, hardware_scope, tags, title, heading, body
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cur.lastrowid,
            repo_name,
            "versions",
            "active",
            "general",
            tags,
            title,
            f"Versions ({len(versions)})",
            body,
        ),
    )
    return 1, ""


def _discover_repo_files(
    repo_root: Path,
    *,
    photos_path: Path | None = None,
    notes_dirs: list[Path] | None = None,
    use_abs_keys: bool = False,
) -> list[tuple[Path, str, str]]:
    """Return list of (path, kind, source_key) for one repo."""
    items: list[tuple[Path, str, str]] = []
    root = repo_root.resolve()

    def key_of(p: Path) -> str:
        return str(p.resolve()) if use_abs_keys else _rel_display(p, root)

    parts_dir = root / "parts"
    if parts_dir.is_dir():
        for p in sorted(parts_dir.rglob("spec.yaml")):
            if p.is_file() and "_TEMPLATE" not in p.parts:
                items.append((p, "spec", key_of(p)))
        for p in sorted(parts_dir.rglob("versions.yaml")):
            if p.is_file() and "_TEMPLATE" not in p.parts:
                items.append((p, "versions", key_of(p)))
        for p in sorted(parts_dir.rglob("*.yaml")):
            if p.is_file() and "qa" in p.parts and "_TEMPLATE" not in p.parts:
                items.append((p, "qa", key_of(p)))
        for p in sorted(parts_dir.rglob("README.md")):
            if p.is_file() and "_TEMPLATE" not in p.parts:
                items.append((p, "doc", key_of(p)))

    meas = root / "research" / "results" / "measurements.csv"
    if meas.is_file():
        items.append((meas, "measurements", key_of(meas)))

    build_dir = root / "build"
    if build_dir.is_dir():
        for p in sorted(build_dir.rglob("sent.json")):
            if p.is_file():
                items.append((p, "send", key_of(p)))

    if photos_path and photos_path.is_file():
        items.append((photos_path, "photos", str(photos_path.resolve())))

    for nd in notes_dirs or []:
        if not nd.is_dir():
            continue
        for p in sorted(nd.rglob("*.md")):
            if not p.is_file():
                continue
            if any(part.startswith(".git") or part == ".obsidian" or part == "node_modules" for part in p.parts):
                continue
            items.append((p, "doc", str(p.resolve()) if use_abs_keys else _rel_display(p, root)))

    return items


def sync_index(
    repo_root: Path,
    db_path: Path | None = None,
    *,
    extra_repos: list[Path] | None = None,
    photos_path: Path | None = None,
    notes_dirs: list[Path] | None = None,
    force_rebuild: bool = False,
) -> dict[str, Any]:
    """Incrementally sync files on disk into SQLite + FTS5 DB."""
    t0 = time.monotonic()
    root = repo_root.resolve()
    target_db = (db_path or (root / DEFAULT_DB_REL)).resolve()
    target_db.parent.mkdir(parents=True, exist_ok=True)

    repos = [root] + [r.resolve() for r in (extra_repos or []) if r.resolve() != root]
    use_abs = len(repos) > 1 or bool(notes_dirs)

    conn = sqlite3.connect(str(target_db))
    try:
        recreated = ensure_schema(conn, force_rebuild=force_rebuild)

        existing: dict[str, tuple[str, int, int]] = {
            r[0]: (r[1], r[2], r[3])
            for r in conn.execute(
                "SELECT source_path, kind, mtime_ns, size FROM file_state"
            ).fetchall()
        }

        discovered: list[tuple[Path, str, str, Path, str]] = []
        for idx, rpath in enumerate(repos):
            rname = rpath.name
            items = _discover_repo_files(
                rpath,
                photos_path=photos_path if idx == 0 else None,
                notes_dirs=notes_dirs if idx == 0 else None,
                use_abs_keys=use_abs,
            )
            for p, kind, skey in items:
                discovered.append((p, kind, skey, rpath, rname))

        seen_keys = {skey for _, _, skey, _, _ in discovered}
        pruned = 0
        updated = 0
        unchanged = 0
        errors = 0

        with conn:
            # Prune deleted files
            for old_key, (old_kind, _, _) in existing.items():
                if old_key not in seen_keys:
                    _delete_for_source(conn, old_key, old_kind)
                    conn.execute("DELETE FROM file_state WHERE source_path = ?", (old_key,))
                    pruned += 1

            # Index new or modified files
            for p, kind, skey, rpath, rname in discovered:
                try:
                    st = p.stat()
                except OSError:
                    continue
                prev = existing.get(skey)
                if prev and prev[0] == kind and prev[1] == st.st_mtime_ns and prev[2] == st.st_size:
                    unchanged += 1
                    continue

                if prev:
                    _delete_for_source(conn, skey, prev[0])

                if kind == "spec":
                    rc, err = _index_spec(conn, p, rpath, rname, skey)
                elif kind == "qa":
                    rc, err = _index_qa(conn, p, rpath, rname, skey)
                elif kind == "measurements":
                    rc, err = _index_measurements_csv(conn, p, rname, skey)
                elif kind == "photos":
                    rc, err = _index_photos_jsonl(conn, p, rname, skey)
                elif kind == "send":
                    rc, err = _index_send(conn, p, rpath, rname, skey)
                elif kind == "versions":
                    rc, err = _index_versions_ledger(conn, p, rpath, rname, skey)
                elif kind == "doc":
                    rc, err = index_markdown_file(conn, p, rname, skey, default_project=rname)
                else:
                    rc, err = 0, ""

                if err:
                    errors += 1
                conn.execute(
                    """
                    INSERT OR REPLACE INTO file_state(
                        source_path, repo, kind, mtime_ns, size, row_count, parse_error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (skey, rname, kind, st.st_mtime_ns, st.st_size, rc, err),
                )
                updated += 1

            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('last_sync_utc', ?)",
                (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),),
            )

        counts = {
            tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            for tbl in ("parts", "print_evidence", "docs_sections", "doc_links", "sends", "file_state")
        }
    finally:
        conn.close()

    return {
        "db_path": str(target_db),
        "db_bytes": target_db.stat().st_size if target_db.exists() else 0,
        "recreated": recreated,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        "updated_files": updated,
        "unchanged_files": unchanged,
        "pruned_files": pruned,
        "parse_errors": errors,
        "counts": counts,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build/refresh derived SQLite+FTS5 CAD evidence index.")
    ap.add_argument("--root", default=".", help="Consumer repository root (default: cwd)")
    ap.add_argument("--extra-repo", action="append", default=[], help="Additional consumer repo root to index")
    ap.add_argument("--db", default=None, help="SQLite DB path (default: <root>/.cache/evidence-index.db)")
    ap.add_argument("--photos", default=None, help="Optional photos.jsonl file to index")
    ap.add_argument("--notes-dir", action="append", default=[], help="Optional Markdown directory to index")
    ap.add_argument("--full", action="store_true", help="Drop and rebuild index from scratch")
    ap.add_argument("--json", action="store_true", help="Emit JSON summary")
    args = ap.parse_args(argv)

    stats = sync_index(
        Path(args.root),
        Path(args.db) if args.db else None,
        extra_repos=[Path(p) for p in args.extra_repo],
        photos_path=Path(args.photos) if args.photos else None,
        notes_dirs=[Path(p) for p in args.notes_dir],
        force_rebuild=args.full,
    )
    if args.json:
        print(json.dumps(stats, indent=2))
    else:
        c = stats["counts"]
        print(
            f"evidence-index: {stats['db_path']} ({stats['db_bytes']/1024:.1f} KB) · "
            f"{stats['elapsed_ms']} ms · updated={stats['updated_files']} unchanged={stats['unchanged_files']} "
            f"pruned={stats['pruned_files']} errors={stats['parse_errors']}\n"
            f"  rows: parts={c['parts']} print_evidence={c['print_evidence']} "
            f"docs_sections={c['docs_sections']} doc_links={c['doc_links']} sends={c['sends']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
