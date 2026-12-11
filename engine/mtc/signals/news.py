"""Where text comes from: Alpaca's news API, or any JSONL file.

Alpaca keys come from the environment (APCA_API_KEY_ID, APCA_API_SECRET_KEY), never the repo.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from ..http import request
from .store import to_utc_naive

NEWS_URL = "https://data.alpaca.markets/v1beta1/news"


def _rfc3339(ts) -> str:
    from datetime import timezone
    from zoneinfo import ZoneInfo
    et = to_utc_naive(ts).replace(tzinfo=ZoneInfo("America/New_York"))     # engine time -> UTC for the API
    return et.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _headers() -> dict:
    return {"APCA-API-KEY-ID": os.environ.get("APCA_API_KEY_ID", ""),
            "APCA-API-SECRET-KEY": os.environ.get("APCA_API_SECRET_KEY", "")}


def fetch_news(symbols: list[str], start, end=None, http=request, limit: int = 50,
               max_pages: int = 10_000) -> list[dict]:
    """All Alpaca news for `symbols` between start and end, oldest first, as store items."""
    headers = _headers()
    if http is request and not (headers["APCA-API-KEY-ID"] and headers["APCA-API-SECRET-KEY"]):
        raise RuntimeError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY to fetch Alpaca news")
    params = {"symbols": ",".join(s.upper() for s in symbols), "start": _rfc3339(start),
              "end": _rfc3339(end) if end else None, "limit": min(int(limit), 50),
              "include_content": "false", "sort": "asc"}
    items: list[dict] = []
    for _ in range(max_pages):
        resp = http("GET", NEWS_URL, headers=headers, params=params) or {}
        for n in resp.get("news", []):
            items.append({
                "id": f"alpaca:{n['id']}",
                "source": "alpaca:" + (n.get("source") or ""),
                "ts": to_utc_naive(n["created_at"]),
                "symbols": [s.upper() for s in n.get("symbols", [])],
                "headline": n.get("headline", ""),
                "body": n.get("summary", ""),
                "url": n.get("url", ""),
            })
        token = resp.get("next_page_token")
        if not token:
            break
        params = {**params, "page_token": token}
    return items


def import_jsonl(path: str | Path, source: str | None = None) -> list[dict]:
    """One JSON object per line: id, ts, symbols, headline, body (optional url, source)."""
    out = []
    with Path(path).open() as f:
        for i, line in enumerate(f, 1):
            if not line.strip():
                continue
            d = json.loads(line)
            missing = [k for k in ("id", "ts", "symbols") if k not in d]
            if missing:
                raise ValueError(f"{path}:{i}: missing {missing}")
            out.append({"id": str(d["id"]), "source": d.get("source", source or Path(path).stem),
                        "ts": to_utc_naive(d["ts"]), "symbols": [s.upper() for s in d["symbols"]],
                        "headline": d.get("headline", ""), "body": d.get("body", ""),
                        "url": d.get("url", "")})
    return out
