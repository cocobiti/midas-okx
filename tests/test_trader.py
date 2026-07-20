import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace

asyncio.set_event_loop(asyncio.new_event_loop())

from core.trader import DayTrader, Position, validate_account_mode


class Event:
    def __iadd__(self, callback):
        return self


class FakeTrade:
    def __init__(self, order, symbol="AAPL", status="Submitted", filled=0, avg_fill_price=0):
        self.order = order
        self.contract = SimpleNamespace(symbol=symbol)
        self.orderStatus = SimpleNamespace(
            status=status,
            filled=filled,
            avgFillPrice=avg_fill_price,
        )


class FakeIB:
    def __init__(self):
        self.orderStatusEvent = Event()
        self.positionEvent = Event()
        self.orders = []

    def isConnected(self):
        return True

    def accountValues(self, account):
        raise RuntimeError("unavailable")

    def placeOrder(self, contract, order):
        order.orderId = len(self.orders) + 1
        self.orders.append(order)
        return FakeTrade(order)

    def openTrades(self):
        return []

    def cancelOrder(self, order):
        return None

    def positions(self):
        return []


class FakeSignals:
    def get_watched_symbols(self):
        return ["AAPL"]

    def is_market_hours(self):
        return True

    def _get_bars(self, symbol, count):
        return []


class TraderTests(unittest.TestCase):
    def setUp(self):
        self.ib = FakeIB()
        self.trader = DayTrader(self.ib, "DU123", FakeSignals(), {"risk": {}})

    def test_balance_failure_is_fail_closed(self):
        self.assertEqual(self.trader._get_balance(), 0.0)
        self.trader.paused = False
        result = self.trader.execute_signal("AAPL", "long")
        self.assertIn("余额", result)
        self.assertTrue(self.trader.paused)
        self.assertEqual(self.ib.orders, [])

    def test_balance_uses_synchronized_account_cache(self):
        self.ib.accountValues = lambda account: [
            SimpleNamespace(tag="NetLiquidation", value="123456.78", currency="USD")
        ]
        self.assertEqual(self.trader._get_balance(), 123456.78)

    def test_exit_waits_for_broker_fill(self):
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
        self.trader.open_trades["AAPL"] = pos
        result = self.trader.exit_trade(pos, "test")
        self.assertIn("等待 IB 成交确认", result)
        self.assertIn("AAPL", self.trader.open_trades)
        self.assertEqual(pos.state, "PENDING_EXIT")

    def test_cancelled_parent_clears_pending_position(self):
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
        pos.bracket = {"parent_id": 10, "stop_id": 11, "tp_id": 12}
        self.trader.open_trades["AAPL"] = pos
        trade = FakeTrade(SimpleNamespace(orderId=10), status="Cancelled")
        self.trader._on_order_status(trade)
        self.assertNotIn("AAPL", self.trader.open_trades)

    def test_cancelled_child_does_not_invent_closed_position(self):
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
        pos.bracket = {"parent_id": 10, "stop_id": 11, "tp_id": 12}
        self.trader.open_trades["AAPL"] = pos
        trade = FakeTrade(SimpleNamespace(orderId=11), status="Cancelled")
        self.trader._on_order_status(trade)
        self.assertIn("AAPL", self.trader.open_trades)

    def test_exit_fill_updates_pnl_and_removes_position(self):
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
        pos.bracket = {"parent_id": 10, "stop_id": 11, "tp_id": 12}
        self.trader.open_trades["AAPL"] = pos
        trade = FakeTrade(
            SimpleNamespace(orderId=12),
            status="Filled",
            filled=10,
            avg_fill_price=102,
        )
        self.trader._on_order_status(trade)
        self.assertNotIn("AAPL", self.trader.open_trades)
        self.assertEqual(self.trader.daily_pnl, 20)

    def test_notifier_is_dispatched_synchronously(self):
        messages = []
        self.trader.notifier = messages.append
        self.trader._notify("hello")
        self.assertEqual(messages, ["hello"])

    def test_paper_only_account_guard(self):
        validate_account_mode("DU123", True)
        with self.assertRaises(ValueError):
            validate_account_mode("U123", True)
        validate_account_mode("U123", False)

    def test_preheat_honors_shutdown_request(self):
        started = __import__("time").monotonic()
        self.assertFalse(self.trader.preheat(timeout=30, should_stop=lambda: True))
        self.assertLess(__import__("time").monotonic() - started, 1)


if __name__ == "__main__":
    unittest.main()
