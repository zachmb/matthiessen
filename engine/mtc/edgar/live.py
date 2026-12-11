"""Live earnings surprises: new 8-K item-2.02 filings -> EPS from the press release -> SUE.

  poll_new_releases(client, tickers, since)   -> [Release]   new earnings 8-Ks of the universe
  process_release(client, rel, store, ...)    -> LiveResult  exhibit -> EPS -> SUE -> signals
  run_once(client, tickers, store, since)     -> [LiveResult]  both, for one poll
  live_event(symbol, cik, quarters, splits, eps, accepted) -> EarningsEvent with the live SUE

Where new filings come from: EDGAR's "latest filings" Atom feed
(browse-edgar?action=getcurrent&type=8-K&output=atom, 100 entries a page, newest first). Each
entry carries the form, CIK, accession number, the item list and the acceptance time, so one
request covers every filer; the daily index has no item numbers and is only complete after the
day ends. The feed is fetched fresh on every poll (never served from the cache).

SUE uses the same code as the backtest: the new quarter is appended to the XBRL history from
`quarterly_eps` and handed to `earnings.compute_sue`, so the lag-4 rule, the 8-quarter window,
the minimum history and the split rescaling are identical. See docs/EDGAR.md for what differs
(the 10-Q that would reveal a brand-new split does not exist yet).

Signals written, both with model "live", ts = acceptance + latency (never before `now`):
  kind "sue_live", item id sue_live:<cik>:<period_end>   the live series on its own
  kind "sue",      item id sue:<cik>:<period_end>        what strategies/pead.py already reads
All datetimes are naive America/New_York (engine time).
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET_
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from ..signals.store import to_engine_naive
from .client import ET, EdgarClient, EdgarError, to_et
from .earnings import (ANNOUNCE_WINDOW_DAYS, EarningsEvent, Quarter, _lag4, _snap, compute_sue,
                       quarterly_eps, split_factor)
from .press import EPS_TOL, Extraction, extract_eps, fetch_exhibit_text

log = logging.getLogger("mtc.edgar.live")

FEED_URL = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&company=&dateb=&owner=include"
            "&start={start}&count={count}&output=atom")
FEED_PAGE = 100
LIVE_MODEL = "live"
LIVE_VERSION = "v1"
_ATOM = "{http://www.w3.org/2005/Atom}"


def now_et() -> datetime:
    return datetime.now(ET).replace(tzinfo=None)


@dataclass
class Release:
    symbol: str
    cik: int
    accession: str
    accepted: datetime            # naive ET
    items: list[str] = field(default_factory=list)
    form: str = "8-K"
    title: str = ""


@dataclass
class LiveResult:
    release: Release
    status: str                   # "written" | "dry-run" | "no-exhibit" | "no-eps" | "no-sue" | "skipped" | "error"
    reason: str = ""
    extraction: Extraction | None = None
    event: EarningsEvent | None = None
    ts: datetime | None = None

    def line(self) -> str:
        r, e, x = self.release, self.event, self.extraction
        s = f"{r.accepted:%Y-%m-%d %H:%M} {r.symbol:<6} {r.accession} {self.status:<10}"
        if x is not None and x.value is not None:
            s += f" eps {x.value:.2f} ({x.confidence}, {x.method})"
        if e is not None and e.sue is not None:
            s += f" lag4 {e.eps_lag4:.2f} sue {e.sue:+.2f}"
        return s + (f"  [{self.reason}]" if self.reason else "")


# ---- the feed ---------------------------------------------------------------------------------
_CIK = re.compile(r"\((\d{6,10})\)")
_ACC = re.compile(r"accession-number=(\d{10}-\d{2}-\d{6})")
_ITEM = re.compile(r"Item\s+(\d+\.\d+)")


def parse_feed(xml: bytes | str) -> list[dict]:
    """Entries of the latest-filings Atom feed: form, cik, accession, accepted (naive ET), items."""
    root = ET_.fromstring(xml)
    out = []
    for e in root.iter(f"{_ATOM}entry"):
        title = e.findtext(f"{_ATOM}title") or ""
        cat = e.find(f"{_ATOM}category")
        form = (cat.get("term") if cat is not None else "") or title.split(" - ")[0].strip()
        cik, acc = _CIK.search(title), _ACC.search(e.findtext(f"{_ATOM}id") or "")
        updated = e.findtext(f"{_ATOM}updated")
        if not cik or not acc or not updated:
            continue
        try:
            accepted = to_et(updated.strip())
        except ValueError:
            continue
        out.append({"form": form, "cik": int(cik.group(1)), "accession": acc.group(1), "accepted": accepted,
                    "items": _ITEM.findall(e.findtext(f"{_ATOM}summary") or ""), "title": title})
    return out


def _universe(tickers) -> dict[int, str]:
    """cik -> symbol from {symbol: cik}, a TickerMap, or an iterable of (symbol, cik)."""
    if hasattr(tickers, "by_ticker"):
        pairs = [(t, c.cik) for t, c in tickers.by_ticker.items()]
    elif isinstance(tickers, dict):
        pairs = list(tickers.items())
    else:
        pairs = list(tickers)
    out: dict[int, str] = {}
    for sym, cik in pairs:
        out.setdefault(int(cik), sym)             # first symbol listed wins for multi-class companies
    return out


def poll_new_releases(client: EdgarClient, tickers, since: datetime, max_pages: int = 30) -> list[Release]:
    """8-Ks with item 2.02 from companies in `tickers`, accepted at or after `since` (naive ET),
    oldest first. Reads feed pages until one reaches back past `since`. 8-K/A is ignored, as in
    earnings.match_announcements."""
    since = to_engine_naive(since)
    by_cik = _universe(tickers)
    out: dict[str, Release] = {}
    for page in range(max_pages):
        entries = parse_feed(client.get(FEED_URL.format(start=page * FEED_PAGE, count=FEED_PAGE), max_age=0))
        for e in entries:
            if e["form"] != "8-K" or "2.02" not in e["items"] or e["accepted"] < since:
                continue
            sym = by_cik.get(e["cik"])
            if sym is not None:
                out.setdefault(e["accession"], Release(sym, e["cik"], e["accession"], e["accepted"],
                                                       e["items"], e["form"], e["title"]))
        if len(entries) < FEED_PAGE or min(e["accepted"] for e in entries) < since:
            break
    else:
        log.warning("feed: %d pages read without reaching %s; older filings were not seen", max_pages, since)
    return sorted(out.values(), key=lambda r: (r.accepted, r.accession))


# ---- SUE --------------------------------------------------------------------------------------
def _anniversary(d: date) -> date:
    try:
        return d.replace(year=d.year + 1)
    except ValueError:                             # Feb 29
        return d.replace(year=d.year + 1, day=28)


def expected_quarter(quarters: list[Quarter], today: date, hint: date | None = None
                     ) -> tuple[date | None, Quarter | None, str]:
    """(period end of the quarter a release accepted `today` reports, its year-ago quarter, why not).

    The quarter after the newest one filed before `today`. Its end date is, in order: `hint` (read from the
    release) when it lands within 20 days of where the next quarter should end; one year after
    the year-ago quarter's end; the newest quarter's end + 91 days. None when the release is
    not within 100 days after that date (history has a gap, or the 10-Q is already filed)."""
    # strictly before the release day: a 10-Q filed the same day (often minutes after the 8-K)
    # is this quarter's own report, not history
    on_file = [q for q in quarters if q.filed < today]
    if not on_file:
        return None, None, "no EPS history in XBRL"
    last = on_file[-1]
    est = last.period_end + timedelta(days=91)
    probe = Quarter(est, 0.0, today, "", "8-K", "")
    lag = _lag4(on_file, probe)
    if hint is not None and abs((hint - est).days) <= 20:
        pe = hint
    elif lag is not None:
        pe = _anniversary(lag.period_end)
    else:
        pe = est
    days = (today - pe).days
    if days <= 0:
        return None, None, f"release is dated before the next quarter end ({pe})"
    if days > ANNOUNCE_WINDOW_DAYS:
        return None, None, f"newest quarter on file ends {last.period_end}; next one ({pe}) is {days} days old"
    probe.period_end = pe
    return pe, _lag4(on_file, probe), ""


def prior_year_eps(quarters: list[Quarter], splits, today: date, hint: date | None = None) -> float | None:
    """EPS of the same quarter a year earlier on today's share basis (what the release's
    comparative column should show), or None."""
    pe, lag, _ = expected_quarter(quarters, today, hint)
    if pe is None or lag is None:
        return None
    return lag.eps / split_factor(list(splits), lag.filed, today)


def live_event(symbol: str, cik: int, quarters: list[Quarter], splits, eps: float, accepted: datetime,
               period_end: date | None = None, accession: str = "") -> tuple[EarningsEvent | None, str]:
    """The EarningsEvent for a quarter known only from its press release.
    Same rules as the backtest because it IS the backtest's function: the new quarter (EPS from
    the release, "filed" on the 8-K's date) is appended to the XBRL history and passed to
    compute_sue. Returns (event, "") or (None, reason)."""
    today = accepted.date()
    pe, _, why = expected_quarter(quarters, today, period_end)
    if pe is None:
        return None, why
    hist = [q for q in quarters if q.filed < today and q.period_end < pe]
    new = Quarter(pe, float(eps), today, accession, "8-K", "press-release", announced=accepted,
                  source="8-K", announce_accession=accession, n_releases=1)
    events = [e for e in compute_sue(symbol, cik, [*hist, new], splits) if e.period_end == pe and e.form == "8-K"]
    return (events[-1], "") if events else (None, "no event")


def split_suspect(row_values: list[float], current: float, anchor: float | None) -> float | None:
    """A split ratio when the release's EPS row shows last year's EPS divided by a clean split
    multiple instead of the number on file: the history is probably on the old share basis.
    None when the row shows the number on file, or nothing that looks like a split."""
    if anchor is None or abs(anchor) < 0.05 or len(row_values) < 2:
        return None
    others = list(row_values)
    for k, v in enumerate(others):
        if abs(v - current) <= 1e-9:
            others.pop(k)
            break
    if any(abs(v - anchor) <= EPS_TOL for v in others):
        return None
    for v in others:
        if abs(v) < 0.02 or (v > 0) != (anchor > 0):
            continue
        r = _snap(anchor / v)
        if r is not None and (r >= 1.45 or r <= 1 / 1.45) and abs(anchor / r - v) <= 0.006 + 0.01 * abs(v):
            return r
    return None


# ---- signals ----------------------------------------------------------------------------------
def _exists(store, item_id: str, kind: str) -> str | None:
    row = store.db.execute("SELECT model FROM signals WHERE item_id=? AND kind=? ORDER BY model LIMIT 1",
                           (item_id, kind)).fetchone()
    return row[0] if row else None


def write_live(store, event: EarningsEvent, accession: str, extraction: Extraction | None = None,
               latency_minutes: float = 5, now: datetime | None = None) -> datetime:
    """Write one live event as kinds "sue_live" and "sue" (model "live"). Returns the ts used:
    acceptance + latency, or `now` if that is later (a release found late was not tradable
    before it was found)."""
    ts = event.announced + timedelta(minutes=latency_minutes)
    if now is not None:
        ts = max(ts, to_engine_naive(now))
    pe = event.period_end.isoformat()
    meta = {"eps": event.eps, "eps_lag4": event.eps_lag4, "period_end": pe, "source": event.source,
            "form": event.form, "ue": event.ue, "ue_std": event.ue_std, "n_hist": event.n_hist,
            "derived_q4": False, "n_releases": event.n_releases,
            "announced": event.announced.isoformat(sep=" "), "accession": accession,
            "eps_source": "press-release"}
    if extraction is not None:
        meta.update(confidence=extraction.confidence, method=extraction.method,
                    snippet=extraction.snippet[:200], llm_value=extraction.llm_value)
    for kind in ("sue_live", "sue"):
        store.add_signal(f"{kind}:{event.cik}:{pe}", event.symbol, kind, ts, event.sue, meta,
                         model=LIVE_MODEL, prompt_version=LIVE_VERSION, commit=False)
    store.commit()
    return ts


def process_release(client: EdgarClient, rel: Release, store=None, llm=None, latency_minutes: float = 5,
                    min_confidence: str = "medium", now: datetime | None = None,
                    facts_max_age: float | None = 86400.0) -> LiveResult:
    """One release, end to end. Nothing is written unless the EPS was extracted with at least
    `min_confidence`, the SUE can be computed, and no signal for that quarter exists yet
    (the first release of a quarter wins; an XBRL row from `edgar-sue` is never overwritten)."""
    quarters, splits = quarterly_eps(client.companyfacts(rel.cik, facts_max_age))
    today = rel.accepted.date()
    pe, lag, why = expected_quarter(quarters, today)
    if pe is None:
        return LiveResult(rel, "skipped", why)
    got = fetch_exhibit_text(client, rel.cik, rel.accession)
    if got is None:
        return LiveResult(rel, "no-exhibit", "the 8-K has no EX-99 document")
    text, _url = got
    anchor = None if lag is None else lag.eps / split_factor(splits, lag.filed, today)
    x = extract_eps(text, llm, anchor, min_confidence)
    if x.value is None:
        return LiveResult(rel, "no-eps", x.reason or "no confident EPS", x)
    ratio = split_suspect(x.row_values, x.value, anchor)
    if ratio is not None:
        return LiveResult(rel, "skipped", f"the release shows last year's EPS at 1/{ratio:g} of the number on file: "
                          "possible split, wait for the 10-Q", x)
    event, why = live_event(rel.symbol, rel.cik, quarters, splits, x.value, rel.accepted, x.period_end, rel.accession)
    if event is None:
        return LiveResult(rel, "skipped", why, x)
    if event.sue is None:
        return LiveResult(rel, "no-sue", f"history too short or flat (n_hist {event.n_hist})", x, event)
    if store is None:
        return LiveResult(rel, "dry-run", "", x, event, event.announced + timedelta(minutes=latency_minutes))
    have = _exists(store, f"sue:{event.cik}:{event.period_end.isoformat()}", "sue")
    if have is not None:
        return LiveResult(rel, "skipped", f"quarter already has a sue signal (model {have})", x, event)
    ts = write_live(store, event, rel.accession, x, latency_minutes, now)
    return LiveResult(rel, "written", "", x, event, ts)


def run_once(client: EdgarClient, tickers, store, since: datetime, llm=None, latency_minutes: float = 5,
             min_confidence: str = "medium", now=None, seen: set | None = None) -> list[LiveResult]:
    """One poll: new releases since `since`, each processed once (`seen` holds the accession
    numbers already handled; pass the same set on every poll). `now` is a datetime or a
    callable returning one (engine time); None stamps ts = acceptance + latency exactly."""
    seen = seen if seen is not None else set()
    out = []
    for rel in poll_new_releases(client, tickers, since):
        if rel.accession in seen:
            continue
        try:
            res = process_release(client, rel, store, llm, latency_minutes, min_confidence,
                                  now() if callable(now) else now)
        except EdgarError as e:                    # not marked seen: the next poll retries it
            log.warning("%s %s: %s", rel.symbol, rel.accession, e)
            out.append(LiveResult(rel, "error", str(e)[:160]))
            continue
        except Exception as e:                     # a parser bug must not stop the poller
            log.exception("%s %s failed", rel.symbol, rel.accession)
            res = LiveResult(rel, "error", f"{type(e).__name__}: {e}"[:160])
        seen.add(rel.accession)
        out.append(res)
    return out


__all__ = ["Release", "LiveResult", "parse_feed", "poll_new_releases", "expected_quarter", "prior_year_eps",
           "live_event", "split_suspect", "write_live", "process_release", "run_once", "now_et",
           "to_engine_naive", "FEED_URL", "LIVE_MODEL"]
