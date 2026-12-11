"""The one interface members write against.

A strategy sees each new bar and returns the positions it wants to hold (in shares or
contracts). It never places orders, never sees API keys, and runs unchanged in backtest,
paper and live.

    class MyStrategy(Strategy):
        def on_bar(self, bar, ctx):
            if ctx.history(bar.symbol, 20)[-1] < some_level:
                return {bar.symbol: 100}
            return {bar.symbol: 0}
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Mapping

from .types import Bar


class Context:
    """Read-only view of the world handed to a strategy on every bar."""

    def __init__(self, strategy: str, ledger, max_history: int = 5000, signals=None):
        self._strategy = strategy
        self._ledger = ledger
        self._signals = signals             # a SignalStore (mtc/signals), or None
        self.now = None                     # timestamp of the bar being processed
        self._closes: dict[str, deque] = defaultdict(lambda: deque(maxlen=max_history))
        self._bars: dict[str, deque] = defaultdict(lambda: deque(maxlen=max_history))
        self.params: dict = {}

    def _record(self, bar: Bar) -> None:
        self.now = bar.ts
        self._closes[bar.symbol].append(bar.close)
        self._bars[bar.symbol].append(bar)

    def history(self, symbol: str, n: int | None = None) -> list[float]:
        """Most recent closes for a symbol, oldest first (includes the current bar)."""
        h = list(self._closes[symbol])
        return h if n is None else h[-n:]

    def bars(self, symbol: str, n: int | None = None) -> list[Bar]:
        b = list(self._bars[symbol])
        return b if n is None else b[-n:]

    def signals(self, symbol: str, kind: str, lookback: timedelta) -> list[tuple[datetime, float, dict]]:
        """Signals of one kind for a symbol from the last `lookback`, oldest first.
        Never returns anything stamped after the current bar, so backtests can't see the future."""
        if self._signals is None or self.now is None:
            return []
        rows = self._signals.query(symbol, kind, self.now - lookback, self.now)
        return [r for r in rows if r[0] <= self.now]

    def position(self, symbol: str) -> float:
        return self._ledger.position(self._strategy, symbol)

    def pnl(self) -> float:
        return self._ledger.strategy_pnl(self._strategy)


class Strategy:
    """Subclass this. Set `symbols` and implement `on_bar`."""

    symbols: list[str] = []
    # Cross-sectional strategies (rank a universe, trade a basket) set this to True and implement
    # on_bars instead of on_bar: the engine calls it once per timestamp with every bar at that time.
    cross_sectional: bool = False

    def __init__(self, name: str, params: Mapping | None = None):
        self.name = name
        self.params = dict(params or {})

    def on_start(self, ctx: Context) -> None:  # optional
        pass

    def on_bar(self, bar: Bar, ctx: Context) -> Mapping[str, float] | None:
        """Return {symbol: target_position}. Return None (or omit a symbol) to leave it unchanged."""
        raise NotImplementedError

    def pre_open(self, ts, ctx: Context) -> Mapping[str, float] | None:
        """Optional: called once per trading day at `ts` = 09:25 ET, before that day's bars, with
        every signal available by then. Orders placed here fill at that day's open (market-on-open),
        so news released after yesterday's close can be traded at today's open instead of tomorrow's.
        History still ends at yesterday's close."""
        return None

    def on_bars(self, ts, bars: Mapping[str, Bar], ctx: Context) -> Mapping[str, float] | None:
        """Cross-sectional hook: `bars` maps symbol -> bar for every symbol that traded at `ts`.
        Called after all of them are recorded, so ctx.history works for every symbol."""
        raise NotImplementedError
