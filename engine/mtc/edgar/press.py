"""Diluted GAAP EPS straight from an 8-K earnings press release (Exhibit 99.1).

The backtest reads EPS from XBRL in the 10-Q, which is filed days or weeks after the press
release. Live trading has to read the number from the release itself, minutes after the 8-K is
accepted. This module does that and nothing else:

  find_exhibit(client, cik, accession)      -> (url, type) of the EX-99.1 press release
  html_to_text(html)                        -> text; one table row per line, cells joined " | "
  extract_eps_regex(text, prior_year_eps)   -> [Candidate]   rules only, no model
  extract_eps_llm(text, llm)                -> LLMAnswer | None   quote-verified, never trusted blind
  extract_eps(text, llm=None, ...)          -> Extraction    the decision: a value or nothing
  build_sample / evaluate                   -> the ground-truth harness (`mtc edgar-press-eval`)

Rules of the decision (extract_eps):
  * regex first. A table row and a sentence that agree = "high". One clean source = "medium".
    Anything conflicting = "low", which is NOT an answer on its own.
  * the model is asked only when the regex is not "high". Its answer counts only if the quote it
    returns is really in the text and really contains the number. Agreement with the regex =
    "high"; disagreement = no value (logged). Model alone with a verified quote = "medium".
  * never guess: `Extraction.value` is None unless confidence is at least `min_confidence`.

Standard library only. See docs/EDGAR.md ("Live EPS from the press release").
"""
from __future__ import annotations

import hashlib
import logging
import random
import re
import shutil
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser

from .client import (EdgarCacheMiss, EdgarClient, EdgarError, EdgarNotFound, archive_url,
                     filings as fetch_filings)
from .earnings import NICE_RATIOS, _lag4, match_announcements, quarterly_eps, split_factor

log = logging.getLogger("mtc.edgar.press")

CONF_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3}
EPS_TOL = 0.005                # "same number" tolerance, dollars per share
MAX_EXHIBIT_BYTES = 6_000_000  # skip absurdly large exhibits (embedded images, whole decks)


# =============================================================================================
# 1. Locate the exhibit
# =============================================================================================
_DOC = re.compile(r"<TYPE>([^\s<]+)[^<]*<SEQUENCE>\s*(\d+)\s*<FILENAME>([^\s<]+)(?:\s*<DESCRIPTION>([^\n<]*))?", re.I)
_EX99_NAME = re.compile(r"ex[-_ ]?99|exhibit[-_ ]?99|dex99|press|earnings|release", re.I)
_TEXTY = (".htm", ".html", ".txt")


def _unescape_lt(s: str) -> str:
    return s.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def parse_index_headers(html: str) -> list[dict]:
    """Documents of a filing from its `-index-headers.html` page: [{type, seq, name, desc}]."""
    out = []
    for m in _DOC.finditer(_unescape_lt(html)):
        out.append({"type": m.group(1).upper(), "seq": int(m.group(2)), "name": m.group(3),
                    "desc": (m.group(4) or "").strip()})
    return out


def pick_exhibit(docs: list[dict]) -> dict | None:
    """The earnings press release among a filing's documents: EX-99.1, else the first EX-99.x
    whose description mentions a release/earnings/results, else the first EX-99.x."""
    ex = [d for d in docs if d["type"].startswith("EX-99") and d["name"].lower().endswith(_TEXTY)]
    if not ex:
        return None
    ex.sort(key=lambda d: d["seq"])
    for d in ex:
        if d["type"] in ("EX-99.1", "EX-99.01"):
            return d
    for d in ex:
        if re.search(r"press|release|earnings|results", d["desc"], re.I):
            return d
    return ex[0]


def _index_documents(html: str, sizes: dict[str, int]) -> list[dict]:
    """Older filings can have the regular document table but no headers page.

    Read only text cells from the SEC index. Never follow a link from HTML.
    Require a matching name and file size in the same accession's index.json.
    """
    docs = []
    for line in html_to_text(html).splitlines():
        cells = [s.strip() for s in line.split("|")]
        if len(cells) not in (4, 5) or not re.fullmatch(r"[0-9]{1,6}", cells[0]):
            continue
        name, kind, size = cells[-3:]
        if not re.fullmatch(r"EX-99(?:\.\d+)?", kind, re.I):
            continue
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name)
                or not re.fullmatch(r"[0-9]{1,12}", size)
                or sizes.get(name) != int(size) or int(size) <= 0):
            return []
        docs.append(dict(type=kind.upper(), seq=int(cells[0]), name=name,
                         desc=cells[1] if len(cells) == 5 else ""))
    return docs


def find_exhibit(client: EdgarClient, cik: int, accession: str, primary_doc: str = "") -> tuple[str, str] | None:
    """(url, how) of the earnings exhibit of an 8-K, or None when there is none.

    Step 1: the filing's index.json lists the files but not their types. When exactly one
    .htm file other than the primary document looks like an exhibit 99 by name, that is it
    (one request). Step 2 (otherwise): `<accession>-index-headers.html` carries the SGML
    <TYPE>/<FILENAME> pairs and settles it."""
    acc = accession.replace("-", "")
    idx = client.get_json(archive_url(cik, accession, "index.json"))
    items = (idx.get("directory") or {}).get("item") or []
    sizes = {it.get("name", ""): int(it["size"]) if str(it.get("size", "")).isdigit() else 0 for it in items}
    named = [n for n in sizes if n.lower().endswith((".htm", ".html")) and n != primary_doc
             and "index" not in n.lower() and _EX99_NAME.search(n)]
    if len(named) == 1 and primary_doc:
        name, how = named[0], "name"
    else:
        try:
            hdr = client.get_text(archive_url(cik, accession, f"{accession}-index-headers.html"))
        except (EdgarNotFound, EdgarCacheMiss):
            page = client.get_text(archive_url(cik, accession, f"{accession}-index.html"))
            docs = _index_documents(page, sizes)
        else:
            docs = parse_index_headers(hdr)
        doc = pick_exhibit(docs)
        if doc is None:
            return None
        name, how = doc["name"], doc["type"]
    if sizes.get(name, 0) > MAX_EXHIBIT_BYTES:
        return None
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}/{name}", how


def fetch_exhibit_text(client: EdgarClient, cik: int, accession: str, primary_doc: str = "") -> tuple[str, str] | None:
    """(text, url) of the earnings exhibit, or None when the filing has none."""
    found = find_exhibit(client, cik, accession, primary_doc)
    if found is None:
        return None
    url, _ = found
    raw = client.get_text(url)
    return (html_to_text(raw) if "<" in raw[:4000] else normalize(raw)), url


# =============================================================================================
# 2. HTML -> text
# =============================================================================================
_TRANS = str.maketrans({"\u00a0": " ", "\u2009": " ", "\u200a": " ", "\u2002": " ", "\u2003": " ",
                        "\u202f": " ", "\u200b": "", "\ufeff": "", "\u2212": "-", "\u2010": "-",
                        "\u2011": "-", "\u2012": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"',
                        "\u201d": '"', "\u2013": "-", "\u2014": "\u2014", "\uff04": "$", "\u00ad": ""})
_WS = re.compile(r"[ \t\r\f\v]+")


def normalize(s: str) -> str:
    return "\n".join(_WS.sub(" ", ln).strip() for ln in s.translate(_TRANS).split("\n"))


