# Architecture

## Pieces

| Piece | File | Job |
|---|---|---|
| Strategy | `engine/mtc/strategy.py` | Member code. `on_bar(bar, ctx)` returns `{symbol: target_position}`. |
| Context | `engine/mtc/strategy.py` | What a strategy can see: price history, its own positions and P&L, its params. |
| Gateway | `engine/mtc/gateway.py` | Target → orders (counting orders in flight), split to allowed sizes, risk-check, route. |
| Risk | `engine/mtc/risk.py` | Per-order checks, daily loss halts, firm loss limit, file-based kill switch. |
| Broker | `engine/mtc/brokers/` | `PaperBroker` for backtest and paper. Real venues implement `Broker` (see BROKERS.md). |
| Ledger | `engine/mtc/ledger.py` | SQLite: orders, fills, events, daily equity, payouts. Positions are rebuilt from fills. |
| Engine | `engine/mtc/engine.py` | The loop: fills → mark prices → loss limits → strategies → gateway. |
| Config | `engine/config/allocations.toml` | Every strategy's stage, owner, symbols, params, limits and profit share. |
| Review | `engine/mtc/review.py` | Promotion checklist from a ledger. |
| Accounting | `engine/mtc/accounting.py` | Profit share above a high-water mark, idempotent per period. |
| Alerts | `engine/mtc/alerts.py` | Discord webhook (`MTC_DISCORD_WEBHOOK`). Fills (live), halts, crashes, kills. |
| LLM client | `engine/mtc/llm.py` | Calls the cluster's local model endpoint. |

## One bar, step by step

1. The broker reports fills for orders sent on earlier bars. The gateway records them.
2. The ledger marks the symbol to the bar's close.
3. Risk checks every active strategy's P&L for the day. Past its `daily_loss_limit`, a
   strategy is halted until tomorrow. Past `firm_daily_loss_limit` in total, the global kill
   switch turns on and stays on until a founder runs `mtc unkill`.
4. Each strategy subscribed to the symbol sees the bar and may return targets. A strategy that
   raises an exception is stopped (its own kill switch) and the others keep running.
5. The gateway turns targets into orders and risk-checks each one.

## Why the same code runs everywhere

Most strategies that look good in a backtest fail live because live code differs from
backtest code. Here, `mtc backtest`, `mtc paper` and `mtc live` all build the same `Engine`.
Only two things change:

| Mode | Feed | Broker | Ledger | Strategies run |
|---|---|---|---|---|
| backtest | historical files | PaperBroker | temporary | every stage |
| paper | data as it arrives | PaperBroker | `state/paper.db` | paper + live |
| live | data as it arrives | live adapter | `state/live.db` | live only |

`tests/test_engine.py::test_backtest_and_paper_are_identical` checks the fills match exactly.

Paper and live are resumable: bars already processed only warm up history, so re-running
never trades a bar twice.

## Fill model (paper)

A market order sent after bar *t* fills at bar *t+1*'s open, worse by `slippage_bps`, plus
`fee_bps` and `fee_per_share`. A limit order fills when a later bar trades through the limit.
This is deliberately a bit pessimistic. `mtc review` on a live strategy should compare live
slippage against these numbers.

## What is not built yet

- **A live broker adapter.** Waiting on which venue we trade. See BROKERS.md.
- **A live data feed.** Paper and live currently read bars from `data/bars`, so the production
  box needs a recorder that appends new bars (from the broker's or a vendor's API) before each
  run. For intraday trading the feed becomes a streaming source; the engine loop is unchanged.
- **Persistence of in-flight orders across restarts.** Paper orders sent on the last bar of a
  run are dropped; the strategy re-sends on the next bar. A live adapter must reconcile open
  orders and positions with the venue on startup.
- **A web dashboard.** `mtc report` and Discord cover it for now.
