"""Year-over-year change in 10-K text ("Lazy Prices", Cohen, Malloy & Nguyen, JF 2020).

Claim under test: companies whose annual report reads like last year's outperform companies
that rewrote it, mostly through the Risk Factors and MD&A sections.

Pipeline for one company (10-Ks oldest first, nothing but numbers is kept):
  fetch primary document (never cached)  ->  html_to_text  ->  extract_sections (1A, 7)
  features(text)                         ->  word counts + hashed 5-word shingles
  compare with the previous 10-K         ->  cosine (term frequency), Jaccard (shingles)
  write_rows                             ->  table `textchange_filings` + signals
                                             lazy_sim / lazy_sim_rf / lazy_sim_mda

The 10-K documents are 1-30 MB each, so they are streamed and dropped: a company's previous
filing lives in memory as features only until the next one has been compared with it. The
progress table makes the run resumable per filing; on a resume the predecessor of the first
unscored filing is fetched again to rebuild its features.

Times: `accepted` from `client.filings` is already naive America/New_York (EDGAR's JSON is
UTC, `to_et` converts). Signal ts = acceptance + latency, like every other EDGAR signal.
"""
from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html.parser import HTMLParser

from .client import EdgarClient, EdgarError, EdgarNotFound, archive_url, filings

KINDS = {"doc": "lazy_sim", "rf": "lazy_sim_rf", "mda": "lazy_sim_mda"}
MODEL, PROMPT_VERSION = "edgar", "v1"
MIN_SECTION_WORDS = 200        # shorter: "not required for smaller reporting companies", a TOC line
MIN_DOC_WORDS = 1000           # shorter: a wrapper that incorporates the annual report by reference
MIN_GAP_DAYS, MAX_GAP_DAYS = 240, 490       # "the 10-K roughly a year earlier", by filing date
SHINGLE = 5

PROGRESS_SCHEMA = """
CREATE TABLE IF NOT EXISTS textchange_filings (
  accession TEXT PRIMARY KEY, cik INTEGER, symbols TEXT, filed TEXT, accepted TEXT,
  report_date TEXT, prev_accession TEXT, status TEXT, doc_bytes INTEGER,
  doc_words INTEGER, rf_status TEXT, rf_words INTEGER, mda_status TEXT, mda_words INTEGER,
  cos_doc REAL, jac_doc REAL, cos_rf REAL, jac_rf REAL, cos_mda REAL, jac_mda REAL,
  dlen_doc REAL, dlen_rf REAL, dlen_mda REAL, scored_at TEXT);
CREATE INDEX IF NOT EXISTS textchange_cik ON textchange_filings (cik, filed);
"""
_COLS = ("accession", "cik", "symbols", "filed", "accepted", "report_date", "prev_accession",
         "status", "doc_bytes", "doc_words", "rf_status", "rf_words", "mda_status", "mda_words",
         "cos_doc", "jac_doc", "cos_rf", "jac_rf", "cos_mda", "jac_mda",
         "dlen_doc", "dlen_rf", "dlen_mda", "scored_at")
# A filing with one of these statuses is finished; anything else ("error:...") is retried.
FINAL = ("scored", "base", "no_prev", "empty", "not_found", "no_document")


# ---- HTML -> text -------------------------------------------------------------------------
_IX_HEADER = re.compile(r"<ix:header\b.*?</ix:header\s*>", re.S | re.I)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_ATTRS = re.compile(r"<([a-zA-Z][\w:.-]*)\s[^<>]*?(/?)>")       # <td style="..."> -> <td>
_WS = re.compile(r"[ \t\r\n\f\v]+")
_SPACES = re.compile(r"[ \t  -​ 　]+")
_LETTER = re.compile(r"[A-Za-z]")
_DIGIT = re.compile(r"\d")
_WORD = re.compile(r"[a-z]+")
_ANYTAG = re.compile(r"<[^<>]{0,200}>")

_SKIP = {"script", "style", "head", "title", "ix:header"}
_BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "center",
          "blockquote", "section", "article", "dt", "dd", "caption", "page"}


