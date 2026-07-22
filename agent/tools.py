"""
工具定义与执行 v2

改进：
1. 新加 scheduler 管理工具（列出/暂停/恢复/删除定时任务）
2. 新加 agent_status 状态查询工具
3. 新加 adjust_weights 自动调权重工具
"""

import json
import asyncio
import concurrent.futures
import math
import os
import re
import time
from datetime import datetime, timezone
from typing import Optional

import numpy as np

from core.account import get_account_metrics
from core.config_store import ConfigError, ConfigStore


def _json_default(value):
    """Convert scientific-library and timestamp values to JSON-native types."""
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _json_dumps(value) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=_json_default)


class ToolExecutor:
    """工具执行器"""

    MAIN_LOOP_TOOLS = {
        "start_trading", "stop_trading", "trade", "exit_trade", "get_open_orders",
        "apply_strategy_weights", "reject_strategy_weights", "rollback_strategy_weights",
    }

    def __init__(self):
        self.ib = None        # ib_insync.IB()
        self.trader = None    # DayTrader
        self.signals = None   # SignalEngine
        self.tracker = None   # OrderTracker
        self.scheduler = None # apscheduler BackgroundScheduler
        self.experience = None
        self.web_search = None
        self.scanner = None   # MarketScanner
        self.config = None    # 挂载全局配置
        self.config_path = os.getenv("MIDAS_CONFIG", "config/strategy.yaml")
        self.event_loop = None
        self.on_trading_enabled = None
        self.on_trading_disabled = None

    @staticmethod
    def _normalize_symbol(raw_symbol) -> str:
        symbol = str(raw_symbol or "").strip().upper()
        if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", symbol):
            raise ConfigError("股票代码格式无效")
        return symbol

    def _replace_runtime_config(self, updated: dict) -> None:
        self.config.clear()
        self.config.update(updated)
        if self.signals:
            self.signals.config = self.config
            self.signals.watched = list(self.config.get("symbols", []))
            configured_weights = self.config.get("weights", {})
            if configured_weights:
                self.signals.WEIGHTS = {
                    key: float(value) for key, value in configured_weights.items()
                }

    def _config_store(self) -> ConfigStore:
        return ConfigStore(self.config_path)

    def bind_event_loop(self, loop) -> None:
        self.event_loop = loop

    def execute(self, name: str, args: dict) -> str:
        if name in self.MAIN_LOOP_TOOLS and self.event_loop and self.event_loop.is_running():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is not self.event_loop:
                result_future: concurrent.futures.Future[str] = concurrent.futures.Future()

                def invoke() -> None:
                    try:
                        result_future.set_result(self._execute_local(name, args))
                    except Exception as exc:
                        result_future.set_exception(exc)

                self.event_loop.call_soon_threadsafe(invoke)
                try:
                    return result_future.result(timeout=20)
                except Exception as exc:
                    return f"[工具错误] {name}: {exc}"
        return self._execute_local(name, args)

    def _execute_local(self, name: str, args: dict) -> str:
        method = getattr(self, f"tool_{name}", None)
        if method is None:
            return f"[未知工具] {name}"
        try:
            return method(args)
        except Exception as e:
            return f"[工具错误] {name}: {e}"

    # ─── 已有工具 ───

    def tool_start_trading(self, args: dict) -> str:
        if self.trader is None:
            return "交易引擎未初始化"
        ok, message = self.trader.enable_trading()
        if ok and self.on_trading_enabled:
            try:
                self.on_trading_enabled()
            except Exception as exc:
                self.trader.paused = True
                return f"拒绝启动交易：无法持久保存交易授权 ({exc})"
        return message if ok else f"拒绝启动交易：{message}"

    def tool_stop_trading(self, args: dict) -> str:
        if self.trader is None:
            return "交易引擎未初始化"
        self.trader.paused = True
        # 强平所有持仓
        for t in list(self.trader.open_trades.values()):
            self.trader.exit_trade(t)
        if self.on_trading_disabled:
            self.on_trading_disabled("operator_stopped")
        return "交易已暂停，所有持仓已平仓"

    def tool_get_positions(self, args: dict) -> str:
        if not self.trader:
            return "无数据"
        trades = self.trader.open_trades
        if not trades:
            return "当前无持仓"
        lines = ["| 品种 | 方向 | 入场价 | 当前价 | 浮盈 |"]
        lines.append("|------|------|--------|--------|------|")
        for t in trades.values():
            pnl = t.unrealized_pnl() if hasattr(t, "unrealized_pnl") else 0
            lines.append(
                f"| {t.symbol} | {t.direction} | {t.entry_price} | {t.current_price} | ${pnl:.2f} |"
            )
        return "\n".join(lines)

    def tool_get_balance(self, args: dict) -> str:
        if self.trader and hasattr(self.trader, "account_metrics"):
            try:
                return _json_dumps(self.trader.account_metrics())
            except Exception as e:
                return f"获取 OKX 账户数据失败: {e}"
        if not self.ib or not self.ib.isConnected():
            return "IB 未连接"
        try:
            accounts = self.ib.managedAccounts()
            if not accounts:
                return "IB 已连接，但没有可用账户"
            result = get_account_metrics(self.ib, accounts[0])
            if not result:
                return "账户数据尚未同步，请稍后重试"
            return _json_dumps(result)
        except Exception as e:
            return f"获取失败: {e}"

    def tool_market_scan(self, args: dict) -> str:
        # Full-pool scans must be deterministic. The model must not silently
        # replace the configured watchlist with a subset it invented.
        symbol_list = list((self.config or {}).get("symbols") or [])
        if not symbol_list and self.signals:
            getter = getattr(self.signals, "get_watched_symbols", None)
            symbol_list = list(getter() if getter else getattr(self.signals, "watched", []))
        if not symbol_list:
            return "当前股票池为空"
        if self.scanner:
            results = self.scanner.scan(",".join(symbol_list))
        elif self.signals:
            results = [self.signals.evaluate(symbol) for symbol in symbol_list]
        else:
            return "信号引擎未初始化"
        return _json_dumps(results)

    def tool_get_watchlist(self, args: dict) -> str:
        symbols = list((self.config or {}).get("symbols") or [])
        if not symbols and self.signals:
            getter = getattr(self.signals, "get_watched_symbols", None)
            symbols = list(getter() if getter else getattr(self.signals, "watched", []))
        if not symbols:
            return "当前股票池为空"
        return f"当前股票池共 {len(symbols)} 只：" + ", ".join(symbols)

    def tool_get_market_status(self, args: dict) -> str:
        """Return authoritative runtime clock and execution state."""
        if not self.signals:
            return "市场时钟不可用：信号引擎未初始化"
        try:
            now = self.signals.et_now()
            session = self.signals.market_session(now.date())
            market_open = bool(self.signals.is_market_hours(now))
            schedule = (self.config or {}).get("schedule", {})
            entry_start = datetime.strptime(
                str(schedule.get("entry_start", "9:35")), "%H:%M"
            ).time()
            exit_minutes = int(schedule.get("force_exit_minutes_before_close", 10))
            entry_window = bool(self.signals.is_entry_window(
                now,
                start=entry_start,
                minutes_before_close=exit_minutes,
            ))
            weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
            if not session:
                session_text = "NYSE 今日休市"
            else:
                open_time, close_time = session
                current_time = now.time().replace(tzinfo=None)
                if current_time < open_time:
                    phase = "盘前"
                elif current_time >= close_time:
                    phase = "盘后"
                else:
                    phase = "交易中"
                session_text = (
                    f"NYSE {phase}（常规时段 {open_time.strftime('%H:%M')}-"
                    f"{close_time.strftime('%H:%M')} ET）"
                )

            trader_state = "未初始化"
            positions = 0
            daily_orders = 0
            if self.trader:
                trader_state = "已暂停" if self.trader.paused else "已启动"
                positions = len(self.trader.open_trades)
                daily_orders = int(getattr(self.trader, "daily_order_count", 0))
            ib_state = "已连接" if self.ib and self.ib.isConnected() else "未连接"
            broker_name = "OKX" if self.trader and hasattr(self.trader, "client") else "IBKR"
            return (
                f"当前美东时间：{now.strftime('%Y-%m-%d %H:%M:%S %Z')} "
                f"{weekdays[now.weekday()]}\n"
                f"市场状态：{session_text}；当前是否开盘={'是' if market_open else '否'}；"
                f"是否允许新开仓时段={'是' if entry_window else '否'}\n"
                f"交易系统：{trader_state}；执行通道={broker_name}；IB Gateway(备用/监控)={ib_state}；"
                f"当前持仓={positions}；今日已提交开仓={daily_orders}"
            )
        except Exception as exc:
            return f"市场时钟查询失败：{exc}"

    def tool_get_signals(self, args: dict) -> str:
        symbol = args.get("symbol", "")
        if not symbol or not self.signals:
            return "请指定品种"
        result = self.signals.evaluate(symbol)
        return _json_dumps(result)

    def tool_trade(self, args: dict) -> str:
        if not self.trader:
            return "交易引擎未初始化"
        symbol = args.get("symbol", "")
        direction = args.get("direction", "long")
        reason = args.get("reason", "manual")
        return self.trader.execute_signal(symbol, direction, reason)

    def tool_exit_trade(self, args: dict) -> str:
        symbol = args.get("symbol", "")
        if not self.trader:
            return "交易引擎未初始化"
        trade = self.trader.open_trades.get(symbol)
        if not trade:
            return f"{symbol} 无持仓"
        self.trader.exit_trade(trade)
        return f"已平仓 {symbol}"

    # ─── 新增：scheduler 管理 ───

    def tool_list_jobs(self, args: dict) -> str:
        if not self.scheduler:
            return "定时任务管理器未启动"
        jobs = self.scheduler.get_jobs()
        if not jobs:
            return "暂无定时任务"
        lines = ["| 名称 | 下次执行 | 触发器 |"]
        lines.append("|------|---------|--------|")
        for j in jobs:
            next_time = j.next_run_time.strftime("%m-%d %H:%M") if j.next_run_time else "-"
            trigger = str(j.trigger)
            lines.append(f"| {j.name} | {next_time} | {trigger} |")
        return "\n".join(lines)

    def tool_pause_job(self, args: dict) -> str:
        jid = args.get("job_id", "")
        if not self.scheduler:
            return "定时任务管理器未启动"
        try:
            self.scheduler.pause_job(jid)
            return f"已暂停: {jid}"
        except Exception as e:
            return f"暂停失败: {e}"

    def tool_resume_job(self, args: dict) -> str:
        jid = args.get("job_id", "")
        if not self.scheduler:
            return "定时任务管理器未启动"
        try:
            self.scheduler.resume_job(jid)
            return f"已恢复: {jid}"
        except Exception as e:
            return f"恢复失败: {e}"

    def tool_remove_job(self, args: dict) -> str:
        jid = args.get("job_id", "")
        if not self.scheduler:
            return "定时任务管理器未启动"
        try:
            self.scheduler.remove_job(jid)
            return f"已删除: {jid}"
        except Exception as e:
            return f"删除失败: {e}"

    # ─── 新增：权重自动调整 ───

    def tool_adjust_weights(self, args: dict) -> str:
        if not self.experience or not self.signals:
            return "经验库未初始化"
        adaptation = (self.config or {}).get("adaptation", {})
        stats = self.experience.get_strategy_weights_stats(
            current_weights=self.signals.WEIGHTS,
            days=int(adaptation.get("learning_lookback_days", 90)),
            min_trades=int(adaptation.get("min_attributed_trades", 30)),
            max_step=float(adaptation.get("max_weight_step", 0.05)),
        )
        stats["pending_proposal"] = self.experience.get_latest_weight_proposal("pending")
        return _json_dumps(stats)

    def tool_propose_strategy_weights(self, args: dict) -> str:
        if not self.experience or not self.signals:
            return "经验库或信号引擎未初始化"
        adaptation = (self.config or {}).get("adaptation", {})
        result = self.experience.create_weight_proposal(
            current_weights=self.signals.WEIGHTS,
            days=int(adaptation.get("learning_lookback_days", 90)),
            min_trades=int(adaptation.get("min_attributed_trades", 30)),
            max_step=float(adaptation.get("max_weight_step", 0.05)),
        )
        return _json_dumps(result)

    def tool_apply_strategy_weights(self, args: dict) -> str:
        if not self.experience or not self.signals or not self.config:
            return "经验库、信号引擎或配置未初始化"
        if args.get("confirmation") != "确认应用":
            return "未应用：必须明确提供 confirmation=确认应用"
        proposal_id = str(args.get("proposal_id", "")).strip()
        proposal = self.experience.get_latest_weight_proposal("pending")
        if not proposal or proposal["proposal_id"] != proposal_id:
            return "未应用：候选ID不存在、不是最新待确认候选或已处理"
        try:
            created_at = datetime.fromisoformat(proposal["created_at"])
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            age_days = (datetime.now(timezone.utc) - created_at).total_seconds() / 86400
        except (TypeError, ValueError):
            return "未应用：候选缺少有效创建时间"
        if age_days > 7:
            return "未应用：候选已超过 7 天，请拒绝后重新生成"
        if any(
            abs(float(self.signals.WEIGHTS.get(key, 0)) - float(value)) > 0.001
            for key, value in proposal["current_weights"].items()
        ):
            return "未应用：当前权重已变化，旧候选失效，请重新生成"
        previous = dict(self.signals.WEIGHTS)
        try:
            updated, applied = self._config_store().update_weights(
                proposal["suggested_weights"]
            )
            self._replace_runtime_config(updated)
            self.experience.decide_weight_proposal(proposal_id, "applied")
            changes = ", ".join(f"{key}={value:.4f}" for key, value in applied.items())
            return f"候选 {proposal_id} 已人工批准、持久化并立即生效：{changes}"
        except Exception as exc:
            try:
                restored, _ = self._config_store().update_weights(previous)
                self._replace_runtime_config(restored)
            except Exception:
                pass
            return f"应用失败，已尝试恢复原权重：{exc}"

    def tool_reject_strategy_weights(self, args: dict) -> str:
        proposal_id = str(args.get("proposal_id", "")).strip()
        if not self.experience:
            return "经验库未初始化"
        try:
            self.experience.decide_weight_proposal(proposal_id, "rejected")
            return f"候选 {proposal_id} 已拒绝，当前策略不变"
        except Exception as exc:
            return f"拒绝候选失败：{exc}"

    def tool_rollback_strategy_weights(self, args: dict) -> str:
        if args.get("confirmation") != "确认回滚":
            return "未回滚：必须明确提供 confirmation=确认回滚"
        if not self.experience or not self.signals:
            return "经验库或信号引擎未初始化"
        proposal = self.experience.get_latest_weight_proposal("applied")
        if not proposal:
            return "没有可回滚的已应用权重版本"
        if any(
            abs(float(self.signals.WEIGHTS.get(key, 0)) - float(value)) > 0.001
            for key, value in proposal["suggested_weights"].items()
        ):
            return "拒绝回滚：当前权重与最近已应用版本不一致，请人工核对"
        current = dict(self.signals.WEIGHTS)
        try:
            updated, restored_weights = self._config_store().update_weights(
                proposal["current_weights"]
            )
            self._replace_runtime_config(updated)
            self.experience.decide_weight_proposal(
                proposal["proposal_id"], "rolled_back"
            )
            changes = ", ".join(
                f"{key}={value:.4f}" for key, value in restored_weights.items()
            )
            return f"已回滚候选 {proposal['proposal_id']}：{changes}"
        except Exception as exc:
            try:
                restored, _ = self._config_store().update_weights(current)
                self._replace_runtime_config(restored)
            except Exception:
                pass
            return f"回滚失败，已尝试保持当前权重：{exc}"

    # ─── 新增：股票池管理 ───
    def tool_add_symbol(self, args: dict) -> str:
        if not self.config or not self.signals:
            return "配置或信号引擎未初始化"
        try:
            symbol = self._normalize_symbol(args.get("symbol"))
        except ConfigError as exc:
            return f"拒绝添加股票：{exc}"

        if symbol in self.config.get("symbols", []):
            return f"{symbol} 已在关注列表中"

        try:
            quote = self.signals.latest_quote(symbol)
            bid = float(getattr(quote, "bid", 0) or 0) if quote else 0.0
            ask = float(getattr(quote, "ask", 0) or 0) if quote else 0.0
            if not math.isfinite(bid) or not math.isfinite(ask) or bid <= 0 or ask <= 0:
                return f"拒绝添加 {symbol}：Alpaca 暂无有效双边报价"
            updated = self._config_store().add_symbol(symbol)
            self._replace_runtime_config(updated)
            return f"已验证 Alpaca 行情并添加 {symbol}，下一轮扫描生效"
        except Exception as e:
            return f"添加 {symbol} 失败，配置未改变: {e}"

    def tool_remove_symbol(self, args: dict) -> str:
        if not self.config or not self.signals:
            return "配置或信号引擎未初始化"
        try:
            symbol = self._normalize_symbol(args.get("symbol"))
        except ConfigError as exc:
            return f"拒绝移除股票：{exc}"

        if symbol not in self.config.get("symbols", []):
            return f"{symbol} 不在关注列表中"

        if self.trader:
            if symbol in self.trader.open_trades:
                return f"拒绝移除 {symbol}：当前存在本地持仓"
            conflict = self.trader._broker_symbol_conflict(symbol)
            if conflict:
                return f"拒绝移除 {symbol}：{conflict}"
        try:
            updated = self._config_store().remove_symbol(symbol)
            self._replace_runtime_config(updated)
            return f"已移除 {symbol}，下一轮扫描生效"
        except Exception as e:
            return f"移除 {symbol} 失败，配置未改变: {e}"

    # ─── 新增：风控参数管理 ───
    def tool_set_risk_params(self, args: dict) -> str:
        if not self.config:
            return "配置未初始化"
        if self.trader and hasattr(self.trader, "client"):
            return "OKX 风控参数禁止通过对话热修改；请修改 okx.risk 并经测试后重启"
        if self.trader and getattr(self.trader, "live_mode", False):
            return "实盘禁止通过 Agent 修改风控；请人工修改配置并重启核验"

        requested = {
            key: args[key]
            for key in [
            "max_daily_loss_pct", "max_daily_loss_usd", "stop_loss_pct",
            "take_profit_pct", "max_position_pct", "max_order_notional_usd",
            "max_total_exposure_usd", "max_daily_order_count",
            "max_entries_per_symbol_per_day", "stop_reentry_cooldown_minutes",
            "max_concurrent_positions",
            ]
            if key in args
        }
        try:
            updated, applied = self._config_store().update_risk(requested)
            self._replace_runtime_config(updated)
            if self.trader:
                runtime_fields = {
                    "max_daily_loss_pct": "max_daily_loss_pct",
                    "max_daily_loss_usd": "max_daily_loss_usd",
                    "stop_loss_pct": "stop_loss_pct",
                    "take_profit_pct": "take_profit_pct",
                    "max_position_pct": "max_position_pct",
                    "max_order_notional_usd": "max_order_notional",
                    "max_total_exposure_usd": "max_total_exposure",
                    "max_daily_order_count": "max_daily_orders",
                    "max_entries_per_symbol_per_day": "max_symbol_entries",
                    "stop_reentry_cooldown_minutes": "stop_reentry_cooldown_minutes",
                    "max_concurrent_positions": "max_concurrent",
                }
                for key, value in applied.items():
                    setattr(self.trader, runtime_fields[key], value)
            changes = ", ".join(f"{key}={value}" for key, value in applied.items())
            return f"风控参数已校验、原子保存并同步至运行实例: {changes}"
        except Exception as e:
            return f"拒绝修改风控，配置未改变: {e}"

    # ─── 新增：交易信息查询 ───
    def tool_get_realized_pnl(self, args: dict) -> str:
        if not self.trader:
            return "交易引擎未初始化"
        effective = self.trader.reconcile_daily_pnl()
        return (
            f"今日本地已实现净盈亏: ${self.trader.daily_pnl:.2f}\n"
            f"IBKR/本地有效日内盈亏: ${effective:.2f}\n"
            f"今日初始资金: ${self.trader.daily_start_balance:.2f}"
        )

    def tool_get_open_orders(self, args: dict) -> str:
        if self.trader and hasattr(self.trader, "open_orders"):
            try:
                orders = self.trader.open_orders()
            except Exception as exc:
                return f"获取 OKX 挂单失败: {exc}"
            if not orders:
                return "当前无 OKX 普通挂单；止盈止损由交易所附加算法单保护"
            lines = ["| 订单ID | 合约 | 方向 | 数量 | 类型 | 价格 |"]
            lines.append("|------|------|------|------|------|------|")
            for order in orders:
                lines.append(
                    f"| {order.get('ordId', '')} | {order.get('instId', '')} | "
                    f"{order.get('side', '')} | {order.get('sz', '')} | "
                    f"{order.get('ordType', '')} | {order.get('px', '')} |"
                )
            return "\n".join(lines)
        if not self.ib or not self.ib.isConnected():
            return "IB 未连接"
        orders = self.ib.openOrders()
        if not orders:
            return "当前无挂单"
        lines = ["| 订单ID | 品种 | 动作 | 数量 | 订单类型 | 价格 |"]
        lines.append("|------|------|------|------|------|------|")
        for o in orders:
            price = o.lmtPrice if o.orderType == "LMT" else (o.auxPrice if o.orderType == "STP" else "MKT")
            lines.append(f"| {o.orderId} | {o.contract.symbol} | {o.action} | {o.totalQuantity} | {o.orderType} | {price} |")
        return "\n".join(lines)

    # ─── 新增：新闻资讯查询 ───
    def tool_search_market_news(self, args: dict) -> str:
        try:
            symbol = self._normalize_symbol(args.get("symbol"))
            if not self.signals:
                return "信号引擎未初始化"
            news = self.signals.market_news([symbol], 5)
            if not news:
                return f"未找到 {symbol} 的近期新闻"
            lines = [f"【{symbol} 最新资讯】"]
            for index, article in enumerate(news[:5], start=1):
                pub_date = article.created_at.strftime("%Y-%m-%d %H:%M UTC")
                lines.append(
                    f"{index}. {article.headline} ({article.source}, {pub_date})"
                )
            return "\n".join(lines)
        except Exception as e:
            return f"新闻检索失败: {e}"


