"""Research-only ablations and anchored walk-forward evaluation.

No function in this module changes live strategy configuration or promotes a winner.
"""
from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .backtest import Backtester, BacktestResult, _json_default
from .broker import SymbolRules
from .config import STRATEGY_NAMES, Settings
from .data import utc_ms
from .metrics import daily_returns, deflated_sharpe_ratio, performance_summary

VARIANTS = ("baseline", "ablation", "momentum", "momentum_ema", "mean_reversion", "mean_reversion_ema")


def variant_params(settings: Settings, strategy: str, variant: str) -> dict:
    if variant not in VARIANTS:
        raise ValueError(f"Unknown research variant: {variant}")
    params = copy.deepcopy(settings.strategies[strategy])
    if variant == "ablation":
        if strategy == "BIAS_L":
            params["first_hour_bias"] = False
        elif strategy == "TP0.005":
            params["tp_bps"] = None
        else:
            params["grid_step_bps"] = None
            params["max_grid"] = 0
    elif variant != "baseline":
        params.update({
            "research_mode": "momentum" if variant.startswith("momentum") else "mean_reversion",
            "regime": "ema200" if variant.endswith("_ema") else "none",
            "time_exit_bars": 12 if variant.startswith("momentum") else 6,
            "tp_bps": None, "sl_bps": None, "grid_step_bps": None, "max_grid": 0,
            "first_hour_bias": False,
        })
    return params


def settings_for_variant(settings: Settings, strategy: str, variant: str) -> Settings:
    strategies = copy.deepcopy(settings.strategies)
    strategies[strategy] = variant_params(settings, strategy, variant)
    return replace(settings, strategies=strategies)


def slice_frames(frames: dict[str, pd.DataFrame], start, end) -> dict[str, pd.DataFrame]:
    left, right = utc_ms(start), utc_ms(end)
    return {symbol: frame[(frame.timestamp >= left) & (frame.timestamp < right)].copy()
            for symbol, frame in frames.items()}


def _nonannual_sharpe(returns: pd.Series) -> float | None:
    if len(returns) < 2 or returns.std(ddof=1) <= 0:
        return None
    return float(returns.mean() / returns.std(ddof=1))


def _score(result: BacktestResult, strategy: str) -> dict:
    trades = result.trades[result.trades.strategy == strategy] if not result.trades.empty else result.trades
    costs = float(trades.get("fee", pd.Series(dtype=float)).sum() + trades.get("slippage_cost", pd.Series(dtype=float)).sum())
    turnover = float(trades.get("notional", pd.Series(dtype=float)).sum())
    metrics = performance_summary(result.equity[strategy], trades, costs, turnover)
    sharpe = _nonannual_sharpe(daily_returns(result.equity[strategy]))
    enough = (metrics.get("round_trips") or 0) >= 30
    metrics["daily_sharpe"] = sharpe
    metrics["selection_score"] = sharpe if enough and sharpe is not None and (metrics.get("net_pnl") or 0) > 0 else None
    return metrics


