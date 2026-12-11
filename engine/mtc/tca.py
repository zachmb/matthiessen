"""Transaction cost analysis: what each order actually cost versus the price when it was sent.

Implementation shortfall per order, in basis points of the arrival price:

    shortfall_bps = side x (average fill price - arrival price) / arrival price x 10,000

with side = +1 for buys and -1 for sells, so a positive number is always a cost.
"""
from __future__ import annotations

import statistics
from collections import defaultdict

from .ledger import Ledger


def order_costs(ledger: Ledger, strategy: str | None = None) -> list[dict]:
    """One row per order that reached a broker (rejected orders are skipped)."""
    q = ("SELECT id, strategy, symbol, side, qty, status, filled, arrival FROM orders "
         "WHERE status != 'rejected'")
    args: tuple = ()
    if strategy:
        q, args = q + " AND strategy=?", (strategy,)
    orders = ledger.db.execute(q, args).fetchall()

    fills: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for (oid, _s, _sym, _side, qty, price, fee, _ts, _mode) in ledger.db.execute("SELECT * FROM fills"):
        fills[oid].append((qty, price, fee))

    rows = []
    for oid, strat, sym, side, qty, status, filled, arrival in orders:
        fs = fills.get(oid, [])
        fqty = sum(f[0] for f in fs)
        vwap = sum(f[0] * f[1] for f in fs) / fqty if fqty > 0 else None
        sign = 1.0 if side == "buy" else -1.0
        bps = (sign * (vwap - arrival) / arrival * 1e4) if (vwap is not None and arrival) else None
        rows.append({
            "order": oid, "strategy": strat, "symbol": sym, "side": side, "qty": qty,
            "filled": fqty, "status": status, "arrival": arrival, "vwap": vwap,
            "shortfall_bps": bps, "fees": sum(f[2] for f in fs),
            "partial": 0 < fqty < qty - 1e-9, "cancelled": status == "cancelled",
        })
    return rows


def summarize(rows: list[dict]) -> dict:
    bps = [r["shortfall_bps"] for r in rows if r["shortfall_bps"] is not None]
    qty = sum(r["qty"] for r in rows)
    n = len(rows)
    return {
        "orders": n,
        "fill_rate": (sum(r["filled"] for r in rows) / qty) if qty else 0.0,
        "avg_bps": statistics.fmean(bps) if bps else None,
        "median_bps": statistics.median(bps) if bps else None,
        "worst_bps": max(bps) if bps else None,
        "partial_pct": 100 * sum(r["partial"] for r in rows) / n if n else 0.0,
        "cancelled_pct": 100 * sum(r["cancelled"] for r in rows) / n if n else 0.0,
        "fees": sum(r["fees"] for r in rows),
    }


def report(ledger: Ledger, strategy: str | None = None) -> list[tuple[str, str, dict]]:
    """[(strategy, symbol or 'ALL', summary)], a total line per strategy after its symbols."""
    rows = order_costs(ledger, strategy)
    by: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        by[(r["strategy"], r["symbol"])].append(r)
    out = []
    for strat in sorted({r["strategy"] for r in rows}):
        syms = sorted(sym for (s, sym) in by if s == strat)
        for sym in syms:
            out.append((strat, sym, summarize(by[(strat, sym)])))
        if len(syms) > 1:
            out.append((strat, "ALL", summarize([r for r in rows if r["strategy"] == strat])))
    return out


def format_report(lines: list[tuple[str, str, dict]]) -> str:
    def b(x):
        return "     -" if x is None else f"{x:6.1f}"
    head = f"{'strategy':<24} {'symbol':<7} {'orders':>6} {'fill%':>6} {'avg':>6} {'med':>6} {'worst':>6} {'part%':>6} {'canc%':>6} {'fees':>10}"
    out = [head, "-" * len(head)]
    for strat, sym, m in lines:
        out.append(f"{strat:<24} {sym:<7} {m['orders']:>6} {100 * m['fill_rate']:>6.1f} {b(m['avg_bps'])} "
                   f"{b(m['median_bps'])} {b(m['worst_bps'])} {m['partial_pct']:>6.1f} {m['cancelled_pct']:>6.1f} "
                   f"{m['fees']:>10,.2f}")
    out.append("shortfall in bps vs the price when the order was sent; positive = cost")
    return "\n".join(out)
