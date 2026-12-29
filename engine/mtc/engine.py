"""The run loop shared by backtest, paper and live. Only the feed and the broker change."""
from __future__ import annotations

import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Iterable

from .alerts import Alerter
from .brokers.base import Broker
from .config import FirmConfig, StrategyConfig
from .gateway import Gateway
from .ledger import Ledger
from .risk import KillSwitch, RiskEngine
from .strategy import Context, Strategy
from .types import Bar

PRE_OPEN_TIME = time(9, 25)       # when pre_open hooks run, US/Eastern (naive)

MODE_STAGES = {"backtest": ("backtest", "paper", "live"), "paper": ("paper", "live"), "live": ("live",)}


@dataclass
class Engine:
    firm: FirmConfig
    broker: Broker
    ledger: Ledger
    mode: str = "backtest"
    state_dir: Path = Path("state")
    alerts: Alerter = field(default_factory=lambda: Alerter(None))
    only: list[str] | None = None        # restrict to these strategy names
    signals: object | None = None        # SignalStore handed to every strategy's Context
    allow_position_mismatch: bool = False

    def __post_init__(self):
        if self.mode not in MODE_STAGES:
            raise ValueError(f"mode must be one of {list(MODE_STAGES)}")
        if self.mode == "live" and not self.broker.live:
            raise ValueError("live mode needs a live broker adapter")
        if self.mode != "live" and self.broker.live:
            raise ValueError(f"{self.mode} mode must not use a live broker")
        if self.mode == "backtest" and hasattr(self.signals, "freeze"):
            self.signals.freeze()                            # the store can't change mid-backtest
        self.kill = KillSwitch(self.state_dir)
        self.risk = RiskEngine(self.firm, self.ledger, self.kill)
        self.gateway = Gateway(self.ledger, self.broker, self.risk, self.alerts)
        self.active: dict[str, StrategyConfig] = {
            n: c for n, c in self.firm.strategies.items()
            if c.stage in MODE_STAGES[self.mode] and (self.only is None or n in self.only)}
        self.strats, self.ctx = {}, {}
        for name, cfg in self.active.items():
            self.strats[name] = cfg.load()
            # strategies that only need recent bars can set `history = N` to save memory
            self.ctx[name] = Context(name, self.ledger, max_history=getattr(self.strats[name], "history", 5000),
                                     signals=self.signals, pending=self.gateway.pending)
            self.ctx[name].params = cfg.params
            self.strats[name].on_start(self.ctx[name])
        self._day: date | None = None
        self._pre_open_day: date | None = None               # day whose pre_open already ran
        self._xs_ts: datetime | None = None                 # timestamp being collected
        self._xs_bars: dict[str, dict[str, Bar]] = {}       # strategy -> symbol -> bar
        self.reconcile()

    def reconcile(self) -> None:
        """Before trading against a real venue (live, or a broker's own paper account), the venue's
        positions must match the ledger. A mismatch means fills were missed or someone traded the
        account by hand, and trading on top of that is how losses get out of control."""
        if not getattr(self.broker, "reconciles", False):
            return
        venue = {k: v for k, v in self.broker.positions().items() if abs(v) > 1e-9}
        ours = self.ledger.net_positions()
        diff = {s: (ours.get(s, 0.0), venue.get(s, 0.0)) for s in set(venue) | set(ours)
                if abs(ours.get(s, 0.0) - venue.get(s, 0.0)) > 1e-6}
        if diff:
            msg = "positions don't match the venue (ledger, venue): " + ", ".join(f"{s} {a:g} vs {b:g}" for s, (a, b) in sorted(diff.items()))
            self.ledger.event("*", "reconcile", msg)
            self.alerts.send("RECONCILE " + msg)
            if not self.allow_position_mismatch:
                raise RuntimeError(msg)

    def run(self, bars: Iterable[Bar]) -> int:
        """Process bars. With a persistent ledger, bars at or before the last processed bar only
        warm up strategy history and prices, so re-running paper/live never trades a bar twice.
        Returns the number of bars traded."""
        done = self.ledger.get_meta("last_ts")
        done = datetime.fromisoformat(done) if done else None
        last_ts, traded = None, 0
        for bar in bars:
            if done is not None and bar.ts <= done:
                self.warm(bar)
                continue
            self.step(bar)
            last_ts, traded = bar.ts, traded + 1
            if self.mode != "backtest":
                self.ledger.set_meta("last_ts", last_ts.isoformat())   # long-running paper/live
        self.flush()
        if last_ts is not None:
            self.ledger.snapshot(last_ts.date(), self.active)
            self.ledger.set_meta("last_ts", last_ts.isoformat())
        return traded

    def warm(self, bar: Bar) -> None:
        self.ledger.mark(bar.symbol, bar.close)
        self.risk.observe(bar)
        self._day = bar.ts.date()
        for name, strat in self.strats.items():
            symbols = strat.symbols or self.active[name].symbols
            if not symbols or bar.symbol in symbols:
                self.ctx[name]._record(bar)

    def flush(self) -> None:
        """Run cross-sectional strategies on the timestamp collected so far. step() calls this
        when the first bar of a new timestamp arrives; streaming loops call it after each batch."""
        ts, self._xs_ts = self._xs_ts, None
        batches, self._xs_bars = self._xs_bars, {}
        for name, bars in batches.items():
            if not bars or self.kill.killed(name):
                continue
            try:
                targets = self.strats[name].on_bars(ts, bars, self.ctx[name])
            except Exception as e:
                self.kill.kill(name, f"exception: {e!r}")
                self.ledger.event(name, "error", traceback.format_exc(), ts)
                self.alerts.send(f"ERROR {name} crashed and was stopped: {e!r}")
                continue
            if targets:
                self.gateway.set_targets(self.active[name], dict(targets), ts)

    def pre_open(self, ts: datetime) -> None:
        """Run strategies' pre_open hooks. step() calls this on the first bar of each day, before
        any fills, so their market orders fill at that day's open. A live loop calls it at 09:25.
        Runs at most once per day."""
        if self._pre_open_day == ts.date():
            return
        self._pre_open_day = ts.date()
        for name, strat in self.strats.items():
            if type(strat).pre_open is Strategy.pre_open or self.kill.killed(name):
                continue
            ctx = self.ctx[name]
            ctx.now = ts
            try:
                targets = strat.pre_open(ts, ctx)
            except Exception as e:
                self.kill.kill(name, f"exception: {e!r}")
                self.ledger.event(name, "error", traceback.format_exc(), ts)
                self.alerts.send(f"ERROR {name} crashed and was stopped: {e!r}")
                continue
            if targets:
                self.gateway.set_targets(self.active[name], dict(targets), ts)

    def step(self, bar: Bar) -> None:
        if self._xs_ts is not None and bar.ts != self._xs_ts:
            self.flush()                                         # orders go in before the next bar fills
        d = bar.ts.date()
        if self._day is not None and d != self._day:
            self.ledger.snapshot(self._day, self.active)        # close out yesterday's equity
        if d != self._day:
            self.pre_open(datetime.combine(d, PRE_OPEN_TIME))   # before today's first fill
        self._day = d

        # 1. orders sent on earlier bars fill now
        self.gateway.on_fills(self.broker.on_bar(bar))
        self.gateway.on_cancels(self.broker.drain_cancels())
        # 2. mark to market
        self.ledger.mark(bar.symbol, bar.close)
        self.risk.observe(bar)
        # 3. loss limits
        for name, why in self.risk.check_losses(self.active, bar.ts):
            self.ledger.event(name, "halt", why, bar.ts)
            self.alerts.send(f"HALT {name}: {why}")
        # 4. strategies decide
        for name, strat in self.strats.items():
            symbols = strat.symbols or self.active[name].symbols
            if symbols and bar.symbol not in symbols:
                continue
            ctx = self.ctx[name]
            ctx._record(bar)
            if strat.cross_sectional:
                self._xs_bars.setdefault(name, {})[bar.symbol] = bar
                self._xs_ts = bar.ts
                continue
            if self.kill.killed(name):
                continue
            try:
                targets = strat.on_bar(bar, ctx)
            except Exception as e:
                self.kill.kill(name, f"exception: {e!r}")
                self.ledger.event(name, "error", traceback.format_exc(), bar.ts)
                self.alerts.send(f"ERROR {name} crashed and was stopped: {e!r}")
                continue
            if targets:
                self.gateway.set_targets(self.active[name], dict(targets), bar.ts)
