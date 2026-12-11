"""Research price data: Yahoo adjustment, point-in-time universes, spread estimates.
Nothing here touches the network: every fetch goes through a fake http."""
from __future__ import annotations

import argparse
import contextlib
import io
import math
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from mtc.data import read_symbol, write_symbol
from mtc.feeds import yahoo
from mtc.http import HTTPError
from mtc.research.spread import (abdi_ranaldo_spread, abdi_ranaldo_terms, corwin_schultz, corwin_schultz_spread,
                                 cost_bps, estimate_half_spread_bps)
from mtc.types import Bar
from mtc.universe import (build_universe, candidate_tickers, liquidity_stats, load_universe, rebalance_dates,
                          save_universe, spread_sample)

NOW = datetime(2024, 6, 1, tzinfo=timezone.utc)


def _epoch(y, m, d, hour):
    return int(datetime(y, m, d, hour, 30, tzinfo=timezone.utc).timestamp())


# Shaped like the real response. 2:1 split on 2024-03-11, $0.50 dividend ex 2024-03-12, a null
# row on 2024-03-13. Daylight saving starts 2024-03-10, so the open moves from 14:30 to 13:30 UTC.
# Yahoo's prices and volume are already split-adjusted: the stock really closed at 100 and 102
# on 1,000 shares before the split.
DIV = 1 - 0.5 / 52
CHART = {"chart": {"error": None, "result": [{
    "meta": {"symbol": "TEST", "gmtoffset": -14400, "timezone": "EDT", "exchangeTimezoneName": "America/New_York"},
    "timestamp": [_epoch(2024, 3, 7, 14), _epoch(2024, 3, 8, 14), _epoch(2024, 3, 11, 13),
                  _epoch(2024, 3, 12, 13), _epoch(2024, 3, 13, 13), _epoch(2024, 3, 14, 13)],
    "events": {
        "splits": {str(_epoch(2024, 3, 11, 13)): {"date": _epoch(2024, 3, 11, 13), "numerator": 2.0,
                                                  "denominator": 1.0, "splitRatio": "2:1"}},
        "dividends": {str(_epoch(2024, 3, 12, 13)): {"amount": 0.5, "date": _epoch(2024, 3, 12, 13)}}},
    "indicators": {
        "quote": [{"open": [49.0, 50.0, 51.0, 51.5, None, 51.0],
                   "high": [50.5, 51.5, 52.5, 52.0, None, 52.5],
                   "low": [48.5, 49.5, 50.5, 50.5, None, 50.9],
                   "close": [50.0, 51.0, 52.0, 51.0, None, 52.0],
                   "volume": [2000, 2000, 1000, 1200, None, 900]}],
        "adjclose": [{"adjclose": [50.0 * DIV, 51.0 * DIV, 52.0 * DIV, 51.0, None, 52.0]}]}}]}}


class FakeHTTP:
    def __init__(self, responses=None, default=CHART):
        self.responses, self.default, self.calls = responses or {}, default, []

    def __call__(self, method, url, headers=None, params=None, **kw):
        self.calls.append((url, params, headers))
        r = self.responses.get(url.rsplit("/", 1)[1], self.default)
        if isinstance(r, list):
            r = r.pop(0) if len(r) > 1 else r[0]
        if isinstance(r, Exception):
            raise r
        return r


