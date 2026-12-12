"""`mtc pead-today`: what the PEAD book would buy at the next open, from live signals.

Uses the same rules as strategies/pead.py: each new earnings surprise is ranked against the
trailing year of surprises seen before it; at or above `long_q` it's a buy if the stock is at
least `min_price` and trades at least `min_dollar_volume` a day (20-day average). Size is
`dollars_per_name` in whole shares, and the IWM hedge is `hedge_ratio` x the new long dollars.

It doesn't place orders and keeps no positions: it's the list a member could check or paper
trade by hand until a broker is attached. Exits (60 sessions after entry) come from the ledger
once the strategy runs under `mtc alpaca-run`.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ..research.events import TrailingBreakpoints

ADV_DAYS = 20


@dataclass
class Pick:
    symbol: str
    signal_ts: str
    sue: float
    pct: float | None
    close: float | None = None
    adv: float | None = None
    shares: int = 0
    dollars: float = 0.0
    action: str = ""            # "BUY" or the reason it isn't one


def _rows(db: str | Path, kind: str, model: str | None, start: str, end: str):
    con = sqlite3.connect(str(db))
    try:
        q = "SELECT symbol, ts, value FROM signals WHERE kind=? AND ts>=? AND ts<=?"
        a = [kind, start, end]
        if model:
            q, a = q + " AND model=?", a + [model]
        return con.execute(q, a).fetchall()
    finally:
        con.close()


def picks(history, new, params: dict, bars_of) -> list[Pick]:
    """history: (ts, value) of past surprises; new: (symbol, ts, value) to decide on.
    bars_of(symbol) -> list of (close, volume), oldest first, or None. Pure apart from bars_of."""
    long_q = float(params.get("long_q", 0.8))
    min_price = float(params.get("min_price", 5))
    min_adv = float(params.get("min_dollar_volume", 1e6))
    dollars = float(params.get("dollars_per_name", 533))
    bp = TrailingBreakpoints(timedelta(days=int(params.get("window_days", 365))),
                             int(params.get("min_history", 30)))
    events = [(datetime.fromisoformat(t), "", float(v), False) for t, v in history]
    events += [(datetime.fromisoformat(t), s, float(v), True) for s, t, v in new]
    events.sort(key=lambda e: e[0])
    out = []
    for ts, sym, v, is_new in events:
        if is_new:
            pct = bp.rank(ts, v)
            p = Pick(sym, ts.isoformat(sep=" ", timespec="minutes"), v, pct)
            if pct is None:
                p.action = "too little history"
            elif pct < long_q:
                p.action = f"below the {long_q:.0%} cut"
            else:
                bars = bars_of(sym) or []
                if len(bars) < ADV_DAYS:
                    p.action = "no recent prices"
                else:
                    p.close = bars[-1][0]
                    p.adv = sum(c * vol for c, vol in bars[-ADV_DAYS:]) / ADV_DAYS
                    if p.close < min_price:
                        p.action = f"price under ${min_price:g}"
                    elif p.adv < min_adv:
                        p.action = "too illiquid"
                    else:
                        p.shares = max(1, round(dollars / p.close))
                        p.dollars = p.shares * p.close
                        p.action = "BUY"
            out.append(p)
        bp.add(ts, v)
    return out


def _yahoo_bars(sym):
    import os
    if "SSL_CERT_FILE" not in os.environ and Path("/etc/ssl/cert.pem").exists():
        os.environ["SSL_CERT_FILE"] = "/etc/ssl/cert.pem"   # python.org builds on macOS ship no CA bundle
    from ..feeds.yahoo import fetch_daily
    try:
        bars = fetch_daily(sym, datetime.now() - timedelta(days=45))
    except Exception:
        return None
    return [(b.close, b.volume) for b in bars if b.close and b.volume is not None]


def cmd(a):
    from .. import config
    firm = config.load(a.book)
    s = firm.strategies[a.strategy]
    params = dict(s.params)
    now = datetime.fromisoformat(a.now) if a.now else datetime.now()
    since = datetime.fromisoformat(a.since) if a.since else now - timedelta(hours=a.hours)
    kind = params.get("kind", "sue")
    hist = [(t, v) for _, t, v in _rows(a.history_db, kind, "edgar",
                                        (since - timedelta(days=400)).isoformat(), since.isoformat())]
    hist += [(t, v) for _, t, v in _rows(a.live_db, kind, "live",
                                         (since - timedelta(days=400)).isoformat(), since.isoformat())]
    new = _rows(a.live_db, kind, "live", since.isoformat(), now.isoformat())
    out = picks(hist, new, params, _yahoo_bars)
    buys = [p for p in out if p.action == "BUY"]
    hedge = params.get("hedge_symbol")
    hedge_shares, hedge_px = 0, None
    if hedge and buys:
        hb = _yahoo_bars(str(hedge))
        if hb:
            hedge_px = hb[-1][0]
            hedge_shares = -round(float(params.get("hedge_ratio", 0.8)) * sum(p.dollars for p in buys) / hedge_px)
    if a.json:
        print(json.dumps({"since": since.isoformat(), "now": now.isoformat(),
                          "picks": [asdict(p) for p in out],
                          "hedge": {"symbol": hedge, "shares": hedge_shares, "price": hedge_px}}, indent=1))
        return
    print(f"{a.strategy}: surprises seen {since:%Y-%m-%d %H:%M} to {now:%Y-%m-%d %H:%M} ET, "
          f"{len(hist)} earlier ones for the breakpoints")
    if not out:
        print("  no new surprises")
    for p in out:
        pct = "  n/a" if p.pct is None else f"{p.pct:5.0%}"
        line = f"  {p.signal_ts}  {p.symbol:<6} SUE {p.sue:+6.2f}  pct {pct}  "
        if p.action == "BUY":
            line += f"BUY {p.shares:>4} @ ~${p.close:,.2f} = ${p.dollars:,.0f}"
        else:
            line += p.action
        print(line)
    if buys:
        print(f"buy at the next open: {len(buys)} names, ${sum(p.dollars for p in buys):,.0f}")
        if hedge_shares:
            print(f"hedge: sell {-hedge_shares} {hedge} @ ~${hedge_px:,.2f} (short ${-hedge_shares * hedge_px:,.0f})")
    print("Not orders: this lists what the backtested rules would do. Exits come from the ledger.")


def register(sub, root):
    p = sub.add_parser("pead-today", help="what the PEAD book would buy at the next open")
    p.add_argument("--book", default=str(root / "config" / "pead.toml"), help="config file with the strategy")
    p.add_argument("--strategy", default="pead-v1")
    p.add_argument("--live-db", default=str(root / "state" / "live-signals.db"),
                   help="signals written by `mtc edgar-live`")
    p.add_argument("--history-db", default=str(root / "data" / "research" / "signals.db"),
                   help="past surprises for the breakpoints (`mtc edgar-sue`)")
    p.add_argument("--hours", type=float, default=24.0, help="look back this far for new surprises")
    p.add_argument("--since", help="engine time (ET), overrides --hours")
    p.add_argument("--now", help="engine time (ET); default the clock")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd)