class _Table:
    __slots__ = ("parent", "stray", "rows", "row", "cell")

    def __init__(self, parent):
        self.parent, self.stray, self.rows, self.row, self.cell = parent, [], [], None, None


def _is_numeric_table(cells: list[str]) -> bool:
    """A data table (financial statements, the table of contents with its page numbers): many
    cells are numbers and the rest are short labels. Layout tables that hold prose are not."""
    numeric = words = texts = 0
    for c in cells:
        if _LETTER.search(c):
            texts += 1
            words += c.count(" ") + 1
        elif _DIGIT.search(c):
            numeric += 1
    n = numeric + texts
    return numeric >= 4 and numeric >= 0.2 * n and words <= 12 * max(texts, 1)


class _ToText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.buf = self.out
        self.tables: list[_Table] = []
        self.skip = self.pre = 0

    # -- table bookkeeping (tolerates missing </td>, </tr>, </table>) --
    def _end_cell(self, t: _Table) -> None:
        if t.cell is not None:
            text = "".join(t.cell).strip()
            if text:
                if t.row is None:
                    t.row = []
                t.row.append(text)
            t.cell = None
        self.buf = t.stray

    def _end_row(self, t: _Table) -> None:
        self._end_cell(t)
        if t.row:
            t.rows.append(t.row)
        t.row = None

    def _end_table(self) -> None:
        t = self.tables.pop()
        self._end_row(t)
        stray = "".join(t.stray).strip()
        self.buf = t.parent
        cells = [_SPACES.sub(" ", c) for row in t.rows for c in row]
        if not _is_numeric_table(cells):
            lines = [" ".join(row) for row in t.rows]
            self.buf.append("\n" + "\n".join(lines) + "\n")
        if stray:
            self.buf.append("\n" + stray + "\n")

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.skip = 0                         # an unclosed <head> must not swallow the document
        if tag in _SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if tag == "table":
            t = _Table(self.buf)
            self.tables.append(t)
            self.buf = t.stray
        elif tag in ("td", "th"):
            if self.tables:
                t = self.tables[-1]
                self._end_cell(t)
                t.cell = []
                self.buf = t.cell
        elif tag == "tr":
            if self.tables:
                self._end_row(self.tables[-1])
                self.tables[-1].row = []
        elif tag == "pre":
            self.pre += 1
            self.buf.append("\n")
        elif tag in _BLOCK:
            self.buf.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOCK and not self.skip:
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "table":
            if self.tables:
                self._end_table()
        elif tag in ("td", "th"):
            if self.tables:
                self._end_cell(self.tables[-1])
        elif tag == "tr":
            if self.tables:
                self._end_row(self.tables[-1])
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self.buf.append("\n")
        elif tag in _BLOCK:
            self.buf.append("\n")

    def handle_data(self, data):
        if self.skip:
            return
        self.buf.append(data if self.pre else _WS.sub(" ", data))

    def text(self) -> str:
        while self.tables:
            self._end_table()
        return "".join(self.out)


def _clean_lines(text: str) -> str:
    lines = (_SPACES.sub(" ", ln).strip() for ln in text.split("\n"))
    return "\n".join(ln for ln in lines if ln)


def html_to_text(doc: str) -> str:
    """Filing HTML (or an old plain-text filing) -> text, one line per block element or table
    row. Tables that are mostly numbers (financial statements, the table of contents) are
    dropped; tables used for layout keep their text. Source line breaks are not line breaks
    except inside <pre>."""
    head = doc[:20000].lower()
    if not any(t in head for t in ("<html", "<body", "<div", "<p>", "<p ", "<table", "<font")):
        return _clean_lines(_ANYTAG.sub(" ", doc))             # plain text: keep its own lines
    doc = _COMMENT.sub("", _IX_HEADER.sub("", doc))
    doc = _ATTRS.sub(r"<\1\2>", doc)                          # attributes are most of the bytes
    p = _ToText()
    p.feed(doc)
    p.close()
    return _clean_lines(p.text())


