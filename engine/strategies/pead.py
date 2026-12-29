"""Post-earnings-announcement drift (PEAD): buy the biggest positive earnings surprises, short
the biggest negative ones, hold for about a quarter. See docs/EDGE.md for the hypothesis, the
evidence and the test results.

Cross-sectional: the engine calls on_bars once per day with every symbol's bar. All state is
kept per symbol, so a day costs one signal lookup per symbol and nothing more.

Timing on daily bars: with enter_at_open (the default), pre_open runs at 09:25 each day and
buys surprises that arrived since the last check at that day's open, so an after-close filing on
day d is bought at the open of d+1 (what `mtc event-study` measures). On real data that one
session was worth about 1.2%/yr. on_bars at the close also catches intraday filings, for the
next open. With enter_at_open = false, entries wait for the close (`--entry-lag 1`).

Params (config/allocations.toml):
  kind               signal kind in the SignalStore                       "sue"
  long_q             go long at or above this trailing percentile          0.8
  short_q            go short at or below this one; None = long-only       0.2
  long_only          true = never short (same as short_q = None)           false
  hold_days          trading days to hold                                  60
  dollars_per_name   position size                                         2000
  min_price          skip stocks whose close is below this                 5
  min_dollar_volume  skip if the 20-day average dollar volume is below     1e6
  max_names          most positions held at once                           40
  window_days        trailing window for the breakpoints                   365
  min_history        signals needed in the window before trading           30
  max_signal_age_days  ignore a signal first seen this many days late      5
  enter_at_open      enter at the open after the news (pre_open hook)      true
  hedge_symbol       short this ETF against the long book (e.g. "IWM")      none
  hedge_ratio        hedge dollars per long dollar (beta to the ETF)        0.8
  hedge_band         re-size the hedge only when it is this far off         0.10
  stale_bars         a held name with no bar for this many sessions in a     5
                     row has stopped trading (delisted, acquired): free its
                     slot. The position stays at its last price; nothing can trade it.

The strategy's limits must allow it: max_gross >= max_names x dollars_per_name, and
max_position / max_order_qty >= dollars_per_name / min_price shares.
"""
from __future__ import annotations

from datetime import timedelta

from mtc.research.events import TrailingBreakpoints
from mtc.strategy import Strategy

ADV_DAYS = 20


