"""Purged, embargoed k-fold cross-validation (López de Prado, Advances in Financial ML, ch. 7).

Financial labels span time: a label made at t from returns up to t+h overlaps every sample
whose window intersects [t, t+h]. Ordinary k-fold then trains on information from the test
period. Purging drops training samples whose label window overlaps the test fold's window;
the embargo also drops samples right after each test fold, where serial correlation leaks.
"""
from __future__ import annotations

from typing import Iterator, Sequence


def purged_kfold(starts: Sequence, ends: Sequence, n_splits: int = 5,
                 embargo: float = 0.01) -> Iterator[tuple[list[int], list[int]]]:
    """Yield (train_indices, test_indices).

    starts[i] / ends[i]: when sample i's features are observed and when its label is known
    (anything comparable: datetimes, ints). Samples must be sorted by start. Test folds are
    contiguous. `embargo` is the fraction of all samples dropped right after each test fold.
    """
    n = len(starts)
    if n != len(ends):
        raise ValueError("starts and ends must be the same length")
    if n_splits < 2 or n_splits > n:
        raise ValueError(f"n_splits must be between 2 and the number of samples ({n})")
    if any(ends[i] < starts[i] for i in range(n)):
        raise ValueError("every label must end at or after it starts")
    if any(starts[i] > starts[i + 1] for i in range(n - 1)):
        raise ValueError("samples must be sorted by start time")
    h = int(round(embargo * n))
    fold = [n // n_splits + (1 if k < n % n_splits else 0) for k in range(n_splits)]
    a = 0
    for size in fold:
        test = list(range(a, a + size))
        t0, t1 = starts[test[0]], max(ends[i] for i in test)
        embargoed = set(range(a + size, min(n, a + size + h)))
        train = [i for i in range(n)
                 if not (a <= i < a + size)
                 and not (starts[i] <= t1 and ends[i] >= t0)     # purge: label overlaps test window
                 and i not in embargoed]
        yield train, test
        a += size
