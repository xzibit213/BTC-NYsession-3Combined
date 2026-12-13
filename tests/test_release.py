"""Release tests for accounting, execution timing, setup, and safety controls."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from quant_trader.backtest import Backtester
from quant_trader.broker import BinanceBroker
from quant_trader.config import load_settings
from quant_trader.ledger import Ledger
from quant_trader.live import InstanceLock
from quant_trader.setup import run_setup


class LedgerTests(unittest.TestCase):
    def test_fill_is_idempotent_and_uses_broker_realized_pnl(self):
        settings = load_settings()
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "audit.db", settings)
            ledger.create_order("client-1", "2026-12-13", "BIAS_L", "BTCUSDT", "reduce", "SELL", 0.01)
            ledger.update_order("client-1", {"orderId": 99, "status": "FILLED"})
            fill = {"symbol": "BTCUSDT", "id": 1, "orderId": 99, "qty": 0.01,
                    "price": 100.0, "commission": 0.5, "commissionAsset": "USDT",
                    "realizedPnl": 10.0, "time": 1797200000000, "isBuyer": False}
            self.assertTrue(ledger.record_fill(fill))
            self.assertFalse(ledger.record_fill(fill))
            self.assertAlmostEqual(ledger.balances()["BIAS_L"], 1009.5)


class SafetyTests(unittest.TestCase):
    def test_binance_error_classification(self):
        self.assertTrue(BinanceBroker._definite_rejection(Exception(400, -1121, "invalid")))
        self.assertFalse(BinanceBroker._definite_rejection(Exception("network timeout")))

    def test_instance_lock_excludes_second_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = InstanceLock(str(Path(tmp) / "test.lock"))
            second = InstanceLock(str(Path(tmp) / "test.lock"))
            first.acquire()
            try:
                with self.assertRaises(RuntimeError):
                    second.acquire()
            finally:
                first.release()
            second.acquire()
            second.release()

    def test_setup_creates_safe_templates_and_rejects_mainnet(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path.cwd()
            try:
                os.chdir(tmp)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(run_setup(), 0)
                self.assertTrue(Path("quant_config.json").exists())
                self.assertTrue(Path(".env").exists())
                Path(".env").write_text("BINANCE_TESTNET=false\n", encoding="utf-8")
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(run_setup(), 1)
            finally:
                os.chdir(previous)


class BacktestTimingTests(unittest.TestCase):
    def test_first_entry_uses_next_open_with_costs_not_signal_close(self):
        settings = load_settings()
        # Include at least 200 warm-up bars before the first 13:00 signal.
        index = pd.date_range("2026-11-30 20:00", "2026-12-02 23:55", freq="5min", tz="UTC")
        timestamps = index.to_numpy(dtype="datetime64[ms]").astype("int64")
        bars, funding = {}, {}
        for symbol in settings.symbols:
            frame = pd.DataFrame({
                "timestamp": timestamps, "open": 100.0, "high": 100.1,
                "low": 99.9, "close": 100.0, "volume": 1e9,
            })
            first_signal = frame[frame.timestamp == int(pd.Timestamp("2026-12-01 13:00", tz="UTC").timestamp() * 1000)].index[0]
            frame.loc[first_signal, ["open", "high", "low", "close"]] = [100.0, 101.1, 99.9, 101.0]
            frame.loc[first_signal + 1, ["open", "high", "low", "close"]] = [102.0, 102.1, 101.9, 102.0]
            bars[symbol] = frame
            funding[symbol] = pd.DataFrame(columns=["timestamp", "funding_rate"])
        result = Backtester(settings, bars, funding).run()
        entries = result.trades[(result.trades.action == "entry") &
                                (result.trades.strategy == "BIAS_L")].sort_values("timestamp")
        self.assertGreater(len(entries), 0)
        first = entries.iloc[0]
        self.assertEqual(first.timestamp, pd.Timestamp("2026-12-01 13:05", tz="UTC"))
        self.assertAlmostEqual(first.price, 102.0 * 1.0001)
        self.assertNotEqual(first.price, 101.0)
        self.assertGreater(first.fee, 0)
        self.assertEqual(entries.timestamp.dt.strftime("%H:%M").iloc[0], "13:05")


if __name__ == "__main__":
    unittest.main()
