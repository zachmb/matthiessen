"""Alpaca market data (stocks): historical bars, a recorder that appends to data/bars, and a
poller that yields bars as they complete for live and paper runs.

Uses the same keys as trading (APCA_API_KEY_ID / APCA_API_SECRET_KEY). The free plan's feed is
"iex" (one exchange's trades); "sip" (all exchanges) needs a paid data plan.
Timestamps are stored as naive UTC.
"""
from __future__ import annotations

import csv
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator

from zoneinfo import ZoneInfo

from ..brokers.alpaca import parse_ts
from ..data import write_symbol
from ..http import request
from ..types import Bar

DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
STEP = {"1Min": timedelta(minutes=1), "5Min": timedelta(minutes=5), "15Min": timedelta(minutes=15),
        "1Hour": timedelta(hours=1), "1Day": timedelta(days=1)}


def _headers(key=None, secret=None) -> dict:
    key = key or os.environ.get("APCA_API_KEY_ID")
    secret = secret or os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        raise RuntimeError("Alpaca keys missing: set APCA_API_KEY_ID and APCA_API_SECRET_KEY")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


ET = ZoneInfo("America/New_York")


def _rfc3339(dt: datetime) -> str:
    """Naive datetimes are engine time (US/Eastern), like every other timestamp in the engine."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def engine_ts(start_utc: datetime, timeframe: str) -> datetime:
    """Alpaca stamps a bar with its START time in UTC. The engine stamps bars, naive US/Eastern,
    with the time they are COMPLETE, matching the research data: daily bars at 16:00 of their
    date, intraday bars at their end (a 09:30 one-minute bar is stamped 09:31)."""
    et = start_utc.replace(tzinfo=timezone.utc).astimezone(ET).replace(tzinfo=None)
    if timeframe == "1Day":
        return datetime.combine(et.date(), datetime.min.time()).replace(hour=16)
    return et + STEP.get(timeframe, timedelta(0))


def fetch_bars(symbols: list[str], timeframe: str, start: datetime, end: datetime | None = None, *,
               feed: str = "iex", http=request, key=None, secret=None) -> dict[str, list[Bar]]:
    """All bars for the symbols between start and end, following next_page_token."""
    headers = _headers(key, secret)
    out: dict[str, list[Bar]] = {s: [] for s in symbols}
    token = None
    while True:
        params = {"symbols": ",".join(symbols), "timeframe": timeframe, "start": _rfc3339(start),
                  "end": _rfc3339(end) if end else None, "limit": 10000, "adjustment": "all",
                  "feed": feed, "page_token": token}
        resp = http("GET", DATA_URL, headers=headers, params=params) or {}
        for sym, rows in (resp.get("bars") or {}).items():
            for r in rows:
                out.setdefault(sym, []).append(Bar(sym, engine_ts(parse_ts(r["t"]), timeframe), float(r["o"]), float(r["h"]),
                                                   float(r["l"]), float(r["c"]), float(r.get("v", 0))))
        token = resp.get("next_page_token")
        if not token:
            break
    for sym in out:
        out[sym].sort(key=lambda b: b.ts)
    return out


def _last_ts(path: Path) -> datetime | None:
    if not path.exists():
        return None
    last = None
    with path.open() as f:
        for row in csv.DictReader(f):
            last = row["ts"]
    return datetime.fromisoformat(last) if last else None


def record(symbols: list[str], timeframe: str, data_dir: str | Path, *, start: datetime | None = None,
           feed: str = "iex", http=request, key=None, secret=None, now: datetime | None = None) -> dict[str, int]:
    """Append bars newer than each file's last row to data_dir/SYMBOL.csv. Returns rows added."""
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    added = {}
    for sym in symbols:
        path = d / f"{sym}.csv"
        last = _last_ts(path)
        since = (last + timedelta(seconds=1)) if last else (start or now - timedelta(days=365 * 2))
        if since >= now:
            added[sym] = 0
            continue
        bars = [b for b in fetch_bars([sym], timeframe, since, now, feed=feed, http=http, key=key, secret=secret).get(sym, [])
                if last is None or b.ts > last]
        if not path.exists():
            write_symbol(path, bars)
        elif bars:
            with path.open("a", newline="") as f:
                w = csv.writer(f)
                for b in bars:
                    w.writerow([b.ts.isoformat(), f"{b.open:.4f}", f"{b.high:.4f}", f"{b.low:.4f}", f"{b.close:.4f}", int(b.volume)])
        added[sym] = len(bars)
    return added


def poll_bars(symbols: list[str], timeframe: str, since: datetime, *, every: float = 10.0, feed: str = "iex",
              http=request, sleep: Callable[[float], None] = time.sleep,
              clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc).replace(tzinfo=None),
              stop: Callable[[], bool] = lambda: False, key=None, secret=None) -> Iterator[Bar]:
    """Yield completed bars newer than `since`, in timestamp order, each exactly once, polling
    every `every` seconds until stop() returns True. Alpaca only serves bars that have closed."""
    seen: dict[str, datetime] = {s: since for s in symbols}
    while not stop():
        start = min(seen.values()) + timedelta(seconds=1)
        got = fetch_bars(symbols, timeframe, start, None, feed=feed, http=http, key=key, secret=secret)
        new = [b for sym, bars in got.items() for b in bars if b.ts > seen.get(sym, since)]
        new.sort(key=lambda b: (b.ts, b.symbol))
        for b in new:
            seen[b.symbol] = max(seen.get(b.symbol, since), b.ts)
            yield b
        if stop():
            break
        sleep(every)
