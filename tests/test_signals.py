import unittest
from datetime import datetime

from core.signals import BarData, ET, SignalEngine


def make_bars(start: float, step: float, count: int = 140):
    bars = []
    price = start
    for index in range(count):
        price += step
        bars.append(
            BarData(
                datetime(2026, 7, 17, 9, 30, tzinfo=ET),
                price - step,
                price + abs(step) + 0.1,
                price - abs(step) - 0.1,
                price,
                1000 + index,
            )
        )
    return bars


class SignalTests(unittest.TestCase):
    def setUp(self):
        self.engine = SignalEngine(None, {
            "symbols": ["AAPL"],
            "weights": {"trend": 1, "mean_rev": 1, "liquidity": 1, "mtf": 1, "news": 1},
            "data": {"warmup_bars": 60, "history_days": 20},
            "signal_thresholds": {"strong_buy": 0.8, "light_buy": 0.6},
        })

    def test_config_is_applied(self):
        self.assertEqual(self.engine.warmup_bars, 60)
        self.assertEqual(self.engine.history_days, 20)
        self.assertEqual(self.engine.STRONG_BUY, 0.8)
        self.assertAlmostEqual(sum(self.engine.WEIGHTS.values()), 1.0)

    def test_trend_neutral_is_not_one(self):
        score = self.engine._trend_score(make_bars(100, 0))
        self.assertAlmostEqual(score, 0.5)

    def test_trend_direction(self):
        self.assertGreater(self.engine._trend_score(make_bars(100, 0.1)), 0.5)
        self.assertLess(self.engine._trend_score(make_bars(200, -0.1)), 0.5)

    def test_weekend_and_holiday_are_closed(self):
        self.assertFalse(SignalEngine.is_market_hours(datetime(2026, 7, 19, 11, 0, tzinfo=ET)))
        self.assertFalse(SignalEngine.is_market_hours(datetime(2026, 12, 25, 11, 0, tzinfo=ET)))


if __name__ == "__main__":
    unittest.main()
