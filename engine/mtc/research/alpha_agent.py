"""The alpha miner: a local model proposes signal formulas, the machine tests them honestly.

The loop (mine):
  1. Show the model the formula language (alpha_dsl), a few known factors, and the best and
     worst results so far. Ask for N new hypotheses as JSON, each with an economic rationale.
  2. Validate every formula with the DSL (nothing the model writes is ever executed), drop
     repeats of ideas already in the log, and test the rest on TRAIN with
     factors.factor_test, net of spread costs.
  3. Candidates that pass the train thresholds are tested once on VALIDATION.
  4. Every attempt, valid or not, goes in the research log (SQLite, state/alpha.db). The log
     IS the trial count: the report deflates the best validation Sharpe by the total number
     of formulas ever tested, by anyone.

Data is cut into three parts by date, fixed the first time a log is used and stored in it:
  TRAIN       start .. validation_start         the miner searches here
  VALIDATION  validation_start .. holdout_start promoted candidates only, once each
  HOLDOUT     holdout_start .. end              LOCKED
The miner never evaluates on HOLDOUT: evaluate_formula cuts the panel off at the end of the
requested split before any formula is computed, and refuses split="holdout". Only
holdout_evaluate() (the `mtc alpha-holdout ID` command) can read it. It writes a permanent
row per test and refuses an idea that was already tested, so nobody can iterate on holdout.

evaluate_formula(source, formula, split, params, splits) is a pure function of JSON-friendly
arguments when `source` is a prices directory, so it can run in a process pool here or be
wrapped as a cluster job kind later.
"""
from __future__ import annotations

import getpass
import json
import math
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import alpha_dsl as D
from . import factors as F
from . import stats as S

PROMPT_VERSION = "v1"

# What defines a trial (same formula under different settings is a different trial) ...
EVAL_DEFAULTS = {"hold": 5, "quantiles": 5, "cost": "cs", "min_price": 5.0, "min_dv": 1e6,
                 "rank_lo": None, "rank_hi": None, "min_history": 260, "min_names": 20}
# ... the split sizes (used once, when a log is created) ...
SPLIT_DEFAULTS = {"validation_years": 1.5, "holdout_years": 1.5}
# ... and the bar a candidate must clear on TRAIN before it may touch VALIDATION.
GATE_DEFAULTS = {"min_t": 3.0, "max_turnover": 1.5, "min_monotone": 0.6}
DEFAULT_PARAMS = {**EVAL_DEFAULTS, **SPLIT_DEFAULTS, **GATE_DEFAULTS}

SPLITS = ("train", "validation", "holdout")


class HoldoutError(RuntimeError):
    """The holdout is locked, or this idea has already had its one holdout test."""


def full_params(params: dict | None) -> dict:
    p = dict(DEFAULT_PARAMS)
    for k, v in (params or {}).items():
        if k not in p:
            raise ValueError(f"unknown parameter {k!r}; known: {sorted(p)}")
        p[k] = v
    return p


def params_key(params: dict | None) -> str:
    p = full_params(params)
    return json.dumps({k: p[k] for k in sorted(EVAL_DEFAULTS)}, sort_keys=True)


# ---- data split --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Splits:
    validation_start: str               # ISO date: first VALIDATION day
    holdout_start: str                  # ISO date: first HOLDOUT day

    def bounds(self, dates: np.ndarray, split: str) -> tuple[int, int]:
        """Row range [lo, hi) of a split in a panel's dates."""
        if split not in SPLITS:
            raise ValueError(f"split must be one of {SPLITS}, got {split!r}")
        v = int(np.searchsorted(dates, np.datetime64(self.validation_start)))
        h = int(np.searchsorted(dates, np.datetime64(self.holdout_start)))
        return {"train": (0, v), "validation": (v, h), "holdout": (h, len(dates))}[split]

    def as_dict(self) -> dict:
        return {"validation_start": self.validation_start, "holdout_start": self.holdout_start}


def make_splits(dates: np.ndarray, validation_years: float = 1.5, holdout_years: float = 1.5) -> Splits:
    end = dates[-1].astype("datetime64[D]")
    h = end - np.timedelta64(int(round(365.25 * holdout_years)), "D")
    v = h - np.timedelta64(int(round(365.25 * validation_years)), "D")
    return Splits(str(v), str(h))


def _as_splits(splits) -> Splits:
    return splits if isinstance(splits, Splits) else Splits(splits["validation_start"], splits["holdout_start"])


def truncate(panel: F.Panel, hi: int) -> F.Panel:
    """The panel's first hi rows: what was knowable before row hi."""
    return F.Panel(panel.dates[:hi], panel.symbols, panel.O[:hi], panel.H[:hi], panel.L[:hi],
                   panel.C[:hi], panel.V[:hi])


# ---- evaluation --------------------------------------------------------------------------------

