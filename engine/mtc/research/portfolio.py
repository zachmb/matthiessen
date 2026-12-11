"""Small helpers for judging a daily return series: Newey-West t-stat, drawdown, yearly table.

Standard library only. Inputs are per-day simple returns (0.01 = 1%) unless stated otherwise.
"""
from __future__ import annotations

import math
import statistics


def newey_west_se(xs, lags: int) -> float:
    """Standard error of the mean of `xs`, robust to autocorrelation up to `lags` (Bartlett
    weights, Newey & West 1987). Overlapping holding periods make daily portfolio returns
    autocorrelated, so the plain standard error is too small; use lags ~ the holding period."""
    xs = [float(x) for x in xs]
    n = len(xs)
    if n < 2:
        return 0.0
    m = statistics.fmean(xs)
    d = [x - m for x in xs]
    lags = max(0, min(int(lags), n - 1))
    var = sum(v * v for v in d) / n
    for l in range(1, lags + 1):
        gamma = sum(d[i] * d[i - l] for i in range(l, n)) / n
        var += 2.0 * (1.0 - l / (lags + 1.0)) * gamma
    return math.sqrt(var / n) if var > 0 else 0.0


def newey_west_tstat(xs, lags: int) -> float:
    """t-statistic for mean(xs) != 0 with Newey-West standard errors (0 if undefined)."""
    xs = [float(x) for x in xs]
    if len(xs) < 2:
        return 0.0
    se = newey_west_se(xs, lags)
    return statistics.fmean(xs) / se if se > 0 else 0.0


def equity_curve(returns) -> list[float]:
    """Growth of 1 unit, compounding daily."""
    out, eq = [], 1.0
    for r in returns:
        eq *= 1.0 + r
        out.append(eq)
    return out


def max_drawdown(returns) -> float:
    """Largest peak-to-trough fall of the compounded curve, as a positive fraction (0.2 = -20%)."""
    peak, eq, worst = 1.0, 1.0, 0.0
    for r in returns:
        eq *= 1.0 + r
        peak = max(peak, eq)
        if peak > 0:
            worst = max(worst, 1.0 - eq / peak)
    return worst


def perf_stats(returns, lags: int = 0, periods: int = 252) -> dict:
    """Annualized return (arithmetic: mean x periods), volatility, Sharpe, Newey-West t-stat of
    the mean, and max drawdown."""
    xs = [float(x) for x in returns]
    n = len(xs)
    if n == 0:
        return {"days": 0, "ann_return": 0.0, "ann_vol": 0.0, "sharpe": 0.0, "nw_t": 0.0,
                "nw_lags": int(lags), "max_drawdown": 0.0, "total_return": 0.0}
    m = statistics.fmean(xs)
    sd = statistics.stdev(xs) if n > 1 else 0.0
    curve = equity_curve(xs)
    return {
        "days": n,
        "ann_return": m * periods,
        "ann_vol": sd * math.sqrt(periods),
        "sharpe": m / sd * math.sqrt(periods) if sd > 0 else 0.0,
        "nw_t": newey_west_tstat(xs, lags),
        "nw_lags": int(lags),
        "max_drawdown": max_drawdown(xs),
        "total_return": curve[-1] - 1.0,
    }


def yearly_table(dates, returns, periods: int = 252, **extras) -> list[dict]:
    """One row per calendar year: days, annualized return, vol, Sharpe, compounded return for the
    year, plus the yearly average of every series passed in `extras` (e.g. names held).
    A strategy that worked in 2012 and not since shows up here."""
    by_year: dict[int, list[int]] = {}
    for i, d in enumerate(dates):
        by_year.setdefault(d.year, []).append(i)
    rows = []
    for year in sorted(by_year):
        idx = by_year[year]
        xs = [float(returns[i]) for i in idx]
        m = statistics.fmean(xs)
        sd = statistics.stdev(xs) if len(xs) > 1 else 0.0
        row = {"year": year, "days": len(xs), "ann_return": m * periods, "ann_vol": sd * math.sqrt(periods),
               "sharpe": m / sd * math.sqrt(periods) if sd > 0 else 0.0,
               "total_return": equity_curve(xs)[-1] - 1.0}
        for k, series in extras.items():
            row[k] = statistics.fmean(float(series[i]) for i in idx)
        rows.append(row)
    return rows
