"""Insider purchase/sale signals from SEC's bulk "Insider Transactions Data Sets" (Forms 3/4/5).

Source: https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets
One zip per quarter (<yyyy>q<n>_form345.zip) of tab-separated tables. Three are used:

  SUBMISSION      ACCESSION_NUMBER (key), FILING_DATE, DATE_OF_ORIG_SUB, DOCUMENT_TYPE,
                  ISSUERCIK, ISSUERNAME, ISSUERTRADINGSYMBOL
  REPORTINGOWNER  ACCESSION_NUMBER + RPTOWNERCIK (key), RPTOWNERNAME, RPTOWNER_RELATIONSHIP
                  ("Director", "Officer", "TenPercentOwner", "Other" in any combination),
                  RPTOWNER_TITLE
  NONDERIV_TRANS  ACCESSION_NUMBER + NONDERIV_TRANS_SK (key), TRANS_DATE, TRANS_CODE,
                  TRANS_SHARES, TRANS_PRICEPERSHARE, TRANS_ACQUIRED_DISP_CD

Dates are DD-MON-YYYY. FILING_DATE is a date only: the data sets carry no acceptance time.

Availability rule: a Form 4 can be filed until 22:00 ET and still carry that day's filing date,
so every signal's ts is FILING DATE 22:00 (naive US/Eastern), tradable at the next open. The
transaction date is never used for timing.

Kept: document types 4 and 4/A, transaction codes P (open-market or private purchase) and
S (open-market or private sale). Everything else (A grants, M exercises, F tax withholding,
G gifts, Forms 3 and 5) is dropped while streaming the tables out of the zip.

Signals (model "sec-bulk", prompt_version "v1"); "officer/director" means at least one reporting
owner of the filing is an officer or a director, so 10%-owner-only filers (funds) are excluded:

  insider_buy      one per filing: dollars of officer/director purchases in that filing
  insider_cluster  one per issuer-day on which a newly filing buyer brings the number of
                   distinct officer/director buyers in the trailing 30 days to >= 3; value = that
                   number
  insider_net      one per issuer-day with an officer/director purchase or sale filing:
                   (buy $ - sell $) / (buy $ + sell $) over the trailing 90 days, in -1..1

Trailing windows are measured on filing dates (what was public), both ends included.
"""
from __future__ import annotations

import csv
import gzip
import io
import os
import re
import shutil
import tempfile
import time as _time
import urllib.error
import urllib.request
import zipfile
from collections import Counter, defaultdict, namedtuple
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .client import DEFAULT_USER_AGENT, RateLimiter, _ssl_context

INDEX_URL = "https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets"
MODEL, PROMPT_VERSION = "sec-bulk", "v1"
KINDS = ("insider_buy", "insider_cluster", "insider_net")
AVAILABLE_AT = time(22, 0)             # EDGAR takes Form 4s until 22:00 ET
MAX_PRICE = 1_000_000.0                # per share; BRK.A trades in the high six figures
MAX_LINE_VALUE = 1_000_000_000.0       # one transaction line; above this it is a typo
CLUSTER_DAYS, CLUSTER_MIN, NET_DAYS = 30, 3, 90

_MONTHS = {m: i + 1 for i, m in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}

Trade = namedtuple("Trade", "code trans_date shares value n")     # one (code, day) of a filing
Signal = namedtuple("Signal", "item_id symbol kind ts value meta")


@dataclass(slots=True)
class Filing:
    accession: str
    filing_date: date
    form: str                          # "4" or "4/A"
    orig_date: date | None             # 4/A only: filing date of the form being amended
    issuer_cik: int
    symbol_raw: str                    # ISSUERTRADINGSYMBOL as reported
    issuer: str
    owner_ciks: tuple[int, ...]
    owners: str                        # names joined with "; "
    is_director: bool
    is_officer: bool
    is_ten_pct: bool
    title: str
    trades: list = field(default_factory=list)

    @property
    def is_od(self) -> bool:
        return self.is_director or self.is_officer

    @property
    def ten_pct_only(self) -> bool:
        """A 10% holder who is neither officer nor director: usually a fund."""
        return self.is_ten_pct and not self.is_od

    def dollars(self, code: str) -> float:
        return sum(t.value for t in self.trades if t.code == code)

    def shares(self, code: str) -> float:
        return sum(t.shares for t in self.trades if t.code == code)