class YahooTest(unittest.TestCase):
    def test_total_return_adjustment(self):
        bars = yahoo.fetch_daily("TEST", datetime(2024, 3, 1), http=FakeHTTP(), now=NOW)
        self.assertEqual(len(bars), 5)                                  # the null row is gone
        b = bars[0]
        self.assertAlmostEqual(b.close, 50.0 * DIV)                     # adjclose
        self.assertAlmostEqual(b.open, 49.0 * DIV)                      # the same factor on every price
        self.assertAlmostEqual(b.high, 50.5 * DIV)
        self.assertAlmostEqual(b.low, 48.5 * DIV)
        self.assertEqual(b.volume, 2000)                                # split-adjusted, not dividend-adjusted
        self.assertAlmostEqual(bars[3].close, 51.0)                     # on and after the ex-date: unchanged
        self.assertAlmostEqual(bars[3].open, 51.5)
        # the return over the ex-dividend day includes the dividend: (51 + 0.5 * 51/52...) ~ 51 / (52 * DIV)
        self.assertAlmostEqual(bars[3].close / bars[2].close, 51.0 / (52.0 - 0.5))
        # and there is no jump at the split
        self.assertAlmostEqual(bars[2].close / bars[1].close, 52.0 / 51.0)

    def test_stamped_at_four_pm_new_york(self):
        bars = yahoo.fetch_daily("TEST", datetime(2024, 3, 1), http=FakeHTTP(), now=NOW)
        self.assertEqual([b.ts for b in bars],
                         [datetime(2024, 3, 7, 16), datetime(2024, 3, 8, 16), datetime(2024, 3, 11, 16),
                          datetime(2024, 3, 12, 16), datetime(2024, 3, 14, 16)])
        self.assertTrue(all(b.ts.tzinfo is None for b in bars))

    def test_as_traded_prices(self):
        got = yahoo.fetch("TEST", datetime(2024, 3, 1), http=FakeHTTP(), now=NOW)
        self.assertAlmostEqual(got.raw[0].close, 100.0)                 # before the 2:1 split
        self.assertAlmostEqual(got.raw[0].volume, 1000)
        self.assertAlmostEqual(got.raw[1].close, 102.0)
        self.assertAlmostEqual(got.raw[2].close, 52.0)                  # split day onward: as Yahoo gives it
        self.assertAlmostEqual(got.raw[2].volume, 1000)
        self.assertIn("dropped 1 rows with missing prices", got.issues)

    def test_open_session_bar_is_dropped(self):
        noon = datetime(2024, 3, 14, 16, 0, tzinfo=timezone.utc)        # 12:00 in New York
        bars = yahoo.fetch_daily("TEST", datetime(2024, 3, 1), http=FakeHTTP(), now=noon)
        self.assertEqual(bars[-1].ts, datetime(2024, 3, 12, 16))
        evening = datetime(2024, 3, 14, 21, 0, tzinfo=timezone.utc)     # 17:00 in New York
        bars = yahoo.fetch_daily("TEST", datetime(2024, 3, 1), http=FakeHTTP(), now=evening)
        self.assertEqual(bars[-1].ts, datetime(2024, 3, 14, 16))

    def test_dot_ticker_maps_to_dash(self):
        http = FakeHTTP()
        bars = yahoo.fetch_daily("BRK.B", datetime(2024, 3, 1), http=http, now=NOW)
        url, params, headers = http.calls[0]
        self.assertTrue(url.endswith("/chart/BRK-B"))
        self.assertEqual(bars[0].symbol, "BRK.B")
        self.assertEqual(params["interval"], "1d")
        self.assertEqual(params["events"], "div,split")
        self.assertIn("User-Agent", headers)

    def _chart(self, rows):
        """rows: (day, open, high, low, close)"""
        return {"chart": {"error": None, "result": [{
            "meta": {"exchangeTimezoneName": "America/New_York"},
            "timestamp": [_epoch(2024, 1, d, 14) for d, *_ in rows],
            "indicators": {"quote": [{"open": [r[1] for r in rows], "high": [r[2] for r in rows],
                                      "low": [r[3] for r in rows], "close": [r[4] for r in rows],
                                      "volume": [100] * len(rows)}],
                           "adjclose": [{"adjclose": [r[4] for r in rows]}]}}]}}

    def test_sanity_checks(self):
        got = yahoo.parse_chart("X", self._chart([
            (2, 10.0, 10.5, 9.5, 10.2),
            (3, 10.0, 10.19, 9.9, 10.2),        # high a hair under the close: clamped
            (4, 10.0, 10.5, 9.5, 0.0),          # zero price: dropped
            (5, 10.0, 8.0, 7.0, 10.2),          # high far below the close: dropped
            (8, 10.0, 9.0, 11.0, 10.0),         # high below low: dropped
            (9, 10.0, 10.5, 9.5, 10.2)]), NOW)
        self.assertEqual([b.ts.day for b in got.bars], [2, 3, 9])
        self.assertEqual(got.bars[1].high, 10.2)
        self.assertIn("dropped 3 rows with impossible prices", got.issues)
        self.assertIn("clamped high/low on 1 rows", got.issues)
        for b in got.bars:
            self.assertGreaterEqual(b.high, max(b.open, b.close))
            self.assertLessEqual(b.low, min(b.open, b.close))

    def test_broken_split_is_reported(self):
        got = yahoo.parse_chart("X", self._chart([
            (2, 10.0, 10.5, 9.5, 10.0), (3, 20.0, 20.5, 19.5, 20.0), (4, 10.0, 10.5, 9.5, 10.1),
            (5, 10.0, 17.5, 9.9, 17.0),         # a real 68% jump that holds: not reported
            (8, 17.0, 17.5, 16.5, 17.2)]), NOW)
        suspects = [m for m in got.issues if "suspect split" in m]
        self.assertEqual(len(suspects), 1)
        self.assertTrue(suspects[0].startswith("2024-01-03"))

    def test_error_response_raises(self):
        with self.assertRaises(ValueError):
            yahoo.parse_chart("X", {"chart": {"result": None, "error": {"code": "Not Found", "description": "No data"}}})

    def test_record_writes_files_and_skips_failures(self):
        slept = []
        http = FakeHTTP({"BAD": HTTPError(404, "not found", "u"),
                         "SLOW": [HTTPError(429, "Too Many Requests", "u"), CHART],
                         "DOWN": HTTPError(503, "unavailable", "u"),
                         "BRK-B": CHART})
        with tempfile.TemporaryDirectory() as tmp:
            res = yahoo.record(["good", "BAD", "SLOW", "DOWN", "BRK.B", "GOOD"], tmp, datetime(2024, 3, 1),
                               workers=2, max_rps=1000, http=http, retries=1, sleep=slept.append, now=NOW)
            self.assertEqual(res["ok"], {"GOOD": 5, "SLOW": 5, "BRK.B": 5})
            self.assertEqual(set(res["failed"]), {"BAD", "DOWN"})
            self.assertEqual(res["failed"]["BAD"], "HTTP 404")
            self.assertEqual(res["rate_limited"], 1)
            self.assertEqual(res["requests"], 7)            # GOOD 1, BAD 1, SLOW 2, DOWN 2, BRK.B 1
            self.assertGreater(res["symbols_per_minute"], 0)
            self.assertEqual(sorted(p.name for p in Path(tmp).glob("*.csv")), ["BRK.B.csv", "GOOD.csv", "SLOW.csv"])
            bars = list(read_symbol(Path(tmp) / "GOOD.csv", "GOOD"))
            self.assertEqual(bars[0].ts, datetime(2024, 3, 7, 16))
            self.assertAlmostEqual(bars[0].close, 50.0 * DIV, places=4)
            raw = list(read_symbol(Path(tmp) / "raw" / "GOOD.csv", "GOOD"))
            self.assertAlmostEqual(raw[0].close, 100.0)
            # recording again overwrites instead of appending
            yahoo.record(["GOOD"], tmp, datetime(2024, 3, 1), http=http, sleep=slept.append, now=NOW)
            self.assertEqual(len(list(read_symbol(Path(tmp) / "GOOD.csv", "GOOD"))), 5)

    def test_rate_limiter_spaces_requests(self):
        t = [0.0]
        slept = []

        def sleep(s):
            slept.append(s)
            t[0] += s

        lim = yahoo._Limiter(4, sleep, lambda: t[0])
        for _ in range(5):
            lim.wait()
        self.assertAlmostEqual(t[0], 1.0)                   # five requests at 4 a second take one second
        lim.pause(10)
        lim.wait()
        self.assertAlmostEqual(t[0], 11.0)


