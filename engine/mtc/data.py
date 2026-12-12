"""Bar data. One CSV per symbol: ts,open,high,low,close,volume (ts in ISO format).

Everyone reads the same files, so every backtest and paper run is comparable. With the
optional `duckdb` extra, Parquet files work too (data/bars/SYMBOL.parquet).
"""
from __future__ import annotations

import csv
import heapq
import math
import os
import pickle
import random
from array import array
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

from .types import Bar


_EPOCH = datetime(1970, 1, 1)
_EPOCH_ORD = _EPOCH.toordinal()
CACHE_DIR = ".mtc-cache"        # beside the CSVs; safe to delete, rebuilt on the next read
_CACHE_VERSION = 1


def _parse_columns(path: Path):
    """Parse a bar CSV into columns, or None if any row would not parse the plain way
    (timezone-aware or sub-second times, bad numbers): callers then use the row reader."""
    ts, o, h, l, c, v = array("q"), array("d"), array("d"), array("d"), array("d"), array("d")
    seen: dict[str, int] = {}
    try:
        with path.open() as f:
            for r in csv.DictReader(f):
                k = r["ts"]
                t = seen.get(k)
                if t is None:
                    d = datetime.fromisoformat(k)
                    if d.tzinfo is not None or d.microsecond:
                        return None
                    t = seen[k] = (d - _EPOCH) // timedelta(seconds=1)
                ts.append(t)
                o.append(float(r["open"])); h.append(float(r["high"]))
                l.append(float(r["low"])); c.append(float(r["close"]))
                v.append(float(r.get("volume") or 0))
    except (TypeError, ValueError, KeyError):
        return None
    return ts, o, h, l, c, v


def read_columns(path: Path):
    """A bar CSV as columns (ts seconds since 1970 in engine time, open, high, low, close, volume),
    or None when it has rows only the row reader handles. Parsed CSVs are cached as pickles in
    CACHE_DIR beside the file, keyed by the CSV's size and mtime, so a re-read takes milliseconds.
    Set MTC_NO_BAR_CACHE=1 to turn the cache off."""
    path = Path(path)
    use_cache = os.environ.get("MTC_NO_BAR_CACHE") != "1"
    st = path.stat()
    key = (_CACHE_VERSION, st.st_size, st.st_mtime_ns)
    cpath = path.parent / CACHE_DIR / (path.name + ".pkl")
    if use_cache:
        try:
            with cpath.open("rb") as f:
                got = pickle.load(f)
            if got[0] == key:
                return got[1]
        except (OSError, EOFError, pickle.UnpicklingError, IndexError, TypeError, ValueError):
            pass
    cols = _parse_columns(path)
    if use_cache:
        try:
            cpath.parent.mkdir(exist_ok=True)
            tmp = cpath.with_name(cpath.name + f".{os.getpid()}.tmp")
            with tmp.open("wb") as f:
                pickle.dump((key, cols), f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, cpath)
        except OSError:
            pass
    return cols


def cached_derived(path: Path, tag: str, compute):
    """compute(), cached in CACHE_DIR beside `path` under `tag` and keyed by the file's size and
    mtime, for results that depend only on that file (e.g. a symbol's spread estimates). An
    exception from compute() propagates and nothing is cached. MTC_NO_BAR_CACHE=1 turns it off."""
    path = Path(path)
    if os.environ.get("MTC_NO_BAR_CACHE") == "1":
        return compute()
    st = path.stat()
    key = (_CACHE_VERSION, st.st_size, st.st_mtime_ns, tag)
    cpath = path.parent / CACHE_DIR / f"{path.name}.{tag}.pkl"
    try:
        with cpath.open("rb") as f:
            got = pickle.load(f)
        if got[0] == key:
            return got[1]
    except (OSError, EOFError, pickle.UnpicklingError, IndexError, TypeError, ValueError):
        pass
    out = compute()
    try:
        cpath.parent.mkdir(exist_ok=True)
        tmp = cpath.with_name(cpath.name + f".{os.getpid()}.tmp")
        with tmp.open("wb") as f:
            pickle.dump((key, out), f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, cpath)
    except OSError:
        pass
    return out


def read_symbol(path: Path, symbol: str, start: datetime | None = None, end: datetime | None = None) -> Iterator[Bar]:
    path = Path(path)
    cols = read_columns(path) if path.suffix == ".csv" else None
    if cols is not None:
        ts, o, h, l, c, v = cols
        lo = (start - _EPOCH) // timedelta(seconds=1) if start else None
        hi = (end - _EPOCH) // timedelta(seconds=1) if end else None
        for i in range(len(ts)):
            t = ts[i]
            if (lo is not None and t < lo) or (hi is not None and t > hi):
                continue
            yield Bar(symbol, _EPOCH + timedelta(seconds=t), o[i], h[i], l[i], c[i], v[i])
        return
    if path.suffix == ".parquet":
        import duckdb  # optional dependency
        rows = duckdb.sql(f"SELECT ts, open, high, low, close, volume FROM '{path}' ORDER BY ts").fetchall()
    else:
        with path.open() as f:
            rows = [(r["ts"], r["open"], r["high"], r["low"], r["close"], r.get("volume", 0)) for r in csv.DictReader(f)]
    for ts, o, h, l, c, v in rows:
        ts = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))
        if (start and ts < start) or (end and ts > end):
            continue
        yield Bar(symbol, ts, float(o), float(h), float(l), float(c), float(v or 0))


def feed(data_dir: str | Path, symbols: list[str] | None = None,
         start: datetime | None = None, end: datetime | None = None) -> Iterator[Bar]:
    """All requested symbols merged into one time-ordered stream."""
    d = Path(data_dir)
    files = {p.stem: p for p in sorted(d.glob("*.csv")) + sorted(d.glob("*.parquet"))}
    wanted = symbols or sorted(files)
    missing = [s for s in wanted if s not in files]
    if missing:
        raise FileNotFoundError(f"no data for {missing} in {d}")
    streams = [read_symbol(files[s], s, start, end) for s in wanted]
    return heapq.merge(*streams, key=lambda b: (b.ts, b.symbol))


def write_symbol(path: Path, bars: list[Bar]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        for b in bars:
            w.writerow([b.ts.isoformat(), f"{b.open:.4f}", f"{b.high:.4f}", f"{b.low:.4f}", f"{b.close:.4f}", int(b.volume)])


def synthetic(symbol: str, days: int = 500, start: datetime = datetime(2024, 1, 2), seed: int = 0,
              price: float = 100.0, vol: float = 0.25, kappa: float = 0.0, drift: float = 0.0) -> list[Bar]:
    """Daily bars for testing. kappa > 0 makes log-price mean-revert (an OU process) to log(price)."""
    rng = random.Random(seed)
    dt, mean, x = 1 / 252, math.log(price), math.log(price)
    bars, ts = [], start
    for _ in range(days):
        while ts.weekday() >= 5:
            ts += timedelta(days=1)
        o = math.exp(x)
        x += (drift - 0.5 * vol * vol) * dt + kappa * (mean - x) * dt + vol * math.sqrt(dt) * rng.gauss(0, 1)
        c = math.exp(x)
        span = abs(rng.gauss(0, vol * math.sqrt(dt))) * o
        bars.append(Bar(symbol, ts, o, max(o, c) + span, min(o, c) - span, c, rng.randint(100_000, 1_000_000)))
        ts += timedelta(days=1)
    return bars