class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "table",
             "hr", "center", "blockquote", "pre", "title", "section", "article", "header", "footer"}
    SKIP = {"script", "style", "head", "sup", "ix:header", "ix:hidden"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self.buf: list[str] = []          # current prose run or current cell
        self.row: list[str] | None = None
        self.skip = 0

    def _flush_prose(self):
        s = "".join(self.buf)
        self.buf = []
        if s.strip():
            self.lines.append(s)

    def _end_cell(self):
        if self.row is not None:
            self.row.append(_WS.sub(" ", "".join(self.buf).replace("\n", " ")).strip())
            self.buf = []

    def _end_row(self):
        if self.row is None:
            return
        self._end_cell()
        cells = merge_cells([c for c in self.row if c])
        self.row = None
        if cells:
            self.lines.append(" | ".join(cells))

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "tr":
            if self.row is not None:
                self._end_row()           # nested table: the outer row ends here
            else:
                self._flush_prose()
            self.row, self.buf = [], []
        elif tag in ("td", "th"):
            if self.row is None:
                self._flush_prose()
                self.row = []
            elif self.buf or self.row:
                self._end_cell()
            self.buf = []
        elif tag in self.BLOCK:
            if self.row is None:
                self._flush_prose()
                if tag == "table":
                    self.lines.append("")
            else:
                self.buf.append(" ")

    def handle_startendtag(self, tag, attrs):
        if tag == "br":
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag == "tr":
            self._end_row()
        elif tag == "table":
            self._end_row()
            self.lines.append("")
        elif tag in self.BLOCK and self.row is None:
            self._flush_prose()
        elif tag in self.BLOCK:
            self.buf.append(" ")

    def handle_data(self, data):
        if not self.skip:
            self.buf.append(data)


_CLOSE = re.compile(r"^\)?\s*%?\)?$")


def merge_cells(cells: list[str]) -> list[str]:
    """EDGAR tables put '$', ')' and '%' in their own cells: glue them back onto the number."""
    out: list[str] = []
    pre = ""
    for c in cells:
        c = c.translate(_TRANS).strip()
        if not c:
            continue
        if c in ("$", "$(", "$ (", "(", "($", "( $"):
            pre += c.replace(" ", "")
            continue
        if out and c and _CLOSE.fullmatch(c):
            out[-1] += c.replace(" ", "")
            continue
        out.append(pre + c)
        pre = ""
    return out


def html_to_text(html: str) -> str:
    """Readable text. Every table row is one line with its non-empty cells joined by " | ";
    a blank line marks the start and end of a table. Footnote superscripts are dropped."""
    p = _Text()
    try:
        p.feed(html)
        p.close()
    except Exception:                      # malformed markup: keep what was parsed
        pass
    p._end_row()
    p._flush_prose()
    out, blank = [], False
    for ln in normalize("\n".join(p.lines)).split("\n"):
        if not ln:
            if not blank and out:
                out.append("")
            blank = True
        else:
            out.append(ln)
            blank = False
    return "\n".join(out).strip()


# =============================================================================================
# 3. Regex extraction
# =============================================================================================
@dataclass
class Candidate:
    value: float
    source: str                 # "table" | "text"
    diluted: bool               # label says diluted (or basic and diluted); False = unspecified
    line: int
    snippet: str
    confidence: float = 0.5     # rough 0..1 score for ordering; the decision is in extract_eps
    row_values: list[float] = field(default_factory=list)   # table: every number in the row
    col: int = 0                # table: index of the column taken as the current quarter
    header: str = ""            # table: how the column was chosen
    anchored: bool = False      # the row also shows last year's EPS for this quarter (from XBRL)
    weak_section: bool = False  # inside a reconciliation / non-GAAP / supplemental table
    part: bool = False          # "from continuing operations" and the like: not the total
    notes: list[str] = field(default_factory=list)


_NUM_CELL = re.compile(r"^(?P<o>[\(\-]?)\s*\$?\s*(?P<o2>[\(\-]?)\s*(?P<n>\d[\d,]*\.?\d*|\.\d+)\s*(?P<c>\)?)\s*(?P<pct>%?)\)?$")
_DASH_CELL = re.compile(r"^\$?\s*[\u2014\-]+\s*$")


def parse_num(cell: str):
    """(value, n_decimals, is_percent) for a cell that is one number, else None."""
    m = _NUM_CELL.fullmatch(cell.strip())
    if not m:
        return None
    n = m.group("n")
    try:
        v = float(n.replace(",", ""))
    except ValueError:
        return None
    if m.group("o") or m.group("o2") or m.group("c"):
        if "(" in (m.group("o"), m.group("o2")) and not m.group("c"):
            return None                    # "(1" without a closing paren: a footnote, not a value
        v = -v
    dec = len(n.split(".")[1]) if "." in n else 0
    return v, dec, bool(m.group("pct")), "," in n


def split_row(line: str) -> tuple[str, list[tuple[float, int, bool, bool]], list[str]]:
    """label, numeric cells, raw cells. Works for " | " rows and for 'label  1.23  1.10' lines."""
    cells = [c.strip() for c in line.split(" | ")] if " | " in line else None
    if cells is None:
        m = re.fullmatch(r"(.*?[A-Za-z:\)])\s+((?:[\(\$\-]*\s?\d[\d,]*\.\d+\)?%?\s*){2,})", line)
        if not m:
            return line, [], [line]
        cells = [m.group(1)] + m.group(2).split()
    label, nums = [], []
    for c in cells:
        p = parse_num(c)
        if p is not None:
            nums.append(p)
        elif not nums and not _DASH_CELL.fullmatch(c):
            label.append(c)
    return " ".join(label), nums, cells


_PER_SHARE = re.compile(
    r"per\s+(?:basic\s+and\s+diluted\s+|diluted\s+|fully\s+diluted\s+|common\s+|ordinary\s+|class\s+a\s+|"
    r"limited\s+partner\s+|lp\s+|weighted\s+average\s+)*(?:shares?|units?|ads)\b|\bd?eps\b|per-share", re.I)
_DIL = re.compile(r"dilut|assuming\s+dilution", re.I)
_BASIC = re.compile(r"\bbasic\b", re.I)
_BARE_DIL = re.compile(r"^[\s\-:\u2014\u2022\*]*(?:fully\s+)?(?:basic\s+and\s+diluted|diluted\s+and\s+basic|basic\s*(?:&|/)\s*diluted|"
                       r"diluted|assuming\s+dilution)(?:\s+(?:earnings|eps|net\s+income|net\s+loss|income|loss|\(loss\)|"
                       r"income\s+\(loss\)|earnings\s+\(loss\)))*[\s\-:\u2014\*]*(?:\((?:in\s+dollars|gaap|usd|\$)\))?[\s:]*$", re.I)
_NONGAAP = re.compile(
    r"adjust|non[\s\-]?gaap|\bcore\b|operating\s+(?:earnings|income|eps)|exclud|pro[\s\-]?forma|\bffo\b|funds\s+from|"
    r"\bcash\b|dividend|distribution|book\s+value|tangible|normali[sz]ed|underlying|comparable|impact|effect\b|"
    r"\bcharges?\b|\bgain\b|amortization|\btax\b|restructuring|guidance|outlook|consensus|estimate|"
    r"\bchange\b|growth|difference|\bnav\b|net\s+asset|economic|headline|before\s|"
    r"items?\b|acquisition|impairment|stock[\s\-]based|compensation|accretion|economic|ebitda", re.I)
_SHARECOUNT = re.compile(r"shares?\s+(?:used|outstanding)|number\s+of\s+shares|(?<!per )weighted|anti[\s\-]?dilut|"
                         r"dilutive\s+(?:effect|securities|shares)|share\s+count|in\s+computing|denominator|"
                         r"common\s+shares\s*[:\-]|average\s+(?:common\s+)?shares", re.I)
_WEAK_SECTION = re.compile(r"non[\s\-]?gaap|adjusted|reconciliation|pro[\s\-]?forma|guidance|outlook|"
                           r"\bsegment|excluding", re.I)
_SUBROW_NET = re.compile(r"^\W*(?:net\s+(?:income|earnings|loss|\(loss\))|total|(?:basic\s+and\s+)?diluted|"
                         r"(?:income|earnings|loss)\s+(?:\(loss\)\s+)?per)", re.I)
_SUBROW_PART = re.compile(r"continuing|discontinued|extraordinary|before", re.I)

_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_DATE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\s*,?\s*((?:19|20)\d\d)\b"
                   r"|\b(\d{1,2})/(\d{1,2})/((?:19|20)?\d\d)\b|\b((?:19|20)\d\d)\b|'(\d\d)\b", re.I)
