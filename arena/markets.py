"""Where prices come from.

`ReplaySource` (the default) serves a challenge's synthetic price paths one bar at a time on
the server's clock. The paths are built from `mtc.data.synthetic` with a secret seed and
stored when the challenge is created. Nobody can read a bar before its time: every read goes
through `ReplaySource.bars`, which refuses any index past the current one.

`AlpacaLiveSource` is a stub for real quotes (Alpaca's free IEX feed). It is off unless the
APCA keys are set, and it is not wired to challenges in v1.
"""
from __future__ import annotations

import json
import math
import os
import random
import urllib.error
import urllib.parse
import urllib.request

from mtc.data import synthetic

STOCKS = ["A", "B", "C", "D", "E", "F", "G", "H"]      # tradable; shown as "Stock A" ...
INDEX = "INDEX"                                          # equal-weight average; display only
SYMBOLS = STOCKS + [INDEX]
MIN_DAYS, MAX_DAYS = 20, 2520

ROLES = ["steady_trend", "momentum", "mean_revert", "jumpy", "pair_lead", "pair_follow", "high_beta", "random_walk"]


class FutureBarError(Exception):
    """Someone asked for a bar that has not happened yet."""


# ---- the clock ---------------------------------------------------------------------------

def current_index(ch, now: float) -> int:
    """Index of the newest visible bar: -1 before the start, days-1 once the last bar is out."""
    if now < ch["start_ts"]:
        return -1
    return min(ch["days"] - 1, int((now - ch["start_ts"]) // ch["seconds_per_day"]))


def end_ts(ch) -> float:
    return ch["start_ts"] + ch["days"] * ch["seconds_per_day"]


def status(ch, now: float) -> str:
    if now < ch["start_ts"]:
        return "upcoming"
    return "ended" if now >= end_ts(ch) else "live"


def next_bar_at(ch, now: float) -> float | None:
    """When the next bar (or the final bell) arrives; None once the challenge has ended."""
    if now < ch["start_ts"]:
        return ch["start_ts"]
    if now >= end_ts(ch):
        return None
    return ch["start_ts"] + (current_index(ch, now) + 1) * ch["seconds_per_day"]


# ---- making the paths ----------------------------------------------------------------------

def _logpath(seed: int, days: int, vol: float, kappa: float = 0.0, drift: float = 0.0) -> list[float]:
    """Log price relative to the start, one value per day, from the engine's generator."""
    bars = synthetic("X", days=days, seed=seed, price=100.0, vol=vol, kappa=kappa, drift=drift)
    return [math.log(b.close / 100.0) for b in bars]


def _steps(path: list[float]) -> list[float]:
    return [b - a for a, b in zip([0.0] + path[:-1], path)]


def generate(seed: int, days: int) -> tuple[dict[str, list[tuple[float, float, float, float]]], dict]:
    """Build one challenge: {symbol: [(open, high, low, close), ...]} and the reveal notes.

    Every stock is a market factor times a beta, plus its own part. Which letter gets which
    behaviour is shuffled by the seed, so the letters carry no information between challenges.
    """
    if not (MIN_DAYS <= days <= MAX_DAYS):
        raise ValueError(f"days must be between {MIN_DAYS} and {MAX_DAYS}")
    rng = random.Random(seed)
    sub = lambda: rng.getrandbits(48)       # noqa: E731 - a fresh seed for each engine path
    market = _logpath(sub(), days, vol=0.14, drift=0.05)
    letters = STOCKS[:]
    rng.shuffle(letters)
    who = dict(zip(ROLES, letters))
    logs: dict[str, list[float]] = {}
    notes: dict[str, dict] = {}

    def put(role: str, beta: float, own: list[float], text: str, **params):
        logs[who[role]] = [beta * m + x for m, x in zip(market, own)]
        notes[who[role]] = {"symbol": who[role], "process": role, "market_beta": round(beta, 2),
                            "params": params, "text": text}

    drift = rng.uniform(0.25, 0.40) * rng.choice([1, 1, -1])
    put("steady_trend", 0.8, _logpath(sub(), days, vol=0.16, drift=drift),
        "A random walk with a steady drift. Buying (or shorting) and holding was the whole trade.",
        vol=0.16, drift=round(drift, 3))

    # momentum: the drift flips sign every 30-70 days, so recent returns predict the next ones
    own, sign, regimes = [], rng.choice([1, -1]), []
    while len(own) < days:
        n = min(rng.randint(30, 70), days - len(own))
        own += _steps(_logpath(sub(), n, vol=0.20, drift=sign * 0.9))
        regimes.append({"days": n, "drift": sign * 0.9})
        sign = -sign
    put("momentum", 0.6, _cumsum(own),
        "The drift flips between strongly up and strongly down every 30 to 70 days. Following the "
        "recent trend made money; fading it lost.", vol=0.20, regimes=regimes)

    kappa = rng.uniform(30, 50)
    put("mean_revert", 0.3, _logpath(sub(), days, vol=0.35, kappa=kappa),
        "Mean-reverting (an Ornstein-Uhlenbeck process in log price). Buying dips and selling rallies "
        "made money; chasing moves lost.", vol=0.35, kappa=round(kappa, 1),
        half_life_days=round(252 * math.log(2) / kappa, 1))

    own, jumps = _steps(_logpath(sub(), days, vol=0.18)), 0
    for t in range(days):
        if rng.random() < 0.035:
            own[t] += rng.gauss(0, 0.07)
            jumps += 1
    put("jumpy", 0.7, _cumsum(own),
        "A random walk with rare large jumps of either sign and no drift. There was no edge here, only "
        "tail risk: a big position could be badly hurt overnight.", vol=0.18, jump_prob=0.035, jump_sd=0.07, jumps=jumps)

    common = _logpath(sub(), days, vol=0.24)
    hedge, kap = round(rng.uniform(0.6, 1.4), 2), rng.uniform(40, 60)
    spread = _logpath(sub(), days, vol=0.12, kappa=kap)
    put("pair_lead", 1.0, common,
        f"One half of a cointegrated pair with Stock {who['pair_follow']}.", vol=0.24)
    logs[who["pair_follow"]] = [hedge * x + s for x, s in zip(logs[who["pair_lead"]], spread)]
    notes[who["pair_follow"]] = {
        "symbol": who["pair_follow"], "process": "pair_follow", "market_beta": round(hedge, 2),
        "params": {"hedge_ratio": hedge, "spread_vol": 0.12, "spread_kappa": round(kap, 1),
                   "spread_half_life_days": round(252 * math.log(2) / kap, 1)},
        "text": f"log(Stock {who['pair_follow']}) - {hedge} x log(Stock {who['pair_lead']}) is mean-reverting. Each "
                "stock alone looks like a random walk, but the spread between them could be traded."}

    put("high_beta", 1.8, _logpath(sub(), days, vol=0.10),
        "Mostly the index with 1.8 times the leverage. No edge of its own.", vol=0.10)
    put("random_walk", 0.5, _logpath(sub(), days, vol=0.28),
        "A plain random walk with no drift. Any pattern you saw here was noise.", vol=0.28)

    paths: dict[str, list[tuple[float, float, float, float]]] = {}
    starts = {}
    for sym in STOCKS:
        p0 = starts[sym] = round(rng.uniform(20, 200), 2)
        out, prev = [], p0
        for t in range(days):
            c = p0 * math.exp(logs[sym][t])
            o = prev * math.exp(rng.gauss(0, 0.004))        # overnight gap: the open is not the last close
            h = max(o, c) * (1 + abs(rng.gauss(0, 0.005)))
            lo = min(o, c) * (1 - min(0.5, abs(rng.gauss(0, 0.005))))
            out.append((round(o, 2), round(h, 2), round(max(lo, 0.01), 2), round(c, 2)))
            prev = c
        paths[sym] = out
    paths[INDEX] = [tuple(round(100 * sum(paths[s][t][k] / starts[s] for s in STOCKS) / len(STOCKS), 2) for k in range(4))
                    for t in range(days)]
    reveal = {
        "seed": str(seed),
        "market": {"vol": 0.14, "drift": 0.05, "text": "Every stock is a common market factor times a beta, plus its own part."},
        "stocks": [notes[s] for s in STOCKS],
        "pair": {"lead": who["pair_lead"], "follow": who["pair_follow"], "hedge_ratio": hedge},
        "index": "The index is the equal-weighted average of the eight stocks, starting at 100.",
    }
    return paths, reveal


def _cumsum(steps: list[float]) -> list[float]:
    out, total = [], 0.0
    for s in steps:
        total += s
        out.append(total)
    return out


# ---- sources -------------------------------------------------------------------------------

class PriceSource:
    """What the trading code needs from a market: symbols, the clock, and bars up to now."""

    def tradable(self) -> list[str]:
        raise NotImplementedError

    def current_index(self, now: float) -> int:
        raise NotImplementedError

    def bars(self, now: float, start: int = 0) -> dict[str, list[tuple]]:
        raise NotImplementedError


class ReplaySource(PriceSource):
    """A stored challenge replayed on the clock."""

    def __init__(self, ch, paths: dict[str, list[tuple]]):
        self.ch, self._paths = ch, paths

    def tradable(self) -> list[str]:
        return STOCKS

    def current_index(self, now: float) -> int:
        return current_index(self.ch, now)

    def bars(self, now: float, start: int = 0, end: int | None = None) -> dict[str, list[tuple]]:
        """Bars start..end (default: the current one). Refuses anything past the current bar."""
        cur = self.current_index(now)
        if start < 0:
            raise ValueError("start must be 0 or more")
        if start > cur or (end is not None and end > cur):
            raise FutureBarError("that bar has not happened yet")
        stop = cur if end is None else end
        return {sym: path[start:stop + 1] for sym, path in self._paths.items()}

    def bar(self, symbol: str, idx: int, now: float) -> tuple:
        if idx > self.current_index(now) or idx < 0:
            raise FutureBarError("that bar has not happened yet")
        return self._paths[symbol][idx]


class AlpacaLiveSource(PriceSource):
    """Stub: latest real prices from Alpaca's IEX feed, for a future live paper mode.

    Disabled unless APCA_API_KEY_ID and APCA_API_SECRET_KEY are set. Not used by any
    challenge in v1. Before showing real-time quotes on a public page, check Alpaca's market
    data agreement and the exchange display rules: redistribution of real-time data to
    non-subscribers is restricted, and a delayed or members-only display may be required.
    """

    URL = "https://data.alpaca.markets/v2/stocks/bars/latest"

    def __init__(self, symbols: list[str], key: str | None = None, secret: str | None = None):
        self.symbols = [s for s in symbols if s.isalpha() and s.isupper() and len(s) <= 5]
        self.key = key or os.environ.get("APCA_API_KEY_ID")
        self.secret = secret or os.environ.get("APCA_API_SECRET_KEY")

    @property
    def enabled(self) -> bool:
        return bool(self.key and self.secret)

    def tradable(self) -> list[str]:
        return self.symbols

    def latest(self, opener=urllib.request.urlopen) -> dict[str, tuple]:
        """{symbol: (open, high, low, close)} of the latest minute bar."""
        if not self.enabled:
            raise RuntimeError("live prices are disabled: set APCA_API_KEY_ID and APCA_API_SECRET_KEY")
        query = urllib.parse.urlencode({"symbols": ",".join(self.symbols), "feed": "iex"})
        req = urllib.request.Request(f"{self.URL}?{query}", headers={
            "APCA-API-KEY-ID": self.key, "APCA-API-SECRET-KEY": self.secret, "Accept": "application/json"})
        with opener(req, timeout=10) as resp:
            data = json.loads(resp.read(1_000_000))
        return {s: (float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"])) for s, b in data.get("bars", {}).items()
                if s in self.symbols}
