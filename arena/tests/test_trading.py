import math
import unittest

from arena import markets, scoring
from arena.core import ArenaError, Book, OrderRejected, fill_price, risk_reason
from arena.security import ValidationError
from arena.tests.util import live_challenge, new_arena, user


class Paths(unittest.TestCase):
    def test_same_seed_same_paths_and_shape(self):
        a, reveal = markets.generate(42, 120)
        b, _ = markets.generate(42, 120)
        c, _ = markets.generate(43, 120)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(sorted(a), sorted(markets.SYMBOLS))
        for sym, path in a.items():
            self.assertEqual(len(path), 120)
            for o, h, lo, cl in path:
                self.assertTrue(0 < lo <= min(o, cl) + 0.011 and max(o, cl) - 0.011 <= h, (sym, o, h, lo, cl))
        self.assertEqual({s["symbol"] for s in reveal["stocks"]}, set(markets.STOCKS))
        self.assertEqual({s["process"] for s in reveal["stocks"]}, set(markets.ROLES))

    def test_the_pair_is_cointegrated(self):
        paths, reveal = markets.generate(11, 504)
        lead, follow, h = reveal["pair"]["lead"], reveal["pair"]["follow"], reveal["pair"]["hedge_ratio"]
        spread = [math.log(f[3]) - h * math.log(a[3]) for a, f in zip(paths[lead], paths[follow])]
        alone = [math.log(f[3]) for f in paths[follow]]
        sd = lambda xs: (sum((x - sum(xs) / len(xs)) ** 2 for x in xs) / len(xs)) ** 0.5     # noqa: E731
        self.assertLess(sd(spread), 0.05)                    # the spread stays in a narrow band...
        self.assertGreater(sd(alone), 2 * sd(spread))        # ...while the stock itself wanders


class Clock(unittest.TestCase):
    def setUp(self):
        self.arena, self.clock, cleanup = new_arena()
        self.addCleanup(cleanup)

    def test_no_future_bars(self):
        cid = self.arena.create_challenge("Later", 30, 10, self.clock.now + 100, seed=1)
        with self.assertRaises(markets.FutureBarError):
            self.arena.bars(cid, 0)                          # not started: nothing at all
        self.clock.tick(100 + 35)                            # bars 0..3 are out
        got = self.arena.bars(cid, 0)
        self.assertEqual(got["index"], 3)
        self.assertTrue(all(len(v) == 4 for v in got["bars"].values()))
        self.assertEqual(len(self.arena.bars(cid, 3)["bars"]["A"]), 1)
        for ahead in (4, 5, 29, 10 ** 6):
            with self.assertRaises(markets.FutureBarError):
                self.arena.bars(cid, ahead)
        src = self.arena.source(self.arena.challenge(cid))
        with self.assertRaises(markets.FutureBarError):
            src.bars(self.clock.now, 0, end=4)
        with self.assertRaises(markets.FutureBarError):
            src.bar("A", 4, self.clock.now)
        self.clock.tick(10)
        self.assertEqual(len(self.arena.bars(cid, 4)["bars"]["A"]), 1)

    def test_nothing_secret_in_public_views_until_the_end(self):
        cid = live_challenge(self.arena, self.clock, days=20, seed=987654321012345)
        u = user(self.arena, "alice")
        self.arena.join(u, cid)
        ch = self.arena.challenge(cid)
        for view in (self.arena.state(u, cid), self.arena.list_challenges(u), self.arena.leaderboard(u, cid)):
            text = repr(view)
            self.assertNotIn(ch["seed"], text)
            self.assertNotIn("cointegrated", text)
            self.assertNotIn("mean_revert", text)
        self.assertIsNone(self.arena.leaderboard(u, cid)["reveal"])
        self.clock.tick(20 * 10 + 1)
        board = self.arena.leaderboard(u, cid)
        self.assertTrue(board["ended"])
        self.assertEqual(len(board["reveal"]["stocks"]), 8)


