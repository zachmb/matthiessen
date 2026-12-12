"""mtc: the command-line tool.

  mtc synth                         make sample data in data/bars
  mtc backtest [-s NAME]            run strategies over historical data
  mtc paper                         run paper/live-stage strategies against the paper broker
  mtc live --broker mod:Class       run live-stage strategies with real money (production box only)
  mtc report --db state/paper.db    positions, P&L, rejections and halts
  mtc review NAME --db ...          promotion checklist for one strategy
  mtc payouts --period 2026-12      profit share above the high-water mark (live ledger)
  mtc kill [NAME] / mtc unkill [NAME]
"""
from __future__ import annotations

import argparse
import importlib
import os
import sys
from datetime import datetime
from pathlib import Path

from . import config as config_mod
from .accounting import payouts
from .alerts import Alerter
from .brokers import paper_broker
from .data import feed, synthetic, write_symbol
from .engine import Engine
from .ledger import Ledger
from .metrics import fmt, summarize
from .review import review
from .risk import KillSwitch

ROOT = Path(__file__).resolve().parents[1]


def _date(s):
    return datetime.fromisoformat(s) if s else None


def _symbols(firm, names):
    syms = set()
    for n, c in firm.strategies.items():
        if names is None or n in names:
            syms.update(c.symbols)
    return sorted(syms) or None


def _paper_broker(firm):
    return paper_broker(firm)


def cmd_synth(a):
    out = Path(a.out)
    specs = {"AAA": dict(kappa=8.0, seed=1), "BBB": dict(kappa=0.0, drift=0.15, seed=2), "CCC": dict(kappa=3.0, seed=3)}
    for sym, kw in specs.items():
        write_symbol(out / f"{sym}.csv", synthetic(sym, days=a.days, **kw))
    print(f"wrote {', '.join(specs)} ({a.days} daily bars each) to {out}")


def _signal_store(path):
    if not path:
        return None
    if not Path(path).exists():
        sys.exit(f"no signal store at {path}")
    from .signals.store import SignalStore
    return SignalStore(path)


def _warn_no_signals(eng, signals) -> None:
    """Event strategies (a `kind` param) read ctx.signals; without a store they silently trade nothing."""
    if signals is not None:
        return
    needy = [n for n, c in eng.active.items() if "kind" in (c.params or {})]
    if needy:
        print(f"warning: {', '.join(needy)} read{'s' if len(needy) == 1 else ''} signals but no "
              f"--signals-db was given, so {'it' if len(needy) == 1 else 'they'} will trade nothing",
              file=sys.stderr)


def _run(a, mode, broker, db):
    firm = config_mod.load(a.config)
    only = [a.strategy] if getattr(a, "strategy", None) else None
    if only and only[0] not in firm.strategies:
        sys.exit(f"unknown strategy {only[0]!r}")
    ledger = Ledger(db, mode=mode)
    alerts = Alerter("env" if mode != "backtest" else None)
    signals = _signal_store(getattr(a, "signals_db", None))
    eng = Engine(firm, broker, ledger, mode=mode, state_dir=Path(a.state), alerts=alerts, only=only,
                 signals=signals)
    if not eng.active:
        sys.exit(f"no strategies at a stage that runs in {mode} mode")
    _warn_no_signals(eng, signals)
    bars = feed(a.data, _symbols(firm, list(eng.active)), _date(a.start), _date(a.end))
    traded = eng.run(bars)
    print(f"{mode}: {len(eng.active)} strateg{'y' if len(eng.active) == 1 else 'ies'}, {traded} new bars traded")
    for name in eng.active:
        print(f"  {name:<24} {fmt(summarize(ledger.equity_curve(name), len(ledger.fills(name))))}")
        if eng.gateway.rejections[name]:
            print(f"  {'':<24} {eng.gateway.rejections[name]} orders rejected by risk (see mtc report)")
    return ledger


def cmd_backtest(a):
    import tempfile
    db = a.db or str(Path(tempfile.mkdtemp()) / "backtest.db")
    _run(a, "backtest", _paper_broker(config_mod.load(a.config)), db)
    print(f"ledger: {db}")


def cmd_paper(a):
    _run(a, "paper", _paper_broker(config_mod.load(a.config)), a.db or str(Path(a.state) / "paper.db"))


def cmd_live(a):
    if os.environ.get("MTC_ALLOW_LIVE") != "1":
        sys.exit("refusing to trade real money: set MTC_ALLOW_LIVE=1 on the production box")
    mod, _, cls = a.broker.partition(":")
    broker = getattr(importlib.import_module(mod), cls)()
    if not broker.live:
        sys.exit(f"{a.broker} is not a live broker")
    _run(a, "live", broker, a.db or str(Path(a.state) / "live.db"))


