"""Pre-trade risk checks. Every order passes through here before any broker sees it."""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path

from .config import FirmConfig, Limits
from .types import Order


class KillSwitch:
    """File-based so it works even if the engine is wedged: `touch state/KILL` stops all trading,
    `touch state/KILL.<strategy>` stops one strategy. `mtc kill` / `mtc unkill` manage them."""

    def __init__(self, state_dir: str | Path):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    def killed(self, strategy: str | None = None) -> bool:
        if (self.dir / "KILL").exists():
            return True
        return strategy is not None and (self.dir / f"KILL.{strategy}").exists()

    def kill(self, strategy: str | None = None, reason: str = "") -> None:
        (self.dir / ("KILL" if strategy is None else f"KILL.{strategy}")).write_text(reason + "\n")

    def unkill(self, strategy: str | None = None) -> None:
        (self.dir / ("KILL" if strategy is None else f"KILL.{strategy}")).unlink(missing_ok=True)


class RiskEngine:
    def __init__(self, firm: FirmConfig, ledger, kill: KillSwitch):
        self.firm = firm
        self.ledger = ledger
        self.kill = kill
        self._recent: dict[str, deque] = defaultdict(deque)
        self._halted_today: dict[str, str] = {}     # strategy -> day halted

    def check(self, o: Order, limits: Limits, now: datetime, pending: float = 0.0) -> str | None:
        """Return None if the order is allowed, else a human-readable rejection reason.
        `pending` is the signed quantity of this strategy's unfilled orders in the symbol."""
        s = o.strategy
        if self.kill.killed(s):
            return "kill switch on"
        if self._halted_today.get(s) == now.date().isoformat():
            return "halted for the day after hitting the daily loss limit"
        if o.qty <= 0:
            return "quantity must be positive"
        if o.qty > limits.max_order_qty:
            return f"order qty {o.qty:g} > max_order_qty {limits.max_order_qty:g}"

        new_pos = self.ledger.position(s, o.symbol) + pending + o.signed_qty
        if abs(new_pos) > limits.max_position:
            return f"position would be {new_pos:g}, limit {limits.max_position:g}"

        last = self.ledger.last.get(o.symbol)
        if last is None:
            return f"no price yet for {o.symbol}"
        if o.limit is not None and abs(o.limit / last - 1) * 100 > limits.price_band_pct:
            return f"limit {o.limit:g} is more than {limits.price_band_pct:g}% from last {last:g}"

        gross = self.ledger.gross_exposure(s, {o.symbol: new_pos})
        if gross > limits.max_gross and gross > self.ledger.gross_exposure(s):
            return f"gross exposure would be ${gross:,.0f}, limit ${limits.max_gross:,.0f}"

        q = self._recent[s]
        while q and now - q[0] > timedelta(minutes=1):
            q.popleft()
        if len(q) >= limits.max_orders_per_min:
            return f"more than {limits.max_orders_per_min} orders in a minute"
        q.append(now)
        return None

    def check_losses(self, strategies: dict, now: datetime) -> list[tuple[str, str]]:
        """Halt any strategy past its daily loss limit; kill everything past the firm limit.
        Returns [(strategy, reason)] for anything newly halted."""
        day = now.date()
        newly, firm_loss = [], 0.0
        for name, cfg in strategies.items():
            pnl = self.ledger.risk_pnl(name) if hasattr(self.ledger, "risk_pnl") else self.ledger.strategy_pnl(name)
            today = pnl - self.ledger.day_start_equity(name, day)
            firm_loss += min(today, 0.0)
            if -today > cfg.limits.daily_loss_limit and self._halted_today.get(name) != day.isoformat():
                self._halted_today[name] = day.isoformat()
                newly.append((name, f"down ${-today:,.0f} today, limit ${cfg.limits.daily_loss_limit:,.0f}"))
        if -firm_loss > self.firm.firm_daily_loss_limit and not self.kill.killed():
            self.kill.kill(None, f"firm down ${-firm_loss:,.0f} today")
            newly.append(("*", f"firm down ${-firm_loss:,.0f} today, limit ${self.firm.firm_daily_loss_limit:,.0f}: kill switch on"))
        return newly