# ---- small parsers ------------------------------------------------------------------------
def parse_quarter(s: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{4})\s*[qQ]([1-4])\s*", s)
    if not m:
        raise ValueError(f"quarter must look like 2013Q1, got {s!r}")
    return int(m.group(1)), int(m.group(2))


def quarter_range(start: tuple[int, int], end: tuple[int, int]) -> list[tuple[int, int]]:
    out, (y, q) = [], start
    while (y, q) <= end:
        out.append((y, q))
        y, q = (y, q + 1) if q < 4 else (y + 1, 1)
    return out


def quarter_start(yq: tuple[int, int]) -> date:
    return date(yq[0], 3 * yq[1] - 2, 1)


def parse_date(s: str) -> date | None:
    """'31-JAN-2013' -> date. Locale independent; None when empty or malformed."""
    p = s.strip().split("-")
    try:
        return date(int(p[2]), _MONTHS[p[1].upper()], int(p[0]))
    except (IndexError, KeyError, ValueError):
        return None


def relationship(s: str) -> tuple[bool, bool, bool]:
    """RPTOWNER_RELATIONSHIP -> (director, officer, ten percent owner). SEC joins the roles
    with commas but glues 'Other' on without one ('DirectorOther'), hence substring tests."""
    s = s.lower()
    return "director" in s, "officer" in s, "tenpercentowner" in s


def availability(filing_date: date) -> datetime:
    return datetime.combine(filing_date, AVAILABLE_AT)


_EXCHANGE = re.compile(r"^(NYSE\s*(AMERICAN|MKT|ARCA)?|NASDAQ(\s*G[SM])?|NASD|AMEX|OTC(BB|QB|QX)?|"
                       r"TSXV?|ASX|LSE)\s*[:/]\s*")
_SYMBOL = re.compile(r"[A-Z][A-Z0-9]{0,5}(\.[A-Z]{1,2})?")
_NONE = {"", "NONE", "N/A", "NA", "N.A.", "NOT APPLICABLE", "NULL", "NO SYMBOL", "-", "--"}


def norm_symbol(raw: str) -> str:
    """Issuer trading symbol as typed by the filer -> the price files' style (upper case,
    share classes with a dot: BRK.B). Returns "" when nothing usable is there.

    Handles '(SIRI)', 'NYSE: KRC', 'brk-b', 'BRK/B', 'WLY, WLYB' (first one), 'HBIA.PK'."""
    s = raw.strip().upper().strip("()[]\"'. ")
    if s in _NONE:
        return ""
    s = _EXCHANGE.sub("", s)
    s = re.split(r"\s*[,;]\s*|\s+AND\s+|\s+OR\s+", s)[0].strip()
    parts = s.split()
    if len(parts) > 1 and all(len(p) == 1 for p in parts):
        s = "".join(parts)                               # "N O G"
    elif len(parts) == 2 and len(parts[1]) == 1 and parts[1].isalpha():
        s = ".".join(parts)                              # "BRK B"
    elif parts:
        s = parts[0]                                     # "BIO BIO.B"
    m = re.fullmatch(r"([A-Z0-9]+)[/\-.]([A-Z0-9]+)", s)
    if m:
        head, tail = m.groups()
        if tail in ("OB", "PK"):                         # old OTC suffixes
            s = head
        elif len(tail) <= 2 and tail.isalpha():
            s = f"{head}.{tail}"                         # BRK/B, BRK-B, BRK.B
        else:
            s = head                                     # MOGA/MOGB, GTII/GTBIF
    return s if _SYMBOL.fullmatch(s) else ""