# ---- sections -----------------------------------------------------------------------------
# A heading is "Item 1A" at the start of a line. Mentions inside a sentence don't count.
_ITEM = re.compile(r"^(?:part [ivx]+[ .,:\-–—]*)?items? ?(\d{1,2}) ?\(?([abc])?\)?(?![a-z0-9])",
                   re.I | re.M)
SECTION_ITEMS = {"rf": "1a", "mda": "7"}
_TITLE_START = {
    "rf": re.compile(r"^risk factors\.?$", re.I | re.M),
    "mda": re.compile(r"^management[’'`]?s discussion and analysis(?: of (?:the )?(?:consolidated )?"
                      r"(?:financial condition and results of operations|"
                      r"results of operations and financial condition))?\.?$", re.I | re.M),
}
_TITLE_END = {
    "rf": re.compile(r"^(?:unresolved staff comments|properties|legal proceedings|cybersecurity)\.?$",
                     re.I | re.M),
    "mda": re.compile(r"^(?:quantitative and qualitative disclosures? about market risk|"
                      r"financial statements and supplementary data|"
                      r"report of independent registered public accounting firm)\.?$", re.I | re.M),
}


def word_count(text: str) -> int:
    return len(_WORD.findall(text.lower()))


def _headings(text: str) -> list[tuple[int, str]]:
    return [(m.start(), m.group(1) + (m.group(2) or "").lower()) for m in _ITEM.finditer(text)]


def extract_section(text: str, which: str) -> tuple[str, str]:
    """(section text, status) for which = "rf" (Item 1A) or "mda" (Item 7).

    Every line that starts with the item number is a candidate start; its section runs to the
    next heading of a different item. The table of contents, page headers and cross-references
    are candidates too, each followed by a few words, so the candidate followed by the most
    text is the section. Status: "ok"; "title" (no numbered heading worked, found by its title
    on a line of its own); "short" (a heading exists but under MIN_SECTION_WORDS words follow:
    not required, or incorporated by reference); "missing"."""
    item = SECTION_ITEMS[which]
    heads = _headings(text)
    best, found = "", False
    for i, (pos, ident) in enumerate(heads):
        if ident != item:
            continue
        found = True
        end = next((p for p, other in heads[i + 1:] if other != item), len(text))
        if end - pos > len(best):
            best = text[pos:end]
    if word_count(best) >= MIN_SECTION_WORDS:
        return best, "ok"
    # fallback: filers that drop the "Item N" labels (GE, JPM style) still print the title
    ends = sorted([p for p, _ in heads] + [m.start() for m in _TITLE_END[which].finditer(text)])
    alt = ""
    for m in _TITLE_START[which].finditer(text):
        found = True
        end = next((p for p in ends if p > m.start()), len(text))
        if end - m.start() > len(alt):
            alt = text[m.start():end]
    if word_count(alt) >= MIN_SECTION_WORDS:
        return alt, "title"
    return (best if len(best) >= len(alt) else alt, "short") if found else ("", "missing")


def extract_sections(text: str) -> dict[str, tuple[str, str]]:
    return {k: extract_section(text, k) for k in SECTION_ITEMS}


# ---- similarity ---------------------------------------------------------------------------
@dataclass
class Features:
    """What is kept of a text: word counts and the set of hashed 5-word shingles."""
    n_words: int
    tf: Counter
    shingles: frozenset


def words(text: str) -> list[str]:
    """Lowercase runs of letters; digits and punctuation separate words and are dropped."""
    return _WORD.findall(text.lower())


def features(text: str) -> Features:
    w = words(text)
    sh = frozenset(map(hash, zip(*(w[i:] for i in range(SHINGLE))))) if len(w) >= SHINGLE else frozenset()
    return Features(len(w), Counter(w), sh)


def cosine(a: Counter, b: Counter) -> float | None:
    """Cosine similarity of term-frequency vectors (the paper's main measure); None if either is empty."""
    if not a or not b:
        return None
    if len(b) < len(a):
        a, b = b, a
    dot = sum(n * b[w] for w, n in a.items() if w in b)
    na, nb = sum(n * n for n in a.values()), sum(n * n for n in b.values())
    return min(1.0, dot / math.sqrt(na * nb))


