"""Unit tests for HF Jobs license, privacy, and budget guardrails (stdlib only)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import run_hf_sculpt_job as runner  # noqa: E402


class TestBurstGuardrails(unittest.TestCase):
    def test_commercial_asset_allows_trellis_v1_and_blocks_trellis_v2(self):
        v1 = runner.load_commercial_asset("trellis_v1")
        self.assertEqual(v1["tier"], "commercial_ok")
        self.assertEqual(len(v1["revision"]), 40)

        pc = runner.load_commercial_asset("partcrafter")
        self.assertEqual(pc["tier"], "commercial_ok")

        with self.assertRaises(PermissionError):
            runner.load_commercial_asset("trellis_v2")

    def test_budget_guard_caps_timeout_and_flavor(self):
        runner.validate_job_budget("a10g-small", 12)
        with self.assertRaises(ValueError):
            runner.validate_job_budget("l4x1", 60)
        with self.assertRaises(ValueError):
            runner.validate_job_budget("h100x8", 5)

    def test_privacy_guard_blocks_donor_photos(self):
        with self.assertRaises(PermissionError):
            runner.assert_non_private_images([Path("/tmp/example/photoref/donor_part.jpg")])

    def test_dry_run_succeeds_without_hf_token(self):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "concept.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            rc = runner.main([
                "--asset", "trellis_v1",
                "--images", str(img),
                "--seeds", "1", "42",
                "--flavor", "a10g-small",
                "--timeout-min", "10",
                "--output-repo", "example-user/sculpt-test",
                "--dry-run",
            ])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
