"""Earnings from EDGAR: quarterly EPS (point-in-time), announcement times, and SUE.

Pipeline for one company:
  quarterly_eps(companyfacts)      -> [Quarter], splits      first-filed EPS per fiscal quarter
  match_announcements(quarters, filings)                     when each quarter became public
  compute_sue(symbol, cik, quarters, splits) -> [EarningsEvent]
  write_sue(store, events)                                   -> SignalStore, kind "sue"

Point-in-time rules:
  * EPS for a period is the value in the FIRST filing that reported it. Later restatements
    are never used as that quarter's EPS.
  * SUE for quarter q uses only facts filed on or before q's own 10-Q/10-K.
  * Stock splits: first-filed EPS numbers sit on whatever share basis was current when they
    were filed. Splits are detected from the filings themselves (a later filing re-reports an
    old period at a clean multiple) and history is rescaled to the basis of quarter q's filing
    before differencing. Nothing from after q's filing is involved.
All datetimes are naive America/New_York.
"""
from __future__ import annotations

import statistics
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .client import EdgarClient, filings as fetch_filings

EPS_TAGS = ("EarningsPerShareDiluted", "EarningsPerShareBasic", "EarningsPerShareBasicAndDiluted")
QUARTER_DAYS = (80, 100)
YEAR_DAYS = (350, 380)
ANNOUNCE_WINDOW_DAYS = 100
ORIGINAL_FILING_DAYS = 135     # first filed later than this after period end = only ever seen
                               # as a prior-period comparative (history, but not an event)
MIN_SPLIT = 1.45               # smaller ratios look like restatements (new accounting standards), not splits
NICE_RATIOS = (1.5, 2, 2.5, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, 35, 40, 50, 100)


@dataclass
class Quarter:
    period_end: date
    eps: float                    # as first filed, on the share basis of that filing
    filed: date                   # filing date of the 10-Q/10-K that first carried it
    accession: str
    form: str
    tag: str
    derived: bool = False         # Q4 = FY - Q1 - Q2 - Q3
    backfilled: bool = False      # first seen only as a comparative in a later filing
    announced: datetime | None = None
    source: str = ""              # "8-K" (item 2.02) | "10-Q"/"10-K" (acceptance time) | "filed_date"
    announce_accession: str = ""
    n_releases: int = 0           # item-2.02 8-Ks that could have been this quarter's release


@dataclass
class EarningsEvent:
    symbol: str
    cik: int
    period_end: date
    announced: datetime           # naive ET
    source: str
    form: str
    eps: float
    eps_lag4: float | None = None  # same quarter a year earlier, on this quarter's share basis
    ue: float | None = None
    ue_std: float | None = None
    n_hist: int = 0
    sue: float | None = None
    derived: bool = False
    filed: date | None = None
    n_releases: int = 0


def _d(s: str) -> date:
    return date.fromisoformat(s)


# ---- facts -> clean list ------------------------------------------------------------------
def eps_facts(companyfacts: dict) -> list[dict]:
    """EPS facts as dicts (start, end, val, filed, accn, form, tag), sorted by filing date.
    Each period uses one tag: the one that reported it first (a company may tag a loss quarter
    "basic and diluted" and only later re-report it as "diluted"); on a tie diluted wins, then
    basic, then the combined tag."""
    gaap = (companyfacts.get("facts") or {}).get("us-gaap") or {}
    by_key: dict[tuple, dict[int, list[dict]]] = {}
    for rank, tag in enumerate(EPS_TAGS):
        for r in ((gaap.get(tag) or {}).get("units") or {}).get("USD/shares") or []:
            if not r.get("start") or not r.get("end") or r.get("val") is None or not r.get("filed"):
                continue
            by_key.setdefault((r["start"], r["end"]), {}).setdefault(rank, []).append(
                {"start": _d(r["start"]), "end": _d(r["end"]), "val": float(r["val"]),
                 "filed": _d(r["filed"]), "accn": r.get("accn", ""), "form": r.get("form", ""), "tag": tag})
    out = []
    for per_tag in by_key.values():
        best = min(per_tag, key=lambda rank: (min(f["filed"] for f in per_tag[rank]), rank))
        out += per_tag[best]
    out.sort(key=lambda f: (f["filed"], f["accn"], f["end"], f["start"]))
    return _drop_implausible(out)


