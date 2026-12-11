"""Promotion checks. The numbers a strategy has to hit before the founders move it to live.

This only reports. Promotion itself is an edit to config/allocations.toml approved in review.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import StrategyConfig
from .ledger import Ledger
from .metrics import sharpe_standard_error, summarize


@dataclass
class PromotionBar:
    min_days: int = 20
    min_fills: int = 10
    min_sharpe: float = 1.0
    max_drawdown_x_daily_limit: float = 3.0
    max_halts: int = 0
    max_errors: int = 0


def review(cfg: StrategyConfig, ledger: Ledger, bar: PromotionBar = PromotionBar()) -> tuple[bool, list[str], dict]:
    m = summarize(ledger.equity_curve(cfg.name), len(ledger.fills(cfg.name)))
    halts = sum(1 for e in ledger.events("halt") if e[1] == cfg.name)
    errors = sum(1 for e in ledger.events("error") if e[1] == cfg.name)
    se = sharpe_standard_error(m["sharpe"], m["days"])
    checks = [
        (m["days"] >= bar.min_days, f"days traded {m['days']} (need {bar.min_days})"),
        (m["fills"] >= bar.min_fills, f"fills {m['fills']} (need {bar.min_fills})"),
        (m["sharpe"] >= bar.min_sharpe, f"Sharpe {m['sharpe']:.2f} ± {se:.2f} (need {bar.min_sharpe})"),
        (m["max_drawdown"] <= bar.max_drawdown_x_daily_limit * cfg.limits.daily_loss_limit,
         f"max drawdown ${m['max_drawdown']:,.0f} (limit ${bar.max_drawdown_x_daily_limit * cfg.limits.daily_loss_limit:,.0f})"),
        (halts <= bar.max_halts, f"loss-limit halts {halts} (max {bar.max_halts})"),
        (errors <= bar.max_errors, f"crashes {errors} (max {bar.max_errors})"),
    ]
    lines = [("PASS " if ok else "FAIL ") + text for ok, text in checks]
    return all(ok for ok, _ in checks), lines, m
