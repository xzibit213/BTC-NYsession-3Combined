#!/usr/bin/env python3
"""
Live Trader Agent - Forward Testing 3 Strategies on Binance Testnet
BTCUSDT 5m | 7 days/week | 13:00-21:00 UTC

Created by OpenMarket Agent. Hand off to Claude Code for execution.
"""

import os
import json
import time
import shutil
import sqlite3
import logging
import argparse
import tempfile
import csv
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass
from typing import Optional
from collections import deque

import numpy as np
import pandas as pd
from binance.um_futures import UMFutures
from binance.websocket.um_futures.websocket_client import UMFuturesWebsocketClient
from dotenv import load_dotenv

load_dotenv()

# ============================================================
# CONFIG
# ============================================================
API_KEY = os.getenv("BINANCE_API_KEY")
API_SECRET = os.getenv("BINANCE_API_SECRET")
TESTNET = os.getenv("BINANCE_TESTNET", "true").strip().lower() in ("1", "true", "yes", "on")

SYMBOL = "BTCUSDT"
TIMEFRAME = "5m"
SESSION_START = 13   # 13:00 UTC
SESSION_END = 21     # 21:00 UTC
AM_END = 16          # BIAS_L session end

# Smallest bet size for Binance Testnet BTCUSDT (0.0001 BTC step, $50 min notional)
MIN_NOTIONAL_USD = 100.0      # base $100 per unit
MAX_UNITS = 10
STARTING_BALANCE = 1000.0     # paper tracking per strategy

STRATEGIES = {
    "BIAS_L": {
        "session": "am",
        "first_hour_bias": True,
        "reduce_pct": 0.5,
        "flip_confirm": 1,
        "tp_bps": None,
        "sl_bps": None,
        "grid_step_bps": None,
        "max_grid": 0,
        "unit_usd": 120.0,    # 1 unit=$120 (max 2 in 1st hr=$240); 50% reduce=$60 > $50 min
    },
    "TP0.005": {
        "session": "full",
        "first_hour_bias": False,
        "reduce_pct": 0.5,
        "flip_confirm": 1,
        "tp_bps": 50,
        "sl_bps": None,
        "grid_step_bps": None,
        "max_grid": 0,
        "unit_usd": 150.0,    # 1 unit max=$150; 50% reduce=$75 safely > $50 min
    },
    "GRID25_10": {
        "session": "full",
        "first_hour_bias": False,
        "reduce_pct": 0.5,
        "flip_confirm": 1,
        "tp_bps": None,
        "sl_bps": None,
        "grid_step_bps": 25,
        "max_grid": 10,
        "unit_usd": 110.0,    # 1 unit=$110 (50% reduce=$55 > $50 min), 10 units max=$1100
    },
}

# ============================================================
# LOGGING & DB
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.FileHandler("live_trader.log"), logging.StreamHandler()]
)
log = logging.getLogger(__name__)