def jaccard(a: frozenset, b: frozenset) -> float | None:
    """|A & B| / |A | B| on word 5-gram shingles; None if either is empty."""
    if not a or not b:
        return None
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


def similarity(cur: Features, prev: Features) -> tuple[float | None, float | None, float | None]:
    """(cosine, jaccard, relative change in length) of cur against prev."""
    dlen = (cur.n_words - prev.n_words) / prev.n_words if prev.n_words else None
    return cosine(cur.tf, prev.tf), jaccard(cur.shingles, prev.shingles), dlen


# ---- one filing, one company --------------------------------------------------------------
class NoCacheClient(EdgarClient):
    """EdgarClient (User-Agent, rate limit, retries) that neither reads nor writes the disk
    cache: 10-K documents are far too large to keep."""

    def __init__(self, **kw):
        super().__init__(cache_dir="/nonexistent-mtc-no-cache", **kw)

    def _read_cache(self, url, max_age):
        return None

    def _write_cache(self, url, body):
        return None


@dataclass
class Parsed:
    accession: str
    status: str                # "ok", "empty", "not_found", "no_document", "error:<what>"
    doc_bytes: int = 0
    doc: Features | None = None
    rf: Features | None = None
    mda: Features | None = None
    rf_status: str = "missing"
    mda_status: str = "missing"


def parse_document(accession: str, body: bytes) -> Parsed:
    text = html_to_text(body.decode("utf-8", errors="replace"))
    doc = features(text)
    out = Parsed(accession, "ok" if doc.n_words >= MIN_DOC_WORDS else "empty", len(body), doc)
    for key, (section, status) in extract_sections(text).items():
        setattr(out, f"{key}_status", status)
        setattr(out, key, features(section))
    return out


def fetch_parse(client: EdgarClient, cik: int, f: dict) -> Parsed:
    if not f.get("primary_doc"):
        return Parsed(f["accession"], "no_document")
    try:
        body = client.get(archive_url(cik, f["accession"], f["primary_doc"]))
    except EdgarNotFound:
        return Parsed(f["accession"], "not_found")
    except EdgarError as e:
        return Parsed(f["accession"], f"error:http{e.status}")
    try:
        return parse_document(f["accession"], body)
    except Exception as e:                       # one unparseable document must not stop the company
        return Parsed(f["accession"], f"error:parse:{type(e).__name__}", len(body))


def annual_reports(all_filings: list[dict], start: date | None = None) -> list[dict]:
    """The 10-Ks (not 10-K/A, not 10-KT) filed on or after `start`, oldest first."""
    lo = start.isoformat() if start else ""
    out = [f for f in all_filings if f["form"] == "10-K" and (f["filing_date"] or "") >= lo]
    out.sort(key=lambda f: (f["filing_date"] or "", f["accepted"] or datetime.min, f["accession"]))
    return out


def accepted_time(f: dict) -> datetime:
    """Acceptance time, naive ET. Without one: 17:30 on the filing date (after the close)."""
    if f.get("accepted"):
        return f["accepted"]
    return datetime.fromisoformat(f["filing_date"]) + timedelta(hours=17, minutes=30)


def _gap_ok(cur: dict, prev: dict) -> bool:
    try:
        gap = (date.fromisoformat(cur["filing_date"]) - date.fromisoformat(prev["filing_date"])).days
    except (TypeError, ValueError):
        return False
    return MIN_GAP_DAYS <= gap <= MAX_GAP_DAYS


