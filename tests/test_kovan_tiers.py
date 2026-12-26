"""Map model names to roster tiers without provider access."""

import importlib.util
from pathlib import Path
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "tools/kovan/tiers.py"
SPEC = importlib.util.spec_from_file_location("kovan_tiers", MODULE_PATH)
tiers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tiers)


class TierForTest(unittest.TestCase):
    def test_known_models(self):
        cases = {
            "mechanical": (
                "gpt-6-luna",
                "gpt-6-luna-high",
                "claude-haiku-5-5",
                "claude-haiku-5-5-high",
                "opencode-go/claude-haiku-5-5-high",
            ),
            "entry": (
                "deepseek-v4.1-flash",
                "deepseek-v4.1-flash-high",
                "opencode-go/deepseek-v4.1-flash",
                "opencode-go/mimo-v2.6-flash",
                "gemini-helium",
                "gemini-helium-high",
                "gemini-helium-2-low",
                "gemini-4-hydrogen",
                "gemini-4-hydrogen-high",
                "gemini-4-hydrogen-2-low",
            ),
            "mid": (
                "gpt-6.2-sol",
                "gpt-6.2-sol-high",
                "claude-sonnet-5-5-high",
                "gemini-4-neon",
                "gemini-4-neon-high",
                "gemini-4-neon-2-medium",
            ),
            "top": (
                "claude-opus-5-5-high",
                "opencode-go/claude-opus-5-5",
            ),
        }
        for tier, models in cases.items():
            for model in models:
                with self.subTest(model=model):
                    self.assertEqual(tiers.tier_for(model), tier)

    def test_strips_prefix_and_effort_only(self):
        self.assertEqual(tiers.tier_for("  opencode-go/gpt-6.2-sol-high  "), "mid")
        self.assertIsNone(tiers.tier_for("opencode-go/gemini-4-carbon-low-high"))

    def test_unknown_models_have_no_tier(self):
        for model in ("", "   ", "test-model", "gpt-5", "gemini-3.8-flash-high",
                      "gemini-4-carbon", "gemini-4-carbon-high",
                      "opencode-go/gemini-4-carbon-low-high",
                      "gpt-6-luna-x", "opencode-go/unknown", "-high"):
            with self.subTest(model=model):
                self.assertIsNone(tiers.tier_for(model))

    def test_family_words_match_whole_name_segments_only(self):
        for model in ("octopus", "unsonnetted", "gemini-4-carbonated",
                      "gemini-4-neonatal", "gemini-4-hydrogenated",
                      "gemini-heliumx"):
            with self.subTest(model=model):
                self.assertIsNone(tiers.tier_for(model))

    def test_non_string_input_has_no_tier(self):
        for model in (None, 5, ["gpt-6-luna"]):
            with self.subTest(model=model):
                self.assertIsNone(tiers.tier_for(model))


if __name__ == "__main__":
    unittest.main()
