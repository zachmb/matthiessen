"""Every order, fill, risk event and payout, in SQLite.

SQLite is enough for one production box. Positions and P&L are rebuilt from fills, so the
fills table is the source of truth.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from .types import Fill, Order, Side

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY, strategy TEXT, symbol TEXT, side TEXT, qty REAL, lim REAL,
  ts TEXT, status TEXT, reason TEXT, mode TEXT, filled REAL DEFAULT 0, arrival REAL, broker_id TEXT);
CREATE TABLE IF NOT EXISTS fills (
  order_id TEXT, strategy TEXT, symbol TEXT, side TEXT, qty REAL, price REAL, fee REAL,
  ts TEXT, mode TEXT);
CREATE TABLE IF NOT EXISTS events (
  ts TEXT, strategy TEXT, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS marks (
  day TEXT, strategy TEXT, equity REAL, PRIMARY KEY (day, strategy));
CREATE TABLE IF NOT EXISTS payouts (
  period TEXT, strategy TEXT, owner TEXT, cum_pnl REAL, hwm_before REAL, hwm_after REAL,
  profit REAL, share REAL, payout REAL, PRIMARY KEY (period, strategy));
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


@dataclass
class Lot:
    qty: float = 0.0
    avg: float = 0.0          # average cost of the open position
    realized: float = 0.0


class Ledger:
    def __init__(self, path: str | Path = ":memory:", mode: str = "backtest"):
        self.path = str(path)
        self.mode = mode
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.executescript(SCHEMA)
        self.lots: dict[tuple[str, str], Lot] = defaultdict(Lot)
        self.fees: dict[str, float] = defaultdict(float)
        self.last: dict[str, float] = {}
        self._replay()

    # ---- writes -------------------------------------------------------------------
    def record_order(self, o: Order) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (o.id, o.strategy, o.symbol, o.side.value, o.qty, o.limit,
             _iso(o.ts), o.status.value, o.reason, self.mode, o.filled, o.arrival, o.broker_id))
        self.db.commit()

    def record_fill(self, f: Fill) -> None:
        self.db.execute(
            "INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?)",
            (f.order_id, f.strategy, f.symbol, f.side.value, f.qty, f.price, f.fee,
             _iso(f.ts), self.mode))
        self.db.commit()
        self._apply(f)

    def event(self, strategy: str, kind: str, detail: dict | str = "", ts: datetime | None = None) -> None:
        if not isinstance(detail, str):
            detail = json.dumps(detail, default=str)
        self.db.execute("INSERT INTO events VALUES (?,?,?,?)",
                        (_iso(ts or datetime.now()), strategy, kind, detail))
        self.db.commit()

    def mark(self, symbol: str, price: float) -> None:
        self.last[symbol] = price

    def snapshot(self, day: date, strategies) -> None:
        for s in strategies:
            self.db.execute("INSERT OR REPLACE INTO marks VALUES (?,?,?)",
                            (day.isoformat(), s, self.strategy_pnl(s)))
        self.db.commit()

    def set_meta(self, k: str, v: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))
        self.db.commit()

    def get_meta(self, k: str) -> str | None:
        row = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else None

    # ---- reads --------------------------------------------------------------------
    def position(self, strategy: str, symbol: str) -> float:
        return self.lots[(strategy, symbol)].qty

    def net_positions(self) -> dict[str, float]:
        """Firm-wide position per symbol (all strategies), for reconciling with the broker."""
        out: dict[str, float] = defaultdict(float)
        for (s, sym), lot in self.lots.items():
            out[sym] += lot.qty
        return {k: v for k, v in out.items() if abs(v) > 1e-9}

    def positions(self, strategy: str | None = None) -> dict[tuple[str, str], float]:
        return {k: v.qty for k, v in self.lots.items()
                if v.qty and (strategy is None or k[0] == strategy)}

    def gross_exposure(self, strategy: str, override: dict[str, float] | None = None) -> float:
        """Sum of |position| x last price, optionally with some positions replaced."""
        pos = {sym: lot.qty for (s, sym), lot in self.lots.items() if s == strategy}
        pos.update(override or {})
        return sum(abs(q) * self.last.get(sym, 0.0) for sym, q in pos.items())

    def strategy_pnl(self, strategy: str) -> float:
        """Realized + unrealized P&L net of fees."""
        total = -self.fees[strategy]
        for (s, sym), lot in self.lots.items():
            if s != strategy:
                continue
            total += lot.realized
            if lot.qty:
                total += lot.qty * (self.last.get(sym, lot.avg) - lot.avg)
        return total

    def day_start_equity(self, strategy: str, day: date) -> float:
        row = self.db.execute(
            "SELECT equity FROM marks WHERE strategy=? AND day<? ORDER BY day DESC LIMIT 1",
            (strategy, day.isoformat())).fetchone()
        return row[0] if row else 0.0

    def equity_curve(self, strategy: str) -> list[tuple[str, float]]:
        return self.db.execute("SELECT day, equity FROM marks WHERE strategy=? ORDER BY day",
                               (strategy,)).fetchall()

    def fills(self, strategy: str | None = None) -> list[tuple]:
        q, a = "SELECT * FROM fills", ()
        if strategy:
            q, a = q + " WHERE strategy=?", (strategy,)
        return self.db.execute(q + " ORDER BY ts", a).fetchall()

    def events(self, kind: str | None = None) -> list[tuple]:
        q, a = "SELECT * FROM events", ()
        if kind:
            q, a = q + " WHERE kind=?", (kind,)
        return self.db.execute(q + " ORDER BY ts", a).fetchall()

    # ---- internals ----------------------------------------------------------------
    def _apply(self, f: Fill) -> None:
        lot = self.lots[(f.strategy, f.symbol)]
        q = f.signed_qty
        self.fees[f.strategy] += f.fee
        if lot.qty == 0 or (lot.qty > 0) == (q > 0):           # opening or adding
            new = lot.qty + q
            lot.avg = (lot.avg * lot.qty + f.price * q) / new
            lot.qty = new
        else:                                                   # reducing, closing or flipping
            closing = min(abs(q), abs(lot.qty))
            direction = 1 if lot.qty > 0 else -1
            lot.realized += closing * (f.price - lot.avg) * direction
            remainder = q + closing * direction                 # what is left after closing
            lot.qty += -closing * direction
            if abs(remainder) > 1e-12:                         # flipped: open the other side
                lot.qty, lot.avg = remainder, f.price
            elif abs(lot.qty) < 1e-12:
                lot.qty, lot.avg = 0.0, 0.0
        self.last.setdefault(f.symbol, f.price)

    def _replay(self) -> None:
        for (_oid, strat, sym, side, qty, price, fee, ts, _mode) in self.db.execute(
                "SELECT * FROM fills ORDER BY ts"):
            self._apply(Fill(_oid, strat, sym, Side(side), qty, price, fee,
                             datetime.fromisoformat(ts)))


def _iso(ts: datetime | None) -> str:
    return (ts or datetime.now()).isoformat()