def score_company(client: EdgarClient, cik: int, reports: list[dict], done=frozenset()) -> list[dict]:
    """One row per 10-K in `reports` (oldest first) that is not in `done`.

    Each filing is compared with the 10-K just before it, if that one was filed 240-490 days
    earlier (status "scored"); the first one is "base", one after a gap is "no_prev". The
    previous filing's features are reused when it was parsed in this call and fetched again
    otherwise (a resumed run)."""
    rows: list[dict] = []
    last: Parsed | None = None
    for i, f in enumerate(reports):
        if f["accession"] in done:
            continue
        prev_f = reports[i - 1] if i and _gap_ok(f, reports[i - 1]) else None
        cur = fetch_parse(client, cik, f)
        row = {c: None for c in _COLS}
        row.update(accession=f["accession"], cik=int(cik), filed=f["filing_date"],
                   accepted=accepted_time(f).isoformat(sep=" "), report_date=f.get("report_date") or "",
                   status=cur.status, doc_bytes=cur.doc_bytes)
        if cur.doc is not None:
            row.update(doc_words=cur.doc.n_words, rf_status=cur.rf_status, rf_words=cur.rf.n_words,
                       mda_status=cur.mda_status, mda_words=cur.mda.n_words)
        if cur.status == "ok":
            if prev_f is None:
                row["status"] = "no_prev" if i else "base"
            else:
                row["prev_accession"] = prev_f["accession"]
                prev = last if last is not None and last.accession == prev_f["accession"] \
                    else fetch_parse(client, cik, prev_f)
                if prev.status.startswith("error"):
                    row["status"] = "error:prev"                 # retried on the next run
                elif prev.status != "ok":
                    row["status"] = "no_prev"
                else:
                    row["status"] = "scored"
                    row["cos_doc"], row["jac_doc"], row["dlen_doc"] = similarity(cur.doc, prev.doc)
                    for k in ("rf", "mda"):
                        good = ("ok", "title")
                        if getattr(cur, f"{k}_status") in good and getattr(prev, f"{k}_status") in good:
                            (row[f"cos_{k}"], row[f"jac_{k}"],
                             row[f"dlen_{k}"]) = similarity(getattr(cur, k), getattr(prev, k))
        last = cur
        rows.append(row)
    return rows


# ---- store --------------------------------------------------------------------------------
def open_progress(db: sqlite3.Connection) -> None:
    db.executescript(PROGRESS_SCHEMA)


def done_accessions(db: sqlite3.Connection) -> set[str]:
    q = f"SELECT accession FROM textchange_filings WHERE status IN ({','.join('?' * len(FINAL))})"
    return {r[0] for r in db.execute(q, FINAL)}


def write_rows(store, rows: list[dict], symbols: list[str], latency_minutes: float = 5) -> int:
    """Record every row in `textchange_filings` and write the signals of the scored ones for
    each of the company's symbols. Returns the number of signals written."""
    now = datetime.now().isoformat(sep=" ", timespec="seconds")
    n = 0
    for r in rows:
        r = dict(r, symbols=",".join(symbols), scored_at=now)
        store.db.execute(f"INSERT OR REPLACE INTO textchange_filings VALUES ({','.join('?' * len(_COLS))})",
                         [r[c] for c in _COLS])
        if r["status"] != "scored":
            continue
        ts = datetime.fromisoformat(r["accepted"]) + timedelta(minutes=latency_minutes)
        for key, kind in KINDS.items():
            if r[f"cos_{key}"] is None:
                continue
            words_key = "doc_words" if key == "doc" else f"{key}_words"
            meta = {"accession": r["accession"], "prev_accession": r["prev_accession"],
                    "jaccard": r[f"jac_{key}"], "words": r[words_key], "dlen": r[f"dlen_{key}"],
                    "filed": r["filed"], "report_date": r["report_date"]}
            if key != "doc":
                meta["section_status"] = r[f"{key}_status"]
            for sym in symbols:
                store.add_signal(f"{kind}:{r['cik']}:{r['accession']}", sym, kind, ts, r[f"cos_{key}"],
                                 meta, model=MODEL, prompt_version=PROMPT_VERSION, commit=False)
                n += 1
    store.commit()
    return n


def company_reports(lists_client: EdgarClient, cik: int, start: date | None) -> list[dict]:
    """A company's 10-Ks from its (cached) submissions list."""
    return annual_reports(filings(lists_client, cik, start, None), start)


__all__ = ["KINDS", "Features", "NoCacheClient", "Parsed", "html_to_text", "extract_section",
           "extract_sections", "words", "features", "cosine", "jaccard", "similarity",
           "parse_document", "fetch_parse", "annual_reports", "accepted_time", "score_company",
           "open_progress", "done_accessions", "write_rows", "company_reports"]
