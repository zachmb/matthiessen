"""mtc sweep / walkforward / stats: research rigor commands (see docs/RESEARCH.md)."""
from __future__ import annotations

import sys
from pathlib import Path


def register(sub, root: Path) -> None:
    data = str(root / "data" / "bars")

    s = sub.add_parser("sweep", help="backtest a strategy over a parameter grid, in parallel")
    s.add_argument("name")
    s.add_argument("--grid", required=True, help='e.g. "lookback=10,20,40 entry_z=0.5,1,1.5"')
    s.add_argument("--data", default=data)
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--workers", type=int, default=None, help="processes (default: every core)")
    s.add_argument("--blocks", type=int, default=16, help="CSCV blocks for PBO")
    s.add_argument("--signals-db", help="SignalStore for strategies that read ctx.signals")
    s.set_defaults(fn=cmd_sweep)

    s = sub.add_parser("walkforward", help="pick params on past data, test on the next window")
    s.add_argument("name")
    s.add_argument("--grid", required=True)
    s.add_argument("--train", type=int, default=252, help="training window, trading days")
    s.add_argument("--test", type=int, default=63, help="test window, trading days")
    s.add_argument("--anchored", action="store_true", help="training window grows from the start")
    s.add_argument("--data", default=data)
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--workers", type=int, default=None)
    s.add_argument("--signals-db", help="SignalStore for strategies that read ctx.signals")
    s.set_defaults(fn=cmd_walkforward)

    s = sub.add_parser("stats", help="PSR and deflated Sharpe for a strategy in a ledger")
    s.add_argument("name")
    s.add_argument("--db", default=str(root / "state" / "paper.db"))
    s.add_argument("--trials", type=int, default=None, help="variants tried (default: sweep record, else 1)")
    s.set_defaults(fn=cmd_stats)


def _signals_db(a):
    path = getattr(a, "signals_db", None)
    if path and not Path(path).exists():
        sys.exit(f"no signal store at {path}")
    return path


def _fmt_params(p: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in p.items())


def cmd_sweep(a) -> None:
    from ..research.stats import deflated_sharpe, pbo
    from ..research.sweep import parse_grid, sweep

    res = sweep(a.config, a.name, parse_grid(a.grid), a.data, a.start, a.end, a.workers, a.state,
                signals_db=_signals_db(a))
    order = sorted(range(res.n_trials), key=lambda i: res.sharpes[i], reverse=True)
    print(f"{a.name}: {res.n_trials} trials over {len(res.dates)} days")
    for rank, i in enumerate(order[:10], 1):
        print(f"  {rank:>2}. Sharpe {res.sharpes[i]:6.2f}  P&L ${sum(res.pnl[i]):>10,.2f}  {_fmt_params(res.trials[i])}")
    best = res.pnl[res.best]
    try:
        dsr = deflated_sharpe(best, res.n_trials, res.trial_sharpe_var() or None)
        print(f"best: deflated Sharpe {dsr:.1%} (probability its Sharpe beats the luck of {res.n_trials} tries)")
    except ValueError as e:
        print(f"best: deflated Sharpe n/a ({e})")
    if res.n_trials >= 2:
        try:
            r = pbo(res.matrix(), a.blocks)
            print(f"PBO {r['pbo']:.0%} over {r['n_splits']} splits (chance the in-sample winner is below median out of sample)")
        except ValueError as e:
            print(f"PBO n/a ({e})")
    print(f"recorded in {Path(a.state) / 'sweeps' / (a.name + '.json')}")


def cmd_walkforward(a) -> None:
    from ..research.sweep import parse_grid
    from ..research.walkforward import walk_forward

    wf = walk_forward(a.config, a.name, parse_grid(a.grid), a.data, a.train, a.test, a.anchored,
                      a.start, a.end, a.workers, a.state, signals_db=_signals_db(a))
    print(f"{a.name}: {len(wf.folds)} folds, {'anchored' if a.anchored else 'rolling'} "
          f"train {a.train}d / test {a.test}d")
    for f in wf.folds:
        print(f"  test {f.test[0]}..{f.test[1]}  IS Sharpe {f.is_sharpe:5.2f}  OOS Sharpe {f.oos_sharpe:5.2f}  {_fmt_params(f.params)}")
    print(f"out-of-sample: Sharpe {wf.oos_sharpe:.2f}, P&L ${sum(wf.pnl):,.2f} over {len(wf.pnl)} days")
    print(f"in-sample average Sharpe {wf.is_sharpe:.2f}; OOS/IS {wf.degradation:.2f}")


def cmd_stats(a) -> None:
    from ..ledger import Ledger
    from ..research.stats import deflated_sharpe, psr, sharpe
    from ..research.sweep import load_record

    curve = Ledger(a.db).equity_curve(a.name)
    if not curve:
        sys.exit(f"no equity curve for {a.name!r} in {a.db}")
    eq = [e for _, e in curve]
    daily = [b - a_ for a_, b in zip([0.0] + eq[:-1], eq)]
    rec = load_record(a.state, a.name) or {}
    n = a.trials or int(rec.get("n_trials", 1))
    print(f"{a.name}: {len(daily)} days, Sharpe {sharpe(daily):.2f}")
    try:
        print(f"  PSR (true Sharpe > 0): {psr(daily):.1%}")
        print(f"  deflated Sharpe after {n} trial{'s' if n != 1 else ''}: "
              f"{deflated_sharpe(daily, n, rec.get('trial_sharpe_var') or None):.1%}")
    except ValueError as e:
        print(f"  n/a: {e}")
