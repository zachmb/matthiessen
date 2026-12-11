import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from mtc.accounting import payouts
from mtc.brokers.base import Broker
from mtc.brokers.paper import PaperBroker
from mtc.config import FirmConfig, Limits, StrategyConfig
from mtc.data import synthetic
from mtc.engine import Engine
from mtc.ledger import Ledger
from mtc.risk import KillSwitch, RiskEngine
from mtc.strategy import Strategy
from mtc.types import Bar, Fill, Order, Side

T0 = datetime(2026, 1, 5, 16)


def bar(sym, i, o, c=None, lo=None, hi=None):
    c = o if c is None else c
    return Bar(sym, T0 + timedelta(days=i), o, hi if hi is not None else max(o, c), lo if lo is not None else min(o, c), c)


class Hold(Strategy):
    """Holds `target` from the first bar on."""
    def on_bar(self, b, ctx):
        return {b.symbol: self.params.get("target", 10)}


class Boom(Strategy):
    def on_bar(self, b, ctx):
        raise RuntimeError("bug in member code")


class Schedule(Strategy):
    """Targets from params['plan'][bar_index]."""
    def on_start(self, ctx):
        self.i = 0

    def on_bar(self, b, ctx):
        t = self.params["plan"][self.i] if self.i < len(self.params["plan"]) else None
        self.i += 1
        return None if t is None else {b.symbol: t}


def firm_with(**strategies) -> FirmConfig:
    f = FirmConfig(slippage_bps=0.0, fee_bps=0.0)
    for name, (cls, params, limits, stage) in strategies.items():
        cfg = StrategyConfig(name=name, path="", owner="test", stage=stage, symbols=["X"],
                             params=params, limits=limits, profit_share=0.5)
        cfg.load = (lambda c=cls, n=name, p=params: c(n, p))
        f.strategies[name] = cfg
    return f


class LedgerTests(unittest.TestCase):
    def fill(self, side, qty, px, fee=0.0):
        return Fill("o", "s", "X", side, qty, px, fee, T0)

    def test_average_cost_and_realized(self):
        L = Ledger()
        L.record_fill(self.fill(Side.BUY, 10, 100))
        L.record_fill(self.fill(Side.BUY, 10, 110))
        self.assertAlmostEqual(L.lots[("s", "X")].avg, 105)
        L.record_fill(self.fill(Side.SELL, 5, 120, fee=1.0))
        self.assertAlmostEqual(L.lots[("s", "X")].realized, 75)
        L.mark("X", 100)
        self.assertAlmostEqual(L.strategy_pnl("s"), 75 - 1 + 15 * (100 - 105))

    def test_flip_long_to_short(self):
        L = Ledger()
        L.record_fill(self.fill(Side.BUY, 10, 100))
        L.record_fill(self.fill(Side.SELL, 15, 110))
        lot = L.lots[("s", "X")]
        self.assertAlmostEqual(lot.qty, -5)
        self.assertAlmostEqual(lot.avg, 110)
        self.assertAlmostEqual(lot.realized, 100)

    def test_replay_from_disk(self):
        with tempfile.TemporaryDirectory() as d:
            L = Ledger(Path(d) / "l.db")
            L.record_fill(self.fill(Side.BUY, 3, 50))
            self.assertEqual(Ledger(Path(d) / "l.db").position("s", "X"), 3)


class RiskTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.L = Ledger()
        self.L.mark("X", 100)
        self.kill = KillSwitch(self.d.name)
        self.R = RiskEngine(FirmConfig(), self.L, self.kill)
        self.lim = Limits(max_position=20, max_order_qty=10, max_gross=1500, price_band_pct=5, max_orders_per_min=3)

    def tearDown(self):
        self.d.cleanup()

    def o(self, side=Side.BUY, qty=5, limit=None):
        return Order("s", "X", side, qty, limit)

    def test_allows_normal_order(self):
        self.assertIsNone(self.R.check(self.o(), self.lim, T0))

    def test_order_size(self):
        self.assertIn("max_order_qty", self.R.check(self.o(qty=11), self.lim, T0))

    def test_position_counts_pending_orders(self):
        lim = Limits(max_position=20, max_order_qty=10, max_gross=1e9)
        self.assertIsNone(self.R.check(self.o(qty=10), lim, T0, pending=10))
        self.assertIn("position would be 25", self.R.check(self.o(qty=10), lim, T0, pending=15))

    def test_gross_exposure(self):
        self.assertIn("gross exposure", self.R.check(self.o(qty=10), self.lim, T0, pending=10))

    def test_price_band(self):
        self.assertIn("more than 5%", self.R.check(self.o(limit=120), self.lim, T0))

    def test_rate_limit(self):
        for _ in range(3):
            self.assertIsNone(self.R.check(self.o(qty=1), self.lim, T0))
        self.assertIn("orders in a minute", self.R.check(self.o(qty=1), self.lim, T0))

    def test_kill_switch(self):
        self.kill.kill("s")
        self.assertEqual(self.R.check(self.o(), self.lim, T0), "kill switch on")
        self.kill.unkill("s")
        self.kill.kill(None)
        self.assertEqual(self.R.check(self.o(), self.lim, T0), "kill switch on")


