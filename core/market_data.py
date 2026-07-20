"""External market-data adapters used by the strategy and order guardrails."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, Optional

import httpx


logger = logging.getLogger("midas")


class MarketDataError(RuntimeError):
    """A safe-to-log market-data failure that never includes credentials."""


@dataclass(frozen=True)
class RealtimeQuote:
    symbol: str
    bid: float
    ask: float
    timestamp: datetime
    feed: str


@dataclass(frozen=True)
class MarketBar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass(frozen=True)
class MarketNews:
    headline: str
    source: str
    created_at: datetime
    symbols: tuple[str, ...]


def _parse_timestamp(value: str) -> datetime:
    if not value:
        raise MarketDataError("行情响应缺少时间戳")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MarketDataError("行情响应时间戳格式无效") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class AlpacaMarketData:
    """Minimal Alpaca stock-data client. Trading still happens only through IBKR."""

    ALLOWED_FEEDS = {"iex", "sip", "delayed_sip"}

    def __init__(
        self,
        key_id: str,
        secret_key: str,
        *,
        feed: str = "iex",
        base_url: str = "https://data.alpaca.markets",
        timeout: float = 10.0,
        client: Optional[httpx.Client] = None,
    ):
        if not key_id or not secret_key:
            raise MarketDataError("缺少 APCA_API_KEY_ID 或 APCA_API_SECRET_KEY")
        normalized_feed = str(feed or "iex").strip().lower()
        if normalized_feed not in self.ALLOWED_FEEDS:
            raise MarketDataError(f"不支持的 Alpaca 行情 feed: {normalized_feed}")
        self.feed = normalized_feed
        self.base_url = str(base_url).rstrip("/")
        self.timeout = max(1.0, float(timeout))
        self._client = client or httpx.Client(
            headers={
                "APCA-API-KEY-ID": key_id.strip(),
                "APCA-API-SECRET-KEY": secret_key.strip(),
                "Accept": "application/json",
            },
            timeout=self.timeout,
        )

    @classmethod
    def from_env(cls, data_config: Optional[dict] = None) -> "AlpacaMarketData":
        config = data_config or {}
        return cls(
            os.getenv("APCA_API_KEY_ID", "").strip(),
            os.getenv("APCA_API_SECRET_KEY", "").strip(),
            feed=config.get("alpaca_feed", "iex"),
            base_url=os.getenv(
                "APCA_API_DATA_URL",
                config.get("alpaca_data_url", "https://data.alpaca.markets"),
            ),
            timeout=float(config.get("request_timeout_seconds", 10)),
        )

    @property
    def label(self) -> str:
        return f"Alpaca {self.feed.upper()}"

    def _get_json(self, path: str, params: dict) -> dict:
        last_status = 0
        for attempt in range(2):
            try:
                response = self._client.get(
                    f"{self.base_url}{path}",
                    params=params,
                    timeout=self.timeout,
                )
            except httpx.HTTPError as exc:
                if attempt == 0:
                    time.sleep(0.25)
                    continue
                raise MarketDataError(f"Alpaca 行情网络请求失败: {type(exc).__name__}") from exc

            last_status = response.status_code
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise MarketDataError("Alpaca 行情响应不是有效 JSON") from exc
                if not isinstance(payload, dict):
                    raise MarketDataError("Alpaca 行情响应结构无效")
                return payload

            if response.status_code == 429 or response.status_code >= 500:
                if attempt == 0:
                    retry_after = response.headers.get("Retry-After", "")
                    try:
                        delay = min(2.0, max(0.25, float(retry_after)))
                    except (TypeError, ValueError):
                        delay = 0.5
                    time.sleep(delay)
                    continue
            request_id = response.headers.get("X-Request-ID", "未提供")
            raise MarketDataError(
                f"Alpaca 行情请求失败（HTTP {response.status_code}，request_id={request_id}）"
            )
        raise MarketDataError(f"Alpaca 行情请求失败（HTTP {last_status or '未知'}）")

    @staticmethod
    def _normalize_symbols(symbols: Iterable[str]) -> list[str]:
        return list(dict.fromkeys(
            str(symbol).strip().upper()
            for symbol in symbols
            if str(symbol).strip()
        ))

    def latest_quotes(self, symbols: Iterable[str]) -> Dict[str, RealtimeQuote]:
        normalized = self._normalize_symbols(symbols)
        if not normalized:
            return {}
        payload = self._get_json(
            "/v2/stocks/quotes/latest",
            {"symbols": ",".join(normalized), "feed": self.feed},
        )
        raw_quotes = payload.get("quotes") or {}
        quotes: Dict[str, RealtimeQuote] = {}
        for symbol in normalized:
            raw = raw_quotes.get(symbol)
            if not isinstance(raw, dict):
                continue
            try:
                quotes[symbol] = RealtimeQuote(
                    symbol=symbol,
                    bid=float(raw.get("bp") or 0),
                    ask=float(raw.get("ap") or 0),
                    timestamp=_parse_timestamp(str(raw.get("t") or "")),
                    feed=self.feed,
                )
            except (TypeError, ValueError, MarketDataError):
                logger.warning("忽略 %s 的无效 Alpaca 报价", symbol)
        return quotes

    def latest_quote(self, symbol: str) -> RealtimeQuote:
        normalized = self._normalize_symbols([symbol])
        if not normalized:
            raise MarketDataError("股票代码为空")
        quote = self.latest_quotes(normalized).get(normalized[0])
        if not quote:
            raise MarketDataError(f"Alpaca 未返回 {normalized[0]} 报价")
        return quote

    def bars(self, symbol: str, *, days: int = 5, limit: int = 10000) -> list[MarketBar]:
        normalized = self._normalize_symbols([symbol])
        if not normalized:
            return []
        now = datetime.now(timezone.utc)
        payload = self._get_json(
            f"/v2/stocks/{normalized[0]}/bars",
            {
                "timeframe": "5Min",
                "start": (now - timedelta(days=max(1, int(days)))).isoformat(),
                "end": now.isoformat(),
                "limit": min(10000, max(1, int(limit))),
                "adjustment": "raw",
                "feed": self.feed,
                "sort": "asc",
            },
        )
        bars = []
        for raw in payload.get("bars") or []:
            if not isinstance(raw, dict):
                continue
            try:
                bar = MarketBar(
                    time=_parse_timestamp(str(raw.get("t") or "")),
                    open=float(raw["o"]),
                    high=float(raw["h"]),
                    low=float(raw["l"]),
                    close=float(raw["c"]),
                    volume=int(raw.get("v") or 0),
                )
            except (KeyError, TypeError, ValueError, MarketDataError):
                continue
            if min(bar.open, bar.high, bar.low, bar.close) > 0:
                bars.append(bar)
        return bars

    def news(self, symbols: Iterable[str], *, limit: int = 50) -> list[MarketNews]:
        normalized = self._normalize_symbols(symbols)
        if not normalized:
            return []
        payload = self._get_json(
            "/v1beta1/news",
            {
                "symbols": ",".join(normalized),
                "limit": min(50, max(1, int(limit))),
                "sort": "desc",
                "include_content": "false",
                "exclude_contentless": "false",
            },
        )
        articles = []
        for raw in payload.get("news") or []:
            if not isinstance(raw, dict):
                continue
            headline = str(raw.get("headline") or "").strip()
            if not headline:
                continue
            try:
                created_at = _parse_timestamp(str(raw.get("created_at") or ""))
            except MarketDataError:
                continue
            article_symbols = tuple(self._normalize_symbols(raw.get("symbols") or []))
            articles.append(MarketNews(
                headline=headline,
                source=str(raw.get("source") or "未知来源").strip(),
                created_at=created_at,
                symbols=article_symbols,
            ))
        return articles
