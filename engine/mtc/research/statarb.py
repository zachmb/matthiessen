"""PCA residual reversion (Avellaneda & Lee 2010), as pre-registered in docs/EDGE.md
("PCA residual reversion"). Research only; numpy.

    python3 -m mtc.research.statarb                 # the registered run, 2014 to the end of data

Timing: everything decided on day t uses closes through t; trades happen at the OPEN of t+1 and
are held to the open of t+2. The universe for day t was decided with data through t-1.

Each day:
  1. estimation set = universe members with 253 consecutive closes ending t;
  2. PCA of the 252-day correlation matrix, k = eigenvalues above the Marchenko-Pastur edge
     (cap 15, at least 1), eigenportfolio weights v_i / sigma_i          (quantmath.pca_factors);
  3. last 60 returns of every stock regressed on the k eigenportfolio returns, residuals summed
     into X, X fitted to an OU process, centred s-score                   (quantmath.ou_fit);
  4. open/close rules on s; raw +1/-1 vector projected off [1, betas] so the book is dollar- and
     factor-neutral, scaled to $1 long and $1 short;
  5. costs: per-stock half spread + impact on every weight change, borrow on the short side.
"""
from __future__ import annotations

import csv
import gzip
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import quantmath as qm
from .factors import BENCHMARKS, Panel, half_spread_bps, load_panel

SECTOR_ETFS = ("XLB", "XLC", "XLE", "XLF", "XLI", "XLK", "XLP", "XLRE", "XLU", "XLV", "XLY")
NOT_STOCKS = set(BENCHMARKS) | set(SECTOR_ETFS)


# ---- shared helpers (also used by hedging.py) --------------------------------------------------

def universe_daily(p: Panel, universe_file: str | Path, exclude: set[str] = NOT_STOCKS) -> np.ndarray:
    """(T, N) bool membership from a date,symbol file that may be weekly or monthly: a panel date
    uses the latest file date at or before it (same rule as events.Universe). Membership dated d
    was decided with data through d-1."""
    si = {s: j for j, s in enumerate(p.symbols)}
    by_date: dict[str, list[int]] = {}
    opener = gzip.open if str(universe_file).endswith(".gz") else open
    with opener(universe_file, "rt") as fh:
        for r in csv.DictReader(fh):
            j = si.get(r["symbol"].strip())
            if j is not None and r["symbol"].strip() not in exclude:
                by_date.setdefault(r["date"][:10], []).append(j)
    fdates = np.array(sorted(by_date), dtype="datetime64[D]")
    m = np.zeros(p.C.shape, bool)
    if not len(fdates):
        return m
    pos = np.searchsorted(fdates, p.dates, side="right") - 1
    rows = {}
    for i, k in enumerate(pos):
        if k < 0:
            continue
        row = rows.get(k)
        if row is None:
            row = rows[k] = np.zeros(p.C.shape[1], bool)
            row[by_date[str(fdates[k])]] = True
        m[i] = row
    return m


def cost_bps(p: Panel, impact_bps: float = 5.0) -> np.ndarray:
    """(T, N) one-way cost in bps: Corwin-Schultz cs-neg half spread (lagged a day, clipped to
    2..300 bps, 100 when missing) plus impact. Same rule as factors.factor_test."""
    hs = half_spread_bps(p)
    return np.clip(np.nan_to_num(hs, nan=100.0), 2.0, 300.0) + impact_bps


def close_returns(p: Panel) -> np.ndarray:
    """(T, N) close-to-close simple returns; row 0 is nan."""
    r = np.full(p.C.shape, np.nan)
    with np.errstate(all="ignore"):
        r[1:] = p.C[1:] / p.C[:-1] - 1
    return r


def run_length(ok: np.ndarray) -> np.ndarray:
    """(T, N) int: number of consecutive True values ending at each row."""
    out = np.zeros(ok.shape, np.int32)
    run = np.zeros(ok.shape[1], np.int32)
    for t in range(ok.shape[0]):
        run = np.where(ok[t], run + 1, 0)
        out[t] = run
    return out


