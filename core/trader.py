"""
交易执行 + 风控 v2.1

修复：
1. Bracket Order 正确关联 parentId（OCO 生效）
2. _on_fill 区分入场成交 vs 止损止盈成交
3. 移除重复 bracket 挂单
4. _record_exit 真正写入经验库
5. daily_start_balance 提前初始化
6. 防止同一品种重复开仓
"""

import time
import logging
import threading
from datetime import datetime, time as dtime
from dataclasses import dataclass, field
from typing import Optional, Dict, List

import math
import numpy as np
from ib_insync import IB, Stock, MarketOrder, LimitOrder, StopOrder, Order, Trade

logger = logging.getLogger("midas")


def validate_account_mode(account: str, paper_only: bool = True) -> None:
    """Fail closed when a paper-only deployment is connected to a live account."""
    if not account:
        raise ValueError("IB 未返回可用账户")
    if paper_only and not account.upper().startswith("D"):
        raise ValueError(f"拒绝连接非模拟账户: {account}")


@dataclass
class Position:
    symbol: str
    direction: str     # "long" / "short"
    entry_price: float
    entry_time: datetime
    entry_size: int
    stop_loss: float
    take_profit: float
    trade_obj: Optional[Trade] = None
    bracket: Optional[dict] = None  # {"parent_id": int, "stop_id": int, "tp_id": int}
    reason: str = ""
    current_price: float = 0.0
    atr_value: float = 0.0
    trailing_activated: bool = False
    state: str = "PENDING_ENTRY"


