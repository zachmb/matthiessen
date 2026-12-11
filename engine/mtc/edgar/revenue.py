"""Revenue surprise from EDGAR: quarterly revenue (point-in-time), SURGE and growth surprise.

Pipeline for one company (mirrors earnings.py):
  quarterly_revenue(companyfacts)  -> [RevQuarter]           first-filed revenue per fiscal quarter
  align_announcements(rev_quarters, eps_quarters, filings)    same announcement time as the SUE
  compute_surge(symbol, cik, quarters) -> [RevenueEvent]
  write_revenue(store, events)                                -> SignalStore, kinds "surge" and
                                                                 "rev_growth_surprise"

Two signals per quarter q (Jegadeesh & Livnat 2006 call the first one SURGE):
  surge               = (Rev_q - Rev_{q-4}) / stdev(that difference over the previous 8 quarters)
  rev_growth_surprise = (g_q - mean(g of the previous 4 quarters)) / stdev(those 4),
                        g = Rev_q / Rev_{q-4} - 1                     (scale-free)

Point-in-time rules are the ones EPS uses: a period's revenue is the value in the FIRST filing
that reported it, and everything that feeds quarter q's signal was on file by q's own report.
Revenue is in USD, so there is no split adjustment.

Tags: companies changed revenue tags over the years (ASC 606 in 2018 moved most of them to
RevenueFromContractWithCustomer...). Each period takes the tag that reported it first; on a
tie the order of REVENUE_TAGS decides. All datetimes are naive America/New_York.
"""
from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .client import EdgarClient, filings as fetch_filings
from .earnings import (ORIGINAL_FILING_DAYS, QUARTER_DAYS, YEAR_DAYS, _d, _lag4, match_announcements,
                       quarterly_eps)

REVENUE_TAGS = ("Revenues",
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax",
                "SalesRevenueNet",
                "SalesRevenueGoodsNet",
                "RevenuesNetOfInterestExpense")
NINE_MONTH_DAYS = (255, 290)
MAX_Q4_DAYS = 125              # 16-week fourth quarters exist (COST)
SURGE_HIST = (4, 8)            # at least 4 of the previous 8 year-over-year differences
GROWTH_HIST = 4                # all of the previous 4 year-over-year growth rates


@dataclass
class RevQuarter:
    """Same announcement fields as earnings.Quarter, so match_announcements() takes either."""
    period_end: date
    revenue: float                # USD, as first filed
    filed: date
    accession: str
    form: str
    tag: str
    derived: bool = False         # Q4 = FY - first nine months
    q4_method: str = ""           # "3q" | "9m" (same tag as the FY) | "3q-mixed" (tags differ)
    backfilled: bool = False      # first seen only as a comparative in a later filing
    announced: datetime | None = None
    source: str = ""
    announce_accession: str = ""
    n_releases: int = 0
    announce_from: str = ""       # "eps": copied from that quarter's EPS | "revenue": matched itself


@dataclass
class RevenueEvent:
    symbol: str
    cik: int
    period_end: date
    announced: datetime           # naive ET
    source: str
    form: str
    revenue: float
    tag: str
    revenue_lag4: float | None = None
    tag_lag4: str = ""
    ue: float | None = None       # Rev_q - Rev_{q-4}
    ue_std: float | None = None
    n_hist: int = 0
    surge: float | None = None
    growth: float | None = None   # Rev_q / Rev_{q-4} - 1
    growth_mean: float | None = None
    growth_std: float | None = None
    n_growth: int = 0
    growth_surprise: float | None = None
    derived: bool = False
    q4_method: str = ""
    filed: date | None = None
    n_releases: int = 0
    announce_from: str = ""


