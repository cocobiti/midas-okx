"""
Midas - 美股日内波段交易 Agent v2.0

改进：
1. apscheduler 替代手动定时
2. systemd service 就绪
3. 全部致命问题修复整合
4. 优雅启停

定时任务：
- 盘前 bias 分析 (9:00 ET)
- 盘中信号扫描 (9:35-15:50, 每5分钟)
- 盘后复盘 (16:30)
- 周度权重调整 (周六 12:00)
- 对话记忆摘要 (每2小时)
"""

import sys
import os
import signal
import asyncio
import html
import logging
from logging.handlers import RotatingFileHandler
import math
import re
import time
from datetime import datetime, time as dtime, timezone
from pathlib import Path

# 项目根目录
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
# Python 3.14: eventkit 需要在模块导入时有 event loop
_loop = asyncio.new_event_loop()
asyncio.set_event_loop(_loop)

from ib_insync import IB

from core.signals import ET, SignalEngine
from core.trader import DayTrader
from core.okx_client import OKXClient
from core.okx_trader import OKXTrader
from core.config_store import load_config
from core.safety import load_runtime_safety, masked_account, validate_runtime_safety
from core.trading_session import TradingSessionStore
from core.tasks import BackgroundTaskManager
from core.rag import ExperienceDB
from agent.llm import llm
from agent.router import AgentRouter
from agent.tools import tools
from agent.soul import AGENT_SOUL

# ─── 日志 ───
Path("logs").mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        RotatingFileHandler(
            "logs/midas.log", maxBytes=10 * 1024 * 1024, backupCount=7, encoding="utf-8"
        ),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("midas")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("ib_insync").setLevel(logging.WARNING)
logging.getLogger("eventkit").setLevel(logging.WARNING)

# ─── 配置 ───
CONFIG_PATH = os.getenv("MIDAS_CONFIG", "config/strategy.yaml")
CONFIG = load_config(CONFIG_PATH)

EXECUTION_BROKER = str(CONFIG.get("execution", {}).get("broker", "ibkr")).strip().lower()
if EXECUTION_BROKER not in {"ibkr", "okx"}:
    raise ValueError("execution.broker 仅支持 ibkr 或 okx")

RUNTIME = load_runtime_safety(CONFIG)
TRADING_SESSION = TradingSessionStore(
    os.getenv("MIDAS_TRADING_SESSION", "data/trading_session.json")
)
MARKET_DATA_TYPE = 1 if RUNTIME.is_live else int(
    CONFIG.get("data", {}).get("market_data_type", 3)
)


def market_data_type_label(value: int) -> str:
    return {
        1: "实时请求（实际权限在下单前逐笔验证）",
        2: "冻结行情",
        3: "延迟行情",
        4: "延迟冻结行情",
    }.get(value, f"未知类型 {value}")


