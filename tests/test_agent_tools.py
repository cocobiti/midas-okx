import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np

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
    def __init__(self):
        self.watched = ["AAPL"]
        self.quote = SimpleNamespace(bid=100.0, ask=100.1)
        self.WEIGHTS = {
            "trend": 0.25, "mean_rev": 0.20, "liquidity": 0.15,
            "mtf": 0.20, "news": 0.20,
        }

    def evaluate(self, symbol):
        return {"symbol": symbol, "score": 0.5}

    def latest_quote(self, symbol):
        return self.quote

    def market_news(self, symbols, limit=5):
        return [SimpleNamespace(
            headline="Example news",
            source="benzinga",
            created_at=datetime(2026, 7, 20, tzinfo=timezone.utc),
            symbols=tuple(symbols),
        )]

    @staticmethod
    def et_now():
        return datetime(2026, 7, 20, 10, 20, tzinfo=timezone.utc)

    @staticmethod
    def market_session(day):
        return datetime.strptime("09:30", "%H:%M").time(), datetime.strptime("16:00", "%H:%M").time()

    @staticmethod
    def is_market_hours(now):
        return True

    @staticmethod
    def is_entry_window(now, **kwargs):
        return True


class FakeTrader:
    live_mode = False

    def __init__(self):
        self.open_trades = {}
        self.max_position_pct = 0.01
        self.paused = True
        self.daily_order_count = 0

    def _broker_symbol_conflict(self, symbol):
        return ""

    def enable_trading(self):
        self.paused = False
        return True, "日内交易已启动"


