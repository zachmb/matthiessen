"""Factor-hedging the long-only PEAD book, as pre-registered in docs/EDGE.md ("Factor-hedging the
PEAD book"). Research only; numpy.

    python3 -m mtc.research.hedging                 # the registered run, 2014 to the end of data

The book is rebuilt as a calendar-time portfolio (same rules as events.py: entry at the first
open after the signal was available, point-in-time quintiles, 60-day holds, equal weight, costs
on entry and exit). Five versions of it are compared, every hedge ratio for day t estimated from
returns through t-1 only:

    unhedged | IWM beta | MP-significant PCA factors | Ledoit-Wolf min-variance ETF overlay | Kalman IWM beta
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, time
from pathlib import Path

import numpy as np

from . import quantmath as qm
from .events import MAX_ENTRY_GAP_DAYS, Event, assign_quantiles
from .factors import Panel, load_panel
from .portfolio import max_drawdown
from .stats import deflated_sharpe, psr
from .statarb import (SECTOR_ETFS, close_returns, cost_bps, estimation_set, factors_for, run_length,
                      universe_daily)

MARKET_OPEN = time(9, 30)
ETFS = ("SPY", "IWM") + SECTOR_ETFS


def load_signal_events(db_path: str | Path, kind: str = "sue", model: str = "edgar") -> list[Event]:
    """Events from the signals table, oldest first (read-only connection; newest scoring run per item)."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=60)
    try:
        rows = con.execute("SELECT item_id, symbol, ts, value, scored_at FROM signals WHERE kind=? AND model=?",
                           (kind, model)).fetchall()
    finally:
        con.close()
    latest: dict[tuple, tuple] = {}
    for item, sym, ts, value, scored in rows:
        key = (item, sym)
        if key not in latest or (scored or "") > (latest[key][4] or ""):
            latest[key] = (item, sym, ts, value, scored)
    out = []
    for _, sym, ts, value, _ in latest.values():
        if value is None or (isinstance(value, float) and math.isnan(value)):
            continue
        out.append(Event(sym.upper(), datetime.fromisoformat(ts), float(value)))
    out.sort(key=lambda e: (e.available_ts, e.symbol))
    return out


def pead_book(p: Panel, events: list[Event], member: np.ndarray, costs: np.ndarray, hold: int = 60,
              n_quantiles: int = 5, window_days: int = 365, min_history: int = 30) -> dict:
    """Calendar-time long book of top-quantile events. Returns {"net", "gross", "n", "cost",
    "entries", "counts"}: daily series on the panel's dates (0 on days with an empty book)."""
    T, N = p.C.shape
    si = {s: j for j, s in enumerate(p.symbols)}
    has_bar = np.isfinite(p.O) & np.isfinite(p.C)
    bars = {}
    located = []
    counts = {"loaded": len(events), "no_price": 0, "not_in_universe": 0, "eligible": 0, "no_breakpoints": 0,
              "top": 0, "positions": 0}
    for e in events:
        j = si.get(e.symbol)
        if j is None:
            counts["no_price"] += 1
            continue
        b = bars.get(j)
        if b is None:
            b = bars[j] = np.flatnonzero(has_bar[:, j])
        d = np.datetime64(e.available_ts.date())
        i = int(np.searchsorted(p.dates, d, side="left" if e.available_ts.time() <= MARKET_OPEN else "right"))
        k = int(np.searchsorted(b, i))                         # the stock's own next bar
        if k >= len(b) or (p.dates[b[k]] - d).astype(int) > MAX_ENTRY_GAP_DAYS:
            counts["no_price"] += 1
        elif not member[b[k], j]:
            counts["not_in_universe"] += 1
        else:
            located.append((e, j, k))
    counts["eligible"] = len(located)
    ranks = assign_quantiles([e for e, _, _ in located], n_quantiles, window_days, min_history)
    by_sym: dict[int, list[int]] = {}
    for (e, j, k), rk in zip(located, ranks):
        if rk is None:
            counts["no_breakpoints"] += 1
        elif rk[1] == n_quantiles - 1:
            counts["top"] += 1
            by_sym.setdefault(j, []).append(k)
    ret_sum, n, cost, entries = np.zeros(T), np.zeros(T), np.zeros(T), np.zeros(T)
    for j, ks in by_sym.items():
        b = bars[j]
        ks.sort()
        stretches = []
        for k in ks:                                           # positions in the stock's own bars
            last = min(k + hold - 1, len(b) - 1)
            if stretches and k <= stretches[-1][1] + 1:
                stretches[-1][1] = max(stretches[-1][1], last)
            else:
                stretches.append([k, last])
        for k0, k1 in stretches:
            rows = b[k0:k1 + 1]
            c = p.C[rows, j]
            r = np.empty(len(rows))
            r[0] = c[0] / p.O[rows[0], j] - 1
            r[1:] = c[1:] / c[:-1] - 1
            ret_sum[rows] += r
            n[rows] += 1
            cost[rows[0]] += costs[rows[0], j] / 1e4
            cost[rows[-1]] += costs[rows[-1], j] / 1e4
            entries[rows[0]] += 1
            counts["positions"] += 1
    with np.errstate(all="ignore"):
        gross = np.where(n > 0, ret_sum / n, 0.0)
        cst = np.where(n > 0, cost / n, 0.0)
    return {"gross": gross, "net": gross - cst, "cost": cst, "n": n, "entries": entries, "counts": counts}


