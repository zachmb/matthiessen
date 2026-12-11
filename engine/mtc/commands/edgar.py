"""mtc edgar-*: SEC EDGAR earnings surprises and insider purchases -> signal store.

  mtc edgar-sue --symbols AAPL,MSFT | --symbols-file FILE [--start 2012-01-01] [--workers 4]
  mtc edgar-insiders --symbols ... [--start ...] [--end ...] [--max-filings 200]
  mtc edgar-revenue --symbols-file FILE --signals-db PATH [--workers N] [--fetch]
                                              revenue surprise (SURGE + growth surprise); reads
                                              only the cache unless --fetch is given
  mtc edgar-show SYMBOL [--start ...] [--revenue]   quarterly EPS / SUE (or revenue) table
  mtc edgar-compact [--cache DIR] [--recompress]    gzip legacy cache entries in place

Common: [--cache DIR] (default <root>/data/edgar)  [--signals-db PATH] (default <state>/signals.db)
        [--cache-only] never use the network: a URL that is not cached fails that symbol
Set MTC_SEC_USER_AGENT="your-org contact@your-org" so SEC knows who is asking.
"""
from __future__ import annotations

import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import date
from pathlib import Path

from ..edgar import (EdgarCacheMiss, EdgarClient, compact_cache, earnings_events, insider_buys,
                     load_tickers, revenue_events, write_insider_buys, write_revenue, write_sue)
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
    return EdgarClient(a.cache, max_rps=a.max_rps, cache_only=getattr(a, "cache_only", False))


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


# ---- revenue ------------------------------------------------------------------------------
_worker_client = None


def _revenue_one(job):
    """One company, in a worker process (JSON parsing is CPU-bound, so threads don't help).
    Each process keeps its own client; cache-only clients share nothing but the disk."""
    global _worker_client
    cache, cache_only, max_rps, sym, cik, start = job
    if _worker_client is None or (str(_worker_client.cache_dir), _worker_client.cache_only) != (cache, cache_only):
        _worker_client = EdgarClient(cache, max_rps=max_rps, cache_only=cache_only)
    t = time.monotonic()
    try:
        return sym, revenue_events(_worker_client, sym, cik, start), None, time.monotonic() - t
    except EdgarCacheMiss as e:
        return sym, [], f"not cached: {e.url}", time.monotonic() - t
    except Exception as e:                           # one bad company must not stop the batch
        return sym, [], f"FAILED: {e!r}", time.monotonic() - t


def cmd_revenue(a):
    """Revenue surprise for every symbol -> kinds "surge" and "rev_growth_surprise"."""
    a.cache_only = not a.fetch
    client, syms, start = _client(a), _symbols(a), _date(a.start)
    tickers = load_tickers(client)
    store = SignalStore(a.signals_db or Path(a.state) / "signals.db")
    jobs, unknown = [], []
    for sym in syms:
        co = tickers.get(sym)
        if co is None:
            unknown.append(sym)
        else:
            jobs.append((str(a.cache), a.cache_only, a.max_rps, sym, co.cik, start))
    t0 = time.monotonic()
    n_events = n_surge = n_growth = with_signals = 0
    tags, tags_all, q4, source, problems = Counter(), Counter(), Counter(), Counter(), Counter()
    not_cached, failed, empty = [], [], []
    workers = max(1, a.workers)
    # a fetching run stays in one process so every thread shares the one rate limiter
    pool = ProcessPoolExecutor(workers) if a.cache_only and workers > 1 else ThreadPoolExecutor(workers)
    with pool:
        for sym, rows, err, secs in pool.map(_revenue_one, jobs, **({"chunksize": 8} if a.cache_only else {})):
            if err is not None:
                (not_cached if err.startswith("not cached") else failed).append(sym)
                if a.verbose or not err.startswith("not cached"):
                    print(f"  {sym:<7} {err}")
                continue
            ns, ng = write_revenue(store, rows, a.latency_min)
            n_events, n_surge, n_growth = n_events + len(rows), n_surge + ns, n_growth + ng
            with_signals += bool(ns)
            if not rows:
                empty.append(sym)
            for e in rows:
                tags_all[e.tag] += 1
                if e.surge is not None:
                    tags[e.tag] += 1
                    q4[e.q4_method or "reported"] += 1
                    source[f"{e.source} via {e.announce_from}"] += 1
                    problems["tag differs from year-ago quarter"] += e.tag != e.tag_lag4
                    problems["revenue <= 0"] += e.revenue <= 0
            if a.verbose:
                print(f"  {sym:<7} {len(rows):>4} quarters, {ns:>4} surge, {ng:>4} growth surprise  ({secs:.1f}s)")
    secs = time.monotonic() - t0
    print(f"revenue: {n_events} quarters -> {n_surge} surge + {n_growth} rev_growth_surprise signals "
          f"for {with_signals}/{len(syms)} symbols in {secs:.1f}s; store {store.path}")
    print(f"  symbols: {len(unknown)} not in SEC ticker list, {len(not_cached)} not cached, "
          f"{len(failed)} failed, {len(empty)} with no quarterly USD revenue under the known tags")

    def table(title, counter, total):
        print(f"  {title}")
        for k, n in counter.most_common():
            print(f"    {k:<52} {n:>8}  {100 * n / max(1, total):5.1f}%")

    table("revenue tag of each surge signal (first-reported tag per period):", tags, n_surge)
    table("revenue tag of every quarter with an announcement:", tags_all, n_events)
    table("where the quarter's revenue came from (reported, or Q4 = FY - 9M by method):", q4, n_surge)
    table("announcement time:", source, n_surge)
    table("worth knowing:", problems, n_surge)
    if failed:
        print(f"failed: {','.join(failed)}")