DB_PATH = "live_trades.db"
REPORT_DIR = "reports"
os.makedirs(REPORT_DIR, exist_ok=True)

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy TEXT, timestamp TEXT, side TEXT, qty REAL,
            price REAL, notional REAL, order_id TEXT,
            signal_type TEXT, units_before REAL, units_after REAL,
            pnl REAL, balance_after REAL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS equity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy TEXT, timestamp TEXT, balance REAL,
            unrealized_pnl REAL, total_equity REAL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL
        )
    """)
    conn.commit()
    conn.close()

# ============================================================
# INDICATORS (Incremental)
# ============================================================
class Indicators:
    def __init__(self, max_len=300):
        self.closes = deque(maxlen=max_len)
        self.highs = deque(maxlen=max_len)
        self.lows = deque(maxlen=max_len)
        self.opens = deque(maxlen=max_len)
        self.volumes = deque(maxlen=max_len)
        self.timestamps = deque(maxlen=max_len)
        self.ema200 = None
        self.ema200_alpha = 2 / (200 + 1)
        self.atr14 = None
        self.atr14_alpha = 1 / 14
        self.prev_close = None

    def update(self, candle):
        o, h, l, c, v = candle['o'], candle['h'], candle['l'], candle['c'], candle['v']
        ts = candle['t']
        self.opens.append(o)
        self.highs.append(h)
        self.lows.append(l)
        self.closes.append(c)
        self.volumes.append(v)
        self.timestamps.append(ts)
        if self.ema200 is None:
            if len(self.closes) >= 200:
                self.ema200 = np.mean(list(self.closes)[-200:])
            else:
                self.ema200 = c
        else:
            self.ema200 = c * self.ema200_alpha + self.ema200 * (1 - self.ema200_alpha)
        if self.prev_close is not None:
            tr = max(h - l, abs(h - self.prev_close), abs(l - self.prev_close))
            if self.atr14 is None:
                if len(self.closes) >= 14:
                    trs = []
                    for i in range(-14, 0):
                        hi = self.highs[i]
                        lo = self.lows[i]
                        pc = self.closes[i-1] if i-1 >= -len(self.closes) else self.closes[0]
                        trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
                    self.atr14 = np.mean(trs)
                else:
                    self.atr14 = tr
            else:
                self.atr14 = tr * self.atr14_alpha + self.atr14 * (1 - self.atr14_alpha)
        self.prev_close = c

    def get_ema200(self):
        return self.ema200

    def get_atr14(self):
        return self.atr14

    def get_donchian(self, n=20):
        if len(self.highs) < n or len(self.lows) < n:
            return None, None
        return max(list(self.highs)[-n:]), min(list(self.lows)[-n:])

    def ready(self):
        return len(self.closes) >= 200 and self.atr14 is not None

# ============================================================
# STRATEGY STATE
# ============================================================
@dataclass
class PositionState:
    units: float = 0.0
    btc_qty: float = 0.0
    entry_price: float = 0.0
    grid_level: int = 0
    last_color: int = 0
    consec_same: int = 0

@dataclass
class StrategyState:
    name: str
    params: dict
    pos: PositionState
    balance: float
    starting_balance: float
    trades_today: int = 0

class StrategyEngine:
    def __init__(self, name: str, params: dict, starting_balance: float):
        self.params = params
        self.state = StrategyState(name, params, PositionState(), starting_balance, starting_balance)

    @property
    def unit_usd(self) -> float:
        return self.params.get("unit_usd", MIN_NOTIONAL_USD)

    def in_session(self, ts_ms: int) -> bool:
        dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        hour = dt.hour
        if self.params["session"] == "am":
            return SESSION_START <= hour < AM_END
        return SESSION_START <= hour < SESSION_END

    def first_hour(self, ts_ms: int) -> bool:
        dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        return dt.hour == SESSION_START

    def candle_color(self, open_, close_):
        return 1 if close_ > open_ else -1

    def compute_signal(self, candle, ema200, atr14, donchian_high, donchian_low, min_notional=50.0):
        if not self.in_session(candle['t']):
            return None
        p = self.params
        pos = self.state.pos
        o, h, l, c = candle['o'], candle['h'], candle['l'], candle['c']
        color = self.candle_color(o, c)
        if pos.units == 0:
            bias = 1 if (p["first_hour_bias"] and self.first_hour(candle['t'])) else 0
            units = (color + bias) * 1
            if units == 0:
                return None
            return {"action": "entry", "side": "BUY" if units > 0 else "SELL",
                    "units": float(abs(units)), "price": c, "reason": f"entry bias={bias} color={color}"}
        dir = 1 if pos.units > 0 else -1
        abs_units = abs(pos.units)
        pnl_pct = (c - pos.entry_price) / pos.entry_price if dir == 1 else (pos.entry_price - c) / pos.entry_price
        if p["tp_bps"] and pnl_pct >= p["tp_bps"] / 10000:
            return {"action": "tp", "side": "SELL" if dir == 1 else "BUY",
                    "units": abs_units, "price": c, "reason": f"tp_{p['tp_bps']}bps"}
        if p["sl_bps"] and pnl_pct <= -p["sl_bps"] / 10000:
            return {"action": "sl", "side": "SELL" if dir == 1 else "BUY",
                    "units": abs_units, "price": c, "reason": f"sl_{p['sl_bps']}bps"}
        if p["grid_step_bps"] and pos.grid_level < p["max_grid"] and abs_units < MAX_UNITS:
            grid_trigger = -p["grid_step_bps"] / 10000
            if pnl_pct <= grid_trigger * (pos.grid_level + 1):
                return {"action": "grid_add", "side": "BUY" if dir == 1 else "SELL",
                        "units": 1.0, "price": c, "reason": f"grid_{pos.grid_level+1}"}
        if color == pos.last_color:
            next_consec = pos.consec_same + 1
            if next_consec >= p["flip_confirm"]:
                return {"action": "flip", "side": "SELL" if dir == 1 else "BUY",
                        "units": abs_units + 1.0, "new_units": 1.0, "price": c, "reason": f"flip_{p['flip_confirm']}"}
            elif p["grid_step_bps"] is None and abs_units < MAX_UNITS:
                return {"action": "pyramid", "side": "BUY" if dir == 1 else "SELL",
                        "units": 1.0, "price": c, "reason": "pyramid"}
        else:
            reduce_units = abs_units * p["reduce_pct"]
            # Avoid sub-min-notional dust orders or leaving unclosable sub-min-notional remainder
            remaining_notional = (abs_units - reduce_units) * abs(pos.btc_qty / abs_units) * c if abs_units > 0 and pos.btc_qty != 0 else (abs_units - reduce_units) * self.unit_usd
            reduce_notional = reduce_units * self.unit_usd
            if reduce_notional < min_notional * 1.05 or remaining_notional < min_notional * 1.05:
                reduce_units = abs_units
            if reduce_units > 0:
                return {"action": "reduce", "side": "SELL" if dir == 1 else "BUY",
                        "units": reduce_units, "price": c, "reason": f"reduce_{int(p['reduce_pct']*100)}pct"}
        return None

    def prepare_order_qty(self, signal, executor) -> float:
        """Convert strategy units to Binance BTC quantity rounded to symbol step_size."""
        pos = self.state.pos
        action = signal["action"]
        price = signal["price"]
        if action in ("tp", "sl", "session_close"):
            btc_qty = executor._round_qty(abs(pos.btc_qty))
        elif action == "reduce":
            if signal["units"] >= abs(pos.units) - 1e-9:
                btc_qty = executor._round_qty(abs(pos.btc_qty))
            else:
                frac = signal["units"] / abs(pos.units)
                btc_qty = executor._round_qty(abs(pos.btc_qty) * frac)
                if btc_qty * price < executor.min_notional * 1.05 or (abs(pos.btc_qty) - btc_qty) * price < executor.min_notional * 1.05:
                    signal["units"] = abs(pos.units)
                    btc_qty = executor._round_qty(abs(pos.btc_qty))
        elif action == "flip":
            close_btc = executor._round_qty(abs(pos.btc_qty))
            open_btc = executor.usd_to_qty(signal.get("new_units", 1.0) * self.unit_usd, price)
            signal["close_btc"] = close_btc
            signal["open_btc"] = open_btc
            btc_qty = executor._round_qty(close_btc + open_btc)
        else:
            btc_qty = executor.usd_to_qty(signal["units"] * self.unit_usd, price)
        signal["qty"] = btc_qty
        return btc_qty

    def apply_signal(self, signal, candle_ts, fill_price=None, filled_btc_qty=None):
        pos = self.state.pos
        action = signal["action"]
        side = signal["side"]
        units_delta = signal["units"]
        price = fill_price if fill_price and fill_price > 0 else signal["price"]
        btc_qty = filled_btc_qty if filled_btc_qty and filled_btc_qty > 0 else signal["qty"]
        units_before = pos.units
        realized_pnl = 0.0

        if action == "entry":
            pos.units = units_delta if side == "BUY" else -units_delta
            pos.btc_qty = btc_qty if side == "BUY" else -btc_qty
            pos.entry_price = price
            pos.last_color = 1 if side == "BUY" else -1
            pos.consec_same = 1
            pos.grid_level = 0
        elif action in ("reduce", "tp", "sl", "session_close"):
            close_units = min(units_delta, abs(pos.units))
            close_btc = min(btc_qty, abs(pos.btc_qty))
            realized_pnl = close_btc * (price - pos.entry_price) if pos.units > 0 else close_btc * (pos.entry_price - price)
            self.state.balance += realized_pnl
            pos.units = pos.units - close_units if pos.units > 0 else pos.units + close_units
            pos.btc_qty = pos.btc_qty - close_btc if pos.btc_qty > 0 else pos.btc_qty + close_btc
            if abs(pos.units) < 0.001 or abs(pos.btc_qty) < 1e-8:
                pos.units = 0.0; pos.btc_qty = 0.0; pos.entry_price = 0.0
                pos.last_color = 0; pos.consec_same = 0; pos.grid_level = 0
        elif action == "flip":
            close_btc = abs(pos.btc_qty)
            realized_pnl = close_btc * (price - pos.entry_price) if pos.units > 0 else close_btc * (pos.entry_price - price)
            self.state.balance += realized_pnl
            new_units = signal.get("new_units", 1.0)
            open_btc = max(0.0, btc_qty - close_btc) if btc_qty > close_btc else signal.get("open_btc", 0.0)
            pos.units = new_units if side == "BUY" else -new_units
            pos.btc_qty = open_btc if side == "BUY" else -open_btc
            pos.entry_price = price
            pos.last_color = 1 if side == "BUY" else -1
            pos.consec_same = 1
            pos.grid_level = 0
        elif action == "grid_add":
            prev_abs_btc = abs(pos.btc_qty)
            pos.units += units_delta if side == "BUY" else -units_delta
            pos.btc_qty += btc_qty if side == "BUY" else -btc_qty
            pos.entry_price = (pos.entry_price * prev_abs_btc + price * btc_qty) / abs(pos.btc_qty)
            pos.grid_level += 1
        elif action == "pyramid":
            prev_abs_btc = abs(pos.btc_qty)
            pos.units += units_delta if side == "BUY" else -units_delta
            pos.btc_qty += btc_qty if side == "BUY" else -btc_qty
            pos.entry_price = (pos.entry_price * prev_abs_btc + price * btc_qty) / abs(pos.btc_qty)
            pos.consec_same += 1

        return units_before, pos.units, realized_pnl

# ============================================================
# BINANCE EXECUTOR
# ============================================================
class BinanceExecutor:
    def __init__(self):
        self.client = UMFutures(key=API_KEY, secret=API_SECRET, base_url="https://testnet.binancefuture.com" if TESTNET else None)
        self.step_size = 0.0001
        self.min_qty = 0.0001
        self.min_notional = 50.0
        self.precision = 4
        self._load_symbol_info()

    def _load_symbol_info(self):
        try:
            info = self.client.exchange_info()
            symbol_info = next(s for s in info['symbols'] if s['symbol'] == SYMBOL)
            lot_filter = next(f for f in symbol_info['filters'] if f['filterType'] == 'LOT_SIZE')
            step_size = lot_filter['stepSize']
            self.step_size = float(step_size)
            self.min_qty = float(lot_filter.get('minQty', step_size))
            self.precision = len(step_size.split('.')[-1].rstrip('0')) if '.' in step_size else 0
            min_notional_filter = next((f for f in symbol_info['filters'] if f['filterType'] in ('MIN_NOTIONAL', 'NOTIONAL')), None)
            if min_notional_filter:
                self.min_notional = float(min_notional_filter.get('notional') or min_notional_filter.get('minNotional') or 50.0)
            log.info(f"Symbol {SYMBOL}: step_size={self.step_size}, min_qty={self.min_qty}, min_notional=${self.min_notional}, precision={self.precision}")
        except Exception as e:
            log.warning(f"Could not load symbol info: {e}")

    def _round_qty(self, qty: float) -> float:
        if self.step_size:
            return round(round(qty / self.step_size) * self.step_size, self.precision)
        return round(qty, self.precision)

    def usd_to_qty(self, notional_usd: float, price: float) -> float:
        target_usd = max(notional_usd, self.min_notional * 1.05)
        qty = self._round_qty(target_usd / price)
        if qty * price < self.min_notional:
            qty = self._round_qty(qty + self.step_size)
        return max(qty, self.min_qty)

    def fetch_recent_klines(self, symbol: str, interval: str, limit: int = 201):
        return self.client.klines(symbol=symbol, interval=interval, limit=limit)

    def place_market_order(self, side: str, qty: float) -> dict:
        try:
            qty_rounded = self._round_qty(qty)
            if qty_rounded < self.min_qty:
                return {"success": False, "error": f"Qty {qty_rounded} < min qty {self.min_qty}"}
            order = self.client.new_order(
                symbol=SYMBOL,
                side=side,
                type="MARKET",
                quantity=qty_rounded
            )
            executed_qty = float(order.get('executedQty') or 0) or float(order['origQty'])
            avg_price = float(order.get('avgPrice') or 0)
            return {
                "success": True,
                "order_id": order['orderId'],
                "qty": executed_qty,
                "avg_price": avg_price,
                "side": order['side'],
            }
        except Exception as e:
            log.error(f"Order failed: {e}")
            return {"success": False, "error": str(e)}

# ============================================================
# REPORTING
# ============================================================
def generate_daily_report():
    init_db()
    today = datetime.now(timezone.utc).date().isoformat()
    conn = sqlite3.connect(DB_PATH)
    trades_df = pd.read_sql_query(f"SELECT * FROM trades WHERE date(timestamp) = '{today}' ORDER BY timestamp", conn)
    equity_df = pd.read_sql_query(f"SELECT strategy, timestamp, balance, unrealized_pnl, total_equity FROM equity WHERE date(timestamp) = '{today}' ORDER BY timestamp", conn)
    conn.close()
    if trades_df.empty:
        return f"No trades on {today}", None, None
    report_lines = [f"\n{'='*60}", f"DAILY REPORT - {today}", f"{'='*60}"]
    total_pnl = 0
    for strat in STRATEGIES.keys():
        strat_trades = trades_df[trades_df['strategy'] == strat]
        if strat_trades.empty:
            continue
        realized_pnl = float(strat_trades['pnl'].sum()) if 'pnl' in strat_trades.columns else 0.0
        strat_equity = equity_df[equity_df['strategy'] == strat]
        end_unrealized = float(strat_equity.iloc[-1]['unrealized_pnl']) if not strat_equity.empty else 0.0
        day_pnl = realized_pnl + end_unrealized
        total_pnl += day_pnl
        closing_trades = strat_trades[strat_trades['signal_type'] != 'entry']
        n_trades = len(strat_trades)
        wins = closing_trades[closing_trades['pnl'] > 0] if not closing_trades.empty else pd.DataFrame()
        win_rate = len(wins) / len(closing_trades) * 100 if len(closing_trades) > 0 else 0
        report_lines.append(f"\n{strat}:")
        report_lines.append(f"  Trades: {n_trades} | Win%: {win_rate:.1f}% | PnL: ${day_pnl:+.2f}")
    report_lines.append(f"\nTOTAL PnL: ${total_pnl:+.2f}")
    report_lines.append(f"{'='*60}")
    text_report = "\n".join(report_lines)
    csv_path = f"{REPORT_DIR}/trades_{today}.csv"
    trades_df.to_csv(csv_path, index=False)
    html_path = f"{REPORT_DIR}/report_{today}.html"
    html = f"""<html><body><h1>Daily Report - {today}</h1><pre>{text_report}</pre>
    <h2>Trades</h2>{trades_df.to_html(index=False)}</body></html>"""
    with open(html_path, 'w') as f:
        f.write(html)
    return text_report, csv_path, html_path

def generate_cumulative_report():
    init_db()
    conn = sqlite3.connect(DB_PATH)
    trades_df = pd.read_sql_query("SELECT * FROM trades ORDER BY timestamp", conn)
    conn.close()
    if trades_df.empty:
        return "No trades yet."
    lines = ["\n" + "="*60, "CUMULATIVE REPORT", "="*60]
    total_pnl = 0.0
    for strat in STRATEGIES.keys():
        strat_trades = trades_df[trades_df['strategy'] == strat]
        if strat_trades.empty:
            continue
        pnl = float(strat_trades['pnl'].sum()) if 'pnl' in strat_trades.columns else 0.0
        total_pnl += pnl
        lines.append(f"{strat}: {len(strat_trades)} trades | Realized PnL: ${pnl:+.2f}")
    lines.append(f"TOTAL Realized PnL: ${total_pnl:+.2f}")
    lines.append("="*60)
    return "\n".join(lines)

# ============================================================
# MAIN LIVE TRADER
# ============================================================
class LiveTrader:
    def __init__(self):
        self.executor = BinanceExecutor()
        self.indicators = Indicators()
        self.strategies = {
            name: StrategyEngine(name, params, STARTING_BALANCE)
            for name, params in STRATEGIES.items()
        }
        self.ws_client = None
        self.running = False
        self.needs_reconnect = False
        self.last_candle_ts = 0
        self.last_report_date = None
        init_db()

    def log_trade(self, strategy, signal, candle_ts, order_result, units_before, units_after, pnl, balance_after):
        fill_price = order_result.get("avg_price") or signal["price"]
        fill_qty = order_result.get("qty") or signal["qty"]
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("""
            INSERT INTO trades (strategy, timestamp, side, qty, price, notional, order_id, signal_type, units_before, units_after, pnl, balance_after)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (strategy, datetime.fromtimestamp(candle_ts/1000, tz=timezone.utc).isoformat(),
              signal["side"], fill_qty, fill_price, fill_qty * fill_price,
              order_result.get("order_id"), signal["action"], units_before, units_after, pnl, balance_after))
        conn.commit()
        conn.close()

    def log_equity(self, strategy, ts, balance, unrealized):
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("INSERT INTO equity (strategy, timestamp, balance, unrealized_pnl, total_equity) VALUES (?, ?, ?, ?, ?)",
                  (strategy, datetime.fromtimestamp(ts/1000, tz=timezone.utc).isoformat(), balance, unrealized, balance + unrealized))
        conn.commit()
        conn.close()

    def log_candle(self, candle):
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("INSERT INTO candles (timestamp, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?)",
                  (datetime.fromtimestamp(candle['t']/1000, tz=timezone.utc).isoformat(), candle['o'], candle['h'], candle['l'], candle['c'], candle['v']))
        conn.commit()
        conn.close()

    def _execute_and_record(self, engine, signal, candle_ts):
        signal['ts'] = candle_ts
        btc_qty = engine.prepare_order_qty(signal, self.executor)
        order_result = self.executor.place_market_order(signal["side"], btc_qty)
        if order_result["success"]:
            fill_price = order_result.get("avg_price") or signal["price"]
            fill_qty = order_result.get("qty") or btc_qty
            units_before, units_after, pnl = engine.apply_signal(signal, candle_ts, fill_price, fill_qty)
            self.log_trade(engine.state.name, signal, candle_ts, order_result, units_before, units_after, pnl, engine.state.balance)
            log.info(
                f"[{engine.state.name}] {signal['action'].upper()} {signal['side']} {fill_qty} BTC "
                f"@ {fill_price:.2f} | units: {units_before:g} -> {units_after:g} | pnl: ${pnl:+.2f} | order_id: {order_result['order_id']}"
            )
        else:
            log.error(f"[{engine.state.name}] {signal['action']} {signal['side']} {btc_qty} BTC rejected: {order_result.get('error')}")

    def process_candle(self, candle):
        self.indicators.update(candle)
        if not self.indicators.ready():
            return
        ema200 = self.indicators.get_ema200()
        atr14 = self.indicators.get_atr14()
        donchian_high, donchian_low = self.indicators.get_donchian(20)
        if donchian_high is None:
            return
        self.log_candle(candle)
        dt = datetime.fromtimestamp(candle['t'] / 1000, tz=timezone.utc)
        for name, engine in self.strategies.items():
            signal = engine.compute_signal(candle, ema200, atr14, donchian_high, donchian_low, self.executor.min_notional)
            if signal:
                self._execute_and_record(engine, signal, candle['t'])

            pos = engine.state.pos
            if engine.params["session"] == "am" and dt.hour >= AM_END and pos.units != 0:
                close_sig = {"action": "session_close", "side": "SELL" if pos.units > 0 else "BUY",
                             "units": abs(pos.units), "price": candle['c'], "reason": "am_close"}
                self._execute_and_record(engine, close_sig, candle['t'])
            elif engine.params["session"] == "full" and dt.hour >= SESSION_END and pos.units != 0:
                close_sig = {"action": "session_close", "side": "SELL" if pos.units > 0 else "BUY",
                             "units": abs(pos.units), "price": candle['c'], "reason": "full_close"}
                self._execute_and_record(engine, close_sig, candle['t'])

            unrealized = 0.0
            if pos.btc_qty != 0:
                c = candle['c']
                if pos.btc_qty > 0:
                    unrealized = pos.btc_qty * (c - pos.entry_price)
                else:
                    unrealized = abs(pos.btc_qty) * (pos.entry_price - c)
            self.log_equity(engine.state.name, candle['t'], engine.state.balance, unrealized)

    def _on_ws_message(self, _, msg):
        try:
            if isinstance(msg, str):
                msg = json.loads(msg)
            self.on_kline(msg)
        except Exception as e:
            log.error(f"Error handling WS message: {e}")

    def _on_ws_open(self, _):
        log.info("WebSocket connected to Binance Futures.")
        self.needs_reconnect = False

    def _on_ws_close(self, _):
        if self.running:
            log.warning("WebSocket closed; scheduling reconnect...")
            self.needs_reconnect = True

    def _on_ws_error(self, _, err):
        if self.running:
            log.error(f"WebSocket error: {err}; scheduling reconnect...")
            self.needs_reconnect = True

    def _connect_ws(self):
        if self.ws_client:
            try:
                self.ws_client.stop()
            except Exception:
                pass
        stream_url = "wss://stream.binancefuture.com" if TESTNET else "wss://fstream.binance.com"
        self.ws_client = UMFuturesWebsocketClient(
            stream_url=stream_url,
            on_message=self._on_ws_message,
            on_open=self._on_ws_open,
            on_close=self._on_ws_close,
            on_error=self._on_ws_error,
        )
        self.ws_client.kline(symbol=SYMBOL.lower(), interval=TIMEFRAME)
        self.needs_reconnect = False

    def on_kline(self, msg):
        if not isinstance(msg, dict) or msg.get('e') != 'kline':
            return
        k = msg['k']
        if not k['x']:
            return
        candle = {'t': k['t'], 'o': float(k['o']), 'h': float(k['h']), 'l': float(k['l']), 'c': float(k['c']), 'v': float(k['v'])}
        if k['t'] > self.last_candle_ts:
            self.last_candle_ts = k['t']
            log.info(f"New 5m candle: {datetime.fromtimestamp(k['t']/1000, tz=timezone.utc)} Close: {k['c']}")
            self.process_candle(candle)

    def start(self):
        self.running = True
        log.info("Starting live trader (7 days/week)...")
        self.warmup()
        self._connect_ws()
        log.info("Live trader running. Sessions: BIAS_L 13-16 UTC, TP/GRID 13-21 UTC. Weekends included.")
        try:
            while self.running:
                if self.needs_reconnect or (self.ws_client and not self.ws_client.socket_manager.is_alive()):
                    log.info("Reconnecting WebSocket...")
                    try:
                        self._connect_ws()
                    except Exception as e:
                        log.error(f"Reconnect failed: {e}")
                now = datetime.now(timezone.utc)
                today_str = now.date().isoformat()
                if now.hour == 21 and now.minute == 5 and now.second >= 15 and self.last_report_date != today_str:
                    self.last_report_date = today_str
                    report, csv_p, html_p = generate_daily_report()
                    log.info(report)
                    print(report)
                time.sleep(5)
        except KeyboardInterrupt:
            self.stop()

    def warmup(self):
        log.info("Warming up indicators (fetching recent 200 closed 5m klines)...")
        try:
            raw_klines = self.executor.fetch_recent_klines(SYMBOL, TIMEFRAME, limit=201)
            now_ms = int(time.time() * 1000)
            closed_klines = [k for k in raw_klines if k[6] < now_ms][-200:]
            for k in closed_klines:
                candle = {
                    't': int(k[0]),
                    'o': float(k[1]),
                    'h': float(k[2]),
                    'l': float(k[3]),
                    'c': float(k[4]),
                    'v': float(k[5]),
                }
                self.indicators.update(candle)
                self.last_candle_ts = max(self.last_candle_ts, candle['t'])
            log.info(
                f"Warmup complete: {len(self.indicators.closes)} candles loaded | "
                f"ready={self.indicators.ready()} | EMA200={self.indicators.get_ema200():.2f} | "
                f"ATR14={self.indicators.get_atr14():.2f}"
            )
        except Exception as e:
            log.error(f"Warmup failed (will warm up live): {e}")

    def stop(self):
        self.running = False
        if self.ws_client:
            try:
                self.ws_client.stop()
            except Exception:
                pass
        log.info("Stopped.")

