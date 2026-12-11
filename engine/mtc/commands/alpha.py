"""mtc alpha-*: the local-model alpha miner (research only, needs numpy). See docs/LOCAL-AI.md.

  mtc alpha-mine [--rounds 5] [--per-round 8] [--model default] [--prices DIR] [--band 500-3000]
  mtc alpha-eval "rank(-delta(close, 5))" [--split train|validation]
  mtc alpha-log [--top 20]
  mtc alpha-holdout ID
"""
from __future__ import annotations

import sys
from pathlib import Path


def _common(p, root: Path) -> None:
    p.add_argument("--prices", default=str(root / "data" / "research" / "prices"),
                   help="directory of SYMBOL.csv daily price files")
    p.add_argument("--db", help="research log (default: <state>/alpha.db)")


def _settings(p) -> None:
    p.add_argument("--band", help="dollar-volume rank band, e.g. 500-3000 (1 = most liquid)")
    p.add_argument("--hold", type=int, default=5, help="rebalance every N days")
    p.add_argument("--quantiles", type=int, default=5)
    p.add_argument("--cost", default="cs", help='"cs" (per-stock spread estimate) or flat bps per side')
    p.add_argument("--min-price", type=float, default=5.0)
    p.add_argument("--min-dv", type=float, default=1e6, help="min 20-day median dollar volume")
    p.add_argument("--min-t", type=float, default=3.0, help="train gate: net t-stat needed for validation")
    p.add_argument("--max-turnover", type=float, default=1.5,
                   help="train gate: most one-way turnover per rebalance (2.0 = the whole book flips)")


def register(sub, root: Path) -> None:
    p = sub.add_parser("alpha-mine", help="let a local model propose signal formulas and test them on train")
    p.add_argument("--rounds", type=int, default=5)
    p.add_argument("--per-round", type=int, default=8, help="hypotheses to ask for each round")
    p.add_argument("--model", default="default", help="model name on the local endpoint")
    p.add_argument("--temperature", type=float, default=0.7)
    p.add_argument("--workers", type=int, default=0, help="processes for evaluation (0 = in this process)")
    _common(p, root)
    _settings(p)
    p.set_defaults(fn=cmd_mine)

    p = sub.add_parser("alpha-eval", help="test one formula of your own (it is logged as a trial)")
    p.add_argument("formula", nargs="?", help='e.g. "rank(-delta(close, 5))"')
    p.add_argument("--split", choices=["train", "validation"], default="train")
    p.add_argument("--rationale", help="why this should work (kept in the log)")
    p.add_argument("--reference", action="store_true", help="print the formula language and exit")
    _common(p, root)
    _settings(p)
    p.set_defaults(fn=cmd_eval)

    p = sub.add_parser("alpha-log", help="the research log: what has been tried, and the deflated result")
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--all", action="store_true", help="also list invalid and duplicate attempts")
    p.add_argument("--db", help="research log (default: <state>/alpha.db)")
    p.set_defaults(fn=cmd_log)

    p = sub.add_parser("alpha-holdout", help="the ONE holdout test of a validated candidate (permanent)")
    p.add_argument("id", type=int)
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    _common(p, root)
    p.set_defaults(fn=cmd_holdout)


def _db(a) -> str:
    return a.db or str(Path(a.state) / "alpha.db")


def _params(a) -> dict:
    p = {"hold": a.hold, "quantiles": a.quantiles, "cost": a.cost if a.cost == "cs" else float(a.cost),
         "min_price": a.min_price, "min_dv": a.min_dv, "min_t": a.min_t, "max_turnover": a.max_turnover}
    if a.band:
        try:
            lo, hi = (int(x) for x in a.band.split("-"))
        except ValueError:
            sys.exit(f"--band should look like 500-3000, got {a.band!r}")
        p.update(rank_lo=lo, rank_hi=hi)
    return p


def _need_prices(a) -> None:
    d = Path(a.prices)
    if not d.is_dir() or not any(d.glob("*.csv")):
        sys.exit(f"no price files in {d}; see docs/DATA.md or pass --prices DIR")


def cmd_mine(a) -> None:
    from .. import llm
    from ..research import alpha_agent as A
    _need_prices(a)
    log = A.ResearchLog(_db(a))
    print(f"model {a.model!r} at {', '.join(llm.client().urls)}; log {_db(a)}")
    rep = A.mine(a.prices, log, rounds=a.rounds, per_round=a.per_round, model=a.model,
                 params=_params(a), workers=a.workers, temperature=a.temperature, out=print)
    print()
    for r in _ranked(log.attempts(run=rep["run"]))[:10]:
        print(A.fmt_row(r))
    print()
    print(A.fmt_report(rep))
    s = llm.stats()
    print(f"model calls {s['calls']} ({s['cache_hits']} cached, {s['failed_calls']} failed), "
          f"{s['completion_tokens']} tokens out, {s['tokens_per_sec']:.0f} tok/s")


