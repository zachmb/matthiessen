"""Polite, cached HTTP client for SEC EDGAR (standard library only).

SEC fair-access rules: declare a User-Agent and stay under 10 requests/second. This client
spaces requests so that all threads together stay at or below `max_rps`, retries 429/5xx with
backoff, and keeps every response on disk (gzipped) keyed by URL, so a re-run costs no requests.

Times: EDGAR's JSON `acceptanceDateTime` is true UTC (see docs/EDGAR.md). `to_et()` converts
it to the project convention, naive America/New_York.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_USER_AGENT = "mtc-research admin@example.org"
ET = ZoneInfo("America/New_York")
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{name}"


class EdgarError(Exception):
    def __init__(self, status: int, url: str, body: str = ""):
        super().__init__(f"EDGAR HTTP {status} for {url}: {body[:200]}")
        self.status, self.url = status, url


class EdgarNotFound(EdgarError):
    pass


def to_et(ts) -> datetime:
    """EDGAR timestamp -> naive America/New_York datetime.

    Strings ending in Z or carrying an offset (the JSON APIs: '2026-01-29T21:30:33.000Z') are
    real UTC instants and are converted. Strings with no zone (the filing index page and SGML
    header: '2026-01-29 16:30:33', '20260129163033') are already Eastern and are kept as is."""
    if isinstance(ts, datetime):
        dt = ts
    else:
        s = str(ts).strip()
        if re.fullmatch(r"\d{14}", s):
            return datetime.strptime(s, "%Y%m%d%H%M%S")
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(ET).replace(tzinfo=None)


class RateLimiter:
    """Hands out start slots at least 1/max_rps apart, shared by every thread."""

    def __init__(self, max_rps: float, clock=time.monotonic, sleep=time.sleep):
        self.interval = 1.0 / max_rps
        self.clock, self.sleep = clock, sleep
        self._next = 0.0
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            now = self.clock()
            slot = max(now, self._next)
            self._next = slot + self.interval
        if slot > now:
            self.sleep(slot - now)


_CA_BUNDLES = ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt")
_ssl_ctx = None


def _ssl_context() -> ssl.SSLContext:
    """Verifying TLS context. Some Python builds (python.org on macOS) ship with no CA store;
    in that case load the system bundle. Verification is never turned off."""
    global _ssl_ctx
    if _ssl_ctx is None:
        ctx = ssl.create_default_context()
        if not ctx.cert_store_stats().get("x509_ca"):
            for path in _CA_BUNDLES:
                if os.path.exists(path):
                    ctx.load_verify_locations(cafile=path)
                    break
        _ssl_ctx = ctx
    return _ssl_ctx


def urllib_fetch(url: str, headers: dict, timeout: float = 30.0) -> tuple[int, bytes]:
    """Default transport: (status, raw body). Never raises for an HTTP status."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class EdgarClient:
    """`http(url, headers) -> (status, body_bytes)` can be injected; tests pass a fake."""

    def __init__(self, cache_dir, user_agent: str | None = None, max_rps: float = 8, http=None,
                 retries: int = 4, backoff: float = 1.0, sleep=time.sleep, clock=time.monotonic):
        self.cache_dir = Path(cache_dir)
        self.user_agent = user_agent or os.environ.get("MTC_SEC_USER_AGENT") or DEFAULT_USER_AGENT
        self.http = http or urllib_fetch
        self.retries, self.backoff, self._sleep = retries, backoff, sleep
        self.limiter = RateLimiter(max_rps, clock=clock, sleep=sleep)
        self.requests = 0          # network requests actually sent
        self.cache_hits = 0
        self._count_lock = threading.Lock()

    # ---- cache ----------------------------------------------------------------------
    def _path(self, url: str) -> Path:
        host, _, rest = url.split("://", 1)[-1].partition("/")
        tail = re.sub(r"[^A-Za-z0-9._-]+", "_", rest)[-80:]
        return self.cache_dir / host / f"{tail}__{hashlib.sha1(url.encode()).hexdigest()[:12]}.gz"

    def _read_cache(self, url: str, max_age: float | None) -> bytes | None:
        p = self._path(url)
        try:
            if max_age is not None and time.time() - p.stat().st_mtime > max_age:
                return None
            with gzip.open(p, "rb") as f:
                return f.read()
        except (OSError, EOFError):
            return None

    def _write_cache(self, url: str, body: bytes) -> None:
        p = self._path(url)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with gzip.open(tmp, "wb", compresslevel=5) as f:
            f.write(body)
        os.replace(tmp, p)

    # ---- fetch ----------------------------------------------------------------------
    def get(self, url: str, max_age: float | None = None) -> bytes:
        """Body of `url`. Served from disk when cached; `max_age` (seconds) limits how old a
        cached copy may be. None means the document never changes (archived filings)."""
        body = self._read_cache(url, max_age)
        if body is not None:
            with self._count_lock:
                self.cache_hits += 1
            return body
        headers = {"User-Agent": self.user_agent, "Accept-Encoding": "gzip", "Accept": "*/*"}
        status, body, err = 0, b"", None
        for attempt in range(self.retries + 1):
            self.limiter.acquire()
            with self._count_lock:
                self.requests += 1
            try:
                status, body = self.http(url, headers)
                err = None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
                    raise EdgarError(0, url, repr(e)) from None      # retrying won't help
                status, body, err = 0, b"", e
            if status == 200:
                if body[:2] == b"\x1f\x8b":
                    body = gzip.decompress(body)
                self._write_cache(url, body)
                return body
            if status == 404:
                raise EdgarNotFound(404, url)
            if (status == 0 or status == 429 or status >= 500) and attempt < self.retries:
                self._sleep(self.backoff * 2 ** attempt)
                continue
            break
        if err is not None:
            raise EdgarError(0, url, repr(err))
        raise EdgarError(status, url, body[:200].decode(errors="replace"))

    def get_json(self, url: str, max_age: float | None = None):
        return json.loads(self.get(url, max_age))

    def get_text(self, url: str, max_age: float | None = None) -> str:
        return self.get(url, max_age).decode("utf-8", errors="replace")

    def companyfacts(self, cik: int, max_age: float | None = 86400.0) -> dict:
        return self.get_json(FACTS_URL.format(cik=int(cik)), max_age)