def etf_panel(p: Panel, etf_dir: str | Path | None) -> tuple[list[str], np.ndarray, np.ndarray]:
    """(names, (T, m) close-to-close returns, (T, m) one-way cost bps) for SPY, IWM and the sector
    ETFs, aligned to the main panel's dates. ETFs missing from both places are dropped."""
    names, rets, costs = [], [], []
    main_ret, main_cost = None, None
    extra = None
    if etf_dir and Path(etf_dir).is_dir():
        e = load_panel(etf_dir, cache=False)
        pos = {str(d): i for i, d in enumerate(e.dates)}
        rows = np.array([pos.get(str(d), -1) for d in p.dates])
        pick = lambda a: np.where((rows >= 0)[:, None], a[np.clip(rows, 0, None)], np.nan)
        extra = Panel(p.dates, e.symbols, pick(e.O), pick(e.H), pick(e.L), pick(e.C), pick(e.V))
        extra_ret, extra_cost = close_returns(extra), cost_bps(extra)
    for s in ETFS:
        if s in p.symbols:
            if main_ret is None:
                cols = [p.col(x) for x in ETFS if x in p.symbols]
                sub = Panel(p.dates, [p.symbols[c] for c in cols], p.O[:, cols], p.H[:, cols], p.L[:, cols],
                            p.C[:, cols], p.V[:, cols])
                main_ret, main_cost = close_returns(sub), cost_bps(sub)
            k = sub.symbols.index(s)
            names.append(s); rets.append(main_ret[:, k]); costs.append(main_cost[:, k])
        elif extra is not None and s in extra.symbols:
            k = extra.symbols.index(s)
            names.append(s); rets.append(extra_ret[:, k]); costs.append(extra_cost[:, k])
    return names, np.column_stack(rets), np.column_stack(costs)


def _ols_beta(y: np.ndarray, x: np.ndarray) -> tuple[float, float, float]:
    """(beta, residual variance, variance of beta) of y = a + beta x + e."""
    xd, yd = x - x.mean(), y - y.mean()
    sxx = float(xd @ xd)
    beta = float(xd @ yd) / sxx
    e = yd - beta * xd
    s2 = float(e @ e) / (len(y) - 2)
    return beta, s2, s2 / sxx


def hedge_iwm(rp: np.ndarray, x: np.ndarray, i0: int, i1: int, window: int = 252) -> np.ndarray:
    """Rolling OLS beta for days i0..i1-1, each from the `window` days before it."""
    return np.array([_ols_beta(rp[t - window:t], x[t - window:t])[0] for t in range(i0, i1)])


def hedge_kalman(rp: np.ndarray, x: np.ndarray, i0: int, i1: int, window: int = 252,
                 q: float = 0.2 ** 2 / 252) -> np.ndarray:
    """Predicted Kalman beta for days i0..i1-1; r and the initial state from the OLS fit on the
    `window` days before i0."""
    b0, s2, vb = _ols_beta(rp[i0 - window:i0], x[i0 - window:i0])
    return qm.kalman_beta(rp[i0:i1], x[i0:i1], q=q, r=s2, beta0=b0, p0=vb)["pred"]


def hedge_lw(rp: np.ndarray, E: np.ndarray, i0: int, i1: int, window: int = 252) -> tuple[np.ndarray, np.ndarray]:
    """(weights (days, m), shrinkage intensity (days,)): h = -Sigma_EE^-1 Sigma_Ep from the
    Ledoit-Wolf covariance of [r_p, ETFs]. An ETF without a full window gets weight 0."""
    H = np.zeros((i1 - i0, E.shape[1]))
    D = np.zeros(i1 - i0)
    for n, t in enumerate(range(i0, i1)):
        blk = E[t - window:t]
        ok = np.isfinite(blk).all(axis=0)
        cov, D[n] = qm.ledoit_wolf(np.column_stack([rp[t - window:t], blk[:, ok]]))
        H[n, ok] = qm.min_variance_hedge(cov)
    return H, D


