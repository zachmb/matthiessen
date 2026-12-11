"""Promotion checks. The numbers a strategy has to hit before the founders move it to live.

This only reports. Promotion itself is an edit to config/allocations.toml approved in review.

The deflated Sharpe check uses the strategy's sweep record (state/sweeps/<name>.json, written by
`mtc sweep` and `mtc walkforward`), so a strategy picked as the best of many tries has to clear a
higher bar than one tested once.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import StrategyConfig
from .ledger import Ledger
from .metrics import sharpe_standard_error, summarize
from .research.stats import deflated_sharpe
from .research.sweep import load_record

DEFAULT_STATE = Path(__file__).resolve().parents[1] / "state"


@dataclass
class PromotionBar:
    min_days: int = 20
    min_fills: int = 10
    min_sharpe: float = 1.0
    max_drawdown_x_daily_limit: float = 3.0
    max_halts: int = 0
    max_errors: int = 0
    min_dsr: float = 0.95           # probability the Sharpe beats the best-of-N-trials luck level


def review(cfg: StrategyConfig, ledger: Ledger, bar: PromotionBar = PromotionBar(),
           state_dir: str | Path | None = None) -> tuple[bool, list[str], dict]:
    curve = ledger.equity_curve(cfg.name)
    m = summarize(curve, len(ledger.fills(cfg.name)))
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

    # Deflated Sharpe: how likely the Sharpe is real given how many variants were tried.
    eq = [e for _, e in curve]
    daily = [b - a for a, b in zip([0.0] + eq[:-1], eq)]
    rec = load_record(state_dir or DEFAULT_STATE, cfg.name)
    try:
        if rec:
            n = int(rec.get("n_trials", 1))
            dsr = deflated_sharpe(daily, n, rec.get("trial_sharpe_var") or None)
            ok = dsr >= bar.min_dsr
            checks.append((ok, ""))
            lines.append(("PASS " if ok else "FAIL ") +
                         f"deflated Sharpe {dsr:.1%} after {n} trials (need {bar.min_dsr:.0%})")
            m["dsr"], m["n_trials"] = dsr, n
        else:
            dsr = deflated_sharpe(daily, 1)
            lines.append(f"WARN trial count unknown (no `mtc sweep` record): deflated Sharpe {dsr:.1%} "
                         f"assumes this was the only variant tried")
            m["dsr"], m["n_trials"] = dsr, 1
    except ValueError as e:
        lines.append(f"WARN deflated Sharpe not computed: {e}")
    return all(ok for ok, _ in checks), lines, m
