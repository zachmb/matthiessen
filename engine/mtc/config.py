"""allocations.toml: which strategies exist, what stage each is in, and its limits.

Promoting a strategy (backtest -> paper -> live) or changing its capital is an edit to this
file, reviewed and approved by the founders (see CODEOWNERS).
"""
from __future__ import annotations

import importlib
import tomllib
import warnings
from dataclasses import dataclass, field
from pathlib import Path

STAGES = ("backtest", "paper", "live")


@dataclass
class Limits:
    max_position: float = 100.0         # per symbol, shares/contracts, absolute
    max_order_qty: float = 100.0        # per order
    max_gross: float = 10_000.0         # dollars of gross exposure for the strategy
    daily_loss_limit: float = 500.0     # dollars; breaching it halts the strategy for the day
    price_band_pct: float = 5.0         # reject limit orders this far from the last price
    max_orders_per_min: int = 30


@dataclass
class StrategyConfig:
    name: str
    path: str                           # "package.module:ClassName"
    owner: str
    stage: str = "backtest"
    symbols: list[str] = field(default_factory=list)
    profit_share: float = 0.0           # member's share of net profit above the high-water mark
    params: dict = field(default_factory=dict)
    limits: Limits = field(default_factory=Limits)

    def load(self):
        mod, _, cls = self.path.partition(":")
        klass = getattr(importlib.import_module(mod), cls)
        strat = klass(self.name, self.params)
        if self.symbols:
            strat.symbols = list(self.symbols)
        return strat


@dataclass
class FirmConfig:
    firm_daily_loss_limit: float = 2_000.0
    fee_per_share: float = 0.0
    fee_bps: float = 1.0
    slippage_bps: float = 2.0
    # execution model for backtest and paper: "simple" (next open + slippage) or "realistic"
    # (square-root impact, volume-capped partial fills, limit-order queue model; brokers/sim.py)
    execution: str = "simple"
    participation: float = 0.10        # max fraction of a bar's volume one order can take
    impact_coef: float = 0.8           # Y in impact = Y * sigma_daily * sqrt(Q / ADV)
    touch_fill_ratio: float = 0.3      # share of a limit order that fills when a bar only touches it
    strategies: dict[str, StrategyConfig] = field(default_factory=dict)


def load(path: str | Path) -> FirmConfig:
    raw = tomllib.loads(Path(path).read_text())
    firm = raw.get("firm", {})
    cfg = FirmConfig(**{k: firm[k] for k in
                        ("firm_daily_loss_limit", "fee_per_share", "fee_bps", "slippage_bps", "execution",
                         "participation", "impact_coef", "touch_fill_ratio") if k in firm})
    if cfg.execution not in ("simple", "realistic"):
        raise ValueError(f"firm.execution must be 'simple' or 'realistic', got {cfg.execution!r}")
    for name, s in raw.get("strategy", {}).items():
        stage = s.get("stage", "backtest")
        if stage not in STAGES:
            raise ValueError(f"{name}: stage must be one of {STAGES}, got {stage!r}")
        share = float(s.get("profit_share", 0.0))
        if not 0 <= share <= 1:
            raise ValueError(f"{name}: profit_share must be between 0 and 1")
        cfg.strategies[name] = StrategyConfig(
            name=name, path=s["path"], owner=s["owner"], stage=stage,
            symbols=s.get("symbols", []), profit_share=share,
            params=s.get("params", {}), limits=Limits(**s.get("limits", {})))
    for w in sanity_warnings(cfg):
        warnings.warn(w, stacklevel=2)
    return cfg


def sanity_warnings(cfg: FirmConfig) -> list[str]:
    """Settings that are allowed but probably not meant: they change behaviour in ways that are
    easy to miss (found the hard way: a firm limit under a strategy limit froze a backtest)."""
    out = []
    for name, s in cfg.strategies.items():
        if s.limits.daily_loss_limit > cfg.firm_daily_loss_limit:
            out.append(f"{name}: daily_loss_limit ${s.limits.daily_loss_limit:,.0f} is above the firm limit "
                       f"${cfg.firm_daily_loss_limit:,.0f}, so the firm kill switch (which stops every "
                       f"strategy until someone runs `mtc unkill`) fires before this strategy's own halt")
    return out
