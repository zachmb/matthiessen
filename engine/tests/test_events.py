import contextlib, functools, io, json, math, random, tempfile, unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from mtc.brokers.paper import PaperBroker
from mtc.config import FirmConfig, Limits, StrategyConfig
from mtc.data import synthetic, write_symbol
from mtc.engine import Engine
from mtc.ledger import Ledger
from mtc.research import events as ev
from mtc.research.events import (CostModel, Event, PricePanel, TrailingBreakpoints, Universe, assign_quantiles,
                                 calendar_time, car_paths, entry_index, event_study, load_events,
                                 quantile_table, run_event_study)
from mtc.research.portfolio import max_drawdown, newey_west_tstat, perf_stats, yearly_table
from mtc.signals.store import SignalStore
from mtc.types import Bar

START = datetime(2022, 1, 3, 16)        # daily bars are stamped 16:00 ET
DRIFT, DRIFT_DAYS = 0.04, 20


def make_world(n_sym=40, days=520, seed=7, effect=True, vol=0.10):
    """Prices for n_sym symbols and roughly quarterly events with N(0,1) values, announced at
    16:36 (entry = next open). With `effect`, a stock drifts +4% (value > 0) or -4% (value < 0)
    over the 20 trading days starting at the entry open."""
    rng = random.Random(seed)
    bars_by_symbol, events = {}, []
    for i in range(n_sym):
        sym = f"S{i:02d}"
        bars = synthetic(sym, days, start=START, seed=seed * 1000 + i, price=20 + 2 * i, vol=vol)
        extra = [0.0] * days                         # extra open-to-close log return on each day
        k = rng.randint(3, 60)
        while k < days - 1:
            value = rng.gauss(0, 1)
            events.append(Event(sym, bars[k].ts.replace(hour=16, minute=36), value, {"day_index": k}))
            if effect:
                g = math.log(1 + (DRIFT if value > 0 else -DRIFT)) / DRIFT_DAYS
                for j in range(k + 1, min(days, k + 1 + DRIFT_DAYS)):
                    extra[j] += g
            k += rng.randint(55, 70)
        out, cum = [], 0.0
        for b, g in zip(bars, extra):
            fo, cum = math.exp(cum), cum + g
            fc = math.exp(cum)
            o, c = b.open * fo, b.close * fc
            out.append(Bar(sym, b.ts, o, max(o, c, b.high * fc), min(o, c, b.low * fo), c, b.volume))
        bars_by_symbol[sym] = out
    events.sort(key=lambda e: (e.available_ts, e.symbol))
    return bars_by_symbol, events


@functools.lru_cache(maxsize=None)
def world(effect=True):
    bars, events = make_world(effect=effect)
    return bars, events, PricePanel.from_bars(bars)


def store_of(events, path=":memory:", kind="sue"):
    st = SignalStore(path)
    for i, e in enumerate(events):
        st.add_signal(f"e{i}", e.symbol, kind, e.available_ts, e.value, e.meta, commit=False)
    st.commit()
    return st


def bar(sym, d, o, c):
    return Bar(sym, datetime(d.year, d.month, d.day, 16), o, max(o, c), min(o, c), c, 1e6)


class EntryRuleTest(unittest.TestCase):
    def setUp(self):
        # Mon 2024-01-08 .. Fri 2024-01-12, then Tue 2024-01-16 (Monday the 15th is a holiday)
        days = [date(2024, 1, d) for d in (8, 9, 10, 11, 12, 16)]
        self.s = PricePanel.from_bars({"X": [bar("X", d, 10, 10) for d in days]}).series["X"]

    def day(self, ts, lag=0):
        i = entry_index(self.s, ts, lag)
        return None if i is None else date.fromordinal(self.s.days[i])

    def test_after_close_enters_next_open(self):
        self.assertEqual(self.day(datetime(2024, 1, 9, 16, 36)), date(2024, 1, 10))

    def test_pre_market_enters_same_open(self):
        self.assertEqual(self.day(datetime(2024, 1, 9, 7, 0)), date(2024, 1, 9))
        self.assertEqual(self.day(datetime(2024, 1, 9, 9, 30)), date(2024, 1, 9))

    def test_during_the_session_waits_for_the_next_open(self):
        self.assertEqual(self.day(datetime(2024, 1, 9, 9, 31)), date(2024, 1, 10))

    def test_weekend_and_holiday(self):
        self.assertEqual(self.day(datetime(2024, 1, 12, 16, 36)), date(2024, 1, 16))
        self.assertEqual(self.day(datetime(2024, 1, 13, 11, 0)), date(2024, 1, 16))

    def test_lag_and_no_bar(self):
        self.assertEqual(self.day(datetime(2024, 1, 9, 16, 36), lag=1), date(2024, 1, 11))
        self.assertIsNone(self.day(datetime(2024, 1, 16, 16, 36)))         # nothing after the last bar
        self.assertIsNone(self.day(datetime(2023, 12, 1, 16, 36)))         # next bar is weeks away


