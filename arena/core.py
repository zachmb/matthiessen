"""The arena itself: users, invites, challenges, the order book-keeping and the leaderboard.

No HTTP in here. `server.py` turns requests into calls on `Arena`; tests call it directly.
Fills happen only in `advance`, which is driven by the clock: an order placed while bar i is
the newest bar can fill no earlier than bar i+1, at that bar's open plus the spread.
"""
from __future__ import annotations

import csv
import io
import json
import secrets
import sqlite3
import time
from collections import defaultdict

from . import markets, scoring, security
from .db import DB
from .security import ValidationError

SESSION_TTL = 7 * 24 * 3600
MAX_QTY = 100_000
MAX_PRICE = 1_000_000.0
MAX_OPEN_ORDERS = 50
LIQUIDATION_MULT = 1.5          # forced out when gross exposure passes 1.5x the leverage limit

LOGIN_WINDOW = 15 * 60
LOGIN_IP_LIMIT = 30             # failed logins per IP per window (campus networks share addresses)
LOGIN_USER_LIMIT = 8            # failed logins per username per window
SIGNUP_WINDOW = 3600
SIGNUP_IP_LIMIT = 20            # failed sign-ups (bad invite codes) per IP per hour
ORDER_LIMIT, ORDER_WINDOW = 60, 60


class ArenaError(Exception):
    """A refusal that is safe to show the client."""
    status = 400


class AuthError(ArenaError):
    status = 401


class Forbidden(ArenaError):
    status = 403


class NotFound(ArenaError):
    status = 404


class RateLimited(ArenaError):
    status = 429


class OrderRejected(ArenaError):
    status = 400


class Book:
    """One account's cash and positions while a bar is being worked out."""

    def __init__(self, cash: float, positions: dict[str, tuple[int, float]] | None = None):
        self.cash = cash
        self.pos: dict[str, tuple[int, float]] = dict(positions or {})   # symbol -> (qty, average cost)

    def copy(self) -> "Book":
        return Book(self.cash, self.pos)

    def qty(self, symbol: str) -> int:
        return self.pos.get(symbol, (0, 0.0))[0]

    def equity(self, prices: dict[str, float]) -> float:
        return self.cash + sum(q * prices[s] for s, (q, _) in self.pos.items())

    def gross(self, prices: dict[str, float]) -> float:
        return sum(abs(q) * prices[s] for s, (q, _) in self.pos.items())

    def apply(self, symbol: str, dq: int, price: float, commission: float) -> None:
        """Trade dq shares (negative = sell) at price."""
        q, avg = self.pos.get(symbol, (0, 0.0))
        new = q + dq
        if q == 0 or (q > 0) == (dq > 0):
            avg = (abs(q) * avg + abs(dq) * price) / abs(new)       # opening or adding
        elif abs(dq) > abs(q):
            avg = price                                              # flipped through zero
        if new == 0:
            self.pos.pop(symbol, None)
        else:
            self.pos[symbol] = (new, avg)
        self.cash -= dq * price + commission


def risk_reason(book: Book, marks: dict[str, float], symbol: str, dq: int, price: float, commission: float,
                max_leverage: float, max_position: float) -> str | None:
    """Why this trade is not allowed, or None if it is. Trades that only shrink a position always pass."""
    old = book.qty(symbol)
    new = old + dq
    if abs(new) < abs(old) and (new == 0 or (new > 0) == (old > 0)):
        return None
    after = book.copy()
    after.apply(symbol, dq, price, commission)
    equity = after.equity(marks)
    if equity <= 0:
        return "the account has no equity left"
    gross = after.gross(marks)
    if gross > max_leverage * equity + 1e-6 and gross > book.gross(marks):
        return f"it would put gross exposure at {gross / equity:.2f}x equity; the limit is {max_leverage:g}x"
    if abs(new) * marks[symbol] > max_position * equity + 1e-6:
        return f"it would put more than {max_position * 100:g}% of equity in one stock"
    return None


def fill_price(order, bar: tuple, half_spread: float) -> float | None:
    """The price an order gets on this bar, or None if it does not trade.

    Market orders trade at the open, a half-spread worse. Limit orders trade only if the bar
    reached the limit after the spread, at the limit or the open, whichever is better.
    """
    o, h, lo, _ = bar
    buy = order["side"] == "buy"
    if order["type"] == "market":
        return round(o * (1 + half_spread) if buy else o * (1 - half_spread), 4)
    limit = order["limit_price"]
    if buy:
        return round(min(limit, o * (1 + half_spread)), 4) if lo * (1 + half_spread) <= limit else None
    return round(max(limit, o * (1 - half_spread)), 4) if h * (1 - half_spread) >= limit else None


