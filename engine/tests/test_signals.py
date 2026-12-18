import argparse
import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

from mtc.brokers.paper import PaperBroker
from mtc.commands import signals as signals_cmd
from mtc.config import FirmConfig, Limits, StrategyConfig
from mtc.data import synthetic, write_symbol
from mtc.engine import Engine
from mtc.ledger import Ledger
from mtc.signals import SignalStore, fetch_news, import_jsonl, parse_response, score_items
from mtc.signals.store import to_utc_naive
from mtc.strategy import Strategy

T0 = datetime(2026, 3, 2)   # a Monday, midnight UTC


class FakeAsk:
    """Stands in for mtc.llm.ask. `answers` maps a substring of the prompt to the raw reply."""
    def __init__(self, answers=None, default='{"sentiment": 0.5, "relevance": 1, "horizon": "days", "reason": "ok"}'):
        self.answers, self.default, self.calls = answers or {}, default, 0
        self.lock = threading.Lock()

    def __call__(self, prompt, model="default", system=None, temperature=0.2, max_tokens=1024):
        with self.lock:
            self.calls += 1
        for key, reply in self.answers.items():
            if key in prompt:
                if isinstance(reply, Exception):
                    raise reply
                return reply
        return self.default


def item(id_, ts, symbols=("X",), headline="h", body="b"):
    return {"id": id_, "ts": ts, "symbols": list(symbols), "headline": headline, "body": body}


class ParseTests(unittest.TestCase):
    def test_valid(self):
        p = parse_response('{"sentiment": -0.4, "relevance": 0.8, "horizon": "intraday", "reason": "guidance cut"}')
        self.assertEqual((p["sentiment"], p["relevance"], p["horizon"]), (-0.4, 0.8, "intraday"))

    def test_wrapped_in_prose_and_braces_in_strings(self):
        p = parse_response('Sure! Here you go:\n```json\n{"sentiment": 0.3, "relevance": 1, '
                           '"reason": "beat {consensus} estimates"}\n```\nHope that helps {really}.')
        self.assertEqual(p["sentiment"], 0.3)
        self.assertEqual(p["horizon"], "days")              # missing/invalid horizon defaults
        self.assertIn("{consensus}", p["reason"])

    def test_clamps_out_of_range(self):
        p = parse_response('{"sentiment": 5, "relevance": -2, "horizon": "YEARS"}')
        self.assertEqual((p["sentiment"], p["relevance"], p["horizon"]), (1.0, 0.0, "days"))

    def test_garbage_is_none(self):
        for bad in ("no json here", "{not json}", '{"sentiment": "very good"}', '{"relevance": 1}',
                    '{"sentiment": NaN, "relevance": 1}', "", None):
            self.assertIsNone(parse_response(bad), bad)


class StoreTests(unittest.TestCase):
    def test_timezones_normalised_to_engine_time(self):
        # engine time is naive US/Eastern, the same clock as the bars
        self.assertEqual(to_utc_naive("2026-03-02T15:00:00-05:00"), datetime(2026, 3, 2, 15))
        self.assertEqual(to_utc_naive("2026-03-02T20:00:00Z"), datetime(2026, 3, 2, 15))
        self.assertEqual(to_utc_naive("2026-07-02T20:00:00Z"), datetime(2026, 7, 2, 16))   # daylight time
        self.assertEqual(to_utc_naive(datetime(2026, 3, 2, 9, 30)), datetime(2026, 3, 2, 9, 30))

    def test_add_items_is_idempotent(self):
        st = SignalStore()
        self.assertEqual(st.add_items([item("a", T0), item("b", T0)]), 2)
        self.assertEqual(st.add_items([item("a", T0)]), 0)

    def test_query_serves_active_or_latest_version(self):
        st = SignalStore()
        st.add_signal("a", "X", "k", T0, 0.1, model="m", prompt_version="v1")
        st.add_signal("a", "X", "k", T0, 0.9, model="m", prompt_version="v2")
        self.assertEqual([v for _, v, _ in st.query("x", "k", T0, T0)], [0.9])          # latest
        st.prompt_version = "v1"                                                          # pinned
        self.assertEqual([v for _, v, _ in st.query("X", "k", T0, T0)], [0.1])


