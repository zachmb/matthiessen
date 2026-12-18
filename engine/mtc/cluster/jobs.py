"""Job kinds: what a worker is allowed to run.

A job is {"kind": ..., "payload": {...}}; the worker looks the kind up in HANDLERS and calls
handler(payload, ctx) -> a JSON-safe result. There is deliberately no kind that runs a command
or code sent in the payload. A payload names things that are already in the worker's own repo
checkout (a config file, a strategy name from that config, a registered factor name) and the
paths it gives must stay inside the engine directory or a shared data root.
"""
from __future__ import annotations

import math
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import sync

DEFAULT_DATA_ROOTS = ("/Users/Shared/mtc",)
LLM_ASK = None                       # tests set this to a fake ask(); None = call the real endpoint


class JobError(Exception):
    """The job itself is wrong (bad payload, unknown kind, disabled). Retrying won't help."""


@dataclass
class Ctx:
    root: str                                    # the worker's engine directory
    state_dir: str = ""
    worker: str = ""
    data_version: str | None = None
    data_roots: list[str] = field(default_factory=lambda: data_roots())


def data_roots() -> list[str]:
    env = os.environ.get("MTC_CLUSTER_DATA_ROOTS")
    # os.pathsep: ":" on macOS/Linux, ";" on Windows (where ":" is part of C:\...)
    return [r for r in env.split(os.pathsep) if r] if env else list(DEFAULT_DATA_ROOTS)


def safe_path(ctx: Ctx, path: str) -> Path:
    """Payload path -> real path on this machine. Relative paths are relative to the engine
    directory; either way the result must be inside it or a shared data root."""
    if not isinstance(path, str) or not path:
        raise JobError(f"bad path {path!r}")
    p = sync.resolve(ctx.root, path).resolve()
    for base in [ctx.root, *ctx.data_roots]:
        try:
            p.relative_to(Path(base).resolve())
            return p
        except ValueError:
            continue
    raise JobError(f"path {path!r} is outside the engine directory and the shared data roots")


def portable(root: str | Path, path: str | Path) -> str:
    """A path as it should appear in a payload: relative to the engine directory when it is
    inside it (so it resolves on every mini, wherever the checkout lives), else unchanged."""
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return str(path)


