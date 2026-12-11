"""HTTP front end: static pages, the JSON API under /api/, and the clock thread.

Standard library only. Meant to sit behind a TLS-terminating tunnel (see docs/ARENA.md).
Pages are static files with no user data in them; all data reaches the browser as JSON and is
put on the page with textContent.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import markets, security
from .core import Arena, ArenaError, AuthError, Forbidden, NotFound, RateLimited
from .security import ValidationError

MAX_BODY = 16 * 1024
MAX_CONNECTIONS = 256
REQUESTS_PER_MINUTE = 6000          # per IP; generous because a campus shares a few addresses
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".js": "application/javascript; charset=utf-8", ".txt": "text/plain; charset=utf-8", ".ico": "image/x-icon"}
# page path -> (file, who may see it)
PAGES = {
    "/": ("index.html", "anyone"), "/signup": ("signup.html", "anyone"), "/login": ("login.html", "anyone"),
    "/challenges": ("challenges.html", "user"), "/trade": ("trade.html", "user"),
    "/leaderboard": ("leaderboard.html", "user"), "/results": ("results.html", "user"),
    "/admin": ("admin.html", "admin"),
}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


def _load_static() -> dict[str, tuple[str, bytes]]:
    """Read every static file once. Requests look names up in this dict, so no path from a
    client ever touches the filesystem."""
    out = {}
    for name in os.listdir(STATIC_DIR):
        ext = os.path.splitext(name)[1]
        if ext in TYPES:
            with open(os.path.join(STATIC_DIR, name), "rb") as f:
                out[name] = (TYPES[ext], f.read())
    return out


class ArenaServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, addr, arena: Arena, *, secure_cookies: bool = True, trust_proxy: bool = False, quiet: bool = False):
        self.arena = arena
        self.secure_cookies = secure_cookies
        self.trust_proxy = trust_proxy
        self.quiet = quiet
        self.static = _load_static()
        self.cookie_name = "__Host-arena_sid" if secure_cookies else "arena_sid"
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._stop = threading.Event()
        super().__init__(addr, Handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):      # too many open connections: drop this one
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.arena.db.close_thread()
            self._slots.release()

    def handle_error(self, request, client_address):
        if not self.quiet and not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)

    def start_clock(self, interval: float = 0.25) -> threading.Thread:
        """The tick: every `interval` seconds, fill orders for any bar the clock has passed."""
        def run():
            while not self._stop.wait(interval):
                try:
                    self.arena.advance_all()
                except Exception as exc:        # keep ticking; the next pass retries
                    if not self.quiet:
                        print(f"arena clock: {type(exc).__name__}: {exc}", file=sys.stderr)
        t = threading.Thread(target=run, name="arena-clock", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()
        self.shutdown()
        self.server_close()


ROUTES: list[tuple[str, re.Pattern, str, str]] = []     # method, pattern, handler method, who


def route(method: str, pattern: str, who: str = "user"):
    def deco(fn):
        ROUTES.append((method, re.compile(pattern), fn.__name__, who))
        return fn
    return deco


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "arena"
    sys_version = ""
    timeout = 20                         # seconds a connection may sit idle or dribble bytes
    server: ArenaServer

    # ---- plumbing --------------------------------------------------------------------------

    def log_message(self, fmt, *args):
        if not self.server.quiet:
            sys.stderr.write("%s - [%s] %s\n" % (self.client_ip(), self.log_date_time_string(), fmt % args))

    def log_error(self, fmt, *args):
        if "timed out" not in fmt:          # idle keep-alive connections closing is not news
            self.log_message(fmt, *args)

    def client_ip(self) -> str:
        if self.server.trust_proxy:      # only when every request comes through our own tunnel
            ip = self.headers.get("CF-Connecting-IP") or (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            if ip and len(ip) <= 45 and re.fullmatch(r"[0-9A-Fa-f:.]+", ip):
                return ip
        return self.client_address[0]

    def cookie_token(self) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == self.server.cookie_name and re.fullmatch(r"[A-Za-z0-9_-]{20,128}", value):
                return value
        return None

    def set_cookie(self, token: str) -> str:
        secure = "; Secure" if self.server.secure_cookies else ""
        return f"{self.server.cookie_name}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800{secure}"

    def respond(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=()")
        self.send_header("Cache-Control", "no-store")
        if self.server.secure_cookies:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status: int, obj, extra: dict | None = None) -> None:
        self.respond(status, json.dumps(obj, separators=(",", ":")).encode("utf-8"), "application/json; charset=utf-8", extra)

    def fail(self, status: int, message: str) -> None:
        self.json(status, {"error": message})

    def send_error(self, code, message=None, explain=None):     # the base class's own errors (bad request line etc.)
        self.close_connection = True
        try:
            self.respond(code, json.dumps({"error": message or "error"}).encode(), "application/json; charset=utf-8",
                         {"Connection": "close"})
        except Exception:
            pass

    def read_json(self) -> dict:
        return self.data

    def _read_body(self) -> dict:
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise ArenaError("send JSON")
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            raise ArenaError("Content-Length is required") from None
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            raise ArenaError("request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ArenaError("bad JSON") from None
        if not isinstance(data, dict):
            raise ArenaError("bad JSON")
        return data

    # ---- dispatch --------------------------------------------------------------------------

    def do_GET(self):
        self.dispatch("GET")

    def do_HEAD(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def dispatch(self, method: str) -> None:
        try:
            self._dispatch(method)
        except ValidationError as exc:
            self.fail(400, str(exc))
        except markets.FutureBarError as exc:
            self.fail(403, str(exc))
        except ArenaError as exc:
            self.fail(exc.status, str(exc))
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as exc:         # never leak a traceback to a client
            if not self.server.quiet:
                print(f"arena: {self.command} {self.path.split('?')[0]}: {type(exc).__name__}: {exc}", file=sys.stderr)
            self.close_connection = True
            try:
                self.fail(500, "server error")
            except Exception:
                pass

    def _dispatch(self, method: str) -> None:
        arena = self.server.arena
        if len(self.path) > 2048:
            return self.fail(414, "URL too long")
        url = urlsplit(self.path)
        path = url.path
        self.query = {k: v[0] for k, v in parse_qs(url.query, max_num_fields=10).items()}
        if not arena.limiter.allow(f"req:{self.client_ip()}", REQUESTS_PER_MINUTE, 60):
            return self.fail(429, "too many requests")
        token = self.cookie_token()
        self.token = token
        self.user = arena.session_user(token)

        if method == "POST":
            # Every POST needs the CSRF token that goes with this browser's cookie, and must not
            # come from another site.
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
                self.close_connection = True
                return self.fail(403, "cross-site request refused")
            if not security.csrf_ok(arena.secret, token, self.headers.get("X-CSRF-Token")):
                self.close_connection = True
                return self.fail(403, "missing or wrong CSRF token")
            try:
                self.data = self._read_body()       # always consumed, so keep-alive stays in step
            except ArenaError:
                self.close_connection = True
                raise
        elif path in PAGES:
            name, who = PAGES[path]
            if who != "anyone" and self.user is None:
                return self.respond(302, b"", "text/plain; charset=utf-8", {"Location": "/login"})
            if who == "admin" and self.user["role"] != "admin":
                return self.fail(404, "not found")
            ctype, body = self.server.static[name]
            return self.respond(200, body, ctype)
        elif path.startswith("/static/"):
            hit = self.server.static.get(path[len("/static/"):])
            if hit is None or hit[0].startswith("text/html"):
                return self.fail(404, "not found")
            return self.respond(200, hit[1], hit[0], {"Cache-Control": "no-cache"})
        elif path == "/favicon.ico":
            return self.respond(200, self.server.static["favicon.ico"][1], "image/x-icon", {"Cache-Control": "max-age=86400"})
        elif path == "/robots.txt":
            return self.respond(200, b"User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")

        for m, pattern, name, who in ROUTES:
            match = pattern.fullmatch(path) if m == method else None
            if match:
                if who != "anyone" and self.user is None:
                    raise AuthError("log in first")
                if who == "admin" and self.user["role"] != "admin":
                    raise Forbidden("admins only")
                return getattr(self, name)(*[int(g) for g in match.groups()])
        self.fail(404, "not found")

    # ---- session ---------------------------------------------------------------------------

    def _me(self, token: str | None, user, fresh_cookie: bool) -> None:
        body = {"user": None if user is None else {"username": user["username"], "display_name": user["display_name"],
                                                    "admin": user["role"] == "admin"},
                "csrf": security.csrf_token(self.server.arena.secret, token)}
        self.json(200, body, {"Set-Cookie": self.set_cookie(token)} if fresh_cookie else None)

    @route("GET", r"/api/me", "anyone")
    def api_me(self):
        """Who am I, and my CSRF token. A browser with no cookie gets an anonymous one here, so
        that even the login and sign-up POSTs carry a CSRF token."""
        if self.token is None or (self.user is None and self.query.get("fresh") == "1"):
            return self._me(security.new_token(), None, True)
        self._me(self.token, self.user, False)

    @route("POST", r"/api/signup", "anyone")
    def api_signup(self):
        d = self.read_json()
        token = self.server.arena.signup(d.get("invite"), d.get("username"), d.get("display_name"), d.get("password"), self.client_ip())
        self._me(token, self.server.arena.session_user(token), True)

    @route("POST", r"/api/login", "anyone")
    def api_login(self):
        d = self.read_json()
        token = self.server.arena.login(d.get("username"), d.get("password"), self.client_ip())    # a new token: no session fixation
        self._me(token, self.server.arena.session_user(token), True)

    @route("POST", r"/api/logout", "anyone")
    def api_logout(self):
        self.read_json()
        self.server.arena.logout(self.token)
        self._me(security.new_token(), None, True)

    # ---- challenges and trading ------------------------------------------------------------

    @route("GET", r"/api/challenges")
    def api_challenges(self):
        self.json(200, {"challenges": self.server.arena.list_challenges(self.user), "server_now": self.server.arena.clock()})

    @route("POST", r"/api/challenges/(\d{1,9})/join")
    def api_join(self, cid):
        self.read_json()
        self.server.arena.join(self.user, cid)
        self.json(200, {"ok": True})

    @route("GET", r"/api/challenges/(\d{1,9})/state")
    def api_state(self, cid):
        self.json(200, self.server.arena.state(self.user, cid))

    @route("GET", r"/api/challenges/(\d{1,9})/bars")
    def api_bars(self, cid):
        raw = self.query.get("from", "0")
        if not re.fullmatch(r"\d{1,6}", raw):
            raise ValidationError("from must be a bar index")
        self.json(200, self.server.arena.bars(cid, int(raw)))       # FutureBarError -> 403

    @route("POST", r"/api/challenges/(\d{1,9})/orders")
    def api_order(self, cid):
        d = self.read_json()
        order = self.server.arena.place_order(self.user, cid, d.get("symbol"), d.get("side"), d.get("qty"),
                                              d.get("type", "market"), d.get("limit_price"))
        self.json(200, {"order": order})

    @route("POST", r"/api/challenges/(\d{1,9})/orders/(\d{1,12})/cancel")
    def api_cancel(self, cid, oid):
        self.read_json()
        self.server.arena.cancel_order(self.user, cid, oid)
        self.json(200, {"ok": True})

    @route("GET", r"/api/challenges/(\d{1,9})/leaderboard")
    def api_leaderboard(self, cid):
        self.json(200, self.server.arena.leaderboard(self.user, cid))

    @route("GET", r"/api/results")
    def api_results(self):
        self.json(200, {"results": self.server.arena.results(self.user)})

    # ---- admin -----------------------------------------------------------------------------

    @route("GET", r"/api/admin/overview", "admin")
    def api_admin_overview(self):
        self.json(200, self.server.arena.admin_overview())

    @route("POST", r"/api/admin/challenges", "admin")
    def api_admin_challenge(self):
        d = self.read_json()
        opts = {k: d[k] for k in ("description", "starting_cash", "max_leverage", "max_position", "commission_bps",
                                  "half_spread_bps", "min_trades", "min_active_days") if d.get(k) is not None}
        cid = self.server.arena.create_challenge(d.get("name"), d.get("days"), d.get("seconds_per_day"), d.get("start_ts"), **opts)
        self.json(200, {"id": cid})

    @route("POST", r"/api/admin/invites", "admin")
    def api_admin_invite(self):
        d = self.read_json()
        code = self.server.arena.create_invite(d.get("uses", 1), d.get("note") or "", self.user["id"])
        self.json(200, {"code": code})

    @route("POST", r"/api/admin/invites/(\d{1,9})/revoke", "admin")
    def api_admin_revoke(self, iid):
        self.read_json()
        self.server.arena.revoke_invite(iid)
        self.json(200, {"ok": True})

    @route("POST", r"/api/admin/users/(\d{1,9})/disable", "admin")
    def api_admin_disable(self, uid):
        d = self.read_json()
        if not isinstance(d.get("disabled"), bool):
            raise ValidationError("disabled must be true or false")
        self.server.arena.set_disabled(uid, d["disabled"])
        self.json(200, {"ok": True})

    @route("GET", r"/api/admin/challenges/(\d{1,9})/standings", "admin")
    def api_admin_standings(self, cid):
        self.json(200, self.server.arena.standings(cid))

    @route("GET", r"/api/admin/challenges/(\d{1,9})/standings\.csv", "admin")
    def api_admin_csv(self, cid):
        body = self.server.arena.standings_csv(cid).encode("utf-8")
        self.respond(200, body, "text/csv; charset=utf-8", {"Content-Disposition": f'attachment; filename="arena-standings-{cid}.csv"'})


def make_server(arena: Arena, host: str = "127.0.0.1", port: int = 8790, **kw) -> ArenaServer:
    return ArenaServer((host, port), arena, **kw)


def serve(db_path: str, host: str, port: int, *, secure_cookies: bool = True, trust_proxy: bool = False) -> None:
    arena = Arena(db_path)
    srv = make_server(arena, host, port, secure_cookies=secure_cookies, trust_proxy=trust_proxy)
    srv.start_clock()
    print(f"arena on http://{host}:{srv.server_address[1]}  db={db_path}  secure_cookies={secure_cookies}  trust_proxy={trust_proxy}",
          file=sys.stderr)
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("warning: listening beyond localhost. Put a TLS-terminating tunnel in front; do not expose this port directly.", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv._stop.set()
        srv.server_close()
