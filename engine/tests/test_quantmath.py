import math
import unittest

try:
    import numpy as np
    from mtc.research import quantmath as Q
except ImportError:                                   # numpy is an optional research extra
    np = None


@unittest.skipIf(np is None, "numpy not installed")
class LedoitWolfTest(unittest.TestCase):
    def _data(self, seed, T=60, N=40):
        rng = np.random.default_rng(seed)
        # one-factor truth: correlations around 0.3, different volatilities
        beta = rng.uniform(0.5, 1.5, N)
        vol = rng.uniform(0.01, 0.03, N)
        true = np.outer(beta, beta) * 0.3 * np.outer(vol, vol) / np.outer(beta, beta).mean()
        true[np.diag_indices(N)] = vol ** 2
        L = np.linalg.cholesky(true)
        return true, (rng.normal(size=(T, N)) @ L.T)

    def test_intensity_in_unit_interval_and_psd(self):
        for target in ("constant_correlation", "identity"):
            true, X = self._data(1)
            cov, delta = Q.ledoit_wolf(X, target)
            self.assertGreater(delta, 0.0)
            self.assertLessEqual(delta, 1.0)
            self.assertTrue(np.allclose(cov, cov.T))
            self.assertGreater(np.linalg.eigvalsh(cov).min(), 0)

    def test_improves_out_of_sample_loss(self):
        # constant-correlation target on a one-factor truth (what stock returns look like)
        better = 0
        for seed in range(20):
            true, X = self._data(seed)
            S = np.cov(X.T, bias=True)
            cov, _ = Q.ledoit_wolf(X, "constant_correlation")
            better += ((cov - true) ** 2).sum() < ((S - true) ** 2).sum()
        self.assertGreaterEqual(better, 19)

    def test_identity_target_improves_loss(self):
        # scaled-identity target on a near-diagonal truth: wins every time. On a strong one-factor
        # truth it is the wrong target and only wins on average, which is the second check.
        rng = np.random.default_rng(0)
        vol = rng.uniform(0.8, 1.2, 40)
        for _ in range(20):
            X = rng.normal(size=(60, 40)) * vol
            S = np.cov(X.T, bias=True)
            cov, _ = Q.ledoit_wolf(X, "identity")
            self.assertLess(((cov - np.diag(vol ** 2)) ** 2).sum(), ((S - np.diag(vol ** 2)) ** 2).sum())
        true, _ = self._data(1)
        L = np.linalg.cholesky(true)
        num = den = 0.0
        for _ in range(100):
            X = rng.normal(size=(60, 40)) @ L.T
            num += ((Q.ledoit_wolf(X, "identity")[0] - true) ** 2).sum()
            den += ((np.cov(X.T, bias=True) - true) ** 2).sum()
        self.assertLess(num, den)

    def test_works_when_n_exceeds_t(self):
        rng = np.random.default_rng(0)
        X = rng.normal(size=(30, 80))
        cov, delta = Q.ledoit_wolf(X, "identity")
        self.assertGreater(np.linalg.eigvalsh(cov).min(), 0)     # the sample matrix is singular here
        self.assertGreater(delta, 0.5)                           # truth is the identity: shrink hard

    def test_intensity_falls_with_sample_size(self):
        rng = np.random.default_rng(3)
        A = rng.normal(size=(20, 20))
        L = np.linalg.cholesky(A @ A.T + np.eye(20))
        small = Q.ledoit_wolf(rng.normal(size=(50, 20)) @ L.T)[1]
        large = Q.ledoit_wolf(rng.normal(size=(5000, 20)) @ L.T)[1]
        self.assertLess(large, small)

    def test_min_variance_hedge_is_minus_regression(self):
        rng = np.random.default_rng(5)
        f = rng.normal(size=(4000, 2))
        y = 0.8 * f[:, 0] - 0.3 * f[:, 1] + 0.1 * rng.normal(size=4000)
        h = Q.min_variance_hedge(np.cov(np.column_stack([y, f]).T))
        self.assertAlmostEqual(h[0], -0.8, delta=0.02)
        self.assertAlmostEqual(h[1], 0.3, delta=0.02)