class Trading(unittest.TestCase):
    def setUp(self):
        self.arena, self.clock, cleanup = new_arena()
        self.addCleanup(cleanup)
        self.cid = live_challenge(self.arena, self.clock, days=30)
        self.u = user(self.arena, "alice")
        self.arena.join(self.u, self.cid)
        self.paths = self.arena.paths(self.cid)

    def acct(self):
        return self.arena.state(self.u, self.cid)["account"]

    def test_market_order_fills_at_next_open_plus_spread(self):
        self.clock.tick(35)                                  # bar 3 is the newest
        order = self.arena.place_order(self.u, self.cid, "A", "buy", 100)
        self.assertEqual(order["placed_index"], 3)
        self.arena.advance(self.cid)                         # the tick runs, but no new bar: nothing may fill
        a = self.acct()
        self.assertEqual(a["fills"], [])
        self.assertEqual(a["cash"], 100_000)
        self.assertEqual(a["orders"][0]["status"], "open")
        self.clock.tick(10)                                  # bar 4 arrives
        self.arena.advance(self.cid)
        a = self.acct()
        fill = a["fills"][0]
        open4 = self.paths["A"][4][0]
        self.assertEqual(fill["idx"], 4)
        self.assertAlmostEqual(fill["price"], open4 * 1.0005, places=4)         # 5 bps half-spread, against the buyer
        self.assertNotAlmostEqual(fill["price"], self.paths["A"][3][3] * 1.0005, places=4)   # not the stale close
        self.assertAlmostEqual(fill["commission"], 100 * fill["price"] * 0.0001, places=4)   # 1 bp
        self.assertAlmostEqual(a["cash"], 100_000 - 100 * fill["price"] - fill["commission"], places=2)
        self.assertEqual(a["positions"][0]["qty"], 100)
        self.assertAlmostEqual(a["equity"], a["cash"] + 100 * self.paths["A"][4][3], places=2)

    def test_sell_pays_the_spread_too_and_shorting_works(self):
        self.arena.place_order(self.u, self.cid, "B", "sell", 50)
        self.clock.tick(10)
        a = self.acct()
        self.assertAlmostEqual(a["fills"][0]["price"], self.paths["B"][1][0] * 0.9995, places=4)
        self.assertEqual(a["positions"][0]["qty"], -50)
        self.assertGreater(a["cash"], 100_000)

    def test_fills_do_not_depend_on_when_the_tick_runs(self):
        """A server that was down for three bars still fills at the bar after the order."""
        self.arena.place_order(self.u, self.cid, "C", "buy", 10)
        self.clock.tick(35)
        self.arena.advance(self.cid)
        fill = self.acct()["fills"][0]
        self.assertEqual(fill["idx"], 1)
        self.assertAlmostEqual(fill["price"], self.paths["C"][1][0] * 1.0005, places=4)
        self.assertEqual(self.arena.db.one("SELECT COUNT(*) n FROM equity")["n"], 4)     # bars 0-3 marked

    def test_limit_order(self):
        last = self.paths["A"][0][3]
        far = self.arena.place_order(self.u, self.cid, "A", "buy", 10, "limit", round(last * 0.5, 2))
        near = self.arena.place_order(self.u, self.cid, "A", "buy", 10, "limit", round(last * 1.5, 2))
        self.clock.tick(10)
        a = self.acct()
        by_id = {o["id"]: o for o in a["orders"]}
        self.assertEqual(by_id[far["id"]]["status"], "open")
        self.assertEqual(by_id[near["id"]]["status"], "filled")
        self.assertAlmostEqual(a["fills"][0]["price"], self.paths["A"][1][0] * 1.0005, places=4)   # never worse than the open
        self.arena.cancel_order(self.u, self.cid, far["id"])
        self.assertEqual({o["id"]: o for o in self.acct()["orders"]}[far["id"]]["status"], "cancelled")
        self.assertIsNone(fill_price({"side": "buy", "type": "limit", "limit_price": 9.0}, (10, 11, 9.5, 10.5), 0.0005))
        self.assertEqual(fill_price({"side": "sell", "type": "limit", "limit_price": 10.8}, (10, 11, 9.5, 10.5), 0.0), 10.8)

    def test_input_validation(self):
        bad = [("ZZZ", "buy", 1), ("INDEX", "buy", 1), ("A", "hold", 1), ("A", "buy", 0), ("A", "buy", -5), ("A", "buy", 1.5),
               ("A", "buy", 10 ** 7), ("A", "buy", "10"), ("A'; DROP TABLE orders;--", "buy", 1), (None, "buy", 1), ("A", "buy", True)]
        for sym, side, qty in bad:
            with self.assertRaises(ValidationError, msg=(sym, side, qty)):
                self.arena.place_order(self.u, self.cid, sym, side, qty)
        for price in (None, 0, -1, "5", float("nan"), 10 ** 9):
            with self.assertRaises(ValidationError):
                self.arena.place_order(self.u, self.cid, "A", "buy", 1, "limit", price)
        with self.assertRaises(ValidationError):
            self.arena.place_order(self.u, self.cid, "A", "buy", 1, "stop")
        self.assertEqual(self.arena.db.one("SELECT COUNT(*) n FROM orders")["n"], 0)

    def test_position_limit(self):
        px = self.paths["A"][0][3]
        with self.assertRaises(OrderRejected) as e:
            self.arena.place_order(self.u, self.cid, "A", "buy", int(120_000 / px))
        self.assertIn("one stock", str(e.exception))

    def test_must_join_and_must_be_live(self):
        bob = user(self.arena, "bob")
        with self.assertRaises(ArenaError):
            self.arena.place_order(bob, self.cid, "A", "buy", 1)
        later = self.arena.create_challenge("Later", 30, 10, self.clock.now + 500, seed=3)
        self.arena.join(bob, later)
        with self.assertRaises(OrderRejected):
            self.arena.place_order(bob, later, "A", "buy", 1)
        self.clock.tick(29 * 10 + 1)                         # the last bar of the first challenge
        with self.assertRaises(OrderRejected):
            self.arena.place_order(self.u, self.cid, "A", "buy", 1)

    def test_open_orders_are_cancelled_at_the_end(self):
        o = self.arena.place_order(self.u, self.cid, "A", "buy", 1, "limit", 0.01)
        self.clock.tick(30 * 10 + 1)
        self.arena.advance(self.cid)
        self.assertEqual(self.acct()["orders"][0]["status"], "cancelled")
        with self.assertRaises(ArenaError):
            self.arena.cancel_order(self.u, self.cid, o["id"])
        with self.assertRaises(ArenaError):
            self.arena.join(user(self.arena, "late"), self.cid)

    def test_users_cannot_touch_each_others_orders(self):
        o = self.arena.place_order(self.u, self.cid, "A", "buy", 1)
        bob = user(self.arena, "bob")
        self.arena.join(bob, self.cid)
        with self.assertRaises(ArenaError):
            self.arena.cancel_order(bob, self.cid, o["id"])
        self.assertEqual(self.acct()["orders"][0]["status"], "open")
        self.assertEqual(self.arena.state(bob, self.cid)["account"]["orders"], [])


