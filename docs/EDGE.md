# Edge: the research log

Every strategy the firm trades starts as an entry in this file. An entry says why the trade
should make money, who loses when we win, how big the effect should be, and what each test
showed. An idea without an entry does not get capital. A failed idea keeps its entry, with the
result, so nobody tests it again by accident.

[RESEARCH.md](RESEARCH.md) covers the overfitting tools (sweep, walk-forward, deflated Sharpe,
PBO). This file covers what comes before them and the order to do things in.

## How to write a hypothesis

Write this before running anything. Changing it after seeing results is a new hypothesis and a
new trial.

1. **Claim.** One sentence that could turn out false. "Stocks in the top fifth of earnings
   surprise beat the bottom fifth over the next 60 trading days."
2. **Why it should work.** The mechanism: a risk someone is paid to carry, a behavioral mistake,
   a constraint that forces someone to trade, or information that spreads slowly. "It worked in
   the backtest" is not a mechanism.
3. **Who is on the other side.** Every trade has a counterparty. Name them and say why they keep
   doing it. If you cannot, assume the counterparty knows more than you do.
4. **Expected size.** Abnormal return per trade and per year before costs, with the source. A
   result several times larger than the literature is more likely a bug than a discovery.
5. **Costs and capacity.** Spread, impact and borrow for the stocks actually traded, and how many
   dollars fit before our own trading moves the price.
6. **What would kill it.** Decide the failure conditions before testing: wrong sign, a t-stat
   under 2 in the calendar-time portfolio, an edge that is gone after costs, or one that only
   exists before some year.
7. **Trials.** Count every variant tried (signal definitions, horizons, quantile cuts, filters).
   The count goes into the deflated Sharpe later.

## The testing ladder

Each rung is cheaper than the next and kills most ideas. Do not skip rungs, and do not climb
with a result that only just passed.

| # | Rung | Tool | What it answers | Pass |
|---|------|------|-----------------|------|
| 1 | Event study | `mtc event-study` | Is there any effect, with the right sign, growing with the signal? | Monotonic across quantiles; top minus bottom positive at the planned horizon |
| 2 | Calendar-time portfolio, net of costs | `mtc event-study` (same run) | Does it survive overlapping events and trading costs? | Net long-short (or long minus benchmark) Newey-West t above 2; not just the early years |
| 3 | Engine backtest, realistic execution | `mtc backtest` with `execution = "realistic"` | Does it survive position limits, fills capped by volume, impact, and one-day-late entries? | Positive after costs at the intended size |
| 4 | Sweep and walk-forward | `mtc sweep`, `mtc walkforward` | Is the result robust to parameters, or the luckiest of many tries? | Deflated Sharpe above 95%, PBO under 20%, out-of-sample Sharpe not far below in-sample |
| 5 | Alpaca paper | `stage = "paper"` | Do live data, fills and operations match the backtest? | 30+ trading days tracking the backtest; see `mtc review` |
| 6 | Small live | `stage = "live"` | Real fills, real borrow, real slippage | Founders approve; start at a size where a total loss is tuition |

### What the event study does, and why

```sh
mtc event-study --kind sue --universe data/research/universe.csv \
    --horizons 1,5,20,60 --quantiles 5 --benchmark SPY --cost-bps 20 --save-json out/sue.json
```

- **Entry at the first open after the signal was usable.** An 8-K usable at 16:36 on day d
  enters at the open of d+1. A 07:00 pre-market one enters at that day's open. Exit is the close
  of the H-th trading day. Entering at the announcement-day close, which the market had not
  seen the news for, is the most common way to fake a result.
- **Abnormal returns.** The stock's buy-and-hold return minus the benchmark's over the same
  span: `--benchmark SPY`, or `ew` for the equal-weight return of the universe. For small caps
  `ew` is the fairer benchmark, because SPY is large-cap and small caps can beat or trail it
  for years for reasons unrelated to the signal.
- **Point-in-time quantiles.** Each event is ranked against the events of the trailing 365
  days that came strictly before it. Full-sample breakpoints use the future: a surprise that
  looked huge in 2012 is ranked knowing how big surprises got in 2020. Events with fewer than
  `--min-history` earlier events are skipped.
- **Calendar-time portfolio.** Each day, hold every top-quantile event entered in the last H
  trading days at equal weight, against every bottom-quantile one. This yields one return per
  day. Earnings cluster in a few weeks each quarter, so thousands of events are far fewer
  independent bets than they look, and per-event t-stats overstate the evidence. The daily
  series does not have that problem, and its t-stat uses Newey-West standard errors with H lags.
