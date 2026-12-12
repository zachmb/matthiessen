"""Event studies: does something happen to a stock's price after a dated signal?

Four rules keep the answer honest:

1. Entry is the OPEN of the first session whose 09:30 open is at or after the time the signal
   became available. An 8-K usable at 16:36 on day d enters at the open of d+1; a 07:00
   pre-market one enters the same day's open. Exit is the close of the H-th trading day
   (H=1 is the close of the entry day).
2. Returns are abnormal: the stock's buy-and-hold return minus the benchmark's over the same
   span (SPY, or the equal-weight return of the universe).
3. Events are sorted into quantiles with breakpoints from the trailing 365 days of EARLIER
   events only. Full-sample breakpoints use the future and are never used here.
4. The calendar-time portfolio is the real test: every day hold the top-quantile events entered
   in the last H days (equal weight) against the bottom quantile, and judge the daily
   long-short return net of costs. Event-level averages overstate significance because
   events cluster in time; a daily portfolio return series does not have that problem.

Timestamps are naive America/New_York. Daily bars are identified by their date. Standard
library only, and sized for thousands of symbols (compact arrays, no per-bar objects).
"""
from __future__ import annotations

import csv
import math
import statistics
from array import array
from bisect import bisect_left, bisect_right, insort
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from ..types import Bar
from .portfolio import perf_stats, yearly_table

MARKET_OPEN = time(9, 30)
MAX_ENTRY_GAP_DAYS = 10         # skip an event if the symbol's next bar is further away than this
DELIST_GAP_DAYS = 7             # a symbol whose bars end this long before the panel's is "gone"


# ---- events -----------------------------------------------------------------------------

@dataclass(frozen=True)
class Event:
    symbol: str
    available_ts: datetime      # when the signal could first be acted on
    value: float
    meta: dict = field(default_factory=dict, compare=False, hash=False)


def store_symbols(store, kind: str) -> list[str]:
    """Every symbol with a signal of this kind."""
    # Walk the distinct symbols through the (symbol, kind, ts) index instead of scanning the
    # table: on a large store this reads a few MB instead of the whole file.
    rows = store.db.execute(
        "WITH RECURSIVE s(sym) AS (SELECT min(symbol) FROM signals UNION ALL "
        "SELECT (SELECT min(symbol) FROM signals WHERE symbol > s.sym) FROM s WHERE s.sym IS NOT NULL) "
        "SELECT sym FROM s WHERE sym IS NOT NULL AND "
        "EXISTS (SELECT 1 FROM signals WHERE symbol = s.sym AND kind = ?)", (kind,)).fetchall()
    return sorted(r[0] for r in rows)


def load_events(store, kind: str, symbols=None, start: datetime | None = None,
                end: datetime | None = None) -> list[Event]:
    """Events of one kind from a SignalStore, oldest first. `symbols` limits the lookup (default:
    every symbol that has the signal)."""
    start = start or datetime(1900, 1, 1)
    end = end or datetime(2999, 1, 1)
    out = []
    for sym in (sorted(symbols) if symbols is not None else store_symbols(store, kind)):
        for ts, value, meta in store.query(sym, kind, start, end):
            if value is None or math.isnan(value):
                continue
            out.append(Event(sym.upper(), ts, float(value), meta or {}))
    out.sort(key=lambda e: (e.available_ts, e.symbol))
    return out


# ---- point-in-time quantiles --------------------------------------------------------------

class TrailingBreakpoints:
    """Rank a value against the values seen in the trailing window, using only the past.

    rank(ts, v) compares v with values added at times strictly before ts and no older than
    ts - window. Values added at the same ts are not visible to each other, so two companies
    reporting in the same minute cannot inform each other's bucket. Times must not go backwards.
    """

    def __init__(self, window: timedelta = timedelta(days=365), min_count: int = 30):
        self.window = window
        self.min_count = max(1, int(min_count))
        self._live: deque = deque()         # (ts, value), oldest first
        self._sorted: list[float] = []
        self._pending: list = []            # added, but not yet strictly in the past

    def __len__(self) -> int:
        return len(self._sorted)

    def _advance(self, ts: datetime) -> None:
        if self._pending and self._pending[0][0] < ts:
            keep = []
            for p in self._pending:
                if p[0] < ts:
                    self._live.append(p)
                    insort(self._sorted, p[1])
                else:
                    keep.append(p)
            self._pending = keep
        cutoff = ts - self.window
        while self._live and self._live[0][0] < cutoff:
            _, v = self._live.popleft()
            del self._sorted[bisect_left(self._sorted, v)]

    def add(self, ts: datetime, value: float) -> None:
        self._pending.append((ts, float(value)))

    def rank(self, ts: datetime, value: float) -> float | None:
        """Percentile of `value` in [0, 1] (ties count half), or None with too little history."""
        self._advance(ts)
        n = len(self._sorted)
        if n < self.min_count:
            return None
        lo, hi = bisect_left(self._sorted, value), bisect_right(self._sorted, value)
        return (lo + 0.5 * (hi - lo)) / n


