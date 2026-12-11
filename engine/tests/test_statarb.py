import tempfile
import unittest
from pathlib import Path

try:
    import numpy as np
    from mtc.research import factors as F
    from mtc.research import statarb as SA
except ImportError:                                   # numpy is an optional research extra
    np = None


def panel(T=520, N=60, seed=0, b=0.8, resid_sd=0.01):
    """Two common factors plus a residual per stock. With b < 1 the residual is a fast-reverting
    AR(1) in the log price (so its deviations are tradeable); with b = 1 it is a random walk."""
    rng = np.random.default_rng(seed)
    f = rng.normal(0, 0.01, size=(T, 2))
    B = np.column_stack([rng.uniform(0.6, 1.4, N), rng.normal(0, 0.7, N)])
    x = np.zeros((T, N))
    e = rng.normal(0, resid_sd, size=(T, N))
    for t in range(1, T):
        x[t] = b * x[t - 1] + e[t]
    logp = np.log(50) + np.cumsum(f @ B.T, axis=0) + x
    C = np.exp(logp)
    O = np.empty_like(C)
    O[0] = C[0]
    O[1:] = C[:-1] * (1 + rng.normal(0, 0.0005, size=(T - 1, N)))      # opens near the prior close
    H, L = np.maximum(O, C) * 1.002, np.minimum(O, C) * 0.998
    dates = np.arange(np.datetime64("2015-01-02"), np.datetime64("2015-01-02") + T)
    return F.Panel(dates, [f"S{j}" for j in range(N)], O, H, L, C, np.full((T, N), 1e6))


PRM = SA.Params(window=120, fit=60, max_factors=5, warmup=20) if np is not None else None


@unittest.skipIf(np is None, "numpy not installed")
class StatArbTest(unittest.TestCase):
    def test_planted_reversion_is_found_and_random_walk_is_not(self):
        p = panel(b=0.8)
        member = np.ones(p.C.shape, bool)
        zero = np.zeros(p.C.shape)
        res = SA.run(p, member, start=str(p.dates[200]), prm=PRM, costs=zero)
        self.assertGreater(res.stats["gross"]["nw_t"], 4)
        self.assertGreater(res.stats["avg_long"], 1)
        self.assertGreater(res.stats["long_excess_net"]["ann_return"], 0)
        rw = SA.run(panel(b=1.0, seed=5), member, start=str(p.dates[200]), prm=PRM, costs=zero)
        self.assertLess(abs(rw.stats["gross"]["nw_t"]), 3)

    def test_costs_and_borrow_reduce_the_return(self):
        p = panel(b=0.8)
        member = np.ones(p.C.shape, bool)
        free = SA.run(p, member, start=str(p.dates[200]), prm=PRM, costs=np.zeros(p.C.shape))
        paid = SA.run(p, member, start=str(p.dates[200]), prm=PRM, costs=np.full(p.C.shape, 10.0))
        self.assertTrue(np.allclose(free.gross, paid.gross))
        self.assertTrue(np.allclose(paid.gross - paid.net, paid.cost + paid.borrow))
        self.assertTrue(np.allclose(paid.cost, paid.traded * 2 * 10 / 1e4))
        self.assertGreater(paid.borrow.max(), 0)
        self.assertLessEqual(paid.borrow.max(), 0.01 / 252 * 1.0001 * 1.2)   # about $1 short, drifted

    def test_no_lookahead(self):
        """Changing prices after day t must not change anything reported through the bar that
        opens on t+1 and closes its return at the open of t+2."""
        p = panel(b=0.8)
        member = np.ones(p.C.shape, bool)
        zero = np.zeros(p.C.shape)
        a = SA.run(p, member, start=str(p.dates[200]), prm=PRM, costs=zero)
        cut = 400
        q = panel(b=0.8)
        rng = np.random.default_rng(99)
        bump = 1 + rng.normal(0, 0.05, size=q.C[cut + 1:].shape)
        for arr in (q.O, q.H, q.L, q.C):
            arr[cut + 1:] *= bump
        b = SA.run(q, member, start=str(p.dates[200]), prm=PRM, costs=zero)
        # the return dated d spans open d -> open d+1, so rows dated up to cut-1 only use prices <= cut
        keep = a.dates <= p.dates[cut - 1]
        self.assertGreater(keep.sum(), 100)
        self.assertTrue(np.allclose(a.gross[keep], b.gross[keep]))
        self.assertTrue(np.array_equal(a.n_long[a.dates <= p.dates[cut]], b.n_long[b.dates <= p.dates[cut]]))
        self.assertFalse(np.allclose(a.gross[~keep], b.gross[~keep]))

    def test_weights_are_dollar_and_factor_neutral(self):
        rng = np.random.default_rng(1)
        state = rng.choice([-1, 0, 0, 1], size=200).astype(np.int8)
        betas = rng.normal(size=(200, 4))
        w = SA.neutral_weights(state, betas)
        self.assertAlmostEqual(w.sum(), 0.0, places=10)
        self.assertTrue(np.allclose(betas.T @ w, 0.0, atol=1e-10))
        self.assertAlmostEqual(np.abs(w).sum(), 2.0, places=10)
        self.assertGreater(np.corrcoef(w, state)[0, 1], 0.9)       # still mostly the signal
        self.assertFalse(SA.neutral_weights(np.zeros(10, np.int8), rng.normal(size=(10, 2))).any())

    def test_state_machine(self):
        prm = SA.Params()
        fast, slow = 20.0, 2.0
        sig = {"s": np.array([-1.3, -1.3, -0.4, -0.6, 1.3, 0.7, 0.8, 1.3, np.nan]),
               "kappa": np.array([fast, slow, fast, fast, fast, fast, fast, fast, fast]),
               "valid": np.array([True] * 8 + [False])}
        prev = np.array([0, 0, 1, 1, 0, -1, -1, 1, 1], np.int8)
        st = SA.step_state(prev, sig, prm)
        #   open long, too slow to open, close long, keep long, open short, close short, keep short,
        #   long closes and re-opens short the same day, invalid fit closes
        self.assertEqual(st.tolist(), [1, 0, 0, 1, -1, 0, -1, -1, 0])

    def test_universe_forward_fill(self):
        p = panel(T=30, N=3)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "u.csv"
            f.write_text(f"date,symbol\n{p.dates[5]},S0\n{p.dates[5]},S1\n{p.dates[12]},S1\n{p.dates[12]},SPY\n")
            m = SA.universe_daily(p, f)
        self.assertFalse(m[:5].any())
        self.assertEqual(m[5].tolist(), [True, True, False])
        self.assertEqual(m[11].tolist(), [True, True, False])       # weekly file: carried forward
        self.assertEqual(m[12].tolist(), [False, True, False])
        self.assertEqual(m[29].tolist(), [False, True, False])

    def test_run_length_and_estimation_set(self):
        ok = np.array([[1, 1], [1, 0], [1, 1], [1, 1]], bool)
        self.assertEqual(SA.run_length(ok).tolist(), [[1, 1], [2, 0], [3, 1], [4, 2]])
        p = panel(T=200, N=10)
        p.C[150, 3] = np.nan
        ret = SA.close_returns(p)
        runs = SA.run_length(np.isfinite(p.C))
        idx, Rw = SA.estimation_set(199, np.ones(p.C.shape, bool), runs, ret, window=120)
        self.assertNotIn(3, idx.tolist())                           # a gap inside the window
        self.assertEqual(Rw.shape, (120, 9))


if __name__ == "__main__":
    unittest.main()
