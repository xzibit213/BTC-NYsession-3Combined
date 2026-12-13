"""Validated, non-secret application configuration."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STRATEGY_NAMES = ("BIAS_L", "TP0.005", "GRID25_10")
DEFAULT_STRATEGIES: dict[str, dict[str, Any]] = {
    "BIAS_L": {
        "session": "am", "first_hour_bias": True, "reduce_pct": 0.5,
        "flip_confirm": 1, "tp_bps": None, "sl_bps": None,
        "grid_step_bps": None, "max_grid": 0, "unit_usd": 120.0,
    },
    "TP0.005": {
        "session": "full", "first_hour_bias": False, "reduce_pct": 0.5,
        "flip_confirm": 1, "tp_bps": 50, "sl_bps": None,
        "grid_step_bps": None, "max_grid": 0, "unit_usd": 150.0,
    },
    "GRID25_10": {
        "session": "full", "first_hour_bias": False, "reduce_pct": 0.5,
        "flip_confirm": 1, "tp_bps": None, "sl_bps": None,
        "grid_step_bps": 25, "max_grid": 10, "unit_usd": 110.0,
    },
}


@dataclass(frozen=True)
class Settings:
    symbols: tuple[str, ...]
    seed: int = 42
    timeframe: str = "5m"
    session_start_utc: int = 13
    bias_session_end_utc: int = 16
    session_end_utc: int = 21
    starting_balance_per_strategy: float = 1000.0
    daily_profit_target_per_strategy: float = 5.0
    portfolio_daily_disaster_stop_pct: float = 10.0
    max_gross_leverage: float = 3.0
    strategy_loss_stops_enabled: bool = False
    fee_bps: float = 5.0
    slippage_bps: float = 1.0
    max_bar_participation: float = 0.01
    data_start: str = "2023-01-01"
    database_path: str = "quant_trader.db"
    data_directory: str = "data"
    report_directory: str = "reports"
    allow_mainnet: bool = False
    order_enabled_by_default: bool = False
    strategies: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {k: dict(v) for k, v in DEFAULT_STRATEGIES.items()}
    )

    @property
    def interval_ms(self) -> int:
        if self.timeframe != "5m":
            raise ValueError("This build currently supports only the 5m timeframe")
        return 5 * 60 * 1000

    @property
    def starting_equity(self) -> float:
        return self.starting_balance_per_strategy * len(STRATEGY_NAMES)

    def validate(self) -> None:
        if len(self.symbols) != 15 or len(set(self.symbols)) != 15:
            raise ValueError("Exactly 15 unique symbols are required")
        if any(not s.endswith("USDT") or not s.isalnum() for s in self.symbols):
            raise ValueError("Symbols must be alphanumeric Binance USDT perpetual symbols")
        if not 0 <= self.session_start_utc < self.bias_session_end_utc < self.session_end_utc <= 24:
            raise ValueError("Invalid UTC session boundaries")
        for name in STRATEGY_NAMES:
            if name not in self.strategies:
                raise ValueError(f"Missing strategy configuration: {name}")
            if self.strategies[name]["unit_usd"] <= 0:
                raise ValueError(f"Invalid unit size for {name}")
        if self.starting_balance_per_strategy != 1000.0:
            raise ValueError("The approved baseline uses fixed $1,000 paper balances")
        if self.daily_profit_target_per_strategy <= 0:
            raise ValueError("Daily profit target must be positive")
        if not 0 < self.portfolio_daily_disaster_stop_pct < 100:
            raise ValueError("Daily disaster stop must be between 0 and 100 percent")
        if self.max_gross_leverage <= 0:
            raise ValueError("Gross leverage cap must be positive")
        if min(self.fee_bps, self.slippage_bps) < 0:
            raise ValueError("Costs cannot be negative")
        if not 0 < self.max_bar_participation <= 1:
            raise ValueError("Bar participation must be in (0, 1]")
        if self.allow_mainnet:
            raise ValueError("Mainnet is disabled for this implementation")


def load_settings(path: str | Path = "quant_config.json") -> Settings:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    raw["symbols"] = tuple(s.upper() for s in raw["symbols"])
    settings = Settings(**raw)
    settings.validate()
    return settings
