"""The interface a real broker or exchange adapter implements.

To go live on a venue, write one class with these methods (see docs/BROKERS.md). API keys come
from the environment on the production box only, never from the repo.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..types import Bar, Fill, Order


class Broker(ABC):
    name = "base"
    live = False                       # True only for adapters that move real money

    @abstractmethod
    def submit(self, order: Order) -> None:
        """Send an order. Must not block on the fill."""

    @abstractmethod
    def on_bar(self, bar: Bar) -> list[Fill]:
        """Called on every bar. Return fills that happened since the last call."""

    def cancel(self, order_id: str) -> None:
        pass

    def positions(self) -> dict[str, float]:
        """Positions as the venue sees them, for reconciliation against the ledger."""
        return {}
