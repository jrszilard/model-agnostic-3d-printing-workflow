#!/usr/bin/env python3
"""Offline unit tests for platform/pipeline/versions.py and workflow integrations."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from PIL import Image
import yaml

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "verify"), str(HERE / "memory")]

import evidence_index  # noqa: E402
import evidence_query  # noqa: E402
import next_action  # noqa: E402
import review_packet  # noqa: E402
import source_scope  # noqa: E402
import versions  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=env)
    return proc.stdout.strip()


def _make_png(path: Path, color: tuple[int, int, int] = (70, 120, 190)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (320, 240), color)
    im.save(path, format="PNG")


class VersionsLedgerTests(unittest.TestCase):
    def _init_repo_with_part(self, td: Path, part_rel: str = "parts/clips/cable-guide", handle: str = "cable-guide") -> tuple[Path, Path]:
        _git(td, "init", "-q")
        _git(td, "config", "user.email", "test@example.com")
        _git(td, "config", "user.name", "Test User")
        part = td / part_rel
        for sub in ("src", "stl", "step", "preview", "qa/iterations"):
            (part / sub).mkdir(parents=True, exist_ok=True)
        (part / "spec.yaml").write_text(
            f"part_id: {part_rel[len('parts/'):]}\n"
            f"handle: {handle}\n"
            f"title: Synthetic Cable Guide\n"
            f"status: draft\n"
            f"primary_stl: stl/{handle}.stl\n"
            f"primary_step: step/{handle}.step\n"
            f"build:\n  source: src/{handle}.py\n"
            f"design:\n  schema: 1\n  mode: originate\n  purpose: Route one cable cleanly\n  references: []\n"
            f"dimensions: []\n",
            encoding="utf-8",
        )
        (part / "src" / f"{handle}.py").write_text("# generator\n", encoding="utf-8")
        (part / "stl" / f"{handle}.stl").write_bytes(b"solid demo\nendsolid demo\n")
        (part / "step" / f"{handle}.step").write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")
        _make_png(part / "preview" / f"{handle}_iso.png", (40, 110, 180))
        _git(td, "add", ".")
        _git(td, "commit", "-q", "-m", "initial synthetic part")
        return td, part

    def test_record_variants_print_attempts_and_contact_sheet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, part = self._init_repo_with_part(Path(tmp))

            # Refuses setting physical `passed` via record
            with self.assertRaises(ValueError):
                versions.record_version(part, slug="bad-pass", status="passed")

            doc1, e1 = versions.record_version(part, slug="initial-clip", status="digital", note="First CAD pass")
            self.assertEqual(e1["id"], "v1")
            self.assertEqual(e1["deboss"], "V1")
            self.assertEqual(doc1["current"], "v1")
            self.assertTrue((part / "VERSIONS.png").is_file())
            self.assertTrue((part / ".versions" / "v1.png").is_file())
            # Must never write VERSIONS.png into preview/
            self.assertFalse((part / "preview" / "VERSIONS.png").exists())

            # Same-plate variants v2a / v2b
            _, e2a = versions.record_version(part, slug="tight-jaw", variant="a", status="planned", note="0.2mm clearance")
            _, e2b = versions.record_version(part, slug="loose-jaw", variant="b", status="planned", note="0.4mm clearance")
            self.assertEqual(e2a["id"], "v2a")
            self.assertEqual(e2a["deboss"], "V2A")
            self.assertEqual(e2b["id"], "v2b")
            self.assertEqual(e2b["deboss"], "V2B")

            # Print attempt v2a.p1 on existing geometry (does not bump geometry version)
            _, p1 = versions.record_version(
                part,
                slug="petg-nobrim",
                version_id="v2a",
                print_attempt=True,
                plate="build/clips/cable-guide/v2a-p1",
                status="reported",
                note="clean print",
            )
            self.assertEqual(p1["id"], "v2a.p1")

            # Next geometry version is v3
            _, e3 = versions.record_version(part, slug="rounded-entry", status="draft", legacy_code="cg3")
            self.assertEqual(e3["id"], "v3")
            self.assertEqual(e3["deboss"], "V3")

            # Contact sheet is a valid PNG with expected non-trivial dimensions
            sheet = part / "VERSIONS.png"
            with Image.open(sheet) as im:
                self.assertEqual(im.format, "PNG")
                self.assertGreaterEqual(im.width, 700)
                self.assertGreaterEqual(im.height, 400)

            # Resolve by vN, vNa, print attempt, deboss, slug, and legacy alias
            v, pr, cands = versions.resolve_in_part(part, "v2a")
            self.assertEqual(v["slug"], "tight-jaw")
            self.assertIsNone(pr)
            self.assertEqual(cands, [])

            v, pr, _ = versions.resolve_in_part(part, "v2a.p1")
            self.assertEqual(v["id"], "v2a")
            self.assertEqual(pr["id"], "v2a.p1")

            v, _, _ = versions.resolve_in_part(part, "V2B")
            self.assertEqual(v["id"], "v2b")

            v, _, _ = versions.resolve_in_part(part, "cg3")
            self.assertEqual(v["id"], "v3")

            matches = versions.resolve_across_repo(Path(tmp), "cable-guide tight-jaw")
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]["version"]["id"], "v2a")

    def test_backfill_preserves_authority_and_legacy_aliases_without_touching_version_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, part = self._init_repo_with_part(Path(tmp), "parts/exterior/mirror-bolt", "mirror-bolt")
            # Existing car-venture singular version.yaml must stay completely untouched
            singular = part / "version.yaml"
            singular_body = "version: 2\ncreated: '2026-10-15'\n"
            singular.write_text(singular_body, encoding="utf-8")

            # Iteration 1: reported works (NOT human-attested passed -> must stay 'reported', NEVER 'passed')
            (part / "qa" / "iterations" / "2026-10-15-fa1-i1.yaml").write_text(
                "schema: 1\n"
                "iteration_id: 2026-10-15-fa1-i1\n"
                "part_id: exterior/mirror-bolt\n"
                "objective: First dry fit with narrow socket\n"
                "outcome:\n  state: reported\n"
                "reports:\n  - reading: works\n    words: fits snug on bench\n",
                encoding="utf-8",
            )
            # Iteration 2: human-attested passed
            (part / "qa" / "iterations" / "2026-10-16-fa2-i2.yaml").write_text(
                "schema: 1\n"
                "iteration_id: 2026-10-16-fa2-i2\n"
                "part_id: exterior/mirror-bolt\n"
                "objective: Widen neck by 1.5mm for retention\n"
                "outcome:\n  state: passed\n"
                "attestation:\n  by: Justin\n  at: '2026-10-16T12:00:00Z'\n  method: physical-observation\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "add qa iterations")

            doc = versions.backfill_part(part, write=True, render_sheet=True)
            self.assertEqual(len(doc["versions"]), 2)
            v1, v2 = doc["versions"]
            self.assertEqual(v1["id"], "v1")
            self.assertEqual(v1["legacy_code"], "fa1")
            self.assertEqual(v1["deboss"], "FA1")
            self.assertEqual(v1["status"], "reported")  # never promoted to passed!
            self.assertEqual(v2["id"], "v2")
            self.assertEqual(v2["legacy_code"], "fa2")
            self.assertEqual(v2["status"], "passed")
            # Singular version.yaml untouched
            self.assertEqual(singular.read_text(encoding="utf-8"), singular_body)
            self.assertTrue((part / "VERSIONS.png").is_file())

            # Querying by legacy code fa1 or v1 both resolve cleanly
            m_fa1 = versions.resolve_across_repo(repo, "mirror-bolt fa1")
            m_v1 = versions.resolve_across_repo(repo, "mirror-bolt v1")
            self.assertEqual(len(m_fa1), 1)
            self.assertEqual(len(m_v1), 1)
            self.assertEqual(m_fa1[0]["version"]["id"], m_v1[0]["version"]["id"])

    def test_backfill_orders_numeric_legacy_series_even_when_only_latest_has_qa_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, part = self._init_repo_with_part(Path(tmp), "parts/decor/demo-hook", "demo-hook")
            for code in ("gd4", "gd5", "gd6", "gd7"):
                (part / "stl" / f"demo-hook--{code}.stl").write_bytes(f"solid {code}\nendsolid {code}\n".encode())
            (part / "qa" / "iterations" / "2026-11-21-gd7-i1.yaml").write_text(
                "schema: 1\niteration_id: 2026-11-21-gd7-i1\npart_id: decor/demo-hook\n"
                "objective: Wall fit check for GD7\noutcome:\n  state: reported\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "add gd4..gd7")
            doc = versions.backfill_part(part, write=True, render_sheet=True)
            codes = [v.get("legacy_code") for v in doc["versions"]]
            self.assertEqual(codes, ["gd4", "gd5", "gd6", "gd7"])
            self.assertEqual(doc["current"], "v4")

    def test_sync_tag_requires_human_attested_passed_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, part = self._init_repo_with_part(Path(tmp))
            versions.record_version(part, slug="baseline", status="draft", render_sheet=False)

            qa_unattested = part / "qa" / "iterations" / "2026-12-01-i1.yaml"
            qa_unattested.write_text("schema: 1\niteration_id: 2026-12-01-i1\noutcome:\n  state: reported\n", encoding="utf-8")
            qa_passed = part / "qa" / "iterations" / "2026-12-02-i2.yaml"
            qa_passed.write_text(
                "schema: 1\niteration_id: 2026-12-02-i2\noutcome:\n  state: passed\n"
                "attestation:\n  by: Justin\n  at: '2026-12-02T10:00:00Z'\n  method: physical-observation\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "record qa")
            _git(repo, "tag", "-a", "passed/demo-1", "-m", "human passed")

            with self.assertRaises(ValueError):
                versions.sync_tag(part, tag="passed/demo-1", status="passed", qa_path=str(qa_unattested), render_sheet=False)

            updated = versions.sync_tag(part, tag="passed/demo-1", status="passed", qa_path=str(qa_passed), render_sheet=False)
            self.assertIsNotNone(updated)
            self.assertEqual(updated["status"], "passed")
            self.assertEqual(updated["tag"], "passed/demo-1")

    def test_workflow_integrations_source_scope_next_action_review_packet_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, part = self._init_repo_with_part(Path(tmp))
            versions.record_version(
                part,
                slug="four-clip-braces",
                status="planned",
                legacy_code="k72b",
                note="Test breakaway print braces",
            )

            # 1. source_scope ignores versions.yaml, VERSIONS.png, and .versions/
            spec = yaml.safe_load((part / "spec.yaml").read_text(encoding="utf-8"))
            scopes = source_scope.declarations(repo, part, spec)
            snap = source_scope.snapshot(repo, scopes)
            tracked_files = {f for row in snap for f in row["files"]}
            self.assertFalse(any("versions.yaml" in f or "VERSIONS.png" in f or ".versions" in f for f in tracked_files))

            # 2. next_action surfaces version label without changing action/stop semantics
            na = next_action.inspect(part)
            self.assertEqual(na["kind"], "part")
            self.assertEqual(na["version"], "v1 (four-clip-braces)")
            self.assertEqual(na["action"], "locate_recipe")
            self.assertTrue(na["stop"])

            # 3. review_packet includes version_ledger in JSON and Markdown
            pkt = review_packet.build_packet(part, state_dir=Path(tmp) / ".iterate")
            self.assertIsNotNone(pkt["version_ledger"])
            self.assertEqual(pkt["version_ledger"]["label"], "v1 (four-clip-braces)")
            md = review_packet.format_markdown(pkt)
            self.assertIn("four-clip-braces", md)
            self.assertIn("VERSIONS.png", md)

            # 4. evidence_index indexes versions.yaml so FTS5 search resolves v1 / slug / alias
            db = repo / ".cache" / "evidence-index.db"
            evidence_index.sync_index(repo, db)
            res = evidence_query.search_evidence(db, "four-clip-braces", table="docs")
            self.assertGreaterEqual(len(res["docs"]), 1)
            self.assertEqual(res["docs"][0]["note_type"], "versions")
            res_alias = evidence_query.search_evidence(db, "k72b", table="docs")
            self.assertGreaterEqual(len(res_alias["docs"]), 1)

    def test_audit_flags_missing_ledger_unrecorded_geom_and_adhoc_stems(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, part = self._init_repo_with_part(Path(tmp), "parts/storage/roller-demo", "roller-demo")
            # Switch primary_stl to an ad-hoc acronym stem (like --r2-six-socket.stl) with no versions.yaml
            ad_hoc_stl = part / "stl" / "roller-demo--r2-six-socket.stl"
            ad_hoc_stl.write_bytes(b"solid r2\nendsolid r2\n")
            spec_text = (part / "spec.yaml").read_text(encoding="utf-8").replace(
                "primary_stl: stl/roller-demo.stl",
                "primary_stl: stl/roller-demo--r2-six-socket.stl",
            )
            (part / "spec.yaml").write_text(spec_text, encoding="utf-8")

            # 1. Missing ledger + ad-hoc acronym stem both flagged loudly
            aud = versions.audit_part(part)
            self.assertEqual(aud["status"], "WARN")
            codes = {w["code"] for w in aud["warnings"]}
            self.assertIn("MISSING_LEDGER", codes)
            self.assertIn("LEGACY_ACRONYM_STEM", codes)

            # review_packet and next_action surface the advisory warnings cleanly
            pkt = review_packet.build_packet(part, state_dir=Path(tmp) / ".iterate")
            self.assertEqual(pkt["version_audit"]["status"], "WARN")
            self.assertEqual(len(pkt["adversarial_rubric"]), 5)
            md = review_packet.format_markdown(pkt)
            self.assertIn("MISSING_LEDGER", md)
            self.assertIn("LEGACY_ACRONYM_STEM", md)

            na = next_action.inspect(part)
            self.assertEqual(na["version_audit"]["status"], "WARN")
            self.assertIn("VERSION LEDGER (advisory):", next_action.render(na))

            # 2. Record v1 with legacy_code=r2 -> grandfathers the legacy stem and clears all warnings
            versions.record_version(part, slug="six-socket-frame", legacy_code="r2", status="draft")
            aud_ok = versions.audit_part(part)
            self.assertEqual(aud_ok["status"], "OK")
            self.assertEqual(aud_ok["warnings"], [])

            # 3. Mutate the STL bytes without recording a new version -> UNRECORDED_GEOM warning
            ad_hoc_stl.write_bytes(b"solid r2_modified\nendsolid r2_modified\n")
            aud_stale = versions.audit_part(part)
            self.assertEqual(aud_stale["status"], "WARN")
            self.assertIn("UNRECORDED_GEOM", {w["code"] for w in aud_stale["warnings"]})

            # 4. Removing VERSIONS.png flags MISSING_CONTACT_SHEET
            (part / "VERSIONS.png").unlink()
            aud_sheet = versions.audit_part(part)
            self.assertIn("MISSING_CONTACT_SHEET", {w["code"] for w in aud_sheet["warnings"]})

            # 5. Plate with 3-column plate_geom.txt resolves part and flags UNRECORDED_GEOM in next_action + review_packet
            plate = repo / "build" / "storage" / "roller-demo" / "v1-p1"
            plate.mkdir(parents=True)
            fake_geom = "deadbeef"
            (plate / "plate_geom.txt").write_text(
                f"{fake_geom}  {'deadbeef' * 8}  {ad_hoc_stl}\nversion=main@abc1234\n",
                encoding="utf-8",
            )
            (plate / "verify_slice.txt").write_text("PASS\n", encoding="utf-8")
            na_plate = next_action.inspect(plate)
            self.assertEqual(na_plate["version_audit"]["status"], "WARN")
            self.assertIn("UNRECORDED_GEOM", {w["code"] for w in na_plate["version_audit"]["warnings"]})
            pkt_plate = review_packet.build_packet(plate, state_dir=Path(tmp) / ".iterate")
            self.assertIn("UNRECORDED_GEOM", {w["code"] for w in pkt_plate["version_audit"]["warnings"]})


if __name__ == "__main__":
    unittest.main()