- **Costs.** Each name pays a one-way cost when it enters and when it leaves: the estimated
  half-spread from `mtc/research/spread.py` plus `--impact-bps`, or the flat `--cost-bps` when
  there is no estimate. `--borrow-bps` charges an annual borrow fee to the short book.
- **By year.** If the edge is all before 2010, it is a history lesson.

Read the output in this order: the quantile table (is it monotonic?), the path by day (does it
drift, or jump on day 1 and stop?), `long - short (net)` and `long - benchmark (net)` (Sharpe and
NW t), then the yearly table.

Things the event study does not do: it does not charge for the small daily trades that keep
the book equal-weight, it does not adjust for size or beta beyond the benchmark, and a stock
that stops trading keeps its return to the last bar (no delisting return). Rung 3 exists
because of these.

## Entry template

```
## <name>            owner: <github handle>     status: idea | testing | paper | live | dead

Claim:
Why it should work:
Who is on the other side:
Expected size (source):
Costs and capacity:
What would kill it:
Trials so far: <n>

Data: <signals kind, price source, universe file, date range>

Results
  1. Event study:            <command, date, table>
  2. Calendar-time net:      <Sharpe, NW t, by year>
  3. Engine backtest:        <command, Sharpe, P&L, turnover>
  4. Sweep / walk-forward:   <trials, DSR, PBO, OOS/IS>
  5. Paper:                  <dates, tracking vs backtest>
  6. Live:                   <dates, size, P&L>

Decision and date:
```

---

## PEAD in small and mid caps        owner: TODO     status: testing

**Claim.** Among US small and mid caps, stocks in the top fifth of standardized unexpected
earnings (SUE) beat stocks in the bottom fifth over the 60 trading days after the announcement,
by enough to pay for trading them.

**Why it should work.** Investors underreact to earnings news. Bernard and Thomas (1990) showed
that prices behave as if investors expect this quarter's earnings to equal those of the same
quarter a year ago, ignoring that surprises are positively autocorrelated for the next three
quarters. Part of the drift therefore arrives at the next few announcements, when the
predictable "surprise" shows up. Limited attention is a second channel: the drift is larger
when many firms report on the same day (Hirshleifer, Lim and Teoh 2009) and for Friday
announcements (DellaVigna and Pollet 2009). Neither mechanism requires the stock to be
riskier.

**Who is on the other side.** Holders who do not update on the filing: retail investors and
funds with slow mandates, in stocks that few analysts cover. Arbitrageurs do not fully fix it
where trading is expensive: in small, illiquid names the spread, impact and borrow cost take a
large share of the gross drift, so professional money mostly leaves it alone. That is also the
reason it may not be worth much to us. Our one advantage is size: a few thousand dollars per
name fits where a fund's position does not.

**Expected size.** Treat these as upper bounds, not forecasts.

- Bernard and Thomas (1989) studied NYSE/AMEX firms from 1974 to 1986: long the top SUE
  decile and short the bottom earned roughly 4% abnormal return over the 60 trading days after
  the announcement, with a larger drift in small firms.
- The effect has weakened. Published anomalies lose a good part of their return after
  publication (McLean and Pontiff 2016), and anomaly returns in general fell as trading costs
  fell and arbitrage capital grew (Chordia, Subrahmanyam and Tong 2014). Martineau (2022)
  argues that in recent data prices incorporate earnings news quickly and the drift is gone for
  large stocks, with what remains confined to microcaps.
- What remains is concentrated in illiquid stocks, where transaction costs consume much of the
  paper profit (Chordia, Goyal, Sadka, Sadka and Shivakumar 2009).

Our working expectation for 2010 onward is a gross top-minus-bottom spread of perhaps 1 to 3%
over 60 days in small caps and about zero in large caps, mostly from the long side being
tradable and the short side not. This is a guess to be replaced by the results below. A
measured spread far above the 1989 figure most likely means a timing or data error.

**Costs and capacity.** One round trip per name per quarter. With a half-spread of 20 to 50 bps
in the names where the drift survives, a round trip costs 40 to 100 bps before impact, against
an expected gross edge of a few percent per leg at best. At $2,000 per name and a $1M
average-daily-dollar-volume floor, each order is at most 0.2% of a day's volume, so impact
should be small; capacity is in the low hundreds of thousands of dollars before that stops
being true.