class BreakpointTest(unittest.TestCase):
    def events(self, n, seed=1):
        rng = random.Random(seed)
        return [Event(f"S{i % 7}", datetime(2022, 1, 3) + timedelta(days=2 * i, hours=16), rng.gauss(0, 1))
                for i in range(n)]

    def test_future_events_do_not_change_past_buckets(self):
        es = self.events(200)
        base = assign_quantiles(es, 5, min_history=20)
        future = [Event("ZZ", es[-1].available_ts + timedelta(days=1 + i), 1000.0 + i) for i in range(300)]
        with_future = assign_quantiles(es + future, 5, min_history=20)
        self.assertEqual(base, with_future[:200])
        self.assertTrue(all(r is None for r in base[:20]))                  # too little history: skipped
        self.assertTrue(all(r is not None for r in base[20:]))

    def test_differs_from_full_sample_when_the_distribution_shifts(self):
        # values trend upwards: against the full sample an early "big" value looks small, but
        # against what was known then it was the largest so far
        es = [Event("A", datetime(2022, 1, 3) + timedelta(days=i), float(i)) for i in range(300)]
        ranks = assign_quantiles(es, 5, min_history=10)
        self.assertTrue(all(r[1] == 4 for r in ranks[10:]))

    def test_window_expires_and_same_time_events_are_invisible(self):
        bp = TrailingBreakpoints(timedelta(days=365), min_count=2)
        t0 = datetime(2022, 1, 3, 16)
        bp.add(t0, 100.0); bp.add(t0, 200.0)
        self.assertIsNone(bp.rank(t0, 150.0))                               # same timestamp: not visible
        self.assertEqual(bp.rank(t0 + timedelta(days=1), 150.0), 0.5)
        bp.add(t0 + timedelta(days=300), 1.0); bp.add(t0 + timedelta(days=301), 2.0)
        self.assertEqual(bp.rank(t0 + timedelta(days=400), 1.5), 0.5)       # the 100 and 200 expired
        self.assertEqual(len(bp), 2)


