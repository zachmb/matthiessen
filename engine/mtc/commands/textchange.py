"""mtc text-change: year-over-year 10-K text similarity ("Lazy Prices") -> signal store.

  mtc text-change --start 2012 [--symbols A,B | --symbols-file FILE] --signals-db PATH
                  [--workers 8] [--max-rps 8] [--latency-min 5] [--limit N] [--fetch-lists]
                  [--min-free-gb 2]

Signals (model "edgar", prompt_version "v1", ts = 10-K acceptance + latency, value = cosine
similarity with the previous year's 10-K): lazy_sim (whole document), lazy_sim_rf (Item 1A
Risk Factors), lazy_sim_mda (Item 7 MD&A). One row per 10-K goes to `textchange_filings` in
the same database; a filing already there with a final status is not fetched again, so the
command can be stopped and re-run. The filing lists come from the EDGAR cache (never the
network unless --fetch-lists); the 10-K documents are streamed and never written to disk.
See docs/EDGAR.md.
"""
from __future__ import annotations

import shutil
import time
from collections import Counter
from datetime import date
from multiprocessing import get_context
from pathlib import Path

from ..edgar import EdgarCacheMiss, EdgarClient, load_tickers
from ..edgar import textchange as tc
from ..edgar.tickers import norm
from ..signals import SignalStore

_client = None                 # per worker process


def _init(max_rps: float) -> None:
    global _client
    _client = tc.NoCacheClient(max_rps=max_rps)


def _work(job):
    cik, reports, done = job
    before = _client.requests
    try:
        return cik, tc.score_company(_client, cik, reports, done), _client.requests - before, None
    except Exception as e:                       # one bad company must not stop the batch
        return cik, [], _client.requests - before, repr(e)


def plan(lists_client, companies: dict[int, list[str]], start: date, done: set[str]):
    """(jobs, stats): one job (cik, 10-Ks, done accessions) per company with work left."""
    jobs, st = [], Counter()
    for cik in companies:
        try:
            reports = tc.company_reports(lists_client, cik, start)
        except EdgarCacheMiss:
            st["no_cached_list"] += 1
            continue
        except Exception:
            st["bad_list"] += 1
            continue
        if not reports:
            st["no_10k"] += 1
            continue
        st["companies"] += 1
        st["listed"] += len(reports)
        mine = frozenset(r["accession"] for r in reports) & done
        st["already_done"] += len(mine)
        if len(mine) < len(reports):
            jobs.append((cik, reports, mine))
    return jobs, st


def run_batch(store, lists_client, companies: dict[int, list[str]], start: date, doc_client=None,
              workers: int = 1, max_rps: float = 8, latency_minutes: float = 5,
              min_free_gb: float = 0, log=print) -> dict:
    """Score every unscored 10-K of `companies` ({cik: [symbols]}). With `doc_client` the work
    runs in this process (tests); otherwise in `workers` processes that share `max_rps`."""
    tc.open_progress(store.db)
    jobs, st = plan(lists_client, companies, start, tc.done_accessions(store.db))
    todo = st["listed"] - st["already_done"]
    log(f"text-change: {st['companies']} companies with 10-Ks, {st['listed']} filings, "
        f"{st['already_done']} already done, {todo} to do in {len(jobs)} companies "
        f"({st['no_cached_list']} without a cached filing list, {st['no_10k']} without a 10-K)")
    t0 = time.monotonic()
    status, requests, signals, failed, n_rows = Counter(), 0, 0, [], 0

    def results():
        if doc_client is not None:
            global _client
            _client = doc_client
            yield from map(_work, jobs)
            return
        n = max(1, workers)
        with get_context("spawn").Pool(n, initializer=_init, initargs=(max_rps / n,)) as pool:
            yield from pool.imap_unordered(_work, jobs)

    stopped = None
    for k, (cik, rows, reqs, err) in enumerate(results(), 1):
        requests += reqs
        if err:
            failed.append(cik)
            log(f"  CIK {cik} FAILED: {err}")
        signals += tc.write_rows(store, rows, companies[cik], latency_minutes)
        n_rows += len(rows)
        status.update(r["status"].split(":")[0] for r in rows)
        if k % 25 == 0 or k == len(jobs):
            secs = time.monotonic() - t0
            free = shutil.disk_usage(Path(store.path).parent if store.path != ":memory:" else ".").free / 1e9
            log(f"  {k}/{len(jobs)} companies, {n_rows}/{todo} filings, {signals} signals, "
                f"{requests} requests ({requests / max(secs, 1e-9):.1f}/s), {secs / 60:.1f} min, "
                f"{free:.1f} GB free")
            if free < min_free_gb:
                stopped = f"free disk {free:.1f} GB is under {min_free_gb} GB"
                break
    secs = time.monotonic() - t0
    if stopped:
        log(f"STOPPED: {stopped}")
    log(f"text-change: {n_rows} filings ({dict(status)}), {signals} signals, {requests} requests "
        f"in {secs / 60:.1f} min ({requests / max(secs, 1e-9):.1f}/s); store {store.path}")
    if failed:
        log(f"failed CIKs: {failed}")
    return {"filings": n_rows, "signals": signals, "requests": requests, "status": dict(status),
            "failed": failed, "stopped": stopped, **st}


