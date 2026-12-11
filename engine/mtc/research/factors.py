"""Cross-sectional factor tests on daily prices: "rank every stock by X, buy the top, short the
bottom, rebalance every k days". Research only; needs numpy (pip install -e '.[research]').

Timing, which is where most backtests cheat:
  - the factor for day d uses prices through the CLOSE of d,
  - the universe for day d uses liquidity through d-1,
  - positions are entered at the OPEN of d+1 and held to the open of d+1+k.
So nothing a strategy couldn't have known is used, and the overnight gap after the signal is
paid, not captured.

Survivorship: price files only exist for stocks listed today, so dead companies are missing.
That flatters long books (the losers that went to zero aren't there) and hurts short books.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np

BENCHMARKS = {"SPY", "IWM", "QQQ", "MDY", "IJR", "DIA", "VTI"}


@dataclass
class Panel:
    dates: np.ndarray            # (T,) datetime64[D]
    symbols: list[str]           # (N,)
    O: np.ndarray                # (T, N) float, nan where the stock didn't trade
    H: np.ndarray
    L: np.ndarray
    C: np.ndarray
    V: np.ndarray
    RC: np.ndarray | None = None  # as-traded (unadjusted) close, when prices/raw/ exists
    RV: np.ndarray | None = None  # as-traded volume

    def col(self, sym: str) -> int:
        return self.symbols.index(sym)


def load_panel(prices_dir: str | Path, symbols: list[str] | None = None, start: str | None = None,
               end: str | None = None, cache: bool = True) -> Panel:
    """Read SYMBOL.csv files into aligned (T, N) arrays on the union of trading dates.
    Caches the result as prices_dir/.panel.npz (rebuilt when any CSV is newer)."""
    d = Path(prices_dir)
    files = sorted(d.glob("*.csv"))
    if symbols is not None:
        want = set(symbols)
        files = [f for f in files if f.stem in want]
    npz = d / ".panel.npz"
    raw_dir = d / "raw"
    if cache and symbols is None and npz.exists() and all(f.stat().st_mtime <= npz.stat().st_mtime for f in files):
        z = np.load(npz, allow_pickle=False)
        g = lambda k: z[k].astype(np.float64) if k in z else None
        p = Panel(z["dates"], [str(s) for s in z["symbols"]], g("O"), g("H"), g("L"), g("C"), g("V"), g("RC"), g("RV"))
    else:
        series = {f.stem: rows for f in files if (rows := _read_rows(f))}
        all_dates = sorted({r[0][:10] for rows in series.values() for r in rows})
        idx = {s: i for i, s in enumerate(all_dates)}
        syms = sorted(series)
        # stored at float32 precision whether or not it is cached, so cached and fresh loads agree exactly
        arrs = [x.astype(np.float32).astype(np.float64) for x in _fill(series, syms, idx, len(all_dates))]
        raw = None
        if raw_dir.is_dir():
            rs = {s: rows for s in syms if (f := raw_dir / f"{s}.csv").exists() and (rows := _read_rows(f))}
            if rs:
                ra = _fill(rs, syms, idx, len(all_dates))
                raw = (ra[3].astype(np.float32).astype(np.float64), ra[4].astype(np.float32).astype(np.float64))
        p = Panel(np.array(all_dates, dtype="datetime64[D]"), syms, *arrs, *(raw or (None, None)))
        if cache and symbols is None:
            extra = {"RC": p.RC, "RV": p.RV} if p.RC is not None else {}
            # float32 + compression: the full US panel is ~1.2 GB as float64, a few hundred MB here
            f32 = {k: v.astype(np.float32) for k, v in dict(O=p.O, H=p.H, L=p.L, C=p.C, V=p.V, **extra).items()}
            tmp = npz.with_suffix(".tmp.npz")
            try:
                np.savez_compressed(tmp, dates=p.dates, symbols=np.array(syms), **f32)
                tmp.replace(npz)
            except OSError:
                tmp.unlink(missing_ok=True)                      # e.g. disk full: just skip the cache
    if start or end:
        m = np.ones(len(p.dates), bool)
        if start:
            m &= p.dates >= np.datetime64(start)
        if end:
            m &= p.dates <= np.datetime64(end)
        p = Panel(p.dates[m], p.symbols, p.O[m], p.H[m], p.L[m], p.C[m], p.V[m],
                  p.RC[m] if p.RC is not None else None, p.RV[m] if p.RV is not None else None)
    return p


def _read_rows(f: Path) -> list:
    with f.open() as fh:
        return list(csv.reader(fh))[1:]


def _fill(series: dict, syms: list[str], idx: dict, T: int) -> list[np.ndarray]:
    arrs = [np.full((T, len(syms)), np.nan) for _ in range(5)]
    for j, s in enumerate(syms):
        rows = [r for r in series.get(s, []) if r[0][:10] in idx]
        if not rows:
            continue
        ti = np.fromiter((idx[r[0][:10]] for r in rows), dtype=np.int64, count=len(rows))
        vals = np.array([[float(x) if x else np.nan for x in r[1:6]] for r in rows])
        for k in range(5):
            arrs[k][ti, j] = vals[:, k]
    return arrs


# ---- rolling helpers (all causal: value at t uses rows <= t) -----------------------------------

def shift(a: np.ndarray, n: int) -> np.ndarray:
    """a shifted down n rows (value at t = a[t-n]); nan-filled."""
    out = np.full_like(a, np.nan)
    if n > 0:
        out[n:] = a[:-n]
    elif n < 0:
        out[:n] = a[-n:]
    else:
        out[:] = a
    return out


def rolling(a: np.ndarray, w: int, fn: str, min_periods: int | None = None) -> np.ndarray:
    """Rolling nan-aware statistic over the last w rows including t. fn: mean|std|median|max|min|sum."""
    from numpy.lib.stride_tricks import sliding_window_view
    min_periods = min_periods or w
    out = np.full_like(a, np.nan)
    if len(a) < w:
        return out
    f = {"mean": np.nanmean, "std": np.nanstd, "median": np.nanmedian, "max": np.nanmax,
         "min": np.nanmin, "sum": np.nansum}[fn]
    import warnings
    # columns in chunks so the (T, chunk, w) temporaries stay a few hundred MB
    step = max(1, int(3e7 // max(1, len(a) * w)))
    for j in range(0, a.shape[1], step):
        win = sliding_window_view(a[:, j:j + step], w, axis=0)  # (T-w+1, chunk, w)
        with np.errstate(all="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            val = f(win, axis=-1)
        cnt = np.sum(~np.isnan(win), axis=-1)
        val[cnt < min_periods] = np.nan
        out[w - 1:, j:j + step] = val
    return out


def returns(p: Panel) -> np.ndarray:
    with np.errstate(all="ignore"):
        return p.C / shift(p.C, 1) - 1


# ---- factors: score at the close of day t; higher = buy ----------------------------------------

def _f_rev(n):
    def f(p):
        with np.errstate(all="ignore"):
            return -(p.C / shift(p.C, n) - 1)
    f.__doc__ = f"short-term reversal: minus the last {n}-day return"
    return f


def f_mom_12_1(p):
    """momentum: return from 12 months ago to 1 month ago"""
    with np.errstate(all="ignore"):
        return shift(p.C, 21) / shift(p.C, 252) - 1


def f_lowvol(p):
    """low volatility: minus 60-day daily return std"""
    return -rolling(returns(p), 60, "std", 40)


def f_max(p):
    """lottery/MAX effect: minus the biggest daily return in the last 21 days"""
    return -rolling(returns(p), 21, "max", 15)


def f_overnight_rev(p):
    """minus last 5 days' summed overnight (close->open) returns"""
    with np.errstate(all="ignore"):
        on = p.O / shift(p.C, 1) - 1
    return -rolling(on, 5, "sum", 4)


