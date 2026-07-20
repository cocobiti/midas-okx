"""Durable operator authorization for safe restart and reconnect recovery."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path


class TradingSessionStore:
    """Persist operator intent without persisting the raw brokerage account id."""

    def __init__(self, path: str | os.PathLike[str] = "data/trading_session.json"):
        self.path = Path(path)
        self._lock = threading.RLock()

    @staticmethod
    def _account_fingerprint(account: str) -> str:
        return hashlib.sha256((account or "").strip().upper().encode("utf-8")).hexdigest()

    def load(self) -> dict:
        with self._lock:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, ValueError, TypeError):
                return {}
            return value if isinstance(value, dict) else {}

    def authorized_for(self, trading_date: str, account: str, mode: str) -> dict | None:
        value = self.authorized_intent(account, mode)
        if not value or value.get("trading_date") != trading_date:
            return None
        return value

    def authorized_intent(self, account: str, mode: str) -> dict | None:
        """Return durable operator intent, including across trading-day rollover."""
        value = self.load()
        if not value.get("authorized"):
            return None
        if value.get("mode") != mode:
            return None
        if value.get("account_fingerprint") != self._account_fingerprint(account):
            return None
        return value

    def grant(
        self,
        trading_date: str,
        account: str,
        mode: str,
        *,
        daily_start_balance: float,
        daily_order_count: int,
    ) -> None:
        self._write({
            "version": 1,
            "authorized": True,
            "trading_date": trading_date,
            "account_fingerprint": self._account_fingerprint(account),
            "mode": mode,
            "daily_start_balance": max(0.0, float(daily_start_balance)),
            "daily_order_count": max(0, int(daily_order_count)),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "reason": "operator_authorized",
        })

    def update_runtime(self, *, daily_start_balance: float, daily_order_count: int) -> None:
        with self._lock:
            value = self.load()
            if not value.get("authorized"):
                return
            value["daily_start_balance"] = max(0.0, float(daily_start_balance))
            value["daily_order_count"] = max(0, int(daily_order_count))
            value["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._write(value)

    def revoke(self, reason: str) -> None:
        with self._lock:
            value = self.load()
            value.update({
                "version": 1,
                "authorized": False,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "reason": str(reason or "revoked")[:200],
            })
            self._write(value)

    def _write(self, value: dict) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                dir=str(self.path.parent),
                text=True,
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                    json.dump(value, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary_name, 0o600)
                os.replace(temporary_name, self.path)
            except Exception:
                try:
                    os.unlink(temporary_name)
                except FileNotFoundError:
                    pass
                raise
