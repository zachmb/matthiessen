"""Insider open-market purchases from Form 4 filings.

  insider_buys(client, symbol, cik, start, end, max_filings) -> [InsiderBuy]
  add_cluster_flags(buys)             ≥ 2 distinct insiders buying within 30 days, point-in-time
  write_insider_buys(store, buys)     -> SignalStore, kind "insider_buy"

Only non-derivative transactions with code "P" (open-market or private purchase) count.
Grants (A), option exercises (M), sales (S), gifts (G), tax withholding (F) are ignored.
One Form 4 XML is one HTTP request, so callers cap filings per company and give a date range.
All datetimes are naive America/New_York.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .client import EdgarClient, EdgarNotFound, archive_url, filings as fetch_filings


@dataclass
class InsiderBuy:
    symbol: str
    cik: int
    accession: str
    accepted: datetime            # naive ET
    value: float                  # dollars bought in this filing
    shares: float
    price: float                  # share-weighted average
    owners: list[dict] = field(default_factory=list)
    first_trade: str = ""
    last_trade: str = ""
    n_trades: int = 0
    cluster: bool = False
    n_insiders_30d: int = 1

    @property
    def is_officer(self) -> bool:
        return any(o["is_officer"] for o in self.owners)

    @property
    def is_director(self) -> bool:
        return any(o["is_director"] for o in self.owners)

    @property
    def is_ten_pct(self) -> bool:
        return any(o["is_ten_pct"] for o in self.owners)


def _text(node, path: str) -> str:
    el = node.find(path) if node is not None else None
    return (el.text or "").strip() if el is not None else ""


def _flag(node, path: str) -> bool:
    return _text(node, path).lower() in ("1", "true")


def _num(node, path: str) -> float:
    try:
        return float(_text(node, path))
    except ValueError:
        return 0.0


def parse_form4(xml_text: str) -> dict:
    """Form 4 ownership XML -> {issuer_cik, symbol, owners: [...], transactions: [...]}.
    Transactions are the non-derivative ones only, every code; filter with purchases()."""
    root = ET.fromstring(xml_text.strip())
    owners = []
    for o in root.findall("reportingOwner"):
        rel = o.find("reportingOwnerRelationship")
        owners.append({"name": _text(o, "reportingOwnerId/rptOwnerName"),
                       "cik": _text(o, "reportingOwnerId/rptOwnerCik").lstrip("0"),
                       "is_director": _flag(rel, "isDirector"), "is_officer": _flag(rel, "isOfficer"),
                       "is_ten_pct": _flag(rel, "isTenPercentOwner"),
                       "title": _text(rel, "officerTitle")})
    txs = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        shares = _num(t, "transactionAmounts/transactionShares/value")
        price = _num(t, "transactionAmounts/transactionPricePerShare/value")
        txs.append({"code": _text(t, "transactionCoding/transactionCode").upper(),
                    "date": _text(t, "transactionDate/value")[:10],
                    "security": _text(t, "securityTitle/value"),
                    "shares": shares, "price": price, "value": shares * price,
                    "acquired": _text(t, "transactionAmounts/transactionAcquiredDisposedCode/value").upper(),
                    "ownership": _text(t, "ownershipNature/directOrIndirectOwnership/value").upper()})
    cik = _text(root, "issuer/issuerCik").lstrip("0")
    return {"issuer_cik": int(cik) if cik.isdigit() else None,
            "symbol": _text(root, "issuer/issuerTradingSymbol").upper(),
            "document_type": _text(root, "documentType"), "owners": owners, "transactions": txs}


def purchases(parsed: dict) -> list[dict]:
    """Open-market purchases: code P, acquired, with a real price."""
    return [t for t in parsed["transactions"]
            if t["code"] == "P" and t["acquired"] in ("A", "") and t["shares"] > 0 and t["price"] > 0]


def form4_xml_url(client: EdgarClient, cik: int, filing: dict) -> str | None:
    """URL of the raw ownership XML. The submissions API names the styled view
    ('xslF345X06/form4.xml'); the raw file is the same name without the xsl directory. When
    there is no usable name, fall back to the filing's index.json and pick the .xml."""
    doc = filing.get("primary_doc") or ""
    if doc.lower().endswith(".xml"):
        return archive_url(cik, filing["accession"], doc.rsplit("/", 1)[-1])
    try:
        idx = client.get_json(archive_url(cik, filing["accession"], "index.json"))
    except EdgarNotFound:
        return None
    for item in idx.get("directory", {}).get("item", []):
        if item.get("name", "").lower().endswith(".xml"):
            return archive_url(cik, filing["accession"], item["name"])
    return None