_PANELS: dict = {}                      # prices_dir -> Panel (one load per worker process)
_MASKS: dict = {}                       # (id(close array), rows, params) -> (array, universe mask)


def _panel(source) -> F.Panel:
    if isinstance(source, F.Panel):
        return source
    key = str(source)
    if key not in _PANELS:
        _PANELS.clear()
        _PANELS[key] = F.load_panel(key)
    return _PANELS[key]


def _mask(sub: F.Panel, p: dict) -> np.ndarray:
    base = sub.C.base if sub.C.base is not None else sub.C
    key = (id(base), len(sub.dates), params_key(p))
    if key not in _MASKS:
        if len(_MASKS) > 4:
            _MASKS.clear()
        # keeping `base` alive in the cache means its id cannot be reused by another panel
        _MASKS[key] = (base, F.universe_mask(sub, p["min_price"], p["min_dv"], p["rank_lo"],
                                             p["rank_hi"], min_history=p["min_history"]))
    return _MASKS[key][1]


def _monotone(q: list) -> float:
    """Spearman correlation between quantile number and its mean return (1 = perfectly ordered)."""
    q = np.asarray(q, dtype=float)
    if len(q) < 3 or np.isnan(q).any():
        return float("nan")
    r = q.argsort().argsort().astype(float)
    i = np.arange(len(q), dtype=float)
    if r.std() == 0:
        return 0.0
    return float(np.corrcoef(i, r)[0, 1])


def _run_test(sub: F.Panel, formula: str, lo: int, p: dict) -> dict:
    """Score `formula` on `sub` (already cut off at the split's end) and run the quantile test
    on rebalance days >= row lo. Tests patch this to check which dates the miner sees."""
    score = D.evaluate(formula, sub)
    cost = p["cost"] if p["cost"] == "cs" else float(p["cost"])
    r = F.factor_test(sub, score, _mask(sub, p), int(p["hold"]), int(p["quantiles"]), cost,
                      min_names=int(p["min_names"]), name=formula, offset=max(lo - 1, 0))
    s, n = r.stats, len(r.periods)
    if n < 3:
        raise ValueError(f"only {n} rebalance(s) had enough names; universe too small or formula mostly nan")
    net, gross = s["net"], s["gross"]
    return {
        "n": n, "first": str(r.periods[0]), "last": str(r.periods[-1]),
        "net_sharpe": net["sharpe"], "net_t": net["t"], "net_ann": net["ann_ret"],
        "max_dd": net.get("max_dd", float("nan")),
        "gross_sharpe": gross["sharpe"], "gross_t": gross["t"],
        "ic": s["ic_mean"], "ic_t": s["ic_t"], "turnover": s["turnover"], "cost_bps": s["cost_bps"],
        "names": s["names"], "quantile_ann": s["quantile_ann"], "monotone": _monotone(s["quantile_ann"]),
        "dates": [str(d) for d in r.periods], "series": [float(x) for x in r.ls_net],
    }


def evaluate_formula(source, formula: str, split: str = "train", params: dict | None = None,
                     splits=None, _holdout_ok: bool = False) -> dict:
    """Test one formula on one split, net of costs. Returns a JSON-friendly dict of stats
    (net_sharpe, net_t, ic, turnover, quantile_ann, monotone, ...) plus the per-rebalance net
    long-short returns ("dates", "series").

    source: a factors.Panel, or a prices directory (loaded once per process and cached).
    splits: a Splits or {"validation_start", "holdout_start"}; computed from the data when None
            (the miner always passes the ones stored in the research log).
    The panel is cut at the END of the requested split before the formula is computed, so a
    train evaluation cannot see validation or holdout days. split="holdout" raises HoldoutError
    here; use holdout_evaluate()."""
    p = full_params(params)
    if split == "holdout" and not _holdout_ok:
        raise HoldoutError("the holdout is locked: use `mtc alpha-holdout ID` (once per idea)")
    panel = _panel(source)
    sp = _as_splits(splits) if splits is not None else make_splits(
        panel.dates, p["validation_years"], p["holdout_years"])
    lo, hi = sp.bounds(panel.dates, split)
    if hi - lo < 3 * int(p["hold"]) + 3:
        raise ValueError(f"the {split} split has only {hi - lo} days of data")
    out = _run_test(truncate(panel, hi), formula, lo, p)
    out["split"] = split
    return out


def _eval_job(args):
    source, formula, split, params, splits = args
    try:
        return evaluate_formula(source, formula, split, params, splits), None
    except HoldoutError:
        raise
    except Exception as e:               # one bad formula must not stop the round
        return None, f"{type(e).__name__}: {e}"


