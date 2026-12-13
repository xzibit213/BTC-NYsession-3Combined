"""Fail-closed multi-asset Testnet runner with recovery and broker audit."""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from binance.websocket.um_futures.websocket_client import UMFuturesWebsocketClient

from .broker import BinanceBroker
from .config import STRATEGY_NAMES, Settings
from .data import utc_ms
from .indicators import Indicators
from .ledger import AuditError, Ledger, utc_now
from .models import Candle, PositionState, Signal
from .reports import daily_report
from .strategy import StrategyEngine
from .universe import assignment_rows, assignments_for_session

log = logging.getLogger(__name__)


class InstanceLock:
    """OS-backed non-blocking lock; a crashed process releases it automatically."""
    def __init__(self, path: str = "quant_trader.lock"):
        self.path, self.handle = path, None

    def acquire(self) -> None:
        self.handle = os.open(self.path, os.O_RDWR | os.O_CREAT)
        try:
            os.lseek(self.handle, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.lseek(self.handle, 0, os.SEEK_SET)
            os.write(self.handle, str(os.getpid()).encode())
        except OSError as exc:
            os.close(self.handle)
            self.handle = None
            raise RuntimeError("Another live_trader.py instance is already running") from exc

    def release(self) -> None:
        if self.handle is None:
            return
        os.lseek(self.handle, 0, os.SEEK_SET)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_UN)
        finally:
            os.close(self.handle)
            self.handle = None