class SymbolMap:
    """Issuer -> the symbol its prices are filed under today.

    The CIK is preferred: it survives ticker changes (FB -> META), which the symbol typed on an
    old form does not. For a CIK with several current tickers (GOOGL/GOOG, BRK.A/BRK.B) the
    reported one wins if it is among them, otherwise the first listed. A CIK that SEC's current
    list does not know (delisted) falls back to the reported symbol, unless that symbol now
    belongs to a different company (a recycled ticker), in which case there is no mapping."""

    def __init__(self, ticker_map=None):
        self.by_cik: dict[int, list[str]] = defaultdict(list)
        self.owner: dict[str, int] = {}
        for c in (ticker_map.by_ticker.values() if ticker_map is not None else ()):
            sym = c.ticker.upper().replace("-", ".")
            self.by_cik[c.cik].append(sym)
            self.owner[sym] = c.cik

    def lookup(self, cik: int, raw: str) -> tuple[str, str]:
        """(symbol, how) with how in "cik", "reported", ""."""
        reported = norm_symbol(raw)
        current = self.by_cik.get(cik)
        if current:
            return (reported if reported in current else current[0]), "cik"
        if reported and self.owner.get(reported, cik) == cik:
            return reported, "reported"
        return "", ""

    def symbol(self, cik: int, raw: str) -> str:
        return self.lookup(cik, raw)[0]


# ---- the three tables -> filings ----------------------------------------------------------
def _table(lines):
    """Tab-separated lines with a header -> dicts. Rows with the wrong number of columns (a
    stray newline inside a free-text field) are skipped."""
    it = iter(lines)
    header = [h.strip() for h in next(it, "").rstrip("\r\n").split("\t")]
    for line in it:
        cells = line.rstrip("\r\n").split("\t")
        if len(cells) == len(header):
            yield dict(zip(header, cells))


def _float(s: str) -> float | None:
    try:
        return float(s)
    except ValueError:
        return None


def parse_tables(submission, reportingowner, nonderiv_trans) -> tuple[list[Filing], Counter]:
    """Join the three tables (each an iterable of text lines) into Form 4 / 4/A filings that
    hold at least one valid P or S line. Lines are summed per (code, transaction date).
    The Counter says what was read and why lines were dropped."""
    st = Counter()
    subs: dict[str, dict] = {}
    for r in _table(submission):
        st["submissions"] += 1
        if r["DOCUMENT_TYPE"].strip() in ("4", "4/A"):
            subs[r["ACCESSION_NUMBER"]] = r
    owners: dict[str, list[dict]] = defaultdict(list)
    for r in _table(reportingowner):
        if r["ACCESSION_NUMBER"] in subs:
            owners[r["ACCESSION_NUMBER"]].append(r)

    agg: dict[str, dict] = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0]))
    for r in _table(nonderiv_trans):
        st["trans_lines"] += 1
        code = r["TRANS_CODE"].strip().upper()
        if code not in ("P", "S"):
            continue
        sub = subs.get(r["ACCESSION_NUMBER"])
        if sub is None:
            st["not_form4"] += 1                        # Form 5 (late report) or no submission
            continue
        st[f"lines_{code}"] += 1
        shares, price = _float(r["TRANS_SHARES"]), _float(r["TRANS_PRICEPERSHARE"])
        filed, traded = parse_date(sub["FILING_DATE"]), parse_date(r["TRANS_DATE"])
        if filed is None:
            st["bad_filing_date"] += 1
        elif shares is None or price is None or shares <= 0 or price <= 0:
            st["bad_price_or_shares"] += 1
        elif price > MAX_PRICE or shares * price > MAX_LINE_VALUE:
            st["bad_absurd_value"] += 1
        elif r["TRANS_ACQUIRED_DISP_CD"].strip().upper() != ("A" if code == "P" else "D"):
            st["bad_acquired_disposed"] += 1            # a "purchase" that disposes of shares
        elif traded is not None and traded > filed:
            st["bad_trade_after_filing"] += 1
        else:
            a = agg[r["ACCESSION_NUMBER"]][(code, traded)]
            a[0] += shares
            a[1] += shares * price
            a[2] += 1

    out = []
    for acc, groups in agg.items():
        sub, own = subs[acc], owners.get(acc, [])
        if not own:
            st["no_reporting_owner"] += 1
            continue
        try:
            cik = int(sub["ISSUERCIK"])
        except ValueError:
            st["bad_issuer_cik"] += 1
            continue
        rel = [relationship(o["RPTOWNER_RELATIONSHIP"]) for o in own]
        ciks = sorted({int(o["RPTOWNERCIK"]) for o in own if o["RPTOWNERCIK"].strip().isdigit()})
        f = Filing(
            accession=acc, filing_date=parse_date(sub["FILING_DATE"]),
            form=sub["DOCUMENT_TYPE"].strip(), orig_date=parse_date(sub.get("DATE_OF_ORIG_SUB", "")),
            issuer_cik=cik, symbol_raw=sub["ISSUERTRADINGSYMBOL"].strip(),
            issuer=sub["ISSUERNAME"].strip(), owner_ciks=tuple(ciks),
            owners="; ".join(o["RPTOWNERNAME"].strip() for o in own)[:200],
            is_director=any(r[0] for r in rel), is_officer=any(r[1] for r in rel),
            is_ten_pct=any(r[2] for r in rel),
            title=next((o["RPTOWNER_TITLE"].strip() for o in own if o["RPTOWNER_TITLE"].strip()), "")[:80],
            trades=[Trade(code, d, v[0], v[1], v[2])
                    for (code, d), v in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or date.min))])
        out.append(f)
    out.sort(key=lambda f: (f.filing_date, f.accession))
    st["filings"] = len(out)
    return out, st


