import json
import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("MIMO_API_KEY", "test-key")
os.environ.setdefault("DEEPSEEK_API_KEY", "test-key")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from agent.router import AgentRouter
from agent.tools import ToolExecutor


class FakeIB:
    def isConnected(self):
        return True

    def managedAccounts(self):
        return ["DU123"]

    def accountValues(self, account):
        return [
            SimpleNamespace(tag="NetLiquidation", value="1000", currency="USD"),
            SimpleNamespace(tag="AvailableFunds", value="900", currency="USD"),
            SimpleNamespace(tag="BuyingPower", value="3600", currency="USD"),
        ]

    def accountSummary(self, account):
        raise AssertionError("thread-unsafe accountSummary must not be used")


class FakeSignals:
    def evaluate(self, symbol):
        return {"symbol": symbol, "score": 0.5}


class AgentToolTests(unittest.TestCase):
    def test_router_enables_conversation_memory(self):
        self.assertIsNotNone(AgentRouter().memory)

    def test_balance_uses_cached_account_values(self):
        executor = ToolExecutor()
        executor.ib = FakeIB()
        result = json.loads(executor.tool_get_balance({}))
        self.assertEqual(result["NetLiquidation"]["value"], 1000.0)

    def test_market_scan_falls_back_to_signal_engine(self):
        executor = ToolExecutor()
        executor.signals = FakeSignals()
        result = json.loads(executor.tool_market_scan({"symbols": "aapl, msft"}))
        self.assertEqual([item["symbol"] for item in result], ["AAPL", "MSFT"])


if __name__ == "__main__":
    unittest.main()
