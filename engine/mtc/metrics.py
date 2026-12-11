"""Performance numbers from a strategy's daily equity curve."""
from __future__ import annotations

import math
import statistics


def summarize(curve: list[tuple[str, float]], n_fills: int = 0) -> dict:
    eq = [e for _, e in curve]
    daily = [b - a for a, b in zip([0.0] + eq[:-1], eq)]
    peak, mdd = 0.0, 0.0
    for e in eq:
        peak = max(peak, e)
        mdd = max(mdd, peak - e)
    sd = statistics.pstdev(daily) if len(daily) > 1 else 0.0
    sharpe = (statistics.fmean(daily) / sd * math.sqrt(252)) if sd > 0 else 0.0
    return {
        "days": len(eq),
        "pnl": eq[-1] if eq else 0.0,
        "sharpe": sharpe,
        "max_drawdown": mdd,
        "worst_day": min(daily) if daily else 0.0,
        "best_day": max(daily) if daily else 0.0,
        "up_days_pct": 100 * sum(d > 0 for d in daily) / len(daily) if daily else 0.0,
        "fills": n_fills,
    }


def sharpe_standard_error(sharpe: float, days: int) -> float:
    """Approximate standard error of an annualized Sharpe ratio (Lo, 2002, iid case)."""
    if days < 2:
        return float("inf")
    years = days / 252
    return math.sqrt((1 + 0.5 * sharpe ** 2) / years)


def fmt(m: dict) -> str:
    return (f"P&L ${m['pnl']:,.2f} | Sharpe {m['sharpe']:.2f} | max drawdown ${m['max_drawdown']:,.2f} | "
            f"worst day ${m['worst_day']:,.2f} | {m['days']} days | {m['fills']} fills")
