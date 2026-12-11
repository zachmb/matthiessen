# Operations (founders)

## Repos

- **This repo (public):** framework, docs, toy examples. No secrets, no real strategies.
- **A private repo, e.g. `zachmb/matthiessen-strategies`:** real strategies and the real
  `allocations.toml`. Install the engine from this repo (`pip install -e`) and point `mtc` at
  the private config with `--config`. Protect `main` and require founder review on
  `allocations.toml` with CODEOWNERS, same as here.

## Daily

| When | What |
|---|---|
| After the close | Recorder appends today's bars. `mtc paper` and `mtc live` run (launchd, see infra/). |
| After the run | `mtc report --db state/live.db` and `mtc report --db state/paper.db`. Discord has halts and crashes. |
| Anything odd | `mtc kill` first, investigate second. |

## Kill switch

```sh
mtc kill                     # stop ALL trading
mtc kill some-strategy       # stop one strategy
mtc unkill [some-strategy]   # resume
```

It's a file in `state/` (`KILL` or `KILL.<name>`), so it works even if the engine is stuck:
`touch engine/state/KILL` does the same thing. The firm loss limit sets it automatically and it
stays on until someone turns it off.

The kill switch stops new orders. To also close positions, set the strategy's targets to zero
(or use `Gateway.flatten`) before killing it.

## Promoting a strategy

1. `mtc review NAME --db state/paper.db` must pass.
2. Member opens a PR changing `stage` (and limits) in `allocations.toml`.
3. A founder approves. Start live allocations small and raise them only when live slippage and
   P&L track paper.

## Payouts

```sh
mtc payouts --period 2026-12 --db state/live.db
```

Each live strategy's owner gets `profit_share` × (net P&L − previous high-water mark), if
positive. Results are stored, so running a period twice doesn't double-pay. Pay from the
company account and report on 1099s. See LEGAL-CHECKLIST.md before the first payout.

## Secrets

Live keys exist only on the production box, in its environment or Keychain, never in a repo.
Members never get broker access. Brokerage accounts should have withdrawals restricted to the
company bank account.
