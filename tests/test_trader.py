import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

asyncio.set_event_loop(asyncio.new_event_loop())

from core.trader import DayTrader, Position
from core.safety import RuntimeSafety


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
        self.fills = []


class FakeIB:
    def __init__(self):
        self.orderStatusEvent = Event()
        self.positionEvent = Event()
        self.commissionReportEvent = Event()
        self.orders = []
        self.open_trades = []
        self.cancelled_orders = []

    def isConnected(self):
        return True

    def accountValues(self, account):
        raise RuntimeError("unavailable")

    def placeOrder(self, contract, order):
        if not getattr(order, "orderId", 0):
            order.orderId = len(self.orders) + 1
        self.orders.append(order)
        return FakeTrade(order)

    def openTrades(self):
        return self.open_trades

    def cancelOrder(self, order):
        self.cancelled_orders.append(order)
        return None

    def positions(self):
        return []

    def ticker(self, contract):
        return getattr(self, "current_ticker", None)

    def reqMktData(self, *args, **kwargs):
        return None


class FakeSignals:
    entry_window_open = True

    def get_watched_symbols(self):
        return ["AAPL"]

    def is_market_hours(self):
        return True

    def is_entry_window(self, **kwargs):
        return self.entry_window_open

    def et_now(self):
        return datetime.now()

    def _get_bars(self, symbol, count):
        return []