def _rows(block: dict) -> list[dict]:
    """Column arrays of one submissions block -> one dict per filing."""
    out = []
    n = len(block.get("accessionNumber", []))
    col = lambda k: block.get(k) or [""] * n
    for acc, form, fdate, rdate, accepted, items, doc in zip(
            col("accessionNumber"), col("form"), col("filingDate"), col("reportDate"),
            col("acceptanceDateTime"), col("items"), col("primaryDocument")):
        try:
            acc_dt = to_et(accepted) if accepted else None
        except ValueError:
            acc_dt = None
        out.append({"accession": acc, "form": form, "filing_date": fdate, "report_date": rdate,
                    "accepted": acc_dt, "items": [i.strip() for i in (items or "").split(",") if i.strip()],
                    "primary_doc": doc or ""})
    return out


def filings(client: EdgarClient, cik: int, start: date | None = None,
            max_age: float | None = 86400.0) -> list[dict]:
    """Every filing of a company, oldest first, from the submissions API. Older pages
    (filings.files) are fetched only if they reach back to `start` (None = all of them).
    `accepted` is the acceptance time as naive ET."""
    sub = client.get_json(SUBMISSIONS_URL.format(cik=int(cik)), max_age)
    rows = _rows(sub["filings"]["recent"])
    for f in sub["filings"].get("files", []):
        if start is not None and f.get("filingTo") and f["filingTo"] < start.isoformat():
            continue
        # an older page only changes when filings roll out of "recent"; a long max_age is fine
        rows += _rows(client.get_json(f"https://data.sec.gov/submissions/{f['name']}",
                                      None if max_age is None else max_age * 30))
    seen, out = set(), []
    for r in rows:
        if r["accession"] in seen:
            continue
        seen.add(r["accession"])
        if start is None or not r["filing_date"] or r["filing_date"] >= start.isoformat():
            out.append(r)
    out.sort(key=lambda r: (r["accepted"] or datetime.min, r["accession"]))
    return out


def archive_url(cik: int, accession: str, name: str) -> str:
    return ARCHIVE_URL.format(cik=int(cik), acc=accession.replace("-", ""), name=name)


__all__ = ["EdgarClient", "EdgarError", "EdgarNotFound", "RateLimiter", "to_et", "filings",
           "archive_url", "urllib_fetch", "DEFAULT_USER_AGENT", "ET"]
