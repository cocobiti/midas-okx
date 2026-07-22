"""Validated, comment-preserving and atomic strategy configuration updates."""

from __future__ import annotations

import math
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Callable, Mapping

import yaml as pyyaml
from ruamel.yaml import YAML


class ConfigError(RuntimeError):
    pass


_CONFIG_WRITE_LOCK = threading.RLock()


RISK_RULES = {
    "max_daily_loss_pct": (0.0001, 0.10, False),
    "max_daily_loss_usd": (0.0, 1_000_000.0, False),
    "stop_loss_pct": (0.0001, 0.20, False),
    "take_profit_pct": (0.0001, 0.50, False),
    "max_position_pct": (0.0001, 0.25, False),
    "max_order_notional_usd": (0.0, 10_000_000.0, False),
    "max_total_exposure_usd": (0.0, 100_000_000.0, False),
    "max_daily_order_count": (0, 1000, True),
    "max_entries_per_symbol_per_day": (0, 100, True),
    "stop_reentry_cooldown_minutes": (0, 1440, True),
    "max_concurrent_positions": (1, 20, True),
}

WEIGHT_KEYS = ("trend", "mean_rev", "liquidity", "mtf", "news")


def validate_weights(weights: Mapping[str, object]) -> dict:
    """Validate a complete normalized signal-weight set."""
    if set(weights) != set(WEIGHT_KEYS):
        raise ConfigError(f"weights 必须完整包含: {', '.join(WEIGHT_KEYS)}")
    normalized = {}
    for key in WEIGHT_KEYS:
        raw_value = weights[key]
        if isinstance(raw_value, bool):
            raise ConfigError(f"weights.{key} 不能是布尔值")
        try:
            value = float(raw_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ConfigError(f"weights.{key} 必须是数字") from exc
        if not math.isfinite(value) or value < 0.05 or value > 0.50:
            raise ConfigError(f"weights.{key} 必须在 0.05 到 0.50 之间")
        normalized[key] = value
    total = sum(normalized.values())
    if not math.isclose(total, 1.0, abs_tol=0.002):
        raise ConfigError(f"weights 合计必须为 1，当前为 {total:.4f}")
    normalized = {key: round(value / total, 4) for key, value in normalized.items()}
    normalized[WEIGHT_KEYS[-1]] = round(
        1.0 - sum(normalized[key] for key in WEIGHT_KEYS[:-1]), 4
    )
    return normalized


def load_config(path: str | os.PathLike[str]) -> dict:
    """Load a mapping or fail closed; malformed trading config must never fall back."""
    config_path = Path(path)
    try:
        with config_path.open(encoding="utf-8") as stream:
            data = pyyaml.safe_load(stream)
    except Exception as exc:
        raise ConfigError(f"无法读取策略配置 {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"策略配置 {config_path} 的根节点必须是对象")
    if not isinstance(data.get("symbols"), list) or not data["symbols"]:
        raise ConfigError("策略配置 symbols 必须是非空列表")
    symbols = data["symbols"]
    if any(not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", symbol)
           for symbol in symbols):
        raise ConfigError("策略配置 symbols 含有无效或非大写股票代码")
    if len(symbols) != len(set(symbols)):
        raise ConfigError("策略配置 symbols 不得包含重复股票代码")
    if not isinstance(data.get("risk"), dict):
        raise ConfigError("策略配置 risk 必须是对象")
    known_risk = {key: value for key, value in data["risk"].items() if key in RISK_RULES}
    normalized = validate_risk_updates(known_risk, {})
    data["risk"].update(normalized)
    return data


def validate_risk_updates(updates: Mapping[str, object], current: Mapping[str, object]) -> dict:
    normalized = {}
    for key, raw_value in updates.items():
        if key not in RISK_RULES:
            continue
        minimum, maximum, integer = RISK_RULES[key]
        if isinstance(raw_value, bool):
            raise ConfigError(f"{key} 不能是布尔值")
        try:
            value = int(raw_value) if integer else float(raw_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ConfigError(f"{key} 必须是{'整数' if integer else '数字'}") from exc
        if not math.isfinite(float(value)):
            raise ConfigError(f"{key} 必须是有限数字")
        if integer and float(raw_value) != value:
            raise ConfigError(f"{key} 必须是整数")
        if value < minimum or value > maximum:
            raise ConfigError(f"{key} 必须在 {minimum} 到 {maximum} 之间")
        normalized[key] = value

    if not normalized:
        raise ConfigError("未提供有效的风控参数修改项")
    merged = dict(current)
    merged.update(normalized)
    stop_loss = float(merged.get("stop_loss_pct", 0.005))
    take_profit = float(merged.get("take_profit_pct", 0.010))
    if take_profit <= stop_loss:
        raise ConfigError("take_profit_pct 必须大于 stop_loss_pct")
    return normalized


class ConfigStore:
    """Round-trip YAML store with a process lock and same-directory atomic replace."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._lock = _CONFIG_WRITE_LOCK
        self._yaml = YAML(typ="rt")
        self._yaml.preserve_quotes = True
        self._yaml.indent(mapping=2, sequence=4, offset=2)

    def _load_round_trip(self):
        try:
            with self.path.open(encoding="utf-8") as stream:
                data = self._yaml.load(stream)
        except Exception as exc:
            raise ConfigError(f"无法读取策略配置 {self.path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError("策略配置根节点必须是对象")
        return data

    def _atomic_write(self, data) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        original_mode = self.path.stat().st_mode & 0o777 if self.path.exists() else 0o600
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=str(self.path.parent),
            text=True,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                self._yaml.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary_name, original_mode)
            os.replace(temporary_name, self.path)
        except Exception:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
            raise

    def update(self, mutator: Callable[[dict], None]) -> dict:
        with self._lock:
            data = self._load_round_trip()
            mutator(data)
            self._atomic_write(data)
            return pyyaml.safe_load(self.path.read_text(encoding="utf-8"))

    def add_symbol(self, symbol: str) -> dict:
        def mutate(data):
            symbols = data.setdefault("symbols", [])
            if symbol not in symbols:
                symbols.append(symbol)

        return self.update(mutate)

    def remove_symbol(self, symbol: str) -> dict:
        def mutate(data):
            symbols = data.get("symbols") or []
            if symbol not in symbols:
                raise ConfigError(f"{symbol} 不在关注列表中")
            if len(symbols) <= 1:
                raise ConfigError("关注列表至少保留一个股票")
            symbols.remove(symbol)

        return self.update(mutate)

    def update_risk(self, updates: Mapping[str, object]) -> tuple[dict, dict]:
        applied = {}

        def mutate(data):
            nonlocal applied
            risk = data.setdefault("risk", {})
            applied = validate_risk_updates(updates, risk)
            risk.update(applied)

        return self.update(mutate), applied

    def update_weights(self, weights: Mapping[str, object]) -> tuple[dict, dict]:
        applied = validate_weights(weights)

        def mutate(data):
            current = data.setdefault("weights", {})
            current.clear()
            current.update(applied)

        return self.update(mutate), applied
