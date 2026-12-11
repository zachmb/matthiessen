"""A worker: leases jobs from the coordinator and runs them on this machine (Mac, Linux PC or
Windows PC; WSL2 counts as Linux).

  mtc cluster worker --coordinator http://research-1:8788 [--slots N] [--kinds ...] [--nice 10]
                     [--reserve-cores N]

Up to `slots` jobs run at once in a process pool. While a job runs the worker heartbeats so the
coordinator knows it is alive; if the worker dies the lease runs out and the job goes to another
machine. To stop gracefully, send SIGTERM (Ctrl-C or Ctrl-Break on Windows) or create the STOP
file: the worker stops taking jobs, finishes the ones it has, and exits.

The production box is protected: with MTC_ROLE=prod the worker refuses to start unless
--allow-prod is given together with --max-cores, and then it runs at low priority. A Windows
machine is never accepted as prod.
"""
from __future__ import annotations

import logging
import os
import shutil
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


def os_name(platform: str | None = None) -> str:
    """"macos", "linux" (including WSL2) or "windows"; anything else is reported as it is."""
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        return "macos"
    if plat in ("win32", "cygwin"):
        return "windows"
    return "linux" if plat.startswith("linux") else plat


def parse_meminfo(text: str) -> int | None:
    """Total memory in bytes from the text of /proc/meminfo ("MemTotal:  65806308 kB")."""
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            try:
                return int(parts[1]) * (1024 if len(parts) > 2 and parts[2].lower() == "kb" else 1)
            except (IndexError, ValueError):
                return None
    return None


def _mem_linux(path: str = "/proc/meminfo") -> int | None:
    try:
        mem = parse_meminfo(Path(path).read_text())
    except OSError:
        mem = None
    if mem is None:
        try:
            mem = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except (ValueError, OSError, AttributeError):
            pass
    return mem


def _mem_windows() -> int | None:
    """Physical memory in bytes from GlobalMemoryStatusEx (ctypes, no extra package)."""
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return int(st.ullTotalPhys)
    except (OSError, AttributeError, ImportError, ValueError):
        pass
    return None


def usable_cores() -> int:
    """Cores this process may actually use. On Linux that is the affinity mask, which is
    smaller than the machine inside a container, a cgroup cpuset or under taskset."""
    try:
        n = len(os.sched_getaffinity(0))
        if n:
            return n
    except (AttributeError, OSError):
        pass
    return os.cpu_count() or 1


NVIDIA_SMI_ARGS = ["--query-gpu=name,memory.total", "--format=csv,noheader,nounits"]


def parse_nvidia_smi(text: str) -> list[dict]:
    """[{"name", "vram_gb"}, ...] from `nvidia-smi --query-gpu=name,memory.total
    --format=csv,noheader,nounits` (one "name, MiB" line per GPU). Lines that don't parse are
    skipped."""
    gpus = []
    for line in text.splitlines():
        name, _, mib = line.strip().rpartition(",")
        try:
            vram = float(mib.strip())
        except ValueError:
            continue
        if name.strip():
            gpus.append({"name": name.strip(), "vram_gb": round(vram / 1024, 1)})
    return gpus


