#!/usr/bin/env python3
"""Offline unit tests for platform/pipeline/iterate.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import iterate  # noqa: E402


def make_script(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


SAMPLE_SPEC = """part_id: test/sample-part
handle: sample-part
title: Sample test part
status: draft
units: mm
primary_stl: stl/sample-part.stl
primary_step: step/sample-part.step
build:
  source: src/sample-part.py
  outputs:
    - stl/sample-part.stl
    - step/sample-part.step
dimensions:
  - name: width
    nominal: 20.0
    tol: 0.2
    axis: x
    provenance: standard
    fit_critical: false
"""


class IterateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.part = self.root / "part"
        for sub in ("src", "stl", "step", "preview"):
            (self.part / sub).mkdir(parents=True)
        (self.part / "spec.yaml").write_text(SAMPLE_SPEC, encoding="utf-8")
        (self.part / "src" / "sample-part.py").write_text("print('ok')\n", encoding="utf-8")
        (self.part / "stl" / "sample-part.stl").write_bytes(b"solid s\nendsolid s\n")
        self.state = self.root / "state"
        self.bin = self.root / "bin"
        self.bin.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _scripts(self, *, build_rc: int = 0, build_out: str = "built", verify_rc: int = 0, verify_out: str | None = None):
        if verify_out is None:
            verify_out = (
                "=== verify: test/sample-part ===\n"
                "  volume 1234.50 mm3 · bbox 20.000 x 10.000 x 5.000 · solids 1 · faces 6 · edges 12 · verts 8\n"
                "VERIFY_RESULT: PASS\n"
                "verdict recorded: PASS -> verify.stamp\n"
            )
        build_sh = make_script(self.bin / "build.sh", f"cat <<'EOF'\n{build_out}\nEOF\nexit {build_rc}")
        verify_sh = make_script(self.bin / "verify.sh", f"cat <<'EOF'\n{verify_out}\nEOF\nexit {verify_rc}")
        render_sh = make_script(
            self.bin / "render.sh",
            'STL="$1"; OUT="$2"; b=$(basename "${STL%.stl}"); mkdir -p "$OUT"; '
            'touch "$OUT/${b}_iso.png" "$OUT/${b}_top_labelled.png"; '
            'cat > "$OUT/${b}.labelmap.json" <<\'JSON\'\n'
            '{"source": "../step/sample-part.step", "faces": [\n'
            '  {"id": "F01", "kind": "flat", "area_mm2": 200.0, "centroid": [0,0,0], "normal": [0,0,-1], "labelled": true},\n'
            '  {"id": "F02", "kind": "round", "area_mm2": 45.2, "radius_mm": 3.2, "centroid": [0,2,2.5], "normal": [1,0,0], "labelled": true}\n'
            ']}\n'
            'JSON\n'
            'echo "rendered $OUT/${b}_iso.png   [geom deadbeef]"',
        )
        return build_sh, verify_sh, render_sh

    def test_pass_and_labelmap_summary(self) -> None:
        b, v, r = self._scripts()
        rep, rc = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b, verify_sh=v, render_sh=r)
        self.assertEqual(rc, 0)
        self.assertEqual(rep["result"], "PASS")
        self.assertEqual(rep["verify"]["scalars"]["solids"], 1)
        self.assertEqual(rep["render"]["geom_id"], "deadbeef")
        self.assertEqual(rep["labelmap"]["total_faces"], 2)
        self.assertEqual(rep["labelmap"]["top_faces"][0]["id"], "F01")
        text = iterate.format_text(rep)
        self.assertIn("ITERATE_RESULT: PASS", text)
        self.assertIn("F01", text)

    def test_spec_lock_blocks_drift_with_diff(self) -> None:
        lock = iterate.lock_spec(self.part, self.state)
        self.assertTrue(lock["locked"])
        b, v, r = self._scripts()

        rep_ok, rc_ok = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b, verify_sh=v, render_sh=r)
        self.assertEqual(rc_ok, 0)
        self.assertFalse(rep_ok["spec_lock"]["spec_drift"])

        # Executor attempts to loosen tolerance to silence a gate.
        spec_path = self.part / "spec.yaml"
        spec_path.write_text(SAMPLE_SPEC.replace("tol: 0.2", "tol: 2.0"), encoding="utf-8")

        rep_drift, rc_drift = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b, verify_sh=v, render_sh=r)
        self.assertEqual(rc_drift, 21)
        self.assertEqual(rep_drift["result"], "SPEC_DRIFT")
        self.assertTrue(rep_drift["spec_lock"]["spec_drift"])
        self.assertIn("-    tol: 0.2", rep_drift["spec_lock"]["diff"])
        self.assertIn("+    tol: 2.0", rep_drift["spec_lock"]["diff"])
        # Build must not have been invoked once drift fired.
        self.assertEqual(rep_drift["build"]["status"], "skipped")

        # Unlocking restores normal operation.
        iterate.unlock_spec(self.state)
        rep_after, rc_after = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b, verify_sh=v, render_sh=r)
        self.assertEqual(rc_after, 0)
        self.assertFalse(rep_after["spec_lock"]["locked"])

    def test_two_strike_escalation_on_repeated_probe_failure(self) -> None:
        probe_fail = (
            "=== verify: test/sample-part ===\n"
            "Probes (exact B-rep assertions over the final solid — A5):\n"
            "  [FAIL] bore-clear              box intersects solid (overlap 12.4 mm3)\n"
            "VERIFY_RESULT: FAIL\n"
        )
        b, v, r = self._scripts(verify_rc=1, verify_out=probe_fail)

        rep1, rc1 = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b, verify_sh=v, render_sh=r)
        self.assertEqual(rc1, 1)
        self.assertEqual(rep1["result"], "FAIL")
        self.assertEqual(rep1["failure_signature"], "verify:probe:bore-clear")
        self.assertEqual(rep1["strikes"]["count"], 1)
        self.assertFalse(rep1["strikes"]["escalate"])

        rep2, rc2 = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b, verify_sh=v, render_sh=r)
        self.assertEqual(rc2, 20)
        self.assertEqual(rep2["result"], "ESCALATE")
        self.assertEqual(rep2["strikes"]["count"], 2)
        self.assertTrue(rep2["strikes"]["escalate"])

        # Passing run resets strikes back to 0.
        b_ok, v_ok, r_ok = self._scripts()
        rep3, rc3 = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b_ok, verify_sh=v_ok, render_sh=r_ok)
        self.assertEqual(rc3, 0)
        self.assertEqual(rep3["strikes"]["count"], 0)

    def test_two_strike_escalation_on_occ_build_failure(self) -> None:
        occ_err = "Traceback...\nOCP.StdFail.StdFail_NotDone: BRep_API: command not done"
        b, v, r = self._scripts(build_rc=1, build_out=occ_err)

        rep1, rc1 = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b, verify_sh=v, render_sh=r)
        self.assertEqual(rc1, 1)
        self.assertTrue(rep1["failure_signature"].startswith("build:occ:"))

        rep2, rc2 = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b, verify_sh=v, render_sh=r)
        self.assertEqual(rc2, 20)
        self.assertEqual(rep2["result"], "ESCALATE")

        # Switching to a different error resets strike count to 1.
        b_diff, _, _ = self._scripts(build_rc=1, build_out="ValueError: radius must be positive")
        rep3, rc3 = iterate.run_iterate(self.part, state_dir=self.state, build_sh=b_diff, verify_sh=v, render_sh=r)
        self.assertEqual(rc3, 1)
        self.assertEqual(rep3["strikes"]["count"], 1)


if __name__ == "__main__":
    unittest.main()
