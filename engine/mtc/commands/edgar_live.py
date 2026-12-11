"""mtc edgar-live / edgar-press-eval: EPS from the 8-K press release, minutes after acceptance.

  mtc edgar-live --symbols-file F --signals-db PATH [--once] [--every 60] [--llm]
                 [--since "2026-12-10 16:00"] [--latency-min 5] [--min-confidence medium] [--dry-run]
      Poll EDGAR's latest-filings feed for item-2.02 8-Ks of the universe, read diluted EPS from
      Exhibit 99.1, compute SUE against the XBRL history and write kinds "sue_live" and "sue"
      (model "live"). Without --llm only the regex extractor runs.

  mtc edgar-press-eval --n 300 [--llm] [--symbols-file F] [--seed 7] [--start 2018-01-01]
                       [--half dev|holdout|both] [--no-anchor] [--errors 40] [--save-json FILE]
      Ground-truth harness: historical releases whose quarter has XBRL EPS; reports coverage,
      accuracy and the error categories, separately for the dev and the held-out half.

Common: [--cache DIR] (default <root>/data/edgar)  [--max-rps 8]
The model endpoints come from MTC_LLM_URL(S) / MTC_LLM_KEY (see mtc/llm.py).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path

from ..edgar import EdgarClient, load_tickers
from ..edgar import live, press
from ..edgar.tickers import norm
from ..signals import SignalStore


def _symbols(path) -> list[str]:
    syms = []
    for line in Path(path).read_text().splitlines():
        syms += line.split("#")[0].replace(",", " ").split()
    return list(dict.fromkeys(norm(s) for s in syms if s.strip()))


def _llm(a):
    if not a.llm:
        return None
    from .. import llm
    return llm.client()


# ---- edgar-press-eval -------------------------------------------------------------------------
def _print_summary(name: str, rows: list[dict]) -> dict:
    s = press.summarize(rows)
    print(f"\n== {name}: {s['n']} releases ==")
    print(f"  status            {s['status']}")
    print(f"  all               coverage {s['answered']}/{s['reachable']} = {s['coverage']:.1%}, "
          f"accuracy {s['correct']}/{s['answered']} = {s['accuracy']:.1%}  (within ${press.EPS_TOL} of XBRL, sign included)")
    r, d = s["reported"], s["derived_q4"]
    print(f"  reported quarters coverage {r['answered']}/{r['n']} = {r['coverage']:.1%}, "
          f"accuracy {r['correct']}/{r['answered']} = {r['accuracy']:.1%}   <- the clean test")
    print(f"  derived Q4        coverage {d['answered']}/{d['n']} = {d['coverage']:.1%}, "
          f"accuracy {d['correct']}/{d['answered']} = {d['accuracy']:.1%} strict, {d['within_5c']:.1%} within 5c "
          f"(XBRL Q4 = FY - 9M is itself approximate)")
    for conf, v in s["by_confidence_reported"].items():
        if v["answered"]:
            print(f"    reported, {conf:<7} {v['correct']}/{v['answered']} = {v['correct'] / v['answered']:.1%}")
    print(f"  by method         {s['by_method']}")
    print(f"  wrong, by kind    {s['wrong_by_category']}")
    print(f"  no answer         {s['no_answer_by_category']}; the regex's unused best guess would have been {s['no_answer_regex_would_be']}")
    return s


def cmd_eval(a):
    logging.basicConfig(level=logging.WARNING)
    client = EdgarClient(a.cache, max_rps=a.max_rps)
    tickers = load_tickers(client)
    symbols = _symbols(a.symbols_file)
    t0 = time.monotonic()
    free0 = press.free_gb(a.cache)
    samples = press.build_sample(client, symbols, tickers, a.n, a.seed, datetime.fromisoformat(a.start).date(), print)
    if a.half != "both":
        samples = [s for s in samples if s.half == a.half]
    print(f"sample: {len(samples)} releases (seed {a.seed}, from {a.start}); "
          f"dev {sum(s.half == 'dev' for s in samples)}, holdout {sum(s.half == 'holdout' for s in samples)}; "
          f"extractor: regex{' + llm' if a.llm else ''}{'' if not a.no_anchor else ', no prior-year anchor'}, "
          f"min confidence {a.min_confidence}")
    rows = press.evaluate(client, samples, _llm(a), not a.no_anchor, a.min_confidence, a.min_free_gb, print)
    out = {}
    for half in ("dev", "holdout"):
        part = [r for r in rows if r["half"] == half]
        if part:
            out[half] = _print_summary(half, part)
    if a.errors:
        shown = 0
        print("\nerrors and misses:")
        for r in rows:
            if r["status"] in ("correct",) or shown >= a.errors or (a.half == "both" and r["half"] == "holdout" and not a.show_holdout):
                continue
            shown += 1
            print(f"  [{r['half']}] {r['symbol']:<6} {r['period_end']} {r['status']:<10} truth {r['truth']:>8.3f} "
                  f"got {r['got']!s:>8} regex {r['regex_value']!s:>8} {r['confidence']:<6} {r['method']:<11} "
                  f"{r['category']} {r['reason']}\n      {r.get('url', '')}\n      {r['snippet'][:160]}")
    secs = time.monotonic() - t0
    print(f"\n{client.requests} requests in {secs:.0f}s ({client.requests / max(secs, 1e-9):.1f}/s), {client.cache_hits} cache hits; "
          f"disk free {press.free_gb(a.cache):.2f} GB (was {free0:.2f} GB)")
    if a.save_json:
        Path(a.save_json).write_text(json.dumps({"summary": out, "rows": rows}, indent=1, default=str))
        print(f"saved {a.save_json}")


# ---- edgar-live -------------------------------------------------------------------------------
def cmd_live(a):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    client = EdgarClient(a.cache, max_rps=a.max_rps)
    tickers = load_tickers(client)
    universe = {}
    for sym in _symbols(a.symbols_file):
        co = tickers.get(sym)
        if co is not None:
            universe[sym] = co.cik
    store = None if a.dry_run else SignalStore(a.signals_db or Path(a.state) / "signals.db")
    llm = _llm(a)
    since = live.to_engine_naive(a.since) if a.since else live.now_et() - timedelta(hours=a.lookback_hours)
    seen: set[str] = set()
    print(f"edgar-live: {len(universe)} symbols, since {since:%Y-%m-%d %H:%M} ET, "
          f"extractor regex{' + llm' if llm else ''}, store {'(dry run)' if store is None else store.path}")
    while True:
        t0 = live.now_et()
        try:
            results = live.run_once(client, universe, store, since, llm=llm, latency_minutes=a.latency_min,
                                    min_confidence=a.min_confidence, now=live.now_et, seen=seen)
        except Exception as e:                       # EDGAR hiccup: keep polling
            logging.getLogger("mtc.edgar.live").warning("poll failed: %s: %s", type(e).__name__, e)
            results = []
        else:
            since = max(since, t0 - timedelta(minutes=a.overlap_min))
        for r in results:
            print("  " + r.line())
        if a.once:
            break
        time.sleep(max(1.0, a.every))


def register(sub, root: Path) -> None:
    def common(s):
        s.add_argument("--cache", default=str(root / "data" / "edgar"), help="EDGAR response cache dir")
        s.add_argument("--max-rps", type=float, default=8, help="requests/second cap (SEC limit is 10)")
        s.add_argument("--llm", action="store_true", help="also ask the local model (MTC_LLM_URL/KEY)")
        s.add_argument("--min-confidence", default="medium", choices=("high", "medium", "low"),
                       help="least regex confidence that counts as an answer")

    s = sub.add_parser("edgar-live", help="live EPS / SUE from 8-K earnings press releases -> signal store")
    common(s)
    s.add_argument("--symbols-file", required=True, help="the universe: tickers, whitespace/comma separated")
    s.add_argument("--signals-db", help="default: <state>/signals.db")
    s.add_argument("--once", action="store_true", help="poll once and exit")
    s.add_argument("--every", type=float, default=60.0, help="seconds between polls")
    s.add_argument("--since", help='engine time (ET) to start from, e.g. "2026-12-10 16:00"')
    s.add_argument("--lookback-hours", type=float, default=24.0, help="first poll looks back this far when --since is not given")
    s.add_argument("--overlap-min", type=float, default=10.0, help="each poll re-reads this many minutes of the feed")
    s.add_argument("--latency-min", type=float, default=5.0, help="minutes from acceptance to usable")
    s.add_argument("--dry-run", action="store_true", help="print, write nothing")
    s.set_defaults(fn=cmd_live)

    s = sub.add_parser("edgar-press-eval", help="measure the press-release EPS extractor against XBRL")
    common(s)
    s.add_argument("--n", type=int, default=300, help="releases to sample (one per company)")
    s.add_argument("--symbols-file", default=str(root / "data" / "research" / "candidates.txt"))
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--start", default="2018-01-01", help="earliest quarter end sampled")
    s.add_argument("--half", default="both", choices=("dev", "holdout", "both"))
    s.add_argument("--no-anchor", action="store_true", help="don't use last year's XBRL EPS to confirm table rows")
    s.add_argument("--min-free-gb", type=float, default=1.0, help="stop fetching when free disk falls below this")
    s.add_argument("--errors", type=int, default=40, help="error / miss lines to print")
    s.add_argument("--show-holdout", action="store_true", help="also list the held-out half's errors")
    s.add_argument("--save-json", help="write every row here")
    s.set_defaults(fn=cmd_eval)
