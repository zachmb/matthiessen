"""Profit share with a high-water mark.

Each period, a live strategy's member earns `profit_share` of the strategy's net P&L above its
previous high-water mark. A strategy that loses money has to earn it back before it pays out
again. Running the same period twice returns the stored result instead of paying twice.
"""
from __future__ import annotations

from .config import FirmConfig
from .ledger import Ledger


def payouts(firm: FirmConfig, ledger: Ledger, period: str) -> list[dict]:
    out = []
    for name, cfg in firm.strategies.items():
        if cfg.stage != "live":
            continue
        done = ledger.db.execute("SELECT * FROM payouts WHERE period=? AND strategy=?", (period, name)).fetchone()
        if done:
            out.append(_row(done))
            continue
        prev = ledger.db.execute(
            "SELECT hwm_after FROM payouts WHERE strategy=? AND period<? ORDER BY period DESC LIMIT 1",
            (name, period)).fetchone()
        hwm = prev[0] if prev else 0.0
        cum = ledger.strategy_pnl(name)
        profit = max(0.0, cum - hwm)
        pay = round(profit * cfg.profit_share, 2)
        row = (period, name, cfg.owner, cum, hwm, max(hwm, cum), profit, cfg.profit_share, pay)
        ledger.db.execute("INSERT INTO payouts VALUES (?,?,?,?,?,?,?,?,?)", row)
        out.append(_row(row))
    ledger.db.commit()
    return out


def _row(r) -> dict:
    keys = ("period", "strategy", "owner", "cum_pnl", "hwm_before", "hwm_after", "profit", "share", "payout")
    return dict(zip(keys, r))
