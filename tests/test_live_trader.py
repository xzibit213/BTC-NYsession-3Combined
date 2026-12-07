import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

import live_trader as lt


class MockExecutor:
    step_size = 0.0001
    min_qty = 0.0001
    min_notional = 50.0
    precision = 4

    def _round_qty(self, qty: float) -> float:
        return round(round(qty / self.step_size) * self.step_size, self.precision)

    def usd_to_qty(self, notional_usd: float, price: float) -> float:
        target = max(notional_usd, self.min_notional * 1.05)
        qty = self._round_qty(target / price)
        if qty * price < self.min_notional:
            qty = self._round_qty(qty + self.step_size)
        return max(qty, self.min_qty)


class LiveTraderStrategyTests(unittest.TestCase):
    def setUp(self):
        self.ex = MockExecutor()
        self.ts_1300 = int(datetime(2026, 12, 7, 13, 0, tzinfo=timezone.utc).timestamp() * 1000)
        self.ts_1400 = int(datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc).timestamp() * 1000)
        self.px = 48200.0

    def test_bias_l_entry_reduce_and_flip(self):
        eng = lt.StrategyEngine("BIAS_L", lt.STRATEGIES["BIAS_L"], 1000.0)
        sig = eng.compute_signal(
            {"t": self.ts_1300, "o": 48100, "h": 48250, "l": 48050, "c": self.px, "v": 10},
            48000, 100, 48300, 47900, self.ex.min_notional,
        )
        qty = eng.prepare_order_qty(sig, self.ex)
        self.assertEqual(sig["action"], "entry")
        self.assertEqual(sig["units"], 2.0)
        self.assertGreaterEqual(qty * self.px, 200.0)
        eng.apply_signal(sig, self.ts_1300, self.px, qty)

        sig2 = eng.compute_signal(
            {"t": self.ts_1300 + 300000, "o": 48250, "h": 48260, "l": 48000, "c": 48100, "v": 10},
            48000, 100, 48300, 47900, self.ex.min_notional,
        )
        qty2 = eng.prepare_order_qty(sig2, self.ex)
        self.assertEqual(sig2["action"], "reduce")
        self.assertGreaterEqual(qty2 * 48100, self.ex.min_notional)
        eng.apply_signal(sig2, self.ts_1300 + 300000, 48100, qty2)

        sig3 = eng.compute_signal(
            {"t": self.ts_1300 + 600000, "o": 48100, "h": 48300, "l": 48090, "c": 48250, "v": 10},
            48000, 100, 48300, 47900, self.ex.min_notional,
        )
        qty3 = eng.prepare_order_qty(sig3, self.ex)
        self.assertEqual(sig3["action"], "flip")
        self.assertEqual(sig3["units"], 2.0)
        _, units_after, _ = eng.apply_signal(sig3, self.ts_1300 + 600000, 48250, qty3)
        self.assertEqual(units_after, -1.0)
        self.assertAlmostEqual(eng.state.pos.btc_qty, -sig3["open_btc"], places=8)

    def test_tp0005_sizing_and_reduce_min_notional(self):
        eng = lt.StrategyEngine("TP0.005", lt.STRATEGIES["TP0.005"], 1000.0)
        sig = eng.compute_signal(
            {"t": self.ts_1400, "o": 48000, "h": 48210, "l": 47990, "c": self.px, "v": 10},
            48000, 100, 48300, 47900, self.ex.min_notional,
        )
        qty = eng.prepare_order_qty(sig, self.ex)
        self.assertGreaterEqual(qty * self.px, 145.0)
        eng.apply_signal(sig, self.ts_1400, self.px, qty)

        sig2 = eng.compute_signal(
            {"t": self.ts_1400 + 300000, "o": 48250, "h": 48260, "l": 48100, "c": 48150, "v": 10},
            48000, 100, 48300, 47900, self.ex.min_notional,
        )
        qty2 = eng.prepare_order_qty(sig2, self.ex)
        self.assertEqual(sig2["action"], "reduce")
        self.assertGreaterEqual(qty2 * 48150, self.ex.min_notional)

    def test_grid25_10_short_avg_entry_price(self):
        eng = lt.StrategyEngine("GRID25_10", lt.STRATEGIES["GRID25_10"], 1000.0)
        sig = eng.compute_signal(
            {"t": self.ts_1400, "o": 48200, "h": 48210, "l": 48000, "c": 48000, "v": 10},
            48000, 100, 48300, 47900, self.ex.min_notional,
        )
        qty = eng.prepare_order_qty(sig, self.ex)
        eng.apply_signal(sig, self.ts_1400, 48000, qty)

        sig2 = eng.compute_signal(
            {"t": self.ts_1400 + 300000, "o": 48000, "h": 48150, "l": 47990, "c": 48130, "v": 10},
            48000, 100, 48300, 47900, self.ex.min_notional,
        )
        qty2 = eng.prepare_order_qty(sig2, self.ex)
        self.assertEqual(sig2["action"], "grid_add")
        self.assertEqual(sig2["side"], "SELL")
        eng.apply_signal(sig2, self.ts_1400 + 300000, 48130, qty2)
        self.assertGreater(eng.state.pos.entry_price, 48000.0)
        self.assertLess(eng.state.pos.entry_price, 48130.0)

    def test_empty_reports_safe_on_fresh_db(self):
        orig_db, orig_rep = lt.DB_PATH, lt.REPORT_DIR
        tmp = tempfile.mkdtemp(prefix="test_reports_")
        try:
            lt.DB_PATH = os.path.join(tmp, "trades.db")
            lt.REPORT_DIR = os.path.join(tmp, "reports")
            os.makedirs(lt.REPORT_DIR, exist_ok=True)
            daily_text, csv_p, html_p = lt.generate_daily_report()
            self.assertIn("No trades", daily_text)
            self.assertIsNone(csv_p)
            self.assertIsNone(html_p)
            self.assertEqual(lt.generate_cumulative_report(), "No trades yet.")
        finally:
            lt.DB_PATH, lt.REPORT_DIR = orig_db, orig_rep
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
