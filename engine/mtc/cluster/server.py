"""The coordinator: the job queue behind a small HTTP API, for the tailnet only.

  POST /lease      {worker, kinds, cores, mem_gb, os, gpus, vram_gb, ...}   -> {"job": {...}} or 204 (nothing to do)
  POST /heartbeat  {worker, jobs: [id, ...], load}       -> {"alive": {id: bool}}  (extends leases)
  POST /result     {worker, job, result}                 -> {"status": ok|duplicate|cancelled}
  POST /fail       {worker, job, error, retry}           -> {"status": queued|failed|stale}
  POST /refuse     {worker, job, reason}                 worker's code/data is out of date
  POST /submit     {jobs: [...], group: {...}}           -> {"group": id, "ids": [...]}
  POST /cancel     {group}                               -> {"cancelled": n}
  GET  /status                                           workers, queue depth per kind, groups
  GET  /group/<id>[?results=0]                           progress and (by default) results

Every request needs "Authorization: Bearer $MTC_CLUSTER_TOKEN". The server only binds to
loopback or a Tailscale address, and only answers peers on those networks. Jobs are data: the
API has no way to send code or commands (see jobs.py).
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import DEFAULT_PORT, TOKEN_ENV, URL_ENV
from .queue import JobQueue

log = logging.getLogger("mtc.cluster.server")

TAILNETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
MAX_BODY = 64 << 20
MIN_TOKEN = 16


def private_address(addr: str) -> bool:
    """True for loopback and Tailscale addresses (100.64.0.0/10, fd7a:115c:a1e0::/48)."""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_loopback or any(ip in n for n in TAILNETS)


def check_bind(host: str) -> None:
    """Refuse to listen anywhere but loopback or this machine's tailnet address."""
    if not host or host in ("0.0.0.0", "::"):
        raise ValueError("refusing to listen on every interface; use 127.0.0.1 or this mini's Tailscale IP "
                         "(tailscale ip -4)")
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(host, None)}
    except socket.gaierror as e:
        raise ValueError(f"cannot resolve {host!r}: {e}") from e
    bad = sorted(a for a in addrs if not private_address(a))
    if bad:
        raise ValueError(f"refusing to listen on {host} ({', '.join(bad)}): not loopback or a Tailscale address")