# ---- facts --------------------------------------------------------------------------------
def revenue_facts(companyfacts: dict) -> dict[str, dict[tuple[date, date], dict]]:
    """{tag: {(start, end): first-filed fact}} for the revenue tags, USD duration facts only.
    A fact is a dict (start, end, val, filed, accn, form, tag, rank)."""
    gaap = (companyfacts.get("facts") or {}).get("us-gaap") or {}
    out: dict[str, dict[tuple[date, date], dict]] = {}
    for rank, tag in enumerate(REVENUE_TAGS):
        first: dict[tuple[date, date], dict] = {}
        for r in ((gaap.get(tag) or {}).get("units") or {}).get("USD") or []:
            if not r.get("start") or not r.get("end") or r.get("val") is None or not r.get("filed"):
                continue
            f = {"start": _d(r["start"]), "end": _d(r["end"]), "val": float(r["val"]),
                 "filed": _d(r["filed"]), "accn": r.get("accn", ""), "form": r.get("form", ""),
                 "tag": tag, "rank": rank}
            key = (f["start"], f["end"])
            cur = first.get(key)
            if cur is None or (f["filed"], f["accn"]) < (cur["filed"], cur["accn"]):
                first[key] = f
        if first:
            out[tag] = first
    return out


def _order(f: dict) -> tuple:
    return f["filed"], f["rank"], f["accn"]


def _days(f: dict) -> int:
    return (f["end"] - f["start"]).days


def _three_quarters(fy: dict, quarters) -> list[dict] | None:
    """The three quarters that open fiscal year `fy`, all on file by the FY's filing and
    contiguous from its first day, else None. `quarters` are facts of ~3 months."""
    parts = sorted((q for q in quarters
                    if fy["start"] - timedelta(days=7) <= q["start"] and q["end"] < fy["end"]
                    and q["filed"] <= fy["filed"]), key=lambda q: q["end"])
    if len(parts) != 3 or abs((parts[0]["start"] - fy["start"]).days) > 7:
        return None
    if any(abs((b["start"] - a["end"]).days) > 7 for a, b in zip(parts, parts[1:])):
        return None
    return parts


def quarterly_revenue(companyfacts: dict) -> list[RevQuarter]:
    """Quarterly revenue keyed by fiscal period end, first-filed values only, oldest first.

    A quarter is a fact spanning 80-100 days. When the 10-K gives no fourth quarter it is
    derived as FY minus the first nine months, which may leave a quarter of up to 125 days
    (16-week Q4s). The nine months are, in order of preference: the three quarters under the
    FY's own tag ("3q"), a nine-month year-to-date fact under that tag ("9m"), the three
    quarters whatever their tags ("3q-mixed": the company changed tag during the year).
    A derived quarter that comes out negative is dropped: the year was restated."""
    by_tag = revenue_facts(companyfacts)
    direct: dict[date, dict] = {}                     # period end -> winning quarter fact
    for facts in by_tag.values():
        for f in facts.values():
            if QUARTER_DAYS[0] <= _days(f) <= QUARTER_DAYS[1]:
                cur = direct.get(f["end"])
                if cur is None or _order(f) < _order(cur):
                    direct[f["end"]] = f
    years: dict[date, list[dict]] = {}                # FY end -> FY facts, first-reported tag first
    for facts in by_tag.values():
        best: dict[date, dict] = {}
        for f in facts.values():
            if YEAR_DAYS[0] <= _days(f) <= YEAR_DAYS[1]:
                cur = best.get(f["end"])
                if cur is None or _order(f) < _order(cur):
                    best[f["end"]] = f
        for end, f in best.items():
            years.setdefault(end, []).append(f)

    def mk(f, **kw) -> RevQuarter:
        return RevQuarter(f["end"], f["val"], f["filed"], f["accn"], f["form"], f["tag"],
                          backfilled=(f["filed"] - f["end"]).days > ORIGINAL_FILING_DAYS, **kw)

    out = {end: mk(f) for end, f in direct.items()}
    for end, fys in years.items():
        fys.sort(key=_order)
        d = direct.get(end)
        if d is not None and d["filed"] <= fys[0]["filed"]:
            continue                                  # Q4 reported directly, no later than the FY
        found = None
        for fy in fys:                                # same tag for the year and its parts
            same = by_tag[fy["tag"]].values()
            parts = _three_quarters(fy, [f for f in same if QUARTER_DAYS[0] <= _days(f) <= QUARTER_DAYS[1]])
            if parts:
                found = (fy, sum(q["val"] for q in parts), parts[-1]["end"], "3q")
                break
            ytd = [f for f in same if NINE_MONTH_DAYS[0] <= _days(f) <= NINE_MONTH_DAYS[1]
                   and abs((f["start"] - fy["start"]).days) <= 7 and f["end"] < end
                   and f["filed"] <= fy["filed"]]
            if ytd:
                nine = min(ytd, key=_order)
                found = (fy, nine["val"], nine["end"], "9m")
                break
        if found is None:
            parts = _three_quarters(fys[0], direct.values())
            if parts:
                found = (fys[0], sum(q["val"] for q in parts), parts[-1]["end"], "3q-mixed")
        if found is None:
            continue
        fy, nine_months, nine_end, method = found
        if not QUARTER_DAYS[0] <= (end - nine_end).days <= MAX_Q4_DAYS:
            continue
        if fy["val"] > 0 and fy["val"] - nine_months < 0:
            continue                                  # the 10-K restated the year (e.g. a business moved
                                                      # to discontinued operations): the parts don't add up
        out[end] = mk({**fy, "val": fy["val"] - nine_months}, derived=True, q4_method=method)
    return sorted(out.values(), key=lambda q: q.period_end)


