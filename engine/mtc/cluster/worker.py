"""A worker: leases jobs from the coordinator and runs them on this mini.

  mtc cluster worker --coordinator http://research-1:8788 [--slots N] [--kinds ...] [--nice 10]

Up to `slots` jobs run at once in a process pool. While a job runs the worker heartbeats so the
coordinator knows it is alive; if the worker dies the lease runs out and the job goes to another
mini. To stop gracefully, send SIGTERM or create the STOP file: the worker stops taking jobs,
finishes the ones it has, and exits.

The production box is protected: with MTC_ROLE=prod the worker refuses to start unless
--allow-prod is given together with --max-cores, and then it runs at low priority.
"""
from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import asdict
from pathlib import Path

from . import jobs as J
from . import sync
from .server import Client, ClusterError

log = logging.getLogger("mtc.cluster.worker")

PROD_MIN_NICE = 15
EXCLUDE_SECONDS = 60.0               # how long a refused data version is skipped before retrying


class ProdRefused(RuntimeError):
    pass


def _sysctl(name: str) -> int | None:
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, timeout=5)
        return int(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def detect() -> dict:
    """Cores and memory of this machine. perf_cores is the number of performance cores on Apple
    silicon (None elsewhere)."""
    cores = os.cpu_count() or 1
    mem, perf = None, None
    if sys.platform == "darwin":
        mem, perf = _sysctl("hw.memsize"), _sysctl("hw.perflevel0.logicalcpu")
    else:
        try:
            mem = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except (ValueError, OSError, AttributeError):
            pass
    return {"cores": cores, "perf_cores": perf, "mem_gb": round(mem / 2 ** 30, 1) if mem else None}


def check_role(allow_prod: bool = False, max_cores: int | None = None, env=None) -> str:
    """Returns the machine's role. Raises ProdRefused on the prod box unless explicitly allowed
    with a core cap."""
    role = ((os.environ if env is None else env).get("MTC_ROLE") or "research").strip().lower()
    if role == "prod":
        if not allow_prod:
            raise ProdRefused("this machine is marked MTC_ROLE=prod: research jobs must not compete with "
                              "trading. Not starting. (Override: --allow-prod --max-cores N.)")
        if not max_cores or max_cores < 1:
            raise ProdRefused("--allow-prod needs --max-cores N so the worker can never take the whole machine")
    return role


def plan_slots(cores: int, mem_gb: float | None, slots: int | None = None, max_cores: int | None = None,
               reserve_mem_gb: float = 0.0, mem_per_slot_gb: float = 2.0) -> int:
    """How many jobs to run at once: asked-for slots (default: all cores but one), never more
    than max_cores, and never more than fit in memory after reserve_mem_gb (what the model
    server on this mini uses) at mem_per_slot_gb each."""
    n = slots if slots else max(1, cores - 1)
    if max_cores:
        n = min(n, max_cores)
    if mem_gb and mem_per_slot_gb > 0:
        n = min(n, max(1, int((mem_gb - reserve_mem_gb) // mem_per_slot_gb)))
    return max(1, n)


def _init_process(nice_now: int) -> None:
    # One thread per job process: the slots are the parallelism. Must be set before numpy loads.
    for k in ("VECLIB_MAXIMUM_THREADS", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(k, "1")
    import signal
    signal.signal(signal.SIGINT, signal.SIG_IGN)     # the parent decides when to stop
    signal.signal(signal.SIGTERM, signal.SIG_DFL)


class Worker:
    def __init__(self, coordinator: str | None = None, token: str | None = None, name: str | None = None,
                 root: str | Path = ".", state_dir: str | Path | None = None, slots: int | None = None,
                 kinds: list[str] | None = None, max_cores: int | None = None, nice: int = 10,
                 allow_prod: bool = False, stop_file: str | Path | None = None, poll: float = 2.0,
                 executor: str = "process", reserve_mem_gb: float = 0.0, mem_per_slot_gb: float = 2.0,
                 env=None, client: Client | None = None):
        self.role = check_role(allow_prod, max_cores, env)
        self.nice = max(nice, PROD_MIN_NICE) if self.role == "prod" else nice
        self.hw = detect()
        self.name = name or socket.gethostname().split(".")[0]
        self.root = str(Path(root).resolve())
        self.state_dir = str(state_dir) if state_dir else str(Path(self.root) / "state")
        self.slots = plan_slots(self.hw["cores"], self.hw["mem_gb"], slots, max_cores, reserve_mem_gb, mem_per_slot_gb)
        unknown = set(kinds or []) - set(J.DEFAULT_KINDS)
        if unknown:
            raise ValueError(f"unknown or disabled job kinds {sorted(unknown)}; allowed: {', '.join(J.DEFAULT_KINDS)}")
        self.kinds = list(kinds or J.DEFAULT_KINDS)
        self.stop_file = Path(stop_file) if stop_file else Path(self.state_dir) / "cluster" / "STOP"
        self.poll = poll
        self.executor = executor
        self.client = client or Client(coordinator, token)
        self.lease_ttl = 60.0
        self.done_count = 0
        self.failed_count = 0
        self.refused_count = 0
        self._stop = threading.Event()
        self._running: dict = {}                  # future -> job
        self._unsent: list[tuple] = []            # results the coordinator hasn't acknowledged yet
        self._exclude: dict[str, float] = {}      # data_version -> when we refused it
        self._pool = None

    # ---- control --------------------------------------------------------------------------------
    def stop(self) -> None:
        """Stop leasing; run() returns once the current jobs are finished and reported."""
        self._stop.set()

    @property
    def stopping(self) -> bool:
        if not self._stop.is_set() and self.stop_file.exists():
            log.info("STOP file %s found: finishing current jobs, taking no more", self.stop_file)
            self._stop.set()
        return self._stop.is_set()

    def _info(self) -> dict:
        try:
            load = round(os.getloadavg()[0], 2)
        except OSError:
            load = None
        return {"worker": self.name, "host": socket.gethostname(), **self.hw, "load": load, "slots": self.slots,
                "kinds": self.kinds, "role": self.role, "nice": self.nice, "pid": os.getpid(),
                "busy": len(self._running), "stopping": self._stop.is_set(), "git": sync.git_head(self.root)[:10]}

    def _new_pool(self):
        if self.executor == "thread":
            return ThreadPoolExecutor(max_workers=self.slots, thread_name_prefix="mtc-job")
        return ProcessPoolExecutor(max_workers=self.slots, initializer=_init_process, initargs=(self.nice,))

    # ---- one job --------------------------------------------------------------------------------
    def _check_version(self, job: dict) -> str | None:
        """None if this machine has the code and data the job was submitted against, else why not."""
        want = job.get("data_version")
        if not want:
            return None
        ctx = J.Ctx(root=self.root)
        paths = J.job_data_paths(job["kind"], job["payload"])
        for p in paths:
            J.safe_path(ctx, p)                                   # raises JobError outside the roots
        have = sync.data_version(self.root, paths, ttl=15.0)
        if have == want:
            return None
        return (f"data_version mismatch: job wants {want}, {self.name} has {have} "
                f"(git {sync.git_head(self.root)[:10]}, paths {', '.join(paths)}). "
                "git pull and `mtc cluster sync` on this machine.")

    def _start(self, job: dict) -> None:
        try:
            why = self._check_version(job)
        except J.JobError as e:
            self._report_fail(job, str(e), retry=False)
            return
        if why:
            log.warning("refusing job %s: %s", job["id"], why)
            self.refused_count += 1
            self._exclude[job["data_version"]] = time.time()
            self._safely(self.client.refuse, self.name, job["id"], why)
            return
        ctx = asdict(J.Ctx(root=self.root, state_dir=self.state_dir, worker=self.name,
                           data_version=job.get("data_version")))
        try:
            fut = self._pool.submit(J.run_job, job["kind"], job["payload"], ctx)
        except (BrokenProcessPool, RuntimeError) as e:
            log.error("process pool broken (%s); restarting it", e)
            self._pool = self._new_pool()
            fut = self._pool.submit(J.run_job, job["kind"], job["payload"], ctx)
        self._running[fut] = job
        log.info("started %s %s (attempt %s)", job["kind"], job["id"], job.get("attempts"))

    def _safely(self, fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except ClusterError as e:
            log.warning("%s", e)
            return None

    def _report_fail(self, job: dict, error: str, retry: bool = True) -> None:
        self.failed_count += 1
        log.error("job %s failed: %s", job["id"], error.splitlines()[-1] if error else "")
        self._unsent.append(("fail", job["id"], error, retry))

    def _reap(self, done) -> None:
        for fut in done:
            job = self._running.pop(fut)
            exc = fut.exception()
            if exc is None:
                out = fut.result()
                self.done_count += 1
                log.info("finished %s %s in %.2fs", job["kind"], job["id"], out["seconds"])
                self._unsent.append(("result", job["id"], out["result"], None))
            elif isinstance(exc, BrokenProcessPool):
                self._report_fail(job, "worker process died (out of memory or killed)")
                self._pool = self._new_pool()
            else:
                self._report_fail(job, f"{type(exc).__name__}: {exc}", retry=not isinstance(exc, J.JobError))

    def _flush(self) -> bool:
        """Post finished results/failures. Anything the coordinator can't take right now is kept
        and tried again (a repeat is harmless: results are idempotent)."""
        keep = []
        for kind, jid, body, retry in self._unsent:
            try:
                if kind == "result":
                    self.client.result(self.name, jid, body)
                else:
                    self.client.fail(self.name, jid, body, retry)
            except ClusterError as e:
                if e.code in (400, 404, 413):                     # it will never be accepted
                    log.error("dropping %s for %s: %s", kind, jid, e)
                else:
                    keep.append((kind, jid, body, retry))
        self._unsent = keep
        return not keep

    # ---- the loop -------------------------------------------------------------------------------
    def run(self) -> dict:
        self._pool = self._new_pool()
        log.info("worker %s: %s slots on %s cores, %s GB, kinds %s, nice %s, role %s, coordinator %s",
                 self.name, self.slots, self.hw["cores"], self.hw["mem_gb"], ",".join(self.kinds), self.nice,
                 self.role, self.client.url)
        last_beat, backoff = 0.0, 0.0
        try:
            while True:
                self._reap([f for f in list(self._running) if f.done()])
                self._flush()
                stopping = self.stopping
                if stopping and not self._running:
                    break
                now = time.time()
                if self._running and now - last_beat >= self.lease_ttl / 3:
                    r = self._safely(self.client.heartbeat, **self._info(), jobs=[j["id"] for j in self._running.values()])
                    last_beat = now
                    for jid, alive in ((r or {}).get("alive") or {}).items():
                        if not alive:
                            log.warning("job %s is no longer ours (cancelled or lease lost); its result will be ignored", jid)
                leased = False
                if not stopping and len(self._running) < self.slots and now >= backoff:
                    self._exclude = {v: t for v, t in self._exclude.items() if now - t < EXCLUDE_SECONDS}
                    try:
                        r = self.client.lease(**self._info(), exclude_versions=sorted(self._exclude))
                        backoff = 0.0
                    except ClusterError as e:
                        log.warning("%s; retrying in 10s", e)
                        r, backoff = None, now + 10.0
                    if r and r.get("job"):
                        self.lease_ttl = float(r.get("lease_ttl") or self.lease_ttl)
                        self._start(r["job"])
                        leased = True
                if leased:
                    continue
                if self._running:
                    wait(list(self._running), timeout=min(self.poll, self.lease_ttl / 3), return_when=FIRST_COMPLETED)
                else:
                    self._stop.wait(self.poll)
        finally:
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._reap([f for f in list(self._running) if f.done() and not f.cancelled()])
            for _ in range(3):
                if self._flush():
                    break
                time.sleep(1.0)
            log.info("worker %s stopped: %s done, %s failed, %s refused", self.name, self.done_count,
                     self.failed_count, self.refused_count)
        return {"done": self.done_count, "failed": self.failed_count, "refused": self.refused_count}


def setup_logging(path: str | Path, verbose: bool = False) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("mtc.cluster")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for h in (logging.FileHandler(path), logging.StreamHandler(sys.stderr)):
        h.setFormatter(fmt)
        root.addHandler(h)


def main(worker: Worker) -> dict:
    """Run a worker in the foreground: low priority, SIGTERM/SIGINT finish current jobs and exit."""
    import signal
    if worker.nice > 0:
        try:
            os.nice(worker.nice)                                   # inherited by the job processes
        except OSError as e:
            log.warning("could not lower priority: %s", e)

    def on_signal(signum, _frame):
        log.info("signal %s: finishing current jobs, taking no more", signum)
        worker.stop()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    return worker.run()
