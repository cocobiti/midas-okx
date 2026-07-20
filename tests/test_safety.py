import unittest

from core.safety import (
    LIVE_ACK_TEXT,
    RuntimeSafety,
    load_runtime_safety,
    masked_account,
    validate_runtime_safety,
)


class RuntimeSafetyTests(unittest.TestCase):
    def test_paper_mode_requires_paper_account_and_port(self):
        runtime = RuntimeSafety("paper", 4002, False, "", False)
        validate_runtime_safety(runtime, "", "DU123", True)
        with self.assertRaises(ValueError):
            validate_runtime_safety(runtime, "", "U123", True)

    def test_live_mode_requires_all_three_account_values(self):
        runtime = RuntimeSafety("live", 4001, False, "U123", True)
        validate_runtime_safety(runtime, "U123", "U123", False)
        with self.assertRaises(ValueError):
            validate_runtime_safety(runtime, "U999", "U123", False)

    def test_live_mode_requires_explicit_ack(self):
        env = {
            "TRADING_MODE": "live",
            "IBKR_PORT": "4001",
            "EXPECTED_IBKR_ACCOUNT": "U123",
            "LIVE_TRADING_ACK": LIVE_ACK_TEXT,
        }
        runtime = load_runtime_safety({"paper_only": False}, env)
        self.assertTrue(runtime.live_acknowledged)
        validate_runtime_safety(runtime, "U123", "U123", False)
        env["LIVE_TRADING_ACK"] = "yes"
        runtime = load_runtime_safety({"paper_only": False}, env)
        with self.assertRaises(ValueError):
            validate_runtime_safety(runtime, "U123", "U123", False)

    def test_live_mode_rejects_paper_port(self):
        runtime = RuntimeSafety("live", 4002, False, "U123", True)
        with self.assertRaises(ValueError):
            validate_runtime_safety(runtime, "U123", "U123", False)

    def test_account_mask(self):
        self.assertEqual(masked_account("U20328268"), "U2***268")


if __name__ == "__main__":
    unittest.main()
