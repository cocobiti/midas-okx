import tempfile
import unittest
from pathlib import Path

from core.trading_session import TradingSessionStore


class TradingSessionStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "session.json"
        self.store = TradingSessionStore(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def test_same_day_same_account_authorization_restores_runtime_limits(self):
        self.store.grant(
            "2026-07-20",
            "DU123",
            "paper",
            daily_start_balance=100000,
            daily_order_count=2,
            symbol_entry_counts={"aapl": 2},
            symbol_cooldown_until={"aapl": "2026-07-20T15:00:00+00:00"},
        )
        restored = self.store.authorized_for("2026-07-20", "DU123", "paper")
        self.assertIsNotNone(restored)
        self.assertEqual(restored["daily_start_balance"], 100000.0)
        self.assertEqual(restored["daily_order_count"], 2)
        self.assertEqual(restored["symbol_entry_counts"], {"AAPL": 2})
        self.assertEqual(
            restored["symbol_cooldown_until"]["AAPL"],
            "2026-07-20T15:00:00+00:00",
        )
        self.assertNotIn("DU123", self.path.read_text(encoding="utf-8"))

    def test_date_account_and_mode_must_all_match(self):
        self.store.grant(
            "2026-07-20", "DU123", "paper",
            daily_start_balance=1000, daily_order_count=0,
        )
        self.assertIsNone(self.store.authorized_for("2026-07-21", "DU123", "paper"))
        self.assertIsNotNone(self.store.authorized_intent("DU123", "paper"))
        self.assertIsNone(self.store.authorized_for("2026-07-20", "DU999", "paper"))
        self.assertIsNone(self.store.authorized_for("2026-07-20", "DU123", "live"))

    def test_revoke_and_runtime_update(self):
        self.store.grant(
            "2026-07-20", "DU123", "paper",
            daily_start_balance=1000, daily_order_count=0,
        )
        self.store.update_runtime(daily_start_balance=1000, daily_order_count=3)
        self.assertEqual(self.store.load()["daily_order_count"], 3)
        self.store.revoke("daily_loss_limit")
        self.assertIsNone(self.store.authorized_for("2026-07-20", "DU123", "paper"))
        self.assertEqual(self.store.load()["reason"], "daily_loss_limit")

    def test_corrupt_state_fails_closed(self):
        self.path.write_text("not-json", encoding="utf-8")
        self.assertIsNone(self.store.authorized_for("2026-07-20", "DU123", "paper"))


if __name__ == "__main__":
    unittest.main()