TOOL_DEFINITIONS = [
    {"name": "start_trading", "description": "启动日内交易，开始接收并执行买入信号", "parameters": {}},
    {"name": "stop_trading", "description": "暂停日内交易并平仓所有持仓", "parameters": {}},
    {"name": "get_positions", "description": "查询当前持仓详情", "parameters": {}},
    {"name": "get_balance", "description": "查询账户余额和购买力", "parameters": {}},
    {
        "name": "market_scan",
        "description": "按当前数据生成完整股票池的即时信号快照；这不代表定时扫描已运行或已经下单",
        "parameters": {},
    },
    {"name": "get_watchlist", "description": "查询当前配置中权威、完整的自选股票池及股票数量", "parameters": {}},
    {"name": "get_market_status", "description": "查询权威美东日期、星期、NYSE 开闭市、开仓窗口、交易启停和持仓状态；回答现在是否开盘或为什么没下单时必须调用", "parameters": {}},
    {
        "name": "get_signals",
        "description": "获取指定品种的5层策略评分信号",
        "parameters": {"symbol": {"type": "string", "description": "品种代码，如 AAPL"}},
        "required": ["symbol"],
    },
    {
        "name": "trade",
        "description": "手动执行一笔交易",
        "parameters": {
            "symbol": {"type": "string", "description": "品种代码"},
            "direction": {"type": "string", "description": "交易方向：long 做多"},
            "reason": {"type": "string", "description": "交易理由"},
        },
        "required": ["symbol", "direction"],
    },
    {
        "name": "exit_trade",
        "description": "平仓指定品种的持仓",
        "parameters": {"symbol": {"type": "string", "description": "品种代码"}},
        "required": ["symbol"],
    },
    {"name": "list_jobs", "description": "列出所有定时任务", "parameters": {}},
    {
        "name": "pause_job",
        "description": "暂停指定的定时任务",
        "parameters": {"job_id": {"type": "string", "description": "任务 ID"}},
        "required": ["job_id"],
    },
    {
        "name": "resume_job",
        "description": "恢复指定的定时任务",
        "parameters": {"job_id": {"type": "string", "description": "任务 ID"}},
        "required": ["job_id"],
    },
    {
        "name": "remove_job",
        "description": "删除指定的定时任务",
        "parameters": {"job_id": {"type": "string", "description": "任务 ID"}},
        "required": ["job_id"],
    },
    {"name": "adjust_weights", "description": "查看受控自适应统计、候选权重和待确认状态；不会修改策略", "parameters": {}},
    {"name": "propose_strategy_weights", "description": "根据已完成且有逐层归因的净盈亏成交生成限幅候选权重；只生成候选，不会应用", "parameters": {}},
    {
        "name": "apply_strategy_weights",
        "description": "人工批准指定的最新待确认候选，将权重原子写入配置并立即生效",
        "parameters": {
            "proposal_id": {"type": "string", "description": "候选ID"},
            "confirmation": {"type": "string", "description": "必须是：确认应用"},
        },
        "required": ["proposal_id", "confirmation"],
    },
    {
        "name": "reject_strategy_weights",
        "description": "拒绝指定的待确认候选，保持当前策略不变",
        "parameters": {"proposal_id": {"type": "string", "description": "候选ID"}},
        "required": ["proposal_id"],
    },
    {
        "name": "rollback_strategy_weights",
        "description": "把最近一次已应用的候选权重回滚为应用前版本",
        "parameters": {
            "confirmation": {"type": "string", "description": "必须是：确认回滚"},
        },
        "required": ["confirmation"],
    },
    {
        "name": "add_symbol",
        "description": "向关注的股票池中动态添加一只股票",
        "parameters": {"symbol": {"type": "string", "description": "品种代码，如 INTC"}},
        "required": ["symbol"],
    },
    {
        "name": "remove_symbol",
        "description": "从关注的股票池中移除一只股票",
        "parameters": {"symbol": {"type": "string", "description": "品种代码，如 GOOGL"}},
        "required": ["symbol"],
    },
    {
        "name": "set_risk_params",
        "description": "动态修改系统的风控参数",
        "parameters": {
            "max_daily_loss_pct": {"type": "number", "minimum": 0.0001, "maximum": 0.10, "description": "最大日内亏损比例，如 0.03"},
            "max_daily_loss_usd": {"type": "number", "minimum": 0, "maximum": 1000000, "description": "最大日内亏损金额；0 表示不启用金额限制"},
            "stop_loss_pct": {"type": "number", "minimum": 0.0001, "maximum": 0.20, "description": "无 ATR 时的单笔止损比例，如 0.005"},
            "take_profit_pct": {"type": "number", "minimum": 0.0001, "maximum": 0.50, "description": "无 ATR 时的单笔止盈比例，且必须大于止损比例"},
            "max_position_pct": {"type": "number", "minimum": 0.0001, "maximum": 0.25, "description": "单笔最大仓位比例，如 0.01"},
            "max_order_notional_usd": {"type": "number", "minimum": 0, "maximum": 10000000, "description": "单笔最大名义金额；0 表示不启用固定金额限制"},
            "max_total_exposure_usd": {"type": "number", "minimum": 0, "maximum": 100000000, "description": "总持仓最大名义金额；0 表示不启用固定金额限制"},
            "max_daily_order_count": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "每日最大开仓次数；0 表示不启用次数限制"},
            "max_entries_per_symbol_per_day": {"type": "integer", "minimum": 0, "maximum": 100, "description": "单只股票每日最大实际开仓次数"},
            "stop_reentry_cooldown_minutes": {"type": "integer", "minimum": 0, "maximum": 1440, "description": "单只股票止损后的重新入场冷却分钟数"},
            "max_concurrent_positions": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最大同时持仓数，如 3"}
        },
    },
    {"name": "get_realized_pnl", "description": "查询今日已实现的落袋盈亏及初始资金", "parameters": {}},
    {"name": "get_open_orders", "description": "查询当前所有排队中的挂单（含止盈止损单）", "parameters": {}},
    {
        "name": "search_market_news",
        "description": "获取指定股票的最新英文资讯头条及发布时间",
        "parameters": {"symbol": {"type": "string", "description": "品种代码，如 TSLA"}},
        "required": ["symbol"],
    },
]

tools = ToolExecutor()
