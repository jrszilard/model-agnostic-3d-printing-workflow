#!/usr/bin/env python3
"""Offline unit tests for platform/pipeline/agent-trials/bakeoff.py (zero network/LLM calls)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bakeoff  # noqa: E402


class BakeoffTests(unittest.TestCase):
    def test_cases_and_revisions_schema_valid(self) -> None:
        cases = bakeoff.load_cases()
        self.assertGreaterEqual(len(cases), 4)
        ids = {c["id"] for c in cases}
        self.assertIn("complex-multi-rev", ids)
        for c in cases:
            self.assertEqual(len(c["expected_bbox"]), 3)
            self.assertGreaterEqual(len(c["evaluator_probes"]), 5)
            targets = [c] + list(c.get("revisions") or [])
            for t in targets:
                for p in t["evaluator_probes"]:
                    reg = p["region"]
                    self.assertEqual(reg["shape"], "box")
                    self.assertLess(reg["xmin"], reg["xmax"])
                    self.assertLess(reg["ymin"], reg["ymax"])
                    self.assertLess(reg["zmin"], reg["zmax"])
                    self.assertIn(p["expect"], {"inside", "outside"})

    def test_model_registry_crud_add_disable_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mfile = Path(tmp) / "models.json"
            shutil.copy2(bakeoff.MODELS_PATH, mfile)

            rc = bakeoff.main([
                "--models-file", str(mfile), "models", "add", "qwen5-test",
                "--model", "opencode-go/qwen5-max:high", "--tier", "workhorse",
                "--in", "1.2", "--out", "3.6", "--cache-read", "0.06", "--notes", "future candidate",
            ])
            self.assertEqual(rc, 0)
            reg = bakeoff.load_registry(mfile)
            self.assertIn("qwen5-test", reg["models"])
            self.assertEqual(bakeoff.resolve_model_ref("qwen5-test", reg), ("qwen5-test", "opencode-go/qwen5-max:high"))

            # Disabling blocks resolution until re-enabled
            self.assertEqual(bakeoff.main(["--models-file", str(mfile), "models", "disable", "qwen5-test"]), 0)
            with self.assertRaises(ValueError):
                bakeoff.resolve_model_ref("qwen5-test", bakeoff.load_registry(mfile))
            self.assertEqual(bakeoff.main(["--models-file", str(mfile), "models", "enable", "qwen5-test"]), 0)
            self.assertEqual(
                bakeoff.resolve_model_ref("qwen5-test", bakeoff.load_registry(mfile))[1],
                "opencode-go/qwen5-max:high",
            )

            # Removing deletes cleanly
            self.assertEqual(bakeoff.main(["--models-file", str(mfile), "models", "remove", "qwen5-test"]), 0)
            self.assertNotIn("qwen5-test", bakeoff.load_registry(mfile)["models"])

    def test_tiered_payg_pricing_and_arm_normalization(self) -> None:
        reg = bakeoff.load_registry()
        idx = bakeoff.build_rate_index(reg)

        # Standard tier (<272k ctx): 100k in ($8/M) + 10k out ($40/M) = $1.20
        c_std = bakeoff.estimate_payg_usd(
            "openai-codex/gpt-6.2-astra",
            {"input": 100_000, "output": 10_000, "cacheRead": 0, "cacheWrite": 0},
            rate_index=idx,
        )
        self.assertAlmostEqual(c_std, 1.20, places=4)

        # High-context tier (>272k ctx): 300k cacheRead ($0.8/M) + 10k out ($60/M) = $0.24 + $0.60 = $0.84
        c_high = bakeoff.estimate_payg_usd(
            "openai-codex/gpt-6.2-astra",
            {"input": 0, "output": 10_000, "cacheRead": 300_000, "cacheWrite": 0},
            rate_index=idx,
        )
        self.assertAlmostEqual(c_high, 0.84, places=4)

        # Arm normalization (dynamic + legacy aliases)
        self.assertEqual(bakeoff.normalize_arm("control-frontier", reg), ("control", None))
        self.assertEqual(bakeoff.normalize_arm("sandwich:kimi31", reg), ("sandwich", "kimi31"))
        self.assertEqual(bakeoff.normalize_arm("direct:qwen4", reg), ("direct", "qwen4"))
        self.assertEqual(bakeoff.normalize_arm("sandwich-flash", reg), ("sandwich", "glm-flash"))

    def test_parse_pi_session_dir_and_incremental_diff(self) -> None:
        reg = bakeoff.load_registry()
        idx = bakeoff.build_rate_index(reg)
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            e1 = {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "opencode-go",
                    "model": "qwen4-max",
                    "stopReason": "toolUse",
                    "usage": {"input": 10000, "output": 1000, "cacheRead": 50000, "cacheWrite": 0},
                    "content": [{"type": "toolCall", "id": "tc1", "name": "edit", "arguments": {"path": "a.py"}}],
                },
            }
            e2 = {
                "type": "message",
                "message": {"role": "toolResult", "toolCallId": "tc1", "toolName": "edit", "isError": True, "content": []},
            }
            (sdir / "sess.jsonl").write_text(json.dumps(e1) + "\n" + json.dumps(e2) + "\n", encoding="utf-8")
            m1 = bakeoff.parse_pi_session_dir(sdir, rate_index=idx)
            self.assertEqual(m1["turns"], 1)
            self.assertEqual(m1["edit_errors"], 1)

            e3 = {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "opencode-go",
                    "model": "qwen4-max",
                    "stopReason": "stop",
                    "usage": {"input": 2000, "output": 500, "cacheRead": 60000, "cacheWrite": 0},
                    "content": [{"type": "text", "text": "VERDICT: READY_FOR_HUMAN"}],
                },
            }
            with (sdir / "sess.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(e3) + "\n")
            m2 = bakeoff.parse_pi_session_dir(sdir, rate_index=idx)
            delta = bakeoff.diff_metrics(m2, m1)
            self.assertEqual(delta["turns"], 1)
            self.assertEqual(delta["edit_errors"], 0)
            self.assertEqual(delta["output_tokens"], 500)
            self.assertEqual(bakeoff.parse_review_verdict(delta["last_assistant_text"]), "READY_FOR_HUMAN")


if __name__ == "__main__":
    unittest.main()
