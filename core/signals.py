"""
5 层策略信号引擎 v4
数据: Alpaca/Yahoo Finance 5 分钟 K 线（实盘强制校验最新 K 线时间）
策略: 趋势 + 均值回归 + 流动性 + 多时间框架 + 新闻情感
时区: America/New_York（自动处理夏令时）
"""

import time
import math
import logging
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Dict, Optional, List, Tuple
from dataclasses import dataclass
import threading
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pytz

from core.market_data import AlpacaMarketData, MarketDataError

ET = pytz.timezone('America/New_York')
_bar_cache: Dict[str, Tuple[float, list]] = {}
_bar_cache_lock = threading.RLock()
_CACHE_TTL = 300
_yf_lock = threading.Lock()
_yf_blocked_until = 0.0
_YF_BACKOFF_SECONDS = 120


def _yf_request_allowed() -> bool:
    """Avoid a burst of retries when Yahoo starts rate limiting the process."""
    with _yf_lock:
        return time.time() >= _yf_blocked_until


def _note_yf_failure(error: Exception) -> None:
    global _yf_blocked_until
    message = str(error).lower()
    if any(word in message for word in ("rate limit", "too many requests", "429", "yfratelimiterror")):
        with _yf_lock:
            _yf_blocked_until = time.time() + _YF_BACKOFF_SECONDS

def _cached(symbol: str, min_count: int) -> Optional[list]:
    with _bar_cache_lock:
        entry = _bar_cache.get(symbol)
    if entry:
        ts, bars = entry
        if time.time() - ts < _CACHE_TTL and len(bars) >= min_count:
            return bars
    return None

