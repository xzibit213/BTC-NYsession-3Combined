"""Net performance, tail-risk, dependence-aware inference, and Sharpe tests.

Sharpe inputs to PSR/DSR are non-annualized daily values. Annualization is only
applied for display, avoiding the common mixed-frequency significance error.
"""
from __future__ import annotations

from math import isfinite, sqrt
from statistics import NormalDist
from typing import Iterable

import numpy as np
import pandas as pd

TRADING_DAYS = 365
EULER_GAMMA = 0.5772156649015329


def _clean_equity(equity: pd.Series) -> pd.Series:
    if equity is None or len(equity) == 0:
        return pd.Series(dtype=float)
    values = pd.Series(pd.to_numeric(equity, errors="coerce"), index=equity.index).dropna()
    if not isinstance(values.index, pd.DatetimeIndex):
        values.index = pd.to_datetime(values.index, utc=True)
    elif values.index.tz is None:
        values.index = values.index.tz_localize("UTC")
    else:
        values.index = values.index.tz_convert("UTC")
    return values.sort_index()


def daily_equity(equity: pd.Series) -> pd.Series:
    values = _clean_equity(equity)
    return values.resample("1D").last().dropna() if len(values) else values


def daily_returns(equity: pd.Series) -> pd.Series:
    values = daily_equity(equity)
    return values.pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan).dropna()


def equity_drawdown(equity: pd.Series) -> pd.Series:
    values = _clean_equity(equity)
    if values.empty:
        return pd.Series(dtype=float)
    peak = values.cummax()
    return (values / peak.replace(0, np.nan) - 1).replace([np.inf, -np.inf], np.nan).fillna(0)


def max_drawdown(equity: pd.Series) -> float | None:
    """Return maximum drawdown as a positive fraction of peak equity."""
    drawdown = equity_drawdown(equity)
    return float(-drawdown.min()) if len(drawdown) else None


def _round_trip_pnl(trades: pd.DataFrame | None) -> pd.Series:
    if trades is None or trades.empty or "pnl" not in trades:
        return pd.Series(dtype=float)
    frame = trades.copy()
    frame["pnl"] = pd.to_numeric(frame["pnl"], errors="coerce")
    if "round_trip_id" in frame:
        ids = frame["round_trip_id"].replace("", np.nan).dropna().unique()
        if len(ids):
            return frame[frame.round_trip_id.isin(ids)].groupby("round_trip_id").pnl.sum().dropna()
    if "is_opening" in frame:
        frame = frame[~frame.is_opening.astype(bool)]
    return frame.pnl.dropna()


def performance_summary(equity: pd.Series, trades: pd.DataFrame | None = None,
                        costs: float | None = None, turnover: float | None = None) -> dict:
    values = _clean_equity(equity)
    empty = {k: None for k in (
        "net_pnl", "return_pct", "annualized_sharpe", "annualized_sortino", "max_drawdown_pct",
        "calmar", "cvar_95_daily", "profit_factor", "expectancy_per_round_trip", "win_rate_pct",
        "round_trips", "costs", "turnover", "cost_to_gross_pnl")}
    if values.empty:
        return empty
    returns = daily_returns(values)
    start, end = float(values.iloc[0]), float(values.iloc[-1])
    result = dict(empty)
    result.update({"net_pnl": end - start, "return_pct": (end / start - 1) * 100 if start else None,
                   "costs": costs, "turnover": turnover})
    if len(returns) >= 2:
        std = float(returns.std(ddof=1))
        mean = float(returns.mean())
        if std > 0 and isfinite(std):
            result["annualized_sharpe"] = mean / std * sqrt(TRADING_DAYS)
        downside = float(np.sqrt(np.mean(np.minimum(returns.to_numpy(), 0.0) ** 2)))
        if downside > 0:
            result["annualized_sortino"] = mean / downside * sqrt(TRADING_DAYS)
        var = float(returns.quantile(.05))
        tail = returns[returns <= var]
        result["cvar_95_daily"] = float(tail.mean()) if len(tail) else None
    drawdown = max_drawdown(values)
    result["max_drawdown_pct"] = drawdown * 100 if drawdown is not None else None
    days = max((values.index[-1] - values.index[0]).total_seconds() / 86400, 1 / 24)
    if start > 0 and end > 0 and drawdown and drawdown > 0:
        cagr = (end / start) ** (365 / days) - 1
        result["calmar"] = cagr / drawdown
    pnl = _round_trip_pnl(trades)
    if len(pnl):
        gains, losses = pnl[pnl > 0], pnl[pnl < 0]
        result["round_trips"] = int(len(pnl))
        result["win_rate_pct"] = float((pnl > 0).mean() * 100)
        result["expectancy_per_round_trip"] = float(pnl.mean())
        result["profit_factor"] = float(gains.sum() / -losses.sum()) if len(gains) and len(losses) else None
    gross = None
    if trades is not None and not trades.empty and "gross_pnl" in trades:
        gross = float(pd.to_numeric(trades.gross_pnl, errors="coerce").sum())
    if costs is not None and gross is not None and gross != 0:
        result["cost_to_gross_pnl"] = costs / abs(gross)
    return result