def json_safe(x):
    """numpy scalars/arrays -> plain Python, NaN/inf -> None, dict keys -> str."""
    if isinstance(x, dict):
        return {str(k): json_safe(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [json_safe(v) for v in x]
    if isinstance(x, (str, bool)) or x is None:
        return x
    if hasattr(x, "tolist"):                          # numpy
        return json_safe(x.tolist())
    if isinstance(x, int):
        return x
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    return str(x)


HANDLERS: dict = {}
DATA_PATHS: dict = {}                # kind -> payload -> list of paths whose contents matter


def handler(kind: str, data_paths=lambda payload: []):
    def deco(fn):
        HANDLERS[kind] = fn
        DATA_PATHS[kind] = data_paths
        return fn
    return deco


def job_data_paths(kind: str, payload: dict) -> list[str]:
    return [p for p in DATA_PATHS.get(kind, lambda _: [])(payload) if p]


def run_job(kind: str, payload: dict, ctx: dict) -> dict:
    """Entry point inside a worker process (module-level, so it pickles)."""
    fn = HANDLERS.get(kind)
    if fn is None:
        raise JobError(f"unknown job kind {kind!r}; known: {sorted(HANDLERS)}")
    c = Ctx(**ctx)
    if c.root not in sys.path:                        # so "strategies.x:Class" in the config imports
        sys.path.insert(0, c.root)
    t0 = time.perf_counter()
    out = fn(payload, c)
    return {"result": json_safe(out), "seconds": round(time.perf_counter() - t0, 4)}


# ---- sweep_trial ----------------------------------------------------------------------------------

@handler("sweep_trial", lambda p: [p.get("config"), p.get("data")])
def sweep_trial(payload: dict, ctx: Ctx) -> dict:
    """One parameter combination of a sweep: a full backtest through the real Engine.
    payload: {"config", "strategy", "params", "data", "start", "end"} -> {"dates", "pnl"}."""
    from ..research.sweep import run_trial
    params = payload.get("params") or {}
    if not isinstance(params, dict) or not isinstance(payload.get("strategy"), str):
        raise JobError("sweep_trial needs a strategy name and a params object")
    try:
        dates, pnl = run_trial(str(safe_path(ctx, payload.get("config"))), payload["strategy"], params,
                               str(safe_path(ctx, payload.get("data"))), payload.get("start"), payload.get("end"))
    except KeyError as e:                             # unknown strategy: same answer on every retry
        raise JobError(str(e)) from e
    return {"dates": [str(d) for d in dates], "pnl": [float(x) for x in pnl]}


# ---- factor_test ----------------------------------------------------------------------------------

_PANEL: dict = {}                    # per worker process: the last panel, score and a few masks


def _panel(ctx: Ctx, prices: Path, start, end):
    """load_panel, cached in this process. Loading is done under a file lock because the first
    load writes prices/.panel.npz and several worker processes start at once."""
    from ..research import factors as F
    key = (str(prices), start, end, ctx.data_version)
    if _PANEL.get("key") != key:
        _PANEL.clear()
        import fcntl
        lock = prices / ".panel.lock"
        with open(lock, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                panel = F.load_panel(prices, start=start, end=end)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        _PANEL.update(key=key, panel=panel, score=(None, None), masks={})
    return _PANEL["panel"]


@handler("factor_test", lambda p: [p.get("prices"), (p.get("universe") or {}).get("file")])
def factor_test(payload: dict, ctx: Ctx) -> dict:
    """One cell of a factor grid: (factor, hold, universe) over the price panel.
    payload: {"prices", "factor", "hold", "quantiles", "cost", "impact_dollars", "min_names",
    "start", "end", "universe": {"min_price", "min_dv", "rank_lo", "rank_hi", "min_history",
    "file"}} -> {"factor", "hold", "rebalances", "stats"} (stats = FactorResult.stats)."""
    try:
        from ..research import factors as F
    except ImportError as e:
        raise RuntimeError("factor_test needs numpy on the worker: pip install -e '.[research]'") from e
    name = payload.get("factor")
    if name not in F.FACTORS:
        raise JobError(f"unknown factor {name!r}; known: {sorted(F.FACTORS)}")
    u = dict(payload.get("universe") or {})
    unknown = set(u) - {"min_price", "min_dv", "rank_lo", "rank_hi", "min_history", "file"}
    if unknown:
        raise JobError(f"unknown universe settings {sorted(unknown)}")
    ufile = u.pop("file", None)
    panel = _panel(ctx, safe_path(ctx, payload.get("prices")), payload.get("start"), payload.get("end"))
    if _PANEL["score"][0] != name:
        _PANEL["score"] = (name, F.FACTORS[name](panel))
    score = _PANEL["score"][1]
    mkey = repr(sorted(u.items())) + repr(ufile)
    if mkey not in _PANEL["masks"]:
        if len(_PANEL["masks"]) >= 8:
            _PANEL["masks"].clear()
        _PANEL["masks"][mkey] = F.universe_mask(
            panel, universe_file=str(safe_path(ctx, ufile)) if ufile else None, **u)
    cost = payload.get("cost", "cs")
    r = F.factor_test(panel, score, _PANEL["masks"][mkey], int(payload.get("hold", 5)),
                      int(payload.get("quantiles", 5)), cost if cost == "cs" else float(cost),
                      float(payload.get("impact_dollars", 0.0)), int(payload.get("min_names", 20)), name=name)
    return {"factor": name, "hold": r.hold, "rebalances": len(r.periods), "stats": r.stats}


# ---- llm_score ------------------------------------------------------------------------------------

@handler("llm_score")
def llm_score(payload: dict, ctx: Ctx) -> dict:
    """Score a batch of news items on a given model server. The items travel in the payload and
    the scores travel back in the result; the coordinator writes them into the SignalStore, so
    workers never open it.
    payload: {"items": [{"id", "ts", "symbols", "headline", "body"}], "endpoints": [url, ...],
    "kind", "model", "prompt_version", "latency_min", "workers", "symbols"}."""
    from datetime import timedelta

    from ..signals.score import score_items
    from ..signals.store import SignalStore
    items = payload.get("items")
    endpoints = payload.get("endpoints") or ([payload["endpoint"]] if payload.get("endpoint") else [])
    if not isinstance(items, list) or not items:
        raise JobError("llm_score needs a non-empty items list")
    if LLM_ASK is None and not endpoints:
        raise JobError("llm_score needs at least one model endpoint")
    if any(not isinstance(e, str) or not e.startswith(("http://", "https://")) for e in endpoints):
        raise JobError("endpoints must be http(s) URLs")
    kind, model = payload.get("kind", "news_sentiment"), payload.get("model", "default")
    version = payload.get("prompt_version", "v1")
    store = SignalStore(":memory:")
    try:
        store.add_items(items)
        try:
            res = score_items(store, kind=kind, model=model, prompt_version=version,
                              latency=timedelta(minutes=float(payload.get("latency_min", 5.0))),
                              workers=int(payload.get("workers", 4)), symbols=payload.get("symbols"),
                              **({"ask": LLM_ASK} if LLM_ASK is not None else {"endpoints": endpoints}))
        except ValueError as e:                       # unknown prompt version
            raise JobError(str(e)) from e
        rows = store.db.execute("SELECT item_id, symbol, kind, ts, value, meta, model, prompt_version "
                                "FROM signals ORDER BY item_id, symbol").fetchall()
    finally:
        store.db.close()
    if res["errors"] and not rows:                    # server down: let the queue retry it
        raise RuntimeError(f"nothing scored, {res['errors']} errors: {res['error_samples']}")
    import json
    return {"scored": res["scored"], "errors": res["errors"], "error_samples": res["error_samples"],
            "signals": [{"item_id": r[0], "symbol": r[1], "kind": r[2], "ts": r[3], "value": r[4],
                         "meta": json.loads(r[5]), "model": r[6], "prompt_version": r[7]} for r in rows]}


def apply_llm_result(store, result: dict) -> int:
    """Coordinator side: write an llm_score result into the SignalStore. Safe to repeat (the
    store's primary key is item, symbol, kind, model, prompt version)."""
    n = 0
    for s in (result or {}).get("signals") or []:
        store.add_signal(str(s["item_id"]), str(s["symbol"]), str(s["kind"]), str(s["ts"]), float(s["value"]),
                         s.get("meta") if isinstance(s.get("meta"), dict) else {},
                         model=str(s.get("model", "")), prompt_version=str(s.get("prompt_version", "")), commit=False)
        n += 1
    store.commit()
    return n


# ---- shell: never ---------------------------------------------------------------------------------

@handler("shell")
def shell(payload: dict, ctx: Ctx) -> dict:
    """Not implemented on purpose. The cluster does not run commands or uploaded code; to run
    something new, commit it to the repo, pull on the minis, and add a job kind here."""
    raise JobError("the shell job kind is disabled: the cluster does not execute commands")


DEFAULT_KINDS = ("sweep_trial", "factor_test", "llm_score")


# ---- building and running groups (submitter side) --------------------------------------------------

def sweep_jobs(root: str | Path, config: str, strategy: str, trials: list[dict], data: str,
               start: str | None = None, end: str | None = None, priority: int = 0,
               max_attempts: int = 2) -> list[dict]:
    cfg, dat = portable(root, config), portable(root, data)
    version = sync.data_version(root, [cfg, dat])
    return [{"kind": "sweep_trial", "priority": priority, "max_attempts": max_attempts, "data_version": version,
             "payload": {"config": cfg, "strategy": strategy, "params": t, "data": dat, "start": start, "end": end}}
            for t in trials]


def parse_bands(text: str) -> list[dict]:
    """"0-500,500-1500" -> liquidity-rank bands: names ranked 1..500, then 501..1500 by dollar
    volume. "all" (or an empty entry) means no rank filter."""
    out = []
    for part in text.split(","):
        part = part.strip()
        if part in ("", "all"):
            out.append({"label": "all"})
            continue
        lo, sep, hi = part.partition("-")
        if not sep or not lo.isdigit() or not hi.isdigit() or int(hi) <= int(lo):
            raise ValueError(f"bad band {part!r}; expected LO-HI such as 0-500")
        out.append({"label": part, "rank_lo": int(lo) + 1, "rank_hi": int(hi)})
    return out


def factor_grid_jobs(root: str | Path, prices: str, factors: list[str], holds: list[int], bands: list[dict],
                     universe: dict | None = None, quantiles: int = 5, cost="cs", impact_dollars: float = 0.0,
                     min_names: int = 20, start: str | None = None, end: str | None = None,
                     priority: int = 0, max_attempts: int = 2) -> list[dict]:
    """One job per (factor, band, hold). Ordered factor-major, so a worker process usually gets
    consecutive cells of the same factor and reuses the score it already computed."""
    pr = portable(root, prices)
    base_u = dict(universe or {})
    if base_u.get("file"):
        base_u["file"] = portable(root, base_u["file"])
    version = sync.data_version(root, [pr] + ([base_u["file"]] if base_u.get("file") else []))
    jobs = []
    for f in factors:
        for b in bands:
            u = {**base_u, **{k: v for k, v in b.items() if k != "label"}}
            for h in holds:
                jobs.append({"kind": "factor_test", "priority": priority, "max_attempts": max_attempts,
                             "data_version": version,
                             "payload": {"prices": pr, "factor": f, "hold": int(h), "quantiles": quantiles,
                                         "cost": cost, "impact_dollars": impact_dollars, "min_names": min_names,
                                         "start": start, "end": end, "universe": u, "band": b["label"]}})
    return jobs


def llm_score_jobs(store, endpoints: list[str], kind: str = "news_sentiment", model: str = "default",
                   prompt_version: str = "v1", batch: int = 20, latency_min: float = 5.0, workers: int = 4,
                   symbols: list[str] | None = None, since=None, max_items: int | None = None,
                   priority: int = 0) -> list[dict]:
    """Batches of unscored items from the SignalStore. Batch i starts on endpoint i mod n (and
    falls over to the others), so the model servers share the work."""
    if not endpoints:
        raise ValueError("no endpoints")
    items = store.items(since=since, unscored_for=(kind, model, prompt_version))
    if symbols:
        want = {s.upper() for s in symbols}
        items = [it for it in items if want & set(it["symbols"])]
    if max_items is not None:
        items = items[:max_items]
    jobs = []
    for i in range(0, len(items), max(1, batch)):
        k = (i // max(1, batch)) % len(endpoints)
        jobs.append({"kind": "llm_score", "priority": priority, "max_attempts": 3,
                     "payload": {"items": [{"id": it["id"], "ts": it["ts"].isoformat(), "symbols": it["symbols"],
                                            "headline": it["headline"], "body": it["body"]}
                                           for it in items[i:i + max(1, batch)]],
                                 "endpoints": endpoints[k:] + endpoints[:k], "kind": kind, "model": model,
                                 "prompt_version": prompt_version, "latency_min": latency_min, "workers": workers,
                                 "symbols": symbols}})
    return jobs


class GroupFailed(RuntimeError):
    def __init__(self, msg: str, group: dict):
        super().__init__(msg)
        self.group = group


def run_group(client, jobs: list[dict], name: str, kind: str | None = None, meta: dict | None = None,
              poll: float = 1.0, timeout: float | None = None, progress=None, cancel_on_error: bool = True) -> dict:
    """Submit jobs as one group, wait until every job is done and return the group (jobs in
    submission order, each with its result). Raises GroupFailed if any job failed for good.
    Ctrl-C or a timeout cancels the group so the minis don't keep working on it."""
    gid = client.submit(jobs, {"name": name, "kind": kind or jobs[0]["kind"], "meta": meta or {}})["group"]
    deadline = time.time() + timeout if timeout else None
    try:
        while True:
            g = client.group(gid, results=False)
            p = g["progress"]
            if progress:
                progress(gid, p)
            if p["failed"] or p["cancelled"] or p["finished"]:
                break
            if deadline and time.time() > deadline:
                raise TimeoutError(f"group {gid} not finished after {timeout:.0f}s ({p['done']}/{p['total']} done)")
            time.sleep(poll)
    except BaseException:
        if cancel_on_error:
            try:
                client.cancel(gid)
            except Exception:
                pass
        raise
    g = client.group(gid)
    bad = [j for j in g["jobs"] if j["status"] != "done"]
    if bad:
        if cancel_on_error:
            client.cancel(gid)
        raise GroupFailed(f"group {gid}: {len(bad)} of {len(g['jobs'])} jobs did not finish; "
                          f"first error: {next((j['error'] for j in bad if j['status'] == 'failed'), 'cancelled')}", g)
    return g


class ClusterBackend:
    """`backend=` for mtc.research.sweep.sweep(): runs the trials as one group on the cluster."""

    def __init__(self, client, root: str | Path, poll: float = 1.0, timeout: float | None = None,
                 progress=None, priority: int = 0):
        self.client, self.root, self.poll, self.timeout = client, str(root), poll, timeout
        self.progress, self.priority = progress, priority
        self.group_id = None

    def __call__(self, trial_args: list[tuple]) -> list[tuple[list[str], list[float]]]:
        if not trial_args:
            return []
        config, strategy, _, data, start, end, *rest = trial_args[0]
        if rest and rest[0]:
            raise ValueError("cluster sweeps don't carry a signal store yet; run this sweep locally")
        jobs = sweep_jobs(self.root, config, strategy, [t[2] for t in trial_args], data, start, end, self.priority)
        g = run_group(self.client, jobs, name=strategy, kind="sweep_trial", poll=self.poll,
                      timeout=self.timeout, progress=self.progress)
        self.group_id = g["id"]
        return [(j["result"]["dates"], j["result"]["pnl"]) for j in g["jobs"]]


# ---- benchmark ------------------------------------------------------------------------------------

BENCH_CONFIG = """
[firm]
fee_bps = 1.0
slippage_bps = 2.0

[strategy.bench]
path = "strategies.examples.ou_reversion:OUReversion"
owner = "bench"
stage = "backtest"
symbols = ["AAA", "CCC"]
params = { lookback = 20, entry_z = 1.0, size = 50 }
limits = { max_position = 100, max_order_qty = 100, max_gross = 1e9, daily_loss_limit = 1e9 }
"""


def _bench_one(args) -> float:
    kind, payload, ctx = args
    return run_job(kind, payload, ctx)["seconds"]


def bench(trials: int = 16, days: int = 750, procs: int | None = None) -> dict:
    """A fixed synthetic workload: `trials` sweep backtests (2 symbols x `days` daily bars through
    the real Engine), run first on one core and then on `procs` processes at once. Everything
    lives in a temporary directory."""
    import tempfile
    from concurrent.futures import ProcessPoolExecutor

    from ..data import synthetic, write_symbol
    from ..research.sweep import combos
    procs = procs or os.cpu_count() or 1
    grid = {"lookback": [10, 15, 20, 30, 40, 60, 80, 100], "entry_z": [0.5, 0.75, 1.0, 1.25, 1.5, 2.0]}
    params = (combos(grid) * (trials // 48 + 1))[:trials]
    with tempfile.TemporaryDirectory(prefix="mtc-bench-") as tmp:
        root = Path(tmp)
        write_symbol(root / "bars" / "AAA.csv", synthetic("AAA", days=days, kappa=8.0, seed=1))
        write_symbol(root / "bars" / "CCC.csv", synthetic("CCC", days=days, kappa=3.0, seed=3))
        (root / "bench.toml").write_text(BENCH_CONFIG)
        ctx = asdict(Ctx(root=str(root)))
        work = [("sweep_trial", {"config": "bench.toml", "strategy": "bench", "params": p, "data": "bars"}, ctx)
                for p in params]
        _bench_one(work[0])                                   # warm imports
        n1 = max(2, min(len(work), 4))
        t0 = time.perf_counter()
        for w in work[:n1]:
            _bench_one(w)
        serial = (time.perf_counter() - t0) / n1              # seconds per trial on one core
        out = {"trials": trials, "days": days, "procs": procs, "serial_s_per_trial": serial,
               "per_core_per_min": 60.0 / serial}
        if procs > 1:
            n = max(trials, 8 * procs)
            batch = (work * (n // len(work) + 1))[:n]
            with ProcessPoolExecutor(max_workers=procs) as ex:
                list(ex.map(_bench_one, [work[0]] * procs))   # start and warm every process
                t0 = time.perf_counter()
                list(ex.map(_bench_one, batch))
                wall = time.perf_counter() - t0
            out.update(parallel_trials=n, parallel_wall_s=wall, machine_per_min=60.0 * n / wall,
                       per_core_parallel_per_min=60.0 * n / wall / procs,
                       efficiency=(60.0 * n / wall) / (procs * 60.0 / serial))
    return out