_QTR = re.compile(r"three[\s\-]months?|quarters?\b|\b3\s+months|\b(?:1[2346]|thirteen|twelve|fourteen|sixteen)[\s\-]weeks?|"
                  r"\b[1-4]q\b|\bq[1-4]\b|\b(?:first|second|third|fourth)\s+quarter", re.I)
_LONG = re.compile(r"(?:six|nine|twelve)[\s\-]months?|\b(?:6|9|12)\s+months|years?\b(?![\s\-]over)|year[\s\-]to[\s\-]date|\bytd\b|"
                   r"\b(?:2[4-8]|3[5-9]|4\d|5[23]|twenty|thirty|forty|fifty)[\s\-\w]*weeks?|\bfy\b|\bfy\d\d|first\s+half|\bh1\b|"
                   r"\bannual", re.I)
_MONTH_COL = (r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december|month)\b"
              r"(?!\s*\d|\s*,)")                     # a month as its own column group (monthly reporters)
_PERIOD = re.compile(f"(?P<q>{_QTR.pattern})|(?P<l>{_LONG.pattern}|{_MONTH_COL})", re.I)


def _dates(line: str) -> list[tuple[int, int, int]]:
    out = []
    for m in _DATE.finditer(line):
        if m.group(1):
            out.append((int(m.group(3)), _MONTHS[m.group(1).lower()[:3]], int(m.group(2))))
        elif m.group(4):
            y = int(m.group(6))
            out.append((y + 2000 if y < 100 else y, int(m.group(4)), int(m.group(5))))
        elif m.group(7):
            out.append((int(m.group(7)), 0, 0))
        else:
            out.append((2000 + int(m.group(8)), 0, 0))
    return out


def _is_header(line: str) -> bool:
    """A column-header row: dates / years and period words, no data."""
    rest = _DATE.sub(" ", line)
    return len(re.findall(r"\d", rest)) <= 2


_SHORT_QUARTER = re.compile(r"Q([1-4])[- '\u2019]((?:19|20)?\d{2})", re.I)


def _quarter_columns(line: str) -> list[tuple[int, int]]:
    """Read a complete header like Q4-17 | Q3-17 | % Change | Q4-16 | % Change."""
    if "|" not in line or len(line) >= 400:
        return []
    periods = []
    for cell in line.split("|"):
        cell = cell.strip()
        if not cell or re.fullmatch(r"%\s*change", cell, re.I):
            continue
        match = _SHORT_QUARTER.fullmatch(cell)
        if not match:
            return []
        quarter, year = map(int, match.groups())
        if year < 100:  # EDGAR headings can cross the 1999/2000 boundary
            year += 1900 if year >= 90 else 2000
        periods.append((year, quarter))
    return periods if len(periods) >= 2 and len(set(periods)) == len(periods) else []


def _trailing_year_column(top: str, bottom: str, nvals: int) -> int | None:
    """Two sets of year pairs plus a fifth 'Last Twelve / Months' column."""
    groups = [v.strip() for v in top.split("|") if v.strip()]
    labels = [v.strip() for v in bottom.split("|") if v.strip()]
    if (nvals != 5 or len(groups) != 3 or len(labels) != 5
            or not re.fullmatch(r"(?:last|trailing)\s+(?:twelve|12)", groups[-1], re.I)
            or labels[-1].lower() != "months"
            or not all(re.fullmatch(r"(?:19|20)\d\d", label) for label in labels[:4])
            or labels[:2] != labels[2:4] or labels[0] == labels[1]):
        return None
    types = [("q" if _QTR.search(cell) else "") + ("l" if _LONG.search(cell) else "")
             for cell in groups[:2]]
    if sorted(types) != ["l", "q"]:
        return None
    return 2 * types.index("q") + int(labels[1] > labels[0])


def _current_col(lines: list[str], i: int, nvals: int) -> tuple[int, str]:
    """Which numeric column of row i is the current quarter, from the column headers above it.
    Returns (index, how). Falls back to column 0 (the usual layout) when no header is found."""
    if nvals <= 1:
        return 0, "single"
    years_line = None
    for j in range(i - 1, max(-1, i - 90), -1):
        ln = lines[j]
        # A nearby compact quarter header takes precedence over dates in
        # a different table further up. Percent changes are absent in vals.
        if _SHORT_QUARTER.match(ln.lstrip(" |")):
            periods = _quarter_columns(ln)
            if periods:
                if len(periods) != nvals:
                    return 0, "unaligned"
                col = periods.index(max(periods))
                return col, ("first" if col == 0 else f"header-col{col}")
        d = _dates(ln)
        if len(d) >= 2 and _is_header(ln) and len(ln) < 400:
            years_line = j
            break
    if years_line is None:
        return 0, "no-header"
    if nvals == 5 and years_line > 0:
        col = _trailing_year_column(lines[years_line - 1], lines[years_line], nvals)
        if col is not None:
            return col, ("first" if col == 0 else f"header-col{col}")
    d = _dates(lines[years_line])
    types: list[str] = []
    for j in range(years_line, max(-1, years_line - 4), -1):
        types = ["q" if m.group("q") else "l" for m in _PERIOD.finditer(lines[j])]
        if types:
            break
    n = len(d)
    if types and len(types) != n:
        if n % len(types) == 0:
            k = n // len(types)
            types = [t for t in types for _ in range(k)]
        else:
            types = []
    cols = [c for c in range(n) if not types or types[c] == "q"]
    if types and not cols:
        return 0, "no-quarter-column"
    best = max(cols, key=lambda c: (d[c], -c))
    if n != nvals:
        # header and row disagree on the column count (a % change column, a missing cell):
        # trust the position only when it is the first column
        return (0, "first") if best == 0 else (0, "unaligned")
    return best, ("first" if best == 0 else f"header-col{best}")


def _eps_ok(p) -> bool:
    v, dec, pct, comma = p
    return dec >= 2 and not pct and not comma and abs(v) < 1000


def _label_kind(label: str, ctx: str | None) -> str | None:
    """"diluted" | "unspecified" | None for a row label, given the per-share context above it."""
    lab = label.strip()
    if not lab or len(lab) > 220:
        return None
    if _NONGAAP.search(lab) and not re.search(r"\bgaap\b|as\s+reported", re.sub(r"non[\s\-]?gaap", "", lab, flags=re.I), re.I):
        return None
    if re.search(r"non[\s\-]?gaap|adjusted", lab, re.I):
        return None
    if _SHARECOUNT.search(lab):
        return None
    if _PER_SHARE.search(lab):
        if _DIL.search(lab):
            return "diluted"
        if _BASIC.search(lab):
            return None
        return "unspecified"
    if ctx == "eps" and (_BARE_DIL.match(lab) or _DIL.search(lab) and len(lab) < 60):
        return "diluted"                  # "Diluted", "Net income - diluted" under a per-share heading
    return None