# ---------------------------------------------------------------- spread

def _bar(day, o, h, l, c, v=1000.0):
    return Bar("X", datetime(2024, 1, 1, 16) + timedelta(days=day), o, h, l, c, v)


HAND = [_bar(1, 10.2, 10.5, 10.0, 10.4), _bar(2, 10.3, 10.6, 10.2, 10.25), _bar(3, 10.9, 11.0, 10.8, 10.9)]


def _simulate(spread, days=600, vol=0.02, steps=390, seed=0):
    """A random walk observed at the bid or the ask with equal chance, 390 trades a day."""
    rng = random.Random(seed)
    x, bars = math.log(50), []
    for d in range(days):
        hi, lo, p = 0.0, math.inf, 0.0
        for _ in range(steps):
            x += rng.gauss(0, vol / math.sqrt(steps))
            p = math.exp(x) * (1 + spread / 2 * rng.choice((-1, 1)))
            hi, lo = max(hi, p), min(lo, p)
        bars.append(_bar(d, p, hi, lo, p))
    return bars


class SpreadTest(unittest.TestCase):
    def test_corwin_schultz_by_hand(self):
        # Days 1 and 2 (no overnight gap: day 2's range contains day 1's close of 10.4):
        #   ln(10.5/10.0)  = 0.0487902, squared 0.00238048
        #   ln(10.6/10.2)  = 0.0384663, squared 0.00147965      beta  = 0.00386013
        #   ln(10.6/10.0)  = 0.0582689, squared 0.00339527      gamma = 0.00339527
        #   3 - 2 sqrt(2)  = 0.171573
        #   alpha = (0.0878650 - 0.0621300) / 0.171573 - sqrt(0.00339527 / 0.171573)
        #         = 0.149995 - 0.140674 = 0.009321
        #   S = 2 (e^alpha - 1) / (1 + e^alpha) = 0.009321
        got = corwin_schultz(HAND)
        self.assertEqual(got[0][0], date(2024, 1, 3))
        self.assertAlmostEqual(got[0][1], 0.009321, places=5)

    def test_corwin_schultz_negative_becomes_zero(self):
        # Days 2 and 3 without the overnight correction: the two-day range (10.2 to 11.0) is far
        # wider than either day's, which the formula reads as volatility: alpha = -0.0794.
        self.assertEqual(corwin_schultz(HAND, overnight_adjust=False)[1][1], 0.0)
        self.assertAlmostEqual(corwin_schultz(HAND, overnight_adjust=False, keep_negative=True)[1][1], -0.079359, places=5)

    def test_corwin_schultz_overnight_adjustment(self):
        # Day 3's low (10.8) is above day 2's close (10.25): shift day 3 down by 0.55 to 10.45/10.25.
        #   beta  = ln(10.6/10.2)^2 + ln(10.45/10.25)^2 = 0.00147965 + 0.00037342 = 0.00185307
        #   gamma = ln(10.6/10.2)^2 = 0.00147965
        #   alpha = (0.0608781 - 0.0430473) / 0.171573 - sqrt(0.00147965 / 0.171573) = 0.103925 - 0.092866
        got = corwin_schultz(HAND)[1][1]
        self.assertAlmostEqual(got, 0.011060, places=5)

    def test_abdi_ranaldo_by_hand(self):
        # c1 = ln 10.4 = 2.341806; eta1 = (ln 10.5 + ln 10.0)/2 = 2.326980; eta2 = (ln 10.6 + ln 10.2)/2 = 2.341621
        # 4 (c1 - eta1)(c1 - eta2) = 4 * 0.014826 * 0.000185 = 1.097e-5; spread = sqrt of the mean
        terms = abdi_ranaldo_terms(HAND)
        self.assertEqual(terms[0][0], date(2024, 1, 3))
        self.assertAlmostEqual(terms[0][1], 1.0968e-5, places=8)
        self.assertAlmostEqual(abdi_ranaldo_spread(HAND, window=1, min_periods=1)[0][1], math.sqrt(1.0968e-5), places=5)
        # a negative mean gives 0, not an error
        down = [_bar(1, 10, 10.5, 10.0, 10.4), _bar(2, 10.6, 11.0, 10.6, 10.9)]
        self.assertLess(abdi_ranaldo_terms(down)[0][1], 0)
        self.assertEqual(abdi_ranaldo_spread(down, window=1, min_periods=1)[0][1], 0.0)

    def test_rolling_average_and_half_spread_bps(self):
        two = corwin_schultz(HAND)
        series = estimate_half_spread_bps(HAND, window=2, min_periods=1)
        self.assertEqual([d for d, _ in series], [date(2024, 1, 3), date(2024, 1, 4)])
        self.assertAlmostEqual(series[0][1], two[0][1] / 2 * 1e4)
        self.assertAlmostEqual(series[1][1], (two[0][1] + two[1][1]) / 2 / 2 * 1e4)
        self.assertEqual(len(estimate_half_spread_bps(HAND, window=2, min_periods=2)), 1)
        self.assertEqual(len(estimate_half_spread_bps(HAND, window=21)), 0)      # needs 10 pairs by default
        self.assertEqual(len(corwin_schultz_spread(HAND, window=2, min_periods=1)), 2)
        with self.assertRaises(ValueError):
            estimate_half_spread_bps(HAND, method="nope")

    def test_estimators_recover_a_known_spread(self):
        wide = _simulate(0.03)                           # true half spread 150 bp
        for method in ("cs", "cs-neg", "ar"):
            est = [v for _, v in estimate_half_spread_bps(wide, 21, method)]
            self.assertAlmostEqual(sum(est) / len(est), 150, delta=20, msg=method)
        narrow = _simulate(0.002)                        # true half spread 10 bp
        for method in ("cs", "cs-neg", "ar"):
            est = [v for _, v in estimate_half_spread_bps(narrow, 21, method)]
            self.assertLess(sum(est) / len(est), 60, msg=method)    # biased up by noise, but far below the wide one

    def test_cost_bps(self):
        # 10 bp half spread + 0.8 * 2% * sqrt(10,000 / 1,000,000) = 10 + 0.8 * 0.02 * 0.1 * 10,000 = 26 bp
        self.assertAlmostEqual(cost_bps(20.0, 1e6, 10.0, 10_000, daily_vol=0.02), 26.0)
        self.assertAlmostEqual(cost_bps(20.0, 1e6, 10.0, -10_000, impact_coef=0.8, daily_vol=0.02), 26.0)
        # four times the size doubles the impact
        self.assertAlmostEqual(cost_bps(20.0, 1e6, 10.0, 40_000, daily_vol=0.02), 42.0)
        # the half spread cannot be under half a cent: at $2 that is 25 bp
        self.assertAlmostEqual(cost_bps(2.0, 1e6, 1.0, 0.0), 25.0)
        self.assertEqual(cost_bps(20.0, 0.0, 10.0, 10_000), math.inf)


