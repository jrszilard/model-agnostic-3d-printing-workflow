"""Unit tests for LAN-only photo+caliper intake guardrails and provenance enforcement."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import re_intake as ri  # noqa: E402


class TestLocalIntakeGuardrails(unittest.TestCase):
    def test_assert_local_or_lan_url_blocks_cloud_hosts(self):
        ri.assert_local_or_lan_url("http://localhost:11434/v1/chat/completions")
        ri.assert_local_or_lan_url("http://127.0.0.1:11434/v1/chat/completions")
        ri.assert_local_or_lan_url("http://workstation.lan:11434/v1/chat/completions")
        with self.assertRaises(PermissionError):
            ri.assert_local_or_lan_url("https://api.example.com/v1/chat/completions")
        with self.assertRaises(PermissionError):
            ri.assert_local_or_lan_url("https://router.huggingface.co/v1/chat/completions")

    def test_sanitize_provenance_downgrades_fabricated_measured(self):
        calipers = ri.parse_calipers_arg("overall_length=42.5mm, bore_id=6.2mm")
        fake_llm_output = {
            "dimensions": [
                {"name": "overall_length", "nominal_mm": 42.5, "provenance": "measured", "fit_critical": True},
                {"name": "hidden_tab_width", "nominal_mm": 8.0, "provenance": "measured", "fit_critical": True},
                {"name": "cosmetic_fillet", "nominal_mm": 2.0, "provenance": "measured", "fit_critical": False},
            ]
        }
        cleaned = ri.sanitize_provenance(fake_llm_output, calipers)
        by_name = {d["name"]: d for d in cleaned["dimensions"]}
        self.assertEqual(by_name["overall_length"]["provenance"], "measured")
        self.assertEqual(by_name["hidden_tab_width"]["provenance"], "pending-measurement")
        self.assertEqual(by_name["cosmetic_fillet"]["provenance"], "estimated")
        self.assertEqual(cleaned["_provenance_audit"]["downgraded_fabricated_measured"], 2)


if __name__ == "__main__":
    unittest.main()
