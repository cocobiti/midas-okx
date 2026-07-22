import tempfile
import unittest
from pathlib import Path

from core.config_store import ConfigError, ConfigStore, load_config


SAMPLE = """# 顶部注释
symbols:
  - AAPL  # 核心标的
risk:
  max_position_pct: 0.01  # 单笔上限
  stop_loss_pct: 0.005
  take_profit_pct: 0.01
weights:
  trend: 0.25
  mean_rev: 0.20
  liquidity: 0.15
  mtf: 0.20
  news: 0.20
"""


class ConfigStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "strategy.yaml"
        self.path.write_text(SAMPLE, encoding="utf-8")
        self.store = ConfigStore(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def test_symbol_update_preserves_comments(self):
        updated = self.store.add_symbol("MSFT")
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("# 顶部注释", text)
        self.assertIn("# 核心标的", text)
        self.assertIn("# 单笔上限", text)
        self.assertEqual(updated["symbols"], ["AAPL", "MSFT"])

    def test_risk_update_is_validated_before_write(self):
        before = self.path.read_text(encoding="utf-8")
        with self.assertRaises(ConfigError):
            self.store.update_risk({"max_position_pct": 0.9})
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_take_profit_must_exceed_stop_loss(self):
        with self.assertRaises(ConfigError):
            self.store.update_risk({"stop_loss_pct": 0.02})

    def test_malformed_config_fails_closed(self):
        self.path.write_text("symbols: [AAPL\nrisk: {}", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_non_finite_risk_fails_closed(self):
        self.path.write_text(
            "symbols: [AAPL]\nrisk:\n  max_position_pct: .nan\n",
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_duplicate_symbol_fails_closed(self):
        self.path.write_text(
            "symbols: [AAPL, AAPL]\nrisk:\n  max_position_pct: 0.01\n",
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_weight_update_is_complete_normalized_and_persistent(self):
        updated, applied = self.store.update_weights({
            "trend": 0.30,
            "mean_rev": 0.18,
            "liquidity": 0.14,
            "mtf": 0.20,
            "news": 0.18,
        })
        self.assertAlmostEqual(sum(applied.values()), 1.0)
        self.assertEqual(updated["weights"]["trend"], 0.30)
        self.assertIn("# 顶部注释", self.path.read_text(encoding="utf-8"))

    def test_weight_update_rejects_partial_or_large_values(self):
        before = self.path.read_text(encoding="utf-8")
        with self.assertRaises(ConfigError):
            self.store.update_weights({"trend": 1.0})
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
