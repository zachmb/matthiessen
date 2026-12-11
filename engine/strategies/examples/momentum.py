"""Example: moving-average crossover. Toy strategy for learning the interface."""
import statistics

from mtc.strategy import Strategy


class Momentum(Strategy):
    def on_bar(self, bar, ctx):
        fast, slow = int(self.params.get("fast", 10)), int(self.params.get("slow", 50))
        size = float(self.params.get("size", 30))
        h = ctx.history(bar.symbol, slow)
        if len(h) < slow:
            return None
        return {bar.symbol: size if statistics.fmean(h[-fast:]) > statistics.fmean(h) else 0}