def _drop_implausible(facts: list[dict]) -> list[dict]:
    """Drop quarterly or year-to-date EPS that cannot be on the same scale as the company's
    annual EPS for that year.

    Some filings tag EPS in thousands, millions or more (HAL 2021-24 10-Qs carry 450,000 for
    $0.45; ICE's 2016 10-Qs 120,000,000 for $1.20; BBWI 2011), usually while the annual figures
    in the same filings are right. A sub-annual value is dropped when it is at least 100 in size
    and over 100 times the nearest annual EPS that ends 0-370 days after it (failing that, up to three
    years before it: HAL stopped tagging annual EPS after 2021). Real large EPS
    (Berkshire class A, penny stocks after reverse splits) keep annual figures on the same scale
    and pass. With no annual figure to compare, the value is kept."""
    years = sorted((f for f in facts if (f["end"] - f["start"]).days >= YEAR_DAYS[0]), key=lambda f: f["end"])
    keep = []
    for f in facts:
        if (f["end"] - f["start"]).days < YEAR_DAYS[0] and abs(f["val"]) >= 100:
            near = ([y for y in years if 0 <= (y["end"] - f["end"]).days <= 370]
                    or [y for y in years if -1100 <= (y["end"] - f["end"]).days < 0])
            if near:
                y = min(near, key=lambda y: abs((y["end"] - f["end"]).days))
                if abs(f["val"]) > 100 * max(abs(y["val"]), 0.01):
                    continue
        keep.append(f)
    return keep


# ---- splits -------------------------------------------------------------------------------
def _snap(ratio: float, tol: float = 0.03) -> float | None:
    for n in NICE_RATIOS:
        for cand in (n, 1 / n):
            if abs(ratio / cand - 1) <= tol:
                return cand
    return None


def split_factor(splits: list[tuple[date, float]], frm: date, to: date) -> float:
    """Divide a per-share number filed on `frm` by this to put it on the basis of `to`."""
    f = 1.0
    for when, ratio in splits:
        if frm < when <= to:
            f *= ratio
    return f


def detect_splits(facts: list[dict]) -> list[tuple[date, float]]:
    """[(filing date, ratio)] where a filing re-reports earlier periods at old/ratio.
    ratio 4.0 = 4-for-1 split, 0.1 = 1-for-10 reverse split.

    Walks filings in order. Each re-reported period gives old/new (old first rescaled by the
    splits already found). A split is recorded when the re-reported periods agree on one ratio
    beyond 1.45x (two that match a common split ratio, or three on any ratio), or when the
    only re-reported period lands within 3% of a common split ratio. A period re-reported
    unchanged moves any split dated between its two filings back to the earlier one, since that
    value was already on the new basis. It is a heuristic: a
    restatement that happens to scale EPS by a clean multiple would be read as a split."""
    by_filing: dict[tuple[date, str], dict] = {}
    for f in facts:
        by_filing.setdefault((f["filed"], f["accn"]), {}).setdefault((f["start"], f["end"]), f["val"])
    splits: list[tuple[date, float]] = []
    last: dict[tuple[date, date], tuple[float, date]] = {}
    for (filed, _accn), vals in sorted(by_filing.items()):
        ratios = []                                   # (old/new, tolerance for rounding)
        for key, new in vals.items():
            if key not in last:
                continue
            old, old_filed = last[key]
            if old_filed >= filed or abs(old) < 0.05 or abs(new) < 0.05 or (old > 0) != (new > 0):
                continue
            tol = 0.02 + 0.01 / abs(new)
            factor = split_factor(splits, old_filed, filed)
            if factor != 1 and abs(old / new - 1) <= tol:
                # Re-reported unchanged, so the old value was already on today's basis: every split
                # dated between the two filings took effect no later than `old_filed`. Without this,
                # a split found late (dated at the filing that restated a comparative) rescales the
                # values filed in between a second time, and the next restatement reads as the
                # inverse split; the pair then recurs every year (TSCO x2 / x0.5, 2011-2026).
                splits = [(old_filed if old_filed < when <= filed else when, r) for when, r in splits]
                continue
            ratios.append((old / factor / new, tol))
        if ratios:
            m = statistics.median(r for r, _ in ratios)
            if m > MIN_SPLIT or m < 1 / MIN_SPLIT:
                agree = [r for r, tol in ratios if abs(r / m - 1) <= tol]
                snapped = _snap(m)
                if len(agree) >= 2 and len(agree) >= 0.75 * len(ratios) and (snapped or len(agree) >= 3):
                    splits.append((filed, snapped or m))
                elif len(ratios) == 1 and snapped is not None:
                    splits.append((filed, snapped))
        for key, new in vals.items():
            last[key] = (new, filed)
    return sorted(splits)