def bucket(pct: float, n_quantiles: int) -> int:
    """Percentile -> quantile index, 0 = lowest ... n_quantiles-1 = highest."""
    return min(n_quantiles - 1, int(pct * n_quantiles))


def assign_quantiles(events: list[Event], n_quantiles: int = 5, window_days: int = 365,
                     min_history: int = 30) -> list[tuple[float, int] | None]:
    """(percentile, quantile) for each event from trailing breakpoints, or None where fewer than
    `min_history` earlier events exist in the window. `events` must be sorted by time."""
    bp = TrailingBreakpoints(timedelta(days=window_days), min_history)
    out = []
    for e in events:
        pct = bp.rank(e.available_ts, e.value)
        out.append(None if pct is None else (pct, bucket(pct, n_quantiles)))
        bp.add(e.available_ts, e.value)
    return out


# ---- prices -------------------------------------------------------------------------------

class Series:
    """One symbol's daily bars as compact arrays. `days` holds date ordinals, ascending."""
    __slots__ = ("symbol", "days", "open", "close")

    def __init__(self, symbol: str, days, opens, closes):
        self.symbol, self.days, self.open, self.close = symbol, days, opens, closes

    def __len__(self) -> int:
        return len(self.days)


def _columns(path: Path):
    from ..data import read_columns
    return read_columns(path)


