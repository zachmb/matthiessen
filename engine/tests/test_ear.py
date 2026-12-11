import unittest
from datetime import datetime

try:
    import numpy as np
    from mtc.research import ear, factors as F
except ImportError:
    np = None
from mtc.signals.store import SignalStore


@unittest.skipIf(np is None, "numpy not installed")
class EarTest(unittest.TestCase):
    def setUp(self):
        dates = np.array(["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"], dtype="datetime64[D]")
        C = np.array([[100, 50], [100, 50], [110, 50], [110, 55], [110, 55]], float)
        self.p = F.Panel(dates, ["A", "B"], C, C, C, C, np.ones_like(C) * 1e6)
        self.store = SignalStore(":memory:")

    def add(self, sym, ts, v=1.0):
        self.store.db.execute("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?)",
                              (f"sue:{sym}:{ts}", sym, "sue", ts, v, "{}", "edgar", "v1", ts))

    def test_day0_rules(self):
        self.add("A", "2024-01-04T08:05:00")       # pre-market Jan 4: reaction is Jan 4 (+10%)
        self.add("B", "2024-01-04T16:35:00")       # after close Jan 4: reaction is Jan 5 (+10%)
        ev = {e["symbol"]: e for e in ear.compute(self.store, self.p, benchmark="ew")}
        self.assertEqual(str(ev["A"]["day0"]), "2024-01-04")
        self.assertEqual(str(ev["B"]["day0"]), "2024-01-05")
        # equal-weight benchmark that day = (10% + 0%) / 2 = 5%
        self.assertAlmostEqual(ev["A"]["ear"], 0.05)
        self.assertAlmostEqual(ev["B"]["ear"], 0.05)
        # usable only after the reaction day closes
        self.assertEqual(ev["B"]["available"], datetime(2024, 1, 5, 16, 5))

    def test_write_kinds(self):
        self.add("A", "2024-01-04T08:05:00")
        n = ear.write(self.store, ear.compute(self.store, self.p))
        self.assertEqual(n, 1)                      # too little history for the combined rank
        rows = self.store.db.execute("SELECT kind, value FROM signals WHERE kind='ear'").fetchall()
        self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
