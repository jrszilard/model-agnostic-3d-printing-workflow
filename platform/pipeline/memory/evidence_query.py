#!/usr/bin/env python3
"""Read-only FTS5 search and SQL query CLI over the derived CAD evidence SQLite DB.

Designed for LLM agent epistemic foraging (Hatchery L1 -> L2 pattern):
  - Incremental mtime sync before read-only query (~50 ms when warm).
  - Strict SQLite read-only enforcement (URI mode=ro + PRAGMA query_only + authorizer).
  - High-scent outputs (conditioning fields + FTS5 snippet + exact source_path:line_no).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from evidence_index import DEFAULT_DB_REL, normalize_material, normalize_printer, sync_index

MAX_LIMIT = 200
MAX_CELL_CHARS = 600

_ALLOWED_SQL_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _ALLOWED_SQL_ACTIONS.add(sqlite3.SQLITE_RECURSIVE)


def _readonly_authorizer(action: int, arg1: Any, arg2: Any, db_name: Any, trigger: Any) -> int:
    if action in _ALLOWED_SQL_ACTIONS:
        return sqlite3.SQLITE_OK
    # SQLite FTS5 internally checks read-only `PRAGMA data_version` (arg2 is None)
    if action == sqlite3.SQLITE_PRAGMA and str(arg1 or "").lower() == "data_version" and arg2 is None:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def open_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.set_authorizer(_readonly_authorizer)
    return conn


_FTS_BOOL_OPS = {"AND", "OR", "NOT", "NEAR"}


def _sanitize_fts_query(raw: str, *, mode: str = "and") -> str:
    """Turn natural-language query into a safe FTS5 MATCH expression."""
    raw = raw.strip()
    if not raw:
        return ""
    tokens: list[str] = []
    explicit_or = False
    for m in re.finditer(r'"([^"]+)"|([A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*)', raw):
        if m.group(1):
            phrase = re.sub(r'["*]+', " ", m.group(1)).strip()
            if phrase:
                tokens.append(f'"{phrase}"')
        elif m.group(2):
            tok = m.group(2)
            # Treat uppercase FTS5 boolean keywords as intent/separators rather than raw tokens
            # so queries like "foo OR bar" never raise `fts5: syntax error near "OR"`.
            if tok in _FTS_BOOL_OPS:
                if tok == "OR":
                    explicit_or = True
                continue
            tokens.append(f'"{tok}"')
    if not tokens:
        return ""
    joiner = " OR " if (mode == "or" or explicit_or) else " AND "
    return joiner.join(tokens)


def run_readonly_sql(
    db_path: Path,
    sql: str,
    *,
    limit: int = 50,
    max_cell_chars: int = MAX_CELL_CHARS,
) -> dict[str, Any]:
    stmt = sql.strip().rstrip(";").strip()
    if not stmt:
        raise ValueError("Empty SQL query")
    if ";" in stmt:
        raise ValueError("Multiple SQL statements are not allowed; submit one SELECT query")
    head = stmt.split(None, 1)[0].upper()
    if head not in ("SELECT", "WITH"):
        raise ValueError(f"Only SELECT / WITH queries are permitted (got {head!r})")

    cap = max(1, min(int(limit), MAX_LIMIT))
    conn = open_readonly(db_path)
    try:
        cur = conn.execute(stmt)
        cols = [d[0] for d in (cur.description or [])]
        raw_rows = cur.fetchmany(cap + 1)
        truncated = len(raw_rows) > cap
        rows: list[dict[str, Any]] = []
        for r in raw_rows[:cap]:
            item: dict[str, Any] = {}
            for k in cols:
                v = r[k]
                if isinstance(v, str) and len(v) > max_cell_chars:
                    v = v[:max_cell_chars] + "…"
                item[k] = v
            rows.append(item)
        return {
            "columns": cols,
            "row_count": len(rows),
            "truncated": truncated,
            "rows": rows,
        }
    finally:
        conn.close()


def search_evidence(
    db_path: Path,
    query: str,
    *,
    table: str = "all",
    material: str | None = None,
    printer: str | None = None,
    part: str | None = None,
    reading: str | None = None,
    project: str | None = None,
    note_type: str | None = None,
    include_historical: bool = False,
    limit: int = 12,
) -> dict[str, Any]:
    cap = max(1, min(int(limit), MAX_LIMIT))
    mat_norm = normalize_material(material) or (material.upper() if material else "")
    prn_norm = normalize_printer(printer) or (printer.lower() if printer else "")

    conn = open_readonly(db_path)
    out: dict[str, Any] = {"query": query, "evidence": [], "docs": []}
    try:
        if table in ("all", "evidence"):
            out["evidence"] = _search_evidence_table(
                conn, query, mat_norm, prn_norm, part, reading, include_historical, cap
            )
        if table in ("all", "docs"):
            out["docs"] = _search_docs_table(
                conn, query, project, note_type, prn_norm, include_historical, cap
            )
    finally:
        conn.close()
    return out


def _search_evidence_table(
    conn: sqlite3.Connection,
    query: str,
    material: str,
    printer: str,
    part: str | None,
    reading: str | None,
    include_historical: bool,
    limit: int,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if material:
        where.append("UPPER(e.material) = ?")
        params.append(material.upper())
    if printer:
        where.append("LOWER(e.printer) = ?")
        params.append(printer.lower())
    if part:
        where.append("LOWER(e.part_id) LIKE ?")
        params.append(f"%{part.lower()}%")
    if reading:
        where.append("LOWER(e.reading) LIKE ?")
        params.append(f"%{reading.lower()}%")
    if not include_historical:
        where.append("e.is_historical = 0")

    where_sql = (" AND " + " AND ".join(where)) if where else ""

    if not query.strip():
        sql = f"""
            SELECT e.id, e.source_kind, e.date, e.part_id, e.iteration_id,
                   e.material, e.printer, e.nozzle, e.layer_h_mm, e.feature,
                   e.nominal_mm, e.measured_mm, e.reading, e.failure_class,
                   substr(e.objective, 1, 220) AS objective,
                   substr(e.verbatim_text, 1, 320) AS snippet,
                   substr(e.next_change, 1, 220) AS next_change,
                   e.photo_paths, e.source_path, e.line_no
            FROM print_evidence e
            WHERE 1=1 {where_sql}
            ORDER BY e.date DESC, e.id DESC
            LIMIT ?
        """
        return [dict(r) for r in conn.execute(sql, params + [limit]).fetchall()]

    for mode in ("and", "or"):
        fts_q = _sanitize_fts_query(query, mode=mode)
        if not fts_q:
            return []
        sql = f"""
            SELECT e.id, e.source_kind, e.date, e.part_id, e.iteration_id,
                   e.material, e.printer, e.nozzle, e.layer_h_mm, e.feature,
                   e.nominal_mm, e.measured_mm, e.reading, e.failure_class,
                   substr(e.objective, 1, 180) AS objective,
                   snippet(print_evidence_fts, 10, '[', ']', '…', 28) AS snippet,
                   substr(e.verbatim_text, 1, 260) AS verbatim_preview,
                   substr(e.next_change, 1, 200) AS next_change,
                   e.photo_paths, e.source_path, e.line_no,
                   round(bm25(print_evidence_fts), 3) AS rank
            FROM print_evidence_fts
            JOIN print_evidence e ON e.id = print_evidence_fts.rowid
            WHERE print_evidence_fts MATCH ? {where_sql}
            ORDER BY bm25(print_evidence_fts), e.date DESC
            LIMIT ?
        """
        rows = [dict(r) for r in conn.execute(sql, [fts_q] + params + [limit]).fetchall()]
        if rows or mode == "or":
            for r in rows:
                if not r.get("snippet"):
                    r["snippet"] = r.get("verbatim_preview") or r.get("objective") or ""
                r.pop("verbatim_preview", None)
            return rows
    return []


def _search_docs_table(
    conn: sqlite3.Connection,
    query: str,
    project: str | None,
    note_type: str | None,
    printer: str,
    include_historical: bool,
    limit: int,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if project:
        where.append("LOWER(d.project) = ?")
        params.append(project.lower())
    if note_type:
        where.append("LOWER(d.note_type) = ?")
        params.append(note_type.lower())
    if printer:
        where.append("(LOWER(d.hardware_scope) = ? OR LOWER(d.hardware_scope) = 'general')")
        params.append(printer.lower())
    if not include_historical:
        where.append("d.status NOT IN ('superseded', 'archive', 'retired', 'historical')")
        where.append("d.note_type != 'archive'")

    where_sql = (" AND " + " AND ".join(where)) if where else ""

    if not query.strip():
        sql = f"""
            SELECT d.id, d.project, d.note_type, d.date, d.status, d.hardware_scope,
                   d.tags, d.title, d.heading,
                   substr(d.body, 1, 280) AS snippet,
                   d.source_path, d.start_line, d.end_line
            FROM docs_sections d
            WHERE 1=1 {where_sql}
            ORDER BY d.date DESC, d.id DESC
            LIMIT ?
        """
        return [dict(r) for r in conn.execute(sql, params + [limit]).fetchall()]

    for mode in ("and", "or"):
        fts_q = _sanitize_fts_query(query, mode=mode)
        if not fts_q:
            return []
        sql = f"""
            SELECT d.id, d.project, d.note_type, d.date, d.status, d.hardware_scope,
                   d.tags, d.title, d.heading,
                   snippet(docs_sections_fts, 7, '[', ']', '…', 28) AS snippet,
                   d.source_path, d.start_line, d.end_line,
                   round(bm25(docs_sections_fts), 3) AS rank
            FROM docs_sections_fts
            JOIN docs_sections d ON d.id = docs_sections_fts.rowid
            WHERE docs_sections_fts MATCH ? {where_sql}
            ORDER BY bm25(docs_sections_fts), d.date DESC
            LIMIT ?
        """
        rows = [dict(r) for r in conn.execute(sql, [fts_q] + params + [limit]).fetchall()]
        if rows or mode == "or":
            return rows
    return []


def describe_schema(db_path: Path) -> dict[str, Any]:
    conn = open_readonly(db_path)
    try:
        tables: dict[str, Any] = {}
        for tbl in ("parts", "print_evidence", "docs_sections", "doc_links", "sends"):
            cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()] if False else []
            # Authorizer blocks PRAGMA; read schema from sqlite_master instead!
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone()
            cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            tables[tbl] = {"rows": cnt, "ddl": row[0] if row else ""}
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        return {
            "db_path": str(db_path.resolve()),
            "meta": meta,
            "tables": tables,
            "examples": [
                "SELECT date, part_id, material, printer, nozzle, reading, verbatim_text, source_path FROM print_evidence WHERE printer='core-one' AND material='PETG' AND is_historical=0 ORDER BY date DESC LIMIT 15",
                "SELECT e.date, e.part_id, e.material, e.reading, e.verbatim_text, e.source_path FROM print_evidence_fts JOIN print_evidence e ON e.id = print_evidence_fts.rowid WHERE print_evidence_fts MATCH 'snap OR clearance' AND e.is_historical=0 ORDER BY bm25(print_evidence_fts) LIMIT 10",
                "SELECT date, project, note_type, title, heading, source_path, start_line FROM docs_sections WHERE note_type='decision' AND status='active' ORDER BY date DESC LIMIT 20",
            ],
        }
    finally:
        conn.close()


def summary_l0(db_path: Path) -> dict[str, Any]:
    conn = open_readonly(db_path)
    try:
        recent_reports = [
            dict(r)
            for r in conn.execute(
                """
                SELECT date, part_id, iteration_id, material, printer, reading,
                       substr(verbatim_text, 1, 180) AS verbatim, source_path
                FROM print_evidence
                WHERE source_kind IN ('qa_report', 'qa_note') AND is_historical = 0
                ORDER BY date DESC, id DESC
                LIMIT 10
                """
            ).fetchall()
        ]
        recent_sends = [
            dict(r)
            for r in conn.execute(
                """
                SELECT sent_at, plate_dir, gcode_name, substr(gcode_sha256, 1, 12) AS sha12, started
                FROM sends
                ORDER BY sent_at DESC
                LIMIT 8
                """
            ).fetchall()
        ]
        by_cond = [
            dict(r)
            for r in conn.execute(
                """
                SELECT printer, material, COUNT(*) AS n
                FROM print_evidence
                WHERE is_historical = 0 AND (printer != '' OR material != '')
                GROUP BY printer, material
                ORDER BY n DESC
                LIMIT 12
                """
            ).fetchall()
        ]
        return {
            "recent_reports": recent_reports,
            "recent_sends": recent_sends,
            "active_evidence_by_printer_material": by_cond,
        }
    finally:
        conn.close()


def _format_search_human(res: dict[str, Any]) -> str:
    lines: list[str] = []
    ev = res.get("evidence") or []
    docs = res.get("docs") or []
    if ev:
        lines.append(f"=== print_evidence ({len(ev)} hit(s)) ===")
        for r in ev:
            cond = " · ".join(
                x
                for x in (
                    r.get("date"),
                    r.get("part_id"),
                    r.get("iteration_id"),
                    r.get("material"),
                    r.get("printer"),
                    r.get("nozzle"),
                    f"reading={r['reading']}" if r.get("reading") else "",
                )
                if x
            )
            lines.append(f"- [{r['source_kind']}] {cond}")
            if r.get("feature"):
                dim = ""
                if r.get("nominal_mm") is not None or r.get("measured_mm") is not None:
                    dim = f" (nom={r.get('nominal_mm')} meas={r.get('measured_mm')})"
                lines.append(f"  feature: {r['feature']}{dim}")
            if r.get("snippet"):
                lines.append(f"  {r['snippet']}")
            if r.get("next_change"):
                lines.append(f"  next: {r['next_change']}")
            lines.append(f"  source: {r['source_path']}:{r.get('line_no', 1)}")
    if docs:
        lines.append(f"=== docs_sections ({len(docs)} hit(s)) ===")
        for d in docs:
            hdr = " · ".join(
                x
                for x in (
                    d.get("date"),
                    d.get("project"),
                    d.get("note_type"),
                    d.get("status"),
                    d.get("hardware_scope"),
                )
                if x
            )
            lines.append(f"- {hdr} | {d['title']} § {d['heading']}")
            if d.get("snippet"):
                lines.append(f"  {d['snippet']}")
            lines.append(f"  source: {d['source_path']}:{d['start_line']}-{d['end_line']}")
    if not lines:
        return "(no hits)"
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Query derived SQLite+FTS5 CAD evidence memory (read-only).")
    ap.add_argument("--root", default=".", help="Consumer repository root (default: cwd)")
    ap.add_argument("--extra-repo", action="append", default=[], help="Additional consumer repo root")
    ap.add_argument("--db", default=None, help="SQLite DB path (default: <root>/.cache/evidence-index.db)")
    ap.add_argument("--photos", default=None, help="Optional photos.jsonl file")
    ap.add_argument("--notes-dir", action="append", default=[], help="Optional Markdown directory")
    ap.add_argument("--no-sync", action="store_true", help="Skip incremental mtime sync before querying")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")

    sub = ap.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Build or incrementally refresh index")
    p_sync.add_argument("--full", action="store_true", help="Rebuild from scratch")

    p_search = sub.add_parser("search", help="FTS5 search across evidence and docs")
    p_search.add_argument("query", nargs="?", default="", help="Search terms")
    p_search.add_argument("--table", choices=("all", "evidence", "docs"), default="all")
    p_search.add_argument("--material", default=None)
    p_search.add_argument("--printer", default=None)
    p_search.add_argument("--part", default=None)
    p_search.add_argument("--reading", default=None)
    p_search.add_argument("--project", default=None)
    p_search.add_argument("--note-type", default=None)
    p_search.add_argument("--include-historical", action="store_true")
    p_search.add_argument("--limit", type=int, default=12)

    p_sql = sub.add_parser("sql", help="Run read-only SQL SELECT against the index")
    p_sql.add_argument("statement", help="Read-only SQL SELECT/WITH statement")
    p_sql.add_argument("--limit", type=int, default=50)

    sub.add_parser("schema", help="Show SQLite schema, row counts, and example queries")
    sub.add_parser("summary", help="Show compact L0 active summary")

    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    db_path = Path(args.db).resolve() if args.db else (root / DEFAULT_DB_REL)

    if args.cmd == "sync":
        stats = sync_index(
            root,
            db_path,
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
                f"synced {stats['db_path']} ({stats['db_bytes']/1024:.1f} KB) in {stats['elapsed_ms']} ms · "
                f"updated={stats['updated_files']} unchanged={stats['unchanged_files']} pruned={stats['pruned_files']}\n"
                f"  parts={c['parts']} print_evidence={c['print_evidence']} docs={c['docs_sections']} sends={c['sends']}"
            )
        return 0

    if not args.no_sync or not db_path.exists():
        sync_index(
            root,
            db_path,
            extra_repos=[Path(p) for p in args.extra_repo],
            photos_path=Path(args.photos) if args.photos else None,
            notes_dirs=[Path(p) for p in args.notes_dir],
        )

    if args.cmd == "search":
        res = search_evidence(
            db_path,
            args.query,
            table=args.table,
            material=args.material,
            printer=args.printer,
            part=args.part,
            reading=args.reading,
            project=args.project,
            note_type=args.note_type,
            include_historical=args.include_historical,
            limit=args.limit,
        )
        print(json.dumps(res, indent=2) if args.json else _format_search_human(res))
        return 0

    if args.cmd == "sql":
        try:
            res = run_readonly_sql(db_path, args.statement, limit=args.limit)
        except (ValueError, sqlite3.Error) as exc:
            print(f"SQL error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"rows={res['row_count']} truncated={res['truncated']}")
            for r in res["rows"]:
                print(json.dumps(r, ensure_ascii=False))
        return 0

    if args.cmd == "schema":
        res = describe_schema(db_path)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"DB: {res['db_path']} (meta={res['meta']})")
            for name, info in res["tables"].items():
                print(f"\n-- {name} ({info['rows']} rows) --\n{info['ddl']}")
            print("\n-- Example queries --")
            for ex in res["examples"]:
                print(f"  {ex}")
        return 0

    if args.cmd == "summary":
        res = summary_l0(db_path)
        print(json.dumps(res, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
