"""mtc edgar-*: SEC EDGAR earnings surprises and insider purchases -> signal store.

  mtc edgar-sue --symbols AAPL,MSFT | --symbols-file FILE [--start 2012-01-01] [--workers 4]
  mtc edgar-insiders --symbols ... [--start ...] [--end ...] [--max-filings 200]
  mtc edgar-show SYMBOL [--start ...]         quarterly EPS / SUE / announcement table

Common: [--cache DIR] (default <root>/data/edgar)  [--signals-db PATH] (default <state>/signals.db)
Set MTC_SEC_USER_AGENT="your-org contact@your-org" so SEC knows who is asking.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from ..edgar import (EdgarClient, earnings_events, insider_buys, load_tickers, write_insider_buys,
                     write_sue)
from ..edgar.tickers import norm
from ..signals import SignalStore


def _symbols(a) -> list[str]:
    syms = [s for s in (a.symbols or "").split(",")]
    if a.symbols_file:
        for line in Path(a.symbols_file).read_text().splitlines():
            syms += line.split("#")[0].replace(",", " ").split()
    syms = list(dict.fromkeys(norm(s) for s in syms if s.strip()))
    if not syms:
        raise SystemExit("give --symbols A,B or --symbols-file FILE")
    return syms


def _client(a) -> EdgarClient:
    return EdgarClient(a.cache, max_rps=a.max_rps)


def _date(s) -> date | None:
    return date.fromisoformat(s) if s else None


def _run(a, what: str, work, write) -> None:
    """Fetch per symbol on a thread pool; write to SQLite on this thread."""
    client, syms = _client(a), _symbols(a)
    tickers = load_tickers(client)
    store = SignalStore(a.signals_db or Path(a.state) / "signals.db")
    t0, total, failed = time.monotonic(), 0, []

    def one(sym):
        t = time.monotonic()
        try:
            return sym, work(client, sym, tickers.cik(sym)), None, time.monotonic() - t
        except Exception as e:                       # one bad company must not stop the batch
            return sym, [], e, time.monotonic() - t

    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
        for sym, rows, err, secs in pool.map(one, syms):
            if err is not None:
                failed.append(sym)
                print(f"  {sym:<7} FAILED: {err}")
                continue
            n = write(store, rows)
            total += n
            print(f"  {sym:<7} {len(rows):>4} {what}, {n:>4} signals written  ({secs:.1f}s)")
    secs = time.monotonic() - t0
    print(f"{what}: {total} signals for {len(syms) - len(failed)}/{len(syms)} symbols in {secs:.1f}s; "
          f"{client.requests} requests ({client.requests / secs:.1f}/s), {client.cache_hits} cache hits; "
          f"store {store.path}")
    if failed:
        print(f"failed: {','.join(failed)}")


def cmd_sue(a):
    start = _date(a.start)
    _run(a, "earnings events", lambda c, sym, cik: earnings_events(c, sym, cik, start),
         lambda store, rows: write_sue(store, rows, a.latency_min))


def cmd_insiders(a):
    start, end = _date(a.start), _date(a.end)
    _run(a, "insider-buy filings",
         lambda c, sym, cik: insider_buys(c, sym, cik, start, end, a.max_filings),
         lambda store, rows: write_insider_buys(store, rows, a.latency_min))


def format_events(events) -> str:
    lines = [f"{'period_end':<10}  {'eps':>8} {'lag4':>8} {'ue':>8} {'sue':>7}  "
             f"{'announced (ET)':<16} {'src':<10} {'form':<6} {'filed':<10} note"]
    for e in events:
        num = lambda v, f: format(v, f) if v is not None else "-"
        lines.append(f"{e.period_end.isoformat():<10}  {e.eps:>8.2f} {num(e.eps_lag4, '8.2f'):>8} "
                     f"{num(e.ue, '+8.2f'):>8} {num(e.sue, '+7.2f'):>7}  "
                     f"{e.announced:%Y-%m-%d %H:%M} {e.source:<10} {e.form:<6} {e.filed.isoformat():<10} "
                     f"{'Q4=FY-9M ' if e.derived else ''}{f'{e.n_releases}x2.02' if e.n_releases > 1 else ''}")
    return "\n".join(lines)


def cmd_show(a):
    client = _client(a)
    sym = norm(a.symbol)
    co = load_tickers(client).get(sym)
    if co is None:
        raise SystemExit(f"{sym}: not in SEC's current ticker list")
    events = earnings_events(client, sym, co.cik, _date(a.start))
    print(f"{sym}  {co.name}  CIK {co.cik}  {co.exchange or ''}")
    print(format_events(events))


def register(sub, root: Path) -> None:
    def add(name, fn, help_):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--cache", default=str(root / "data" / "edgar"), help="EDGAR response cache dir")
        s.add_argument("--max-rps", type=float, default=8, help="requests/second cap (SEC limit is 10)")
        s.add_argument("--start", default="2012-01-01")
        s.set_defaults(fn=fn)
        return s

    def batch(s):
        s.add_argument("--symbols", help="comma-separated tickers")
        s.add_argument("--symbols-file", help="file of tickers (whitespace/comma separated, # comments)")
        s.add_argument("--signals-db", help="default: <state>/signals.db")
        s.add_argument("--workers", type=int, default=4)
        s.add_argument("--latency-min", type=float, default=5.0, help="minutes from acceptance to usable")

    s = add("edgar-sue", cmd_sue, "EDGAR earnings: quarterly EPS, announcement times, SUE -> signal store")
    batch(s)

    s = add("edgar-insiders", cmd_insiders, "EDGAR Form 4 open-market purchases -> signal store")
    batch(s)
    s.add_argument("--end")
    s.add_argument("--max-filings", type=int, default=200, help="most recent Form 4s per company")

    s = add("edgar-show", cmd_show, "print a company's quarterly EPS / SUE / announcement table")
    s.add_argument("symbol")
