import unittest
from datetime import datetime

try:
    import numpy as np
    from mtc.research import factors as F
    from mtc.research import hedging as H
    from mtc.research.events import Event
except ImportError:                                   # numpy is an optional research extra
    np = None


def market(T=700, N=80, seed=0):
    """Stocks = beta x market + sector + noise; SPY, IWM and two 'sector ETFs' as extra columns."""
    rng = np.random.default_rng(seed)
    mkt = rng.normal(0.0003, 0.01, T)
    sec = rng.normal(0, 0.006, size=(T, 2))
    beta = rng.uniform(0.7, 1.3, N)
    which = rng.integers(0, 2, N)
    r = np.outer(mkt, beta) + sec[:, which] + rng.normal(0, 0.012, size=(T, N))
    etf = np.column_stack([mkt, mkt + rng.normal(0, 0.002, T), mkt + sec[:, 0], mkt + sec[:, 1]])
    r = np.column_stack([r, etf])
    r[0] = 0
    C = 50 * np.cumprod(1 + r, axis=0)
    O = np.vstack([C[:1], C[:-1]])                    # open = prior close
    Hi, Lo = np.maximum(O, C) * 1.001, np.minimum(O, C) * 0.999
    dates = np.arange(np.datetime64("2015-01-01"), np.datetime64("2015-01-01") + T)
    syms = [f"S{j:02d}" for j in range(N)] + ["SPY", "IWM", "XLB", "XLE"]
    return F.Panel(dates, syms, O, Hi, Lo, C, np.full(C.shape, 1e6)), which


@unittest.skipIf(np is None, "numpy not installed")
class PeadBookTest(unittest.TestCase):
    def setUp(self):
        T, N = 40, 3
        C = np.tile(np.arange(100.0, 100.0 + T)[:, None], (1, N))
        O = C - 0.5
        self.p = F.Panel(np.arange(np.datetime64("2020-01-01"), np.datetime64("2020-01-01") + T),
                         ["A", "B", "C"], O, C + 1, O - 1, C, np.full((T, N), 1e6))
        self.member = np.ones((T, N), bool)
        self.costs = np.full((T, N), 10.0)

    def ev(self, sym, day, hh, value):
        return Event(sym, datetime(2020, 1, day, hh, 0), value)

    def test_entry_timing_hold_and_costs(self):
        # two earlier events set the breakpoints (min_history=2); the third is the top one
        evs = [self.ev("B", 2, 8, 0.0), self.ev("C", 3, 8, 1.0), self.ev("A", 6, 17, 5.0)]
        book = H.pead_book(self.p, evs, self.member, self.costs, hold=5, min_history=2)
        n = book["n"]
        # available 17:00 on Jan 6 -> enters at the open of Jan 7 (row 6), held rows 6..10
        self.assertEqual(np.flatnonzero(n).tolist(), [6, 7, 8, 9, 10])
        self.assertAlmostEqual(book["gross"][6], 106 / 105.5 - 1)        # open to close on the entry day
        self.assertAlmostEqual(book["gross"][7], 107 / 106 - 1)          # close to close afterwards
        self.assertAlmostEqual(book["cost"][6], 10 / 1e4)
        self.assertAlmostEqual(book["cost"][10], 10 / 1e4)
        self.assertEqual(book["cost"][8], 0.0)
        self.assertAlmostEqual(book["net"][6], book["gross"][6] - 10 / 1e4)
        self.assertEqual(book["counts"]["positions"], 1)

    def test_premarket_enters_same_day_and_universe_filter(self):
        evs = [self.ev("B", 2, 8, 0.0), self.ev("C", 3, 8, 1.0), self.ev("A", 6, 8, 5.0)]
        book = H.pead_book(self.p, evs, self.member, self.costs, hold=5, min_history=2)
        self.assertEqual(int(np.flatnonzero(book["n"])[0]), 5)           # 08:00 on Jan 6 -> that day's open
        member = self.member.copy()
        member[5, 0] = False
        book = H.pead_book(self.p, evs, member, self.costs, hold=5, min_history=2)
        self.assertEqual(book["counts"]["not_in_universe"], 1)
        self.assertEqual(book["n"].sum(), 0)

    def test_overlapping_events_extend_not_double(self):
        evs = [self.ev("B", 2, 8, 0.0), self.ev("C", 3, 8, 1.0), self.ev("A", 6, 8, 5.0), self.ev("A", 8, 8, 6.0)]
        book = H.pead_book(self.p, evs, self.member, self.costs, hold=5, min_history=2)
        self.assertEqual(book["n"].max(), 1)
        self.assertEqual(np.flatnonzero(book["n"]).tolist(), list(range(5, 12)))
        self.assertEqual(book["counts"]["positions"], 1)

    def test_low_surprise_is_not_bought(self):
        evs = [self.ev("B", 2, 8, 0.0), self.ev("C", 3, 8, 1.0), self.ev("A", 6, 8, -5.0)]
        book = H.pead_book(self.p, evs, self.member, self.costs, hold=5, min_history=2)
        self.assertEqual(book["n"].sum(), 0)


