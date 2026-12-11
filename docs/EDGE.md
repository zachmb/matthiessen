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

## PEAD in small and mid caps        owner: TODO     status: testing (best candidate so far)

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

Run on 2026-12-11. Data: Yahoo daily prices for 5,627 current US listings (2012 to 2026), SUE
from EDGAR for 3,641 companies (146,733 announcements, 2010 to 2026). Universe: price >= $5 and
20-day median dollar volume >= $1M, decided with data through the day before ("liquid", about
2,000 names), or dollar-volume ranks 500 to 3,000 ("small"). Costs: Corwin-Schultz half-spread
(`cs-neg`, floored at 2 bps) plus 5 bps impact per side. Benchmark: equal-weight universe.

**Caveat that applies to everything here: survivorship.** The ticker list is today's
listings, so companies that died are missing. That flatters long books in absolute terms; the
equal-weight benchmark has the same bias, so excess returns are less affected, but not immune.

1. Event study, `mtc event-study --kind sue --universe universe-liquid-w.csv.gz --benchmark ew`:
   96,916 events measured. Mean abnormal return, top minus bottom quintile: +0.36% day 1,
   +0.58% day 5, +0.80% day 20, +1.45% day 60. The drift is monotone across quintiles.
2. Calendar-time portfolio, hold 60 days, quintiles:

   | entry | long minus benchmark, net | long-short, net |
   |---|---|---|
   | first open after the news | +3.0%/yr, Sharpe 0.71, NW t 2.6 | +2.9%/yr, Sharpe 0.37, t 1.6 |
   | one session later (`--entry-lag 1`) | +1.8%/yr, Sharpe 0.44, t 1.7 | +0.3%/yr |

   Entering at the next open is worth about 1.2%/yr. The engine now does this with the
   `pre_open` hook (strategies/pead.py, `enter_at_open = true`).
   Shorting adds little after costs: use the long-only book against a hedge.
   By year the excess return is noisy: negative in 2012, 2016, 2019, 2020, 2023 and 2025.
3. Robustness grid (8 trials): quintile vs decile, hold 20 vs 60, liquid vs small. Long minus
   benchmark net is positive in all 8 (Sharpe 0.17 to 0.71); hold 60 is clearly steadier than
   hold 20. The pre-specified cell (quintile, 60 days, liquid) is also the best one.
