"""Statistics for judging backtests (see site/statistics.html).

Conventions: inputs are per-period series (daily P&L in dollars or daily returns; Sharpe-type
numbers are scale-free, so either works). `sharpe` is annualized. PSR/DSR work internally with
the per-period Sharpe ratio, as in Bailey & López de Prado (2012, 2014), and return a
probability between 0 and 1.
"""
from __future__ import annotations

import itertools
import math
import statistics
from statistics import NormalDist

EULER_GAMMA = 0.5772156649015329
_N = NormalDist()


def _clean(xs) -> list[float]:
    return [float(x) for x in xs]


def sharpe(xs, periods: int = 252) -> float:
    """Annualized Sharpe ratio of a per-period series (0 if it has no variance)."""
    xs = _clean(xs)
    if len(xs) < 2:
        return 0.0
    sd = statistics.stdev(xs)
    return statistics.fmean(xs) / sd * math.sqrt(periods) if sd > 0 else 0.0


def moments(xs) -> tuple[float, float, float, float]:
    """mean, standard deviation (population), skewness, kurtosis (non-excess: normal = 3)."""
    xs = _clean(xs)
    n = len(xs)
    m = statistics.fmean(xs)
    var = sum((x - m) ** 2 for x in xs) / n
    if var == 0:
        return m, 0.0, 0.0, 3.0
    sd = math.sqrt(var)
    skew = sum((x - m) ** 3 for x in xs) / n / sd ** 3
    kurt = sum((x - m) ** 4 for x in xs) / n / sd ** 4
    return m, sd, skew, kurt


def psr(xs, benchmark: float = 0.0, periods: int = 252) -> float:
    """Probabilistic Sharpe ratio: P(true Sharpe > benchmark) given the sample, adjusting for
    sample length, skewness and fat tails. `benchmark` is annualized."""
    xs = _clean(xs)
    n = len(xs)
    if n < 3:
        raise ValueError(f"need at least 3 observations for PSR, got {n}")
    m, sd, skew, kurt = moments(xs)
    if sd == 0:
        raise ValueError("series has no variance")
    sr = m / sd
    sr_star = benchmark / math.sqrt(periods)
    denom = 1 - skew * sr + (kurt - 1) / 4 * sr ** 2
    if denom <= 0:
        denom = 1e-12
    return _N.cdf((sr - sr_star) * math.sqrt(n - 1) / math.sqrt(denom))


def expected_max_sharpe(n_trials: int, trial_sharpe_var: float) -> float:
    """Expected maximum of n_trials Sharpe ratios that are all truly zero, with the given
    variance across trials (same units as the variance: per-period here).
    E[max] ≈ sqrt(V) [(1-γ) Z⁻¹(1 - 1/N) + γ Z⁻¹(1 - 1/(N e))]."""
    if n_trials < 1:
        raise ValueError("n_trials must be at least 1")
    if n_trials == 1 or trial_sharpe_var <= 0:
        return 0.0
    n = n_trials
    z = (1 - EULER_GAMMA) * _N.inv_cdf(1 - 1 / n) + EULER_GAMMA * _N.inv_cdf(1 - 1 / (n * math.e))
    return math.sqrt(trial_sharpe_var) * z


def deflated_sharpe(xs, n_trials: int, trial_sharpe_var: float | None = None) -> float:
    """Deflated Sharpe ratio: PSR against the Sharpe you'd expect from the best of n_trials
    worthless strategies. `trial_sharpe_var` is the variance of the per-period Sharpe ratios
    across trials; if unknown, the null variance of a Sharpe estimate (1/T) is used."""
    xs = _clean(xs)
    n = len(xs)
    if n < 3:
        raise ValueError(f"need at least 3 observations for DSR, got {n}")
    if trial_sharpe_var is None:
        trial_sharpe_var = 1.0 / n
    sr0 = expected_max_sharpe(n_trials, trial_sharpe_var)       # per-period benchmark
    return psr(xs, benchmark=sr0, periods=1)


def per_period_sharpe(xs) -> float:
    xs = _clean(xs)
    if len(xs) < 2:
        return 0.0
    sd = statistics.pstdev(xs)
    return statistics.fmean(xs) / sd if sd > 0 else 0.0


def pbo(matrix, n_blocks: int = 16) -> dict:
    """Probability of backtest overfitting via combinatorially symmetric cross-validation
    (Bailey, Borwein, López de Prado & Zhu, 2017).

    `matrix` is T rows (periods) × N columns (trials). The rows are cut into `n_blocks`
    contiguous blocks. For every way of choosing half the blocks as in-sample, the trial with
    the best in-sample Sharpe is found and its out-of-sample rank among all trials recorded.
    PBO is the share of splits where that winner lands in the bottom half out of sample.
    Returns {"pbo": float, "logits": [...], "n_splits": int}."""
    rows = [list(map(float, r)) for r in matrix]
    T = len(rows)
    if T == 0:
        raise ValueError("empty matrix")
    N = len(rows[0])
    if N < 2:
        raise ValueError("PBO needs at least 2 trials (columns)")
    if any(len(r) != N for r in rows):
        raise ValueError("every row must have the same number of trials")
    if n_blocks < 2 or n_blocks % 2:
        raise ValueError("n_blocks must be an even number ≥ 2")
    if T < 2 * n_blocks:
        raise ValueError(f"need at least {2 * n_blocks} periods for {n_blocks} blocks, got {T}")

    # per block, per trial: count, sum, sum of squares (so each split is cheap to evaluate)
    size = T // n_blocks
    bounds = [(i * size, (i + 1) * size if i < n_blocks - 1 else T) for i in range(n_blocks)]
    agg = []
    for a, b in bounds:
        cnt = b - a
        s = [0.0] * N
        q = [0.0] * N
        for r in rows[a:b]:
            for j, x in enumerate(r):
                s[j] += x
                q[j] += x * x
        agg.append((cnt, s, q))

    def perf(blocks):
        cnt = sum(agg[k][0] for k in blocks)
        out = []
        for j in range(N):
            s = sum(agg[k][1][j] for k in blocks)
            q = sum(agg[k][2][j] for k in blocks)
            m = s / cnt
            var = max(q / cnt - m * m, 0.0)
            out.append(m / math.sqrt(var) if var > 1e-18 else (math.copysign(1e9, m) if m else 0.0))
        return out

    logits = []
    all_blocks = range(n_blocks)
    for ins in itertools.combinations(all_blocks, n_blocks // 2):
        oos = [k for k in all_blocks if k not in ins]
        p_in, p_out = perf(ins), perf(oos)
        best = max(range(N), key=lambda j: p_in[j])
        # relative rank of the IS winner out of sample: 1..N, ties count half
        below = sum(1 for j in range(N) if p_out[j] < p_out[best])
        ties = sum(1 for j in range(N) if p_out[j] == p_out[best]) - 1
        w = (below + 0.5 * ties + 1) / (N + 1)
        logits.append(math.log(w / (1 - w)))
    return {"pbo": sum(1 for l in logits if l <= 0) / len(logits), "logits": logits, "n_splits": len(logits)}