@unittest.skipIf(np is None, "numpy not installed")
class HedgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p, which = market()
        p = cls.p
        cls.member = np.ones(p.C.shape, bool)
        cls.member[:, -4:] = False
        cls.costs = np.full(p.C.shape, 5.0)
        ret = H.close_returns(p)
        book = np.flatnonzero(which == 0)[:25]                           # a sector-tilted long book
        cls.rp = np.nan_to_num(ret[:, book].mean(axis=1))
        cls.names, cls.E, cls.Ecost = H.etf_panel(p, None)
        cls.res = H.compare(p, cls.rp, cls.member, cls.costs, cls.names, cls.E, cls.Ecost,
                            start=str(p.dates[300]), n_trials=27, window=252)

    def test_instruments_found(self):
        self.assertEqual(self.names, ["SPY", "IWM", "XLB", "XLE"])

    def test_every_hedge_cuts_volatility(self):
        vol = {r["variant"]: r["ann_vol"] for r in self.res["rows"]}
        for name in ("IWM beta", "PCA factors", "Ledoit-Wolf min-variance ETFs", "Kalman beta IWM"):
            self.assertLess(vol[name], 0.75 * vol["unhedged"], name)
        # the book is one sector: instruments that see the sector hedge better than the index alone
        self.assertLess(vol["Ledoit-Wolf min-variance ETFs"], 0.8 * vol["IWM beta"])
        self.assertLess(vol["PCA factors"], 0.9 * vol["IWM beta"])

    def test_betas_are_about_one_and_metrics_present(self):
        rows = {r["variant"]: r for r in self.res["rows"]}
        self.assertAlmostEqual(rows["IWM beta"]["avg_beta"], 1.0, delta=0.15)
        self.assertAlmostEqual(rows["Kalman beta IWM"]["avg_beta"], 1.0, delta=0.15)
        self.assertLess(abs(rows["IWM beta"]["corr_iwm"]), 0.2)
        for r in self.res["rows"]:
            for k in ("ann_return", "ann_vol", "sharpe", "max_dd", "psr", "dsr"):
                self.assertTrue(np.isfinite(r[k]))
            self.assertLessEqual(r["dsr"], r["psr"] + 1e-12)            # deflation never raises it
        self.assertEqual(rows["unhedged"]["hedge_cost"], 0.0)
        self.assertGreater(rows["PCA factors"]["hedge_cost"], 0.0)

    def test_no_lookahead(self):
        p, _ = market()
        cut = 500
        rng = np.random.default_rng(7)
        bump = 1 + rng.normal(0, 0.03, size=p.C[cut + 1:].shape)
        for arr in (p.O, p.H, p.L, p.C):
            arr[cut + 1:] *= bump
        rp = self.rp.copy()
        rp[cut + 1:] += rng.normal(0, 0.01, len(rp) - cut - 1)
        names, E, Ecost = H.etf_panel(p, None)
        res = H.compare(p, rp, self.member, self.costs, names, E, Ecost, start=str(p.dates[300]), window=252)
        n = cut - 300 + 1                                                # days up to and including `cut`
        for name, s in self.res["series"].items():
            self.assertTrue(np.allclose(s[:n], res["series"][name][:n]), name)
            self.assertFalse(np.allclose(s[n:], res["series"][name][n:]), name)

    def test_late_listed_etf_gets_zero_weight_until_it_has_a_window(self):
        E = self.E.copy()
        E[:400, 3] = np.nan                                              # "XLE" lists on day 400
        Hw, D = H.hedge_lw(self.rp, E, 300, 700, 252)
        self.assertTrue((Hw[: 400 + 252 - 300, 3] == 0).all())
        self.assertTrue((Hw[400 + 252 - 300:, 3] != 0).all())
        self.assertTrue(((D >= 0) & (D <= 1)).all())


if __name__ == "__main__":
    unittest.main()