def evaluate_many(source, formulas: list[str], split: str, params: dict, splits: Splits,
                  workers: int = 0) -> list[tuple]:
    """[(stats | None, error | None)] in order. Uses a process pool when workers > 1 and
    source is a prices directory (each worker loads the panel once)."""
    jobs = [(source, f, split, params, splits.as_dict()) for f in formulas]
    if workers > 1 and len(jobs) > 1 and not isinstance(source, F.Panel):
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
            return list(pool.map(_eval_job, jobs))
    return [_eval_job(j) for j in jobs]


def passes_gate(train: dict, params: dict | None = None) -> tuple[bool, str]:
    """May this candidate be tested on validation? (ok, reason)"""
    p = full_params(params)
    q = train.get("quantile_ann") or []
    checks = [
        (_num(train.get("net_t")) >= p["min_t"], f"net t {_num(train.get('net_t')):.1f} < {p['min_t']:g}"),
        (_num(train.get("turnover"), 9.0) <= p["max_turnover"],
         f"turnover {_num(train.get('turnover'), 9.0):.0%} > {p['max_turnover']:.0%}"),
        (_num(train.get("monotone")) >= p["min_monotone"] and len(q) >= 2 and q[-1] > q[0],
         f"quantiles not monotone enough ({_num(train.get('monotone')):.2f} < {p['min_monotone']:g})"),
    ]
    fails = [why for ok, why in checks if not ok]
    return (not fails, "; ".join(fails))


def _num(x, default: float = float("-inf")) -> float:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(x) else x


# ---- research log ------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT, round INTEGER, name TEXT,
  formula TEXT NOT NULL, canonical TEXT, params TEXT, rationale TEXT, who_loses TEXT,
  expected_sign INTEGER, model TEXT, prompt_version TEXT, member TEXT,
  valid INTEGER NOT NULL, duplicate_of INTEGER, error TEXT,
  train TEXT, train_series TEXT, promoted INTEGER NOT NULL DEFAULT 0,
  validation TEXT, validation_series TEXT, created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS attempts_canon ON attempts (canonical, params);
CREATE TABLE IF NOT EXISTS holdout (
  id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id INTEGER NOT NULL UNIQUE,
  canonical TEXT NOT NULL, params TEXT NOT NULL, formula TEXT NOT NULL, stats TEXT NOT NULL,
  n_trials INTEGER NOT NULL, n_holdout_tests INTEGER NOT NULL, member TEXT, created TEXT NOT NULL,
  UNIQUE (canonical, params));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS holdout_no_update BEFORE UPDATE ON holdout
  BEGIN SELECT RAISE(ABORT, 'holdout records are permanent'); END;
CREATE TRIGGER IF NOT EXISTS holdout_no_delete BEFORE DELETE ON holdout
  BEGIN SELECT RAISE(ABORT, 'holdout records are permanent'); END;
CREATE TRIGGER IF NOT EXISTS attempts_no_delete BEFORE DELETE ON attempts
  BEGIN SELECT RAISE(ABORT, 'the research log is append-only'); END;
