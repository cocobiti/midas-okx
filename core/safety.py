"""Fail-closed runtime checks for paper and live IBKR deployments."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping, Optional


LIVE_ACK_TEXT = "I_UNDERSTAND_LIVE_TRADING"
PAPER_PORTS = {4002, 7497}
LIVE_PORTS = {4001, 7496}


def _env_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class RuntimeSafety:
    mode: str
    port: int
    readonly: bool
    expected_account: str
    live_acknowledged: bool

    @property
    def is_live(self) -> bool:
        return self.mode == "live"


def load_runtime_safety(
    config: dict,
    environ: Optional[Mapping[str, str]] = None,
) -> RuntimeSafety:
    env = environ if environ is not None else os.environ
    paper_only = bool(config.get("paper_only", True))
    default_mode = "paper" if paper_only else "live"
    mode = env.get("TRADING_MODE", default_mode).strip().lower()
    if mode not in {"paper", "live"}:
        raise ValueError("TRADING_MODE 只能是 paper 或 live")

    port = int(env.get("IBKR_PORT", str(config.get("ib_port", 4002))))
    readonly = _env_bool(env.get("IBKR_READONLY"), default=False)
    expected_account = env.get("EXPECTED_IBKR_ACCOUNT", "").strip().upper()
    live_acknowledged = env.get("LIVE_TRADING_ACK", "").strip() == LIVE_ACK_TEXT
    return RuntimeSafety(mode, port, readonly, expected_account, live_acknowledged)


def validate_runtime_safety(
    runtime: RuntimeSafety,
    configured_account: str,
    connected_account: str,
    paper_only: bool,
) -> None:
    """Reject account, port, mode, or acknowledgement mismatches."""
    connected = (connected_account or "").strip().upper()
    configured = (configured_account or "").strip().upper()
    if not connected:
        raise ValueError("IB 未返回可用账户")

    if runtime.mode == "paper":
        if not paper_only:
            raise ValueError("配置允许实盘，但 TRADING_MODE=paper；拒绝模糊模式")
        if not connected.startswith("D"):
            raise ValueError(f"模拟盘模式拒绝连接非模拟账户: {connected}")
        if runtime.port not in PAPER_PORTS:
            raise ValueError(f"模拟盘端口应为 4002/7497，当前为 {runtime.port}")
        return

    if paper_only:
        raise ValueError("paper_only=true 时拒绝启动实盘模式")
    if runtime.port not in LIVE_PORTS:
        raise ValueError(f"实盘端口应为 4001/7496，当前为 {runtime.port}")
    if not configured:
        raise ValueError("实盘必须在配置文件中写死 account，禁止自动选择账户")
    if not runtime.expected_account:
        raise ValueError("实盘必须设置 EXPECTED_IBKR_ACCOUNT")
    if configured != runtime.expected_account or connected != runtime.expected_account:
        raise ValueError(
            "实盘账户三方校验失败: 配置、环境变量和 IB 返回账户必须完全一致"
        )
    if not runtime.live_acknowledged:
        raise ValueError(
            f"实盘必须设置 LIVE_TRADING_ACK={LIVE_ACK_TEXT}"
        )


def masked_account(account: str) -> str:
    value = (account or "").strip()
    if len(value) <= 4:
        return "****"
    return f"{value[:2]}***{value[-3:]}"
