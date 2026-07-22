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
import asyncio
import logging
import threading
from datetime import datetime, time as dtime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Optional, Dict, List

import math
import numpy as np
from ib_insync import IB, Stock, MarketOrder, LimitOrder, StopOrder, Order, Trade

from core.account import get_net_liquidation
from core.safety import RuntimeSafety

logger = logging.getLogger("midas")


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
    protection_alerted: bool = False
    entry_notified: bool = False
    entry_commission: float = 0.0
    entry_commission_complete: bool = False
    exit_order_id: int = 0
    stop_distance: float = 0.0
    take_profit_distance: float = 0.0
    entry_counted: bool = False


@dataclass
class PendingExit:
    position: Position
    order_id: int
    exit_price: float
    shares: float
    gross_pnl: float
    trade: Trade
    created_at: float = field(default_factory=time.monotonic)


class DayTrader:
    """日内交易执行器 v2.1"""

    EXPECTED_PREHEAT_SYMBOLS = 10   # 预热期间需要的品种数量
    PREHEAT_MIN_SECONDS = 5         # 至少观察一个行情刷新周期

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

    def __init__(
        self,
        ib: IB,
        account: str,
        signals,
        config: dict,
        notifier=None,
        runtime: Optional[RuntimeSafety] = None,
        authorization_revoker=None,
        session_state_updater=None,
    ):
        self.ib = ib
        self.account = account
        self.signals = signals
        self.config = config
        self.notifier = notifier  # synchronous dispatcher: notifier(message: str)
        self.runtime = runtime
        self.authorization_revoker = authorization_revoker
        self.session_state_updater = session_state_updater
        self.live_mode = bool(runtime and runtime.is_live)
        self.readonly = bool(runtime and runtime.readonly)

        # 风控参数 (支持平铺或嵌套在 risk 下)
        risk_conf = config.get("risk", config)
        self.max_position_pct = risk_conf.get("max_position_pct", 0.01)
        self.max_daily_loss_pct = risk_conf.get("max_daily_loss_pct", 0.03)
        self.max_concurrent = risk_conf.get("max_concurrent_positions", 3)
        self.max_order_notional = float(risk_conf.get("max_order_notional_usd", 0) or 0)
        self.max_total_exposure = float(risk_conf.get("max_total_exposure_usd", 0) or 0)
        self.max_daily_loss_usd = float(risk_conf.get("max_daily_loss_usd", 0) or 0)
        self.max_daily_orders = int(risk_conf.get("max_daily_order_count", 0) or 0)
        self.max_symbol_entries = int(
            risk_conf.get("max_entries_per_symbol_per_day", 0) or 0
        )
        self.stop_reentry_cooldown_minutes = max(
            0, int(risk_conf.get("stop_reentry_cooldown_minutes", 0) or 0)
        )
        self.stop_loss_pct = float(risk_conf.get("stop_loss_pct", 0.005))
        self.take_profit_pct = float(risk_conf.get("take_profit_pct", 0.010))
        execution_conf = config.get("execution", {})
        self.rth_only = bool(config.get("data", {}).get("rth_only", True))
        self.max_quote_age_seconds = float(execution_conf.get("max_quote_age_seconds", 15))
        self.max_spread_pct = float(execution_conf.get("max_spread_pct", 0.003))
        schedule_conf = config.get("schedule", {})
        try:
            entry_hour, entry_minute = map(
                int, str(schedule_conf.get("entry_start", "9:35")).split(":", 1)
            )
            self.entry_start = dtime(entry_hour, entry_minute)
        except (TypeError, ValueError):
            self.entry_start = dtime(9, 35)
        self.force_exit_minutes_before_close = max(
            1, int(schedule_conf.get("force_exit_minutes_before_close", 10))
        )

        # 状态
        self.paused = True
        self.open_trades: Dict[str, Position] = {}
        self.daily_pnl = 0.0
        self.daily_start_balance = 0.0
        self.daily_order_count = 0
        self.daily_symbol_entries: Dict[str, int] = {}
        self.symbol_cooldown_until: Dict[str, datetime] = {}
        self._preheated = False
        self._preheat_data_count = 0
        self._order_commissions: Dict[int, float] = {}
        self._seen_commission_exec_ids = set()
        self._pending_exits: Dict[int, PendingExit] = {}
        self._pending_protection_rechecks = set()
        self.experience = None  # ExperienceDB（外部注入）

        # 事件回调注册
        self.ib.orderStatusEvent += self._on_order_status
        self.ib.positionEvent += self._on_position_update
        self.ib.commissionReportEvent += self._on_commission_report

    def _pause_for_safety(self, reason: str) -> None:
        self.paused = True
        if self.authorization_revoker:
            try:
                self.authorization_revoker(reason)
            except Exception as exc:
                logger.error("撤销持久交易授权失败: %s", exc)

    def _sync_session_state(self) -> None:
        if self.session_state_updater:
            try:
                self.session_state_updater(
                    self.daily_start_balance,
                    self.daily_order_count,
                    dict(self.daily_symbol_entries),
                    {
                        symbol: value.astimezone(timezone.utc).isoformat()
                        for symbol, value in self.symbol_cooldown_until.items()
                    },
                )
            except Exception as exc:
                self.paused = True
                logger.critical("持久化交易会话状态失败，已暂停新开仓: %s", exc)
                self._notify(
                    "🚨 [交易授权存储异常]\n"
                    "无法保存当前交易授权/日内计数，系统已暂停新开仓。\n"
                    "请检查服务器磁盘和 data 目录权限后重新启动交易。"
                )
                if self.authorization_revoker:
                    try:
                        self.authorization_revoker("session_state_persist_failed")
                    except Exception as revoke_exc:
                        logger.critical("撤销异常交易授权失败: %s", revoke_exc)

    # ─── 预热 ───
    def _start_preheat_subscriptions(self) -> list:
        contracts = []
        for sym in self.signals.get_watched_symbols():
            contract = Stock(sym, "SMART", "USD")
            contracts.append(contract)
            try:
                self.ib.reqMktData(contract, "", False, False)
            except Exception as exc:
                logger.warning("订阅 %s 预热行情失败: %s", sym, exc)
        return contracts

    def _uses_external_quotes(self) -> bool:
        return bool(getattr(self.signals, "uses_external_realtime_quotes", False))

    def _preheat_external_quotes(self) -> bool:
        symbols = self.signals.get_watched_symbols()
        try:
            quotes = self.signals.latest_quotes(symbols)
        except Exception as exc:
            logger.warning("外部实时行情预热失败: %s", exc)
            self._preheat_data_count = 0
            return False
        self._preheat_data_count = sum(
            1
            for quote in quotes.values()
            if self._positive_number(getattr(quote, "bid", 0))
            and self._positive_number(getattr(quote, "ask", 0))
        )
        required = min(self.EXPECTED_PREHEAT_SYMBOLS, len(symbols))
        self._preheated = required > 0 and self._preheat_data_count >= required
        return self._preheated

    def _preheat_ready_count_for(self, contracts: list) -> int:
        ready = 0
        for contract in contracts:
            try:
                ticker = self.ib.ticker(contract)
                values = (
                    getattr(ticker, "last", 0),
                    getattr(ticker, "bid", 0),
                    getattr(ticker, "ask", 0),
                    getattr(ticker, "close", 0),
                ) if ticker else ()
                if any(self._positive_number(value) for value in values):
                    ready += 1
            except Exception:
                pass
        self._preheat_data_count = ready
        return ready

    def preheat(self, timeout: int = 180, should_stop=None) -> bool:
        """
        启动预热：等待 IB 数据链路稳定 + 至少 N 个品种有数据
        timeout: 最长等待秒数
        """
        if self._preheated:
            return True
        if should_stop and should_stop():
            return False
        if self._uses_external_quotes():
            return self._preheat_external_quotes()

        contracts = self._start_preheat_subscriptions()
        if not contracts:
            return False
        start = time.monotonic()

        # 等数据就绪
        while time.monotonic() - start < timeout:
            if should_stop and should_stop():
                logger.info("交易组件预热收到停止请求")
                return False
            ready = self._preheat_ready_count_for(contracts)

            if ready >= self.EXPECTED_PREHEAT_SYMBOLS \
               and (time.monotonic() - start) >= self.PREHEAT_MIN_SECONDS:
                self._preheated = True
                return True

            time.sleep(5)

        return False

    async def preheat_async(self, timeout: int = 25, should_stop=None) -> bool:
        """Preheat on the IB asyncio loop; ib_insync subscriptions are not thread-safe."""
        if self._preheated:
            return True
        if should_stop and should_stop():
            return False
        if self._uses_external_quotes():
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(self._preheat_external_quotes),
                    timeout=max(1, timeout),
                )
            except asyncio.TimeoutError:
                logger.warning("外部实时行情预热超时")
                return False
        contracts = self._start_preheat_subscriptions()
        if not contracts:
            return False
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if should_stop and should_stop():
                logger.info("交易组件异步预热收到停止请求")
                return False
            ready = self._preheat_ready_count_for(contracts)
            if ready >= self.EXPECTED_PREHEAT_SYMBOLS \
               and (time.monotonic() - start) >= self.PREHEAT_MIN_SECONDS:
                self._preheated = True
                return True
            await asyncio.sleep(1)
        return False

    # ─── 事件回调 ───
    def _on_order_status(self, trade: Trade):
        """订单状态变化回调"""
        if not trade.order:
            return

        status = trade.orderStatus.status
        symbol = trade.contract.symbol if trade.contract else "?"

        pos = self.open_trades.get(symbol)
        if pos and pos.bracket and trade.order.orderId == pos.bracket.get("parent_id"):
            requested = float(getattr(trade.order, "totalQuantity", pos.entry_size) or pos.entry_size)
            filled = float(getattr(trade.orderStatus, "filled", 0) or 0)
            if 0 < filled < requested and not pos.protection_alerted:
                pos.protection_alerted = True
                self._pause_for_safety("entry_partial_fill")
                self._notify(
                    f"🚨 [部分成交保护]\n{symbol} 入场仅成交 {filled:g}/{requested:g} 股。\n"
                    "已暂停新开仓，请立即核对 IBKR 子订单数量。"
                )

        if status == "Filled":
            self._on_fill(trade)
        elif status in ("Cancelled", "Inactive"):
            if symbol in self.open_trades:
                pos = self.open_trades[symbol]
                # 如果取消的是入场父订单，必须清理内存，否则造成假持仓
                if pos.bracket and trade.order.orderId == pos.bracket.get("parent_id"):
                    filled = float(getattr(trade.orderStatus, "filled", 0) or 0)
                    if filled > 0:
                        pos.entry_size = int(filled)
                        pos.entry_price = float(
                            getattr(trade.orderStatus, "avgFillPrice", pos.entry_price)
                            or pos.entry_price
                        )
                        pos.state = "ACTIVE"
                        self._pause_for_safety("entry_partial_cancel")
                        logger.critical("入场订单部分成交后取消: %s %s股", symbol, filled)
                        if self._reconcile_protective_quantities(pos):
                            self._rebase_protective_orders(pos, pos.entry_price)
                        self._mark_entry_counted(pos)
                    else:
                        logger.info(f"入场订单 {trade.order.orderId} 被取消 ({symbol})，从活跃持仓移除")
                        del self.open_trades[symbol]
                        self._notify(f"⚪ [入场未成交]\n{symbol} IOC 入场订单已取消，未产生持仓。")
                elif pos.state == "PENDING_EXIT" and trade.order.orderId == pos.exit_order_id:
                    pos.state = "ACTIVE"
                    pos.exit_order_id = 0
                    self._pause_for_safety("exit_order_failed")
                    logger.critical("平仓订单 %s %s: %s，将由尾盘任务重试", symbol, trade.order.orderId, status)
                    self._notify(
                        f"🚨 [平仓失败]\n{symbol} 平仓订单状态：{status}\n"
                        "已暂停新开仓；若仍在交易时段，尾盘任务将在下一分钟重试。"
                    )
                else:
                    logger.info(f"订单 {trade.order.orderId} 状态: {status} ({symbol})")
                    if pos.state == "ACTIVE" and pos.bracket:
                        if trade.order.orderId == pos.bracket.get("stop_id"):
                            self._schedule_protection_recheck(
                                pos,
                                trade.order.orderId,
                                f"止损订单 {trade.order.orderId} 状态异常：{status}",
                            )
                        elif trade.order.orderId == pos.bracket.get("tp_id"):
                            logger.warning("%s 止盈订单 %s 状态异常：%s", symbol, trade.order.orderId, status)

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
            pos.entry_size = int(filled)
            pos.state = "ACTIVE"
            if not self._rebase_protective_orders(pos, avg_price):
                return
            self._mark_entry_counted(pos)
            if self._commission_reports_complete(trade):
                pos.entry_commission = self._order_commissions.get(order_id, 0.0)
                pos.entry_commission_complete = True
            logger.info(
                f"[入场成交] {symbol} {pos.direction.upper()} @ {avg_price:.2f} | "
                f"{pos.entry_size} 股"
            )
            if not pos.entry_notified:
                pos.entry_notified = True
                self._notify(
                    f"🔔 [开仓已成交]\n"
                    f"━━━━━━━━━━━━━━\n"
                    f"{symbol} {pos.direction.upper()}\n"
                    f"实际成交价：${avg_price:.2f}\n"
                    f"成交数量：{pos.entry_size} 股\n"
                    f"止损价格：${pos.stop_loss:.2f}\n"
                    f"止盈价格：${pos.take_profit:.2f}\n"
                    f"━━━━━━━━━━━━━━\n"
                    f"机器人状态：持续监控中 🚀"
                )
            return

        # ── 平仓成交（止损或止盈子订单）──
        if pos.direction == "long":
            pnl = (avg_price - pos.entry_price) * filled
        else:
            pnl = (pos.entry_price - avg_price) * filled

        # 经纪商的佣金报告通常晚于 Filled 状态到达。先移出活跃持仓，
        # 等 commissionReport 后再用净盈亏完成记录和通知。
        self._pending_exits[order_id] = PendingExit(
            position=pos,
            order_id=order_id,
            exit_price=avg_price,
            shares=filled,
            gross_pnl=pnl,
            trade=trade,
        )
        del self.open_trades[symbol]
        self._try_finalize_exit(order_id)

    def _on_commission_report(self, trade, fill, report):
        """Accumulate IBKR execution commissions and finalize net PnL once complete."""
        execution = getattr(fill, "execution", None)
        exec_id = getattr(execution, "execId", "") or getattr(report, "execId", "")
        if exec_id and exec_id in self._seen_commission_exec_ids:
            return

        try:
            commission = float(getattr(report, "commission", 0.0) or 0.0)
        except (TypeError, ValueError):
            logger.warning("IBKR 返回无法解析的佣金报告: %r", report)
            return
        if not math.isfinite(commission) or abs(commission) > 1_000_000:
            logger.warning("IBKR 返回非有限佣金: %r", commission)
            return

        order = getattr(trade, "order", None)
        order_id = int(
            getattr(execution, "orderId", 0)
            or getattr(order, "orderId", 0)
            or 0
        )
        if not order_id:
            logger.warning("佣金报告缺少 orderId，无法归集: %r", report)
            return
        if exec_id:
            self._seen_commission_exec_ids.add(exec_id)
        self._order_commissions[order_id] = (
            self._order_commissions.get(order_id, 0.0) + commission
        )

        for pos in self.open_trades.values():
            if (pos.bracket or {}).get("parent_id") == order_id:
                pos.entry_commission = self._order_commissions[order_id]
                pos.entry_commission_complete = self._commission_reports_complete(trade)
                break
        for pending in self._pending_exits.values():
            if (pending.position.bracket or {}).get("parent_id") == order_id:
                pending.position.entry_commission = self._order_commissions[order_id]
                pending.position.entry_commission_complete = self._commission_reports_complete(trade)

        if order_id in self._pending_exits:
            self._try_finalize_exit(order_id)

    def _commission_reports_complete(self, trade: Trade) -> bool:
        fills = list(getattr(trade, "fills", []) or [])
        if not fills:
            return False
        exec_ids = {
            getattr(getattr(fill, "execution", None), "execId", "")
            for fill in fills
        }
        exec_ids.discard("")
        return bool(exec_ids) and exec_ids.issubset(self._seen_commission_exec_ids)

    def _try_finalize_exit(self, order_id: int, force: bool = False) -> bool:
        pending = self._pending_exits.get(order_id)
        if not pending:
            return False
        exit_commission_complete = self._commission_reports_complete(pending.trade)
        entry_ready = pending.position.entry_commission_complete \
            or (pending.position.bracket or {}).get("parent_id", 0) == 0
        if not force and (not exit_commission_complete or not entry_ready):
            return False

        exit_commission = self._order_commissions.get(order_id, 0.0)
        total_commission = pending.position.entry_commission + exit_commission
        net_pnl = pending.gross_pnl - total_commission
        pos = pending.position
        bracket = pos.bracket or {}
        if order_id == bracket.get("tp_id"):
            exit_label = "TP"
        elif order_id == bracket.get("stop_id"):
            exit_label = "SL"
        else:
            exit_label = "手动/风控"
        if exit_label == "SL" and self.stop_reentry_cooldown_minutes > 0:
            self.symbol_cooldown_until[pos.symbol] = (
                datetime.now(timezone.utc)
                + timedelta(minutes=self.stop_reentry_cooldown_minutes)
            )
            self._sync_session_state()
        self.daily_pnl += net_pnl
        self._record_exit(
            pos,
            pending.exit_price,
            net_pnl,
            gross_pnl=pending.gross_pnl,
            commission=total_commission,
        )
        del self._pending_exits[order_id]

        logger.info(
            "[%s] %s 平仓 @ %.2f | 毛盈亏 $%+.2f | 佣金 $%.2f | 净盈亏 $%+.2f | 日内 $%+.2f",
            exit_label,
            pos.symbol,
            pending.exit_price,
            pending.gross_pnl,
            total_commission,
            net_pnl,
            self.daily_pnl,
        )
        emoji = "🟩" if net_pnl > 0 else "🟥"
        commission_incomplete = not exit_commission_complete or not entry_ready
        suffix = "（佣金报告超时，按已收到金额结算）" if force and commission_incomplete else ""
        self._notify(
            f"🔔 [交易通知]\n"
            f"━━━━━━━━━━━━━━\n"
            f"[平仓 - {exit_label}] {pos.symbol} {pos.direction.upper()}\n"
            f"平仓价格：${pending.exit_price:.2f}\n"
            f"毛盈亏：${pending.gross_pnl:+.2f}\n"
            f"实际佣金：${total_commission:.2f}{suffix}\n"
            f"净盈亏：${net_pnl:+.2f} {emoji}\n"
            f"本地日内净盈亏：${self.daily_pnl:+.2f}\n"
            f"━━━━━━━━━━━━━━\n"
            f"机器人状态：持续监控中 🚀"
        )
        return True

    def flush_pending_commissions(self, max_wait: float = 15.0, force: bool = False) -> int:
        """Finalize exits after a bounded commission-report wait; used by scans/shutdown."""
        finalized = 0
        now = time.monotonic()
        for order_id, pending in list(self._pending_exits.items()):
            expired = now - pending.created_at >= max_wait
            if self._try_finalize_exit(order_id, force=force or expired):
                finalized += 1
        return finalized

    def _on_position_update(self, position):
        """持仓更新回调"""
        # 可用于校验本地 open_trades 与 IB 端一致性
        pass

    # ─── 开仓 ───
    def enable_trading(self):
        """Release the daily pause only when runtime safety checks still hold."""
        if not self.ib.isConnected():
            self.paused = True
            return False, "IB Gateway 未连接"
        if self.readonly:
            self.paused = True
            return False, "API 当前为只读模式"
        if self.live_mode and (not self.runtime or not self.runtime.live_acknowledged):
            self.paused = True
            return False, "实盘人工确认锁未通过"
        if self._find_unprotected_positions():
            self.paused = True
            return False, "IBKR 存在未确认止损保护的持仓"
        if self.daily_start_balance <= 0:
            self.daily_start_balance = self._get_balance()
        if self.daily_start_balance <= 0:
            self.paused = True
            return False, "账户净值尚未同步"
        if self._daily_loss_reached(self.reconcile_daily_pnl()):
            self._pause_for_safety("daily_loss_limit")
            return False, "日内亏损已达上限"
        self.paused = False
        self._sync_session_state()
        return True, "日内交易已启动"

    def execute_signal(self, symbol: str, direction: str, reason: str = "") -> str:
        """执行交易信号"""
        if self.paused:
            return "交易暂停中，忽略信号"

        symbol = (symbol or "").strip().upper()
        if not symbol or direction not in {"long", "short"}:
            return "交易参数无效"
        if self.rth_only and not self.signals.is_market_hours():
            return "仅允许美股常规交易时段下单"
        if self.rth_only and hasattr(self.signals, "is_entry_window"):
            if not self.signals.is_entry_window(
                start=self.entry_start,
                minutes_before_close=self.force_exit_minutes_before_close,
            ):
                return "当前已超出策略开仓窗口，禁止新开仓"

        # 防止同一品种重复开仓
        if symbol in self.open_trades:
            return f"{symbol} 已有持仓，忽略重复信号"

        if len(self.open_trades) >= self.max_concurrent:
            return f"已达最大持仓 {self.max_concurrent}，忽略 {direction} {symbol}"

        conflict = self._broker_symbol_conflict(symbol)
        if conflict:
            self._pause_for_safety("broker_state_conflict")
            logger.critical("IBKR 状态冲突，已暂停交易: %s", conflict)
            return conflict

        # 确保日起始余额已初始化
        if self.daily_start_balance <= 0:
            self.daily_start_balance = self._get_balance()

        # 检查日损上限
        effective_pnl = self.reconcile_daily_pnl()
        if self._daily_loss_reached(effective_pnl):
            return "日内亏损已达上限，停止交易"

        if self.max_daily_orders and self.daily_order_count >= self.max_daily_orders:
            return f"今日已达最大开仓次数 {self.max_daily_orders}"

        symbol_entries = self.daily_symbol_entries.get(symbol, 0)
        if self.max_symbol_entries and symbol_entries >= self.max_symbol_entries:
            return f"{symbol} 今日已达最大开仓次数 {self.max_symbol_entries}"
        cooldown_until = self.symbol_cooldown_until.get(symbol)
        if cooldown_until:
            if cooldown_until.tzinfo is None:
                cooldown_until = cooldown_until.replace(tzinfo=timezone.utc)
            remaining = (cooldown_until - datetime.now(timezone.utc)).total_seconds()
            if remaining > 0:
                return (
                    f"{symbol} 止损后冷却中，约 "
                    f"{max(1, math.ceil(remaining / 60))} 分钟后可再次开仓"
                )
            self.symbol_cooldown_until.pop(symbol, None)

        # 计算仓位
        balance = self._get_balance()
        if balance <= 0:
            self._pause_for_safety("account_balance_unavailable")
            logger.critical("无法读取账户净值，已暂停交易并拒绝开仓")
            return "无法获取账户余额，拒接开仓保护"
        target_notional = balance * self.max_position_pct
        if self.max_order_notional > 0:
            target_notional = min(target_notional, self.max_order_notional)

        price, quote_error = self._execution_price(symbol, direction)
        if price <= 0 and not self.live_mode and not self._uses_external_quotes():
            bars = self.signals._get_bars(symbol, 1)
            if bars:
                price = bars[-1].close
        if price <= 0:
            if self.live_mode:
                self._pause_for_safety("execution_quote_unavailable")
            source = "外部实时" if self._uses_external_quotes() else "IBKR 实时"
            return f"{symbol} 无可用于下单的{source}报价: {quote_error}"

        size = int(target_notional / price)
        if size < 1:
            return f"{symbol} 股价高于单笔仓位上限 ${target_notional:.2f}，拒绝强制买入 1 股"
        order_notional = size * price
        exposure = self._broker_exposure_usd()
        if self.max_total_exposure > 0 and exposure + order_notional > self.max_total_exposure:
            return (
                f"总敞口将达到 ${exposure + order_notional:.2f}，"
                f"超过上限 ${self.max_total_exposure:.2f}"
            )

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
            sl_dist = price * self.stop_loss_pct
            tp_dist = price * self.take_profit_pct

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
        parent_order.orderRef = f"MIDAS-{int(time.time())}-{symbol}"
        if self.live_mode:
            parent_order.allOrNone = True
        parent_order.transmit = False  # 等子订单一起发送

        # 先发父订单以获取 orderId
        parent_trade = self.ib.placeOrder(contract, parent_order)

        # 2. 止损单（关联父订单 parentId）
        # External IEX and IBKR execution prices can briefly diverge.  Start with
        # a wide emergency stop so it cannot sit on the wrong side of an improved
        # fill; the parent Filled callback immediately moves it to the intended
        # risk distance around the actual average fill.
        bootstrap_sl = round(
            limit_price * (0.90 if direction == "long" else 1.10), 2
        )
        stop_order = StopOrder(exit_action, size, bootstrap_sl, account=self.account)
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
            entry_time=datetime.now(timezone.utc),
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
            stop_distance=sl_dist,
            take_profit_distance=tp_dist,
        )
        self.open_trades[symbol] = pos
        pos.atr_value = atr

        result = (
            f"已提交 {direction} {symbol} IOC 入场订单 | "
            f"参考价 {price:.2f} | 止损 {sl_price:.2f} | 止盈 {tp_price:.2f} | "
            f"仓位 {size} 股"
        )

        self._notify(
            f"🟡 [入场订单已提交]\n"
            f"━━━━━━━━━━━━━━\n"
            f"{symbol} {direction.upper()}（等待成交）\n"
            f"限价：${limit_price:.2f}\n"
            f"止损价格：${sl_price:.2f} (SL)\n"
            f"止盈价格：${tp_price:.2f} (TP)\n"
            f"仓位大小：{size} 股\n"
            f"━━━━━━━━━━━━━━\n"
            f"订单类型：IOC，未立即成交将自动取消"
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

    def _reconcile_protective_quantities(self, pos: Position) -> bool:
        """Resize existing bracket children after an IOC partial fill, or fail closed."""
        if not pos.bracket or pos.entry_size <= 0:
            return False
        try:
            trades = {
                int(t.order.orderId): t
                for t in self.ib.openTrades()
                if getattr(t, "order", None)
            }
            missing = []
            for key, label in (("stop_id", "止损"), ("tp_id", "止盈")):
                order_id = int(pos.bracket.get(key, 0) or 0)
                trade = trades.get(order_id)
                if not trade:
                    missing.append(label)
                    continue
                order = trade.order
                current_qty = int(float(getattr(order, "totalQuantity", 0) or 0))
                if current_qty != pos.entry_size:
                    order.totalQuantity = pos.entry_size
                    contract = getattr(trade, "contract", None) or Stock(pos.symbol, "SMART", "USD")
                    self.ib.placeOrder(contract, order)
                    logger.warning(
                        "%s 部分成交后将%s单数量由 %s 调整为 %s",
                        pos.symbol,
                        label,
                        current_qty,
                        pos.entry_size,
                    )
            if missing:
                raise RuntimeError(f"未发现有效{'/'.join(missing)}子订单")
            return True
        except Exception as exc:
            self._pause_for_safety("partial_fill_protection_failed")
            logger.critical("%s 部分成交保护单核对失败: %s", pos.symbol, exc)
            self._notify(
                f"🚨 [部分成交保护异常]\n{pos.symbol}: {exc}\n"
                "已暂停新开仓，请立即在 IBKR 核对实际持仓及保护单数量。"
            )
            return False

    def _mark_entry_counted(self, pos: Position) -> None:
        """Count actual entries once; rejected IOC attempts do not consume limits."""
        if pos.entry_counted:
            return
        pos.entry_counted = True
        self.daily_order_count += 1
        self.daily_symbol_entries[pos.symbol] = (
            self.daily_symbol_entries.get(pos.symbol, 0) + 1
        )
        self._sync_session_state()

    def _rebase_protective_orders(self, pos: Position, actual_entry: float) -> bool:
        """Move bracket children around the actual fill while preserving risk distance."""
        if not pos.bracket or actual_entry <= 0:
            self._halt_for_missing_protection(pos, "实际成交后缺少 bracket 信息")
            return False
        sl_distance = pos.stop_distance or abs(actual_entry - pos.stop_loss)
        tp_distance = pos.take_profit_distance or abs(pos.take_profit - actual_entry)
        if sl_distance <= 0 or tp_distance <= 0:
            self._halt_for_missing_protection(pos, "实际成交后保护距离无效")
            return False
        if pos.direction == "long":
            new_sl = round(actual_entry - sl_distance, 2)
            new_tp = round(actual_entry + tp_distance, 2)
            valid = new_sl < actual_entry < new_tp
        else:
            new_sl = round(actual_entry + sl_distance, 2)
            new_tp = round(actual_entry - tp_distance, 2)
            valid = new_tp < actual_entry < new_sl
        if not valid or min(new_sl, new_tp) <= 0:
            self._halt_for_missing_protection(pos, "按实际成交价重算出的保护价格无效")
            return False

        try:
            trades = {
                int(t.order.orderId): t
                for t in self.ib.openTrades()
                if getattr(t, "order", None)
            }
            updates = (
                (int(pos.bracket.get("stop_id", 0) or 0), "auxPrice", new_sl, "止损"),
                (int(pos.bracket.get("tp_id", 0) or 0), "lmtPrice", new_tp, "止盈"),
            )
            for order_id, attribute, value, label in updates:
                trade = trades.get(order_id)
                if not trade:
                    raise RuntimeError(f"IBKR 活动订单中找不到{label}单 {order_id}")
                order = trade.order
                old_value = getattr(order, attribute, None)
                old_quantity = getattr(order, "totalQuantity", pos.entry_size)
                setattr(order, attribute, value)
                order.totalQuantity = pos.entry_size
                order.transmit = True
                contract = getattr(trade, "contract", None) or Stock(pos.symbol, "SMART", "USD")
                try:
                    updated = self.ib.placeOrder(contract, order)
                except Exception:
                    setattr(order, attribute, old_value)
                    order.totalQuantity = old_quantity
                    raise
                status = getattr(getattr(updated, "orderStatus", None), "status", "")
                if status in {"Cancelled", "Inactive"}:
                    raise RuntimeError(f"IBKR 拒绝{label}单修改，状态 {status}")
            pos.stop_loss = new_sl
            pos.take_profit = new_tp
            logger.info(
                "%s 保护单已按实际成交价 %.2f 重定位：SL %.2f / TP %.2f",
                pos.symbol, actual_entry, new_sl, new_tp,
            )
            return True
        except Exception as exc:
            self._pause_for_safety("fill_price_protection_failed")
            logger.critical("%s 实际成交价保护单重定位失败: %s", pos.symbol, exc)
            self._notify(
                f"🚨 [成交后保护异常]\n{pos.symbol}: {exc}\n"
                "已暂停新开仓；请立即在 IBKR 核对止损和止盈价格。"
            )
            return False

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
        exit_trade = self.ib.placeOrder(contract, order)
        pos.exit_order_id = int(
            getattr(getattr(exit_trade, "order", None), "orderId", 0)
            or getattr(order, "orderId", 0)
            or 0
        )
        pos.state = "PENDING_EXIT"
        logger.info(f"已发出平仓请求 {pos.symbol} {pos.direction} | {reason}，等待成交...")
        return f"已发出平仓请求 {pos.symbol} {pos.direction} | {reason}，等待 IB 成交确认"

    def force_exit_all(self):
        """尾盘强平"""
        positions = [
            pos for pos in self.open_trades.values()
            if pos.state != "PENDING_EXIT"
        ]
        count = len(positions)
        for pos in positions:
            self.exit_trade(pos, reason="按交易所当日收盘时间执行尾盘强平")
        if count:
            self._notify(
                f"⚠️ [尾盘强平]\n"
                f"━━━━━━━━━━━━━━\n"
                f"执行时间：{self.signals.et_now().strftime('%H:%M')} ET\n"
                f"平仓笔数：{count} 笔\n"
                f"日内累计：{self.daily_pnl:+.2f}\n"
                f"━━━━━━━━━━━━━━\n"
                f"机器人状态：今日交易结束 🏁"
            )
        return count

    # ─── 工具方法 ───
    @staticmethod
    def _positive_number(value) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.0
        return number if math.isfinite(number) and number > 0 else 0.0

    def _execution_price(self, symbol: str, direction: str):
        """Return a validated quote suitable for sizing and a crossing IOC limit."""
        if self._uses_external_quotes():
            try:
                quote = self.signals.latest_quote(symbol)
            except Exception as exc:
                return 0.0, f"外部实时行情不可用: {exc}"

            bid = self._positive_number(getattr(quote, "bid", 0))
            ask = self._positive_number(getattr(quote, "ask", 0))
            if not bid or not ask or ask < bid:
                return 0.0, "外部行情缺少有效双边报价"
            midpoint = (bid + ask) / 2
            spread_pct = (ask - bid) / midpoint if midpoint else float("inf")
            if spread_pct > self.max_spread_pct:
                return 0.0, (
                    f"点差 {spread_pct * 100:.3f}% 超过上限 "
                    f"{self.max_spread_pct * 100:.3f}%"
                )
            quote_time = getattr(quote, "timestamp", None)
            if not isinstance(quote_time, datetime):
                return 0.0, "外部行情没有有效时间戳"
            if quote_time.tzinfo is None:
                quote_time = quote_time.replace(tzinfo=timezone.utc)
            age = (
                datetime.now(timezone.utc) - quote_time.astimezone(timezone.utc)
            ).total_seconds()
            if age < -5 or age > self.max_quote_age_seconds:
                return 0.0, f"外部行情已过期（{age:.1f} 秒）"
            return (ask if direction == "long" else bid), ""

        ticker = self.ib.ticker(Stock(symbol, "SMART", "USD"))
        if not ticker:
            try:
                self.ib.reqMktData(Stock(symbol, "SMART", "USD"), "", False, False)
            except Exception:
                pass
            return 0.0, "尚未收到 IBKR 行情"

        if self.live_mode:
            market_data_type = getattr(ticker, "marketDataType", None)
            if market_data_type != 1:
                return 0.0, f"行情类型不是实时数据（type={market_data_type}）"

            bid = self._positive_number(getattr(ticker, "bid", 0))
            ask = self._positive_number(getattr(ticker, "ask", 0))
            if not bid or not ask or ask < bid:
                return 0.0, "缺少有效双边报价"
            midpoint = (bid + ask) / 2
            spread_pct = (ask - bid) / midpoint if midpoint else float("inf")
            if spread_pct > self.max_spread_pct:
                return 0.0, (
                    f"点差 {spread_pct * 100:.3f}% 超过上限 "
                    f"{self.max_spread_pct * 100:.3f}%"
                )

            quote_time = getattr(ticker, "time", None)
            if not quote_time:
                return 0.0, "行情没有时间戳"
            if quote_time.tzinfo is None:
                quote_time = quote_time.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - quote_time.astimezone(timezone.utc)).total_seconds()
            if age < -5 or age > self.max_quote_age_seconds:
                return 0.0, f"行情已过期（{age:.1f} 秒）"
            return (ask if direction == "long" else bid), ""

        price = 0.0
        try:
            market = ticker.marketPrice()
            if market and not math.isnan(market) and market > 0:
                price = market
        except Exception:
            pass
        if price <= 0:
            price = self._positive_number(getattr(ticker, "last", 0))
        return price, "IBKR 模拟盘报价不可用"

    def _broker_symbol_conflict(self, symbol: str) -> str:
        """Prevent local state drift from creating duplicate broker exposure."""
        try:
            for position in self.ib.positions():
                account = getattr(position, "account", self.account)
                contract = getattr(position, "contract", None)
                if account == self.account and contract and contract.symbol == symbol \
                        and float(position.position) != 0:
                    return f"IBKR 已持有 {symbol}，本地状态不一致，拒绝重复开仓"
            for trade in self.ib.openTrades():
                contract = getattr(trade, "contract", None)
                order = getattr(trade, "order", None)
                if contract and contract.symbol == symbol and order \
                        and getattr(order, "account", self.account) == self.account:
                    return f"IBKR 已有 {symbol} 活动订单，拒绝重复开仓"
        except Exception as exc:
            return f"无法核对 IBKR 持仓/订单，拒绝开仓: {exc}"
        return ""

    def _broker_exposure_usd(self) -> float:
        exposure = 0.0
        try:
            for position in self.ib.positions():
                if getattr(position, "account", self.account) != self.account:
                    continue
                exposure += abs(float(position.position) * float(position.avgCost or 0))
        except Exception as exc:
            logger.warning("无法读取 IBKR 总敞口: %s", exc)
            return float("inf") if self.live_mode else 0.0
        local_exposure = sum(
            abs(pos.entry_size * pos.entry_price) for pos in self.open_trades.values()
        )
        return max(exposure, local_exposure)

    def _find_unprotected_positions(self) -> List[str]:
        try:
            stops = {
                trade.contract.symbol
                for trade in self.ib.openTrades()
                if getattr(trade, "contract", None)
                and getattr(trade, "order", None)
                and getattr(trade.order, "account", self.account) == self.account
                and getattr(trade.order, "orderType", "") in {"STP", "STP LMT"}
            }
            return [
                position.contract.symbol
                for position in self.ib.positions()
                if getattr(position, "account", self.account) == self.account
                and float(position.position) != 0
                and position.contract.symbol not in stops
            ]
        except Exception as exc:
            logger.warning("核对保护订单失败: %s", exc)
            return ["UNKNOWN"] if self.live_mode else []

    def _halt_for_missing_protection(self, pos: Position, reason: str) -> None:
        self._pause_for_safety("protective_order_missing")
        if pos.protection_alerted:
            return
        pos.protection_alerted = True
        logger.critical("%s 缺少有效保护订单: %s", pos.symbol, reason)
        self._notify(
            f"🚨 [保护订单异常]\n{pos.symbol}: {reason}\n"
            "已暂停所有新开仓，请立即登录 IBKR 核对持仓和止损。"
        )

    def _schedule_protection_recheck(
        self, pos: Position, cancelled_order_id: int, reason: str
    ) -> None:
        """Defer a cancelled stop check so a normal OCO sibling fill can settle first."""
        key = (pos.symbol, int(cancelled_order_id))
        if key in self._pending_protection_rechecks:
            return
        self._pending_protection_rechecks.add(key)

        def verify() -> None:
            self._pending_protection_rechecks.discard(key)
            current = self.open_trades.get(pos.symbol)
            if current is not pos or current.state != "ACTIVE":
                logger.info("%s 止损撤单属于已完成的 OCO 平仓，忽略告警", pos.symbol)
                return
            try:
                active_stop_ids = {
                    int(t.order.orderId)
                    for t in self.ib.openTrades()
                    if getattr(t, "order", None)
                    and getattr(t, "contract", None)
                    and t.contract.symbol == pos.symbol
                    and getattr(t.order, "orderType", "") in {"STP", "STP LMT"}
                }
            except Exception as exc:
                self._halt_for_missing_protection(pos, f"{reason}；复核失败：{exc}")
                return
            if not active_stop_ids:
                self._halt_for_missing_protection(pos, reason)

        try:
            asyncio.get_running_loop().call_later(1.0, verify)
        except RuntimeError:
            verify()

    def verify_protective_orders(self) -> bool:
        """Make protection loss visible and halt entries; never invent protection."""
        try:
            open_ids = {
                trade.order.orderId
                for trade in self.ib.openTrades()
                if getattr(trade, "order", None)
            }
        except Exception as exc:
            if self.live_mode:
                self._pause_for_safety("protective_orders_unreadable")
                logger.critical("无法读取保护订单，实盘已暂停: %s", exc)
                return False
            return True

        all_protected = True
        for pos in list(self.open_trades.values()):
            if pos.state != "ACTIVE":
                continue
            stop_id = (pos.bracket or {}).get("stop_id")
            target_id = (pos.bracket or {}).get("tp_id")
            if not stop_id or stop_id not in open_ids:
                all_protected = False
                self._halt_for_missing_protection(pos, "IBKR 活动订单中未发现止损单")
            elif not target_id or target_id not in open_ids:
                logger.warning("%s 止盈单缺失，但止损保护仍在", pos.symbol)
        return all_protected

    def _broker_daily_pnl(self) -> Optional[float]:
        try:
            rows = self.ib.pnl(self.account)
            if rows is None:
                return None
            if not isinstance(rows, (list, tuple)):
                rows = [rows]
            for row in rows:
                value = float(getattr(row, "dailyPnL", float("nan")))
                if math.isfinite(value):
                    return value
        except Exception:
            pass
        return None

    def reconcile_daily_pnl(self) -> float:
        """Prefer IBKR daily PnL (includes restarts/manual trades) when available."""
        broker_pnl = self._broker_daily_pnl()
        return broker_pnl if broker_pnl is not None else self.daily_pnl

    def _daily_loss_reached(self, effective_pnl: float) -> bool:
        limits = []
        if self.daily_start_balance > 0 and self.max_daily_loss_pct > 0:
            limits.append(self.max_daily_loss_pct * self.daily_start_balance)
        if self.max_daily_loss_usd > 0:
            limits.append(self.max_daily_loss_usd)
        return bool(limits) and effective_pnl <= -min(limits)

    def _get_balance(self) -> float:
        try:
            return get_net_liquidation(self.ib, self.account)
        except Exception as e:
            logger.warning(f"获取账户余额失败: {e}")
        return 0.0  # 绝对不能默认 100000 兜底

    def _record_exit(
        self,
        pos: Position,
        exit_price: float,
        pnl: float,
        gross_pnl: Optional[float] = None,
        commission: float = 0.0,
    ):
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
                "exit_time": datetime.now(timezone.utc).isoformat(),
                "exit_price": exit_price,
                "pnl": round(pnl, 2),
                "gross_pnl": round(gross_pnl if gross_pnl is not None else pnl, 2),
                "commission": round(commission, 4),
                "pnl_pct": pnl_pct,
                "reason": pos.reason,
                "scene_vector": (
                    f"{pos.symbol} {pos.direction} entry={pos.entry_price:.2f} "
                    f"exit={exit_price:.2f} gross={gross_pnl if gross_pnl is not None else pnl:+.2f} "
                    f"commission={commission:.2f} net={pnl:+.2f}"
                ),
            })
        except Exception as e:
            logger.warning(f"记录平仓失败: {e}")

    def check_daily_stop(self) -> bool:
        """检查是否需要日停"""
        self.flush_pending_commissions()
        self.verify_protective_orders()
        if self.daily_start_balance <= 0:
            self.daily_start_balance = self._get_balance()
        effective_pnl = self.reconcile_daily_pnl()
        if self._daily_loss_reached(effective_pnl):
            self._pause_for_safety("daily_loss_limit")
            self._notify(
                f"🚨 [风控熔断]\n"
                f"━━━━━━━━━━━━━━\n"
                f"IBKR/本地有效日内盈亏：{effective_pnl:+.2f}\n"
                f"比例上限：{self.max_daily_loss_pct*100:.2f}%\n"
                f"金额上限：${self.max_daily_loss_usd:.2f}\n"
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
                if getattr(p, "account", self.account) != self.account:
                    continue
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
                    entry_time=datetime.now(timezone.utc),
                    entry_size=size,
                    stop_loss=sl,
                    take_profit=tp,
                    reason="从 IB 同步恢复",
                    current_price=avg_cost,
                    atr_value=atr,
                    entry_commission_complete=True,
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
                    self._pause_for_safety("restored_position_unprotected")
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
            if pos.direction not in {"long", "short"} or pos.atr_value <= 0:
                continue
            current = 0.0
            if self.live_mode:
                # Long positions are valued conservatively at bid; shorts at ask.
                quote_direction = "short" if pos.direction == "long" else "long"
                current, quote_error = self._execution_price(sym, quote_direction)
                if current <= 0:
                    logger.warning("跳过 %s 移动止损：%s", sym, quote_error)
                    continue
            else:
                ticker = self.ib.ticker(Stock(sym, "SMART", "USD"))
                if ticker:
                    try:
                        mp = ticker.marketPrice()
                        if mp and not math.isnan(mp) and mp > 0:
                            current = mp
                    except Exception:
                        pass
                    last = self._positive_number(getattr(ticker, "last", 0))
                    if current <= 0 and last:
                        current = last
            if current <= 0:
                continue

            pos.current_price = current
            direction_sign = 1 if pos.direction == "long" else -1
            unrealized = (current - pos.entry_price) * direction_sign

            # 浮盈 >= 3*ATR → 止损上移到 +1*ATR
            if unrealized >= 3 * pos.atr_value:
                new_sl = round(pos.entry_price + direction_sign * pos.atr_value, 2)
                improves = new_sl > pos.stop_loss if pos.direction == "long" else new_sl < pos.stop_loss
                if improves and self._modify_stop(pos, new_sl):
                    pos.trailing_activated = True
                    logger.info(f"[移动止损] {sym} 浮盈 {unrealized:.2f} >= 3*ATR, 止损锁定 1ATR {new_sl:.2f}")
                    self._notify(
                        f"🔒 [移动止损]\n"
                        f"━━━━━━━━━━━━━━\n"
                        f"{sym} 浮盈 ${unrealized:.2f}\n"
                        f"止损调整至 ${new_sl:.2f}（锁定 1ATR）\n"
                        f"━━━━━━━━━━━━━━"
                    )
            # 浮盈 >= 2*ATR → 止损上移到入场价（保本）
            elif unrealized >= 2 * pos.atr_value and not pos.trailing_activated:
                new_sl = pos.entry_price
                improves = new_sl > pos.stop_loss if pos.direction == "long" else new_sl < pos.stop_loss
                if improves and self._modify_stop(pos, new_sl):
                    pos.trailing_activated = True
                    logger.info(f"[移动止损] {sym} 浮盈 {unrealized:.2f} >= 2*ATR, 止损调整至保本 {new_sl:.2f}")
                    self._notify(
                        f"🔒 [移动止损]\n"
                        f"━━━━━━━━━━━━━━\n"
                        f"{sym} 浮盈 ${unrealized:.2f}\n"
                        f"止损上移至保本 ${new_sl:.2f}\n"
                        f"━━━━━━━━━━━━━━"
                    )

    def _modify_stop(self, pos: Position, new_sl: float) -> bool:
        """Modify the broker's existing stop in place; never cancel it first."""
        if not pos.bracket:
            return False
        stop_id = pos.bracket.get("stop_id")
        if not stop_id:
            return False
        try:
            stop_trade = None
            for t in self.ib.openTrades():
                if t.order.orderId == stop_id:
                    stop_trade = t
                    break
            if not stop_trade:
                raise RuntimeError(f"IBKR 活动订单中找不到止损单 {stop_id}")

            order = stop_trade.order
            old_aux_price = getattr(order, "auxPrice", pos.stop_loss)
            old_quantity = getattr(order, "totalQuantity", pos.entry_size)
            order.auxPrice = new_sl
            order.totalQuantity = pos.entry_size
            order.transmit = True
            contract = getattr(stop_trade, "contract", None) or Stock(pos.symbol, "SMART", "USD")
            try:
                updated_trade = self.ib.placeOrder(contract, order)
            except Exception:
                order.auxPrice = old_aux_price
                order.totalQuantity = old_quantity
                raise
            status = getattr(getattr(updated_trade, "orderStatus", None), "status", "")
            if status in {"Cancelled", "Inactive"}:
                raise RuntimeError(f"IBKR 拒绝止损修改，订单状态 {status}")
            pos.stop_loss = new_sl
            return True
        except Exception as e:
            self._pause_for_safety("stop_modification_failed")
            logger.critical(f"修改止损失败 {pos.symbol}: {e}")
            self._notify(
                f"🚨 [移动止损失败]\n{pos.symbol}: {e}\n"
                "已暂停新开仓；原止损单未主动撤销，请立即登录 IBKR 核对。"
            )
            return False