def hedge_pca(rp: np.ndarray, ret: np.ndarray, member: np.ndarray, runs: np.ndarray, costs: np.ndarray,
              i0: int, i1: int, window: int = 252, every: int = 5, max_factors: int = 15,
              borrow_annual: float = 0.01) -> dict:
    """Hedge with the MP-significant eigenportfolios. Returns daily {"ret" (the hedge's return,
    to be added to r_p), "cost", "borrow", "gross" (sum |h|), "k"} for days i0..i1-1."""
    N = ret.shape[1]
    out = {k: np.zeros(i1 - i0) for k in ("ret", "cost", "borrow", "gross", "k")}
    h = np.zeros(N)
    k_now = 0
    for n, t in enumerate(range(i0, i1)):
        if n % every == 0:
            s = t - 1                                          # estimate with data through t-1
            idx, Rw = estimation_set(s, member, runs, ret, window)
            new = np.zeros(N)
            if len(idx) > max_factors + 2:
                pc = factors_for(Rw, max_factors)
                F = Rw @ pc["Q"]
                X = np.column_stack([np.ones(window), F])
                coef, *_ = np.linalg.lstsq(X, rp[s - window + 1:s + 1], rcond=None)
                new[idx] = -pc["Q"] @ coef[1:]
                k_now = pc["k"]
            out["cost"][n] = float((np.abs(new - h) * costs[t]).sum()) / 1e4
            h = new
        out["ret"][n] = float(np.nansum(h * ret[t]))
        out["borrow"][n] = float(-h[h < 0].sum()) * borrow_annual / 252
        out["gross"][n] = float(np.abs(h).sum())
        out["k"][n] = k_now
    return out


def metrics(x: np.ndarray, n_trials: int, nw_lags: int = 60) -> dict:
    x = np.asarray(x, dtype=float)
    m, s = x.mean(), x.std(ddof=1)
    return {"ann_return": float(m * 252), "ann_vol": float(s * math.sqrt(252)),
            "sharpe": float(m / s * math.sqrt(252)), "max_dd": float(max_drawdown(x)),
            "psr": float(psr(x)), "dsr": float(deflated_sharpe(x, n_trials)),
            "nw_t": qm.newey_west_t(x, nw_lags)}


def compare(p: Panel, rp: np.ndarray, member: np.ndarray, costs: np.ndarray, etf_names: list[str],
            E: np.ndarray, Ecost: np.ndarray, start: str = "2014-01-02", end: str | None = None,
            n_trials: int = 27, window: int = 252, pca_every: int = 5, borrow_annual: float = 0.01) -> dict:
    """The five variants over [start, end]. Returns {"dates", "series": {name: daily returns},
    "rows": [metrics per variant], ...}."""
    T = len(p.dates)
    i0 = int(np.searchsorted(p.dates, np.datetime64(start)))
    i1 = int(np.searchsorted(p.dates, np.datetime64(end), side="right")) if end else T
    if i0 - window < 1:
        raise ValueError("not enough history before start for the trailing window")
    bday = borrow_annual / 252
    iwm = etf_names.index("IWM")
    x, xc = E[:, iwm], Ecost[:, iwm]
    r = rp[i0:i1]
    series, info = {"unhedged": r}, {"unhedged": {"hedge_cost": 0.0, "hedge_gross": 0.0}}

    def single(beta: np.ndarray, name: str):
        trade = np.abs(np.diff(beta, prepend=0.0))
        cost = trade * xc[i0:i1] / 1e4 + np.clip(beta, 0, None) * bday
        series[name] = r - beta * x[i0:i1] - cost
        info[name] = {"hedge_cost": float(cost.mean() * 252), "hedge_gross": float(np.abs(beta).mean()),
                      "avg_beta": float(beta.mean()), "beta_sd": float(beta.std())}

    single(hedge_iwm(rp, x, i0, i1, window), "IWM beta")

    runs = run_length(np.isfinite(p.C))
    ret = close_returns(p)
    pca = hedge_pca(rp, ret, member, runs, costs, i0, i1, window, pca_every, borrow_annual=borrow_annual)
    series["PCA factors"] = r + pca["ret"] - pca["cost"] - pca["borrow"]
    info["PCA factors"] = {"hedge_cost": float((pca["cost"] + pca["borrow"]).mean() * 252),
                           "hedge_gross": float(pca["gross"].mean()), "avg_k": float(pca["k"].mean())}

    H, D = hedge_lw(rp, E, i0, i1, window)
    Er = np.nan_to_num(E[i0:i1])
    trade = np.abs(np.diff(H, axis=0, prepend=np.zeros((1, H.shape[1]))))
    cost = (trade * Ecost[i0:i1]).sum(axis=1) / 1e4 + np.clip(-H, 0, None).sum(axis=1) * bday
    series["Ledoit-Wolf min-variance ETFs"] = r + (H * Er).sum(axis=1) - cost
    info["Ledoit-Wolf min-variance ETFs"] = {
        "hedge_cost": float(cost.mean() * 252), "hedge_gross": float(np.abs(H).sum(axis=1).mean()),
        "avg_delta": float(D.mean()), "avg_weights": {n: float(H[:, k].mean()) for k, n in enumerate(etf_names)},
        "first_day": {n: (str(p.dates[i0 + int(np.argmax(H[:, k] != 0))]) if (H[:, k] != 0).any() else None)
                      for k, n in enumerate(etf_names)}}

    single(hedge_kalman(rp, x, i0, i1, window), "Kalman beta IWM")

    rows = []
    for name, s in series.items():
        rows.append({"variant": name, **metrics(s, n_trials), **{k: v for k, v in info[name].items()
                                                                 if not isinstance(v, dict)},
                     "corr_iwm": float(np.corrcoef(s, x[i0:i1])[0, 1])})
    years = np.array([int(str(d)[:4]) for d in p.dates[i0:i1]])
    by_year = [{"year": int(y), **{n: float(s[years == y].mean() * 252) for n, s in series.items()}}
               for y in sorted(set(years.tolist()))]
    return {"dates": p.dates[i0:i1], "series": series, "rows": rows, "info": info, "by_year": by_year,
            "n_trials": n_trials}