**Shorting.** The short leg is where the paper profit is hardest to collect. Small caps with
bad earnings are often hard or impossible to borrow, borrow fees can exceed the drift, and
Alpaca only lets us short stocks on its easy-to-borrow list. The strategy defaults to
long-short (`short_q = 0.2`) so the backtest shows both legs, but the version we expect to
trade is long-only (`long_only = true`), judged by the `long - benchmark (net)` line and, if we
want less market exposure, hedged with an index ETF short instead of single names. Any
long-short result must be rerun with `--borrow-bps` set to a realistic fee and with the short
book limited to names we could have borrowed. We do not have historical borrow data, so the
short leg of the backtest is optimistic.

**What would kill it.**

- Quantiles not monotonic, or top minus bottom not positive at 60 days.
- Calendar-time `long - benchmark (net)` with a Newey-West t under 2 from 2010 onward.
- An edge that exists only before roughly 2010 in the yearly table.
- A profit that depends on the short leg.
- A profit that disappears with `--entry-lag 1`. The daily-bar strategy decides at the close
  and trades the next open, one session later than the event study's ideal entry, so the lagged
  number is the one the engine can actually earn.

**Trials so far.** 0. Planned and fixed in advance: SUE quintiles, horizons 1/5/20/60, hold 60.

**Data.** Signals: kind `sue` from the EDGAR pipeline, stamped with the 8-K acceptance time plus
latency. Prices: `engine/data/research/prices` (Yahoo, adjusted daily). Universe: the
point-in-time liquidity universe file.

Known problems to keep in mind when reading results:

- **Survivorship.** If the price directory only holds stocks that are listed today, failures
  and acquisitions are missing. This flatters the long side and removes the best shorts.
- **Adjusted prices.** The $5 price floor is applied to adjusted prices, which differ from the
  price that traded at the time for any stock that later split or paid large dividends.
- **Timestamps.** Everything depends on the availability time being right. Spot-check filings
  against the tape: an after-close filing stamped as pre-market gives the strategy a free day.
- **Benchmark.** With `ew`, the event stocks are part of the benchmark, which pulls abnormal
  returns slightly toward zero.

**Strategy.** `strategies/pead.py` (`strategies.pead:PEAD`), cross-sectional. Example config:

```toml
[strategy.pead]
path = "strategies.pead:PEAD"
owner = "TODO"
stage = "backtest"
params = { kind = "sue", long_q = 0.8, long_only = true, hold_days = 60, dollars_per_name = 2000, min_price = 5, min_dollar_volume = 1e6, max_names = 40 }
limits = { max_position = 400, max_order_qty = 400, max_gross = 80000, daily_loss_limit = 2000 }
```

The limits must fit the parameters: `max_gross` at least `max_names x dollars_per_name`, and
`max_position` at least `dollars_per_name / min_price` shares.

### Results

TODO: fill in from real data. Paste the command and the output for each rung.

1. Event study (`mtc event-study --kind sue ...`): TODO
2. Calendar-time portfolio net of costs, including `--entry-lag 1` and the yearly table: TODO
3. Engine backtest with realistic execution: TODO
4. Sweep / walk-forward (trials, deflated Sharpe, PBO): TODO
5. Paper: TODO
6. Live: TODO

**Decision.** TODO

### References

- Ball, R. and Brown, P. (1968). An empirical evaluation of accounting income numbers. *Journal of Accounting Research* 6.
- Bernard, V. and Thomas, J. (1989). Post-earnings-announcement drift: delayed price response or risk premium? *Journal of Accounting Research* 27 (Supplement).
- Bernard, V. and Thomas, J. (1990). Evidence that stock prices do not fully reflect the implications of current earnings for future earnings. *Journal of Accounting and Economics* 13.
- Chordia, T., Goyal, A., Sadka, G., Sadka, R. and Shivakumar, L. (2009). Liquidity and the post-earnings-announcement drift. *Financial Analysts Journal* 65.
- Chordia, T., Subrahmanyam, A. and Tong, Q. (2014). Have capital market anomalies attenuated in the recent era of high liquidity and trading activity? *Journal of Accounting and Economics* 58.
- DellaVigna, S. and Pollet, J. (2009). Investor inattention and Friday earnings announcements. *Journal of Finance* 64.
- Hirshleifer, D., Lim, S. and Teoh, S. H. (2009). Driven to distraction: extraneous events and underreaction to earnings news. *Journal of Finance* 64.
- Martineau, C. (2022). Rest in peace post-earnings announcement drift. *Critical Finance Review* 11.
- McLean, R. D. and Pontiff, J. (2016). Does academic research destroy stock return predictability? *Journal of Finance* 71.
- Newey, W. and West, K. (1987). A simple, positive semi-definite, heteroskedasticity and autocorrelation consistent covariance matrix. *Econometrica* 55.

Page and volume details were written from memory. Check them against the papers before
quoting them outside the firm.
