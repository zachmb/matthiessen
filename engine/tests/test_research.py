import json
import random
import tempfile
import unittest
from pathlib import Path

from mtc.config import Limits, StrategyConfig
from mtc.data import synthetic, write_symbol
from mtc.ledger import Ledger
from mtc.research.cv import purged_kfold
from mtc.research.stats import (deflated_sharpe, expected_max_sharpe, pbo, psr, sharpe)
from mtc.research.sweep import combos, parse_grid, sweep
from mtc.research.walkforward import folds, walk_forward_from
from mtc.review import review

CONFIG = """
[firm]
fee_bps = 0.0
slippage_bps = 0.0

[strategy.ou]
path = "strategies.examples.ou_reversion:OUReversion"
owner = "test"
stage = "backtest"
symbols = ["AAA"]
params = { lookback = 20, entry_z = 1.0, size = 50 }
limits = { max_position = 100, max_order_qty = 100, max_gross = 1e9, daily_loss_limit = 1e9 }
"""


class StatsTests(unittest.TestCase):
    def test_sharpe(self):
        self.assertEqual(sharpe([1, 1, 1]), 0.0)
        self.assertGreater(sharpe([1, 2, 1, 2, 1.5]), 0)

    def test_psr_positive_mean(self):
        rng = random.Random(1)
        xs = [rng.gauss(0.1, 1) for _ in range(2000)]   # per-period SR 0.1, annualized ~1.6
        self.assertGreater(psr(xs), 0.95)
        self.assertLess(psr([-x for x in xs]), 0.05)

    def test_psr_needs_data(self):
        with self.assertRaises(ValueError):
            psr([1.0, 2.0])

    def test_expected_max_grows_with_trials(self):
        self.assertEqual(expected_max_sharpe(1, 0.01), 0.0)
        self.assertLess(expected_max_sharpe(10, 0.01), expected_max_sharpe(1000, 0.01))

    def test_dsr_falls_with_more_trials(self):
        rng = random.Random(2)
        xs = [rng.gauss(0.06, 1) for _ in range(750)]
        d1, d10, d1000 = (deflated_sharpe(xs, n) for n in (1, 10, 1000))
        self.assertGreater(d1, d10)
        self.assertGreater(d10, d1000)
        self.assertAlmostEqual(d1, psr(xs), places=12)

    def test_pbo_dominant_trial(self):
        rng = random.Random(3)
        m = [[rng.gauss(0.5, 1)] + [rng.gauss(0, 1) for _ in range(9)] for _ in range(640)]
        self.assertLess(pbo(m, 16)["pbo"], 0.05)

    def test_pbo_noise(self):
        rng = random.Random(4)
        m = [[rng.gauss(0, 1) for _ in range(10)] for _ in range(640)]
        r = pbo(m, 16)
        self.assertEqual(r["n_splits"], 12870)
        self.assertGreater(r["pbo"], 0.3)

    def test_pbo_validates(self):
        with self.assertRaises(ValueError):
            pbo([[1.0]] * 100)
        with self.assertRaises(ValueError):
            pbo([[1.0, 2.0]] * 10, 16)
        with self.assertRaises(ValueError):
            pbo([[1.0, 2.0]] * 100, 5)


class PurgedCVTests(unittest.TestCase):
    def test_purge_and_embargo(self):
        n, h = 100, 5
        starts = list(range(n))
        ends = [s + h for s in starts]                  # each label looks 5 steps ahead
        splits = list(purged_kfold(starts, ends, n_splits=5, embargo=0.03))
        self.assertEqual(len(splits), 5)
        covered = sorted(i for _, test in splits for i in test)
        self.assertEqual(covered, list(range(n)))
        for train, test in splits:
            t0, t1 = starts[test[0]], max(ends[i] for i in test)
            self.assertFalse(set(train) & set(test))
            for i in train:                             # no training label overlaps the test window
                self.assertTrue(ends[i] < t0 or starts[i] > t1)
            after = [i for i in range(test[-1] + 1, min(n, test[-1] + 4))]
            self.assertFalse(set(after) & set(train))   # embargo: 3 samples after the fold

    def test_validates(self):
        with self.assertRaises(ValueError):
            list(purged_kfold([0, 1], [1], 2))
        with self.assertRaises(ValueError):
            list(purged_kfold([2, 1], [3, 2], 2))


class SweepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        write_symbol(d / "bars" / "AAA.csv", synthetic("AAA", days=160, kappa=8.0, seed=1))
        (d / "alloc.toml").write_text(CONFIG)
        cls.config, cls.data, cls.state = str(d / "alloc.toml"), str(d / "bars"), d / "state"
        cls.res = sweep(cls.config, "ou", {"lookback": [10, 20], "entry_z": [0.5, 1.5]},
                        cls.data, workers=2, state_dir=cls.state)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_grid_parsing(self):
        g = parse_grid("lookback=10,20 entry_z=0.5,1 name=a")
        self.assertEqual(g, {"lookback": [10, 20], "entry_z": [0.5, 1], "name": ["a"]})
        self.assertEqual(len(combos(g)), 4)
        with self.assertRaises(ValueError):
            parse_grid("lookback")

    def test_four_aligned_series(self):
        r = self.res
        self.assertEqual(r.n_trials, 4)
        self.assertEqual(len(r.pnl), 4)
        self.assertTrue(all(len(p) == len(r.dates) for p in r.pnl))
        self.assertEqual(len(r.dates), 160)
        self.assertGreater(len({round(sum(p), 6) for p in r.pnl}), 1)   # params actually changed results

    def test_record_written_and_accumulates(self):
        rec = json.loads((self.state / "sweeps" / "ou.json").read_text())
        self.assertGreaterEqual(rec["n_trials"], 4)
        self.assertIn("best_params", rec)
        self.assertIn("trial_sharpe_var", rec)

    def test_walkforward(self):
        wf = walk_forward_from(self.res, train=60, test=20)
        self.assertEqual(len(wf.folds), len(folds(160, 60, 20)))
        self.assertEqual(len(wf.pnl), 100)
        self.assertEqual(wf.dates[0], self.res.dates[60])
        anchored = walk_forward_from(self.res, train=60, test=20, anchored=True)
        self.assertEqual(len(anchored.pnl), 100)

    def test_folds(self):
        self.assertEqual([(f[0].start, f[0].stop, f[1].start, f[1].stop) for f in folds(10, 4, 3)],
                         [(0, 4, 4, 7), (3, 7, 7, 10)])
        self.assertEqual(folds(10, 4, 3, anchored=True)[1][0].start, 0)
        with self.assertRaises(ValueError):
            folds(5, 4, 3)


class ReviewDSRTests(unittest.TestCase):
    def test_review_uses_sweep_record(self):
        cfg = StrategyConfig(name="s", path="", owner="t", limits=Limits(daily_loss_limit=1e9))
        L = Ledger()
        rng = random.Random(5)
        eq = 0.0
        from datetime import date, timedelta
        for i in range(300):
            eq += rng.gauss(10, 50)
            L.db.execute("INSERT INTO marks VALUES (?,?,?)", ((date(2025, 1, 1) + timedelta(days=i)).isoformat(), "s", eq))
        with tempfile.TemporaryDirectory() as st:
            _, lines, m = review(cfg, L, state_dir=st)
            self.assertTrue(any(l.startswith("WARN trial count unknown") for l in lines))
            Path(st, "sweeps").mkdir()
            Path(st, "sweeps", "s.json").write_text(json.dumps({"n_trials": 500}))
            _, lines2, m2 = review(cfg, L, state_dir=st)
            self.assertTrue(any("after 500 trials" in l for l in lines2))
            self.assertLess(m2["dsr"], m["dsr"])


if __name__ == "__main__":
    unittest.main()
