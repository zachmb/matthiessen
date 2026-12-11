import csv
import io
import os
import re
import unittest

from arena import markets
from arena.server import STATIC_DIR
from arena.tests.util import PASSWORD, Client, ServerCase, live_challenge, user


class Http(ServerCase, unittest.TestCase):
    def setUp(self):
        self.start()
        self.addCleanup(self.stop)

    def test_security_headers_on_every_kind_of_response(self):
        c = self.client()
        for path in ("/", "/login", "/static/common.js", "/api/me", "/api/challenges", "/nope"):
            res = c.get(path)
            csp = res.getheader("Content-Security-Policy")
            self.assertIn("default-src 'self'", csp, path)
            self.assertIn("script-src 'self'", csp)
            self.assertNotIn("unsafe-inline", csp)
            self.assertNotIn("unsafe-eval", csp)
            self.assertEqual(res.getheader("X-Frame-Options"), "DENY")
            self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(res.getheader("Referrer-Policy"), "no-referrer")
            self.assertNotIn("Python", res.getheader("Server") or "")

    def test_cookie_flags(self):
        res = Client(self.port).hello()
        self.assertIn("HttpOnly", res.set_cookie)
        self.assertIn("SameSite=Lax", res.set_cookie)
        self.assertIn("Path=/", res.set_cookie)
        self.assertNotIn("Secure", res.set_cookie)           # this server was started with insecure cookies

    def test_post_without_csrf_is_403(self):
        user(self.arena, "alice")
        c = self.client()
        body = {"username": "alice", "password": PASSWORD}
        self.assertEqual(c.post("/api/login", body, csrf=False).status, 403)
        self.assertEqual(c.post("/api/login", body, headers={"X-CSRF-Token": "0" * 64}, csrf=False).status, 403)
        other = self.client()                                # a token from a different browser does not work either
        self.assertEqual(c.post("/api/login", body, headers={"X-CSRF-Token": other.csrf}, csrf=False).status, 403)
        self.assertEqual(Client(self.port).post("/api/login", body).status, 403)     # no cookie at all
        self.assertEqual(c.post("/api/login", body, headers={"Origin": "https://evil.example"}).status, 403)
        self.assertEqual(self.arena.db.one("SELECT COUNT(*) n FROM sessions")["n"], 0)
        self.assertEqual(c.post("/api/login", body).status, 200)

    def test_csrf_on_authenticated_posts_and_token_rotation(self):
        c = self.client()
        before = c.cookie
        user(self.arena, "alice")
        self.assertEqual(c.post("/api/login", {"username": "alice", "password": PASSWORD}).status, 200)
        self.assertNotEqual(c.cookie, before)                # a new session id at login
        cid = live_challenge(self.arena, self.clock)
        self.assertEqual(c.post(f"/api/challenges/{cid}/join", csrf=False).status, 403)
        self.assertEqual(c.post("/api/logout", csrf=False).status, 403)
        self.assertEqual(c.get("/api/me").data["user"]["username"], "alice")
        self.assertEqual(c.post(f"/api/challenges/{cid}/join").status, 200)
        old_cookie, old_csrf = c.cookie, c.csrf
        self.assertEqual(c.post("/api/logout").status, 200)
        stale = Client(self.port)
        stale.cookie, stale.csrf = old_cookie, old_csrf
        self.assertEqual(stale.get("/api/challenges").status, 401)       # the old session is dead on the server

    def test_everything_but_landing_login_signup_needs_a_session(self):
        c = self.client()
        cid = live_challenge(self.arena, self.clock)
        for path in ("/api/challenges", f"/api/challenges/{cid}/state", f"/api/challenges/{cid}/bars", f"/api/challenges/{cid}/leaderboard",
                     "/api/results", "/api/admin/overview", f"/api/admin/challenges/{cid}/standings.csv"):
            self.assertEqual(c.get(path).status, 401, path)
        for path in (f"/api/challenges/{cid}/join", f"/api/challenges/{cid}/orders", "/api/admin/invites", "/api/admin/challenges"):
            self.assertEqual(c.post(path, {}).status, 401, path)
        for page in ("/challenges", "/trade", "/leaderboard", "/results", "/admin"):
            res = c.get(page)
            self.assertEqual((res.status, res.getheader("Location")), (302, "/login"), page)
        for page in ("/", "/login", "/signup"):
            self.assertEqual(c.get(page).status, 200)

    def test_admin_endpoints_refuse_normal_users(self):
        c = self.logged_in("alice")
        cid = live_challenge(self.arena, self.clock)
        victim = user(self.arena, "bob")
        self.assertEqual(c.get("/api/admin/overview").status, 403)
        self.assertEqual(c.get(f"/api/admin/challenges/{cid}/standings").status, 403)
        self.assertEqual(c.get(f"/api/admin/challenges/{cid}/standings.csv").status, 403)
        self.assertEqual(c.post("/api/admin/invites", {"uses": 5}).status, 403)
        self.assertEqual(c.post("/api/admin/challenges", {"name": "x", "days": 30, "seconds_per_day": 1, "start_ts": 0}).status, 403)
        self.assertEqual(c.post(f"/api/admin/users/{victim['id']}/disable", {"disabled": True}).status, 403)
        self.assertEqual(c.get("/admin").status, 404)
        self.assertEqual(self.arena.db.one("SELECT COUNT(*) n FROM invites")["n"], 0)
        self.assertEqual(self.arena.db.one("SELECT disabled FROM users WHERE id = ?", (victim["id"],))["disabled"], 0)
        boss = self.logged_in("boss", role="admin")
        self.assertEqual(boss.get("/api/admin/overview").status, 200)
        self.assertEqual(boss.get("/admin").status, 200)
        self.assertEqual(boss.post(f"/api/admin/users/{victim['id']}/disable", {"disabled": True}).status, 200)
        me = self.arena.db.one("SELECT id FROM users WHERE username = 'boss'")["id"]
        self.assertEqual(boss.post(f"/api/admin/users/{me}/disable", {"disabled": True}).status, 403)

    def test_xss_script_display_name_rejected_and_user_text_never_becomes_html(self):
        boss = self.logged_in("boss", role="admin")
        code = boss.post("/api/admin/invites", {"uses": 5}).data["code"]
        c = self.client()
        payload = "<script>alert(1)</script>"
        res = c.post("/api/signup", {"invite": code, "username": "mallory", "display_name": payload, "password": PASSWORD})
        self.assertEqual(res.status, 400)
        self.assertNotIn("<script", res.text)                # the error does not echo it back
        res = c.post("/api/signup", {"invite": code, "username": payload, "display_name": "Mallory", "password": PASSWORD})
        self.assertEqual(res.status, 400)
        self.assertEqual(self.arena.db.one("SELECT COUNT(*) n FROM users")["n"], 1)
        # Text an admin may type freely (a challenge name) reaches browsers only as JSON...
        res = boss.post("/api/admin/challenges", {"name": "<img src=x onerror=alert(1)>", "days": 30, "seconds_per_day": 10, "start_ts": self.clock.now})
        self.assertEqual(res.status, 200)
        res = boss.get("/api/challenges")
        self.assertTrue(res.getheader("Content-Type").startswith("application/json"))
        self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(res.data["challenges"][0]["name"], "<img src=x onerror=alert(1)>")
        # ...the HTML pages are fixed files with no user data in them...
        for page in ("/", "/challenges", "/trade?c=1", "/leaderboard?c=1", "/admin"):
            self.assertNotIn("onerror", boss.get(page).text)
        # ...a path or query is never reflected...
        res = boss.get("/api/%3Cscript%3Ealert(1)%3C/script%3E?x=<script>")
        self.assertNotIn("script", res.text)
        # ...and the page scripts only ever write text nodes.
        for name in os.listdir(STATIC_DIR):
            if not name.endswith((".js", ".html", ".css")):
                continue
            with open(os.path.join(STATIC_DIR, name), encoding="utf-8") as f:
                src = f.read()
            if name.endswith(".js"):
                code_only = re.sub(r"/\*.*?\*/|//[^\n]*", "", src, flags=re.S)
                for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
                    self.assertNotIn(sink, code_only, f"{name} uses {sink}")
            if name.endswith(".html"):
                self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", src), f"{name} has an inline script")
                self.assertIsNone(re.search(r"\son\w+\s*=|\sstyle\s*=|javascript:", src), f"{name} has inline handlers or styles")
                self.assertNotIn("//cdn", src)

    def test_sql_injection_over_http(self):
        user(self.arena, "alice")
        c = self.client()
        for evil in ("' OR '1'='1' --", "alice'--", "x'; DROP TABLE users; --"):
            self.assertEqual(c.post("/api/login", {"username": evil, "password": evil}).status, 401)
        self.assertEqual(c.post("/api/login", {"username": "alice", "password": PASSWORD}).status, 200)
        cid = live_challenge(self.arena, self.clock)
        c.post(f"/api/challenges/{cid}/join")
        self.assertEqual(c.post(f"/api/challenges/{cid}/orders", {"symbol": "A' OR 1=1--", "side": "buy", "qty": 1}).status, 400)
        self.assertEqual(c.get(f"/api/challenges/{cid}/bars?from=0%20OR%201=1").status, 400)
        self.assertEqual(c.get("/api/challenges/1%20OR%201=1/state").status, 404)
        self.assertEqual(self.arena.db.one("SELECT COUNT(*) n FROM users")["n"], 1)

    def test_request_limits(self):
        c = self.logged_in("alice")
        self.assertEqual(c.post("/api/logout", raw=b'{"x":"' + b"a" * 20_000 + b'"}').status, 400)       # body too large
        self.assertEqual(c.post("/api/logout", raw=b"not json").status, 400)
        self.assertEqual(c.post("/api/logout", raw=b"[1,2]").status, 400)
        self.assertEqual(c.post("/api/logout", raw=b"{}", headers={"Content-Type": "text/plain"}).status, 400)
        self.assertEqual(c.get("/api/me?" + "a" * 3000).status, 414)
        self.assertEqual(c.get("/static/../core.py").status, 404)
        self.assertEqual(c.get("/static/%2e%2e/core.py").status, 404)
        self.assertEqual(c.get("/static/index.html").status, 404)
        self.assertEqual(c.get("/api/me").data["user"]["username"], "alice")     # none of that logged anyone out

    def test_login_rate_limit_over_http(self):
        user(self.arena, "alice")
        c = self.client()
        codes = [c.post("/api/login", {"username": "alice", "password": "wrong password!"}).status for _ in range(9)]
        self.assertEqual(codes, [401] * 8 + [429])
        self.assertEqual(c.post("/api/login", {"username": "alice", "password": PASSWORD}).status, 429)

    def test_future_bars_refused_over_http(self):
        c = self.logged_in("alice")
        cid = live_challenge(self.arena, self.clock)
        self.clock.tick(25)                                  # bars 0..2
        res = c.get(f"/api/challenges/{cid}/bars?from=0")
        self.assertEqual((res.status, res.data["index"], len(res.data["bars"]["A"])), (200, 2, 3))
        self.assertEqual(c.get(f"/api/challenges/{cid}/bars?from=2").status, 200)
        for ahead in (3, 4, 29, 99999):
            res = c.get(f"/api/challenges/{cid}/bars?from={ahead}")
            self.assertEqual(res.status, 403, ahead)
            self.assertNotIn("bars", res.data)
        self.assertEqual(c.get(f"/api/challenges/{cid}/bars?from=-1").status, 400)
        later = self.arena.create_challenge("Later", 30, 10, self.clock.now + 60, seed=5)
        self.assertEqual(c.get(f"/api/challenges/{later}/bars").status, 403)
        state = c.get(f"/api/challenges/{later}/state").data
        self.assertNotIn("prices", state)
        self.assertNotIn("seed", state["challenge"])
        self.assertNotIn("reveal", state["challenge"])


