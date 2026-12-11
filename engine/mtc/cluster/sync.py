"""Keeping every mini on the same code and data.

A backtest run on stale prices or old code gives a different answer, silently. So every job
carries a data_version: a hash of the git commit of the checkout plus a manifest (name, size,
sha256) of the data directories the job reads. A worker computes the same hash from its own
disk before running the job and refuses it if they differ. `mtc cluster sync` copies the data
directory from another mini with rsync over (Tailscale) SSH; code is synced with git pull.

Windows has no rsync by default. Run `mtc cluster sync` inside WSL2 (recommended: the checkout
and data live in the Linux filesystem and everything here works unchanged), or install an
rsync (MSYS2, cwRsync). Without one, sync() prints what to do and returns NO_RSYNC instead of
raising. On Windows, also keep git from rewriting line endings (git config core.autocrlf
false): the files under config/ are hashed byte for byte.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

_SHA_CACHE: dict[tuple[str, int, int], str] = {}       # (path, size, mtime_ns) -> sha256
_VERSION_CACHE: dict[tuple, tuple[float, str]] = {}
_LOCK = threading.Lock()

NO_RSYNC = 127                                         # sync()'s return code when there is no rsync
NO_RSYNC_HELP = """rsync was not found on this machine, so nothing was copied.
  Linux/WSL2: sudo apt install rsync (or your distribution's equivalent).
  Windows:    run the worker and `mtc cluster sync` inside WSL2 (recommended), or install an
              rsync for Windows (MSYS2: pacman -S rsync; or cwRsync) and put it on PATH.
  Fallback without rsync: scp -r HOST:PATH <parent of the local data directory>
              It deletes nothing and also copies what rsync would skip (hidden caches, *.db):
              remove those, then compare `mtc cluster sync --show` on both machines."""


def git_head(root: str | Path) -> str:
    """Commit hash of the checkout containing `root` ("nogit" if it isn't one). Reads .git
    directly, so it needs no git binary. Uncommitted edits are NOT part of the hash: commit (or
    at least don't edit strategy code on a worker) before sending work to the cluster."""
    p = Path(root).resolve()
    for d in (p, *p.parents):
        g = d / ".git"
        if g.is_file():                                   # worktree: "gitdir: <path>"
            g = (d / g.read_text().split(":", 1)[1].strip()).resolve()
        if g.is_dir():
            try:
                head = (g / "HEAD").read_text().strip()
                if not head.startswith("ref:"):
                    return head
                ref = head.split(None, 1)[1]
                common = g
                if (g / "commondir").exists():
                    common = (g / (g / "commondir").read_text().strip()).resolve()
                for base in (g, common):
                    if (base / ref).exists():
                        return (base / ref).read_text().strip()
                packed = common / "packed-refs"
                if packed.exists():
                    for line in packed.read_text().splitlines():
                        if line.endswith(" " + ref):
                            return line.split()[0]
            except OSError:
                pass
            return "unborn"
    return "nogit"


def _sha(path: Path, size: int, mtime_ns: int) -> str:
    key = (str(path), size, mtime_ns)
    with _LOCK:
        if key in _SHA_CACHE:
            return _SHA_CACHE[key]
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    with _LOCK:
        _SHA_CACHE[key] = h.hexdigest()
    return h.hexdigest()


def manifest(data_dir: str | Path, mode: str = "sha") -> list[list]:
    """[[relative name, size, sha256], ...] for every file under data_dir, sorted. Hidden files
    (.panel.npz and other caches) are skipped. mode="mtime" uses the modification time instead
    of the content hash: faster, but only equal across machines if files were copied with
    rsync -a. Content hashes are cached per (path, size, mtime), so only changed files are re-read."""
    d = Path(data_dir)
    out = []
    if d.is_file():
        st = d.stat()
        return [[d.name, st.st_size, _sha(d, st.st_size, st.st_mtime_ns) if mode == "sha" else int(st.st_mtime)]]
    if not d.is_dir():
        return [["<missing>", 0, ""]]
    for f in sorted(d.rglob("*")):
        rel = f.relative_to(d)
        if not f.is_file() or any(part.startswith(".") for part in rel.parts):
            continue
        st = f.stat()
        out.append([rel.as_posix(), st.st_size,
                    _sha(f, st.st_size, st.st_mtime_ns) if mode == "sha" else int(st.st_mtime)])
    return out


def resolve(root: str | Path, path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else Path(root) / p


def data_version(root: str | Path, data_paths: list[str], mode: str = "sha", ttl: float = 0.0) -> str:
    """Hash of (git HEAD of the checkout at `root`, manifest of each data path). Paths are given
    relative to `root` (the engine directory) so the same job means the same files on every
    mini. ttl > 0 reuses a result computed less than ttl seconds ago."""
    key = (str(root), tuple(data_paths), mode)
    now = time.time()
    if ttl > 0:
        with _LOCK:
            hit = _VERSION_CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    doc = {"git": git_head(root), "data": {p: manifest(resolve(root, p), mode) for p in sorted(data_paths)}}
    v = hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:16]
    with _LOCK:
        _VERSION_CACHE[key] = (now, v)
    return v


def describe(root: str | Path, data_paths: list[str]) -> dict:
    """What goes into the version, for `mtc cluster sync --show` and for debugging a mismatch."""
    out = {"git": git_head(root), "data": {}}
    for p in data_paths:
        m = manifest(resolve(root, p))
        out["data"][p] = {"files": len(m), "bytes": sum(x[1] for x in m)}
    out["data_version"] = data_version(root, data_paths)
    return out


def _rsync_local(dest: str | Path, windows: bool | None = None) -> str:
    """The local directory as rsync wants it. rsync reads "C:\\data" as host C, path \\data, so
    on Windows the path is given relative to the current directory with forward slashes."""
    if not (os.name == "nt" if windows is None else windows):
        return str(dest).rstrip("/")
    import ntpath
    try:
        rel = ntpath.relpath(str(dest)) if windows is None else str(dest)
    except ValueError:                                 # another drive than the current directory
        rel = str(dest)
    rel = rel.replace("\\", "/").rstrip("/")
    if ":" in rel:
        raise ValueError(f"rsync cannot take the Windows path {str(dest)!r} (it reads the drive letter as a "
                         "host name): cd to that drive and pass --to as a relative path, or use WSL2")
    return rel or "."


def rsync_command(source: str, dest: str | Path, dry_run: bool = False, delete: bool = True,
                  windows: bool | None = None) -> list[str]:
    """rsync argv to make `dest` a copy of HOST:PATH. -a keeps modification times, --delete drops
    files that no longer exist at the source, caches (dotfiles) and ledgers are never copied."""
    if ":" not in source or source.startswith("-"):
        raise ValueError("--from must look like HOST:PATH (e.g. research-1:/opt/mtc/engine/data)")
    cmd = ["rsync", "-az", "--partial", "--itemize-changes", "-e", "ssh",
           "--exclude", ".*", "--exclude", "*.db", "--exclude", "*.db-*", "--exclude", "state/"]
    if delete:
        cmd.append("--delete")
    if dry_run:
        cmd.append("--dry-run")
    return cmd + [source.rstrip("/") + "/", _rsync_local(dest, windows) + "/"]


def sync(source: str, dest: str | Path, dry_run: bool = False, delete: bool = True, run=subprocess.run,
         out=print) -> int:
    """Print the rsync command, then run it. Returns rsync's exit code, or NO_RSYNC (after
    printing what to do instead) when rsync is not installed, as on a stock Windows box."""
    cmd = rsync_command(source, dest, dry_run, delete)
    out("$ " + " ".join(shlex.quote(c) for c in cmd))
    sys.stdout.flush()
    if not dry_run:
        Path(dest).mkdir(parents=True, exist_ok=True)
    try:
        return run(cmd).returncode
    except FileNotFoundError:
        out(NO_RSYNC_HELP)
        return NO_RSYNC
