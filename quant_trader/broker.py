"""Binance USD-M Testnet adapter with idempotent orders and verified fills."""
from __future__ import annotations

import logging
import os
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Any

from binance.um_futures import UMFutures
from binance.lib import utils as _binance_utils
import binance.api as _binance_api

from .models import OrderResult

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SymbolRules:
    step_size: float
    min_qty: float
    min_notional: float
    tick_size: float


class BinanceBroker:
    def __init__(self, testnet: bool = True, allow_mainnet: bool = False,
                 orders_enabled: bool = False, client: UMFutures | None = None):
        if not testnet and not allow_mainnet:
            raise RuntimeError("Mainnet is disabled in this build")
        self.testnet = testnet
        self.orders_enabled = orders_enabled
        self.client = client or UMFutures(
            key=os.getenv("BINANCE_API_KEY"), secret=os.getenv("BINANCE_API_SECRET"),
            base_url="https://testnet.binancefuture.com" if testnet else None,
        )
        self.rules: dict[str, SymbolRules] = {}
        self._ts_offset = 0
        self.sync_time()

    def sync_time(self) -> None:
        server = int(self.client.time()["serverTime"])
        self._ts_offset = server - int(time.time() * 1000)

        def synced_timestamp() -> int:
            return int(time.time() * 1000) + self._ts_offset

        _binance_utils.get_timestamp = synced_timestamp
        _binance_api.get_timestamp = synced_timestamp
        log.info("Binance clock offset: %d ms", self._ts_offset)

    def load_symbol_rules(self, symbols: list[str] | tuple[str, ...]) -> None:
        wanted = set(symbols)
        info = self.client.exchange_info()
        for item in info["symbols"]:
            symbol = item["symbol"]
            if symbol not in wanted:
                continue
            if item.get("status") != "TRADING" or item.get("contractType") != "PERPETUAL":
                raise RuntimeError(f"Symbol is not an active perpetual on this environment: {symbol}")
            filters = {f["filterType"]: f for f in item["filters"]}
            lot = filters["LOT_SIZE"]
            price = filters["PRICE_FILTER"]
            notional = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL") or {}
            minimum = float(notional.get("notional") or notional.get("minNotional") or 5.0)
            self.rules[symbol] = SymbolRules(float(lot["stepSize"]), float(lot["minQty"]), minimum,
                                             float(price["tickSize"]))
        missing = wanted - self.rules.keys()
        if missing:
            raise RuntimeError(f"Symbols unavailable on {'Testnet' if self.testnet else 'Mainnet'}: {sorted(missing)}")

    def _rule(self, symbol: str) -> SymbolRules:
        if symbol not in self.rules:
            self.load_symbol_rules((symbol,))
        return self.rules[symbol]

    def floor_qty(self, symbol: str, qty: float) -> float:
        rule = self._rule(symbol)
        value = Decimal(str(max(0.0, qty)))
        step = Decimal(str(rule.step_size))
        return float((value / step).to_integral_value(rounding=ROUND_DOWN) * step)

    def min_notional(self, symbol: str) -> float:
        return self._rule(symbol).min_notional

    def usd_to_qty(self, symbol: str, notional_usd: float, price: float) -> float:
        if price <= 0:
            raise ValueError("Price must be positive")
        rule = self._rule(symbol)
        target = max(float(notional_usd), rule.min_notional * 1.05)
        qty = self.floor_qty(symbol, target / price)
        for _ in range(10000):
            if qty >= rule.min_qty and qty * price >= rule.min_notional:
                return qty
            qty = self.floor_qty(symbol, qty + rule.step_size)
        raise ValueError(f"Cannot satisfy quantity/notional rules for {symbol}")

    def klines(self, symbol: str, interval: str = "5m", **kwargs) -> list:
        return self.client.klines(symbol=symbol, interval=interval, **kwargs)

    def account(self) -> dict:
        return self.client.account()

    def positions(self) -> dict[str, float]:
        rows = self.client.get_position_risk()
        return {x["symbol"]: float(x["positionAmt"]) for x in rows if abs(float(x["positionAmt"])) > 0}

    def position_mode(self) -> dict:
        return self.client.get_position_mode()

    def fetch_fills(self, symbol: str, from_id: int | None = None,
                    start_time: int | None = None, limit: int = 1000) -> list[dict]:
        params: dict[str, Any] = {"symbol": symbol, "limit": min(1000, limit)}
        if from_id is not None:
            params["fromId"] = from_id
        if start_time is not None:
            params["startTime"] = start_time
        rows = self.client.get_account_trades(**params)
        for row in rows:
            row["symbol"] = symbol
        return rows

    def all_fills_for_order(self, symbol: str, order_id: str | int) -> list[dict]:
        rows = self.client.get_account_trades(symbol=symbol, orderId=int(order_id), limit=1000)
        for row in rows:
            row["symbol"] = symbol
        return rows

    def fetch_income(self, start_time: int, end_time: int | None = None,
                     income_type: str | None = None) -> list[dict]:
        output: list[dict] = []
        cursor = start_time
        while True:
            params: dict[str, Any] = {"startTime": cursor, "limit": 1000}
            if end_time is not None:
                params["endTime"] = end_time
            if income_type:
                params["incomeType"] = income_type
            batch = self.client.get_income_history(**params)
            if not batch:
                break
            output.extend(batch)
            next_cursor = int(batch[-1]["time"]) + 1
            if next_cursor <= cursor or len(batch) < 1000:
                break
            cursor = next_cursor
        return output

    @staticmethod
    def new_client_order_id(strategy: str, symbol: str) -> str:
        # Binance limit: 36 characters. Contains no secrets or account information.
        prefix = {"BIAS_L": "b", "TP0.005": "t", "GRID25_10": "g"}.get(strategy, "x")
        return f"qt{prefix}{symbol[:9]}{uuid.uuid4().hex[:18]}"[:36]

    def query_order(self, symbol: str, client_order_id: str) -> dict | None:
        try:
            return self.client.query_order(symbol=symbol, origClientOrderId=client_order_id)
        except Exception as exc:
            if "Unknown order" in str(exc) or "-2013" in str(exc):
                return None
            raise

    @staticmethod
    def _definite_rejection(exc: Exception) -> bool:
        """Binance API error responses are definitive; transport failures are not."""
        args = getattr(exc, "args", ())
        if len(args) >= 2 and isinstance(args[0], int) and 400 <= args[0] < 500 and isinstance(args[1], int):
            return True
        return any(isinstance(arg, int) and arg < 0 for arg in args)

    def place_market_order(self, symbol: str, side: str, qty: float, client_order_id: str,
                           reduce_only: bool = False) -> OrderResult:
        if not self.orders_enabled:
            return OrderResult(False, client_order_id, symbol, side, error="Order placement is disabled")
        qty = self.floor_qty(symbol, qty)
        if qty <= 0:
            return OrderResult(False, client_order_id, symbol, side, error="Rounded quantity is zero")
        params: dict[str, Any] = {
            "symbol": symbol, "side": side, "type": "MARKET", "quantity": qty,
            "newClientOrderId": client_order_id, "newOrderRespType": "RESULT",
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        try:
            response = self.client.new_order(**params)
            return OrderResult(True, client_order_id, symbol, side, float(response.get("executedQty", 0)),
                               float(response.get("avgPrice") or 0), str(response["orderId"]),
                               response.get("status", "UNKNOWN"), raw=response)
        except Exception as exc:
            if self._definite_rejection(exc):
                log.error("Order definitively rejected for %s: %s", client_order_id, exc)
                return OrderResult(False, client_order_id, symbol, side, error=str(exc), uncertain=False)
            log.error("Order submission uncertain for %s: %s", client_order_id, exc)
            try:
                found = self.query_order(symbol, client_order_id)
            except Exception as query_exc:
                return OrderResult(False, client_order_id, symbol, side, error=f"{exc}; reconciliation failed: {query_exc}",
                                   uncertain=True)
            if found:
                return OrderResult(True, client_order_id, symbol, side, float(found.get("executedQty", 0)),
                                   float(found.get("avgPrice") or 0), str(found["orderId"]),
                                   found.get("status", "UNKNOWN"), uncertain=True, raw=found)
            return OrderResult(False, client_order_id, symbol, side, error=str(exc), uncertain=True)

    def wait_terminal(self, symbol: str, client_order_id: str, timeout: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout
        latest: dict = {}
        while time.monotonic() < deadline:
            latest = self.query_order(symbol, client_order_id) or {}
            if latest.get("status") in ("FILLED", "CANCELED", "REJECTED", "EXPIRED"):
                return latest
            time.sleep(0.25)
        return latest or {"status": "UNKNOWN"}

    def test_order(self, symbol: str, side: str, qty: float) -> dict:
        """Binance new_order_test only: never creates a market position."""
        qty = self.floor_qty(symbol, qty)
        self.client.new_order_test(symbol=symbol, side=side, type="MARKET", quantity=qty)
        return {"success": True, "symbol": symbol, "qty": qty, "test_only": True}
