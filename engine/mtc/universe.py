"""Point-in-time stock universes built from the price files, and a list of tickers to record.

A universe answers "which stocks could we have traded on date d?". The rule that matters: the
answer for date d uses only bars dated before d. A stock whose volume jumps on d (often because
of the very news a strategy wants to trade) joins on the next day at the earliest.

Price and dollar volume are taken from data_dir/raw/SYMBOL.csv (prices as they traded) when the
recorder wrote it, and from the adjusted file otherwise. Adjusted prices from years ago depend on
later splits and dividends, so a "$5 minimum" on them is not the price anyone saw at the time.

Known gaps, see docs/DATA.md: the ticker list is today's listings only (survivorship bias), and
dollar-volume rank stands in for size because we have no market caps.
"""
from __future__ import annotations

import csv
import gzip
import json
import math
import re
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from statistics import median

from .data import read_symbol
from .http import request
from .types import Bar

BENCHMARKS = ("SPY", "IWM", "QQQ", "MDY", "IJR")
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SEC_HEADERS = {"User-Agent": "mtc-research admin@example.org"}
EXCHANGES = ("NYSE", "Nasdaq", "NYSE American", "NYSE MKT", "AMEX")

_BAD_SUFFIX = re.compile(r"^(W|WT|WS|WSA|WSB|U|UN|R|RT|RI|P[A-Z]{0,2})$")     # warrants, units, rights, preferreds
_BAD_NAME = re.compile(
    r"acquisition\s+(corp|co\b|company|inc|ltd|limited|holdings?)|blank\s+check|\bSPAC\b"
    r"|\bETFs?\b|\bETNs?\b|\bfunds?\b|\bportfolios?\b|\bSPDR\b|iShares|ProShares|\bQQQ\b"
    r"|Grayscale|\b(bitcoin|ethereum|ether|gold|silver|physical \w+|commodity)\b.*\btrust\b"
    r"|\bwarrants?\b|\bunits?\b|\brights?\b", re.IGNORECASE)


_KEEP = {"GOOGL"}             # five-letter share classes that the fifth-letter rule would misread

# ---------------------------------------------------------------- liquidity

@dataclass(frozen=True)
class Liquidity:
    """What was known about a symbol before the open of `date`."""
    date: date
    median_dollar_volume: float     # median of close x volume over the last `window` bars before date
    median_price: float             # median close over the same bars
    history_days: int               # bars before date
    last_bar: date                  # the most recent bar before date


def liquidity_stats(bars: list[Bar], dates: list[date] | None = None, window: int = 20) -> dict[date, Liquidity]:
    """Liquidity for each date in `dates`, using only bars dated strictly before it. With no
    `dates`, uses the symbol's own bar dates. Dates with no earlier bar are left out."""
    days = [b.ts.date() for b in bars]
    return _stats(days, [b.close for b in bars], [b.close * b.volume for b in bars],
                  dates if dates is not None else days, window)


def _stats(days, closes, dollars, dates, window) -> dict[date, Liquidity]:
    out = {}
    for d in dates:
        i = bisect_left(days, d)            # bars[:i] are before d
        if i == 0:
            continue
        lo = max(0, i - window)
        out[d] = Liquidity(d, median(dollars[lo:i]), median(closes[lo:i]), i, days[i - 1])
    return out


# ---------------------------------------------------------------- universe

def _load(path: Path, symbol: str):
    days, closes, dollars = [], [], []
    for b in read_symbol(path, symbol):
        days.append(b.ts.date())
        closes.append(b.close)
        dollars.append(b.close * b.volume)
    return days, closes, dollars


def rebalance_dates(calendar: list[date], freq: str = "D") -> list[date]:
    """"D": every date. "W" / "M": the first trading day of each week / month."""
    if freq == "D":
        return list(calendar)
    key = {"W": lambda d: d.isocalendar()[:2], "M": lambda d: (d.year, d.month)}.get(freq)
    if key is None:
        raise ValueError(f"freq must be D, W or M, not {freq!r}")
    out, last = [], None
    for d in calendar:
        if key(d) != last:
            out.append(d)
            last = key(d)
    return out


def build_universe(data_dir: str | Path, min_price: float = 5.0, min_dollar_volume: float = 1e6,
                   max_dollar_volume: float | None = None, min_history: int = 60,
                   rank_band: tuple[int, int] | None = None, *, window: int = 20,
                   start: date | None = None, end: date | None = None, freq: str = "D",
                   dates: list[date] | None = None, exclude: tuple[str, ...] = BENCHMARKS,
                   max_stale_days: int = 7) -> dict[date, set[str]]:
    """Members for each date, from the bar files in data_dir. No lookahead: date d sees bars
    before d only.

    A symbol is in on date d when, over its last `window` bars before d:
      - median close >= min_price,
      - median dollar volume is within [min_dollar_volume, max_dollar_volume],
      - it has at least min_history bars before d,
      - its last bar is at most max_stale_days calendar days old (so halted and dead names drop out),
      - and, with rank_band=(lo, hi), its dollar-volume rank that day is within lo..hi inclusive
        (1 = most liquid). Ranks are among the recorded symbols with enough fresh history, so a
        band like (500, 3000) only means "small and mid caps" when the whole market is recorded.

    Dates are every trading day found in the files (or the first of each week/month with freq
    "W"/"M"), or exactly `dates` if given, e.g. tomorrow's date for today's live universe.
    `exclude` drops the benchmark ETFs.
    """
    d = Path(data_dir)
    raw = d / "raw"
    files = {p.stem: p for p in sorted(d.glob("*.csv"))}
    series = {}
    calendar: set[date] = set()
    for sym, path in files.items():
        rp = raw / path.name
        days, closes, dollars = _load(rp if rp.exists() else path, sym)
        calendar.update(days)
        if sym not in exclude and days:
            series[sym] = (days, closes, dollars)
    if dates is None:
        dates = rebalance_dates(sorted(calendar), freq)
    dates = [x for x in dates if (start is None or x >= start) and (end is None or x <= end)]

    eligible: dict[date, list[tuple[float, str, bool]]] = {x: [] for x in dates}
    top = math.inf if max_dollar_volume is None else max_dollar_volume
    for sym, (days, closes, dollars) in series.items():
        for x, s in _stats(days, closes, dollars, dates, window).items():
            if s.history_days < min_history or (x - s.last_bar).days > max_stale_days:
                continue
            passes = s.median_price >= min_price and min_dollar_volume <= s.median_dollar_volume <= top
            eligible[x].append((s.median_dollar_volume, sym, passes))

    out: dict[date, set[str]] = {}
    for x in dates:
        rows = eligible[x]
        if rank_band is not None:
            lo, hi = rank_band
            rows.sort(key=lambda r: (-r[0], r[1]))
            rows = rows[max(lo, 1) - 1:hi]
        out[x] = {sym for _, sym, passes in rows if passes}
    return out