def f_intraday_mom(p):
    """last 5 days' summed intraday (open->close) returns"""
    with np.errstate(all="ignore"):
        intra = p.C / p.O - 1
    return rolling(intra, 5, "sum", 4)


def f_intraday_rev(p):
    """minus last 5 days' summed intraday (open->close) returns: fade the intraday movers"""
    return -f_intraday_mom(p)


def f_52w_high(p):
    """closeness to the 52-week high (George & Hwang)"""
    with np.errstate(all="ignore"):
        return p.C / rolling(p.H, 252, "max", 200)


def f_volume_shock(p):
    """minus abnormal volume: 5-day mean volume vs the prior 60 days (high attention -> lower returns)"""
    with np.errstate(all="ignore"):
        return -(np.log(rolling(p.V, 5, "mean", 4) + 1) - np.log(shift(rolling(p.V, 60, "mean", 40), 5) + 1))


FACTORS = {"rev_1": _f_rev(1), "rev_5": _f_rev(5), "rev_21": _f_rev(21), "mom_12_1": f_mom_12_1,
           "lowvol": f_lowvol, "max": f_max, "overnight_rev": f_overnight_rev,
           "intraday_mom": f_intraday_mom, "intraday_rev": f_intraday_rev, "high_52w": f_52w_high, "volume_shock": f_volume_shock}