def format_revenue(events) -> str:
    lines = [f"{'period_end':<10}  {'revenue $M':>11} {'lag4 $M':>11} {'growth':>7} {'surge':>7} {'g.surp':>7}  "
             f"{'announced (ET)':<16} {'src':<5} {'filed':<10} tag / note"]
    for e in events:
        num = lambda v, f, k=1.0: format(v / k, f) if v is not None else "-"
        lines.append(f"{e.period_end.isoformat():<10}  {e.revenue / 1e6:>11,.1f} {num(e.revenue_lag4, '11,.1f', 1e6):>11} "
                     f"{num(e.growth, '+7.1%'):>7} {num(e.surge, '+7.2f'):>7} {num(e.growth_surprise, '+7.2f'):>7}  "
                     f"{e.announced:%Y-%m-%d %H:%M} {e.source:<5} {e.filed.isoformat():<10} {e.tag}"
                     f"{'  Q4=FY-9M(' + e.q4_method + ')' if e.derived else ''}")
    return "\n".join(lines)


def cmd_compact(a):
    mb = lambda n: f"{n / 1e6:,.1f} MB"
    print(f"compacting {a.cache}" + (" (recompressing existing .gz entries)" if a.recompress else ""))
    st = compact_cache(a.cache, recompress=a.recompress, progress=print)
    saved = st["bytes_before"] - st["bytes_after"]
    print(f"{st['entries']} entries: {st['converted']} converted to .gz, {st['recompressed']} recompressed, "
          f"{st['unchanged']} already compressed, {st['duplicates']} leftover originals removed, "
          f"{st['tmp_removed']} stale temp files removed, {st['errors']} errors")
    print(f"bytes before {st['bytes_before']:,} ({mb(st['bytes_before'])})  after {st['bytes_after']:,} "
          f"({mb(st['bytes_after'])})  saved {saved:,} ({mb(saved)}, "
          f"{100 * saved / max(1, st['bytes_before']):.1f}%)")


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
    print(f"{sym}  {co.name}  CIK {co.cik}  {co.exchange or ''}")
    if a.revenue:
        print(format_revenue(revenue_events(client, sym, co.cik, _date(a.start))))
    else:
        print(format_events(earnings_events(client, sym, co.cik, _date(a.start))))


def register(sub, root: Path) -> None:
    def add(name, fn, help_):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--cache", default=str(root / "data" / "edgar"), help="EDGAR response cache dir")
        s.add_argument("--max-rps", type=float, default=8, help="requests/second cap (SEC limit is 10)")
        s.add_argument("--start", default="2012-01-01")
        if fn is not cmd_revenue:
            s.add_argument("--cache-only", action="store_true",
                           help="never use the network; fail a symbol whose data is not cached")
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

    s = add("edgar-revenue", cmd_revenue,
            "EDGAR revenue surprise (SURGE, growth surprise) -> signal store, from the cache")
    batch(s)
    s.add_argument("--fetch", action="store_true",
                   help="allow network requests for anything not cached (default: cache only)")
    s.add_argument("--verbose", action="store_true", help="one line per symbol")

    s = add("edgar-show", cmd_show, "print a company's quarterly EPS / SUE / announcement table")
    s.add_argument("symbol")
    s.add_argument("--revenue", action="store_true", help="show revenue / SURGE instead of EPS / SUE")

    s = sub.add_parser("edgar-compact", help="gzip legacy uncompressed EDGAR cache entries in place")
    s.add_argument("--cache", default=str(root / "data" / "edgar"), help="EDGAR response cache dir")
    s.add_argument("--recompress", action="store_true",
                   help="also rewrite existing .gz entries at the current (higher) gzip level")
    s.set_defaults(fn=cmd_compact)