@unittest.skipIf(np is None, "numpy not installed")
class MarchenkoPasturTest(unittest.TestCase):
    def test_edge_formula(self):
        lo, hi = Q.mp_edge(10 / 252)                  # Wikipedia's example: 10 stocks, 252 days
        self.assertAlmostEqual(hi, (1 + math.sqrt(10 / 252)) ** 2)
        self.assertAlmostEqual(lo, (1 - math.sqrt(10 / 252)) ** 2)
        self.assertAlmostEqual(hi, 1.438, places=3)

    def test_pure_noise_has_nothing_above_the_edge(self):
        above = []
        for seed in range(10):
            X = np.random.default_rng(seed).normal(size=(500, 100))
            _, info = Q.mp_denoise(np.corrcoef(X.T), 500 / 100)
            above.append(info["k"])
            self.assertAlmostEqual(info["sigma2"], 1.0, delta=0.05)
        self.assertLessEqual(sum(above), 3)            # Tracy-Widom tail: an occasional 1

    def test_recovers_planted_factor(self):
        rng = np.random.default_rng(7)
        T, N = 500, 100
        f = rng.normal(size=T)
        load = rng.uniform(0.3, 0.7, N)
        X = np.outer(f, load) + rng.normal(size=(T, N))
        C = np.corrcoef(X.T)
        D, info = Q.mp_denoise(C, T / N)
        self.assertEqual(info["k"], 1)
        self.assertLess(info["sigma2"], 1.0)           # the factor took part of the trace
        self.assertTrue(np.allclose(np.diag(D), 1.0))
        self.assertGreater(np.linalg.eigvalsh(D).min(), 0)
        true = np.outer(load, load) / np.sqrt(np.outer(load ** 2 + 1, load ** 2 + 1))
        np.fill_diagonal(true, 1.0)
        self.assertLess(((D - true) ** 2).sum(), ((C - true) ** 2).sum())   # closer to the truth

    def test_factor_count_when_n_exceeds_t(self):
        rng = np.random.default_rng(11)
        T, N = 252, 800
        F = rng.normal(size=(T, 3))
        # every stock has the same share of factor variance, so the noise bulk has one sigma^2
        B = rng.choice([-1.0, 1.0], size=(N, 3)) * np.array([0.8, 0.6, 0.4])
        R = F @ B.T + rng.normal(size=(T, N))
        pc = Q.pca_factors(R)
        self.assertEqual(pc["k"], 3)
        noise = Q.pca_factors(rng.normal(size=(T, N)))
        self.assertLessEqual(noise["k"], 1)
        # Gram-matrix route gives the same eigenvalues and unit eigenvectors as the N x N route
        lam = np.linalg.eigvalsh(np.corrcoef(R.T))[::-1]
        self.assertTrue(np.allclose(lam[:5], pc["eigvals"][:5]))
        self.assertTrue(np.allclose(np.linalg.norm(pc["vectors"], axis=0), 1.0))


@unittest.skipIf(np is None, "numpy not installed")
class PCATest(unittest.TestCase):
    def test_residuals_are_orthogonal_to_factors(self):
        rng = np.random.default_rng(2)
        T, N = 300, 60
        F = rng.normal(size=(T, 2)) * 0.01
        B = rng.uniform(0.5, 1.5, size=(N, 2))
        R = F @ B.T + rng.normal(size=(T, N)) * 0.005
        out = Q.pca_residuals(R, k=2)
        self.assertEqual(out["resid"].shape, (T, N))
        self.assertTrue(np.allclose(out["resid"].sum(axis=0), 0, atol=1e-10))
        self.assertTrue(np.allclose(out["F"].T @ out["resid"], 0, atol=1e-10))
        # the two eigenportfolios span the planted factors: residual variance ~ idiosyncratic
        self.assertLess(out["resid"].std(), 0.0055)
        self.assertGreater(out["resid"].std(), 0.0040)
        # eigenportfolio returns are uncorrelated in the estimation window
        self.assertAlmostEqual(np.corrcoef(out["F"].T)[0, 1], 0.0, delta=1e-8)

    def test_fit_rows_uses_the_last_rows(self):
        R = np.random.default_rng(4).normal(size=(252, 30)) * 0.01
        out = Q.pca_residuals(R, k=3, fit_rows=60)
        self.assertEqual(out["resid"].shape, (60, 30))
        self.assertEqual(out["betas"].shape, (30, 3))


