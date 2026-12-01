#!/usr/bin/env python3
"""Offline unit tests for platform/pipeline/agent-trials/bakeoff.py (zero network/LLM calls)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bakeoff  # noqa: E402


class BakeoffTests(unittest.TestCase):
    def test_cases_schema_and_probes_valid(self) -> None:
        cases = bakeoff.load_cases()
        self.assertEqual(len(cases), 3)
        for c in cases:
            self.assertEqual(len(c["expected_bbox"]), 3)
            self.assertGreaterEqual(len(c["evaluator_probes"]), 5)
            for p in c["evaluator_probes"]:
                reg = p["region"]
                self.assertEqual(reg["shape"], "box")
                self.assertLess(reg["xmin"], reg["xmax"])
                self.assertLess(reg["ymin"], reg["ymax"])
                self.assertLess(reg["zmin"], reg["zmax"])
                self.assertIn(p["expect"], {"inside", "outside"})

    def test_payg_pricing_and_model_splitting(self) -> None:
        self.assertEqual(bakeoff.split_model_thinking("openai-codex/gpt-6.2-astra:high"), ("openai-codex/gpt-6.2-astra", "high"))
        self.assertEqual(bakeoff.split_model_thinking("opencode-go/qwen4-max"), ("opencode-go/qwen4-max", None))

        # 100k input + 10k output on gpt-6.2-astra ($8/M in, $40/M out) = $0.80 + $0.40 = $1.20
        cost = bakeoff.estimate_payg_usd(
            "openai-codex/gpt-6.2-astra",
            {"input": 100_000, "output": 10_000, "cacheRead": 0, "cacheWrite": 0},
        )
        self.assertAlmostEqual(cost, 1.20, places=4)

        # Same tokens on glm-5.3-flash ($0.15/M in, $0.50/M out) = $0.015 + $0.005 = $0.020
        cost_flash = bakeoff.estimate_payg_usd(
            "opencode-go/glm-5.3-flash",
            {"input": 100_000, "output": 10_000, "cacheRead": 0, "cacheWrite": 0},
        )
        self.assertAlmostEqual(cost_flash, 0.02, places=4)

    def test_parse_pi_session_dir_and_scorecard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            events = [
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "provider": "opencode-go",
                        "model": "qwen4-max",
                        "stopReason": "toolUse",
                        "usage": {"input": 10000, "output": 1000, "cacheRead": 50000, "cacheWrite": 0},
                        "content": [
                            {"type": "toolCall", "id": "tc1", "name": "edit", "arguments": {"path": "a.py"}},
                            {"type": "toolCall", "id": "tc2", "name": "read", "arguments": {"path": "preview/x_iso.png"}},
                        ],
                    },
                },
                {
                    "type": "message",
                    "message": {"role": "toolResult", "toolCallId": "tc1", "toolName": "edit", "isError": True, "content": []},
                },
                {
                    "type": "message",
                    "message": {"role": "toolResult", "toolCallId": "tc2", "toolName": "read", "isError": False, "content": []},
                },
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "provider": "openai-codex",
                        "model": "gpt-6.2-astra",
                        "stopReason": "stop",
                        "usage": {"input": 5000, "output": 500, "cacheRead": 0, "cacheWrite": 0},
                        "content": [{"type": "text", "text": "VERDICT: READY_FOR_HUMAN\nAll 5 rubric checks PASS."}],
                    },
                },
            ]
            (sdir / "sess.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            m = bakeoff.parse_pi_session_dir(sdir)
            self.assertEqual(m["turns"], 2)
            self.assertEqual(m["tool_calls"], 2)
            self.assertEqual(m["edit_calls"], 1)
            self.assertEqual(m["edit_errors"], 1)
            self.assertEqual(m["image_reads"], 1)
            self.assertGreater(m["payg_usd"], 0.0)
            self.assertEqual(bakeoff.parse_review_verdict(m["last_assistant_text"]), "READY_FOR_HUMAN")


if __name__ == "__main__":
    unittest.main()
