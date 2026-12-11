"""Read-only web dashboard for the prod box: P&L, positions, limits, halts, and the kill switch."""

from .server import make_server, serve

__all__ = ["make_server", "serve"]
