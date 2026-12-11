"""Realistic simulated execution for backtest and paper (firm.execution = "realistic").

What it adds over PaperBroker (see docs/EXECUTION.md):
- a half-spread cost on every aggressive fill (firm.slippage_bps)
- square-root market impact: impact = impact_coef x sigma_daily x sqrt(fill_qty / ADV)
- volume caps: one order takes at most `participation` x the bar's volume per bar, so big
  orders fill in parts across bars
- a limit-order queue model: a bar that trades through the limit fills it (up to the cap);
  a bar that only touches the limit fills `touch_fill_ratio` of what's left
- day orders: whatever is still unfilled at the start of the next trading day is cancelled

Volatility and ADV are estimated only from bars the broker has already seen, so the model never
uses future data.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from ..types import Bar, Fill, Order, OrderStatus, Side
from .base import Broker

EWMA_VOL = 0.06      # weight on the newest per-bar squared return
EWMA_DAY = 0.10      # weight on the newest day's volume / bar count
EPS = 1e-9


@dataclass
class _SymbolState:
    last_close: float | None = None
    var_bar: float | None = None            # EWMA variance of per-bar log returns
    bars_per_day: float | None = None       # EWMA of bars per calendar day
    adv: float | None = None                # EWMA of daily volume
    day: date | None = None
    day_volume: float = 0.0
    day_bars: int = 0

    @property
    def sigma_daily(self) -> float | None:
        if self.var_bar is None or self.bars_per_day is None:
            return None
        return math.sqrt(self.var_bar * self.bars_per_day)


@dataclass
class _Working:
    order: Order
    filled: float = 0.0                     # filled by this broker (the gateway keeps its own count)
    bars_seen: int = 0                      # bars on which this order was eligible to fill
    last_seen: date | None = None

    @property
    def left(self) -> float:
        return self.order.qty - self.filled


class SimBroker(Broker):
    name = "sim"

    def __init__(self, firm):
        self.half_spread = firm.slippage_bps / 1e4
        self.fee_bps = firm.fee_bps / 1e4
        self.fee_per_share = firm.fee_per_share
        self.participation = firm.participation
        self.impact_coef = firm.impact_coef
        self.touch_ratio = firm.touch_fill_ratio
        self.pending: dict[str, list[_Working]] = defaultdict(list)
        self.state: dict[str, _SymbolState] = defaultdict(_SymbolState)
        self._cancelled: list[str] = []

    # ---- Broker interface ------------------------------------------------------------
    def submit(self, order: Order) -> None:
        order.status = OrderStatus.SUBMITTED
        self.pending[order.symbol].append(_Working(order))

    def cancel(self, order_id: str) -> None:
        for sym, work in self.pending.items():
            keep = []
            for w in work:
                if w.order.id == order_id:
                    w.order.status = OrderStatus.CANCELLED
                    self._cancelled.append(order_id)
                else:
                    keep.append(w)
            self.pending[sym] = keep

    def drain_cancels(self) -> list[str]:
        out, self._cancelled = self._cancelled, []
        return out

    def on_bar(self, bar: Bar) -> list[Fill]:
        st = self.state[bar.symbol]
        d = bar.ts.date()
        if st.day is not None and d != st.day:
            self._expire_day_orders(bar.symbol, d)
        fills = self._fill(bar, st)
        self._update_estimates(bar, st, d)
        return fills

    # ---- fill model ------------------------------------------------------------------
    def _expire_day_orders(self, symbol: str, today: date) -> None:
        """Day orders: anything that already had a chance to trade on an earlier day and still has
        quantity left is cancelled at the first bar of a new day. An order sent after the last bar
        of a day hasn't had a chance yet, so it gets the next day's session."""
        keep = []
        for w in self.pending[symbol]:
            if w.bars_seen > 0 and w.last_seen is not None and w.last_seen < today and w.left > EPS:
                w.order.status = OrderStatus.CANCELLED
                self._cancelled.append(w.order.id)
            else:
                keep.append(w)
        self.pending[symbol] = keep

    def _cap(self, bar: Bar) -> float:
        return self.participation * bar.volume if bar.volume and bar.volume > 0 else math.inf

    def _impact(self, qty: float, st: _SymbolState) -> float:
        sigma = st.sigma_daily
        if not sigma or not st.adv or st.adv <= 0:
            return 0.0
        return self.impact_coef * sigma * math.sqrt(qty / st.adv)

    def _fill(self, bar: Bar, st: _SymbolState) -> list[Fill]:
        fills, keep = [], []
        cap_left = self._cap(bar)                 # the volume cap is shared by orders on this bar
        for w in self.pending.get(bar.symbol, []):
            o = w.order
            w.bars_seen += 1
            w.last_seen = bar.ts.date()
            qty, px = self._try(w, bar, st, cap_left)
            if qty > EPS:
                cap_left -= qty
                w.filled += qty
                fee = qty * px * self.fee_bps + qty * self.fee_per_share
                fills.append(Fill(o.id, o.strategy, o.symbol, o.side, qty, px, fee, bar.ts))
            if w.left > EPS:
                keep.append(w)
        self.pending[bar.symbol] = keep
        return fills

    def _try(self, w: _Working, bar: Bar, st: _SymbolState, cap_left: float) -> tuple[float, float]:
        o, remaining = w.order, w.left
        if remaining <= EPS or cap_left <= EPS:
            return 0.0, 0.0
        buy = o.side is Side.BUY
        if o.limit is None:
            qty = min(remaining, cap_left)
            cost = self.half_spread + self._impact(qty, st)
            return qty, bar.open * (1 + cost if buy else 1 - cost)
        lim = o.limit
        tol = EPS * max(1.0, abs(lim))
        if buy:
            if bar.low < lim - tol:
                return min(remaining, cap_left), min(lim, bar.open)
            if abs(bar.low - lim) <= tol:
                return min(remaining * self.touch_ratio, cap_left), lim
        else:
            if bar.high > lim + tol:
                return min(remaining, cap_left), max(lim, bar.open)
            if abs(bar.high - lim) <= tol:
                return min(remaining * self.touch_ratio, cap_left), lim
        return 0.0, 0.0

    # ---- estimates (from bars already seen only) ---------------------------------------
    def _update_estimates(self, bar: Bar, st: _SymbolState, d: date) -> None:
        if st.last_close and st.last_close > 0 and bar.close > 0:
            r2 = math.log(bar.close / st.last_close) ** 2
            st.var_bar = r2 if st.var_bar is None else (1 - EWMA_VOL) * st.var_bar + EWMA_VOL * r2
        st.last_close = bar.close
        if st.day is not None and d != st.day:
            self._close_day(st)
        st.day = d
        st.day_volume += bar.volume or 0.0
        st.day_bars += 1

    def _close_day(self, st: _SymbolState) -> None:
        if st.day_bars:
            st.bars_per_day = st.day_bars if st.bars_per_day is None else (1 - EWMA_DAY) * st.bars_per_day + EWMA_DAY * st.day_bars
            if st.day_volume > 0:
                st.adv = st.day_volume if st.adv is None else (1 - EWMA_DAY) * st.adv + EWMA_DAY * st.day_volume
        st.day_volume, st.day_bars = 0.0, 0
