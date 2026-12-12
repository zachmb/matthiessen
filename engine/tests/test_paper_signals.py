"""`mtc paper` must hand signals to strategies that read them (found by the member strategies
repo: before, paper and live built the Engine without signals, so PEAD traded nothing)."""
import contextlib
import io
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from mtc import cli, data
from mtc.ledger import Ledger
from mtc.signals.store import SignalStore
from mtc.strategy import Strategy


class BuyOnSignal(Strategy):
    def on_bar(self, b, ctx):
        if ctx.signals(b.symbol, self.params["kind"], timedelta(days=3)):
            return {b.symbol: 10}
        return None


class PaperSignalsTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        bars = data.synthetic("AAA", days=30)
        data.write_symbol(self.d / "bars" / "AAA.csv", bars)
        store = SignalStore(self.d / "signals.db")
        store.add_signal("item1", "AAA", "k", bars[10].ts - timedelta(hours=1), 1.0)
        self.cfg = self.d / "firm.toml"
        self.cfg.write_text(
            '[firm]\nfirm_daily_loss_limit = 1e9\n\n[strategy.sig]\n'
            'path = "tests.test_paper_signals:BuyOnSignal"\nowner = "t"\nstage = "paper"\n'
            'symbols = ["AAA"]\nparams = { kind = "k" }\n'
            'limits = { max_position = 1000, max_order_qty = 1000, max_gross = 1e9, daily_loss_limit = 1e9 }\n')

    def _paper(self, *extra):
        db = self.d / f"paper{len(extra)}.db"
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            cli.main(["--config", str(self.cfg), "--state", str(self.d / "state"), "paper",
                      "--data", str(self.d / "bars"), "--db", str(db), *extra])
        return Ledger(db), err.getvalue()

    def test_signals_reach_the_strategy(self):
        ledger, err = self._paper("--signals-db", str(self.d / "signals.db"))
        self.assertTrue(ledger.fills("sig"))
        self.assertNotIn("warning", err)

    def test_without_a_store_it_warns(self):
        ledger, err = self._paper()
        self.assertFalse(ledger.fills("sig"))
        self.assertIn("no --signals-db", err)


if __name__ == "__main__":
    unittest.main()