class HandComputedTest(unittest.TestCase):
    """Three stocks and SPY over five days, small enough to check by hand."""

    def setUp(self):
        days = [date(2024, 1, d) for d in (8, 9, 10, 11, 12)]
        px = {"UP": [(10, 10), (10, 11), (11, 12.1), (12.1, 12.1), (12.1, 12.1)],
              "DN": [(10, 10), (10, 9), (9, 9), (9, 9), (9, 9)],
              "SPY": [(100, 100), (100, 102), (102, 104), (104, 104), (104, 104)]}
        self.panel = PricePanel.from_bars({s: [bar(s, d, o, c) for d, (o, c) in zip(days, v)] for s, v in px.items()})
        t = datetime(2024, 1, 8, 16, 36)                                    # enters at the open of the 9th
        self.events = [Event("UP", t, 2.0), Event("DN", t, -2.0)]

    def study(self, benchmark):
        # breakpoints need history: seed with earlier dummy events on a symbol with no prices
        seed = [Event("NOPX", datetime(2023, 6, 1) + timedelta(days=i), v) for i, v in enumerate([-1, 0, 1, 0.5, -0.5])]
        st = event_study(seed + self.events, self.panel, horizons=(1, 2), n_quantiles=2, benchmark=benchmark,
                         min_history=0)
        return st

    def test_no_price_events_are_dropped_before_bucketing(self):
        st = self.study("SPY")
        self.assertEqual(st.counts["no_price"], 5)
        self.assertEqual(st.counts["no_breakpoints"], 2)                    # nothing priced came before them

    def test_market_adjusted_returns_and_calendar_portfolio(self):
        seed = [Event("SPY", datetime(2024, 1, 5, 8) + timedelta(minutes=i), v) for i, v in enumerate([-1, 0, 1])]
        st = event_study(seed + self.events, self.panel, horizons=(1, 2), n_quantiles=2, benchmark="SPY",
                         start=datetime(2024, 1, 8, 12), min_history=3)
        by = {r.event.symbol: r for r in st.results}
        self.assertEqual(set(by), {"UP", "DN"})
        self.assertEqual((by["UP"].quantile, by["DN"].quantile), (1, 0))
        self.assertEqual(by["UP"].entry_date, date(2024, 1, 9))
        self.assertAlmostEqual(by["UP"].car[1], 0.10 - 0.02)
        self.assertAlmostEqual(by["UP"].car[2], 0.21 - 0.04)
        self.assertAlmostEqual(by["DN"].car[2], -0.10 - 0.04)
        rows = quantile_table(st)
        self.assertAlmostEqual(rows[1]["horizons"][2]["mean"], 0.17)
        self.assertEqual(rows[1]["horizons"][2]["hit"], 1.0)
        self.assertEqual(rows[0]["horizons"][2]["hit"], 0.0)
        self.assertAlmostEqual(car_paths(st)["spread"][2], 0.17 + 0.14)

        cal = calendar_time(st, hold=2, costs=CostModel(flat_bps=0))
        self.assertEqual(cal.dates, [date(2024, 1, 9), date(2024, 1, 10)])
        for got, want in zip(cal.long, (0.10, 0.10)):
            self.assertAlmostEqual(got, want)
        for got, want in zip(cal.long_short, (0.20, 0.10)):
            self.assertAlmostEqual(got, want)
        self.assertAlmostEqual(cal.long_excess_net[0], 0.10 - 0.02)
        net = calendar_time(st, hold=2, costs=CostModel(flat_bps=50), borrow_bps_annual=252)
        # entry day: 50 bps on each side + 1 bp borrow; exit day the same
        self.assertAlmostEqual(net.long_short_net[0], 0.20 - 0.0050 - 0.0050 - 0.0001)
        self.assertAlmostEqual(net.long_net[1], 0.10 - 0.0050)

    def test_equal_weight_benchmark(self):
        seed = [Event("SPY", datetime(2024, 1, 5, 8) + timedelta(minutes=i), v) for i, v in enumerate([-1, 0, 1])]
        panel = PricePanel({k: v for k, v in self.panel.series.items() if k != "SPY"})
        st = event_study(seed + self.events, panel, horizons=(1,), n_quantiles=2, benchmark="ew",
                         start=datetime(2024, 1, 8, 12), min_history=3)
        self.assertEqual(st.counts["no_price"], 3)
        self.assertEqual(st.counts["measured"], 0)      # the seed never got priced, so no breakpoints
        st = event_study([Event("UP", datetime(2024, 1, 8, 7), 0.0), Event("DN", datetime(2024, 1, 8, 8), 0.0)]
                         + self.events, panel, horizons=(1,), n_quantiles=2, benchmark="ew", min_history=2)
        by = {r.event.symbol: r for r in st.results}
        self.assertAlmostEqual(by["UP"].car[1], 0.10 - 0.0)                 # EW of +10% and -10% is 0
        self.assertAlmostEqual(by["DN"].car[1], -0.10 - 0.0)

    def test_spread_estimator_is_used_point_in_time(self):
        calls = []

        def fake(bars, window):
            calls.append((bars[0].symbol, window))
            return {date(2024, 1, 8): 30.0, date(2024, 1, 9): 999.0}
        cm = CostModel(self.panel, flat_bps=20, impact_bps=5, window=21, estimator=fake)
        d9 = date(2024, 1, 9).toordinal()
        self.assertEqual(cm.bps("UP", d9), 35.0)                            # the estimate dated before the trade
        self.assertEqual(cm.bps("UP", d9 - 1), 20.0)                        # nothing earlier: flat
        self.assertEqual(cm.bps("UP", d9 + 1), 1004.0)
        self.assertEqual(calls, [("UP", 21)])                               # cached per symbol
        pairs = CostModel(self.panel, flat_bps=20, impact_bps=0, estimator=lambda bars, w: [(date(2024, 1, 8), 30.0)])
        self.assertEqual(pairs.bps("DN", d9), 30.0)                         # a list of pairs works too

        def broken(bars, window):
            raise RuntimeError("bad bars")
        bad = CostModel(self.panel, flat_bps=20, estimator=broken)
        self.assertEqual(bad.bps("UP", d9), 20.0)                           # falls back, and says so
        self.assertIn("failed on 1 symbols", bad.description)

    def test_universe_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "u.csv"
            f.write_text("date,symbol\n2024-01-02,UP\n2024-01-02,DN\n2024-01-09,UP\n")
            u = Universe.from_csv(f)
        self.assertTrue(u.contains("DN", date(2024, 1, 8)))
        self.assertFalse(u.contains("DN", date(2024, 1, 9)))
        self.assertTrue(u.contains("UP", date(2024, 1, 20)))                # latest earlier date applies
        self.assertFalse(u.contains("UP", date(2024, 1, 1)))
        st = event_study(self.events, self.panel, horizons=(1,), n_quantiles=2, benchmark="SPY",
                         universe=u, min_history=0)
        self.assertEqual(st.counts["not_in_universe"], 1)                   # DN left before its entry day