@unittest.skipIf(np is None, "numpy not installed")
class OUTest(unittest.TestCase):
    def _simulate(self, kappa, m, sigma, n, dt, seed):
        rng = np.random.default_rng(seed)
        b = math.exp(-kappa * dt)
        sd = sigma * math.sqrt((1 - b * b) / (2 * kappa))
        x = np.empty(n)
        x[0] = m
        for i in range(1, n):
            x[i] = m + b * (x[i - 1] - m) + sd * rng.normal()
        return x

    def test_recovers_parameters(self):
        kappa, m, sigma, dt = 20.0, 0.5, 0.3, 1 / 252
        x = self._simulate(kappa, m, sigma, 50_000, dt, 1)
        fit = Q.ou_fit(x, dt)
        self.assertTrue(fit["ok"])
        self.assertAlmostEqual(fit["kappa"], kappa, delta=2.0)
        self.assertAlmostEqual(fit["m"], m, delta=0.01)
        self.assertAlmostEqual(fit["sigma"], sigma, delta=0.01)
        self.assertAlmostEqual(fit["sigma_eq"], sigma / math.sqrt(2 * kappa), delta=0.002)
        self.assertAlmostEqual(fit["half_life"], math.log(2) / kappa, delta=0.004)
        self.assertAlmostEqual(fit["half_life_steps"], fit["half_life"] / dt, places=6)
        self.assertAlmostEqual(fit["s_score"], (x[-1] - fit["m"]) / fit["sigma_eq"], places=9)

    def test_columns_match_single_series(self):
        xs = np.column_stack([self._simulate(30, 0, 0.2, 400, 1 / 252, s) for s in range(4)])
        both = Q.ou_fit(xs)
        for j in range(4):
            one = Q.ou_fit(xs[:, j])
            self.assertAlmostEqual(one["kappa"], both["kappa"][j], places=9)
            self.assertAlmostEqual(one["s_score"], both["s_score"][j], places=9)

    def test_random_walk_reverts_slowly_and_trend_is_rejected(self):
        rng = np.random.default_rng(0)
        slow = Q.ou_fit(np.cumsum(rng.normal(size=20_000)))
        self.assertLess(slow["kappa"], 252 / 30)       # fails the Avellaneda-Lee speed filter
        trend = Q.ou_fit(np.exp(np.arange(200) * 0.05))
        self.assertFalse(trend["ok"])                  # b > 1: not mean-reverting
        self.assertTrue(math.isnan(trend["s_score"]))


