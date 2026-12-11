"""Durable job queue in one SQLite file on the coordinator.

A job is queued -> leased (a worker holds it until lease_until) -> done | failed.
  - Leasing is one BEGIN IMMEDIATE transaction, so two workers can never get the same job, even
    from two processes on the same file.
  - A worker that dies stops heartbeating; when its lease runs out the job is queued again
    (or failed once it has used max_attempts).
  - Results are idempotent: the first result for a job wins, repeats are acknowledged and dropped.
  - A group is a batch submitted together (one sweep = one group). Cancelling a group fails its
    unfinished jobs with error "cancelled"; a result that arrives afterwards is dropped.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',           -- queued | leased | done | failed
  priority INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3, lease_until REAL, worker TEXT,
  created REAL NOT NULL, started REAL, finished REAL, result TEXT, error TEXT,
  data_version TEXT, group_id TEXT, seq INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_pick ON jobs (status, priority DESC, created, seq);
CREATE INDEX IF NOT EXISTS jobs_group ON jobs (group_id, seq);
CREATE TABLE IF NOT EXISTS groups (
  id TEXT PRIMARY KEY, name TEXT, kind TEXT, created REAL NOT NULL, meta TEXT,
  cancelled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS workers (
  name TEXT PRIMARY KEY, last_seen REAL NOT NULL, info TEXT NOT NULL DEFAULT '{}',
  refusals INTEGER NOT NULL DEFAULT 0, last_refusal TEXT);
"""

CANCELLED = "cancelled"
STATUSES = ("queued", "leased", "done", "failed")
_JOB_COLS = ("id, kind, payload, status, priority, attempts, max_attempts, lease_until, worker, "
             "created, started, finished, result, error, data_version, group_id, seq")


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def _job(row, with_result: bool = True) -> dict:
    d = dict(zip([c.strip() for c in _JOB_COLS.split(",")], row))
    d["payload"] = json.loads(d["payload"])
    d["result"] = json.loads(d["result"]) if (with_result and d["result"] is not None) else None
    return d


