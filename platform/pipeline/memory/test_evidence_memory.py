#!/usr/bin/env python3
"""Synthetic unit tests for platform/pipeline/memory (evidence_index + evidence_query)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from evidence_index import sync_index
from evidence_query import describe_schema, run_readonly_sql, search_evidence


class EvidenceMemoryTests(unittest.TestCase):
    def _build_synthetic_repo(self, root: Path) -> tuple[Path, Path]:
        # 1. Spec
        part = root / "parts" / "brackets" / "snap-clip"
        (part / "qa" / "iterations").mkdir(parents=True)
        (part / "spec.yaml").write_text(
            """
part_id: brackets/snap-clip
title: Synthetic PETG snap clip
status: draft
geometry_kind: implicit-mesh
primary_stl: stl/snap-clip.stl
design:
  mode: originate
  purpose: Verify 0.25 mm snap lip clearance in PETG on Core One.
dimensions:
  lip_clearance_mm:
    nominal: 0.25
    fit_critical: true
probes:
  - id: lip_gap
    kind: distance
slice:
  support:
    required: false
""".strip()
            + "\n",
            encoding="utf-8",
        )
        (part / "README.md").write_text(
            "# Snap Clip\n\n## Fit Notes\nTested snap tooth in PETG on Core One HF0.4.\n",
            encoding="utf-8",
        )

        # 2. Canonical QA iteration with reports + big dummy producer block
        (part / "qa" / "iterations" / "2026-11-10-sc1-i1.yaml").write_text(
            """
schema: 1
iteration_id: 2026-11-10-sc1-i1
part_id: brackets/snap-clip
attempt_kind: coupon
objective: Test 0.25 mm PETG snap tooth clearance on Core One HF0.4.
artifact:
  gcode_sha256: abcdef1234567890
  profiles:
    filament: Generic PETG @COREONE HF0.4
    machine: Prusa CORE One HF0.4 nozzle
    process: 0.20mm SPEED @COREONE HF0.4
  overrides:
    - brim_width=0
    - perimeters=3
  estimate:
    filament_g: 18.4
    print_time: 34m 12s
  support_requested: false
  source:
    producer:
      record:
        inputs:
          files:
            - files:
                dummy_a.py: deadbeef
outcome:
  state: reported
  checks:
    - id: snap_click
      result: pass
      observation: Clean snap click at 0.25 mm
reports:
  - by: Operator
    at: '2026-11-10T14:20:00Z'
    reading: mixed
    said: Snap tooth clicks nicely at 0.25 mm clearance, slightly tight on removal.
    next_change: Try 0.30 mm lip relief on sc2.
    source: chat + photoref/snap-clip/phone-2026-11-10/shot1.jpg
