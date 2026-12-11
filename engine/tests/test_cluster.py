import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from mtc.cluster import jobs as J
from mtc.cluster import sync
from mtc.cluster.queue import JobQueue
from mtc.cluster.server import Client, ClusterError, Coordinator, check_bind, private_address
from mtc.cluster import worker as W
from mtc.cluster.worker import ProdRefused, Worker, check_role, plan_slots
from mtc.data import synthetic, write_symbol
from mtc.research.sweep import load_record, sweep

try:
    import numpy as np
except ImportError:                                   # numpy is an optional research extra
    np = None

import logging

logging.getLogger("mtc.cluster").setLevel(logging.CRITICAL)      # expected refusals/failures are noisy
TOKEN = "test-token-0123456789abcdef"

CONFIG = """
[firm]
fee_bps = 0.0
slippage_bps = 0.0

[strategy.ou]
path = "strategies.examples.ou_reversion:OUReversion"
owner = "test"
stage = "backtest"
symbols = ["AAA"]
params = { lookback = 20, entry_z = 1.0, size = 50 }
limits = { max_position = 100, max_order_qty = 100, max_gross = 1e9, daily_loss_limit = 1e9 }
"""


def job(kind="sweep_trial", **kw):
    return {"kind": kind, "payload": {"n": kw.pop("n", 0)}, **kw}


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.q = JobQueue(Path(self.tmp.name) / "q.db")

    def tearDown(self):
        self.q.close()
        self.tmp.cleanup()

    def test_lease_order_and_kinds(self):
        self.q.submit([job(n=1), job(n=2, priority=5), job("factor_test", n=3)], now=100)
        self.assertIsNone(self.q.lease("w", ["llm_score"]))
        self.assertEqual(self.q.lease("w", ["sweep_trial"])["payload"]["n"], 2)        # priority first
        self.assertEqual(self.q.lease("w", ["sweep_trial"])["payload"]["n"], 1)
        self.assertEqual(self.q.lease("w")["kind"], "factor_test")
        self.assertIsNone(self.q.lease("w"))

    def test_atomic_lease_two_threads_two_connections(self):
        n = 60
        self.q.submit([job(n=i) for i in range(n)])
        other = JobQueue(self.q.path)                   # a second connection to the same file
        got = {"a": [], "b": []}
        start = threading.Barrier(2)

        def take(name, q):
            start.wait()
            while (j := q.lease(name)) is not None:
                got[name].append(j["id"])
        ts = [threading.Thread(target=take, args=("a", self.q)), threading.Thread(target=take, args=("b", other))]
        [t.start() for t in ts]
        [t.join(20) for t in ts]
        other.close()
        both = got["a"] + got["b"]
        self.assertEqual(len(both), n)
        self.assertEqual(len(set(both)), n)             # nobody got the same job twice

    def test_lease_expiry_requeues_then_fails(self):
        jid = self.q.submit([job(max_attempts=2)], now=0)["ids"][0]
        self.assertEqual(self.q.lease("dead", ttl=60, now=0)["id"], jid)
        self.assertIsNone(self.q.lease("w2", now=30))                   # still held
        self.assertTrue(self.q.heartbeat(jid, "dead", ttl=60, now=50))  # extended to 110
        self.assertIsNone(self.q.lease("w2", now=100))
        j = self.q.lease("w2", ttl=60, now=111)                         # crashed worker: requeued
        self.assertEqual((j["id"], j["attempts"]), (jid, 2))
        self.assertFalse(self.q.heartbeat(jid, "dead", now=112))        # the old worker lost it
        self.assertIsNone(self.q.lease("w3", now=500))                  # out of attempts
        j = self.q.job(jid)
        self.assertEqual(j["status"], "failed")
        self.assertIn("lease expired", j["error"])

    def test_retries_until_max_attempts(self):
        jid = self.q.submit([job(max_attempts=3)])["ids"][0]
        for expect in ("queued", "queued", "failed"):
            self.q.lease("w")
            self.assertEqual(self.q.fail(jid, "w", "boom"), expect)
        self.assertEqual(self.q.job(jid)["attempts"], 3)
        self.assertEqual(self.q.fail(jid, "w", "again"), "stale")
        jid2 = self.q.submit([job(max_attempts=3)])["ids"][0]
        self.q.lease("w")
        self.assertEqual(self.q.fail(jid2, "w", "bad payload", retry=False), "failed")

    def test_results_are_idempotent(self):
        jid = self.q.submit([job()])["ids"][0]
        self.q.lease("w")
        self.assertEqual(self.q.complete(jid, "w", {"x": 1}), "ok")
        self.assertEqual(self.q.complete(jid, "w", {"x": 2}), "duplicate")
        self.assertEqual(self.q.complete(jid, "other", {"x": 3}), "duplicate")
        self.assertEqual(self.q.job(jid)["result"], {"x": 1})
        self.assertEqual(self.q.complete("nope", "w", {}), "unknown")
        self.assertEqual(self.q.submit([{"id": jid, "kind": "sweep_trial", "payload": {}}])["ids"], [jid])
        self.assertEqual(self.q.job(jid)["status"], "done")             # re-submitting changed nothing

    def test_late_result_after_expiry_is_accepted_once(self):
        jid = self.q.submit([job()], now=0)["ids"][0]
        self.q.lease("slow", ttl=10, now=0)
        self.q.lease("fast", ttl=10, now=20)
        self.assertEqual(self.q.complete(jid, "slow", {"by": "slow"}), "ok")
        self.assertEqual(self.q.complete(jid, "fast", {"by": "fast"}), "duplicate")
        self.assertEqual(self.q.job(jid)["result"], {"by": "slow"})

    def test_groups_progress_and_cancel(self):
        r = self.q.submit([job(n=i) for i in range(4)], {"name": "g"})
        gid = r["group"]
        a, b = self.q.lease("w"), self.q.lease("w")
        self.q.complete(a["id"], "w", {"n": a["payload"]["n"]})
        p = self.q.group(gid)["progress"]
        self.assertEqual((p["total"], p["done"], p["leased"], p["queued"], p["finished"]), (4, 1, 1, 2, False))
        self.assertEqual(self.q.cancel_group(gid), 3)
        g = self.q.group(gid)
        self.assertTrue(g["cancelled"])
        self.assertEqual((g["progress"]["done"], g["progress"]["cancelled"], g["progress"]["finished"]), (1, 3, True))
        self.assertEqual([j["payload"]["n"] for j in g["jobs"]], [0, 1, 2, 3])           # submission order
        self.assertFalse(self.q.heartbeat(b["id"], "w"))                 # the worker learns it was cancelled
        self.assertEqual(self.q.complete(b["id"], "w", {"late": True}), "cancelled")
        self.assertIsNone(self.q.lease("w"))

    def test_release_keeps_the_attempt_and_excluded_versions_are_skipped(self):
        jid = self.q.submit([job(data_version="v1")])["ids"][0]
        self.q.lease("stale")
        self.assertTrue(self.q.release(jid, "stale", "data_version mismatch"))
        self.assertEqual(self.q.job(jid)["attempts"], 0)
        self.assertIsNone(self.q.lease("stale", exclude_versions=["v1"]))
        self.assertEqual(self.q.lease("fresh", exclude_versions=["v0"])["id"], jid)
        w = {x["name"]: x for x in self.q.workers()}
        self.assertEqual(w["stale"]["refusals"], 1)

    def test_survives_reopen(self):
        jid = self.q.submit([job()])["ids"][0]
        self.q.close()
        self.q = JobQueue(Path(self.tmp.name) / "q.db")
        self.assertEqual(self.q.lease("w")["id"], jid)