def select_form4(filings: list[dict], start: date | None = None, end: date | None = None,
                 max_filings: int | None = 200) -> list[dict]:
    """Form 4 filings accepted in [start, end], oldest first; the most recent `max_filings`."""
    rows = [f for f in filings if f["form"] == "4" and f["accepted"]
            and (start is None or f["accepted"].date() >= start)
            and (end is None or f["accepted"].date() <= end)]
    rows.sort(key=lambda f: f["accepted"])
    return rows[-max_filings:] if max_filings else rows


def buy_from_filing(symbol: str, cik: int, filing: dict, xml_text: str) -> InsiderBuy | None:
    try:
        parsed = parse_form4(xml_text)
    except ET.ParseError:
        return None
    if parsed["issuer_cik"] is not None and parsed["issuer_cik"] != int(cik):
        return None            # this company is the reporting owner of someone else's stock
    buys = purchases(parsed)
    shares = sum(t["shares"] for t in buys)
    value = sum(t["value"] for t in buys)
    if not buys or value <= 0:
        return None
    dates = sorted(t["date"] for t in buys if t["date"])
    return InsiderBuy(symbol.upper(), int(cik), filing["accession"], filing["accepted"], value, shares,
                      value / shares, parsed["owners"], dates[0] if dates else "",
                      dates[-1] if dates else "", len(buys))


def insider_buys(client: EdgarClient, symbol: str, cik: int, start: date | None = None,
                 end: date | None = None, max_filings: int | None = 200,
                 filings_max_age: float | None = 86400.0) -> list[InsiderBuy]:
    """Fetch and parse a company's Form 4s; returns the ones with purchases, oldest first,
    cluster flags set."""
    out = []
    for f in select_form4(fetch_filings(client, cik, start, filings_max_age), start, end, max_filings):
        url = form4_xml_url(client, cik, f)
        if url is None:
            continue
        try:
            buy = buy_from_filing(symbol, cik, f, client.get_text(url))
        except EdgarNotFound:
            continue
        if buy is not None:
            out.append(buy)
    return add_cluster_flags(out)


def add_cluster_flags(buys: list[InsiderBuy], window_days: int = 30, min_insiders: int = 2) -> list[InsiderBuy]:
    """Mark a buy as a cluster when, counting it and the buys of the same symbol accepted in
    the `window_days` before it, at least `min_insiders` distinct filers bought (a filer is the first reporting owner on the
    form, so a jointly filed Form 4 counts once). Only earlier
    filings count, so the flag is what was knowable when the filing arrived."""
    buys.sort(key=lambda b: (b.symbol, b.accepted, b.accession))
    # One filing = one buyer: joint filers (a fund and its manager) are the same money.
    who = lambda b: (b.owners[0]["cik"] or b.owners[0]["name"]) if b.owners else b.accession
    for i, b in enumerate(buys):
        people = {who(b)}
        for prior in reversed(buys[:i]):
            if prior.symbol != b.symbol or b.accepted - prior.accepted > timedelta(days=window_days):
                break
            people.add(who(prior))
        b.n_insiders_30d, b.cluster = len(people), len(people) >= min_insiders
    return buys


def write_insider_buys(store, buys, latency_minutes: float = 5) -> int:
    """One "insider_buy" signal per (symbol, filing): value = dollars purchased,
    ts = acceptance time + latency."""
    for b in buys:
        o = b.owners[0] if b.owners else {}
        store.add_signal(
            f"form4:{b.cik}:{b.accession}", b.symbol, "insider_buy",
            b.accepted + timedelta(minutes=latency_minutes), b.value,
            {"owner": "; ".join(x["name"] for x in b.owners), "title": o.get("title", ""),
             "is_officer": b.is_officer, "is_director": b.is_director, "is_ten_pct": b.is_ten_pct,
             "shares": b.shares, "price": round(b.price, 4), "n_trades": b.n_trades,
             "first_trade": b.first_trade, "last_trade": b.last_trade,
             "cluster": b.cluster, "n_insiders_30d": b.n_insiders_30d,
             "accession": b.accession, "accepted": b.accepted.isoformat(sep=" ")},
            model="edgar", prompt_version="v1", commit=False)
    store.commit()
    return len(buys)