class Coordinator:
    def __init__(self, queue: JobQueue | str = ":memory:", token: str | None = None, host: str = "127.0.0.1",
                 port: int = DEFAULT_PORT, lease_ttl: float = 60.0, signals_db: str | None = None,
                 allowed_kinds: tuple[str, ...] | None = None):
        from .jobs import DEFAULT_KINDS
        self.token = token if token is not None else os.environ.get(TOKEN_ENV, "")
        if len(self.token) < MIN_TOKEN:
            raise ValueError(f"set {TOKEN_ENV} to a random secret of at least {MIN_TOKEN} characters "
                             "(e.g. python3 -c 'import secrets; print(secrets.token_urlsafe(32))')")
        check_bind(host)
        self.queue = queue if isinstance(queue, JobQueue) else JobQueue(queue)
        self.lease_ttl = lease_ttl
        self.signals_db = signals_db
        self.allowed_kinds = tuple(allowed_kinds or DEFAULT_KINDS)
        self.started = time.time()
        self._signals_lock = threading.Lock()
        self.httpd = ThreadingHTTPServer((host, port), _handler(self))
        self.httpd.daemon_threads = True
        self.host, self.port = self.httpd.server_address[:2]
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "Coordinator":
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.1},
                                        name="mtc-cluster-coordinator", daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self.httpd.serve_forever()

    def shutdown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread:
            self._thread.join(timeout=5)
        self.queue.close()

    # ---- the API, as plain methods (the HTTP handler only parses and dispatches) --------------------
    @staticmethod
    def _info(b: dict) -> dict:
        keep = ("host", "cores", "perf_cores", "mem_gb", "load", "slots", "kinds", "role", "nice", "pid",
                "busy", "stopping", "git", "os", "vram_gb")
        info = {k: b[k] for k in keep if k in b}
        if isinstance(b.get("gpus"), list):       # [{"name", "vram_gb"}] from nvidia-smi on PC workers
            info["gpus"] = [{"name": str(g.get("name", "?"))[:60], "vram_gb": g.get("vram_gb")}
                            for g in b["gpus"][:16] if isinstance(g, dict)]
        return info

    def lease(self, b: dict):
        worker = _str(b, "worker")
        self.queue.touch_worker(worker, self._info(b))
        kinds = [k for k in (b.get("kinds") or self.allowed_kinds) if k in self.allowed_kinds]
        if not kinds:
            return None
        job = self.queue.lease(worker, kinds, self.lease_ttl, [str(v) for v in b.get("exclude_versions") or []][:50])
        if job is None:
            return None
        return {"job": {k: job[k] for k in ("id", "kind", "payload", "data_version", "attempts", "max_attempts",
                                            "group_id")}, "lease_ttl": self.lease_ttl}

    def heartbeat(self, b: dict):
        worker = _str(b, "worker")
        self.queue.touch_worker(worker, self._info(b) if "cores" in b else None)
        return {"alive": {str(j): self.queue.heartbeat(str(j), worker, self.lease_ttl) for j in b.get("jobs") or []}}

    def result(self, b: dict):
        worker, jid = _str(b, "worker"), _str(b, "job")
        job = self.queue.job(jid)
        if job is None:
            raise ApiError(404, "unknown job")
        if (job["kind"] == "llm_score" and self.signals_db and job["status"] in ("queued", "leased")):
            # Written before the job is marked done: if this fails the worker re-posts, and the
            # write is idempotent.
            from ..signals.store import SignalStore
            from .jobs import apply_llm_result
            with self._signals_lock:
                store = SignalStore(self.signals_db)
                try:
                    apply_llm_result(store, b.get("result") or {})
                finally:
                    store.db.close()
        self.queue.touch_worker(worker)
        return {"status": self.queue.complete(jid, worker, b.get("result"))}

    def fail(self, b: dict):
        return {"status": self.queue.fail(_str(b, "job"), _str(b, "worker"), str(b.get("error", "")),
                                          retry=bool(b.get("retry", True)))}

    def refuse(self, b: dict):
        log.warning("worker %s refused job %s: %s", b.get("worker"), b.get("job"), b.get("reason"))
        return {"released": self.queue.release(_str(b, "job"), _str(b, "worker"), str(b.get("reason", "")))}

    def submit(self, b: dict):
        jobs = b.get("jobs")
        if not isinstance(jobs, list) or not jobs:
            raise ApiError(400, "jobs must be a non-empty list")
        for j in jobs:
            if not isinstance(j, dict) or j.get("kind") not in self.allowed_kinds:
                raise ApiError(400, f"job kind {j.get('kind') if isinstance(j, dict) else j!r} is not allowed; "
                                    f"allowed: {', '.join(self.allowed_kinds)}")
        group = b.get("group")
        if group is not None and not isinstance(group, dict):
            raise ApiError(400, "group must be an object")
        try:
            return self.queue.submit(jobs, group)
        except (ValueError, TypeError) as e:
            raise ApiError(400, str(e)) from e

    def cancel(self, b: dict):
        gid = _str(b, "group")
        if self.queue.group(gid, results=False) is None:
            raise ApiError(404, "unknown group")
        return {"cancelled": self.queue.cancel_group(gid)}

    def status(self) -> dict:
        self.queue.requeue_expired()
        return {"now": time.time(), "uptime": round(time.time() - self.started, 1),
                "workers": self.queue.workers(), "queue": self.queue.depth(), "groups": self.queue.groups(10)}

    def group(self, gid: str, results: bool = True):
        self.queue.requeue_expired()
        g = self.queue.group(gid, results)
        if g is None:
            raise ApiError(404, "unknown group")
        return g


class ApiError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


def _str(b: dict, key: str) -> str:
    v = b.get(key)
    if not isinstance(v, str) or not v or len(v) > 200:
        raise ApiError(400, f"missing or bad {key!r}")
    return v


