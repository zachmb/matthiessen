"""Walk-forward testing: choose parameters on past data only, then measure them on what follows.

Every parameter combination is backtested once over the whole period (in parallel). For each
fold, the combination with the best Sharpe on the training window is picked, and its P&L on the
following test window is the out-of-sample result. Because each run carries its positions and
history from earlier dates, the test window is effectively warmed up on the training data, with
no look-ahead: the choice of parameters only uses training-window results.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .stats import sharpe
from .sweep import SweepResult, sweep


@dataclass
class Fold:
    train: tuple[str, str]
    test: tuple[str, str]
    params: dict
    is_sharpe: float
    oos_sharpe: float


@dataclass
class WalkForward:
    folds: list[Fold] = field(default_factory=list)
    dates: list[str] = field(default_factory=list)        # stitched out-of-sample dates
    pnl: list[float] = field(default_factory=list)         # stitched out-of-sample daily P&L

    @property
    def oos_sharpe(self) -> float:
        return sharpe(self.pnl)

    @property
    def is_sharpe(self) -> float:
        return sum(f.is_sharpe for f in self.folds) / len(self.folds) if self.folds else 0.0

    @property
    def degradation(self) -> float:
        """Out-of-sample Sharpe as a fraction of in-sample. Near 1 is good; near 0 or negative
        means the in-sample results were mostly fitting noise."""
        return self.oos_sharpe / self.is_sharpe if self.is_sharpe else 0.0


def folds(n_days: int, train: int, test: int, anchored: bool = False) -> list[tuple[range, range]]:
    if train < 2 or test < 1:
        raise ValueError("train must be ≥ 2 days and test ≥ 1 day")
    if n_days < train + test:
        raise ValueError(f"need at least train + test = {train + test} days, have {n_days}")
    out, i = [], 0
    while i + train < n_days:
        tr = range(0 if anchored else i, i + train)
        te = range(i + train, min(i + train + test, n_days))
        out.append((tr, te))
        i += test
    return out


def walk_forward_from(res: SweepResult, train: int, test: int, anchored: bool = False) -> WalkForward:
    wf = WalkForward()
    for tr, te in folds(len(res.dates), train, test, anchored):
        is_s = [sharpe(p[tr.start:tr.stop]) for p in res.pnl]
        best = max(range(res.n_trials), key=lambda i: is_s[i])
        oos = res.pnl[best][te.start:te.stop]
        wf.folds.append(Fold((res.dates[tr.start], res.dates[tr.stop - 1]),
                             (res.dates[te.start], res.dates[te.stop - 1]),
                             res.trials[best], is_s[best], sharpe(oos)))
        wf.dates += res.dates[te.start:te.stop]
        wf.pnl += oos
    return wf


def walk_forward(config_path: str, name: str, grid: dict, data_dir: str, train: int = 252,
                 test: int = 63, anchored: bool = False, start: str | None = None,
                 end: str | None = None, workers: int | None = None, state_dir=None,
                 signals_db=None) -> WalkForward:
    res = sweep(config_path, name, grid, data_dir, start, end, workers, state_dir, signals_db=signals_db)
    return walk_forward_from(res, train, test, anchored)
