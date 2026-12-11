from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import itertools

_ids = itertools.count(1)


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderStatus(str, Enum):
    NEW = "new"
    REJECTED = "rejected"
    SUBMITTED = "submitted"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Bar:
    symbol: str
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class Order:
    strategy: str
    symbol: str
    side: Side
    qty: float
    limit: float | None = None          # None = market order
    ts: datetime | None = None
    id: str = field(default_factory=lambda: f"o{next(_ids)}")
    status: OrderStatus = OrderStatus.NEW
    reason: str = ""                    # rejection reason, if any
    filled: float = 0.0                 # quantity filled so far (orders can fill in parts)
    arrival: float | None = None        # last price when the order was created, for TCA
    broker_id: str | None = None        # the venue's id for this order

    @property
    def signed_qty(self) -> float:
        return self.qty if self.side is Side.BUY else -self.qty

    @property
    def remaining(self) -> float:
        return max(0.0, self.qty - self.filled)

    @property
    def signed_remaining(self) -> float:
        return self.remaining if self.side is Side.BUY else -self.remaining


@dataclass(frozen=True)
class Fill:
    order_id: str
    strategy: str
    symbol: str
    side: Side
    qty: float
    price: float
    fee: float
    ts: datetime

    @property
    def signed_qty(self) -> float:
        return self.qty if self.side is Side.BUY else -self.qty