@unittest.skipIf(np is None, "numpy not installed")
class KalmanTest(unittest.TestCase):
    def test_tracks_step_change(self):
        rng = np.random.default_rng(3)
        n = 1500
        x = rng.normal(0, 0.012, n)
        beta = np.where(np.arange(n) < 750, 0.5, 1.5)
        y = beta * x + rng.normal(0, 0.004, n)
        out = Q.kalman_beta(y, x, q=0.2 ** 2 / 252, r=0.004 ** 2, beta0=0.0, p0=1.0)
        self.assertAlmostEqual(out["filt"][700:750].mean(), 0.5, delta=0.1)
        self.assertAlmostEqual(out["filt"][1400:].mean(), 1.5, delta=0.1)
        self.assertGreater(out["filt"][850], 1.2)      # most of the step within 100 observations
        # the predicted beta uses data through t-1 only
        self.assertEqual(out["pred"][0], 0.0)
        self.assertTrue(np.allclose(out["pred"][1:], out["filt"][:-1]))
        self.assertTrue(np.all(out["P"] > 0))

    def test_constant_beta_converges_to_ols(self):
        rng = np.random.default_rng(8)
        x = rng.normal(size=3000)
        y = 0.9 * x + rng.normal(size=3000)
        out = Q.kalman_beta(y, x, q=0.0, r=1.0, beta0=0.0, p0=1e6)
        ols = float(x @ y / (x @ x))
        self.assertAlmostEqual(out["filt"][-1], ols, places=4)   # q = 0 is recursive least squares

    def test_missing_observation_skips_update(self):
        x = np.array([1.0, np.nan, 1.0])
        y = np.array([1.0, 1.0, 1.0])
        out = Q.kalman_beta(y, x, q=0.01, r=1.0)
        self.assertEqual(out["filt"][1], out["filt"][0])
        self.assertGreater(out["P"][1], out["P"][0])


@unittest.skipIf(np is None, "numpy not installed")
class HurstTest(unittest.TestCase):
    def test_random_walk_is_half(self):
        rs, vr = [], []
        for seed in range(8):
            x = np.cumsum(np.random.default_rng(seed).normal(size=8192))
            rs.append(Q.hurst(x, "rs"))
            vr.append(Q.hurst(x, "vr"))
        self.assertAlmostEqual(float(np.mean(rs)), 0.5, delta=0.04)
        self.assertAlmostEqual(float(np.mean(vr)), 0.5, delta=0.04)

    def test_mean_reverting_below_and_trending_above(self):
        rng = np.random.default_rng(1)
        e = rng.normal(size=8192)
        ou = np.empty(8192)
        ou[0] = 0
        for i in range(1, 8192):
            ou[i] = 0.9 * ou[i - 1] + e[i]
        self.assertLess(Q.hurst(ou, "vr"), 0.3)
        self.assertLess(Q.hurst(ou, "rs"), 0.45)
        d = np.empty(8192)                             # positively autocorrelated increments
        d[0] = e[0]
        for i in range(1, 8192):
            d[i] = 0.6 * d[i - 1] + e[i]
        self.assertGreater(Q.hurst(np.cumsum(d), "vr"), 0.55)
        self.assertGreater(Q.hurst(np.cumsum(d), "rs"), 0.55)


@unittest.skipIf(np is None, "numpy not installed")
class EngleGrangerTest(unittest.TestCase):
    def test_rejects_for_cointegrated_pairs(self):
        hits = 0
        for seed in range(20):
            rng = np.random.default_rng(seed)
            x = np.cumsum(rng.normal(size=500))
            u = np.empty(500)
            u[0] = 0
            e = rng.normal(size=500)
            for i in range(1, 500):
                u[i] = 0.7 * u[i - 1] + e[i]
            res = Q.engle_granger(2.0 + 1.5 * x + u, x)
            hits += res["reject_5pct"]
            self.assertAlmostEqual(res["beta"], 1.5, delta=0.15)
        self.assertGreaterEqual(hits, 19)

    def test_does_not_reject_for_independent_walks(self):
        hits = 0
        for seed in range(200):
            rng = np.random.default_rng(1000 + seed)
            res = Q.engle_granger(np.cumsum(rng.normal(size=300)), np.cumsum(rng.normal(size=300)))
            hits += res["reject_5pct"]
        self.assertLessEqual(hits, 22)                 # nominal 5% of 200 = 10

    def test_critical_values(self):
        c = Q.mackinnon_crit(2, 10 ** 9)
        self.assertAlmostEqual(c["5%"], -3.33613, places=4)
        self.assertLess(c["1%"], c["5%"])
        self.assertLess(Q.mackinnon_crit(2, 100)["5%"], c["5%"])        # stricter in small samples
        self.assertAlmostEqual(Q.mackinnon_crit(1, 10 ** 9)["5%"], -2.86154, places=4)   # Dickey-Fuller

    def test_adf_on_stationary_and_unit_root(self):
        rng = np.random.default_rng(0)
        stat, _ = Q.adf_stat(rng.normal(size=500), lags=1, constant=True)
        self.assertLess(stat, -5)
        stat, _ = Q.adf_stat(np.cumsum(rng.normal(size=500)), lags=1, constant=True)
        self.assertGreater(stat, -3.4)