def _table_candidates(lines: list[str], prior_year_eps: float | None) -> tuple[list[Candidate], list[float]]:
    """(candidates, EPS values seen only under annual / year-to-date headers)."""
    out: list[Candidate] = []
    long_vals: list[float] = []
    rows = [split_row(ln) if ln else ("", [], []) for ln in lines]
    ctx, ctx_line = None, -99            # "eps" | "shares": the nearest heading-like row above
    table_start = 0
    pending = None                       # (kind, line, label): an EPS heading row awaiting sub-rows
    sub: list[tuple[int, str, list]] = []

    def weak(i: int) -> bool:
        # the table's caption (short lines just above it) and its first rows
        above = [ln for ln in lines[max(0, table_start - 4):table_start] if ln and len(ln) < 200][-2:]
        first = [ln for ln in lines[table_start:table_start + 3] if len(ln) < 200]
        return bool(_WEAK_SECTION.search(" ".join(above + first)))

    def emit(i: int, label: str, nums, kind: str, note: str = ""):
        good = [p for p in nums if not p[2]]
        if not any(_eps_ok(p) for p in good):
            return
        vals = [p[0] for p in good]
        col, how = _current_col(lines, i, len(vals))
        if how == "no-quarter-column":
            long_vals.extend(p[0] for p in good if _eps_ok(p))
            return                        # a table of annual / year-to-date columns only
        if col >= len(vals) or not _eps_ok(good[col]):
            return
        c = Candidate(vals[col], "table", kind == "diluted", i, lines[i][:240], row_values=vals,
                      col=col, header=how, weak_section=weak(i))
        c.part = bool(_SUBROW_PART.search(label))
        if note:
            c.notes.append(note)
        if prior_year_eps is not None:
            others = [v for k, v in enumerate(vals) if k != col]
            c.anchored = any(abs(v - prior_year_eps) <= EPS_TOL for v in others)
            if not c.anchored and len(vals) >= 2 and abs(vals[col] - prior_year_eps) <= EPS_TOL \
                    and how in ("no-header", "unaligned"):
                c.notes.append("current column equals last year's EPS")
        c.confidence = 0.5 + 0.2 * c.diluted + 0.2 * c.anchored - 0.25 * c.weak_section \
            - 0.1 * (how in ("no-header", "unaligned")) - 0.2 * c.part
        out.append(c)

    def close_pending():
        nonlocal pending, sub
        if pending and sub:
            kind, _, _ = pending
            net = [s for s in sub if _SUBROW_NET.search(s[1]) and not _SUBROW_PART.search(s[1])]
            if len(sub) == 1:
                emit(sub[0][0], sub[0][1], sub[0][2], kind, "sub-row")
            elif len(net) >= 1:
                emit(net[-1][0], net[-1][1], net[-1][2], kind, "sub-row net")
            elif not any(_SUBROW_PART.search(s[1]) for s in sub):
                emit(sub[0][0], sub[0][1], sub[0][2], kind, "sub-row first")
        pending, sub = None, []

    for i, (label, nums, cells) in enumerate(rows):
        if not lines[i]:
            close_pending()
            table_start = i + 1
            ctx = None
            continue
        low = label.lower()
        if i - ctx_line > 8:
            ctx = None
        kind = _label_kind(label, ctx)
        if pending is not None:
            if nums and kind is None and i - pending[1] <= 6 and not _SHARECOUNT.search(label) \
                    and not _PER_SHARE.search(label) and not _BASIC.search(label):
                sub.append((i, label, nums))
                continue
            close_pending()
        # context for bare "Diluted" rows
        if _SHARECOUNT.search(low):
            ctx, ctx_line = "shares", i
        elif _PER_SHARE.search(low) and not _BARE_DIL.match(label):
            bad = _NONGAAP.search(low) and not re.search(r"\bgaap\b", re.sub(r"non[\s\-]?gaap", "", low))
            ctx, ctx_line = ("nongaap" if bad else "eps"), i
        if kind is None:
            continue
        if not nums:
            if kind == "diluted":
                pending, sub = (kind, i, label), []
            continue
        emit(i, label, nums, kind)
    close_pending()
    return out, long_vals


# ---- sentences ------------------------------------------------------------------------------
_AMT = re.compile(
    r"(?P<neg1>\(\s*)?\$\s*(?P<neg2>\(\s*)?(?P<minus>-\s*)?(?P<d>\d{1,3}(?:\.\d{1,4})?|\.\d{2,4})(?P<close>\s*\))?"
    r"(?!\d|,\d|\.\d|\s*(?:million|billion|thousand|trillion|mm\b|bn\b|[mbk]\b|%))"
    r"|(?P<neg3>\(\s*)?(?P<c>\d{1,3}(?:\.\d)?)\s*(?:cents?|\u00a2)(?P<close3>\s*\))?", re.I)
_AFTER_PS = re.compile(
    r"^\s*\)?\s*(?:,\s*)?(?:(?:of|in)\s+)?(?:gaap\s+)?(?:diluted\s+)?(?:(?:net\s+)?(?:income|loss|earnings)\s+)?per\s+(?P<q>(?:(?:fully\s+)?diluted\s+|basic\s+and\s+diluted\s+|"
    r"basic\s+|common\s+|ordinary\s+|class\s+a\s+|weighted\s+average\s+)*)(?:shares?|units?|ads)\b"
    r"(?P<t>\s*,?\s*\(?(?:on\s+an?\s+)?(?:fully\s+)?(?:diluted|basic\s+and\s+diluted)\)?)?", re.I)
_LABEL_BEFORE = re.compile(
    r"(?:(?:earnings|income|loss|\(loss\)|profit)\s+(?:\(loss\)\s+)?(?:attributable\s+to\s+[\w\s]{3,40}?\s+)?per\s+"
    r"(?:(?:fully\s+)?diluted\s+|basic\s+and\s+diluted\s+|common\s+|ordinary\s+)*(?:share|unit|ads)"
    r"|\bd?eps\b)(?P<tail>[^$]{0,70})$", re.I)
_PRIOR_BEFORE = re.compile(r"(?:compared\s+(?:to|with)|versus|\bvs\.?|against)[^;]{0,120}$|"
                           r"(?:\bfrom|(?:increase|decrease|improvement|decline)\s+of)[^$;]{0,40}$", re.I)
_PRIOR_AFTER = re.compile(r"^[^$;.]{0,25}?(?:in|for|during)\s+(?:the\s+)?(?:same|prior|previous|year[\s\-]ago|comparable|"
                          r"corresponding|preceding|(?:first|second|third|fourth)\s+quarter\s+of\s+(?:last|the\s+prior))"
                          r"|^[^$;.]{0,12}?(?:a\s+year\s+ago|last\s+year|in\s+the\s+year[\s\-]ago)", re.I)
_TXT_NONGAAP = re.compile(r"adjust|non[\s\-]?gaap|exclud|\bcore\b|operating\s+(?:earnings|eps|income\s+per)|normali[sz]ed|"
                          r"\bffo\b|funds\s+from|comparable|pro[\s\-]?forma|before\s+(?:special|non|the\s+impact)|"
                          r"distributable|cash\s+earnings|economic|underlying|dividend|distribution|book\s+value|"
                          r"\bimpact|\bcharge|benefit\s+of|reduc\w+\s+(?:diluted\s+)?(?:eps|earnings)|per\s+share\s+(?:impact|effect)|"
                          r"repurchase|offering|\bprice\b|priced|tender|buyback|warrant|exercise|issued|\bsold\b|purchase|redemption|"
                          r"conversion|par\s+value|liquidation|special\s+item", re.I)
_NOUN = re.compile(r"(?P<e>net\s+(?:income|loss|earnings)|earnings|\bearned\b|\bd?eps\b|\bloss(?:es)?\b|\bincome\b|profit)|"
                   r"(?P<x>\bcosts?\b|\bcharges?\b|expenses?\b|\bgains?\b|\bbenefits?\b|impairments?\b|write[\s\-]?(?:downs?|offs?)|"
                   r"\bitems?\b|settlements?\b|proceeds|\bsales?\b|revenues?\b|\btax(?:es)?\b|provision|amortization)", re.I)
_EARN_WORD = re.compile(r"net\s+(?:income|loss|earnings)|earnings|\beps\b|\bloss\b|income|profit", re.I)
_TXT_GUIDE = re.compile(r"expect|guidance|outlook|forecast|anticipat|project(?:s|ed|ion)|target|estimate|range\s+of|"
                        r"will\s+be|consensus|between\s+\$", re.I)
