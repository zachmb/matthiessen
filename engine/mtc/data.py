"""Bar data. One CSV per symbol: ts,open,high,low,close,volume (ts in ISO format).

Everyone reads the same files, so every backtest and paper run is comparable. With the
optional `duckdb` extra, Parquet files work too (data/bars/SYMBOL.parquet).
"""
from __future__ import annotations

import csv
import heapq
import math
import random
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

from .types import Bar


def read_symbol(path: Path, symbol: str, start: datetime | None = None, end: datetime | None = None) -> Iterator[Bar]:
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