class PaperBrokerTests(unittest.TestCase):
    def test_market_fills_next_open_with_slippage(self):
        b = PaperBroker(slippage_bps=10, fee_bps=0)
        b.submit(Order("s", "X", Side.BUY, 1))
        f = b.on_bar(bar("X", 1, 100, 105))
        self.assertAlmostEqual(f[0].price, 100.1)

    def test_limit_fills_only_when_touched(self):
        b = PaperBroker(0, 0)
        b.submit(Order("s", "X", Side.BUY, 1, limit=95))
        self.assertEqual(b.on_bar(bar("X", 1, 100, 99, lo=96)), [])
        self.assertAlmostEqual(b.on_bar(bar("X", 2, 98, 97, lo=94))[0].price, 95)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.d.cleanup()

    def engine(self, firm, mode="backtest", ledger=None, broker=None):
        return Engine(firm, broker or PaperBroker(0, 0), ledger or Ledger(mode=mode), mode=mode,
                      state_dir=Path(self.d.name))

    def test_orders_split_and_fill(self):
        firm = firm_with(h=(Hold, {"target": 25}, Limits(max_position=30, max_order_qty=10), "backtest"))
        e = self.engine(firm)
        e.run([bar("X", i, 100) for i in range(3)])
        self.assertEqual(e.ledger.position("h", "X"), 25)
        self.assertEqual(len(e.ledger.fills("h")), 3)        # 10 + 10 + 5

    def test_stage_gating(self):
        firm = firm_with(bt=(Hold, {}, Limits(), "backtest"), pp=(Hold, {}, Limits(), "paper"))
        self.assertEqual(set(self.engine(firm, "paper").active), {"pp"})

    def test_live_mode_needs_live_broker(self):
        with self.assertRaises(ValueError):
            self.engine(firm_with(), mode="live")

    def test_paper_mode_rejects_live_broker(self):
        class Real(PaperBroker):
            live = True
        with self.assertRaises(ValueError):
            self.engine(firm_with(), mode="paper", broker=Real())

    def test_crashing_strategy_is_stopped_not_the_engine(self):
        firm = firm_with(boom=(Boom, {}, Limits(), "backtest"), ok=(Hold, {}, Limits(), "backtest"))
        e = self.engine(firm)
        e.run([bar("X", i, 100) for i in range(3)])
        self.assertTrue(e.kill.killed("boom"))
        self.assertEqual(len(e.ledger.events("error")), 1)
        self.assertEqual(e.ledger.position("ok", "X"), 10)

    def test_daily_loss_limit_halts(self):
        firm = firm_with(h=(Hold, {"target": 10}, Limits(daily_loss_limit=50), "backtest"))
        e = self.engine(firm)
        e.run([bar("X", 0, 100), bar("X", 1, 100), bar("X", 2, 100, 90)])   # down $100 on day 3
        self.assertEqual(len(e.ledger.events("halt")), 1)

    def test_backtest_and_paper_are_identical(self):
        bars = synthetic("X", days=200, kappa=6.0, seed=7)
        from strategies.examples.ou_reversion import OUReversion
        lim = Limits(max_position=50, max_order_qty=50, max_gross=1e9, daily_loss_limit=1e9)
        res = []
        for mode in ("backtest", "paper"):
            firm = firm_with(ou=(OUReversion, {"size": 50}, lim, "paper"))
            e = self.engine(firm, mode)
            e.run(bars)
            res.append([(f[3], f[4], round(f[5], 6), f[7]) for f in e.ledger.fills("ou")])
        self.assertTrue(res[0])
        self.assertEqual(res[0], res[1])

    def test_resume_never_trades_a_bar_twice(self):
        bars = synthetic("X", days=120, kappa=6.0, seed=3)
        from strategies.examples.ou_reversion import OUReversion
        lim = Limits(max_position=50, max_order_qty=50, max_gross=1e9, daily_loss_limit=1e9)
        db = Path(self.d.name) / "paper.db"

        def run(upto):
            e = self.engine(firm_with(ou=(OUReversion, {}, lim, "paper")), "paper", Ledger(db, "paper"))
            e.run(bars[:upto])
            return len(e.ledger.fills("ou"))

        run(60)
        full = run(120)
        self.assertEqual(run(120), full)                      # re-run adds nothing
        e = self.engine(firm_with(ou=(OUReversion, {}, lim, "paper")))
        e.run(bars)
        self.assertEqual(len(e.ledger.fills("ou")), full)    # same as one continuous run


class PayoutTests(unittest.TestCase):
    def test_high_water_mark(self):
        firm = firm_with(h=(Hold, {}, Limits(), "live"))
        L = Ledger()

        def set_pnl(x):
            L.lots[("h", "X")].realized = x

        set_pnl(1000)
        self.assertEqual(payouts(firm, L, "2026-01")[0]["payout"], 500)
        set_pnl(600)                                          # lost 400
        self.assertEqual(payouts(firm, L, "2026-02")[0]["payout"], 0)
        set_pnl(1300)                                         # only 300 above the old high
        self.assertEqual(payouts(firm, L, "2026-03")[0]["payout"], 150)
        self.assertEqual(payouts(firm, L, "2026-03")[0]["payout"], 150)   # idempotent


if __name__ == "__main__":
    unittest.main()