_RANGE_AFTER = re.compile(r"^\s*(?:to|-|\u2014|and)\s*\$\s*\d")
_RANGE_BEFORE = re.compile(r"\d\s*(?:to|-|\u2014)\s*$")
_SENT = re.compile(r"(?<=[a-z\)\d%\"'])[.;]\s+(?=[A-Z\(\"'\u2022])|\s[\u2022\u00b7]\s|\s\|\s")
_Q_TERM = re.compile(r"quarter|three[\s\-]months|\bq[1-4]\b|\b[1-4]q\b|thirteen[\s\-]weeks|13[\s\-]weeks|12[\s\-]weeks|16[\s\-]weeks", re.I)
_L_TERM = re.compile(r"full[\s\-]year|fiscal[\s\-]year|for\s+the\s+year|twelve[\s\-]months|year[\s\-]ended|six[\s\-]months|"
                     r"nine[\s\-]months|year[\s\-]to[\s\-]date|first\s+half|annual|\bfy\s?\d\d|fiscal\s+20\d\d\b(?!\s+(?:first|second|third|fourth))|"
                     r"52[\s\-]weeks|26[\s\-]weeks|39[\s\-]weeks|\bytd\b|for\s+20\d\d\b|in\s+20\d\d\b|year\s+20\d\d|"
                     r"(?:reported|announced|posted)\s+(?:fiscal\s+)?20\d\d\s", re.I)


def _last_pos(rx, s: str) -> int:
    pos = -1
    for m in rx.finditer(s):
        pos = m.start()
    return pos


def _positive_parenthetical(before: str, after: str) -> bool:
    """Net income of $42 million ($1.28 per share) explains a positive total.

    Distinguish parentheses around the whole phrase from a negative amount
    such as ($1.28) per share. Require an explicit positive earnings context.
    """
    return bool(re.search(r"\b(?:net\s+(?:income|earnings)|profit)\s+(?:of|was|is|totaled)\s+"
                          r"\$\s*[\d,]+(?:\.\d+)?\s+(?:thousand|million|billion)\s*$", before, re.I)
                and re.match(r"\s+per\s+(?:(?:fully\s+)?diluted\s+)?(?:common\s+)?share\s*\)", after, re.I))


def _text_candidates(lines: list[str]) -> list[Candidate]:
    out: list[Candidate] = []
    # a sentence broken over several lines by <br> is one sentence: glue prose lines back
    paras: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        if paras and line and " | " not in line and paras[-1][1] and " | " not in paras[-1][1] \
                and paras[-1][0] + paras[-1][1].count("\x00") + 1 == i \
                and not re.search(r"[.:;!?]\)?$", paras[-1][1]) and re.match(r"[a-z$\(\d]", line) \
                and len(paras[-1][1]) < 3000:
            paras[-1] = (paras[-1][0], paras[-1][1] + "\x00" + line)
        else:
            paras.append((i, line))
    for i, line in paras:
        line = line.replace("\x00", " ")
        if not line or "$" not in line and "cent" not in line.lower():
            continue
        if " | " in line and sum(parse_num(c) is not None for c in line.split(" | ")) >= 2:
            continue                                      # a data row: the table pass handles it
        start = 0
        bounds = [m.end() for m in _SENT.finditer(line)] + [len(line)]
        for end in bounds:
            sent, start = line[start:end], end
            if len(sent) < 12:
                continue
            prev_end = 0
            n_ps = 0
            for m in _AMT.finditer(sent):
                after = sent[m.end():m.end() + 90]
                left = sent[prev_end:m.start()]
                ps = _AFTER_PS.match(after)
                lab = None if ps else _LABEL_BEFORE.search(left)
                if not ps and not lab:
                    continue
                if lab and re.search(r";|revenue|sales|share\s+price|stock\s+price|income\s+of", lab.group("tail"), re.I):
                    continue
                n_ps += 1
                clause_l = sent[max(0, prev_end, m.start() - 170):m.start()]
                cut = max(clause_l.rfind(";"), clause_l.rfind(" | "))
                if cut >= 0:
                    clause_l = clause_l[cut + 1:]
                tail = after[ps.end():ps.end() + 45] if ps else after[:45]
                prev_end = m.end() + (ps.end() if ps else 0)
                scope = clause_l + " " + (ps.group(0) if ps else "") + " " + tail[:22]
                if _TXT_NONGAAP.search(scope):
                    continue
                if _TXT_GUIDE.search(sent[:m.start()][-200:]) or _TXT_GUIDE.search(tail[:20]):
                    continue
                if _RANGE_AFTER.match(sent[m.end():m.end() + 12]) or _RANGE_AFTER.match(tail) or _RANGE_BEFORE.search(left):
                    continue                              # "$1.10 to $1.20": a range, i.e. guidance
                if _PRIOR_BEFORE.search(clause_l) or _PRIOR_AFTER.search(tail):
                    continue
                before = sent[:m.start()]
                if _last_pos(_L_TERM, before) > _last_pos(_Q_TERM, before):
                    continue
                if _L_TERM.search(tail[:40]) and not _Q_TERM.search(tail[:40]):
                    continue
                if m.group("c") is not None:
                    v = float(m.group("c")) / 100.0
                    opening, closing = m.group("neg3"), m.group("close3")
                    neg = False
                else:
                    d = m.group("d")
                    if "." not in d and not ps:
                        continue
                    v = float(d)
                    opening, closing = m.group("neg1"), m.group("close")
                    neg = bool(m.group("neg2") or m.group("minus"))
                if opening and (closing or not _positive_parenthetical(clause_l, after)):
                    neg = True
                if not neg:
                    words = [w for w in re.finditer(r"income\s+\(loss\)|earnings\s+\(loss\)|\(loss\)\s+(?:income|earnings)|"
                                                    r"loss|income|earnings|profit|\beps\b", clause_l, re.I)]
                    if words and words[-1].group(0).lower() == "loss":
                        neg = True
                    elif not words and re.search(r"\bloss\b", before[-200:], re.I) and \
                            not re.search(r"income|earnings|profit", before[-200:], re.I):
                        neg = True
                if v == 0 and not neg and "." not in (m.group("d") or ""):
                    continue
                dil = bool(_DIL.search((ps.group(0) if ps else "") + " " + clause_l[-120:]))
                if not dil and _BASIC.search((ps.group(0) if ps else "") + clause_l[-60:]):
                    continue
                nouns = list(_NOUN.finditer(clause_l))
                if not lab and (not nouns or nouns[-1].group("x")):
                    continue                              # "$3.00 per share" of what? a price, a charge
                if lab and (re.match(r"\s*\(?\$\s*\(?\d", sent[m.end():m.end() + 8]) or
                            re.search(r"\d\)?\s*$", left)):
                    continue                              # label 1.23 1.10 ...: a flattened table row
                snip = sent[max(0, m.start() - 110):m.end() + 60].strip()
                c = Candidate(-v if neg else v, "text", dil, i, snip)
                c.confidence = 0.4 + 0.2 * dil + 0.1 * (n_ps == 1)
                out.append(c)
    return out


def extract_eps_regex(text: str, prior_year_eps: float | None = None) -> list[Candidate]:
    """Every place the release states GAAP EPS for the current quarter, best first.

    Table rows: a row labelled diluted EPS (or "Diluted" under a per-share heading); the
    current quarter is the column the headers say (the first one when they say nothing).
    Sentences: "$0.45 per diluted share", "diluted EPS of $(0.12)", "loss of 12 cents per
    share". Adjusted / non-GAAP figures, prior-period comparisons, full-year numbers and
    guidance are skipped. `prior_year_eps` (same quarter last year, from XBRL, on today's
    share basis) marks rows that also show that number: strong evidence the row is right."""
    lines = text.split("\n")
    tab, long_vals = _table_candidates(lines, prior_year_eps)
    # a sentence that repeats a number from an annual / year-to-date table is about that period
    txt = [c for c in _text_candidates(lines)
           if any(abs(c.value - t.value) <= 1e-9 for t in tab) or not any(abs(c.value - v) <= 1e-9 for v in long_vals)]
    cands = tab + txt
    cands.sort(key=lambda c: (-c.confidence, c.line))
    return cands