# ---- quarterly series ---------------------------------------------------------------------
def quarterly_eps(companyfacts: dict) -> tuple[list[Quarter], list[tuple[date, float]]]:
    """Quarterly EPS keyed by fiscal period end, first-filed values only, oldest first.
    Q4 is derived as FY - (Q1+Q2+Q3) when the 10-K didn't report it and all three quarters
    were already on file. Returns (quarters, splits)."""
    facts = eps_facts(companyfacts)
    splits = detect_splits(facts)
    direct: dict[date, dict] = {}
    years: dict[date, dict] = {}
    for f in facts:                                   # already sorted by filed: first one wins
        days = (f["end"] - f["start"]).days
        if QUARTER_DAYS[0] <= days <= QUARTER_DAYS[1]:
            direct.setdefault(f["end"], f)
        elif YEAR_DAYS[0] <= days <= YEAR_DAYS[1]:
            years.setdefault(f["end"], f)

    def mk(f, **kw) -> Quarter:
        return Quarter(f["end"], f["val"], f["filed"], f["accn"], f["form"], f["tag"],
                       backfilled=(f["filed"] - f["end"]).days > ORIGINAL_FILING_DAYS, **kw)

    out = {end: mk(f) for end, f in direct.items()}
    for end, fy in years.items():
        d = direct.get(end)
        if d is not None and d["filed"] <= fy["filed"]:
            continue                                  # Q4 reported directly, no later than the FY
        parts = sorted((q for e, q in direct.items()
                        if fy["start"] - timedelta(days=7) <= q["start"] and e < end
                        and q["filed"] <= fy["filed"]), key=lambda q: q["end"])
        if len(parts) != 3 or abs((parts[0]["start"] - fy["start"]).days) > 7:
            continue
        if any(abs((b["start"] - a["end"]).days) > 7 for a, b in zip(parts, parts[1:])):
            continue
        q4_days = (end - parts[-1]["end"]).days
        if not QUARTER_DAYS[0] <= q4_days <= 125:      # 16-week fourth quarters exist (COST)
            continue
        ytd = sum(q["val"] / split_factor(splits, q["filed"], fy["filed"]) for q in parts)
        out[end] = mk({**fy, "val": round(fy["val"] - ytd, 4)}, derived=True)
    return sorted(out.values(), key=lambda q: q.period_end), splits


# ---- announcement times -------------------------------------------------------------------
def match_announcements(quarters: list[Quarter], filings: list[dict], pick: str = "last") -> list[Quarter]:
    """Set announced/source on each original (non-backfilled) quarter.

    Candidates: 8-Ks with item 2.02 accepted after the period end (within 100 days), after the
    previous quarter's announcement, and no later than the day the 10-Q/10-K was filed.
    pick="last" (default) takes the latest candidate, "first" the earliest. They differ only
    when a quarter has several: usually a pre-announcement of preliminary numbers followed by
    the real release. The EPS we attach is the final one, so stamping it at a pre-announcement
    would be lookahead; "last" can only be late, never early. n_releases records the count.

    No candidate: the acceptance time of the 10-Q/10-K itself; if that filing can't be found
    in the list, 17:30 ET on its filing date (the latest it could have been accepted)."""
    by_acc = {f["accession"]: f for f in filings}
    releases = sorted((f for f in filings if f["form"] == "8-K" and "2.02" in f["items"] and f["accepted"]),
                      key=lambda f: f["accepted"])
    times = [f["accepted"] for f in releases]
    prev = datetime.min
    for q in quarters:
        if q.backfilled:
            continue
        report = by_acc.get(q.accession)
        if report and report["accepted"]:
            fallback, src = report["accepted"], q.form
        else:
            fallback, src = datetime.combine(q.filed, time(17, 30)), "filed_date"
        lo = max(datetime.combine(q.period_end, time(23, 59, 59)), prev)
        hi = datetime.combine(min(q.filed, q.period_end + timedelta(days=ANNOUNCE_WINDOW_DAYS)), time(23, 59, 59))
        i, j = bisect_right(times, lo), bisect_right(times, hi)
        q.n_releases = max(0, j - i)
        if j > i:
            k = i if pick == "first" else j - 1
            when = min(times[k], fallback)            # the report can't be public later than itself
            q.announced, q.source, q.announce_accession = when, "8-K", releases[k]["accession"]
        else:
            q.announced, q.source, q.announce_accession = fallback, src, q.accession
        prev = max(prev, q.announced)
    return quarters