def estimation_set(t: int, member: np.ndarray, runs: np.ndarray, ret: np.ndarray, window: int = 252):
    """Columns in the day-t estimation set and their (window, n) returns ending at t."""
    idx = np.flatnonzero(member[t] & (runs[t] >= window + 1))
    if len(idx) == 0:
        return idx, np.empty((window, 0))
    Rw = ret[t - window + 1:t + 1, idx]
    ok = np.isfinite(Rw).all(axis=0) & (Rw.std(axis=0) > 0)
    return idx[ok], Rw[:, ok]


def factors_for(Rw: np.ndarray, max_factors: int = 15) -> dict:
    """MP-significant eigenportfolios of a returns window, at least one."""
    pc = qm.pca_factors(Rw, max_factors=max_factors)
    if pc["k"] < 1:
        pc = qm.pca_factors(Rw, k=1, max_factors=max_factors)
    return pc


def ann_stats(x: np.ndarray, lags: int | None = None) -> dict:
    x = np.asarray(x, dtype=float)
    if len(x) < 3:
        return {"days": len(x), "ann_return": 0.0, "ann_vol": 0.0, "sharpe": 0.0, "nw_t": 0.0, "max_dd": 0.0}
    m, s = x.mean(), x.std(ddof=1)
    eq = np.concatenate([[1.0], np.cumprod(1 + x)])
    dd = float((1 - eq / np.maximum.accumulate(eq)).max())
    return {"days": len(x), "ann_return": float(m * 252), "ann_vol": float(s * math.sqrt(252)),
            "sharpe": float(m / s * math.sqrt(252)) if s > 0 else 0.0,
            "nw_t": qm.newey_west_t(x, lags), "max_dd": dd}


# ---- the strategy ------------------------------------------------------------------------------

@dataclass
class Params:
    window: int = 252            # correlation / PCA window (returns)
    fit: int = 60                # regression and OU window
    max_factors: int = 15
    open_long: float = -1.25     # open long when s < this
    close_long: float = -0.5     # close long when s > this
    open_short: float = 1.25     # open short when s > this
    close_short: float = 0.75    # close short when s < this
    min_kappa: float = 252 / 30  # per year
    impact_bps: float = 5.0
    borrow_annual: float = 0.01
    warmup: int = 60             # days the state machine runs before `start`


@dataclass
class Result:
    dates: np.ndarray
    gross: np.ndarray            # long-short, $1 per side
    net: np.ndarray
    cost: np.ndarray             # trading cost
    borrow: np.ndarray
    traded: np.ndarray           # sum |trade| / 2
    long_gross: np.ndarray       # long leg, equal weight, unhedged
    long_net: np.ndarray
    ew: np.ndarray               # equal-weight estimation set, open to open
    long_traded: np.ndarray
    k: np.ndarray
    n: np.ndarray
    n_long: np.ndarray
    n_short: np.ndarray
    sigma2: np.ndarray
    stats: dict = field(default_factory=dict)


def signals(Rw: np.ndarray, prm: Params) -> dict:
    """One day's factors, betas, OU fit and centred s-scores for a (window, n) returns block."""
    pc = factors_for(Rw, prm.max_factors)
    R60 = Rw[-prm.fit:]
    F = R60 @ pc["Q"]
    X = np.column_stack([np.ones(prm.fit), F])
    coef, *_ = np.linalg.lstsq(X, R60, rcond=None)
    resid = R60 - X @ coef
    xc = np.cumsum(resid, axis=0)
    fit = qm.ou_fit(xc)
    valid = fit["ok"] & np.isfinite(fit["sigma_eq"]) & (fit["sigma_eq"] > 0)
    m = fit["m"] - (np.nanmean(fit["m"][valid]) if valid.any() else 0.0)      # centred, as in the paper
    with np.errstate(all="ignore"):
        s = (xc[-1] - m) / fit["sigma_eq"]
    valid &= np.isfinite(s)
    return {"s": s, "kappa": fit["kappa"], "valid": valid, "betas": coef[1:].T, "k": pc["k"],
            "sigma2": pc["sigma2"], "Q": pc["Q"]}