# =============================================================================================
# 4. LLM extraction (quote-verified)
# =============================================================================================
LLM_SCHEMA = ('{"gaap_diluted_eps_current_quarter": <number or null>, "period_end": "<YYYY-MM-DD or null>", '
              '"is_gaap": <true or false>, "quote": "<exact substring of the text that contains the number>"}')
LLM_SYSTEM = ("You read company earnings press releases and report one number. You never compute, "
              "infer or round a number: you only copy what is printed.")
LLM_PROMPT = """From the earnings press release below, report the GAAP DILUTED earnings (loss) per share for the CURRENT QUARTER only.

Rules:
- GAAP only. Ignore "adjusted", "non-GAAP", "core", "operating", "excluding ..." and FFO per-share figures.
- The current quarter only (three months / 13 weeks). Not the prior-year quarter, not the previous quarter, not year-to-date, not the full year, not guidance.
- A number in parentheses, or described as a loss per share, is negative. "45 cents" is 0.45.
- "quote" must be copied character for character from the text (one line or part of one line, at most 300 characters) and must contain the number you report. In a table row, quote the row.
- If the release does not state GAAP diluted EPS for the quarter, or you are not sure, return null for the number. Do not guess.

--- PRESS RELEASE (excerpt; table rows have cells separated by " | ") ---
{excerpt}
--- END ---"""
PROMPT_VERSION = "press-v1"


@dataclass
class LLMAnswer:
    value: float
    period_end: date | None
    quote: str
    raw: dict


_RELEVANT = re.compile(r"per\s+(?:diluted\s+|basic\s+|common\s+)*share|dilut|\beps\b", re.I)


def llm_excerpt(text: str, max_chars: int = 14000, head_chars: int = 3500) -> str:
    """The parts of the release a model needs: the opening, plus every line that mentions
    per-share figures with its neighbours and the column headers above it."""
    lines = text.split("\n")
    keep: set[int] = set()
    n, i = 0, 0
    while i < len(lines) and n < head_chars:
        keep.add(i)
        n += len(lines[i]) + 1
        i += 1
    for i, ln in enumerate(lines):
        if _RELEVANT.search(ln):
            keep.update(range(max(0, i - 2), min(len(lines), i + 3)))
            for j in range(i - 1, max(-1, i - 90), -1):       # the header rows of its table
                if len(_dates(lines[j])) >= 2 and _is_header(lines[j]) and len(lines[j]) < 400:
                    keep.update(range(max(0, j - 2), j + 1))
                    break
    out, size, last = [], 0, -1
    for i in sorted(keep):
        ln = lines[i][:1200]
        if size + len(ln) > max_chars:
            break
        if last >= 0 and i != last + 1:
            out.append("[...]")
        out.append(ln)
        size += len(ln) + 1
        last = i
    return "\n".join(out)


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", s.translate(_TRANS)).strip()


_QNUM = re.compile(r"(?P<neg>\(\s*\$?\s*|\$\s*\(\s*|-\s*\$?\s*)?\$?\s*(?P<n>\d[\d,]*\.?\d*|\.\d+)(?P<cents>\s*(?:cents?|\u00a2))?")


def verify_quote(text: str, quote: str, value: float) -> str | None:
    """None when `quote` really is in `text` and really shows `value` with the right sign;
    otherwise the reason it was rejected."""
    q = _squash(quote or "")
    if len(q) < 4:
        return "empty quote"
    if q not in _squash(text):
        return "quote not found in the text"
    plain_gaap = re.search(r"(?<!non-)(?<!non )(?<!non)\bgaap\b", q, re.I)
    if re.search(r"adjust|non[\s\-]?gaap|exclud|\bcore\b|normali[sz]ed|\bffo\b|pro[\s\-]?forma", q, re.I) and not plain_gaap:
        return "quote is about an adjusted / non-GAAP figure"
    lossy = bool(re.search(r"\bloss\b", q, re.I))
    only_loss = lossy and not re.search(r"\(loss\)|income|earnings|profit", q, re.I)
    found = False
    for m in _QNUM.finditer(q):
        try:
            n = float(m.group("n").replace(",", ""))
        except ValueError:
            continue
        if m.group("cents"):
            n /= 100.0
        if abs(n - abs(value)) > 1e-6:
            continue
        found = True
        neg_mark = bool(m.group("neg"))
        if neg_mark and m.group("neg").lstrip().startswith("(") and _positive_parenthetical(
                q[:m.start()], q[m.end():]):
            if value >= 0:
                return None
            continue
        if value < 0 and (neg_mark or lossy):
            return None
        if value >= 0 and not neg_mark and not only_loss:
            return None
    return "number has the wrong sign for the quote" if found else "number not in the quote"


def extract_eps_llm(text: str, llm, model: str = "default") -> LLMAnswer | None:
    """Ask the local model; accept its number only with a verified quote. None = no answer
    (the model said null / not GAAP, or its quote failed verification). `llm` is an
    mtc.llm.Client (or anything with the same ask_json). Raises what ask_json raises."""
    prompt = LLM_PROMPT.replace("{excerpt}", llm_excerpt(text))
    obj = llm.ask_json(prompt, LLM_SCHEMA, model=model, system=LLM_SYSTEM, temperature=0.0, max_tokens=400)
    v = obj.get("gaap_diluted_eps_current_quarter")
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        try:
            v = float(v.replace("$", "").replace(",", "").strip())
        except ValueError:
            log.info("press-llm rejected: value is not a number: %r", v)
            return None
    if not isinstance(v, (int, float)) or v != v or abs(v) >= 1000:
        return None
    if obj.get("is_gaap") is not True:
        log.info("press-llm rejected: model says the figure is not GAAP")
        return None
    why = verify_quote(text, str(obj.get("quote") or ""), float(v))
    if why is not None:
        log.info("press-llm rejected: %s (value %r, quote %r)", why, v, str(obj.get("quote"))[:120])
        return None
    pe = None
    try:
        pe = date.fromisoformat(str(obj.get("period_end"))[:10])
    except ValueError:
        pass
    return LLMAnswer(float(v), pe, str(obj["quote"]), obj)


# =============================================================================================
# 5. The decision
# =============================================================================================
@dataclass
class Extraction:
    value: float | None               # None = no signal
    confidence: str                   # "high" | "medium" | "low" | "none"
    method: str                       # "table+text" | "table" | "text" | "regex+llm" | "llm" | ...
    snippet: str = ""
    reason: str = ""
    regex_value: float | None = None  # best regex guess even when it was not good enough to use
    llm_value: float | None = None
    row_values: list[float] = field(default_factory=list)
    period_end: date | None = None
    candidates: list[Candidate] = field(default_factory=list)


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= EPS_TOL


def _distinct(vals: list[float]) -> list[float]:
    out: list[float] = []
    for v in vals:
        if not any(_same(v, o) for o in out):
            out.append(v)
    return out


