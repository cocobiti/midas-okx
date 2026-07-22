"""OKX stock-perpetual execution engine with demo-first safety controls."""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, Optional

import numpy as np

from core.okx_client import OKXClient, OKXError, OKXInstrument, _decimal_string

logger = logging.getLogger("midas")


@dataclass
class OKXPosition:
    symbol: str
    direction: str
    entry_price: float
    entry_time: datetime
    entry_size: float
    contracts: float
    contract_value: float
    stop_loss: float
    take_profit: float
    current_price: float = 0.0
    reason: str = ""
    state: str = "ACTIVE"
    order_id: str = ""
    algo_ids: list[str] = field(default_factory=list)
    signal_layers: dict = field(default_factory=dict)
    market_regime: str = "unknown"
    signal_score: float = 0.5

    def unrealized_pnl(self) -> float:
        sign = 1 if self.direction == "long" else -1
        return (
            (self.current_price - self.entry_price)
            * self.contracts
            * self.contract_value
            * sign
        )


class OKXTrader:
    """Compatible trading surface for Midas' scheduler and Telegram tools."""

    EXPECTED_PREHEAT_SYMBOLS = 3

    def __init__(
        self,
        client: OKXClient,
        signals,
        config: dict,
        *,
        notifier=None,
        authorization_revoker=None,
        session_state_updater=None,
    ):
        self.client = client
        self.signals = signals
        self.config = config
        self.notifier = notifier
        self.authorization_revoker = authorization_revoker
        self.session_state_updater = session_state_updater
        self.account = "OKX-DEMO" if client.simulated else "OKX-LIVE"
        self.live_mode = not client.simulated
        self.readonly = False

        okx = config.get("okx", {})
        self.execution_enabled = bool(okx.get("enabled", False))
        risk = okx.get("risk", {})
        execution = okx.get("execution", {})
        self.leverage = max(1.0, min(float(okx.get("leverage", 2)), 5.0))
        self.margin_mode = str(okx.get("margin_mode", "isolated"))
        self.settlement_currencies = tuple(
            str(value).upper()
            for value in okx.get("settlement_currencies", ["USDC", "USDT"])
        )
        if self.margin_mode != "isolated":
            raise ValueError("Midas currently permits OKX stock perpetuals in isolated mode only")
        self.max_position_pct = float(risk.get("max_position_pct", 0.01))
        self.max_daily_loss_pct = float(risk.get("max_daily_loss_pct", 0.02))
        self.max_daily_loss_usd = float(risk.get("max_daily_loss_usd", 200))
        self.max_concurrent = int(risk.get("max_concurrent_positions", 3))
        self.max_order_notional = float(risk.get("max_order_notional_usd", 1000))
        self.max_total_exposure = float(risk.get("max_total_exposure_usd", 3000))
        self.max_daily_orders = int(risk.get("max_daily_order_count", 20))
        self.max_symbol_entries = int(risk.get("max_entries_per_symbol_per_day", 4))
        self.stop_reentry_cooldown_minutes = int(
            risk.get("stop_reentry_cooldown_minutes", 10)
        )
        self.stop_loss_pct = float(risk.get("stop_loss_pct", 0.006))
        self.take_profit_pct = float(risk.get("take_profit_pct", 0.014))
        self.max_quote_age_seconds = float(execution.get("max_quote_age_seconds", 10))
        self.max_spread_pct = float(execution.get("max_spread_pct", 0.002))
        self.limit_cross_pct = float(execution.get("limit_cross_pct", 0.0008))
        self.min_edge_over_cost = float(execution.get("min_edge_over_cost", 3.0))
        self.conservative_taker_fee = float(execution.get("taker_fee_rate", 0.0005))
        self.max_adverse_funding_rate = float(
            execution.get("max_adverse_funding_rate", 0.001)
        )
        configured_symbols = okx.get("symbols") or config.get("symbols", [])

        self.paused = True
        self.open_trades: Dict[str, OKXPosition] = {}
        self.daily_pnl = 0.0
        self.daily_start_balance = 0.0
        self.daily_order_count = 0
        self.daily_symbol_entries: Dict[str, int] = {}
        self.symbol_cooldown_until: Dict[str, datetime] = {}
        self.experience = None
        self._preheated = False
        self._preheat_data_count = 0
        self._instruments = self.client.instruments(refresh=True)
        self.tradable_symbols = [
            str(symbol).upper() for symbol in configured_symbols
            if str(symbol).upper() in self._instruments
        ]
        if not self.tradable_symbols:
            raise RuntimeError("none of the configured symbols has an active OKX stock perpetual")

    @property
    def preheated(self) -> bool:
        return self._preheated

    def _notify(self, message: str) -> None:
        if not self.notifier:
            return
        try:
            self.notifier(message)
        except Exception as exc:
            logger.warning("OKX 通知调度失败: %s", exc)

    def _pause_for_safety(self, reason: str) -> None:
        self.paused = True
        if self.authorization_revoker:
            try:
                self.authorization_revoker(reason)
            except Exception as exc:
                logger.error("撤销 OKX 持久交易授权失败: %s", exc)

    def _sync_session_state(self) -> None:
        if not self.session_state_updater:
            return
        self.session_state_updater(
            self.daily_start_balance,
            self.daily_order_count,
            dict(self.daily_symbol_entries),
            {
                symbol: value.astimezone(timezone.utc).isoformat()
                for symbol, value in self.symbol_cooldown_until.items()
            },
        )

    async def preheat_async(self, timeout: float = 25, should_stop=None) -> bool:
        del timeout
        ready = 0
        for symbol in self.tradable_symbols:
            if should_stop and should_stop():
                break
            try:
                quote = self.client.ticker(self._instruments[symbol].inst_id)
                # Outside the stock-perpetual quoting session OKX may return an
                # empty book with a valid timestamp.  Connectivity is enough
                # for startup; every actual entry rechecks a fresh two-sided book.
                if isinstance(quote, dict) and quote.get("ts"):
                    ready += 1
            except Exception as exc:
                logger.warning("OKX %s 报价预热失败: %s", symbol, exc)
        self._preheat_data_count = ready
        self._preheated = ready >= min(self.EXPECTED_PREHEAT_SYMBOLS, len(self.tradable_symbols))
        return self._preheated

    def account_metrics(self) -> dict:
        row = self.client.balance()
        stable = {
            str(item.get("ccy")): {
                "equity": float(item.get("eq") or 0),
                "available": float(item.get("availEq") or item.get("availBal") or 0),
            }
            for item in row.get("details", [])
            if item.get("ccy") in self.settlement_currencies
        }
        return {
            "broker": "OKX",
            "environment": self.client.environment,
            "settlement_assets": stable,
            "stablecoin_equity": sum(item["equity"] for item in stable.values()),
            "unrealized_pnl": sum(
                float(item.get("upl") or 0)
                for item in row.get("details", [])
                if item.get("ccy") in self.settlement_currencies
            ),
            "leverage": self.leverage,
            "margin_mode": self.margin_mode,
        }

    def _get_balance(self) -> float:
        try:
            row = self.client.balance()
            return sum(
                float(item.get("eq") or 0)
                for item in row.get("details", [])
                if item.get("ccy") in self.settlement_currencies
            )
        except Exception as exc:
            logger.warning("获取 OKX 账户权益失败: %s", exc)
            return 0.0

    def _settlement_balance(self, instrument: OKXInstrument) -> float:
        try:
            row = self.client.balance(instrument.settle_currency)
            detail = next(
                (item for item in row.get("details", [])
                 if item.get("ccy") == instrument.settle_currency),
                {},
            )
            return float(detail.get("eq") or 0)
        except Exception as exc:
            logger.warning("获取 %s 保证金余额失败: %s", instrument.settle_currency, exc)
            return 0.0

    def _broker_daily_pnl(self) -> Optional[float]:
        if self.daily_start_balance <= 0:
            return None
        current = self._get_balance()
        return current - self.daily_start_balance if current > 0 else None

    def reconcile_daily_pnl(self) -> float:
        value = self._broker_daily_pnl()
        return value if value is not None else self.daily_pnl

    def _daily_loss_reached(self, pnl: float) -> bool:
        limits = []
        if self.daily_start_balance > 0 and self.max_daily_loss_pct > 0:
            limits.append(self.daily_start_balance * self.max_daily_loss_pct)
        if self.max_daily_loss_usd > 0:
            limits.append(self.max_daily_loss_usd)
        return bool(limits) and pnl <= -min(limits)

    def enable_trading(self):
        if not self.execution_enabled:
            self.paused = True
            return False, "OKX 执行已由配置锁定（当前服务器返回合规限制 51155）"
        try:
            account = self.client.account_config()
        except Exception as exc:
            self.paused = True
            return False, f"OKX 账户校验失败: {exc}"
        if self.live_mode:
            self.paused = True
            return False, "OKX 实盘在本版本中保持锁定；仅允许模拟盘"
        if "trade" not in str(account.get("perm", "")):
            self.paused = True
            return False, "OKX 模拟 API Key 没有交易权限"
        if str(account.get("posMode", "")) != "net_mode":
            self.paused = True
            return False, "OKX 模拟账户必须使用单向持仓模式 net_mode"
        if not self._preheated:
            self.paused = True
            return False, "OKX 执行报价尚未预热完成"
        self.sync_positions_from_broker()
        if not self.verify_protective_orders():
            self.paused = True
            return False, "OKX 已有持仓缺少交易所端止损保护"
        if self.daily_start_balance <= 0:
            self.daily_start_balance = self._get_balance()
        if self.daily_start_balance <= 0:
            self.paused = True
            return False, "OKX 账户权益尚未同步"
        if self._daily_loss_reached(self.reconcile_daily_pnl()):
            self._pause_for_safety("daily_loss_limit")
            return False, "日内亏损已达上限"
        self.paused = False
        self._sync_session_state()
        return True, "OKX 模拟盘双向自动交易已启动（逐仓）"

    def _quote(self, instrument: OKXInstrument, direction: str) -> tuple[float, float, float]:
        quote = self.client.ticker(instrument.inst_id)
        bid = float(quote.get("bidPx") or 0)
        ask = float(quote.get("askPx") or 0)
        timestamp_ms = int(quote.get("ts") or 0)
        age = time.time() - timestamp_ms / 1000 if timestamp_ms else math.inf
        if bid <= 0 or ask <= 0 or ask < bid:
            raise OKXError("invalid two-sided quote")
        if age > self.max_quote_age_seconds:
            raise OKXError(f"stale quote ({age:.1f}s)")
        midpoint = (bid + ask) / 2
        spread = (ask - bid) / midpoint
        if spread > self.max_spread_pct:
            raise OKXError(f"spread {spread:.3%} exceeds {self.max_spread_pct:.3%}")
        return (ask if direction == "long" else bid), spread, age

    def _atr_distances(self, symbol: str, price: float) -> tuple[float, float]:
        atr = 0.0
        try:
            bars = self.signals._get_bars(symbol, 20)
            if bars and len(bars) > 2:
                highs = np.array([bar.high for bar in bars])
                lows = np.array([bar.low for bar in bars])
                closes = np.array([bar.close for bar in bars])
                tr = np.maximum.reduce([
                    highs[1:] - lows[1:],
                    np.abs(highs[1:] - closes[:-1]),
                    np.abs(lows[1:] - closes[:-1]),
                ])
                atr = float(tr[-14:].mean() if len(tr) >= 14 else tr.mean())
        except Exception as exc:
            logger.warning("%s ATR 计算失败，使用百分比风控: %s", symbol, exc)
        stop = max(price * self.stop_loss_pct, atr * 1.5 if atr > 0 else 0)
        target = max(price * self.take_profit_pct, atr * 3.0 if atr > 0 else 0)
        return stop, target

    def _fee_rate(self, instrument: OKXInstrument) -> float:
        try:
            return self.client.fee_from_response(
                self.client.fee_rate(instrument), self.conservative_taker_fee
            )
        except Exception as exc:
            logger.warning("%s 实际费率读取失败，采用保守费率 %.4f: %s",
                           instrument.symbol, self.conservative_taker_fee, exc)
            return self.conservative_taker_fee

    def _funding_ok(self, instrument: OKXInstrument, direction: str) -> tuple[bool, float]:
        try:
            rate = float(self.client.funding_rate(instrument.inst_id).get("fundingRate") or 0)
        except Exception as exc:
            logger.warning("%s 资金费率读取失败: %s", instrument.symbol, exc)
            return False, 0.0
        adverse = rate if direction == "long" else -rate
        return adverse <= self.max_adverse_funding_rate, rate

    def _total_exposure(self) -> float:
        return sum(
            position.contracts * position.contract_value * max(position.current_price, position.entry_price)
            for position in self.open_trades.values()
        )

    def _broker_symbol_conflict(self, symbol: str) -> str:
        normalized = str(symbol).upper()
        instrument = self._instruments.get(normalized)
        if not instrument:
            return f"{normalized} 没有可交易的 OKX 股票永续合约"
        try:
            broker_position = any(
                row.get("instId") == instrument.inst_id and abs(float(row.get("pos") or 0)) > 0
                for row in self.client.positions()
            )
            broker_order = any(
                row.get("instId") == instrument.inst_id for row in self.client.pending_orders()
            )
        except Exception as exc:
            return f"无法核对 OKX 持仓/订单状态: {exc}"
        if (broker_position or broker_order) and normalized not in self.open_trades:
            return f"OKX 已存在 {normalized} 的持仓或普通挂单，本地未登记"
        return ""

    def execute_signal(
        self,
        symbol: str,
        direction: str,
        reason: str = "",
        signal_context: Optional[dict] = None,
    ) -> str:
        if self.paused:
            return "交易暂停中，忽略信号"
        symbol = str(symbol or "").strip().upper()
        if direction not in {"long", "short"} or symbol not in self.tradable_symbols:
            return f"OKX 不支持该交易参数或合约: {symbol} {direction}"
        if symbol in self.open_trades:
            return f"{symbol} 已有持仓，忽略重复信号"
        if len(self.open_trades) >= self.max_concurrent:
            return f"已达最大持仓 {self.max_concurrent}，忽略 {direction} {symbol}"
        if self.max_daily_orders and self.daily_order_count >= self.max_daily_orders:
            return f"今日已达最大开仓次数 {self.max_daily_orders}"
        if self.max_symbol_entries and self.daily_symbol_entries.get(symbol, 0) >= self.max_symbol_entries:
            return f"{symbol} 今日已达最大开仓次数 {self.max_symbol_entries}"
        cooldown = self.symbol_cooldown_until.get(symbol)
        if cooldown and cooldown > datetime.now(timezone.utc):
            minutes = max(1, math.ceil((cooldown - datetime.now(timezone.utc)).total_seconds() / 60))
            return f"{symbol} 止损后冷却中，约 {minutes} 分钟后可再次开仓"

        conflict = self._broker_symbol_conflict(symbol)
        if conflict:
            self._pause_for_safety("broker_state_conflict")
            return conflict
        if self._daily_loss_reached(self.reconcile_daily_pnl()):
            self._pause_for_safety("daily_loss_limit")
            return "日内亏损已达上限，已暂停交易"

        instrument = self._instruments[symbol]
        try:
            price, spread, _ = self._quote(instrument, direction)
        except Exception as exc:
            return f"{symbol} 执行报价不可用: {exc}"
        stop_distance, target_distance = self._atr_distances(symbol, price)
        taker_fee = self._fee_rate(instrument)
        round_trip_cost = 2 * taker_fee + spread
        target_pct = target_distance / price
        if target_pct < round_trip_cost * self.min_edge_over_cost:
            return (
                f"{symbol} 预期波幅 {target_pct:.3%} 不足以覆盖成本门槛 "
                f"{round_trip_cost * self.min_edge_over_cost:.3%}"
            )
        funding_ok, funding_rate = self._funding_ok(instrument, direction)
        if not funding_ok:
            return f"{symbol} 当前资金费率 {funding_rate:+.4%} 对 {direction} 不利，拒绝开仓"

        balance = self._settlement_balance(instrument)
        if balance <= 0:
            return f"{instrument.settle_currency} 结算权益不足，拒绝开仓"
        notional = balance * self.max_position_pct * self.leverage
        if self.max_order_notional > 0:
            notional = min(notional, self.max_order_notional)
        contracts = instrument.contracts_for_notional(notional, price)
        if contracts <= 0:
            return f"{symbol} 单笔上限 ${notional:.2f} 小于 OKX 最小合约数量"
        actual_notional = float(contracts * instrument.ct_val * Decimal(str(price)))
        if self.max_total_exposure > 0 and self._total_exposure() + actual_notional > self.max_total_exposure:
            return f"总名义敞口将超过 ${self.max_total_exposure:.2f}，拒绝开仓"

        if direction == "long":
            side = "buy"
            stop_price = price - stop_distance
            target_price = price + target_distance
            limit_price = price * (1 + self.limit_cross_pct)
        else:
            side = "sell"
            stop_price = price + stop_distance
            target_price = price - target_distance
            limit_price = price * (1 - self.limit_cross_pct)
        client_id = f"M{int(time.time() * 1000)}{symbol}"[:32]
        algo_id = f"A{int(time.time() * 1000)}{symbol}"[:32]

        try:
            self.client.set_leverage(instrument.inst_id, self.leverage, self.margin_mode)
            result = self.client.place_order({
                "instId": instrument.inst_id,
                "tdMode": self.margin_mode,
                "clOrdId": client_id,
                "side": side,
                "ordType": "ioc",
                "px": instrument.price_string(limit_price),
                "sz": _decimal_string(contracts),
                "reduceOnly": False,
                "attachAlgoOrds": [{
                    "attachAlgoClOrdId": algo_id,
                    "tpTriggerPx": instrument.price_string(target_price),
                    "tpOrdPx": "-1",
                    "tpTriggerPxType": "mark",
                    "slTriggerPx": instrument.price_string(stop_price),
                    "slOrdPx": "-1",
                    "slTriggerPxType": "mark",
                }],
            })
            order_id = str(result.get("ordId", ""))
            order = self.client.wait_order(instrument.inst_id, order_id)
        except Exception as exc:
            if "51155" in str(exc):
                self._pause_for_safety("okx_compliance_restriction")
                self._notify(
                    "⛔ [OKX 合规限制]\n交易所返回 51155，当前服务器地区无法交易股票永续。\n"
                    "系统已暂停 OKX 新开仓；禁止通过代理绕过限制。"
                )
            return f"{symbol} OKX 下单失败: {exc}"

        filled = Decimal(str(order.get("accFillSz") or "0"))
        average = float(order.get("avgPx") or 0)
        if filled <= 0 or average <= 0:
            return f"{symbol} IOC 未成交，未计入开仓次数"
        if order.get("state") != "filled":
            self._pause_for_safety("entry_partial_fill")
            self._notify(f"🚨 OKX {symbol} 入场发生部分成交，系统已暂停新开仓，请人工核对")

        signal_context = signal_context or {}
        signal_layers = signal_context.get("layers", {})
        if not isinstance(signal_layers, dict):
            signal_layers = {}
        position = OKXPosition(
            symbol=symbol,
            direction=direction,
            entry_price=average,
            entry_time=datetime.now(timezone.utc),
            entry_size=float(filled * instrument.ct_val),
            contracts=float(filled),
            contract_value=float(instrument.ct_val),
            stop_loss=float(instrument.price_string(stop_price)),
            take_profit=float(instrument.price_string(target_price)),
            current_price=average,
            reason=reason,
            order_id=order_id,
            algo_ids=[algo_id],
            signal_layers={
                key: float(value)
                for key, value in signal_layers.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            },
            market_regime=str(signal_context.get("regime", "unknown"))[:40],
            signal_score=float(signal_context.get("score", 0.5) or 0.5),
        )
        self.open_trades[symbol] = position
        self.daily_order_count += 1
        self.daily_symbol_entries[symbol] = self.daily_symbol_entries.get(symbol, 0) + 1
        self._sync_session_state()
        self._notify(
            "📈 [OKX 模拟盘已成交]\n"
            f"品种：{instrument.inst_id}\n方向：{'做多' if direction == 'long' else '做空'}\n"
            f"成交价：{average:.4f}\n名义金额：${actual_notional:.2f}\n"
            f"逐仓杠杆：{self.leverage:g}x\n止损：{position.stop_loss:.4f}\n"
            f"止盈：{position.take_profit:.4f}\n预估双边成本：{round_trip_cost:.3%}"
        )
        return f"已提交并成交 OKX {direction} {symbol}，{float(filled):g} 张 @ {average:.4f}"

    def exit_trade(self, position: OKXPosition) -> str:
        current = self.open_trades.get(position.symbol)
        if current is not position:
            return f"{position.symbol} 本地无活动持仓"
        instrument = self._instruments[position.symbol]
        side = "sell" if position.direction == "long" else "buy"
        try:
            result = self.client.place_order({
                "instId": instrument.inst_id,
                "tdMode": self.margin_mode,
                "side": side,
                "ordType": "market",
                "sz": _decimal_string(position.contracts),
                "reduceOnly": True,
            })
            order = self.client.wait_order(instrument.inst_id, str(result.get("ordId", "")))
        except Exception as exc:
            self._pause_for_safety("exit_order_failed")
            return f"{position.symbol} 平仓失败，已暂停新开仓: {exc}"
        filled = float(order.get("accFillSz") or 0)
        exit_price = float(order.get("avgPx") or 0)
        if filled <= 0 or exit_price <= 0:
            self._pause_for_safety("exit_order_failed")
            return f"{position.symbol} 平仓未成交，已暂停新开仓"
        sign = 1 if position.direction == "long" else -1
        gross = (exit_price - position.entry_price) * filled * position.contract_value * sign
        commission = abs(float(order.get("fee") or 0))
        net = gross - commission
        self.daily_pnl += net
        self.open_trades.pop(position.symbol, None)
        if net < 0:
            self.symbol_cooldown_until[position.symbol] = (
                datetime.now(timezone.utc) + timedelta(minutes=self.stop_reentry_cooldown_minutes)
            )
        self._record_exit(position, exit_price, net, gross, commission)
        self._sync_session_state()
        self._notify(
            f"📤 [OKX 模拟盘已平仓]\n品种：{position.symbol}\n"
            f"方向：{'做多' if position.direction == 'long' else '做空'}\n"
            f"平仓价：{exit_price:.4f}\n净盈亏：${net:+.2f}"
        )
        return f"已平仓 {position.symbol}，净盈亏 ${net:+.2f}"

    def _record_exit(self, position, exit_price, pnl, gross_pnl, commission):
        if not self.experience:
            return
        try:
            notional = position.entry_price * position.entry_size
            self.experience.record_trade({
                "symbol": position.symbol,
                "direction": position.direction,
                "entry_time": position.entry_time.isoformat(),
                "entry_price": position.entry_price,
                "exit_time": datetime.now(timezone.utc).isoformat(),
                "exit_price": exit_price,
                "pnl": round(pnl, 4),
                "gross_pnl": round(gross_pnl, 4),
                "commission": round(commission, 6),
                "pnl_pct": round(pnl / notional * 100, 4) if notional > 0 else 0,
                "reason": position.reason,
                "signal_layers": position.signal_layers,
                "regime": position.market_regime,
                "signal_score": position.signal_score,
                "scene_vector": (
                    f"OKX {position.symbol} {position.direction} entry={position.entry_price:.4f} "
                    f"exit={exit_price:.4f} net={pnl:+.4f} "
                    f"regime={position.market_regime} layers={position.signal_layers}"
                ),
            })
        except Exception as exc:
            logger.warning("记录 OKX 平仓失败: %s", exc)

    def force_exit_all(self) -> int:
        count = 0
        for position in list(self.open_trades.values()):
            result = self.exit_trade(position)
            if result.startswith("已平仓"):
                count += 1
        return count

    def update_trailing_stops(self) -> None:
        try:
            self.sync_positions_from_broker()
        except Exception as exc:
            logger.error("同步 OKX 持仓失败，暂不修改本地状态: %s", exc)
            return
        for position in list(self.open_trades.values()):
            try:
                ticker = self.client.ticker(self._instruments[position.symbol].inst_id)
                position.current_price = float(ticker.get("last") or position.current_price)
            except Exception as exc:
                logger.warning("刷新 OKX %s 持仓价格失败: %s", position.symbol, exc)

    def open_orders(self) -> list:
        return self.client.pending_orders()

    def flush_pending_commissions(self, force: bool = False) -> None:
        del force

    def verify_protective_orders(self) -> bool:
        if not self.open_trades:
            return True
        algos = []
        successful_reads = 0
        for order_type in ("conditional", "oco"):
            try:
                algos.extend(self.client.pending_algos(order_type))
                successful_reads += 1
            except Exception as exc:
                logger.warning("读取 OKX %s 算法单失败: %s", order_type, exc)
        if not successful_reads:
            return False
        protected = {str(row.get("instId", "")) for row in algos}
        missing = [
            symbol for symbol in self.open_trades
            if self._instruments[symbol].inst_id not in protected
        ]
        if missing:
            logger.critical("OKX 持仓缺少交易所端保护单: %s", ", ".join(missing))
            self._pause_for_safety("protective_order_missing")
            return False
        return True

    def check_daily_stop(self) -> bool:
        try:
            self.sync_positions_from_broker()
        except Exception as exc:
            logger.error("风控检查前无法同步 OKX 持仓: %s", exc)
            return False
        if not self.verify_protective_orders():
            return True
        pnl = self.reconcile_daily_pnl()
        if self._daily_loss_reached(pnl):
            self._pause_for_safety("daily_loss_limit")
            self._notify(f"🚨 OKX 日内亏损达到风控上限（${pnl:+.2f}），已暂停并平仓")
            self.force_exit_all()
            return True
        return False

    def sync_positions_from_broker(self) -> int:
        synced = 0
        rows = self.client.positions()
        reverse = {item.inst_id: item for item in self._instruments.values()}
        seen = set()
        for row in rows:
            try:
                contracts_signed = float(row.get("pos") or 0)
            except (TypeError, ValueError):
                continue
            if contracts_signed == 0 or row.get("instId") not in reverse:
                continue
            instrument = reverse[row["instId"]]
            symbol = instrument.symbol
            seen.add(symbol)
            mark = float(row.get("markPx") or row.get("last") or row.get("avgPx") or 0)
            entry = float(row.get("avgPx") or mark)
            if symbol not in self.open_trades:
                self.open_trades[symbol] = OKXPosition(
                    symbol=symbol,
                    direction="long" if contracts_signed > 0 else "short",
                    entry_price=entry,
                    entry_time=datetime.now(timezone.utc),
                    entry_size=abs(contracts_signed) * float(instrument.ct_val),
                    contracts=abs(contracts_signed),
                    contract_value=float(instrument.ct_val),
                    stop_loss=0,
                    take_profit=0,
                    current_price=mark,
                    reason="从 OKX 恢复",
                )
                synced += 1
            else:
                self.open_trades[symbol].current_price = mark
        for symbol in list(self.open_trades):
            if symbol not in seen:
                closed = self.open_trades.pop(symbol)
                self._record_exchange_close(closed)
        return synced

    def _record_exchange_close(self, position: OKXPosition) -> None:
        """Recover an exchange-side TP/SL close that happened between polling cycles."""
        instrument = self._instruments[position.symbol]
        try:
            fills = self.client.fills(
                inst_id=instrument.inst_id,
                begin_ms=int(position.entry_time.timestamp() * 1000),
            )
            expected_side = "sell" if position.direction == "long" else "buy"
            candidates = [
                row for row in fills
                if row.get("side") == expected_side and float(row.get("fillPx") or 0) > 0
            ]
            candidates.sort(key=lambda row: int(row.get("ts") or 0), reverse=True)
            fill = candidates[0] if candidates else {}
            exit_price = float(fill.get("fillPx") or position.current_price or position.entry_price)
            contracts = float(fill.get("fillSz") or position.contracts)
            commission = abs(float(fill.get("fee") or 0))
        except Exception as exc:
            logger.warning("恢复 %s 交易所平仓明细失败: %s", position.symbol, exc)
            exit_price = position.current_price or position.entry_price
            contracts = position.contracts
            commission = 0.0
        sign = 1 if position.direction == "long" else -1
        gross = (
            (exit_price - position.entry_price)
            * contracts
            * position.contract_value
            * sign
        )
        net = gross - commission
        self.daily_pnl += net
        if net < 0:
            self.symbol_cooldown_until[position.symbol] = (
                datetime.now(timezone.utc)
                + timedelta(minutes=self.stop_reentry_cooldown_minutes)
            )
        self._record_exit(position, exit_price, net, gross, commission)
        self._sync_session_state()
        self._notify(
            f"📤 [OKX 保护单已成交]\n品种：{instrument.inst_id}\n"
            f"方向：{'做多' if position.direction == 'long' else '做空'}\n"
            f"平仓价：{exit_price:.4f}\n净盈亏：${net:+.2f}"
        )

    def sync_positions_from_ib(self) -> int:
        """Compatibility alias retained for the existing startup lifecycle."""
        return self.sync_positions_from_broker()
