"""Leaderboard maths: return, daily Sharpe, drawdown, PSR, and the skill ranking.

Ranking by raw return rewards whoever took the most risk and got lucky. The ranking here is by
Sharpe ratio (return per unit of risk taken), and only for accounts that actually traded.
"""
from __future__ import annotations

from mtc.research import stats as mstats

PERIODS = 252


def daily_returns(start: float, equities: list[float]) -> list[float]:
    out, prev = [], start
    for e in equities:
        out.append(e / prev - 1 if prev > 0 else 0.0)
        prev = e
    return out


def max_drawdown(start: float, equities: list[float]) -> float:
    """Largest peak-to-trough fall in equity, as a positive fraction of the peak."""
    peak, worst = start, 0.0
    for e in equities:
        peak = max(peak, e)
        if peak > 0:
            worst = max(worst, 1 - e / peak)
    return worst


def metrics(start: float, equities: list[float]) -> dict:
    """Stats for one account from its end-of-day equity series."""
    rets = daily_returns(start, equities)
    final = equities[-1] if equities else start
    psr = None
    if len(rets) >= 3:
        try:
            psr = mstats.psr(rets, benchmark=0.0, periods=PERIODS)
        except ValueError:      # no variance: never traded
            psr = None
    return {
        "equity": final,
        "ret": final / start - 1,
        "sharpe": mstats.sharpe(rets, periods=PERIODS),
        "max_drawdown": max_drawdown(start, equities),
        "psr": psr,
        "days": len(rets),
    }


def rank(rows: list[dict], min_trades: int, min_active_days: int) -> list[dict]:
    """Order the board. Each row needs sharpe, psr, ret, trades, active_days, staff.

    Qualified rows (enough trades, enough days holding a position, not staff) are ranked by
    Sharpe, then PSR, then return. The rest follow, unranked, with the reason in `note`.
    """
    ranked, rest = [], []
    for r in rows:
        r = dict(r)
        if r.get("staff"):
            r["note"] = "staff"
        elif r["trades"] < min_trades:
            r["note"] = f"needs {min_trades} trades"
        elif r["active_days"] < min_active_days:
            r["note"] = f"needs {min_active_days} days in the market"
        else:
            r["note"] = ""
        r["qualified"] = r["note"] == ""
        (ranked if r["qualified"] else rest).append(r)
    ranked.sort(key=lambda r: (-r["sharpe"], -(r["psr"] or 0.0), -r["ret"], r["name"]))
    rest.sort(key=lambda r: (-r["ret"], r["name"]))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    for r in rest:
        r["rank"] = None
    return ranked + rest
