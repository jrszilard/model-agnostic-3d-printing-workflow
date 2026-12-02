#!/usr/bin/env python3
"""Offline unit tests for platform/pipeline/review_packet.py."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import iterate  # noqa: E402
import review_packet  # noqa: E402


SAMPLE_SPEC = """part_id: test/clip-demo
handle: clip-demo
title: Demo snap clip
status: draft
units: mm
primary_stl: stl/clip-demo.stl
primary_step: step/clip-demo.step
build:
  source: src/clip-demo.py
  outputs:
    - stl/clip-demo.stl
    - step/clip-demo.step
design:
  schema: 1
  mode: restore
  purpose: Replace OEM spring clip with matching bore and recessed sloped jaw.
  references:
    - id: oem-clip-sample
      role: source
      evidence: [photoref/clip-demo/oem-side.jpg]
dimensions:
  - name: bore_d
    nominal: 6.4
    tol: 0.2
    axis: xy
    provenance: measured
    fit_critical: true
    reference: replicate
fits:
  - name: rod_snap
    type: slip
    mates_with: 6.0 mm steel rod
    target_clearance: 0.2
"""


class ReviewPacketTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.part = self.root / "parts" / "clips" / "clip-demo"
        for sub in ("src", "stl", "step", "preview", "qa/iterations"):
            (self.part / sub).mkdir(parents=True)
        (self.part / "spec.yaml").write_text(SAMPLE_SPEC, encoding="utf-8")
        (self.part / "src" / "clip-demo.py").write_text("# demo generator\nprint('ok')\n", encoding="utf-8")
        (self.part / "stl" / "clip-demo.stl").write_bytes(b"solid s\nendsolid s\n")
        (self.part / "verify.stamp").write_text("verdict=PASS\ngeom=abcd1234\nstep=step/clip-demo.step\n", encoding="utf-8")
        (self.part / "preview" / "clip-demo_iso.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        (self.part / "preview" / "clip-demo_top_labelled.png").write_bytes(b"\x89PNG\r\n\x1a\nfake2")
        (self.part / "preview" / "clip-demo.labelmap.json").write_text(
            json.dumps({
                "source": "../step/clip-demo.step",
                "faces": [
                    {"id": "F01", "kind": "flat", "area_mm2": 180.0, "centroid": [0, 0, 0], "normal": [0, 0, -1], "labelled": True}
                ],
            }),
            encoding="utf-8",
        )
        (self.part / "qa" / "iterations" / "2026-11-29-iter1.yaml").write_text(
            "schema: 1\nobservations: bore was 0.15 mm tight on rod\n",
            encoding="utf-8",
        )
        self.photoref = self.root / "photoref" / "clip-demo"
        self.photoref.mkdir(parents=True)
        (self.photoref / "oem-side.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpg")
        self.state = self.root / "iter-state"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_part_review_packet_includes_photoref_qa_and_spec_lock(self) -> None:
        iterate.lock_spec(self.part, self.state)
        pkt = review_packet.build_packet(self.part, state_dir=self.state)
        self.assertIn("Advisory review packet only", pkt["authority"])
        self.assertEqual(pkt["target_kind"], "part")
        self.assertFalse(pkt["spec_audit"]["spec_lock"]["spec_drift"])
        self.assertEqual(len(pkt["visual_artifacts"]["labelled_drawings"]), 1)
        self.assertEqual(len(pkt["visual_artifacts"]["photoref"]), 1)
        self.assertIsNotNone(pkt["qa_latest"])
        self.assertEqual(len(pkt["adversarial_rubric"]), 5)

        md = review_packet.format_markdown(pkt)
        self.assertIn("INTACT", md)
        self.assertIn("oem-side.jpg", md)
        self.assertIn("bore was 0.15 mm tight", md)
        self.assertIn("F01", md)
        # Never hide paths inside markdown links for artifact listings
        self.assertNotIn("](", md)

    def test_spec_drift_is_flagged_loudly_in_review_packet(self) -> None:
        iterate.lock_spec(self.part, self.state)
        (self.part / "spec.yaml").write_text(SAMPLE_SPEC.replace("tol: 0.2", "tol: 1.5"), encoding="utf-8")

        pkt = review_packet.build_packet(self.part, state_dir=self.state)
        self.assertTrue(pkt["spec_audit"]["spec_lock"]["spec_drift"])
        self.assertIn("CRITICAL: spec_lock reports SPEC_DRIFT", pkt["adversarial_rubric"][0]["check"])
        md = review_packet.format_markdown(pkt)
        self.assertIn("SPEC_DRIFT: TRUE", md)
        self.assertIn("+    tol: 1.5", md)

    def test_plate_review_packet_resolves_part_and_supports_plot(self) -> None:
        plate = self.root / "build" / "clip-demo-pla"
        plate.mkdir(parents=True)
        (plate / "plate_geom.txt").write_text(f"abcd1234  {self.part / 'stl' / 'clip-demo.stl'}\n", encoding="utf-8")
        (plate / "handoff.txt").write_text("verify_slice=PASS\n", encoding="utf-8")
        (plate / "verify_slice.txt").write_text("PASS\n", encoding="utf-8")
        (plate / "plate.3mf").write_bytes(b"PK\x03\x04fake3mf")
        (plate / "plate_1.gcode").write_text("; gcode\nG28\n", encoding="utf-8")
        (plate / "supports.png").write_bytes(b"\x89PNG\r\n\x1a\nfakesupports")

        pkt = review_packet.build_packet(plate, state_dir=self.state)
        self.assertEqual(pkt["target_kind"], "plate")
        self.assertEqual(pkt["spec_audit"]["part_id"], "test/clip-demo")
        self.assertTrue(pkt["visual_artifacts"]["supports_plot"]["exists"])
        self.assertIn("supports.png", pkt["visual_artifacts"]["supports_plot"]["path"])
        md = review_packet.format_markdown(pkt)
        self.assertIn("## 4. Plate & Handoff Artifacts", md)
        self.assertIn("supports.png", md)

    def test_stale_variant_renders_are_filtered_and_reported_qa_survives_font_hashes(self) -> None:
        # Stale historical renders alongside current primary_stl stem renders
        (self.part / "preview" / "clip-demo--old_iso.png").write_bytes(b"\x89PNG\r\n\x1a\nold")
        (self.part / "preview" / "clip-demo--old_top_labelled.png").write_bytes(b"\x89PNG\r\n\x1a\nold")
        # Latest QA is a planned record with huge font hash noise; older QA has the bench report.
        font_noise = "\n".join(f"          /usr/share/fonts/F{i}.ttf: {'a'*64}" for i in range(150))
        (self.part / "qa" / "iterations" / "2026-12-01-i1.yaml").write_text(
            "iteration_id: 2026-12-01-i1\n"
            "artifact:\n  source:\n    producer:\n      record:\n        interpreter:\n          fonts:\n"
            f"{font_noise}\n"
            "outcome:\n  state: reported\n"
            "reports:\n  - by: Operator\n    said: 'finger tab drooped without supports'\n",
            encoding="utf-8",
        )
        (self.part / "qa" / "iterations" / "2026-12-02-i2.yaml").write_text(
            "iteration_id: 2026-12-02-i2\noutcome:\n  state: planned\nreports: []\n",
            encoding="utf-8",
        )

        pkt = review_packet.build_packet(self.part, state_dir=self.state)
        view_names = [Path(v["path"]).name for v in pkt["visual_artifacts"]["views"]]
        lbl_names = [Path(v["path"]).name for v in pkt["visual_artifacts"]["labelled_drawings"]]
        self.assertEqual(view_names, ["clip-demo_iso.png"])
        self.assertEqual(lbl_names, ["clip-demo_top_labelled.png"])
        md = review_packet.format_markdown(pkt)
        self.assertIn("finger tab drooped without supports", md)
        self.assertNotIn("/usr/share/fonts/F99.ttf", md)

    def test_plate_island_warn_and_missing_object_labels_surface_in_rubric(self) -> None:
        plate = self.root / "build" / "clip-demo-bad"
        plate.mkdir(parents=True)
        (plate / "plate_geom.txt").write_text(f"abcd1234  {self.part / 'stl' / 'clip-demo.stl'}\n", encoding="utf-8")
        (plate / "verify_slice.txt").write_text("PASS\n", encoding="utf-8")
        (plate / "slice_meta.json").write_text('{"object_labels": false}\n', encoding="utf-8")
        (plate / "plate_parts.txt").write_text("a.stl\nb.stl\n", encoding="utf-8")
        (plate / "island_check.txt").write_text(
            "ISLAND CHECK: WARN — 3 unanchored start/overhang spot(s) (max 7.52 mm)\n", encoding="utf-8"
        )
        (plate / "plate_1.gcode").write_text("; gcode\nG28\n", encoding="utf-8")

        pkt = review_packet.build_packet(plate, state_dir=self.state)
        self.assertFalse(pkt["plate"]["island_check"]["passed"])
        self.assertEqual(pkt["plate"]["object_labels"], {"enabled": False, "piece_count": 2})
        md = review_packet.format_markdown(pkt)
        self.assertIn("ADVISORY WARN", md)
        self.assertIn("multi-piece plate without per-object cancel labels", md)
        self.assertIn("CRITICAL: island_check flagged", md)


if __name__ == "__main__":
    unittest.main()
