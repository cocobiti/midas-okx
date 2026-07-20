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
import time
from datetime import datetime
from typing import Optional

from core.account import get_account_metrics


class ToolExecutor:
    """工具执行器"""

    MAIN_LOOP_TOOLS = {
        "start_trading", "stop_trading", "trade", "exit_trade", "get_open_orders",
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
        self.event_loop = None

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
        return message if ok else f"拒绝启动交易：{message}"

    def tool_stop_trading(self, args: dict) -> str:
        if self.trader is None:
            return "交易引擎未初始化"
        self.trader.paused = True
        # 强平所有持仓
        for t in list(self.trader.open_trades.values()):
            self.trader.exit_trade(t)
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
        if not self.ib or not self.ib.isConnected():
            return "IB 未连接"
        try:
            accounts = self.ib.managedAccounts()
            if not accounts:
                return "IB 已连接，但没有可用账户"
            result = get_account_metrics(self.ib, accounts[0])
            if not result:
                return "账户数据尚未同步，请稍后重试"
            return json.dumps(result, indent=2, ensure_ascii=False)
        except Exception as e:
            return f"获取失败: {e}"

    def tool_market_scan(self, args: dict) -> str:
        symbols = args.get("symbols", "AAPL,TSLA,NVDA,MSFT,QQQ,SPY,AMD,META,GOOGL,AMZN")
        symbol_list = [symbol.strip().upper() for symbol in symbols.split(",") if symbol.strip()]
        if self.scanner:
            results = self.scanner.scan(",".join(symbol_list))
        elif self.signals:
            results = [self.signals.evaluate(symbol) for symbol in symbol_list]
        else:
            return "信号引擎未初始化"
        return json.dumps(results, indent=2, ensure_ascii=False)

    def tool_get_signals(self, args: dict) -> str:
        symbol = args.get("symbol", "")
        if not symbol or not self.signals:
            return "请指定品种"
        result = self.signals.evaluate(symbol)
        return json.dumps(result, indent=2, ensure_ascii=False)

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
        if not self.experience:
            return "经验库未初始化"
        stats = self.experience.get_strategy_weights_stats()
        if not stats:
            return "暂无统计数据"
        return json.dumps(stats, indent=2, ensure_ascii=False)

    # ─── 新增：股票池管理 ───
    def tool_add_symbol(self, args: dict) -> str:
        if not self.config or not self.signals:
            return "配置或信号引擎未初始化"
        symbol = args.get("symbol", "").upper()
        if not symbol:
            return "缺少品种代码"
        
        if symbol in self.config.get("symbols", []):
            return f"{symbol} 已在关注列表中"
            
        self.config.setdefault("symbols", []).append(symbol)
        if symbol not in self.signals.watched:
            self.signals.watched.append(symbol)
            
        try:
            import yaml
            with open("config/strategy.yaml", "w") as f:
                yaml.dump(self.config, f, allow_unicode=True, default_flow_style=False)
            return f"已成功添加品种 {symbol} 并保存配置"
        except Exception as e:
            return f"添加成功但保存配置失败: {e}"

    def tool_remove_symbol(self, args: dict) -> str:
        if not self.config or not self.signals:
            return "配置或信号引擎未初始化"
        symbol = args.get("symbol", "").upper()
        if not symbol:
            return "缺少品种代码"
            
        if symbol not in self.config.get("symbols", []):
            return f"{symbol} 不在关注列表中"
            
        self.config["symbols"].remove(symbol)
        if symbol in self.signals.watched:
            self.signals.watched.remove(symbol)
            
        try:
            import yaml
            with open("config/strategy.yaml", "w") as f:
                yaml.dump(self.config, f, allow_unicode=True, default_flow_style=False)
            return f"已成功移除品种 {symbol} 并保存配置"
        except Exception as e:
            return f"移除成功但保存配置失败: {e}"

    # ─── 新增：风控参数管理 ───
    def tool_set_risk_params(self, args: dict) -> str:
        if not self.config:
            return "配置未初始化"
        if self.trader and getattr(self.trader, "live_mode", False):
            return "实盘禁止通过 Agent 修改风控；请人工修改配置并重启核验"
            
        risk = self.config.setdefault("risk", {})
        updates = []
        for key in [
            "max_daily_loss_pct", "max_daily_loss_usd", "stop_loss_pct",
            "take_profit_pct", "max_position_pct", "max_order_notional_usd",
            "max_total_exposure_usd", "max_daily_order_count",
            "max_concurrent_positions",
        ]:
            if key in args:
                val = args[key]
                risk[key] = val
                updates.append(f"{key}={val}")
                
        if not updates:
            return "未提供有效的风控参数修改项"
            
        try:
            import yaml
            with open("config/strategy.yaml", "w") as f:
                yaml.dump(self.config, f, allow_unicode=True, default_flow_style=False)
            
            # 同步更新到运行中的实例
            if self.trader:
                if "max_daily_loss_pct" in args: self.trader.max_daily_loss_pct = args["max_daily_loss_pct"]
                if "max_position_pct" in args: self.trader.max_position_pct = args["max_position_pct"]
            
            return f"风控参数已更新并同步至运行实例，保存配置: {', '.join(updates)}"
        except Exception as e:
            return f"风控参数更新成功但保存配置失败: {e}"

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
        symbol = args.get("symbol", "").upper()
        if not symbol:
            return "缺少品种代码"
        try:
            import yfinance as yf
            ticker = yf.Ticker(symbol)
            news = ticker.news
            if not news:
                return f"未找到 {symbol} 的近期新闻"
            
            lines = [f"【{symbol} 最新资讯】"]
            for i, n in enumerate(news[:5]):
                content = n.get("content", n) # 兼容不同版本的 yfinance
                title = content.get("title", "")
                
                provider = content.get("provider", {})
                if isinstance(provider, dict):
                    publisher = provider.get("displayName", content.get("publisher", "未知来源"))
                else:
                    publisher = content.get("publisher", "未知来源")
                    
                pub_date = content.get("pubDate", "")
                if not pub_date:
                    ts = content.get("providerPublishTime", 0)
                    if ts:
                        from datetime import datetime
                        pub_date = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
                    else:
                        pub_date = "未知时间"
                
                lines.append(f"{i+1}. {title} ({publisher}, {pub_date})")
            return "\n".join(lines)
        except ImportError:
            return "未安装 yfinance，无法获取新闻"
        except Exception as e:
            return f"新闻检索失败: {e}"


TOOL_DEFINITIONS = [
    {"name": "start_trading", "description": "启动日内交易，开始接收并执行买入信号", "parameters": {}},
    {"name": "stop_trading", "description": "暂停日内交易并平仓所有持仓", "parameters": {}},
    {"name": "get_positions", "description": "查询当前持仓详情", "parameters": {}},
    {"name": "get_balance", "description": "查询账户余额和购买力", "parameters": {}},
    {
        "name": "market_scan",
        "description": "扫描指定品种的市场状态",
        "parameters": {"symbols": {"type": "string", "description": "逗号分隔的品种列表，如 AAPL,TSLA,NVDA"}},
    },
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
    {"name": "adjust_weights", "description": "查看各策略层历史表现并获取权重调整建议", "parameters": {}},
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
            "max_daily_loss_pct": {"type": "number", "description": "最大日内亏损比例，如 0.03"},
            "stop_loss_pct": {"type": "number", "description": "单笔止损比例，如 0.005"},
            "take_profit_pct": {"type": "number", "description": "单笔止盈比例，如 0.010"},
            "max_position_pct": {"type": "number", "description": "单笔最大仓位比例，如 0.01"},
            "max_concurrent_positions": {"type": "integer", "description": "最大同时持仓数，如 3"}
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