def decide_regex(cands: list[Candidate]) -> Extraction:
    """Turn candidates into (value, confidence). "low" means: there is a best guess but the
    evidence conflicts or is thin; it must not be traded without a second opinion."""
    if not cands:
        return Extraction(None, "none", "none", reason="no EPS statement found")
    tab = sorted((c for c in cands if c.source == "table"), key=lambda c: c.line)
    if any(not c.part for c in tab):
        tab = [c for c in tab if not c.part]           # the total wins over "continuing operations"
    txt = sorted((c for c in cands if c.source == "text"), key=lambda c: c.line)
    strong = [c for c in tab if not c.weak_section]
    anchored = [c for c in tab if c.anchored]
    pool = anchored or [c for c in strong if c.diluted] or strong or [c for c in tab if c.diluted] or tab
    txt_dil = [c for c in txt if c.diluted] or txt
    tvals = _distinct([c.value for c in txt_dil])

    def ex(c: Candidate, conf: str, method: str, reason: str = "") -> Extraction:
        return Extraction(c.value if CONF_RANK[conf] >= 1 else None, conf, method, c.snippet, reason,
                          regex_value=c.value, row_values=list(c.row_values), candidates=cands)

    if pool:
        vals = _distinct([c.value for c in pool])
        counts = Counter()
        for c in pool:
            counts[next(k for k, v in enumerate(vals) if _same(v, c.value))] += 1
        if len(vals) == 1:
            c = pool[0]
            if any(_same(c.value, v) for v in tvals):
                return ex(c, "high", "table+text")
            if anchored:
                return ex(c, "high", "table+anchor")
            weakish = c.weak_section or not c.diluted or c.header == "unaligned" or c.part
            if not tvals:
                return ex(c, "low" if weakish else "medium", "table",
                          "weak table evidence only" if weakish else "")
            if any(_same(abs(c.value), abs(v)) for v in tvals):
                return ex(c, "medium", "table", "text agrees on magnitude, not sign")
            if len(pool) >= 2 and not weakish:
                return ex(c, "medium", "table", "tables agree; a sentence shows another number")
            return ex(c, "low", "table", f"text shows {tvals[0]:g}, table {c.value:g}")
        agree = [v for v in vals if any(_same(v, t) for t in tvals)]
        if len(agree) == 1:
            c = next(c for c in pool if _same(c.value, agree[0]))
            return ex(c, "medium", "table+text", "tables disagree; text picks one")
        best = max(range(len(vals)), key=lambda k: (counts[k], -k))
        c = next(c for c in pool if _same(c.value, vals[best]))
        return ex(c, "low", "table", "tables disagree: " + ", ".join(f"{v:g}" for v in vals))
    if len(tvals) == 1:
        c = txt_dil[0]
        n = sum(_same(c.value, t.value) for t in txt_dil)
        if c.diluted and n >= 2:
            return ex(c, "medium", "text")
        return ex(c, "medium", "text", "" if c.diluted else "per-share figure not labelled diluted")
    c = txt_dil[0]
    return ex(c, "low", "text", "sentences disagree: " + ", ".join(f"{v:g}" for v in tvals))


_ENDED = re.compile(r"(?:quarter|three\s+months|(?:thirteen|13|twelve|12|sixteen|16|fourteen|14)\s+weeks|period)s?\s+end(?:ed|ing)\s+"
                    r"(?:on\s+)?((?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\s*,?\s*20\d\d)", re.I)


def find_period_end(text: str) -> date | None:
    """First "quarter / three months ended <date>" in the release."""
    m = _ENDED.search(text[:60000])
    if not m:
        return None
    d = _dates(m.group(1))
    try:
        return date(*d[0]) if d and d[0][1] else None
    except ValueError:
        return None


def extract_eps(text: str, client=None, prior_year_eps: float | None = None,
                min_confidence: str = "medium", model: str = "default") -> Extraction:
    """GAAP diluted EPS of the current quarter, or no value.

    `client` is an mtc.llm.Client (or a fake). Without one only the regex runs, and a value is
    returned only at `min_confidence` or better. With one, the model is asked whenever the regex
    is not "high": agreement -> "high"; disagreement -> no value; regex found nothing and the
    model's quote verifies -> "medium" ("llm"). A model failure falls back to the regex result."""
    cands = extract_eps_regex(text, prior_year_eps)
    r = decide_regex(cands)
    r.period_end = find_period_end(text)
    need = CONF_RANK[min_confidence]

    def gate(e: Extraction) -> Extraction:
        if CONF_RANK[e.confidence] < need:
            if e.value is not None and not e.reason:
                e.reason = f"confidence {e.confidence} below {min_confidence}"
            e.value = None
        return e

    if client is None or r.confidence == "high":
        return gate(r)
    try:
        a = extract_eps_llm(text, client, model=model)
    except Exception as e:                       # dead endpoint, bad JSON: the regex stands alone
        log.warning("press-llm failed (%s: %s); using the regex result only", type(e).__name__, e)
        r.reason = (r.reason + "; " if r.reason else "") + "llm unavailable"
        return gate(r)
    if a is None:
        if r.regex_value is not None and r.confidence == "medium":
            r.reason = (r.reason + "; " if r.reason else "") + "llm gave no verified answer"
            return gate(r)
        r.value, r.confidence = None, ("low" if r.regex_value is not None else "none")
        r.reason = (r.reason + "; " if r.reason else "") + "llm gave no verified answer"
        return r
    r.llm_value = a.value
    if a.period_end and r.period_end is None:
        r.period_end = a.period_end
    if r.regex_value is None:
        r.value, r.confidence, r.method, r.snippet, r.reason = a.value, "medium", "llm", a.quote, ""
        return gate(r)
    if _same(a.value, r.regex_value):
        r.value, r.confidence, r.method, r.reason = r.regex_value, "high", "regex+llm", ""
        return gate(r)
    alt = next((c for c in cands if _same(c.value, a.value) and not c.weak_section), None)
    if r.confidence == "low" and alt is not None:
        # the regex was torn between candidates and the model picked one of them
        r.value, r.confidence, r.method, r.snippet = alt.value, "medium", "regex+llm", alt.snippet
        r.row_values, r.reason = list(alt.row_values), "llm resolved conflicting regex candidates"
        return gate(r)
    log.info("press: regex %s and llm %s disagree; no signal", r.regex_value, a.value)
    r.reason = f"regex {r.regex_value:g} vs llm {a.value:g}"
    r.value, r.confidence, r.method = None, "none", "disagree"
    return r


# =============================================================================================
# 6. Ground-truth harness
# =============================================================================================
@dataclass
class Sample:
    symbol: str
    cik: int
    accession: str
    period_end: date
    truth: float                    # XBRL EPS for the quarter, as first filed
    tag: str
    derived: bool
    n_releases: int
    prior_year_eps: float | None    # same quarter a year earlier, on this quarter's share basis
    half: str                       # "dev" | "holdout" (by hash of the accession number)
    context: dict = field(default_factory=dict)   # other XBRL numbers, to classify errors


def half_of(accession: str) -> str:
    return "dev" if int(hashlib.sha1(accession.encode()).hexdigest(), 16) % 2 == 0 else "holdout"


def _context(facts: dict, quarters, q) -> dict:
    """Numbers a wrong extraction is likely to have picked up instead."""
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    ctx: dict = {}
    for name, tag in (("basic", "EarningsPerShareBasic"), ("diluted_any", "EarningsPerShareDiluted")):
        for r in ((gaap.get(tag) or {}).get("units") or {}).get("USD/shares") or []:
            if not r.get("start") or r.get("end") != q.period_end.isoformat() or r.get("val") is None:
                continue
            days = (q.period_end - date.fromisoformat(r["start"])).days
            if r.get("accn") != q.accession:
                continue
            if 80 <= days <= 100 and name == "basic":
                ctx["basic"] = float(r["val"])
            elif days > 150 and name == "diluted_any":
                ctx.setdefault("long", []).append(float(r["val"]))
    prev = [k for k in quarters if k.period_end < q.period_end]
    if prev:
        ctx["prev_q"] = prev[-1].eps
    return ctx


