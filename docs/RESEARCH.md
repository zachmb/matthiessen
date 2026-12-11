# Research: is your backtest real?

If you try enough parameter settings, one of them will look great by luck. These tools tell
you how much of a result is skill and how much is the best of many lucky tries. Read
[Statistics & Overfitting](https://matthtc.com/statistics.html) for the math.

## Sweep: try a grid of parameters

```sh
mtc sweep my-strategy --grid "lookback=10,20,40 entry_z=0.5,1,1.5"
```

Every combination is a full backtest through the real engine (same gateway, risk checks and
simulated fills as paper trading), run in parallel on every core of the machine. It prints the
top 10 by Sharpe, then two numbers that matter more:

- **Deflated Sharpe**: the probability that the best combination's Sharpe beats what the best
  of that many *worthless* strategies would show. Under 95% means you can't tell it from luck.
- **PBO (probability of backtest overfitting)**: the history is cut into 16 blocks, and for
  every way of picking half of them, the best combination on that half is checked on the other
  half. PBO is how often the "winner" lands in the bottom half. Over ~20% is a warning; near
  50% means picking the best combination is no better than picking at random.

Every sweep is recorded in `state/sweeps/<strategy>.json`, and the trial count **adds up**
across sweeps. Trying more settings later still counts against you. `mtc review` uses this
count, so a strategy picked from 500 tries needs a much higher Sharpe to pass than one tested once.

## Walk-forward: choose on the past, test on the future

```sh
mtc walkforward my-strategy --grid "lookback=10,20,40" --train 252 --test 63
```

For each window: pick the best parameters using only the previous `--train` days, then trade
them on the next `--test` days. The stitched out-of-sample P&L is the closest thing to how the
strategy would have done if you had run it for real. Compare the out-of-sample Sharpe with the
in-sample average: a ratio near 1 is good, near 0 means the in-sample numbers were mostly fit to
noise. `--anchored` makes the training window grow from the start instead of rolling.

## Stats on a live or paper record

```sh
mtc stats my-strategy --db state/paper.db            # PSR and deflated Sharpe
mtc stats my-strategy --db state/paper.db --trials 40
```

- **PSR** is the probability the true Sharpe is above zero, adjusted for how many days you have
  and for skew and fat tails (a strategy that wins small and loses big gets marked down).

## Machine-learning features: purged cross-validation

If you train a model on labels that look ahead (e.g. "return over the next 5 days"), ordinary
k-fold leaks the test period into training. Use `mtc.research.cv.purged_kfold(starts, ends)`:
it removes training samples whose label window overlaps the test fold, plus an embargo right
after each test fold.

```python
from mtc.research.cv import purged_kfold
for train_idx, test_idx in purged_kfold(feature_times, label_end_times, n_splits=5, embargo=0.01):
    ...
```

## What passes review

`mtc review` now also needs a **deflated Sharpe of at least 95%** given your recorded trial
count. Without a sweep record it shows a warning and assumes you tried only one variant. Be
honest: list every variant you tried in your pull request.
