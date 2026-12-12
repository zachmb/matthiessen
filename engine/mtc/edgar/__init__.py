"""SEC EDGAR data: earnings announcements + SUE, and insider (Form 4) purchases.

    from mtc.edgar import EdgarClient, load_tickers, earnings_events, write_sue
    from mtc.edgar import insider_buys, write_insider_buys
    from mtc.edgar import revenue_events, write_revenue          # SURGE / revenue growth surprise

See docs/EDGAR.md. All datetimes are naive America/New_York.
"""
from .client import (EdgarCacheMiss, EdgarClient, EdgarError, EdgarNotFound, RateLimiter,
                     compact_cache, filings, to_et)
from .earnings import (EarningsEvent, Quarter, compute_sue, detect_splits, earnings_events,
                       match_announcements, quarterly_eps, write_sue)
from .insiders import (InsiderBuy, add_cluster_flags, insider_buys, parse_form4,
                       write_insider_buys)
from .revenue import (REVENUE_TAGS, RevenueEvent, RevQuarter, align_announcements, compute_surge,
                      quarterly_revenue, revenue_events, write_revenue)
from .textchange import (extract_sections, html_to_text, score_company, similarity,
                         write_rows as write_text_change)
from .tickers import TickerMap
from .tickers import load as load_tickers

__all__ = ["EdgarClient", "EdgarError", "EdgarNotFound", "EdgarCacheMiss", "RateLimiter", "filings",
           "to_et", "compact_cache",
           "EarningsEvent", "Quarter", "compute_sue", "detect_splits", "earnings_events",
           "match_announcements", "quarterly_eps", "write_sue",
           "InsiderBuy", "add_cluster_flags", "insider_buys", "parse_form4", "write_insider_buys",
           "REVENUE_TAGS", "RevenueEvent", "RevQuarter", "align_announcements", "compute_surge",
           "quarterly_revenue", "revenue_events", "write_revenue",
           "extract_sections", "html_to_text", "score_company", "similarity", "write_text_change",
           "TickerMap", "load_tickers"]