def build_sample(client: EdgarClient, symbols: list[str], tickers, n: int, seed: int = 7,
                 start: date = date(2018, 1, 1), progress=None) -> list[Sample]:
    """Up to n historical earnings releases with known answers: one random quarter per company,
    companies in seeded random order. A quarter qualifies when its announcement was matched to
    an item-2.02 8-K (earnings.match_announcements) and XBRL has diluted EPS for it. Reads
    companyfacts and submissions from the cache whatever their age (fetches only if missing)."""
    rng = random.Random(seed)
    order = list(symbols)
    rng.shuffle(order)
    out: list[Sample] = []
    for sym in order:
        if len(out) >= n:
            break
        co = tickers.get(sym)
        if co is None:
            continue
        try:
            facts = client.companyfacts(co.cik, None)
            quarters, splits = quarterly_eps(facts)
            if not quarters:
                continue
            fl = fetch_filings(client, co.cik, start, None)
        except (EdgarError, ValueError, KeyError):
            continue
        match_announcements([q for q in quarters if q.period_end >= start], fl)
        ok = [q for q in quarters if q.source == "8-K" and q.period_end >= start and q.announced
              and q.tag in ("EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted")]
        if not ok:
            continue
        q = rng.choice(ok)
        known = [k for k in quarters if k.period_end < q.period_end and k.filed <= q.announced.date()]
        lag = _lag4(known, q)
        py = None if lag is None else lag.eps / split_factor(splits, lag.filed, q.filed)
        out.append(Sample(sym, co.cik, q.announce_accession, q.period_end, q.eps, q.tag, q.derived,
                          q.n_releases, py, half_of(q.announce_accession), _context(facts, quarters, q)))
        if progress and len(out) % 50 == 0:
            progress(f"  sample: {len(out)}/{n}")
    return out


def classify_error(s: Sample, got: float) -> str:
    t = s.truth
    if abs(abs(got) - abs(t)) <= EPS_TOL:
        return "sign"
    if abs(got - t) <= 0.0151:
        return "derived-q4 rounding (within 1.5c)" if s.derived else "off by a cent"
    if s.derived and abs(got - t) <= 0.05:
        return "derived-q4 mismatch (within 5c)"
    if s.context.get("basic") is not None and abs(got - s.context["basic"]) <= EPS_TOL:
        return "basic instead of diluted"
    if s.prior_year_eps is not None and abs(got - s.prior_year_eps) <= EPS_TOL:
        return "prior-year quarter"
    if any(abs(got - v) <= EPS_TOL for v in s.context.get("long", [])):
        return "year-to-date / full-year column"
    if s.context.get("prev_q") is not None and abs(got - s.context["prev_q"]) <= EPS_TOL:
        return "previous quarter"
    for r in NICE_RATIOS:
        if abs(got * r - t) <= 0.02 or abs(got / r - t) <= 0.02:
            return "share basis (split)"
    return "other (non-GAAP, restated, wrong row)"


def free_gb(path) -> float:
    return shutil.disk_usage(str(path)).free / 1e9


def evaluate(client: EdgarClient, samples: list[Sample], llm=None, use_anchor: bool = True,
             min_confidence: str = "medium", min_free_gb: float = 1.0, progress=None) -> list[dict]:
    """Run the extractor on each sample's exhibit. One result dict per sample:
    status "correct" | "wrong" | "no-answer" | "no-exhibit" | "fetch-error" | "skipped-disk".
    Exhibits are fetched through the client (rate-limited, gzip-cached); fetching stops when
    free disk falls below `min_free_gb` (cached exhibits are still evaluated)."""
    out = []
    for k, s in enumerate(samples):
        row = {"symbol": s.symbol, "accession": s.accession, "period_end": s.period_end.isoformat(),
               "truth": s.truth, "half": s.half, "derived": s.derived, "tag": s.tag,
               "n_releases": s.n_releases, "got": None, "regex_value": None, "confidence": "none",
               "method": "", "reason": "", "snippet": "", "category": ""}
        out.append(row)
        try:
            low_disk = free_gb(client.cache_dir if client.cache_dir.exists() else client.cache_dir.parent) < min_free_gb
            if low_disk:
                probe = EdgarClient(client.cache_dir, cache_only=True)
                got = fetch_exhibit_text(probe, s.cik, s.accession)
            else:
                got = fetch_exhibit_text(client, s.cik, s.accession)
        except EdgarError as e:
            row["status"] = "skipped-disk" if e.status == 0 and "cache-only" in str(e) else "fetch-error"
            row["reason"] = str(e)[:120]
            continue
        if got is None:
            row["status"] = "no-exhibit"
            continue
        text, url = got
        row["url"] = url
        e = extract_eps(text, llm, s.prior_year_eps if use_anchor else None, min_confidence)
        row.update(got=e.value, regex_value=e.regex_value, llm_value=e.llm_value, confidence=e.confidence,
                   method=e.method, reason=e.reason, snippet=e.snippet[:200])
        if e.value is None:
            row["status"] = "no-answer"
            row["category"] = ("nothing found" if e.regex_value is None and e.llm_value is None
                               else "disagree" if e.method == "disagree" else "low confidence")
            if e.regex_value is not None:
                row["would_be"] = "correct" if abs(e.regex_value - s.truth) <= EPS_TOL else "wrong"
        elif abs(e.value - s.truth) <= EPS_TOL:
            row["status"] = "correct"
        else:
            row["status"] = "wrong"
            row["category"] = classify_error(s, e.value)
        if progress and (k + 1) % 25 == 0:
            progress(f"  evaluated {k + 1}/{len(samples)}  ({client.requests} requests, "
                     f"{free_gb(client.cache_dir.parent):.1f} GB free)")
    return out


def _acc(rows: list[dict], tol: float = EPS_TOL) -> dict:
    ans = [r for r in rows if r["status"] in ("correct", "wrong")]
    ok = sum(abs(r["got"] - r["truth"]) <= tol for r in ans)
    return {"n": len(rows), "answered": len(ans), "correct": ok, "accuracy": ok / len(ans) if ans else 0.0}


def summarize(rows: list[dict]) -> dict:
    """coverage = answered / exhibits reachable; accuracy = correct / answered.

    Quarters whose XBRL EPS is reported directly are the clean test. A derived Q4
    (FY - Q1 - Q2 - Q3) is itself an approximation of what the release printed (share counts
    change during the year), so those are scored separately, strictly and within 5 cents."""
    n = len(rows)
    ans = [r for r in rows if r["status"] in ("correct", "wrong")]
    ok = [r for r in ans if r["status"] == "correct"]
    reachable = [r for r in rows if r["status"] not in ("fetch-error", "skipped-disk")]
    by_conf = {}
    for conf in ("high", "medium", "low"):
        a = [r for r in ans if r["confidence"] == conf and not r["derived"]]
        by_conf[conf] = {"answered": len(a), "correct": sum(r["status"] == "correct" for r in a)}
    rep = [r for r in reachable if not r["derived"]]
    der = [r for r in reachable if r["derived"]]
    return {"n": n, "reachable": len(reachable), "answered": len(ans), "correct": len(ok),
            "coverage": len(ans) / len(reachable) if reachable else 0.0,
            "accuracy": len(ok) / len(ans) if ans else 0.0,
            "reported": {**_acc(rep), "coverage": _acc(rep)["answered"] / len(rep) if rep else 0.0},
            "derived_q4": {**_acc(der), "coverage": _acc(der)["answered"] / len(der) if der else 0.0,
                           "within_5c": _acc(der, 0.05)["accuracy"]},
            "by_confidence_reported": by_conf,
            "by_method": dict(Counter(f"{r['method']}:{r['status']}" for r in ans if not r["derived"])),
            "status": dict(Counter(r["status"] for r in rows)),
            "wrong_by_category": dict(Counter(r["category"] for r in rows if r["status"] == "wrong")),
            "no_answer_by_category": dict(Counter(r["category"] for r in rows if r["status"] == "no-answer")),
            "no_answer_regex_would_be": dict(Counter(r.get("would_be", "nothing") for r in rows if r["status"] == "no-answer"))}


__all__ = ["Candidate", "Extraction", "LLMAnswer", "Sample", "find_exhibit", "fetch_exhibit_text",
           "parse_index_headers", "pick_exhibit", "html_to_text", "extract_eps_regex", "extract_eps_llm",
           "extract_eps", "decide_regex", "verify_quote", "llm_excerpt", "find_period_end",
           "build_sample", "evaluate", "summarize", "classify_error", "half_of", "free_gb",
           "PROMPT_VERSION", "EPS_TOL"]
