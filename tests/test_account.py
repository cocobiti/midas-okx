import unittest
from types import SimpleNamespace

from core.account import get_account_metrics, get_net_liquidation


class FakeIB:
    def accountValues(self, account):
        return [
            SimpleNamespace(tag="NetLiquidation", value="100.5", currency="USD"),
            SimpleNamespace(tag="NetLiquidation", value="99", currency="EUR"),
            SimpleNamespace(tag="AvailableFunds", value="80", currency="USD"),
            SimpleNamespace(tag="BuyingPower", value="320", currency="USD"),
            SimpleNamespace(tag="Ignored", value="1", currency="USD"),
        ]


class AccountTests(unittest.TestCase):
    def test_cached_metrics_prefer_base_currency(self):
        metrics = get_account_metrics(FakeIB(), "DU123")
        self.assertEqual(metrics["NetLiquidation"]["value"], 100.5)
        self.assertEqual(metrics["AvailableFunds"]["value"], 80.0)
        self.assertNotIn("Ignored", metrics)
        self.assertEqual(get_net_liquidation(FakeIB(), "DU123"), 100.5)


if __name__ == "__main__":
    unittest.main()