def _read_series(path: Path, symbol: str, lo: int, hi: int, cache: dict) -> Series:
    days, opens, closes = array("i"), array("d"), array("d")
    cols = None
    if path.suffix == ".parquet":
        from ..data import read_symbol
        rows = ((b.ts.date().toordinal(), b.open, b.close) for b in read_symbol(path, symbol))
    elif (cols := _columns(path)) is not None:
        base = date(1970, 1, 1).toordinal()
        rows = zip((t // 86400 + base for t in cols[0]), cols[1], cols[4])
    else:
        def gen():
            with path.open() as f:
                for r in csv.DictReader(f):
                    k = r["ts"][:10]
                    d = cache.get(k)
                    if d is None:
                        d = cache[k] = date.fromisoformat(k).toordinal()
                    try:
                        yield d, float(r["open"]), float(r["close"])
                    except (TypeError, ValueError):
                        continue
        rows = gen()
    last = 0
    for d, o, c in rows:
        if d < lo or d > hi or d <= last or not (o > 0 and c > 0):   # also drops NaN and duplicates
            continue
        days.append(d); opens.append(o); closes.append(c)
        last = d
    return Series(symbol, days, opens, closes)


class PricePanel:
    """Daily opens and closes for many symbols."""

    def __init__(self, series: dict[str, Series], loader=None):
        self.series = {k: v for k, v in series.items() if len(v)}
        self._loader = loader
        self.files: dict[str, Path] = {}     # symbol -> CSV it was read from (lets results be cached)
        cal = set()
        for s in self.series.values():
            cal.update(s.days)
        self.calendar: list[int] = sorted(cal)
        self.last_day: int = self.calendar[-1] if self.calendar else 0

    @classmethod
    def from_dir(cls, prices_dir: str | Path, symbols=None, start: datetime | None = None,
                 end: datetime | None = None) -> "PricePanel":
        d = Path(prices_dir)
        files = {p.stem.upper(): p for p in sorted(d.glob("*.parquet")) + sorted(d.glob("*.csv"))}
        if symbols is not None:
            want = {s.upper() for s in symbols}
            files = {s: p for s, p in files.items() if s in want}
        lo = start.date().toordinal() if start else 0
        hi = end.date().toordinal() if end else 10 ** 7
        cache: dict[str, int] = {}
        series = {s: _read_series(p, s, lo, hi, cache) for s, p in files.items()}

        def loader(symbol):
            from ..data import read_symbol
            return list(read_symbol(files[symbol], symbol))
        panel = cls(series, loader)
        panel.files = {s: p for s, p in files.items() if p.suffix == ".csv"}
        return panel

    @classmethod
    def from_bars(cls, bars_by_symbol: dict[str, list[Bar]]) -> "PricePanel":
        series = {}
        for sym, bars in bars_by_symbol.items():
            bars = sorted(bars, key=lambda b: b.ts)
            series[sym.upper()] = Series(sym.upper(), array("i", (b.ts.date().toordinal() for b in bars)),
                                         array("d", (b.open for b in bars)), array("d", (b.close for b in bars)))
        upper = {k.upper(): v for k, v in bars_by_symbol.items()}
        return cls(series, lambda symbol: list(upper[symbol]))

    def bars(self, symbol: str) -> list[Bar]:
        """Full bars for one symbol (only needed by the spread estimator)."""
        return self._loader(symbol) if self._loader else []


def entry_index(series: Series, available_ts: datetime, lag: int = 0) -> int | None:
    """Index of the bar whose open is the entry: the first session opening at or after
    `available_ts`, plus `lag` extra sessions. None if there is no such bar (or the symbol's
    next bar is more than MAX_ENTRY_GAP_DAYS away, i.e. it was not trading)."""
    d = available_ts.date().toordinal()
    days = series.days
    i = bisect_left(days, d) if available_ts.time() <= MARKET_OPEN else bisect_right(days, d)
    if i >= len(days) or days[i] - d > MAX_ENTRY_GAP_DAYS:
        return None
    i += lag
    return i if i < len(days) else None


# ---- universe -----------------------------------------------------------------------------

class Universe:
    """Point-in-time membership from a CSV with columns date,symbol. Membership on date d was
    decided with data through d-1, so it is safe to use for a trade at d's open. A date with no
    rows of its own uses the latest earlier date in the file (monthly files work)."""

    def __init__(self, rows):
        by_sym: dict[str, set] = {}
        dates = set()
        for d, sym in rows:
            dates.add(d)
            by_sym.setdefault(sym.upper(), set()).add(d)
        self._dates = sorted(dates)
        self._member = {s: array("i", sorted(v)) for s, v in by_sym.items()}

    @classmethod
    def from_csv(cls, path: str | Path) -> "Universe":
        cache: dict[str, int] = {}

        def rows():
            import gzip
            opener = gzip.open if str(path).endswith(".gz") else open
            with opener(path, "rt") as f:
                for r in csv.DictReader(f):
                    k = r["date"][:10]
                    d = cache.get(k)
                    if d is None:
                        d = cache[k] = date.fromisoformat(k).toordinal()
                    yield d, r["symbol"].strip()
        return cls(rows())

    @property
    def symbols(self) -> list[str]:
        return sorted(self._member)

    def member_mask(self, symbol: str, days) -> list[bool]:
        """contains(symbol, d) for each of `days` (ascending ordinals), in one pass."""
        m = self._member.get(symbol)
        if m is None:
            return [False] * len(days)
        members, snaps, out = set(m), self._dates, []
        i, n, cur = -1, len(snaps), None
        for d in days:
            while i + 1 < n and snaps[i + 1] <= d:
                i += 1
                cur = snaps[i] in members
            out.append(bool(cur) if i >= 0 else False)
        return out

    def contains(self, symbol: str, day: int | date) -> bool:
        day = day.toordinal() if isinstance(day, date) else day
        m = self._member.get(symbol)
        if m is None:
            return False
        i = bisect_right(self._dates, day) - 1
        if i < 0:
            return False
        u = self._dates[i]
        j = bisect_left(m, u)
        return j < len(m) and m[j] == u


# ---- benchmark ----------------------------------------------------------------------------

class Benchmark:
    """A price level at each day's open and close, so a return over any span is one division."""

    def __init__(self, name: str, days: list[int], open_level: list[float], close_level: list[float]):
        self.name, self.days, self.open_level, self.close_level = name, days, open_level, close_level

    def cum(self, day0: int, day1: int) -> float:
        """Return from the open of day0 to the close of day1."""
        if not self.days:
            return 0.0
        i0 = bisect_right(self.days, day0) - 1
        i1 = bisect_right(self.days, day1) - 1
        if i1 < 0:
            return 0.0
        if i0 < 0:
            base = self.open_level[0]
        elif self.days[i0] == day0:
            base = self.open_level[i0]
        else:                                   # benchmark did not trade that day: last close
            base = self.close_level[i0]
        return self.close_level[i1] / base - 1.0

    def ret(self, day: int, from_open: bool = False) -> float:
        """Close-to-close return on `day` (or open-to-close with from_open). 0 if not traded."""
        i = bisect_left(self.days, day)
        if i >= len(self.days) or self.days[i] != day:
            return 0.0
        if from_open:
            return self.close_level[i] / self.open_level[i] - 1.0
        return self.close_level[i] / self.close_level[i - 1] - 1.0 if i > 0 else 0.0


def symbol_benchmark(panel: PricePanel, symbol: str) -> Benchmark:
    s = panel.series.get(symbol.upper())
    if s is None:
        raise FileNotFoundError(f"benchmark {symbol!r} has no prices; use --benchmark ew or add {symbol}.csv")
    return Benchmark(symbol.upper(), list(s.days), list(s.open), list(s.close))


def equal_weight_benchmark(panel: PricePanel, universe: Universe | None = None) -> Benchmark:
    """Equal-weight daily return of every symbol (in the universe that day, if one is given)."""
    cc: dict[int, list] = {}
    oc: dict[int, list] = {}
    for sym, s in panel.series.items():
        days, o, c = s.days, s.open, s.close
        mask = universe.member_mask(sym, days) if universe is not None else None
        if mask is not None and not any(mask):
            continue
        for i in range(len(days)):
            d = days[i]
            if mask is not None and not mask[i]:
                continue
            a = oc.get(d)
            if a is None:
                a = oc[d] = [0.0, 0]
            a[0] += c[i] / o[i] - 1.0
            a[1] += 1
            if i > 0:
                b = cc.get(d)
                if b is None:
                    b = cc[d] = [0.0, 0]
                b[0] += c[i] / c[i - 1] - 1.0
                b[1] += 1
    level, opens, closes = 1.0, [], []
    for d in panel.calendar:
        b, a = cc.get(d), oc.get(d)
        level *= 1.0 + (b[0] / b[1] if b else 0.0)
        closes.append(level)
        opens.append(level / (1.0 + (a[0] / a[1] if a else 0.0)))
    return Benchmark("ew", list(panel.calendar), opens, closes)


def make_benchmark(panel: PricePanel, spec: str = "ew", universe: Universe | None = None) -> Benchmark:
    return equal_weight_benchmark(panel, universe) if spec.lower() == "ew" else symbol_benchmark(panel, spec)


# ---- the study ----------------------------------------------------------------------------

@dataclass
class EventResult:
    event: Event
    pct: float                  # trailing percentile of the signal value
    quantile: int               # 0 = lowest
    series: Series = field(repr=False)
    i0: int                     # index of the entry bar in `series`
    raw: list[float]            # buy-and-hold return from the entry open to the close of day k+1
    abn: list[float]            # the same, minus the benchmark
    car: dict[int, float | None]

    @property
    def entry_date(self) -> date:
        return date.fromordinal(self.series.days[self.i0])


@dataclass
class Study:
    results: list[EventResult]
    horizons: list[int]
    n_quantiles: int
    benchmark: Benchmark
    panel: PricePanel = field(repr=False)
    counts: dict


def event_study(events: list[Event], panel: PricePanel, horizons=(1, 5, 20, 60), n_quantiles: int = 5,
                benchmark: Benchmark | str = "ew", universe: Universe | None = None,
                start: datetime | None = None, window_days: int = 365, min_history: int = 30,
                entry_lag: int = 0) -> Study:
    """Locate each event's entry, bucket it with trailing breakpoints, and measure abnormal
    returns to each horizon.

    Pass events from at least `window_days` before `start` so the first reported events already
    have breakpoints; events before `start` feed the breakpoints but are not reported.
    `entry_lag=1` enters one session later, which is what a daily-bar engine strategy that
    decides at the close can actually do.
    """
    horizons = sorted(int(h) for h in horizons)
    hmax = horizons[-1]
    bench = make_benchmark(panel, benchmark, universe) if isinstance(benchmark, str) else benchmark
    events = sorted(events, key=lambda e: (e.available_ts, e.symbol))
    counts = {"loaded": len(events), "no_price": 0, "not_in_universe": 0, "eligible": 0,
              "before_start": 0, "no_breakpoints": 0, "measured": 0}

    located = []
    for e in events:
        s = panel.series.get(e.symbol)
        i0 = entry_index(s, e.available_ts, entry_lag) if s is not None else None
        if i0 is None:
            counts["no_price"] += 1
        elif universe is not None and not universe.contains(e.symbol, s.days[i0]):
            counts["not_in_universe"] += 1
        else:
            located.append((e, s, i0))
    counts["eligible"] = len(located)
    ranks = assign_quantiles([e for e, _, _ in located], n_quantiles, window_days, min_history)

    results = []
    for (e, s, i0), rk in zip(located, ranks):
        if start is not None and e.available_ts < start:
            counts["before_start"] += 1
            continue
        if rk is None:
            counts["no_breakpoints"] += 1
            continue
        n = min(hmax, len(s) - i0)
        o, d0 = s.open[i0], s.days[i0]
        raw = [s.close[i0 + k] / o - 1.0 for k in range(n)]
        abn = [raw[k] - bench.cum(d0, s.days[i0 + k]) for k in range(n)]
        # A symbol that stops trading mid-hold (delisting) keeps its return to the last bar and
        # earns the benchmark after that. An event cut off by the end of the sample is dropped
        # for the horizons it cannot reach.
        gone = s.days[-1] < panel.last_day - DELIST_GAP_DAYS
        car = {h: (abn[h - 1] if n >= h else (abn[-1] if gone else None)) for h in horizons}
        results.append(EventResult(e, rk[0], rk[1], s, i0, raw, abn, car))
    counts["measured"] = len(results)
    return Study(results, horizons, n_quantiles, bench, panel, counts)


def quantile_table(study: Study) -> list[dict]:
    """Per quantile: count, and for each horizon the number of events, mean and median abnormal
    return and hit rate (share of events with a positive abnormal return)."""
    rows = []
    for q in range(study.n_quantiles):
        rs = [r for r in study.results if r.quantile == q]
        row = {"quantile": q + 1, "count": len(rs),
               "mean_value": statistics.fmean(r.event.value for r in rs) if rs else None, "horizons": {}}
        for h in study.horizons:
            xs = [r.car[h] for r in rs if r.car[h] is not None]
            row["horizons"][h] = {
                "n": len(xs),
                "mean": statistics.fmean(xs) if xs else None,
                "median": statistics.median(xs) if xs else None,
                "hit": sum(x > 0 for x in xs) / len(xs) if xs else None,
            }
        rows.append(row)
    return rows


def car_paths(study: Study) -> dict:
    """Mean abnormal return from the entry open to the close of each day, top vs bottom quantile.
    Index 0 is the entry open (0 by definition); index k is the close of the k-th trading day."""
    hmax = study.horizons[-1]
    out = {}
    for name, q in (("top", study.n_quantiles - 1), ("bottom", 0)):
        rs = [r for r in study.results if r.quantile == q]
        path = [0.0]
        for k in range(hmax):
            xs = [r.abn[k] for r in rs if len(r.abn) > k]
            path.append(statistics.fmean(xs) if xs else None)
        out[name] = path
    out["spread"] = [None if a is None or b is None else a - b for a, b in zip(out["top"], out["bottom"])]
    return out


# ---- costs --------------------------------------------------------------------------------

class CostModel:
    """One-way trading cost in basis points for a symbol on a day.

    If mtc.research.spread provides estimate_half_spread_bps(bars, window) -> {date: bps} (or a
    list of (date, bps) pairs), the cost is the latest estimate dated strictly before the trade plus `impact_bps`. Otherwise
    (or for a symbol with no estimate) it is the flat `flat_bps`.
    """

    def __init__(self, panel: PricePanel | None = None, flat_bps: float = 20.0, impact_bps: float = 5.0,
                 window: int = 21, use_spread: bool = True, estimator=None):
        self.panel, self.flat_bps, self.impact_bps, self.window = panel, float(flat_bps), float(impact_bps), window
        self._est = estimator
        self._cache_tag = None      # set when the default estimator is used: its results are cached on disk
        if self._est is None and use_spread and panel is not None:
            try:
                from functools import partial
                from .spread import estimate_half_spread_bps
                # "cs-neg": plain Corwin-Schultz (negatives zeroed daily) reads ~35 bps for megacaps
                # whose real half spread is ~1 bp, which would make every strategy look too costly
                self._est = partial(estimate_half_spread_bps, method="cs-neg")
                self._cache_tag = f"spread-cs-neg-w{int(window)}-v1"
            except Exception:
                self._est = None
        self._cache: dict[str, tuple[list[int], list[float]] | None] = {}
        self.n_flat = self.n_spread = self.n_failed = 0     # n_failed: symbols the estimator raised on

    @property
    def description(self) -> str:
        if self._est is None:
            return f"flat {self.flat_bps:g} bps per side"
        return (f"estimated half-spread + {self.impact_bps:g} bps impact per side "
                f"({self.n_spread} trades; flat {self.flat_bps:g} bps for {self.n_flat} without an estimate"
                + (f"; the estimator failed on {self.n_failed} symbols" if self.n_failed else "") + ")")

    def _compute(self, symbol: str):
        raw = self._est(self.panel.bars(symbol), self.window) or {}
        pairs = []
        for k, v in (raw.items() if hasattr(raw, "items") else raw):    # {date: bps} or [(date, bps)]
            if v is None or math.isnan(v):
                continue
            v = max(float(v), 2.0)                               # floor: 2 bps per side
            if isinstance(k, str):
                k = date.fromisoformat(k[:10])
            elif isinstance(k, datetime):
                k = k.date()
            pairs.append((k.toordinal(), max(0.0, float(v))))
        pairs.sort()
        return ([p[0] for p in pairs], [p[1] for p in pairs]) if pairs else None

    def _estimates(self, symbol: str):
        if symbol not in self._cache:
            out = None
            try:
                path = getattr(self.panel, "files", {}).get(symbol) if self._cache_tag else None
                if path is not None:
                    from ..data import cached_derived
                    out = cached_derived(path, self._cache_tag, lambda: self._compute(symbol))
                else:
                    out = self._compute(symbol)
            except Exception:
                out = None
                self.n_failed += 1
            self._cache[symbol] = out
        return self._cache[symbol]

    def bps(self, symbol: str, day: int) -> float:
        if self._est is not None:
            est = self._estimates(symbol)
            if est is not None:
                i = bisect_left(est[0], day) - 1          # strictly before the trade date
                if i >= 0:
                    self.n_spread += 1
                    return est[1][i] + self.impact_bps
        self.n_flat += 1
        return self.flat_bps


# ---- calendar-time portfolio ---------------------------------------------------------------

@dataclass
class CalendarResult:
    hold: int
    dates: list[date]
    long: list[float]               # gross daily return of the long book
    short: list[float]              # gross daily return of the stocks in the short book
    long_short: list[float]         # long - short, per $1 on each side
    long_short_net: list[float]     # after entry/exit costs on both sides and borrow on the short
    long_net: list[float]
    long_excess_net: list[float]    # long book net of costs, minus the benchmark
    n_long: list[int]
    n_short: list[int]
    stats: dict
    yearly: list[dict]
    avg_long: float
    avg_short: float
    turnover_long: float            # one-way, annualized (1.0 = the book is replaced once a year)
    turnover_short: float
    cost_description: str


def _positions(results: list[EventResult], quantile: int, hold: int):
    """One (series, first, last) holding per symbol and stretch; overlapping or back-to-back
    events in the same symbol extend the holding instead of doubling it."""
    by_sym: dict[str, list] = {}
    for r in results:
        if r.quantile == quantile:
            by_sym.setdefault(r.event.symbol, []).append(r)
    out = []
    for rs in by_sym.values():
        rs.sort(key=lambda r: r.i0)
        s, cur = rs[0].series, None
        for r in rs:
            last = min(r.i0 + hold - 1, len(s) - 1)
            if cur is not None and r.i0 <= cur[1] + 1:
                cur[1] = max(cur[1], last)
            else:
                cur = [r.i0, last]
                out.append((s, cur))
    return out


def _book(positions, bench: Benchmark, costs: CostModel):
    """day -> [sum return, names, sum cost, sum benchmark return, entries + exits]."""
    acc: dict[int, list] = {}
    for s, (i0, i1) in positions:
        days, o, c = s.days, s.open, s.close
        for i in range(i0, i1 + 1):
            d = days[i]
            a = acc.get(d)
            if a is None:
                a = acc[d] = [0.0, 0, 0.0, 0.0, 0]
            first = i == i0
            a[0] += c[i] / o[i] - 1.0 if first else c[i] / c[i - 1] - 1.0
            a[1] += 1
            a[3] += bench.ret(d, from_open=first)
            if first:
                a[2] += costs.bps(s.symbol, d) / 1e4
                a[4] += 1
            if i == i1:
                a[2] += costs.bps(s.symbol, d) / 1e4
                a[4] += 1
    return acc


def calendar_time(study: Study, hold: int, costs: CostModel | None = None,
                  borrow_bps_annual: float = 0.0) -> CalendarResult:
    """Daily returns of: long every top-quantile event entered in the last `hold` trading days,
    short every bottom-quantile one, equal weight, rebalanced daily.

    Costs: each name pays its one-way cost (in bps of its weight) on the day it enters and on
    the day it leaves; shorts also pay `borrow_bps_annual` / 252 a day. The cost of the small
    daily rebalancing trades that keep the book equal-weight is not charged. Days with an empty
    book count as a 0% return for that side (the money sat in cash).
    """
    costs = costs or CostModel(study.panel, use_spread=False)
    hold = int(hold)
    top, bottom = study.n_quantiles - 1, 0
    books = [_book(_positions(study.results, q, hold), study.benchmark, costs) for q in (top, bottom)]
    active = sorted(set(books[0]) | set(books[1]))
    borrow = borrow_bps_annual / 1e4 / 252.0
    res = CalendarResult(hold, [], [], [], [], [], [], [], [], [], {}, [], 0.0, 0.0, 0.0, 0.0, "")
    if not active:
        return res
    cal = study.panel.calendar
    days = cal[bisect_left(cal, active[0]):bisect_right(cal, active[-1])]
    trades = [0.0, 0.0]
    for d in days:
        side = []
        for k, book in enumerate(books):
            a = book.get(d)
            if a is None:
                side.append((0.0, 0.0, 0.0, 0))
            else:
                side.append((a[0] / a[1], a[2] / a[1], a[3] / a[1], a[1]))
                trades[k] += a[4] / a[1]
        (lr, lc, lb, ln), (sr, sc, _, sn) = side
        short_cost = sc + (borrow if sn else 0.0)
        res.dates.append(date.fromordinal(d))
        res.long.append(lr)
        res.short.append(sr)
        res.long_short.append(lr - sr)
        res.long_short_net.append(lr - lc - sr - short_cost)
        res.long_net.append(lr - lc)
        res.long_excess_net.append(lr - lc - lb)
        res.n_long.append(ln)
        res.n_short.append(sn)
    n = len(days)
    for name in ("long", "short", "long_short", "long_short_net", "long_net", "long_excess_net"):
        res.stats[name] = perf_stats(getattr(res, name), lags=hold)
    res.avg_long = sum(res.n_long) / n
    res.avg_short = sum(res.n_short) / n
    res.turnover_long = trades[0] / 2.0 / n * 252.0
    res.turnover_short = trades[1] / 2.0 / n * 252.0
    gross = {r["year"]: r for r in yearly_table(res.dates, res.long_short)}
    excess = {r["year"]: r for r in yearly_table(res.dates, res.long_excess_net)}
    for row in yearly_table(res.dates, res.long_short_net, n_long=res.n_long, n_short=res.n_short):
        y = row["year"]
        res.yearly.append({"year": y, "days": row["days"], "ls_gross": gross[y]["ann_return"],
                           "ls_net": row["ann_return"], "ls_net_sharpe": row["sharpe"],
                           "long_excess_net": excess[y]["ann_return"],
                           "long_excess_net_sharpe": excess[y]["sharpe"],
                           "n_long": row["n_long"], "n_short": row["n_short"]})
    res.cost_description = costs.description
    return res


# ---- report -------------------------------------------------------------------------------

def build_report(study: Study, cal: CalendarResult, config: dict | None = None) -> dict:
    """Everything the CLI prints, as plain JSON-able data (plus the daily series for plotting)."""
    return {
        "config": config or {},
        "counts": study.counts,
        "horizons": study.horizons,
        "n_quantiles": study.n_quantiles,
        "benchmark": study.benchmark.name,
        "quantiles": [{**row, "horizons": {str(h): v for h, v in row["horizons"].items()}}
                      for row in quantile_table(study)],
        "car_paths": car_paths(study),
        "calendar_time": {
            "hold": cal.hold, "stats": cal.stats, "yearly": cal.yearly,
            "avg_long": cal.avg_long, "avg_short": cal.avg_short,
            "turnover_long": cal.turnover_long, "turnover_short": cal.turnover_short,
            "costs": cal.cost_description,
            "daily": {"dates": [d.isoformat() for d in cal.dates], "long": cal.long, "short": cal.short,
                      "long_short": cal.long_short, "long_short_net": cal.long_short_net,
                      "long_excess_net": cal.long_excess_net, "n_long": cal.n_long, "n_short": cal.n_short},
        },
    }


def _pct(x, width: int = 7, digits: int = 2) -> str:
    return f"{'n/a':>{width}}" if x is None else f"{x * 100:>{width - 1}.{digits}f}%"


def format_report(rep: dict) -> str:
    c, cfg, hs = rep["counts"], rep["config"], rep["horizons"]
    nq = rep["n_quantiles"]
    out = [f"event study: kind={cfg.get('kind', '?')}  benchmark={rep['benchmark']}  "
           f"{cfg.get('start') or 'start'} .. {cfg.get('end') or 'end'}",
           f"events: {c['loaded']} loaded, {c['no_price']} without a price to enter on, "
           f"{c['not_in_universe']} outside the universe, {c['before_start']} before the start "
           f"(breakpoints only), {c['no_breakpoints']} skipped for too little trailing history, "
           f"{c['measured']} measured",
           f"entry: open of the first session at or after the signal"
           + (f" + {cfg['entry_lag']} session(s)" if cfg.get("entry_lag") else "")
           + "; exit: close of day H; returns are buy-and-hold minus the benchmark",
           f"quantiles: {nq}, breakpoints from the trailing {cfg.get('window_days', 365)} days of earlier events only",
           ""]
    head = f"{'q':>3} {'events':>7} {'signal':>9} |" + "|".join(f"{'H=' + str(h):^25}" for h in hs)
    sub = f"{'':>3} {'':>7} {'mean':>9} |" + "|".join(f"{'mean':>8}{'median':>8}{'hit':>8} " for _ in hs)
    out += [head, sub]
    for row in rep["quantiles"]:
        cells = "|".join(f"{_pct(row['horizons'][str(h)]['mean'], 8)}{_pct(row['horizons'][str(h)]['median'], 8)}"
                         f"{_pct(row['horizons'][str(h)]['hit'], 8, 0)} " for h in hs)
        mv = "n/a" if row["mean_value"] is None else f"{row['mean_value']:.3f}"
        out.append(f"{row['quantile']:>3} {row['count']:>7} {mv:>9} |{cells}")
    top, bot = rep["quantiles"][-1], rep["quantiles"][0]
    spread = []
    for h in hs:
        a, b = top["horizons"][str(h)]["mean"], bot["horizons"][str(h)]["mean"]
        spread.append(f"{_pct(None if a is None or b is None else a - b, 8)}{'':>17}")
    out.append(f"{'top - bottom':>21} |" + "|".join(spread))

    paths = rep["car_paths"]
    marks = [k for k in (1, 2, 3, 5, 10, 20, 40, 60, 90, 120, 250) if k < hs[-1]] + [hs[-1]]
    out += ["", "mean abnormal return from the entry open to the close of day k:",
            f"{'day':>8}" + "".join(f"{k:>9}" for k in marks)]
    for name in ("top", "bottom", "spread"):
        out.append(f"{name:>8}" + "".join(f"  {_pct(paths[name][k])}" for k in marks))

    ct = rep["calendar_time"]
    out += ["", f"calendar-time portfolio: hold {ct['hold']} trading days, equal weight, "
                f"long quantile {nq} / short quantile 1",
            f"costs: {ct['costs']}",
            f"{'':<28}{'ann ret':>9}{'ann vol':>9}{'Sharpe':>8}{'NW t':>7}{'max DD':>9}"]
    labels = (("long", "long (gross)"), ("short", "short book (gross)"), ("long_short", "long - short (gross)"),
              ("long_short_net", "long - short (net)"), ("long_net", "long (net)"),
              ("long_excess_net", "long - benchmark (net)"))
    for key, label in labels:
        s = ct["stats"].get(key)
        if s:
            out.append(f"{label:<28}{_pct(s['ann_return'], 9)}{_pct(s['ann_vol'], 9)}{s['sharpe']:>8.2f}"
                       f"{s['nw_t']:>7.2f}{_pct(s['max_drawdown'], 9)}")
    days = ct["stats"].get("long_short", {}).get("days", 0)
    out += [f"{days} days; Newey-West lags = {ct['hold']}; names held on average: {ct['avg_long']:.1f} long, "
            f"{ct['avg_short']:.1f} short; one-way turnover per year: {ct['turnover_long']:.1f}x long, "
            f"{ct['turnover_short']:.1f}x short",
            "", "by year (annualized; a decaying edge shows up here):",
            f"{'year':>6}{'days':>6}{'L-S gross':>11}{'L-S net':>10}{'Sharpe':>8}{'L-bench net':>13}{'Sharpe':>8}"
            f"{'long':>7}{'short':>7}"]
    for y in ct["yearly"]:
        out.append(f"{y['year']:>6}{y['days']:>6}{_pct(y['ls_gross'], 11)}{_pct(y['ls_net'], 10)}"
                   f"{y['ls_net_sharpe']:>8.2f}{_pct(y['long_excess_net'], 13)}{y['long_excess_net_sharpe']:>8.2f}"
                   f"{y['n_long']:>7.1f}{y['n_short']:>7.1f}")
    return "\n".join(out)


def run_event_study(store, panel: PricePanel, kind: str, universe: Universe | None = None,
                    horizons=(1, 5, 20, 60), n_quantiles: int = 5, benchmark: str = "ew",
                    cost_bps: float = 20.0, impact_bps: float = 5.0, use_spread: bool = True,
                    borrow_bps_annual: float = 0.0, start: datetime | None = None,
                    end: datetime | None = None, hold: int | None = None, window_days: int = 365,
                    min_history: int = 30, entry_lag: int = 0):
    """Load -> study -> calendar-time portfolio -> report. Returns (report dict, Study, CalendarResult)."""
    horizons = sorted(int(h) for h in horizons)
    hold = int(hold or horizons[-1])
    warm = start - timedelta(days=window_days) if start else None
    symbols = sorted(set(universe.symbols) & set(store_symbols(store, kind))) if universe is not None else None
    events = load_events(store, kind, symbols, warm, end)
    study = event_study(events, panel, horizons, n_quantiles, benchmark, universe, start,
                        window_days, min_history, entry_lag)
    cal = calendar_time(study, hold, CostModel(panel, cost_bps, impact_bps, use_spread=use_spread),
                        borrow_bps_annual)
    config = {"kind": kind, "start": start.date().isoformat() if start else None,
              "end": end.date().isoformat() if end else None, "horizons": horizons, "hold": hold,
              "window_days": window_days, "min_history": min_history, "entry_lag": entry_lag,
              "cost_bps": cost_bps, "impact_bps": impact_bps, "borrow_bps_annual": borrow_bps_annual}
    return build_report(study, cal, config), study, cal