# ---- announcement times -------------------------------------------------------------------
def align_announcements(rev_quarters: list[RevQuarter], eps_quarters, filings: list[dict],
                        pick: str = "last") -> list[RevQuarter]:
    """Give each revenue quarter the announcement time of the same quarter's EPS (so "surge"
    and "sue" carry the same ts), using earnings.match_announcements for both.

    `eps_quarters` must already be matched. The EPS time is copied when the two quarters end
    on the same day and the revenue was on file no later than the EPS. Otherwise (no EPS for
    the period, or revenue first filed later) the revenue quarter keeps its own match against
    the same filing list, under the same rules."""
    match_announcements(rev_quarters, filings, pick)
    eps = {q.period_end: q for q in eps_quarters if q.announced is not None}
    for r in rev_quarters:
        if r.announced is None:
            continue
        e = eps.get(r.period_end)
        if e is not None and r.filed <= e.filed:
            r.announced, r.source, r.announce_accession = e.announced, e.source, e.announce_accession
            r.n_releases, r.announce_from = e.n_releases, "eps"
        else:
            r.announce_from = "revenue"
    return rev_quarters


# ---- SURGE and growth surprise ------------------------------------------------------------
def compute_surge(symbol: str, cik: int, quarters: list[RevQuarter], min_hist: int = SURGE_HIST[0],
                  max_hist: int = SURGE_HIST[1], growth_hist: int = GROWTH_HIST) -> list[RevenueEvent]:
    """One event per announced quarter. surge is None when fewer than `min_hist` of the
    previous `max_hist` year-over-year differences exist or they are all equal;
    growth_surprise is None unless all of the previous `growth_hist` growth rates exist (each
    needs a positive year-ago revenue) and they are not all equal."""
    events = []
    for q in quarters:
        if q.announced is None:
            continue
        known = [k for k in quarters if k.period_end < q.period_end and k.filed <= q.filed]

        def change(k: RevQuarter) -> tuple[float, float] | None:
            """(difference, growth or nan) against k's year-ago quarter, as known at q."""
            lag = _lag4(known, k)
            if lag is None:
                return None
            return k.revenue - lag.revenue, (k.revenue / lag.revenue - 1 if lag.revenue > 0 else float("nan"))

        ev = RevenueEvent(symbol, cik, q.period_end, q.announced, q.source, q.form, q.revenue, q.tag,
                          derived=q.derived, q4_method=q.q4_method, filed=q.filed,
                          n_releases=q.n_releases, announce_from=q.announce_from)
        lag = _lag4(known, q)
        if lag is not None:
            ev.revenue_lag4, ev.tag_lag4, ev.ue = lag.revenue, lag.tag, q.revenue - lag.revenue
            recent = [k for k in known if (q.period_end - k.period_end).days <= 91 * max_hist + 30]
            hist = [c for c in (change(k) for k in recent[-max_hist:]) if c is not None]
            ev.n_hist = len(hist)
            if len(hist) >= min_hist:
                sd = statistics.stdev(c[0] for c in hist)
                if sd > 1e-9 * max(1.0, abs(q.revenue), abs(lag.revenue)):
                    ev.ue_std, ev.surge = sd, ev.ue / sd
            if lag.revenue > 0:
                ev.growth = q.revenue / lag.revenue - 1
                last = [k for k in known if (q.period_end - k.period_end).days <= 91 * growth_hist + 30]
                gs = [c[1] for c in (change(k) for k in last[-growth_hist:]) if c is not None and c[1] == c[1]]
                ev.n_growth = len(gs)
                if len(gs) >= growth_hist and growth_hist >= 2:
                    mean, sd = statistics.fmean(gs), statistics.stdev(gs)
                    ev.growth_mean = mean
                    if sd > 1e-9:
                        ev.growth_std, ev.growth_surprise = sd, (ev.growth - mean) / sd
        events.append(ev)
    return events