def _symbols(a, root: Path) -> list[str]:
    syms = [s for s in (a.symbols or "").split(",")]
    path = a.symbols_file or (None if a.symbols else root / "data" / "research" / "candidates.txt")
    if path:
        for line in Path(path).read_text().splitlines():
            syms += line.split("#")[0].replace(",", " ").split()
    return list(dict.fromkeys(norm(s) for s in syms if s.strip()))


def cmd_text_change(a):
    start = date(int(a.start[:4]), 1, 1) if len(a.start) == 4 else date.fromisoformat(a.start)
    lists = EdgarClient(a.cache, max_rps=a.max_rps, cache_only=not a.fetch_lists)
    tickers = load_tickers(lists)
    companies: dict[int, list[str]] = {}
    missing = 0
    for sym in _symbols(a, a.root):
        co = tickers.get(sym)
        if co is None:
            missing += 1
            continue
        companies.setdefault(co.cik, []).append(sym)
    if a.limit:
        companies = dict(list(companies.items())[:a.limit])
    print(f"text-change: {sum(map(len, companies.values()))} symbols -> {len(companies)} CIKs "
          f"({missing} symbols not in SEC's ticker list); start {start}", flush=True)
    store = SignalStore(a.signals_db or Path(a.state) / "signals.db")
    store.db.execute("PRAGMA busy_timeout=120000")           # other jobs write this file too
    run_batch(store, lists, companies, start, workers=a.workers, max_rps=a.max_rps,
              latency_minutes=a.latency_min, min_free_gb=a.min_free_gb,
              log=lambda s: print(s, flush=True))


def register(sub, root: Path) -> None:
    s = sub.add_parser("text-change",
                       help="10-K text similarity to last year's (Lazy Prices) -> signal store")
    s.add_argument("--start", default="2012", help="first filing year (or YYYY-MM-DD); the first "
                                                   "10-K of a company is only the baseline")
    s.add_argument("--symbols", help="comma-separated tickers")
    s.add_argument("--symbols-file", help="default: data/research/candidates.txt")
    s.add_argument("--signals-db", help="default: <state>/signals.db")
    s.add_argument("--cache", default=str(root / "data" / "edgar"),
                   help="EDGAR cache holding the filing lists (documents are never cached)")
    s.add_argument("--workers", type=int, default=8, help="worker processes; they share --max-rps")
    s.add_argument("--max-rps", type=float, default=8, help="requests/second cap (SEC limit is 10)")
    s.add_argument("--latency-min", type=float, default=5.0, help="minutes from acceptance to usable")
    s.add_argument("--limit", type=int, default=0, help="only the first N companies")
    s.add_argument("--fetch-lists", action="store_true",
                   help="fetch filing lists that are not cached (default: skip those companies)")
    s.add_argument("--min-free-gb", type=float, default=2.0, help="stop when free disk drops below this")
    s.set_defaults(fn=cmd_text_change, root=root)