class Leverage(unittest.TestCase):
    def setUp(self):
        self.arena, self.clock, cleanup = new_arena()
        self.addCleanup(cleanup)
        self.cid = live_challenge(self.arena, self.clock, days=30, max_position=10.0)   # so only leverage binds
        self.u = user(self.arena, "alice")
        self.arena.join(self.u, self.cid)
        self.px = {s: self.arena.paths(self.cid)[s][0][3] for s in markets.STOCKS}

    def shares(self, sym, dollars):
        return int(dollars / self.px[sym])

    def test_order_over_the_gross_limit_is_refused(self):
        with self.assertRaises(OrderRejected) as e:
            self.arena.place_order(self.u, self.cid, "A", "buy", self.shares("A", 210_000))
        self.assertIn("limit is 2x", str(e.exception))
        with self.assertRaises(OrderRejected):               # shorts count toward gross exposure too
            self.arena.place_order(self.u, self.cid, "A", "sell", self.shares("A", 210_000))
        self.assertEqual(self.arena.db.one("SELECT COUNT(*) n FROM orders")["n"], 0)
        self.arena.place_order(self.u, self.cid, "A", "buy", self.shares("A", 190_000))      # under 2x is fine

    def test_limit_is_enforced_again_at_the_fill(self):
        """Two orders that each pass alone cannot both fill."""
        self.arena.place_order(self.u, self.cid, "A", "buy", self.shares("A", 150_000))
        self.arena.place_order(self.u, self.cid, "B", "sell", self.shares("B", 150_000))
        self.clock.tick(10)
        a = self.arena.state(self.u, self.cid)["account"]
        status = {o["symbol"]: o for o in a["orders"]}
        self.assertEqual(status["A"]["status"], "filled")
        self.assertEqual(status["B"]["status"], "rejected")
        self.assertIn("limit is 2x", status["B"]["reason"])
        self.assertLessEqual(a["leverage"], 2.0)
        with self.assertRaises(OrderRejected):               # long + short would be 3x gross
            self.arena.place_order(self.u, self.cid, "B", "sell", self.shares("B", 150_000))
        self.arena.place_order(self.u, self.cid, "A", "sell", self.shares("A", 100_000))     # cutting risk is always allowed

    def test_risk_rules_directly(self):
        marks = {"A": 100.0, "B": 50.0}
        book = Book(100_000.0)
        self.assertIsNone(risk_reason(book, marks, "A", 1900, 100.0, 0, 2.0, 10.0))
        self.assertIn("gross", risk_reason(book, marks, "A", 2100, 100.0, 0, 2.0, 10.0))
        self.assertIn("one stock", risk_reason(book, marks, "A", 1100, 100.0, 0, 2.0, 1.0))
        book.apply("A", 1900, 100.0, 0)
        marks["A"] = 60.0                                    # a loss: equity 24k, gross 114k, far over the limit
        self.assertIsNone(risk_reason(book, marks, "A", -500, 60.0, 0, 2.0, 10.0))      # reducing passes
        self.assertIsNotNone(risk_reason(book, marks, "B", 10, 50.0, 0, 2.0, 10.0))     # adding does not
        self.assertIsNotNone(risk_reason(book, marks, "A", -5000, 60.0, 0, 2.0, 10.0))  # flipping short is new risk

    def test_book_average_cost(self):
        b = Book(1000.0)
        b.apply("A", 10, 10.0, 1.0)
        b.apply("A", 10, 20.0, 1.0)
        self.assertEqual(b.pos["A"], (20, 15.0))
        b.apply("A", -5, 30.0, 0.0)
        self.assertEqual(b.pos["A"], (15, 15.0))
        b.apply("A", -25, 30.0, 0.0)
        self.assertEqual(b.pos["A"], (-10, 30.0))
        b.apply("A", 10, 30.0, 0.0)
        self.assertNotIn("A", b.pos)
        self.assertAlmostEqual(b.cash, 1000 - 100 - 200 - 2 + 150 + 750 - 300)

    def test_margin_call_liquidates(self):
        self.arena.place_order(self.u, self.cid, "B", "buy", 1, "limit", 0.01)
        c = self.arena.db.conn()
        aid = self.arena.db.one("SELECT id FROM accounts")["id"]
        with self.arena.db.lock:                             # plant a position far past 3x gross
            c.execute("INSERT INTO positions (account_id, symbol, qty, avg_cost) VALUES (?,?,?,?)", (aid, "A", self.shares("A", 900_000), self.px["A"]))
            c.execute("UPDATE accounts SET cash = ? WHERE id = ?", (100_000 - self.shares("A", 900_000) * self.px["A"], aid))
            c.commit()
        self.clock.tick(10)
        a = self.arena.state(self.u, self.cid)["account"]
        self.assertEqual(a["positions"], [])
        self.assertTrue(a["liquidated"])
        self.assertEqual(a["fills"][0]["kind"], "liquidation")
        self.assertEqual(a["orders"][0]["status"], "cancelled")