def fmt(res: dict, book: dict | None = None) -> str:
    out = []
    d = res["dates"]
    out.append(f"{d[0]} to {d[-1]}, {len(d)} days; deflated Sharpe at {res['n_trials']} trials; per $1 of PEAD book.")
    out += ["", "| variant | annual return | vol | Sharpe | max drawdown | PSR | deflated Sharpe | NW t (60) | hedge cost/yr | hedge gross | corr to IWM |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in res["rows"]:
        out.append(f"| {r['variant']} | {r['ann_return']:+.1%} | {r['ann_vol']:.1%} | {r['sharpe']:.2f} | {r['max_dd']:.1%} | "
                   f"{r['psr']:.3f} | {r['dsr']:.3f} | {r['nw_t']:.1f} | {r['hedge_cost']:.2%} | {r['hedge_gross']:.2f} | {r['corr_iwm']:+.2f} |")
    names = list(res["series"])
    out += ["", "| year | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for row in res["by_year"]:
        out.append(f"| {row['year']} | " + " | ".join(f"{row[n]:+.1%}" for n in names) + " |")
    return "\n".join(out)


def main(argv=None) -> None:
    import argparse
    ap = argparse.ArgumentParser(description="Factor-hedging the PEAD book (see docs/EDGE.md)")
    ap.add_argument("--prices", default="data/research/prices")
    ap.add_argument("--etf-prices", default="data/research/prices-etf")
    ap.add_argument("--universe", default="data/research/universe-liquid-w.csv.gz")
    ap.add_argument("--signals-db", default="data/research/signals.db")
    ap.add_argument("--start", default="2014-01-02")
    ap.add_argument("--end", default=None)
    ap.add_argument("--trials", type=int, default=27)
    ap.add_argument("--out", default="data/research/results/hedging.npz")
    a = ap.parse_args(argv)
    p = load_panel(a.prices)
    member = universe_daily(p, a.universe)
    costs = cost_bps(p)
    events = load_signal_events(a.signals_db)
    book = pead_book(p, events, member, costs)
    print("PEAD book:", book["counts"])
    names, E, Ecost = etf_panel(p, a.etf_prices)
    print("hedge instruments:", " ".join(names))
    res = compare(p, book["net"], member, costs, names, E, Ecost, a.start, a.end, a.trials)
    i0 = int(np.searchsorted(p.dates, res["dates"][0]))
    n = book["n"][i0:i0 + len(res["dates"])]
    print(f"names held: mean {n.mean():.0f}, min {n.min():.0f}, max {n.max():.0f}; "
          f"book cost {book['cost'][i0:i0 + len(n)].mean() * 252:.2%}/yr; "
          f"gross {book['gross'][i0:i0 + len(n)].mean() * 252:+.1%}/yr")
    print(json.dumps(res["info"], indent=1, default=str))
    print(fmt(res))
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(a.out, dates=res["dates"], names_held=n,
                        **{k.replace(" ", "_").replace("-", "_"): v for k, v in res["series"].items()})
    Path(a.out.replace(".npz", ".json")).write_text(json.dumps(
        {"rows": res["rows"], "info": res["info"], "by_year": res["by_year"], "counts": book["counts"]}, indent=1, default=str))


if __name__ == "__main__":
    main()
