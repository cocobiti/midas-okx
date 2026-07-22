"""
简易回测框架 v2

改进：
1. 基于 yfinance 加载历史 K 线
2. 信号引擎复用（单品种回测）
3. 滑点/手续费模拟
4. 输出夏普/最大回撤/胜率/盈亏比
"""

from datetime import datetime, timedelta
from typing import List, Dict, Optional
from dataclasses import dataclass, field

import numpy as np

from core.signals import SignalEngine, BarData


@dataclass
class TradeRecord:
    symbol: str
    direction: str
    entry_time: datetime
    entry_price: float
    exit_time: Optional[datetime] = None
    exit_price: float = 0.0
    pnl: float = 0.0
    gross_pnl: float = 0.0
    commission: float = 0.0
    pnl_pct: float = 0.0
    stop_loss: float = 0.0
    take_profit: float = 0.0


@dataclass
class BacktestResult:
    symbol: str = ""
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: float = 0.0
    total_pnl: float = 0.0
    total_pnl_pct: float = 0.0
    max_drawdown: float = 0.0
    sharpe_ratio: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    profit_factor: float = 0.0
    trades: List[TradeRecord] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"=== {self.symbol} 回测结果 ===",
            f"总交易: {self.total_trades}",
            f"胜率: {self.win_rate:.1%}",
            f"盈亏比: {self.profit_factor:.2f}",
            f"总盈亏: ${self.total_pnl:,.2f} ({self.total_pnl_pct:.2%})",
            f"最大回撤: ${self.max_drawdown:,.2f}",
            f"夏普比: {self.sharpe_ratio:.2f}",
            f"平均盈利: ${self.avg_win:,.2f} | 平均亏损: ${self.avg_loss:,.2f}",
        ]
        return "\n".join(lines)