class PortfolioHelpersTest(unittest.TestCase):
    def test_newey_west(self):
        rng = random.Random(3)
        xs = [rng.gauss(0.001, 0.01) for _ in range(500)]
        m = sum(xs) / 500
        var = sum((x - m) ** 2 for x in xs) / 500
        self.assertAlmostEqual(newey_west_tstat(xs, 0), m / math.sqrt(var / 500))
        # a smoothed series is autocorrelated: the robust t-stat must be smaller than the naive one
        sm = [sum(xs[i - 10:i]) / 10 for i in range(10, 500)]
        self.assertLess(abs(newey_west_tstat(sm, 10)), abs(newey_west_tstat(sm, 0)) * 0.6)
        self.assertEqual(newey_west_tstat([0.01] * 10, 3), 0.0)

    def test_drawdown_and_yearly(self):
        self.assertAlmostEqual(max_drawdown([0.10, -0.50, 0.20]), 0.50)
        self.assertEqual(max_drawdown([0.01, 0.02]), 0.0)
        dates = [date(2023, 12, 28), date(2023, 12, 29), date(2024, 1, 2), date(2024, 1, 3)]
        rows = yearly_table(dates, [0.01, 0.03, -0.01, -0.01], names=[1, 3, 5, 5])
        self.assertEqual([r["year"] for r in rows], [2023, 2024])
        self.assertAlmostEqual(rows[0]["ann_return"], 0.02 * 252)
        self.assertEqual(rows[0]["names"], 2)
        self.assertEqual(perf_stats([])["days"], 0)


