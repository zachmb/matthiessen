"""NYSE calendar, persisted halts, the gateway ADV cap, UnionSignals and `mtc pead-paper`."""
import contextlib
import io
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from mtc import calendar as C
from mtc import cli, data
from mtc.config import FirmConfig, Limits
from mtc.ledger import Ledger
from mtc.risk import KillSwitch, RiskEngine
from mtc.signals.store import SignalStore, UnionSignals
from mtc.types import Bar, Order, Side


class CalendarTest(unittest.TestCase):
    def test_known_holidays(self):
        for d in (date(2026, 1, 1), date(2026, 1, 19), date(2026, 4, 3), date(2026, 6, 19),
                  date(2026, 7, 3), date(2026, 11, 26), date(2026, 12, 25), date(2027, 3, 26),
                  date(2027, 12, 24), date(2022, 1, 17), date(2025, 1, 9)):
            self.assertFalse(C.is_session(d), d)
        self.assertTrue(C.is_session(date(2021, 12, 31)))      # Saturday New Year: no Friday close
        self.assertTrue(C.is_session(date(2021, 6, 18)))       # Juneteenth only from 2022

    def test_last_complete_session(self):
        fri = datetime(2026, 12, 11, 17, 0)
        self.assertEqual(C.last_complete_session(fri), date(2026, 12, 11))
        self.assertEqual(C.last_complete_session(fri.replace(hour=15)), date(2026, 12, 10))
        self.assertEqual(C.last_complete_session(datetime(2026, 12, 13, 12)), date(2026, 12, 11))
        self.assertEqual(C.last_complete_session(datetime(2026, 11, 27, 9)), date(2026, 11, 25))
        self.assertEqual(C.next_session(date(2026, 12, 24)), date(2026, 12, 28))


def _risk(tmp, ledger=None):
    ledger = ledger or Ledger()
    return RiskEngine(FirmConfig(), ledger, KillSwitch(tmp)), ledger


class PersistedHaltTest(unittest.TestCase):
    def test_halt_survives_a_restart(self):
        d = tempfile.mkdtemp()
        L = Ledger(Path(d) / "l.db")
        now = datetime(2026, 12, 11, 11, 0)
        L.event("s", "halt", "down $600 today", now)
        risk, _ = _risk(d, Ledger(Path(d) / "l.db"))          # a fresh process
        L.mark("X", 10.0)
        risk.ledger.mark("X", 10.0)
        o = Order("s", "X", Side.BUY, 1, ts=now)
        self.assertIn("halted", risk.check(o, Limits(), now))
        self.assertIsNone(risk.check(o, Limits(), now + timedelta(days=1)))


class AdvCapTest(unittest.TestCase):
    def test_orders_over_the_cap_are_rejected(self):
        risk, L = _risk(tempfile.mkdtemp())
        t = datetime(2026, 1, 5, 16)
        for i in range(25):                                    # $100k a day
            risk.observe(Bar("X", t + timedelta(days=i), 10, 10, 10, 10, 10_000))
        L.mark("X", 10.0)
        lim = Limits(max_position=1e6, max_order_qty=1e6, max_adv_pct=2)
        now = t + timedelta(days=25)
        self.assertIsNone(risk.check(Order("s", "X", Side.BUY, 200, ts=now), lim, now))      # $2,000
        self.assertIn("average daily volume", risk.check(Order("s", "X", Side.BUY, 201, ts=now), lim, now))
        L.mark("Y", 10.0)
        self.assertIn("no volume history", risk.check(Order("s", "Y", Side.BUY, 1, ts=now), lim, now))
        off = Limits(max_position=1e6, max_order_qty=1e6)
        self.assertIsNone(risk.check(Order("s", "Y", Side.BUY, 1, ts=now), off, now))