def moving_block_bootstrap_ci(values: Iterable[float] | pd.Series, block: int = 5,
                              n_boot: int = 1000, seed: int = 42,
                              confidence: float = .95) -> dict:
    """Moving-block bootstrap CI for the mean of daily returns or daily PnL."""
    array = pd.to_numeric(pd.Series(list(values)), errors="coerce").dropna().to_numpy(float)
    if block <= 0 or n_boot <= 0 or not 0 < confidence < 1:
        raise ValueError("Invalid bootstrap configuration")
    answer = {"mean": None, "lower": None, "upper": None, "samples": int(len(array)),
              "block": block, "n_boot": n_boot, "confidence": confidence}
    if len(array) < max(2, 2 * block):
        return answer
    answer["mean"] = float(array.mean())
    rng = np.random.default_rng(seed)
    blocks_needed = int(np.ceil(len(array) / block))
    statistics = []
    for _ in range(n_boot):
        starts = rng.integers(0, len(array) - block + 1, size=blocks_needed)
        sample = np.concatenate([array[s:s + block] for s in starts])[:len(array)]
        statistics.append(float(sample.mean()))
    alpha = (1 - confidence) / 2
    answer["lower"], answer["upper"] = map(float, np.quantile(statistics, [alpha, 1 - alpha]))
    return answer


def _sharpe_moments(returns: Iterable[float]) -> tuple[float, float, float, int] | None:
    array = pd.to_numeric(pd.Series(list(returns)), errors="coerce").dropna().to_numpy(float)
    if len(array) < 3:
        return None
    std = array.std(ddof=1)
    if not isfinite(std) or std <= 0:
        return None
    sr = float(array.mean() / std)
    skew = float(pd.Series(array).skew())
    # Pearson kurtosis (normal=3), as required by the PSR denominator.
    kurtosis = float(pd.Series(array).kurt() + 3)
    if not all(map(isfinite, (sr, skew, kurtosis))):
        return None
    return sr, skew, kurtosis, len(array)


def probabilistic_sharpe_ratio(returns: Iterable[float], benchmark_sharpe: float = 0.0) -> float | None:
    """PSR using non-annualized returns and a same-frequency benchmark Sharpe."""
    moments = _sharpe_moments(returns)
    if moments is None:
        return None
    sr, skew, kurtosis, n = moments
    variance_term = 1 - skew * sr + (kurtosis - 1) * sr * sr / 4
    if variance_term <= 0:
        return None
    z = (sr - benchmark_sharpe) * sqrt(n - 1) / sqrt(variance_term)
    return float(NormalDist().cdf(z)) if isfinite(z) else None


def deflated_sharpe_ratio(returns: Iterable[float], trial_sharpes: Iterable[float] | None = None,
                          n_trials: int | None = None) -> float | None:
    """Deflated Sharpe ratio using the observed variance of independent trials.

    If multiple trials are claimed but their Sharpe estimates are not supplied, no
    variance is invented and the function returns None. With one trial this is PSR.
    """
    if trial_sharpes is None:
        if n_trials in (None, 1):
            return probabilistic_sharpe_ratio(returns)
        return None
    trials = np.asarray(list(trial_sharpes), dtype=float)
    trials = trials[np.isfinite(trials)]
    if len(trials) < 2:
        return probabilistic_sharpe_ratio(returns)
    trial_variance = float(trials.var(ddof=1))
    if trial_variance < 0 or not isfinite(trial_variance):
        return None
    normal = NormalDist()
    count = len(trials)
    expected_max = sqrt(trial_variance) * (
        (1 - EULER_GAMMA) * normal.inv_cdf(1 - 1 / count)
        + EULER_GAMMA * normal.inv_cdf(1 - 1 / (count * np.e))
    )
    return probabilistic_sharpe_ratio(returns, benchmark_sharpe=expected_max)