class ScoreTests(unittest.TestCase):
    def test_scores_skips_bad_and_never_crashes(self):
        st = SignalStore()
        st.add_items([item("good", T0, headline="good news"), item("prose", T0, headline="wordy"),
                      item("bad", T0, headline="broken"), item("boom", T0, headline="timeout"),
                      item("multi", T0, symbols=("X", "Y"), headline="two names")])
        ask = FakeAsk({"good news": '{"sentiment": 0.8, "relevance": 0.5}',
                       "wordy": 'Answer: {"sentiment": -1, "relevance": 1} done',
                       "broken": "I cannot answer that.",
                       "timeout": TimeoutError("mini-3 not responding")})
        res = score_items(st, ask=ask, workers=4, latency=timedelta(minutes=5))
        self.assertEqual((res["scored"], res["errors"]), (4, 2))   # good, prose, multi:X, multi:Y
        rows = st.query("X", "news_sentiment", T0, T0 + timedelta(hours=1))
        self.assertEqual(sorted(round(v, 6) for _, v, _ in rows), [-1.0, 0.4, 0.5])   # 0.8 x 0.5 = 0.4
        self.assertTrue(all(ts == T0 + timedelta(minutes=5) for ts, _, _ in rows))    # availability time
        self.assertEqual(len(st.query("Y", "news_sentiment", T0, T0 + timedelta(hours=1))), 1)

    def test_rescoring_uses_cache_and_new_prompt_version_rescores(self):
        st = SignalStore()
        st.add_items([item(str(i), T0 + timedelta(minutes=i)) for i in range(10)])
        ask = FakeAsk()
        score_items(st, ask=ask)
        self.assertEqual(ask.calls, 10)
        self.assertEqual(score_items(st, ask=ask)["scored"], 0)
        self.assertEqual(ask.calls, 10)                          # nothing asked twice
        st.add_items([item("new", T0)])
        score_items(st, ask=ask)
        self.assertEqual(ask.calls, 11)                          # only the new item
        score_items(st, ask=ask, model="big")
        self.assertEqual(ask.calls, 22)                          # different model scores again
        with self.assertRaises(ValueError):
            score_items(st, ask=ask, prompt_version="v9")