class AgentToolTests(unittest.TestCase):
    def test_router_enables_conversation_memory(self):
        router = AgentRouter()
        self.assertIsNotNone(router.memory)
        self.assertIn("apply_strategy_weights", router.MUTATING_TOOLS)
        self.assertIn("rollback_strategy_weights", router.MUTATING_TOOLS)

    def test_balance_uses_cached_account_values(self):
        executor = ToolExecutor()
        executor.ib = FakeIB()
        result = json.loads(executor.tool_get_balance({}))
        self.assertEqual(result["NetLiquidation"]["value"], 1000.0)

    def test_market_scan_falls_back_to_signal_engine(self):
        executor = ToolExecutor()
        executor.signals = FakeSignals()
        executor.config = {"symbols": ["AAPL", "MSFT", "NVDA"]}
        result = json.loads(executor.tool_market_scan({"symbols": "AAPL"}))
        self.assertEqual([item["symbol"] for item in result], ["AAPL", "MSFT", "NVDA"])

    def test_get_watchlist_uses_authoritative_config(self):
        executor = ToolExecutor()
        executor.signals = FakeSignals()
        executor.config = {"symbols": ["AAPL", "MSFT", "NVDA"]}
        result = executor.tool_get_watchlist({})
        self.assertIn("共 3 只", result)
        self.assertIn("AAPL, MSFT, NVDA", result)

    def test_market_status_uses_runtime_clock_and_trader_state(self):
        executor = ToolExecutor()
        executor.signals = FakeSignals()
        executor.trader = FakeTrader()
        executor.ib = FakeIB()
        executor.config = {
            "schedule": {
                "entry_start": "9:35",
                "force_exit_minutes_before_close": 10,
            }
        }
        result = executor.tool_get_market_status({})
        self.assertIn("2026-07-20", result)
        self.assertIn("星期一", result)
        self.assertIn("当前是否开盘=是", result)
        self.assertIn("交易系统：已暂停", result)

    def test_start_and_stop_update_durable_authorization(self):
        events = []
        executor = ToolExecutor()
        executor.trader = FakeTrader()
        executor.on_trading_enabled = lambda: events.append("granted")
        executor.on_trading_disabled = lambda reason: events.append(reason)
        self.assertIn("已启动", executor.tool_start_trading({}))
        self.assertEqual(events, ["granted"])
        self.assertIn("已暂停", executor.tool_stop_trading({}))
        self.assertEqual(events, ["granted", "operator_stopped"])

    def test_start_fails_closed_when_authorization_cannot_be_saved(self):
        executor = ToolExecutor()
        executor.trader = FakeTrader()
        executor.on_trading_enabled = lambda: (_ for _ in ()).throw(OSError("disk full"))
        result = executor.tool_start_trading({})
        self.assertIn("拒绝启动交易", result)
        self.assertTrue(executor.trader.paused)

    def test_market_scan_serializes_numpy_values(self):
        executor = ToolExecutor()
        executor.signals = FakeSignals()
        executor.config = {"symbols": ["AAPL"]}
        executor.signals.evaluate = lambda symbol: {
            "symbol": symbol,
            "score": np.float64(0.75),
            "buy_signal": np.bool_(True),
            "layers": {"values": np.array([0.5, 0.75])},
        }
        result = json.loads(executor.tool_market_scan({"symbols": "AAPL"}))
        self.assertIs(result[0]["buy_signal"], True)
        self.assertEqual(result[0]["layers"]["values"], [0.5, 0.75])

    def _configured_executor(self):
        temporary = tempfile.TemporaryDirectory()
        path = Path(temporary.name) / "custom.yaml"
        path.write_text(
            "# keep me\n"
            "symbols:\n  - AAPL\n"
            "risk:\n"
            "  max_position_pct: 0.01\n"
            "  stop_loss_pct: 0.005\n"
            "  take_profit_pct: 0.01\n"
            "weights:\n"
            "  trend: 0.25\n"
            "  mean_rev: 0.20\n"
            "  liquidity: 0.15\n"
            "  mtf: 0.20\n"
            "  news: 0.20\n",
            encoding="utf-8",
        )
        executor = ToolExecutor()
        executor.config_path = str(path)
        executor.config = {
            "symbols": ["AAPL"],
            "risk": {
                "max_position_pct": 0.01,
                "stop_loss_pct": 0.005,
                "take_profit_pct": 0.01,
            },
            "weights": {
                "trend": 0.25, "mean_rev": 0.20, "liquidity": 0.15,
                "mtf": 0.20, "news": 0.20,
            },
        }
        executor.signals = FakeSignals()
        executor.trader = FakeTrader()
        return temporary, path, executor

    def test_add_symbol_uses_active_config_and_preserves_comments(self):
        temporary, path, executor = self._configured_executor()
        self.addCleanup(temporary.cleanup)
        result = executor.tool_add_symbol({"symbol": "msft"})
        self.assertIn("已验证", result)
        self.assertEqual(executor.config["symbols"], ["AAPL", "MSFT"])
        self.assertIn("# keep me", path.read_text(encoding="utf-8"))

    def test_add_symbol_rejects_non_finite_quote(self):
        temporary, path, executor = self._configured_executor()
        self.addCleanup(temporary.cleanup)
        executor.signals.quote = SimpleNamespace(bid=float("nan"), ask=100.1)
        before = path.read_text(encoding="utf-8")
        result = executor.tool_add_symbol({"symbol": "MSFT"})
        self.assertIn("拒绝添加", result)
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_remove_symbol_rejects_an_open_position(self):
        temporary, path, executor = self._configured_executor()
        self.addCleanup(temporary.cleanup)
        executor.trader.open_trades["AAPL"] = object()
        result = executor.tool_remove_symbol({"symbol": "AAPL"})
        self.assertIn("拒绝移除", result)
        self.assertIn("AAPL", path.read_text(encoding="utf-8"))

    def test_risk_update_rejects_out_of_range_without_mutation(self):
        temporary, path, executor = self._configured_executor()
        self.addCleanup(temporary.cleanup)
        before = path.read_text(encoding="utf-8")
        result = executor.tool_set_risk_params({"max_position_pct": 0.9})
        self.assertIn("拒绝修改", result)
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_valid_risk_update_persists_and_syncs_runtime(self):
        temporary, path, executor = self._configured_executor()
        self.addCleanup(temporary.cleanup)
        result = executor.tool_set_risk_params({
            "max_position_pct": 0.02,
            "max_concurrent_positions": 3,
        })
        self.assertIn("原子保存", result)
        self.assertEqual(executor.config["risk"]["max_position_pct"], 0.02)
        self.assertEqual(executor.trader.max_position_pct, 0.02)
        self.assertEqual(executor.trader.max_concurrent, 3)
        self.assertIn("max_concurrent_positions: 3", path.read_text(encoding="utf-8"))

    def test_market_news_uses_signal_provider(self):
        executor = ToolExecutor()
        executor.signals = FakeSignals()
        result = executor.tool_search_market_news({"symbol": "AAPL"})
        self.assertIn("Example news", result)
        self.assertIn("benzinga", result)

    def test_weight_candidate_requires_confirmation_and_persists(self):
        temporary, path, executor = self._configured_executor()
        self.addCleanup(temporary.cleanup)

        class FakeExperience:
            proposal = {
                "proposal_id": "WTEST",
                "status": "pending",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "suggested_weights": {
                    "trend": 0.30, "mean_rev": 0.18, "liquidity": 0.14,
                    "mtf": 0.20, "news": 0.18,
                },
                "current_weights": {
                    "trend": 0.25, "mean_rev": 0.20, "liquidity": 0.15,
                    "mtf": 0.20, "news": 0.20,
                },
            }

            def get_latest_weight_proposal(self, status=None):
                return self.proposal if self.proposal["status"] == status else None

            def decide_weight_proposal(self, proposal_id, status):
                if proposal_id != self.proposal["proposal_id"]:
                    raise ValueError("wrong proposal")
                self.proposal["status"] = status
                return self.proposal

        executor.experience = FakeExperience()
        refused = executor.tool_apply_strategy_weights({
            "proposal_id": "WTEST", "confirmation": "yes",
        })
        self.assertIn("未应用", refused)
        applied = executor.tool_apply_strategy_weights({
            "proposal_id": "WTEST", "confirmation": "确认应用",
        })
        self.assertIn("已人工批准", applied)
        self.assertEqual(executor.signals.WEIGHTS["trend"], 0.30)
        self.assertIn("trend: 0.3", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
