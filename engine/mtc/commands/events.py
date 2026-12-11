"""mtc event-study: what happens to prices after a dated signal (see docs/EDGE.md)."""
from __future__ import annotations

import json
import sys
from datetime import datetime, time, timedelta
from pathlib import Path


def register(sub, root: Path) -> None:
    s = sub.add_parser("event-study", help="abnormal returns after a signal, by quantile, and the "
                                           "calendar-time long-short portfolio net of costs")
    s.add_argument("--kind", required=True, help='signal kind, e.g. "sue" or "insider_buy"')
    s.add_argument("--signals-db", help="default: <state>/signals.db")
    s.add_argument("--prices", default=str(root / "data" / "research" / "prices"),
                   help="directory of adjusted daily bars, one SYMBOL.csv each")
    s.add_argument("--universe", help="CSV with columns date,symbol (point-in-time membership)")
    s.add_argument("--horizons", default="1,5,20,60", help="holding periods in trading days")
    s.add_argument("--quantiles", type=int, default=5)
    s.add_argument("--benchmark", default="SPY", help='a symbol in --prices, or "ew" for the equal-weight universe')
    s.add_argument("--cost-bps", type=float, default=20.0,
                   help="one-way cost when there is no per-stock spread estimate")
    s.add_argument("--impact-bps", type=float, default=5.0,
                   help="added to the estimated half-spread when mtc.research.spread is available")
    s.add_argument("--no-spread", action="store_true", help="always use the flat --cost-bps")
    s.add_argument("--borrow-bps", type=float, default=0.0, help="annual stock-borrow fee charged to the short book")
    s.add_argument("--hold", type=int, help="calendar-time holding period (default: the longest horizon)")
    s.add_argument("--min-history", type=int, default=30,
                   help="earlier events needed in the trailing window before an event is bucketed")
    s.add_argument("--window-days", type=int, default=365, help="trailing window for the breakpoints")
    s.add_argument("--entry-lag", type=int, default=0,
                   help="extra sessions to wait before entering (1 = what a daily-bar engine strategy gets)")
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--save-json", metavar="OUT", help="write the full report (with daily series) here")
    s.set_defaults(fn=cmd_event_study)


def _dt(s: str | None, end_of_day: bool = False) -> datetime | None:
    if not s:
        return None
    d = datetime.fromisoformat(s)
    if end_of_day and d.time() == time(0):
        d += timedelta(days=1) - timedelta(microseconds=1)      # --end 2024-12-31 includes that day
    return d


def cmd_event_study(a) -> None:
    from ..research.events import PricePanel, Universe, format_report, run_event_study
    from ..signals.store import SignalStore

    db = Path(a.signals_db or Path(a.state) / "signals.db")
    if not db.exists():
        sys.exit(f"no signal store at {db}")
    prices = Path(a.prices)
    if not prices.is_dir():
        sys.exit(f"no price directory at {prices}")
    try:
        horizons = sorted({int(h) for h in a.horizons.split(",") if h.strip()})
    except ValueError:
        sys.exit(f"--horizons must be integers like 1,5,20,60, got {a.horizons!r}")
    if not horizons or horizons[0] < 1 or a.quantiles < 2:
        sys.exit("need at least one horizon >= 1 and at least 2 quantiles")
    start, end = _dt(a.start), _dt(a.end, end_of_day=True)
    universe = Universe.from_csv(a.universe) if a.universe else None
    wanted = None                                   # with a universe, only its symbols are needed
    if universe is not None:
        wanted = set(universe.symbols) | ({a.benchmark.upper()} if a.benchmark.lower() != "ew" else set())
    panel = PricePanel.from_dir(prices, wanted, end=end)
    if not panel.series:
        sys.exit(f"no price files in {prices}")
    store = SignalStore(db)
    try:
        rep, _, _ = run_event_study(
            store, panel, a.kind, universe, horizons, a.quantiles, a.benchmark,
            a.cost_bps, a.impact_bps, not a.no_spread, a.borrow_bps, start, end, a.hold,
            a.window_days, a.min_history, a.entry_lag)
    except FileNotFoundError as e:
        sys.exit(str(e))
    finally:
        store.db.close()
    if not rep["counts"]["loaded"]:
        sys.exit(f"no {a.kind!r} signals in {db} for that range")
    print(format_report(rep))
    if a.save_json:
        out = Path(a.save_json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(rep, indent=1))
        print(f"\nsaved {out}")