# ---------------------------------------------------------------- universe

def _weekdays(n, start=datetime(2023, 1, 2, 16)):
    out, ts = [], start
    while len(out) < n:
        if ts.weekday() < 5:
            out.append(ts)
        ts += timedelta(days=1)
    return out


def _flat(symbol, days, price, volume, overrides=None):
    """Bars at a constant price and volume; overrides: {index: (price, volume)}."""
    bars = []
    for i, ts in enumerate(days):
        p, v = (overrides or {}).get(i, (price, volume))
        bars.append(Bar(symbol, ts, p, p * 1.01, p * 0.99, p, v))
    return bars


class UniverseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.days = _weekdays(120)
        self.dates = [t.date() for t in self.days]

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, symbol, bars, raw=False):
        write_symbol((self.dir / "raw" if raw else self.dir) / f"{symbol}.csv", bars)

    def test_liquidity_stats_use_only_earlier_bars(self):
        bars = _flat("A", self.days[:30], 10.0, 1000, {25: (50.0, 9000)})
        stats = liquidity_stats(bars, window=3)
        self.assertNotIn(self.dates[0], stats)                          # nothing known before the first bar
        s = stats[self.dates[25]]                                       # the spike day itself: not seen yet
        self.assertEqual((s.median_dollar_volume, s.median_price, s.history_days), (10_000.0, 10.0, 25))
        self.assertEqual(s.last_bar, self.dates[24])
        s = liquidity_stats(bars, window=1)[self.dates[26]]             # the day after: seen
        self.assertEqual((s.median_dollar_volume, s.median_price), (450_000.0, 50.0))
        # a date after the last bar works too (tomorrow's universe)
        after = self.dates[29] + timedelta(days=1)
        self.assertEqual(liquidity_stats(bars, [after], window=3)[after].history_days, 30)

    def test_no_lookahead_on_a_liquidity_spike(self):
        spike = 80                                                      # volume jumps 100x from this day on
        self.put("STEADY", _flat("STEADY", self.days, 20.0, 200_000))
        self.put("SPIKE", _flat("SPIKE", self.days, 20.0, 1_000,
                                {i: (20.0, 500_000) for i in range(spike, 120)}))
        d = self.dates
        uni = build_universe(self.dir, window=1)
        self.assertIn("STEADY", uni[d[spike]])
        self.assertNotIn("SPIKE", uni[d[spike]])                        # not on the day of the spike
        self.assertIn("SPIKE", uni[d[spike + 1]])                       # the day after, at the earliest
        uni = build_universe(self.dir)                                  # default 20-day median
        self.assertNotIn("SPIKE", uni[d[spike]])
        self.assertNotIn("SPIKE", uni[d[spike + 9]])                    # 9 of the last 20 days liquid: median still low
        self.assertIn("SPIKE", uni[d[spike + 10]])                      # half of them: the median moves

    def test_changing_the_future_does_not_change_the_past(self):
        rng = random.Random(3)
        cut = 90
        for sym in ("A", "B", "C", "D"):
            bars = [Bar(sym, ts, p, p * 1.02, p * 0.98, p, v) for ts in self.days
                    for p, v in [(rng.uniform(3, 30), rng.uniform(20_000, 400_000))]]
            self.put(sym, bars)
        before = build_universe(self.dir, window=5, min_history=10, max_dollar_volume=1e8)
        for sym in ("A", "B", "C", "D"):                                # rewrite every bar from `cut` on
            bars = list(read_symbol(self.dir / f"{sym}.csv", sym))
            self.put(sym, bars[:cut] + _flat(sym, self.days[cut:], 500.0, 9_000_000))
        after = build_universe(self.dir, window=5, min_history=10, max_dollar_volume=1e8)
        for d in self.dates[:cut + 1]:                                  # date `cut` itself sees bars before it only
            self.assertEqual(before[d], after[d], d)
        self.assertNotEqual(before[self.dates[cut + 6]], after[self.dates[cut + 6]])

    def test_filters(self):
        self.put("OK", _flat("OK", self.days, 20.0, 200_000))                   # $4m a day
        self.put("PENNY", _flat("PENNY", self.days, 2.0, 5_000_000))            # liquid but under $5
        self.put("THIN", _flat("THIN", self.days, 20.0, 1_000))                 # $20k a day
        self.put("HUGE", _flat("HUGE", self.days, 100.0, 5_000_000))            # $500m a day
        self.put("NEW", _flat("NEW", self.days[70:], 20.0, 200_000))            # listed on day 70
        self.put("DEAD", _flat("DEAD", self.days[:80], 20.0, 200_000))          # stops trading after day 79
        self.put("SPY", _flat("SPY", self.days, 400.0, 1_000_000))              # benchmark: never a member
        d = self.dates
        uni = build_universe(self.dir)
        self.assertEqual(set(uni), set(d))
        self.assertEqual(uni[d[59]], set())                                     # nobody has 60 bars yet
        self.assertEqual(uni[d[60]], {"OK", "HUGE", "DEAD"})
        self.assertNotIn("NEW", uni[d[119]])                                    # only 49 bars by the end
        self.assertIn("NEW", build_universe(self.dir, min_history=30)[d[100]])
        self.assertNotIn("NEW", build_universe(self.dir, min_history=30)[d[99]])
        self.assertIn("DEAD", uni[d[80]])                                       # last bar was yesterday
        self.assertNotIn("DEAD", uni[d[90]])                                    # stale for more than a week
        self.assertEqual(build_universe(self.dir, max_dollar_volume=1e8)[d[70]], {"OK", "DEAD"})
        self.assertEqual(build_universe(self.dir, min_price=1, min_dollar_volume=0)[d[100]],
                         {"OK", "PENNY", "THIN", "HUGE"})
        self.assertIn("SPY", build_universe(self.dir, exclude=())[d[100]])

    def test_rank_band_and_frequency(self):
        for i, sym in enumerate(("R1", "R2", "R3", "R4", "R5")):                # R1 most liquid
            self.put(sym, _flat(sym, self.days, 20.0, 1_000_000 // (i + 1)))
        d = self.dates
        uni = build_universe(self.dir, rank_band=(2, 4))
        self.assertEqual(uni[d[100]], {"R2", "R3", "R4"})
        # the rank counts every name with enough history, including ones the price filter removes
        self.assertEqual(build_universe(self.dir, rank_band=(2, 4), min_dollar_volume=6e6)[d[100]], {"R2", "R3"})
        monthly = build_universe(self.dir, freq="M")
        self.assertEqual(sorted(monthly), rebalance_dates(d, "M"))
        self.assertEqual(len(monthly), 6)                                       # January to June 2023
        self.assertEqual(rebalance_dates(d, "W")[:2], [date(2023, 1, 2), date(2023, 1, 9)])
        tomorrow = d[-1] + timedelta(days=1)
        self.assertEqual(build_universe(self.dir, dates=[tomorrow])[tomorrow], {"R1", "R2", "R3", "R4", "R5"})
        self.assertEqual(sorted(build_universe(self.dir, start=d[100], end=d[104])), d[100:105])

    def test_as_traded_prices_are_used_when_recorded(self):
        # Adjusted for a later 10:1 split the stock looks like $3; it really traded at $30.
        self.put("SPLIT", _flat("SPLIT", self.days, 3.0, 2_000_000))
        self.assertEqual(build_universe(self.dir)[self.dates[100]], set())
        self.put("SPLIT", _flat("SPLIT", self.days, 30.0, 200_000), raw=True)
        self.assertEqual(build_universe(self.dir)[self.dates[100]], {"SPLIT"})

    def test_save_and_load(self):
        uni = {date(2024, 1, 2): {"A", "B.C"}, date(2024, 1, 3): {"A"}}
        for name in ("u.csv", "u.json", "u.csv.gz", "u.json.gz"):
            path = self.dir / "out" / name
            save_universe(uni, path)
            self.assertEqual(load_universe(path), uni, name)
        self.assertEqual((self.dir / "out" / "u.csv").read_text().splitlines()[:2], ["date,symbol", "2024-01-02,A"])

    def test_candidate_tickers(self):
        doc = {"fields": ["cik", "name", "ticker", "exchange"], "data": [
            [1, "Apple Inc.", "AAPL", "Nasdaq"],
            [2, "BERKSHIRE HATHAWAY INC", "BRK-B", "NYSE"],
            [3, "Alphabet Inc.", "GOOGL", "Nasdaq"], [3, "Alphabet Inc.", "GOOG", "Nasdaq"],
            [4, "Small Biotech, Inc.", "SMBT", "Nasdaq"], [4, "Small Biotech, Inc.", "SMBTW", "Nasdaq"],
            [5, "Shell Acquisition Corp. II", "SHAC", "Nasdaq"],
            [6, "Some Co", "SOME-WT", "NYSE"], [6, "Some Co", "SOME-U", "NYSE"], [6, "Some Co", "SOME-R", "NYSE"],
            [6, "Some Co", "SOME", "NYSE"],
            [7, "BANK OF AMERICA CORP /DE/", "BAC-PB", "NYSE"], [7, "BANK OF AMERICA CORP /DE/", "BAC", "NYSE"],
            [8, "SPDR S&P 500 ETF TRUST", "SPY", "NYSE"],
            [9, "NUVEEN MUNICIPAL INCOME FUND INC", "NMI", "NYSE"],
            [10, "Pink Sheet Co", "PINK", "OTC"], [11, "No Exchange Co", "NOEX", None],
            [12, "American Listed Co", "AMER", "NYSE American"],
            [13, "Blank Shell Ltd", "BLNKU", "Nasdaq"], [13, "Blank Shell Ltd", "BLNKR", "Nasdaq"],
            [14, "Liberty Thing", "LBTYA", "Nasdaq"], [14, "Liberty Thing", "LBTYK", "Nasdaq"],
            [15, "Northern Trust Corp", "NTRS", "Nasdaq"],
        ]}
        calls = []

        def http(method, url, headers=None, **kw):
            calls.append((url, headers))
            return doc

        got = candidate_tickers(http=http)
        self.assertEqual(got, ["AAPL", "BRK.B", "GOOGL", "GOOG", "SMBT", "SOME", "BAC", "AMER", "LBTYA", "LBTYK", "NTRS"])
        self.assertIn("sec.gov", calls[0][0])
        self.assertEqual(calls[0][1]["User-Agent"], "mtc-research admin@example.org")

    def test_spread_sample_is_even_and_repeatable(self):
        tickers = [f"T{i}" for i in range(100)]
        self.assertEqual(spread_sample(tickers, 4), ["T0", "T25", "T50", "T75"])
        self.assertEqual(spread_sample(tickers, 4), spread_sample(tickers, 4))
        self.assertEqual(spread_sample(tickers, 500), tickers)
        self.assertEqual(spread_sample(tickers, 0), [])


class CommandsTest(unittest.TestCase):
    def test_commands_register_and_run(self):
        from mtc.commands import prices

        parser = argparse.ArgumentParser()
        prices.register(parser.add_subparsers(dest="cmd"), Path("/nonexistent-root"))
        a = parser.parse_args(["prices-record", "--symbols", "A,B"])
        self.assertEqual(Path(a.data), Path("/nonexistent-root/data/research/prices"))
        self.assertEqual((a.start, a.workers), ("2010-01-01", 4))
        with tempfile.TemporaryDirectory() as tmp:
            days = _weekdays(100)
            write_symbol(Path(tmp) / "AAA.csv", _flat("AAA", days, 20.0, 200_000))
            out = Path(tmp) / "out" / "universe.csv"
            a = parser.parse_args(["universe-build", "--data", tmp, "--out", str(out), "--rank-hi", "10"])
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                a.fn(a)
            uni = load_universe(out)
            self.assertEqual(uni[days[-1].date()], {"AAA"})
            self.assertNotIn(days[10].date(), uni)
            a = parser.parse_args(["spread", "aaa", "--data", tmp])
            with contextlib.redirect_stdout(printed):
                a.fn(a)
            self.assertIn("100 dates", printed.getvalue())
            self.assertIn("AAA: estimated half spread", printed.getvalue())


if __name__ == "__main__":
    unittest.main()
