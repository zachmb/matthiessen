"""mtc dash: the web dashboard (P&L, positions, limits, halts, kill switch)."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def register(sub, root: Path) -> None:
    s = sub.add_parser("dash", help="web dashboard for the ledgers")
    s.add_argument("--host", default="127.0.0.1",
                   help="address to bind (default 127.0.0.1; use the Tailscale IP or `tailscale serve`, never a public one)")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--paper-db", help="default: <state>/paper.db")
    s.add_argument("--live-db", help="default: <state>/live.db")
    s.set_defaults(fn=run)


def run(a) -> None:
    from ..dash.server import serve

    state = Path(a.state)
    dbs = {"paper": a.paper_db or state / "paper.db", "live": a.live_db or state / "live.db"}
    token = os.environ.get("MTC_DASH_TOKEN") or None
    if a.host not in ("127.0.0.1", "localhost", "::1") and not token:
        print("!" * 72 + f"\nWARNING: binding to {a.host} with no MTC_DASH_TOKEN set.\n"
              "Anyone who can reach this address can read the books. Set MTC_DASH_TOKEN,\n"
              "and only bind to a Tailscale address (see docs/DASHBOARD.md).\n" + "!" * 72, file=sys.stderr)
    if not token:
        print("note: MTC_DASH_TOKEN is not set, so kill/resume buttons are disabled.", file=sys.stderr)
    host = f"[{a.host}]" if ":" in a.host else a.host
    print(f"dashboard: http://{host}:{a.port}/  (paper: {dbs['paper']}, live: {dbs['live']})", flush=True)
    serve(dbs, state, a.config, a.host, a.port, token)
