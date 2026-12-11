"""The dashboard server. Standard library only.

Ledgers are opened read-only on every request, so the dashboard can never change the books.
The only things it can change are the kill-switch files, and only with the bearer token.

Endpoints
  GET  /                         the page (index.html)
  GET  /api/summary              every ledger: per-strategy P&L, positions, limit usage, flags
  GET  /api/equity?db=&strategy= daily equity curve [[day, equity], ...]
  GET  /api/fills?db=&limit=     most recent fills
  GET  /api/events?db=&limit=    most recent halts, errors, rejections, reconcile problems
  POST /api/kill   {"strategy": name or omitted for ALL, "reason": "..."}
  POST /api/unkill {"strategy": name or omitted for ALL}
"""
from __future__ import annotations

import hmac
import json
import os
import sqlite3
import sys
import threading
import traceback
from collections import defaultdict
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import config as config_mod
from ..alerts import Alerter
from ..ledger import Lot
from ..risk import KillSwitch

INDEX = Path(__file__).with_name("index.html")
MAX_BODY = 16_384


# ---- reading a ledger without writing to it --------------------------------------------------

class LedgerView:
    """Read-only view of one ledger database. Positions and P&L are rebuilt from fills, the same
    way mtc.ledger.Ledger does it. Marks use the latest known price per symbol: the `prices`
    table if the engine keeps one, otherwise the last fill price."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.exists = self.path.exists()
        self.db = None
        if self.exists:
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=2.0)
        self.lots: dict[tuple[str, str], Lot] = defaultdict(Lot)
        self.fees: dict[str, float] = defaultdict(float)
        self.last: dict[str, float] = {}
        if self.db is not None and self._has("fills"):
            for (_oid, strat, sym, side, qty, price, fee, _ts, _mode) in self.db.execute(
                    "SELECT * FROM fills ORDER BY ts"):
                self._apply(strat, sym, qty if side == "buy" else -qty, price, fee)
                self.last[sym] = price
        if self.db is not None and self._has("prices"):          # optional: engine-persisted marks
            for sym, px in self.db.execute("SELECT symbol, price FROM prices"):
                self.last[sym] = px

    def close(self):
        if self.db is not None:
            self.db.close()

    def _has(self, table: str) -> bool:
        if self.db is None:
            return False
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

    def _q(self, sql: str, args=()) -> list[tuple]:
        if self.db is None:
            return []
        try:
            return self.db.execute(sql, args).fetchall()
        except sqlite3.OperationalError:          # table not created yet
            return []

    def _apply(self, strat, sym, q, price, fee):
        lot = self.lots[(strat, sym)]
        self.fees[strat] += fee
        if lot.qty == 0 or (lot.qty > 0) == (q > 0):
            new = lot.qty + q
            lot.avg = (lot.avg * lot.qty + price * q) / new
            lot.qty = new
        else:
            closing = min(abs(q), abs(lot.qty))
            direction = 1 if lot.qty > 0 else -1
            lot.realized += closing * (price - lot.avg) * direction
            remainder = q + closing * direction
            lot.qty += -closing * direction
            if abs(remainder) > 1e-12:
                lot.qty, lot.avg = remainder, price
            elif abs(lot.qty) < 1e-12:
                lot.qty, lot.avg = 0.0, 0.0

    # numbers
    def strategies(self) -> set[str]:
        names = {s for (s, _sym) in self.lots}
        names |= {r[0] for r in self._q("SELECT DISTINCT strategy FROM marks")}
        names |= {r[0] for r in self._q("SELECT DISTINCT strategy FROM events") if r[0] != "*"}
        return names

    def pnl(self, s: str) -> tuple[float, str]:
        """Total P&L and where it came from. The engine's end-of-day mark (`marks`) values open
        positions at the real close, so it wins whenever it covers every fill. Otherwise positions
        are valued at the last known price (fill or `prices` table), which can lag the market."""
        mark = self._q("SELECT day, equity FROM marks WHERE strategy=? ORDER BY day DESC LIMIT 1", (s,))
        lastfill = self._q("SELECT MAX(ts) FROM fills WHERE strategy=?", (s,))
        lf = lastfill[0][0] if lastfill else None
        if mark and (lf is None or lf[:10] <= mark[0][0]) and not self._has("prices"):
            return mark[0][1], "close"
        return self._fills_pnl(s), "last"

    def _fills_pnl(self, s: str) -> float:
        total = -self.fees[s]
        for (st, sym), lot in self.lots.items():
            if st != s:
                continue
            total += lot.realized
            if lot.qty:
                total += lot.qty * (self.last.get(sym, lot.avg) - lot.avg)
        return total

    def positions(self, s: str) -> list[dict]:
        return [{"symbol": sym, "qty": lot.qty, "avg": lot.avg, "last": self.last.get(sym, lot.avg),
                 "value": lot.qty * self.last.get(sym, lot.avg)}
                for (st, sym), lot in sorted(self.lots.items()) if st == s and abs(lot.qty) > 1e-9]

    def gross(self, s: str) -> float:
        return sum(abs(p["value"]) for p in self.positions(s))

    def asof(self) -> date:
        """The trading day the ledger is at: the last processed bar, else the last fill, else today."""
        meta = self._q("SELECT v FROM meta WHERE k='last_ts'")
        if meta:
            return datetime.fromisoformat(meta[0][0]).date()
        f = self._q("SELECT MAX(ts) FROM fills")
        if f and f[0][0]:
            return datetime.fromisoformat(f[0][0]).date()
        return date.today()

    def day_start_equity(self, s: str, day: date) -> float:
        r = self._q("SELECT equity FROM marks WHERE strategy=? AND day<? ORDER BY day DESC LIMIT 1", (s, day.isoformat()))
        return r[0][0] if r else 0.0

    def equity(self, s: str) -> list[list]:
        return [[d, e] for d, e in self._q("SELECT day, equity FROM marks WHERE strategy=? ORDER BY day", (s,))]

    def fills(self, limit: int, strategy: str | None = None) -> list[dict]:
        sql, args = "SELECT order_id, strategy, symbol, side, qty, price, fee, ts FROM fills", []
        if strategy:
            sql, args = sql + " WHERE strategy=?", [strategy]
        rows = self._q(sql + " ORDER BY ts DESC, rowid DESC LIMIT ?", (*args, limit))
        keys = ("order_id", "strategy", "symbol", "side", "qty", "price", "fee", "ts")
        return [dict(zip(keys, r)) for r in rows]

    def events(self, limit: int, kinds=("halt", "error", "reject", "reconcile")) -> list[dict]:
        marks = ",".join("?" * len(kinds))
        rows = self._q(f"SELECT ts, strategy, kind, detail FROM events WHERE kind IN ({marks}) "
                       "ORDER BY ts DESC, rowid DESC LIMIT ?", (*kinds, limit))
        return [dict(zip(("ts", "strategy", "kind", "detail"), r)) for r in rows]

    def fills_on(self, s: str, day: date) -> tuple[int, str | None]:
        n = self._q("SELECT COUNT(*) FROM fills WHERE strategy=? AND substr(ts,1,10)=?", (s, day.isoformat()))
        last = self._q("SELECT MAX(ts) FROM fills WHERE strategy=?", (s,))
        return (n[0][0] if n else 0), (last[0][0] if last else None)

    def halted_on(self, s: str, day: date) -> str | None:
        r = self._q("SELECT detail FROM events WHERE kind='halt' AND strategy=? AND substr(ts,1,10)=? "
                    "ORDER BY ts DESC LIMIT 1", (s, day.isoformat()))
        return r[0][0] if r else None


# ---- the app ---------------------------------------------------------------------------------

class Dashboard:
    def __init__(self, dbs: dict[str, str | Path], state_dir: str | Path, config_path: str | Path | None,
                 token: str | None = None):
        self.dbs = {k: Path(v) for k, v in dbs.items()}
        self.state_dir = Path(state_dir)
        self.config_path = Path(config_path) if config_path else None
        self.token = token if token is not None else (os.environ.get("MTC_DASH_TOKEN") or None)
        self.kill = KillSwitch(self.state_dir)

    def firm(self):
        if self.config_path and self.config_path.exists():
            try:
                return config_mod.load(self.config_path)
            except Exception as e:  # a broken config must not take the dashboard down
                print(f"[dash] config error: {e}", file=sys.stderr)
        return None

    def view(self, label: str) -> LedgerView:
        if label not in self.dbs:
            raise KeyError(label)
        return LedgerView(self.dbs[label])

    def summary(self) -> dict:
        firm = self.firm()
        cfgs = firm.strategies if firm else {}
        out = {"server_time": datetime.now().isoformat(timespec="seconds"),
               "killed_all": self.kill.killed(None),
               "config_ok": firm is not None,
               "ledgers": {}}
        for label in self.dbs:
            v = self.view(label)
            try:
                day = v.asof()
                rows, tot = [], {"pnl": 0.0, "pnl_today": 0.0, "gross": 0.0, "fills_today": 0}
                names = sorted(v.strategies() | ({n for n, c in cfgs.items() if _runs_in(c.stage, label)}))
                for n in names:
                    c = cfgs.get(n)
                    pnl, src = v.pnl(n)
                    today = pnl - v.day_start_equity(n, day)
                    gross = v.gross(n)
                    nf, lastf = v.fills_on(n, day)
                    lim = c.limits if c else None
                    rows.append({
                        "name": n,
                        "stage": c.stage if c else "?",
                        "owner": c.owner if c else "?",
                        "in_config": c is not None,
                        "pnl": pnl,
                        "pnl_source": src,
                        "pnl_today": today,
                        "gross": gross,
                        "max_gross": lim.max_gross if lim else None,
                        "gross_pct": _pct(gross, lim.max_gross if lim else None),
                        "daily_loss_limit": lim.daily_loss_limit if lim else None,
                        "loss_pct": _pct(max(0.0, -today), lim.daily_loss_limit if lim else None),
                        "positions": v.positions(n),
                        "fills_today": nf,
                        "last_fill": lastf,
                        "halted": v.halted_on(n, day),
                        "killed": (self.state_dir / f"KILL.{n}").exists(),
                    })
                    tot["pnl"] += pnl
                    tot["pnl_today"] += today
                    tot["gross"] += gross
                    tot["fills_today"] += nf
                out["ledgers"][label] = {
                    "exists": v.exists, "path": str(v.path), "asof": day.isoformat(),
                    "firm_daily_loss_limit": firm.firm_daily_loss_limit if firm else None,
                    "firm_loss_pct": _pct(max(0.0, -tot["pnl_today"]), firm.firm_daily_loss_limit if firm else None),
                    "totals": tot, "strategies": rows}
            finally:
                v.close()
        return out

    def check_token(self, header: str | None) -> bool:
        if not self.token:
            return False
        if not header or not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].strip().encode(), self.token.encode())

    def known_strategy(self, name: str) -> bool:
        firm = self.firm()
        names = set(firm.strategies) if firm else set()
        for label in self.dbs:
            v = self.view(label)
            try:
                names |= v.strategies()
            finally:
                v.close()
        return name in names


def _runs_in(stage: str, label: str) -> bool:
    return {"paper": stage in ("paper", "live"), "live": stage == "live"}.get(label, True)


def _pct(x: float, limit: float | None) -> float | None:
    if not limit:
        return None
    return round(100.0 * x / limit, 1)


def _int(qs: dict, key: str, default: int, lo: int = 1, hi: int = 500) -> int:
    try:
        return max(lo, min(hi, int(qs.get(key, [default])[0])))
    except (TypeError, ValueError):
        return default


class Handler(BaseHTTPRequestHandler):
    app: Dashboard = None              # set by make_server
    server_version = "mtc-dash"
    sys_version = ""

    def log_message(self, fmt, *args):  # quiet; errors still go to stderr below
        pass

    # responses
    def _send(self, status: int, body: bytes, ctype: str):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj):
        self._send(status, json.dumps(obj, default=str).encode(), "application/json; charset=utf-8")

    def _err(self, status: int, msg: str):
        self._json(status, {"error": msg})

    def _guard(self, fn):
        try:
            fn()
        except BrokenPipeError:
            pass
        except Exception:
            traceback.print_exc(file=sys.stderr)
            try:
                self._err(500, "internal error")
            except Exception:
                pass

    # GET
    def do_GET(self):
        self._guard(self._get)

    def do_HEAD(self):
        self._guard(self._get)

    def _get(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
        if u.path == "/healthz":
            return self._json(200, {"ok": True})
        if not u.path.startswith("/api/"):
            return self._err(404, "not found")
        if self.app.token and not self.app.check_token(self.headers.get("Authorization")):
            return self._err(401, "missing or wrong token")
        if u.path == "/api/summary":
            return self._json(200, self.app.summary())
        if u.path in ("/api/equity", "/api/fills", "/api/events"):
            label = qs.get("db", [next(iter(self.app.dbs), "")])[0]
            try:
                v = self.app.view(label)
            except KeyError:
                return self._err(404, f"unknown ledger {label!r}")
            try:
                if u.path == "/api/equity":
                    s = qs.get("strategy", [""])[0]
                    if not s:
                        return self._err(400, "strategy is required")
                    return self._json(200, {"db": label, "strategy": s, "equity": v.equity(s)})
                if u.path == "/api/fills":
                    s = qs.get("strategy", [None])[0]
                    return self._json(200, {"db": label, "fills": v.fills(_int(qs, "limit", 50), s)})
                return self._json(200, {"db": label, "events": v.events(_int(qs, "limit", 50))})
            finally:
                v.close()
        return self._err(404, "not found")

    # POST
    def do_POST(self):
        self._guard(self._post)

    def _post(self):
        u = urlparse(self.path)
        if u.path not in ("/api/kill", "/api/unkill"):
            return self._err(404, "not found")
        if not self.app.token:
            return self._err(403, "kill/unkill from the dashboard is disabled: set MTC_DASH_TOKEN on the server")
        if not self.app.check_token(self.headers.get("Authorization")):
            return self._err(401, "missing or wrong token")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._err(400, "bad Content-Length")
        if n > MAX_BODY:
            return self._err(413, "body too large")
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._err(400, "body must be a JSON object")
        strategy = body.get("strategy") or None
        if strategy is not None and (not isinstance(strategy, str) or not self.app.known_strategy(strategy)):
            return self._err(400, f"unknown strategy {strategy!r}")
        reason = str(body.get("reason") or "dashboard")[:200]
        who = "ALL" if strategy is None else strategy
        if u.path == "/api/kill":
            self.app.kill.kill(strategy, f"dashboard: {reason}")
            Alerter("env").send(f"KILL {who} (dashboard): {reason}")
        else:
            self.app.kill.unkill(strategy)
            Alerter("env").send(f"UNKILL {who} (dashboard)")
        return self._json(200, {"ok": True, "action": u.path.rsplit("/", 1)[1], "strategy": strategy,
                                "killed": self.app.kill.killed(strategy)})


def make_server(dbs: dict[str, str | Path], state_dir: str | Path, config_path: str | Path | None,
                host: str = "127.0.0.1", port: int = 8787, token: str | None = None) -> ThreadingHTTPServer:
    app = Dashboard(dbs, state_dir, config_path, token)
    handler = type("BoundHandler", (Handler,), {"app": app})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    srv.app = app
    return srv


def serve(dbs: dict[str, str | Path], state_dir: str | Path, config_path: str | Path | None,
          host: str = "127.0.0.1", port: int = 8787, token: str | None = None) -> None:
    srv = make_server(dbs, state_dir, config_path, host, port, token)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def serve_in_thread(*args, **kwargs) -> tuple[ThreadingHTTPServer, threading.Thread]:
    """For tests: start on a background thread; call srv.shutdown(); srv.server_close() to stop."""
    srv = make_server(*args, **kwargs)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t
