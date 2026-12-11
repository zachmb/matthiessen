"""Command line: python3 -m arena serve | create-admin | set-password | invite | new-challenge | list"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
import time
from datetime import datetime

DEFAULT_DB = os.path.join("arena", "arena.db")


def _open(path: str):
    from .core import Arena
    fresh = not os.path.exists(path)
    arena = Arena(path)
    if fresh:
        try:
            os.chmod(path, 0o600)       # the database holds password hashes
        except OSError:
            pass
    return arena


def _ask_password() -> str:
    pw = getpass.getpass("Password: ")
    if pw != getpass.getpass("Again: "):
        sys.exit("passwords do not match")
    return pw


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m arena", description="The arena: demo trading for recruits.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, help_):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--db", default=DEFAULT_DB, help=f"database file (default {DEFAULT_DB})")
        return p

    p = add("serve", "run the web server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8790)
    p.add_argument("--insecure-cookies", action="store_true", help="drop the Secure cookie flag (plain-http localhost dev only)")
    p.add_argument("--trust-proxy", action="store_true",
                   help="take the client IP from CF-Connecting-IP / X-Forwarded-For (only behind your own tunnel)")
    p = add("create-admin", "create a founder account (asks for the password)")
    p.add_argument("username")
    p.add_argument("--display-name")
    p = add("set-password", "reset a user's password (asks for it) and log them out everywhere")
    p.add_argument("username")
    p = add("invite", "print a new invite code")
    p.add_argument("--uses", type=int, default=1)
    p.add_argument("--note", default="")
    p = add("new-challenge", "create a replay challenge")
    p.add_argument("--name", required=True)
    p.add_argument("--days", type=int, default=252)
    p.add_argument("--seconds-per-day", type=float, default=5.0)
    p.add_argument("--start", help='local time "YYYY-MM-DD HH:MM" (default: one minute from now)')
    p.add_argument("--description", default="")
    p.add_argument("--cash", type=float, default=100_000.0)
    p.add_argument("--max-leverage", type=float, default=2.0)
    p.add_argument("--commission-bps", type=float, default=1.0)
    p.add_argument("--half-spread-bps", type=float, default=5.0)
    add("list", "show challenges and invite codes")
    args = ap.parse_args(argv)

    from .core import ArenaError
    from .security import ValidationError
    try:
        if args.cmd == "serve":
            from .server import serve
            _open(args.db)
            serve(args.db, args.host, args.port, secure_cookies=not args.insecure_cookies, trust_proxy=args.trust_proxy)
            return 0
        arena = _open(args.db)
        if args.cmd == "create-admin":
            uid = arena.create_user(args.username, args.display_name or args.username, _ask_password(), role="admin")
            print(f"admin {args.username} created (id {uid})")
        elif args.cmd == "set-password":
            arena.set_password(args.username, _ask_password())
            print("password changed")
        elif args.cmd == "invite":
            print(arena.create_invite(args.uses, args.note))
        elif args.cmd == "new-challenge":
            start = time.time() + 60 if not args.start else datetime.strptime(args.start, "%Y-%m-%d %H:%M").timestamp()
            cid = arena.create_challenge(args.name, args.days, args.seconds_per_day, start, description=args.description,
                                         starting_cash=args.cash, max_leverage=args.max_leverage,
                                         commission_bps=args.commission_bps, half_spread_bps=args.half_spread_bps)
            mins = args.days * args.seconds_per_day / 60
            print(f"challenge {cid} \"{args.name}\": {args.days} days, {mins:.1f} minutes, starts "
                  f"{datetime.fromtimestamp(start):%Y-%m-%d %H:%M:%S}")
        elif args.cmd == "list":
            now = time.time()
            from . import markets
            for ch in arena.db.q("SELECT * FROM challenges ORDER BY start_ts"):
                print(f"challenge {ch['id']}: {ch['name']} [{markets.status(ch, now)}] starts "
                      f"{datetime.fromtimestamp(ch['start_ts']):%Y-%m-%d %H:%M}, {ch['days']} days x {ch['seconds_per_day']:g}s")
            for i in arena.db.q("SELECT * FROM invites ORDER BY id"):
                print(f"invite {i['code']}: {i['used']}/{i['max_uses']} used{' (revoked)' if i['revoked'] else ''} {i['note']}")
    except (ArenaError, ValidationError, ValueError) as exc:
        sys.exit(f"error: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
