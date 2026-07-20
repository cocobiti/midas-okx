import unittest
from datetime import datetime, timezone

from main import market_data_type_label, new_york_date


class MainTests(unittest.TestCase):
    def test_market_data_labels_do_not_claim_requested_realtime_is_verified(self):
        self.assertIn("实际权限", market_data_type_label(1))
        self.assertEqual(market_data_type_label(3), "延迟行情")

    def test_new_york_date_ignores_server_timezone(self):
        self.assertEqual(
            new_york_date(datetime(2026, 7, 21, 3, 30, tzinfo=timezone.utc)),
            "2026-07-20",
        )
        self.assertEqual(
            new_york_date(datetime(2026, 7, 21, 5, 0, tzinfo=timezone.utc)),
            "2026-07-21",
        )


if __name__ == "__main__":
    unittest.main()