class Arena:
    def __init__(self, db_path: str, clock=time.time):
        self.db = DB(db_path)
        self.clock = clock
        self.secret = self.db.secret()
        self.limiter = security.RateLimiter(clock)
        self._paths: dict[int, dict[str, list[tuple]]] = {}
        self._boards: dict[int, tuple] = {}

    # ---- users, invites, sessions ----------------------------------------------------------

    def create_user(self, username: str, display_name: str, password: str, role: str = "user") -> int:
        """Make an account directly (CLI and tests). Sign-ups from the web go through `signup`."""
        username = security.clean_username(username)
        display_name = security.clean_display_name(display_name, admin=role == "admin")
        pw = security.hash_password(security.clean_password(password))
        with self.db.lock:
            c = self.db.conn()
            try:
                cur = c.execute("INSERT INTO users (username, display_name, display_key, pw_hash, role, created_at) VALUES (?,?,?,?,?,?)",
                                (username, display_name, security.display_key(display_name), pw, role, self.clock()))
                c.commit()
            except sqlite3.IntegrityError:
                c.rollback()
                raise ArenaError("that username or display name is taken") from None
            return cur.lastrowid

    def set_password(self, username: str, password: str) -> None:
        pw = security.hash_password(security.clean_password(password))
        with self.db.lock:
            c = self.db.conn()
            row = c.execute("SELECT id FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
            if not row:
                raise NotFound("no such user")
            c.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (pw, row["id"]))
            c.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
            c.commit()

    def create_invite(self, max_uses: int = 1, note: str = "", created_by: int | None = None) -> str:
        max_uses = security.clean_number(max_uses, what="uses", lo=1, hi=1000, integer=True)
        note = security.clean_text(note, max_len=80, what="note", required=False)
        code = security.new_invite_code()
        with self.db.lock:
            c = self.db.conn()
            c.execute("INSERT INTO invites (code, max_uses, note, created_by, created_at) VALUES (?,?,?,?,?)",
                      (code, max_uses, note, created_by, self.clock()))
            c.commit()
        return code

    def revoke_invite(self, invite_id: int) -> None:
        with self.db.lock:
            c = self.db.conn()
            if c.execute("UPDATE invites SET revoked = 1 WHERE id = ?", (invite_id,)).rowcount == 0:
                raise NotFound("no such invite")
            c.commit()

    def signup(self, invite, username, display_name, password, ip: str = "") -> str:
        """Use up one invite and create the user. Returns a session token."""
        key = f"signup:{ip}"
        if self.limiter.blocked(key, SIGNUP_IP_LIMIT, SIGNUP_WINDOW):
            raise RateLimited("too many sign-up attempts; try again later")
        try:
            invite = security.clean_invite(invite)
        except ValidationError:
            self.limiter.record(key, SIGNUP_WINDOW)
            raise
        username = security.clean_username(username)
        display_name = security.clean_display_name(display_name)
        password = security.clean_password(password)
        if not self.db.one("SELECT 1 FROM invites WHERE code = ? AND revoked = 0 AND used < max_uses", (invite,)):
            self.limiter.record(key, SIGNUP_WINDOW)
            raise ArenaError("that invite code is not valid or has been used up")
        pw = security.hash_password(password)      # slow on purpose; done outside the write lock
        with self.db.lock:
            c = self.db.conn()
            try:
                # Atomic: the count only moves if there is a use left, and it moves back if the insert fails.
                cur = c.execute("UPDATE invites SET used = used + 1 WHERE code = ? AND revoked = 0 AND used < max_uses", (invite,))
                if cur.rowcount != 1:
                    c.rollback()
                    self.limiter.record(key, SIGNUP_WINDOW)
                    raise ArenaError("that invite code is not valid or has been used up")
                inv = c.execute("SELECT id FROM invites WHERE code = ?", (invite,)).fetchone()
                uid = c.execute("INSERT INTO users (username, display_name, display_key, pw_hash, role, invite_id, created_at) "
                                "VALUES (?,?,?,?,?,?,?)",
                                (username, display_name, security.display_key(display_name), pw, "user", inv["id"], self.clock())).lastrowid
                token = self._new_session(c, uid)
                c.commit()
            except sqlite3.IntegrityError:
                c.rollback()
                raise ArenaError("that username or display name is taken") from None
        return token

    def _new_session(self, c, user_id: int) -> str:
        token = security.new_token()
        now = self.clock()
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        c.execute("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                  (security.token_hash(token), user_id, now, now + SESSION_TTL))
        return token

    def login(self, username, password, ip: str = "") -> str:
        """Check a password. Returns a new session token. Failures are rate limited per IP and per username."""
        name = username.strip().lower()[:64] if isinstance(username, str) else ""
        ip_key, user_key = f"login-ip:{ip}", f"login-user:{name}"
        if self.limiter.blocked(ip_key, LOGIN_IP_LIMIT, LOGIN_WINDOW) or self.limiter.blocked(user_key, LOGIN_USER_LIMIT, LOGIN_WINDOW):
            raise RateLimited("too many failed logins; wait 15 minutes and try again")
        row = self.db.one("SELECT id, pw_hash, disabled FROM users WHERE username = ?", (name,))
        if row is None:
            security.burn_password_check(password)
            ok = False
        else:
            ok = security.verify_password(password, row["pw_hash"]) and not row["disabled"]
        if not ok:
            self.limiter.record(ip_key, LOGIN_WINDOW)
            self.limiter.record(user_key, LOGIN_WINDOW)
            raise AuthError("wrong username or password")
        self.limiter.reset(user_key)
        with self.db.lock:
            c = self.db.conn()
            token = self._new_session(c, row["id"])
            c.commit()
        return token

    def session_user(self, token: str | None):
        """The logged-in user for a cookie value, or None."""
        if not token or not isinstance(token, str) or len(token) > 128:
            return None
        return self.db.one(
            "SELECT u.id, u.username, u.display_name, u.role FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ? AND u.disabled = 0", (security.token_hash(token), self.clock()))

    def logout(self, token: str | None) -> None:
        if token:
            with self.db.lock:
                c = self.db.conn()
                c.execute("DELETE FROM sessions WHERE token_hash = ?", (security.token_hash(token),))
                c.commit()

    def set_disabled(self, user_id: int, disabled: bool) -> None:
        """Lock a user out (and hide them from leaderboards), or let them back in. Admins cannot be disabled."""
        with self.db.lock:
            c = self.db.conn()
            row = c.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise NotFound("no such user")
            if row["role"] == "admin":
                raise Forbidden("admins cannot be disabled from the web; use the database")
            c.execute("UPDATE users SET disabled = ? WHERE id = ?", (1 if disabled else 0, user_id))
            c.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            c.commit()
        self._boards.clear()

    # ---- challenges ------------------------------------------------------------------------

    def create_challenge(self, name, days, seconds_per_day, start_ts, *, description="", starting_cash=100_000.0,
                         max_leverage=2.0, max_position=1.0, commission_bps=1.0, half_spread_bps=5.0,
                         min_trades=5, min_active_days=None, seed: int | None = None) -> int:
        name = security.clean_text(name, max_len=60, what="name")
        description = security.clean_text(description, max_len=500, what="description", required=False)
        days = security.clean_number(days, what="days", lo=markets.MIN_DAYS, hi=markets.MAX_DAYS, integer=True)
        spd = security.clean_number(seconds_per_day, what="seconds per day", lo=0.05, hi=86_400)
        start_ts = security.clean_number(start_ts, what="start time", lo=0, hi=4_102_444_800)
        cash = security.clean_number(starting_cash, what="starting cash", lo=1_000, hi=100_000_000)
        lev = security.clean_number(max_leverage, what="max leverage", lo=0.5, hi=10)
        pos = security.clean_number(max_position, what="max position", lo=0.05, hi=10)
        comm = security.clean_number(commission_bps, what="commission", lo=0, hi=100)
        hs = security.clean_number(half_spread_bps, what="half spread", lo=0, hi=200)
        trades = security.clean_number(min_trades, what="minimum trades", lo=0, hi=1000, integer=True)
        active = max(3, days // 10) if min_active_days is None else security.clean_number(
            min_active_days, what="minimum active days", lo=0, hi=days, integer=True)
        seed = secrets.randbits(63) if seed is None else int(seed)
        paths, reveal = markets.generate(seed, days)
        with self.db.lock:
            c = self.db.conn()
            cid = c.execute(
                "INSERT INTO challenges (name, description, seed, reveal, days, seconds_per_day, start_ts, starting_cash, "
                "max_leverage, max_position, commission_bps, half_spread_bps, min_trades, min_active_days, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, description, str(seed), json.dumps(reveal), days, spd, start_ts, cash, lev, pos, comm, hs, trades, active,
                 self.clock())).lastrowid
            c.executemany("INSERT INTO bars (challenge_id, symbol, idx, open, high, low, close) VALUES (?,?,?,?,?,?,?)",
                          [(cid, sym, i, *bar) for sym, path in paths.items() for i, bar in enumerate(path)])
            c.commit()
        return cid

    def challenge(self, cid: int):
        row = self.db.one("SELECT * FROM challenges WHERE id = ?", (cid,))
        if row is None:
            raise NotFound("no such challenge")
        return row

    def paths(self, cid: int) -> dict[str, list[tuple]]:
        got = self._paths.get(cid)
        if got is None:
            got = defaultdict(list)
            for r in self.db.q("SELECT symbol, open, high, low, close FROM bars WHERE challenge_id = ? ORDER BY symbol, idx", (cid,)):
                got[r["symbol"]].append((r["open"], r["high"], r["low"], r["close"]))
            got = self._paths[cid] = dict(got)
        return got

    def source(self, ch) -> markets.ReplaySource:
        return markets.ReplaySource(ch, self.paths(ch["id"]))

    def _public(self, ch, now: float) -> dict:
        """What anyone logged in may know about a challenge. Never the seed or the reveal."""
        return {
            "id": ch["id"], "name": ch["name"], "description": ch["description"], "status": markets.status(ch, now),
            "days": ch["days"], "seconds_per_day": ch["seconds_per_day"], "start_ts": ch["start_ts"],
            "end_ts": markets.end_ts(ch), "starting_cash": ch["starting_cash"], "max_leverage": ch["max_leverage"],
            "max_position": ch["max_position"], "commission_bps": ch["commission_bps"],
            "half_spread_bps": ch["half_spread_bps"], "min_trades": ch["min_trades"],
            "min_active_days": ch["min_active_days"], "index": markets.current_index(ch, now),
            "next_bar_at": markets.next_bar_at(ch, now), "symbols": markets.STOCKS, "index_symbol": markets.INDEX,
        }

    def list_challenges(self, user) -> list[dict]:
        now = self.clock()
        joined = {r["challenge_id"] for r in self.db.q("SELECT challenge_id FROM accounts WHERE user_id = ?", (user["id"],))}
        counts = {r["challenge_id"]: r["n"] for r in self.db.q("SELECT challenge_id, COUNT(*) n FROM accounts GROUP BY challenge_id")}
        out = []
        for ch in self.db.q("SELECT * FROM challenges ORDER BY start_ts DESC"):
            d = self._public(ch, now)
            d["joined"], d["players"] = ch["id"] in joined, counts.get(ch["id"], 0)
            out.append(d)
        return out

    def join(self, user, cid: int) -> int:
        now = self.clock()
        with self.db.lock:
            ch = self.challenge(cid)
            c = self.db.conn()
            row = c.execute("SELECT id FROM accounts WHERE challenge_id = ? AND user_id = ?", (cid, user["id"])).fetchone()
            if row:
                return row["id"]
            if markets.status(ch, now) == "ended":
                raise ArenaError("this challenge has ended")
            aid = c.execute("INSERT INTO accounts (challenge_id, user_id, cash, joined_index, created_at) VALUES (?,?,?,?,?)",
                            (cid, user["id"], ch["starting_cash"], markets.current_index(ch, now), now)).lastrowid
            c.commit()
            return aid

    # ---- the clock tick --------------------------------------------------------------------

    def advance_all(self) -> None:
        for r in self.db.q("SELECT id FROM challenges WHERE finalized = 0"):
            self.advance(r["id"])

    def advance(self, cid: int) -> None:
        """Work out every bar the clock has passed that is not yet in the ledger. Idempotent."""
        now = self.clock()
        ch = self.challenge(cid)
        if ch["finalized"] or (markets.current_index(ch, now) <= ch["processed_index"] and markets.status(ch, now) != "ended"):
            return
        with self.db.lock:
            c = self.db.conn()
            ch = self.challenge(cid)
            target = markets.current_index(ch, now)
            try:
                for j in range(ch["processed_index"] + 1, target + 1):
                    self._process_bar(c, ch, j)
                c.execute("UPDATE challenges SET processed_index = ? WHERE id = ?", (max(target, ch["processed_index"]), cid))
                if markets.status(ch, now) == "ended" and not ch["finalized"]:
                    c.execute("UPDATE orders SET status = 'cancelled', reason = 'the challenge ended', done_index = ? "
                              "WHERE challenge_id = ? AND status = 'open'", (ch["days"] - 1, cid))
                    c.execute("UPDATE challenges SET finalized = 1 WHERE id = ?", (cid,))
                c.commit()
            except Exception:
                c.rollback()
                raise

    def _process_bar(self, c, ch, j: int) -> None:
        paths = self.paths(ch["id"])
        opens = {s: paths[s][j][0] for s in markets.STOCKS}
        closes = {s: paths[s][j][3] for s in markets.STOCKS}
        hs, comm = ch["half_spread_bps"] / 1e4, ch["commission_bps"] / 1e4
        orders = defaultdict(list)
        for o in c.execute("SELECT * FROM orders WHERE challenge_id = ? AND status = 'open' AND placed_index < ? ORDER BY id",
                           (ch["id"], j)):
            orders[o["account_id"]].append(o)
        held = defaultdict(dict)
        for p in c.execute("SELECT p.* FROM positions p JOIN accounts a ON a.id = p.account_id WHERE a.challenge_id = ?", (ch["id"],)):
            held[p["account_id"]][p["symbol"]] = (p["qty"], p["avg_cost"])
        for acct in c.execute("SELECT id, cash FROM accounts WHERE challenge_id = ?", (ch["id"],)).fetchall():
            aid = acct["id"]
            book = Book(acct["cash"], held.get(aid))
            touched = False
            for o in orders.get(aid, ()):
                price = fill_price(o, paths[o["symbol"]][j], hs)
                if price is None:
                    continue                                # a limit order that did not trade; it stays open
                dq = o["qty"] if o["side"] == "buy" else -o["qty"]
                fee = round(abs(dq) * price * comm, 4)
                why = risk_reason(book, opens, o["symbol"], dq, price, fee, ch["max_leverage"], ch["max_position"])
                if why:
                    c.execute("UPDATE orders SET status = 'rejected', reason = ?, done_index = ? WHERE id = ?", (why, j, o["id"]))
                    continue
                book.apply(o["symbol"], dq, price, fee)
                touched = True
                c.execute("UPDATE orders SET status = 'filled', done_index = ? WHERE id = ?", (j, o["id"]))
                c.execute("INSERT INTO fills (order_id, account_id, symbol, side, qty, price, commission, idx) VALUES (?,?,?,?,?,?,?,?)",
                          (o["id"], aid, o["symbol"], o["side"], o["qty"], price, fee, j))
            equity, gross = book.equity(closes), book.gross(closes)
            if book.pos and (equity <= 0 or gross > LIQUIDATION_MULT * ch["max_leverage"] * equity):
                for sym, (q, _) in list(book.pos.items()):   # margin call: everything is closed at this bar's close
                    price = round(closes[sym] * (1 - hs if q > 0 else 1 + hs), 4)
                    fee = round(abs(q) * price * comm, 4)
                    book.apply(sym, -q, price, fee)
                    c.execute("INSERT INTO fills (order_id, account_id, symbol, side, qty, price, commission, idx, kind) "
                              "VALUES (NULL,?,?,?,?,?,?,?, 'liquidation')", (aid, sym, "sell" if q > 0 else "buy", abs(q), price, fee, j))
                c.execute("UPDATE orders SET status = 'cancelled', reason = 'account liquidated', done_index = ? "
                          "WHERE account_id = ? AND status = 'open'", (j, aid))
                c.execute("UPDATE accounts SET busted = 1 WHERE id = ?", (aid,))
                equity, gross, touched = book.equity(closes), 0.0, True
            if touched:
                c.execute("DELETE FROM positions WHERE account_id = ?", (aid,))
                c.executemany("INSERT INTO positions (account_id, symbol, qty, avg_cost) VALUES (?,?,?,?)",
                              [(aid, s, q, avg) for s, (q, avg) in book.pos.items()])
                c.execute("UPDATE accounts SET cash = ? WHERE id = ?", (book.cash, aid))
            c.execute("INSERT OR REPLACE INTO equity (account_id, idx, equity, cash, gross) VALUES (?,?,?,?,?)",
                      (aid, j, equity, book.cash, gross))

    # ---- trading ---------------------------------------------------------------------------

    def _account(self, user, cid: int):
        row = self.db.one("SELECT * FROM accounts WHERE challenge_id = ? AND user_id = ?", (cid, user["id"]))
        if row is None:
            raise ArenaError("join the challenge first")
        return row

    def _book(self, aid: int, cash: float) -> Book:
        return Book(cash, {p["symbol"]: (p["qty"], p["avg_cost"]) for p in
                           self.db.q("SELECT symbol, qty, avg_cost FROM positions WHERE account_id = ?", (aid,))})

    def place_order(self, user, cid: int, symbol, side, qty, type_="market", limit_price=None) -> dict:
        """Queue an order. It can fill no earlier than the next bar. Raises OrderRejected with the reason."""
        if symbol not in markets.STOCKS:                     # allowlist; the index is not tradable
            raise ValidationError("unknown symbol")
        if side not in ("buy", "sell"):
            raise ValidationError("side must be buy or sell")
        if type_ not in ("market", "limit"):
            raise ValidationError("type must be market or limit")
        qty = security.clean_number(qty, what="quantity", lo=1, hi=MAX_QTY, integer=True)
        if type_ == "limit":
            limit_price = round(security.clean_number(limit_price, what="limit price", lo=0.01, hi=MAX_PRICE), 2)
        else:
            limit_price = None
        if not self.limiter.allow(f"orders:{user['id']}", ORDER_LIMIT, ORDER_WINDOW):
            raise RateLimited("too many orders; slow down")
        self.advance(cid)
        now = self.clock()
        with self.db.lock:
            ch = self.challenge(cid)
            state = markets.status(ch, now)
            if state != "live":
                raise OrderRejected("the challenge has not started yet" if state == "upcoming" else "the challenge has ended")
            idx = markets.current_index(ch, now)
            if idx >= ch["days"] - 1:
                raise OrderRejected("the last bar has printed; nothing more can fill")
            acct = self._account(user, cid)
            c = self.db.conn()
            if c.execute("SELECT COUNT(*) n FROM orders WHERE account_id = ? AND status = 'open'", (acct["id"],)).fetchone()["n"] >= MAX_OPEN_ORDERS:
                raise OrderRejected(f"you already have {MAX_OPEN_ORDERS} open orders; cancel some first")
            paths = self.paths(cid)
            marks = {s: paths[s][idx][3] for s in markets.STOCKS}
            hs = ch["half_spread_bps"] / 1e4
            dq = qty if side == "buy" else -qty
            est = limit_price if type_ == "limit" else marks[symbol] * (1 + hs if side == "buy" else 1 - hs)
            why = risk_reason(self._book(acct["id"], acct["cash"]), marks, symbol, dq, est,
                              abs(dq) * est * ch["commission_bps"] / 1e4, ch["max_leverage"], ch["max_position"])
            if why:
                raise OrderRejected(f"order refused: {why}")
            oid = c.execute("INSERT INTO orders (account_id, challenge_id, symbol, side, qty, type, limit_price, status, placed_index, placed_at) "
                            "VALUES (?,?,?,?,?,?,?,'open',?,?)", (acct["id"], cid, symbol, side, qty, type_, limit_price, idx, now)).lastrowid
            c.commit()
        return {"id": oid, "symbol": symbol, "side": side, "qty": qty, "type": type_, "limit_price": limit_price,
                "status": "open", "placed_index": idx}

    def cancel_order(self, user, cid: int, order_id: int) -> None:
        self.advance(cid)
        with self.db.lock:
            acct = self._account(user, cid)
            c = self.db.conn()
            done = c.execute("UPDATE orders SET status = 'cancelled', reason = 'cancelled by you', done_index = ? "
                             "WHERE id = ? AND account_id = ? AND status = 'open'",
                             (markets.current_index(self.challenge(cid), self.clock()), order_id, acct["id"])).rowcount
            c.commit()
        if not done:
            raise NotFound("no open order with that id")

    def bars(self, cid: int, start: int = 0) -> dict:
        """Bars from `start` to the current one. Raises markets.FutureBarError past the current bar."""
        now = self.clock()
        ch = self.challenge(cid)
        got = self.source(ch).bars(now, start)
        return {"from": start, "index": markets.current_index(ch, now), "bars": {s: [list(b) for b in v] for s, v in got.items()}}

    def state(self, user, cid: int) -> dict:
        """Everything the trading screen polls for: the clock, and this user's own account."""
        self.advance(cid)
        now = self.clock()
        ch = self.challenge(cid)
        out = {"challenge": self._public(ch, now), "server_now": now, "account": None}
        acct = self.db.one("SELECT * FROM accounts WHERE challenge_id = ? AND user_id = ?", (cid, user["id"]))
        if acct is None:
            return out
        idx = min(markets.current_index(ch, now), ch["processed_index"])
        paths = self.paths(cid)
        marks = {s: paths[s][idx][3] for s in markets.STOCKS} if idx >= 0 else {}
        book = self._book(acct["id"], acct["cash"])
        equity = book.equity(marks) if marks else acct["cash"]
        gross = book.gross(marks) if marks else 0.0
        out["prices"] = marks
        out["account"] = {
            "cash": acct["cash"], "equity": equity, "gross": gross, "leverage": gross / equity if equity > 0 else 0.0,
            "pnl": equity - ch["starting_cash"], "ret": equity / ch["starting_cash"] - 1, "liquidated": bool(acct["busted"]),
            "positions": [{"symbol": s, "qty": q, "avg_cost": avg, "last": marks[s], "value": q * marks[s],
                           "unrealized": (marks[s] - avg) * q} for s, (q, avg) in sorted(book.pos.items())],
            "orders": [dict(r) for r in self.db.q(
                "SELECT id, symbol, side, qty, type, limit_price, status, reason, placed_index, done_index FROM orders "
                "WHERE account_id = ? ORDER BY id DESC LIMIT 25", (acct["id"],))],
            "fills": [dict(r) for r in self.db.q(
                "SELECT id, symbol, side, qty, price, commission, idx, kind FROM fills WHERE account_id = ? ORDER BY id DESC LIMIT 25",
                (acct["id"],))],
        }
        return out

    # ---- leaderboard -----------------------------------------------------------------------

    def _board(self, cid: int) -> tuple[list[dict], dict]:
        """Ranked rows for a challenge (with private fields), cached until the next bar."""
        self.advance(cid)
        ch = self.challenge(cid)
        key = (ch["processed_index"], ch["finalized"])
        hit = self._boards.get(cid)
        if hit and hit[0] == key:
            return hit[1], ch
        series = defaultdict(list)
        for r in self.db.q("SELECT e.account_id, e.equity, e.gross FROM equity e JOIN accounts a ON a.id = e.account_id "
                           "WHERE a.challenge_id = ? ORDER BY e.account_id, e.idx", (cid,)):
            series[r["account_id"]].append((r["equity"], r["gross"]))
        trades = {r["account_id"]: r["n"] for r in self.db.q(
            "SELECT f.account_id, COUNT(*) n FROM fills f JOIN accounts a ON a.id = f.account_id WHERE a.challenge_id = ? "
            "AND f.kind = 'order' GROUP BY f.account_id", (cid,))}
        held = defaultdict(list)
        for p in self.db.q("SELECT p.account_id, p.symbol, p.qty FROM positions p JOIN accounts a ON a.id = p.account_id "
                           "WHERE a.challenge_id = ? ORDER BY p.symbol", (cid,)):
            held[p["account_id"]].append({"symbol": p["symbol"], "qty": p["qty"]})
        rows = []
        for a in self.db.q("SELECT a.id, a.user_id, a.joined_index, a.busted, u.username, u.display_name, u.role FROM accounts a "
                           "JOIN users u ON u.id = a.user_id WHERE a.challenge_id = ? AND u.disabled = 0", (cid,)):
            pts = series.get(a["id"], [])
            eq = [p[0] for p in pts]
            m = scoring.metrics(ch["starting_cash"], eq)
            step = max(1, len(eq) // 60)
            rows.append({**m, "user_id": a["user_id"], "username": a["username"], "name": a["display_name"],
                         "staff": a["role"] == "admin", "trades": trades.get(a["id"], 0),
                         "active_days": sum(1 for p in pts if p[1] > 0), "liquidated": bool(a["busted"]),
                         "joined_index": a["joined_index"], "positions": held.get(a["id"], []),
                         "curve": [round(e, 2) for e in eq[::step]] + ([round(eq[-1], 2)] if eq and (len(eq) - 1) % step else [])})
        rows = scoring.rank(rows, ch["min_trades"], ch["min_active_days"])
        self._boards[cid] = (key, rows)
        return rows, ch

    def leaderboard(self, user, cid: int) -> dict:
        """The public board. Other people's positions and equity curves, and how the prices were
        made, are included only once the challenge has ended."""
        rows, ch = self._board(cid)
        now = self.clock()
        ended = markets.status(ch, now) == "ended" and bool(ch["finalized"])
        keep = ["rank", "name", "staff", "ret", "sharpe", "max_drawdown", "psr", "trades", "active_days", "qualified", "note", "liquidated"]
        out = []
        for r in rows:
            d = {k: r[k] for k in keep}
            d["you"] = r["user_id"] == user["id"]
            if ended:
                d["positions"], d["curve"], d["equity"] = r["positions"], r["curve"], r["equity"]
            out.append(d)
        res = {"challenge": self._public(ch, now), "rows": out, "ended": ended, "reveal": None}
        if ended:
            res["reveal"] = json.loads(ch["reveal"])
        return res

    def results(self, user) -> list[dict]:
        """This user's own record in every challenge they joined."""
        now = self.clock()
        out = []
        for a in self.db.q("SELECT challenge_id FROM accounts WHERE user_id = ? ORDER BY challenge_id DESC", (user["id"],)):
            rows, ch = self._board(a["challenge_id"])
            mine = next((r for r in rows if r["user_id"] == user["id"]), None)
            if mine is None:
                continue
            keep = ["rank", "ret", "sharpe", "max_drawdown", "psr", "trades", "active_days", "qualified", "note", "equity", "curve", "liquidated"]
            out.append({"challenge": self._public(ch, now), "players": sum(1 for r in rows if r["qualified"]),
                        **{k: mine[k] for k in keep}})
        return out

    # ---- admin -----------------------------------------------------------------------------

    def admin_overview(self) -> dict:
        now = self.clock()
        users = [dict(r) for r in self.db.q(
            "SELECT u.id, u.username, u.display_name, u.role, u.disabled, u.created_at, COALESCE(i.code, '') AS invite, "
            "(SELECT COUNT(*) FROM accounts a WHERE a.user_id = u.id) AS challenges, "
            "(SELECT COUNT(*) FROM fills f JOIN accounts a ON a.id = f.account_id WHERE a.user_id = u.id) AS fills "
            "FROM users u LEFT JOIN invites i ON i.id = u.invite_id ORDER BY u.id")]
        invites = [dict(r) for r in self.db.q("SELECT id, code, max_uses, used, note, revoked, created_at FROM invites ORDER BY id DESC")]
        challenges = [self._public(ch, now) for ch in self.db.q("SELECT * FROM challenges ORDER BY start_ts DESC")]
        return {"users": users, "invites": invites, "challenges": challenges}

    def standings(self, cid: int) -> dict:
        """Full standings for founders: usernames and positions included, at any time."""
        rows, ch = self._board(cid)
        keep = ["rank", "username", "name", "staff", "qualified", "note", "ret", "sharpe", "psr", "max_drawdown", "trades",
                "active_days", "equity", "joined_index", "liquidated", "positions"]
        return {"challenge": self._public(ch, self.clock()), "rows": [{k: r[k] for k in keep} for r in rows]}

    def standings_csv(self, cid: int) -> str:
        data = self.standings(cid)
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(["rank", "username", "display_name", "qualified", "note", "return", "sharpe", "psr", "max_drawdown", "trades",
                    "active_days", "final_equity", "joined_index", "liquidated"])
        for r in data["rows"]:
            w.writerow([r["rank"] or "", _csv_safe(r["username"]), _csv_safe(r["name"]), int(r["qualified"]), _csv_safe(r["note"]),
                        f"{r['ret']:.6f}", f"{r['sharpe']:.4f}", "" if r["psr"] is None else f"{r['psr']:.4f}",
                        f"{r['max_drawdown']:.6f}", r["trades"], r["active_days"], f"{r['equity']:.2f}", r["joined_index"],
                        int(r["liquidated"])])
        return buf.getvalue()


def _csv_safe(text: str) -> str:
    """Stop a spreadsheet from running a cell as a formula."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text
