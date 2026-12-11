"""Simulated broker used by both backtest and paper mode.

Fill model: an order sent after bar t's close fills at bar t+1's open (market orders), or when
bar t+1 trades through the limit (limit orders, filled at the limit or better open). Slippage
and fees come from the firm config so paper results are not optimistic by default.
"""
from __future__ import annotations

from collections import defaultdict

from ..types import Bar, Fill, Order, OrderStatus, Side
from .base import Broker


class PaperBroker(Broker):
    name = "paper"

    def __init__(self, slippage_bps: float = 2.0, fee_bps: float = 1.0, fee_per_share: float = 0.0):
        self.slip = slippage_bps / 1e4
        self.fee_bps = fee_bps / 1e4
        self.fee_per_share = fee_per_share
        self.pending: dict[str, list[Order]] = defaultdict(list)

    def submit(self, order: Order) -> None:
        order.status = OrderStatus.SUBMITTED
        self.pending[order.symbol].append(order)

    def cancel(self, order_id: str) -> None:
        for sym, orders in self.pending.items():
            for o in orders:
                if o.id == order_id:
                    o.status = OrderStatus.CANCELLED
            self.pending[sym] = [o for o in orders if o.status is OrderStatus.SUBMITTED]

    def on_bar(self, bar: Bar) -> list[Fill]:
        fills, keep = [], []
        for o in self.pending.get(bar.symbol, []):
            px = self._fill_price(o, bar)
            if px is None:
                keep.append(o)
                continue
            o.status = OrderStatus.FILLED
            fee = o.qty * px * self.fee_bps + o.qty * self.fee_per_share
            fills.append(Fill(o.id, o.strategy, o.symbol, o.side, o.qty, px, fee, bar.ts))
        self.pending[bar.symbol] = keep
        return fills

    def _fill_price(self, o: Order, bar: Bar) -> float | None:
        buy = o.side is Side.BUY
        if o.limit is None:
            return bar.open * (1 + self.slip if buy else 1 - self.slip)
        if buy and bar.low <= o.limit:
            return min(o.limit, bar.open)
        if not buy and bar.high >= o.limit:
            return max(o.limit, bar.open)
        return None