class MultiAssetLiveTrader:
    def __init__(self, settings: Settings, broker: BinanceBroker, ledger: Ledger,
                 orders_enabled: bool = False):
        self.settings = settings
        self.broker = broker
        self.ledger = ledger
        self.orders_enabled = orders_enabled
        self.engines: dict[tuple[str, str], StrategyEngine] = {}
        self.indicators = {symbol: Indicators() for symbol in settings.symbols}
        self.last_candle_ts = {symbol: 0 for symbol in settings.symbols}
        self.last_prices: dict[str, float] = {}
        self.halted: dict[str, str] = {name: "" for name in STRATEGY_NAMES}
        self.entries_blocked = False
        self.order_uncertain = False
        self.reject_counts = {name: 0 for name in STRATEGY_NAMES}
        self.session_date = datetime.now(timezone.utc).date()
        self.session_key = self.session_date.isoformat()
        self.assignments = assignments_for_session(settings.symbols, self.session_date, settings.seed)
        self.portfolio_day_start = settings.starting_equity
        self.ws_client = None
        self.running = False
        self.needs_reconnect = False
        self.reconnect_attempts = 0
        self.last_report_date = None
        self.last_account_fetch = 0.0
        self.cached_account: dict = {}

    def _account(self, refresh: bool = False) -> dict:
        if refresh or time.monotonic() - self.last_account_fetch > 60 or not self.cached_account:
            self.cached_account = self.broker.account()
            self.last_account_fetch = time.monotonic()
        return self.cached_account

    def setup_session(self) -> None:
        self.broker.load_symbol_rules(self.settings.symbols)
        if self.broker.position_mode().get("dualSidePosition"):
            raise RuntimeError("Binance account must use One-Way position mode")
        self.ledger.save_assignments(assignment_rows(self.settings.symbols, self.session_date, self.settings.seed))
        self.sync_broker_history()
        self._restore_and_recover()
        self.engines = {}
        states = self.ledger.load_states(self.session_key)
        for strategy, symbols in self.assignments.items():
            for symbol in symbols:
                engine = StrategyEngine(strategy, self.settings.strategies[strategy],
                                        self.settings.starting_balance_per_strategy, symbol)
                if (strategy, symbol) in states:
                    engine.pos = PositionState.from_dict(states[strategy, symbol])
                self.engines[strategy, symbol] = engine
        for strategy in STRATEGY_NAMES:
            self.ledger.start_session(self.session_key, strategy, self._strategy_unrealized(strategy))
            with self.ledger.connect() as conn:
                row = conn.execute("SELECT status FROM sessions WHERE session_date=? AND strategy=?",
                                   (self.session_key, strategy)).fetchone()
            if row and row["status"] not in ("ACTIVE", "CLOSED"):
                self.halted[strategy] = row["status"]
        self._reconcile_positions()
        with self.ledger.connect() as conn:
            row = conn.execute("SELECT SUM(start_equity) value FROM sessions WHERE session_date=?", (self.session_key,)).fetchone()
        self.portfolio_day_start = float(row["value"]) if row and row["value"] is not None else self.settings.starting_equity
        self._record_equity(int(time.time() * 1000))

    def sync_broker_history(self) -> None:
        start = utc_ms(self.session_key) - 12 * 3600 * 1000
        for symbol in self.settings.symbols:
            last_id = self.ledger.last_fill_id(symbol)
            try:
                fills = self.broker.fetch_fills(symbol, from_id=last_id + 1 if last_id is not None else None,
                                                start_time=None if last_id is not None else start)
                for fill in fills:
                    try:
                        self.ledger.record_fill(fill)
                    except AuditError:
                        self.entries_blocked = True
            except Exception as exc:
                self.entries_blocked = True
                self.ledger.audit("CRITICAL", "FILL_SYNC_FAILED", str(exc), {"symbol": symbol})
        last_income = self.ledger.last_income_time()
        try:
            incomes = self.broker.fetch_income((last_income + 1) if last_income else start,
                                               income_type="FUNDING_FEE")
            for income in incomes:
                self.ledger.record_income(income)
        except Exception as exc:
            self.entries_blocked = True
            self.ledger.audit("CRITICAL", "INCOME_SYNC_FAILED", str(exc))
        account = self._account(refresh=True)
        self.ledger.record_broker_snapshot(account)

    def _restore_and_recover(self) -> None:
        latest = self.ledger.load_latest_states()
        actual = self.broker.positions()
        if not actual:
            return
        # Current-session states are restored by setup_session. Previous open books
        # must be flattened under their original owner before rotating assignments.
        current = self.ledger.load_states(self.session_key)
        if current:
            return
        recovery: dict[str, tuple[StrategyEngine, str]] = {}
        for symbol, quantity in actual.items():
            candidates = [(strategy, state) for (strategy, sym), state in latest.items()
                          if sym == symbol and abs(float(state.get("btc_qty", 0))) > 0]
            if len(candidates) != 1:
                self.entries_blocked = True
                self.ledger.audit("CRITICAL", "UNKNOWN_BROKER_POSITION",
                                  "Cannot assign broker position to a persisted strategy state",
                                  {"symbol": symbol, "quantity": quantity})
                continue
            strategy, state = candidates[0]
            engine = StrategyEngine(strategy, self.settings.strategies[strategy],
                                    self.settings.starting_balance_per_strategy, symbol)
            engine.pos = PositionState.from_dict(state)
            recovery[symbol] = (engine, self._latest_state_date(strategy, symbol))
        if self.entries_blocked:
            return
        if not self.orders_enabled:
            self.entries_blocked = True
            self.ledger.audit("CRITICAL", "RECOVERY_ORDERS_DISABLED",
                              "Previous positions exist but order-enabled recovery was not requested")
            return
        for symbol, (engine, state_date) in recovery.items():
            price = self.last_prices.get(symbol) or self._mark_price(symbol)
            signal = engine.forced_close_signal(price, int(time.time() * 1000), "previous_session_recovery")
            if signal and self._execute_signal(engine, signal, state_date):
                self._mark_price(symbol)
        remaining = self.broker.positions()
        if remaining:
            self.entries_blocked = True
            self.ledger.audit("CRITICAL", "RECOVERY_INCOMPLETE", "Positions remain after recovery", remaining)

    def _latest_state_date(self, strategy: str, symbol: str) -> str:
        with self.ledger.connect() as conn:
            row = conn.execute("SELECT MAX(session_date) d FROM strategy_states WHERE strategy=? AND symbol=?",
                               (strategy, symbol)).fetchone()
        return row["d"] or self.session_key

    def _mark_price(self, symbol: str) -> float:
        response = self.broker.client.mark_price(symbol=symbol)
        price = float(response["markPrice"])
        self.last_prices[symbol] = price
        return price

    def _reconcile_positions(self) -> None:
        expected = {symbol: engine.pos.btc_qty for (strategy, symbol), engine in self.engines.items()
                    if abs(engine.pos.btc_qty) > 0}
        actual = self.broker.positions()
        discrepancies = []
        for symbol in set(expected) | set(actual):
            tolerance = max(self.broker.rules[symbol].step_size, 1e-12)
            if abs(expected.get(symbol, 0.0) - actual.get(symbol, 0.0)) > tolerance:
                discrepancies.append({"symbol": symbol, "expected": expected.get(symbol, 0.0),
                                      "actual": actual.get(symbol, 0.0)})
        if discrepancies:
            self.entries_blocked = True
            self.ledger.audit("CRITICAL", "POSITION_MISMATCH", "Broker/local positions do not reconcile",
                              {"discrepancies": discrepancies})
        else:
            self.ledger.audit("INFO", "POSITION_RECONCILED", "Broker and local positions match",
                              {"positions": actual})

    def warmup(self) -> None:
        now_ms = int(time.time() * 1000)
        for symbol in self.settings.symbols:
            raw = self.broker.klines(symbol, self.settings.timeframe, limit=201)
            closed = [k for k in raw if int(k[6]) < now_ms][-200:]
            if len(closed) < 200:
                raise RuntimeError(f"Insufficient closed-candle warmup for {symbol}")
            for item in closed:
                candle = Candle(int(item[0]), float(item[1]), float(item[2]), float(item[3]),
                                float(item[4]), float(item[5]), symbol)
                self.indicators[symbol].update(candle)
                self.last_candle_ts[symbol] = max(self.last_candle_ts[symbol], candle.t)
                self.last_prices[symbol] = candle.c
        log.info("Warmup complete for %d symbols", len(self.settings.symbols))

    def _strategy_unrealized(self, strategy: str) -> float:
        result = 0.0
        for (name, symbol), engine in self.engines.items():
            if name != strategy or not engine.pos.btc_qty:
                continue
            price = self.last_prices.get(symbol, engine.pos.entry_price)
            pos = engine.pos
            result += pos.btc_qty * (price - pos.entry_price) if pos.btc_qty > 0 else abs(pos.btc_qty) * (pos.entry_price - price)
        return result

    def _strategy_equity(self, strategy: str) -> float:
        return self.ledger.balances()[strategy] + self._strategy_unrealized(strategy)

    def _record_equity(self, timestamp: int) -> None:
        for strategy in STRATEGY_NAMES:
            self.ledger.record_equity(strategy, timestamp, self._strategy_unrealized(strategy))

    def _gross_exposure(self) -> float:
        return sum(abs(engine.pos.btc_qty) * self.last_prices.get(symbol, engine.pos.entry_price)
                   for (strategy, symbol), engine in self.engines.items() if engine.pos.btc_qty)

    def _apply_gross_cap(self, engine: StrategyEngine, signal: Signal) -> bool:
        if signal.action in ("reduce", "tp", "sl", "session_close", "forced_close"):
            return True
        # A hard leverage cap must never rely on cached account equity.
        account = self._account(refresh=True)
        equity = float(account.get("totalMarginBalance", 0.0))
        cap = max(0.0, equity * self.settings.max_gross_leverage)
        price = self.last_prices.get(signal.symbol, signal.price)
        gross = self._gross_exposure()
        if signal.action == "flip":
            close_notional = abs(engine.pos.btc_qty) * price
            available = max(0.0, cap - (gross - close_notional))
            original_open = signal.open_btc
            signal.open_btc = self.broker.floor_qty(signal.symbol, min(signal.open_btc, available / price))
            if original_open > 0:
                signal.new_units *= signal.open_btc / original_open
                signal.units = abs(engine.pos.units) + signal.new_units
            if signal.open_btc <= 0:
                # Close the old exposure without opening an uncapped reverse position.
                signal.action = "reduce"
                signal.units = abs(engine.pos.units)
                signal.qty = signal.close_btc
                return True
            signal.qty = self.broker.floor_qty(signal.symbol, signal.close_btc + signal.open_btc)
            return signal.qty > 0
        available = max(0.0, cap - gross)
        capped = self.broker.floor_qty(signal.symbol, min(signal.qty, available / price))
        if capped <= 0:
            self.ledger.audit("WARNING", "LEVERAGE_CAP", "Opening order blocked by gross cap",
                              {"strategy": engine.name, "symbol": signal.symbol})
            return False
        if signal.qty > 0:
            signal.units *= capped / signal.qty
        signal.qty = capped
        return True

    def _execute_signal(self, engine: StrategyEngine, signal: Signal, state_date: str | None = None) -> bool:
        if self.order_uncertain:
            # Never resend while a previous order's status is unresolved.
            return False
        if not self.orders_enabled:
            log.info("SIGNAL ONLY %s %s %s %s", engine.name, signal.symbol, signal.action, signal.side)
            return False
        if self.entries_blocked and signal.action not in ("reduce", "tp", "sl", "session_close", "forced_close"):
            return False
        signal.qty = engine.prepare_order_qty(signal, self.broker)
        if signal.qty <= 0 or not self._apply_gross_cap(engine, signal):
            return False
        client_id = self.broker.new_client_order_id(engine.name, signal.symbol)
        state_date = state_date or self.session_key
        self.ledger.create_order(client_id, state_date, engine.name, signal.symbol,
                                 signal.action, signal.side, signal.qty)
        reduce_only = signal.action in ("reduce", "tp", "sl", "session_close", "forced_close")
        result = self.broker.place_market_order(signal.symbol, signal.side, signal.qty, client_id, reduce_only)
        self.ledger.update_order(client_id, result.raw or {"status": "REJECTED", "error": result.error})
        if not result.success:
            self.reject_counts[engine.name] += 1
            self.ledger.audit("CRITICAL" if result.uncertain else "ERROR", "ORDER_UNCERTAIN" if result.uncertain else "ORDER_REJECTED",
                              result.error, {"strategy": engine.name, "symbol": signal.symbol, "client_order_id": client_id})
            if result.uncertain:
                self.entries_blocked = True
                self.order_uncertain = True
            if self.reject_counts[engine.name] >= 3:
                self.halted[engine.name] = "ORDER_REJECT_HALT"
            return False
        self.order_uncertain = False
        terminal = result.raw if result.status in ("FILLED", "CANCELED", "REJECTED", "EXPIRED") else self.broker.wait_terminal(signal.symbol, client_id)
        self.ledger.update_order(client_id, terminal)
        if terminal.get("status") != "FILLED":
            self.entries_blocked = True
            self.order_uncertain = True
            self.ledger.audit("CRITICAL", "ORDER_NOT_FILLED", "Order did not reach FILLED; reconciliation required",
                              {"client_order_id": client_id, "terminal": terminal})
            return False
        order_id = str(terminal.get("orderId") or result.order_id)
        fills = self.broker.all_fills_for_order(signal.symbol, order_id)
        if not fills:
            self.entries_blocked = True
            self.order_uncertain = True
            self.ledger.audit("CRITICAL", "FILLS_NOT_FOUND", "Filled order has no broker trades",
                              {"client_order_id": client_id, "order_id": order_id})
            return False
        total_qty = sum(float(x["qty"]) for x in fills)
        if total_qty <= 0:
            raise RuntimeError(f"Zero fill quantity for {client_id}")
        for fill in fills:
            self.ledger.record_fill(fill, client_id)
        average_price = sum(float(x["qty"]) * float(x["price"]) for x in fills) / total_qty
        engine.apply_signal(signal, signal.decision_ts, average_price, total_qty)
        self.ledger.save_state(state_date, engine.name, signal.symbol, engine.pos.to_dict())
        self.reject_counts[engine.name] = 0
        self._account(refresh=True)
        log.info("FILLED %s %s %s %.12g @ %.12g | order=%s", engine.name, signal.symbol,
                 signal.action, total_qty, average_price, order_id)
        return True

    def _halt_strategy(self, strategy: str, reason: str, timestamp: int) -> None:
        first_notification = self.halted[strategy] != reason
        self.halted[strategy] = reason
        if first_notification:
            self.ledger.set_session_status(self.session_key, strategy, reason, target_hit=reason == "TARGET_HIT")
            self.ledger.audit("INFO" if reason == "TARGET_HIT" else "CRITICAL", reason,
                              "Strategy halted; open positions will be flattened", {"strategy": strategy})
        # Reattempt definitive close failures, but _execute_signal still blocks all
        # orders while a previous submission remains uncertain.
        for (name, symbol), engine in self.engines.items():
            if name == strategy and engine.pos.units:
                signal = engine.forced_close_signal(self.last_prices.get(symbol, engine.pos.entry_price), timestamp, reason)
                if signal:
                    self._execute_signal(engine, signal)

    def _refresh_open_marks(self) -> None:
        if not any(engine.pos.btc_qty for engine in self.engines.values()):
            return
        response = self.broker.client.mark_price()
        rows = response if isinstance(response, list) else [response]
        for row in rows:
            if row.get("symbol") in self.settings.symbols:
                self.last_prices[row["symbol"]] = float(row["markPrice"])

    def _risk_checks(self, timestamp: int) -> None:
        self._refresh_open_marks()
        portfolio = sum(self._strategy_equity(name) for name in STRATEGY_NAMES)
        disaster = -self.settings.portfolio_daily_disaster_stop_pct / 100 * self.portfolio_day_start
        if portfolio - self.portfolio_day_start <= disaster:
            for strategy in STRATEGY_NAMES:
                self._halt_strategy(strategy, "PORTFOLIO_DISASTER_STOP", timestamp)
            return
        for strategy in STRATEGY_NAMES:
            if self.halted[strategy]:
                continue
            pnl = self.ledger.daily_pnl(self.session_key, strategy, self._strategy_unrealized(strategy))
            if pnl >= self.settings.daily_profit_target_per_strategy:
                self._halt_strategy(strategy, "TARGET_HIT", timestamp)

    def process_candle(self, candle: Candle, allow_orders: bool = True) -> None:
        if candle.t <= self.last_candle_ts[candle.symbol]:
            return
        previous = self.last_candle_ts[candle.symbol]
        self.last_candle_ts[candle.symbol] = candle.t
        self.indicators[candle.symbol].update(candle)
        self.last_prices[candle.symbol] = candle.c
        self.ledger.record_candle(candle)
        if not allow_orders or not self.indicators[candle.symbol].ready():
            return
        if previous and candle.t - previous > self.settings.interval_ms:
            self.entries_blocked = True
            self.ledger.audit("CRITICAL", "DATA_GAP", "Missing candles detected; stale signals suppressed",
                              {"symbol": candle.symbol, "previous": previous, "current": candle.t})
            for strategy in STRATEGY_NAMES:
                self._halt_strategy(strategy, "DATA_GAP", candle.close_t)
            return
        self._risk_checks(candle.close_t)
        for (strategy, symbol), engine in list(self.engines.items()):
            if symbol != candle.symbol:
                continue
            close = engine.session_close_signal(candle)
            if close:
                self._execute_signal(engine, close)
            elif not self.halted[strategy] and not self.entries_blocked:
                high, low = self.indicators[symbol].get_donchian(20, exclude_last=True)
                signal = engine.compute_signal(candle, self.indicators[symbol].ema200,
                    self.indicators[symbol].atr14, high, low, self.broker.min_notional(symbol))
                if signal:
                    self._execute_signal(engine, signal)
        self._record_equity(candle.close_t)

    def _on_ws_message(self, _, message) -> None:
        try:
            if isinstance(message, str):
                message = json.loads(message)
            if not isinstance(message, dict) or message.get("e") != "kline":
                return
            k = message["k"]
            if not k["x"]:
                return
            candle = Candle(int(k["t"]), float(k["o"]), float(k["h"]), float(k["l"]),
                            float(k["c"]), float(k["v"]), str(k["s"]))
            if candle.symbol in self.settings.symbols:
                self.process_candle(candle)
        except Exception as exc:
            self.entries_blocked = True
            log.exception("Websocket processing failed: %s", exc)
            self.ledger.audit("CRITICAL", "CANDLE_PROCESSING_ERROR", str(exc))

    def _connect_ws(self) -> None:
        if self.ws_client:
            try:
                self.ws_client.stop()
            except Exception:
                pass
        url = "wss://stream.binancefuture.com" if self.broker.testnet else "wss://fstream.binance.com"
        self.ws_client = UMFuturesWebsocketClient(
            stream_url=url, on_message=self._on_ws_message,
            on_open=lambda _: log.info("Websocket connected"),
            on_close=lambda _: setattr(self, "needs_reconnect", self.running),
            on_error=lambda _, error: self._ws_error(error),
        )
        for symbol in self.settings.symbols:
            self.ws_client.kline(symbol=symbol.lower(), interval=self.settings.timeframe)
        self.needs_reconnect = False

    def _ws_error(self, error) -> None:
        log.error("Websocket error: %s", error)
        self.needs_reconnect = self.running

    def _backfill_after_reconnect(self) -> None:
        now_ms = int(time.time() * 1000)
        gaps = []
        for symbol in self.settings.symbols:
            raw = self.broker.klines(symbol, self.settings.timeframe,
                                     startTime=self.last_candle_ts[symbol] + self.settings.interval_ms,
                                     limit=1000)
            closed = [k for k in raw if int(k[6]) < now_ms]
            for item in closed:
                candle = Candle(int(item[0]), float(item[1]), float(item[2]), float(item[3]),
                                float(item[4]), float(item[5]), symbol)
                if candle.t - self.last_candle_ts[symbol] > self.settings.interval_ms:
                    gaps.append(symbol)
                self.process_candle(candle, allow_orders=False)
        if gaps:
            self.entries_blocked = True
            self.ledger.audit("CRITICAL", "RECONNECT_DATA_GAP", "Stale-data halt after reconnect",
                              {"symbols": sorted(set(gaps))})
            for strategy in STRATEGY_NAMES:
                self._halt_strategy(strategy, "DATA_GAP", now_ms)
        else:
            self.sync_broker_history()
            self._reconcile_positions()

    def _rollover_if_needed(self, now: datetime) -> None:
        if now.date() == self.session_date:
            return
        if any(engine.pos.units for engine in self.engines.values()):
            for strategy in STRATEGY_NAMES:
                self._halt_strategy(strategy, "SESSION_ROLLOVER", int(now.timestamp() * 1000))
            return
        self.session_date = now.date()
        self.session_key = self.session_date.isoformat()
        self.assignments = assignments_for_session(self.settings.symbols, self.session_date, self.settings.seed)
        self.halted = {name: "" for name in STRATEGY_NAMES}
        self.reject_counts = {name: 0 for name in STRATEGY_NAMES}
        self.setup_session()
        log.info("Rotated assignments for new UTC session %s", self.session_key)

    def start(self) -> None:
        self.setup_session()
        self.warmup()
        self.running = True
        self._connect_ws()
        try:
            while self.running:
                if self.needs_reconnect or (self.ws_client and not self.ws_client.socket_manager.is_alive()):
                    try:
                        self._backfill_after_reconnect()
                        self._connect_ws()
                        self.reconnect_attempts = 0
                    except Exception as exc:
                        self.reconnect_attempts += 1
                        delay = min(60, 2 ** self.reconnect_attempts)
                        log.error("Reconnect failed: %s; retrying in %ds", exc, delay)
                        time.sleep(delay)
                now = datetime.now(timezone.utc)
                self._rollover_if_needed(now)
                if (now.hour, now.minute) >= (21, 5) and self.last_report_date != now.date().isoformat():
                    self.last_report_date = now.date().isoformat()
                    report, _, _ = daily_report(self.ledger, self.settings, now.date().isoformat())
                    log.info("\n%s", report)
                time.sleep(5)
        except KeyboardInterrupt:
            log.info("Operator stop: flattening managed positions")
            for strategy in STRATEGY_NAMES:
                self._halt_strategy(strategy, "OPERATOR_STOP", int(time.time() * 1000))
        finally:
            self.stop()

    def stop(self) -> None:
        self.running = False
        if self.ws_client:
            try:
                self.ws_client.stop()
            except Exception:
                pass
        try:
            self.ledger.record_broker_snapshot(self._account(refresh=True))
        except Exception as exc:
            log.error("Final broker snapshot failed: %s", exc)