# ============================================================
# CLI HELPERS (--check, --dry-run)
# ============================================================
def run_check() -> int:
    """Verify API keys, Binance Futures account, position mode, warmup, and WebSocket."""
    env_label = "TESTNET" if TESTNET else "MAINNET"
    log.info(f"Running environment check ({env_label})...")
    trader = LiveTrader()
    acct = trader.executor.client.account()
    pos_mode = trader.executor.client.get_position_mode()
    if pos_mode.get("dualSidePosition"):
        log.error("Account is in Hedge Mode (dualSidePosition=True). Switch Binance Futures to One-Way Mode.")
        return 1
    trader.warmup()
    if not trader.indicators.ready():
        log.error("Indicator warmup did not reach 200 closed candles.")
        return 1
    frames = []
    orig_on_kline = trader.on_kline
    trader.on_kline = lambda m: (frames.append(m) if isinstance(m, dict) and m.get("e") == "kline" else None, orig_on_kline(m))
    trader.running = True
    trader._connect_ws()
    time.sleep(3)
    ws_alive = bool(trader.ws_client and trader.ws_client.socket_manager.is_alive())
    trader.stop()
    log.info(
        f"Check OK [{env_label}] | availableBalance={acct.get('availableBalance')} | "
        f"OneWayMode=True | ws_alive={ws_alive} | kline_frames={len(frames)}"
    )
    return 0 if ws_alive and len(frames) > 0 else 1


