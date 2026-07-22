"""Minimal, fail-closed OKX V5 REST client used by the Midas executor."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, Iterable, Optional
from urllib.parse import urlencode

import httpx


class OKXError(RuntimeError):
    """Raised when OKX rejects a request or returns malformed data."""


@dataclass(frozen=True)
class OKXInstrument:
    inst_id: str
    symbol: str
    ct_val: Decimal
    lot_size: Decimal
    min_size: Decimal
    tick_size: Decimal
    state: str
    settle_currency: str = "USDC"
    inst_family: str = ""
    group_id: str = ""

    @property
    def active(self) -> bool:
        return self.state == "live" and self.ct_val > 0 and self.lot_size > 0

    def contracts_for_notional(self, notional: float, price: float) -> Decimal:
        if notional <= 0 or price <= 0 or not self.active:
            return Decimal("0")
        raw = Decimal(str(notional)) / (Decimal(str(price)) * self.ct_val)
        steps = (raw / self.lot_size).to_integral_value(rounding=ROUND_DOWN)
        value = steps * self.lot_size
        return value if value >= self.min_size else Decimal("0")

    def price_string(self, price: float) -> str:
        if price <= 0:
            raise ValueError("price must be positive")
        value = Decimal(str(price))
        steps = (value / self.tick_size).to_integral_value(rounding=ROUND_DOWN)
        return _decimal_string(steps * self.tick_size)


def _decimal_string(value: Decimal | float | int | str) -> str:
    rendered = format(Decimal(str(value)), "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


class OKXClient:
    """Synchronous OKX REST client.

    Credentials are deliberately environment-specific.  Legacy unscoped names
    such as ``OKX_API_KEY`` are never read, preventing an accidental live/demo
    credential mix-up.
    """

    LIVE_ACK = "I_UNDERSTAND_OKX_LIVE_TRADING"

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        passphrase: str,
        *,
        environment: str = "demo",
        base_url: str = "https://www.okx.com",
        timeout: float = 12.0,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        environment = str(environment).strip().lower()
        if environment not in {"demo", "live"}:
            raise ValueError("OKX environment must be demo or live")
        if not all((api_key, secret_key, passphrase)):
            raise ValueError(f"OKX {environment} credentials are incomplete")
        self.api_key = api_key
        self.secret_key = secret_key
        self.passphrase = passphrase
        self.environment = environment
        self.base_url = base_url.rstrip("/")
        self.http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": "Midas-OKX/1.0"},
        )
        self._instrument_cache: Dict[str, OKXInstrument] = {}
        self._instrument_cache_at = 0.0

    @classmethod
    def from_env(cls, environment: Optional[str] = None, **kwargs) -> "OKXClient":
        env = str(environment or os.getenv("OKX_DEFAULT_ENV", "demo")).strip().lower()
        if env not in {"demo", "live"}:
            raise ValueError("OKX_DEFAULT_ENV must be demo or live")
        if env == "live" and os.getenv("OKX_LIVE_TRADING_ACK") != cls.LIVE_ACK:
            raise RuntimeError("OKX live environment is locked: explicit live acknowledgement missing")
        prefix = f"OKX_{env.upper()}_"
        return cls(
            os.getenv(prefix + "API_KEY", ""),
            os.getenv(prefix + "SECRET_KEY", ""),
            os.getenv(prefix + "PASSPHRASE", ""),
            environment=env,
            base_url=os.getenv("OKX_API_BASE", "https://www.okx.com"),
            **kwargs,
        )

    @property
    def simulated(self) -> bool:
        return self.environment == "demo"

    def close(self) -> None:
        self.http.close()

    def _timestamp(self) -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _headers(self, method: str, request_path: str, body_text: str) -> dict:
        timestamp = self._timestamp()
        payload = timestamp + method.upper() + request_path + body_text
        signature = base64.b64encode(
            hmac.new(self.secret_key.encode(), payload.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "Content-Type": "application/json",
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": signature,
            "OK-ACCESS-TIMESTAMP": timestamp,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
        }
        if self.simulated:
            headers["x-simulated-trading"] = "1"
        return headers

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        private: bool = True,
    ) -> list:
        query = urlencode([(k, str(v)) for k, v in (params or {}).items() if v not in (None, "")])
        request_path = path + (f"?{query}" if query else "")
        body_text = json.dumps(body, separators=(",", ":"), ensure_ascii=False) if body else ""
        headers = self._headers(method, request_path, body_text) if private else {
            "x-simulated-trading": "1"
        } if self.simulated else {}
        try:
            response = self.http.request(
                method.upper(), request_path, content=body_text or None, headers=headers
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OKXError(f"OKX request failed: {method} {path}: {exc}") from exc
        if str(payload.get("code", "")) != "0":
            details = "; ".join(
                f"{row.get('sCode')}: {row.get('sMsg')}"
                for row in (payload.get("data") or [])
                if row.get("sCode") or row.get("sMsg")
            )
            raise OKXError(
                f"OKX {method} {path} rejected: code={payload.get('code')} "
                f"msg={payload.get('msg')} details={details}"
            )
        return payload.get("data") or []

    def account_config(self) -> dict:
        rows = self.request("GET", "/api/v5/account/config")
        return rows[0] if rows else {}

    def balance(self, currency: Optional[str] = None) -> dict:
        rows = self.request(
            "GET", "/api/v5/account/balance",
            params={"ccy": currency} if currency else None,
        )
        return rows[0] if rows else {}

    def instruments(self, *, refresh: bool = False) -> Dict[str, OKXInstrument]:
        if self._instrument_cache and not refresh and time.monotonic() - self._instrument_cache_at < 3600:
            return dict(self._instrument_cache)
        rows = self.request(
            "GET", "/api/v5/public/instruments", params={"instType": "SWAP"}, private=False
        )
        mapped: Dict[str, OKXInstrument] = {}
        for row in rows:
            if str(row.get("instCategory", "")) != "3":
                continue
            inst_id = str(row.get("instId", ""))
            symbol = inst_id.split("-", 1)[0].upper()
            try:
                item = OKXInstrument(
                    inst_id=inst_id,
                    symbol=symbol,
                    ct_val=Decimal(str(row.get("ctVal") or "0")),
                    lot_size=Decimal(str(row.get("lotSz") or "0")),
                    min_size=Decimal(str(row.get("minSz") or "0")),
                    tick_size=Decimal(str(row.get("tickSz") or "0")),
                    state=str(row.get("state", "")),
                    settle_currency=str(row.get("settleCcy") or "USDC"),
                    inst_family=str(row.get("instFamily", "")),
                    group_id=str(row.get("groupId", "")),
                )
            except Exception:
                continue
            if item.active:
                mapped[symbol] = item
        self._instrument_cache = mapped
        self._instrument_cache_at = time.monotonic()
        return dict(mapped)

    def instrument(self, symbol: str) -> OKXInstrument:
        normalized = str(symbol).strip().upper()
        try:
            return self.instruments()[normalized]
        except KeyError as exc:
            raise OKXError(f"OKX stock perpetual is unavailable for {normalized}") from exc

    def ticker(self, inst_id: str) -> dict:
        rows = self.request(
            "GET", "/api/v5/market/ticker", params={"instId": inst_id}, private=False
        )
        return rows[0] if rows else {}

    def funding_rate(self, inst_id: str) -> dict:
        rows = self.request(
            "GET", "/api/v5/public/funding-rate", params={"instId": inst_id}, private=False
        )
        return rows[0] if rows else {}

    def positions(self) -> list:
        return self.request("GET", "/api/v5/account/positions", params={"instType": "SWAP"})

    def pending_orders(self) -> list:
        return self.request("GET", "/api/v5/trade/orders-pending", params={"instType": "SWAP"})

    def pending_algos(self, ord_type: str = "oco") -> list:
        return self.request("GET", "/api/v5/trade/orders-algo-pending", params={"ordType": ord_type})

    def fee_rate(self, instrument: OKXInstrument) -> dict:
        params = {"instType": "SWAP"}
        if instrument.group_id:
            params["groupId"] = instrument.group_id
        elif instrument.inst_family:
            params["instFamily"] = instrument.inst_family
        rows = self.request("GET", "/api/v5/account/trade-fee", params=params)
        return rows[0] if rows else {}

    def set_leverage(self, inst_id: str, leverage: float, margin_mode: str = "isolated") -> dict:
        rows = self.request(
            "POST",
            "/api/v5/account/set-leverage",
            body={"instId": inst_id, "lever": _decimal_string(leverage), "mgnMode": margin_mode},
        )
        return rows[0] if rows else {}

    def place_order(self, body: dict) -> dict:
        rows = self.request("POST", "/api/v5/trade/order", body=body)
        result = rows[0] if rows else {}
        if result.get("sCode") not in (None, "", "0"):
            raise OKXError(f"OKX order rejected: {result.get('sCode')} {result.get('sMsg')}")
        return result

    def order(self, inst_id: str, order_id: str) -> dict:
        rows = self.request(
            "GET", "/api/v5/trade/order", params={"instId": inst_id, "ordId": order_id}
        )
        return rows[0] if rows else {}

    def wait_order(self, inst_id: str, order_id: str, timeout: float = 6.0) -> dict:
        deadline = time.monotonic() + timeout
        latest = {}
        while time.monotonic() < deadline:
            latest = self.order(inst_id, order_id)
            if latest.get("state") in {"filled", "canceled", "mmp_canceled"}:
                break
            time.sleep(0.25)
        return latest

    def cancel_order(self, inst_id: str, order_id: str) -> dict:
        rows = self.request(
            "POST", "/api/v5/trade/cancel-order", body={"instId": inst_id, "ordId": order_id}
        )
        return rows[0] if rows else {}

    def fills(self, *, inst_id: Optional[str] = None, begin_ms: Optional[int] = None) -> list:
        params: Dict[str, Any] = {"instType": "SWAP"}
        if inst_id:
            params["instId"] = inst_id
        if begin_ms:
            params["begin"] = int(begin_ms)
        return self.request("GET", "/api/v5/trade/fills", params=params)

    @staticmethod
    def fee_from_response(payload: dict, conservative_default: float = 0.0005) -> float:
        candidates: Iterable[Any] = (
            payload.get("takerU"), payload.get("taker"),
        )
        fee_groups = payload.get("feeGroup") or []
        if fee_groups:
            candidates = tuple(candidates) + tuple(group.get("taker") for group in fee_groups)
        for value in candidates:
            try:
                if value not in (None, ""):
                    return abs(float(value))
            except (TypeError, ValueError):
                continue
        return conservative_default