class Scoring(unittest.TestCase):
    def test_metrics(self):
        m = scoring.metrics(100.0, [110.0, 99.0, 120.0])
        rets = [0.10, -0.10, 120 / 99 - 1]
        mean = sum(rets) / 3
        sd = (sum((r - mean) ** 2 for r in rets) / 2) ** 0.5
        self.assertAlmostEqual(m["ret"], 0.20)
        self.assertAlmostEqual(m["sharpe"], mean / sd * math.sqrt(252))
        self.assertAlmostEqual(m["max_drawdown"], 0.10)
        self.assertTrue(0.5 < m["psr"] < 1.0)
        self.assertEqual(m["days"], 3)

    def test_flat_and_empty_accounts(self):
        for eq in ([], [100.0] * 5):
            m = scoring.metrics(100.0, eq)
            self.assertEqual((m["ret"], m["sharpe"], m["max_drawdown"], m["psr"]), (0.0, 0.0, 0.0, None))
        self.assertAlmostEqual(scoring.max_drawdown(100.0, [50.0, 200.0, 100.0]), 0.5)
        self.assertEqual(scoring.metrics(100.0, [0.0, 0.0])["ret"], -1.0)      # a wiped-out account does not divide by zero

    def test_skill_rank_is_not_return_rank(self):
        steady = [100 * 1.002 ** i * (1 + 0.0005 * (-1) ** i) for i in range(1, 61)]      # +12%, smooth
        wild, x = [], 100.0
        for i in range(60):
            x *= 1.25 if i % 2 == 0 else 0.815                                           # +50%, violent
            wild.append(x)
        rows = []
        for name, eq, trades, active in (("Steady", steady, 12, 60), ("Gambler", wild, 12, 60), ("Lucky Once", [100.0] * 59 + [300.0], 1, 1),
                                         ("Idle", [100.0] * 60, 0, 0)):
            rows.append({**scoring.metrics(100.0, eq), "name": name, "trades": trades, "active_days": active, "staff": False})
        rows.append({**scoring.metrics(100.0, [x * 2 for x in steady]), "name": "Boss", "trades": 50, "active_days": 60, "staff": True})
        board = scoring.rank(rows, min_trades=5, min_active_days=6)
        by = {r["name"]: r for r in board}
        self.assertGreater(by["Gambler"]["ret"], by["Steady"]["ret"])          # the gambler made more money...
        self.assertEqual(by["Steady"]["rank"], 1)                               # ...but ranks below the steady trader
        self.assertEqual(by["Gambler"]["rank"], 2)
        self.assertGreater(by["Steady"]["psr"], by["Gambler"]["psr"])
        for name in ("Lucky Once", "Idle", "Boss"):                             # best return of all, still unranked
            self.assertIsNone(by[name]["rank"])
            self.assertFalse(by[name]["qualified"])
        self.assertEqual([r["name"] for r in board[:2]], ["Steady", "Gambler"])
        self.assertIn("5 trades", by["Lucky Once"]["note"])

    def test_board_hides_positions_until_the_end(self):
        arena, clock, cleanup = new_arena()
        self.addCleanup(cleanup)
        cid = live_challenge(arena, clock, days=20, min_trades=1, min_active_days=1)
        alice, bob = user(arena, "alice"), user(arena, "bob")
        arena.join(alice, cid)
        arena.join(bob, cid)
        arena.place_order(alice, cid, "A", "buy", 100)
        clock.tick(50)
        board = arena.leaderboard(bob, cid)
        self.assertEqual(len(board["rows"]), 2)
        for row in board["rows"]:
            for secret in ("positions", "curve", "equity", "username", "user_id"):
                self.assertNotIn(secret, row)
        mine = [r for r in board["rows"] if r["you"]]
        self.assertEqual([r["name"] for r in mine], ["Player bob"])
        self.assertEqual(next(r for r in board["rows"] if not r["you"])["rank"], 1)
        self.assertNotIn("positions", repr(arena.state(bob, cid)["challenge"]))
        clock.tick(200)
        board = arena.leaderboard(bob, cid)
        top = board["rows"][0]
        self.assertEqual(top["positions"], [{"symbol": "A", "qty": 100}])
        self.assertTrue(top["curve"])
        self.assertNotIn("username", top)
        arena.set_disabled(alice["id"], True)                # a disabled user disappears from the board
        self.assertEqual([r["name"] for r in arena.leaderboard(bob, cid)["rows"]], ["Player bob"])


if __name__ == "__main__":
    unittest.main()