def run_dry_run() -> int:
    """Run an isolated simulated session validating orders via Binance new_order_test."""
    global DB_PATH, REPORT_DIR
    orig_db, orig_report_dir = DB_PATH, REPORT_DIR
    tmp_dir = tempfile.mkdtemp(prefix="live_trader_dryrun_")
    try:
        DB_PATH = os.path.join(tmp_dir, "dry_trades.db")
        REPORT_DIR = os.path.join(tmp_dir, "reports")
        os.makedirs(REPORT_DIR, exist_ok=True)
        trader = LiveTrader()

        def dry_place_order(side: str, qty: float) -> dict:
            qty_rounded = trader.executor._round_qty(qty)
            if qty_rounded < trader.executor.min_qty:
                return {"success": False, "error": f"Qty {qty_rounded} < min_qty {trader.executor.min_qty}"}
            trader.executor.client.new_order_test(symbol=SYMBOL, side=side, type="MARKET", quantity=qty_rounded)
            return {"success": True, "order_id": "DRY-RUN", "qty": qty_rounded, "avg_price": 0.0, "side": side}

        trader.executor.place_market_order = dry_place_order
        trader.warmup()
        if not trader.indicators.ready():
            log.error("Warmup failed during dry run.")
            return 1

        base_px = float(trader.indicators.closes[-1])
        today = datetime.now(timezone.utc).date()

        def mk_ws_msg(hour: int, minute: int, o: float, h: float, l: float, c: float) -> str:
            t_ms = int(datetime(today.year, today.month, today.day, hour, minute, tzinfo=timezone.utc).timestamp() * 1000)
            if t_ms <= trader.last_candle_ts:
                trader.last_candle_ts = t_ms - 1
            return json.dumps({"e": "kline", "k": {"t": t_ms, "o": str(o), "h": str(h), "l": str(l), "c": str(c), "v": "10.0", "x": True}})

        for h_u, m_u, o, h, l, c in [
            (13, 0,  base_px, base_px + 120, base_px - 20,  base_px + 100),
            (13, 5,  base_px + 100, base_px + 110, base_px - 180, base_px - 150),
            (13, 10, base_px - 150, base_px + 400, base_px - 160, base_px + 380),
            (16, 0,  base_px + 380, base_px + 400, base_px + 300, base_px + 350),
            (21, 0,  base_px + 350, base_px + 360, base_px + 280, base_px + 300),
        ]:
            trader._on_ws_message(None, mk_ws_msg(h_u, m_u, o, h, l, c))

        text_rep, _, _ = generate_daily_report()
        print(text_rep)
        print(generate_cumulative_report())
        log.info("Dry run completed successfully (no real orders placed, live DB untouched).")
        return 0
    finally:
        DB_PATH, REPORT_DIR = orig_db, orig_report_dir
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ============================================================
# ENTRY POINT
# ============================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BTCUSDT 5m Multi-Strategy Live Trader")
    parser.add_argument("--check", action="store_true", help="Verify API keys, position mode, warmup, and WebSocket")
    parser.add_argument("--dry-run", action="store_true", help="Simulate a full session using Binance new_order_test")
    parser.add_argument("--report", choices=["daily", "cumulative"], help="Print a report and exit")
    parser.add_argument("--confirm-mainnet", action="store_true", help="Required safety flag when BINANCE_TESTNET=false")
    args = parser.parse_args()

    if args.report == "daily":
        print(generate_daily_report()[0])
        raise SystemExit(0)
    if args.report == "cumulative":
        print(generate_cumulative_report())
        raise SystemExit(0)

    if not API_KEY or not API_SECRET:
        log.error("Set BINANCE_API_KEY and BINANCE_API_SECRET in .env")
        raise SystemExit(1)

    if args.check:
        raise SystemExit(run_check())
    if args.dry_run:
        raise SystemExit(run_dry_run())

    if not TESTNET and not args.confirm_mainnet:
        log.error("BINANCE_TESTNET=false (MAINNET). Re-run with --confirm-mainnet after verifying risk limits.")
        raise SystemExit(1)

    report, _, _ = generate_daily_report()
    if "No trades" not in report:
        print(report)
    trader = LiveTrader()
    trader.start()