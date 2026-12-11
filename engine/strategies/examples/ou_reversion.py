"""Example: fade moves away from a rolling mean (see site/stat-arb.html).

Toy strategy for learning the interface. It has no edge on real data.
"""
import math
import statistics

from mtc.strategy import Strategy


class OUReversion(Strategy):
    def on_bar(self, bar, ctx):
        lookback = int(self.params.get("lookback", 20))
        entry = float(self.params.get("entry_z", 1.0))
        size = float(self.params.get("size", 50))
        logs = [math.log(p) for p in ctx.history(bar.symbol, lookback)]
        if len(logs) < lookback:
            return None
        sd = statistics.pstdev(logs)
        if sd == 0:
            return None
        z = (logs[-1] - statistics.fmean(logs)) / sd
        pos = ctx.position(bar.symbol)
        if z > entry:
            return {bar.symbol: -size}
        if z < -entry:
            return {bar.symbol: size}
        if abs(z) < 0.25 and pos:
            return {bar.symbol: 0}
        return None
