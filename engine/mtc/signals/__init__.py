"""Text → signals: fetch news (or import any text), score it with the local models on the Mac
minis, and serve the scores to strategies through ctx.signals() without lookahead.

    from mtc.signals import SignalStore, fetch_news, import_jsonl, score_items
"""
from .news import fetch_news, import_jsonl
from .score import PROMPT_V1, parse_response, score_items
from .store import SignalStore

__all__ = ["SignalStore", "fetch_news", "import_jsonl", "score_items", "parse_response", "PROMPT_V1"]
