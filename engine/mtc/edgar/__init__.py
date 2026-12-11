"""SEC EDGAR data: earnings announcements + SUE, and insider (Form 4) purchases.

    from mtc.edgar import EdgarClient, load_tickers, earnings_events, write_sue
    from mtc.edgar import insider_buys, write_insider_buys

See docs/EDGAR.md. All datetimes are naive America/New_York.
"""
from .client import EdgarClient, EdgarError, EdgarNotFound, RateLimiter, filings, to_et
from .earnings import (EarningsEvent, Quarter, compute_sue, detect_splits, earnings_events,
                       match_announcements, quarterly_eps, write_sue)
from .insiders import (InsiderBuy, add_cluster_flags, insider_buys, parse_form4,
                       write_insider_buys)
from .tickers import TickerMap
from .tickers import load as load_tickers

__all__ = ["EdgarClient", "EdgarError", "EdgarNotFound", "RateLimiter", "filings", "to_et",
           "EarningsEvent", "Quarter", "compute_sue", "detect_splits", "earnings_events",
           "match_announcements", "quarterly_eps", "write_sue",
           "InsiderBuy", "add_cluster_flags", "insider_buys", "parse_form4", "write_insider_buys",
           "TickerMap", "load_tickers"]
