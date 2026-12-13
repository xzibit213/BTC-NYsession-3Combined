"""Event-driven multi-asset backtester using the same baseline signal engine.

Signals use closed candles. Fills occur at the next available bar open with adverse
slippage, fees, optional lot rules, volume participation, funding, and portfolio caps.
"""
from __future__ import annotations

import heapq
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from .broker import SymbolRules
from .config import STRATEGY_NAMES, Settings
from .indicators import Indicators
from .metrics import daily_returns, moving_block_bootstrap_ci, performance_summary
from .models import Candle, PositionState, Signal
from .strategy import ResearchEngine, StrategyEngine
from .universe import assignments_for_session


@dataclass
class BacktestResult:
    equity: pd.DataFrame
    trades: pd.DataFrame
    assignments: pd.DataFrame
    audit: pd.DataFrame
    config: dict

    def summary(self) -> dict:
        output = {"config": self.config, "strategies": {}, "portfolio": {}}
        for name in (*STRATEGY_NAMES, "PORTFOLIO"):
            if name not in self.equity:
                continue
            trades = self.trades[self.trades.strategy == name] if name != "PORTFOLIO" and not self.trades.empty else self.trades
            costs = float(trades.get("fee", pd.Series(dtype=float)).sum() + trades.get("slippage_cost", pd.Series(dtype=float)).sum())
            turnover = float(trades.get("notional", pd.Series(dtype=float)).sum())
            metrics = performance_summary(self.equity[name], trades, costs, turnover)
            returns = daily_returns(self.equity[name])
            metrics["daily_return_bootstrap"] = moving_block_bootstrap_ci(returns)
            output["portfolio" if name == "PORTFOLIO" else "strategies"][name if name != "PORTFOLIO" else "summary"] = metrics
        if not self.trades.empty:
            coin_rows = []
            for (strategy, symbol), group in self.trades.groupby(["strategy", "symbol"]):
                coin_rows.append({"strategy": strategy, "symbol": symbol,
                                  "net_trade_pnl": float(group.pnl.sum()),
                                  "fees": float(group.fee.sum()),
                                  "turnover": float(group.notional.sum()),
                                  "fills": int(len(group[group.action != "funding"]))})
            output["strategy_coin"] = coin_rows
        return output

    def save(self, directory: str | Path) -> None:
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        self.equity.to_csv(path / "equity.csv")
        self.trades.to_csv(path / "trades.csv", index=False)
        self.assignments.to_csv(path / "assignments.csv", index=False)
        self.audit.to_csv(path / "audit.csv", index=False)
        (path / "summary.json").write_text(json.dumps(self.summary(), indent=2, default=_json_default), encoding="utf-8")


def _json_default(value):
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    raise TypeError(type(value).__name__)


@dataclass
class _Book:
    engine: StrategyEngine
    halted: bool = False
    day_start_equity: float = 1000.0


@dataclass
class _Market:
    indicators: Indicators = field(default_factory=Indicators)
    pending: Signal | None = None


