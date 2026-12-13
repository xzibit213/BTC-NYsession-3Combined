"""Shared immutable signals and serializable position state."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Candle:
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float
    symbol: str = ""

    @property
    def close_t(self) -> int:
        return self.t + 5 * 60 * 1000

    @classmethod
    def from_mapping(cls, value: dict[str, Any], symbol: str = "") -> "Candle":
        return cls(
            t=int(value["t"]), o=float(value["o"]), h=float(value["h"]),
            l=float(value["l"]), c=float(value["c"]), v=float(value["v"]),
            symbol=symbol or value.get("symbol", ""),
        )


@dataclass
class PositionState:
    units: float = 0.0
    btc_qty: float = 0.0
    entry_price: float = 0.0
    grid_level: int = 0
    last_color: int = 0
    consec_same: int = 0
    bars_held: int = 0
    round_trip_id: str = ""

    @property
    def direction(self) -> int:
        return 1 if self.units > 0 else -1 if self.units < 0 else 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "PositionState":
        allowed = cls.__dataclass_fields__
        return cls(**{k: v for k, v in value.items() if k in allowed})


@dataclass
class Signal:
    action: str
    side: str
    units: float
    price: float
    reason: str
    symbol: str
    strategy: str
    decision_ts: int
    new_units: float | None = None
    qty: float = 0.0
    close_btc: float = 0.0
    open_btc: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    # Mapping compatibility for the original test harness and integrations.
    def __getitem__(self, key: str):
        return getattr(self, key)

    def __setitem__(self, key: str, value) -> None:
        setattr(self, key, value)

    def get(self, key: str, default=None):
        return getattr(self, key, default)


@dataclass
class OrderResult:
    success: bool
    client_order_id: str
    symbol: str
    side: str
    qty: float = 0.0
    avg_price: float = 0.0
    order_id: str = ""
    status: str = ""
    error: str = ""
    uncertain: bool = False
    raw: dict[str, Any] = field(default_factory=dict)