def fetch_batch(symbols: list, days: int = 5) -> Dict[str, list]:
    results = {}
    if not symbols:
        return results
    if not _yf_request_allowed():
        return results
    try:
        import yfinance as yf
        # 使用 yf.download 批量极速拉取数据
        data = yf.download(symbols, interval='5m', period=f'{days}d', group_by='ticker', auto_adjust=False, progress=False)
        tz_et = pytz.timezone('America/New_York')

        is_multi = len(symbols) > 1
        for sym in symbols:
            df = data[sym] if is_multi else data
            if df.empty:
                continue

            bars = []
            for idx, row in df.iterrows():
                if math.isnan(row.get('Open', float('nan'))):
                    continue

                dt = idx.to_pydatetime()
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc).astimezone(tz_et)
                else:
                    dt = dt.astimezone(tz_et)

                bars.append(BarData(
                    time=dt,
                    open=float(row['Open']),
                    high=float(row['High']),
                    low=float(row['Low']),
                    close=float(row['Close']),
                    volume=int(row.get('Volume', 0)),
                ))
            if bars:
                results[sym] = bars
                with _bar_cache_lock:
                    _bar_cache[sym] = (time.time(), bars)
    except Exception as e:
        _note_yf_failure(e)
        import logging
        logging.getLogger("midas").error(f"yfinance fetch_batch 错误: {e}")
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

    def __init__(self, ib, config: dict, require_fresh_bars: bool = False):
        self.ib = ib
        self.config = config
        default_weights = {
            "trend": 0.25, "mean_rev": 0.20, "liquidity": 0.15,
            "mtf": 0.20, "news": 0.20,
        }
        configured_weights = config.get("weights", {})
        self.WEIGHTS = {**default_weights, **configured_weights}
        total_weight = sum(self.WEIGHTS.values())
        if total_weight > 0:
            self.WEIGHTS = {key: value / total_weight for key, value in self.WEIGHTS.items()}
        thresholds = config.get("signal_thresholds", {})
        self.STRONG_BUY = thresholds.get("strong_buy", 0.70)
        self.LIGHT_BUY = thresholds.get("light_buy", 0.50)
        self.STRONG_SELL = thresholds.get("strong_sell", 1.0 - self.STRONG_BUY)
        self.LIGHT_SELL = thresholds.get("light_sell", 1.0 - self.LIGHT_BUY)

        self.watched = config.get("symbols", [])
        data_config = config.get("data", {})
        self.warmup_bars = data_config.get("warmup_bars", config.get("warmup_bars", 50))
        self.history_days = data_config.get("history_days", config.get("history_days", 5))
        self.require_fresh_bars = require_fresh_bars
        self.max_signal_bar_age_seconds = float(
            data_config.get("max_signal_bar_age_seconds", 600)
        )
        self.market_data_provider = str(
            data_config.get("provider", "yahoo")
        ).strip().lower()
        if self.market_data_provider not in {"yahoo", "alpaca"}:
            raise ValueError(f"不支持的行情源: {self.market_data_provider}")
        self.market_data = (
            AlpacaMarketData.from_env(data_config)
            if self.market_data_provider == "alpaca"
            else None
        )
        self._data_ready: Dict[str, bool] = {}
        self._news_bias: Dict[str, float] = {}
        self._last_eval: Dict[str, float] = {}
        self._order_updates: List[Tuple[str, str, float]] = []
        self._use_yfinance = self.market_data is None
        self.experience = None
        adaptation = config.get("adaptation", {})
        self.adaptation_enabled = bool(adaptation.get("enabled", True))
        self.regime_weight_tilt = max(
            0.0, min(0.25, float(adaptation.get("regime_weight_tilt", 0.15)))
        )
        self.experience_blend = max(
            0.0, min(0.15, float(adaptation.get("experience_blend", 0.08)))
        )
        self._experience_cache: Dict[str, Tuple[float, float]] = {}

    @staticmethod
    def et_now() -> datetime:
        return datetime.now(timezone.utc).astimezone(ET)

    @staticmethod
    @lru_cache(maxsize=512)
    def market_session(day) -> Optional[Tuple[dtime, dtime]]:
        """Return the authoritative NYSE regular session in ET, including early closes."""
        try:
            import pandas_market_calendars as mcal

            schedule = mcal.get_calendar("NYSE").schedule(
                start_date=day.isoformat(),
                end_date=day.isoformat(),
            )
            if schedule.empty:
                return None
            row = schedule.iloc[0]
            market_open = row["market_open"].to_pydatetime().astimezone(ET)
            market_close = row["market_close"].to_pydatetime().astimezone(ET)
            return (
                market_open.time().replace(tzinfo=None),
                market_close.time().replace(tzinfo=None),
            )
        except Exception as exc:
            # Trading on a guessed calendar is unsafe, especially on early-close days.
            import logging
            logging.getLogger("midas").error("NYSE 交易日历不可用，按休市处理: %s", exc)
            return None

    @staticmethod
    def is_market_hours(now: Optional[datetime] = None) -> bool:
        dt = now or SignalEngine.et_now()
        if dt.tzinfo is None:
            dt = ET.localize(dt)
        else:
            dt = dt.astimezone(ET)
        session = SignalEngine.market_session(dt.date())
        if not session:
            return False
        market_open, market_close = session
        return market_open <= dt.time().replace(tzinfo=None) < market_close

    @staticmethod
    def is_entry_window(
        now: Optional[datetime] = None,
        start: dtime = dtime(9, 35),
        minutes_before_close: int = 10,
    ) -> bool:
        """Allow new entries only after warm-up and before the day's forced-exit cutoff."""
        dt = now or SignalEngine.et_now()
        if dt.tzinfo is None:
            dt = ET.localize(dt)
        else:
            dt = dt.astimezone(ET)
        session = SignalEngine.market_session(dt.date())
        if not session:
            return False
        market_open, market_close = session
        entry_start = max(start, market_open)
        close_dt = ET.localize(datetime.combine(dt.date(), market_close))
        cutoff = close_dt - timedelta(minutes=max(1, minutes_before_close))
        return entry_start <= dt.time().replace(tzinfo=None) and dt < cutoff

    @staticmethod
    def is_force_exit_due(
        now: Optional[datetime] = None,
        minutes_before_close: int = 10,
    ) -> bool:
        """Return true from the configured cutoff until the actual NYSE close."""
        dt = now or SignalEngine.et_now()
        if dt.tzinfo is None:
            dt = ET.localize(dt)
        else:
            dt = dt.astimezone(ET)
        session = SignalEngine.market_session(dt.date())
        if not session:
            return False
        _, market_close = session
        close_dt = ET.localize(datetime.combine(dt.date(), market_close))
        cutoff = close_dt - timedelta(minutes=max(1, minutes_before_close))
        return cutoff <= dt < close_dt

    @staticmethod
    def _is_us_market_holiday(day) -> bool:
        """Regular NYSE full-day closures, including observed fixed-date holidays."""
        from datetime import date

        def observed(month: int, day_of_month: int):
            holiday = date(day.year, month, day_of_month)
            if holiday.weekday() == 5:
                return date(day.year, month, day_of_month - 1)
            if holiday.weekday() == 6:
                return date(day.year, month, day_of_month + 1)
            return holiday

        def nth_weekday(month: int, weekday: int, occurrence: int):
            first = date(day.year, month, 1)
            offset = (weekday - first.weekday()) % 7
            return date(day.year, month, 1 + offset + 7 * (occurrence - 1))

        def last_weekday(month: int, weekday: int):
            import calendar
            last = date(day.year, month, calendar.monthrange(day.year, month)[1])
            return last - timedelta(days=(last.weekday() - weekday) % 7)

        # Gregorian computus; Good Friday is a regular NYSE full-day closure.
        year = day.year
        a = year % 19
        b = year // 100
        c = year % 100
        d = b // 4
        e = b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - d - g + 15) % 30
        i = c // 4
        k = c % 4
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m = (a + 11 * h + 22 * l) // 451
        easter = date(year, (h + l - 7 * m + 114) // 31,
                      (h + l - 7 * m + 114) % 31 + 1)
        return day in {
            observed(1, 1),
            nth_weekday(1, 0, 3),
            nth_weekday(2, 0, 3),
            last_weekday(5, 0),
            observed(6, 19),
            observed(7, 4),
            nth_weekday(9, 0, 1),
            nth_weekday(11, 3, 4),
            observed(12, 25),
            easter - timedelta(days=2),
        }

    def warmup(self) -> int:
        if self.market_data:
            all_bars = {}
            workers = min(5, max(1, len(self.watched)))
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(self._fetch_external_bars, symbol): symbol
                    for symbol in self.watched
                }
                for future in as_completed(futures):
                    symbol = futures[future]
                    try:
                        bars = future.result()
                    except Exception as exc:
                        logging.getLogger("midas").warning(
                            "%s 的 Alpaca K 线预热失败: %s", symbol, exc
                        )
                        continue
                    if bars:
                        all_bars[symbol] = bars
        else:
            all_bars = fetch_batch(self.watched, days=max(5, self.history_days))
        ready = 0
        for symbol in self.watched:
            bars = all_bars.get(symbol)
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

    @property
    def uses_external_realtime_quotes(self) -> bool:
        return self.market_data is not None

    @property
    def market_data_label(self) -> str:
        return self.market_data.label if self.market_data else "Yahoo Finance"

    def latest_quotes(self, symbols: list):
        if not self.market_data:
            return {}
        return self.market_data.latest_quotes(symbols)

    def latest_quote(self, symbol: str):
        if not self.market_data:
            raise MarketDataError("未配置外部实时行情源")
        return self.market_data.latest_quote(symbol)

    def market_news(self, symbols: list, limit: int = 50):
        if not self.market_data:
            raise MarketDataError("未配置 Alpaca 新闻源")
        return self.market_data.news(symbols, limit=limit)

    def evaluate(self, symbol: str) -> dict:
        now = self.et_now()
        if not self.is_market_hours(now):
            return {"symbol": symbol, "score": 0.0, "short_score": 0.0,
                    "buy_signal": False, "strong_buy": False,
                    "sell_signal": False, "strong_sell": False,
                    "message": "non-market hours", "layers": {}}
        if not self._data_ready.get(symbol, False):
            return {"symbol": symbol, "score": 0.0, "short_score": 0.0,
                    "buy_signal": False, "strong_buy": False,
                    "sell_signal": False, "strong_sell": False,
                    "message": "data not warmed", "layers": {}}

        bars = self._get_bars(symbol, 100)
        if not bars or len(bars) < max(50, self.warmup_bars):
            return {"symbol": symbol, "score": 0.0, "short_score": 0.0,
                    "buy_signal": False, "strong_buy": False,
                    "sell_signal": False, "strong_sell": False,
                    "message": "insufficient data", "layers": {}}
        if self.require_fresh_bars and not self._bars_are_fresh(bars, now=now):
            return {"symbol": symbol, "score": 0.0, "short_score": 0.0,
                    "buy_signal": False, "strong_buy": False,
                    "sell_signal": False, "strong_sell": False,
                    "message": "stale signal bars", "layers": {}}

        l1 = self._trend_score(bars)
        l2 = self._mean_rev_score(bars)
        l3 = self._liquidity_score(bars)
        l4 = self._mtf_score(symbol)
        l5 = self._news_bias.get(symbol, 0.5)
        layers = {
            "trend": float(l1), "mean_rev": float(l2),
            "liquidity": float(l3), "mtf": float(l4), "news": float(l5),
        }
        regime = self._classify_regime(bars)
        effective_weights = self._regime_weights(regime)
        base_score = sum(layers[key] * effective_weights[key] for key in layers)
        experience_score = self._experience_score(symbol, regime, layers)
        blend = self.experience_blend if experience_score != 0.5 else 0.0
        score_value = float((1.0 - blend) * base_score + blend * experience_score)
        return {
            "symbol": symbol, "score": round(score_value, 4),
            "base_score": round(float(base_score), 4),
            "short_score": round(1.0 - score_value, 4),
            "buy_signal": bool(score_value >= float(self.LIGHT_BUY)),
            "strong_buy": bool(score_value >= float(self.STRONG_BUY)),
            "sell_signal": bool(score_value <= float(self.LIGHT_SELL)),
            "strong_sell": bool(score_value <= float(self.STRONG_SELL)),
            "regime": regime,
            "experience_score": round(float(experience_score), 4),
            "effective_weights": {
                key: round(float(value), 4) for key, value in effective_weights.items()
            },
            "layers": {key: round(float(value), 3) for key, value in layers.items()},
        }

    def _classify_regime(self, bars: list) -> str:
        """Classify a bounded market mode from completed bars only."""
        if len(bars) < 50:
            return "unknown"
        closes = np.array([float(bar.close) for bar in bars[-50:]], dtype=float)
        if not np.all(np.isfinite(closes)) or closes[-1] <= 0:
            return "unknown"
        ema20 = self._ema(closes, 20)
        ema50 = self._ema(closes, 50)
        trend_gap = abs(ema20 - ema50) / max(closes[-1], 1e-9)
        adx = float(self._adx(bars[-20:]))
        highs = np.array([float(bar.high) for bar in bars[-20:]], dtype=float)
        lows = np.array([float(bar.low) for bar in bars[-20:]], dtype=float)
        atr_pct = float(np.mean(np.maximum(0.0, highs - lows)) / closes[-1])
        if atr_pct >= 0.012:
            return "high_volatility"
        if adx >= 25 and trend_gap >= 0.002:
            return "trend_up" if ema20 > ema50 else "trend_down"
        return "range"

    def _regime_weights(self, regime: str) -> dict:
        weights = {key: float(value) for key, value in self.WEIGHTS.items()}
        if not self.adaptation_enabled or self.regime_weight_tilt <= 0:
            return weights
        tilt = self.regime_weight_tilt
        if regime in {"trend_up", "trend_down"}:
            weights["trend"] *= 1.0 + tilt
            weights["mean_rev"] *= 1.0 - tilt
        elif regime == "range":
            weights["mean_rev"] *= 1.0 + tilt
            weights["trend"] *= 1.0 - tilt
        elif regime == "high_volatility":
            weights["liquidity"] *= 1.0 + tilt
            weights["news"] *= 1.0 + tilt / 2.0
            weights["trend"] *= 1.0 - tilt / 2.0
        total = sum(weights.values()) or 1.0
        return {key: value / total for key, value in weights.items()}

    def _experience_score(self, symbol: str, regime: str, layers: dict) -> float:
        if not self.adaptation_enabled or not self.experience or self.experience_blend <= 0:
            return 0.5
        cached = self._experience_cache.get(symbol)
        now = time.time()
        if cached and now - cached[0] < 300:
            return cached[1]
        query = (
            f"{symbol} regime={regime} "
            + " ".join(f"{key}={value:.3f}" for key, value in sorted(layers.items()))
        )
        try:
            score = float(self.experience.similar_scene_signal(symbol, query))
        except Exception:
            score = 0.5
        if not math.isfinite(score):
            score = 0.5
        score = max(0.30, min(0.70, score))
        self._experience_cache[symbol] = (now, score)
        return score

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
        return max(0.0, min(1.0, score))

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
        if len(closes) < 50:
            return 0.5
        recent_high = closes[-10:].max()
        sma_vol_50 = volumes[-50:].mean()
        if closes[-1] >= recent_high * 0.98 and volumes[-1] < sma_vol_50 * 0.8:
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
        """指数移动平均线（真正的 EMA，非 SMA）"""
        if len(data) < period:
            return data[-1] if len(data) > 0 else 0
        # EMA 权重系数
        alpha = 2.0 / (period + 1)
        ema_val = data[0]
        for price in data[1:]:
            ema_val = alpha * price + (1 - alpha) * ema_val
        return ema_val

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
        if self.market_data:
            try:
                return self._fetch_external_bars(symbol)[-count:]
            except MarketDataError as exc:
                logging.getLogger("midas").warning(
                    "%s 的 Alpaca K 线获取失败: %s", symbol, exc
                )
                return []
        # 如果没缓存，用 yfinance 单独拉取
        if not _yf_request_allowed():
            return []
        try:
            import yfinance as yf
            df = yf.download(symbol, interval='5m', period='5d', progress=False)
            if df.empty:
                return []
            bars = []
            tz_et = ET
            for idx, row in df.iterrows():
                if math.isnan(row.get('Open', float('nan'))): continue
                dt = idx.to_pydatetime()
                if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc).astimezone(tz_et)
                else: dt = dt.astimezone(tz_et)
                bars.append(BarData(dt, float(row['Open']), float(row['High']), float(row['Low']), float(row['Close']), int(row.get('Volume', 0))))
            with _bar_cache_lock:
                _bar_cache[symbol] = (time.time(), bars)
            return bars[-count:]
        except Exception as e:
            _note_yf_failure(e)
            return []

    def _fetch_external_bars(self, symbol: str) -> list:
        if not self.market_data:
            return []
        raw_bars = self.market_data.bars(
            symbol,
            days=max(5, self.history_days),
        )
        bars = [
            BarData(
                time=bar.time.astimezone(ET),
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=bar.volume,
            )
            for bar in raw_bars
        ]
        if bars:
            with _bar_cache_lock:
                _bar_cache[symbol] = (time.time(), bars)
        return bars

    def _bars_are_fresh(self, bars: list, now: Optional[datetime] = None) -> bool:
        """Reject stale/future signal bars before a live trading decision."""
        if not bars:
            return False
        bar_time = getattr(bars[-1], "time", None)
        if not isinstance(bar_time, datetime):
            return False
        if bar_time.tzinfo is None:
            bar_time = ET.localize(bar_time)
        current = now or self.et_now()
        if current.tzinfo is None:
            current = ET.localize(current)
        age = (current.astimezone(timezone.utc) - bar_time.astimezone(timezone.utc)).total_seconds()
        return -60 <= age <= self.max_signal_bar_age_seconds

    @staticmethod
    def load_history(symbol: str, days: int = 30) -> list:
        try:
            import yfinance as yf
            df = yf.download(symbol, interval='5m', period=f'{days}d', progress=False)
            if df.empty: return []
            bars = []
            tz_et = ET
            for idx, row in df.iterrows():
                if math.isnan(row.get('Open', float('nan'))): continue
                dt = idx.to_pydatetime()
                if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc).astimezone(tz_et)
                else: dt = dt.astimezone(tz_et)
                bars.append(BarData(dt, float(row['Open']), float(row['High']), float(row['Low']), float(row['Close']), int(row.get('Volume', 0))))
            return bars
        except Exception as e:
            _note_yf_failure(e)
            return []
