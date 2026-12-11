"""Alpaca adapter and data feed, tested against a fake HTTP layer shaped like Alpaca's docs.
No network calls."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from mtc.brokers.alpaca import AlpacaBroker, parse_ts
from mtc.config import FirmConfig, Limits, StrategyConfig
from mtc.engine import Engine
from mtc.feeds.alpaca import fetch_bars, poll_bars, record
from mtc.gateway import Gateway
from mtc.http import HTTPError
from mtc.ledger import Ledger
from mtc.risk import KillSwitch, RiskEngine
from mtc.strategy import Strategy
from mtc.types import Bar, Order, OrderStatus, Side

T = datetime(2026, 12, 11, 15, 0)


class Quiet:
    def send(self, text):
        self.last = text


class FakeAlpaca:
    """Records every call; answers from queues per (method, path)."""

    def __init__(self):
        self.calls = []
        self.orders = {}            # alpaca id -> order json
        self.activities = []        # all FILL activities, in time order
        self.positions = []
        self.fail_submit = None
        self.bar_pages = []
        self._n = 0

    def __call__(self, method, url, headers=None, params=None, json_body=None, timeout=15.0):
        self.calls.append((method, url, dict(params or {}), json_body, dict(headers or {})))
        path = url.split(".markets", 1)[1]
        if method == "POST" and path == "/v2/orders":
            if self.fail_submit:
                raise HTTPError(403, self.fail_submit, url)
            self._n += 1
            oid = f"alp-{self._n}"
            self.orders[oid] = {"id": oid, "client_order_id": json_body["client_order_id"], "status": "new",
                                "qty": json_body["qty"], "filled_qty": "0"}
            return dict(self.orders[oid])
        if method == "GET" and path.startswith("/v2/orders/"):
            return dict(self.orders[path.rsplit("/", 1)[1]])
        if method == "DELETE" and path.startswith("/v2/orders/"):
            self.orders[path.rsplit("/", 1)[1]]["status"] = "canceled"
            return None
        if method == "GET" and path == "/v2/account/activities/FILL":
            acts = self.activities
            if params.get("after"):
                acts = [a for a in acts if a["transaction_time"] > params["after"]]
            if params.get("page_token"):
                ids = [a["id"] for a in acts]
                acts = acts[ids.index(params["page_token"]) + 1:]
            return acts[: params.get("page_size", 100)]
        if method == "GET" and path == "/v2/positions":
            return self.positions
        if method == "GET" and path == "/v2/stocks/bars":
            return self.bar_pages.pop(0) if self.bar_pages else {"bars": {}, "next_page_token": None}
        raise AssertionError(f"unexpected call {method} {path}")

    def fill(self, alp_id, qty, price, cum, leftover, ts, symbol="AAPL", side="buy"):
        n = len(self.activities) + 1
        self.activities.append({"id": f"20261211150000000::act{n:04d}", "activity_type": "FILL",
                                "transaction_time": ts, "type": "fill" if leftover == "0" else "partial_fill",
                                "price": price, "qty": qty, "side": side, "symbol": symbol,
                                "leftover_qty": leftover, "cum_qty": cum, "order_id": alp_id,
                                "order_status": "filled" if leftover == "0" else "partially_filled"})
        o = self.orders.get(alp_id)
        if o:
            o["filled_qty"] = cum
            o["status"] = "filled" if leftover == "0" else "partially_filled"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def bar(i=0, sym="AAPL", px=200.0):
    return Bar(sym, T + timedelta(minutes=i), px, px, px, px, 1000)


def broker(fake, clock=None, paper=True):
    return AlpacaBroker(paper=paper, key="k", secret="s", http=fake, poll_seconds=2.0,
                        clock=clock or Clock(), alerts=Quiet())


def gateway(b):
    L = Ledger()
    L.mark("AAPL", 200.0)
    d = tempfile.mkdtemp()
    return Gateway(L, b, RiskEngine(FirmConfig(), L, KillSwitch(d)), Quiet()), L


CFG = StrategyConfig(name="s", path="", owner="t", stage="paper", symbols=["AAPL"],
                     limits=Limits(max_position=100, max_order_qty=100, max_gross=1e9))


class BrokerTests(unittest.TestCase):
    def test_missing_keys(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "APCA_API_KEY_ID"):
                AlpacaBroker(paper=True)

    def test_urls_headers_and_live_flag(self):
        f = FakeAlpaca()
        self.assertFalse(broker(f).live)
        self.assertTrue(broker(f, paper=False).live)
        self.assertTrue(AlpacaBroker.reconciles)
        b = broker(f, paper=False)
        b.positions()
        method, url, _, _, headers = f.calls[-1]
        self.assertEqual(url, "https://api.alpaca.markets/v2/positions")
        self.assertEqual(headers["APCA-API-KEY-ID"], "k")
        self.assertEqual(headers["APCA-API-SECRET-KEY"], "s")

    def test_submit_body_and_id_mapping(self):
        f = FakeAlpaca()
        b = broker(f)
        o = Order("s", "AAPL", Side.BUY, 1.5, limit=199.25)
        b.submit(o)
        _, url, _, body, _ = f.calls[-1]
        self.assertTrue(url.startswith("https://paper-api.alpaca.markets/v2/orders"))
        self.assertEqual(body, {"symbol": "AAPL", "qty": "1.5", "side": "buy", "type": "limit",
                                "time_in_force": "day", "client_order_id": o.id, "limit_price": "199.25"})
        self.assertEqual(o.broker_id, "alp-1")
        b.submit(Order("s", "AAPL", Side.SELL, 10))
        self.assertEqual(f.calls[-1][3]["type"], "market")
        self.assertEqual(f.calls[-1][3]["qty"], "10")
        self.assertNotIn("limit_price", f.calls[-1][3])

    def test_rejected_submit_goes_to_cancels(self):
        f = FakeAlpaca()
        f.fail_submit = '{"message":"insufficient buying power"}'
        b = broker(f)
        g, _ = gateway(b)
        g.set_targets(CFG, {"AAPL": 10}, T)
        self.assertEqual(g.pending("s", "AAPL"), 10)
        g.on_cancels(b.drain_cancels())
        self.assertEqual(g.pending("s", "AAPL"), 0)
        self.assertIn("insufficient", list(b.errors.values())[0])

    def test_partial_then_full_fill(self):
        f, clock = FakeAlpaca(), Clock()
        b = broker(f, clock)
        g, L = gateway(b)
        (o,) = g.set_targets(CFG, {"AAPL": 10}, T)
        f.fill("alp-1", "4", "200.10", "4", "6", "2026-12-11T15:00:01.5Z")
        g.on_fills(b.on_bar(bar(1)))
        self.assertEqual(o.status, OrderStatus.PARTIAL)
        self.assertEqual(g.pending("s", "AAPL"), 6)
        clock.t += 3
        f.fill("alp-1", "6", "200.20", "10", "0", "2026-12-11T15:00:02.5Z")
        fills = b.on_bar(bar(2))
        g.on_fills(fills)
        self.assertEqual(len(fills), 1)
        self.assertEqual(o.status, OrderStatus.FILLED)
        self.assertEqual(L.position("s", "AAPL"), 10)
        self.assertEqual(g.pending("s", "AAPL"), 0)
        self.assertEqual(fills[0].ts, datetime(2026, 12, 11, 10, 0, 2, 500000))   # 15:00Z in engine time (ET)

    def test_no_double_count_and_rate_limit(self):
        f, clock = FakeAlpaca(), Clock()
        b = broker(f, clock)
        o = Order("s", "AAPL", Side.BUY, 5)
        b.submit(o)
        f.fill("alp-1", "5", "200", "5", "0", "2026-12-11T15:00:01Z")
        self.assertEqual(len(b.on_bar(bar(1))), 1)
        n_calls = len(f.calls)
        self.assertEqual(b.on_bar(bar(2)), [])           # within poll_seconds: no HTTP at all
        self.assertEqual(len(f.calls), n_calls)
        clock.t += 5
        self.assertEqual(b.on_bar(bar(3)), [])           # polled again, same activity not re-emitted
        acts_calls = [c for c in f.calls if c[1].endswith("/activities/FILL")]
        self.assertEqual(acts_calls[-1][2]["after"], "2026-12-11T15:00:00Z")   # 1s overlap, deduped by id
        self.assertEqual(acts_calls[-1][2]["direction"], "asc")

    def test_pagination_of_activities(self):
        f = FakeAlpaca()
        b = broker(f)
        o = Order("s", "AAPL", Side.BUY, 150)
        b.submit(o)
        for i in range(150):
            f.fill("alp-1", "1", "200", str(i + 1), str(149 - i), f"2026-12-11T15:{i // 60:02d}:{i % 60:02d}Z")
        self.assertEqual(len(b.on_bar(bar(1))), 150)
        pages = [c for c in f.calls if c[1].endswith("/activities/FILL")]
        self.assertEqual(len(pages), 2)
        self.assertEqual(pages[1][2]["page_token"], f.activities[99]["id"])

    def test_unknown_order_activity_ignored(self):
        f = FakeAlpaca()
        b = broker(f)
        f.fill("manual-trade", "3", "50", "3", "0", "2026-12-11T15:00:01Z", symbol="TSLA")
        self.assertEqual(b.on_bar(bar(1)), [])
        self.assertEqual(len(b.unknown_activities), 1)

    def test_expired_order_lands_in_cancels(self):
        f, clock = FakeAlpaca(), Clock()
        b = broker(f, clock)
        g, _ = gateway(b)
        (o,) = g.set_targets(CFG, {"AAPL": 10}, T)
        f.fill("alp-1", "4", "200", "4", "6", "2026-12-11T15:00:01Z")
        f.orders["alp-1"]["status"] = "expired"
        g.on_fills(b.on_bar(bar(1)))
        g.on_cancels(b.drain_cancels())
        self.assertEqual(o.status, OrderStatus.CANCELLED)
        self.assertEqual(g.pending("s", "AAPL"), 0)
        self.assertEqual(o.filled, 4)

    def test_cancel_calls_delete(self):
        f = FakeAlpaca()
        b = broker(f)
        o = Order("s", "AAPL", Side.BUY, 5)
        b.submit(o)
        b.cancel(o.id)
        self.assertEqual(f.calls[-1][0], "DELETE")
        self.assertTrue(f.calls[-1][1].endswith("/v2/orders/alp-1"))

    def test_positions_parsing_with_shorts(self):
        f = FakeAlpaca()
        f.positions = [{"symbol": "AAPL", "qty": "10", "side": "long"},
                       {"symbol": "TSLA", "qty": "-3", "side": "short"},
                       {"symbol": "SPY", "qty": "2.5", "side": "long"},
                       {"symbol": "QQQ", "qty": "4", "side": "short"}]
        self.assertEqual(broker(f).positions(), {"AAPL": 10.0, "TSLA": -3.0, "SPY": 2.5, "QQQ": -4.0})

    def test_reconcile_mismatch_stops_engine(self):
        class Hold(Strategy):
            def on_bar(self, b, ctx):
                return None

        f = FakeAlpaca()
        f.positions = [{"symbol": "AAPL", "qty": "7", "side": "long"}]
        cfg = StrategyConfig(name="h", path="", owner="t", stage="paper", symbols=["AAPL"])
        cfg.load = lambda: Hold("h", {})
        firm = FirmConfig(strategies={"h": cfg})
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(RuntimeError, "AAPL 0 vs 7"):
                Engine(firm, broker(f), Ledger(), mode="paper", state_dir=Path(d), alerts=Quiet())
            f.positions = []
            Engine(firm, broker(f), Ledger(), mode="paper", state_dir=Path(d), alerts=Quiet())  # matches: fine

    def test_parse_ts(self):
        self.assertEqual(parse_ts("2026-12-11T14:30:00.123456789Z"), datetime(2026, 12, 11, 14, 30, 0, 123456))
        self.assertEqual(parse_ts("2026-12-11T09:30:00-05:00"), datetime(2026, 12, 11, 14, 30))


def page(bars_by_sym, token=None):
    return {"bars": {s: [{"t": t, "o": p, "h": p + 1, "l": p - 1, "c": p, "v": 100, "n": 5, "vw": p}
                         for t, p in rows] for s, rows in bars_by_sym.items()},
            "next_page_token": token}


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"APCA_API_KEY_ID": "k", "APCA_API_SECRET_KEY": "s"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_fetch_bars_pagination(self):
        f = FakeAlpaca()
        f.bar_pages = [page({"AAPL": [("2026-12-09T05:00:00Z", 200)]}, token="tok"),
                       page({"AAPL": [("2026-12-10T05:00:00Z", 201)], "MSFT": [("2026-12-10T05:00:00Z", 400)]})]
        out = fetch_bars(["AAPL", "MSFT"], "1Day", datetime(2026, 12, 1), http=f)
        self.assertEqual([b.close for b in out["AAPL"]], [200, 201])
        self.assertEqual(len(out["MSFT"]), 1)
        self.assertEqual(f.calls[1][2]["page_token"], "tok")
        p = f.calls[0][2]
        self.assertEqual((p["symbols"], p["timeframe"], p["feed"], p["adjustment"], p["limit"]),
                         ("AAPL,MSFT", "1Day", "iex", "all", 10000))
        self.assertEqual(p["start"], "2026-12-01T05:00:00Z")      # naive = engine time (US/Eastern)
        self.assertEqual(out["AAPL"][0].ts, datetime(2026, 12, 9, 16))   # daily bars stamped at the close
        self.assertEqual(f.calls[0][1], "https://data.alpaca.markets/v2/stocks/bars")

    def test_record_appends_only_new(self):
        with tempfile.TemporaryDirectory() as d:
            f = FakeAlpaca()
            f.bar_pages = [page({"AAPL": [("2026-12-09T05:00:00Z", 200), ("2026-12-10T05:00:00Z", 201)]})]
            self.assertEqual(record(["AAPL"], "1Day", d, start=datetime(2026, 12, 1), http=f,
                                    now=datetime(2026, 12, 10, 22)), {"AAPL": 2})
            # second call: the API returns an overlapping bar plus a new one
            f.bar_pages = [page({"AAPL": [("2026-12-10T05:00:00Z", 201), ("2026-12-11T05:00:00Z", 202)]})]
            self.assertEqual(record(["AAPL"], "1Day", d, http=f, now=datetime(2026, 12, 11, 22)), {"AAPL": 1})
            rows = (Path(d) / "AAPL.csv").read_text().strip().splitlines()
            self.assertEqual(len(rows), 4)                        # header + 3 bars, no duplicate
            # last stored bar is 2026-12-10 16:00 ET; ask for anything after it
            self.assertEqual(f.calls[-1][2]["start"], "2026-12-10T21:00:01Z")

    def test_poll_bars_yields_each_once_then_stops(self):
        f = FakeAlpaca()
        f.bar_pages = [page({"AAPL": [("2026-12-11T15:00:00Z", 200)]}),
                       page({"AAPL": [("2026-12-11T15:00:00Z", 200), ("2026-12-11T15:01:00Z", 201)],
                             "MSFT": [("2026-12-11T15:01:00Z", 400)]}),
                       page({"AAPL": [("2026-12-11T15:01:00Z", 201)]})]
        sleeps = []
        polls = {"n": 0}

        def stop():
            return len(f.calls) >= 3 and polls["n"] > 0

        def sleep(s):
            sleeps.append(s)
            polls["n"] = len(f.calls)

        got = list(poll_bars(["AAPL", "MSFT"], "1Min", datetime(2026, 12, 11, 9, 59), every=5, http=f,
                             sleep=sleep, stop=stop))
        # 15:00Z = 10:00 ET; a one-minute bar is stamped when it completes (10:01)
        self.assertEqual([(b.symbol, b.ts.hour, b.ts.minute) for b in got],
                         [("AAPL", 10, 1), ("AAPL", 10, 2), ("MSFT", 10, 2)])
        self.assertEqual(sleeps, [5, 5])


if __name__ == "__main__":
    unittest.main()