class FakeExternalSignals(FakeSignals):
    uses_external_realtime_quotes = True

    def __init__(self, quote):
        self.quote = quote

    def latest_quote(self, symbol):
        return self.quote

    def latest_quotes(self, symbols):
        return {symbol: self.quote for symbol in symbols}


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

    def test_safety_pause_revokes_durable_authorization(self):
        reasons = []
        trader = DayTrader(
            self.ib,
            "DU123",
            FakeSignals(),
            {"risk": {}},
            authorization_revoker=reasons.append,
        )
        trader.paused = False
        result = trader.execute_signal("AAPL", "long")
        self.assertIn("余额", result)
        self.assertEqual(reasons, ["account_balance_unavailable"])

    def test_new_entry_is_blocked_after_cutoff(self):
        self.trader.signals.entry_window_open = False
        self.trader.paused = False
        result = self.trader.execute_signal("AAPL", "long")
        self.assertIn("开仓窗口", result)
        self.assertEqual(self.ib.orders, [])

    def test_force_exit_is_idempotent_while_order_is_pending(self):
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
        self.trader.open_trades["AAPL"] = pos
        self.assertEqual(self.trader.force_exit_all(), 1)
        self.assertEqual(pos.state, "PENDING_EXIT")
        self.assertEqual(self.trader.force_exit_all(), 0)
        self.assertEqual(len(self.ib.orders), 1)

    def test_cancelled_exit_becomes_retryable_and_pauses_entries(self):
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
        self.trader.open_trades["AAPL"] = pos
        self.trader.force_exit_all()
        exit_id = pos.exit_order_id
        trade = FakeTrade(SimpleNamespace(orderId=exit_id), status="Cancelled")
        self.trader._on_order_status(trade)
        self.assertEqual(pos.state, "ACTIVE")
        self.assertEqual(pos.exit_order_id, 0)
        self.assertTrue(self.trader.paused)
        self.assertEqual(self.trader.force_exit_all(), 1)
        self.assertEqual(len(self.ib.orders), 2)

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

    def test_cancelled_parent_after_partial_fill_keeps_position_and_pauses(self):
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
        pos.bracket = {"parent_id": 10, "stop_id": 11, "tp_id": 12}
        self.trader.open_trades["AAPL"] = pos
        stop_order = SimpleNamespace(orderId=11, totalQuantity=10, orderType="STP")
        target_order = SimpleNamespace(orderId=12, totalQuantity=10, orderType="LMT")
        self.ib.open_trades = [FakeTrade(stop_order), FakeTrade(target_order)]
        trade = FakeTrade(
            SimpleNamespace(orderId=10, totalQuantity=10),
            status="Cancelled",
            filled=3,
            avg_fill_price=100.25,
        )
        self.trader._on_order_status(trade)
        self.assertIn("AAPL", self.trader.open_trades)
        self.assertEqual(pos.entry_size, 3)
        self.assertEqual(pos.state, "ACTIVE")
        self.assertTrue(self.trader.paused)
        self.assertEqual(stop_order.totalQuantity, 3)
        self.assertEqual(target_order.totalQuantity, 3)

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
        self.assertEqual(self.trader.daily_pnl, 0)
        self.trader.flush_pending_commissions(force=True)
        self.assertEqual(self.trader.daily_pnl, 20)

    def test_entry_notification_waits_for_actual_fill(self):
        messages = []
        self.trader.notifier = messages.append
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
        pos.bracket = {"parent_id": 10, "stop_id": 11, "tp_id": 12}
        pos.stop_distance = 1.0
        pos.take_profit_distance = 2.0
        self.trader.open_trades["AAPL"] = pos
        stop_order = SimpleNamespace(
            orderId=11, orderType="STP", auxPrice=99, totalQuantity=10, transmit=True
        )
        target_order = SimpleNamespace(
            orderId=12, orderType="LMT", lmtPrice=102, totalQuantity=10, transmit=True
        )
        self.ib.open_trades = [FakeTrade(stop_order), FakeTrade(target_order)]
        trade = FakeTrade(
            SimpleNamespace(orderId=10),
            status="Filled",
            filled=10,
            avg_fill_price=100.25,
        )
        self.trader._on_order_status(trade)
        self.assertEqual(len(messages), 1)
        self.assertIn("开仓已成交", messages[0])
        self.assertIn("100.25", messages[0])
        self.assertEqual(stop_order.auxPrice, 99.25)
        self.assertEqual(target_order.lmtPrice, 102.25)
        self.assertEqual(self.trader.daily_order_count, 1)

        # Repeated broker status events must not duplicate the fill notification.
        self.trader._on_order_status(trade)
        self.assertEqual(len(messages), 1)
        self.assertEqual(self.trader.daily_order_count, 1)

    def test_normal_oco_sibling_cancel_does_not_pause_after_take_profit_fill(self):
        async def scenario():
            self.trader.paused = False
            pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
            pos.bracket = {"parent_id": 10, "stop_id": 11, "tp_id": 12}
            self.trader.open_trades["AAPL"] = pos
            cancelled = FakeTrade(
                SimpleNamespace(orderId=11, orderType="STP"), status="Cancelled"
            )
            self.trader._on_order_status(cancelled)
            filled = FakeTrade(
                SimpleNamespace(orderId=12, orderType="LMT"),
                status="Filled", filled=10, avg_fill_price=102,
            )
            self.trader._on_order_status(filled)
            await asyncio.sleep(1.05)
            self.assertFalse(self.trader.paused)

        asyncio.run(scenario())

    def test_actual_entries_are_counted_once_and_unfilled_attempts_are_not(self):
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 102)
        self.trader._mark_entry_counted(pos)
        self.trader._mark_entry_counted(pos)
        self.assertEqual(self.trader.daily_order_count, 1)
        self.assertEqual(self.trader.daily_symbol_entries, {"AAPL": 1})

    def test_symbol_limit_and_stop_cooldown_do_not_block_other_symbols(self):
        trader = DayTrader(
            self.ib,
            "DU123",
            FakeSignals(),
            {"risk": {
                "max_entries_per_symbol_per_day": 3,
                "stop_reentry_cooldown_minutes": 15,
            }},
        )
        trader.paused = False
        trader.daily_symbol_entries["AAPL"] = 3
        self.assertIn("最大开仓次数", trader.execute_signal("AAPL", "long"))
        trader.symbol_cooldown_until["MSFT"] = datetime.now(timezone.utc) + timedelta(minutes=15)
        self.assertIn("冷却中", trader.execute_signal("MSFT", "long"))
        # A different symbol passes the new churn controls and reaches the existing
        # balance guard instead of being blocked by AAPL/MSFT state.
        self.assertNotIn("冷却", trader.execute_signal("NVDA", "long"))

    def test_actual_entry_and_exit_commissions_reduce_net_pnl_once(self):
        pos = Position(
            "AAPL", "long", 100, datetime.now(), 10, 99, 102,
            entry_commission=0.35,
            entry_commission_complete=True,
        )
        pos.bracket = {"parent_id": 10, "stop_id": 11, "tp_id": 12}
        self.trader.open_trades["AAPL"] = pos
        trade = FakeTrade(
            SimpleNamespace(orderId=12),
            status="Filled",
            filled=10,
            avg_fill_price=102,
        )
        fill = SimpleNamespace(execution=SimpleNamespace(orderId=12, execId="EXIT-1"))
        trade.fills = [fill]
        self.trader._on_order_status(trade)
        self.assertEqual(self.trader.daily_pnl, 0)

        report = SimpleNamespace(execId="EXIT-1", commission=0.35, currency="USD")
        self.trader._on_commission_report(trade, fill, report)
        self.assertAlmostEqual(self.trader.daily_pnl, 19.30)
        self.assertEqual(self.trader._pending_exits, {})

        # Duplicate events must never double charge or double book the exit.
        self.trader._on_commission_report(trade, fill, report)
        self.assertAlmostEqual(self.trader.daily_pnl, 19.30)

    def test_notifier_is_dispatched_synchronously(self):
        messages = []
        self.trader.notifier = messages.append
        self.trader._notify("hello")
        self.assertEqual(messages, ["hello"])

    def test_preheat_honors_shutdown_request(self):
        started = __import__("time").monotonic()
        self.assertFalse(self.trader.preheat(timeout=30, should_stop=lambda: True))
        self.assertLess(__import__("time").monotonic() - started, 1)

    def test_preheat_can_finish_within_startup_timeout(self):
        self.trader.EXPECTED_PREHEAT_SYMBOLS = 1
        self.trader.PREHEAT_MIN_SECONDS = 0
        self.ib.current_ticker = SimpleNamespace(last=100.0)
        self.assertTrue(self.trader.preheat(timeout=1))

    def test_async_preheat_finishes_on_event_loop(self):
        self.trader.EXPECTED_PREHEAT_SYMBOLS = 1
        self.trader.PREHEAT_MIN_SECONDS = 0
        self.ib.current_ticker = SimpleNamespace(last=100.0)
        self.assertTrue(asyncio.run(self.trader.preheat_async(timeout=1)))

    def test_readonly_runtime_cannot_enable_trading(self):
        runtime = RuntimeSafety("live", 4001, True, "U123", True)
        trader = DayTrader(self.ib, "U123", FakeSignals(), {"risk": {}}, runtime=runtime)
        ok, message = trader.enable_trading()
        self.assertFalse(ok)
        self.assertIn("只读", message)

    def test_live_runtime_rejects_delayed_quote(self):
        self.ib.current_ticker = SimpleNamespace(
            marketDataType=3,
            bid=99.9,
            ask=100.0,
            time=datetime.now(timezone.utc),
        )
        runtime = RuntimeSafety("live", 4001, False, "U123", True)
        trader = DayTrader(self.ib, "U123", FakeSignals(), {"risk": {}}, runtime=runtime)
        price, error = trader._execution_price("AAPL", "long")
        self.assertEqual(price, 0)
        self.assertIn("不是实时", error)

    def test_live_runtime_accepts_fresh_external_iex_quote(self):
        quote = SimpleNamespace(
            bid=99.9,
            ask=100.0,
            timestamp=datetime.now(timezone.utc),
            feed="iex",
        )
        runtime = RuntimeSafety("live", 4001, False, "U123", True)
        trader = DayTrader(
            self.ib,
            "U123",
            FakeExternalSignals(quote),
            {"risk": {}, "execution": {"max_quote_age_seconds": 15}},
            runtime=runtime,
        )
        price, error = trader._execution_price("AAPL", "long")
        self.assertEqual(price, 100.0)
        self.assertEqual(error, "")

    def test_external_quote_preheat_does_not_subscribe_ib_market_data(self):
        quote = SimpleNamespace(
            bid=99.9,
            ask=100.0,
            timestamp=datetime.now(timezone.utc),
            feed="iex",
        )
        trader = DayTrader(
            self.ib,
            "DU123",
            FakeExternalSignals(quote),
            {"risk": {}},
        )
        trader.EXPECTED_PREHEAT_SYMBOLS = 1
        self.assertTrue(trader.preheat(timeout=1))
        self.assertEqual(trader._preheat_data_count, 1)

    def test_modify_stop_updates_existing_order_without_cancelling(self):
        pos = Position("AAPL", "long", 100, datetime.now(), 10, 99, 104)
        pos.bracket = {"parent_id": 10, "stop_id": 11, "tp_id": 12}
        stop_order = SimpleNamespace(
            orderId=11,
            auxPrice=99,
            totalQuantity=10,
            transmit=True,
            orderType="STP",
        )
        self.ib.open_trades = [FakeTrade(stop_order)]

        self.assertTrue(self.trader._modify_stop(pos, 100.5))
        self.assertEqual(stop_order.orderId, 11)
        self.assertEqual(stop_order.auxPrice, 100.5)
        self.assertEqual(self.ib.cancelled_orders, [])

    def test_short_position_gets_symmetric_trailing_stop(self):
        class Ticker:
            last = 97.0

            @staticmethod
            def marketPrice():
                return 97.0

        pos = Position("AAPL", "short", 100, datetime.now(), 10, 102, 96)
        pos.atr_value = 1.0
        pos.bracket = {"parent_id": 10, "stop_id": 11, "tp_id": 12}
        self.trader.open_trades["AAPL"] = pos
        self.ib.current_ticker = Ticker()
        changes = []

        def record_change(position, new_stop):
            changes.append(new_stop)
            position.stop_loss = new_stop
            return True

        self.trader._modify_stop = record_change
        self.trader.update_trailing_stops()
        self.assertEqual(changes, [99.0])


if __name__ == "__main__":
    unittest.main()