class WalkForwardResearch:
    def __init__(self, settings: Settings, bars: dict[str, pd.DataFrame],
                 funding: dict[str, pd.DataFrame] | None = None,
                 rules: dict[str, SymbolRules] | None = None,
                 train_days: int = 180, test_days: int = 60, holdout_days: int = 90):
        self.settings = settings
        self.bars = bars
        self.funding = funding or {}
        self.rules = rules or {}
        self.train_days, self.test_days, self.holdout_days = train_days, test_days, holdout_days

    def _run(self, strategy: str, variant: str, start, end, cost_multiplier: float = 1.0) -> BacktestResult:
        settings = settings_for_variant(self.settings, strategy, variant)
        bars = slice_frames(self.bars, start, end)
        funding = slice_frames(self.funding, start, end) if self.funding else {}
        return Backtester(settings, bars, funding, self.rules, cost_multiplier,
                          active_strategies=(strategy,)).run()

    def _select(self, strategy: str, start, end) -> tuple[str, list[dict]]:
        trials = []
        best_name, best_score = "baseline", -np.inf
        for variant in VARIANTS:
            result = self._run(strategy, variant, start, end)
            metrics = _score(result, strategy)
            score = metrics["selection_score"]
            trials.append({"strategy": strategy, "variant": variant, "train_start": str(start),
                           "train_end": str(end), "metrics": metrics})
            if score is not None and score > best_score:
                best_name, best_score = variant, score
        return best_name, trials

    def run(self, output_dir: str | Path) -> dict:
        all_timestamps = pd.concat([f.timestamp for f in self.bars.values() if not f.empty])
        first = pd.to_datetime(int(all_timestamps.min()), unit="ms", utc=True).normalize()
        last = pd.to_datetime(int(all_timestamps.max()), unit="ms", utc=True).normalize()
        holdout_start = last - pd.Timedelta(days=self.holdout_days)
        fold_train_start = first
        fold_test_start = first + pd.Timedelta(days=self.train_days)
        folds, all_trials = [], []
        stitched = {name: [] for name in STRATEGY_NAMES}
        while fold_test_start + pd.Timedelta(days=self.test_days) <= holdout_start:
            fold_test_end = fold_test_start + pd.Timedelta(days=self.test_days)
            fold_record = {"train_start": fold_train_start.isoformat(), "train_end": fold_test_start.isoformat(),
                           "test_start": fold_test_start.isoformat(), "test_end": fold_test_end.isoformat(),
                           "selected": {}, "test_metrics": {}}
            for strategy in STRATEGY_NAMES:
                selected, trials = self._select(strategy, fold_train_start.to_pydatetime(), fold_test_start.to_pydatetime())
                all_trials.extend(trials)
                test_result = self._run(strategy, selected, fold_test_start.to_pydatetime(), fold_test_end.to_pydatetime())
                fold_record["selected"][strategy] = selected
                fold_record["test_metrics"][strategy] = _score(test_result, strategy)
                stitched[strategy].append(test_result.equity[strategy])
            folds.append(fold_record)
            fold_test_start += pd.Timedelta(days=self.test_days)
        if not folds:
            raise ValueError("Insufficient history for one walk-forward fold; adjust dates or fold settings")
        # Final selection uses pre-holdout data only. The holdout is never used here.
        final_selected, final_trials, holdout_metrics = {}, [], {}
        holdout_returns = {}
        for strategy in STRATEGY_NAMES:
            selected, trials = self._select(strategy, first.to_pydatetime(), holdout_start.to_pydatetime())
            final_selected[strategy] = selected
            final_trials.extend(trials)
            result = self._run(strategy, selected, holdout_start.to_pydatetime(), last.to_pydatetime())
            holdout_metrics[strategy] = _score(result, strategy)
            returns = daily_returns(result.equity[strategy])
            holdout_returns[strategy] = returns
            trial_sharpes = [trial["metrics"].get("daily_sharpe") for trial in trials
                             if trial["metrics"].get("daily_sharpe") is not None]
            holdout_metrics[strategy]["deflated_sharpe_ratio"] = deflated_sharpe_ratio(returns, trial_sharpes)

        def stitch(parts):
            capital = self.settings.starting_balance_per_strategy
            normalized_parts = []
            for part in parts:
                part = part.sort_index().groupby(level=0).last()
                if part.empty or part.iloc[0] <= 0:
                    continue
                normalized = part / part.iloc[0] * capital
                normalized_parts.append(normalized)
                capital = float(normalized.iloc[-1])
            if not normalized_parts:
                return pd.Series(dtype=float)
            return pd.concat(normalized_parts).sort_index().groupby(level=0).last()

        stitched_equity = pd.concat({name: stitch(parts) for name, parts in stitched.items()}, axis=1).sort_index().ffill().dropna()
        stitched_equity["PORTFOLIO"] = stitched_equity.sum(axis=1, min_count=len(STRATEGY_NAMES))
        path = Path(output_dir)
        path.mkdir(parents=True, exist_ok=True)
        stitched_equity.to_csv(path / "walk_forward_oos_equity.csv")
        pd.DataFrame(all_trials + final_trials).to_json(path / "trials.json", orient="records", indent=2)
        report = {
            "research_only_no_live_promotion": True,
            "first": first.isoformat(), "last": last.isoformat(), "holdout_start": holdout_start.isoformat(),
            "folds": folds, "final_selected_pre_holdout": final_selected,
            "untouched_holdout_metrics": holdout_metrics,
            "limitations": [
                "Fixed present-day manual universe has selection/survivorship risk.",
                "Funding uses historical rates and regular open price as a mark-price approximation.",
                "Current exchange lot rules are applied to history unless point-in-time rules are supplied.",
                "A positive holdout point estimate alone is not deployment approval.",
            ],
        }
        (path / "research_summary.json").write_text(json.dumps(report, indent=2, default=_json_default), encoding="utf-8")
        return report


def cost_stress(settings: Settings, bars: dict[str, pd.DataFrame], funding: dict[str, pd.DataFrame],
                rules: dict[str, SymbolRules] | None = None) -> dict:
    output = {}
    for multiplier in (1.0, 2.0, 3.0):
        result = Backtester(settings, bars, funding, rules, cost_multiplier=multiplier).run()
        output[f"{multiplier:g}x"] = result.summary()
    return output