"""
_JSON_COLS = ("train", "train_series", "validation", "validation_series")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def whoami() -> str:
    return os.environ.get("MTC_MEMBER") or getpass.getuser()


class ResearchLog:
    """Append-only record of every formula anyone has tried. One file, shared by the firm."""

    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=60)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # -- splits: fixed at first use so the holdout never slides into the search data --
    def splits(self, dates: np.ndarray, params: dict | None = None) -> Splits:
        row = self.db.execute("SELECT value FROM meta WHERE key='splits'").fetchone()
        if row is None:
            p = full_params(params)
            sp = make_splits(dates, p["validation_years"], p["holdout_years"])
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('splits', ?)",
                                (json.dumps(sp.as_dict()),))
            row = self.db.execute("SELECT value FROM meta WHERE key='splits'").fetchone()
        sp = _as_splits(json.loads(row["value"]))
        lo, hi = sp.bounds(dates, "train")
        if hi < 60 or sp.bounds(dates, "validation")[1] <= hi:
            raise ValueError(
                f"this research log's splits (validation from {sp.validation_start}, holdout from "
                f"{sp.holdout_start}) don't fit the data ({dates[0]}..{dates[-1]}): train would have "
                f"{hi} days. Use the dataset the log was created with, or a different --db.")
        return sp

    def stored_splits(self) -> Splits | None:
        row = self.db.execute("SELECT value FROM meta WHERE key='splits'").fetchone()
        return _as_splits(json.loads(row["value"])) if row else None

    # -- attempts --
    def add(self, formula: str, valid: bool, *, run=None, round=None, name=None, canonical=None,
            params=None, rationale=None, who_loses=None, expected_sign=None, model=None,
            prompt_version=None, member=None, duplicate_of=None, error=None) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO attempts (run, round, name, formula, canonical, params, rationale, who_loses,"
                " expected_sign, model, prompt_version, member, valid, duplicate_of, error, created)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run, round, name, formula, canonical, params_key(params) if valid else None, rationale,
                 who_loses, expected_sign, model, prompt_version, member or whoami(), int(valid),
                 duplicate_of, error, _now()))
        return cur.lastrowid

    def set_stats(self, attempt_id: int, split: str, stats: dict | None, error: str | None = None) -> None:
        if split not in ("train", "validation"):
            raise ValueError("only train and validation stats live in the attempts table")
        if stats is None:
            with self.db:
                self.db.execute("UPDATE attempts SET error=? WHERE id=?", (f"{split}: {error}", attempt_id))
            return
        head = {k: v for k, v in stats.items() if k not in ("dates", "series")}
        series = {"dates": stats.get("dates", []), "series": stats.get("series", [])}
        extra = ", promoted=1" if split == "validation" else ""
        with self.db:
            self.db.execute(f"UPDATE attempts SET {split}=?, {split}_series=?{extra} WHERE id=?",
                            (json.dumps(head), json.dumps(series), attempt_id))

    @staticmethod
    def _row(r, series: bool = False) -> dict:
        d = dict(r)
        for c in _JSON_COLS:
            if c in d:
                d[c] = json.loads(d[c]) if d[c] else None
        return d

    def get(self, attempt_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        return self._row(r) if r else None

    def find(self, canonical: str, params: dict | None = None) -> dict | None:
        """The first (original) attempt at this idea under these settings, if any."""
        r = self.db.execute("SELECT * FROM attempts WHERE canonical=? AND params=? AND valid=1 "
                            "AND duplicate_of IS NULL ORDER BY id LIMIT 1",
                            (canonical, params_key(params))).fetchone()
        return self._row(r) if r else None

    def attempts(self, run: str | None = None, series: bool = False) -> list[dict]:
        cols = "*" if series else ("id, run, round, name, formula, canonical, params, rationale, who_loses, "
                                   "expected_sign, model, prompt_version, member, valid, duplicate_of, error, "
                                   "train, promoted, validation, created")
        q, args = f"SELECT {cols} FROM attempts", ()
        if run:
            q, args = q + " WHERE run=?", (run,)
        return [self._row(r) for r in self.db.execute(q + " ORDER BY id", args)]

    def trials(self, params: dict | None = None, series: bool = False) -> list[dict]:
        """Distinct ideas that were actually tested (have train stats). params=None: all settings."""
        rows = [r for r in self.attempts(series=series)
                if r["valid"] and r["duplicate_of"] is None and r["train"]]
        if params is not None:
            k = params_key(params)
            rows = [r for r in rows if r["params"] == k]
        return rows

    def n_trials(self) -> int:
        """The number that deflates every Sharpe: formulas tested, all rounds, all members."""
        return self.db.execute("SELECT COUNT(*) FROM attempts WHERE valid=1 AND duplicate_of IS NULL "
                               "AND train IS NOT NULL").fetchone()[0]

    # -- holdout --
    def holdout_tests(self) -> list[dict]:
        out = []
        for r in self.db.execute("SELECT * FROM holdout ORDER BY id"):
            d = dict(r)
            d["stats"] = json.loads(d["stats"])
            out.append(d)
        return out

    def holdout_for(self, attempt: dict) -> dict | None:
        r = self.db.execute("SELECT * FROM holdout WHERE attempt_id=? OR (canonical=? AND params=?)",
                            (attempt["id"], attempt["canonical"], attempt["params"])).fetchone()
        if r is None:
            return None
        d = dict(r)
        d["stats"] = json.loads(d["stats"])
        return d

    def record_holdout(self, attempt: dict, stats: dict, member: str | None = None) -> int:
        n_tests = self.db.execute("SELECT COUNT(*) FROM holdout").fetchone()[0] + 1
        try:
            with self.db:
                cur = self.db.execute(
                    "INSERT INTO holdout (attempt_id, canonical, params, formula, stats, n_trials,"
                    " n_holdout_tests, member, created) VALUES (?,?,?,?,?,?,?,?,?)",
                    (attempt["id"], attempt["canonical"], attempt["params"], attempt["formula"],
                     json.dumps(stats), self.n_trials(), n_tests, member or whoami(), _now()))
        except sqlite3.IntegrityError:
            raise HoldoutError(f"#{attempt['id']} was already tested on holdout") from None
        return cur.lastrowid


# ---- prompt ------------------------------------------------------------------------------------

SYSTEM = ("You are a quantitative researcher at a small trading firm. You propose cross-sectional "
          "equity signals built from daily price and volume data, written in a small formula "
          "language. You never write code. You answer with JSON only.")

RULES = """RULES
- Write each formula so that a HIGHER value means BUY (expected_sign 1). If you would rather
  write the quantity that predicts LOWER returns, set expected_sign to -1 and we flip it.