def step_state(prev: np.ndarray, sig: dict, prm: Params) -> np.ndarray:
    """Next position state (+1 long, -1 short, 0 flat) for the stocks of one day."""
    s, valid = sig["s"], sig["valid"]
    with np.errstate(invalid="ignore"):
        fast = valid & (sig["kappa"] > prm.min_kappa)
        st = np.where(valid, prev, 0)
        st = np.where((st == 1) & (s > prm.close_long), 0, st)
        st = np.where((st == -1) & (s < prm.close_short), 0, st)
        st = np.where((st == 0) & fast & (s < prm.open_long), 1, st)
        st = np.where((st == 0) & fast & (s > prm.open_short), -1, st)
    return st.astype(np.int8)


def neutral_weights(state: np.ndarray, betas: np.ndarray) -> np.ndarray:
    """Project the +1/-1 vector off [1, betas] and scale to sum|w| = 2. Zeros if nothing is open."""
    u = state.astype(float)
    if not u.any():
        return u
    A = np.column_stack([np.ones(len(u)), betas])
    coef, *_ = np.linalg.lstsq(A, u, rcond=None)
    w = u - A @ coef
    g = np.abs(w).sum()
    return w * (2.0 / g) if g > 0 else np.zeros_like(u)


def run(p: Panel, member: np.ndarray, start: str = "2014-01-02", end: str | None = None,
        prm: Params | None = None, costs: np.ndarray | None = None, every: int = 1,
        progress=None) -> Result:
    """The backtest. `every` > 1 re-estimates signals and trades only every that many days
    (weights drift in between); the registered run uses 1."""
    prm = prm or Params()
    T, N = p.C.shape
    ret = close_returns(p)
    runs = run_length(np.isfinite(p.C))
    c = cost_bps(p, prm.impact_bps) if costs is None else costs
    i0 = int(np.searchsorted(p.dates, np.datetime64(start)))
    i1 = int(np.searchsorted(p.dates, np.datetime64(end), side="right")) if end else T
    first = max(prm.window + 1, i0 - 1 - prm.warmup)          # first decision day
    state = np.zeros(N, np.int8)
    w_prev = np.zeros(N)                                      # drifted weights of the L/S book
    wl_prev = np.zeros(N)                                     # drifted weights of the long leg
    w_tgt = np.zeros(N)
    wl_tgt = np.zeros(N)
    cols = {k: [] for k in ("dates", "gross", "net", "cost", "borrow", "traded", "long_gross", "long_net",
                            "ew", "long_traded", "k", "n", "n_long", "n_short", "sigma2")}
    last = {"k": 0, "n": 0, "sigma2": float("nan")}
    for step, t in enumerate(range(first, min(i1, T) - 2)):
        hold = t + 1                                           # open of t+1 -> open of t+2
        if step % every == 0:
            idx, Rw = estimation_set(t, member, runs, ret, prm.window)
            new_state = np.zeros(N, np.int8)
            w_tgt = np.zeros(N)
            if len(idx) > prm.max_factors + 2:
                sig = signals(Rw, prm)
                st = step_state(state[idx], sig, prm)
                new_state[idx] = st
                w_tgt[idx] = neutral_weights(st, sig["betas"])
                last = {"k": sig["k"], "n": len(idx), "sigma2": sig["sigma2"]}
            state = new_state
            wl_tgt = np.zeros(N)
            longs = np.flatnonzero(state == 1)
            if len(longs):
                wl_tgt[longs] = 1.0 / len(longs)
            ew_set = idx
            retrade = True
        else:
            retrade = False
        o1, o2 = p.O[hold], p.O[hold + 1]
        tradable = np.isfinite(o1)
        with np.errstate(all="ignore"):
            r = np.where(np.isfinite(o2), o2, p.C[hold]) / o1 - 1
        r = np.where(np.isfinite(r), r, 0.0)
        if retrade:
            w = np.where(tradable, w_tgt, 0.0)
            wl = np.where(tradable, wl_tgt, 0.0)
        else:
            w, wl = w_prev, wl_prev                            # no trade: yesterday's drifted book
        trade, ltrade = np.abs(w - w_prev), np.abs(wl - wl_prev)
        cost = float((trade * c[hold]).sum()) / 1e4
        lcost = float((ltrade * c[hold]).sum()) / 1e4
        gross = float((w * r).sum())
        borrow = float(-w[w < 0].sum()) * prm.borrow_annual / 252
        lg = float((wl * r).sum())
        es = ew_set[tradable[ew_set]] if len(ew_set) else ew_set
        w_prev, wl_prev = w * (1 + r), wl * (1 + r)
        if hold < i0:
            continue                                           # warm-up: states only
        cols["dates"].append(p.dates[hold])
        cols["gross"].append(gross)
        cols["cost"].append(cost)
        cols["borrow"].append(borrow)
        cols["net"].append(gross - cost - borrow)
        cols["traded"].append(float(trade.sum()) / 2)
        cols["long_gross"].append(lg)
        cols["long_net"].append(lg - lcost)
        cols["long_traded"].append(float(ltrade.sum()) / 2)
        cols["ew"].append(float(r[es].mean()) if len(es) else 0.0)
        cols["k"].append(last["k"])
        cols["n"].append(last["n"])
        cols["sigma2"].append(last["sigma2"])
        cols["n_long"].append(int((w_tgt != 0).any() and (state == 1).sum()))
        cols["n_short"].append(int((w_tgt != 0).any() and (state == -1).sum()))
        if progress and len(cols["dates"]) % 250 == 0:
            progress(f"  {p.dates[hold]}  k={last['k']}  n={last['n']}  long={cols['n_long'][-1]}  short={cols['n_short'][-1]}")
    res = Result(**{k: np.array(v) for k, v in cols.items()})
    res.stats = summarize(res)
    return res


