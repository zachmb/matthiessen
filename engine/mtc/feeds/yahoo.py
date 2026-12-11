"""Yahoo Finance daily bars. RESEARCH ONLY.

This reads Yahoo's public chart endpoint, which has no contract behind it: it can change or
block us at any time, and Yahoo's terms do not allow redistributing the data. So:

- use it for backtests and research on your own machine, never for live or paper trading
  (production data comes from Alpaca, see mtc/feeds/alpaca.py);
- the files it writes stay local, under engine/data/, which is gitignored. Do not commit or
  share them.

What you get: daily bars, fully split- and dividend-adjusted (a total-return series), stamped at
16:00 New York time of the trading date as a naive datetime (the project convention).

Adjustment: Yahoo's open/high/low/close are already split-adjusted and its `adjclose` is also
dividend-adjusted, so each day's four prices are multiplied by adjclose/close. Volume is left as
Yahoo gives it, which is split-adjusted only. Adjusted history is rewritten by every new dividend,
so record() overwrites files instead of appending.

record() also writes data_dir/raw/SYMBOL.csv with the prices and volume as they actually traded
(splits undone, no dividend adjustment). A point-in-time price or dollar-volume filter must use
those: an adjusted price from 2012 depends on splits and dividends that came later.
"""
from __future__ import annotations

import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from ..data import write_symbol
from ..http import HTTPError, request
from ..types import Bar

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/"
# Yahoo answers 429 to the default urllib agent and to some full browser strings; this one works.
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
NY = "America/New_York"
CLOSE_HOUR = 16
CLAMP_TOLERANCE = 0.01      # high/low off by up to 1% of the open/close is fixed; more drops the row
SPIKE = 0.60                # a one-day move this large that reverses the next day is bad data


@dataclass
class Parsed:
    """One symbol's response: adjusted bars, as-traded bars, and what was wrong with the data."""
    bars: list[Bar] = field(default_factory=list)
    raw: list[Bar] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)


def yahoo_symbol(symbol: str) -> str:
    """Our symbols use a dot for share classes (BRK.B); Yahoo uses a dash (BRK-B)."""
    return symbol.strip().upper().replace(".", "-").replace("/", "-")


def _tz(meta: dict):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(meta.get("exchangeTimezoneName") or NY)
    except Exception:  # no timezone database on this machine: fall back to the fixed offset
        return timezone(timedelta(seconds=int(meta.get("gmtoffset", -18000))))


def _local_date(epoch: float, tz) -> date:
    return datetime.fromtimestamp(epoch, tz).date()


def find_broken_splits(bars: list[Bar], threshold: float = SPIKE) -> list[str]:
    """Days where the close moves more than `threshold` and is back within about 15% of where it started
    one day later. Real prices almost never do that; a split applied on the wrong day does."""
    out = []
    for i in range(1, len(bars) - 1):
        prev, cur, nxt = bars[i - 1].close, bars[i].close, bars[i + 1].close
        if prev <= 0 or cur <= 0:
            continue
        move = cur / prev
        if (move > 1 + threshold or move < 1 - threshold) and 0.85 <= nxt / prev <= 1.18:
            out.append(f"{bars[i].ts:%Y-%m-%d}: close {prev:.4f} -> {cur:.4f} -> {nxt:.4f}, "
                       f"a {move - 1:+.0%} move that reverses the next day (suspect split)")
    return out


