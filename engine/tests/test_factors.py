import unittest

try:
    import numpy as np
    from mtc.research import factors as F
except ImportError:                                   # numpy is an optional research extra
    np = None


def panel(T=600, N=150, seed=0, edge=0.0):
    """Random-walk prices. With edge > 0, the day after a public 'signal' is known (at the close),
    the stock's open-to-close return leans in the signal's direction."""
    rng = np.random.default_rng(seed)
    sig = rng.normal(size=(T, N))
    r = rng.normal(0, 0.02, size=(T, N))
    gap = rng.normal(0, 0.005, size=(T, N))
    C = np.empty((T, N)); O = np.empty((T, N))
    C[0] = O[0] = 50
    for t in range(1, T):
        O[t] = C[t - 1] * (1 + gap[t])
        C[t] = O[t] * (1 + r[t] + edge * sig[t - 1])
    H, L = np.maximum(O, C) * 1.005, np.minimum(O, C) * 0.995
    V = np.full((T, N), 1e5)
    dates = np.arange(np.datetime64("2015-01-02"), np.datetime64("2015-01-02") + T)
    return F.Panel(dates, [f"S{j}" for j in range(N)], O, H, L, C, V), sig


@unittest.skipIf(np is None, "numpy not installed")
class FactorTest(unittest.TestCase):
    def test_detects_real_edge(self):
        p, sig = panel(edge=0.004)
        mask = F.universe_mask(p, min_price=1, min_dv=0, min_history=5)
        r = F.factor_test(p, sig, mask, hold=1, cost=0.0)
        self.assertGreater(r.stats["gross"]["t"], 5)
        q = r.stats["quantile_ann"]
        self.assertTrue(all(a < b for a, b in zip(q, q[1:])))   # monotone in the signal

    def test_no_edge_no_result(self):
        p, sig = panel(edge=0.0, seed=3)
        mask = F.universe_mask(p, min_price=1, min_dv=0, min_history=5)
        r = F.factor_test(p, sig, mask, hold=1, cost=0.0)
        self.assertLess(abs(r.stats["gross"]["t"]), 3)

    def test_signal_known_too_late_is_not_captured(self):
        # sig[t] moves the price during day t+1. A score that only learns sig[t] at the close of
        # t+1 enters at the open of t+2, after the move, and must find nothing.
        p, sig = panel(edge=0.004)
        mask = F.universe_mask(p, min_price=1, min_dv=0, min_history=5)
        late = F.shift(sig, 1)
        r = F.factor_test(p, late, mask, hold=1, cost=0.0)
        self.assertLess(abs(r.stats["gross"]["t"]), 3)

    def test_costs_reduce_returns(self):
        p, sig = panel(edge=0.004)
        mask = F.universe_mask(p, min_price=1, min_dv=0, min_history=5)
        a = F.factor_test(p, sig, mask, hold=1, cost=0.0)
        b = F.factor_test(p, sig, mask, hold=1, cost=50.0)
        self.assertLess(b.stats["net"]["ann_ret"], a.stats["net"]["ann_ret"])
        self.assertGreater(a.stats["turnover"], 0.5)

    def test_buffer_cuts_turnover_keeps_edge(self):
        p, sig = panel(edge=0.004)
        # make the signal persistent so buffering has something to keep
        sm = F.rolling(sig, 5, "mean", 1)
        mask = F.universe_mask(p, min_price=1, min_dv=0, min_history=5)
        a = F.factor_test(p, sm, mask, hold=1, cost=10.0)
        b = F.factor_test(p, sm, mask, hold=1, cost=10.0, buffer=1)
        self.assertLess(b.stats["turnover"], a.stats["turnover"] * 0.8)
        self.assertGreater(b.stats["gross"]["t"], 3)
        z = F.factor_test(p, sm, mask, hold=1, cost=10.0, buffer=0)
        self.assertAlmostEqual(z.stats["net"]["ann_ret"], a.stats["net"]["ann_ret"])

    def test_universe_uses_yesterday(self):
        p, _ = panel(T=100, N=30)
        p.V[:, 0] = 1.0                      # illiquid ...
        p.V[60:, 0] = 1e9                     # ... until day 60
        m = F.universe_mask(p, min_price=1, min_dv=1e6, min_history=5)
        self.assertFalse(m[50, 0])
        # rolling median over 20 days lagged a day: liquid only once the median flips (day 70+)
        self.assertFalse(m[60, 0])
        self.assertTrue(m[75, 0])

    def test_factors_are_causal(self):
        p, _ = panel(T=400, N=40, seed=5)
        base = {k: f(p) for k, f in F.FACTORS.items()}
        p2 = F.Panel(p.dates, p.symbols, p.O.copy(), p.H.copy(), p.L.copy(), p.C.copy(), p.V.copy())
        for a in (p2.O, p2.H, p2.L, p2.C, p2.V):
            a[300:] *= 3                      # change the future
        for k, f in F.FACTORS.items():
            np.testing.assert_allclose(f(p2)[:300], base[k][:300], err_msg=k, equal_nan=True)

    def test_spread_estimator_scales(self):
        p, _ = panel(T=200, N=10)
        tight = F.half_spread_bps(p)
        p.H *= 1.02; p.L *= 0.98
        wide = F.half_spread_bps(p)
        self.assertGreater(np.nanmean(wide), np.nanmean(tight))


if __name__ == "__main__":
    unittest.main()