class Backtester:
    def __init__(self, settings: Settings, bars: dict[str, pd.DataFrame],
                 funding: dict[str, pd.DataFrame] | None = None,
                 rules: dict[str, SymbolRules] | None = None,
                 cost_multiplier: float = 1.0,
                 active_strategies: tuple[str, ...] = STRATEGY_NAMES):
        self.settings = settings
        self.bars = bars
        self.funding = funding or {}
        self.rules = rules or {}
        if cost_multiplier <= 0:
            raise ValueError("cost_multiplier must be positive")
        self.active_strategies = active_strategies
        if not active_strategies or any(name not in STRATEGY_NAMES for name in active_strategies):
            raise ValueError("Invalid active strategy set")
        self.fee_rate = settings.fee_bps * cost_multiplier / 10000
        self.slippage_rate = settings.slippage_bps * cost_multiplier / 10000
        self.cash = {name: settings.starting_balance_per_strategy for name in STRATEGY_NAMES}
        self.books: dict[str, _Book] = {}
        self.markets = {symbol: _Market() for symbol in bars}
        self.assignment_map: dict[str, dict[str, tuple[str, ...]]] = {}
        self.owner: dict[str, str] = {}
        self.trade_rows: list[dict] = []
        self.audit_rows: list[dict] = []
        self.assignment_rows: list[dict] = []
        self.equity_rows: list[dict] = []
        self.round_trip_counter = 0
        self.portfolio_halted = False
        self.portfolio_day_start = settings.starting_equity
        self.current_date = None
        self.last_prices: dict[str, float] = {}

    def _new_round_trip(self) -> str:
        self.round_trip_counter += 1
        return f"rt-{self.round_trip_counter}"

    def _change_session(self, session_date) -> None:
        self.current_date = session_date
        key = session_date.isoformat()
        self.assignment_map[key] = assignments_for_session(self.settings.symbols, session_date, self.settings.seed)
        self.owner = {symbol: strategy for strategy, symbols in self.assignment_map[key].items() for symbol in symbols}
        self.books = {}
        for strategy in self.active_strategies:
            engine_map = self.assignment_map[key][strategy]
            for symbol in engine_map:
                params = self.settings.strategies[strategy]
                engine_class = ResearchEngine if params.get("research_mode") else StrategyEngine
                engine = engine_class(strategy, params, self.settings.starting_balance_per_strategy, symbol)
                self.books[symbol] = _Book(engine, day_start_equity=self.cash[strategy])
            self.assignment_rows.extend({"session_date": key, "strategy": strategy, "symbol": s}
                                        for s in engine_map)
        self.portfolio_day_start = sum(self.cash.values())
        self.portfolio_halted = False
        for market in self.markets.values():
            market.pending = None

    def _position_equity(self, strategy: str, prices: dict[str, float]) -> float:
        value = self.cash[strategy]
        for symbol, book in self.books.items():
            if book.engine.name != strategy:
                continue
            pos = book.engine.pos
            price = prices.get(symbol, self.last_prices.get(symbol, pos.entry_price))
            if pos.btc_qty and price:
                value += pos.btc_qty * (price - pos.entry_price) if pos.btc_qty > 0 else abs(pos.btc_qty) * (pos.entry_price - price)
        return float(value)

    def _portfolio_equity(self, prices: dict[str, float]) -> float:
        return sum(self._position_equity(name, prices) for name in STRATEGY_NAMES)

    def _gross(self, prices: dict[str, float]) -> float:
        return sum(abs(book.engine.pos.btc_qty) * prices.get(symbol, book.engine.pos.entry_price)
                   for symbol, book in self.books.items() if book.engine.pos.btc_qty)

    def _floor(self, symbol: str, qty: float) -> float:
        rule = self.rules.get(symbol)
        if not rule or rule.step_size <= 0:
            return qty
        return np.floor(max(qty, 0) / rule.step_size + 1e-12) * rule.step_size

    def _audit(self, timestamp: int, code: str, details: dict) -> None:
        self.audit_rows.append({"timestamp": pd.to_datetime(timestamp, unit="ms", utc=True),
                                "code": code, **details})

    def _fill_price(self, raw: float, side: str) -> float:
        return raw * (1 + self.slippage_rate if side == "BUY" else 1 - self.slippage_rate)

    def _record_trade(self, ts: int, strategy: str, symbol: str, action: str, side: str,
                      qty: float, price: float, raw_price: float, gross: float, fee: float,
                      round_trip_id: str, opening: bool, partial: bool) -> None:
        slippage = qty * abs(price - raw_price)
        self.trade_rows.append({
            "timestamp": pd.to_datetime(ts, unit="ms", utc=True), "strategy": strategy,
            "symbol": symbol, "action": action, "side": side, "qty": qty,
            "price": price, "notional": qty * price, "gross_pnl": gross,
            "fee": fee, "slippage_cost": slippage, "pnl": gross - fee,
            "round_trip_id": round_trip_id, "is_opening": opening, "partial": partial,
        })

    def _capacity(self, bar: dict) -> float:
        return max(0.0, float(bar["volume"]) * self.settings.max_bar_participation)

    def _open(self, book: _Book, signal: Signal, units: float, qty: float, price: float,
              raw: float, ts: int, capacity: float, opening_action: str) -> float:
        if units <= 0 or qty <= 0 or capacity <= 0 or self.portfolio_halted or book.halted:
            return 0.0
        pos = book.engine.pos
        direction = 1 if signal.side == "BUY" else -1
        if pos.units and pos.direction != direction:
            raise RuntimeError("Cannot add while position is opposite")
        qty = min(self._floor(signal.symbol, qty), capacity)
        if qty <= 0:
            return 0.0
        equity = max(0.0, self._portfolio_equity({signal.symbol: raw}))
        available = max(0.0, self.settings.max_gross_leverage * equity - self._gross({signal.symbol: raw}))
        qty = min(qty, available / price)
        qty = self._floor(signal.symbol, qty)
        if qty <= 0:
            self._audit(ts, "LEVERAGE_CAP", {"strategy": book.engine.name, "symbol": signal.symbol})
            return 0.0
        # Quantity caps scale units using the uncapped intended quantity supplied by caller.
        intended_qty = signal.metadata.get("intended_open_qty")
        if intended_qty is None or intended_qty <= 0:
            raise ValueError("Every opening signal requires positive intended_open_qty")
        units = units * min(1.0, qty / intended_qty)
        fee = qty * price * self.fee_rate
        previous_qty = abs(pos.btc_qty)
        if not pos.units:
            pos.units = direction * units
            pos.btc_qty = direction * qty
            pos.entry_price = price
            pos.last_color = direction
            pos.consec_same = 1
            pos.grid_level = 0
            pos.round_trip_id = self._new_round_trip()
        else:
            pos.units += direction * units
            pos.btc_qty += direction * qty
            pos.entry_price = (pos.entry_price * previous_qty + price * qty) / abs(pos.btc_qty)
            if opening_action == "grid_add":
                pos.grid_level += 1
        pos.bars_held = 0
        self.cash[book.engine.name] -= fee
        self._record_trade(ts, book.engine.name, signal.symbol, opening_action, signal.side,
                           qty, price, raw, 0.0, fee, pos.round_trip_id, True, qty + 1e-12 < intended_qty)
        return qty

    def _close(self, book: _Book, signal: Signal, requested_fraction: float, price: float,
               raw: float, ts: int, capacity: float, action: str) -> float:
        pos = book.engine.pos
        old_qty = abs(pos.btc_qty)
        if old_qty <= 0 or capacity <= 0:
            return 0.0
        fraction = min(1.0, max(0.0, requested_fraction))
        intended = old_qty * fraction
        qty = min(self._floor(signal.symbol, intended), capacity)
        if qty <= 0:
            return 0.0
        direction = pos.direction
        side = "SELL" if direction == 1 else "BUY"
        gross = qty * (price - pos.entry_price) * direction
        fee = qty * price * self.fee_rate
        old_units = abs(pos.units)
        units = old_units * qty / old_qty
        self.cash[book.engine.name] += gross - fee
        self._record_trade(ts, book.engine.name, signal.symbol, action, side, qty, price, raw,
                           gross, fee, pos.round_trip_id, False, qty + 1e-12 < intended)
        pos.btc_qty -= direction * qty
        pos.units -= direction * units
        if qty >= old_qty - 1e-12 or abs(pos.btc_qty) < 1e-12:
            book.engine.pos = PositionState()
        return qty

    def _execute(self, symbol: str, signal: Signal, bar: dict, capacity: float) -> None:
        book = self.books.get(symbol)
        if not book or book.engine.name != signal.strategy:
            self._audit(signal.decision_ts, "STALE_ASSIGNMENT", {"symbol": symbol, "strategy": signal.strategy})
            return
        raw = float(bar["open"])
        side = signal.side
        price = self._fill_price(raw, side)
        pos = book.engine.pos
        if signal.action in ("reduce", "tp", "sl", "session_close", "forced_close"):
            fraction = min(1.0, signal.units / abs(pos.units)) if pos.units else 0
            self._close(book, signal, fraction, price, raw, int(bar["timestamp"]), capacity, signal.action)
        elif signal.action == "flip":
            # Closing has priority. New exposure is opened only if the close filled fully.
            old_qty = abs(pos.btc_qty)
            closed = self._close(book, signal, 1.0, price, raw, int(bar["timestamp"]), capacity, "flip_close")
            if closed >= old_qty - 1e-12:
                remaining = max(0.0, capacity - closed)
                open_signal = Signal("entry", side, 1.0, price, signal.reason, symbol,
                                     signal.strategy, signal.decision_ts)
                intended = book.engine.unit_usd / price
                open_signal.metadata["intended_open_qty"] = intended
                self._open(book, open_signal, 1.0, intended, price, raw, int(bar["timestamp"]), remaining, "flip_open")
        elif signal.action in ("entry", "grid_add", "pyramid"):
            intended = signal.units * book.engine.unit_usd / price
            signal.metadata["intended_open_qty"] = intended
            self._open(book, signal, signal.units, intended, price, raw, int(bar["timestamp"]),
                       capacity, signal.action)

    def _funding_events(self, symbol: str, timestamp: int, price: float) -> None:
        frame = self.funding.get(symbol)
        if frame is None or frame.empty or symbol not in self.books:
            return
        due = frame[frame.timestamp <= timestamp]
        if due.empty:
            return
        book = self.books[symbol]
        pos = book.engine.pos
        for row in due.itertuples():
            key = f"{symbol}:{int(row.timestamp)}"
            if book.engine.params.get("_last_funding") == key:
                continue
            if pos.btc_qty:
                amount = -pos.btc_qty * price * float(row.funding_rate)
                self.cash[book.engine.name] += amount
                self.trade_rows.append({
                    "timestamp": pd.to_datetime(int(row.timestamp), unit="ms", utc=True),
                    "strategy": book.engine.name, "symbol": symbol, "action": "funding",
                    "side": "", "qty": 0.0, "price": price, "notional": 0.0,
                    "gross_pnl": amount, "fee": 0.0, "slippage_cost": 0.0, "pnl": amount,
                    "round_trip_id": pos.round_trip_id, "is_opening": False, "partial": False,
                })
            book.engine.params["_last_funding"] = key
        self.funding[symbol] = frame[frame.timestamp > timestamp]

    def _check_halts(self, timestamp: int, prices: dict[str, float]) -> None:
        portfolio = self._portfolio_equity(prices)
        loss_limit = -self.settings.portfolio_daily_disaster_stop_pct / 100 * self.portfolio_day_start
        if not self.portfolio_halted and portfolio - self.portfolio_day_start <= loss_limit:
            self.portfolio_halted = True
            self._audit(timestamp, "PORTFOLIO_DISASTER_STOP", {"equity": portfolio})
        for strategy in STRATEGY_NAMES:
            books = [b for b in self.books.values() if b.engine.name == strategy]
            if not books or all(b.halted for b in books):
                continue
            start = sum(b.day_start_equity for b in books) / len(books)
            pnl = self._position_equity(strategy, prices) - start
            if pnl >= self.settings.daily_profit_target_per_strategy:
                self._audit(timestamp, "PROFIT_TARGET", {"strategy": strategy, "net_pnl": pnl})
                for book in books:
                    book.halted = True
        if self.portfolio_halted:
            for book in self.books.values():
                book.halted = True
        # Queue liquidation at the next bar open after a close-based target trigger.
        for symbol, book in self.books.items():
            if book.halted and book.engine.pos.units:
                self.markets[symbol].pending = book.engine.forced_close_signal(
                    prices[symbol], timestamp, "daily_target" if not self.portfolio_halted else "portfolio_disaster")

    def run(self) -> BacktestResult:
        streams = []
        for symbol, frame in self.bars.items():
            required = {"timestamp", "open", "high", "low", "close", "volume"}
            if frame.empty or not required.issubset(frame.columns):
                raise ValueError(f"Missing kline data for {symbol}")
            clean = frame.copy().sort_values("timestamp").drop_duplicates("timestamp")
            clean["symbol"] = symbol
            streams.append(clean.to_dict("records"))
        first_timestamp = None
        for bar in heapq.merge(*streams, key=lambda row: row["timestamp"]):
            # heapq.merge loses symbol, so recover it from the tagged private field if absent.
            symbol = bar.get("symbol") or bar.get("_symbol")
            if symbol is None:
                raise ValueError("Each bar must include its symbol")
            timestamp = int(bar["timestamp"])
            session_date = pd.to_datetime(timestamp, unit="ms", utc=True).date()
            if self.current_date != session_date:
                if self.current_date is not None and any(b.engine.pos.units for b in self.books.values()):
                    # Silently resetting these books would make PnL disappear.
                    raise RuntimeError(f"Unclosed position across UTC date {session_date}; inspect data gaps")
                self._change_session(session_date)
            if first_timestamp is None:
                first_timestamp = timestamp
                self.equity_rows.append({"timestamp": pd.to_datetime(timestamp, unit="ms", utc=True),
                                         **{name: self.cash[name] for name in STRATEGY_NAMES},
                                         "PORTFOLIO": sum(self.cash.values())})
            market = self.markets[symbol]
            if market.pending is not None:
                # The current bar's final volume is unknowable at its open. Use the
                # previous closed bar as a conservative, point-in-time liquidity proxy.
                previous_volume = market.indicators.volumes[-1] if market.indicators.volumes else 0.0
                capacity = max(0.0, previous_volume * self.settings.max_bar_participation)
                self._execute(symbol, market.pending, bar, capacity)
                market.pending = None
            self._funding_events(symbol, timestamp, float(bar["open"]))
            candle = Candle(timestamp, float(bar["open"]), float(bar["high"]), float(bar["low"]),
                            float(bar["close"]), float(bar["volume"]), symbol)
            market.indicators.update(candle)
            self.last_prices[symbol] = candle.c
            book = self.books.get(symbol)
            decision_ts = candle.close_t
            if book and market.indicators.ready():
                if book.engine.pos.units:
                    book.engine.pos.bars_held += 1
                close_signal = book.engine.session_close_signal(candle, decision_ts)
                if close_signal:
                    market.pending = close_signal
                elif not book.halted and not self.portfolio_halted:
                    high, low = market.indicators.get_donchian(20, exclude_last=True)
                    signal = book.engine.compute_signal(candle, market.indicators.ema200,
                        market.indicators.atr14, high, low,
                        self.rules.get(symbol).min_notional if symbol in self.rules else 5.0)
                    if signal:
                        market.pending = signal
            # Mark at each closed bar and evaluate targets using all latest prices.
            self._check_halts(decision_ts, dict(self.last_prices))
            row = {"timestamp": pd.to_datetime(decision_ts, unit="ms", utc=True)}
            for strategy in STRATEGY_NAMES:
                row[strategy] = self._position_equity(strategy, self.last_prices)
            row["PORTFOLIO"] = sum(row[name] for name in STRATEGY_NAMES)
            self.equity_rows.append(row)
        equity = pd.DataFrame(self.equity_rows).drop_duplicates("timestamp", keep="last").set_index("timestamp").sort_index()
        trades = pd.DataFrame(self.trade_rows)
        assignments = pd.DataFrame(self.assignment_rows)
        audit = pd.DataFrame(self.audit_rows)
        config = {"fee_bps": self.settings.fee_bps, "slippage_bps": self.settings.slippage_bps,
                  "fee_rate_applied": self.fee_rate, "slippage_rate_applied": self.slippage_rate,
                  "profit_target_per_strategy": self.settings.daily_profit_target_per_strategy,
                  "strategy_loss_stops": self.settings.strategy_loss_stops_enabled,
                  "seed": self.settings.seed, "fill_model": "next_bar_open"}
        return BacktestResult(equity, trades, assignments, audit, config)
