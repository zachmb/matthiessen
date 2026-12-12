"""Alpaca commands: record data, run the streaming paper/live loop, inspect the account.

  mtc alpaca-record --symbols AAPL,MSFT --timeframe 1Day
  mtc alpaca-run --mode paper --timeframe 1Min
  MTC_ALLOW_LIVE=1 mtc alpaca-run --mode live --timeframe 1Min
  mtc alpaca-account [--live]
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _symbols(a, firm=None) -> list[str]:
    if getattr(a, "symbols", None):
        return [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    from .. import config as config_mod
    firm = firm or config_mod.load(a.config)
    syms = sorted({s for c in firm.strategies.values() for s in c.symbols})
    if not syms:
        sys.exit("no symbols: pass --symbols or list them in the config")
    return syms


def cmd_record(a, root):
    from ..feeds.alpaca import record
    start = datetime.fromisoformat(a.start) if a.start else None
    added = record(_symbols(a), a.timeframe, a.data or root / "data" / "bars", start=start, feed=a.feed)
    for sym, n in added.items():
        print(f"{sym}: +{n} bars")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _etnow() -> datetime:
    """Engine time: naive US/Eastern."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None)


def cmd_run(a, root):
    from .. import config as config_mod
    from ..alerts import Alerter
    from ..brokers.alpaca import AlpacaBroker, parse_ts
    from ..data import feed as file_feed
    from ..engine import Engine
    from ..feeds.alpaca import poll_bars
    from ..ledger import Ledger

    live = a.mode == "live"
    if live and os.environ.get("MTC_ALLOW_LIVE") != "1":
        sys.exit("refusing to trade real money: set MTC_ALLOW_LIVE=1 on the production box")
    firm = config_mod.load(a.config)
    state = Path(a.state)
    db = a.db or str(state / ("live.db" if live else "alpaca-paper.db"))
    broker = AlpacaBroker(paper=not live)
    ledger = Ledger(db, mode=a.mode)
    from ..cli import _signal_store, _warn_no_signals
    signals = _signal_store(a.signals_db)
    eng = Engine(firm, broker, ledger, mode=a.mode, state_dir=state, alerts=Alerter("env"),
                 only=[a.strategy] if a.strategy else None, signals=signals)
    if not eng.active:
        sys.exit(f"no strategies at a stage that runs in {a.mode} mode")
    _warn_no_signals(eng, signals)
    symbols = _symbols(a, firm)

    # Warm up history from recorded files without trading.
    last = ledger.get_meta("last_ts")
    last = datetime.fromisoformat(last) if last else None
    since = last or (_etnow() - timedelta(minutes=5))         # engine time (US/Eastern)
    data_dir = Path(a.data or root / "data" / "bars")
    if data_dir.exists():
        try:
            for bar in file_feed(data_dir, symbols, end=since):     # history only; streaming trades the rest
                eng.warm(bar)
        except FileNotFoundError as e:
            print(f"warm-up skipped: {e}")
    print(f"alpaca-run {a.mode}: {len(eng.active)} strategies, {symbols}, {a.timeframe} bars after {since.isoformat()} -> {db}")

    try:
        while True:
            if not a.ignore_clock:
                c = broker.clock_info()
                if not c.get("is_open"):
                    wait = (parse_ts(c["next_open"]) - _utcnow()).total_seconds()
                    if wait <= 6 * 60:
                        # 09:25ish: strategies trade overnight news; market orders queue for the open
                        eng.pre_open(_etnow())
                        time.sleep(max(1.0, wait))
                        continue
                    if wait > 6 * 60 + 60:
                        time.sleep(min(wait - 6 * 60, 6 * 3600))    # wake up for the pre-open
                        continue
                    print(f"market closed; sleeping {wait / 3600:.1f}h until {c['next_open']}")
                    time.sleep(max(60.0, min(wait, 6 * 3600)))
                    continue
                close_at = parse_ts(c["next_close"])
                stop = lambda: _utcnow() > close_at + timedelta(minutes=2)
            else:
                stop = lambda: False
            for bar in poll_bars(symbols, a.timeframe, since, every=a.every, feed=a.feed, stop=stop):
                eng.step(bar)
                since = max(since, bar.ts)
            ledger.snapshot(since.date(), eng.active)
    except KeyboardInterrupt:
        print("stopping; open orders stay at Alpaca (day orders expire at the close)")
    finally:
        ledger.snapshot(since.date(), eng.active)


def cmd_account(a, root):
    from ..brokers.alpaca import AlpacaBroker
    from ..ledger import Ledger
    b = AlpacaBroker(paper=not a.live)
    acct = b.account()
    print(f"{'LIVE' if a.live else 'paper'} account: equity ${float(acct.get('equity', 0)):,.2f}, "
          f"buying power ${float(acct.get('buying_power', 0)):,.2f}, pattern day trader: {acct.get('pattern_day_trader')}")
    venue = b.positions()
    for sym, q in sorted(venue.items()):
        print(f"  {sym}: {q:g}")
    db = a.db or str(Path(a.state) / ("live.db" if a.live else "alpaca-paper.db"))
    if Path(db).exists():
        ours = Ledger(db).net_positions()
        diff = {s for s in set(ours) | set(venue) if abs(ours.get(s, 0) - venue.get(s, 0)) > 1e-6}
        print("ledger matches the account" if not diff else
              "MISMATCH: " + ", ".join(f"{s} ledger {ours.get(s, 0):g} vs venue {venue.get(s, 0):g}" for s in sorted(diff)))
    else:
        print(f"(no ledger at {db} to compare)")


def register(sub, root):
    s = sub.add_parser("alpaca-record", help="append Alpaca bars to the data directory")
    s.add_argument("--symbols", help="comma-separated; default: every symbol in the config")
    s.add_argument("--timeframe", default="1Day")
    s.add_argument("--start", help="first date when a file doesn't exist yet (default: 2 years ago)")
    s.add_argument("--data")
    s.add_argument("--feed", default="iex", choices=["iex", "sip"])
    s.set_defaults(fn=lambda a: cmd_record(a, root))

    s = sub.add_parser("alpaca-run", help="stream bars and trade on Alpaca (paper or live)")
    s.add_argument("--mode", choices=["paper", "live"], default="paper")
    s.add_argument("--timeframe", default="1Min")
    s.add_argument("--symbols")
    s.add_argument("-s", "--strategy")
    s.add_argument("--data", help="recorded bars for warm-up")
    s.add_argument("--db")
    s.add_argument("--every", type=float, default=10.0, help="seconds between polls")
    s.add_argument("--feed", default="iex", choices=["iex", "sip"])
    s.add_argument("--signals-db", help="SignalStore for strategies that read ctx.signals")
    s.add_argument("--ignore-clock", action="store_true", help="stream even when the market is closed")
    s.set_defaults(fn=lambda a: cmd_run(a, root))

    s = sub.add_parser("alpaca-account", help="account equity, positions, and ledger match")
    s.add_argument("--live", action="store_true")
    s.add_argument("--db")
    s.set_defaults(fn=lambda a: cmd_account(a, root))