class NewsTests(unittest.TestCase):
    def test_pagination_and_parsing(self):
        pages = {None: {"news": [{"id": 1, "headline": "A", "summary": "sa", "created_at": "2026-03-02T15:00:00Z",
                                  "symbols": ["aapl"], "url": "u1", "source": "benzinga"}],
                        "next_page_token": "p2"},
                 "p2": {"news": [{"id": 2, "headline": "B", "summary": "", "created_at": "2026-03-02T16:30:00Z",
                                  "symbols": ["MSFT", "AAPL"], "url": "u2", "source": "benzinga"}],
                        "next_page_token": None}}
        calls = []

        def http(method, url, headers=None, params=None, **kw):
            calls.append(dict(params))
            self.assertEqual(method, "GET")
            self.assertIn("APCA-API-KEY-ID", headers)
            return pages[params.get("page_token")]

        items = fetch_news(["aapl", "msft"], "2026-03-01", "2026-03-03", http=http)
        self.assertEqual([i["id"] for i in items], ["alpaca:1", "alpaca:2"])
        self.assertEqual(items[0]["ts"], datetime(2026, 3, 2, 10))           # 15:00Z = 10:00 ET
        self.assertEqual(items[0]["symbols"], ["AAPL"])
        self.assertEqual(calls[0]["symbols"], "AAPL,MSFT")
        self.assertEqual(calls[0]["start"], "2026-03-01T05:00:00Z")          # midnight ET
        self.assertEqual((calls[0]["sort"], calls[0]["limit"], calls[0]["include_content"]), ("asc", 50, "false"))
        self.assertEqual(calls[1]["page_token"], "p2")

    def test_real_fetch_needs_keys(self):
        import os
        old = {k: os.environ.pop(k, None) for k in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")}
        try:
            with self.assertRaises(RuntimeError):
                fetch_news(["AAPL"], "2026-01-01")
        finally:
            os.environ.update({k: v for k, v in old.items() if v is not None})

    def test_import_jsonl(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "filings.jsonl"
            p.write_text(json.dumps({"id": "f1", "ts": "2026-03-02T21:00:00+00:00", "symbols": ["x"], "headline": "10-K"})
                         + "\n\n" + json.dumps({"id": "f2", "ts": "2026-03-03", "symbols": ["Y"]}) + "\n")
            items = import_jsonl(p)
            self.assertEqual([(i["id"], i["source"], i["symbols"]) for i in items],
                             [("f1", "filings", ["X"]), ("f2", "filings", ["Y"])])
            p.write_text(json.dumps({"id": "x"}) + "\n")
            with self.assertRaises(ValueError):
                import_jsonl(p)


# ---- engine integration -------------------------------------------------------------

class Probe(Strategy):
    """Records how many signals it can see on each bar."""
    seen: list = []

    def on_bar(self, bar, ctx):
        Probe.seen.append((bar.ts, [v for _, v, _ in ctx.signals(bar.symbol, "news_sentiment", timedelta(days=30))]))
        return None


def firm_for(cls, params, stage="backtest"):
    f = FirmConfig(slippage_bps=2.0, fee_bps=1.0)
    cfg = StrategyConfig(name="s", path="", owner="t", stage=stage, symbols=["X"], params=params,
                         limits=Limits(max_position=1e6, max_order_qty=1e6, max_gross=1e12, daily_loss_limit=1e12))
    cfg.load = lambda: cls("s", params)
    f.strategies["s"] = cfg
    return f


class NoLookaheadTests(unittest.TestCase):
    def test_signal_visible_only_after_publish_plus_latency(self):
        bars = synthetic("X", days=4, start=T0)               # Mon..Thu, ts at midnight
        st = SignalStore()
        st.add_items([item("early", bars[1].ts - timedelta(minutes=10)),    # available 5 min before bar 1
                      item("late", bars[1].ts - timedelta(minutes=2))])     # available 3 min AFTER bar 1
        score_items(st, ask=FakeAsk({"": '{"sentiment": 1, "relevance": 1}'}), latency=timedelta(minutes=5))
        Probe.seen = []
        with tempfile.TemporaryDirectory() as d:
            Engine(firm_for(Probe, {}), PaperBroker(), Ledger(), state_dir=Path(d), signals=st).run(bars)
        counts = [len(v) for _, v in Probe.seen]
        self.assertEqual(counts, [0, 1, 2, 2])                # 'late' only shows up on bar 2


class SignalsBacktestTests(unittest.TestCase):
    """A signal that knows tomorrow's move makes money only if it was available in time.
    The same signals made available after the move have no edge: the lookahead guard works."""

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        root = Path(self.d.name)
        self.bars = synthetic("X", days=300, start=T0, seed=11)
        write_symbol(root / "bars" / "X.csv", self.bars)
        self.cfg = root / "allocations.toml"
        self.cfg.write_text("""
[firm]
slippage_bps = 2.0
fee_bps = 1.0
[strategy.news]
path = "strategies.examples.news_sentiment:NewsSentiment"
owner = "t"
symbols = ["X"]
params = { size = 10, lookback_hours = 23.5, min_items = 1 }
limits = { max_position = 10, max_order_qty = 10, max_gross = 1e9, daily_loss_limit = 1e9 }
""")
        self.root = root

    def tearDown(self):
        self.d.cleanup()

    def _store(self, shift_after_move: bool) -> SignalStore:
        st = SignalStore(self.root / ("late.db" if shift_after_move else "early.db"))
        b = self.bars
        for k in range(len(b) - 1):
            nxt = b[k + 1]
            sign = 1.0 if nxt.close > nxt.open else -1.0         # direction of bar k+1
            published = (b[k + 1].ts + timedelta(hours=1)) if shift_after_move else (b[k].ts - timedelta(hours=1))
            st.add_signal(f"n{k}", "X", "news_sentiment", published + timedelta(minutes=5), sign)
        return st

    def _pnl(self, shift):
        eng, ledger, _ = signals_cmd.run_backtest(self.cfg, self.root / "bars", self._store(shift), self.root / "state")
        return ledger.strategy_pnl("news")

    def test_predictive_signal_pays_and_late_signal_does_not(self):
        early, late = self._pnl(False), self._pnl(True)
        self.assertGreater(early, 0)
        self.assertLess(abs(late), 0.3 * early, (early, late))

    def test_sweep_and_walkforward_pass_the_store(self):
        """Issue #1: sweep/walkforward built the Engine without signals=, so signal strategies never traded."""
        from contextlib import redirect_stderr
        from mtc.research.sweep import sweep
        from mtc.research.walkforward import walk_forward
        db = self._store(False).path
        grid = {"size": [5, 10]}
        with_store = sweep(self.cfg, "news", grid, self.root / "bars", workers=1, signals_db=db)
        self.assertTrue(all(any(x != 0 for x in p) for p in with_store.pnl))
        err = io.StringIO()
        with redirect_stderr(err):
            without = sweep(self.cfg, "news", {"size": [5], "kind": ["news_sentiment"]}, self.root / "bars", workers=1)
        self.assertTrue(all(x == 0 for p in without.pnl for x in p))
        self.assertIn("trade nothing", err.getvalue())
        wf = walk_forward(self.cfg, "news", grid, self.root / "bars", train=100, test=50, workers=1, signals_db=db)
        self.assertTrue(any(x != 0 for x in wf.pnl))

    def test_cli_wiring(self):
        p = argparse.ArgumentParser()
        p.add_argument("--config")
        p.add_argument("--state")
        sub = p.add_subparsers(dest="cmd", required=True)
        signals_cmd.register(sub, self.root)
        self._store(False)                                     # writes early.db
        jsonl = self.root / "items.jsonl"
        jsonl.write_text(json.dumps({"id": "z", "ts": "2026-03-02T12:00:00Z", "symbols": ["X"], "headline": "hi"}) + "\n")
        out = io.StringIO()
        with redirect_stdout(out):
            for argv in (["signals-import", str(jsonl)],
                         ["signals-backtest", "--data", str(self.root / "bars"), "--signals-db", str(self.root / "early.db")],
                         ["signals-show", "X", "--days", "3", "--end", "2026-03-04", "--signals-db", str(self.root / "early.db")]):
                a = p.parse_args(["--config", str(self.cfg), "--state", str(self.root / "state")] + argv)
                a.fn(a)
        text = out.getvalue()
        self.assertIn("imported 1 items, 1 new", text)
        self.assertIn("signals-backtest: 1 strategies", text)
        self.assertIn("news", text)
        self.assertIn("+1.00", text.replace("-1.00", "+1.00"))


if __name__ == "__main__":
    unittest.main()
