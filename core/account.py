"""Thread-safe reads from ib_insync's synchronized account-value cache."""

from __future__ import annotations

from typing import Any


ACCOUNT_TAGS = ("NetLiquidation", "AvailableFunds", "BuyingPower", "TotalCashValue")
_CURRENCY_PRIORITY = {"BASE": 3, "USD": 2, "": 1}


def get_account_metrics(ib: Any, account: str) -> dict[str, dict[str, object]]:
    """Read cached account values without starting an ib_insync event loop."""
    selected: dict[str, tuple[int, dict[str, object]]] = {}
    for item in ib.accountValues(account):
        if item.tag not in ACCOUNT_TAGS:
            continue
        currency = item.currency or ""
        priority = _CURRENCY_PRIORITY.get(currency.upper(), 0)
        try:
            value = float(item.value)
        except (TypeError, ValueError):
            continue
        current = selected.get(item.tag)
        if current is None or priority > current[0]:
            selected[item.tag] = (
                priority,
                {"value": value, "currency": currency or "BASE"},
            )
    return {tag: payload for tag, (_, payload) in selected.items()}


def get_net_liquidation(ib: Any, account: str) -> float:
    metric = get_account_metrics(ib, account).get("NetLiquidation")
    return float(metric["value"]) if metric else 0.0