def _handler(co: Coordinator):
    token = co.token.encode()
    posts = {"/lease": co.lease, "/heartbeat": co.heartbeat, "/result": co.result, "/fail": co.fail,
             "/refuse": co.refuse, "/submit": co.submit, "/cancel": co.cancel}

    class Handler(BaseHTTPRequestHandler):
        server_version = "mtc-cluster"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.client_address[0], fmt % args)

        def _send(self, code: int, obj=None, headers: dict | None = None) -> None:
            body = b"" if obj is None else json.dumps(obj).encode()
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            if obj is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if not private_address(self.client_address[0]):
                self.close_connection = True
                self._send(403, {"error": "tailnet only"})
                return False
            got = self.headers.get("Authorization", "")
            scheme, _, value = got.partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(value.strip().encode(), token):
                self.close_connection = True
                self._send(401, {"error": "missing or wrong bearer token"}, {"WWW-Authenticate": "Bearer"})
                return False
            return True

        def _run(self, fn, *args) -> None:
            try:
                out = fn(*args)
            except ApiError as e:
                self._send(e.code, {"error": str(e)})
            except Exception as e:                    # never take the coordinator down
                log.exception("request failed")
                self._send(500, {"error": f"{type(e).__name__}: {e}"})
            else:
                self._send(204) if out is None else self._send(200, out)

        def do_GET(self):
            if not self._authorized():
                return
            u = urlparse(self.path)
            if u.path == "/status":
                self._run(co.status)
            elif u.path.startswith("/group/"):
                results = parse_qs(u.query).get("results", ["1"])[0] != "0"
                self._run(co.group, u.path[len("/group/"):], results)
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._authorized():
                return
            fn = posts.get(urlparse(self.path).path)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if fn is None or n < 0 or n > MAX_BODY:
                self.close_connection = True
                self._send(404 if fn is None else 413, {"error": "not found" if fn is None else "bad length"})
                return
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
            except ValueError as e:
                self._send(400, {"error": f"bad JSON: {e}"})
                return
            self._run(fn, body)

    return Handler


# ---- client ---------------------------------------------------------------------------------------

class ClusterError(RuntimeError):
    def __init__(self, code: int, msg: str):
        super().__init__(f"coordinator said {code}: {msg}" if code else msg)
        self.code = code


class Client:
    """Talks to the coordinator. url and token default to MTC_CLUSTER_URL / MTC_CLUSTER_TOKEN."""

    def __init__(self, url: str | None = None, token: str | None = None, timeout: float = 30.0):
        self.url = (url or os.environ.get(URL_ENV) or f"http://127.0.0.1:{DEFAULT_PORT}").rstrip("/")
        if not self.url.startswith(("http://", "https://")):
            self.url = "http://" + self.url
        self.token = token if token is not None else os.environ.get(TOKEN_ENV, "")
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never via a proxy

    def _call(self, method: str, path: str, body: dict | None = None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", "")
            except Exception:
                msg = e.reason
            finally:
                e.close()
            raise ClusterError(e.code, str(msg)) from None
        except (urllib.error.URLError, OSError) as e:
            raise ClusterError(0, f"cannot reach the coordinator at {self.url}: {getattr(e, 'reason', e)}") from None

    def lease(self, **info):
        return self._call("POST", "/lease", info)

    def heartbeat(self, worker: str, jobs: list[str], **info) -> dict:
        return self._call("POST", "/heartbeat", {"worker": worker, "jobs": jobs, **info})

    def result(self, worker: str, job: str, result) -> dict:
        return self._call("POST", "/result", {"worker": worker, "job": job, "result": result})

    def fail(self, worker: str, job: str, error: str, retry: bool = True) -> dict:
        return self._call("POST", "/fail", {"worker": worker, "job": job, "error": error, "retry": retry})

    def refuse(self, worker: str, job: str, reason: str) -> dict:
        return self._call("POST", "/refuse", {"worker": worker, "job": job, "reason": reason})

    def submit(self, jobs: list[dict], group: dict | None = None) -> dict:
        return self._call("POST", "/submit", {"jobs": jobs, "group": group})

    def cancel(self, group: str) -> dict:
        return self._call("POST", "/cancel", {"group": group})

    def status(self) -> dict:
        return self._call("GET", "/status")

    def group(self, group: str, results: bool = True) -> dict:
        return self._call("GET", f"/group/{group}" + ("" if results else "?results=0"))
