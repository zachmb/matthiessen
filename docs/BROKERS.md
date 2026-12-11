# Trading on Alpaca

The firm trades US stocks and ETFs through [Alpaca](https://alpaca.markets). The adapter is
`engine/mtc/brokers/alpaca.py`, market data is `engine/mtc/feeds/alpaca.py`, and the commands
are in `engine/mtc/commands/alpaca.py`.

## 1. Keys

Make a paper account first (free, fake money, real market behavior), then a live account later.
Each has its own key pair on its dashboard's API page.

On the production box only, in `/opt/mtc/env` (never in a repo):

```sh
APCA_API_KEY_ID=...
APCA_API_SECRET_KEY=...
MTC_ALPACA_FEED=iex     # "sip" needs a paid data plan
```

Live keys should belong to an account whose withdrawals go only to the company bank account.

## 2. Data

```sh
mtc alpaca-record --symbols AAPL,MSFT,SPY --timeframe 1Day --start 2022-01-01
```

This appends only new bars to `data/bars/SYMBOL.csv`, so it's safe to run every day
(`infra/record-bars.sh` does it for every symbol in the config). Backtests read these files.

**IEX vs SIP.** The free feed (`iex`) only has trades from one exchange, a few percent of US
volume. Prices are close to the consolidated tape, but volumes are much smaller, so
volume-based sizing and the realistic fill model will be too conservative on IEX data. Use
`--feed sip` once there's a paid plan.

## 3. Paper trading on Alpaca

```sh
mtc alpaca-run --mode paper --timeframe 1Min
```

This runs `paper`- and `live`-stage strategies against Alpaca's paper account:
- warms up strategy history from `data/bars` without trading
- waits for the market to open (`/v2/clock`), then streams completed bars and trades them
- polls fills (account activities) and order status every 2 seconds
- writes everything to `state/alpaca-paper.db`
- on startup, checks the account's positions match the ledger and refuses to trade if not

Run it for a few weeks before going live. Compare its slippage with `mtc paper` on the same
days: Alpaca paper fills are optimistic (they ignore queue position and market impact), so
treat them as a best case.

`mtc alpaca-account` prints equity, buying power, positions and whether they match the ledger.

## 4. Live

```sh
MTC_ALLOW_LIVE=1 mtc alpaca-run --mode live --timeframe 1Min
```

Same loop, live keys, `state/live.db`, only `live`-stage strategies.

### Rules that bite

- **Pattern day trader rule.** A margin account under $25,000 is limited to 3 day trades
  (buy and sell the same stock the same day) in any 5 business days. Intraday strategies will
  hit this. Either keep the account above $25k, trade daily-bar strategies, or use a cash
  account (no PDT limit, but you can only trade with settled cash).
- **Fractional shares.** The adapter sends quantities as strings, so `12.5` shares is fine
  where Alpaca allows fractions. Not every stock or order type does (short sales need whole
  shares), so check Alpaca's fractional-trading docs and keep share-count strategies whole.
- **Day orders.** Every order is `time_in_force = day`. Anything unfilled expires at the close,
  and the adapter reports it so the gateway stops counting it.
- **Shorting** needs a margin account and a borrowable stock. Alpaca rejects the rest. Rejected
  orders are alerted and dropped.

## Before the first real dollar

- [x] Orders carry our id as `client_order_id`; the adapter maps Alpaca's ids back to ours.
- [x] On startup, positions are reconciled with the account; a mismatch stops the engine
      (`Engine.reconcile`, `--allow-mismatch` is deliberately not exposed on the command line).
- [x] Partial fills become one `Fill` each; activities are deduplicated by id.
- [x] Venue rejections, cancellations and expiries are alerted/recorded and cleared from in-flight orders.
- [ ] Tested end to end against the **paper** account for at least two weeks (`mtc alpaca-run --mode paper`).
- [ ] Live limits in `allocations.toml` are small (a few hundred dollars of daily loss).
- [ ] `MTC_DISCORD_WEBHOOK` is set, and someone sees the alerts.
- [ ] The kill switch was tested on the production box while `alpaca-run` was running.
- [ ] Decided how to handle the PDT rule for the account size.

## What the adapter assumes about Alpaca

Built from Alpaca's API documentation and tested against a fake, not yet against a real
account. Check these on the paper account first:

- `GET /v2/account/activities/FILL` returns a list of activities with `id`, `transaction_time`,
  `qty`, `price`, `side`, `symbol`, `order_id`, and supports `after`, `direction=asc`,
  `page_size`, `page_token`.
- `GET /v2/orders/{id}` returns `status` and `filled_qty`.
- `GET /v2/positions` returns `qty` as a string (negative or `side: "short"` for shorts).
- `GET https://data.alpaca.markets/v2/stocks/bars` returns `{"bars": {SYM: [{t,o,h,l,c,v}]}, "next_page_token"}`.

## Adding another venue

Implement `mtc.brokers.base.Broker` (`submit`, `on_bar` returning fills, `cancel`,
`drain_cancels`, `positions`), set `live = True` for real money and `reconciles = True`, and
follow the same checklist.

## Time

Everything the engine sees is naive US/Eastern ("engine time"): bars, signals, fills and the
ledger. Daily bars are stamped 16:00 of their date and intraday bars at the minute they finish,
so a bar's timestamp is when its data could first be used. The Alpaca adapter converts Alpaca's
UTC times on the way in (`feeds/alpaca.engine_ts`, `brokers/alpaca.to_engine_time`), and the
live loop runs strategies' `pre_open` hooks about five minutes before the open, so news that
came out overnight is traded at the opening auction.