class DayTrader:
    """日内交易执行器 v2.1"""

    EXPECTED_PREHEAT_SYMBOLS = 10   # 预热期间需要的品种数量
    PREHEAT_MIN_MINS = 2            # 预热最少分钟数

    SECTOR_MAP = {
        "AAPL": "Tech", "MSFT": "Tech", "GOOGL": "Tech", "META": "Tech",
        "AMZN": "Tech", "NVDA": "Tech", "AMD": "Tech", "CRM": "Tech", "NFLX": "Tech",
        "JPM": "Finance", "V": "Finance",
        "WMT": "Consumer", "COST": "Consumer", "DIS": "Consumer",
        "LLY": "Healthcare", "UNH": "Healthcare",
        "XOM": "Energy",
        "CAT": "Industrial", "BA": "Industrial",
    }
    MAX_PER_SECTOR = 2

    def __init__(self, ib: IB, account: str, signals, config: dict, notifier=None):
        self.ib = ib
        self.account = account
        self.signals = signals
        self.config = config
        self.notifier = notifier  # synchronous dispatcher: notifier(message: str)

        # 风控参数 (支持平铺或嵌套在 risk 下)
        risk_conf = config.get("risk", config)
        self.max_position_pct = risk_conf.get("max_position_pct", 0.01)
        self.max_daily_loss_pct = risk_conf.get("max_daily_loss_pct", 0.03)
        self.max_concurrent = risk_conf.get("max_concurrent_positions", 3)
        self.force_exit_time = dtime(15, 50)

        # 状态
        self.paused = True
        self.open_trades: Dict[str, Position] = {}
        self.daily_pnl = 0.0
        self.daily_start_balance = 0.0
        self._preheated = False
        self._preheat_data_count = 0
        self.experience = None  # ExperienceDB（外部注入）

        # 事件回调注册
        self.ib.orderStatusEvent += self._on_order_status
        self.ib.positionEvent += self._on_position_update

    # ─── 预热 ───
    def preheat(self, timeout: int = 180, should_stop=None) -> bool:
        """
        启动预热：等待 IB 数据链路稳定 + 至少 N 个品种有数据
        timeout: 最长等待秒数
        """
        if self._preheated:
            return True

        ticker_list = self.signals.get_watched_symbols()
        if not ticker_list:
            return False

        start = time.time()

        # 订阅市场数据
        contracts = []
        for sym in ticker_list:
            c = Stock(sym, "SMART", "USD")
            contracts.append(c)
            try:
                self.ib.reqMktData(c, "", False, False)
            except Exception:
                pass

        # 等数据就绪
        while time.time() - start < timeout:
            if should_stop and should_stop():
                logger.info("交易组件预热收到停止请求")
                return False
            ready = 0
            for c in contracts:
                try:
                    ticker = self.ib.ticker(c)
                    if ticker and ticker.last > 0:
                        ready += 1
                except Exception:
                    pass

            if ready >= self.EXPECTED_PREHEAT_SYMBOLS \
               and (time.time() - start) >= self.PREHEAT_MIN_MINS * 60:
                self._preheated = True
                return True

            time.sleep(5)

        return False

    # ─── 事件回调 ───
    def _on_order_status(self, trade: Trade):
        """订单状态变化回调"""
        if not trade.order:
            return

        status = trade.orderStatus.status
        symbol = trade.contract.symbol if trade.contract else "?"

        if status == "Filled":
            self._on_fill(trade)
        elif status in ("Cancelled", "Inactive"):
            if symbol in self.open_trades:
                pos = self.open_trades[symbol]
                # 如果取消的是入场父订单，必须清理内存，否则造成假持仓
                if pos.bracket and trade.order.orderId == pos.bracket.get("parent_id"):
                    logger.info(f"入场订单 {trade.order.orderId} 被取消 ({symbol})，从活跃持仓移除")
                    del self.open_trades[symbol]
                else:
                    logger.info(f"订单 {trade.order.orderId} 状态: {status} ({symbol})")

    def _on_fill(self, trade: Trade):
        """
        成交回调 - 区分入场成交 vs 平仓成交

        逻辑：
        - 如果成交订单的 orderId 等于 bracket 中的 parent_id → 入场成交
        - 否则（stop_id 或 tp_id）→ 平仓成交，计算 PnL
        """
        symbol = trade.contract.symbol if trade.contract else None
        if not symbol or symbol not in self.open_trades:
            return

        pos = self.open_trades[symbol]
        order_id = trade.order.orderId
        avg_price = trade.orderStatus.avgFillPrice
        filled = trade.orderStatus.filled

        if not pos.bracket:
            return

        # ── 入场成交（父订单）──
        if order_id == pos.bracket.get("parent_id"):
            pos.entry_price = avg_price
            pos.current_price = avg_price
            logger.info(
                f"[入场成交] {symbol} {pos.direction.upper()} @ {avg_price:.2f} | "
                f"{pos.entry_size} 股"
            )
            # 对于市价单入场，这里往往与信号触发相差极小，如果上面 execute_signal 已经发了，
            # 这里可以选择不再发送重复通知，或者发一个简略版的确认。
            # 为了减少打扰，我们将 execute_signal 中的开仓通知移到这里（入场真正成交时发送）
            return

        # ── 平仓成交（止损或止盈子订单）──
        if pos.direction == "long":
            pnl = (avg_price - pos.entry_price) * filled
        else:
            pnl = (pos.entry_price - avg_price) * filled

        pnl_flag = "TP" if pnl > 0 else "SL"
        self.daily_pnl += pnl

        # 记录到经验库
        self._record_exit(pos, avg_price, pnl)

        # 从活跃持仓中移除
        del self.open_trades[symbol]

        # IB bracket 的 parentId 关联会自动取消对手腿，无需手动取消

        logger.info(
            f"[{pnl_flag}] {symbol} 平仓 @ {avg_price:.2f} | "
            f"PnL ${pnl:+.2f} | 日内 ${self.daily_pnl:+.2f}"
        )
        
        emoji = "🟩" if pnl > 0 else "🟥"
        self._notify(
            f"🔔 [交易通知]\n"
            f"━━━━━━━━━━━━━━\n"
            f"[平仓 - {pnl_flag}触发] {symbol} {pos.direction.upper()}\n"
            f"平仓价格：${avg_price:.2f}\n"
            f"盈亏金额：{pnl:+.2f} {emoji}\n"
            f"日内累计：{self.daily_pnl:+.2f}\n"
            f"━━━━━━━━━━━━━━\n"
            f"机器人状态：持续监控中 🚀"
        )

    def _on_position_update(self, position):
        """持仓更新回调"""
        # 可用于校验本地 open_trades 与 IB 端一致性
        pass

    # ─── 开仓 ───
    def execute_signal(self, symbol: str, direction: str, reason: str = "") -> str:
        """执行交易信号"""
        if self.paused:
            return "交易暂停中，忽略信号"

        # 防止同一品种重复开仓
        if symbol in self.open_trades:
            return f"{symbol} 已有持仓，忽略重复信号"

        if len(self.open_trades) >= self.max_concurrent:
            return f"已达最大持仓 {self.max_concurrent}，忽略 {direction} {symbol}"

        # 确保日起始余额已初始化
        if self.daily_start_balance <= 0:
            self.daily_start_balance = self._get_balance()

        # 检查日损上限
        if self.daily_start_balance > 0 and \
           self.daily_pnl <= -self.max_daily_loss_pct * self.daily_start_balance:
            return "日内亏损已达上限，停止交易"

        # 计算仓位
        balance = self._get_balance()
        if balance <= 0:
            self.paused = True
            logger.critical("无法读取账户净值，已暂停交易并拒绝开仓")
            return "无法获取账户余额，拒接开仓保护"
        risk_amount = balance * self.max_position_pct

        ticker = self.ib.ticker(Stock(symbol, "SMART", "USD"))
        price = 0.0
        if ticker:
            try:
                mp = ticker.marketPrice()
                if mp and not math.isnan(mp) and mp > 0:
                    price = mp
            except Exception:
                pass
            if price <= 0 and ticker.last and ticker.last > 0:
                price = ticker.last
        if price <= 0:
            bars = self.signals._get_bars(symbol, 1)
            if bars:
                price = bars[-1].close
        if price <= 0:
            return f"{symbol} 无有效价格"

        size = max(1, int(risk_amount / price))

        # 板块去重检查
        sector = self.SECTOR_MAP.get(symbol, "Other")
        sector_count = sum(1 for s in self.open_trades
                          if self.SECTOR_MAP.get(s, "Other") == sector)
        if sector_count >= self.MAX_PER_SECTOR:
            return f"{sector} 板块已持有 {sector_count} 只，忽略 {symbol}"

        contract = Stock(symbol, "SMART", "USD")

        # 计算动态 ATR
        atr = 0.0
        try:
            bars = self.signals._get_bars(symbol, 20)
            if len(bars) > 0:
                highs = np.array([b.high for b in bars])
                lows = np.array([b.low for b in bars])
                closes = np.array([b.close for b in bars])
                tr = np.maximum.reduce([highs[1:] - lows[1:], np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1])])
                atr = tr[-14:].mean() if len(tr) >= 14 else tr.mean()
        except Exception as e:
            logger.warning(f"无法计算 {symbol} ATR, 降级使用默认比例: {e}")

        if atr > 0:
            sl_dist = atr * 2.0
            tp_dist = atr * 4.0
        else:
            sl_dist = price * 0.005
            tp_dist = price * 0.010

        # 计算止损止盈价格
        if direction == "long":
            sl_price = round(price - sl_dist, 2)
            tp_price = round(price + tp_dist, 2)
            entry_action = "BUY"
            exit_action = "SELL"
        else:
            sl_price = round(price + sl_dist, 2)
            tp_price = round(price - tp_dist, 2)
            entry_action = "SELL"
            exit_action = "BUY"

        # ── 构建 Bracket Order ──
        # 1. 父订单：限价入场 (IOC - 立即成交否则取消)
        # Buy limits may cross slightly above the quote; sell-short limits must
        # cross in the opposite direction or they will not execute at all.
        limit_price = round(price * (1.0005 if direction == "long" else 0.9995), 2)
        parent_order = LimitOrder(entry_action, size, limit_price, account=self.account)
        parent_order.tif = "IOC"
        parent_order.transmit = False  # 等子订单一起发送

        # 先发父订单以获取 orderId
        parent_trade = self.ib.placeOrder(contract, parent_order)

        # 2. 止损单（关联父订单 parentId）
        stop_order = StopOrder(exit_action, size, sl_price, account=self.account)
        stop_order.parentId = parent_order.orderId
        stop_order.transmit = False

        # 3. 止盈单（关联父订单 parentId，transmit=True 触发整组发送）
        tp_order = LimitOrder(exit_action, size, tp_price, account=self.account)
        tp_order.parentId = parent_order.orderId
        tp_order.transmit = True

        stop_trade = self.ib.placeOrder(contract, stop_order)
        tp_trade = self.ib.placeOrder(contract, tp_order)

        # 记录持仓
        pos = Position(
            symbol=symbol,
            direction=direction,
            entry_price=price,
            entry_time=datetime.now(),
            entry_size=size,
            stop_loss=sl_price,
            take_profit=tp_price,
            trade_obj=parent_trade,
            bracket={
                "parent_id": parent_order.orderId,
                "stop_id": stop_order.orderId,
                "tp_id": tp_order.orderId,
            },
            reason=reason,
            current_price=price,
            state="PENDING_ENTRY",
        )
        self.open_trades[symbol] = pos
        pos.atr_value = atr

        result = (
            f"已开 {direction} {symbol} | "
            f"入场价 {price:.2f} | 止损 {sl_price:.2f} | 止盈 {tp_price:.2f} | "
            f"仓位 {size} 股"
        )

        self._notify(
            f"🔔 [交易通知]\n"
            f"━━━━━━━━━━━━━━\n"
            f"[开仓] {symbol} {direction.upper()}\n"
            f"入场价格：${price:.2f}\n"
            f"止损价格：${sl_price:.2f} (SL)\n"
            f"止盈价格：${tp_price:.2f} (TP)\n"
            f"仓位大小：{size} 股\n"
            f"━━━━━━━━━━━━━━\n"
            f"机器人状态：持续监控中 🚀"
        )

        return result

    def _cancel_bracket_legs(self, pos: Position):
        """取消 bracket 未成交腿"""
        if not pos.bracket:
            return
        for key in ("stop_id", "tp_id"):
            order_id = pos.bracket.get(key)
            if order_id and order_id > 0:
                try:
                    for t in self.ib.openTrades():
                        if t.order.orderId == order_id:
                            self.ib.cancelOrder(t.order)
                            break
                except Exception:
                    pass

    # ─── 平仓 ───
    def exit_trade(self, pos: Position, reason: str = "") -> str:
        """发出手动平仓单，等待 IB 确认后由 _on_fill 完成清算"""
        if pos.state == "PENDING_EXIT":
            return f"{pos.symbol} 平仓单已在等待成交确认"

        contract = Stock(pos.symbol, "SMART", "USD")
        action = "SELL" if pos.direction == "long" else "BUY"

        order = MarketOrder(action, pos.entry_size, account=self.account)
        order.transmit = True

        # 先取消 bracket 的止损止盈腿
        self._cancel_bracket_legs(pos)

        # 发送平仓订单
        self.ib.placeOrder(contract, order)
        pos.state = "PENDING_EXIT"
        logger.info(f"已发出平仓请求 {pos.symbol} {pos.direction} | {reason}，等待成交...")
        return f"已发出平仓请求 {pos.symbol} {pos.direction} | {reason}，等待 IB 成交确认"

    def force_exit_all(self):
        """尾盘强平"""
        count = len(self.open_trades)
        for pos in list(self.open_trades.values()):
            self.exit_trade(pos, reason="尾盘强平 15:50")
        if count:
            self._notify(
                f"⚠️ [尾盘强平]\n"
                f"━━━━━━━━━━━━━━\n"
                f"执行时间：15:50\n"
                f"平仓笔数：{count} 笔\n"
                f"日内累计：{self.daily_pnl:+.2f}\n"
                f"━━━━━━━━━━━━━━\n"
                f"机器人状态：今日交易结束 🏁"
            )

    # ─── 工具方法 ───
    def _get_balance(self) -> float:
        try:
            vals = self.ib.accountSummary(self.account)
            for v in vals:
                if v.tag == "NetLiquidation":
                    return float(v.value)
        except Exception as e:
            logger.warning(f"获取账户余额失败: {e}")
        return 0.0  # 绝对不能默认 100000 兜底

    def _record_exit(self, pos: Position, exit_price: float, pnl: float):
        """记录平仓到经验库"""
        if not self.experience:
            return
        try:
            pnl_pct = round(pnl / (pos.entry_price * pos.entry_size) * 100, 2) \
                if pos.entry_price > 0 and pos.entry_size > 0 else 0
            self.experience.record_trade({
                "symbol": pos.symbol,
                "direction": pos.direction,
                "entry_time": pos.entry_time.isoformat(),
                "entry_price": pos.entry_price,
                "exit_time": datetime.now().isoformat(),
                "exit_price": exit_price,
                "pnl": round(pnl, 2),
                "pnl_pct": pnl_pct,
                "reason": pos.reason,
                "scene_vector": f"{pos.symbol} {pos.direction} entry={pos.entry_price:.2f} exit={exit_price:.2f} pnl={pnl:+.2f}",
            })
        except Exception as e:
            logger.warning(f"记录平仓失败: {e}")

    def check_daily_stop(self) -> bool:
        """检查是否需要日停"""
        if self.daily_start_balance <= 0:
            self.daily_start_balance = self._get_balance()
        if self.daily_start_balance > 0 and \
           self.daily_pnl <= -self.max_daily_loss_pct * self.daily_start_balance:
            self.paused = True
            self._notify(
                f"🚨 [风控熔断]\n"
                f"━━━━━━━━━━━━━━\n"
                f"日内亏损：{self.daily_pnl:+.2f}\n"
                f"熔断上限：{self.max_daily_loss_pct*100:.0f}%\n"
                f"━━━━━━━━━━━━━━\n"
                f"机器人状态：交易已强制暂停 ⏸️"
            )
            self.force_exit_all()
            return True
        return False

    @property
    def preheated(self) -> bool:
        return self._preheated

    def _notify(self, message: str):
        """发送 Telegram 通知（安全调用，notifier 未设置时静默跳过）"""
        if not self.notifier:
            return
        try:
            self.notifier(message)
        except Exception as exc:
            logger.warning("通知调度失败: %s", exc)

    # ─── 持仓同步 ───
    def sync_positions_from_ib(self):
        """启动时从 IB 同步真实持仓，防止重启后丢失状态"""
        try:
            positions = self.ib.positions()
            synced = 0
            for p in positions:
                sym = p.contract.symbol if p.contract else None
                if not sym or sym in self.open_trades:
                    continue
                if p.position == 0:
                    continue
                direction = "long" if p.position > 0 else "short"
                avg_cost = p.avgCost if p.avgCost else 0
                size = abs(int(p.position))

                # 计算 ATR 以设置合理的止损止盈
                atr = 0.0
                try:
                    bars = self.signals._get_bars(sym, 20)
                    if bars and len(bars) > 1:
                        import numpy as np
                        highs = np.array([b.high for b in bars])
                        lows = np.array([b.low for b in bars])
                        closes = np.array([b.close for b in bars])
                        tr = np.maximum.reduce([highs[1:] - lows[1:],
                                                np.abs(highs[1:] - closes[:-1]),
                                                np.abs(lows[1:] - closes[:-1])])
                        atr = tr[-14:].mean() if len(tr) >= 14 else tr.mean()
                except Exception:
                    pass

                if atr > 0:
                    sl = round(avg_cost - 2 * atr, 2) if direction == "long" else round(avg_cost + 2 * atr, 2)
                    tp = round(avg_cost + 4 * atr, 2) if direction == "long" else round(avg_cost - 4 * atr, 2)
                else:
                    sl = round(avg_cost * (0.995 if direction == "long" else 1.005), 2)
                    tp = round(avg_cost * (1.010 if direction == "long" else 0.990), 2)

                pos = Position(
                    symbol=sym,
                    direction=direction,
                    entry_price=avg_cost,
                    entry_time=datetime.now(),
                    entry_size=size,
                    stop_loss=sl,
                    take_profit=tp,
                    reason="从 IB 同步恢复",
                    current_price=avg_cost,
                    atr_value=atr,
                )
                self.open_trades[sym] = pos
                # A restart must never silently pretend that a reconstructed
                # position has broker-side protection.  Preserve any existing
                # stop/take-profit IDs when discoverable; otherwise halt new
                # entries until the operator verifies the account.
                open_orders = [t for t in self.ib.openTrades()
                               if t.contract and t.contract.symbol == sym and t.order]
                stop = next((t.order.orderId for t in open_orders
                             if getattr(t.order, "orderType", "") == "STP"), None)
                target = next((t.order.orderId for t in open_orders
                               if getattr(t.order, "orderType", "") == "LMT"), None)
                if stop:
                    pos.bracket = {"parent_id": 0, "stop_id": stop, "tp_id": target}
                else:
                    self.paused = True
                    logger.critical(
                        "恢复持仓 %s 时未发现 IB 端止损保护；已暂停新开仓，请人工核对后再恢复。", sym
                    )
                synced += 1
                logger.info(f"从 IB 同步恢复持仓: {sym} {direction} {size}股 @ {avg_cost:.2f} | SL={sl:.2f} TP={tp:.2f}")
            if synced:
                logger.info(f"共同步恢复 {synced} 笔持仓")
        except Exception as e:
            logger.warning(f"同步 IB 持仓失败: {e}")

    # ─── 移动止损 ───
    def update_trailing_stops(self):
        """盘中每5分钟调用一次，更新移动止损"""
        for sym, pos in list(self.open_trades.items()):
            if pos.direction != "long" or pos.atr_value <= 0:
                continue
            ticker = self.ib.ticker(Stock(sym, "SMART", "USD"))
            current = 0.0
            if ticker:
                try:
                    mp = ticker.marketPrice()
                    if mp and not math.isnan(mp) and mp > 0:
                        current = mp
                except Exception:
                    pass
                if current <= 0 and ticker.last and ticker.last > 0:
                    current = ticker.last
            if current <= 0:
                continue

            pos.current_price = current
            unrealized = current - pos.entry_price

            # 浮盈 >= 3*ATR → 止损上移到 +1*ATR
            if unrealized >= 3 * pos.atr_value:
                new_sl = round(pos.entry_price + pos.atr_value, 2)
                if new_sl > pos.stop_loss:
                    self._modify_stop(pos, new_sl)
                    pos.trailing_activated = True
                    logger.info(f"[移动止损] {sym} 浮盈 {unrealized:.2f} >= 3*ATR, 止损上移至 +1ATR {new_sl:.2f}")
                    self._notify(
                        f"🔒 [移动止损]\n"
                        f"━━━━━━━━━━━━━━\n"
                        f"{sym} 浮盈 ${unrealized:.2f}\n"
                        f"止损上移至 ${new_sl:.2f} (+1ATR)\n"
                        f"━━━━━━━━━━━━━━"
                    )
            # 浮盈 >= 2*ATR → 止损上移到入场价（保本）
            elif unrealized >= 2 * pos.atr_value and not pos.trailing_activated:
                new_sl = pos.entry_price
                if new_sl > pos.stop_loss:
                    self._modify_stop(pos, new_sl)
                    pos.trailing_activated = True
                    logger.info(f"[移动止损] {sym} 浮盈 {unrealized:.2f} >= 2*ATR, 止损上移至保本 {new_sl:.2f}")
                    self._notify(
                        f"🔒 [移动止损]\n"
                        f"━━━━━━━━━━━━━━\n"
                        f"{sym} 浮盈 ${unrealized:.2f}\n"
                        f"止损上移至保本 ${new_sl:.2f}\n"
                        f"━━━━━━━━━━━━━━"
                    )

    def _modify_stop(self, pos: Position, new_sl: float):
        """修改现有止损单价格"""
        if not pos.bracket:
            return
        stop_id = pos.bracket.get("stop_id")
        if not stop_id:
            return
        try:
            for t in self.ib.openTrades():
                if t.order.orderId == stop_id:
                    self.ib.cancelOrder(t.order)
                    break
            # 重新挂止损单
            contract = Stock(pos.symbol, "SMART", "USD")
            exit_action = "SELL" if pos.direction == "long" else "BUY"
            new_stop = StopOrder(exit_action, pos.entry_size, new_sl, account=self.account)
            new_stop.parentId = pos.bracket.get("parent_id", 0)
            new_stop.transmit = True
            trade = self.ib.placeOrder(contract, new_stop)
            pos.bracket["stop_id"] = new_stop.orderId
            pos.stop_loss = new_sl
        except Exception as e:
            logger.warning(f"修改止损失败 {pos.symbol}: {e}")
