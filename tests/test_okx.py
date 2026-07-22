import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal

from core.okx_client import OKXClient, OKXInstrument
from core.okx_trader import OKXTrader


INSTRUMENT = OKXInstrument(
    inst_id="AAPL-USDT-SWAP",
    symbol="AAPL",
    ct_val=Decimal("0.01"),
    lot_size=Decimal("1"),
    min_size=Decimal("1"),
    tick_size=Decimal("0.01"),
    state="live",
    settle_currency="USDC",
    inst_family="AAPL-USDT",
)


class FakeSignals:
    @staticmethod
    def _get_bars(symbol, count):
        return []


class FakeOKX:
    simulated = True
    environment = "demo"

    def __init__(self):
        self.placed = []

    def instruments(self, refresh=False):
        return {"AAPL": INSTRUMENT}

    def ticker(self, inst_id):
        return {
            "bidPx": "199.95", "askPx": "200.05", "last": "200",
            "ts": str(int(datetime.now(timezone.utc).timestamp() * 1000)),
        }

    def account_config(self):
        return {"perm": "read_only,trade", "posMode": "net_mode"}

    def balance(self, currency=None):
        details = [
            {"ccy": "USDC", "eq": "10000", "availEq": "9000"},
            {"ccy": "USDT", "eq": "1000", "availEq": "1000"},
        ]
        if currency:
            details = [item for item in details if item["ccy"] == currency]
        return {"totalEq": "11000", "details": details}

    def positions(self):
        return []

    def pending_orders(self):
        return []

    def pending_algos(self, ord_type):
        return []

    def fee_rate(self, instrument):
        return {"takerU": "-0.0005"}

    @staticmethod
    def fee_from_response(payload, conservative_default):
        return abs(float(payload["takerU"]))

    def funding_rate(self, inst_id):
        return {"fundingRate": "0.0001"}

    def set_leverage(self, inst_id, leverage, margin_mode):
        return {"lever": str(leverage)}

    def place_order(self, body):
        self.placed.append(body)
        return {"ordId": "123"}

    def wait_order(self, inst_id, order_id):
        return {"state": "filled", "accFillSz": "5", "avgPx": "200", "fee": "-0.01"}


def config():
    return {
        "symbols": ["AAPL"],
        "okx": {
            "enabled": True,
            "environment": "demo",
            "symbols": ["AAPL"],
            "leverage": 2,
            "risk": {
                "max_position_pct": 0.01,
                "max_order_notional_usd": 1000,
                "max_total_exposure_usd": 3000,
                "max_daily_loss_pct": 0.02,
                "max_daily_loss_usd": 200,
                "max_concurrent_positions": 3,
                "max_daily_order_count": 20,
                "max_entries_per_symbol_per_day": 4,
                "stop_loss_pct": 0.006,
                "take_profit_pct": 0.014,
            },
            "execution": {"max_spread_pct": 0.002, "min_edge_over_cost": 3},
        },
    }


class OKXTests(unittest.TestCase):
    def test_contract_quantity_respects_contract_value_and_lot(self):
        self.assertEqual(INSTRUMENT.contracts_for_notional(100, 200), Decimal("50"))
        self.assertEqual(INSTRUMENT.price_string(200.057), "200.05")

    def test_legacy_credentials_cannot_be_used_for_demo(self):
        names = [
            "OKX_DEMO_API_KEY", "OKX_DEMO_SECRET_KEY", "OKX_DEMO_PASSPHRASE",
            "OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE",
        ]
        previous = {name: os.environ.get(name) for name in names}
        try:
            for name in names:
                os.environ.pop(name, None)
            os.environ["OKX_API_KEY"] = "legacy"
            os.environ["OKX_SECRET_KEY"] = "legacy"
            os.environ["OKX_PASSPHRASE"] = "legacy"
            with self.assertRaises(ValueError):
                OKXClient.from_env("demo")
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def _trader(self):
        trader = OKXTrader(FakeOKX(), FakeSignals(), config())
        trader._preheated = True
        ok, _ = trader.enable_trading()
        self.assertTrue(ok)
        return trader

    def test_long_uses_buy_and_exchange_side_protection(self):
        trader = self._trader()
        result = trader.execute_signal("AAPL", "long", "test")
        self.assertTrue(result.startswith("已提交并成交"))
        order = trader.client.placed[0]
        self.assertEqual(order["side"], "buy")
        self.assertEqual(order["tdMode"], "isolated")
        self.assertEqual(order["ordType"], "ioc")
        self.assertIn("attachAlgoOrds", order)
        self.assertLess(
            float(order["attachAlgoOrds"][0]["slTriggerPx"]),
            float(order["attachAlgoOrds"][0]["tpTriggerPx"]),
        )

    def test_short_uses_sell_and_reverses_protection(self):
        trader = self._trader()
        result = trader.execute_signal("AAPL", "short", "test")
        self.assertTrue(result.startswith("已提交并成交"))
        order = trader.client.placed[0]
        self.assertEqual(order["side"], "sell")
        algo = order["attachAlgoOrds"][0]
        self.assertGreater(float(algo["slTriggerPx"]), float(algo["tpTriggerPx"]))

    def test_entry_keeps_signal_context_for_post_trade_attribution(self):
        trader = self._trader()
        context = {
            "score": 0.72,
            "regime": "trend_up",
            "layers": {
                "trend": 0.8, "mean_rev": 0.55, "liquidity": 0.5,
                "mtf": 0.7, "news": 0.4,
            },
        }
        result = trader.execute_signal(
            "AAPL", "long", "attribution test", signal_context=context
        )
        self.assertTrue(result.startswith("已提交并成交"))
        position = trader.open_trades["AAPL"]
        self.assertEqual(position.market_regime, "trend_up")
        self.assertEqual(position.signal_score, 0.72)
        self.assertEqual(position.signal_layers["trend"], 0.8)

    def test_live_environment_never_enables_in_current_release(self):
        client = FakeOKX()
        client.simulated = False
        client.environment = "live"
        trader = OKXTrader(client, FakeSignals(), config())
        trader._preheated = True
        ok, message = trader.enable_trading()
        self.assertFalse(ok)
        self.assertIn("实盘", message)


if __name__ == "__main__":
    unittest.main()
