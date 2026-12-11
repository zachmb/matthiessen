"""Shared test helpers: a clock you move by hand, a throwaway arena, and a tiny HTTP client."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading

from arena.core import Arena
from arena.server import make_server

PASSWORD = "correct horse battery"


class FakeClock:
    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def new_arena():
    """(arena, clock, cleanup) on a temporary database file."""
    tmp = tempfile.TemporaryDirectory()
    clock = FakeClock()
    arena = Arena(os.path.join(tmp.name, "test.db"), clock=clock)

    def cleanup():
        arena.db.close()
        tmp.cleanup()
    return arena, clock, cleanup


def user(arena, name: str, role: str = "user"):
    arena.create_user(name, f"Player {name}" if role == "user" else f"Boss {name}", PASSWORD, role=role)
    return arena.db.one("SELECT id, username, display_name, role FROM users WHERE username = ?", (name,))


def live_challenge(arena, clock, days: int = 30, **kw) -> int:
    """A challenge with 10-second days that started just now (bar 0 is visible)."""
    return arena.create_challenge(kw.pop("name", "Test"), days, 10, clock.now, seed=kw.pop("seed", 7), **kw)


class Client:
    """One browser: keeps its cookie and CSRF token."""

    def __init__(self, port: int):
        self.port, self.cookie, self.csrf = port, None, None

    def request(self, method, path, body=None, headers=None, csrf=True, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {}
        if self.cookie:
            h["Cookie"] = self.cookie
        data = raw
        if method == "POST":
            if raw is None:
                data = json.dumps(body or {}).encode()
            h["Content-Type"] = "application/json"
            if csrf and self.csrf:
                h["X-CSRF-Token"] = self.csrf
        h.update(headers or {})
        conn.request(method, path, body=data, headers=h)
        res = conn.getresponse()
        text = res.read().decode("utf-8")
        for k, v in res.getheaders():
            if k.lower() == "set-cookie":
                self.cookie = v.split(";")[0]
        res.text = text
        res.set_cookie = res.getheader("Set-Cookie")
        try:
            res.data = json.loads(text) if text else None
        except ValueError:
            res.data = None
        conn.close()
        if res.data and isinstance(res.data, dict) and "csrf" in res.data:
            self.csrf = res.data["csrf"]
        return res

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body, **kw)

    def hello(self):
        """What the page scripts do first: fetch a cookie and the CSRF token."""
        return self.get("/api/me")


class ServerCase:
    """Mixin: a real server on an ephemeral port, with a hand-moved clock and no clock thread."""

    secure_cookies = False

    def start(self):
        self.arena, self.clock, self._cleanup = new_arena()
        self.srv = make_server(self.arena, "127.0.0.1", 0, secure_cookies=self.secure_cookies, quiet=True)
        self.port = self.srv.server_address[1]
        self._thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def stop(self):
        self.srv.stop()
        self._thread.join(5)
        self._cleanup()

    def client(self) -> Client:
        c = Client(self.port)
        c.hello()
        return c

    def logged_in(self, name: str, role: str = "user") -> Client:
        user(self.arena, name, role)
        c = self.client()
        res = c.post("/api/login", {"username": name, "password": PASSWORD})
        assert res.status == 200, res.text
        return c