4. Things tried that failed: the earnings announcement return (EAR, the stock's own reaction)
   has no drift after the reaction day in this sample (long-short gross +0.3%/yr); averaging EAR
   and SUE ranks is worse than SUE alone. Logged as dead.
5. Multiple testing: about 14 PEAD variants so far. PSR 99.6%; deflated Sharpe 86% at 14 trials
   (78% at 30). Below the 95% promotion bar. First half of the sample Sharpe 0.85, second 0.65.
6. Revenue surprises (EDGAR revenue, same announcement times): `surge` long minus benchmark net
   +2.6%/yr (Sharpe 0.39), `rev_growth_surprise` +2.4%/yr (Sharpe 0.53). Averaging SUE and
   revenue ranks (`sue_surge`): +3.9%/yr but Sharpe 0.70, the same as SUE alone. Revenue
   carries information but doesn't improve the risk-adjusted result. Trials so far: about 20.
7. Engine backtest, realistic execution (SimBroker: 10 bps half spread, square-root impact,
   10% participation cap, no commission), long-only, liquid universe, 2014 to 2026, $80k of
   position capacity, entries at the open:

   | book | return on capacity | beta to IWM | alpha vs IWM | IWM-hedged Sharpe | alpha vs SPY |
   |---|---|---|---|---|---|
   | 40 names x $2,000 | 10.4%/yr | 0.79 | +2.4%/yr (t 1.1) | | -2.1%/yr |
   | 150 names x $533 | 13.3%/yr | 0.79 | +5.2%/yr (t 2.9) | 0.82 | +0.6%/yr |

   Entering at the close instead of the open (40 names) costs about 1%/yr, matching the event
   study. Diversification is what makes this work: with 40 names the stock-specific noise
   swamps a 3 to 5%/yr edge. At this firm's size, fractional shares on Alpaca make 150+ small
   positions practical. Alpha vs IWM is flattered by survivorship (IWM's history includes the
   companies that later died; our universe doesn't); the survivor-matched equal-weight
   benchmark in the event study gives about +3%/yr, Sharpe 0.7. Against SPY the long book has
   no alpha: 2014 to 2026 large caps beat small caps by more than the edge.
8. The book as configured (`engine/config/pead.toml`): 150 x $533 long, short IWM at 0.8 x the
   long book (re-sized when 10% off), real limits ($3,000 strategy / $6,000 firm daily loss),
   realistic execution, 2014 to 2026:

   | | result |
   |---|---|
   | return | 5.3%/yr on $80k of long capacity, vol 6.3%, Sharpe 0.85, max drawdown 12.4% |
   | risk | 0 rejected orders, 3 halted days, kill switch never fired; correlation 0.23 to IWM, 0.40 to SPY |
   | luck-adjusted | deflated Sharpe 0.96 at 20 trials, 0.95 at 30, 0.94 at 50 |
   | by period | 2014-19 Sharpe 1.35 (6.1%/yr); 2020-22 0.96 (8.2%/yr); 2023-26 0.31 (2.0%/yr) |

   An earlier run with the firm limit ($2,000) below the strategy limit tripped the firm kill
   switch on 2020-03-09 and froze the book; `config.load` now warns about that setting.
   A rolling SPY+IWM beta overlay (betas from the trailing year only) cut volatility to 5.6%
   but return to 2.4%/yr (Sharpe 0.43): rejected, the single IWM hedge stays.
9. Timing check: the backtest reads EPS from XBRL (in the 10-Q) but stamps it at the 8-K press
   release, which is right only if live trading reads the press release itself. Re-stamped at
   the 10-Q/10-K acceptance time instead (`sue_10q`, 123k events), long minus benchmark net is
   +2.2%/yr, Sharpe 0.51, t 2.1, against +3.0%/yr, Sharpe 0.71 at the press release. Most of
   the drift survives the wait, but about a third of the edge is in the days between release and
   10-Q, so live trading extracts EPS from the 8-K exhibit (`mtc edgar-live`). On 300 historical releases
   (held-out half) it answers 87% of directly reported quarters and is right on 97% of answers;
   derived Q4s are rougher. Unanswered releases simply aren't traded.
10. Same SUE study on the small-cap universe (pre-specified robustness check, no tuning): long
   minus benchmark net +3.0%/yr, Sharpe 0.63, t 2.2 (liquid: +3.0%/yr, 0.71). The drift holds
   across both universes; it is not bigger in smaller stocks once their wider spreads are paid.
11. Paper, live: not yet.

**Decision (2026-12-11, updated).** Ready for an Alpaca paper run of `config/pead.toml`; not for
real money. Full-sample evidence now clears the deflated-Sharpe bar narrowly, but the last four
years are weak (Sharpe 0.31) and survivorship still flatters the backtest, so the paper run is
the real test. Earlier note:
The edge is real but modest (about 3 to 5%/yr over small caps, hedged Sharpe 0.7 to 0.8) and
the luck-adjusted evidence (deflated Sharpe about 0.85 at 20 trials) is still short of the
95% bar. The tradeable form is: long-only, 150+ equal small positions, entries at the open
after the announcement, 60-day holds, hedged with a short IWM position sized to beta (~0.8).
Next: data with delisted companies to remove survivorship (a paid source such as CRSP via
WRDS through the university, or Sharadar), then an Alpaca paper run of exactly this book.

### Price-factor screen (same data, `mtc factor-test`)

Ten textbook price factors, rebalanced every 5 or 21 days, quintile long-short, net of the same
costs. None is significant after costs. Best: 12-1 momentum, net Sharpe 0.33 (t 1.2). Weekly
reversal earns +9.4%/yr gross (t 2.3) but turnover costs more than that; fading intraday moves
earns about +10%/yr gross with the same problem. The turnover buffer (`--buffer`) is the next
thing to try on those two. Tried: with a buffer of 1 or 2 quintiles turnover falls from 155%
to 85% per rebalance but net returns only reach zero. Short-term reversal is dead at our costs. High-volatility stocks beat low-volatility ones here, the reverse of
the usual finding, which is most likely survivorship (dead volatile companies are missing).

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

## Insider trading signals (SEC bulk Form 4 data)   status: dead for now

662,349 point-in-time signals from the SEC insider data sets, 2013Q1 to 2026Q3 (availability =
filing date 22:00 ET; the bulk data has no acceptance time). Liquid universe, net of costs:

| signal | long minus benchmark | long-short |
|---|---|---|
| cluster buys (>= 3 officers/directors in 30 days) | -0.4%/yr, t -0.1 | +0.7%/yr, t 0.1 |
| officer/director purchase dollars | +2.3%/yr, Sharpe 0.36, t 1.5 | -1.0%/yr |
| 90-day net buying ratio | +2.5%/yr, Sharpe 0.54, t 2.6 | (short book empty: most values are -1) |

Cluster buys, the textbook version, show nothing here. The most frequent clusters are small banks
and utilities whose directors buy on routine plans, and the dead companies are missing. The net
ratio's top bucket is mostly "insiders didn't sell", a weak and crowded signal. Not pursued.
Possible revival: filter out routine (same month every year) buyers, as in Cohen, Malloy and
Pomorski (2012), and test only opportunistic purchases.

## How big is the survivorship gap?   (2026-12-11)

Count of companies filing a 10-Q in Q2 of each year (SEC full index) against the companies in
our price set (today's listings):

| year | 10-Q filers | in our data | not in our data |
|---|---|---|---|
| 2014 | 6,879 | 2,091 | 70% |
| 2017 | 6,059 | 2,398 | 60% |
| 2020 | 5,345 | 2,729 | 49% |
| 2023 | 6,030 | 3,384 | 44% |

Many filers were never exchange-listed (shells, OTC, debt-only issuers), so the 2023 row (44%,
mostly those) is the baseline. The difference, about 26 points in 2014, is companies that
existed then and are gone now: roughly 1,800 firms, comparable to the 2,091 we have. The early
backtest years see only about half the market that was really there.

What that does to the numbers, as an estimate rather than a measurement:
- The missing firms left by merger (usually at a premium) or by failure (delisting returns
  around -30% to -55% in Shumway 1997 and Shumway & Warther 1999). Failures run at roughly 2% of
  small caps a year, which costs a long-only small-cap book about 0.6 to 1.1%/yr we never see.
- Long minus our equal-weight benchmark is mostly protected, because the benchmark is drawn from
  the same survivors. Good-news stocks probably fail less than average, so the true spread could
  even be a little larger.
- The IWM-hedged book is not protected: IWM's history includes the failures. Take 0.6 to
  1.1%/yr off its 5.3%/yr; Sharpe would be roughly 0.7 instead of 0.85, and the deflated Sharpe
  would fall below the bar again.

This can't be settled with free data. The fix is point-in-time prices with delisting returns
(CRSP through WRDS, which UIUC licenses, or Sharadar's SEP/SF1 bundle). Until then the paper
run is the honest test, because it trades whatever exists today.

## 8-K event types   status: short-side only, not used

8-K item numbers from the cached EDGAR filing lists, 2013 to 2026, liquid universe. Mean
abnormal return against the equal-weight benchmark, from the next open (events are pooled;
shareholder-vote 8-Ks are the control):

| 8-K item | events | 1 day | 5 days | 20 days | 60 days |
|---|---|---|---|---|---|
| 1.01 material agreement | 32,676 | -0.08% | -0.18% | -0.44% | -0.88% |
| 1.02 agreement terminated | 3,113 | -0.03% | -0.31% | -0.19% | -0.52% |
| 2.01 acquisition completed | 3,694 | -0.09% | -0.15% | -0.51% | -1.80% |
| 2.05 restructuring | 1,009 | -0.06% | -0.13% | +0.50% | +1.59% |
| 2.06 impairment | 147 | +0.30% | +1.10% | +2.59% | +4.27% |
| 3.01 delisting notice | 545 | -0.13% | +0.39% | -0.41% | -1.72% |
| 4.01 auditor change | 894 | -0.19% | +0.32% | -0.92% | -3.76% |
| 4.02 restatement | 94 | -0.86% | -2.47% | -0.44% | -5.73% |
| 5.02 officer/director change | 49,209 | -0.14% | -0.18% | -0.29% | -0.29% |
| 5.07 shareholder vote (control) | 22,262 | -0.01% | +0.02% | +0.16% | +0.29% |

The drifts point the way the literature says (acquirers, auditor changes and restatements lag),
but they are short-side signals and the firm is long-only. The survivor-only data makes the
negative ones look milder than they were. As a filter for the PEAD book (skip buys within 90
days of a 2.01, 4.01 or 4.02 8-K) it would touch 4.4% of trades and add about 0.3%/yr at most:
not worth a new trial now. Restatement and impairment samples are too small to trust.
