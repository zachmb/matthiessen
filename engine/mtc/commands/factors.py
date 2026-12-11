"""mtc factor-test: rank-the-universe tests on daily prices (research only, needs numpy)."""
from __future__ import annotations

import json
from pathlib import Path


def register(sub, root: Path) -> None:
    p = sub.add_parser("factor-test", help="long-short quantile test of price factors, net of costs")
    p.add_argument("factors", nargs="*", help="factor names (default: all); see --list")
    p.add_argument("--list", action="store_true")
    p.add_argument("--prices", default=str(root / "data" / "research" / "prices"))
    p.add_argument("--hold", default="5", help="rebalance every N days; comma list to try several")
    p.add_argument("--quantiles", type=int, default=5)
    p.add_argument("--universe", help="CSV date,symbol (else built from liquidity rules below)")
    p.add_argument("--min-price", type=float, default=5.0)
    p.add_argument("--min-dv", type=float, default=1e6, help="min 20-day median dollar volume")
    p.add_argument("--rank-lo", type=int)
    p.add_argument("--rank-hi", type=int)
    p.add_argument("--cost", default="cs", help='"cs" (per-stock spread estimate) or flat bps per side')
    p.add_argument("--buffer", type=int, default=0, help="hold until a name drops this many quantiles (cuts turnover)")
    p.add_argument("--impact-dollars", type=float, default=0.0, help="position size for sqrt impact")
    p.add_argument("--start")
    p.add_argument("--end")
    p.add_argument("--save-json")
    p.set_defaults(fn=cmd_factor_test)


def cmd_factor_test(a) -> None:
    from ..research import factors as F
    if a.list:
        for k, f in F.FACTORS.items():
            print(f"{k:15} {f.__doc__}")
        return
    panel = F.load_panel(a.prices, start=a.start, end=a.end)
    mask = F.universe_mask(panel, a.min_price, a.min_dv, a.rank_lo, a.rank_hi, universe_file=a.universe)
    print(f"{len(panel.symbols)} symbols, {len(panel.dates)} days, "
          f"universe {mask.sum(axis=1)[-1]} names on {panel.dates[-1]} (median {int(__import__('numpy').median(mask.sum(axis=1)))})")
    cost = a.cost if a.cost == "cs" else float(a.cost)
    out = {}
    for name in a.factors or list(F.FACTORS):
        score = F.FACTORS[name](panel)
        for hold in (int(h) for h in a.hold.split(",")):
            r = F.factor_test(panel, score, mask, hold, a.quantiles, cost, a.impact_dollars, name=name, buffer=a.buffer)
            print(F.fmt(r))
            out[f"{name}/{hold}"] = r.stats
    if a.save_json:
        Path(a.save_json).write_text(json.dumps(out, indent=1, default=float))
