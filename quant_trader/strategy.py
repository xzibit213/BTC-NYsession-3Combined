"""Unchanged baseline signal logic plus explicit session-close construction.

Research candidates live separately so baseline behavior is not silently promoted.
"""
from __future__ import annotations

from datetime import datetime, timezone
import uuid

from .config import DEFAULT_STRATEGIES
from .models import Candle, PositionState, Signal


class StrategyEngine:
    def __init__(self, name: str, params: dict | None = None, starting_balance: float = 1000.0,
                 symbol: str = "BTCUSDT"):
        self.name = name
        self.symbol = symbol
        self.params = dict(params or DEFAULT_STRATEGIES[name])
        self.pos = PositionState()
        # Kept for source compatibility; audited balances are owned by Ledger.
        self.starting_balance = starting_balance
        self.balance = starting_balance

    @property
    def state(self):
        """Legacy read-only-style view: state.pos/state.balance map to this engine."""
        return self

    @property
    def unit_usd(self) -> float:
        return float(self.params["unit_usd"])

    @staticmethod
    def _hour(ts_ms: int) -> int:
        return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).hour

    def decision_time(self, candle: Candle | dict) -> int:
        if isinstance(candle, dict):
            return int(candle.get("decision_t", candle["t"] + 300000))
        return candle.close_t

    def in_session(self, ts_ms: int) -> bool:
        hour = self._hour(ts_ms)
        if self.params["session"] == "am":
            return 13 <= hour < 16
        return 13 <= hour < 21

    def first_hour(self, ts_ms: int) -> bool:
        return self._hour(ts_ms) == 13

    @staticmethod
    def candle_color(open_: float, close_: float) -> int:
        return 1 if close_ > open_ else -1

    def compute_signal(self, candle, ema200=None, atr14=None, donchian_high=None,
                       donchian_low=None, min_notional: float = 50.0):
        """Return the legacy action for a newly closed candle.

        Indicators remain unused by the baseline, intentionally. decision_t is the
        candle close time; execution occurs afterwards, never retroactively at close.
        """
        candle = candle if isinstance(candle, Candle) else Candle.from_mapping(candle, self.symbol)
        decision_ts = self.decision_time(candle)
        if not self.in_session(decision_ts):
            return None
        p, pos = self.params, self.pos
        o, c = candle.o, candle.c
        color = self.candle_color(o, c)
        if pos.units == 0:
            bias = 1 if p["first_hour_bias"] and self.first_hour(decision_ts) else 0
            units = color + bias
            if units == 0:
                return None
            return Signal("entry", "BUY" if units > 0 else "SELL", float(abs(units)),
                          c, f"entry bias={bias} color={color}", self.symbol, self.name,
                          decision_ts, metadata={"round_trip_id": uuid.uuid4().hex})
        direction = pos.direction
        abs_units = abs(pos.units)
        pnl_pct = ((c - pos.entry_price) / pos.entry_price if direction == 1
                   else (pos.entry_price - c) / pos.entry_price)
        if p["tp_bps"] and pnl_pct >= p["tp_bps"] / 10000:
            return Signal("tp", "SELL" if direction == 1 else "BUY", abs_units, c,
                          f"tp_{p['tp_bps']}bps", self.symbol, self.name, decision_ts)
        # Strategy loss stops are intentionally disabled by user configuration.
        if p.get("sl_bps") and pnl_pct <= -p["sl_bps"] / 10000:
            return Signal("sl", "SELL" if direction == 1 else "BUY", abs_units, c,
                          f"sl_{p['sl_bps']}bps", self.symbol, self.name, decision_ts)
        if p["grid_step_bps"] and pos.grid_level < p["max_grid"] and abs_units < 10:
            grid_trigger = -p["grid_step_bps"] / 10000
            if pnl_pct <= grid_trigger * (pos.grid_level + 1):
                return Signal("grid_add", "BUY" if direction == 1 else "SELL", 1.0, c,
                              f"grid_{pos.grid_level + 1}", self.symbol, self.name, decision_ts)
        if color == pos.last_color:
            next_consec = pos.consec_same + 1
            if next_consec >= p["flip_confirm"]:
                return Signal("flip", "SELL" if direction == 1 else "BUY", abs_units + 1.0,
                              c, f"flip_{p['flip_confirm']}", self.symbol, self.name,
                              decision_ts, new_units=1.0,
                              metadata={"round_trip_id": uuid.uuid4().hex})
            if p["grid_step_bps"] is None and abs_units < 10:
                return Signal("pyramid", "BUY" if direction == 1 else "SELL", 1.0, c,
                              "pyramid", self.symbol, self.name, decision_ts)
        else:
            reduce_units = abs_units * p["reduce_pct"]
            qty_per_unit = abs(pos.btc_qty / abs_units) if abs_units and pos.btc_qty else 0
            remaining_notional = ((abs_units - reduce_units) * qty_per_unit * c
                                  if qty_per_unit else (abs_units - reduce_units) * self.unit_usd)
            reduce_notional = reduce_units * self.unit_usd
            if reduce_notional < min_notional * 1.05 or remaining_notional < min_notional * 1.05:
                reduce_units = abs_units
            if reduce_units > 0:
                return Signal("reduce", "SELL" if direction == 1 else "BUY", reduce_units, c,
                              f"reduce_{int(p['reduce_pct'] * 100)}pct", self.symbol,
                              self.name, decision_ts)
        return None

    def session_close_signal(self, candle: Candle, decision_ts: int | None = None) -> Signal | None:
        if not self.pos.units:
            return None
        ts = decision_ts or candle.close_t
        hour = self._hour(ts)
        end = 16 if self.params["session"] == "am" else 21
        if hour < end or self.pos.units == 0:
            return None
        return Signal("session_close", "SELL" if self.pos.units > 0 else "BUY",
                      abs(self.pos.units), candle.c, "session_close", self.symbol,
                      self.name, ts)

    def forced_close_signal(self, price: float, ts: int, reason: str) -> Signal | None:
        if not self.pos.units:
            return None
        return Signal("forced_close", "SELL" if self.pos.units > 0 else "BUY",
                      abs(self.pos.units), price, reason, self.symbol, self.name, ts)

    def prepare_order_qty(self, signal: Signal, executor) -> float:
        pos, action, price = self.pos, signal.action, signal.price

        def floor(qty):
            return executor.floor_qty(self.symbol, qty) if hasattr(executor, "floor_qty") else executor._round_qty(qty)

        def usd_qty(notional):
            minimum = executor.min_notional
            return (executor.usd_to_qty(self.symbol, notional, price) if callable(minimum)
                    else executor.usd_to_qty(notional, price))

        minimum_attr = executor.min_notional
        minimum = minimum_attr(self.symbol) if callable(minimum_attr) else minimum_attr
        if action in ("tp", "sl", "session_close", "forced_close"):
            qty = floor(abs(pos.btc_qty))
        elif action == "reduce":
            fraction = signal.units / abs(pos.units)
            qty = floor(abs(pos.btc_qty) * min(1.0, fraction))
            remaining = abs(pos.btc_qty) - qty
            if qty * price < minimum * 1.05 or (remaining > 0 and remaining * price < minimum * 1.05):
                signal.units = abs(pos.units)
                qty = floor(abs(pos.btc_qty))
        elif action == "flip":
            signal.close_btc = floor(abs(pos.btc_qty))
            signal.open_btc = usd_qty(signal.new_units * self.unit_usd)
            qty = signal.close_btc + signal.open_btc
        else:
            qty = usd_qty(signal.units * self.unit_usd)
        signal.qty = floor(qty)
        return signal.qty

    def apply_signal(self, signal: Signal, candle_ts: int, fill_price: float | None = None,
                     filled_btc_qty: float | None = None):
        """Update legacy position state after a confirmed fill.

        Returns units_before, units_after, price-based realized PnL for compatibility.
        Broker-realized PnL and commissions remain authoritative in Ledger.
        """
        pos = self.pos
        price = fill_price if fill_price and fill_price > 0 else signal.price
        qty = filled_btc_qty if filled_btc_qty and filled_btc_qty > 0 else signal.qty
        before, realized = pos.units, 0.0
        action = signal.action
        if action == "entry":
            pos.units = signal.units if signal.side == "BUY" else -signal.units
            pos.btc_qty = qty if signal.side == "BUY" else -qty
            pos.entry_price = price
            pos.last_color = pos.direction
            pos.consec_same = 1
            pos.grid_level = 0
            pos.bars_held = 0
            pos.round_trip_id = signal.metadata.get("round_trip_id", uuid.uuid4().hex)
        elif action in ("reduce", "tp", "sl", "session_close", "forced_close"):
            close_qty = min(qty, abs(pos.btc_qty))
            close_units = abs(pos.units) * close_qty / abs(pos.btc_qty) if pos.btc_qty else 0.0
            realized = close_qty * ((price - pos.entry_price) if pos.units > 0 else (pos.entry_price - price))
            self.balance += realized
            pos.units += -close_units if pos.units > 0 else close_units
            pos.btc_qty += -close_qty if pos.btc_qty > 0 else close_qty
            if abs(pos.units) < .001 or abs(pos.btc_qty) < 1e-12:
                pos.units = pos.btc_qty = pos.entry_price = 0.0
                pos.last_color = pos.consec_same = pos.grid_level = pos.bars_held = 0
                pos.round_trip_id = ""
        elif action == "flip":
            close_qty = abs(pos.btc_qty)
            realized = close_qty * ((price - pos.entry_price) if pos.units > 0 else (pos.entry_price - price))
            self.balance += realized
            open_qty = max(0.0, qty - close_qty) if qty > close_qty else signal.open_btc
            pos.units = signal.new_units if signal.side == "BUY" else -signal.new_units
            pos.btc_qty = open_qty if signal.side == "BUY" else -open_qty
            pos.entry_price = price
            pos.last_color = pos.direction
            pos.consec_same = 1
            pos.grid_level = pos.bars_held = 0
            pos.round_trip_id = signal.metadata.get("round_trip_id", uuid.uuid4().hex)
        elif action in ("grid_add", "pyramid"):
            previous = abs(pos.btc_qty)
            pos.units += signal.units if signal.side == "BUY" else -signal.units
            pos.btc_qty += qty if signal.side == "BUY" else -qty
            pos.entry_price = (pos.entry_price * previous + price * qty) / abs(pos.btc_qty)
            if action == "grid_add":
                pos.grid_level += 1
            else:
                pos.consec_same += 1
        if pos.units:
            pos.bars_held += 1
        return before, pos.units, realized