@unittest.skipIf(np is None, "numpy not installed")
class HRPTest(unittest.TestCase):
    def test_weights_positive_and_sum_to_one(self):
        rng = np.random.default_rng(0)
        X = rng.normal(size=(300, 12)) * rng.uniform(0.5, 2.0, 12)
        X[:, 1] = X[:, 0] + 0.1 * rng.normal(size=300)
        w = Q.hrp_weights(np.cov(X.T))
        self.assertAlmostEqual(w.sum(), 1.0, places=12)
        self.assertTrue(np.all(w > 0))

    def test_uncorrelated_assets_two_names_is_inverse_variance(self):
        w = Q.hrp_weights(np.diag([1.0, 4.0]))
        self.assertAlmostEqual(w[0], 0.8)
        self.assertAlmostEqual(w[1], 0.2)

    def test_singular_covariance_and_duplicates(self):
        rng = np.random.default_rng(1)
        a, b = rng.normal(size=500), rng.normal(size=500)
        X = np.column_stack([a, a, a, b])              # three copies of one asset: rank 2
        w = Q.hrp_weights(np.cov(X.T))
        self.assertAlmostEqual(w.sum(), 1.0, places=12)
        self.assertTrue(np.all(w > 0))
        self.assertGreater(w[3], 0.25)                 # the independent asset gets more than 1/N

    def test_low_volatility_gets_more_weight(self):
        w = Q.hrp_weights(np.diag([0.01, 0.04, 0.09, 0.16]))
        self.assertEqual(int(np.argmax(w)), 0)
        self.assertEqual(int(np.argmin(w)), 3)


@unittest.skipIf(np is None, "numpy not installed")
class KellyAndNeweyWestTest(unittest.TestCase):
    def test_kelly_scalar_and_fraction(self):
        self.assertAlmostEqual(Q.kelly_fraction(0.08, 0.2, r=0.03), 1.25)
        self.assertAlmostEqual(Q.kelly_fraction(0.08, 0.2, r=0.03, fraction=0.5), 0.625)

    def test_kelly_maximises_log_growth(self):
        mu, sigma = 0.05, 0.15
        f = Q.kelly_fraction(mu, sigma)
        g = lambda k: k * mu - 0.5 * k * k * sigma * sigma
        self.assertGreater(g(f), g(f * 0.8))
        self.assertGreater(g(f), g(f * 1.2))
        self.assertAlmostEqual(g(2 * f), 0.0)          # twice Kelly: no growth

    def test_kelly_multi_asset(self):
        cov = np.array([[0.04, 0.0], [0.0, 0.01]])
        f = Q.kelly_fraction(np.array([0.08, 0.02]), cov)
        self.assertTrue(np.allclose(f, [2.0, 2.0]))

    def test_newey_west_matches_portfolio_module(self):
        from mtc.research.portfolio import newey_west_se
        rng = np.random.default_rng(0)
        e = rng.normal(size=600)
        x = e + 0.5 * np.concatenate([[0], e[:-1]])
        for lags in (0, 5, 20):
            self.assertAlmostEqual(Q.newey_west_se(x, lags), newey_west_se(list(x), lags), places=12)
        self.assertGreater(Q.newey_west_se(x, 5), Q.newey_west_se(x, 0))    # positive autocorrelation
        self.assertEqual(Q.newey_west_t(np.zeros(10)), 0.0)


if __name__ == "__main__":
    unittest.main()
