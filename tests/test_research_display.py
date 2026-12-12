"""Research labels and actual timing weights share YAML; no market DB is opened."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from data import catalogs
from data.config import ConfigError
from factors.policy import timing_system


class ResearchDisplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.config_patch = patch("data.config.CONFIG_DIR", self.directory)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.addCleanup(self.temp.cleanup)

    def template(self):
        source = Path(__file__).resolve().parents[1] / "config/research_display.yaml.example"
        shutil.copyfile(source, self.directory / source.name)

    def evaluate_synthetic(self):
        with patch.object(timing_system, "policy_score", return_value={"score": 80, "note": "synthetic"}), \
             patch.object(timing_system, "macro_score", return_value={"score": 60, "note": "synthetic"}), \
             patch.object(timing_system, "sentiment_score", return_value={"score": 40, "note": "synthetic"}), \
             patch.object(timing_system, "breadth_score", return_value={"score": 20, "note": "synthetic"}), \
             patch.object(timing_system, "_style_state", return_value={"style": "未知"}), \
             patch.object(timing_system, "_latest_trade_date", return_value="2026-01-01"):
            return timing_system.evaluate()

    def test_shipped_defaults_preserve_original_score_and_publish_actual_weights(self):
        self.template()
        result = self.evaluate_synthetic()
        self.assertEqual(result["weights"], {"政策": .40, "宏观": .25, "情绪": .20, "宽度": .15})
        self.assertEqual(result["dimensions_order"], ["政策", "宏观", "情绪", "宽度"])
        self.assertEqual(result["score"], 58.0)
        self.assertEqual(result["level"], "谨慎买入")
        self.assertTrue(result["formula"].startswith("政策40%+宏观25%+情绪20%+宽度15%"))
        self.assertEqual(catalogs.research_display()["factor_rating"]["strong_above"], 55)

    def test_override_drives_engine_and_display_without_a_second_weight_map(self):
        self.template()
        (self.directory / "research_display.yaml").write_text(
            "timing_dims:\n  政策: {weight: 0.30}\n  宽度: {weight: 0.25}\n"
            "factor_rating:\n  strong_above: 65\n", encoding="utf-8")
        result = self.evaluate_synthetic()
        self.assertEqual(result["weights"]["政策"], .30)
        self.assertEqual(result["score"], 52.0)
        self.assertTrue(result["formula"].startswith("政策30%+宏观25%+情绪20%+宽度25%"))
        self.assertEqual(catalogs.research_display()["factor_rating"]["strong_above"], 65)

    def test_missing_configuration_is_explicitly_unavailable(self):
        with self.assertRaises(ConfigError):
            self.evaluate_synthetic()

    def test_semantically_invalid_weights_are_rejected(self):
        self.template()
        for value in ("-0.2", ".nan", "true", "1.2"):
            with self.subTest(value=value):
                (self.directory / "research_display.yaml").write_text(
                    f"timing_dims:\n  政策: {{weight: {value}}}\n", encoding="utf-8")
                with self.assertRaises(ConfigError):
                    self.evaluate_synthetic()


if __name__ == "__main__":
    unittest.main()
