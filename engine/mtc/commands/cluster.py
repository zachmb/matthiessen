"""mtc cluster ...: run research jobs across the research machines, Macs and PCs (see docs/CLUSTER.md).

  mtc cluster serve [--host 127.0.0.1] [--port 8788] [--db state/cluster.db]     the coordinator
  mtc cluster worker --coordinator URL [--slots N] [--kinds ...] [--nice 10]      on every research mini
  mtc cluster status
  mtc cluster sweep NAME --grid "lookback=10,20,40 entry_z=0.5,1"
  mtc cluster factor-grid --factors rev_5,mom_12_1 --holds 1,5,21 --bands "0-500,500-1500"
  mtc cluster score --endpoints http://research-1:8080/v1,http://research-2:8080/v1
  mtc cluster cancel GROUP
  mtc cluster sync --from HOST:PATH [--dry-run]
  mtc cluster bench

The token comes from MTC_CLUSTER_TOKEN and the coordinator address from --coordinator or
MTC_CLUSTER_URL.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from ..cluster import DEFAULT_PORT, TOKEN_ENV, URL_ENV


def register(sub, root: Path) -> None:
    p = sub.add_parser("cluster", help="run sweeps, factor grids and LLM scoring across the Mac minis")
    cs = p.add_subparsers(dest="cluster_cmd", required=True)

    def add(name, fn, help_, coordinator=True):
        s = cs.add_parser(name, help=help_)
        if coordinator:
            s.add_argument("--coordinator", help=f"coordinator URL (default ${URL_ENV}, else http://127.0.0.1:{DEFAULT_PORT})")
        s.set_defaults(fn=lambda a: fn(a, root))
        return s

    s = add("serve", cmd_serve, "run the coordinator (on one research mini, never prod)", coordinator=False)
    s.add_argument("--host", default="127.0.0.1", help="127.0.0.1 or this mini's Tailscale IP; nothing else is accepted")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.add_argument("--db", help="default: <state>/cluster.db")
    s.add_argument("--lease", type=float, default=60.0, help="seconds a worker may go silent before its job is requeued")
    s.add_argument("--signals-db", help="where llm_score results are written (default: <state>/signals.db)")

    s = add("worker", cmd_worker, "lease and run jobs on this machine")
    s.add_argument("--name", help="default: hostname")
    s.add_argument("--slots", type=int, help="jobs at once (default: cores - 1, limited by memory)")
    s.add_argument("--kinds", help="comma list of job kinds to accept (default: all)")
    s.add_argument("--nice", type=int, default=10, help="priority drop for the jobs (0 = normal)")
    s.add_argument("--max-cores", type=int, help="never run more than this many jobs at once")
    s.add_argument("--reserve-cores", type=int,
                   help="cores to leave for a model server on this machine (default: 2 per NVIDIA GPU, else 0)")
    s.add_argument("--allow-prod", action="store_true", help="run even with MTC_ROLE=prod (needs --max-cores)")
    s.add_argument("--reserve-mem-gb", type=float, default=0.0, help="memory used by the model server on this mini")
    s.add_argument("--mem-per-slot-gb", type=float, default=2.0, help="memory to allow per job")
    s.add_argument("--stop-file", help="default: <state>/cluster/STOP")
    s.add_argument("--log", help="default: <state>/cluster/worker.log")
    s.add_argument("--poll", type=float, default=2.0, help="seconds between lease attempts when idle")
    s.add_argument("--threads", action="store_true", help="run jobs in threads, not processes (testing)")
    s.add_argument("-v", "--verbose", action="store_true")

    s = add("status", cmd_status, "workers, queue depth and recent groups")
    s.add_argument("--json", action="store_true")

    s = add("sweep", cmd_sweep, "like `mtc sweep`, but the trials run on the cluster")
    s.add_argument("name")
    s.add_argument("--grid", required=True, help='e.g. "lookback=10,20,40 entry_z=0.5,1,1.5"')
    s.add_argument("--data", default=str(root / "data" / "bars"))
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--blocks", type=int, default=16, help="CSCV blocks for PBO")
    s.add_argument("--timeout", type=float, help="give up (and cancel) after this many seconds")
    s.add_argument("--priority", type=int, default=0)

    s = add("factor-grid", cmd_factor_grid, "factors x holds x liquidity bands, one job per cell")
    s.add_argument("--factors", required=True, help="comma list (see `mtc factor-test --list`)")
    s.add_argument("--holds", default="5", help="comma list of holding periods in days")
    s.add_argument("--bands", default="all", help='liquidity-rank bands, e.g. "0-500,500-1500,1500-3000"')
    s.add_argument("--prices", default=str(root / "data" / "research" / "prices"))
    s.add_argument("--quantiles", type=int, default=5)
    s.add_argument("--min-price", type=float, default=5.0)
    s.add_argument("--min-dv", type=float, default=1e6)
    s.add_argument("--min-history", type=int, default=260)
    s.add_argument("--min-names", type=int, default=20, help="names per quantile needed to trade a period")
    s.add_argument("--cost", default="cs", help='"cs" or flat bps per side')
    s.add_argument("--impact-dollars", type=float, default=0.0)
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--record-as", default="factor-grid", help="name of the trial record in <state>/sweeps/")
    s.add_argument("--save-json")
    s.add_argument("--timeout", type=float)
    s.add_argument("--priority", type=int, default=0)

    s = add("score", cmd_score, "score unscored news items on several model servers at once")
    s.add_argument("--endpoints", required=True, help="comma list of OpenAI-compatible base URLs")
    s.add_argument("--signals-db", help="default: <state>/signals.db (must be the coordinator's)")
    s.add_argument("--kind", default="news_sentiment")
    s.add_argument("--model", default="default")
    s.add_argument("--prompt-version", default="v1")
    s.add_argument("--batch", type=int, default=20, help="items per job")
    s.add_argument("--latency-min", type=float, default=5.0)
    s.add_argument("--symbols")
    s.add_argument("--limit", type=int)
    s.add_argument("--timeout", type=float)

    s = add("cancel", cmd_cancel, "cancel a group's unfinished jobs")
    s.add_argument("group")

    s = add("sync", cmd_sync, "copy the data directory from another mini (rsync over SSH)", coordinator=False)
    s.add_argument("--from", dest="source", help="HOST:PATH, e.g. research-1:/opt/mtc/engine/data")
    s.add_argument("--to", default=str(root / "data"), help="local directory (default: engine/data)")
    s.add_argument("--dry-run", action="store_true", help="show what would change, copy nothing")
    s.add_argument("--keep-extra", action="store_true", help="don't delete local files missing at the source")
    s.add_argument("--show", action="store_true", help="print this machine's git commit and data versions")

    s = add("bench", cmd_bench, "time a fixed synthetic workload on this machine", coordinator=False)
    s.add_argument("--trials", type=int, default=16)
    s.add_argument("--days", type=int, default=750)
    s.add_argument("--procs", type=int, help="processes for the parallel pass (default: every core)")
    s.add_argument("--minis", type=int, default=0, help="also print the estimate for this many machines like this one")


def _client(a):
    from ..cluster.server import Client
    if not os.environ.get(TOKEN_ENV):
        sys.exit(f"set {TOKEN_ENV} (the same secret the coordinator was started with)")
    return Client(a.coordinator)


def _fail(e) -> None:
    sys.exit(f"cluster: {e}")


# ---- serve / worker -------------------------------------------------------------------------------

def cmd_serve(a, root: Path) -> None:
    import logging

    from ..cluster.server import Coordinator
    if (os.environ.get("MTC_ROLE") or "").strip().lower() == "prod":
        sys.exit("this machine is marked MTC_ROLE=prod: run the coordinator on a research mini")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        co = Coordinator(a.db or str(Path(a.state) / "cluster.db"), host=a.host, port=a.port, lease_ttl=a.lease,
                         signals_db=a.signals_db or str(Path(a.state) / "signals.db"))
    except (ValueError, OSError) as e:
        _fail(e)
    import signal

    def on_term(signum, frame):
        raise KeyboardInterrupt
    for name in ("SIGTERM", "SIGBREAK"):                  # SIGBREAK only exists on Windows
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), on_term)
    print(f"coordinator on {co.url}  queue {co.queue.path}  (Ctrl-C to stop; the queue is kept)", flush=True)
    try:
        co.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        co.httpd.server_close()
        co.queue.close()


def cmd_worker(a, root: Path) -> None:
    from ..cluster import worker as W
    if not os.environ.get(TOKEN_ENV):
        sys.exit(f"set {TOKEN_ENV} (the same secret the coordinator was started with)")
    try:
        w = W.Worker(a.coordinator, name=a.name, root=root, state_dir=a.state, slots=a.slots,
                     kinds=[k for k in a.kinds.split(",") if k] if a.kinds else None, max_cores=a.max_cores,
                     nice=a.nice, allow_prod=a.allow_prod, stop_file=a.stop_file, poll=a.poll,
                     executor="thread" if a.threads else "process", reserve_mem_gb=a.reserve_mem_gb,
                     mem_per_slot_gb=a.mem_per_slot_gb, reserve_cores=a.reserve_cores)
    except (W.ProdRefused, ValueError) as e:
        _fail(e)
    W.setup_logging(a.log or Path(a.state) / "cluster" / "worker.log", a.verbose)
    W.main(w)


# ---- status ---------------------------------------------------------------------------------------

def _ago(seconds: float) -> str:
    return f"{seconds:.0f}s" if seconds < 120 else f"{seconds / 60:.0f}m" if seconds < 7200 else f"{seconds / 3600:.1f}h"


def format_status(st: dict) -> str:
    lines = []
    ws = st.get("workers") or []
    lines.append(f"workers ({len(ws)} heard from in the last 2 minutes)")
    if ws:
        lines.append(f"  {'name':<16} {'role':<8} {'os':<7} {'cores':>5} {'mem GB':>6} {'vram GB':>7} {'load':>5} "
                     f"{'jobs':>7}  {'seen':>5}  notes")
    for w in ws:
        notes = []
        if w.get("stopping"):
            notes.append("stopping")
        if w.get("refusals"):
            notes.append(f"refused {w['refusals']} (stale code/data): {str(w.get('last_refusal') or '')[:70]}")
        cores = w.get("cores") or 0
        if w.get("load") is not None and cores and w["load"] > cores * 1.5:
            notes.append("overloaded")
        gpus = w.get("gpus") or []
        if gpus:                                          # "2x RTX 5080" (names as nvidia-smi reports them)
            names = [str(g.get("name") or "?").replace("NVIDIA ", "").replace("GeForce ", "") for g in gpus]
            notes.insert(0, ", ".join(f"{names.count(n)}x {n}" if names.count(n) > 1 else n
                                      for n in dict.fromkeys(names)))
        mem = "?" if w.get("mem_gb") is None else f"{w['mem_gb']:.0f}"
        vram = "-" if not w.get("vram_gb") else f"{w['vram_gb']:.0f}"
        load = "-" if w.get("load") is None else f"{w['load']:.1f}"
        lines.append(f"  {w['name'][:16]:<16} {str(w.get('role', '?')):<8} {str(w.get('os') or '?'):<7} {cores or '?':>5} "
                     f"{mem:>6} {vram:>7} {load:>5} {str(w.get('running', 0)) + '/' + str(w.get('slots', '?')):>7}  "
                     f"{_ago(w.get('age', 0)):>5}  {'; '.join(notes)}")
    total_slots = sum(w.get("slots") or 0 for w in ws)
    total_mem = sum(w.get("mem_gb") or 0 for w in ws)
    total_vram = sum(w.get("vram_gb") or 0 for w in ws)
    if ws:
        lines.append(f"  total: {total_slots} slots, {sum(w.get('cores') or 0 for w in ws)} cores, {total_mem:.0f} GB memory"
                     + (f", {total_vram:.0f} GB VRAM on {sum(len(w.get('gpus') or []) for w in ws)} NVIDIA GPUs"
                        if total_vram else ""))
    q = st.get("queue") or {}
    lines.append("queue")
    if not q:
        lines.append("  empty")
    for kind, c in sorted(q.items()):
        lines.append(f"  {kind:<14} queued {c['queued']:>5}  running {c['leased']:>4}  done {c['done']:>6}  failed {c['failed']:>4}")
    gs = st.get("groups") or []
    lines.append("groups (newest first)")
    if not gs:
        lines.append("  none")
    for g in gs:
        p = g["progress"]
        state = "cancelled" if g["cancelled"] else "finished" if p["finished"] else "running"
        extra = (f"  {p['failed']} failed" if p["failed"] else "") + (f"  {p['cancelled']} cancelled" if p["cancelled"] else "")
        lines.append(f"  {g['id']}  {g['kind']:<12} {g['name'][:24]:<24} {p['done']:>5}/{p['total']:<5} {state}{extra}  "
                     f"{_ago(st['now'] - g['created'])} ago")
    return "\n".join(lines)


def cmd_status(a, root: Path) -> None:
    from ..cluster.server import ClusterError
    try:
        st = _client(a).status()
    except ClusterError as e:
        _fail(e)
    print(json.dumps(st, indent=1) if a.json else format_status(st))


# ---- sweep ----------------------------------------------------------------------------------------

def _progress_printer():
    last = {"done": -1, "t": 0.0}

    def show(gid, p):
        if p["done"] != last["done"] and (time.time() - last["t"] > 2 or p["finished"]):
            print(f"  group {gid}: {p['done']}/{p['total']} done, {p['leased']} running, {p['queued']} queued",
                  file=sys.stderr, flush=True)
            last.update(done=p["done"], t=time.time())
    return show


def _fmt_params(p: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in p.items())


def print_sweep(name: str, res, blocks: int, state) -> None:
    """The same summary `mtc sweep` prints."""
    from ..research.stats import deflated_sharpe, pbo
    order = sorted(range(res.n_trials), key=lambda i: res.sharpes[i], reverse=True)
    print(f"{name}: {res.n_trials} trials over {len(res.dates)} days")
    for rank, i in enumerate(order[:10], 1):
        print(f"  {rank:>2}. Sharpe {res.sharpes[i]:6.2f}  P&L ${sum(res.pnl[i]):>10,.2f}  {_fmt_params(res.trials[i])}")
    best = res.pnl[res.best]
    try:
        dsr = deflated_sharpe(best, res.n_trials, res.trial_sharpe_var() or None)
        print(f"best: deflated Sharpe {dsr:.1%} (probability its Sharpe beats the luck of {res.n_trials} tries)")
    except ValueError as e:
        print(f"best: deflated Sharpe n/a ({e})")
    if res.n_trials >= 2:
        try:
            r = pbo(res.matrix(), blocks)
            print(f"PBO {r['pbo']:.0%} over {r['n_splits']} splits (chance the in-sample winner is below median out of sample)")
        except ValueError as e:
            print(f"PBO n/a ({e})")
    print(f"recorded in {Path(state) / 'sweeps' / (name + '.json')}")


def cmd_sweep(a, root: Path) -> None:
    from ..cluster.jobs import ClusterBackend, GroupFailed
    from ..cluster.server import ClusterError
    from ..research.sweep import parse_grid, sweep
    backend = ClusterBackend(_client(a), root, timeout=a.timeout, progress=_progress_printer(), priority=a.priority)
    t0 = time.time()
    try:
        res = sweep(a.config, a.name, parse_grid(a.grid), a.data, a.start, a.end, state_dir=a.state, backend=backend)
    except (ClusterError, GroupFailed, TimeoutError, ValueError) as e:
        _fail(e)
    except KeyboardInterrupt:
        sys.exit("cancelled")
    print_sweep(a.name, res, a.blocks, a.state)
    print(f"cluster group {backend.group_id}: {res.n_trials} trials in {time.time() - t0:.1f}s")


# ---- factor grid ----------------------------------------------------------------------------------

def record_trials(state_dir, name: str, n_trials: int, detail: dict) -> Path:
    """Add n_trials to <state>/sweeps/<name>.json (the same record `mtc sweep` keeps), because
    every cell of a factor grid is one more thing that was tried."""
    d = Path(state_dir) / "sweeps"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{name}.json"
    old = json.loads(path.read_text()) if path.exists() else {}
    history = old.get("sweeps", [])
    history.append({"at": datetime.now().isoformat(timespec="seconds"), "n_trials": n_trials, **detail})
    rec = {**old, "strategy": name, "n_trials": sum(h["n_trials"] for h in history),
           "updated": history[-1]["at"], "sweeps": history}
    path.write_text(json.dumps(rec, indent=2))
    return path


def _num(x, fmt: str) -> str:
    return "n/a" if x is None else format(x, fmt)


def format_factor_grid(cells: list[dict]) -> str:
    """cells: [{"factor", "band", "hold", "rebalances", "stats"}]"""
    lines = [f"{'factor':<15} {'band':<10} {'hold':>4} {'rebal':>5} {'names':>5} {'gross/yr':>8} {'net/yr':>8} "
             f"{'net Sh':>6} {'net t':>6} {'IC':>7} {'IC t':>5} {'turn':>5} {'cost':>5}"]
    for c in cells:
        s = c["stats"]
        g, n = s.get("gross") or {}, s.get("net") or {}
        lines.append(f"{c['factor']:<15} {c['band']:<10} {c['hold']:>4} {c['rebalances']:>5} {_num(s.get('names'), '.0f'):>5} "
                     f"{_num(g.get('ann_ret'), '+.1%'):>8} {_num(n.get('ann_ret'), '+.1%'):>8} {_num(n.get('sharpe'), '.2f'):>6} "
                     f"{_num(n.get('t'), '.1f'):>6} {_num(s.get('ic_mean'), '+.3f'):>7} {_num(s.get('ic_t'), '.1f'):>5} "
                     f"{_num(s.get('turnover'), '.0%'):>5} {_num(s.get('cost_bps'), '.0f'):>5}")
    return "\n".join(lines)


def cmd_factor_grid(a, root: Path) -> None:
    from statistics import NormalDist

    from ..cluster import jobs as J
    from ..cluster.server import ClusterError
    factors = [f for f in a.factors.split(",") if f]
    try:
        holds = [int(h) for h in a.holds.split(",") if h]
        bands = J.parse_bands(a.bands)
    except ValueError as e:
        _fail(e)
    universe = {"min_price": a.min_price, "min_dv": a.min_dv, "min_history": a.min_history}
    jobs = J.factor_grid_jobs(root, a.prices, factors, holds, bands, universe, a.quantiles, a.cost,
                              a.impact_dollars, a.min_names, a.start, a.end, a.priority)
    t0 = time.time()
    try:
        g = J.run_group(_client(a), jobs, name=f"{len(factors)}f x {len(holds)}h x {len(bands)}u",
                        kind="factor_test", timeout=a.timeout, progress=_progress_printer())
    except (ClusterError, J.GroupFailed, TimeoutError) as e:
        _fail(e)
    except KeyboardInterrupt:
        sys.exit("cancelled")
    cells = [{"factor": j["payload"]["factor"], "band": j["payload"]["band"], "hold": j["payload"]["hold"],
              "rebalances": j["result"]["rebalances"], "stats": j["result"]["stats"]} for j in g["jobs"]]
    print(format_factor_grid(cells))
    n = len(cells)
    bar = NormalDist().inv_cdf(1 - 0.025 / n)
    ts = [abs(c["stats"]["net"]["t"]) for c in cells if (c["stats"].get("net") or {}).get("t") is not None]
    print(f"{n} cells tested in {time.time() - t0:.1f}s (group {g['id']}). With {n} tries, a net |t| below {bar:.1f} "
          f"is what luck alone produces (Bonferroni, 5%); best here: {max(ts) if ts else float('nan'):.1f}")
    path = record_trials(a.state, a.record_as, n, {"factors": factors, "holds": holds,
                                                    "bands": [b["label"] for b in bands], "group": g["id"]})
    print(f"recorded {n} trials in {path}")
    if a.save_json:
        Path(a.save_json).write_text(json.dumps({f"{c['factor']}/{c['band']}/{c['hold']}": c["stats"] for c in cells}, indent=1))


# ---- score / cancel / sync / bench ------------------------------------------------------------------

def cmd_score(a, root: Path) -> None:
    from ..cluster import jobs as J
    from ..cluster.server import ClusterError
    from ..signals.store import SignalStore
    store = SignalStore(a.signals_db or Path(a.state) / "signals.db")
    try:
        jobs = J.llm_score_jobs(store, [e for e in a.endpoints.split(",") if e], a.kind, a.model, a.prompt_version,
                                a.batch, a.latency_min, symbols=a.symbols.split(",") if a.symbols else None,
                                max_items=a.limit)
    except ValueError as e:
        _fail(e)
    finally:
        store.db.close()
    if not jobs:
        print("nothing to score")
        return
    try:
        g = J.run_group(_client(a), jobs, name=f"{a.kind}/{a.model}/{a.prompt_version}", kind="llm_score",
                        timeout=a.timeout, progress=_progress_printer())
    except (ClusterError, J.GroupFailed, TimeoutError) as e:
        _fail(e)
    scored = sum(j["result"]["scored"] for j in g["jobs"])
    errors = sum(j["result"]["errors"] for j in g["jobs"])
    print(f"scored {scored}, errors {errors} in {len(jobs)} batches (group {g['id']}); "
          "the coordinator wrote them to its signals db")


def cmd_cancel(a, root: Path) -> None:
    from ..cluster.server import ClusterError
    try:
        print(f"cancelled {_client(a).cancel(a.group)['cancelled']} unfinished jobs of group {a.group}")
    except ClusterError as e:
        _fail(e)


def cmd_sync(a, root: Path) -> None:
    from ..cluster import sync as S
    if a.show or not a.source:
        dirs = [d for d in ("config", "data/bars", "data/research/prices") if (root / d).exists()]
        info = S.describe(root, dirs)
        print(f"git {info['git']}")
        for d, v in info["data"].items():
            print(f"  {d:<24} {v['files']:>6} files  {v['bytes'] / 2 ** 20:>10.1f} MB")
        if not a.source:
            if not a.show:
                sys.exit("give --from HOST:PATH to copy data, or --show")
            return
    try:
        code = S.sync(a.source, a.to, dry_run=a.dry_run, delete=not a.keep_extra)
    except (ValueError, OSError) as e:
        _fail(e)
    if code == S.NO_RSYNC:
        sys.exit("nothing copied: rsync is not installed (see the note above)")
    if code:
        sys.exit(f"rsync exited with {code}")
    print("dry run: nothing copied" if a.dry_run else f"synced into {a.to}; code is synced with git pull")


def cmd_bench(a, root: Path) -> None:
    from ..cluster.jobs import bench
    from ..cluster.worker import detect
    hw = detect()
    print(f"machine ({hw['os']}): {hw['cores']} cores" + (f" ({hw['perf_cores']} performance)" if hw["perf_cores"] else "")
          + (f", {hw['mem_gb']:.0f} GB" if hw["mem_gb"] else "")
          + (f", {len(hw['gpus'])} NVIDIA GPU(s) with {hw['vram_gb']:.0f} GB VRAM (not used by backtests)"
             if hw["gpus"] else ""))
    r = bench(a.trials, a.days, a.procs)
    print(f"workload: sweep backtests, 2 symbols x {r['days']} daily bars each, through the real engine")
    print(f"one core:   {r['serial_s_per_trial'] * 1000:.0f} ms per trial = {r['per_core_per_min']:.0f} trials/minute per core")
    if "machine_per_min" in r:
        print(f"{r['procs']} processes: {r['machine_per_min']:.0f} trials/minute for the machine = "
              f"{r['per_core_parallel_per_min']:.0f} per core ({r['efficiency']:.0%} of {r['procs']} x one core; "
              "efficiency cores and memory bandwidth are why it isn't 100%)")
        if a.minis:
            rate = a.minis * r["machine_per_min"]
            print(f"{a.minis} minis like this one: about {rate:.0f} trials/minute, "
                  f"so a 10,000-trial sweep takes about {10000 / rate:.1f} minutes")
