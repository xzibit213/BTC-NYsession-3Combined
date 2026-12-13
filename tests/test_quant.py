"""Unit tests for new quant modules."""
import tempfile
import unittest
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

from quant_trader.config import load_settings
from quant_trader.universe import (assignments_for_session, build_assignments,
                                   canonical_session_json, session_hash,
                                   assignment_rows)
from quant_trader.metrics import (daily_returns, equity_drawdown, max_drawdown,
                                  performance_summary, moving_block_bootstrap_ci,
                                  probabilistic_sharpe_ratio, deflated_sharpe_ratio)


class UniverseTests(unittest.TestCase):
    def setUp(self):
        self.symbols = tuple(f"SYM{i:02d}USDT" for i in range(15))
        self.seed = 42

    def test_exactly_five_per_strategy_no_overlap(self):
        assignments = assignments_for_session(self.symbols, date(2025, 1, 15), self.seed)
        self.assertEqual(len(assignments), 3)
        all_symbols = []
        for strat, syms in assignments.items():
            self.assertEqual(len(syms), 5)
            all_symbols.extend(syms)
        self.assertEqual(len(all_symbols), 15)
        self.assertEqual(len(set(all_symbols)), 15)

    def test_deterministic_same_date_seed(self):
        a1 = assignments_for_session(self.symbols, date(2025, 1, 15), self.seed)
        a2 = assignments_for_session(self.symbols, date(2025, 1, 15), self.seed)
        self.assertEqual(a1, a2)

    def test_different_date_produces_different_assignments(self):
        a1 = assignments_for_session(self.symbols, date(2025, 1, 15), self.seed)
        a2 = assignments_for_session(self.symbols, date(2025, 1, 16), self.seed)
        self.assertNotEqual(a1, a2)

    def test_canonical_json_is_stable(self):
        j1 = canonical_session_json(self.symbols, date(2025, 1, 15), self.seed)
        j2 = canonical_session_json(self.symbols, date(2025, 1, 15), self.seed)
        self.assertEqual(j1, j2)

    def test_session_hash_is_sha256(self):
        h = session_hash(self.symbols, date(2025, 1, 15), self.seed)
        self.assertEqual(len(h), 64)
        int(h, 16)

    def test_assignment_rows_schema(self):
        rows = assignment_rows(self.symbols, date(2025, 1, 15), self.seed)
        self.assertEqual(len(rows), 15)
        for r in rows:
            self.assertEqual(len(r), 6)
            self.assertEqual(r[0], "2025-01-15")


class MetricsTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(123)
        idx = pd.date_range("2025-01-01", periods=100, freq="D", tz="UTC")
        self.equity = pd.Series(1000 * np.exp(np.cumsum(rng.normal(0.0002, 0.01, 100))), index=idx)
        self.trades = pd.DataFrame({
            "round_trip_id": [f"rt-{i}" for i in range(20)],
            "pnl": rng.normal(5, 10, 20),
            "fee": rng.uniform(0.5, 2, 20),
            "slippage": rng.uniform(0, 1, 20),
            "gross_pnl": rng.normal(7, 12, 20),
            "notional": rng.uniform(5000, 20000, 20),
            "strategy": "TEST",
            "symbol": "BTCUSDT",
        })

    def test_daily_returns_length(self):
        returns = daily_returns(self.equity)
        self.assertEqual(len(returns), 99)

    def test_equity_drawdown_bounds(self):
        dd = equity_drawdown(self.equity)
        self.assertTrue((dd <= 0).all())

    def test_max_drawdown_positive(self):
        mdd = max_drawdown(self.equity)
        self.assertIsNotNone(mdd)
        self.assertGreaterEqual(mdd, 0)

    def test_performance_summary_keys(self):
        summary = performance_summary(self.equity, self.trades, costs=100.0, turnover=50000.0)
        expected_keys = {"net_pnl", "return_pct", "annualized_sharpe", "annualized_sortino",
                         "max_drawdown_pct", "calmar", "cvar_95_daily", "profit_factor",
                         "expectancy_per_round_trip", "win_rate_pct", "round_trips",
                         "costs", "turnover", "cost_to_gross_pnl"}
        self.assertEqual(set(summary.keys()), expected_keys)

    def test_bootstrap_ci(self):
        ci = moving_block_bootstrap_ci(self.equity.pct_change().dropna().values, n_boot=200)
        self.assertIn("mean", ci)
        self.assertIn("lower", ci)
        self.assertIn("upper", ci)

    def test_psr_bounds(self):
        psr = probabilistic_sharpe_ratio(self.equity.pct_change().dropna().values)
        if psr is not None:
            self.assertTrue(0 <= psr <= 1)

    def test_dsr_with_trials(self):
        trial_sharpes = np.random.default_rng(1).normal(0.5, 0.3, 20)
        dsr = deflated_sharpe_ratio(self.equity.pct_change().dropna().values, trial_sharpes)
        if dsr is not None:
            self.assertTrue(0 <= dsr <= 1)


class ConfigTests(unittest.TestCase):
    def test_load_settings_validates(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            f.write("""{"symbols":["BTCUSDT","ETHUSDT"],"seed":42}""")
            path = f.name
        from quant_trader.config import Settings
        with self.assertRaises(ValueError):
            Settings(symbols=("BTCUSDT", "ETHUSDT"), seed=42).validate()
        import os
        os.unlink(path)


if __name__ == "__main__":
    unittest.main()