class SyntheticStudyTest(unittest.TestCase):
    def run_study(self, effect, **kw):
        bars, events, panel = world(effect)
        st = event_study(events, panel, horizons=(1, 5, 20, 60), n_quantiles=5, benchmark="ew", min_history=20)
        return st, calendar_time(st, hold=20, costs=CostModel(flat_bps=kw.get("cost", 20)))

    def test_recovers_injected_drift(self):
        st, cal = self.run_study(True)
        rows = quantile_table(st)
        top, bot = rows[-1]["horizons"], rows[0]["horizons"]
        self.assertGreater(rows[-1]["count"], 30)
        self.assertAlmostEqual(top[20]["mean"], DRIFT, delta=0.012)         # +4% over 20 days
        self.assertAlmostEqual(bot[20]["mean"], -DRIFT, delta=0.012)
        self.assertAlmostEqual(top[1]["mean"], DRIFT / DRIFT_DAYS, delta=0.004)
        self.assertAlmostEqual(top[5]["mean"], DRIFT / 4, delta=0.008)
        self.assertAlmostEqual(top[60]["mean"], DRIFT, delta=0.03)          # the drift stops at day 20
        self.assertGreater(top[20]["hit"], 0.75)
        self.assertLess(bot[20]["hit"], 0.25)
        self.assertAlmostEqual(rows[2]["horizons"][20]["mean"], 0.0, delta=0.02)   # middle: mixed signs
        path = car_paths(st)
        self.assertEqual(path["top"][0], 0.0)
        self.assertGreater(path["spread"][20], path["spread"][10])
        self.assertGreater(path["spread"][10], path["spread"][3])
        self.assertGreater(path["spread"][3], 0)
        # calendar time: long earns ~4%/20d, short loses the same; t-stat is large
        ls = cal.stats["long_short"]
        self.assertAlmostEqual(ls["ann_return"], 2 * DRIFT / DRIFT_DAYS * 252, delta=0.35)
        self.assertGreater(ls["nw_t"], 4)
        self.assertGreater(cal.stats["long_excess_net"]["nw_t"], 3)
        self.assertLess(cal.stats["short"]["ann_return"], 0)
        self.assertAlmostEqual(cal.turnover_long, 252 / 20, delta=3)
        self.assertTrue(all(y["ls_net"] > 0 for y in cal.yearly))
        self.assertLessEqual(max(cal.n_long), 40)

    def test_no_effect_gives_no_tstat(self):
        st, cal = self.run_study(False)
        rows = quantile_table(st)
        self.assertLess(abs(cal.stats["long_short"]["nw_t"]), 2.5)
        self.assertLess(abs(cal.stats["long_excess_net"]["nw_t"]), 2.5)
        self.assertLess(abs(rows[-1]["horizons"][20]["mean"] - rows[0]["horizons"][20]["mean"]), 0.02)

    def test_costs_reduce_returns(self):
        _, cheap = self.run_study(True, cost=20)
        _, dear = self.run_study(True, cost=60)
        g, n = cheap.stats["long_short"]["ann_return"], cheap.stats["long_short_net"]["ann_return"]
        self.assertLess(n, g)
        # each side turns over ~12.6x a year, two trades per turn, 20 bps each, two sides
        self.assertAlmostEqual(g - n, 2 * 2 * 0.0020 * 252 / 20, delta=0.05)
        self.assertLess(dear.stats["long_short_net"]["ann_return"], n)
        self.assertEqual(dear.stats["long_short"]["ann_return"], g)
        self.assertLess(cheap.stats["long_net"]["ann_return"], cheap.stats["long"]["ann_return"])

    def test_entry_lag_costs_a_day_of_drift(self):
        bars, events, panel = world(True)
        lag = event_study(events, panel, horizons=(20,), benchmark="ew", min_history=20, entry_lag=1)
        base = event_study(events, panel, horizons=(20,), benchmark="ew", min_history=20)
        a = quantile_table(lag)[-1]["horizons"][20]["mean"]
        b = quantile_table(base)[-1]["horizons"][20]["mean"]
        self.assertAlmostEqual(b - a, DRIFT / DRIFT_DAYS, delta=0.0015)

    def test_store_round_trip_and_cli(self):
        bars, events, _ = world(True)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for sym, bs in bars.items():
                write_symbol(tmp / "prices" / f"{sym}.csv", bs)
            store_of(events, tmp / "signals.db").db.close()
            st = SignalStore(tmp / "signals.db")
            loaded = load_events(st, "sue")
            self.assertEqual([(e.symbol, e.available_ts, e.value) for e in loaded],
                             [(e.symbol, e.available_ts, e.value) for e in events])
            self.assertEqual(load_events(st, "sue", symbols=["S00"])[0].symbol, "S00")
            cut = datetime(2023, 3, 1)
            rep, study, _ = run_event_study(st, PricePanel.from_dir(tmp / "prices"), "sue", start=cut,
                                            min_history=20, use_spread=False)
            self.assertTrue(all(r.event.available_ts >= cut for r in study.results))
            self.assertGreater(rep["counts"]["before_start"], 0)            # warm-up events fed the breakpoints
            self.assertEqual(rep["counts"]["no_breakpoints"], 0)
            st.db.close()

            from mtc.cli import main
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                main(["--state", str(tmp), "event-study", "--kind", "sue", "--prices", str(tmp / "prices"),
                      "--benchmark", "ew", "--horizons", "1,5,20", "--min-history", "20", "--cost-bps", "20",
                      "--no-spread", "--save-json", str(tmp / "out.json")])
            text = buf.getvalue()
            self.assertIn("long - short (net)", text)
            self.assertIn("by year", text)
            saved = json.loads((tmp / "out.json").read_text())
            self.assertEqual(saved["horizons"], [1, 5, 20])
            self.assertEqual(len(saved["quantiles"]), 5)
            self.assertGreater(saved["calendar_time"]["stats"]["long_short_net"]["nw_t"], 3)
            self.assertEqual(len(saved["calendar_time"]["daily"]["dates"]),
                             saved["calendar_time"]["stats"]["long_short"]["days"])


