"""
5 层策略信号引擎 v4
数据: Twelve Data (免费 800次/天, 5min K线)
策略: 趋势 + 均值回归 + 流动性 + 多时间框架 + 新闻情感
时区: 美东 (UTC-4)
"""

import time
import math
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Dict, Optional, List, Tuple
from dataclasses import dataclass
import threading

import numpy as np

ET = timezone(timedelta(hours=-4))
_TD_KEY = "d83633e924a94cf49e3b1890edd459bb"

# --- Twelve Data fetcher ---
import requests as _requests

_fetch_lock = threading.Lock()
_session = None
_bar_cache: Dict[str, Tuple[float, list]] = {}
_CACHE_TTL = 300
_last_call = 0.0
_MIN_GAP = 8.5  # 8 calls/min max, so ~7.5s apart; use 8.5 for safety


def _td_session():
    global _session
    if _session is None:
        _session = _requests.Session()
    return _session


def _cached(symbol: str, min_count: int) -> Optional[list]:
    entry = _bar_cache.get(symbol)
    if entry:
        ts, bars = entry
        if time.time() - ts < _CACHE_TTL and len(bars) >= min_count:
            return bars
    return None


def _fetch_intraday(symbol: str) -> list:
    global _last_call

    with _fetch_lock:
        gap = time.time() - _last_call
        if gap < _MIN_GAP:
            time.sleep(_MIN_GAP - gap)

        resp = _td_session().get(
            "https://api.twelvedata.com/time_series",
            params={
                "symbol": symbol,
                "interval": "5min",
                "apikey": _TD_KEY,
                "outputsize": 100,
            },
            timeout=15,
        )
        _last_call = time.time()

    if resp.status_code != 200:
        return []

    data = resp.json()
    values = data.get("values")
    if not values:
        return []

    bars = []
    tz_et = timezone(timedelta(hours=-4))
    for row in reversed(values):
        try:
            dt = datetime.strptime(row["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz_et)
            bars.append(BarData(
                time=dt,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=int(row.get("volume", 0)),
            ))
        except (ValueError, KeyError):
            continue
    return bars


def fetch_batch(symbols: list, days: int = 7) -> Dict[str, list]:
    results = {}
    remaining = []
    for sym in symbols:
        cached = _cached(sym, 50)
        if cached:
            results[sym] = cached
        else:
            remaining.append(sym)

    for sym in remaining:
        bars = _fetch_intraday(sym)
        if bars:
            _bar_cache[sym] = (time.time(), bars)
            results[sym] = bars

    return results


@dataclass
class BarData:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


class SignalEngine:
    """Strategy signal engine v4"""

    WEIGHTS = {
        "trend": 0.25, "mean_rev": 0.20, "liquidity": 0.15,
        "mtf": 0.20, "news": 0.20,
    }
    STRONG_BUY = 0.70
    LIGHT_BUY = 0.50

    def __init__(self, ib, config: dict):
        self.ib = ib
        self.config = config
        self.watched = config.get("symbols", [])
        self.warmup_bars = config.get("warmup_bars", 50)
        self._data_ready: Dict[str, bool] = {}
        self._news_bias: Dict[str, float] = {}
        self._last_eval: Dict[str, float] = {}
        self._order_updates: List[Tuple[str, str, float]] = []
        self._use_yfinance = True

    @staticmethod
    def et_now() -> datetime:
        return datetime.now(timezone.utc).astimezone(ET)

    @staticmethod
    def is_market_hours(now: Optional[datetime] = None) -> bool:
        t = (now or SignalEngine.et_now()).time()
        return dtime(9, 30) <= t <= dtime(16, 0)

    def warmup(self) -> int:
        all_bars = fetch_batch(self.watched, days=7)
        ready = 0
        for symbol in self.watched:
            bars = all_bars.get(symbol)
            if not bars:
                bars = self._get_bars_from_ib(symbol, self.warmup_bars)
            if bars and len(bars) >= self.warmup_bars:
                self._data_ready[symbol] = True
                ready += 1
            else:
                self._data_ready[symbol] = False
        return ready

    def is_ready(self, symbol: str) -> bool:
        return self._data_ready.get(symbol, False)

    @property
    def using_yfinance(self) -> bool:
        return self._use_yfinance

    def evaluate(self, symbol: str) -> dict:
        now = self.et_now()
        if not self.is_market_hours(now):
            return {"symbol": symbol, "score": 0.0, "buy_signal": False,
                    "message": "non-market hours", "layers": {}}
        if not self._data_ready.get(symbol, False):
            return {"symbol": symbol, "score": 0.0, "buy_signal": False,
                    "message": "data not warmed", "layers": {}}

        bars = self._get_bars(symbol, 100)
        if not bars or len(bars) < 50:
            return {"symbol": symbol, "score": 0.0, "buy_signal": False,
                    "message": "insufficient data", "layers": {}}

        l1 = self._trend_score(bars)
        l2 = self._mean_rev_score(bars)
        l3 = self._liquidity_score(bars)
        l4 = self._mtf_score(symbol)
        l5 = self._news_bias.get(symbol, 0.5)

        score = (l1 * self.WEIGHTS["trend"] + l2 * self.WEIGHTS["mean_rev"]
                 + l3 * self.WEIGHTS["liquidity"] + l4 * self.WEIGHTS["mtf"]
                 + l5 * self.WEIGHTS["news"])

        return {
            "symbol": symbol, "score": round(score, 4),
            "buy_signal": score >= self.LIGHT_BUY,
            "strong_buy": score >= self.STRONG_BUY,
            "layers": {
                "trend": round(l1, 3), "mean_rev": round(l2, 3),
                "liquidity": round(l3, 3), "mtf": round(l4, 3),
                "news": round(l5, 3),
            },
        }

    def _trend_score(self, bars: list) -> float:
        closes = np.array([b.close for b in bars])
        if len(closes) < 20:
            return 0.5
        ema100 = self._ema(closes, 100)
        ema20 = self._ema(closes, 20)
        if ema100 <= 0:
            return 0.5
        trend_up = ema20 > ema100
        strength = abs(ema20 - ema100) / ema100
        adx = self._adx(bars[-20:])
        score = 0.5
        if trend_up and adx > 20:
            score += min(0.3, strength * 10)
        elif not trend_up and adx > 20:
            score -= min(0.3, strength * 10)
        return max(0.0, min(1.0, score + 0.5))

    def _mean_rev_score(self, bars: list) -> float:
        closes = np.array([b.close for b in bars])
        if len(closes) < 20:
            return 0.5
        rsi = self._rsi(closes, 14)
        bb_low, bb_mid, bb_high = self._bollinger(closes, 20)
        if bb_mid <= 0:
            return 0.5
        pos = (closes[-1] - bb_low) / (bb_high - bb_low) if bb_high > bb_low else 0.5
        if rsi < 30 and pos < 0.3:
            return 0.8
        elif rsi > 70 and pos > 0.7:
            return 0.2
        elif rsi < 40:
            return 0.65
        elif rsi > 60:
            return 0.35
        return 0.5

    def _liquidity_score(self, bars: list) -> float:
        closes = np.array([b.close for b in bars])
        volumes = np.array([b.volume for b in bars])
        if len(closes) < 10:
            return 0.5
        recent_high = closes[-10:].max()
        if closes[-1] >= recent_high * 0.98 and volumes[-10:].mean() < volumes[-20:-10].mean() * 0.8:
            return 0.3
        return 0.5

    def _mtf_score(self, symbol: str) -> float:
        tf_alignments = []
        for bar_len in [300, 60, 15, 5]:
            bars = self._get_bars(symbol, bar_len)
            if not bars or len(bars) < 10:
                continue
            closes = np.array([b.close for b in bars])
            tf_alignments.append(1 if self._ema(closes, 12) > self._ema(closes, 26) else 0)
        return sum(tf_alignments) / len(tf_alignments) if tf_alignments else 0.5

    def set_news_bias(self, symbol: str, bias: float):
        self._news_bias[symbol] = max(0.0, min(1.0, bias))

    def clear_news_bias(self):
        self._news_bias.clear()

    def on_order_update(self, symbol: str, status: str, filled_qty: float):
        self._order_updates.append((symbol, status, filled_qty))

    def get_watched_symbols(self) -> list:
        return self.watched

    def _ema(self, data: np.ndarray, period: int) -> float:
        if len(data) < period:
            return data[-1] if len(data) > 0 else 0
        return data[-period:].mean()

    def _rsi(self, closes: np.ndarray, period: int = 14) -> float:
        if len(closes) < period + 1:
            return 50.0
        deltas = np.diff(closes[-period-1:])
        gains = np.where(deltas > 0, deltas, 0).mean()
        losses = np.where(deltas < 0, -deltas, 0).mean()
        if losses == 0:
            return 100.0
        return 100.0 - (100.0 / (1.0 + gains / losses))

    def _bollinger(self, closes: np.ndarray, period: int = 20) -> Tuple[float, float, float]:
        if len(closes) < period:
            return 0, 0, 0
        mid = closes[-period:].mean()
        std = closes[-period:].std()
        return mid - 2 * std, mid, mid + 2 * std

    def _adx(self, bars: list, period: int = 14) -> float:
        if len(bars) < period + 1:
            return 0
        highs = np.array([b.high for b in bars])
        lows = np.array([b.low for b in bars])
        closes_arr = np.array([b.close for b in bars])
        tr = np.maximum.reduce([highs[1:] - lows[1:],
                                np.abs(highs[1:] - closes_arr[:-1]),
                                np.abs(lows[1:] - closes_arr[:-1])])
        atr = tr[-period:].mean() if len(tr) >= period else tr.mean()
        if atr == 0:
            return 0
        up = np.maximum(highs[1:] - highs[:-1], 0)
        down = np.maximum(lows[:-1] - lows[1:], 0)
        up_smooth = up[-period:].mean() / atr * 100
        down_smooth = down[-period:].mean() / atr * 100
        if up_smooth + down_smooth == 0:
            return 0
        return abs(up_smooth - down_smooth) / (up_smooth + down_smooth) * 100

    def _get_bars(self, symbol: str, count: int) -> list:
        cached = _cached(symbol, count)
        if cached:
            return cached[-count:]
        return self._get_bars_from_ib(symbol, count)

    def _get_bars_from_ib(self, symbol: str, count: int) -> list:
        try:
            ib_insync = __import__("ib_insync")
            contract = ib_insync.Stock(symbol, "SMART", "USD")
            bars = self.ib.reqHistoricalData(
                contract, endDateTime="",
                durationStr=f"{max(count * 5, 300)} S",
                barSizeSetting="5 mins",
                whatToShow="TRADES", useRTH=True, formatDate=1,
            )
            return bars[-count:]
        except Exception:
            return []

    @staticmethod
    def load_history(symbol: str, days: int = 30) -> list:
        return _fetch_intraday(symbol)