def cmd_report(a):
    ledger = Ledger(a.db)
    names = sorted({f[1] for f in ledger.fills()} | {e[1] for e in ledger.events() if e[1] != "*"})
    for name in names:
        print(f"{name}\n  {fmt(summarize(ledger.equity_curve(name), len(ledger.fills(name))))}")
        for (s, sym), q in ledger.positions(name).items():
            print(f"  position {sym}: {q:g}")
    for ts, strat, kind, detail in ledger.events():
        if kind in ("halt", "error") or a.all:
            print(f"{ts} {kind:<6} {strat}: {detail[:200]}")


def cmd_review(a):
    firm = config_mod.load(a.config)
    cfg = firm.strategies.get(a.name) or sys.exit(f"unknown strategy {a.name!r}")
    ok, lines, _ = review(cfg, Ledger(a.db), state_dir=a.state)
    print(f"{a.name} ({cfg.stage}, owner {cfg.owner})")
    print("\n".join("  " + l for l in lines))
    print("READY for the next stage: edit config/allocations.toml and open a PR." if ok else "NOT ready.")
    sys.exit(0 if ok else 1)


def cmd_payouts(a):
    rows = payouts(config_mod.load(a.config), Ledger(a.db), a.period)
    if not rows:
        print("no live strategies")
    for r in rows:
        print(f"{r['period']} {r['strategy']:<24} {r['owner']:<16} net P&L ${r['cum_pnl']:,.2f}  "
              f"above high-water mark ${r['profit']:,.2f} x {r['share']:.0%} = ${r['payout']:,.2f}")


def cmd_kill(a):
    KillSwitch(a.state).kill(a.name, a.reason)
    Alerter("env").send(f"KILL {'ALL' if a.name is None else a.name}: {a.reason or 'manual'}")
    print("kill switch on for " + ("everything" if a.name is None else a.name))


def cmd_unkill(a):
    KillSwitch(a.state).unkill(a.name)
    print("kill switch off for " + ("everything" if a.name is None else a.name))


def main(argv=None):
    p = argparse.ArgumentParser(prog="mtc", description="Matthiessen trading engine")
    p.add_argument("--config", default=str(ROOT / "config" / "allocations.toml"))
    p.add_argument("--state", default=str(ROOT / "state"))
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("synth", help="write sample data")
    s.add_argument("--out", default=str(ROOT / "data" / "bars"))
    s.add_argument("--days", type=int, default=750)
    s.set_defaults(fn=cmd_synth)

    for name, fn in (("backtest", cmd_backtest), ("paper", cmd_paper), ("live", cmd_live)):
        s = sub.add_parser(name)
        s.add_argument("-s", "--strategy")
        s.add_argument("--data", default=str(ROOT / "data" / "bars"))
        s.add_argument("--start")
        s.add_argument("--end")
        s.add_argument("--db")
        s.add_argument("--signals-db", help="SignalStore for strategies that read ctx.signals "
                       "(PEAD and other event strategies trade nothing without it)")
        if name == "live":
            s.add_argument("--broker", required=True, help="module:Class of a live broker adapter")
        s.set_defaults(fn=fn)

    s = sub.add_parser("report")
    s.add_argument("--db", default=str(ROOT / "state" / "paper.db"))
    s.add_argument("--all", action="store_true", help="include every rejection")
    s.set_defaults(fn=cmd_report)

    s = sub.add_parser("review")
    s.add_argument("name")
    s.add_argument("--db", default=str(ROOT / "state" / "paper.db"))
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("payouts")
    s.add_argument("--period", required=True, help="e.g. 2026-12")
    s.add_argument("--db", default=str(ROOT / "state" / "live.db"))
    s.set_defaults(fn=cmd_payouts)

    for name, fn in (("kill", cmd_kill), ("unkill", cmd_unkill)):
        s = sub.add_parser(name)
        s.add_argument("name", nargs="?")
        s.add_argument("--reason", default="")
        s.set_defaults(fn=fn)

    # Extra commands live in mtc/commands/<name>.py, each with register(subparsers, root).
    import pkgutil
    from . import commands
    for m in sorted(pkgutil.iter_modules(commands.__path__), key=lambda m: m.name):
        importlib.import_module(f"{commands.__name__}.{m.name}").register(sub, ROOT)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
