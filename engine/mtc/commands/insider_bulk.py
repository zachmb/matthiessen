"""mtc insider-bulk: SEC bulk insider-transaction data sets -> insider_buy / insider_cluster /
insider_net signals (see docs/EDGAR.md, "Insider signals from the bulk data sets").

  mtc insider-bulk --start 2013Q1 [--end 2026Q3] --signals-db PATH [--keep DIR]

Each quarter's zip is downloaded to a temp file, the P and S lines of Form 4 / 4/A are streamed
out of it into <keep>/<yyyy>q<n>.csv.gz, and the zip is deleted before the next download. A
quarter already in --keep is read from there, so a re-run needs no network.
"""
from __future__ import annotations

import time
from collections import Counter
from pathlib import Path


def register(sub, root: Path) -> None:
    s = sub.add_parser("insider-bulk", help="insider buy / cluster / net signals from SEC's bulk "
                                            "Form 3/4/5 data sets")
    s.add_argument("--start", default="2013Q1", help="first quarter, e.g. 2013Q1")
    s.add_argument("--end", help="last quarter (default: the latest one SEC has published)")
    s.add_argument("--signals-db", help="default: <state>/signals.db")
    s.add_argument("--keep", default=str(root / "data" / "research" / "insiders"),
                   help="directory of compact per-quarter rows (gzipped CSV)")
    s.add_argument("--cache", default=str(root / "data" / "edgar"),
                   help="EDGAR cache holding company_tickers.json for the CIK -> ticker map")
    s.add_argument("--max-rps", type=float, default=4.0, help="requests per second to sec.gov")
    s.add_argument("--min-free-mb", type=float, default=600.0, help="stop downloading below this much free disk")
    s.add_argument("--no-signals", action="store_true", help="only download and parse")
    s.set_defaults(fn=cmd_insider_bulk)


def _ticker_map(cache_dir):
    """SEC's current ticker list from the EDGAR cache, or None when it is not there."""
    from ..edgar.client import EdgarClient, EdgarError
    from ..edgar.tickers import load
    try:
        return load(EdgarClient(cache_dir, cache_only=True))
    except (EdgarError, ValueError, KeyError):
        return None


def cmd_insider_bulk(a) -> None:
    from ..edgar import insider_bulk as ib
    from ..signals.store import SignalStore

    keep = Path(a.keep)
    start = ib.parse_quarter(a.start)
    fetcher = ib.Fetcher(max_rps=min(a.max_rps, 4.9))
    urls: dict | None = None

    def index() -> dict:
        nonlocal urls
        if urls is None:
            urls = ib.dataset_urls(fetcher.text(ib.INDEX_URL))
            if not urls:
                raise SystemExit(f"no <yyyy>q<n>_form345.zip links found on {ib.INDEX_URL}")
        return urls

    if a.end:
        end = ib.parse_quarter(a.end)
    else:
        try:
            end = max(index())
        except OSError as e:                             # offline: use what is on disk
            kept = ib.kept_quarters(keep)
            if not kept:
                raise SystemExit(f"cannot reach sec.gov ({e}) and nothing is kept in {keep}")
            end = kept[-1]
            print(f"cannot reach sec.gov ({e}); using kept quarters up to {end[0]}Q{end[1]}")
    quarters = ib.quarter_range(start, end)
    if not quarters:
        raise SystemExit("--end is before --start")

    t0, filings, totals, missing = time.monotonic(), [], Counter(), []
    for yq in quarters:
        label, path = f"{yq[0]}Q{yq[1]}", ib.quarter_file(keep, yq)
        if path.exists():
            fs, st, src = ib.read_filings(path), Counter(), "kept"
        else:
            url = index().get(yq)
            if url is None:
                missing.append(label)
                print(f"  {label}  not published by SEC, skipped")
                continue
            fs, st = ib.fetch_quarter(fetcher, url, keep, yq, a.min_free_mb)
            src = f"downloaded {st['zip_bytes'] / 1e6:.1f} MB"
        totals.update(st)
        filings += fs
        p = sum(1 for f in fs if f.dollars("P") > 0)
        s = sum(1 for f in fs if f.dollars("S") > 0)
        bad = sum(v for k, v in st.items() if k.startswith("bad_"))
        print(f"  {label}  {len(fs):>6} filings ({p} with P, {s} with S)"
              + (f", {bad} bad lines dropped" if st else "")
              + f"  [{src}; {ib.free_mb(keep) / 1e3:.2f} GB free]", flush=True)
    print(f"parsed {len(filings)} filings over {len(quarters) - len(missing)} quarters in "
          f"{time.monotonic() - t0:.0f}s; {fetcher.requests} requests")
    if totals:
        print("  parse: " + ", ".join(f"{k}={v}" for k, v in sorted(totals.items()) if k != "zip_bytes"))
    if missing:
        print(f"  missing quarters: {', '.join(missing)}")
    if a.no_signals:
        return

    # Up to two kept quarters before --start warm the 30/90-day windows; they emit nothing.
    prev = lambda q: (q[0], q[1] - 1) if q[1] > 1 else (q[0] - 1, 4)
    warm = []
    for yq in (prev(start), prev(prev(start))):
        if not ib.quarter_file(keep, yq).exists():
            break
        warm.insert(0, yq)
    for yq in warm:
        filings += ib.read_filings(ib.quarter_file(keep, yq))
    data_start = ib.quarter_start(warm[0] if warm else start)
    tickers = _ticker_map(a.cache)
    if tickers is None:
        print(f"  no company_tickers.json in {a.cache}: using the symbols as reported on the forms")
    signals, st = ib.build_signals(filings, ib.SymbolMap(tickers), emit_from=ib.quarter_start(start),
                                   data_start=data_start)
    store = SignalStore(a.signals_db or Path(a.state) / "signals.db")
    n = ib.write_signals(store, signals)
    print(f"wrote {n} signals (model {ib.MODEL}, {ib.PROMPT_VERSION}) to {store.path}")
    print("  build: " + ", ".join(f"{k}={v}" for k, v in sorted(st.items())))
    by = Counter((s.kind, s.ts.year) for s in signals)
    years = sorted({y for _, y in by})
    print(f"  {'year':<16}" + "".join(f"{y:>7}" for y in years) + f"{'total':>9}")
    for kind in ib.KINDS:
        print(f"  {kind:<16}" + "".join(f"{by[(kind, y)]:>7}" for y in years)
              + f"{sum(by[(kind, y)] for y in years):>9}")
    if signals:
        print(f"  availability from {signals[0].ts} to {signals[-1].ts}")
    top = Counter(s.symbol for s in signals if s.kind == "insider_cluster").most_common(10)
    if top:
        print("  most cluster events: " + ", ".join(f"{sym} {c}" for sym, c in top))
