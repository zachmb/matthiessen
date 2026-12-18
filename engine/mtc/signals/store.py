"""SQLite store for raw text items and the signals scored from them.

Times are naive US/Eastern ("engine time"), like bars and fills. Anything timezone-aware (Alpaca
news is UTC, "...Z") is converted to naive Eastern on the way in; naive input is taken as Eastern.

The availability rule: a signal's `ts` is when it could have been acted on, i.e. the item's
publish time plus scoring latency. It is never the publish time itself. Context.signals() only
returns signals with ts <= the current bar, so a backtest can't trade on news before it existed
and was read.
"""
from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY, source TEXT, ts TEXT, symbols TEXT, headline TEXT, body TEXT, url TEXT);
CREATE TABLE IF NOT EXISTS signals (
  item_id TEXT, symbol TEXT, kind TEXT, ts TEXT, value REAL, meta TEXT, model TEXT,
  prompt_version TEXT, scored_at TEXT,
  PRIMARY KEY (item_id, symbol, kind, model, prompt_version));
CREATE INDEX IF NOT EXISTS signals_lookup ON signals (symbol, kind, ts);
CREATE INDEX IF NOT EXISTS items_ts ON items (ts);
"""

_FMT = "%Y-%m-%dT%H:%M:%S.%f"          # fixed width, so string order == time order


def to_engine_naive(ts) -> datetime:
    """datetime or ISO string (with or without Z/offset) -> naive US/Eastern (engine time).
    Naive input is assumed to already be engine time."""
    if type(ts) is datetime and ts.tzinfo is None:
        return ts                                   # the common case, without the zoneinfo import
    from zoneinfo import ZoneInfo
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    if ts.tzinfo is not None:
        ts = ts.astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)
    return ts


to_utc_naive = to_engine_naive      # old name, kept for callers; the store is engine time now


def _iso(ts) -> str:
    return to_engine_naive(ts).strftime(_FMT)


class SignalStore:
    """`model`/`prompt_version` pick which scoring run query() serves. Leave them None to serve,
    for each item, the most recently scored version."""

    def __init__(self, path: str | Path = ":memory:", model: str | None = None,
                 prompt_version: str | None = None):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.executescript(SCHEMA)
        self.model = model
        self.prompt_version = prompt_version
        self._frozen: dict | None = None       # kind -> symbol -> rows sorted by ts (backtests only)

    def freeze(self) -> None:
        """Serve query() from an in-memory copy of each kind, read once on first use. For
        backtests, where the store doesn't change during the run: a 13-year daily backtest asks
        for signals millions of times. Live and paper runs must not freeze, or they would miss
        signals written while they run. add_signal() through this store drops the copy."""
        if self._frozen is None:
            self._frozen = {}

    def _frozen_kind(self, kind: str) -> dict:
        got = self._frozen.get(kind)
        if got is None:
            q = ("SELECT symbol, item_id, ts, value, meta, model, prompt_version, scored_at FROM signals "
                 "WHERE kind=?")
            a = [kind]
            if self.model is not None:
                q, a = q + " AND model=?", a + [self.model]
            if self.prompt_version is not None:
                q, a = q + " AND prompt_version=?", a + [self.prompt_version]
            by_sym: dict[str, list] = {}
            for sym, *row in self.db.execute(q, a):
                by_sym.setdefault(sym, []).append(tuple(row))
            got = {}
            for sym, rows in by_sym.items():
                rows.sort(key=lambda r: r[1])
                got[sym] = ([datetime.strptime(r[1], _FMT) for r in rows], rows)
            self._frozen[kind] = got
        return got

    # ---- items --------------------------------------------------------------------
    def add_items(self, items) -> int:
        """Insert raw items (dicts with id, ts, symbols, headline, body; optional source, url).
        Existing ids are left alone. Returns how many were new."""
        n = 0
        for it in items:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO items VALUES (?,?,?,?,?,?,?)",
                (str(it["id"]), it.get("source", ""), _iso(it["ts"]),
                 json.dumps([s.upper() for s in it.get("symbols", [])]),
                 it.get("headline", ""), it.get("body", ""), it.get("url", "")))
            n += cur.rowcount
        self.db.commit()
        return n

    def items(self, since=None, unscored_for: tuple[str, str, str] | None = None) -> list[dict]:
        """Items (oldest first), optionally only those published at/after `since` and only those
        with at least one symbol not yet scored for (kind, model, prompt_version)."""
        q, a = "SELECT id, source, ts, symbols, headline, body, url FROM items", []
        if since is not None:
            q, a = q + " WHERE ts >= ?", [_iso(since)]
        rows = self.db.execute(q + " ORDER BY ts, id", a).fetchall()
        done = self.scored(*unscored_for) if unscored_for else set()
        out = []
        for id_, source, ts, symbols, headline, body, url in rows:
            syms = json.loads(symbols)
            if unscored_for and all((id_, s) in done for s in syms):
                continue
            out.append({"id": id_, "source": source, "ts": datetime.strptime(ts, _FMT),
                        "symbols": syms, "headline": headline, "body": body, "url": url})
        return out

    # ---- signals ------------------------------------------------------------------
    def scored(self, kind: str, model: str, prompt_version: str) -> set[tuple[str, str]]:
        return set(self.db.execute(
            "SELECT item_id, symbol FROM signals WHERE kind=? AND model=? AND prompt_version=?",
            (kind, model, prompt_version)).fetchall())

    def add_signal(self, item_id: str, symbol: str, kind: str, ts, value: float, meta: dict | None = None,
                   model: str = "", prompt_version: str = "", commit: bool = True) -> None:
        """`ts` must be the availability time (publish time + latency), not the publish time."""
        self.db.execute(
            "INSERT OR REPLACE INTO signals VALUES (?,?,?,?,?,?,?,?,?)",
            (str(item_id), symbol.upper(), kind, _iso(ts), float(value), json.dumps(meta or {}),
             model, prompt_version, datetime.now(timezone.utc).replace(tzinfo=None).strftime(_FMT)))
        if self._frozen:
            self._frozen = {}
        if commit:
            self.db.commit()

    def commit(self) -> None:
        self.db.commit()

    def query(self, symbol: str, kind: str, start, end) -> list[tuple[datetime, float, dict]]:
        """Signals for one symbol and kind with start <= ts <= end, oldest first."""
        if self._frozen is not None:
            fk = self._frozen.get(kind)
            got = (fk if fk is not None else self._frozen_kind(kind)).get(symbol.upper())
            if got is None:
                return []
            keys, all_rows = got        # keys: datetimes, ordered as the fixed-width ts strings are
            found = all_rows[bisect_left(keys, to_engine_naive(start)):bisect_right(keys, to_engine_naive(end))]
        else:
            lo, hi = _iso(start), _iso(end)
            q = ("SELECT item_id, ts, value, meta, model, prompt_version, scored_at FROM signals "
                 "WHERE symbol=? AND kind=? AND ts>=? AND ts<=?")
            a = [symbol.upper(), kind, lo, hi]
            if self.model is not None:
                q, a = q + " AND model=?", a + [self.model]
            if self.prompt_version is not None:
                q, a = q + " AND prompt_version=?", a + [self.prompt_version]
            found = self.db.execute(q, a)
        latest: dict[str, tuple] = {}
        for row in found:
            item = row[0]
            if item not in latest or row[6] > latest[item][6]:      # newest scoring run per item
                latest[item] = row
        rows = sorted(latest.values(), key=lambda r: (r[1], r[0]))
        return [(datetime.strptime(ts, _FMT), value, json.loads(meta)) for _, ts, value, meta, *_ in rows]

    def count(self) -> tuple[int, int]:
        return (self.db.execute("SELECT COUNT(*) FROM items").fetchone()[0],
                self.db.execute("SELECT COUNT(*) FROM signals").fetchone()[0])


class UnionSignals:
    """Read-only view over several SignalStores (e.g. the XBRL history and the live poller's
    store). One report can be in more than one, as when the live poller wrote a press-release
    estimate and XBRL later wrote the filed number: the earliest availability wins, since that
    is when we could first have acted on it, and the later copy is dropped.

    Two copies are the same report when their period ends are within PERIOD_TOL_DAYS: the live
    poller estimates the period end, and for 52/53-week fiscal years it can be days off the
    filed one. Earlier copies are looked for up to REPORT_SPAN_DAYS before `start`, so a filed
    copy stamped weeks after the press release is not served again as news."""

    PERIOD_TOL_DAYS = 20
    REPORT_SPAN_DAYS = 120

    def __init__(self, *stores):
        self.stores = [s for s in stores if s is not None]

    @staticmethod
    def _period(meta):
        pe = (meta or {}).get("period_end")
        try:
            return datetime.fromisoformat(str(pe)[:10]) if pe else None
        except ValueError:
            return None

    def query(self, symbol: str, kind: str, start, end) -> list[tuple[datetime, float, dict]]:
        rows = []
        for i, st in enumerate(self.stores):
            for ts, value, meta in st.query(symbol, kind, start - timedelta(days=self.REPORT_SPAN_DAYS), end):
                rows.append((ts, i, value, meta))
        rows.sort(key=lambda r: (r[0], r[1]))
        seen: list[datetime] = []                   # period ends already served, earliest copy first
        out = []
        for ts, _, value, meta in rows:
            pe = self._period(meta)
            if pe is not None:
                if any(abs((pe - k).days) <= self.PERIOD_TOL_DAYS for k in seen):
                    continue                        # a later copy of a report already out
                seen.append(pe)
            if ts >= start:
                out.append((ts, value, meta))
        return out

    def freeze(self) -> None:
        for st in self.stores:
            if hasattr(st, "freeze"):
                st.freeze()