def cmd_eval(a) -> None:
    from ..research import alpha_agent as A
    from ..research import alpha_dsl as D
    if a.reference or not a.formula:
        print(D.reference())
        return
    _need_prices(a)
    log = A.ResearchLog(_db(a))
    try:
        row = A.evaluate_and_log(a.prices, log, a.formula, a.split, _params(a), rationale=a.rationale)
    except D.DSLError as e:
        sys.exit(f"invalid formula: {e}")
    except (ValueError, A.HoldoutError) as e:
        sys.exit(str(e))
    print(f"#{row['id']}  {row['formula']}   (canonical: {row['canonical']})")
    print("  train:      " + _stats_line(row["train"]))
    ok, why = row["gate"]
    if row["validation"]:
        print("  validation: " + _stats_line(row["validation"]))
    elif a.split == "validation":
        print(f"  validation: not run, the train gate failed ({why})")
    else:
        print("  train gate: " + ("passed; `--split validation` will test it once on validation" if ok
                                  else f"failed ({why})"))
    print(f"  this log now holds {log.n_trials()} tested formulas; every one counts against the next result")


def _stats_line(s: dict) -> str:
    q = " ".join(f"{x:+.0%}" for x in s["quantile_ann"])
    return (f"net Sharpe {s['net_sharpe']:+.2f} (t {s['net_t']:+.1f}), gross {s['gross_sharpe']:+.2f}, "
            f"IC {s['ic']:+.3f}, turnover {s['turnover']:.0%}, cost {s['cost_bps']:.0f} bps, "
            f"{s['n']} rebalances {s['first']}..{s['last']}, quantiles {q}")


def _ranked(rows: list[dict]) -> list[dict]:
    key = lambda r: r["train"]["net_sharpe"] if r["train"] and r["train"]["net_sharpe"] == r["train"]["net_sharpe"] else -1e9
    return sorted((r for r in rows if r["valid"] and not r["duplicate_of"] and r["train"]), key=key, reverse=True)


def cmd_log(a) -> None:
    from ..research import alpha_agent as A
    if not Path(_db(a)).exists():
        sys.exit(f"no research log at {_db(a)} yet; run mtc alpha-mine or mtc alpha-eval")
    log = A.ResearchLog(_db(a))
    rows = log.attempts()
    for r in _ranked(rows)[:a.top]:
        print(A.fmt_row(r))
        if r["rationale"]:
            print(f"        {r['member']}/{r['model']}: {r['rationale'][:150]}")
    if a.all:
        for r in rows:
            if not r["valid"] or r["duplicate_of"] or not r["train"]:
                print(A.fmt_row(r))
    tests = log.holdout_tests()
    if tests:
        print("\nholdout tests (permanent, one per idea):")
        for h in tests:
            s = h["stats"]
            print(f"  #{h['attempt_id']:<4} {h['created']} {h['member']}: net Sharpe {s['net_sharpe']:+.2f} "
                  f"(t {s['net_t']:+.1f}) after {h['n_trials']} trials  {h['formula']}")
    print()
    print(A.fmt_report(A.report(log)))


def cmd_holdout(a) -> None:
    from ..research import alpha_agent as A
    if not Path(_db(a)).exists():
        sys.exit(f"no research log at {_db(a)}")
    _need_prices(a)
    log = A.ResearchLog(_db(a))
    row = log.get(a.id)
    if row is None:
        sys.exit(f"no attempt #{a.id} in the research log")
    done = log.holdout_for(row) if row["canonical"] else None
    if done:
        sys.exit(f"#{a.id} was already tested on holdout on {done['created']} by {done['member']}. "
                 "An idea gets one holdout test; the result is in `mtc alpha-log`.")
    if not row["validation"]:
        sys.exit(f"#{a.id} has no validation result; only candidates promoted to validation can go to holdout")
    print(A.fmt_row(row))
    print(f"\nThis runs #{a.id} on the HOLDOUT period, the only data nobody has searched.\n"
          "  - It can be done ONCE for this idea. The result is recorded permanently, whatever it is.\n"
          "  - If you change the formula afterwards and come back, the holdout is no longer a clean test.\n"
          f"  - {len(log.holdout_tests())} holdout test(s) have been used so far; each one makes the next less convincing.")
    if not a.yes:
        try:
            answer = input(f"Type the id ({a.id}) to go ahead, anything else to stop: ").strip()
        except EOFError:
            answer = ""
        if answer != str(a.id):
            sys.exit("stopped; nothing was run or recorded")
    try:
        out = A.holdout_evaluate(a.prices, log, a.id)
    except A.HoldoutError as e:
        sys.exit(str(e))
    s = out["stats"]
    print(f"\nholdout record {out['record']}: " + _stats_line(s))
    if s.get("psr") is not None:
        print(f"  P(true Sharpe > 0) = {s['psr']:.0%} on {s['n']} rebalances; "
              f"{out['n_trials']} formulas were tried to get here, {out['n_holdout_tests']} holdout test(s) used")
    print("  Recorded. This id cannot be tested on holdout again.")