class PEAD(Strategy):
    cross_sectional = True
    history = 30            # only the last ADV_DAYS bars are used; keeps memory flat on big universes

    def __init__(self, name, params=None):
        super().__init__(name, params)
        p = self.params
        self.kind = str(p.get("kind", "sue"))
        self.long_q = float(p.get("long_q", 0.8))
        sq = p.get("short_q", 0.2)
        # TOML has no null: use long_only = true (or short_q = "none") for a long-only book.
        long_only = bool(p.get("long_only", False)) or sq is None or (isinstance(sq, str) and sq.lower() in ("none", ""))
        self.short_q = None if long_only else float(sq)
        self.hold_days = int(p.get("hold_days", 60))
        self.dollars = float(p.get("dollars_per_name", 2000))
        self.min_price = float(p.get("min_price", 5))
        self.min_dollar_volume = float(p.get("min_dollar_volume", 1e6))
        self.max_names = int(p.get("max_names", 40))
        self.max_age = timedelta(days=float(p.get("max_signal_age_days", 5)))
        self.enter_at_open = bool(p.get("enter_at_open", True))
        hs = p.get("hedge_symbol")
        self.hedge = str(hs).upper() if hs and str(hs).lower() != "none" else None
        self.hedge_ratio = float(p.get("hedge_ratio", 0.8))
        self.hedge_band = float(p.get("hedge_band", 0.10))
        self.stale_bars = int(p.get("stale_bars", 5))
        self._bp = TrailingBreakpoints(timedelta(days=float(p.get("window_days", 365))),
                                       int(p.get("min_history", 30)))
        self._last_bar = {}         # symbol -> timestamp of its previous bar
        self._last_sig = {}         # symbol -> timestamp of the newest signal already handled
        self._held = {}             # symbol -> [target shares, bars seen since the order]
        self._closing = set()       # symbols we are getting out of
        self._missed = {}           # held/closing symbol -> sessions in a row with no bar

    def seed_breakpoints(self, rows) -> None:
        """Pre-load the trailing window with (availability, value) pairs, oldest first, so a run
        that starts today (paper, live) ranks surprises against a full year from its first day,
        as the backtest does once it has been running a year."""
        for ts, value in rows:
            if value == value:                          # not NaN
                self._bp.add(ts, value)

    # ---- helpers ------------------------------------------------------------------
    def _new_signals(self, ts, symbols, ctx):
        """Signals that arrived since each symbol's previous check: [(signal ts, symbol, value)]."""
        out = []
        two_days = timedelta(days=2)
        for sym in symbols:
            prev = self._last_bar.get(sym)
            self._last_bar[sym] = ts
            # Look back to the previous bar, so a Friday-evening filing is found on Monday.
            lookback = two_days if prev is None else max(two_days, ts - prev)
            seen = self._last_sig.get(sym)
            for sig_ts, value, _ in ctx.signals(sym, self.kind, lookback):
                if (seen is None or sig_ts > seen) and value == value:      # value == value: not NaN
                    out.append((sig_ts, sym, value))
                    self._last_sig[sym] = seen = sig_ts
        out.sort()
        return out

    def _liquid(self, sym, ctx) -> bool:
        recent = ctx.bars(sym, ADV_DAYS)
        if len(recent) < ADV_DAYS:
            return False
        return sum(b.close * b.volume for b in recent) / len(recent) >= self.min_dollar_volume

    def _wanted(self, ts, symbols, ctx):
        """Rank new signals against the trailing year of signals seen before them."""
        wanted = []
        new = self._new_signals(ts, symbols, ctx)
        for sig_ts, sym, value in new:
            pct = self._bp.rank(ts, value)
            if pct is None or ts - sig_ts > self.max_age:
                continue
            if pct >= self.long_q:
                wanted.append((abs(pct - 0.5), sym, 1))
            elif self.short_q is not None and pct <= self.short_q:
                wanted.append((abs(pct - 0.5), sym, -1))
        for _, _, value in new:
            self._bp.add(ts, value)
        return wanted

    def _open(self, wanted, price_of, ctx, targets):
        """Open new positions, strongest surprises first, while there is room."""
        wanted.sort(key=lambda w: (-w[0], w[1]))
        for _, sym, side in wanted:
            if sym in self._held:
                held = self._held[sym]
                if (held[0] > 0) == (side > 0):
                    held[1] = 0                         # a fresh surprise the same way: restart the clock
                else:
                    del self._held[sym]                 # it reversed: get out
                    self._closing.add(sym)
                    targets[sym] = 0
                continue
            if len(self._held) >= self.max_names or sym in self._closing:
                continue
            price = price_of(sym)
            if price is None or price < self.min_price or not self._liquid(sym, ctx):
                continue
            shares = round(self.dollars / price)
            if shares > 0:
                self._held[sym] = [side * shares, 0]

    # ---- the strategy -------------------------------------------------------------
    def pre_open(self, ts, ctx):
        if not self.enter_at_open or not self._last_bar:
            return None
        targets = {}
        def last_close(sym):
            b = ctx.bars(sym, 1)
            return b[-1].close if b else None
        self._open(self._wanted(ts, list(self._last_bar), ctx), last_close, ctx, targets)
        for sym, (shares, _) in self._held.items():
            targets[sym] = shares
        return targets

    def on_bars(self, ts, bars, ctx):
        # 1. Rank today's new signals against the trailing year of signals seen before today.
        wanted = self._wanted(ts, bars, ctx)

        # 2. Age what we hold; close what has been held long enough or never filled.
        #    A name with no bar for stale_bars sessions has stopped trading: without this it
        #    would hold a slot (and stay in the hedge) for the rest of the run.
        targets = {}
        for sym in set(self._held) | self._closing:
            if sym in bars:
                self._missed.pop(sym, None)
                continue
            self._missed[sym] = self._missed.get(sym, 0) + 1
            if self._missed[sym] >= self.stale_bars:
                self._held.pop(sym, None)
                self._closing.discard(sym)
                del self._missed[sym]
        for sym in list(self._closing):
            if sym in bars and ctx.position(sym) == 0:
                self._closing.discard(sym)
            else:
                targets[sym] = 0
        for sym in list(self._held):
            if sym not in bars:
                continue
            pos = self._held[sym]
            if pos[1] == 0 and ctx.position(sym) == 0 and ctx.pending(sym):
                continue                        # the entry is still on its way: the hold starts at the fill
            pos[1] += 1
            if pos[1] >= self.hold_days or (pos[1] == 1 and ctx.position(sym) == 0):
                del self._held[sym]
                self._closing.add(sym)
                targets[sym] = 0

        # 3. Open new positions (intraday news; after-close news is handled by pre_open).
        self._open(wanted, lambda sym: bars[sym].close, ctx, targets)

        for sym, (shares, _) in self._held.items():
            targets[sym] = shares
        self._hedge(bars, ctx, targets)
        return targets

    def _hedge(self, bars, ctx, targets):
        """Short the hedge ETF against the long book's dollar value, re-sized at the close only
        when it drifts more than hedge_band from the target (so it trades rarely)."""
        if not self.hedge or self.hedge not in bars:
            return
        price = bars[self.hedge].close
        long_dollars = 0.0
        for sym, (shares, _) in self._held.items():
            b = bars.get(sym) or (ctx.bars(sym, 1) or [None])[-1]
            if b is not None and shares > 0:
                long_dollars += shares * b.close
        want = -round(self.hedge_ratio * long_dollars / price) if price > 0 else 0
        have = ctx.position(self.hedge)
        if want == 0 or abs(want - have) > self.hedge_band * abs(want):
            targets[self.hedge] = want
