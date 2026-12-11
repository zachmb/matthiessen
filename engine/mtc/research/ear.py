"""Earnings announcement returns (EAR): how the stock itself reacted to the news.

Our SUE compares EPS with the same quarter a year ago, because analyst consensus isn't free. The
market's own reaction is a free, often stronger, measure of the surprise (Brandt, Kishore, Santa-
Clara & Venkatachalam 2008; Chan, Jegadeesh & Lakonishok 1996 use it alongside SUE).

For each announcement in the signal store (kind "sue", whose ts is acceptance + latency):
  day0 = the first session whose close comes after the announcement was available
         (pre-market or intraday news: that day; after the close: the next session)
  EAR  = return from the close of day0-1 to the close of day0, minus the equal-weight return of
         the universe over the same span (or a benchmark symbol)
The EAR signal is available at the close of day0 (+ a few minutes), so trading it starts at the
next open: it never uses the reaction it is measuring.

Written to the store as kind "ear" (value = abnormal return) and "ear_sue" (the EAR's trailing
percentile rank plus SUE's, when both are known: an average of the two ranks, 0..1).
"""
from __future__ import annotations

import bisect
from datetime import datetime, time, timedelta

import numpy as np

from . import factors as F


def _session_index(dates: np.ndarray, ts: datetime) -> int:
    """Index of day0: the first session whose 16:00 close is at or after ts."""
    d = np.datetime64(ts.date())
    i = int(np.searchsorted(dates, d))
    if i < len(dates) and dates[i] == d and ts.time() > time(16, 0):
        i += 1
    return i


def compute(store, panel: F.Panel, mask: np.ndarray | None = None, benchmark: str = "ew",
            sue_kind: str = "sue", latency_min: int = 5) -> list[dict]:
    """One dict per announcement: symbol, announced, available, ear, sue."""
    si = {s: j for j, s in enumerate(panel.symbols)}
    with np.errstate(all="ignore"):
        ret = panel.C / F.shift(panel.C, 1) - 1
    if benchmark == "ew":
        m = mask if mask is not None else ~np.isnan(ret)
        bench = np.nanmean(np.where(m, ret, np.nan), axis=1)
    else:
        bench = ret[:, si[benchmark]]
    rows = store.db.execute("SELECT symbol, ts, value FROM signals WHERE kind=? ORDER BY ts", (sue_kind,)).fetchall()
    out = []
    for sym, ts, sue in rows:
        j = si.get(sym)
        if j is None:
            continue
        avail = datetime.fromisoformat(ts)
        i = _session_index(panel.dates, avail)
        if i < 1 or i >= len(panel.dates):
            continue
        r, b = ret[i, j], bench[i]
        if np.isnan(r) or np.isnan(b):
            continue
        day0 = panel.dates[i].astype(object)
        out.append({"symbol": sym, "available_sue": avail, "day0": day0, "ear": float(r - b), "sue": float(sue),
                    "available": datetime.combine(day0, time(16, 0)) + timedelta(minutes=latency_min)})
    return out


def _trailing_pct(values: list[tuple[datetime, float]], window_days: int = 365, min_n: int = 200) -> list[float | None]:
    """Percentile of each value among values strictly earlier within the trailing window."""
    out, hist_t, hist_v = [], [], []
    import collections
    q = collections.deque()
    srt: list[float] = []
    for t, v in values:
        while q and q[0][0] < t - timedelta(days=window_days):
            _, old = q.popleft()
            srt.pop(bisect.bisect_left(srt, old))
        out.append(bisect.bisect_left(srt, v) / len(srt) if len(srt) >= min_n else None)
        q.append((t, v))
        bisect.insort(srt, v)
    return out


def write(store, events: list[dict], model: str = "ear", prompt_version: str = "v1") -> int:
    """Store kinds "ear" and "ear_sue". Returns rows written."""
    events = sorted(events, key=lambda e: e["available"])
    pe = _trailing_pct([(e["available"], e["ear"]) for e in events])
    ps = _trailing_pct([(e["available"], e["sue"]) for e in events])
    n = 0
    rows = []
    for e, a, b in zip(events, pe, ps):
        iid = f"ear:{e['symbol']}:{e['day0']}"
        ts = e["available"].strftime("%Y-%m-%dT%H:%M:%S.%f")      # the store's format
        meta = '{"day0": "%s", "ear": %.6f, "sue": %.6f}' % (e["day0"], e["ear"], e["sue"])
        rows.append((iid, e["symbol"], "ear", ts, e["ear"], meta, model, prompt_version))
        if a is not None and b is not None:
            rows.append((iid, e["symbol"], "ear_sue", ts, (a + b) / 2, meta, model, prompt_version))
    cols = [r[1] for r in store.db.execute("PRAGMA table_info(signals)")]
    if cols[:8] != ["item_id", "symbol", "kind", "ts", "value", "meta", "model", "prompt_version"]:
        raise RuntimeError(f"unexpected signals table layout: {cols}")
    store.db.executemany(f"INSERT OR REPLACE INTO signals ({', '.join(cols[:8])}) VALUES (?,?,?,?,?,?,?,?)", rows)
    store.db.commit()
    n = len(rows)
    return n