def revenue_events(client: EdgarClient, symbol: str, cik: int, start: date | None = None,
                   facts_max_age: float | None = 86400.0, filings_max_age: float | None = 86400.0
                   ) -> list[RevenueEvent]:
    """Fetch + compute for one company; same `start` semantics and the same announcement
    matching as earnings_events, so a quarter's "surge" and "sue" share one timestamp."""
    facts = client.companyfacts(cik, facts_max_age)
    eps_quarters, _splits = quarterly_eps(facts)
    quarters = quarterly_revenue(facts)
    since = start - timedelta(days=ORIGINAL_FILING_DAYS + 30) if start else None
    fl = fetch_filings(client, cik, since, filings_max_age)
    keep = lambda qs: [q for q in qs if since is None or q.period_end >= since]
    match_announcements(keep(eps_quarters), fl)
    align_announcements(keep(quarters), eps_quarters, fl)
    events = compute_surge(symbol, cik, quarters)
    return [e for e in events if start is None or e.announced.date() >= start]


def tag_usage(events) -> Counter:
    """How many events took their revenue from each tag."""
    return Counter(e.tag for e in events)


def _r(v, nd: int = 6):
    return None if v is None else round(v, nd)


def write_revenue(store, events, latency_minutes: float = 5) -> tuple[int, int]:
    """Write kind "surge" (value = SURGE) and kind "rev_growth_surprise" (value = the
    standardized growth surprise) for the events that have them. ts = announcement time +
    latency. Returns (surge rows, growth-surprise rows)."""
    n_surge = n_growth = 0
    for e in events:
        ts = e.announced + timedelta(minutes=latency_minutes)
        base = {"revenue": e.revenue, "revenue_lag4": e.revenue_lag4, "tag": e.tag, "tag_lag4": e.tag_lag4,
                "period_end": e.period_end.isoformat(), "source": e.source, "form": e.form,
                "derived_q4": e.derived, "q4_method": e.q4_method, "n_releases": e.n_releases,
                "announced": e.announced.isoformat(sep=" "), "announce_from": e.announce_from}
        if e.surge is not None:
            store.add_signal(f"surge:{e.cik}:{e.period_end.isoformat()}", e.symbol, "surge", ts, e.surge,
                             {**base, "ue": e.ue, "ue_std": _r(e.ue_std, 2), "n_hist": e.n_hist},
                             model="edgar", prompt_version="v1", commit=False)
            n_surge += 1
        if e.growth_surprise is not None:
            store.add_signal(f"rev_growth_surprise:{e.cik}:{e.period_end.isoformat()}", e.symbol,
                             "rev_growth_surprise", ts, e.growth_surprise,
                             {**base, "growth": _r(e.growth), "growth_mean": _r(e.growth_mean),
                              "growth_std": _r(e.growth_std), "n_growth": e.n_growth},
                             model="edgar", prompt_version="v1", commit=False)
            n_growth += 1
    store.commit()
    return n_surge, n_growth
