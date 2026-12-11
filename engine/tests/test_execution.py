import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from mtc.brokers import paper_broker
from mtc.brokers.sim import SimBroker
from mtc.config import FirmConfig, Limits, StrategyConfig
from mtc.data import synthetic
from mtc.engine import Engine
from mtc.ledger import Ledger
from mtc.strategy import Strategy
from mtc.tca import report, summarize, order_costs
from mtc.types import Bar, Order, OrderStatus, Side

DAY0 = datetime(2026, 3, 2, 9, 30)          # a Monday


def mbar(i, o, c=None, lo=None, hi=None, vol=0.0, day=0):
    """Minute bar i on trading day `day`."""
    c = o if c is None else c
    ts = DAY0 + timedelta(days=day, minutes=i)
    return Bar("X", ts, o, hi if hi is not None else max(o, c), lo if lo is not None else min(o, c), c, vol)


def realistic(**kw) -> FirmConfig:
    base = dict(execution="realistic", slippage_bps=0.0, fee_bps=0.0, participation=0.1,
                impact_coef=0.8, touch_fill_ratio=0.3)
    base.update(kw)
    return FirmConfig(**base)


class Hold(Strategy):
    def on_bar(self, b, ctx):
        return {b.symbol: self.params.get("target", 100)}


class Once(Strategy):
    """Asks for `target` on the first bar only."""
    def on_start(self, ctx):
        self.done = False

    def on_bar(self, b, ctx):
        if self.done:
            return None
        self.done = True
        return {b.symbol: self.params.get("target", 100)}


def with_strategy(firm, cls, params, limits=None):
    lim = limits or Limits(max_position=1e6, max_order_qty=1e6, max_gross=1e12, daily_loss_limit=1e12,
                           max_orders_per_min=10_000)
    cfg = StrategyConfig(name="s", path="", owner="t", stage="backtest", symbols=["X"], params=params, limits=lim)
    cfg.load = lambda: cls("s", params)
    firm.strategies["s"] = cfg
    return firm


class SimBrokerTests(unittest.TestCase):
    def test_factory_picks_sim(self):
        self.assertIsInstance(paper_broker(realistic()), SimBroker)

    def test_limit_touch_fills_only_ratio_then_trade_through_fills_rest(self):
        b = SimBroker(realistic(participation=1.0))
        b.submit(Order("s", "X", Side.BUY, 100, limit=95))
        f = b.on_bar(mbar(1, 100, 98, lo=95))                 # touches 95 exactly
        self.assertEqual(len(f), 1)
        self.assertAlmostEqual(f[0].qty, 30)
        self.assertAlmostEqual(f[0].price, 95)
        f = b.on_bar(mbar(2, 97, 96, lo=94))                  # trades through 95
        self.assertAlmostEqual(f[0].qty, 70)
        self.assertAlmostEqual(f[0].price, 95)                # min(limit, open)

    def test_limit_not_reached_does_not_fill(self):
        b = SimBroker(realistic())
        b.submit(Order("s", "X", Side.SELL, 10, limit=105))
        self.assertEqual(b.on_bar(mbar(1, 100, 101, hi=104)), [])

    def test_trade_through_respects_volume_cap(self):
        b = SimBroker(realistic(participation=0.1))
        b.submit(Order("s", "X", Side.BUY, 100, limit=95))
        f = b.on_bar(mbar(1, 96, 94, lo=93, vol=200))
        self.assertAlmostEqual(f[0].qty, 20)

    def test_bigger_orders_pay_more_impact(self):
        def avg_price(qty):
            b = SimBroker(realistic(participation=1.0, slippage_bps=1.0))
            px = 100.0
            for d in range(10):                               # warm up vol and ADV over 10 days
                for i in range(5):
                    o = px
                    px *= 1.01 if (d + i) % 2 == 0 else 0.99
                    b.on_bar(Bar("X", DAY0 + timedelta(days=d, minutes=i), o, max(o, px), min(o, px), px, 10_000))
            b.submit(Order("s", "X", Side.BUY, qty))
            f = b.on_bar(Bar("X", DAY0 + timedelta(days=11), 100, 101, 99, 100, 10_000))
            return sum(x.qty * x.price for x in f) / sum(x.qty for x in f)
        small, big = avg_price(10), avg_price(5_000)
        self.assertGreater(small, 100.0)                       # half spread at least
        self.assertGreater(big, small)

    def test_sells_receive_less(self):
        b = SimBroker(realistic(slippage_bps=10))
        b.submit(Order("s", "X", Side.SELL, 1))
        self.assertAlmostEqual(b.on_bar(mbar(1, 100))[0].price, 99.9)


class EngineWithSimTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.d.cleanup()

    def run_engine(self, firm, bars):
        state = Path(tempfile.mkdtemp(dir=self.d.name))       # own kill-switch dir per run
        e = Engine(firm, paper_broker(firm), Ledger(), mode="backtest", state_dir=state)
        e.run(bars)
        return e

    def test_large_market_order_fills_in_parts(self):
        firm = with_strategy(realistic(participation=0.1), Hold, {"target": 100})
        e = self.run_engine(firm, [mbar(i, 100, vol=300) for i in range(6)])   # cap 30 per bar
        fills = e.ledger.fills("s")
        self.assertEqual([round(f[4]) for f in fills], [30, 30, 30, 10])
        self.assertAlmostEqual(e.ledger.position("s", "X"), 100)
        self.assertEqual(e.gateway.inflight, {})
        statuses = [r[0] for r in e.ledger.db.execute("SELECT status FROM orders")]
        self.assertEqual(statuses, ["filled"])

    def test_unfilled_day_order_is_cancelled_next_day(self):
        firm = with_strategy(realistic(participation=0.1), Once, {"target": 100})
        bars = [mbar(0, 100, vol=100), mbar(1, 100, vol=100),         # day 0: 10 fills
                mbar(0, 100, vol=100, day=1), mbar(1, 100, vol=100, day=1)]
        e = self.run_engine(firm, bars)
        self.assertAlmostEqual(e.ledger.position("s", "X"), 10)
        self.assertEqual(e.gateway.inflight, {})
        self.assertAlmostEqual(e.gateway.pending("s", "X"), 0)
        status, filled = e.ledger.db.execute("SELECT status, filled FROM orders").fetchone()
        self.assertEqual(status, OrderStatus.CANCELLED.value)
        self.assertAlmostEqual(filled, 10)

    def test_order_sent_at_close_gets_next_session(self):
        """Daily bars: an order sent after day t's bar fills on day t+1 instead of being cancelled."""
        firm = with_strategy(realistic(), Once, {"target": 10})
        bars = [Bar("X", DAY0 + timedelta(days=i), 100, 101, 99, 100, 1e6) for i in range(3)]
        e = self.run_engine(firm, bars)
        self.assertAlmostEqual(e.ledger.position("s", "X"), 10)

    def test_realistic_costs_more_than_simple_and_tca_is_sane(self):
        from strategies.examples.ou_reversion import OUReversion
        bars = synthetic("X", days=400, kappa=6.0, seed=11)
        res = {}
        for mode in ("simple", "realistic"):
            firm = with_strategy(FirmConfig(execution=mode, slippage_bps=2.0, fee_bps=1.0, participation=0.1,
                                            impact_coef=0.8, firm_daily_loss_limit=1e12), OUReversion, {"size": 2000})
            e = self.run_engine(firm, bars)
            res[mode] = (e.ledger.strategy_pnl("s"), e)
        self.assertLess(res["realistic"][0], res["simple"][0])

        e = res["realistic"][1]
        rows = order_costs(e.ledger)
        self.assertTrue(rows)
        m = summarize(rows)
        self.assertGreater(m["avg_bps"], 2.0)                  # more than the half spread alone
        self.assertGreater(m["fill_rate"], 0.95)
        lines = report(e.ledger)
        self.assertEqual(lines[0][0], "s")


if __name__ == "__main__":
    unittest.main()