def new_york_date(now: datetime | None = None) -> str:
    """Return the NYSE business date independently of the server timezone."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(ET).strftime("%Y-%m-%d")


def execution_identity() -> tuple[str, str]:
    """Persistent authorization identity must follow the order-routing broker."""
    if EXECUTION_BROKER == "okx":
        environment = str(CONFIG.get("okx", {}).get("environment", "demo")).lower()
        return f"OKX-{environment.upper()}", f"okx-{environment}"
    return CONFIG.get("account", ""), RUNTIME.mode


def execution_symbols() -> list[str]:
    if state.trader and getattr(state.trader, "tradable_symbols", None):
        return list(state.trader.tradable_symbols)
    return list(CONFIG.get("symbols", []))


# ─── 全局状态 ───
class AppState:
    def __init__(self):
        self.started_at = datetime.now(timezone.utc)
        self.ib = IB()
        self.okx: OKXClient = None
        self.signals: SignalEngine = None
        self.trader = None
        self.experience: ExperienceDB = None
        self.router: AgentRouter = None
        self.scheduler: AsyncIOScheduler = None
        self.tg_app = None  # telegram.ext.Application
        self.loop: asyncio.AbstractEventLoop = None
        self.prepared = False
        self.ib_outage_active = False
        self.on_ib_disconnected = None
        self.on_ib_connected = None
        self.was_paused_before_disconnect = True
        self.shutting_down = False
        self.shutdown_complete = False
        self.stop_event = None
        self.background_tasks = BackgroundTaskManager(logger)
        self.startup_trading_status = "已暂停（尚未获得持续交易授权）"

state = AppState()


def grant_trading_authorization() -> None:
    account, mode = execution_identity()
    if not state.trader or not account:
        raise RuntimeError("交易组件或账户尚未就绪")
    TRADING_SESSION.grant(
        new_york_date(),
        account,
        mode,
        daily_start_balance=state.trader.daily_start_balance,
        daily_order_count=state.trader.daily_order_count,
        symbol_entry_counts=state.trader.daily_symbol_entries,
        symbol_cooldown_until={
            symbol: value.astimezone(timezone.utc).isoformat()
            for symbol, value in state.trader.symbol_cooldown_until.items()
        },
    )


def revoke_trading_authorization(reason: str) -> None:
    TRADING_SESSION.revoke(reason)


def update_trading_session(
    daily_start_balance: float,
    daily_order_count: int,
    symbol_entry_counts: dict,
    symbol_cooldown_until: dict,
) -> None:
    TRADING_SESSION.update_runtime(
        daily_start_balance=daily_start_balance,
        daily_order_count=daily_order_count,
        symbol_entry_counts=symbol_entry_counts,
        symbol_cooldown_until=symbol_cooldown_until,
    )


def split_telegram_text(text: str, limit: int = 3200) -> list[str]:
    """Split long Telegram text at paragraph/line boundaries without losing content."""
    value = str(text or "")
    if len(value) <= limit:
        return [value]
    chunks = []
    remaining = value
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n\n", 0, limit + 1)
        if cut < limit // 3:
            cut = remaining.rfind("\n", 0, limit + 1)
        if cut < limit // 3:
            cut = remaining.rfind(" ", 0, limit + 1)
        if cut < limit // 3:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return [chunk for chunk in chunks if chunk]


async def _send_telegram_with_retry(message: str, attempts: int = 3) -> None:
    """发送 Telegram 通知，并重试短暂的网络故障。"""
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not state.tg_app or not chat_id:
        return
    chunks = split_telegram_text(message)
    for index, chunk in enumerate(chunks):
        for attempt in range(1, attempts + 1):
            try:
                reply_markup = (
                    trade_control_markup()
                    if index == len(chunks) - 1
                    and state.trader
                    and should_attach_trade_controls(message)
                    else None
                )
                await state.tg_app.bot.send_message(
                    chat_id=chat_id,
                    text=format_push_card(chunk),
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                break
            except Exception as exc:
                logger.warning(
                    "Telegram 消息分段 %s/%s 发送失败（%s/%s）: %s",
                    index + 1, len(chunks), attempt, attempts, exc,
                )
                if attempt == attempts:
                    raise
                await asyncio.sleep(2 ** (attempt - 1))
    logger.info("Telegram 通知发送成功（%s 段）", len(chunks))


def tg_notify(message: str):
    """从主事件循环或 Agent 工作线程安全地调度 Telegram 通知。"""
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not state.tg_app or not chat_id or not state.loop or not state.loop.is_running():
        logger.warning("Telegram 尚未就绪，通知未发送")
        return None

    def schedule() -> None:
        state.background_tasks.create(
            _send_telegram_with_retry(message),
            name="telegram-send",
        )

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is state.loop:
        schedule()
    else:
        state.loop.call_soon_threadsafe(schedule)
    return None


def is_allowed_telegram_chat(chat_id) -> bool:
    """Fail closed: an unset whitelist must not expose trading controls."""
    raw = (os.getenv("TG_WHITELIST") or os.getenv("TELEGRAM_ALLOWED_CHAT_IDS")
           or os.getenv("TELEGRAM_CHAT_ID") or "")
    allowed = {value.strip() for value in raw.split(",") if value.strip()}
    return bool(allowed) and str(chat_id) in allowed


def format_push_card(message: str) -> str:
    """Render plain internal notifications as consistent Telegram HTML cards."""
    value = str(message or "").strip()
    if not value:
        return "📣 <b>Midas 通知</b>"
    if "<b>" in value or "<code>" in value:
        return value

    lines = [line.strip() for line in value.splitlines()]
    lines = [line for line in lines if line and set(line) not in ({"━"}, {"─"}, {"-"})]
    if not lines:
        return "📣 <b>Midas 通知</b>"
    title = html.escape(lines[0])
    body = []
    for line in lines[1:]:
        escaped = html.escape(line)
        separator = "：" if "：" in line else (":" if ":" in line else "")
        if separator:
            key, detail = line.split(separator, 1)
            if key.strip() and detail.strip():
                escaped = f"<b>{html.escape(key.strip())}{separator}</b>{html.escape(detail.strip())}"
        body.append(escaped)
    content = "\n".join(body)
    return (
        f"<b>{title}</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"{content}\n" if content else f"<b>{title}</b>\n"
    ) + "━━━━━━━━━━━━━━"


PAUSE_REASON_LABELS = {
    "operator_paused": "你通过 Telegram 暂停了自动交易",
    "operator_stopped": "你要求停止交易",
    "daily_loss_limit": "日内亏损达到风控上限",
    "account_balance_unavailable": "IBKR 账户净值暂不可用",
    "okx_compliance_restriction": "OKX 拒绝当前服务器地区交易股票永续（51155）",
    "broker_state_conflict": "IBKR 与本地持仓或订单状态冲突",
    "entry_partial_fill": "入场订单发生部分成交",
    "entry_partial_cancel": "部分成交后的入场订单被取消",
    "exit_order_failed": "平仓订单失败",
    "execution_quote_unavailable": "执行报价不可用",
    "partial_fill_protection_failed": "部分成交后的保护单校验失败",
    "fill_price_protection_failed": "实际成交价保护单重定位失败",
    "protective_order_missing": "持仓缺少有效保护单",
    "protective_orders_unreadable": "无法读取 IBKR 保护单",
    "restored_position_unprotected": "恢复的持仓缺少止损保护",
    "stop_modification_failed": "移动止损修改失败",
    "session_state_persist_failed": "持续交易授权无法安全保存",
}


def trading_pause_reason_label(reason: str) -> str:
    reason = str(reason or "").strip()
    if reason in PAUSE_REASON_LABELS:
        return PAUSE_REASON_LABELS[reason]
    if reason.startswith("restart_restore_failed:"):
        return "服务重启后的安全校验未通过"
    if reason.startswith("reconnect_restore_failed:"):
        return "IB Gateway 重连后的安全校验未通过"
    if reason.startswith("new_day_restore_failed:"):
        return "新交易日安全校验未通过"
    if reason == "operator_authorized":
        return "持续交易授权有效"
    return "尚未启用持续交易授权"


def should_attach_trade_controls(message: str) -> bool:
    return any(token in str(message) for token in (
        "已暂停",
        "暂停新开仓",
        "安全熔断",
        "风控熔断",
        "保持暂停",
        "连接异常断开",
        "交易授权存储异常",
    ))


def trade_control_markup():
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    active = bool(state.trader and not state.trader.paused)
    primary = (
        InlineKeyboardButton("⏸️ 暂停自动交易", callback_data="pause_trade")
        if active
        else InlineKeyboardButton("▶️ 重新校验并启动", callback_data="start_trade")
    )
    return InlineKeyboardMarkup([
        [primary],
        [InlineKeyboardButton("🔄 刷新运行状态", callback_data="refresh_trade")],
    ])


def trading_control_card(action_result: str = "") -> str:
    trader = state.trader
    ib_connected = bool(state.ib and state.ib.isConnected())
    auth_account, auth_mode = execution_identity()
    raw_session = TRADING_SESSION.load()
    authorized = bool(
        auth_account
        and TRADING_SESSION.authorized_intent(auth_account, auth_mode)
    )
    active = bool(trader and not trader.paused)
    if EXECUTION_BROKER == "ibkr" and state.ib_outage_active and authorized:
        trading_state = "🟡 临时暂停，IB 重连后自动恢复"
    elif active and authorized:
        trading_state = "🟢 已启动（持续授权）"
    elif active:
        trading_state = "🔴 状态异常：运行中但授权未持久化"
    else:
        trading_state = "⏸️ 已暂停"

    if EXECUTION_BROKER == "okx":
        mode_label = "🧪 OKX 模拟盘" if auth_mode == "okx-demo" else "💰 OKX 实盘"
    else:
        mode_label = "🧪 IBKR 模拟盘" if RUNTIME.mode == "paper" else "💰 IBKR 实盘"
    et_time = "尚未同步"
    market_state = "尚未同步"
    if state.signals:
        try:
            now = state.signals.et_now()
            et_time = now.strftime("%Y-%m-%d %H:%M:%S %Z")
            market_state = "🟢 常规交易中" if state.signals.is_market_hours(now) else "⚪ 非常规交易时段"
        except Exception:
            pass
    positions = len(trader.open_trades) if trader else 0
    daily_orders = int(getattr(trader, "daily_order_count", 0)) if trader else 0
    broker_status = (
        f"OKX API：{'🟢 已认证' if state.okx else '🔴 未初始化'}"
        if EXECUTION_BROKER == "okx"
        else f"IB Gateway：{'🟢 已连接' if ib_connected else '🔴 未连接'}"
    )
    risk_config = (
        CONFIG.get("okx", {}).get("risk", {})
        if EXECUTION_BROKER == "okx"
        else CONFIG.get("risk", CONFIG)
    )
    reason = trading_pause_reason_label(raw_session.get("reason", ""))
    result_line = f"\n<b>操作结果：</b>{html.escape(action_result)}\n" if action_result else ""
    return (
        "🎛️ <b>Midas 交易控制台</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"运行环境：{mode_label}\n"
        f"执行通道：{EXECUTION_BROKER.upper()}\n"
        f"{broker_status}\n"
        f"自动交易：{trading_state}\n"
        f"持续授权：{'🟢 有效' if authorized else '⚪ 未启用'}\n"
        f"最近状态：{html.escape(reason)}\n"
        f"市场状态：{market_state}\n"
        f"美东时间：<code>{html.escape(et_time)}</code>\n"
        f"当前持仓：{positions} / {risk_config.get('max_concurrent_positions', 0)}\n"
        f"今日开仓：{daily_orders} 笔"
        f"{result_line}"
        "━━━━━━━━━━━━━━\n"
        "ℹ️ 暂停按钮只停止新开仓；已有持仓仍由止损/止盈保护。"
    )


def update_heartbeat() -> None:
    """Expose event-loop liveness to the out-of-process health monitor."""
    try:
        Path("data/heartbeat").touch()
    except OSError as exc:
        logger.warning("更新健康心跳失败: %s", exc)


# ─── 核心初始化 ───
async def init_okx_core():
    """Initialize the standalone OKX runtime without connecting to IB Gateway."""
    okx_environment = str(CONFIG.get("okx", {}).get("environment", "demo")).lower()
    if okx_environment != "demo":
        raise RuntimeError("Mac/standalone release only permits OKX demo trading")

    state.signals = SignalEngine(None, CONFIG, require_fresh_bars=True)
    state.okx = OKXClient.from_env(okx_environment)
    state.trader = OKXTrader(
        state.okx,
        state.signals,
        CONFIG,
        notifier=tg_notify,
        authorization_revoker=revoke_trading_authorization,
        session_state_updater=update_trading_session,
    )
    logger.info(
        "独立执行通道=OKX environment=%s margin=%s leverage=%sx symbols=%s",
        state.okx.environment,
        state.trader.margin_mode,
        state.trader.leverage,
        ",".join(state.trader.tradable_symbols),
    )

    state.experience = ExperienceDB("data/experience.db")
    state.trader.experience = state.experience
    state.signals.experience = state.experience
    if state.router is None:
        state.router = AgentRouter()
        state.router.scheduler = state.scheduler
    state.router.experience = state.experience

    logger.info("OKX 信号数据预热中...")
    try:
        ready = await asyncio.wait_for(asyncio.to_thread(state.signals.warmup), timeout=45)
    except Exception as exc:
        logger.warning("信号层预热超时或失败: %s", exc)
        ready = 0
    try:
        preheated = await asyncio.wait_for(
            state.trader.preheat_async(
                timeout=25,
                should_stop=lambda: state.shutting_down,
            ),
            timeout=30,
        )
    except Exception as exc:
        logger.warning("OKX 执行报价预热失败: %s", exc)
        preheated = False
    logger.info(
        "OKX 预热完成: signals=%s/%s execution=%s (%s/%s)",
        ready,
        len(CONFIG["symbols"]),
        preheated,
        state.trader._preheat_data_count,
        len(state.trader.tradable_symbols),
    )

    tools.ib = None
    tools.trader = state.trader
    tools.signals = state.signals
    tools.experience = state.experience
    tools.scheduler = state.scheduler
    tools.config = CONFIG
    tools.config_path = CONFIG_PATH
    tools.on_trading_enabled = grant_trading_authorization
    tools.on_trading_disabled = revoke_trading_authorization

    state.prepared = True
    try:
        state.trader.sync_positions_from_broker()
    except Exception as exc:
        logger.warning("启动同步 OKX 持仓失败: %s", exc)

    current_trading_date = new_york_date()
    raw_session = TRADING_SESSION.load()
    auth_account, auth_mode = execution_identity()
    saved_session = TRADING_SESSION.authorized_intent(auth_account, auth_mode)
    logger.info(
        "TRADING_AUTH_STARTUP present=%s authorized=%s mode_match=%s account_match=%s",
        bool(saved_session),
        raw_session.get("authorized") is True,
        raw_session.get("mode") == auth_mode,
        raw_session.get("account_fingerprint")
        == TRADING_SESSION._account_fingerprint(auth_account),
    )
    if saved_session:
        same_day = saved_session.get("trading_date") == current_trading_date
        state.trader.daily_start_balance = (
            float(saved_session.get("daily_start_balance", 0) or 0) if same_day else 0.0
        )
        state.trader.daily_order_count = (
            int(saved_session.get("daily_order_count", 0) or 0) if same_day else 0
        )
        state.trader.daily_symbol_entries = (
            {
                str(symbol).upper(): max(0, int(count))
                for symbol, count in saved_session.get("symbol_entry_counts", {}).items()
            }
            if same_day else {}
        )
        state.trader.symbol_cooldown_until = {}
        if same_day:
            for symbol, value in saved_session.get("symbol_cooldown_until", {}).items():
                try:
                    parsed = datetime.fromisoformat(str(value))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    if parsed > datetime.now(timezone.utc):
                        state.trader.symbol_cooldown_until[str(symbol).upper()] = parsed
                except (TypeError, ValueError):
                    logger.warning("忽略损坏的 %s 冷却时间: %r", symbol, value)
        restored, restore_message = state.trader.enable_trading()
        if restored:
            grant_trading_authorization()
            state.startup_trading_status = "已自动恢复 OKX 模拟盘持续授权 🚀"
        else:
            revoke_trading_authorization(f"restart_restore_failed:{restore_message}")
            state.startup_trading_status = f"恢复授权失败，保持暂停：{restore_message}"
    logger.info("Midas OKX 独立版就绪")


async def init_core():
    """初始化 IB 连接 + 预热 + 策略引擎"""
    if EXECUTION_BROKER == "okx":
        await init_okx_core()
        return
    logger.info("连接 IB...")
    await state.ib.connectAsync(
        host=os.getenv("IBKR_HOST", "127.0.0.1"),
        port=RUNTIME.port,
        clientId=int(os.getenv("IBKR_CLIENT_ID", str(CONFIG.get("ib_client_id", 1)))),
        readonly=RUNTIME.readonly,
    )
    logger.info("IB 已连接")

    # 实盘不允许自动选择账户；账户、运行模式、端口和人工确认必须一致。
    configured_account = CONFIG.get("account", "")
    accounts = state.ib.managedAccounts()
    connected_account = configured_account or (accounts[0] if accounts else "")
    if connected_account and connected_account not in accounts:
        raise ValueError(f"配置账户不在 IB 可管理账户列表中: {masked_account(connected_account)}")
    validate_runtime_safety(
        RUNTIME,
        configured_account=configured_account,
        connected_account=connected_account,
        paper_only=CONFIG.get("paper_only", True),
    )
    CONFIG["account"] = connected_account

    # IB 行情请求类型独立于策略行情源；账户与订单始终由 IBKR 处理。
    state.ib.reqMarketDataType(MARKET_DATA_TYPE)
    logger.info(
        "运行模式=%s 账户=%s API端口=%s API只读=%s 行情类型=%s",
        RUNTIME.mode,
        masked_account(CONFIG["account"]),
        RUNTIME.port,
        RUNTIME.readonly,
        market_data_type_label(MARKET_DATA_TYPE),
    )
    try:
        await asyncio.wait_for(
            state.ib.accountSummaryAsync(CONFIG["account"]),
            timeout=10,
        )
    except Exception as exc:
        logger.warning("账户摘要预加载失败，将使用连接时缓存: %s", exc)
    try:
        state.ib.reqPnL(CONFIG["account"])
    except Exception as exc:
        logger.warning("账户日内盈亏订阅失败，将保留本地成交统计: %s", exc)

    def on_disconnected():
        if state.prepared and not state.shutting_down and not state.ib_outage_active:
            state.ib_outage_active = True
            logger.warning("IB Gateway 断开连接！")
            if state.trader and EXECUTION_BROKER == "ibkr":
                state.was_paused_before_disconnect = state.trader.paused
                state.trader.paused = True
            strategy_line = (
                "策略引擎：已自动触发安全熔断 ⏸️"
                if EXECUTION_BROKER == "ibkr"
                else "OKX 执行：不受影响，继续按独立风控运行 🟢"
            )
            msg = (
                "🔴 [连接异常断开]\n"
                "━━━━━━━━━━━━━━\n"
                "检测到 IB Gateway 失去连接！\n"
                f"{strategy_line}\n"
                "重连机制：正在后台持续尝试重连...\n"
                "━━━━━━━━━━━━━━\n"
                "💡 IBKR 执行模式恢复后会自动校验；OKX 模式无需等待 IB"
            )
            tg_notify(msg)

    def on_connected():
        if state.prepared and not state.shutting_down and state.ib_outage_active:
            state.ib_outage_active = False
            logger.info("IB Gateway 重新连接成功！")
            if state.trader and EXECUTION_BROKER == "ibkr":
                auth_account, auth_mode = execution_identity()
                authorization = TRADING_SESSION.authorized_intent(
                    auth_account, auth_mode
                )
                if authorization:
                    restored, restore_message = state.trader.enable_trading()
                    if restored:
                        grant_trading_authorization()
                        state_str = "已通过安全校验并自动恢复 🚀"
                    else:
                        revoke_trading_authorization(
                            f"reconnect_restore_failed:{restore_message}"
                        )
                        state_str = f"恢复失败，保持暂停：{restore_message} ⏸️"
                else:
                    state.trader.paused = True
                    state_str = "无持续交易授权，保持暂停 ⏸️"
            else:
                state_str = (
                    "OKX 执行保持独立运行"
                    if state.trader and EXECUTION_BROKER == "okx"
                    else "交易引擎初始化中"
                )
            msg = (
                "🟢 [连接已恢复]\n"
                "━━━━━━━━━━━━━━\n"
                "IB Gateway 重新连接成功！\n"
                f"机器人状态：{state_str}\n"
                "━━━━━━━━━━━━━━"
            )
            tg_notify(msg)

    state.ib.disconnectedEvent += on_disconnected
    state.ib.connectedEvent += on_connected
    state.on_ib_disconnected = on_disconnected
    state.on_ib_connected = on_connected

    # 初始化各组件
    state.signals = SignalEngine(
        state.ib,
        CONFIG,
        require_fresh_bars=(RUNTIME.is_live or EXECUTION_BROKER == "okx"),
    )
    logger.info("策略行情源=%s", state.signals.market_data_label)
    if EXECUTION_BROKER == "okx":
        okx_environment = str(CONFIG.get("okx", {}).get("environment", "demo")).lower()
        if okx_environment != "demo":
            raise RuntimeError("当前部署强制 OKX environment=demo；实盘切换必须单独审计")
        state.okx = OKXClient.from_env(okx_environment)
        state.trader = OKXTrader(
            state.okx,
            state.signals,
            CONFIG,
            notifier=tg_notify,
            authorization_revoker=revoke_trading_authorization,
            session_state_updater=update_trading_session,
        )
        logger.info(
            "执行通道=OKX environment=%s margin=%s leverage=%sx symbols=%s",
            state.okx.environment,
            state.trader.margin_mode,
            state.trader.leverage,
            ",".join(state.trader.tradable_symbols),
        )
    else:
        state.trader = DayTrader(
            state.ib,
            CONFIG["account"],
            state.signals,
            CONFIG,
            notifier=tg_notify,
            runtime=RUNTIME,
            authorization_revoker=revoke_trading_authorization,
            session_state_updater=update_trading_session,
        )
    state.experience = ExperienceDB("data/experience.db")
    state.trader.experience = state.experience  # 注入经验库引用，供 _record_exit 使用
    state.signals.experience = state.experience  # 相似历史场景仅以限幅辅助分数参与决策

    # Agent 路由（若已提前初始化则只补 experience），必须在预热前，否则预热期间收消息会报 NoneType 错
    if state.router is None:
        state.router = AgentRouter()
        state.router.scheduler = state.scheduler
    state.router.experience = state.experience

    # 预热
    logger.info("数据预热中...")
    try:
        ready = await asyncio.wait_for(asyncio.to_thread(state.signals.warmup), timeout=30)
    except Exception as e:
        logger.warning(f"信号层预热超时或失败 (周末正常): {e}")
        ready = 0
    logger.info(f"信号层就绪品种: {ready}/{len(CONFIG['symbols'])}")

    try:
        preheated = await asyncio.wait_for(
            state.trader.preheat_async(
                timeout=25,
                should_stop=lambda: state.shutting_down,
            ),
            timeout=30,
        )
    except Exception as e:
        logger.warning(f"交易组件预热超时或失败 (周末正常): {e}")
        preheated = False
    logger.info(
        "数据预热完成: %s（执行报价就绪 %s/%s）",
        preheated,
        state.trader._preheat_data_count,
        len(getattr(state.trader, "tradable_symbols", CONFIG["symbols"])),
    )

    # 工具注入
    tools.ib = state.ib
    tools.trader = state.trader
    tools.signals = state.signals
    tools.experience = state.experience
    tools.scheduler = state.scheduler
    tools.config = CONFIG
    tools.config_path = CONFIG_PATH
    tools.on_trading_enabled = grant_trading_authorization
    tools.on_trading_disabled = revoke_trading_authorization

    state.prepared = True

    # 启动时从实际执行 broker 同步已有持仓（防重启丢状态）
    try:
        state.trader.sync_positions_from_ib()
    except Exception as e:
        logger.warning(f"启动同步持仓失败: {e}")

    current_trading_date = new_york_date()
    raw_session = TRADING_SESSION.load()
    auth_account, auth_mode = execution_identity()
    saved_session = TRADING_SESSION.authorized_intent(auth_account, auth_mode)
    logger.info(
        "TRADING_AUTH_STARTUP present=%s authorized=%s mode_match=%s account_match=%s",
        bool(saved_session),
        raw_session.get("authorized") is True,
        raw_session.get("mode") == auth_mode,
        raw_session.get("account_fingerprint")
        == TRADING_SESSION._account_fingerprint(auth_account),
    )
    if saved_session:
        same_day = saved_session.get("trading_date") == current_trading_date
        state.trader.daily_start_balance = (
            float(saved_session.get("daily_start_balance", 0) or 0) if same_day else 0.0
        )
        state.trader.daily_order_count = (
            int(saved_session.get("daily_order_count", 0) or 0) if same_day else 0
        )
        state.trader.daily_symbol_entries = (
            {
                str(symbol).upper(): max(0, int(count))
                for symbol, count in saved_session.get("symbol_entry_counts", {}).items()
            }
            if same_day else {}
        )
        state.trader.symbol_cooldown_until = {}
        if same_day:
            for symbol, value in saved_session.get("symbol_cooldown_until", {}).items():
                try:
                    parsed = datetime.fromisoformat(str(value))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    if parsed > datetime.now(timezone.utc):
                        state.trader.symbol_cooldown_until[str(symbol).upper()] = parsed
                except (TypeError, ValueError):
                    logger.warning("忽略损坏的 %s 冷却时间: %r", symbol, value)
        restored, restore_message = state.trader.enable_trading()
        if restored:
            grant_trading_authorization()
            state.startup_trading_status = "已自动恢复持续交易授权 🚀"
            logger.warning("TRADING_AUTH_RESTORED 已从持久会话自动恢复持续交易授权")
        else:
            revoke_trading_authorization(f"restart_restore_failed:{restore_message}")
            state.startup_trading_status = f"恢复授权失败，保持暂停：{restore_message}"
            logger.critical("TRADING_AUTH_RESTORE_FAILED: %s", restore_message)

    logger.info("Midas 就绪")


# ─── 定时任务 ───
async def _fetch_and_score(symbols: list):
    try:
        normalized = [str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()]
        try:
            articles = await asyncio.to_thread(
                state.signals.market_news,
                normalized,
                min(50, max(10, len(normalized) * 3)),
            )
        except Exception as exc:
            for sym in normalized:
                state.signals.set_news_bias(sym, 0.5)
            logger.warning("Alpaca 新闻获取失败，相关品种新闻层已置为中性: %s", exc)
            return

        title_map = {sym: [] for sym in normalized}
        for article in articles:
            for sym in article.symbols:
                if sym in title_map and len(title_map[sym]) < 3:
                    title_map[sym].append(article.headline)
        news_summaries = {
            sym: " | ".join(titles)
            for sym, titles in title_map.items()
            if titles
        }
        for sym in normalized:
            if sym not in news_summaries:
                state.signals.set_news_bias(sym, 0.5)
        if not news_summaries:
            logger.info("Alpaca 未返回相关品种新闻，新闻层保持中性")
            return

        prompt = (
            f"今天日期 {new_york_date()}。\n"
            f"请分析以下美股品种的短期情绪 bias (0-1分)，0=强烈看空，1=强烈看多。\n"
            f"近期新闻提示：\n"
        )
        for sym, n in news_summaries.items():
            prompt += f"- {sym}: {n}\n"
        prompt += "\n返回纯 JSON 格式: {\"AAPL\": 0.6, \"TSLA\": 0.3}"

        results = await asyncio.to_thread(llm.analyze_dual, prompt, 30.0)

        import json, re as _re
        bias_map = {}

        for m_name, resp in results.items():
            if resp:
                parsed = llm.extract_json(resp)
                if parsed:
                    for sym, val in parsed.items():
                        try:
                            symbol = str(sym).strip().upper()
                            number = float(val)
                            if symbol in news_summaries and math.isfinite(number):
                                bias_map.setdefault(symbol, []).append(
                                    min(1.0, max(0.0, number))
                                )
                        except (ValueError, TypeError):
                            pass
                else:
                    logger.warning(f"动态分析 {m_name} JSON 解析失败, 原始响应: {resp[:100]}")

        if bias_map:
            avg_map = {}
            for sym, vals in bias_map.items():
                if not vals:
                    continue
                avg = sum(vals) / len(vals)
                state.signals.set_news_bias(sym, avg)
                avg_map[sym] = round(avg, 2)
            logger.info(f"动态 bias 已更新(双模型平均): {avg_map}")
        else:
            for sym in news_summaries:
                state.signals.set_news_bias(sym, 0.5)
            logger.warning("动态 bias 没有可用数值，新闻层已回退为中性")
    except Exception as e:
        logger.warning(f"动态分析失败: {e}")

async def job_dynamic_bias():
    """动态双模型 Bias 打分 (盘中每2小时触发)"""
    if not state.prepared:
        return
    logger.info("开始双大模型动态 Bias 分析...")
    await _fetch_and_score(CONFIG["symbols"])

async def job_dynamic_bias_single(sym: str):
    """单个品种异动打分"""
    logger.info(f"开始对异动品种 {sym} 进行双模型快速评估...")
    await _fetch_and_score([sym])


async def job_intraday_scan():
    """盘中信号扫描"""
    if not state.prepared:
        return
    schedule_conf = CONFIG.get("schedule", {})
    if not SignalEngine.is_entry_window(
        start=_parse_hhmm(schedule_conf.get("entry_start", "9:35"), dtime(9, 35)),
        minutes_before_close=int(schedule_conf.get("force_exit_minutes_before_close", 10)),
    ):
        return

    for sym in execution_symbols():
        # 放量异动检测 -> 临时更新 bias
        try:
            bars = state.signals._get_bars(sym, 50)
            if bars and len(bars) >= 50:
                volumes = [b.volume for b in bars]
                current_vol = volumes[-1]
                sma_vol = sum(volumes[-50:]) / 50.0
                if sma_vol > 0 and current_vol > sma_vol * 3.0:
                    # 避免对同一只股票过于频繁触发
                    last_bias_time = getattr(state.signals, f"_last_bias_{sym}", 0)
                    if time.time() - last_bias_time > 1800:  # 30 分钟内不重复触发
                        setattr(state.signals, f"_last_bias_{sym}", time.time())
                        logger.info(f"{sym} 盘中放量异动 (当前: {current_vol}, 均量: {sma_vol:.0f})，触发双模型实时评估...")
                        state.background_tasks.create(
                            job_dynamic_bias_single(sym),
                            name=f"dynamic-bias-{sym}",
                        )
        except Exception as e:
            logger.warning(f"放量检测异常: {e}")

        result = state.signals.evaluate(sym)
        score = result.get("score", 0)

        action_result = "未达到自动开仓阈值"
        executed = False
        direction = "none"
        if result.get("strong_buy", False):
            # 强信号 → 通知 + 自动开仓
            direction = "long"
            action_result = state.trader.execute_signal(
                sym, "long", f"信号分数 {score:.2f} layers={result.get('layers', {})}",
                signal_context=result,
            )
            executed = action_result.startswith("已提交")
            logger.info(f"强买入信号: {action_result}")
        elif result.get("strong_sell", False):
            direction = "short"
            action_result = state.trader.execute_signal(
                sym, "short", f"空头信号分数 {score:.2f} layers={result.get('layers', {})}",
                signal_context=result,
            )
            executed = action_result.startswith("已提交")
            logger.info("强做空信号: %s", action_result)
        elif result.get("buy_signal", score >= float(
            CONFIG.get("signal_thresholds", {}).get("light_buy", 0.50)
        )):
            direction = "long_watch"
            logger.info(f"弱多头信号 {sym}: {score:.3f}")
        elif result.get("sell_signal", False):
            direction = "short_watch"
            logger.info("弱空头信号 %s: %.3f", sym, score)

        scene_text = f"{sym} score={score:.3f} layers={result.get('layers', {})}"
        try:
            state.experience.record_signal_scene({
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "symbol": sym,
                "score": score,
                "layers": result.get("layers", {}),
                "direction": direction,
                "action_result": action_result,
                "executed": executed,
                "scene_vector": scene_text,
            })
        except Exception as exc:
            logger.warning("记录 %s 信号场景失败: %s", sym, exc)

    # 移动止损更新
    state.trader.update_trailing_stops()

    # 风控检查
    state.trader.check_daily_stop()



async def job_force_exit():
    """在 NYSE 当日收盘前按配置提前平仓；提前收盘日会自动前移。"""
    if not state.prepared or not state.trader:
        return
    minutes_before_close = int(
        CONFIG.get("schedule", {}).get("force_exit_minutes_before_close", 10)
    )
    if SignalEngine.is_force_exit_due(minutes_before_close=minutes_before_close):
        count = state.trader.force_exit_all()
        if count:
            logger.warning("尾盘强平已触发：%s 笔持仓", count)


async def job_daily_review():
    """盘后复盘 (16:30)"""
    if not state.prepared:
        return

    # 记录当日总盈亏；佣金报告若异常延迟，盘后按已收到金额完成归档。
    state.trader.flush_pending_commissions(force=True)
    today = new_york_date()
    pnl = state.trader.reconcile_daily_pnl()
    summary = state.experience.get_pnl_summary(days=1)
    signal_summary = state.experience.get_signal_summary(
        today,
        float(CONFIG.get("signal_thresholds", {}).get("strong_buy", 0.70)),
        float(CONFIG.get("signal_thresholds", {}).get("strong_sell", 0.30)),
    )
    win_rate_str = summary.get("win_rate", "0%").strip('%')
    win_rate = float(win_rate_str) / 100 if win_rate_str else 0.0
    total_trades = summary.get("total_trades", 0)
    symbols = summary.get("symbols", [])
    symbols_str = ", ".join(symbols) if symbols else "无"

    state.experience.record_daily_pnl(today, pnl, total_trades, win_rate)

    try:
        review = await asyncio.to_thread(state.router.daily_review_with_llm)
    except Exception as e:
        review = f"复盘生成失败: {e}"

    logger.info(f"盘后复盘: {review[:200]}...")

    emoji = "🟩" if pnl > 0 else "🟥"
    top_scores = ", ".join(
        f"{symbol} {score:.3f}" for symbol, score in signal_summary["top_symbols"]
    ) or "无"
    header = (
        f"📝 <b>Midas · 盘后复盘与总结</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"今日总盈亏：${pnl:+.2f} {emoji}\n"
        f"今日交易笔数：{total_trades} 笔\n"
        f"今日胜率：{win_rate*100:.1f}%\n"
        f"今日交易标的：{symbols_str}\n"
        f"信号观察数：{signal_summary['observations']} 条\n"
        f"多头最高分：{signal_summary['max_score']:.3f}\n"
        f"空头最低分：{signal_summary['min_score']:.3f}\n"
        f"双向强信号次数：{signal_summary['strong_count']} 次\n"
        f"双向临界信号(距阈值0.05内)：{signal_summary['near_count']} 次\n"
        f"偏离中性最强标的：{html.escape(top_scores)}\n"
        f"━━━━━━━━━━━━━━\n"
    )

    # 推送到 Telegram
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if state.tg_app and chat_id:
        try:
            review_chunks = split_telegram_text(review, limit=2800)
            for index, chunk in enumerate(review_chunks):
                prefix = header if index == 0 else "📝 <b>盘后复盘（续）</b>\n━━━━━━━━━━━━━━\n"
                await state.tg_app.bot.send_message(
                    chat_id=chat_id,
                    text=prefix + tg_html(chunk),
                    parse_mode='HTML',
                    disable_web_page_preview=True,
                )
        except Exception as e:
            logger.warning(f"盘后复盘推送失败: {e}")

async def job_morning_card():
    """早盘交互卡片 (09:15)"""
    if not state.prepared or not state.tg_app:
        return
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not chat_id:
        return

    try:
        balance = state.trader._get_balance()
        status = (
            "🟢 已认证" if EXECUTION_BROKER == "okx" and state.okx
            else ("🟢 正常" if state.ib.isConnected() else "🔴 未连接")
        )
        risk_config = (
            CONFIG.get("okx", {}).get("risk", {})
            if EXECUTION_BROKER == "okx"
            else CONFIG.get("risk", CONFIG)
        )
        broker_label = "OKX API" if EXECUTION_BROKER == "okx" else "IB Gateway"

        msg = (
            f"🌅 <b>Midas · 早盘概览</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"<b>当前总资金：</b>${balance:,.2f}\n"
            f"<b>{broker_label}：</b>{status}\n"
            f"<b>风控最大日损：</b>{risk_config.get('max_daily_loss_pct', 0.03)*100:.2f}%\n"
            f"<b>自动交易：</b>{'🟢 已启动（持续授权）' if state.trader and not state.trader.paused else '⏸️ 已暂停'}\n"
            f"━━━━━━━━━━━━━━\n"
            f"可使用下方按钮查看或调整运行状态。"
        )

        await state.tg_app.bot.send_message(
            chat_id=chat_id,
            text=msg,
            reply_markup=trade_control_markup(),
            parse_mode='HTML'
        )
    except Exception as e:
        logger.warning(f"发送早盘卡片失败: {e}")


async def job_weekly_weights():
    """Generate a bounded weekly candidate; never mutate trading weights unattended."""
    if not state.prepared:
        return
    adaptation = CONFIG.get("adaptation", {})
    proposal_result = state.experience.create_weight_proposal(
        current_weights=state.signals.WEIGHTS,
        days=int(adaptation.get("learning_lookback_days", 90)),
        min_trades=int(adaptation.get("min_attributed_trades", 30)),
        max_step=float(adaptation.get("max_weight_step", 0.05)),
    )
    if not proposal_result.get("created"):
        logger.info("周度权重候选未生成: %s", proposal_result.get("reason"))
        return
    proposal = proposal_result["proposal"]
    current_text = ", ".join(
        f"{key}={value:.3f}" for key, value in proposal["current_weights"].items()
    )
    suggested_text = ", ".join(
        f"{key}={value:.3f}" for key, value in proposal["suggested_weights"].items()
    )
    tg_notify(
        "🧠 [OKX 策略进化候选]\n"
        "━━━━━━━━━━━━━━\n"
        f"候选ID：{proposal['proposal_id']}\n"
        f"有效样本：{proposal['sample_size']} 笔净盈亏成交\n"
        f"当前权重：{current_text}\n"
        f"候选权重：{suggested_text}\n"
        "状态：等待人工确认，不会自动应用\n"
        "可询问 Agent 查看详情、批准或拒绝该候选。"
    )


def tg_html(text: str) -> str:
    text = html.escape(text)
    # Code blocks
    text = re.sub(r'```(?:\w+)?\n(.*?)\n?```', r'<pre><code>\1</code></pre>', text, flags=re.DOTALL)
    text = re.sub(r'```(.*?)```', r'<pre><code>\1</code></pre>', text, flags=re.DOTALL)
    # Inline code
    text = re.sub(r'`([^`\n]+)`', r'<code>\1</code>', text)
    # Bold
    text = re.sub(r'\*\*([^\n]+?)\*\*', r'<b>\1</b>', text)
    # Italic (ignores bullet points by checking spaces)
    text = re.sub(
        r'(?<!\*)\*(?!\s|\*)([^\n]*?)(?<!\s|\*)\*(?!\*)',
        r'<i>\1</i>',
        text,
    )
    # Bullet points (convert * to •)
    text = re.sub(r'^\s*\*\s+', '• ', text, flags=re.MULTILINE)
    text = re.sub(r'^\s*-\s+', '• ', text, flags=re.MULTILINE)
    # Headers (convert # to bold)
    text = re.sub(r'^\s*#{1,3}\s+(.*)$', r'<b>\1</b>', text, flags=re.MULTILINE)
    return text

# ─── Telegram Bot ───
async def start_tg_bot():
    """启动 Telegram Bot（可选）"""
    try:
        from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
        from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters

        tg_token = os.getenv("TELEGRAM_BOT_TOKEN")
        if not tg_token:
            logger.info("未设置 TELEGRAM_BOT_TOKEN，跳过 Telegram")
            return

        async def handle_message(update: Update, context):
            text = update.message.text
            chat_id = update.effective_chat.id

            # 白名单检查
            if not is_allowed_telegram_chat(chat_id):
                logger.warning(f"拒绝非白名单用户的 Telegram 访问: {chat_id}")
                return

            async def keep_typing():
                try:
                    while True:
                        await context.bot.send_chat_action(chat_id=chat_id, action='typing')
                        await asyncio.sleep(4)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            typing_task = asyncio.create_task(keep_typing())

            try:
                try:
                    reply = await asyncio.to_thread(state.router.process, text)
                except Exception as exc:
                    logger.exception("Telegram Agent 处理失败: %s", exc)
                    reply = "处理消息时发生异常，请稍后重试。"
            finally:
                typing_task.cancel()
                await asyncio.gather(typing_task, return_exceptions=True)

            chunks = split_telegram_text(reply)
            for chunk in chunks:
                formatted = tg_html(chunk)
                try:
                    await update.message.reply_text(formatted, parse_mode='HTML')
                except Exception as e:
                    logger.warning(f"HTML parse error: {e}")
                    await update.message.reply_text(chunk, parse_mode=None)

        async def show_trade_panel(update: Update, action_result: str = "", *, edit: bool = False):
            text = trading_control_card(action_result)
            markup = trade_control_markup()
            if edit and update.callback_query:
                await update.callback_query.edit_message_text(
                    text=text,
                    parse_mode="HTML",
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
            elif update.message:
                await update.message.reply_text(
                    text=text,
                    parse_mode="HTML",
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )

        async def handle_trade_command(update: Update, context):
            chat_id = update.effective_chat.id
            if not is_allowed_telegram_chat(chat_id):
                logger.warning("拒绝非白名单用户访问交易控制台: %s", chat_id)
                return
            await show_trade_panel(update)

        async def handle_callback(update: Update, context):
            query = update.callback_query
            chat_id = update.effective_chat.id

            # 白名单检查
            if not is_allowed_telegram_chat(chat_id):
                logger.warning(f"拒绝非白名单用户的 Telegram 回调访问: {chat_id}")
                try:
                    await query.answer("无权操作", show_alert=True)
                except Exception as exc:
                    logger.info("Telegram 过期回调已忽略: %s", exc)
                return

            try:
                await query.answer()
            except Exception as exc:
                logger.info("Telegram 过期回调已忽略: %s", exc)
                return
            logger.info(f"收到 Telegram 按钮点击: {query.data}")
            if query.data == "start_trade":
                if not state.trader:
                    await show_trade_panel(update, "交易引擎尚未初始化", edit=True)
                    return
                ok, message = state.trader.enable_trading()
                if ok:
                    try:
                        grant_trading_authorization()
                    except Exception as exc:
                        state.trader.paused = True
                        ok = False
                        message = f"无法持久保存交易授权 ({exc})"
                if ok:
                    logger.info("已切换为持续允许交易状态")
                    result = "✅ 安全校验通过，持续交易授权已启用"
                else:
                    logger.warning("拒绝启动交易: %s", message)
                    result = f"⛔ 启动失败：{message}"
                await show_trade_panel(update, result, edit=True)
            elif query.data == "pause_trade":
                if state.trader:
                    state.trader.paused = True
                revoke_trading_authorization("operator_paused")
                logger.info("已切换为暂停交易状态")
                await show_trade_panel(
                    update,
                    "⏸️ 已暂停新开仓；已有持仓不会被强制平仓，保护单继续有效",
                    edit=True,
                )
            elif query.data == "refresh_trade":
                await show_trade_panel(update, "🔄 状态已刷新", edit=True)

        app = Application.builder().token(tg_token).build()
        state.tg_app = app
        app.add_handler(CommandHandler("start", handle_trade_command))
        app.add_handler(CommandHandler("trade", handle_trade_command))
        app.add_handler(CommandHandler("status", handle_trade_command))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
        app.add_handler(CallbackQueryHandler(handle_callback))
        async def handle_telegram_error(update, context):
            logger.warning("Telegram 更新处理异常: %s", context.error)

        app.add_error_handler(handle_telegram_error)
        await app.initialize()
        await app.start()
        await app.updater.start_polling()
        await app.bot.set_my_commands([
            ("trade", "打开交易控制台"),
            ("status", "查看交易与连接状态"),
        ])
        logger.info("Telegram Bot 已启动")
    except ImportError:
        logger.info("python-telegram-bot 未安装，跳过 Telegram")
    except Exception as e:
        logger.warning(f"Telegram Bot 启动失败: {e}")


# ─── Scheduler 配置 ───
SCHEDULER_TIMEZONE = "America/New_York"


def _parse_hhmm(value, default: dtime) -> dtime:
    """Parse a YAML H:MM value without silently accepting invalid schedules."""
    try:
        hour_text, minute_text = str(value).strip().split(":", 1)
        return dtime(int(hour_text), int(minute_text))
    except (TypeError, ValueError):
        logger.warning("无效的定时时间 %r，使用默认值 %s", value, default.strftime("%H:%M"))
        return default


def _parse_weekly(value) -> tuple[str, dtime]:
    try:
        weekday, clock = str(value).strip().split(None, 1)
        weekday = weekday.lower()
        if weekday not in {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}:
            raise ValueError("invalid weekday")
        return weekday, _parse_hhmm(clock, dtime(12, 0))
    except (TypeError, ValueError):
        logger.warning("无效的周任务时间 %r，使用默认值 sat 12:00", value)
        return "sat", dtime(12, 0)


def setup_scheduler(config=None):
    config = config or CONFIG
    schedule_conf = config.get("schedule", {})
    scheduler_timezone = schedule_conf.get("timezone", SCHEDULER_TIMEZONE)
    if scheduler_timezone != SCHEDULER_TIMEZONE:
        raise ValueError(
            f"Midas 美股任务时区必须为 {SCHEDULER_TIMEZONE}，当前为 {scheduler_timezone}"
        )
    sched = AsyncIOScheduler(timezone=scheduler_timezone)

    premarket_time = _parse_hhmm(
        schedule_conf.get("premarket_analysis", "9:00"), dtime(9, 0)
    )
    default_bias_hours = list(range(premarket_time.hour, 16, 2))
    bias_hours = schedule_conf.get("dynamic_bias_hours", default_bias_hours)
    if isinstance(bias_hours, str):
        bias_hours = [part.strip() for part in bias_hours.split(",") if part.strip()]
    bias_hours = ",".join(str(int(hour)) for hour in bias_hours)
    scan_minutes = max(1, min(30, int(schedule_conf.get("intraday_scan", 5))))
    morning_time = _parse_hhmm(schedule_conf.get("morning_card", "8:15"), dtime(8, 15))
    review_time = _parse_hhmm(schedule_conf.get("daily_review", "16:30"), dtime(16, 30))
    weekly_day, weekly_time = _parse_weekly(schedule_conf.get("weekly_weights", "sat 12:00"))

    # 动态 bias 分析 (每 2 小时)
    sched.add_job(
        job_dynamic_bias,
        CronTrigger(
            hour=bias_hours,
            minute=premarket_time.minute,
            day_of_week="mon-fri",
            timezone=scheduler_timezone,
        ),
        id="dynamic_bias",
        name="动态Bias分析",
        replace_existing=True,
    )

    # 每 N 分钟唤醒一次；job_intraday_scan 内部严格限制在 9:35 至尾盘退出前。
    sched.add_job(
        job_intraday_scan,
        CronTrigger(
            hour="9-15",
            minute=f"*/{scan_minutes}",
            day_of_week="mon-fri",
            timezone=scheduler_timezone,
        ),
        id="intraday_scan",
        name="盘中扫描",
        replace_existing=True,
    )

    # 每分钟检查一次交易所实际收盘时间，以兼容 13:00 ET 提前收盘日。
    sched.add_job(
        job_force_exit,
        CronTrigger(
            hour="12-15",
            minute="*",
            day_of_week="mon-fri",
            timezone=scheduler_timezone,
        ),
        id="force_exit",
        name="尾盘强平检查",
        replace_existing=True,
        coalesce=True,
        misfire_grace_time=600,
    )

    # 盘后复盘 (16:30)
    sched.add_job(
        job_daily_review,
        CronTrigger(
            hour=review_time.hour,
            minute=review_time.minute,
            day_of_week="mon-fri",
            timezone=scheduler_timezone,
        ),
        id="daily_review",
        name="盘后复盘",
        replace_existing=True,
    )

    # 早盘互动卡片 (08:15)
    sched.add_job(
        job_morning_card,
        CronTrigger(
            hour=morning_time.hour,
            minute=morning_time.minute,
            day_of_week="mon-fri",
            timezone=scheduler_timezone,
        ),
        id="morning_card",
        name="早盘卡片",
        replace_existing=True,
    )

    # 周度调权 (周六 12:00)
    sched.add_job(
        job_weekly_weights,
        CronTrigger(
            hour=weekly_time.hour,
            minute=weekly_time.minute,
            day_of_week=weekly_day,
            timezone=scheduler_timezone,
        ),
        id="weekly_weights",
        name="周度调权",
        replace_existing=True,
    )

    return sched


# ─── 优雅退出 ───
async def shutdown():
    if state.shutdown_complete:
        return
    state.shutting_down = True
    logger.info("正在关闭 Midas...")
    if state.trader:
        state.trader.flush_pending_commissions(force=True)
    if state.trader and state.trader.open_trades:
        logger.warning("退出时保留现有 broker 订单与持仓（不自动强平）")

    if state.scheduler and state.scheduler.running:
        state.scheduler.shutdown(wait=False)

    await state.background_tasks.drain(timeout=2.0)

    if state.ib and state.ib.isConnected():
        state.ib.disconnect()
    if state.okx:
        state.okx.close()

    if state.tg_app:
        operations = []
        if state.tg_app.updater:
            operations.append(("updater", state.tg_app.updater.stop, 4.0))
        operations.extend([
            ("application", state.tg_app.stop, 2.0),
            ("resources", state.tg_app.shutdown, 2.0),
        ])
        for label, operation, timeout in operations:
            try:
                await asyncio.wait_for(operation(), timeout=timeout)
            except Exception as exc:
                logger.warning("Telegram %s 关闭异常: %s", label, exc)

    state.shutdown_complete = True
    logger.info("Midas 已关闭")


def handle_signal(sig, frame):
    logger.info(f"收到信号 {sig}，退出...")
    state.shutting_down = True
    if state.stop_event:
        state.stop_event.set()


# ─── 主入口 ───
async def main():
    # 创建必要目录
    os.makedirs("logs", exist_ok=True)
    os.makedirs("data", exist_ok=True)
    state.stop_event = asyncio.Event()
    state.loop = asyncio.get_running_loop()
    tools.bind_event_loop(state.loop)
    update_heartbeat()

    # Systemd 信号处理
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    # 调度器
    state.scheduler = setup_scheduler()

    # Router 提前初始化（Telegram Bot 需要它，不依赖 IB/预热）
    state.router = AgentRouter()
    state.router.scheduler = state.scheduler

    # Telegram Bot 先启动（与核心预热并行，周末也能立刻响应）
    print("DEBUG: 启动 Telegram Bot...", flush=True)
    tg_task = asyncio.create_task(start_tg_bot())

    try:
        await init_core()
    except Exception as e:
        logger.error(f"核心初始化失败: {e}")
        raise
    if state.shutting_down:
        await shutdown()
        return

    # 启动定时任务
    print("DEBUG: 启动调度器...", flush=True)
    state.scheduler.start()
    print("DEBUG: 调度器已启动", flush=True)
    logger.info("调度器已启动")

    # 等 Telegram Bot 就绪
    await tg_task
    print("DEBUG: Telegram Bot 完成", flush=True)
    broker_ready = bool(
        state.prepared
        and (EXECUTION_BROKER == "okx" or state.ib.isConnected())
    )
    if broker_ready and state.tg_app:
        try:
            if EXECUTION_BROKER == "okx":
                mode_name = "OKX 模拟盘"
                access_name = f"逐仓 {state.trader.leverage:g}x，可做多/做空"
                account_name = "OKX-DEMO"
            else:
                mode_name = "IBKR 实盘" if RUNTIME.is_live else "IBKR 模拟盘"
                access_name = "只读" if RUNTIME.readonly else "可下单"
                account_name = masked_account(CONFIG.get("account", ""))
            broker_lines = (
                f"执行通道：OKX {state.okx.environment.upper()}\n"
                f"逐仓杠杆：{state.trader.leverage:g}x\n"
                if EXECUTION_BROKER == "okx"
                else (
                    f"API端口：{RUNTIME.port}\n"
                    f"IB行情请求：{market_data_type_label(MARKET_DATA_TYPE)}\n"
                )
            )
            await _send_telegram_with_retry(
                "🟢 [Midas 已就绪]\n"
                f"运行模式：{mode_name}（{access_name}）\n"
                f"执行账户：{account_name}\n"
                f"{broker_lines}"
                f"策略行情：{state.signals.market_data_label}\n"
                f"交易状态：{state.startup_trading_status}\n"
                f"{'OKX 账户与合约数据已同步。' if EXECUTION_BROKER == 'okx' else 'IB Gateway 已连接，账户数据已同步。'}\n"
                "Telegram Agent 与交易监控运行正常。",
                attempts=5,
            )
        except Exception as exc:
            logger.error("Midas 就绪通知最终发送失败: %s", exc)


    print("DEBUG: 进入主循环", flush=True)
    # 保持主循环运行
    logger.info("Midas 运行中，按 Ctrl+C 退出")
    _last_reset_date = new_york_date()
    try:
        while not state.shutting_down:
            try:
                await asyncio.wait_for(state.stop_event.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass
            if state.shutting_down:
                break
            update_heartbeat()
            if state.trader:
                state.trader.flush_pending_commissions()

            # 自动重连检查
            if (
                EXECUTION_BROKER == "ibkr"
                and state.prepared
                and not state.ib.isConnected()
            ):
                if state.on_ib_disconnected:
                    state.on_ib_disconnected()
                logger.error("检测到 IB 连接断开，尝试重连...")
                try:
                    await state.ib.connectAsync(
                        host=os.getenv("IBKR_HOST", "127.0.0.1"),
                        port=RUNTIME.port,
                        clientId=int(os.getenv("IBKR_CLIENT_ID", str(CONFIG.get("ib_client_id", 1)))),
                        readonly=RUNTIME.readonly,
                    )
                    state.ib.reqMarketDataType(MARKET_DATA_TYPE)
                    if state.ib.isConnected() and state.on_ib_connected:
                        state.on_ib_connected()
                except Exception as e:
                    logger.error(f"重连失败: {e}")

            # 检查是否需要日重置（用日期比较，确保每天恰好重置一次）
            today = new_york_date()
            if today != _last_reset_date:
                _last_reset_date = today
                state.trader.daily_pnl = 0.0
                state.trader.daily_start_balance = 0.0
                state.trader.daily_order_count = 0
                state.trader.daily_symbol_entries = {}
                state.trader.symbol_cooldown_until = {}
                auth_account, auth_mode = execution_identity()
                persistent_authorization = TRADING_SESSION.authorized_intent(
                    auth_account, auth_mode
                )
                if persistent_authorization:
                    broker_available = EXECUTION_BROKER == "okx" or not state.ib_outage_active
                    if broker_available:
                        restored, restore_message = state.trader.enable_trading()
                        if not restored:
                            revoke_trading_authorization(
                                f"new_day_restore_failed:{restore_message}"
                            )
                    if not state.trader.paused or not broker_available:
                        grant_trading_authorization()
                else:
                    state.trader.paused = True
                state.signals.clear_news_bias()
                logger.info(f"日重置完成: {today}")
                if persistent_authorization and (
                    not state.trader.paused
                    or (EXECUTION_BROKER == "ibkr" and state.ib_outage_active)
                ):
                    tg_notify(
                        "🌅 [新交易日已续行]\n"
                        f"美东日期：{today}\n"
                        "日内盈亏与订单计数已重置；持续交易授权仍然有效。"
                    )
                else:
                    tg_notify(
                        "⛔ [新交易日未能续行]\n"
                        f"美东日期：{today}\n"
                        "自动交易保持暂停，请检查系统状态后重新启动。"
                    )

    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