- An economic rationale is REQUIRED for every hypothesis: what behaviour or constraint creates
  the effect, and who is on the losing side of the trade and why they keep doing it (forced
  sellers, attention-driven retail buyers, investors who overpay for lottery-like payoffs,
  slow reaction to news, being paid to provide liquidity or bear a risk). A formula with no
  story is rejected without being tested. "It worked in the data" is not a story.
- Each hypothesis must be a NEW idea, not a re-spelling or a small parameter change of one
  already listed below. Every formula you propose is counted as a trial against the firm, so
  propose few good ideas, not many variations.
- Keep formulas simple: usually one idea, at most three or four nested functions.
- Fast signals trade more and pay more spread; the test is net of costs."""

HYPOTHESES_HINT = ('{"hypotheses": [{"name": "short_snake_case", "formula": "rank(...)", '
                   '"rationale": "one or two sentences", "expected_sign": 1, '
                   '"who_loses": "who is on the other side and why"}]}')


def _line(r: dict) -> str:
    t = r["train"]
    return (f"  {r['formula']}   net Sharpe {t['net_sharpe']:+.2f}, IC {t['ic']:+.3f}, "
            f"turnover {t['turnover']:.0%}   ({(r['rationale'] or 'no rationale given')[:140]})")


def build_prompt(log: ResearchLog, params: dict | None, n: int, top_k: int = 5, bottom_k: int = 3) -> str:
    p = full_params(params)
    band = (f"stocks ranked {p['rank_lo'] or 1} to {p['rank_hi']} by dollar volume" if p["rank_hi"] or p["rank_lo"]
            else f"stocks above ${p['min_price']:g} with at least ${p['min_dv']:,.0f} traded a day")
    parts = [
        f"Propose {n} new hypotheses for signals that predict which stocks will do better than "
        f"others over the next {p['hold']} trading days.",
        f"HOW A FORMULA IS TESTED\nEvery {p['hold']} days each stock in the universe ({band}) is scored "
        f"with the formula using data up to that day's close. We buy the top {100 // p['quantiles']}% and "
        f"short the bottom {100 // p['quantiles']}% at the next open and hold {p['hold']} days. Results are "
        "net of estimated bid-ask spread costs.",
        "THE FORMULA LANGUAGE\n" + D.reference(),
        RULES,
        "KNOWN FACTORS (examples of the language; do not re-propose them)\n" + "\n".join(
            f"  {D.SEEDS[k]}   # {(F.FACTORS[k].__doc__ or k).strip()}" for k in D.SEEDS if k in F.FACTORS),
    ]
    tried = [r for r in log.trials(p) if _num(r["train"].get("net_sharpe"), None) is not None]
    tried.sort(key=lambda r: r["train"]["net_sharpe"], reverse=True)
    if tried:
        top = tried[:top_k]
        bottom = [r for r in tried[-bottom_k:] if r not in top] if bottom_k else []
        parts.append(f"RESULTS SO FAR ({log.n_trials()} formulas tested; training period only)\nBest:\n"
                     + "\n".join(_line(r) for r in top)
                     + ("\nWorst:\n" + "\n".join(_line(r) for r in bottom) if bottom else ""))
    bad = [r for r in log.attempts() if not r["valid"] and r["formula"]][-3:]
    if bad:
        parts.append("RECENTLY REJECTED (do not repeat these mistakes)\n" + "\n".join(
            f"  {r['formula'][:100]}   -> {r['error']}" for r in bad))
    parts.append(f"OUTPUT\nExactly {n} hypotheses, as JSON of this shape:\n{HYPOTHESES_HINT}")
    return "\n\n".join(parts)


# ---- the loop ----------------------------------------------------------------------------------

def _clean(h) -> dict:
    """Normalize one hypothesis from the model. Sets "error" when it cannot be tested."""
    if not isinstance(h, dict):
        return {"formula": str(h)[:400], "error": "hypothesis is not a JSON object"}
    text = lambda k: " ".join(str(h.get(k) or "").split())
    out = {"name": text("name")[:60] or None, "formula": str(h.get("formula") or "").strip()[:1000],
           "rationale": text("rationale")[:600], "who_loses": text("who_loses")[:300] or None}
    try:
        sign = int(float(h.get("expected_sign", 1)))
    except (TypeError, ValueError):
        sign = 1
    out["expected_sign"] = -1 if sign < 0 else 1
    if not out["formula"]:
        out["error"] = "no formula"
        return out
    problem = D.validate(out["formula"])
    if problem:
        out["error"] = problem
        return out
    if len(out["rationale"]) < 15:
        out["error"] = "no economic rationale given"
        return out
    if out["expected_sign"] < 0:                     # stored formulas always mean higher = buy
        out["formula"] = f"-({out['formula']})"
        problem = D.validate(out["formula"])
        if problem:
            out["error"] = problem
            return out
    out["canonical"] = D.canonicalize(out["formula"])
    return out


def mine(source, log: ResearchLog, rounds: int = 5, per_round: int = 8, model: str = "default",
         params: dict | None = None, ask_json=None, workers: int = 0, temperature: float = 0.7,
         top_k: int = 5, bottom_k: int = 3, member: str | None = None, out=None) -> dict:
    """Run the propose -> validate -> test loop. `ask_json(prompt, schema_hint, model=, system=,
    temperature=, max_tokens=) -> dict` defaults to the local endpoint (mtc.llm.ask_json).
    Returns report(log) plus {"run", "rounds": [per-round counts]}."""
    if ask_json is None:
        from .. import llm
        ask_json = llm.ask_json
    say = out or (lambda s: None)
    p = full_params(params)
    member = member or whoami()
    full = _panel(source)
    splits = log.splits(full.dates, p)
    _, v_hi = splits.bounds(full.dates, "validation")
    # From here on the miner only holds data from before the holdout.
    visible = truncate(full, v_hi) if isinstance(source, F.Panel) else source
    del full
    run = uuid.uuid4().hex[:8]
    meta = dict(run=run, model=model, prompt_version=PROMPT_VERSION, member=member)
    summary = []
    for rnd in range(1, rounds + 1):
        counts = {"round": rnd, "proposed": 0, "invalid": 0, "duplicate": 0, "tested": 0, "promoted": 0}
        summary.append(counts)
        prompt = build_prompt(log, p, per_round, top_k, bottom_k)
        try:
            reply = ask_json(prompt, {"hypotheses": list}, model=model, system=SYSTEM,
                             temperature=temperature, max_tokens=300 + 220 * per_round)
            hyps = list(reply["hypotheses"])[:2 * per_round]
        except Exception as e:           # dead endpoint or unusable reply: log it, keep going
            log.add("", False, round=rnd, error=f"llm: {type(e).__name__}: {e}"[:500], **meta)
            counts["invalid"] += 1
            say(f"round {rnd}: no usable reply from the model ({type(e).__name__})")
            continue
        fresh, batch = [], {}
        for h in hyps:
            c = _clean(h)
            counts["proposed"] += 1
            common = dict(round=rnd, name=c.get("name"), rationale=c.get("rationale"),
                          who_loses=c.get("who_loses"), expected_sign=c.get("expected_sign"), **meta)
            if "error" in c:
                log.add(c["formula"], False, error=c["error"], **common)
                counts["invalid"] += 1
                continue
            prior = batch.get(c["canonical"]) or (log.find(c["canonical"], p) or {}).get("id")
            if prior:
                log.add(c["formula"], True, canonical=c["canonical"], params=p, duplicate_of=prior,
                        error=f"duplicate of #{prior}", **common)
                counts["duplicate"] += 1
                continue
            aid = log.add(c["formula"], True, canonical=c["canonical"], params=p, **common)
            batch[c["canonical"]] = aid
            fresh.append((aid, c["formula"]))
        results = evaluate_many(visible, [f for _, f in fresh], "train", p, splits, workers)
        promote = []
        for (aid, formula), (st, err) in zip(fresh, results):
            log.set_stats(aid, "train", st, err)
            if st is None:
                continue
            counts["tested"] += 1
            if passes_gate(st, p)[0]:
                promote.append((aid, formula))
        results = evaluate_many(visible, [f for _, f in promote], "validation", p, splits, workers)
        for (aid, formula), (st, err) in zip(promote, results):
            log.set_stats(aid, "validation", st, err)
            counts["promoted"] += st is not None
        say(f"round {rnd}: {counts['proposed']} proposed, {counts['invalid']} invalid, "
            f"{counts['duplicate']} duplicate, {counts['tested']} tested on train, "
            f"{counts['promoted']} promoted to validation")
    rep = report(log, p)
    rep.update(run=run, rounds=summary)
    return rep


def evaluate_and_log(source, log: ResearchLog, formula: str, split: str = "train",
                     params: dict | None = None, member: str | None = None,
                     rationale: str | None = None) -> dict:
    """`mtc alpha-eval`: a member's own formula. It is a trial like any other, so it is logged.
    Validation is only run for a formula that passes the train gate, and only once (later calls
    return the stored result). Returns the attempt row, with "gate": (ok, reason)."""
    if split not in ("train", "validation"):
        raise HoldoutError("the holdout is locked: use `mtc alpha-holdout ID` (once per idea)")
    p = full_params(params)
    meta = dict(model="manual", member=member or whoami(), rationale=rationale)
    problem = D.validate(formula)
    if problem:
        log.add(formula[:1000], False, error=problem, **meta)
        raise D.DSLError(problem)
    canonical = D.canonicalize(formula)
    full = _panel(source)
    splits = log.splits(full.dates, p)
    visible = truncate(full, splits.bounds(full.dates, "validation")[1])
    row = log.find(canonical, p)
    if row is None:
        aid = log.add(formula, True, canonical=canonical, params=p, **meta)
        st, err = _eval_job((visible, formula, "train", p, splits.as_dict()))
        log.set_stats(aid, "train", st, err)
        if st is None:
            raise ValueError(err)
        row = log.get(aid)
    elif not row["train"]:
        raise ValueError(f"#{row['id']} could not be tested earlier: {row['error']}")
    gate = passes_gate(row["train"], p)
    if split == "validation" and not row["validation"] and gate[0]:
        st, err = _eval_job((visible, row["formula"], "validation", p, splits.as_dict()))
        log.set_stats(row["id"], "validation", st, err)
        if st is None:
            raise ValueError(err)
        row = log.get(row["id"])
    row["gate"] = gate
    return row


def holdout_evaluate(source, log: ResearchLog, attempt_id: int, member: str | None = None) -> dict:
    """The ONE holdout test of a logged idea. Recorded permanently before it is returned.
    Refuses: unknown or invalid ids, ideas never tested on validation, and any idea (this id,
    or the same formula under another id) that has already been tested on holdout."""
    row = log.get(attempt_id)
    if row is None:
        raise HoldoutError(f"no attempt #{attempt_id} in the research log")
    if row["duplicate_of"]:
        raise HoldoutError(f"#{attempt_id} is a duplicate of #{row['duplicate_of']}; use that id")
    if not row["valid"] or not row["train"]:
        raise HoldoutError(f"#{attempt_id} was never tested (invalid: {row['error']})")
    if not row["validation"]:
        raise HoldoutError(f"#{attempt_id} has no validation result; only promoted candidates can go to holdout")
    done = log.holdout_for(row)
    if done:
        raise HoldoutError(f"#{attempt_id} was already tested on holdout on {done['created']} by "
                           f"{done['member']} (record {done['id']}). An idea gets one holdout test.")
    p = {**json.loads(row["params"]), **{k: full_params(None)[k] for k in SPLIT_DEFAULTS}}
    panel = _panel(source)
    splits = log.stored_splits() or log.splits(panel.dates, p)
    stats = evaluate_formula(panel, row["formula"], "holdout", p, splits, _holdout_ok=True)
    stats["psr"] = _safe(lambda: S.psr(stats["series"], periods=252 / p["hold"]))
    rec = log.record_holdout(row, stats, member)
    return {"record": rec, "attempt": row, "stats": stats, "n_trials": log.n_trials(),
            "n_holdout_tests": len(log.holdout_tests())}


# ---- report ------------------------------------------------------------------------------------

def _safe(fn):
    try:
        v = fn()
        return None if isinstance(v, float) and math.isnan(v) else v
    except (ValueError, ZeroDivisionError):
        return None


def _pbo(trials: list[dict]) -> dict | None:
    """PBO over the tested set, on their TRAIN net long-short returns aligned by rebalance date
    (a formula with no position on a date counts as 0 that day)."""
    if len(trials) < 8:
        return None
    dates = sorted({d for r in trials for d in r["train_series"]["dates"]})
    idx = {d: i for i, d in enumerate(dates)}
    m = np.zeros((len(dates), len(trials)))
    for j, r in enumerate(trials):
        ts = r["train_series"]
        for d, x in zip(ts["dates"], ts["series"]):
            if x == x:
                m[idx[d], j] = x
    blocks = 16 if len(trials) <= 40 else 12 if len(trials) <= 150 else 10
    blocks = min(blocks, (len(dates) // 2) // 2 * 2)
    if blocks < 4:
        return None
    res = S.pbo(m.tolist(), n_blocks=blocks)
    return {"pbo": res["pbo"], "n_splits": res["n_splits"], "n_trials": len(trials), "n_blocks": blocks}


def report(log: ResearchLog, params: dict | None = None) -> dict:
    """Where the search stands, deflated by everything ever tried.

    deflated Sharpe: P(the best validation candidate's true Sharpe beats what the best of
    n_trials worthless formulas would show), n_trials = every formula tested in this log."""
    p = full_params(params)
    rows = log.attempts()
    trials = log.trials(series=True)
    n_trials = len(trials)
    per_period = [S.per_period_sharpe(r["train_series"]["series"]) for r in trials
                  if len(r["train_series"]["series"]) > 2]
    trial_var = float(np.var(per_period, ddof=1)) if len(per_period) > 1 else None
    rep = {"n_attempts": len(rows), "n_invalid": sum(1 for r in rows if not r["valid"]),
           "n_duplicates": sum(1 for r in rows if r["duplicate_of"]), "n_trials": n_trials,
           "n_promoted": sum(1 for r in trials if r["validation"]),
           "n_holdout_tests": len(log.holdout_tests()),
           "splits": (log.stored_splits() or Splits("?", "?")).as_dict(),
           "best_train": None, "best_validation": None, "pbo": None}
    ranked = sorted((r for r in trials if _num(r["train"].get("net_sharpe"), None) is not None),
                    key=lambda r: r["train"]["net_sharpe"], reverse=True)
    if ranked:
        b = ranked[0]
        rep["best_train"] = {"id": b["id"], "formula": b["formula"], "stats": b["train"]}
    promoted = sorted((r for r in trials if r["validation"]
                       and _num(r["validation"].get("net_sharpe"), None) is not None),
                      key=lambda r: r["validation"]["net_sharpe"], reverse=True)
    if promoted:
        b = promoted[0]
        xs = b["validation_series"]["series"]
        # null variance of a Sharpe estimate on a sample this long is 1/n; never assume less
        var = max(trial_var or 0.0, 1.0 / max(len(xs), 1))
        hold = json.loads(b["params"])["hold"]
        rep["best_validation"] = {
            "id": b["id"], "formula": b["formula"], "rationale": b["rationale"],
            "train": b["train"], "stats": b["validation"],
            "deflated_sharpe": _safe(lambda: S.deflated_sharpe(xs, n_trials, var)),
            "psr": _safe(lambda: S.psr(xs, periods=252 / hold)),
            "expected_max_sharpe": S.expected_max_sharpe(n_trials, var) * math.sqrt(252 / hold),
        }
    if params is not None:
        key = params_key(p)
    else:                                # no settings given: the ones most of the log was run with
        keys = [r["params"] for r in trials]
        key = max(set(keys), key=keys.count) if keys else params_key(p)
    same = [r for r in trials if r["params"] == key]
    rep["pbo"] = _safe(lambda: _pbo(same))
    return rep


def fmt_row(r: dict) -> str:
    t, v = r.get("train"), r.get("validation")
    if not r["valid"]:
        return f"#{r['id']:<4} INVALID    {r['formula'][:60]!r}: {r['error']}"
    if r["duplicate_of"]:
        return f"#{r['id']:<4} duplicate  {r['formula'][:60]}  (same idea as #{r['duplicate_of']})"
    if not t:
        return f"#{r['id']:<4} FAILED     {r['formula'][:60]}: {r['error']}"
    s = (f"#{r['id']:<4} train Sharpe {t['net_sharpe']:+.2f} t {t['net_t']:+.1f} IC {t['ic']:+.3f} "
         f"turn {t['turnover']:.0%}")
    if v:
        s += f" | valid Sharpe {v['net_sharpe']:+.2f} t {v['net_t']:+.1f}"
    return s + f"  {r['formula']}"


def fmt_report(rep: dict) -> str:
    sp = rep["splits"]
    lines = [
        f"research log: {rep['n_attempts']} attempts = {rep['n_trials']} formulas tested + "
        f"{rep['n_invalid']} invalid + {rep['n_duplicates']} duplicates; {rep['n_promoted']} promoted "
        f"to validation; {rep['n_holdout_tests']} holdout test(s) used",
        f"splits: train < {sp['validation_start']} <= validation < {sp['holdout_start']} <= holdout (locked)",
    ]
    if rep["best_train"]:
        b = rep["best_train"]
        lines.append(f"best on train:      #{b['id']} net Sharpe {b['stats']['net_sharpe']:+.2f} "
                     f"(t {b['stats']['net_t']:+.1f})  {b['formula']}")
    b = rep["best_validation"]
    if b:
        d = b["deflated_sharpe"]
        lines.append(f"best on validation: #{b['id']} net Sharpe {b['stats']['net_sharpe']:+.2f} "
                     f"(t {b['stats']['net_t']:+.1f})  {b['formula']}")
        lines.append(f"  deflated Sharpe {'n/a' if d is None else format(d, '.0%')} given {rep['n_trials']} "
                     f"trials (the best of that many worthless formulas would show a Sharpe near "
                     f"{b['expected_max_sharpe']:.2f} on a sample this long)")
        if d is not None:
            lines.append("  -> " + ("clears 95%: if the economic story holds up, it has earned its one "
                                    f"`mtc alpha-holdout {b['id']}`" if d >= 0.95 else
                                    "under 95%: cannot be told apart from the luckiest of the formulas tried"))
    else:
        lines.append("best on validation: none (nothing has passed the train gate)")
    if rep["pbo"]:
        o = rep["pbo"]
        lines.append(f"PBO {o['pbo']:.0%} over {o['n_trials']} tested formulas ({o['n_splits']} train "
                     "splits): how often the in-sample winner lands in the bottom half out of sample")
    else:
        lines.append("PBO: needs at least 8 tested formulas under the same settings")
    return "\n".join(lines)