def summarize(res: Result) -> dict:
    lags = int(len(res.net) ** 0.25) if len(res.net) else 0
    years = np.array([int(str(d)[:4]) for d in res.dates])
    excess = res.long_net - res.ew
    by_year = []
    for y in sorted(set(years.tolist())):
        m = years == y
        row = {"year": y, "days": int(m.sum())}
        for name, x in (("gross", res.gross), ("net", res.net), ("long_net", res.long_net), ("ew", res.ew),
                        ("long_excess_net", excess)):
            row[name] = float(x[m].mean() * 252)
        sd = res.net[m].std(ddof=1) if m.sum() > 1 else 0.0
        row["net_sharpe"] = float(res.net[m].mean() / sd * math.sqrt(252)) if sd > 0 else 0.0
        row["n_long"] = float(res.n_long[m].mean())
        row["n_short"] = float(res.n_short[m].mean())
        row["k"] = float(res.k[m].mean())
        by_year.append(row)
    n = max(len(res.net), 1)
    return {
        "nw_lags": lags,
        "gross": ann_stats(res.gross, lags), "net": ann_stats(res.net, lags),
        "long_gross": ann_stats(res.long_gross, lags), "long_net": ann_stats(res.long_net, lags),
        "ew": ann_stats(res.ew, lags), "long_excess_net": ann_stats(excess, lags),
        "turnover": float(res.traded.sum() / n * 252), "long_turnover": float(res.long_traded.sum() / n * 252),
        "cost_annual": float(res.cost.sum() / n * 252), "borrow_annual": float(res.borrow.sum() / n * 252),
        "avg_k": float(res.k.mean()) if len(res.k) else 0.0, "avg_n": float(res.n.mean()) if len(res.n) else 0.0,
        "avg_long": float(res.n_long.mean()) if len(res.n) else 0.0,
        "avg_short": float(res.n_short.mean()) if len(res.n) else 0.0,
        "avg_sigma2": float(np.nanmean(res.sigma2)) if len(res.n) else 0.0,
        "days_flat": int((res.n_long + res.n_short == 0).sum()) if len(res.n) else 0,
        "by_year": by_year,
    }


