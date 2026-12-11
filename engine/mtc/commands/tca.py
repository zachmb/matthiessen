"""mtc tca: transaction cost analysis for a ledger."""
from __future__ import annotations

from pathlib import Path


def register(sub, root: Path) -> None:
    p = sub.add_parser("tca", help="what orders cost versus the price when they were sent")
    p.add_argument("--db", default=str(root / "state" / "paper.db"))
    p.add_argument("--strategy", "-s")
    p.set_defaults(fn=run)


def run(a) -> None:
    from ..ledger import Ledger
    from ..tca import format_report, report

    lines = report(Ledger(a.db), a.strategy)
    print(format_report(lines) if lines else "no orders in this ledger")
