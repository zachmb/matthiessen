"""mtc prices-*, universe-build, spread: research price data (Yahoo, research only).

  mtc prices-record --symbols A,B | --symbols-file F | --candidates [--limit N]
                    [--start 2010-01-01] [--data DIR] [--workers 4]
  mtc universe-build [--data DIR] [--min-price 5] [--min-dv 1e6] [--rank-lo N --rank-hi M] --out FILE
  mtc spread SYMBOL [--data DIR] [--days 10] [--window 21]

See docs/DATA.md. Files go to engine/data/research/prices, which is gitignored: Yahoo's data
may not be redistributed.
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from statistics import median


def _symbols(a) -> list[str]:
    from ..universe import candidate_tickers, spread_sample

    if a.symbols:
        syms = a.symbols.split(",")
    elif a.symbols_file:
        text = "\n".join(line.split("#")[0] for line in Path(a.symbols_file).read_text().splitlines())
        syms = text.replace(",", " ").split()
    elif a.candidates:
        syms = candidate_tickers()
        print(f"{len(syms)} candidate tickers from the SEC list")
        if a.limit:
            syms = spread_sample(syms, a.limit)
    else:
        raise SystemExit("give --symbols, --symbols-file or --candidates")
    return [s.strip().upper() for s in syms if s.strip()]


def cmd_record(a) -> None:
    from ..feeds.yahoo import record
    from ..universe import BENCHMARKS

    syms = list(dict.fromkeys(_symbols(a) + list(BENCHMARKS)))
    print(f"recording {len(syms)} symbols from {a.start} into {a.data} "
          f"({a.workers} workers, at most {a.max_rps:g} requests a second)")
    res = record(syms, a.data, datetime.fromisoformat(a.start), workers=a.workers, max_rps=a.max_rps, log=print)
    print(f"wrote {len(res['ok'])} symbols, {sum(res['ok'].values())} rows; {len(res['failed'])} failed; "
          f"{res['rate_limited']} rate-limit responses; {res['seconds']:.0f}s, "
          f"{res['symbols_per_minute']:.0f} symbols a minute")
    for sym, issues in sorted(res["issues"].items()):
        for msg in issues:
            if "suspect" in msg or "impossible" in msg:
                print(f"  check {sym}: {msg}")


def cmd_universe(a) -> None:
    from ..universe import build_universe, save_universe

    band = None
    if a.rank_lo is not None or a.rank_hi is not None:
        band = (a.rank_lo or 1, a.rank_hi or 10 ** 9)
    uni = build_universe(a.data, min_price=a.min_price, min_dollar_volume=a.min_dv, max_dollar_volume=a.max_dv,
                         min_history=a.min_history, rank_band=band, freq=a.freq,
                         start=date.fromisoformat(a.start) if a.start else None,
                         end=date.fromisoformat(a.end) if a.end else None)
    save_universe(uni, a.out)
    if not uni:
        print(f"no dates: is there data in {a.data}?")
        return
    by_year: dict[int, list[int]] = {}
    for d, members in uni.items():
        by_year.setdefault(d.year, []).append(len(members))
    print(f"{len(uni)} dates, {min(uni)} to {max(uni)}, written to {a.out}")
    for year in sorted(by_year):
        counts = by_year[year]
        print(f"  {year}: median {median(counts):.0f} symbols (min {min(counts)}, max {max(counts)})")


def cmd_spread(a) -> None:
    from ..data import read_symbol
    from ..research.spread import estimate_half_spread_bps

    sym = a.symbol.upper()
    path = Path(a.data) / f"{sym}.csv"
    if not path.exists():
        raise SystemExit(f"no price file {path}: run mtc prices-record --symbols {sym}")
    bars = list(read_symbol(path, sym))
    cs = dict(estimate_half_spread_bps(bars, a.window, "cs"))
    ar = dict(estimate_half_spread_bps(bars, a.window, "ar"))
    if not cs:
        raise SystemExit(f"{sym}: not enough bars for a {a.window}-day estimate")
    print(f"{sym}: estimated half spread in basis points, {a.window}-day window")
    print(f"{'date':<12}{'close':>10}{'Corwin-Schultz':>16}{'Abdi-Ranaldo':>14}")
    closes = {b.ts.date(): b.close for b in bars}
    for d in sorted(cs)[-a.days:]:
        print(f"{d.isoformat():<12}{closes[d]:>10.2f}{cs[d]:>16.1f}{ar.get(d, float('nan')):>14.1f}")
    year = sorted(cs)[-252:]
    print(f"last {len(year)} days: median {median(cs[d] for d in year):.1f} (Corwin-Schultz), "
          f"{median(ar[d] for d in year if d in ar):.1f} (Abdi-Ranaldo)")


def register(sub, root: Path) -> None:
    data = str(root / "data" / "research" / "prices")

    s = sub.add_parser("prices-record", help="download adjusted daily bars from Yahoo (research only)")
    s.add_argument("--symbols", help="comma-separated, e.g. AAPL,BRK.B")
    s.add_argument("--symbols-file", help="a file of symbols, one per line")
    s.add_argument("--candidates", action="store_true", help="every current NYSE/Nasdaq common stock (SEC list)")
    s.add_argument("--limit", type=int, help="with --candidates: only N of them, evenly spaced from largest to smallest")
    s.add_argument("--start", default="2010-01-01")
    s.add_argument("--data", default=data)
    s.add_argument("--workers", type=int, default=4)
    s.add_argument("--max-rps", type=float, default=4.0, help="requests a second, across all workers")
    s.set_defaults(fn=cmd_record)

    s = sub.add_parser("universe-build", help="point-in-time tradable universe from the price files")
    s.add_argument("--data", default=data)
    s.add_argument("--min-price", type=float, default=5.0)
    s.add_argument("--min-dv", type=float, default=1e6, help="minimum 20-day median dollar volume")
    s.add_argument("--max-dv", type=float, help="maximum 20-day median dollar volume")
    s.add_argument("--min-history", type=int, default=60, help="bars needed before a symbol can join")
    s.add_argument("--rank-lo", type=int, help="dollar-volume rank band, 1 = most liquid")
    s.add_argument("--rank-hi", type=int)
    s.add_argument("--freq", default="D", choices=["D", "W", "M"], help="daily, or first day of each week/month")
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--out", required=True, help=".csv (date,symbol) or .json; add .gz to compress")
    s.set_defaults(fn=cmd_universe)

    s = sub.add_parser("spread", help="estimated bid-ask half spread for a symbol, from daily bars")
    s.add_argument("symbol")
    s.add_argument("--data", default=data)
    s.add_argument("--days", type=int, default=10)
    s.add_argument("--window", type=int, default=21)
    s.set_defaults(fn=cmd_spread)
