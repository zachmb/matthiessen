import tempfile, unittest
from datetime import datetime
from pathlib import Path

from mtc.brokers.paper import PaperBroker
from mtc.config import FirmConfig, Limits, StrategyConfig
from mtc.data import synthetic
from mtc.engine import Engine
from mtc.ledger import Ledger
from mtc.strategy import Strategy
import heapq

CALLS = []


class Basket(Strategy):
    cross_sectional = True

    def on_bars(self, ts, bars, ctx):
        CALLS.append((ts, sorted(bars), {s: len(ctx.history(s)) for s in bars}))
        # long the symbol with the lowest close, flat the rest
        lo = min(bars, key=lambda s: bars[s].close)
        return {s: (10 if s == lo else 0) for s in bars}


class Boom(Strategy):
    cross_sectional = True

    def on_bars(self, ts, bars, ctx):
        raise ValueError("boom")


def firm(cls):
    import sys
    sys.modules[__name__].__dict__[cls.__name__] = cls
    lim = Limits(max_position=1e6, max_order_qty=1e6, max_gross=1e9, daily_loss_limit=1e9, max_orders_per_min=10_000)
    cfg = StrategyConfig("b", f"{__name__}:{cls.__name__}", "t", "backtest", [], 0.0, {}, lim)
    return FirmConfig(firm_daily_loss_limit=1e9, strategies={"b": cfg})


class CrossSectionalTest(unittest.TestCase):
    def setUp(self):
        CALLS.clear()
        self.tmp = Path(tempfile.mkdtemp())
        self.bars = list(heapq.merge(*(synthetic(s, 30, seed=i, price=50 + 25 * i) for i, s in enumerate("XYZ")),
                                     key=lambda b: (b.ts, b.symbol)))

    def test_called_once_per_timestamp_with_all_symbols(self):
        led = Ledger(":memory:")
        eng = Engine(firm(Basket), PaperBroker(0, 0, 0), led, state_dir=self.tmp)
        eng.run(self.bars)
        self.assertEqual(len(CALLS), 30)
        for i, (ts, syms, hist) in enumerate(CALLS):
            self.assertEqual(syms, ["X", "Y", "Z"])
            self.assertEqual(set(hist.values()), {i + 1})      # every symbol recorded before the call
        self.assertEqual(led.position("b", "X"), 10)            # X starts cheapest (price 50)
        self.assertGreater(len(led.fills()), 0)

    def test_orders_fill_on_next_timestamp(self):
        led = Ledger(":memory:")
        eng = Engine(firm(Basket), PaperBroker(0, 0, 0), led, state_dir=self.tmp)
        eng.run(self.bars)
        first = min(datetime.fromisoformat(f[7]) for f in led.fills())
        self.assertEqual(first, CALLS[1][0])

    def test_exception_kills_strategy(self):
        led = Ledger(":memory:")
        eng = Engine(firm(Boom), PaperBroker(0, 0, 0), led, state_dir=self.tmp)
        eng.run(self.bars)
        self.assertTrue(eng.kill.killed("b"))
        self.assertTrue(any(e[2] == "error" for e in led.events()))


class ConfigSanityTest(unittest.TestCase):
    def test_warns_when_strategy_limit_exceeds_firm_limit(self):
        from mtc.config import sanity_warnings
        f = firm(Basket)
        f.firm_daily_loss_limit = 100
        f.strategies["b"].limits.daily_loss_limit = 500
        self.assertTrue(any("above the firm limit" in w for w in sanity_warnings(f)))
        f.firm_daily_loss_limit = 1000
        self.assertEqual(sanity_warnings(f), [])


if __name__ == "__main__":
    unittest.main()