class PEADEngineTest(unittest.TestCase):
    HOLD, MAX_NAMES = 20, 3

    def run_pead(self, broker=None, **params):
        import heapq
        bars, events, _ = world(True)
        p = dict(kind="sue", hold_days=self.HOLD, max_names=self.MAX_NAMES, dollars_per_name=2000,
                 min_history=20, min_dollar_volume=1e6, min_price=5)
        p.update(params)
        lim = Limits(max_position=1e6, max_order_qty=1e6, max_gross=1e9, daily_loss_limit=1e9,
                     max_orders_per_min=10_000)
        cfg = StrategyConfig("pead", "strategies.pead:PEAD", "t", "backtest", [], 0.0, p, lim)
        led, store = Ledger(":memory:"), store_of(events)
        self.addCleanup(led.db.close)
        self.addCleanup(store.db.close)
        eng = Engine(FirmConfig(firm_daily_loss_limit=1e9, strategies={"pead": cfg}), broker or PaperBroker(0, 0, 0), led,
                     state_dir=Path(tempfile.mkdtemp()), signals=store)
        eng.run(heapq.merge(*bars.values(), key=lambda b: (b.ts, b.symbol)))
        self.assertFalse(eng.kill.killed("pead"))
        self.assertEqual(eng.gateway.rejections["pead"], 0)
        return led, bars, events

    def trips(self, led, bars):
        """Replay fills -> (max names held at once, [(symbol, side, open day index, close day index)])."""
        index = {b.ts: i for i, b in enumerate(next(iter(bars.values())))}
        pos, opened, trips, most = {}, {}, [], 0
        fills = sorted(led.fills("pead"), key=lambda f: f[7])
        i = 0
        while i < len(fills):
            ts = fills[i][7]
            while i < len(fills) and fills[i][7] == ts:
                _, _, sym, side, qty, price, _, _, _ = fills[i]
                before = pos.get(sym, 0)
                pos[sym] = before + (qty if side == "buy" else -qty)
                day = index[datetime.fromisoformat(ts)]
                if before == 0:
                    opened[sym] = (day, side, qty * price)
                elif pos[sym] == 0:
                    trips.append((sym, opened[sym][1], opened[sym][0], day, opened[sym][2]))
                i += 1
            most = max(most, sum(1 for q in pos.values() if q))
        return most, trips

    def test_holds_at_most_max_names_exits_on_time_and_makes_money(self):
        led, bars, events = self.run_pead()
        most, trips = self.trips(led, bars)
        self.assertEqual(most, self.MAX_NAMES)                              # the cap binds and holds
        self.assertGreater(len(trips), 20)
        self.assertTrue(all(close - open_ == self.HOLD for _, _, open_, close, _ in trips))
        self.assertTrue(any(side == "sell" for _, side, *_ in trips))       # shorts too
        for _, _, _, _, dollars in trips:
            self.assertAlmostEqual(dollars, 2000, delta=60)                 # round(2000 / price) shares
        # no lookahead: a 16:36 signal on day k is seen pre-open on k+1 and filled at the open of k+1
        days = {(e.symbol, e.meta["day_index"]) for e in events}
        self.assertTrue(all((sym, open_ - 1) in days for sym, _, open_, _, _ in trips))
        # 19 of the 20 drift days are captured on ~$2000 a trade
        pnl = led.strategy_pnl("pead")
        self.assertGreater(pnl, 0.5 * len(trips) * 2000 * DRIFT)

    def test_enter_at_close_waits_a_session(self):
        led, bars, events = self.run_pead(enter_at_open=False)
        _, trips = self.trips(led, bars)
        days = {(e.symbol, e.meta["day_index"]) for e in events}
        self.assertGreater(len(trips), 20)
        self.assertTrue(all((sym, open_ - 2) in days for sym, _, open_, _, _ in trips))

    def test_a_late_fill_is_held_not_dropped(self):
        # `mtc backtest --entry-delay 1`: the buy is still pending at the first close. PEAD used to read
        # that as a failed entry and sell each name the session after it was bought.
        from mtc.brokers.delayed import DelayedBroker
        led, bars, events = self.run_pead(broker=DelayedBroker(PaperBroker(0, 0, 0), 1))
        most, trips = self.trips(led, bars)
        days = {(e.symbol, e.meta["day_index"]) for e in events}
        self.assertGreater(len(trips), 20)
        self.assertEqual(most, self.MAX_NAMES)
        self.assertTrue(all((sym, open_ - 2) in days for sym, _, open_, _, _ in trips))     # one day late
        self.assertEqual({close - open_ for _, _, open_, close, _ in trips}, {self.HOLD + 1})  # so is the exit

    def test_an_entry_that_never_fills_frees_its_slot(self):
        class Ctx:
            open_order = 10

            def position(self, s):
                return 0

            def pending(self, s):
                return self.open_order

            def bars(self, s, n=None):
                return []

            def signals(self, *a):
                return []

        from strategies.pead import PEAD
        s, ctx, t = PEAD("p", {}), Ctx(), datetime(2024, 1, 2, 16)
        s._held = {"A": [10, 0]}
        bar = {"A": Bar("A", t, 10, 10, 10, 10, 1e6)}
        s.on_bars(t, bar, ctx)
        self.assertEqual(s._held, {"A": [10, 0]})       # waiting, and the clock has not started
        ctx.open_order = 0                              # cancelled or rejected
        self.assertEqual(s.on_bars(t, bar, ctx), {"A": 0})
        self.assertEqual(s._held, {})

    def test_long_only(self):
        led, bars, _ = self.run_pead(short_q=None)
        _, trips = self.trips(led, bars)
        self.assertGreater(len(trips), 10)
        self.assertTrue(all(side == "buy" for _, side, *_ in trips))
        self.assertGreater(led.strategy_pnl("pead"), 0)

    def test_filters(self):
        led, _, _ = self.run_pead(min_dollar_volume=1e12)
        self.assertEqual(led.fills("pead"), [])
        led, _, _ = self.run_pead(min_price=1e6)
        self.assertEqual(led.fills("pead"), [])


