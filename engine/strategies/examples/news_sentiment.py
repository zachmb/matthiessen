"""Example: hold a position proportional to recent news sentiment from the local models.

Toy strategy for learning the signals interface. Run with `mtc signals-backtest`.
"""
import statistics
from datetime import timedelta

from mtc.strategy import Strategy


class NewsSentiment(Strategy):
    def on_bar(self, bar, ctx):
        size = float(self.params.get("size", 50))
        hours = float(self.params.get("lookback_hours", 24))
        min_items = int(self.params.get("min_items", 1))
        kind = self.params.get("kind", "news_sentiment")
        sig = ctx.signals(bar.symbol, kind, timedelta(hours=hours))
        if len(sig) < min_items:
            return {bar.symbol: 0}
        m = max(-1.0, min(1.0, statistics.fmean(v for _, v, _ in sig)))
        return {bar.symbol: round(size * m)}