class Backtester:
    """回测引擎 v2"""

    SLIPPAGE = 0.0005       # 5bps 滑点
    COMMISSION_PER_SHARE = 0.0035
    MIN_COMMISSION_PER_ORDER = 0.35
    THIRD_PARTY_FEE_RATE = 0.00002

    def __init__(
        self,
        initial_capital: float = 100000.0,
        commission_per_share: float = COMMISSION_PER_SHARE,
        min_commission_per_order: float = MIN_COMMISSION_PER_ORDER,
        third_party_fee_rate: float = THIRD_PARTY_FEE_RATE,
    ):
        self.initial_capital = initial_capital
        self.capital = initial_capital
        self.position: Optional[TradeRecord] = None
        self.records: List[TradeRecord] = []
        self.commission_per_share = commission_per_share
        self.min_commission_per_order = min_commission_per_order
        self.third_party_fee_rate = third_party_fee_rate
        self.signal_engine = SignalEngine(None, {
            "symbols": [],
            "data": {"warmup_bars": 50},
            "signal_thresholds": {"strong_buy": 0.70, "light_buy": 0.50},
        })

    def run(self, symbol: str, bars: List[BarData]) -> BacktestResult:
        """逐根 bar 回放"""
        self.capital = self.initial_capital
        self.position = None
        self.records = []
        pending_score = 0.0

        for i, bar in enumerate(bars):
            if i < 50:
                continue  # 预热

            # 平仓
            if self.position:
                self._check_exit(bar)

            # Use the previous completed bar's signal and enter at the next open.
            # This avoids entering at a close that was not known before that close.
            if not self.position and pending_score >= self.signal_engine.STRONG_BUY:
                history = bars[max(0, i - 100):i]
                self._enter(symbol, bar, history)

            window = bars[max(0, i - 1600): i + 1]
            pending_score = self._eval_signal(symbol, window)

            # 收盘强平
            if self.position and i == len(bars) - 1:
                self._exit(bar, "回测结束")

        return self._compute_result(symbol)

    def run_symbol(self, symbol: str, days: int = 30) -> BacktestResult:
        """从 yfinance 加载数据并回测"""
        bars = SignalEngine.load_history(symbol, days)
        if len(bars) < 100:
            return BacktestResult(symbol=symbol)
        return self.run(symbol, bars)

    def _eval_signal(self, symbol: str, bars: List[BarData]) -> float:
        """Use the same scoring code as live trading."""
        try:
            if len(bars) < 50:
                return 0.0
            return float(self.signal_engine.score_bars(symbol, bars, news_bias=0.5)["score"])
        except Exception:
            return 0.0

    def _trend_score(self, closes: np.ndarray) -> float:
        if len(closes) < 50:
            return 0.5
        ema20 = closes[-20:].mean()
        ema50 = closes[-50:].mean()
        if ema50 <= 0:
            return 0.5
        ratio = ema20 / ema50
        return min(1.0, max(0.0, ratio))

    def _rsi_score(self, closes: np.ndarray) -> float:
        if len(closes) < 15:
            return 0.5
        deltas = np.diff(closes[-15:])
        gains = np.where(deltas > 0, deltas, 0).mean()
        losses = np.where(deltas < 0, -deltas, 0).mean()
        if losses == 0:
            return 0.8
        rs = gains / losses
        rsi = 100 - 100 / (1 + rs)
        if rsi < 30:
            return 0.8
        elif rsi > 70:
            return 0.2
        return 0.5

    def _enter(self, symbol: str, bar: BarData, history: List[BarData]):
        entry_price = bar.open * (1 + self.SLIPPAGE)
        atr = 0.0
        if len(history) >= 15:
            highs = np.array([b.high for b in history[-30:]])
            lows = np.array([b.low for b in history[-30:]])
            closes = np.array([b.close for b in history[-30:]])
            tr = np.maximum.reduce([highs[1:] - lows[1:], np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1])])
            atr = float(tr[-14:].mean())
        sl_distance = 2 * atr if atr > 0 else entry_price * 0.005
        tp_distance = 4 * atr if atr > 0 else entry_price * 0.010
        self.position = TradeRecord(
            symbol=symbol,
            direction="long",
            entry_time=bar.time,
            entry_price=entry_price,
            stop_loss=entry_price - sl_distance,
            take_profit=entry_price + tp_distance,
        )

    def _exit(self, bar: BarData, reason: str = ""):
        if not self.position:
            return
        exit_price = bar.close * (1 - self.SLIPPAGE)
        shares = max(10, int(self.capital * 0.01 / self.position.entry_price))
        gross_pnl = (exit_price - self.position.entry_price) * shares
        commission = self._estimated_order_cost(self.position.entry_price, shares) \
            + self._estimated_order_cost(exit_price, shares)
        pnl = gross_pnl - commission
        notional = self.position.entry_price * shares
        pnl_pct = pnl / notional if notional else 0.0

        self.position.exit_time = bar.time
        self.position.exit_price = exit_price
        self.position.gross_pnl = gross_pnl
        self.position.commission = commission
        self.position.pnl = pnl
        self.position.pnl_pct = pnl_pct

        self.capital += pnl
        self.records.append(self.position)
        self.position = None

    def _estimated_order_cost(self, price: float, shares: int) -> float:
        """Approximate IBKR Pro Tiered costs including the per-order minimum."""
        notional = max(0.0, price * shares)
        broker_commission = max(
            self.min_commission_per_order,
            shares * self.commission_per_share,
        )
        broker_commission = min(broker_commission, notional * 0.01)
        return broker_commission + notional * self.third_party_fee_rate

    def _check_exit(self, bar: BarData):
        if not self.position:
            return
        if bar.low <= self.position.stop_loss:
            stop_bar = BarData(bar.time, self.position.stop_loss, self.position.stop_loss, self.position.stop_loss, self.position.stop_loss, bar.volume)
            self._exit(stop_bar, "stop_loss")
        elif bar.high >= self.position.take_profit:
            tp_bar = BarData(bar.time, self.position.take_profit, self.position.take_profit, self.position.take_profit, self.position.take_profit, bar.volume)
            self._exit(tp_bar, "take_profit")

    def _compute_result(self, symbol: str) -> BacktestResult:
        result = BacktestResult(symbol=symbol)
        result.trades = self.records
        result.total_trades = len(self.records)

        if result.total_trades == 0:
            return result

        wins_list = [t for t in self.records if t.pnl > 0]
        losses_list = [t for t in self.records if t.pnl <= 0]
        result.wins = len(wins_list)
        result.losses = len(losses_list)
        result.win_rate = result.wins / result.total_trades

        result.total_pnl = sum(t.pnl for t in self.records)
        result.total_pnl_pct = result.total_pnl / self.initial_capital
        result.avg_win = sum(t.pnl for t in wins_list) / len(wins_list) if wins_list else 0
        result.avg_loss = sum(t.pnl for t in losses_list) / len(losses_list) if losses_list else 0

        total_loss = abs(sum(t.pnl for t in losses_list))
        result.profit_factor = sum(t.pnl for t in wins_list) / total_loss if total_loss > 0 else 0

        # 最大回撤：逐日累积 PnL 曲线
        if result.total_trades > 0:
            cum_pnl = np.cumsum([t.pnl for t in self.records])
            peak = np.maximum.accumulate(cum_pnl)
            drawdown = peak - cum_pnl
            result.max_drawdown = float(drawdown.max())

        # 夏普比率：按交易记录的 pnl_pct 近似日收益
        if len(self.records) >= 2:
            pnl_pcts = np.array([t.pnl_pct for t in self.records])
            if pnl_pcts.std() > 0:
                result.sharpe_ratio = float(pnl_pcts.mean() / pnl_pcts.std() * np.sqrt(252 / 78))

        return result


# ─── CLI 入口 ───
if __name__ == "__main__":
    import sys
    symbols = sys.argv[1:] if len(sys.argv) > 1 else ["AAPL"]
    bt = Backtester(initial_capital=100000)

    for sym in symbols:
        print(f"\n回测 {sym} (30 天)...")
        result = bt.run_symbol(sym, days=30)
        print(result.summary())