# ---- universe and costs -----------------------------------------------------------------------

def liquidity(p: Panel, w: int = 20) -> tuple[np.ndarray, np.ndarray]:
    """(median dollar volume, median price) over the w days ending YESTERDAY. Uses as-traded
    prices when available: a $5 filter on dividend-adjusted history would be lookahead."""
    c = p.RC if p.RC is not None else p.C
    v = p.RV if p.RV is not None else p.V
    return shift(rolling(c * v, w, "median", w // 2), 1), shift(rolling(c, w, "median", w // 2), 1)


def universe_mask(p: Panel, min_price: float = 5.0, min_dv: float = 1e6, rank_lo: int | None = None,
                  rank_hi: int | None = None, min_history: int = 260, universe_file: str | None = None,
                  exclude: set[str] = BENCHMARKS) -> np.ndarray:
    """(T, N) bool: which stocks are tradeable each day, decided with data through the day before.
    rank_lo/rank_hi select a band by dollar-volume rank (1 = most liquid) as a size proxy."""
    if universe_file:
        m = np.zeros(p.C.shape, bool)
        di = {str(d): i for i, d in enumerate(p.dates)}
        si = {s: j for j, s in enumerate(p.symbols)}
        with open(universe_file) as fh:
            for r in csv.DictReader(fh):
                i, j = di.get(r["date"][:10]), si.get(r["symbol"])
                if i is not None and j is not None:
                    m[i, j] = True
        return m & ~np.isnan(p.O)
    dv, px = liquidity(p)
    hist = shift(np.cumsum(~np.isnan(p.C), axis=0).astype(float), 1)
    with np.errstate(invalid="ignore"):
        m = (px >= min_price) & (dv >= min_dv) & (hist >= min_history) & ~np.isnan(p.O)
    for j, s in enumerate(p.symbols):
        if s in exclude:
            m[:, j] = False
    if rank_lo or rank_hi:
        d = np.where(m, dv, -np.inf)
        rank = (-d).argsort(axis=1).argsort(axis=1) + 1
        m &= (rank >= (rank_lo or 1)) & (rank <= (rank_hi or 10 ** 9))
    return m


def half_spread_bps(p: Panel, window: int = 21) -> np.ndarray:
    """Corwin-Schultz (2012) two-day high-low spread estimate, rolling mean over `window` days,
    as a HALF spread in bps, lagged a day. Negative daily estimates are kept inside the average
    and only the average is floored at 0: zeroing each day first biases liquid stocks far upward
    (it reads ~35 bps for megacaps whose true half spread is ~1 bp)."""
    with np.errstate(all="ignore"):
        lh = np.log(p.H / p.L)
        beta = lh ** 2 + shift(lh, 1) ** 2
        h2, l2 = np.fmax(p.H, shift(p.H, 1)), np.fmin(p.L, shift(p.L, 1))
        gamma = np.log(h2 / l2) ** 2
        k = 3 - 2 * math.sqrt(2)
        alpha = (np.sqrt(2 * beta) - np.sqrt(beta)) / k - np.sqrt(gamma / k)
        s = 2 * (np.exp(alpha) - 1) / (1 + np.exp(alpha))
        avg = rolling(s, window, "mean", window // 2)
    return shift(np.where(avg < 0, 0.0, avg), 1) * 1e4 / 2


# ---- the test ---------------------------------------------------------------------------------

@dataclass
class FactorResult:
    factor: str
    hold: int
    quantiles: int
    periods: list                       # rebalance dates
    q_returns: np.ndarray               # (P, Q) gross equal-weight return per quantile per period
    ls_gross: np.ndarray                # (P,) top minus bottom
    ls_net: np.ndarray
    long_net: np.ndarray                # top quantile minus its costs, minus the equal-weight universe
    ic: np.ndarray                      # (P,) Spearman rank IC
    names: np.ndarray                   # (P,) names per leg
    turnover: np.ndarray                # (P,) one-way turnover of the L/S book (0..2)
    cost_bps: np.ndarray                # (P,) average cost charged per traded dollar
    stats: dict = field(default_factory=dict)


def _rank(a: np.ndarray) -> np.ndarray:
    r = np.full(a.shape, np.nan)
    ok = ~np.isnan(a)
    r[ok] = a[ok].argsort().argsort()
    return r


def factor_test(p: Panel, score: np.ndarray, mask: np.ndarray, hold: int = 5, quantiles: int = 5,
                cost: str | float = "cs", impact_dollars: float = 0.0, min_names: int = 20,
                name: str = "factor", offset: int = 0, buffer: int = 0) -> FactorResult:
    """Rebalance every `hold` days. cost: flat bps per side, or "cs" for the per-stock
    Corwin-Schultz half spread (capped at 300 bps). buffer > 0 keeps a held name until it falls
    more than `buffer` quantiles from its entry quantile (enter in the top quantile, exit only below
    it by `buffer`), which cuts turnover a lot for fast signals. impact_dollars > 0 adds square-root impact
    for that position size: 0.8 * daily vol * sqrt(dollars / ADV)."""
    T, N = p.C.shape
    hs = half_spread_bps(p) if cost == "cs" else None
    if impact_dollars:
        dv, _ = liquidity(p)
        vol = shift(rolling(returns(p), 60, "std", 40), 1)
    periods, qret, ls, lsn, lon, ics, names, tos, cbs = [], [], [], [], [], [], [], [], []
    prev_w = np.zeros(N)
    for t in range(offset + 1, T - hold - 1, hold):
        d = t                                                    # signal day (close of d)
        entry, exit_ = d + 1, d + 1 + hold                       # open-to-open
        ok = mask[d] & ~np.isnan(score[d]) & ~np.isnan(p.O[entry])
        if ok.sum() < quantiles * min_names:
            continue
        # held through to exit; if a stock stops trading, use its last close
        po = p.O[exit_].copy()
        last_c = p.C[entry:exit_ + 1]
        fill = np.where(np.isnan(po), _last_valid_cols(last_c), po)
        with np.errstate(all="ignore"):
            r = fill / p.O[entry] - 1
        ok &= ~np.isnan(r)
        s = score[d][ok]
        cut = np.quantile(s, np.linspace(0, 1, quantiles + 1))
        qi = np.clip(np.searchsorted(cut, s, side="right") - 1, 0, quantiles - 1)
        rr = r[ok]
        qr = np.array([rr[qi == q].mean() if (qi == q).any() else np.nan for q in range(quantiles)])
        idx = np.flatnonzero(ok)
        top, bot = idx[qi == quantiles - 1], idx[qi == 0]
        if buffer:
            held_l = np.flatnonzero(prev_w > 0)
            held_s = np.flatnonzero(prev_w < 0)
            q_of = np.full(N, -1)
            q_of[idx] = qi
            top = np.union1d(top, held_l[q_of[held_l] >= quantiles - 1 - buffer])
            bot = np.union1d(bot, held_s[(q_of[held_s] >= 0) & (q_of[held_s] <= buffer)])
        w = np.zeros(N)
        w[top] = 1 / len(top)
        w[bot] = -1 / len(bot)
        traded = np.abs(w - prev_w)
        if hs is not None:
            c = np.clip(np.nan_to_num(hs[entry], nan=100.0), 2.0, 300.0)   # >= 2 bps per side
        else:
            c = np.full(N, float(cost))
        if impact_dollars:
            with np.errstate(all="ignore"):
                imp = 0.8 * np.nan_to_num(vol[entry], nan=0.03) * np.sqrt(impact_dollars / np.nan_to_num(dv[entry], nan=1e6)) * 1e4
            c = c + np.minimum(imp, 500)
        cost_ret = float((traded * c).sum()) / 1e4
        r_full = np.full(N, np.nan)
        r_full[idx] = rr
        long_r, short_r = float(np.mean(r_full[top])), float(np.mean(r_full[bot]))
        gross = long_r - short_r
        ew = float(rr.mean())
        long_cost = float((np.abs(np.where(w > 0, w, 0) - np.where(prev_w > 0, prev_w, 0)) * c).sum()) / 1e4
        periods.append(p.dates[d])
        qret.append(qr)
        ls.append(gross)
        lsn.append(gross - cost_ret)
        lon.append(long_r - long_cost - ew)
        ics.append(np.corrcoef(_rank(s), _rank(rr))[0, 1])
        names.append(min(len(top), len(bot)))
        tos.append(traded.sum() / 2)
        cbs.append(cost_ret * 1e4 / max(traded.sum(), 1e-9))
        # weights drift with returns until the next rebalance
        drift = w * (1 + np.nan_to_num(r))
        prev_w = drift / max(np.abs(drift).sum() / 2, 1e-9) if np.abs(drift).sum() else drift
    res = FactorResult(name, hold, quantiles, periods, np.array(qret), np.array(ls), np.array(lsn),
                       np.array(lon), np.array(ics), np.array(names), np.array(tos), np.array(cbs))
    res.stats = summarize(res)
    return res


def _last_valid_cols(block: np.ndarray) -> np.ndarray:
    """Last non-nan value in each column of a (rows, N) block (nan if none)."""
    rows = np.arange(block.shape[0])[:, None]
    last = np.where(~np.isnan(block), rows, -1).max(axis=0)
    out = np.full(block.shape[1], np.nan)
    ok = last >= 0
    out[ok] = block[last[ok], np.flatnonzero(ok)]
    return out


def _last_valid(col: np.ndarray) -> float:
    v = col[~np.isnan(col)]
    return float(v[-1]) if len(v) else np.nan


def _ann(x: np.ndarray, per_year: float) -> dict:
    x = x[~np.isnan(x)]
    if len(x) < 3:
        return {"ann_ret": float("nan"), "ann_vol": float("nan"), "sharpe": float("nan"), "t": float("nan"), "n": len(x)}
    m, s = x.mean(), x.std(ddof=1)
    eq = np.cumprod(1 + x)
    dd = float((eq / np.maximum.accumulate(eq) - 1).min())
    return {"ann_ret": float(m * per_year), "ann_vol": float(s * math.sqrt(per_year)),
            "sharpe": float(m / s * math.sqrt(per_year)) if s > 0 else float("nan"),
            "t": float(m / s * math.sqrt(len(x))) if s > 0 else float("nan"), "max_dd": dd, "n": len(x)}


def summarize(r: FactorResult) -> dict:
    py = 252 / r.hold
    years = np.array([int(str(d)[:4]) for d in r.periods]) if r.periods else np.array([])
    by_year = {}
    for y in sorted(set(years.tolist())):
        m = years == y
        by_year[y] = {"ls_net": float(np.nansum(r.ls_net[m])), "long_net_vs_ew": float(np.nansum(r.long_net[m])),
                      "ic": float(np.nanmean(r.ic[m]))}
    ic = r.ic[~np.isnan(r.ic)]
    return {
        "gross": _ann(r.ls_gross, py), "net": _ann(r.ls_net, py), "long_net_vs_ew": _ann(r.long_net, py),
        "quantile_ann": [float(x) for x in np.nanmean(r.q_returns, axis=0) * py] if len(r.q_returns) else [],
        "ic_mean": float(ic.mean()) if len(ic) else float("nan"),
        "ic_t": float(ic.mean() / ic.std(ddof=1) * math.sqrt(len(ic))) if len(ic) > 2 else float("nan"),
        "names": float(np.mean(r.names)) if len(r.names) else 0.0,
        "turnover": float(np.mean(r.turnover)) if len(r.turnover) else 0.0,
        "cost_bps": float(np.nanmean(r.cost_bps)) if len(r.cost_bps) else 0.0,
        "by_year": by_year,
    }


def fmt(r: FactorResult) -> str:
    s = r.stats
    g, n, lo = s["gross"], s["net"], s["long_net_vs_ew"]
    q = "  ".join(f"Q{i + 1} {x:+.1%}" for i, x in enumerate(s["quantile_ann"]))
    lines = [
        f"{r.factor}  hold {r.hold}d  {len(r.periods)} rebalances  ~{s['names']:.0f} names/leg  "
        f"turnover {s['turnover']:.0%}  cost {s['cost_bps']:.0f} bps/side",
        f"  quantiles (ann.): {q}",
        f"  long-short gross: {g['ann_ret']:+.1%}/yr  Sharpe {g['sharpe']:.2f}  t {g['t']:.1f}",
        f"  long-short net:   {n['ann_ret']:+.1%}/yr  Sharpe {n['sharpe']:.2f}  t {n['t']:.1f}  max DD {n.get('max_dd', float('nan')):.0%}",
        f"  long-only net vs equal-weight: {lo['ann_ret']:+.1%}/yr  Sharpe {lo['sharpe']:.2f}  t {lo['t']:.1f}",
        f"  rank IC {s['ic_mean']:+.3f}  (t {s['ic_t']:.1f})",
        "  by year (net L/S, long vs EW): " + "  ".join(
            f"{y} {v['ls_net']:+.0%}/{v['long_net_vs_ew']:+.0%}" for y, v in s["by_year"].items()),
    ]
    return "\n".join(lines)


def iter_bars(p: Panel, symbols: list[str] | None = None, start: str | None = None,
              end: str | None = None):
    """Engine Bars from a panel in (ts, symbol) order, daily bars stamped 16:00 (engine time).
    Streams day by day, so a 2,000-stock, 13-year backtest doesn't load every CSV at once."""
    from datetime import datetime, time as dtime
    from ..types import Bar
    cols = [p.col(s) for s in symbols] if symbols else list(range(len(p.symbols)))
    cols.sort(key=lambda j: p.symbols[j])
    lo = int(np.searchsorted(p.dates, np.datetime64(start))) if start else 0
    hi = int(np.searchsorted(p.dates, np.datetime64(end), side="right")) if end else len(p.dates)
    sub = np.array(cols)
    for i in range(lo, hi):
        ts = datetime.combine(p.dates[i].astype(object), dtime(16, 0))
        o, h, l, c, v = p.O[i, sub], p.H[i, sub], p.L[i, sub], p.C[i, sub], p.V[i, sub]
        ok = ~(np.isnan(o) | np.isnan(c) | np.isnan(h) | np.isnan(l))
        for k in np.flatnonzero(ok):
            yield Bar(p.symbols[sub[k]], ts, float(o[k]), float(h[k]), float(l[k]), float(c[k]),
                      float(0.0 if np.isnan(v[k]) else v[k]))
