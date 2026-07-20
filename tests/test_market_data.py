import unittest
from datetime import timezone

from core.market_data import AlpacaMarketData, MarketDataError


class FakeResponse:
    def __init__(self, status_code, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        return self.responses.pop(0)


class AlpacaMarketDataTests(unittest.TestCase):
    def test_latest_quote_parses_bid_ask_and_timestamp(self):
        client = FakeClient([FakeResponse(200, {
            "quotes": {
                "AAPL": {"bp": 199.9, "ap": 200.1, "t": "2026-07-20T14:30:01.123456789Z"}
            }
        })])
        data = AlpacaMarketData("key", "secret", client=client)
        quote = data.latest_quote("aapl")
        self.assertEqual(quote.symbol, "AAPL")
        self.assertEqual(quote.bid, 199.9)
        self.assertEqual(quote.ask, 200.1)
        self.assertEqual(quote.timestamp.tzinfo, timezone.utc)
        self.assertEqual(client.calls[0][1]["feed"], "iex")

    def test_bars_parse_ohlcv(self):
        client = FakeClient([FakeResponse(200, {
            "bars": [{
                "t": "2026-07-20T14:30:00Z",
                "o": 100,
                "h": 101,
                "l": 99,
                "c": 100.5,
                "v": 1234,
            }]
        })])
        data = AlpacaMarketData("key", "secret", client=client)
        bars = data.bars("AAPL")
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0].close, 100.5)
        self.assertEqual(bars[0].volume, 1234)
        self.assertEqual(client.calls[0][1]["timeframe"], "5Min")

    def test_http_error_does_not_expose_credentials(self):
        client = FakeClient([FakeResponse(401, {}, {"X-Request-ID": "req-1"})])
        data = AlpacaMarketData("sensitive-key", "sensitive-secret", client=client)
        with self.assertRaises(MarketDataError) as raised:
            data.latest_quote("AAPL")
        message = str(raised.exception)
        self.assertIn("HTTP 401", message)
        self.assertNotIn("sensitive-key", message)
        self.assertNotIn("sensitive-secret", message)

    def test_news_parses_headline_source_and_symbols(self):
        client = FakeClient([FakeResponse(200, {
            "news": [{
                "headline": "Example headline",
                "source": "benzinga",
                "created_at": "2026-07-20T12:00:00Z",
                "symbols": ["AAPL", "MSFT"],
            }]
        })])
        data = AlpacaMarketData("key", "secret", client=client)
        news = data.news(["AAPL", "MSFT"], limit=5)
        self.assertEqual(len(news), 1)
        self.assertEqual(news[0].headline, "Example headline")
        self.assertEqual(news[0].symbols, ("AAPL", "MSFT"))
        self.assertIn("/v1beta1/news", client.calls[0][0])

    def test_credentials_are_required(self):
        with self.assertRaises(MarketDataError):
            AlpacaMarketData("", "")


if __name__ == "__main__":
    unittest.main()
