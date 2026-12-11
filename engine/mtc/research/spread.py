"""Bid-ask spread and trading-cost estimates from daily bars.

We have no quote data, so the spread is inferred from daily high, low and close:

- Corwin and Schultz (2012): a day's high is usually a buy and its low a sell, so the high-low
  range holds the spread plus volatility. Volatility grows with the length of the period and the
  spread does not, so comparing two one-day ranges with one two-day range separates them.
- Abdi and Ranaldo (2017): the close bounces between bid and ask around the mid-range, so the
  covariance of (close - today's mid-range) and (close - tomorrow's mid-range) gives the spread.

Both are noisy for one stock on one day and only useful as averages over weeks. Both are biased
upward for very liquid stocks, where the true spread (about a basis point) is far smaller than
the estimation noise that the "negative values become zero" rule leaves behind.

Spreads here are proportional: 0.01 means the full bid-ask spread is 1% of the price. A trade
pays half of it. An estimate dated d uses bars up to and including d, so lag it one day before
using it in a backtest decision.
"""
from __future__ import annotations

import math
from datetime import date

from ..types import Bar

_K = 3 - 2 * math.sqrt(2)


def corwin_schultz(bars: list[Bar], overnight_adjust: bool = True,
                   keep_negative: bool = False) -> list[tuple[date, float]]:
    """Two-day Corwin-Schultz spread for every pair of consecutive bars, dated at the second bar.
    Negative estimates are set to 0, as in the paper, unless keep_negative is set.

        beta  = ln(H1/L1)^2 + ln(H2/L2)^2
        gamma = ln(max(H1,H2) / min(L1,L2))^2
        alpha = (sqrt(2 beta) - sqrt(beta)) / (3 - 2 sqrt 2) - sqrt(gamma / (3 - 2 sqrt 2))
        S     = 2 (e^alpha - 1) / (1 + e^alpha)

    overnight_adjust applies the paper's correction for overnight moves: if the second day's
    range sits entirely above (below) the first day's close, it is shifted down (up) to touch it.
    """
    out = []
    for a, b in zip(bars, bars[1:]):
        h1, l1, h2, l2 = a.high, a.low, b.high, b.low
        if min(h1, l1, h2, l2) <= 0:
            continue
        if overnight_adjust:
            if l2 > a.close:
                h2, l2 = h2 - (l2 - a.close), a.close
            elif h2 < a.close:
                h2, l2 = a.close, l2 + (a.close - h2)
        beta = math.log(h1 / l1) ** 2 + math.log(h2 / l2) ** 2
        gamma = math.log(max(h1, h2) / min(l1, l2)) ** 2
        alpha = (math.sqrt(2 * beta) - math.sqrt(beta)) / _K - math.sqrt(gamma / _K)
        spread = 2 * (math.exp(alpha) - 1) / (1 + math.exp(alpha))
        out.append((b.ts.date(), spread if keep_negative else max(0.0, spread)))
    return out


def abdi_ranaldo_terms(bars: list[Bar]) -> list[tuple[date, float]]:
    """4 (c1 - eta1)(c1 - eta2) for consecutive bars, dated at the second bar, where c is the log
    close and eta the average of the log high and log low. Its mean is the squared spread."""
    out = []
    for a, b in zip(bars, bars[1:]):
        if min(a.high, a.low, a.close, b.high, b.low) <= 0:
            continue
        c = math.log(a.close)
        eta1 = (math.log(a.high) + math.log(a.low)) / 2
        eta2 = (math.log(b.high) + math.log(b.low)) / 2
        out.append((b.ts.date(), 4 * (c - eta1) * (c - eta2)))
    return out


def _rolling_mean(series: list[tuple[date, float]], window: int, min_periods: int) -> list[tuple[date, float]]:
    out, total = [], 0.0
    for i, (d, x) in enumerate(series):
        total += x
        if i >= window:
            total -= series[i - window][1]
        n = min(i + 1, window)
        if n >= min_periods:
            out.append((d, total / n))
    return out


def _min_periods(window: int, min_periods: int | None) -> int:
    return max(1, window // 2) if min_periods is None else max(1, min_periods)


def corwin_schultz_spread(bars: list[Bar], window: int = 21, min_periods: int | None = None,
                          overnight_adjust: bool = True, keep_negative: bool = False) -> list[tuple[date, float]]:
    """Rolling average of the two-day Corwin-Schultz estimates over `window` days.

    With keep_negative, negative two-day values stay in the average and only the average is
    floored at 0. That removes most of the upward bias for liquid stocks, at the price of more
    zeros; the paper's default (each negative value becomes 0) is what you get otherwise."""
    means = _rolling_mean(corwin_schultz(bars, overnight_adjust, keep_negative), window,
                          _min_periods(window, min_periods))
    return [(d, max(0.0, m)) for d, m in means]


def abdi_ranaldo_spread(bars: list[Bar], window: int = 21, min_periods: int | None = None) -> list[tuple[date, float]]:
    """Abdi-Ranaldo spread over a rolling window: sqrt(max(mean of the terms, 0))."""
    means = _rolling_mean(abdi_ranaldo_terms(bars), window, _min_periods(window, min_periods))
    return [(d, math.sqrt(max(m, 0.0))) for d, m in means]


def estimate_half_spread_bps(bars: list[Bar], window: int = 21, method: str = "cs",
                             min_periods: int | None = None) -> list[tuple[date, float]]:
    """Estimated half spread in basis points for each date, from one symbol's daily bars in time
    order. method: "cs" (Corwin-Schultz, the default), "cs-neg" (Corwin-Schultz keeping negative
    two-day values in the average) or "ar" (Abdi-Ranaldo). The first dates
    are missing until half a window of bars is available (or `min_periods`)."""
    if method == "cs":
        series = corwin_schultz_spread(bars, window, min_periods)
    elif method == "cs-neg":
        series = corwin_schultz_spread(bars, window, min_periods, keep_negative=True)
    elif method == "ar":
        series = abdi_ranaldo_spread(bars, window, min_periods)
    else:
        raise ValueError(f"unknown spread method {method!r}: use 'cs', 'cs-neg' or 'ar'")
    return [(d, s / 2 * 1e4) for d, s in series]


def cost_bps(price: float, dollar_adv: float, half_spread_bps: float, trade_dollars: float,
             impact_coef: float = 0.8, daily_vol: float = 0.02) -> float:
    """One-way cost of a trade in basis points: half the spread plus square-root market impact.

        cost = half_spread + impact_coef * daily_vol * sqrt(trade_dollars / dollar_adv)

    daily_vol is the stock's daily return volatility as a fraction (0.02 = 2%). dollar_adv is its
    average daily dollar volume. The half spread is never taken below half a cent per share, the
    smallest a quoted spread can be for a stock priced above $1.
    """
    if price <= 0 or dollar_adv <= 0:
        return float("inf")
    half = max(half_spread_bps, 0.005 / price * 1e4)
    return half + impact_coef * daily_vol * math.sqrt(abs(trade_dollars) / dollar_adv) * 1e4
