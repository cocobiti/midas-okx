import json
import unittest
from datetime import datetime, timedelta

import numpy as np

from core.signals import BarData, ET, SignalEngine


def make_bars(start: float, step: float, count: int = 140):
    bars = []
    price = start
    for index in range(count):
        price += step
        bars.append(
            BarData(
                ET.localize(datetime(2026, 7, 17, 9, 30)),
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
        self.assertAlmostEqual(self.engine.STRONG_SELL, 0.2)
        self.assertAlmostEqual(sum(self.engine.WEIGHTS.values()), 1.0)

    def test_trend_neutral_is_not_one(self):
        score = self.engine._trend_score(make_bars(100, 0))
        self.assertAlmostEqual(score, 0.5)

    def test_trend_direction(self):
        self.assertGreater(self.engine._trend_score(make_bars(100, 0.1)), 0.5)
        self.assertLess(self.engine._trend_score(make_bars(200, -0.1)), 0.5)

    def test_weekend_and_holiday_are_closed(self):
        self.assertFalse(SignalEngine.is_market_hours(ET.localize(datetime(2026, 7, 19, 11, 0))))
        self.assertFalse(SignalEngine.is_market_hours(ET.localize(datetime(2026, 12, 25, 11, 0))))

    def test_early_close_uses_exchange_calendar(self):
        # NYSE closes at 13:00 ET on the Friday after Thanksgiving in 2026.
        day = ET.localize(datetime(2026, 11, 27, 12, 0))
        self.assertEqual(SignalEngine.market_session(day.date())[1], datetime.min.time().replace(hour=13))
        self.assertTrue(SignalEngine.is_market_hours(day))
        self.assertFalse(SignalEngine.is_market_hours(day.replace(hour=13)))

    def test_entry_and_force_exit_windows_follow_actual_close(self):
        regular = ET.localize(datetime(2026, 7, 20, 9, 35))
        self.assertTrue(SignalEngine.is_entry_window(regular))
        self.assertFalse(SignalEngine.is_entry_window(regular.replace(hour=15, minute=50)))
        self.assertTrue(SignalEngine.is_force_exit_due(regular.replace(hour=15, minute=50)))

        early = ET.localize(datetime(2026, 11, 27, 12, 50))
        self.assertFalse(SignalEngine.is_entry_window(early))
        self.assertTrue(SignalEngine.is_force_exit_due(early))

    def test_live_signal_bar_freshness_is_bounded(self):
        now = ET.localize(datetime(2026, 7, 20, 10, 0))
        fresh = make_bars(100, 0.1)
        fresh[-1].time = now - timedelta(minutes=5)
        stale = make_bars(100, 0.1)
        stale[-1].time = now - timedelta(minutes=11)
        future = make_bars(100, 0.1)
        future[-1].time = now + timedelta(minutes=2)

        self.assertTrue(self.engine._bars_are_fresh(fresh, now=now))
        self.assertFalse(self.engine._bars_are_fresh(stale, now=now))
        self.assertFalse(self.engine._bars_are_fresh(future, now=now))

    def test_evaluate_returns_json_native_values(self):
        now = ET.localize(datetime(2026, 7, 20, 10, 0))
        bars = make_bars(100, 0.1)
        self.engine.et_now = lambda: now
        self.engine.is_market_hours = lambda current: True
        self.engine._data_ready["AAPL"] = True
        self.engine._get_bars = lambda symbol, count: bars[-count:]
        self.engine._trend_score = lambda values: np.float64(0.7)
        self.engine._mean_rev_score = lambda values: np.float64(0.6)
        self.engine._liquidity_score = lambda values: np.float64(0.5)
        self.engine._mtf_score = lambda symbol: np.float64(0.8)
        self.engine._news_bias["AAPL"] = np.float64(0.4)

        result = self.engine.evaluate("AAPL")
        json.dumps(result)
        self.assertIs(type(result["score"]), float)
        self.assertIs(type(result["buy_signal"]), bool)
        self.assertIs(type(result["strong_buy"]), bool)
        self.assertIs(type(result["short_score"]), float)
        self.assertIs(type(result["sell_signal"]), bool)
        self.assertIs(type(result["strong_sell"]), bool)
        self.assertAlmostEqual(result["short_score"], 1.0 - result["score"], places=4)
        self.assertTrue(all(type(value) is float for value in result["layers"].values()))
        self.assertIn(result["regime"], {"trend_up", "trend_down", "range", "high_volatility"})
        self.assertAlmostEqual(sum(result["effective_weights"].values()), 1.0, places=3)

    def test_regime_weights_are_bounded_and_normalized(self):
        base = self.engine.WEIGHTS
        ranging = self.engine._regime_weights("range")
        trending = self.engine._regime_weights("trend_up")
        self.assertGreater(ranging["mean_rev"], base["mean_rev"])
        self.assertGreater(trending["trend"], base["trend"])
        self.assertAlmostEqual(sum(ranging.values()), 1.0)
        self.assertLessEqual(
            max(abs(ranging[key] - base[key]) for key in base),
            0.05,
        )

    def test_experience_score_requires_history_and_is_clamped(self):
        class FakeExperience:
            @staticmethod
            def similar_scene_signal(symbol, query):
                return 0.99

        self.engine.experience = FakeExperience()
        score = self.engine._experience_score(
            "AAPL", "range", {key: 0.5 for key in self.engine.WEIGHTS}
        )
        self.assertEqual(score, 0.70)


if __name__ == "__main__":
    unittest.main()
