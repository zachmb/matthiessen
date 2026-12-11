# Execution model

Backtests and paper trading are only useful if their fills look like real ones. The engine has
two simulated brokers, picked by `execution` under `[firm]` in `engine/config/allocations.toml`:

| `execution` | Broker | Use it for |
|---|---|---|
| `"simple"` (default) | `PaperBroker` | quick research, unit tests |
| `"realistic"` | `SimBroker` (`engine/mtc/brokers/sim.py`) | anything you'll decide real money on |

## The realistic model

**When orders can fill.** An order a strategy sends on bar *t* can first fill on bar *t+1*.
Nothing fills at the price the strategy saw.

**Market orders** pay three costs on top of bar *t+1*'s open:

1. **Half the spread**: `slippage_bps`.
2. **Market impact** (the square-root law, see [Optimal Execution](https://matthtc.com/execution.html)):

   impact = `impact_coef` × σ_daily × √(fill quantity / ADV)

   σ_daily and ADV (average daily volume) are estimated from bars the broker has already seen,
   with exponentially weighted averages, so the model never uses future data. Until it has a
   day of history, impact is zero and only the spread applies.
3. **Fees**: `fee_bps` of notional plus `fee_per_share`.

Buys pay these costs up and sells receive them down.

**Volume caps.** One bar can fill at most `participation` × that bar's volume, shared across all
orders in the symbol. A big order fills in parts over several bars, and each part is a separate
fill. Bars with no volume data aren't capped.

**Limit orders** don't pay spread or impact, but they don't always fill:

- If a bar trades **through** the limit (buy: low below the limit; sell: high above it), the
  order fills up to the volume cap at the limit or the open, whichever is better.
- If a bar only **touches** the limit, only `touch_fill_ratio` of what's left fills. This
  stands in for queue position: when the price just touches your level, most of the queue
  ahead of you doesn't trade.

**Day orders.** At the first bar of a new trading day, any order that already had a chance to
trade on an earlier day and still has quantity left is cancelled. The strategy sees the smaller
position and can send a new order. An order sent after the last bar of a day (for example, by a
strategy on daily bars) hasn't had a chance yet, so it gets the next day's session.

## Parameters

```toml
[firm]
execution = "realistic"
slippage_bps = 2.0        # half spread, basis points
fee_bps = 1.0
fee_per_share = 0.0
participation = 0.10      # max share of a bar's volume per bar
impact_coef = 0.8         # Y in the square-root law; 0.5 to 1.0 is typical for US stocks
touch_fill_ratio = 0.3    # share of a limit order filled when a bar only touches it
```

## Reading `mtc tca`

```sh
mtc tca --db state/paper.db
mtc tca --db state/live.db --strategy some-strategy
```

| Column | Meaning |
|---|---|
| orders | orders that reached the broker (risk rejections are excluded) |
| fill% | quantity filled ÷ quantity ordered |
| avg / med / worst | implementation shortfall in basis points: how much worse the average fill was than the last price when the order was sent. Positive = cost. |
| part% | orders that filled only partly |
| canc% | orders cancelled with quantity left (day-order expiry) |
| fees | total fees |

What to look for:
- **Shortfall about the size of the strategy's edge per trade.** Then the strategy isn't
  making money; it's paying it to the market.
- **Live shortfall much bigger than paper.** The model is too optimistic for this strategy.
  Recalibrate before giving it more capital.
- **A low fill% on limit orders.** The strategy only gets filled when the price runs through
  its level, which usually means it's being picked off.

## Calibrating against live Alpaca fills

Once strategies trade live:

1. For each live market order, take the shortfall from `mtc tca --db state/live.db`, and from
   the bars before the order, the σ_daily and ADV the simulator would have used.
2. Subtract the half spread (from the quotes at the time, or `slippage_bps`).
3. Fit `impact_coef` as the slope from regressing what's left on σ_daily × √(qty / ADV)
   through the origin. Use at least 50 orders, and look at the fit by order size and time of
   day before trusting one number.
4. Set `slippage_bps` to the median live half spread for the names we trade, and
   `touch_fill_ratio` to the fraction of limit orders that filled on bars that only touched
   their price.

Re-run the fit every month, and run paper with the new numbers before changing live limits.