class ResearchEngine(StrategyEngine):
    """Explicit research-only color hypothesis with optional regime/time exits."""

    def compute_signal(self, candle, ema200=None, atr14=None, donchian_high=None,
                       donchian_low=None, min_notional: float = 50.0):
        candle = candle if isinstance(candle, Candle) else Candle.from_mapping(candle, self.symbol)
        ts = self.decision_time(candle)
        if not self.in_session(ts):
            return None
        pos = self.pos
        time_exit = self.params.get("time_exit_bars")
        if pos.units and time_exit and pos.bars_held >= int(time_exit):
            return Signal("reduce", "SELL" if pos.units > 0 else "BUY", abs(pos.units),
                          candle.c, "time_exit", self.symbol, self.name, ts)
        color = 1 if candle.c > candle.o else -1 if candle.c < candle.o else 0
        mode = self.params["research_mode"]
        desired = color if mode == "momentum" else -color
        regime = self.params.get("regime", "none")
        allowed = desired != 0
        if allowed and regime == "ema200" and ema200:
            allowed = (desired > 0 and candle.c > ema200) or (desired < 0 and candle.c < ema200)
        elif allowed and regime == "donchian" and donchian_high is not None:
            if mode == "momentum":
                allowed = candle.c >= donchian_high if desired > 0 else candle.c <= donchian_low
            else:
                allowed = candle.c <= donchian_low if desired > 0 else candle.c >= donchian_high
        if pos.units and (not allowed or pos.direction != desired):
            return Signal("flip" if allowed else "reduce", "SELL" if pos.units > 0 else "BUY",
                          abs(pos.units) + 1 if allowed else abs(pos.units), candle.c,
                          "research_reverse" if allowed else "regime_or_neutral_exit",
                          self.symbol, self.name, ts, new_units=1.0 if allowed else None,
                          metadata={"round_trip_id": uuid.uuid4().hex})
        if not pos.units and allowed:
            return Signal("entry", "BUY" if desired > 0 else "SELL", 1.0, candle.c,
                          f"research_{mode}_{regime}", self.symbol, self.name, ts,
                          metadata={"round_trip_id": uuid.uuid4().hex})
        return None