def detect_gpus(run=subprocess.run, which=shutil.which) -> list[dict]:
    """NVIDIA GPUs in this machine, or [] when there is no nvidia-smi (every Mac, and PCs
    without the driver) or it fails."""
    exe = which("nvidia-smi")
    if not exe:
        return []
    try:
        out = run([exe, *NVIDIA_SMI_ARGS], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_nvidia_smi(out.stdout or "") if out.returncode == 0 else []


def detect(platform: str | None = None) -> dict:
    """Cores, memory and GPUs of this machine.
      cores       cores this process may use (Linux: the affinity mask)
      perf_cores  performance cores on Apple silicon (None elsewhere)
      mem_gb      system memory. On a Mac this is the unified memory the GPU shares; on a PC
                  it is separate from the GPUs' own memory.
      os          "macos", "linux" (also WSL2) or "windows"
      gpus        NVIDIA GPUs as [{"name", "vram_gb"}] ([] on Macs)
      vram_gb     their memory added up (None without NVIDIA GPUs)"""
    plat = sys.platform if platform is None else platform
    name = os_name(plat)
    mem, perf = None, None
    if name == "macos":
        mem, perf = _sysctl("hw.memsize"), _sysctl("hw.perflevel0.logicalcpu")
    elif name == "windows":
        mem = _mem_windows()
    else:
        mem = _mem_linux()
    gpus = [] if name == "macos" else detect_gpus()
    return {"cores": usable_cores(), "perf_cores": perf, "mem_gb": round(mem / 2 ** 30, 1) if mem else None,
            "os": name, "gpus": gpus, "vram_gb": round(sum(g["vram_gb"] for g in gpus), 1) if gpus else None}


def check_role(allow_prod: bool = False, max_cores: int | None = None, env=None, platform: str | None = None) -> str:
    """Returns the machine's role. Raises ProdRefused on the prod box unless explicitly allowed
    with a core cap, and always on Windows (the prod role is for the Mac/Linux box only)."""
    role = ((os.environ if env is None else env).get("MTC_ROLE") or "research").strip().lower()
    if role == "prod":
        if os_name(platform) == "windows":
            raise ProdRefused("MTC_ROLE=prod on a Windows machine: Windows boxes are research only "
                              "(see docs/CLUSTER.md). Not starting.")
        if not allow_prod:
            raise ProdRefused("this machine is marked MTC_ROLE=prod: research jobs must not compete with "
                              "trading. Not starting. (Override: --allow-prod --max-cores N.)")
        if not max_cores or max_cores < 1:
            raise ProdRefused("--allow-prod needs --max-cores N so the worker can never take the whole machine")
    return role


GPU_RESERVE_CORES = 2                # cores left alone per NVIDIA GPU unless --reserve-cores says otherwise
WINDOWS_MAX_SLOTS = 61               # ProcessPoolExecutor's limit on Windows


def plan_slots(cores: int, mem_gb: float | None, slots: int | None = None, max_cores: int | None = None,
               reserve_mem_gb: float = 0.0, mem_per_slot_gb: float = 2.0, reserve_cores: int | None = None,
               gpus: int = 0) -> int:
    """How many jobs to run at once.

    Default: all usable cores but one, minus reserve_cores. A model server on a GPU node still
    needs CPU (tokenizing, scheduling, feeding the GPUs), and backtests filling every core make
    its answers slow. So when reserve_cores is not given and the machine has NVIDIA GPUs,
    GPU_RESERVE_CORES per GPU are left alone; pass reserve_cores=0 for a GPU node that serves
    no model. An explicit `slots` is taken as asked, limited only by an explicit reserve_cores.
    Never more than max_cores, and never more than fit in system memory after reserve_mem_gb
    (what a model server holds in system memory: all of the model on a Mac, little on a GPU
    node where the weights are in VRAM) at mem_per_slot_gb each. Always at least 1."""
    reserve = max(0, reserve_cores) if reserve_cores is not None else GPU_RESERVE_CORES * max(0, gpus)
    if slots:
        n = min(slots, max(1, cores - reserve_cores)) if reserve_cores else slots
    else:
        n = max(1, cores - 1 - reserve)
    if max_cores:
        n = min(n, max_cores)
    if mem_gb and mem_per_slot_gb > 0:
        n = min(n, max(1, int((mem_gb - reserve_mem_gb) // mem_per_slot_gb)))
    return max(1, n)


def stop_path(stop_file: str | Path | None, state_dir: str | Path, flavour=Path):
    """Where the STOP file is: the given path (with ~ and environment variables such as
    %USERPROFILE% or $HOME expanded) or <state>/cluster/STOP. Built with pathlib, so Windows
    drive letters, backslashes and UNC paths work."""
    if stop_file:
        p = flavour(os.path.expandvars(str(stop_file)))
        return p.expanduser() if hasattr(p, "expanduser") else p
    return flavour(str(state_dir)) / "cluster" / "STOP"


def lower_priority(nice: int, platform: str | None = None) -> str:
    """Lower this process's priority (job processes inherit it). POSIX: os.nice. Windows has
    no os.nice: use psutil when it is installed, otherwise carry on at normal priority and say
    so. Returns what was done: "nice", "psutil", "skipped" or "failed"."""
    if nice <= 0:
        return "skipped"
    if os_name(platform) != "windows" and hasattr(os, "nice"):
        try:
            os.nice(nice)
            return "nice"
        except OSError as e:
            log.warning("could not lower priority: %s", e)
            return "failed"
    try:
        import psutil
    except ImportError:
        log.warning("no os.nice on this platform and psutil is not installed: running at normal priority "
                    "(pip install psutil, or start the worker with `start /belownormal`)")
        return "skipped"
    try:
        cls = getattr(psutil, "IDLE_PRIORITY_CLASS" if nice >= PROD_MIN_NICE else "BELOW_NORMAL_PRIORITY_CLASS")
        psutil.Process().nice(cls)                # children started later inherit these two classes
        return "psutil"
    except Exception as e:                        # psutil raises its own error types
        log.warning("could not lower priority with psutil: %s", e)
        return "failed"


def install_stop_signals(handler, signal_module=None) -> list[str]:
    """Call handler(signum, frame) on every stop signal this platform has: SIGTERM and SIGINT
    everywhere, SIGBREAK (Ctrl-Break, and what service wrappers send) on Windows, where SIGTERM
    is never delivered. Returns the names installed; one that cannot be set is skipped."""
    import signal
    sig = signal_module or signal
    done = []
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        num = getattr(sig, name, None)
        if num is None:
            continue
        try:
            sig.signal(num, handler)
            done.append(name)
        except (ValueError, OSError, RuntimeError) as e:
            log.warning("could not handle %s: %s", name, e)
    return done


def _init_process(nice_now: int) -> None:
    # One thread per job process: the slots are the parallelism. Must be set before numpy loads.
    for k in ("VECLIB_MAXIMUM_THREADS", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(k, "1")
    import signal
    for name, action in (("SIGINT", signal.SIG_IGN), ("SIGBREAK", signal.SIG_IGN),   # the parent decides when to stop
                         ("SIGTERM", signal.SIG_DFL)):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), action)
            except (ValueError, OSError):
                pass


class Worker:
    def __init__(self, coordinator: str | None = None, token: str | None = None, name: str | None = None,
                 root: str | Path = ".", state_dir: str | Path | None = None, slots: int | None = None,
                 kinds: list[str] | None = None, max_cores: int | None = None, nice: int = 10,
                 allow_prod: bool = False, stop_file: str | Path | None = None, poll: float = 2.0,
                 executor: str = "process", reserve_mem_gb: float = 0.0, mem_per_slot_gb: float = 2.0,
                 env=None, client: Client | None = None, reserve_cores: int | None = None, hw: dict | None = None):
        self.role = check_role(allow_prod, max_cores, env)
        self.nice = max(nice, PROD_MIN_NICE) if self.role == "prod" else nice
        self.hw = hw or detect()
        self.name = name or socket.gethostname().split(".")[0]
        self.root = str(Path(root).resolve())
        self.state_dir = str(state_dir) if state_dir else str(Path(self.root) / "state")
        self.slots = plan_slots(self.hw["cores"], self.hw.get("mem_gb"), slots, max_cores, reserve_mem_gb,
                                mem_per_slot_gb, reserve_cores, len(self.hw.get("gpus") or []))
        if self.hw.get("os") == "windows" and executor != "thread":
            self.slots = min(self.slots, WINDOWS_MAX_SLOTS)
        unknown = set(kinds or []) - set(J.DEFAULT_KINDS)
        if unknown:
            raise ValueError(f"unknown or disabled job kinds {sorted(unknown)}; allowed: {', '.join(J.DEFAULT_KINDS)}")
        self.kinds = list(kinds or J.DEFAULT_KINDS)
        self.stop_file = stop_path(stop_file, self.state_dir)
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
        except (OSError, AttributeError):           # Windows has no load average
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
        gpus = self.hw.get("gpus") or []
        log.info("worker %s (%s): %s slots on %s cores, %s GB, %s, kinds %s, nice %s, role %s, coordinator %s",
                 self.name, self.hw.get("os"), self.slots, self.hw["cores"], self.hw.get("mem_gb"),
                 f"{len(gpus)} GPU(s) with {self.hw.get('vram_gb')} GB VRAM" if gpus else "no NVIDIA GPU",
                 ",".join(self.kinds), self.nice, self.role, self.client.url)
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
    """Run a worker in the foreground at low priority. SIGTERM/SIGINT (and SIGBREAK on Windows)
    finish the current jobs and exit."""
    lower_priority(worker.nice)                                    # inherited by the job processes

    def on_signal(signum, _frame):
        log.info("signal %s: finishing current jobs, taking no more", signum)
        worker.stop()
    install_stop_signals(on_signal)
    return worker.run()
