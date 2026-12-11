"""The only component that talks to a broker.

Strategies hand it target positions. It works out the orders needed (counting orders already
in flight), runs each through the risk engine, records everything in the ledger, and routes
what passes to the broker.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime

from .alerts import Alerter
from .brokers.base import Broker
from .config import StrategyConfig
from .ledger import Ledger
from .risk import RiskEngine
from .types import Fill, Order, OrderStatus, Side


class Gateway:
    def __init__(self, ledger: Ledger, broker: Broker, risk: RiskEngine, alerts: Alerter | None = None):
        self.ledger = ledger
        self.broker = broker
        self.risk = risk
        self.alerts = alerts or Alerter(None)
        self.inflight: dict[str, Order] = {}
        self.rejections: dict[str, int] = defaultdict(int)

    def pending(self, strategy: str, symbol: str) -> float:
        return sum(o.signed_remaining for o in self.inflight.values()
                   if o.strategy == strategy and o.symbol == symbol)

    def set_targets(self, cfg: StrategyConfig, targets: dict[str, float], now: datetime) -> list[Order]:
        sent = []
        for symbol, target in (targets or {}).items():
            if target is None or (isinstance(target, float) and math.isnan(target)):
                continue
            delta = target - self.ledger.position(cfg.name, symbol) - self.pending(cfg.name, symbol)
            if abs(delta) < 1e-9:
                continue
            side = Side.BUY if delta > 0 else Side.SELL
            remaining = abs(delta)
            while remaining > 1e-9:                       # split big moves into allowed order sizes
                qty = min(remaining, cfg.limits.max_order_qty)
                o = Order(cfg.name, symbol, side, qty, ts=now, arrival=self.ledger.last.get(symbol))
                reason = self.risk.check(o, cfg.limits, now, self.pending(cfg.name, symbol))
                if reason:
                    o.status, o.reason = OrderStatus.REJECTED, reason
                    self.ledger.record_order(o)
                    self.ledger.event(cfg.name, "reject", {"order": o.id, "symbol": symbol, "reason": reason}, now)
                    self.rejections[cfg.name] += 1
                    break
                self.broker.submit(o)
                self.inflight[o.id] = o
                self.ledger.record_order(o)
                sent.append(o)
                remaining -= qty
        return sent

    def on_fills(self, fills: list[Fill]) -> None:
        for f in fills:
            self.ledger.record_fill(f)
            o = self.inflight.get(f.order_id)
            if o is not None:
                o.filled += f.qty
                if o.remaining <= 1e-9:
                    o.status = OrderStatus.FILLED
                    del self.inflight[f.order_id]
                else:
                    o.status = OrderStatus.PARTIAL
                self.ledger.record_order(o)
            if self.broker.live:
                self.alerts.send(f"FILL {f.strategy}: {f.side.value} {f.qty:g} {f.symbol} @ {f.price:.4f}")

    def on_cancels(self, order_ids: list[str]) -> None:
        for oid in order_ids:
            o = self.inflight.pop(oid, None)
            if o is not None:
                o.status = OrderStatus.CANCELLED
                self.ledger.record_order(o)

    def flatten(self, cfg: StrategyConfig, now: datetime) -> None:
        """Close every position a strategy holds (used when retiring or halting a strategy)."""
        self.set_targets(cfg, {sym: 0.0 for (s, sym) in self.ledger.positions(cfg.name)}, now)