def parse_chart(symbol: str, payload: dict, now: datetime | None = None) -> Parsed:
    """Turn one chart response into bars. `now` (timezone-aware) is only used to drop today's
    bar while the session is still open."""
    chart = (payload or {}).get("chart") or {}
    if chart.get("error"):
        raise ValueError(f"{symbol}: {chart['error'].get('description') or chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise ValueError(f"{symbol}: empty response")
    res = results[0]
    meta = res.get("meta") or {}
    tz = _tz(meta)
    stamps = res.get("timestamp") or []
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    adj = (((res.get("indicators") or {}).get("adjclose") or [{}])[0] or {}).get("adjclose") or []
    splits = sorted((_local_date(s["date"], tz), float(s["numerator"]) / float(s["denominator"]))
                    for s in ((res.get("events") or {}).get("splits") or {}).values()
                    if s.get("numerator") and s.get("denominator"))

    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(tz)
    out = Parsed()
    by_date: dict[date, tuple[Bar, Bar]] = {}
    dropped_null = dropped_bad = clamped = 0

    def col(name, i):
        vals = quote.get(name) or []
        return vals[i] if i < len(vals) else None

    for i, epoch in enumerate(stamps):
        d = _local_date(epoch, tz)
        if d > local_now.date() or (d == local_now.date() and local_now.hour < CLOSE_HOUR):
            continue                                    # the session has not closed yet
        o, h, l, c, v = (col(k, i) for k in ("open", "high", "low", "close", "volume"))
        a = adj[i] if i < len(adj) else None
        if None in (o, h, l, c, a):
            dropped_null += 1
            continue
        if min(o, h, l, c, a) <= 0 or h < l:
            dropped_bad += 1
            continue
        top, bottom = max(o, c), min(o, c)
        if h < top or l > bottom:
            if (top - h) / top > CLAMP_TOLERANCE or (l - bottom) / bottom > CLAMP_TOLERANCE:
                dropped_bad += 1
                continue
            h, l = max(h, top), min(l, bottom)
            clamped += 1
        f = a / c                                       # dividend adjustment for this day
        ts = datetime(d.year, d.month, d.day, CLOSE_HOUR)
        v = float(v or 0)
        unsplit = 1.0                                   # splits that happened after this day
        for sd, ratio in splits:
            if sd > d:
                unsplit *= ratio
        by_date[d] = (Bar(symbol, ts, o * f, h * f, l * f, c * f, v),
                      Bar(symbol, ts, o * unsplit, h * unsplit, l * unsplit, c * unsplit, v / unsplit))
    for d in sorted(by_date):                           # Yahoo sometimes repeats the last day
        out.bars.append(by_date[d][0])
        out.raw.append(by_date[d][1])
    if dropped_null:
        out.issues.append(f"dropped {dropped_null} rows with missing prices")
    if dropped_bad:
        out.issues.append(f"dropped {dropped_bad} rows with impossible prices")
    if clamped:
        out.issues.append(f"clamped high/low on {clamped} rows")
    out.issues.extend(find_broken_splits(out.bars))
    return out


def fetch(symbol: str, start: datetime, end: datetime | None = None, *, http=request,
          now: datetime | None = None) -> Parsed:
    """One request to Yahoo for `symbol`; see parse_chart. `start` and `end` are New York dates."""
    now = now or datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        ny = ZoneInfo(NY)
    except Exception:
        ny = timezone(timedelta(hours=-5))

    def epoch(dt: datetime) -> int:
        return int((dt if dt.tzinfo else dt.replace(tzinfo=ny)).timestamp())

    params = {"period1": epoch(start), "period2": epoch(end) if end else int(now.timestamp()) + 86400,
              "interval": "1d", "events": "div,split"}
    url = CHART_URL + urllib.parse.quote(yahoo_symbol(symbol))
    return parse_chart(symbol, http("GET", url, headers=HEADERS, params=params, retries=0), now)


def fetch_daily(symbol: str, start: datetime, end: datetime | None = None, *, http=request,
                now: datetime | None = None) -> list[Bar]:
    """Daily total-return bars for `symbol`, oldest first, stamped 16:00 New York time."""
    return fetch(symbol, start, end, http=http, now=now).bars


class _Limiter:
    """At most `rps` requests a second across all worker threads, with a shared pause after a 429."""

    def __init__(self, rps: float, sleep: Callable[[float], None], clock: Callable[[], float]):
        self.gap, self.sleep, self.clock = 1.0 / max(rps, 1e-9), sleep, clock
        self.lock, self.next_slot = threading.Lock(), 0.0

    def wait(self) -> None:
        with self.lock:
            now = self.clock()
            slot = max(now, self.next_slot)
            self.next_slot = slot + self.gap
        if slot > now:
            self.sleep(slot - now)

    def pause(self, seconds: float) -> None:
        with self.lock:
            self.next_slot = max(self.next_slot, self.clock() + seconds)


def record(symbols: list[str], data_dir: str | Path, start: datetime = datetime(2010, 1, 1), *,
           end: datetime | None = None, workers: int = 4, max_rps: float = 4.0, http=request,
           retries: int = 3, backoff: float = 5.0, write_raw: bool = True,
           sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
           now: datetime | None = None, log: Callable[[str], None] | None = None) -> dict:
    """Fetch each symbol and overwrite data_dir/SYMBOL.csv (and data_dir/raw/SYMBOL.csv).

    A symbol that fails is logged and skipped; the rest still get written. A 429 pauses every
    worker (backoff, doubling per attempt) before the retry. Returns a summary:
    {"ok": {symbol: rows}, "failed": {symbol: reason}, "issues": {symbol: [..]},
     "rate_limited": count of 429s, "requests": n, "seconds": s, "symbols_per_minute": x}.
    """
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    limiter = _Limiter(max_rps, sleep, clock)
    lock = threading.Lock()
    counts = {"rate_limited": 0, "requests": 0}
    symbols = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
    say = log or (lambda msg: None)

    def one(sym: str):
        for attempt in range(retries + 1):
            limiter.wait()
            with lock:
                counts["requests"] += 1
            try:
                got = fetch(sym, start, end, http=http, now=now)
                break
            except HTTPError as e:
                if e.status == 429:
                    with lock:
                        counts["rate_limited"] += 1
                    limiter.pause(backoff * 2 ** attempt)
                elif e.status < 500:
                    return sym, None, f"HTTP {e.status}"        # unknown or delisted: no retry
                if attempt == retries:
                    return sym, None, f"HTTP {e.status} after {attempt + 1} tries"
            except Exception as e:  # network error or a response we cannot parse
                if isinstance(e, ValueError) or attempt == retries:
                    return sym, None, f"{type(e).__name__}: {e}"
                limiter.pause(1.0 * 2 ** attempt)
        if not got.bars:
            return sym, None, "no usable rows"
        write_symbol(d / f"{sym}.csv", got.bars)
        if write_raw:
            write_symbol(d / "raw" / f"{sym}.csv", got.raw)
        return sym, got, ""

    summary = {"ok": {}, "failed": {}, "issues": {}}
    t0 = clock()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for sym, got, why in pool.map(one, symbols):
            if got is None:
                summary["failed"][sym] = why
                say(f"skip {sym}: {why}")
                continue
            summary["ok"][sym] = len(got.bars)
            if got.issues:
                summary["issues"][sym] = got.issues
    seconds = max(clock() - t0, 1e-9)
    summary.update(counts, seconds=seconds, symbols_per_minute=len(symbols) / seconds * 60)
    return summary