class SyncTests(unittest.TestCase):
    def test_version_follows_content_not_mtime(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            for d in (a, b):
                Path(d, "bars").mkdir()
                Path(d, "bars", "AAA.csv").write_text("ts,open\n2024-01-02,1\n")
                Path(d, "bars", ".panel.npz").write_text(d)              # caches don't count
            os.utime(Path(b, "bars", "AAA.csv"), (1, 1))
            self.assertEqual(sync.data_version(a, ["bars"]), sync.data_version(b, ["bars"]))
            Path(b, "bars", "AAA.csv").write_text("ts,open\n2024-01-02,2\n")
            self.assertNotEqual(sync.data_version(a, ["bars"]), sync.data_version(b, ["bars"]))
            self.assertNotEqual(sync.data_version(a, ["bars"]), sync.data_version(a, ["missing"]))

    def test_git_head_is_part_of_the_version(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "engine", "bars").mkdir(parents=True)
            Path(d, ".git", "refs", "heads").mkdir(parents=True)
            Path(d, ".git", "HEAD").write_text("ref: refs/heads/main\n")
            Path(d, ".git", "refs", "heads", "main").write_text("a" * 40 + "\n")
            root = Path(d, "engine")
            self.assertEqual(sync.git_head(root), "a" * 40)
            v1 = sync.data_version(root, ["bars"])
            Path(d, ".git", "refs", "heads", "main").write_text("b" * 40 + "\n")
            self.assertNotEqual(sync.data_version(root, ["bars"]), v1)

    def test_rsync_command_and_dry_run(self):
        ran, printed = [], []

        class Done:
            returncode = 0
        with tempfile.TemporaryDirectory() as d:
            code = sync.sync("research-1:/opt/mtc/engine/data", Path(d) / "data", dry_run=True,
                             run=lambda cmd: ran.append(cmd) or Done(), out=printed.append)
        self.assertEqual(code, 0)
        cmd = ran[0]
        self.assertEqual(cmd[0], "rsync")
        self.assertIn("--dry-run", cmd)
        self.assertIn("--delete", cmd)
        self.assertEqual(cmd[-2], "research-1:/opt/mtc/engine/data/")
        self.assertTrue(printed[0].startswith("$ rsync "))
        self.assertNotIn("--dry-run", sync.rsync_command("h:/p", "/tmp/x"))
        for bad in ("/local/only", "-oProxyCommand=x:/p"):
            with self.assertRaises(ValueError):
                sync.rsync_command(bad, "/tmp/x")


class JobTests(unittest.TestCase):
    def test_shell_is_disabled_and_unknown_kinds_fail(self):
        self.assertNotIn("shell", J.DEFAULT_KINDS)
        with self.assertRaises(J.JobError):
            J.run_job("shell", {"cmd": "id"}, {"root": "/tmp"})
        with self.assertRaises(J.JobError):
            J.run_job("python", {"code": "1"}, {"root": "/tmp"})
        with self.assertRaises(ValueError):
            Worker("http://127.0.0.1:1", TOKEN, kinds=["shell"], env={})

    def test_paths_cannot_leave_the_engine_dir(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = J.Ctx(root=d, data_roots=[])
            self.assertEqual(J.safe_path(ctx, "bars"), Path(d).resolve() / "bars")
            for bad in ("../outside", "/etc/passwd", "bars/../../x", ""):
                with self.assertRaises(J.JobError):
                    J.safe_path(ctx, bad)
            self.assertEqual(J.portable(d, Path(d) / "config" / "a.toml"), "config/a.toml")

    def test_bands_and_json_safe(self):
        self.assertEqual(J.parse_bands("0-500,500-1500,all"),
                         [{"label": "0-500", "rank_lo": 1, "rank_hi": 500},
                          {"label": "500-1500", "rank_lo": 501, "rank_hi": 1500}, {"label": "all"}])
        with self.assertRaises(ValueError):
            J.parse_bands("500-0")
        self.assertEqual(J.json_safe({2020: float("nan"), "a": (1, 2.5)}), {"2020": None, "a": [1, 2.5]})

    def test_llm_score_round_trip_through_result_payload(self):
        from mtc.signals.store import SignalStore
        src = SignalStore()
        src.add_items([{"id": f"n{i}", "ts": datetime(2026, 3, 2, 14, i), "symbols": ["X"],
                        "headline": f"headline {i}", "body": ""} for i in range(5)])
        jobs = J.llm_score_jobs(src, ["http://a:8080/v1", "http://b:8080/v1"], batch=2)
        self.assertEqual([len(j["payload"]["items"]) for j in jobs], [2, 2, 1])
        self.assertEqual(jobs[1]["payload"]["endpoints"], ["http://b:8080/v1", "http://a:8080/v1"])   # spread
        J.LLM_ASK = lambda prompt, **kw: '{"sentiment": 0.5, "relevance": 1, "horizon": "days"}'
        try:
            for j in jobs:
                out = J.run_job("llm_score", json.loads(json.dumps(j["payload"])), {"root": "/tmp"})["result"]
                J.apply_llm_result(src, json.loads(json.dumps(out)))
                J.apply_llm_result(src, out)                                     # repeating is harmless
        finally:
            J.LLM_ASK = None
        self.assertEqual(src.count(), (5, 5))
        self.assertEqual(J.llm_score_jobs(src, ["http://a:8080/v1"]), [])        # nothing left to score
        with self.assertRaises(J.JobError):
            J.run_job("llm_score", {"items": [{"id": "x"}], "endpoints": ["file:///etc/passwd"]}, {"root": "/tmp"})

    def test_score_items_spreads_over_endpoints_and_fails_over(self):
        from mtc.signals import SignalStore, score_items
        st = SignalStore()
        st.add_items([{"id": f"n{i}", "ts": datetime(2026, 3, 2, 14, i), "symbols": ["X"], "headline": "h",
                       "body": ""} for i in range(6)])
        calls = {"a": 0, "b": 0}

        def a(prompt, **kw):
            calls["a"] += 1
            return '{"sentiment": 1, "relevance": 1}'

        def b(prompt, **kw):
            calls["b"] += 1
            raise TimeoutError("mini down")
        res = score_items(st, endpoints=[a, b], workers=2)
        self.assertEqual((res["scored"], res["errors"]), (6, 0))
        self.assertEqual(calls, {"a": 6, "b": 3})        # b got its half, each of which fell over to a


class RoleTests(unittest.TestCase):
    def test_prod_refuses(self):
        self.assertEqual(check_role(env={}), "research")
        with self.assertRaises(ProdRefused):
            check_role(env={"MTC_ROLE": "prod"})
        with self.assertRaises(ProdRefused):
            check_role(allow_prod=True, env={"MTC_ROLE": "prod"})              # no core cap
        self.assertEqual(check_role(allow_prod=True, max_cores=2, env={"MTC_ROLE": "prod"}), "prod")
        with self.assertRaises(ProdRefused):
            Worker("http://127.0.0.1:1", TOKEN, env={"MTC_ROLE": "prod"})
        w = Worker("http://127.0.0.1:1", TOKEN, env={"MTC_ROLE": "prod"}, allow_prod=True, max_cores=2, nice=0,
                   slots=64)
        self.assertLessEqual(w.slots, 2)
        self.assertGreaterEqual(w.nice, 15)

    def test_slots_respect_cores_and_memory(self):
        self.assertEqual(plan_slots(10, 64.0), 9)
        self.assertEqual(plan_slots(10, 64.0, max_cores=4), 4)
        self.assertEqual(plan_slots(10, 64.0, reserve_mem_gb=58, mem_per_slot_gb=2), 3)   # model server has the rest
        self.assertEqual(plan_slots(10, 16.0, slots=20, mem_per_slot_gb=4), 4)
        self.assertEqual(plan_slots(1, None), 1)


class PlatformTests(unittest.TestCase):
    """The worker on Linux and Windows PCs (run here on whatever OS the tests are on)."""

    def test_meminfo_and_nvidia_smi_parsing(self):
        text = "MemTotal:       65806308 kB\nMemFree:         1234567 kB\nMemAvailable:   60000000 kB\n"
        self.assertEqual(W.parse_meminfo(text), 65806308 * 1024)
        self.assertIsNone(W.parse_meminfo("MemFree: 1 kB\n"))
        self.assertIsNone(W.parse_meminfo("MemTotal: lots kB\n"))
        gpus = W.parse_nvidia_smi("NVIDIA GeForce RTX 5080, 16303\nNVIDIA RTX A6000, 49140\n\n[N/A], [N/A]\n")
        self.assertEqual([g["name"] for g in gpus], ["NVIDIA GeForce RTX 5080", "NVIDIA RTX A6000"])
        self.assertEqual([g["vram_gb"] for g in gpus], [15.9, 48.0])
        self.assertEqual(W.parse_nvidia_smi(""), [])

    def test_gpu_detection_runs_nvidia_smi_only_when_present(self):
        calls = []

        class Out:
            returncode, stdout = 0, "NVIDIA GeForce RTX 5080, 16303\n"

        def run(cmd, **kw):
            calls.append(cmd)
            return Out()
        self.assertEqual(W.detect_gpus(run=run, which=lambda name: None), [])        # a Mac: no nvidia-smi
        self.assertEqual(calls, [])
        got = W.detect_gpus(run=run, which=lambda name: "/usr/bin/nvidia-smi")
        self.assertEqual(got, [{"name": "NVIDIA GeForce RTX 5080", "vram_gb": 15.9}])
        self.assertEqual(calls[0], ["/usr/bin/nvidia-smi", "--query-gpu=name,memory.total",
                                    "--format=csv,noheader,nounits"])
        Out.returncode = 9                                                           # driver not loaded
        self.assertEqual(W.detect_gpus(run=run, which=lambda name: "nvidia-smi"), [])

        def boom(cmd, **kw):
            raise OSError("gone")
        self.assertEqual(W.detect_gpus(run=boom, which=lambda name: "nvidia-smi"), [])

    def test_detect_reports_os_cores_and_gpus(self):
        hw = W.detect()
        self.assertGreaterEqual(hw["cores"], 1)
        self.assertLessEqual(hw["cores"], os.cpu_count() or 1)
        self.assertIn(hw["os"], ("macos", "linux", "windows"))
        self.assertIsInstance(hw["gpus"], list)
        self.assertEqual(hw["vram_gb"] is None, not hw["gpus"])
        self.assertEqual([W.os_name(p) for p in ("darwin", "linux", "win32")], ["macos", "linux", "windows"])
        if hasattr(os, "sched_getaffinity"):
            self.assertEqual(W.usable_cores(), len(os.sched_getaffinity(0)))

    def test_slots_leave_cores_for_a_model_server(self):
        self.assertEqual(plan_slots(16, 64.0, reserve_cores=4), 11)
        self.assertEqual(plan_slots(16, 64.0, gpus=2), 11)                # 2 cores per GPU by default
        self.assertEqual(plan_slots(16, 64.0, gpus=2, reserve_cores=0), 15)   # GPU box with no model server
        self.assertEqual(plan_slots(16, 64.0, slots=16, reserve_cores=4), 12)  # asked-for slots still leave them
        self.assertEqual(plan_slots(16, 64.0, slots=16, gpus=2), 16)       # explicit slots beat the GPU default
        self.assertEqual(plan_slots(4, 64.0, gpus=4), 1)                   # never zero
        self.assertEqual(plan_slots(16, 64.0, gpus=1, max_cores=3), 3)
        hw = {"cores": 32, "perf_cores": None, "mem_gb": 128.0, "os": "linux",
              "gpus": [{"name": "RTX 5080", "vram_gb": 15.9}] * 2, "vram_gb": 31.8}
        w = Worker("http://127.0.0.1:1", TOKEN, env={}, hw=hw, executor="thread")
        self.assertEqual(w.slots, 27)
        info = w._info()
        self.assertEqual((info["os"], info["vram_gb"], len(info["gpus"])), ("linux", 31.8, 2))
        win = Worker("http://127.0.0.1:1", TOKEN, env={}, hw={**hw, "os": "windows", "cores": 128, "gpus": [],
                                                              "vram_gb": None})
        self.assertEqual(win.slots, W.WINDOWS_MAX_SLOTS)

    def test_stop_file_path_on_windows_and_posix(self):
        from pathlib import PurePosixPath, PureWindowsPath
        p = W.stop_path(None, r"C:\mtc\engine\state", flavour=PureWindowsPath)
        self.assertEqual(p, PureWindowsPath(r"C:\mtc\engine\state\cluster\STOP"))
        self.assertEqual((p.drive, p.name), ("C:", "STOP"))
        self.assertEqual(W.stop_path(r"D:\ops\STOP", r"C:\x", flavour=PureWindowsPath), PureWindowsPath("D:/ops/STOP"))
        self.assertEqual(W.stop_path(r"\\nas\share\STOP", "x", flavour=PureWindowsPath).name, "STOP")   # UNC
        self.assertEqual(W.stop_path(None, "/opt/mtc/engine/state", flavour=PurePosixPath),
                         PurePosixPath("/opt/mtc/engine/state/cluster/STOP"))
        with tempfile.TemporaryDirectory() as d:
            w = Worker("http://127.0.0.1:1", TOKEN, env={}, root=d, executor="thread")
            self.assertEqual(w.stop_file, Path(w.state_dir) / "cluster" / "STOP")
            self.assertFalse(w.stopping)
            w.stop_file.parent.mkdir(parents=True)
            w.stop_file.write_text("")
            self.assertTrue(w.stopping)

    def test_stop_signals_without_sigterm_delivery(self):
        class WinSignal:                                   # what the signal module looks like on Windows
            SIGTERM, SIGINT, SIGBREAK = 15, 2, 21
            set = {}

            @classmethod
            def signal(cls, num, handler):
                cls.set[num] = handler

        class PosixSignal:
            SIGTERM, SIGINT = 15, 2

            @classmethod
            def signal(cls, num, handler):
                pass
        handler = lambda signum, frame: None
        self.assertEqual(W.install_stop_signals(handler, WinSignal), ["SIGTERM", "SIGINT", "SIGBREAK"])
        self.assertIs(WinSignal.set[21], handler)
        self.assertEqual(W.install_stop_signals(handler, PosixSignal), ["SIGTERM", "SIGINT"])

        class Refuses(WinSignal):
            @classmethod
            def signal(cls, num, h):
                raise ValueError("signal only works in main thread")
        with self.assertLogs("mtc.cluster.worker", level="WARNING"):
            self.assertEqual(W.install_stop_signals(handler, Refuses), [])     # logged, not raised

    def test_priority_without_os_nice(self):
        import sys as _sys
        self.assertEqual(W.lower_priority(0), "skipped")
        saved = _sys.modules.get("psutil", False)
        try:
            _sys.modules["psutil"] = None                  # import psutil -> ImportError
            with self.assertLogs("mtc.cluster.worker", level="WARNING") as logs:
                self.assertEqual(W.lower_priority(10, platform="win32"), "skipped")
            self.assertIn("psutil", logs.output[0])

            class Proc:
                seen = []

                def nice(self, value):
                    Proc.seen.append(value)
            _sys.modules["psutil"] = type("psutil", (), {"BELOW_NORMAL_PRIORITY_CLASS": 16384, "IDLE_PRIORITY_CLASS": 64,
                                                         "Process": Proc})
            self.assertEqual(W.lower_priority(10, platform="win32"), "psutil")
            self.assertEqual(W.lower_priority(15, platform="win32"), "psutil")
            self.assertEqual(Proc.seen, [16384, 64])
        finally:
            if saved is False:
                _sys.modules.pop("psutil", None)
            else:
                _sys.modules["psutil"] = saved

    def test_windows_is_never_prod(self):
        with self.assertRaises(ProdRefused):
            check_role(allow_prod=True, max_cores=2, env={"MTC_ROLE": "prod"}, platform="win32")
        self.assertEqual(check_role(env={"MTC_ROLE": "research"}, platform="win32"), "research")

    def test_status_shows_os_and_gpus(self):
        from mtc.commands.cluster import format_status
        co = Coordinator(token=TOKEN, port=0)
        try:
            co.lease({"worker": "pc-1", "kinds": [], "cores": 32, "mem_gb": 128.0, "slots": 27, "role": "research",
                      "os": "linux", "vram_gb": 31.8, "load": 1.0, "junk": "dropped",
                      "gpus": [{"name": "NVIDIA GeForce RTX 5080", "vram_gb": 15.9, "x": 1}] * 2})
            co.lease({"worker": "mini-1", "kinds": [], "cores": 14, "mem_gb": 64.0, "slots": 13, "role": "research",
                      "os": "macos", "gpus": [], "vram_gb": None, "load": None})
            st = co.status()
        finally:
            co.queue.close()
        by = {w["name"]: w for w in st["workers"]}
        self.assertEqual(by["pc-1"]["gpus"], [{"name": "NVIDIA GeForce RTX 5080", "vram_gb": 15.9}] * 2)
        self.assertEqual((by["pc-1"]["os"], by["pc-1"]["vram_gb"]), ("linux", 31.8))
        self.assertNotIn("junk", by["pc-1"])
        text = format_status(st)
        self.assertIn("vram GB", text)
        self.assertIn("2x RTX 5080", text)
        self.assertIn("32 GB VRAM on 2 NVIDIA GPUs", text)
        old = format_status({"workers": [{"name": "old", "cores": 8, "mem_gb": 16.0, "slots": 7}], "now": 0})
        self.assertIn("old", old)                          # a worker on older code (no os/gpus) still prints

    def test_sync_without_rsync_and_with_windows_paths(self):
        def missing(cmd):
            raise FileNotFoundError(2, "No such file or directory: 'rsync'")
        printed = []
        with tempfile.TemporaryDirectory() as d:
            code = sync.sync("research-1:/opt/mtc/engine/data", Path(d) / "data", run=missing, out=printed.append)
        self.assertEqual(code, sync.NO_RSYNC)
        self.assertIn("WSL2", printed[-1])
        cmd = sync.rsync_command("h:/p", r"data\bars", windows=True)
        self.assertEqual(cmd[-1], "data/bars/")
        with self.assertRaises(ValueError):                # rsync would read C: as a host name
            sync.rsync_command("h:/p", r"C:\mtc\data", windows=True)
        self.assertEqual(sync.rsync_command("h:/p", "/tmp/x", windows=False)[-1], "/tmp/x/")

    def test_data_roots_use_the_os_path_separator(self):
        import importlib
        roots = os.pathsep.join(["/a", "/b"])
        old = os.environ.get("MTC_CLUSTER_DATA_ROOTS")
        os.environ["MTC_CLUSTER_DATA_ROOTS"] = roots
        try:
            self.assertEqual(list(J.Ctx(root=".").data_roots), ["/a", "/b"])
        finally:
            if old is None:
                del os.environ["MTC_CLUSTER_DATA_ROOTS"]
            else:
                os.environ["MTC_CLUSTER_DATA_ROOTS"] = old


class ServerTests(unittest.TestCase):
    def test_binds_only_to_loopback_or_tailnet(self):
        self.assertTrue(private_address("127.0.0.1") and private_address("100.101.102.103")
                        and private_address("fd7a:115c:a1e0::1"))
        self.assertFalse(private_address("192.168.1.10") or private_address("8.8.8.8"))
        for bad in ("0.0.0.0", "", "::", "8.8.8.8"):
            with self.assertRaises(ValueError):
                check_bind(bad)
        with self.assertRaises(ValueError):
            Coordinator(token=TOKEN, host="0.0.0.0", port=0)
        with self.assertRaises(ValueError):
            Coordinator(token="short", port=0)                                   # no token, no server

    def test_auth_and_validation(self):
        co = Coordinator(token=TOKEN, port=0).start()
        try:
            for path, data in (("/status", None), ("/lease", b'{"worker": "w"}'), ("/submit", b"{}")):
                for headers in ({}, {"Authorization": "Bearer wrong-token-000000000"}, {"Authorization": TOKEN}):
                    req = urllib.request.Request(co.url + path, data=data, headers=headers)
                    with self.assertRaises(urllib.error.HTTPError) as cm:
                        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5)
                    self.assertEqual(cm.exception.code, 401)
                    cm.exception.close()
            with self.assertRaises(ClusterError) as cm:
                Client(co.url, "wrong-token-000000000").status()
            self.assertEqual(cm.exception.code, 401)
            c = Client(co.url, TOKEN)
            self.assertEqual(c.status()["queue"], {})
            self.assertIsNone(c.lease(worker="w", cores=8, mem_gb=64))           # 204
            for bad in ("shell", "python", None):
                with self.assertRaises(ClusterError) as cm:
                    c.submit([{"kind": bad, "payload": {"cmd": "id"}}])
                self.assertEqual(cm.exception.code, 400)
            with self.assertRaises(ClusterError) as cm:
                c.group("nope")
            self.assertEqual(cm.exception.code, 404)
            st = c.status()
            self.assertEqual([(w["name"], w["cores"], w["mem_gb"]) for w in st["workers"]], [("w", 8, 64)])
        finally:
            co.shutdown()


class EndToEndTests(unittest.TestCase):
    """A coordinator on an ephemeral localhost port and two workers (1 slot each, jobs in threads)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name).resolve() / "engine"
        write_symbol(cls.root / "bars" / "AAA.csv", synthetic("AAA", days=160, kappa=8.0, seed=1))
        (cls.root / "alloc.toml").write_text(CONFIG)
        cls.co = Coordinator(str(cls.root / "state" / "cluster.db"), token=TOKEN, port=0, lease_ttl=10,
                             signals_db=str(cls.root / "state" / "signals.db")).start()
        cls.client = Client(cls.co.url, TOKEN)
        cls.workers = [Worker(cls.co.url, TOKEN, name=f"mini-{i}", root=cls.root, slots=1, poll=0.05,
                              executor="thread", env={}) for i in (1, 2)]
        cls.threads = [threading.Thread(target=w.run, daemon=True) for w in cls.workers]
        [t.start() for t in cls.threads]

    @classmethod
    def tearDownClass(cls):
        [w.stop() for w in cls.workers]
        [t.join(15) for t in cls.threads]
        cls.co.shutdown()
        cls.tmp.cleanup()

    def test_sweep_on_cluster_matches_local(self):
        grid = {"lookback": [10, 20], "entry_z": [0.5, 1.5]}
        backend = J.ClusterBackend(self.client, self.root, poll=0.05, timeout=30)
        res = sweep(str(self.root / "alloc.toml"), "ou", grid, str(self.root / "bars"),
                    state_dir=self.root / "state", backend=backend)
        local = sweep(str(self.root / "alloc.toml"), "ou", grid, str(self.root / "bars"), workers=1)
        self.assertEqual(res.n_trials, 4)
        self.assertEqual(res.dates, local.dates)
        self.assertEqual(res.trials, local.trials)
        for a, b in zip(res.pnl, local.pnl):
            self.assertEqual(len(a), 160)
            for x, y in zip(a, b):
                self.assertAlmostEqual(x, y, places=9)
        self.assertEqual(load_record(self.root / "state", "ou")["n_trials"], 4)   # review will count them
        g = self.client.group(backend.group_id)
        self.assertEqual((g["progress"]["done"], g["progress"]["finished"]), (4, True))
        self.assertLessEqual({j["worker"] for j in g["jobs"]}, {"mini-1", "mini-2"})
        st = self.client.status()
        self.assertEqual({w["name"] for w in st["workers"]}, {"mini-1", "mini-2"})
        self.assertTrue(all(w["cores"] >= 1 and w["slots"] == 1 for w in st["workers"]))
        self.assertEqual(st["queue"]["sweep_trial"]["done"], 4)
        from mtc.commands.cluster import format_status
        text = format_status(st)
        self.assertIn("mini-1", text)
        self.assertIn("sweep_trial", text)

    def test_bad_job_fails_without_retry_and_group_reports_it(self):
        jobs = J.sweep_jobs(self.root, str(self.root / "alloc.toml"), "no-such-strategy", [{}], str(self.root / "bars"))
        with self.assertRaises(J.GroupFailed) as cm:
            J.run_group(self.client, jobs, "bad", poll=0.05, timeout=30)
        j = cm.exception.group["jobs"][0]
        self.assertEqual((j["status"], j["attempts"]), ("failed", 1))
        self.assertIn("no-such-strategy", j["error"])

    def test_data_version_mismatch_is_refused(self):
        jobs = J.sweep_jobs(self.root, str(self.root / "alloc.toml"), "ou", [{"lookback": 10}], str(self.root / "bars"))
        jobs[0]["data_version"] = "someone-elses-data"
        gid = self.client.submit(jobs, {"name": "stale"})["group"]
        try:
            deadline = time.time() + 10
            while time.time() < deadline:
                ws = {w["name"]: w for w in self.client.status()["workers"]}
                if all(ws.get(n, {}).get("refusals") for n in ("mini-1", "mini-2")):
                    break
                time.sleep(0.05)
            ws = {w["name"]: w for w in self.client.status()["workers"]}
            self.assertTrue(all(ws[n]["refusals"] >= 1 for n in ("mini-1", "mini-2")))
            self.assertIn("data_version mismatch", ws["mini-1"]["last_refusal"])
            j = self.client.group(gid)["jobs"][0]
            self.assertEqual((j["status"], j["attempts"], j["result"]), ("queued", 0, None))   # never run
        finally:
            self.assertEqual(self.client.cancel(gid)["cancelled"], 1)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_factor_grid_cells(self):
        rng = np.random.default_rng(0)
        T, N = 140, 16
        days = np.arange(np.datetime64("2022-01-03"), np.datetime64("2022-01-03") + T)
        prices = self.root / "prices"
        prices.mkdir(exist_ok=True)
        for j in range(N):
            c = 50 * np.cumprod(1 + rng.normal(0, 0.02, T))
            o = c * (1 + rng.normal(0, 0.003, T))
            rows = ["date,open,high,low,close,volume"] + [
                f"{days[t]},{o[t]:.4f},{max(o[t], c[t]) * 1.004:.4f},{min(o[t], c[t]) * 0.996:.4f},{c[t]:.4f},{100000 + 1000 * j}"
                for t in range(T)]
            (prices / f"S{j:02d}.csv").write_text("\n".join(rows) + "\n")
        jobs = J.factor_grid_jobs(self.root, str(prices), ["rev_5", "rev_1"], [1, 5], J.parse_bands("0-8,all"),
                                  {"min_price": 1, "min_dv": 0, "min_history": 5}, quantiles=2, cost=5.0, min_names=2)
        self.assertEqual(len(jobs), 8)
        g = J.run_group(self.client, jobs, "toy grid", poll=0.05, timeout=40)
        from mtc.commands.cluster import format_factor_grid
        cells = [{"factor": j["payload"]["factor"], "band": j["payload"]["band"], "hold": j["payload"]["hold"],
                  "rebalances": j["result"]["rebalances"], "stats": j["result"]["stats"]} for j in g["jobs"]]
        self.assertEqual([(c["factor"], c["band"], c["hold"]) for c in cells][:3],
                         [("rev_5", "0-8", 1), ("rev_5", "0-8", 5), ("rev_5", "all", 1)])
        for c in cells:
            self.assertGreater(c["rebalances"], 10)
            self.assertIn("net", c["stats"])
            json.dumps(c["stats"], allow_nan=False)                              # strictly JSON-safe
        narrow, wide = cells[0]["stats"]["names"], cells[2]["stats"]["names"]
        self.assertLess(narrow, wide)                                            # the band really narrowed it
        from mtc.research import factors as F
        p = F.load_panel(prices)
        ref = F.factor_test(p, F.FACTORS["rev_5"](p), F.universe_mask(p, 1, 0, None, None, min_history=5), 1, 2, 5.0,
                            min_names=2, name="rev_5")
        self.assertAlmostEqual(cells[2]["stats"]["net"]["ann_ret"], ref.stats["net"]["ann_ret"], places=9)
        self.assertEqual(len(format_factor_grid(cells).splitlines()), 9)

    def test_llm_scores_are_written_by_the_coordinator(self):
        from mtc.signals.store import SignalStore
        db = str(self.root / "state" / "signals.db")
        st = SignalStore(db)
        st.add_items([{"id": f"n{i}", "ts": datetime(2026, 3, 2, 14, i), "symbols": ["X"], "headline": f"h{i}",
                       "body": ""} for i in range(4)])
        jobs = J.llm_score_jobs(st, ["http://127.0.0.1:9/v1"], batch=2)
        J.LLM_ASK = lambda prompt, **kw: '{"sentiment": -0.5, "relevance": 1}'
        try:
            g = J.run_group(self.client, jobs, "news", poll=0.05, timeout=30)
        finally:
            J.LLM_ASK = None
        self.assertEqual(sum(j["result"]["scored"] for j in g["jobs"]), 4)
        self.assertEqual(st.count(), (4, 4))                                     # the workers never opened this file
        st.db.close()


class StopTests(unittest.TestCase):
    def test_stop_file_stops_leasing(self):
        with tempfile.TemporaryDirectory() as d:
            co = Coordinator(token=TOKEN, port=0).start()
            try:
                stop = Path(d) / "STOP"
                stop.write_text("")
                jid = Client(co.url, TOKEN).submit([{"kind": "sweep_trial", "payload": {}}])["ids"][0]
                w = Worker(co.url, TOKEN, name="w", root=d, slots=1, poll=0.05, executor="thread", stop_file=stop, env={})
                t = threading.Thread(target=w.run, daemon=True)
                t.start()
                t.join(10)
                self.assertFalse(t.is_alive())
                self.assertEqual(co.queue.job(jid)["status"], "queued")          # it took nothing
            finally:
                co.shutdown()


if __name__ == "__main__":
    unittest.main()