if __name__ == "__main__":
    unittest.main()


class PEADStoppedTradingTest(unittest.TestCase):
    def test_a_name_that_stops_trading_frees_its_slot(self):
        from datetime import datetime as _dt, timedelta as _td
        from strategies.pead import PEAD
        from mtc.types import Bar as _Bar

        class Ctx:
            def position(self, s):
                return 10

            def bars(self, s, n=None):
                return []

            def signals(self, *a):
                return []

        s = PEAD("p", {"stale_bars": 3, "hold_days": 60})
        s._held = {"DEAD": [10, 2], "LIVE": [10, 2]}
        t0 = _dt(2024, 1, 2, 16)
        for k in range(3):
            t = t0 + _td(days=k)
            s.on_bars(t, {"LIVE": _Bar("LIVE", t, 10, 10, 10, 10, 1e6)}, Ctx())
            self.assertEqual("DEAD" in s._held, k < 2)
        self.assertIn("LIVE", s._held)                 # trading names are untouched
        s._missed["LIVE"] = 2
        t = t0 + _td(days=3)
        s.on_bars(t, {"LIVE": _Bar("LIVE", t, 10, 10, 10, 10, 1e6)}, Ctx())
        self.assertNotIn("LIVE", s._missed)            # a bar resets the count


class PEADHedgeTest(unittest.TestCase):
    def test_hedge_sized_to_long_book_and_banded(self):
        from datetime import datetime as _dt
        from strategies.pead import PEAD
        from mtc.types import Bar as _Bar

        class Ctx:
            def __init__(self):
                self.pos = {}

            def position(self, s):
                return self.pos.get(s, 0)

            def bars(self, s, n=None):
                return []

        t = _dt(2024, 1, 2, 16)
        s = PEAD("p", {"hedge_symbol": "IWM", "hedge_ratio": 0.8, "hedge_band": 0.1})
        s._held = {"A": [100, 3], "B": [50, 3]}
        bars = {"A": _Bar("A", t, 10, 10, 10, 10, 1e6), "B": _Bar("B", t, 20, 20, 20, 20, 1e6),
                "IWM": _Bar("IWM", t, 200, 200, 200, 200, 1e7)}
        ctx, targets = Ctx(), {}
        s._hedge(bars, ctx, targets)
        self.assertEqual(targets["IWM"], -8)            # 0.8 x $2,000 long / $200
        ctx.pos["IWM"] = -8
        targets = {}
        s._hedge(bars, ctx, targets)
        self.assertNotIn("IWM", targets)                # within the band: no trade
        s._held = {}
        s._hedge(bars, ctx, targets)
        self.assertEqual(targets["IWM"], 0)             # book empty: cover the hedge
