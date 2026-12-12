import unittest

from mtc.commands.pead_today import picks

PARAMS = {"long_q": 0.8, "min_price": 5, "min_dollar_volume": 1e6, "dollars_per_name": 500,
          "window_days": 365, "min_history": 30}


def bars(close, volume=1e6, n=20):
    return [(close, volume)] * n


HIST = [(f"2026-01-{d:02d}T17:00:00", float(d)) for d in range(1, 31)]   # values 1..30


class PeadTodayTest(unittest.TestCase):
    def test_ranks_against_earlier_surprises_only(self):
        out = picks(HIST, [("AAA", "2026-02-01T17:00:00", 29.5), ("BBB", "2026-02-01T17:00:00", 10.0)],
                    PARAMS, lambda s: bars(50.0))
        a, b = sorted(out, key=lambda p: p.symbol)
        self.assertEqual(a.action, "BUY")
        self.assertEqual(a.shares, 10)                     # $500 / $50
        self.assertAlmostEqual(a.pct, 29 / 30)
        self.assertIn("below", b.action)
        # same-minute surprises don't see each other: both ranked against the 30 earlier ones
        self.assertAlmostEqual(b.pct, (9 + 0.5) / 30)

    def test_filters(self):
        new = [("CHEAP", "2026-02-01T17:00:00", 40.0), ("THIN", "2026-02-01T17:00:00", 41.0),
               ("NOPX", "2026-02-01T17:00:00", 42.0)]
        px = {"CHEAP": bars(3.0, 1e7), "THIN": bars(20.0, 100.0), "NOPX": None}
        out = {p.symbol: p.action for p in picks(HIST, new, PARAMS, px.get)}
        self.assertEqual(out["CHEAP"], "price under $5")
        self.assertEqual(out["THIN"], "too illiquid")
        self.assertEqual(out["NOPX"], "no recent prices")

    def test_needs_history(self):
        out = picks(HIST[:5], [("AAA", "2026-02-01T17:00:00", 99.0)], PARAMS, lambda s: bars(50.0))
        self.assertEqual(out[0].action, "too little history")

    def test_old_history_falls_out_of_the_window(self):
        old = [(f"2024-01-{d:02d}T17:00:00", float(d)) for d in range(1, 31)]
        out = picks(old, [("AAA", "2026-02-01T17:00:00", 99.0)], PARAMS, lambda s: bars(50.0))
        self.assertEqual(out[0].action, "too little history")


if __name__ == "__main__":
    unittest.main()
