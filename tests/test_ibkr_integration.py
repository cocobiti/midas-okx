"""Opt-in IB paper-account integration checks.

Run read-only connectivity:
    IBKR_INTEGRATION=1 python -m unittest tests.test_ibkr_integration

Run the order submit/cancel smoke test only against a paper account:
    IBKR_INTEGRATION=1 IBKR_PAPER_ORDER_TEST=1 python -m unittest tests.test_ibkr_integration
"""

import asyncio
import math
import os
import time
import unittest

asyncio.set_event_loop(asyncio.new_event_loop())

from ib_insync import IB, LimitOrder, Stock


ENABLED = os.getenv("IBKR_INTEGRATION") == "1"
ORDER_ENABLED = os.getenv("IBKR_PAPER_ORDER_TEST") == "1"


@unittest.skipUnless(ENABLED, "set IBKR_INTEGRATION=1 to use the live paper gateway")
class IBPaperIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ib = IB()
        cls.ib.connect(
            os.getenv("IBKR_HOST", "127.0.0.1"),
            int(os.getenv("IBKR_PORT", "4002")),
            clientId=int(os.getenv("IBKR_TEST_CLIENT_ID", "97")),
            timeout=10,
            readonly=not ORDER_ENABLED,
        )

    @classmethod
    def tearDownClass(cls):
        if cls.ib.isConnected():
            cls.ib.disconnect()

    def test_connect_and_read_account(self):
        self.assertTrue(self.ib.isConnected())
        accounts = self.ib.managedAccounts()
        self.assertTrue(accounts)
        self.assertTrue(accounts[0].startswith("D"), "refusing a non-paper account")

    @unittest.skipUnless(ORDER_ENABLED, "set IBKR_PAPER_ORDER_TEST=1 to submit and cancel")
    def test_submit_confirm_and_cancel_far_limit_order(self):
        account = self.ib.managedAccounts()[0]
        self.assertTrue(account.startswith("D"), "refusing a non-paper account")
        contract = Stock("AAPL", "SMART", "USD")
        self.ib.qualifyContracts(contract)

        self.ib.reqMarketDataType(3)
        ticker = self.ib.reqMktData(contract, "", False, False)
        self.ib.sleep(3)
        market = ticker.marketPrice()
        if not market or math.isnan(market) or market <= 10:
            market = ticker.close
        self.assertTrue(market and not math.isnan(market) and market > 10)
        limit_price = round(max(1.0, market * 0.25), 2)

        order = LimitOrder("BUY", 1, limit_price, account=account, tif="DAY")
        order.overridePercentageConstraints = True
        order.orderRef = f"MIDAS-SMOKE-{int(time.time())}"
        trade = self.ib.placeOrder(contract, order)
        for _ in range(20):
            self.ib.sleep(0.5)
            if trade.orderStatus.status in {"Submitted", "PreSubmitted", "Inactive", "Cancelled"}:
                break

        self.assertIn(trade.orderStatus.status, {"Submitted", "PreSubmitted"})
        self.assertEqual(trade.orderStatus.filled, 0)
        self.ib.cancelOrder(order)
        for _ in range(20):
            self.ib.sleep(0.5)
            if trade.orderStatus.status in {"Cancelled", "ApiCancelled"}:
                break
        self.assertIn(trade.orderStatus.status, {"Cancelled", "ApiCancelled"})
        self.assertEqual(trade.orderStatus.filled, 0)


if __name__ == "__main__":
    unittest.main()
