#!/usr/bin/env python3
"""Independent Midas/IB Gateway health probe with transition alerts."""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path


def check_service(name: str) -> tuple[bool, str]:
    result = subprocess.run(
        ["systemctl", "is-active", name],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    status = result.stdout.strip() or result.stderr.strip() or f"退出码={result.returncode}"
    labels = {
        "active": "运行中",
        "inactive": "未运行",
        "failed": "启动失败",
        "activating": "正在启动",
        "deactivating": "正在停止",
    }
    return result.returncode == 0 and status == "active", labels.get(status, status)


def check_tcp(host: str, port: int, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, "连接成功"
    except OSError as exc:
        return False, f"连接失败：{exc}"


def check_heartbeat(path: Path, max_age: float) -> tuple[bool, str]:
    try:
        age = max(0.0, time.time() - path.stat().st_mtime)
    except OSError as exc:
        return False, f"心跳文件不存在或不可读：{exc}"
    return age <= max_age, f"距上次心跳 {age:.0f} 秒"


def check_ib_api(
    host: str,
    port: int,
    client_id: int,
    mode: str = "paper",
    expected_account: str = "",
    timeout: float = 5.0,
) -> tuple[bool, str]:
    """Perform a real, read-only IB API handshake instead of only checking a port."""
    ib = None
    try:
        asyncio.set_event_loop(asyncio.new_event_loop())
        from ib_insync import IB

        ib = IB()
        ib.connect(host, port, clientId=client_id, timeout=timeout, readonly=True)
        accounts = ib.managedAccounts()
        if mode == "paper" and not any(account.upper().startswith("D") for account in accounts):
            return False, "账户模式异常：模拟盘未返回 D/DU 账户"
        if mode == "live":
            if not expected_account:
                return False, "实盘未配置 EXPECTED_IBKR_ACCOUNT"
            if expected_account not in accounts:
                return False, "IB 返回账户与实盘预期账户不一致"
        return ib.isConnected(), f"连接成功，账户数 {len(accounts)}"
    except Exception as exc:
        return False, f"握手失败：{exc}"
    finally:
        if ib is not None and ib.isConnected():
            ib.disconnect()


def send_telegram(message: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    body = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
    }).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        if response.status >= 300:
            raise RuntimeError(f"Telegram HTTP {response.status}")


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def notification_needed(previous: dict, healthy: bool) -> bool:
    """Return whether a transition still needs a successful notification."""
    last_notified = previous.get("notified_healthy", previous.get("healthy"))
    return (last_notified is None and not healthy) or (
        last_notified is not None and last_notified != healthy
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, default=Path("/var/lib/midas-health/state.json"))
    parser.add_argument("--heartbeat", type=Path, default=Path("/opt/midas/data/heartbeat"))
    parser.add_argument("--heartbeat-max-age", type=float, default=90.0)
    args = parser.parse_args()

    host = os.getenv("IBKR_HOST", "127.0.0.1")
    port = int(os.getenv("IBKR_PORT", "4002"))
    client_id = int(os.getenv("IBKR_HEALTH_CLIENT_ID", "98"))
    mode = os.getenv("TRADING_MODE", "paper").strip().lower()
    expected_account = os.getenv("EXPECTED_IBKR_ACCOUNT", "").strip().upper()
    checks = {
        "IB Gateway 服务": check_service("ibgateway.service"),
        "Midas 服务": check_service("midas.service"),
        "IB 端口": check_tcp(host, port),
        "IB API": check_ib_api(host, port, client_id, mode, expected_account),
        "Midas 心跳": check_heartbeat(args.heartbeat, args.heartbeat_max_age),
    }
    healthy = all(result[0] for result in checks.values())
    previous = load_state(args.state)
    needs_notification = notification_needed(previous, healthy)

    details = ", ".join(
        f"{name}={'正常' if ok else '异常'}（{detail}）"
        for name, (ok, detail) in checks.items()
    )
    details_card = "\n".join(
        f"{'✅' if ok else '❌'} <b>{html.escape(name)}</b>：{html.escape(detail)}"
        for name, (ok, detail) in checks.items()
    )
    notification_sent = False
    if needs_notification:
        prefix = "✅ Midas · 服务恢复" if healthy else "🚨 Midas · 健康检查失败"
        try:
            send_telegram(
                f"<b>{prefix}</b>\n"
                "━━━━━━━━━━━━━━\n"
                f"{details_card}\n"
                "━━━━━━━━━━━━━━"
            )
            notification_sent = True
        except Exception as exc:
            details = f"{details}，Telegram 告警发送异常（{exc}）"

    last_notified = previous.get("notified_healthy", previous.get("healthy"))
    if previous.get("healthy") is None and healthy:
        last_notified = True
    if notification_sent:
        last_notified = healthy
    save_state(args.state, {
        "healthy": healthy,
        "notified_healthy": last_notified,
        "checked_at": int(time.time()),
        "details": details,
    })
    print(details)
    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