class SecureCookies(ServerCase, unittest.TestCase):
    secure_cookies = True

    def test_default_cookies_are_secure_and_host_locked(self):
        self.start()
        self.addCleanup(self.stop)
        res = Client(self.port).hello()
        self.assertTrue(res.set_cookie.startswith("__Host-arena_sid="))
        for flag in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/"):
            self.assertIn(flag, res.set_cookie)
        self.assertNotIn("Domain", res.set_cookie)
        self.assertIn("max-age", res.getheader("Strict-Transport-Security"))


class EndToEnd(ServerCase, unittest.TestCase):
    def test_a_whole_challenge(self):
        self.start()
        self.addCleanup(self.stop)
        boss = self.logged_in("boss", role="admin")

        # Founders: one invite good for two people, and a 30-day challenge starting in 20 seconds.
        code = boss.post("/api/admin/invites", {"uses": 2, "note": "fall cohort"}).data["code"]
        res = boss.post("/api/admin/challenges", {"name": "Fall 2026 #1", "days": 30, "seconds_per_day": 2, "start_ts": self.clock.now + 20,
                                                  "min_trades": 2, "min_active_days": 3})
        cid = res.data["id"]

        # Two recruits sign up; a third finds the code used up.
        ann, ben, cat = self.client(), self.client(), self.client()
        for c, name in ((ann, "ann"), (ben, "ben")):
            res = c.post("/api/signup", {"invite": code, "username": name, "display_name": f"{name.title()} Trader", "password": PASSWORD})
            self.assertEqual(res.status, 200, res.text)
            self.assertFalse(res.data["user"]["admin"])
            self.assertEqual(c.get("/trade?c=1").status, 200)
        self.assertEqual(cat.post("/api/signup", {"invite": code, "username": "cat", "display_name": "Cat Trader", "password": PASSWORD}).status, 400)

        listing = ann.get("/api/challenges").data["challenges"]
        self.assertEqual((listing[0]["name"], listing[0]["status"], listing[0]["joined"]), ("Fall 2026 #1", "upcoming", False))
        for c in (ann, ben):
            self.assertEqual(c.post(f"/api/challenges/{cid}/join").status, 200)
        self.assertEqual(ann.post(f"/api/challenges/{cid}/orders", {"symbol": "A", "side": "buy", "qty": 10}).status, 400)   # not started

        paths = self.arena.paths(cid)
        px = lambda sym, i, k=3: paths[sym][i][k]            # noqa: E731

        def step(n=1):
            self.clock.tick(2 * n)
            self.arena.advance_all()                         # what the clock thread does

        self.clock.tick(20.5)                                # bar 0
        self.arena.advance_all()
        state = ann.get(f"/api/challenges/{cid}/state").data
        self.assertEqual((state["challenge"]["status"], state["challenge"]["index"]), ("live", 0))
        self.assertEqual(state["prices"]["A"], px("A", 0))

        # Ann spreads small trades around; Ben bets nearly everything on one stock.
        for sym, side in (("A", "buy"), ("B", "sell"), ("C", "buy"), ("D", "sell")):
            res = ann.post(f"/api/challenges/{cid}/orders", {"symbol": sym, "side": side, "qty": int(20_000 / px(sym, 0))})
            self.assertEqual(res.status, 200, res.text)
        big = int(95_000 / px("E", 0))
        self.assertEqual(ben.post(f"/api/challenges/{cid}/orders", {"symbol": "E", "side": "buy", "qty": big}).status, 200)
        res = ben.post(f"/api/challenges/{cid}/orders", {"symbol": "F", "side": "buy", "qty": int(150_000 / px("F", 0))})
        self.assertEqual(res.status, 400)                    # over the limits
        self.assertIn("refused", res.data["error"])
        self.assertEqual(ann.get(f"/api/challenges/{cid}/state").data["account"]["fills"], [])     # nothing fills on the same bar

        step()                                               # bar 1: everything fills at its open
        a = ann.get(f"/api/challenges/{cid}/state").data["account"]
        self.assertEqual(len(a["fills"]), 4)
        for f in a["fills"]:
            self.assertEqual(f["idx"], 1)
            want = px(f["symbol"], 1, 0) * (1.0005 if f["side"] == "buy" else 0.9995)
            self.assertAlmostEqual(f["price"], want, places=4)
        b = ben.get(f"/api/challenges/{cid}/state").data["account"]
        self.assertEqual([(p["symbol"], p["qty"]) for p in b["positions"]], [("E", big)])
        self.assertAlmostEqual(b["equity"], b["cash"] + big * px("E", 1), places=2)

        step(10)                                             # bar 11
        self.assertEqual(ann.post(f"/api/challenges/{cid}/orders", {"symbol": "A", "side": "sell", "qty": 10, "type": "limit",
                                                                    "limit_price": round(px("A", 11) * 3, 2)}).status, 200)
        self.assertEqual(ben.post(f"/api/challenges/{cid}/orders", {"symbol": "E", "side": "sell", "qty": big // 2}).status, 200)
        self.assertEqual(ann.get(f"/api/challenges/{cid}/bars?from=12").status, 403)
        self.assertEqual(len(ann.get(f"/api/challenges/{cid}/bars?from=0").data["bars"]["INDEX"]), 12)

        # Mid-challenge board: both ranked, nobody's positions shown.
        board = ben.get(f"/api/challenges/{cid}/leaderboard").data
        self.assertFalse(board["ended"])
        self.assertIsNone(board["reveal"])
        self.assertEqual(sorted(r["name"] for r in board["rows"]), ["Ann Trader", "Ben Trader"])
        self.assertTrue(all("positions" not in r and "curve" not in r for r in board["rows"]))
        self.assertNotIn(self.arena.challenge(cid)["seed"], repr(board))

        step(25)                                             # past the end
        final = ann.get(f"/api/challenges/{cid}/leaderboard").data
        self.assertTrue(final["ended"])
        self.assertEqual(final["challenge"]["status"], "ended")
        rows = {r["name"]: r for r in final["rows"]}
        self.assertEqual(sorted(r["rank"] for r in rows.values()), [1, 2])
        self.assertEqual((rows["Ann Trader"]["trades"], rows["Ben Trader"]["trades"]), (4, 2))
        self.assertTrue(rows["Ann Trader"]["you"])
        self.assertEqual({p["symbol"] for p in rows["Ann Trader"]["positions"]}, {"A", "B", "C", "D"})
        self.assertEqual(rows["Ben Trader"]["positions"], [{"symbol": "E", "qty": big - big // 2}])
        self.assertEqual(final["rows"][0]["sharpe"], max(r["sharpe"] for r in final["rows"]))     # ranked by Sharpe
        # The final equity matches a by-hand mark of Ben's book.
        fills = self.arena.db.q("SELECT f.* FROM fills f JOIN accounts a ON a.id = f.account_id JOIN users u ON u.id = a.user_id "
                                "WHERE u.username = 'ben' ORDER BY f.id")
        cash = 100_000.0
        for f in fills:
            cash += (-1 if f["side"] == "buy" else 1) * f["qty"] * f["price"] - f["commission"]
        self.assertAlmostEqual(rows["Ben Trader"]["equity"], cash + (big - big // 2) * px("E", 29), places=1)
        self.assertAlmostEqual(rows["Ben Trader"]["ret"], rows["Ben Trader"]["equity"] / 100_000 - 1, places=6)
        self.assertEqual(fills[1]["idx"], 12)
        # The teaching moment: how the paths were made.
        self.assertEqual(len(final["reveal"]["stocks"]), 8)
        self.assertEqual(final["reveal"]["seed"], self.arena.challenge(cid)["seed"])
        self.assertIn(final["reveal"]["pair"]["lead"], markets.STOCKS)
        # Ann's unfilled limit order was cancelled; no orders after the bell.
        orders = ann.get(f"/api/challenges/{cid}/state").data["account"]["orders"]
        self.assertEqual(orders[0]["status"], "cancelled")
        self.assertEqual(ann.post(f"/api/challenges/{cid}/orders", {"symbol": "A", "side": "buy", "qty": 1}).status, 400)

        mine = ann.get("/api/results").data["results"]
        self.assertEqual((len(mine), mine[0]["rank"], mine[0]["players"]), (1, rows["Ann Trader"]["rank"], 2))

        # Founders: full standings and the CSV; then disable Ben.
        table = list(csv.DictReader(io.StringIO(boss.get(f"/api/admin/challenges/{cid}/standings.csv").text)))
        self.assertEqual(sorted(r["username"] for r in table), ["ann", "ben"])
        self.assertEqual(table[0]["rank"], "1")
        self.assertAlmostEqual(float(next(r for r in table if r["username"] == "ben")["return"]), rows["Ben Trader"]["ret"], places=5)
        self.assertEqual(ann.get(f"/api/admin/challenges/{cid}/standings.csv").status, 403)
        overview = boss.get("/api/admin/overview").data
        self.assertEqual([i["used"] for i in overview["invites"]], [2])
        ben_id = next(u["id"] for u in overview["users"] if u["username"] == "ben")
        self.assertEqual(boss.post(f"/api/admin/users/{ben_id}/disable", {"disabled": True}).status, 200)
        self.assertEqual(ben.get("/api/results").status, 401)
        self.assertEqual([r["name"] for r in ann.get(f"/api/challenges/{cid}/leaderboard").data["rows"]], ["Ann Trader"])


if __name__ == "__main__":
    unittest.main()