class UnionSignalsTest(unittest.TestCase):
    def test_earliest_copy_of_a_report_wins(self):
        hist, live = SignalStore(), SignalStore()
        t = datetime(2026, 12, 10, 16, 30)
        hist.add_signal("sue:1:2026-10-31", "AAA", "sue", t + timedelta(days=30), 1.5, {"period_end": "2026-10-31"})
        live.add_signal("sue:1:2026-10-31", "AAA", "sue", t, 1.4, {"period_end": "2026-10-31"})
        hist.add_signal("sue:1:2026-07-31", "AAA", "sue", t - timedelta(days=90), 0.2, {"period_end": "2026-07-31"})
        rows = UnionSignals(hist, live).query("AAA", "sue", t - timedelta(days=200), t + timedelta(days=60))
        self.assertEqual([(r[0], r[1]) for r in rows], [(t - timedelta(days=90), 0.2), (t, 1.4)])


    def test_same_report_with_a_shifted_period_end_is_served_once(self):
        """52/53-week years: the live poller's period end can be days off the filed one."""
        hist, live = SignalStore(), SignalStore()
        t = datetime(2026, 10, 20, 16, 35)
        live.add_signal("sue:1:2026-09-30", "AAA", "sue", t, 1.4, {"period_end": "2026-09-30"})
        hist.add_signal("sue:1:2026-09-27", "AAA", "sue", t + timedelta(minutes=3), 1.5, {"period_end": "2026-09-27"})
        u = UnionSignals(hist, live)
        self.assertEqual([r[1] for r in u.query("AAA", "sue", t - timedelta(days=2), t + timedelta(hours=1))], [1.4])

    def test_late_filed_copy_is_not_news_in_a_short_window(self):
        """A strategy looks back ~2 days: the filed copy weeks later must not come back as new."""
        hist, live = SignalStore(), SignalStore()
        t = datetime(2026, 12, 10, 16, 30)
        live.add_signal("sue:1:2026-10-31", "AAA", "sue", t, 1.4, {"period_end": "2026-10-31"})
        hist.add_signal("sue:1:2026-10-31", "AAA", "sue", t + timedelta(days=30), 1.5, {"period_end": "2026-10-31"})
        late = t + timedelta(days=30)
        self.assertEqual(UnionSignals(hist, live).query("AAA", "sue", late - timedelta(days=2), late), [])
        self.assertEqual(len(UnionSignals(hist).query("AAA", "sue", late - timedelta(days=2), late)), 1)


class PeadPaperRunTest(unittest.TestCase):
    """End to end on synthetic data: guard, replay, report, kill switch."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.prices = self.d / "bars"
        start = datetime(2026, 9, 1, 16)
        for i, sym in enumerate(["SPY", "IWM"] + [f"S{k:02d}" for k in range(40)]):
            bars = data.synthetic(sym, days=70, start=start, seed=i, price=50.0)
            bars = [Bar(b.symbol, b.ts, b.open, b.high, b.low, b.close, 1e6) for b in bars]
            data.write_symbol(self.prices / f"{sym}.csv", bars)
        self.last = bars[-1].ts
        self.hist = self.d / "signals.db"
        st = SignalStore(self.hist)
        for k in range(40):                                    # a year of history for the breakpoints
            for q in range(4):
                st.add_signal(f"h{k}{q}", f"S{k:02d}", "sue", datetime(2025, 9, 1) + timedelta(days=90 * q + k),
                              float(k % 10), commit=False)
        st.add_signal("new", "S39", "sue", self.last - timedelta(days=6, hours=-2), 50.0)   # big surprise
        st.db.commit()
        book = (Path(__file__).resolve().parents[1] / "config" / "pead-paper.toml").read_text()
        self.book = self.d / "book.toml"
        self.book.write_text(book.replace("min_dollar_volume = 1e6", "min_dollar_volume = 1"))

    def run_paper(self, now, *extra):
        out = io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                cli.main(["--state", str(self.d / "state"), "pead-paper", "run", "--book", str(self.book),
                          "--start", (self.last - timedelta(days=10)).date().isoformat(),
                          "--prices", str(self.prices), "--history-db", str(self.hist),
                          "--live-db", str(self.d / "none.db"), "--reports", str(self.d / "reports"),
                          "--now", now.isoformat(), *extra])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_run_buys_the_surprise_and_reports(self):
        code, out = self.run_paper(self.last + timedelta(hours=2))
        self.assertEqual(code, 0, out)
        self.assertIn("OK", out)
        L = Ledger(self.d / "state" / "pead-paper" / "pead-v1.db")
        self.assertGreater(L.position("pead-v1", "S39"), 0)
        self.assertLess(L.position("pead-v1", "IWM"), 0)
        rows = (self.d / "reports" / "pead-v1" / "daily.csv").read_text().splitlines()
        self.assertEqual(len(rows), 2)
        code2, _ = self.run_paper(self.last + timedelta(hours=2))      # a re-run gives the same book
        L2 = Ledger(self.d / "state" / "pead-paper" / "pead-v1.db")
        self.assertEqual(L2.positions("pead-v1"), L.positions("pead-v1"))

    def test_stale_prices_stop_the_run(self):
        code, out = self.run_paper(self.last + timedelta(days=7))
        self.assertEqual(code, 2)
        self.assertIn("STALE", out)

    def test_kill_file_stops_the_run(self):
        KillSwitch(self.d / "state").kill("pead-v1", "test")
        code, out = self.run_paper(self.last + timedelta(hours=2))
        self.assertEqual(code, 3)

    def test_drawdown_stop_writes_the_kill_file(self):
        code, out = self.run_paper(self.last + timedelta(hours=2), "--max-drawdown", "-1")
        self.assertIn("STOP", out)
        self.assertTrue(KillSwitch(self.d / "state").killed("pead-v1"))


if __name__ == "__main__":
    unittest.main()
