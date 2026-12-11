"""The arena: a demo-trading game for people who want to join Matthiessen Trading Company.

Recruits sign up with an invite code, get a paper account in a "challenge" (a set of synthetic
price paths revealed one bar at a time on the server's clock), trade, and are ranked on a
leaderboard. Standard library only. See docs/ARENA.md.
"""
import os
import sys

__version__ = "0.1.0"

# The price paths and the Sharpe/PSR maths come from the engine package (`mtc`). Make
# `python3 -m arena` work from the repo root even when PYTHONPATH=engine was not set.
try:
    import mtc  # noqa: F401
except ImportError:  # pragma: no cover - depends on how it is launched
    _engine = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "engine")
    if os.path.isdir(os.path.join(_engine, "mtc")):
        sys.path.append(_engine)