def fmt(res: Result, title: str = "PCA residual reversion") -> str:
    s = res.stats
    line = lambda name, d: (f"| {name} | {d['ann_return']:+.1%} | {d['ann_vol']:.1%} | {d['sharpe']:.2f} | "
                            f"{d['nw_t']:.1f} | {d['max_dd']:.1%} |")
    out = [
        f"{title}: {res.dates[0]} to {res.dates[-1]}, {len(res.dates)} days. Estimation set {s['avg_n']:.0f} stocks, "
        f"k = {s['avg_k']:.1f} factors on average (noise variance {s['avg_sigma2']:.2f}), "
        f"{s['avg_long']:.0f} longs and {s['avg_short']:.0f} shorts open on average, {s['days_flat']} flat days.",
        f"Long-short turnover {s['turnover']:.0f}x a year per side (trading cost {s['cost_annual']:.1%}/yr, borrow "
        f"{s['borrow_annual']:.1%}/yr); long-leg turnover {s['long_turnover']:.0f}x. Newey-West lags {s['nw_lags']}.",
        "",
        "| series | annual return | vol | Sharpe | NW t | max drawdown |",
        "|---|---|---|---|---|---|",
        line("long-short, gross", s["gross"]),
        line("long-short, net", s["net"]),
        line("long leg alone, gross", s["long_gross"]),
        line("long leg alone, net", s["long_net"]),
        line("equal-weight estimation set", s["ew"]),
        line("long leg net minus equal weight", s["long_excess_net"]),
        "",
        "| year | L/S gross | L/S net | net Sharpe | long leg net | equal weight | long net minus EW | longs | shorts | k |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in s["by_year"]:
        out.append(f"| {r['year']} | {r['gross']:+.1%} | {r['net']:+.1%} | {r['net_sharpe']:.2f} | {r['long_net']:+.1%} | "
                   f"{r['ew']:+.1%} | {r['long_excess_net']:+.1%} | {r['n_long']:.0f} | {r['n_short']:.0f} | {r['k']:.1f} |")
    return "\n".join(out)


def save(res: Result, path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(path, **{k: getattr(res, k) for k in ("dates", "gross", "net", "cost", "borrow", "traded",
                        "long_gross", "long_net", "ew", "k", "n", "n_long", "n_short")})
    Path(str(path).replace(".npz", ".json")).write_text(json.dumps(res.stats, indent=1))


def main(argv=None) -> None:
    import argparse
    ap = argparse.ArgumentParser(description="Avellaneda-Lee PCA residual reversion (see docs/EDGE.md)")
    ap.add_argument("--prices", default="data/research/prices")
    ap.add_argument("--universe", default="data/research/universe-liquid-w.csv.gz")
    ap.add_argument("--start", default="2014-01-02")
    ap.add_argument("--end", default=None)
    ap.add_argument("--every", type=int, default=1, help="re-estimate and trade every N days (registered: 1)")
    ap.add_argument("--title", default="PCA residual reversion")
    ap.add_argument("--out", default="data/research/results/statarb.npz")
    a = ap.parse_args(argv)
    p = load_panel(a.prices)
    member = universe_daily(p, a.universe)
    res = run(p, member, a.start, a.end, every=a.every, progress=print)
    save(res, a.out)
    print(fmt(res, a.title))


if __name__ == "__main__":
    main()