class JobQueue:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # One connection shared by the server's threads behind a lock; BEGIN IMMEDIATE also
        # serializes against any other process that opens the same file.
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self._lock = threading.RLock()
        with self._lock:
            if self.path != ":memory:":
                self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self.db.close()

    @contextmanager
    def _tx(self):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            else:
                self.db.execute("COMMIT")

    # ---- submitting ---------------------------------------------------------------------------
    def submit(self, jobs: list[dict], group: dict | None = None, now: float | None = None) -> dict:
        """jobs: [{"kind", "payload", optional "priority", "max_attempts", "data_version", "id"}].
        group: {"name", optional "kind", "meta", "id"} puts them all in one group.
        A job id that already exists is left alone, so re-submitting is safe."""
        now = time.time() if now is None else now
        if not isinstance(jobs, list) or not jobs:
            raise ValueError("no jobs")
        for j in jobs:
            if not isinstance(j, dict) or not isinstance(j.get("kind"), str) or not j["kind"]:
                raise ValueError("every job needs a kind")
            if not isinstance(j.get("payload", {}), dict):
                raise ValueError("payload must be an object")
        gid = None
        ids = []
        with self._tx() as db:
            if group is not None:
                gid = str(group.get("id") or new_id())
                db.execute("INSERT OR IGNORE INTO groups (id, name, kind, created, meta) VALUES (?,?,?,?,?)",
                           (gid, str(group.get("name", "")), str(group.get("kind") or jobs[0]["kind"]), now,
                            json.dumps(group.get("meta") or {})))
            for seq, j in enumerate(jobs):
                jid = str(j.get("id") or new_id())
                db.execute(
                    "INSERT OR IGNORE INTO jobs (id, kind, payload, priority, max_attempts, created, "
                    "data_version, group_id, seq) VALUES (?,?,?,?,?,?,?,?,?)",
                    (jid, j["kind"], json.dumps(j.get("payload") or {}), int(j.get("priority", 0)),
                     max(1, int(j.get("max_attempts", 3))), now, j.get("data_version"), gid, seq))
                ids.append(jid)
        return {"group": gid, "ids": ids}

    # ---- leasing ------------------------------------------------------------------------------
    def _requeue_expired(self, db, now: float) -> int:
        n = db.execute(
            "UPDATE jobs SET status='failed', finished=?, lease_until=NULL, "
            "error='lease expired on ' || COALESCE(worker, '?') || ' (attempt ' || attempts || ' of ' || max_attempts || ')' "
            "WHERE status='leased' AND lease_until < ? AND attempts >= max_attempts", (now, now)).rowcount
        n += db.execute(
            "UPDATE jobs SET status='queued', lease_until=NULL, "
            "error='lease expired on ' || COALESCE(worker, '?'), worker=NULL "
            "WHERE status='leased' AND lease_until < ?", (now,)).rowcount
        return n

    def requeue_expired(self, now: float | None = None) -> int:
        with self._tx() as db:
            return self._requeue_expired(db, time.time() if now is None else now)

    def lease(self, worker: str, kinds: list[str] | None = None, ttl: float = 60.0,
              exclude_versions: list[str] | None = None, now: float | None = None) -> dict | None:
        """Give `worker` the best queued job it can run (highest priority, then oldest), or None.
        exclude_versions: data versions this worker has found it does not have."""
        now = time.time() if now is None else now
        q, args = "SELECT " + _JOB_COLS + " FROM jobs WHERE status='queued'", []
        if kinds:
            q += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            args += list(kinds)
        if exclude_versions:
            q += " AND (data_version IS NULL OR data_version NOT IN (%s))" % ",".join("?" * len(exclude_versions))
            args += list(exclude_versions)
        q += " ORDER BY priority DESC, created, seq LIMIT 1"
        with self._tx() as db:
            self._requeue_expired(db, now)
            row = db.execute(q, args).fetchone()
            if row is None:
                return None
            db.execute("UPDATE jobs SET status='leased', worker=?, lease_until=?, attempts=attempts+1, "
                       "started=?, error=NULL WHERE id=? AND status='queued'", (worker, now + ttl, now, row[0]))
            job = _job(row)
        job.update(status="leased", worker=worker, lease_until=now + ttl, attempts=job["attempts"] + 1, started=now)
        return job

    def heartbeat(self, job_id: str, worker: str, ttl: float = 60.0, now: float | None = None) -> bool:
        """Extend the lease. False means the worker no longer holds the job (cancelled, or the
        lease expired and it went to someone else): it may stop working on it."""
        now = time.time() if now is None else now
        with self._tx() as db:
            return db.execute("UPDATE jobs SET lease_until=? WHERE id=? AND worker=? AND status='leased'",
                              (now + ttl, job_id, worker)).rowcount == 1

    # ---- finishing ----------------------------------------------------------------------------
    def complete(self, job_id: str, worker: str, result, now: float | None = None) -> str:
        """Store a result. Returns "ok" (stored), "duplicate" (already done; nothing changed),
        "cancelled" (dropped) or "unknown". A late result from a worker whose lease had expired
        is still accepted if nobody finished the job first: the work is deterministic."""
        now = time.time() if now is None else now
        with self._tx() as db:
            row = db.execute("SELECT status, error FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return "unknown"
            if row[0] == "done":
                return "duplicate"
            if row[0] == "failed" and row[1] == CANCELLED:
                return CANCELLED
            db.execute("UPDATE jobs SET status='done', result=?, error=NULL, finished=?, lease_until=NULL, "
                       "worker=? WHERE id=?", (json.dumps(result), now, worker, job_id))
            return "ok"

    def fail(self, job_id: str, worker: str, error: str, retry: bool = True, now: float | None = None) -> str:
        """The job raised. Queued again if it has attempts left (and retry), else failed.
        Returns the job's status afterwards, or "stale" if this worker doesn't hold it."""
        now = time.time() if now is None else now
        with self._tx() as db:
            row = db.execute("SELECT attempts, max_attempts FROM jobs WHERE id=? AND worker=? AND status='leased'",
                             (job_id, worker)).fetchone()
            if row is None:
                return "stale"
            if retry and row[0] < row[1]:
                db.execute("UPDATE jobs SET status='queued', lease_until=NULL, worker=NULL, error=? WHERE id=?",
                           (str(error)[:4000], job_id))
                return "queued"
            db.execute("UPDATE jobs SET status='failed', lease_until=NULL, finished=?, error=? WHERE id=?",
                       (now, str(error)[:4000], job_id))
            return "failed"

    def release(self, job_id: str, worker: str, reason: str = "", now: float | None = None) -> bool:
        """Hand a job back untouched (e.g. the worker's data is out of date). Doesn't use up an
        attempt. The refusal is counted against the worker so `status` can show it."""
        now = time.time() if now is None else now
        with self._tx() as db:
            ok = db.execute("UPDATE jobs SET status='queued', lease_until=NULL, worker=NULL, "
                            "attempts=MAX(attempts-1, 0), error=? WHERE id=? AND worker=? AND status='leased'",
                            (f"refused by {worker}: {reason}"[:4000], job_id, worker)).rowcount == 1
            db.execute("INSERT INTO workers (name, last_seen, refusals, last_refusal) VALUES (?,?,1,?) "
                       "ON CONFLICT(name) DO UPDATE SET refusals=refusals+1, last_refusal=excluded.last_refusal, "
                       "last_seen=excluded.last_seen", (worker, now, str(reason)[:500]))
            return ok

    # ---- groups -------------------------------------------------------------------------------
    def cancel_group(self, group_id: str, now: float | None = None) -> int:
        """Fail every unfinished job of the group with error "cancelled". Returns how many."""
        now = time.time() if now is None else now
        with self._tx() as db:
            db.execute("UPDATE groups SET cancelled=1 WHERE id=?", (group_id,))
            return db.execute("UPDATE jobs SET status='failed', error=?, finished=?, lease_until=NULL "
                              "WHERE group_id=? AND status IN ('queued','leased')",
                              (CANCELLED, now, group_id)).rowcount

    def _progress(self, db, group_id: str) -> dict:
        p = {s: 0 for s in STATUSES}
        p[CANCELLED] = 0
        for status, err, n in db.execute(
                "SELECT status, error = ?, COUNT(*) FROM jobs WHERE group_id=? GROUP BY 1, 2", (CANCELLED, group_id)):
            p[CANCELLED if (status == "failed" and err) else status] += n
        p["total"] = sum(p[s] for s in STATUSES) + p[CANCELLED]
        p["finished"] = p["queued"] + p["leased"] == 0
        return p

    def group(self, group_id: str, results: bool = True) -> dict | None:
        """Group info, progress counts and its jobs in submission order (with results if asked)."""
        with self._lock:
            g = self.db.execute("SELECT id, name, kind, created, meta, cancelled FROM groups WHERE id=?",
                                (group_id,)).fetchone()
            if g is None:
                return None
            out = {"id": g[0], "name": g[1], "kind": g[2], "created": g[3], "meta": json.loads(g[4] or "{}"),
                   "cancelled": bool(g[5]), "progress": self._progress(self.db, group_id)}
            rows = self.db.execute("SELECT " + _JOB_COLS + " FROM jobs WHERE group_id=? ORDER BY seq", (group_id,)).fetchall()
        out["jobs"] = [_job(r, with_result=results) for r in rows]
        if not results:
            for j in out["jobs"]:
                j.pop("payload")
        return out

    def groups(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT id, name, kind, created, cancelled FROM groups ORDER BY created DESC LIMIT ?",
                                   (limit,)).fetchall()
            return [{"id": r[0], "name": r[1], "kind": r[2], "created": r[3], "cancelled": bool(r[4]),
                     "progress": self._progress(self.db, r[0])} for r in rows]

    def job(self, job_id: str) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT " + _JOB_COLS + " FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _job(row) if row else None

    def depth(self) -> dict:
        """{kind: {"queued": n, "leased": n, "done": n, "failed": n}}"""
        out: dict = {}
        with self._lock:
            for kind, status, n in self.db.execute("SELECT kind, status, COUNT(*) FROM jobs GROUP BY 1, 2"):
                out.setdefault(kind, {s: 0 for s in STATUSES})[status] = n
        return out

    # ---- workers ------------------------------------------------------------------------------
    def touch_worker(self, name: str, info: dict | None = None, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._tx() as db:
            if info is None:
                db.execute("INSERT INTO workers (name, last_seen) VALUES (?,?) "
                           "ON CONFLICT(name) DO UPDATE SET last_seen=excluded.last_seen", (name, now))
            else:
                db.execute("INSERT INTO workers (name, last_seen, info) VALUES (?,?,?) "
                           "ON CONFLICT(name) DO UPDATE SET last_seen=excluded.last_seen, info=excluded.info",
                           (name, now, json.dumps(info)))

    def workers(self, within: float = 120.0, now: float | None = None) -> list[dict]:
        """Workers heard from in the last `within` seconds, with what they hold right now."""
        now = time.time() if now is None else now
        with self._lock:
            rows = self.db.execute("SELECT name, last_seen, info, refusals, last_refusal FROM workers "
                                   "WHERE last_seen >= ? ORDER BY name", (now - within,)).fetchall()
            running = dict(self.db.execute("SELECT worker, COUNT(*) FROM jobs WHERE status='leased' GROUP BY 1"))
        return [{"name": n, "last_seen": ls, "age": round(now - ls, 1), **json.loads(info or "{}"),
                 "running": running.get(n, 0), "refusals": ref, "last_refusal": lr}
                for n, ls, info, ref, lr in rows]
