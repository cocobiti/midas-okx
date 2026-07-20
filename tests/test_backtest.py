import unittest

from core.backtest import Backtester


class BacktestCostTests(unittest.TestCase):
    def test_tiered_minimum_is_applied_per_side(self):
        backtester = Backtester(
            commission_per_share=0.0035,
            min_commission_per_order=0.35,
            third_party_fee_rate=0,
        )
        self.assertAlmostEqual(backtester._estimated_order_cost(100, 1), 0.35)
        self.assertAlmostEqual(backtester._estimated_order_cost(100, 100), 0.35)
        self.assertAlmostEqual(backtester._estimated_order_cost(100, 200), 0.70)

    def test_commission_is_capped_at_one_percent_of_trade_value(self):
        backtester = Backtester(
            commission_per_share=0.005,
            min_commission_per_order=1.0,
            third_party_fee_rate=0,
        )
        self.assertAlmostEqual(backtester._estimated_order_cost(0.20, 10), 0.02)


if __name__ == "__main__":
    unittest.main()
