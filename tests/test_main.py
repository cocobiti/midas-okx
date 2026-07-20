import unittest

from main import market_data_type_label


class MainTests(unittest.TestCase):
    def test_market_data_labels_do_not_claim_requested_realtime_is_verified(self):
        self.assertIn("实际权限", market_data_type_label(1))
        self.assertEqual(market_data_type_label(3), "延迟行情")


if __name__ == "__main__":
    unittest.main()