""".strip()
            + "\n",
            encoding="utf-8",
        )

        # 3. Malformed legacy QA YAML (must not crash sync!)
        (part / "qa" / "founder-broken-2026-10-01.yaml").write_text(
            "at: 2026-10-01\nverbatim: note: unquoted: colon: in PETG Core One test\n",
            encoding="utf-8",
        )

        # 4. Measurements CSV (mix of active Core One + retired K1C)
        meas = root / "research" / "results"
        meas.mkdir(parents=True)
        (meas / "measurements.csv").write_text(
            "date,part_id,tool,feature,sample,nominal_mm,measured_mm,deviation_mm,deviation_pct,fit_result,material,printer,nozzle_mm,layer_h_mm,infill_pct,notes\n"
            "2026-07-09,brackets/legacy-peg,reality-gate,peg_clearance,,0.267,,,,PASS,PLA,K1C,0.4,0.20,,legacy K1C PLA clearance\n"
            "2026-10-15,brackets/snap-clip,reality-gate,snap_lip_gap,S2,0.30,0.28,-0.02,-6.6,PASS,PETG,core-one,0.4,0.20,20,0.30 mm CAD gap snapped smoothly on Core One\n",
            encoding="utf-8",
        )

        # 5. Sent record
        plate = root / "build" / "brackets" / "snap-clip-i1"
        plate.mkdir(parents=True)
        (plate / "sent.json").write_text(
            json.dumps(
                {
                    "sent_at": "2026-11-10T12:00:00Z",
                    "gcode": "plate_1.gcode",
                    "gcode_sha256": "abcdef1234567890",
                    "name": "snap-clip-abcdef12.gcode",
                    "host": "printer.local",
                    "started": True,
                }
            ),
            encoding="utf-8",
        )

        # 6. Photos JSONL
        photos = root / "photos.jsonl"
        photos.write_text(
            json.dumps(
                {
                    "path": "/tmp/fake/shot1.jpg",
                    "project": "demo",
                    "subject": "snap-clip",
                    "taken": "2026-11-10T14:15:00",
                    "part": "brackets/snap-clip",
                    "version": "sc1",
                    "tags": ["fit", "petg"],
                    "shows": "Snap tooth seated on frame rail",
                    "notes": ["Tight on removal"],
                    "post": "no",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # 7. Notes dir with active vs superseded decisions + wikilinks
        notes = root / "notes" / "projects" / "demo" / "decisions"
        notes.mkdir(parents=True)
        (notes / "2026-07-10-old-brim.md").write_text(
            "---\ntype: decision\nproject: demo\ndate: 2026-07-10\nstatus: superseded\ntags: [k1c, adhesion]\n---\n"
            "# Old K1C brim default\n\nAlways use a 5 mm brim on K1C.\n",
            encoding="utf-8",
        )
        (notes / "2026-11-11-no-brim-core-one.md").write_text(
            "---\ntype: decision\nproject: demo\ndate: 2026-11-11\nstatus: accepted\nsupersedes: 2026-07-10-old-brim\ntags: [core-one, petg, adhesion]\n---\n"
            "# Core One PETG no-brim default\n\nUse no brim on Core One; supersedes [[2026-07-10-old-brim]].\n",
            encoding="utf-8",
        )
        return photos, root / "notes"

    def test_sync_incremental_search_and_readonly_sql(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            photos, notes_dir = self._build_synthetic_repo(root)
            db = root / ".cache" / "evidence-index.db"

            # Full initial sync
            s1 = sync_index(root, db, photos_path=photos, notes_dirs=[notes_dir])
            self.assertEqual(s1["counts"]["parts"], 1)
            self.assertEqual(s1["counts"]["sends"], 1)
            self.assertGreaterEqual(s1["counts"]["print_evidence"], 5)
            self.assertEqual(s1["parse_errors"], 1)  # malformed YAML recovered gracefully
            self.assertGreaterEqual(s1["counts"]["doc_links"], 1)

            # Second sync with no file changes -> 0 updated files
            s2 = sync_index(root, db, photos_path=photos, notes_dirs=[notes_dir])
            self.assertEqual(s2["updated_files"], 0)
            self.assertEqual(s2["pruned_files"], 0)

            # Search PETG Core One snap -> hits both QA report and measurement, excludes K1C historical
            res_snap = search_evidence(db, "snap", material="petg", printer="core-one")
            self.assertGreaterEqual(len(res_snap["evidence"]), 2)
            self.assertTrue(all(r["material"] == "PETG" for r in res_snap["evidence"]))
            self.assertTrue(all(r["printer"] == "core-one" for r in res_snap["evidence"]))

            # Tighter AND query narrows to the exact 0.25 mm clearance report
            res_clr = search_evidence(db, "snap clearance", material="petg", printer="core-one")
            self.assertGreaterEqual(len(res_clr["evidence"]), 1)
            self.assertIn("0.25", res_clr["evidence"][0]["snippet"])
            # Dict `outcome: {state: reported}` must extract scalar reading, never dump Python dict
            for r in res_clr["evidence"]:
                self.assertFalse(r["reading"].startswith("{"), f"raw dict leaked into reading: {r['reading']}")

            # Explicit uppercase FTS5 operators (OR/AND/NOT/NEAR) must not raise syntax errors
            res_or = search_evidence(db, "snap OR nonexistent-term OR Wi-Fi NOT missing NEAR edge")
            self.assertGreaterEqual(len(res_or["evidence"]), 2)

            # Historical K1C measurement hidden unless include_historical=True
            k1c_hidden = search_evidence(db, "legacy K1C", table="evidence", include_historical=False)
            self.assertEqual(len(k1c_hidden["evidence"]), 0)
            k1c_shown = search_evidence(db, "legacy K1C", table="evidence", include_historical=True)
            self.assertEqual(len(k1c_shown["evidence"]), 1)

            # Superseded decision hidden by default, returned when include_historical=True
            d_active = search_evidence(db, "brim", table="docs", include_historical=False)
            self.assertEqual(len(d_active["docs"]), 1)
            self.assertIn("no-brim", d_active["docs"][0]["source_path"])
            d_all = search_evidence(db, "brim", table="docs", include_historical=True)
            self.assertEqual(len(d_all["docs"]), 2)

            # Read-only SQL: valid SELECT + FTS5 JOIN + bm25 works
            q = run_readonly_sql(
                db,
                "SELECT e.part_id, e.material, e.printer, e.reading "
                "FROM print_evidence_fts JOIN print_evidence e ON e.id = print_evidence_fts.rowid "
                "WHERE print_evidence_fts MATCH 'snap' AND e.is_historical = 0 "
                "ORDER BY bm25(print_evidence_fts)",
            )
            self.assertGreaterEqual(q["row_count"], 2)

            # Read-only SQL: mutating / dangerous statements MUST be rejected
            for bad_sql in (
                "DROP TABLE print_evidence",
                "DELETE FROM print_evidence",
                "INSERT INTO meta VALUES('x','y')",
                "PRAGMA user_version = 9",
                "ATTACH DATABASE ':memory:' AS x",
                "SELECT 1; DROP TABLE parts",
            ):
                with self.assertRaises((ValueError, sqlite3.Error), msg=f"Should reject: {bad_sql}"):
                    run_readonly_sql(db, bad_sql)

            # Schema inspection works under read-only authorizer
            sch = describe_schema(db)
            self.assertEqual(sch["tables"]["parts"]["rows"], 1)

            # Incremental delete + modify works cleanly
            (root / "parts" / "brackets" / "snap-clip" / "qa" / "founder-broken-2026-10-01.yaml").unlink()
            s3 = sync_index(root, db, photos_path=photos, notes_dirs=[notes_dir])
            self.assertEqual(s3["pruned_files"], 1)
            self.assertEqual(s3["updated_files"], 0)

    def test_cli_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            photos, notes_dir = self._build_synthetic_repo(root)
            cli = HERE / "evidence_query.py"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(cli),
                    "--root",
                    str(root),
                    "--photos",
                    str(photos),
                    "--notes-dir",
                    str(notes_dir),
                    "--json",
                    "search",
                    "snap",
                    "--material",
                    "PETG",
                ],
                text=True,
                capture_output=True,
                check=True,
            )
            data = json.loads(proc.stdout)
            self.assertGreaterEqual(len(data["evidence"]), 1)

            sql_proc = subprocess.run(
                [
                    sys.executable,
                    str(cli),
                    "--root",
                    str(root),
                    "--no-sync",
                    "--json",
                    "sql",
                    "SELECT part_id, geometry_kind, fit_critical_count FROM parts",
                ],
                text=True,
                capture_output=True,
                check=True,
            )
            sqldata = json.loads(sql_proc.stdout)
            self.assertEqual(sqldata["row_count"], 1)
            self.assertEqual(sqldata["rows"][0]["geometry_kind"], "implicit-mesh")


if __name__ == "__main__":
    unittest.main()