def parse_zip(path) -> tuple[list[Filing], Counter]:
    """Stream the three tables straight out of the zip; nothing is extracted to disk."""
    with zipfile.ZipFile(path) as z:
        names = {Path(n).name.upper(): n for n in z.namelist()}

        def text(table):
            return io.TextIOWrapper(z.open(names[f"{table}.TSV"]), encoding="utf-8", errors="replace", newline="\n")

        with text("SUBMISSION") as s, text("REPORTINGOWNER") as o, text("NONDERIV_TRANS") as t:
            return parse_tables(s, o, t)


# ---- compact store: one gzipped CSV per quarter -------------------------------------------
FIELDS = ["accession", "filing_date", "form", "orig_date", "issuer_cik", "symbol_raw", "issuer",
          "owner_ciks", "owners", "is_director", "is_officer", "is_ten_pct", "title",
          "code", "trans_date", "shares", "value", "n"]


def _iso(d: date | None) -> str:
    return d.isoformat() if d else ""


def write_filings(path, filings: list[Filing]) -> None:
    """One row per (filing, code, transaction date). Written to a temp file, then renamed."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        with gzip.open(tmp, "wt", encoding="utf-8", newline="", compresslevel=9) as fh:
            w = csv.writer(fh)
            w.writerow(FIELDS)
            for f in filings:
                head = [f.accession, _iso(f.filing_date), f.form, _iso(f.orig_date), f.issuer_cik,
                        f.symbol_raw, f.issuer, ";".join(map(str, f.owner_ciks)), f.owners,
                        int(f.is_director), int(f.is_officer), int(f.is_ten_pct), f.title]
                for t in f.trades:
                    w.writerow(head + [t.code, _iso(t.trans_date), f"{t.shares:.10g}", f"{t.value:.12g}", t.n])
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_filings(path) -> list[Filing]:
    d = lambda s: date.fromisoformat(s) if s else None
    out: dict[str, Filing] = {}
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            f = out.get(r["accession"])
            if f is None:
                f = out[r["accession"]] = Filing(
                    r["accession"], d(r["filing_date"]), r["form"], d(r["orig_date"]),
                    int(r["issuer_cik"]), r["symbol_raw"], r["issuer"],
                    tuple(int(c) for c in r["owner_ciks"].split(";") if c), r["owners"],
                    r["is_director"] == "1", r["is_officer"] == "1", r["is_ten_pct"] == "1", r["title"])
            f.trades.append(Trade(r["code"], d(r["trans_date"]), float(r["shares"]), float(r["value"]), int(r["n"])))
    return list(out.values())


def quarter_file(keep_dir, yq: tuple[int, int]) -> Path:
    return Path(keep_dir) / f"{yq[0]}q{yq[1]}.csv.gz"


def kept_quarters(keep_dir) -> list[tuple[int, int]]:
    out = []
    for p in Path(keep_dir).glob("*.csv.gz"):
        m = re.fullmatch(r"(\d{4})q([1-4])\.csv\.gz", p.name)
        if m:
            out.append((int(m.group(1)), int(m.group(2))))
    return sorted(out)


# ---- network ------------------------------------------------------------------------------
class Fetcher:
    """Rate-limited (default 4 requests/second, under SEC's limit) streaming downloads."""

    def __init__(self, user_agent: str = DEFAULT_USER_AGENT, max_rps: float = 4.0, retries: int = 4,
                 timeout: float = 120.0):
        self.user_agent, self.retries, self.timeout = user_agent, retries, timeout
        self.limiter = RateLimiter(max_rps)
        self.requests = 0

    def download(self, url: str, dest) -> int:
        """Stream `url` into the file `dest`; returns bytes written. Retries 429/5xx."""
        for attempt in range(self.retries + 1):
            self.limiter.acquire()
            self.requests += 1
            req = urllib.request.Request(url, headers={"User-Agent": self.user_agent, "Accept": "*/*"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=_ssl_context()) as r, \
                        open(dest, "wb") as out:
                    shutil.copyfileobj(r, out, 1 << 20)
                    return out.tell()
            except urllib.error.HTTPError as e:
                if e.code not in (429, 500, 502, 503, 504) or attempt == self.retries:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == self.retries:
                    raise
            _time.sleep(2.0 * 2 ** attempt)
        raise RuntimeError("unreachable")

    def text(self, url: str) -> str:
        fd, tmp = tempfile.mkstemp(suffix=".html")
        os.close(fd)
        try:
            self.download(url, tmp)
            return Path(tmp).read_text(encoding="utf-8", errors="replace")
        finally:
            Path(tmp).unlink(missing_ok=True)


def dataset_urls(index_html: str) -> dict[tuple[int, int], str]:
    """Quarter -> zip URL, from the links on SEC's data-set page (the directory the zips sit in
    has changed over time, so the links are read rather than guessed)."""
    out = {}
    for href, y, q in re.findall(r'href="([^"]*?/(\d{4})q([1-4])_form345\.zip)"', index_html, re.I):
        out[(int(y), int(q))] = href if href.startswith("http") else "https://www.sec.gov" + href
    return out


def free_mb(path) -> float:
    p = Path(path)
    while not p.exists():
        p = p.parent
    return shutil.disk_usage(p).free / 1e6


def fetch_quarter(fetcher: Fetcher, url: str, keep_dir, yq: tuple[int, int],
                  min_free_mb: float = 600.0) -> tuple[list[Filing], Counter]:
    """Download one quarter's zip to a temp file, parse it, write the compact CSV, delete the zip."""
    keep_dir = Path(keep_dir)
    keep_dir.mkdir(parents=True, exist_ok=True)
    if free_mb(keep_dir) < min_free_mb:
        raise RuntimeError(f"only {free_mb(keep_dir):.0f} MB free (< {min_free_mb:.0f}); stopping before {yq[0]}Q{yq[1]}")
    fd, tmp = tempfile.mkstemp(prefix=f"form345-{yq[0]}q{yq[1]}-", suffix=".zip", dir=keep_dir)
    os.close(fd)
    try:
        size = fetcher.download(url, tmp)
        filings, st = parse_zip(tmp)
        st["zip_bytes"] = size
    finally:
        Path(tmp).unlink(missing_ok=True)
    write_filings(quarter_file(keep_dir, yq), filings)
    return filings, st


# ---- amendments ---------------------------------------------------------------------------
def drop_restatements(filings: list[Filing], data_start: date | None = None) -> tuple[list[Filing], Counter]:
    """Originals win. A Form 4/A usually repeats the form it amends, so one of its (code, day)
    groups is dropped when

      * an earlier filing by one of the same owners in the same issuer already reported that
        code on that transaction date, or
      * the owner filed an original Form 4 with that code on DATE_OF_ORIG_SUB (the amendment
        corrects a date, price or count: the original's figures stand), or
      * DATE_OF_ORIG_SUB is before `data_start`, so the original cannot be seen.

    What is left of an amendment is information that was first public when the amendment was
    filed (a purchase the original left out), and it keeps the amendment's filing date. Nothing
    is ever moved back to the original's date."""
    st = Counter()
    seen_trade: set[tuple] = set()          # (issuer, owner, code, transaction date)
    seen_filed: set[tuple] = set()          # (issuer, owner, code, filing date) of originals
    out = []
    for f in sorted(filings, key=lambda f: (f.filing_date, f.form != "4", f.accession)):
        keep = f
        if f.form != "4":
            st["amendments"] += 1
            trades = []
            for t in f.trades:
                dup = any((f.issuer_cik, o, t.code, t.trans_date) in seen_trade for o in f.owner_ciks)
                if not dup and f.orig_date is not None:
                    dup = (any((f.issuer_cik, o, t.code, f.orig_date) in seen_filed for o in f.owner_ciks)
                           or (data_start is not None and f.orig_date < data_start))
                if not dup:
                    trades.append(t)
            if len(trades) < len(f.trades):
                st["amendment_groups_dropped"] += len(f.trades) - len(trades)
            if not trades:
                st["amendments_dropped"] += 1
                continue
            st["amendments_kept"] += 1
            keep = Filing(f.accession, f.filing_date, f.form, f.orig_date, f.issuer_cik, f.symbol_raw,
                          f.issuer, f.owner_ciks, f.owners, f.is_director, f.is_officer, f.is_ten_pct,
                          f.title, trades)
        for t in keep.trades:
            for o in keep.owner_ciks:
                seen_trade.add((keep.issuer_cik, o, t.code, t.trans_date))
                if keep.form == "4":
                    seen_filed.add((keep.issuer_cik, o, t.code, keep.filing_date))
        out.append(keep)
    return out, st


# ---- signals ------------------------------------------------------------------------------
def distinct_buyers(owner_sets) -> int:
    """Number of distinct people behind a list of filings. Each filing lists its reporting
    owners; filings that share an owner are the same buyer (a director and his trust filing
    jointly, then alone, is one person)."""
    groups: list[set] = []
    for s in owner_sets:
        s = set(s)
        rest = []
        for g in groups:
            if g & s:
                s |= g
            else:
                rest.append(g)
        groups = rest + [s]
    return len(groups)


def build_signals(filings: list[Filing], symbols: SymbolMap | None = None, emit_from: date | None = None,
                  data_start: date | None = None) -> tuple[list[Signal], Counter]:
    """Filings (any order, any number of quarters) -> signals, each stamped filing date 22:00.

    `emit_from` drops signals filed before that date; the earlier filings still feed the
    trailing windows (warm-up). `data_start` is passed to drop_restatements()."""
    symbols = symbols or SymbolMap()
    filings, st = drop_restatements(filings, data_start)
    out: list[Signal] = []
    by_issuer: dict[int, list[Filing]] = defaultdict(list)
    for f in filings:
        st["filings_10pct_only" if f.ten_pct_only else "filings_officer_director" if f.is_od
           else "filings_other_only"] += 1
        if f.ten_pct_only and f.dollars("P") > 0:
            st["buy_filings_10pct_only"] += 1
        if f.is_od:
            by_issuer[f.issuer_cik].append(f)

    def emit(f_or_day, cik, raw, item_id, kind, value, meta):
        if emit_from is not None and f_or_day < emit_from:
            return
        sym, how = symbols.lookup(cik, raw)
        st[f"{kind}_mapped_by_{how}" if sym else f"{kind}_unmapped"] += 1
        if sym:
            out.append(Signal(item_id, sym, kind, availability(f_or_day), value, meta))

    for cik, fs in by_issuer.items():
        fs.sort(key=lambda f: (f.filing_date, f.accession))
        buys = [(f, f.dollars("P")) for f in fs]
        buys = [(f, v) for f, v in buys if v > 0]
        # insider_buy: one per filing
        for f, v in buys:
            sh = f.shares("P")
            days = [t.trans_date for t in f.trades if t.code == "P" and t.trans_date]
            emit(f.filing_date, cik, f.symbol_raw, f"f345:{f.accession}", "insider_buy", v, {
                "accession": f.accession, "form": f.form, "filing_date": f.filing_date.isoformat(),
                "issuer_cik": cik, "owner": f.owners, "title": f.title, "is_officer": f.is_officer,
                "is_director": f.is_director, "is_ten_pct": f.is_ten_pct, "shares": sh,
                "price": round(v / sh, 4), "n_trades": sum(t.n for t in f.trades if t.code == "P"),
                "first_trade": _iso(min(days, default=None)), "last_trade": _iso(max(days, default=None))})
        # insider_cluster: per day, distinct buyers over the trailing 30 days
        lo = 0
        for i, (f, _) in enumerate(buys):
            day = f.filing_date
            if i + 1 < len(buys) and buys[i + 1][0].filing_date == day:
                continue                                 # handle each day once, at its last filing
            while buys[lo][0].filing_date < day - timedelta(days=CLUSTER_DAYS):
                lo += 1
            window = buys[lo:i + 1]
            before = set().union(*(set(g.owner_ciks) for g, _ in window if g.filing_date < day))
            today = [g for g, _ in window if g.filing_date == day]
            n = distinct_buyers(g.owner_ciks for g, _ in window)
            if n >= CLUSTER_MIN and any(not (set(g.owner_ciks) & before) for g in today):
                emit(day, cik, f.symbol_raw, f"f345c:{cik}:{day:%Y%m%d}", "insider_cluster", float(n), {
                    "n_buyers": n, "total_dollars": round(sum(v for _, v in window), 2),
                    "n_filings": len(window), "window_days": CLUSTER_DAYS,
                    "window_start": (day - timedelta(days=CLUSTER_DAYS)).isoformat(),
                    "issuer_cik": cik, "accessions": [g.accession for g in today][:10]})
        # insider_net: per day, trailing-90-day net purchase ratio
        flows = [(f, f.dollars("P"), f.dollars("S")) for f in fs]
        flows = [x for x in flows if x[1] + x[2] > 0]
        lo, buy, sell = 0, 0.0, 0.0
        for i, (f, p, s) in enumerate(flows):
            day = f.filing_date
            buy, sell = buy + p, sell + s
            if i + 1 < len(flows) and flows[i + 1][0].filing_date == day:
                continue
            while flows[lo][0].filing_date < day - timedelta(days=NET_DAYS):
                buy, sell, lo = buy - flows[lo][1], sell - flows[lo][2], lo + 1
            b, s_ = max(buy, 0.0), max(sell, 0.0)        # float dust after subtracting
            if b + s_ > 0:
                emit(day, cik, f.symbol_raw, f"f345n:{cik}:{day:%Y%m%d}", "insider_net",
                     max(-1.0, min(1.0, (b - s_) / (b + s_))),
                     {"buy": round(b, 2), "sell": round(s_, 2), "n_filings": i + 1 - lo, "issuer_cik": cik})
    out.sort(key=lambda s: (s.ts, s.kind, s.item_id))
    return out, st


def write_signals(store, signals) -> int:
    for s in signals:
        store.add_signal(s.item_id, s.symbol, s.kind, s.ts, s.value, s.meta,
                         model=MODEL, prompt_version=PROMPT_VERSION, commit=False)
    store.commit()
    return len(signals)


__all__ = ["Filing", "Trade", "Signal", "SymbolMap", "Fetcher", "parse_quarter", "quarter_range",
           "quarter_start", "parse_date", "relationship", "availability", "norm_symbol",
           "parse_tables", "parse_zip", "write_filings", "read_filings", "quarter_file",
           "kept_quarters", "dataset_urls", "fetch_quarter", "free_mb", "drop_restatements",
           "distinct_buyers", "build_signals", "write_signals", "INDEX_URL", "MODEL",
           "PROMPT_VERSION", "KINDS"]
