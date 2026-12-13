"""Transactional strategy sub-ledgers and broker audit records.

The three $1,000 balances are explicitly paper opening allocations. Actual account
balances come only from Binance snapshots; their difference is reported, not hidden.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import STRATEGY_NAMES, Settings


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def iso_ts(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


class AuditError(RuntimeError):
    pass


class Ledger:
    def __init__(self, path: str | Path, settings: Settings):
        self.path = str(path)
        self.settings = settings
        self._lock = threading.RLock()
        self._init_db()
        with self.transaction() as conn:
            for name in STRATEGY_NAMES:
                conn.execute("INSERT OR IGNORE INTO ledger_balances(strategy,balance,updated_at) VALUES(?,?,?)",
                             (name, settings.starting_balance_per_strategy, utc_now()))

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        with self._lock, self.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _init_db(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY,value TEXT);
            INSERT OR IGNORE INTO schema_meta VALUES('version','2');
            CREATE TABLE IF NOT EXISTS ledger_balances(
                strategy TEXT PRIMARY KEY,balance REAL NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS assignments(
                session_date TEXT NOT NULL,strategy TEXT NOT NULL,symbol TEXT NOT NULL,
                slot INTEGER NOT NULL,seed INTEGER NOT NULL,assignment_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,PRIMARY KEY(session_date,strategy,symbol),
                UNIQUE(session_date,symbol));
            CREATE TABLE IF NOT EXISTS sessions(
                session_date TEXT NOT NULL,strategy TEXT NOT NULL,start_balance REAL NOT NULL,
                start_equity REAL NOT NULL,status TEXT NOT NULL,target_hit_at TEXT,
                end_balance REAL,updated_at TEXT NOT NULL,PRIMARY KEY(session_date,strategy));
            CREATE TABLE IF NOT EXISTS strategy_states(
                session_date TEXT NOT NULL,strategy TEXT NOT NULL,symbol TEXT NOT NULL,
                state_json TEXT NOT NULL,updated_at TEXT NOT NULL,
                PRIMARY KEY(session_date,strategy,symbol));
            CREATE TABLE IF NOT EXISTS orders(
                client_order_id TEXT PRIMARY KEY,session_date TEXT NOT NULL,strategy TEXT NOT NULL,
                symbol TEXT NOT NULL,action TEXT NOT NULL,side TEXT NOT NULL,intended_qty REAL NOT NULL,
                exchange_order_id TEXT,status TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
                raw_json TEXT);
            CREATE INDEX IF NOT EXISTS idx_orders_exchange ON orders(exchange_order_id);
            CREATE TABLE IF NOT EXISTS fills(
                symbol TEXT NOT NULL,exchange_trade_id TEXT NOT NULL,client_order_id TEXT,
                exchange_order_id TEXT NOT NULL,strategy TEXT NOT NULL,session_date TEXT NOT NULL,
                side TEXT NOT NULL,qty REAL NOT NULL,price REAL NOT NULL,commission REAL NOT NULL,
                commission_asset TEXT NOT NULL,realized_pnl REAL NOT NULL,timestamp TEXT NOT NULL,
                raw_json TEXT NOT NULL,PRIMARY KEY(symbol,exchange_trade_id));
            CREATE INDEX IF NOT EXISTS idx_fills_strategy_time ON fills(strategy,timestamp);
            CREATE TABLE IF NOT EXISTS cashflows(
                external_id TEXT PRIMARY KEY,strategy TEXT,symbol TEXT,type TEXT NOT NULL,
                asset TEXT NOT NULL,amount REAL NOT NULL,timestamp TEXT NOT NULL,raw_json TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS live_candles(
                symbol TEXT NOT NULL,timestamp TEXT NOT NULL,open REAL NOT NULL,high REAL NOT NULL,
                low REAL NOT NULL,close REAL NOT NULL,volume REAL NOT NULL,PRIMARY KEY(symbol,timestamp));
            CREATE TABLE IF NOT EXISTS equity(
                id INTEGER PRIMARY KEY AUTOINCREMENT,strategy TEXT NOT NULL,timestamp TEXT NOT NULL,
                balance REAL NOT NULL,unrealized_pnl REAL NOT NULL,total_equity REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_equity_strategy_time ON equity(strategy,timestamp);
            CREATE TABLE IF NOT EXISTS broker_snapshots(
                id INTEGER PRIMARY KEY AUTOINCREMENT,timestamp TEXT NOT NULL,wallet_balance REAL NOT NULL,
                unrealized_pnl REAL NOT NULL,margin_balance REAL NOT NULL,available_balance REAL NOT NULL,
                raw_json TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS audit_events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,event_uid TEXT UNIQUE,timestamp TEXT NOT NULL,
                severity TEXT NOT NULL,code TEXT NOT NULL,message TEXT NOT NULL,details_json TEXT NOT NULL);
            """)

    def save_assignments(self, rows: Iterable[tuple]) -> None:
        rows = list(rows)
        with self.transaction() as conn:
            for row in rows:
                session_date, strategy, symbol, slot, seed, digest = row
                existing = conn.execute("SELECT assignment_hash,slot FROM assignments WHERE session_date=? AND symbol=?",
                                        (session_date, symbol)).fetchone()
                if existing and (existing["assignment_hash"] != digest or existing["slot"] != slot):
                    raise AuditError(f"Assignment changed after persistence for {session_date} {symbol}")
                conn.execute("INSERT OR IGNORE INTO assignments VALUES(?,?,?,?,?,?,?)",
                             (*row, utc_now()))

    def start_session(self, session_date: str, strategy: str, unrealized: float = 0.0) -> None:
        with self.transaction() as conn:
            balance = conn.execute("SELECT balance FROM ledger_balances WHERE strategy=?", (strategy,)).fetchone()[0]
            conn.execute("""INSERT OR IGNORE INTO sessions(
                session_date,strategy,start_balance,start_equity,status,updated_at)
                VALUES(?,?,?,?,?,?)""", (session_date, strategy, balance, balance + unrealized, "ACTIVE", utc_now()))

    def set_session_status(self, session_date: str, strategy: str, status: str,
                           target_hit: bool = False) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE sessions SET status=?,target_hit_at=COALESCE(target_hit_at,?),updated_at=? WHERE session_date=? AND strategy=?",
                         (status, utc_now() if target_hit else None, utc_now(), session_date, strategy))

    def save_state(self, session_date: str, strategy: str, symbol: str, state: dict) -> None:
        with self.transaction() as conn:
            conn.execute("""INSERT INTO strategy_states VALUES(?,?,?,?,?)
                ON CONFLICT(session_date,strategy,symbol) DO UPDATE SET state_json=excluded.state_json,updated_at=excluded.updated_at""",
                         (session_date, strategy, symbol, json.dumps(state, sort_keys=True), utc_now()))

    def load_states(self, session_date: str) -> dict[tuple[str, str], dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM strategy_states WHERE session_date=?", (session_date,)).fetchall()
        return {(r["strategy"], r["symbol"]): json.loads(r["state_json"]) for r in rows}

    def load_latest_states(self) -> dict[tuple[str, str], dict]:
        with self.connect() as conn:
            rows = conn.execute("""SELECT s.* FROM strategy_states s JOIN (
                SELECT strategy,symbol,MAX(session_date) session_date FROM strategy_states GROUP BY strategy,symbol
            ) latest ON s.strategy=latest.strategy AND s.symbol=latest.symbol AND s.session_date=latest.session_date""").fetchall()
        return {(r["strategy"], r["symbol"]): json.loads(r["state_json"]) for r in rows}

    def last_fill_id(self, symbol: str) -> int | None:
        with self.connect() as conn:
            row = conn.execute("SELECT MAX(CAST(exchange_trade_id AS INTEGER)) value FROM fills WHERE symbol=?", (symbol,)).fetchone()
        return int(row["value"]) if row and row["value"] is not None else None

    def last_income_time(self) -> int | None:
        with self.connect() as conn:
            row = conn.execute("SELECT MAX(timestamp) value FROM cashflows").fetchone()
        if not row or not row["value"]:
            return None
        return int(datetime.fromisoformat(row["value"]).timestamp() * 1000)

    def record_candle(self, candle) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO live_candles VALUES(?,?,?,?,?,?,?)",
                         (candle.symbol, iso_ts(candle.t), candle.o, candle.h, candle.l, candle.c, candle.v))

    def create_order(self, client_id: str, session_date: str, strategy: str, symbol: str,
                     action: str, side: str, qty: float) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT INTO orders(client_order_id,session_date,strategy,symbol,action,side,intended_qty,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (client_id, session_date, strategy, symbol, action, side, qty, "CREATED", utc_now(), utc_now()))

    def update_order(self, client_id: str, result: dict) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE orders SET exchange_order_id=COALESCE(?,exchange_order_id),status=?,raw_json=?,updated_at=? WHERE client_order_id=?",
                         (str(result.get("orderId", "")) or None, result.get("status", "UNKNOWN"),
                          json.dumps(result, default=str), utc_now(), client_id))

    def order_for_exchange_id(self, conn: sqlite3.Connection, exchange_order_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM orders WHERE exchange_order_id=?", (str(exchange_order_id),)).fetchone()

    def record_fill(self, fill: dict, client_order_id: str | None = None) -> bool:
        """Idempotently apply broker realized PnL and USDT commission to a sub-ledger."""
        symbol = str(fill["symbol"])
        trade_id = str(fill.get("id") or fill.get("tradeId"))
        timestamp = iso_ts(int(fill["time"]))
        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM fills WHERE symbol=? AND exchange_trade_id=?", (symbol, trade_id)).fetchone():
                return False
            order = self.order_for_exchange_id(conn, str(fill["orderId"]))
            if order is None and client_order_id:
                order = conn.execute("SELECT * FROM orders WHERE client_order_id=?", (client_order_id,)).fetchone()
            if order is None:
                self._audit_tx(conn, "CRITICAL", "UNASSIGNED_FILL", "Broker fill has no agent order mapping",
                               {"symbol": symbol, "trade_id": trade_id, "order_id": str(fill["orderId"])})
                raise AuditError(f"Unassigned broker fill {symbol}:{trade_id}")
            commission = float(fill.get("commission", 0.0))
            asset = str(fill.get("commissionAsset", ""))
            realized = float(fill.get("realizedPnl", 0.0))
            applied_commission = commission if asset == "USDT" else 0.0
            if commission and asset != "USDT":
                self._audit_tx(conn, "WARNING", "NON_USDT_COMMISSION",
                               "Non-USDT commission requires separate valuation", dict(fill))
            values = (symbol, trade_id, order["client_order_id"], str(fill["orderId"]), order["strategy"],
                      order["session_date"], "BUY" if fill.get("isBuyer") else "SELL", float(fill["qty"]),
                      float(fill["price"]), commission, asset, realized, timestamp, json.dumps(fill, default=str))
            conn.execute("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
            conn.execute("UPDATE ledger_balances SET balance=balance+?,updated_at=? WHERE strategy=?",
                         (realized - applied_commission, utc_now(), order["strategy"]))
        return True

    def strategy_for_symbol(self, conn: sqlite3.Connection, symbol: str, timestamp_ms: int) -> tuple[str, str] | None:
        day = iso_ts(timestamp_ms)[:10]
        row = conn.execute("""SELECT strategy,session_date FROM assignments
            WHERE symbol=? AND session_date<=? ORDER BY session_date DESC LIMIT 1""", (symbol, day)).fetchone()
        return (row["strategy"], row["session_date"]) if row else None

    def record_income(self, income: dict) -> bool:
        """Record funding exactly once; transfers/other income remain external cash flows."""
        timestamp_ms = int(income["time"])
        income_type = str(income["incomeType"])
        symbol = str(income.get("symbol") or "")
        external_id = ":".join([str(income.get("tranId", "")), symbol, income_type, str(timestamp_ms)])
        amount, asset = float(income["income"]), str(income["asset"])
        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM cashflows WHERE external_id=?", (external_id,)).fetchone():
                return False
            strategy = None
            if income_type == "FUNDING_FEE" and symbol:
                owner = self.strategy_for_symbol(conn, symbol, timestamp_ms)
                strategy = owner[0] if owner else None
                if strategy is None:
                    self._audit_tx(conn, "CRITICAL", "UNASSIGNED_FUNDING", "Funding has no strategy owner", dict(income))
            conn.execute("INSERT INTO cashflows VALUES(?,?,?,?,?,?,?,?)",
                         (external_id, strategy, symbol, income_type, asset, amount, iso_ts(timestamp_ms),
                          json.dumps(income, default=str)))
            if strategy and asset == "USDT":
                conn.execute("UPDATE ledger_balances SET balance=balance+?,updated_at=? WHERE strategy=?",
                             (amount, utc_now(), strategy))
        return True

    def balances(self) -> dict[str, float]:
        with self.connect() as conn:
            return {r["strategy"]: float(r["balance"]) for r in conn.execute("SELECT * FROM ledger_balances")}

    def record_equity(self, strategy: str, timestamp_ms: int, unrealized: float) -> None:
        balance = self.balances()[strategy]
        with self.transaction() as conn:
            conn.execute("INSERT INTO equity(strategy,timestamp,balance,unrealized_pnl,total_equity) VALUES(?,?,?,?,?)",
                         (strategy, iso_ts(timestamp_ms), balance, unrealized, balance + unrealized))

    def daily_pnl(self, session_date: str, strategy: str, unrealized: float = 0.0) -> float:
        with self.connect() as conn:
            row = conn.execute("SELECT start_equity FROM sessions WHERE session_date=? AND strategy=?",
                               (session_date, strategy)).fetchone()
            balance = conn.execute("SELECT balance FROM ledger_balances WHERE strategy=?", (strategy,)).fetchone()[0]
        return float(balance + unrealized - row["start_equity"]) if row else 0.0

    def record_broker_snapshot(self, account: dict) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT INTO broker_snapshots(timestamp,wallet_balance,unrealized_pnl,margin_balance,available_balance,raw_json) VALUES(?,?,?,?,?,?)",
                         (utc_now(), float(account["totalWalletBalance"]), float(account["totalUnrealizedProfit"]),
                          float(account["totalMarginBalance"]), float(account["availableBalance"]),
                          json.dumps(account, default=str)))

    def _audit_tx(self, conn, severity: str, code: str, message: str, details: dict | None = None) -> None:
        conn.execute("INSERT OR IGNORE INTO audit_events(event_uid,timestamp,severity,code,message,details_json) VALUES(?,?,?,?,?,?)",
                     (uuid.uuid4().hex, utc_now(), severity, code, message, json.dumps(details or {}, default=str)))

    def audit(self, severity: str, code: str, message: str, details: dict | None = None) -> None:
        with self.transaction() as conn:
            self._audit_tx(conn, severity, code, message, details)

    def audit_summary(self) -> dict[str, Any]:
        with self.connect() as conn:
            broker = conn.execute("SELECT * FROM broker_snapshots ORDER BY id DESC LIMIT 1").fetchone()
            balances = {r["strategy"]: r["balance"] for r in conn.execute("SELECT * FROM ledger_balances")}
            latest_equity = conn.execute("""SELECT e.strategy,e.total_equity FROM equity e
                JOIN (SELECT strategy,MAX(id) id FROM equity GROUP BY strategy) x ON e.id=x.id""").fetchall()
            paper_equity = sum(float(r["total_equity"]) for r in latest_equity) if latest_equity else sum(balances.values())
            errors = conn.execute("SELECT severity,code,COUNT(*) n FROM audit_events GROUP BY severity,code").fetchall()
            unassigned = conn.execute("SELECT COUNT(*) n FROM audit_events WHERE code LIKE 'UNASSIGNED_%'").fetchone()["n"]
        return {
            "paper_strategy_balances": balances, "paper_equity": paper_equity,
            "broker_margin_balance": float(broker["margin_balance"]) if broker else None,
            "broker_wallet_balance": float(broker["wallet_balance"]) if broker else None,
            "broker_unrealized_pnl": float(broker["unrealized_pnl"]) if broker else None,
            "external_capital_and_unexplained_difference": (float(broker["margin_balance"]) - paper_equity) if broker else None,
            "audit_events": [dict(r) for r in errors], "position_or_fill_audit_ok": unassigned == 0,
            "note": "Paper opening balances are fixed at $1,000 each; only Binance supplies actual account equity.",
        }
