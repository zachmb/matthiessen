"""Ticker -> CIK from SEC's company_tickers files.

These files list companies that exist TODAY. Delisted, acquired and bankrupt names are gone,
so any universe built from them has survivorship bias (see docs/EDGAR.md).
"""
from __future__ import annotations

from dataclasses import dataclass

from .client import EdgarClient

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
EXCHANGE_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
# The exchange file folds NYSE American / NYSE Arca into "NYSE"; the longer names are kept in
# case SEC starts spelling them out.
LISTED = {"NYSE", "NASDAQ", "NYSE AMERICAN", "NYSE MKT", "NYSE ARCA"}


def norm(ticker: str) -> str:
    """EDGAR writes share classes with a dash (BRK-B)."""
    return ticker.strip().upper().replace(".", "-").replace("/", "-")


@dataclass(frozen=True)
class Company:
    ticker: str
    cik: int
    name: str
    exchange: str | None


class TickerMap:
    def __init__(self, companies: list[Company]):
        self.by_ticker = {c.ticker: c for c in companies}

    def __len__(self) -> int:
        return len(self.by_ticker)

    def get(self, ticker: str) -> Company | None:
        return self.by_ticker.get(norm(ticker))

    def cik(self, ticker: str) -> int:
        c = self.get(ticker)
        if c is None:
            raise KeyError(f"{ticker}: not in SEC's current ticker list (delisted or misspelled?)")
        return c.cik

    def listed(self) -> list[Company]:
        """Companies on NYSE / Nasdaq / NYSE American (drops OTC, CBOE and unknown)."""
        return [c for c in self.by_ticker.values() if (c.exchange or "").upper() in LISTED]


def parse(tickers_json: dict | None, exchange_json: dict | None) -> TickerMap:
    out: dict[str, Company] = {}
    for row in (tickers_json or {}).values():
        t = norm(row["ticker"])
        out[t] = Company(t, int(row["cik_str"]), row.get("title", ""), None)
    if exchange_json:
        f = {name: i for i, name in enumerate(exchange_json["fields"])}
        for row in exchange_json["data"]:
            t = norm(row[f["ticker"]])
            out[t] = Company(t, int(row[f["cik"]]), row[f["name"]], row[f["exchange"]])
    return TickerMap(list(out.values()))


def load(client: EdgarClient, max_age: float = 7 * 86400.0) -> TickerMap:
    return parse(client.get_json(TICKERS_URL, max_age), client.get_json(EXCHANGE_URL, max_age))
