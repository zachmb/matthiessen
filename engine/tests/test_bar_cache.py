import os
import random
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from mtc import data
from mtc.research.events import Universe


class BarCacheTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "X.csv"
        data.write_symbol(self.path, data.synthetic("X", days=50))

    def _plain(self):
        os.environ["MTC_NO_BAR_CACHE"] = "1"
        try:
            return list(data.read_symbol(self.path, "X"))
        finally:
            del os.environ["MTC_NO_BAR_CACHE"]

    def test_cached_read_matches_plain_read(self):
        plain = self._plain()
        self.assertEqual(list(data.read_symbol(self.path, "X")), plain)     # builds the cache
        self.assertTrue((self.dir / data.CACHE_DIR / "X.csv.pkl").exists())
        self.assertEqual(list(data.read_symbol(self.path, "X")), plain)     # served from it
        s, e = plain[10].ts, plain[20].ts
        self.assertEqual(list(data.read_symbol(self.path, "X", s, e)), plain[10:21])

    def test_cache_is_rebuilt_when_the_file_changes(self):
        list(data.read_symbol(self.path, "X"))
        time.sleep(0.01)
        data.write_symbol(self.path, data.synthetic("X", days=30, seed=5))
        self.assertEqual(list(data.read_symbol(self.path, "X")), self._plain())
        self.assertEqual(len(list(data.read_symbol(self.path, "X"))), 30)

    def test_files_the_columns_cannot_hold_use_the_row_reader(self):
        self.path.write_text("ts,open,high,low,close,volume\n"
                             "2024-01-02T16:00:00-05:00,1,2,0.5,1.5,10\n")
        self.assertIsNone(data.read_columns(self.path))
        bars = list(data.read_symbol(self.path, "X"))
        self.assertEqual(bars[0].close, 1.5)
        self.assertIsNotNone(bars[0].ts.tzinfo)

    def test_cached_derived(self):
        calls = []
        f = lambda: calls.append(1) or [1, 2]
        self.assertEqual(data.cached_derived(self.path, "t", f), [1, 2])
        self.assertEqual(data.cached_derived(self.path, "t", f), [1, 2])
        self.assertEqual(len(calls), 1)


class MemberMaskTest(unittest.TestCase):
    def test_matches_contains(self):
        r = random.Random(0)
        snaps = sorted(r.sample(range(1000, 2000), 40))
        u = Universe([(d, s) for d in snaps for s in "ABCDE" if r.random() < 0.6])
        for s in "ABCDEZ":
            days = sorted(r.sample(range(900, 2100), 500))
            self.assertEqual(u.member_mask(s, days), [u.contains(s, d) for d in days])


class RiskPnlTest(unittest.TestCase):
    """Ledger.risk_pnl (incremental, used by the per-bar loss check) tracks strategy_pnl."""

    def test_matches_strategy_pnl_through_random_fills_and_marks(self):
        from mtc.ledger import Ledger
        from mtc.types import Fill, Side
        r = random.Random(3)
        L = Ledger()
        px = {s: 100.0 for s in "ABCD"}
        for i in range(3000):
            sym = r.choice("ABCD")
            if r.random() < 0.3:
                strat = r.choice(["s1", "s2"])
                L.record_fill(Fill(f"o{i}", strat, sym, r.choice([Side.BUY, Side.SELL]),
                                   r.randint(1, 50), px[sym], r.random(), datetime(2024, 1, 1)))
            else:
                px[sym] *= 1 + r.gauss(0, 0.02)
                L.mark(sym, px[sym])
            for strat in ("s1", "s2"):
                self.assertAlmostEqual(L.risk_pnl(strat), L.strategy_pnl(strat), places=6)

    def test_replayed_ledger_agrees(self):
        from mtc.ledger import Ledger
        from mtc.types import Fill, Side
        path = Path(tempfile.mkdtemp()) / "l.db"
        L = Ledger(path)
        L.record_fill(Fill("a", "s", "X", Side.BUY, 10, 50.0, 1.0, datetime(2024, 1, 1)))
        L.record_fill(Fill("b", "s", "X", Side.SELL, 4, 55.0, 1.0, datetime(2024, 1, 2)))
        L.mark("X", 60.0)
        L2 = Ledger(path)
        L2.mark("X", 60.0)
        self.assertAlmostEqual(L2.risk_pnl("s"), L.strategy_pnl("s"))
        self.assertAlmostEqual(L2.risk_pnl("s"), L2.strategy_pnl("s"))


if __name__ == "__main__":
    unittest.main()
