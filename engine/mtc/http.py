"""Tiny JSON-over-HTTP helper (standard library only), shared by venue adapters and data sources.

Anything that calls an API takes an `http` argument with this signature, so tests can pass a
fake instead of hitting the network.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request


class HTTPError(Exception):
    def __init__(self, status: int, body: str, url: str):
        super().__init__(f"HTTP {status} from {url}: {body[:300]}")
        self.status, self.body, self.url = status, body, url


def request(method: str, url: str, *, headers: dict | None = None, params: dict | None = None,
            json_body: dict | None = None, timeout: float = 15.0, retries: int = 2):
    """Send a request and return the parsed JSON (or None for an empty body).
    Retries on 429 and 5xx with backoff; raises HTTPError on other failures."""
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(clean, doseq=True)}"
    data = json.dumps(json_body).encode() if json_body is not None else None
    hdrs = {"Accept": "application/json", "User-Agent": "mtc-engine"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if (e.code == 429 or e.code >= 500) and attempt < retries:
                time.sleep(0.5 * 2 ** attempt)
                continue
            raise HTTPError(e.code, body, url) from None
        except urllib.error.URLError:
            if attempt < retries:
                time.sleep(0.5 * 2 ** attempt)
                continue
            raise