def save_universe(universe: dict[date, set[str]], path: str | Path) -> None:
    """Write as CSV rows (date, symbol), or JSON {date: [symbols]} for a .json path. A path ending
    in .gz is compressed."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    opener = gzip.open if p.suffix == ".gz" else open
    with opener(p, "wt", newline="") as f:
        if ".json" in p.suffixes:
            json.dump({d.isoformat(): sorted(universe[d]) for d in sorted(universe)}, f, separators=(",", ":"))
            return
        w = csv.writer(f)
        w.writerow(["date", "symbol"])
        for d in sorted(universe):
            for sym in sorted(universe[d]):
                w.writerow([d.isoformat(), sym])


def load_universe(path: str | Path) -> dict[date, set[str]]:
    """Read what save_universe wrote. In the CSV form a date with no members is not stored."""
    p = Path(path)
    opener = gzip.open if p.suffix == ".gz" else open
    with opener(p, "rt", newline="") as f:
        if ".json" in p.suffixes:
            return {date.fromisoformat(d): set(syms) for d, syms in json.load(f).items()}
        out: dict[date, set[str]] = {}
        for row in csv.DictReader(f):
            out.setdefault(date.fromisoformat(row["date"]), set()).add(row["symbol"])
        return out


# ---------------------------------------------------------------- tickers to record

def candidate_tickers(http=request, exchanges: tuple[str, ...] = EXCHANGES) -> list[str]:
    """Current NYSE, Nasdaq and NYSE American common-stock tickers from the SEC's list, in the
    SEC's order (roughly largest company first). Share classes use a dot (BRK.B).

    Dropped where we can tell: warrants, units, rights and preferreds (by ticker suffix, or a
    five-letter Nasdaq ticker whose last letter marks it as one of those beside the company's stock),
    SPAC shells ("Acquisition Corp" in the name), and ETFs and funds (by name).

    This is today's list. Companies that were delisted, acquired or went bankrupt are not on it,
    so anything measured on it has survivorship bias.
    """
    doc = http("GET", SEC_TICKERS_URL, headers=SEC_HEADERS) or {}
    fields = doc.get("fields") or ["cik", "name", "ticker", "exchange"]
    rows = [dict(zip(fields, r)) for r in doc.get("data") or []]
    wanted = {e.lower() for e in exchanges}
    by_cik: dict = {}
    for r in rows:
        by_cik.setdefault(r.get("cik"), set()).add(str(r.get("ticker") or "").upper())
    out, seen = [], set()
    for r in rows:
        t = str(r.get("ticker") or "").strip().upper()
        if not t or str(r.get("exchange") or "").lower() not in wanted or t in seen:
            continue
        base, _, suffix = t.partition("-")
        if suffix and _BAD_SUFFIX.match(suffix):
            continue
        if not suffix and len(t) == 5 and _nasdaq_fifth_letter(t, by_cik.get(r.get("cik"), ())):
            continue
        if _BAD_NAME.search(str(r.get("name") or "")):
            continue
        if not re.fullmatch(r"[A-Z]{1,5}(-[A-Z]{1,2})?", t):
            continue
        seen.add(t)
        out.append(t.replace("-", "."))
    return out


def _nasdaq_fifth_letter(t: str, siblings) -> bool:
    """True when a five-letter ticker is a warrant, unit, right, preferred or note rather than a
    stock. Nasdaq marks those with the fifth letter, so we look for the letter together with a
    sign that the company has another line listed: its plain ticker, or a second such security.
    Share classes (GOOGL, LBTYA/LBTYK) are kept."""
    if t in _KEEP:
        return False
    if t.endswith("WW"):
        return True
    if t[4] in "WURPONMLZGHIJT" and any(len(s) < 5 and t.startswith(s) for s in siblings):
        return True
    for group in ("WUR", "PONMLZ"):
        if t[4] in group and any(s != t and len(s) == 5 and s[:4] == t[:4] and s[4] in group for s in siblings):
            return True
    return False


def spread_sample(tickers: list[str], n: int) -> list[str]:
    """n tickers evenly spaced through the list. The SEC list runs from the largest companies to
    the smallest, so this covers the whole size range and always picks the same names."""
    if n <= 0:
        return []
    if n >= len(tickers):
        return list(tickers)
    return [tickers[int(i * len(tickers) / n)] for i in range(n)]
