"""mtc signals-*: fetch text, score it on the local models, inspect it, backtest with it.

  mtc signals-fetch --symbols AAPL,MSFT --start 2026-01-01 [--end ...]   Alpaca news -> store
  mtc signals-import FILE.jsonl                                          any other text -> store
  mtc signals-score [--model default] [--prompt-version v1] [--workers 4]
  mtc signals-show AAPL [--kind news_sentiment] [--days 7] [--end ...]
  mtc signals-backtest [-s NAME] [--data ...] [--start ...] [--end ...]
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import config as config_mod
from ..brokers import paper_broker
from ..data import feed
from ..engine import Engine
from ..ledger import Ledger
from ..metrics import fmt, summarize
from ..signals import SignalStore, fetch_news, import_jsonl, score_items


def _store(a, **kw) -> SignalStore:
    return SignalStore(a.signals_db or Path(a.state) / "signals.db", **kw)


def _dt(s):
    return datetime.fromisoformat(s) if s else None


def run_backtest(config_path, data_dir, store: SignalStore, state_dir, only=None, start=None, end=None,
                 db: str | None = None):
    """The normal backtest flow, with the signal store handed to every strategy's Context."""
    firm = config_mod.load(config_path)
    if only and any(n not in firm.strategies for n in only):
        raise SystemExit(f"unknown strategy in {only}")
    ledger = Ledger(db or str(Path(tempfile.mkdtemp()) / "backtest.db"), mode="backtest")
    eng = Engine(firm, paper_broker(firm), ledger, mode="backtest", state_dir=Path(state_dir),
                 only=only, signals=store)
    if not eng.active:
        raise SystemExit("no strategies to run")
    syms = sorted({s for n, c in eng.active.items() for s in c.symbols}) or None
    traded = eng.run(feed(data_dir, syms, start, end))
    return eng, ledger, traded


def cmd_fetch(a):
    items = fetch_news([s.strip() for s in a.symbols.split(",") if s.strip()], a.start, a.end)
    st = _store(a)
    new = st.add_items(items)
    print(f"fetched {len(items)} news items, {new} new; store now has {st.count()[0]} items")


def cmd_import(a):
    st = _store(a)
    items = import_jsonl(a.file)
    print(f"imported {len(items)} items, {st.add_items(items)} new")


def cmd_score(a):
    st = _store(a)
    res = score_items(st, kind=a.kind, model=a.model, prompt_version=a.prompt_version,
                      latency=timedelta(minutes=a.latency_min), workers=a.workers,
                      symbols=[s.strip() for s in a.symbols.split(",")] if a.symbols else None,
                      max_items=a.limit)
    print(f"scored {res['scored']}, errors {res['errors']} "
          f"(model {a.model}, prompt {a.prompt_version}, kind {a.kind})")
    for e in res["error_samples"]:
        print(f"  e.g. {e}")


def cmd_show(a):
    end = _dt(a.end) or datetime.now(timezone.utc).replace(tzinfo=None)
    rows = _store(a, model=a.model, prompt_version=a.prompt_version).query(
        a.symbol, a.kind, end - timedelta(days=a.days), end)
    if not rows:
        print(f"no {a.kind} signals for {a.symbol.upper()} in the {a.days} days to {end:%Y-%m-%d %H:%M}")
    for ts, v, meta in rows:
        print(f"{ts:%Y-%m-%d %H:%M}  {v:+.2f}  {meta.get('horizon', ''):<8} {meta.get('headline', '')[:90]}")


def cmd_backtest(a):
    store = _store(a, model=a.model, prompt_version=a.prompt_version)
    eng, ledger, traded = run_backtest(a.config, a.data, store, a.state,
                                       [a.strategy] if a.strategy else None, _dt(a.start), _dt(a.end), a.db)
    print(f"signals-backtest: {len(eng.active)} strategies, {traded} bars, "
          f"{store.count()[1]} signals in store")
    for name in eng.active:
        print(f"  {name:<24} {fmt(summarize(ledger.equity_curve(name), len(ledger.fills(name))))}")
    print(f"ledger: {ledger.path}")


def register(sub, root: Path) -> None:
    def add(name, fn, help_):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--signals-db", help="default: <state>/signals.db")
        s.set_defaults(fn=fn)
        return s

    s = add("signals-fetch", cmd_fetch, "fetch Alpaca news into the signal store")
    s.add_argument("--symbols", required=True)
    s.add_argument("--start", required=True)
    s.add_argument("--end")

    s = add("signals-import", cmd_import, "import text items from a JSONL file")
    s.add_argument("file")

    s = add("signals-score", cmd_score, "score unscored items with the local models")
    s.add_argument("--kind", default="news_sentiment")
    s.add_argument("--model", default="default")
    s.add_argument("--prompt-version", default="v1")
    s.add_argument("--workers", type=int, default=4)
    s.add_argument("--latency-min", type=float, default=5.0, help="minutes from publish to usable")
    s.add_argument("--symbols", help="only score these symbols")
    s.add_argument("--limit", type=int, help="score at most this many (item, symbol) pairs")

    s = add("signals-show", cmd_show, "print recent signals for a symbol")
    s.add_argument("symbol")
    s.add_argument("--kind", default="news_sentiment")
    s.add_argument("--days", type=float, default=7)
    s.add_argument("--end")
    s.add_argument("--model")
    s.add_argument("--prompt-version")

    s = add("signals-backtest", cmd_backtest, "backtest with signals available to strategies")
    s.add_argument("-s", "--strategy")
    s.add_argument("--data", default=str(root / "data" / "bars"))
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--db")
    s.add_argument("--model")
    s.add_argument("--prompt-version")
