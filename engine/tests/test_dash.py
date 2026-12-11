import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from mtc.dash.server import serve_in_thread
from mtc.ledger import Ledger
from mtc.types import Fill, Side

D1, D2 = datetime(2026, 12, 9, 15), datetime(2026, 12, 10, 15)

CONFIG = """
[firm]
firm_daily_loss_limit = 1000.0

[strategy.a]
path = "x:Y"
owner = "alice"
stage = "paper"
limits = { max_position = 50, max_order_qty = 50, max_gross = 2000, daily_loss_limit = 100 }

[strategy.b]
path = "x:Y"
owner = "bob"
stage = "live"
limits = { max_gross = 1000, daily_loss_limit = 100 }
"""


class DashTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._hook = os.environ.pop("MTC_DISCORD_WEBHOOK", None)   # never alert a real channel from tests
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.state = d / "state"
        (d / "allocations.toml").write_text(CONFIG)
        L = Ledger(d / "paper.db", mode="paper")
        L.record_fill(Fill("o1", "a", "X", Side.BUY, 10, 100.0, 1.0, D1))
        L.record_fill(Fill("o2", "a", "X", Side.SELL, 4, 110.0, 1.0, D2))   # realized +40
        L.record_fill(Fill("o3", "b", "Y", Side.BUY, 5, 50.0, 0.0, D2))
        L.record_fill(Fill("o4", "b", "Y", Side.SELL, 5, 40.0, 0.0, D2))    # realized -50
        L.db.execute("INSERT INTO marks VALUES (?,?,?)", ("2026-12-09", "a", 50.0))
        L.event("b", "halt", "down $50 today", D2)
        L.event("a", "reject", {"reason": "position <b>limit</b>"}, D2)
        L.db.execute("INSERT INTO marks VALUES (?,?,?)", ("2026-12-10", "b", -50.0))   # close covers b's fills
        L.set_meta("last_ts", D2.isoformat())
        L.db.close()
        cls.dbs = {"paper": d / "paper.db", "live": d / "live.db"}      # live.db doesn't exist
        cls.cfg = d / "allocations.toml"
        cls.srv, _ = serve_in_thread(cls.dbs, cls.state, cls.cfg, "127.0.0.1", 0, None)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.tsrv, _ = serve_in_thread(cls.dbs, cls.state, cls.cfg, "127.0.0.1", 0, "s3cret")
        cls.turl = f"http://127.0.0.1:{cls.tsrv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        for s in (cls.srv, cls.tsrv):
            s.shutdown()
            s.server_close()
        cls.tmp.cleanup()
        if cls._hook is not None:
            os.environ["MTC_DISCORD_WEBHOOK"] = cls._hook

    def call(self, url, method="GET", body=None, token=None):
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if r.headers.get_content_type() == "application/json" else raw.decode())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}")

    def test_summary_numbers(self):
        st, d = self.call(self.url + "/api/summary")
        self.assertEqual(st, 200)
        P = d["ledgers"]["paper"]
        self.assertEqual(P["asof"], "2026-12-10")
        a = next(s for s in P["strategies"] if s["name"] == "a")
        # realized 40 + unrealized 6 x (110 - 100) - fees 2
        self.assertAlmostEqual(a["pnl"], 98.0)
        self.assertEqual(a["pnl_source"], "last")               # fills after the last mark
        self.assertAlmostEqual(a["pnl_today"], 48.0)            # minus yesterday's mark of 50
        self.assertEqual(a["positions"][0]["symbol"], "X")
        self.assertAlmostEqual(a["positions"][0]["qty"], 6)
        self.assertAlmostEqual(a["gross_pct"], 33.0)             # $660 of $2,000
        self.assertEqual(a["loss_pct"], 0.0)
        self.assertEqual(a["owner"], "alice")
        self.assertEqual(a["fills_today"], 1)
        b = next(s for s in P["strategies"] if s["name"] == "b")
        self.assertAlmostEqual(b["pnl_today"], -50.0)
        self.assertEqual(b["pnl_source"], "close")
        self.assertAlmostEqual(b["loss_pct"], 50.0)
        self.assertEqual(b["halted"], "down $50 today")
        self.assertAlmostEqual(P["totals"]["pnl"], 48.0)
        L = d["ledgers"]["live"]
        self.assertFalse(L["exists"])
        self.assertEqual([s["name"] for s in L["strategies"]], ["b"])   # live-stage strategy listed from config
        self.assertFalse(d["killed_all"])

    def test_equity_fills_events(self):
        st, d = self.call(self.url + "/api/equity?db=paper&strategy=a")
        self.assertEqual((st, d["equity"]), (200, [["2026-12-09", 50.0]]))
        st, d = self.call(self.url + "/api/fills?db=paper&limit=2")
        self.assertEqual(st, 200)
        self.assertEqual(len(d["fills"]), 2)
        st, d = self.call(self.url + "/api/fills?db=paper&limit=nonsense")
        self.assertEqual(st, 200)
        st, d = self.call(self.url + "/api/events?db=paper")
        self.assertEqual({e["kind"] for e in d["events"]}, {"halt", "reject"})
        st, d = self.call(self.url + "/api/fills?db=live")
        self.assertEqual((st, d["fills"]), (200, []))           # missing ledger is fine

    def test_errors(self):
        self.assertEqual(self.call(self.url + "/nope")[0], 404)
        self.assertEqual(self.call(self.url + "/api/nope")[0], 404)
        self.assertEqual(self.call(self.url + "/api/fills?db=secret")[0], 404)
        self.assertEqual(self.call(self.url + "/api/equity?db=paper")[0], 400)

    def test_index_html(self):
        st, body = self.call(self.url + "/")
        self.assertEqual(st, 200)
        self.assertIn("KILL ALL TRADING", body)

    def test_post_refused_without_server_token(self):
        st, d = self.call(self.url + "/api/kill", "POST", {"strategy": "a"})
        self.assertEqual(st, 403)
        self.assertIn("MTC_DASH_TOKEN", d["error"])
        self.assertFalse((self.state / "KILL.a").exists())

    def test_get_needs_token_when_set(self):
        self.assertEqual(self.call(self.turl + "/api/summary")[0], 401)
        self.assertEqual(self.call(self.turl + "/api/summary", token="wrong")[0], 401)
        self.assertEqual(self.call(self.turl + "/api/summary", token="s3cret")[0], 200)
        self.assertEqual(self.call(self.turl + "/")[0], 200)     # the page itself loads, then asks for the token

    def test_kill_and_unkill_with_token(self):
        self.assertEqual(self.call(self.turl + "/api/kill", "POST", {"strategy": "a"}, "wrong")[0], 401)
        st, d = self.call(self.turl + "/api/kill", "POST", {"strategy": "a", "reason": "test"}, "s3cret")
        self.assertEqual(st, 200)
        self.assertTrue((self.state / "KILL.a").exists())
        st, d = self.call(self.turl + "/api/summary", token="s3cret")
        self.assertTrue(next(s for s in d["ledgers"]["paper"]["strategies"] if s["name"] == "a")["killed"])
        self.call(self.turl + "/api/unkill", "POST", {"strategy": "a"}, "s3cret")
        self.assertFalse((self.state / "KILL.a").exists())
        # whole firm
        self.call(self.turl + "/api/kill", "POST", {}, "s3cret")
        self.assertTrue((self.state / "KILL").exists())
        self.call(self.turl + "/api/unkill", "POST", {}, "s3cret")
        self.assertFalse((self.state / "KILL").exists())

    def test_rejects_unknown_or_malicious_strategy(self):
        st, _ = self.call(self.turl + "/api/kill", "POST", {"strategy": "../../etc/x"}, "s3cret")
        self.assertEqual(st, 400)
        st, _ = self.call(self.turl + "/api/kill", "POST", ["not", "an", "object"], "s3cret")
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()
