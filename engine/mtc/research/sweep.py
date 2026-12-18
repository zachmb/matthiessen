"""Run one strategy over a grid of parameters, in parallel on every core.

Each trial is a full backtest through the real Engine (same gateway, risk checks and simulated
broker as paper trading), so a sweep measures what would actually have happened. The number of
trials is saved to state/sweeps/<strategy>.json: `mtc review` uses it to deflate the Sharpe ratio.
"""
from __future__ import annotations

import itertools
import json
import os
import statistics
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .stats import per_period_sharpe, sharpe


def parse_grid(text: str) -> dict[str, list]:
    """'lookback=10,20,40 entry_z=0.5,1' -> {'lookback': [10, 20, 40], 'entry_z': [0.5, 1.0]}"""
    grid: dict[str, list] = {}
    for part in text.split():
        name, sep, values = part.partition("=")
        if not sep or not name or not values:
            raise ValueError(f"bad grid entry {part!r}; expected name=v1,v2,...")
        grid[name] = [_num(v) for v in values.split(",") if v != ""]
        if not grid[name]:
            raise ValueError(f"no values for {name!r}")
    if not grid:
        raise ValueError("empty grid")
    return grid


def _num(v: str):
    try:
        f = float(v)
    except ValueError:
        return v
    return int(f) if f.is_integer() and "." not in v else f


def combos(grid: dict[str, list]) -> list[dict]:
    names = list(grid)
    return [dict(zip(names, vals)) for vals in itertools.product(*(grid[n] for n in names))]


def run_trial(config_path: str, name: str, params: dict, data_dir: str,
              start: str | None = None, end: str | None = None,
              signals_db: str | None = None) -> tuple[list[str], list[float]]:
    """One backtest. Returns (dates, daily P&L). Module-level and picklable-in/out so it can
    run in a worker process. signals_db: the SignalStore that strategies reading ctx.signals
    need; without it they hold nothing."""
    from ..brokers import paper_broker
    from ..config import load
    from ..data import feed
    from ..engine import Engine
    from ..ledger import Ledger
    from ..signals.store import SignalStore

    firm = load(config_path)
    if name not in firm.strategies:
        raise KeyError(f"unknown strategy {name!r}")
    cfg = firm.strategies[name]
    cfg.params = {**cfg.params, **params}
    firm.strategies = {name: cfg}
    ledger = Ledger(":memory:", mode="backtest")
    with tempfile.TemporaryDirectory() as state:
        signals = SignalStore(signals_db) if signals_db else None
        eng = Engine(firm, paper_broker(firm), ledger, mode="backtest", state_dir=Path(state), only=[name],
                     signals=signals)
        bars = feed(data_dir, cfg.symbols or None,
                    datetime.fromisoformat(start) if start else None,
                    datetime.fromisoformat(end) if end else None)
        eng.run(bars)
    curve = ledger.equity_curve(name)
    dates = [d for d, _ in curve]
    eq = [e for _, e in curve]
    return dates, [b - a for a, b in zip([0.0] + eq[:-1], eq)]


def _run_packed(args):
    return run_trial(*args)


@dataclass
class SweepResult:
    strategy: str
    grid: dict
    dates: list[str]
    trials: list[dict]                       # params per trial, same order as `pnl`
    pnl: list[list[float]]                   # per trial, daily P&L aligned on `dates`
    sharpes: list[float] = field(default_factory=list)

    @property
    def n_trials(self) -> int:
        return len(self.trials)

    @property
    def best(self) -> int:
        return max(range(self.n_trials), key=lambda i: self.sharpes[i])

    def matrix(self) -> list[list[float]]:
        """Periods × trials, for PBO."""
        return [list(row) for row in zip(*self.pnl)]

    def trial_sharpe_var(self) -> float:
        pp = [per_period_sharpe(p) for p in self.pnl]
        return statistics.pvariance(pp) if len(pp) > 1 else 0.0


def align(results: list[tuple[list[str], list[float]]]) -> tuple[list[str], list[list[float]]]:
    """Put every trial on the union of dates; a trial with no mark on a date made 0 that day."""
    dates = sorted({d for ds, _ in results for d in ds})
    out = []
    for ds, pnl in results:
        m = dict(zip(ds, pnl))
        out.append([m.get(d, 0.0) for d in dates])
    return dates, out


def needs_signals(config_path: str, name: str) -> bool:
    """Event strategies (a `kind` param) read ctx.signals; the same test `mtc backtest` warns on."""
    from ..config import load
    cfg = load(config_path).strategies.get(name)
    return cfg is not None and "kind" in (cfg.params or {})


def sweep(config_path: str, name: str, grid: dict, data_dir: str, start: str | None = None,
          end: str | None = None, workers: int | None = None,
          state_dir: str | Path | None = None, backend=None,
          signals_db: str | Path | None = None) -> SweepResult:
    """backend: optional callable that runs the trials somewhere else (e.g. the cluster, see
    mtc.cluster.jobs.ClusterBackend). It gets the list of run_trial argument tuples
    (config_path, name, params, data_dir, start, end) and returns one (dates, daily P&L) per
    tuple, in order. Default: local processes.
    signals_db: SignalStore path passed to every trial (strategies that read ctx.signals)."""
    if signals_db is None and (needs_signals(config_path, name) or "kind" in grid):
        print(f"warning: {name} reads signals but no signal store was given, so every trial "
              f"will trade nothing (pass --signals-db)", file=sys.stderr)
    trials = combos(grid)
    sdb = str(signals_db) if signals_db else None
    jobs = [(str(config_path), name, t, str(data_dir), start, end, sdb) for t in trials]
    workers = workers or os.cpu_count() or 1
    if backend is not None:
        results = [(list(d), list(p)) for d, p in backend(jobs)]
        if len(results) != len(jobs):
            raise RuntimeError(f"backend returned {len(results)} results for {len(jobs)} trials")
    elif workers <= 1 or len(jobs) == 1:
        results = [_run_packed(j) for j in jobs]
    else:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as ex:
            results = list(ex.map(_run_packed, jobs))
    dates, pnl = align(results)
    res = SweepResult(name, grid, dates, trials, pnl, [sharpe(p) for p in pnl])
    if state_dir is not None:
        save_record(res, state_dir)
    return res


def save_record(res: SweepResult, state_dir: str | Path) -> Path:
    """Append this sweep to the strategy's record. n_trials counts every trial ever run, because
    trying more parameters later still counts against you."""
    d = Path(state_dir) / "sweeps"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{res.strategy}.json"
    old = json.loads(path.read_text()) if path.exists() else {}
    history = old.get("sweeps", [])
    best = res.best
    history.append({"at": datetime.now().isoformat(timespec="seconds"), "grid": res.grid,
                    "n_trials": res.n_trials, "best_params": res.trials[best],
                    "best_sharpe": res.sharpes[best]})
    total = sum(h["n_trials"] for h in history)
    rec = {"strategy": res.strategy, "n_trials": total, "trial_sharpe_var": res.trial_sharpe_var(),
           "best_params": res.trials[best], "best_sharpe": res.sharpes[best],
           "updated": history[-1]["at"], "sweeps": history}
    path.write_text(json.dumps(rec, indent=2))
    return path


def load_record(state_dir: str | Path, strategy: str) -> dict | None:
    path = Path(state_dir) / "sweeps" / f"{strategy}.json"
    return json.loads(path.read_text()) if path.exists() else None
