"""Alpaca (US stocks and ETFs): paper and live trading through the same adapter.

Keys come from APCA_API_KEY_ID / APCA_API_SECRET_KEY on the machine running it, never from
the repo. Paper (https://paper-api.alpaca.markets) behaves like the real venue without money,
so `mtc alpaca-run --mode paper` is the last step before live.

Fills are found by polling account activities (type FILL), and order status by polling each
in-flight order. Both are rate-limited by `poll_seconds`.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

from ..alerts import Alerter
from ..http import HTTPError, request
from ..types import Bar, Fill, Order, Side
from .base import Broker

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
DONE_STATUSES = {"canceled", "expired", "rejected", "done_for_day", "replaced", "stopped", "suspended"}


def to_engine_time(utc_naive: datetime) -> datetime:
    """Naive UTC -> naive US/Eastern, the engine's clock (bars, signals and fills all use it)."""
    from zoneinfo import ZoneInfo
    return utc_naive.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)


def parse_ts(s: str) -> datetime:
    """Alpaca timestamps are RFC 3339, e.g. 2026-12-11T14:30:00.123456789Z. Returned naive UTC."""
    s = s.replace("Z", "+00:00")
    if "." in s:                                     # trim nanoseconds to microseconds
        head, frac = s.split(".", 1)
        digits = "".join(ch for ch in frac if ch.isdigit())
        tz = frac[len(digits):]
        s = f"{head}.{digits[:6].ljust(6, '0')}{tz}"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _num(x) -> float:
    return float(x) if x not in (None, "") else 0.0


def _fmt_qty(q: float) -> str:
    return f"{q:.9f}".rstrip("0").rstrip(".") if q != int(q) else str(int(q))


class AlpacaBroker(Broker):
    name = "alpaca"
    reconciles = True            # paper and live accounts are both real venue state

    def __init__(self, paper: bool = True, key: str | None = None, secret: str | None = None,
                 http=request, poll_seconds: float = 2.0, clock=time.time, fee_bps: float = 0.0,
                 alerts: Alerter | None = None):
        key = key or os.environ.get("APCA_API_KEY_ID")
        secret = secret or os.environ.get("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise RuntimeError("Alpaca keys missing: set APCA_API_KEY_ID and APCA_API_SECRET_KEY "
                               f"(from your {'paper' if paper else 'live'} account's API page)")
        self.paper = paper
        self.live = not paper
        self.base = PAPER_URL if paper else LIVE_URL
        self.headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self.http = http
        self.poll_seconds = poll_seconds
        self.clock = clock
        self.fee_bps = fee_bps / 1e4
        self.alerts = alerts or Alerter("env")
        self.by_broker: dict[str, Order] = {}        # Alpaca order id -> our order
        self.by_ours: dict[str, Order] = {}          # our order id -> our order
        self.seen_activities: set[str] = set()
        self.unknown_activities: list[str] = []      # fills for orders we didn't send (manual trades)
        self.errors: dict[str, str] = {}             # our order id -> rejection message
        self._cancels: list[str] = []
        self._after: str | None = None               # last seen activity transaction_time
        self._last_poll = float("-inf")

    # ---- HTTP -----------------------------------------------------------------------
    def _call(self, method: str, path: str, **kw):
        return self.http(method, self.base + path, headers=self.headers, **kw)

    # ---- orders ---------------------------------------------------------------------
    def submit(self, order: Order) -> None:
        body = {"symbol": order.symbol, "qty": _fmt_qty(order.qty), "side": order.side.value,
                "type": "market" if order.limit is None else "limit", "time_in_force": "day",
                "client_order_id": order.id}
        if order.limit is not None:
            body["limit_price"] = f"{order.limit:.4f}".rstrip("0").rstrip(".")
        self.by_ours[order.id] = order
        try:
            resp = self._call("POST", "/v2/orders", json_body=body)
        except HTTPError as e:
            self.errors[order.id] = e.body or str(e)
            self._cancels.append(order.id)           # gateway stops counting it as in flight
            self.alerts.send(f"ALPACA REJECTED {order.strategy} {order.side.value} {order.qty:g} {order.symbol}: {e.body[:200]}")
            return
        order.broker_id = resp["id"]
        self.by_broker[order.broker_id] = order

    def cancel(self, order_id: str) -> None:
        o = self.by_ours.get(order_id)
        if o is not None and o.broker_id:
            self._call("DELETE", f"/v2/orders/{o.broker_id}")

    def drain_cancels(self) -> list[str]:
        out, self._cancels = self._cancels, []
        return out

    # ---- polling ----------------------------------------------------------------------
    def on_bar(self, bar: Bar) -> list[Fill]:
        now = self.clock()
        if now - self._last_poll < self.poll_seconds:
            return []
        self._last_poll = now
        fills = self._poll_fills()
        self._poll_orders()
        return fills

    def _poll_fills(self) -> list[Fill]:
        fills: list[Fill] = []
        page_token = None
        newest = self._after
        # Start a second before the newest fill seen, in case another fill shares its timestamp;
        # activity ids dedupe the overlap. The same `after` is used for every page of this poll.
        after = None if self._after is None else \
            (parse_ts(self._after) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        while True:
            params = {"direction": "asc", "page_size": 100, "after": after, "page_token": page_token}
            acts = self._call("GET", "/v2/account/activities/FILL", params=params) or []
            for a in acts:
                aid = a["id"]
                if newest is None or a["transaction_time"] > newest:
                    newest = a["transaction_time"]
                if aid in self.seen_activities:
                    continue
                self.seen_activities.add(aid)
                o = self.by_broker.get(a.get("order_id"))
                if o is None:
                    self.unknown_activities.append(aid)
                    continue
                qty, px = _num(a["qty"]), _num(a["price"])
                fills.append(Fill(o.id, o.strategy, a["symbol"], Side(a["side"]), qty, px,
                                  qty * px * self.fee_bps, to_engine_time(parse_ts(a["transaction_time"]))))
            if len(acts) < 100:
                break
            page_token = acts[-1]["id"]
        self._after = newest
        return fills

    def _poll_orders(self) -> None:
        for bid, o in list(self.by_broker.items()):
            if o.remaining <= 1e-9:
                self.by_broker.pop(bid, None)
                continue
            try:
                r = self._call("GET", f"/v2/orders/{bid}")
            except HTTPError:
                continue
            status = r.get("status", "")
            if status in DONE_STATUSES:
                filled = _num(r.get("filled_qty"))
                if filled + 1e-9 < o.qty:            # unfilled remainder is gone
                    self._cancels.append(o.id)
                self.by_broker.pop(bid, None)

    # ---- account ----------------------------------------------------------------------
    def positions(self) -> dict[str, float]:
        out = {}
        for p in self._call("GET", "/v2/positions") or []:
            q = _num(p["qty"])
            if p.get("side") == "short" and q > 0:
                q = -q
            out[p["symbol"]] = q
        return out

    def account(self) -> dict:
        return self._call("GET", "/v2/account")

    def clock_info(self) -> dict:
        return self._call("GET", "/v2/clock")