# ---- SUE ----------------------------------------------------------------------------------
def _lag4(qs: list[Quarter], q: Quarter) -> Quarter | None:
    best = None
    for k in qs:
        off = abs((q.period_end - k.period_end).days - 365)
        if off <= 20 and (best is None or off < abs((q.period_end - best.period_end).days - 365)):
            best = k
    return best


def compute_sue(symbol: str, cik: int, quarters: list[Quarter], splits=(),
                min_hist: int = 4, max_hist: int = 8) -> list[EarningsEvent]:
    """Seasonal-random-walk SUE (Bernard & Thomas): UE_q = EPS_q - EPS_{q-4},
    SUE_q = UE_q / stdev(UE of the previous 8 quarters), needing at least 4 of them.
    One event per announced quarter; sue is None when history is too short or flat."""
    splits = list(splits)
    events = []
    for q in quarters:
        if q.announced is None:
            continue
        # Everything on file by q's own filing, rescaled to q's share basis.
        known = [k for k in quarters if k.period_end < q.period_end and k.filed <= q.filed]
        adj = {k.period_end: k.eps / split_factor(splits, k.filed, q.filed) for k in known}
        adj[q.period_end] = q.eps

        def ue(k: Quarter) -> float | None:
            lag = _lag4(known, k)
            return None if lag is None else adj[k.period_end] - adj[lag.period_end]

        ev = EarningsEvent(symbol, cik, q.period_end, q.announced, q.source, q.form, q.eps,
                           derived=q.derived, filed=q.filed, n_releases=q.n_releases)
        lag = _lag4(known, q)
        if lag is not None:
            ev.eps_lag4 = round(adj[lag.period_end], 6)
            ev.ue = round(q.eps - adj[lag.period_end], 6)
            recent = [k for k in known if (q.period_end - k.period_end).days <= 91 * max_hist + 30]
            hist = [u for u in (ue(k) for k in recent[-max_hist:]) if u is not None]
            ev.n_hist = len(hist)
            if len(hist) >= min_hist:
                sd = statistics.stdev(hist)
                if sd > 1e-9:
                    ev.ue_std = round(sd, 6)
                    ev.sue = ev.ue / sd
        events.append(ev)
    return events


def earnings_events(client: EdgarClient, symbol: str, cik: int, start: date | None = None,
                    facts_max_age: float | None = 86400.0, filings_max_age: float | None = 86400.0
                    ) -> list[EarningsEvent]:
    """Fetch + compute for one company. `start` limits the events returned (and how far back
    the filing list is paged); EPS history before it still feeds the SUE of later quarters."""
    quarters, splits = quarterly_eps(client.companyfacts(cik, facts_max_age))
    since = start - timedelta(days=ORIGINAL_FILING_DAYS + 30) if start else None
    fl = fetch_filings(client, cik, since, filings_max_age)
    match_announcements([q for q in quarters if since is None or q.period_end >= since], fl)
    events = compute_sue(symbol, cik, quarters, splits)
    return [e for e in events if start is None or e.announced.date() >= start]


def write_sue(store, events, latency_minutes: float = 5) -> int:
    """Write events that have a SUE to the SignalStore as kind "sue".
    ts = announcement time + latency: the first moment a strategy may act on it."""
    n = 0
    for e in events:
        if e.sue is None:
            continue
        store.add_signal(
            f"sue:{e.cik}:{e.period_end.isoformat()}", e.symbol, "sue",
            e.announced + timedelta(minutes=latency_minutes), e.sue,
            {"eps": e.eps, "eps_lag4": e.eps_lag4, "period_end": e.period_end.isoformat(),
             "source": e.source, "form": e.form, "ue": e.ue, "ue_std": e.ue_std,
             "n_hist": e.n_hist, "derived_q4": e.derived, "n_releases": e.n_releases,
             "announced": e.announced.isoformat(sep=" ")},
            model="edgar", prompt_version="v1", commit=False)
        n += 1
    store.commit()
    return n
