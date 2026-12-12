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

## PCA residual reversion (Avellaneda-Lee s-score)        owner: TODO     status: dead (pre-registered, run once 2026-12-11)

Pre-registered 2026-12-11, before any run on real data. Code: `engine/mtc/research/statarb.py`
(debugged on synthetic panels only, `tests/test_statarb.py`); mathematics in
`engine/mtc/research/quantmath.py`, documented in [MATH.md](MATH.md).

**Claim.** In the liquid US universe, a stock whose 60-day cumulative residual return (after
removing the statistically significant PCA factors) sits more than 1.25 equilibrium standard
deviations from its mean reverts, and a dollar- and factor-neutral book of such stocks earns a
positive return after spread, impact and borrow, 2014 to 2026.

**Why it should work.** Liquidity provision: a stock pushed away from its peers by a large
order with no news comes back, and whoever takes the other side is paid for carrying inventory
(Avellaneda and Lee 2010; Nagel 2012, "Evaporating liquidity").

**Who is on the other side.** Investors who need to trade now. The competition is every
market maker and stat-arb desk, with better data and lower costs than ours.

**Expected size.** Avellaneda and Lee report, for 15 PCA factors after 5 bps per side, a Sharpe
ratio of 1.44 over 1997 to 2007 but only 0.9 over 2003 to 2007, falling through the sample. Our
own factor screen above found weekly reversal at +9.4%/yr gross and negative after costs. Prior:
gross Sharpe positive, net Sharpe near zero. A net Sharpe above 1 would more likely be a bug.

**What would kill it.** Net long-short Sharpe under 0.5 or Newey-West t under 2: dead as a
strategy. For the firm (long-only in practice): the long leg net of costs minus the
equal-weight universe with t under 2 is dead regardless of the long-short number.

**Trials.** 1 (this specification). At most one further variant, labelled post-hoc.

**Specification (fixed).**

- Data: `data/research/prices` panel (adjusted daily bars). Universe:
  `universe-liquid-w.csv.gz`, membership on day t = the latest file date at or before t (decided
  with data through the day before), ETFs excluded. A stock is in the day-t estimation set if it
  is a member on t and has 253 consecutive closes ending t (252 returns, non-zero variance).
- Returns: daily close-to-close simple returns. No winsorising.
- Factors, re-estimated **every day** (the eigenproblem is solved on the 252 x 252 Gram matrix,
  so daily is cheap): correlation matrix of the estimation set over the last 252 returns.
  Marchenko-Pastur denoising: keep the k eigenvalues above
  lambda+ = sigma^2 (1 + sqrt(N/T))^2 with sigma^2 fitted from the bulk (`quantmath.mp_fit`),
  k capped at 15 and at least 1; the rest is treated as noise. Eigenportfolio j holds
  v_i^(j) / sigma_i dollars of stock i.
- Residuals: each stock's last 60 returns regressed on the k eigenportfolio returns of the same
  60 days, with an intercept. X = cumulative sum of the 60 residuals.
- OU fit: X_{n+1} = a + b X_n + zeta; kappa = -ln(b) x 252, m = a/(1-b),
  sigma_eq = sqrt(Var(zeta)/(1-b^2)). As in the paper's appendix, m is centred by subtracting
  the cross-sectional mean of m over the stocks with a valid fit (0 < b < 1) that day, and
  s = (X_60 - m) / sigma_eq (X_60 is 0 by construction).
- Speed filter for opening: kappa > 252/30 = 8.4 per year, the paper's rule (mean-reversion
  time 1/kappa under 30 trading days, i.e. half-life under 20.8 days; stricter than "half-life
  under 30 days").
- Rules, evaluated at the close of day t: flat and s < -1.25 and fast: open long. Long and
  s > -0.5: close. Flat and s > +1.25 and fast: open short. Short and s < +0.75: close. A
  position is also closed when the stock leaves the estimation set or its fit is invalid
  (b outside (0,1)). A close and an open on the same day are both allowed.
- Book: raw vector u = +1 for longs, -1 for shorts, 0 otherwise over the estimation set. The
  traded weights are w = u minus its least-squares projection on [1, B], where B holds the
  stocks' 60-day betas to the k factors, so that sum(w) = 0 (dollar-neutral) and B'w = 0
  (beta-neutral to every factor); then scaled to sum|w| = 2 ($1 long, $1 short). The hedge is
  therefore spread across the whole estimation set, and its trading is charged like any other
  trade. No open positions: flat.
- Execution: decisions at the close of t, traded at the OPEN of t+1, held to the open of t+2
  (return O[t+2]/O[t+1] - 1; a stock with no open on t+1 is not traded; one with no open on
  t+2 is marked at its t+1 close).
- Costs: per stock, the Corwin-Schultz `cs-neg` half spread from `factors.half_spread_bps`
  (lagged a day, clipped to 2..300 bps, 100 bps when missing) plus 5 bps impact, charged on
  |new weight - drifted old weight| for every stock; plus 1%/yr borrow on the short notional.
- Period: 2014-01-02 to the end of the data. Annual return = mean daily return x 252, on $1
  per side. Newey-West lags = floor(T^(1/4)). Turnover = mean daily sum|trade|/2, annualised
  (1.0 = one side of the book replaced once a year).
- Report: gross and net annual return, volatility, Sharpe, NW t, turnover, by-year table; and
  the long leg alone: the stocks with an open long, equal weight, unhedged, net of the same
  costs, in absolute terms and minus the equal-weight return of the estimation set
  (open to open).

### Results (run once on 2026-12-11, exactly as registered)

`cd engine && python3 -m mtc.research.statarb` (about a minute). Output verbatim:

PCA residual reversion: 2014-01-02 to 2026-12-09, 3254 days. Estimation set 2277 stocks, k = 15.0 factors on average (noise variance 0.44), 424 longs and 380 shorts open on average, 0 flat days.
Long-short turnover 68x a year per side (trading cost 16.7%/yr, borrow 1.0%/yr); long-leg turnover 28x. Newey-West lags 7.

| series | annual return | vol | Sharpe | NW t | max drawdown |
|---|---|---|---|---|---|
| long-short, gross | +5.8% | 4.5% | 1.29 | 4.0 | 6.1% |
| long-short, net | -11.9% | 4.5% | -2.65 | -8.4 | 78.9% |
| long leg alone, gross | +14.6% | 20.8% | 0.70 | 2.5 | 44.5% |
| long leg alone, net | +7.7% | 20.8% | 0.37 | 1.3 | 45.0% |
| equal-weight estimation set | +11.6% | 19.9% | 0.58 | 2.1 | 43.1% |
| long leg net minus equal weight | -3.9% | 3.3% | -1.16 | -3.9 | 39.9% |

| year | L/S gross | L/S net | net Sharpe | long leg net | equal weight | long net minus EW | longs | shorts | k |
|---|---|---|---|---|---|---|---|---|---|
| 2014 | +1.9% | -16.0% | -5.65 | +3.8% | +9.4% | -5.6% | 314 | 275 | 15.0 |
| 2015 | +2.7% | -16.3% | -4.77 | -11.0% | -4.6% | -6.5% | 329 | 289 | 15.0 |
| 2016 | +8.0% | -9.5% | -2.82 | +18.6% | +21.9% | -3.3% | 333 | 298 | 15.0 |
| 2017 | +4.1% | -13.7% | -4.91 | +14.8% | +19.4% | -4.6% | 382 | 323 | 15.0 |
| 2018 | +7.2% | -11.6% | -3.47 | -12.7% | -10.1% | -2.6% | 374 | 336 | 15.0 |
| 2019 | +4.9% | -11.2% | -3.85 | +26.6% | +27.2% | -0.6% | 401 | 343 | 15.0 |
| 2020 | +22.0% | +4.8% | 0.60 | +32.9% | +27.4% | +5.5% | 434 | 335 | 15.0 |
| 2021 | +7.7% | -12.3% | -2.47 | +18.8% | +21.0% | -2.2% | 412 | 526 | 15.0 |
| 2022 | +3.8% | -12.7% | -2.62 | -22.1% | -15.7% | -6.4% | 485 | 390 | 15.0 |
| 2023 | +7.6% | -8.1% | -1.99 | +14.6% | +16.7% | -2.1% | 466 | 410 | 15.0 |
| 2024 | -2.7% | -18.0% | -4.34 | +5.8% | +14.2% | -8.4% | 503 | 443 | 15.0 |
| 2025 | +9.1% | -9.1% | -1.74 | +10.9% | +14.9% | -3.9% | 527 | 481 | 15.0 |
| 2026 | -1.7% | -21.6% | -3.86 | -1.5% | +8.6% | -10.1% | 559 | 504 | 15.0 |

**Verdict: dead, on both kill conditions.**

- The effect exists before costs: long-short gross +5.8%/yr at 4.5% volatility, Sharpe 1.29,
  NW t 4.0, positive in 11 of 13 years. That is in line with the tail end of the paper's
  sample (Sharpe 0.9 for 2003 to 2007), so the implementation is doing what the paper does.
- It does not survive costs: the book turns over 68 times a year per side and pays 16.7%/yr
  in spread and impact plus 1.0%/yr borrow, for a net -11.9%/yr (Sharpe -2.65). The gross edge
  is about 4 bps per dollar traded; our cheapest possible trade is 7 bps (2 bps spread floor +
  5 bps impact) and the average here is about 12 bps. No cost assumption we could defend
  closes that gap.
- Long leg alone (what the firm could trade): +14.6%/yr gross against +11.6%/yr for the
  equal-weight universe, so the long signals do pick stocks that bounce (+3.0%/yr gross), but
  after costs the leg earns +7.7%/yr, 3.9%/yr BELOW simply holding the universe (t -3.9).
  Negative in 12 of 13 years.
- The Marchenko-Pastur count hit the cap of 15 on every single day. With N about 2,300 and
  T = 252 the fitted edge is far below the top of the real bulk (idiosyncratic variance shares
  differ across stocks and returns are fat-tailed, which the Marchenko-Pastur law does not
  allow for), so on this universe the edge is not a usable factor count and the cap did the
  work. See MATH.md, section 2.
- 2020 is the only positive net year (+4.8%): reversion pays when liquidity is scarce, which
  is the mechanism, and also when our cost estimate is least reliable.

### Post-hoc variant (one, as allowed; NOT pre-registered; trial 2)

Chosen after seeing the result above, to ask whether trading less often rescues it: the same
rules, but signals are recomputed and the book traded only every 5th day
(`python3 -m mtc.research.statarb --every 5`). Output verbatim:

POST-HOC variant: signals and trades every 5 days: 2014-01-02 to 2026-12-09, 3254 days. Estimation set 2276 stocks, k = 15.0 factors on average (noise variance 0.44), 387 longs and 348 shorts open on average, 0 flat days.
Long-short turnover 39x a year per side (trading cost 9.4%/yr, borrow 1.0%/yr); long-leg turnover 18x. Newey-West lags 7.

| series | annual return | vol | Sharpe | NW t | max drawdown |
|---|---|---|---|---|---|
| long-short, gross | +4.0% | 4.4% | 0.90 | 2.9 | 7.4% |
| long-short, net | -6.4% | 4.6% | -1.39 | -4.6 | 56.8% |
| long leg alone, gross | +13.0% | 20.4% | 0.64 | 2.3 | 43.3% |
| long leg alone, net | +8.6% | 20.4% | 0.42 | 1.5 | 43.6% |
| equal-weight estimation set | +11.6% | 19.9% | 0.58 | 2.1 | 43.1% |
| long leg net minus equal weight | -3.1% | 3.9% | -0.78 | -3.1 | 33.5% |

| year | L/S gross | L/S net | net Sharpe | long leg net | equal weight | long net minus EW | longs | shorts | k |
|---|---|---|---|---|---|---|---|---|---|
| 2014 | +2.3% | -8.3% | -2.67 | +5.0% | +9.4% | -4.4% | 279 | 250 | 15.0 |
| 2015 | -0.1% | -11.1% | -3.29 | -9.9% | -4.6% | -5.3% | 300 | 263 | 15.0 |
| 2016 | +5.0% | -5.3% | -1.55 | +21.7% | +22.0% | -0.3% | 300 | 271 | 15.0 |
| 2017 | -0.0% | -10.2% | -3.41 | +15.0% | +19.5% | -4.5% | 344 | 303 | 15.0 |
| 2018 | +4.5% | -6.5% | -1.72 | -12.0% | -10.0% | -2.0% | 335 | 306 | 15.0 |
| 2019 | +1.2% | -8.2% | -2.57 | +26.8% | +27.5% | -0.7% | 358 | 320 | 15.0 |
| 2020 | +16.0% | +5.9% | 0.76 | +32.1% | +27.6% | +4.5% | 383 | 308 | 15.0 |
| 2021 | +8.1% | -3.5% | -0.63 | +11.6% | +21.0% | -9.4% | 417 | 475 | 15.0 |
| 2022 | +7.2% | -2.7% | -0.56 | -16.1% | -15.8% | -0.3% | 443 | 352 | 15.0 |
| 2023 | +7.1% | -2.1% | -0.54 | +14.6% | +16.9% | -2.3% | 419 | 375 | 15.0 |
| 2024 | -0.5% | -9.4% | -2.17 | +9.1% | +14.2% | -5.1% | 460 | 401 | 15.0 |
| 2025 | +4.0% | -6.9% | -1.37 | +12.7% | +15.1% | -2.4% | 476 | 450 | 15.0 |
| 2026 | -3.4% | -15.0% | -2.62 | +0.3% | +8.5% | -8.1% | 526 | 455 | 15.0 |

Turnover falls to 39x and costs to 9.4%/yr, but the gross return falls too (+4.0%/yr, Sharpe
0.90) and net is still -6.4%/yr (Sharpe -1.39); the long leg is 3.1%/yr below equal weight.
Slower trading does not rescue it. No further variants.

**Decision (2026-12-11).** Dead at our costs, like the weekly-reversal factor in the price
screen, and for the same reason. Not to be retried on daily bars with this cost model. What
would be a different hypothesis, not a retry: intraday entry with passive (limit-order)
execution that earns rather than pays the spread, which needs quote data we do not have.
Trials: 2.

## Factor-hedging the PEAD book        owner: TODO     status: tested, IWM hedge kept (pre-registered, run once 2026-12-11)

Pre-registered 2026-12-11, before any run. Code: `engine/mtc/research/hedging.py`.

**Claim.** Hedging the long-only PEAD book with something richer than a rolling IWM beta
(statistical factors, a shrunk minimum-variance ETF overlay, or a Kalman beta) gives a higher
net Sharpe ratio and a smaller drawdown than the IWM beta hedge, out of sample, after the
hedge's own trading costs.

**Why it might.** The PEAD book is not a scaled copy of IWM: it tilts to sectors and styles
that happened to report good earnings. A hedge that follows those tilts removes variance the
IWM hedge leaves in. **Why it might not.** Betas estimated on 252 days are noisy, more hedge
instruments mean more estimation error and more trading, and an earlier SPY+IWM rolling
overlay (item 8 of the PEAD entry) already cut return more than risk.

**Decision rule.** The single IWM beta hedge stays unless a candidate beats it by at least
0.15 of net Sharpe with a max drawdown no worse, and has a deflated Sharpe of at least 0.95
at 27 trials. Anything less is "does not help".

**Trials.** These five variants are counted as 5 trials on top of the 22 PEAD-family trials
above: deflated Sharpe at N = 27 for every variant.

**Specification (fixed).**

- The book, rebuilt in numpy as a calendar-time portfolio: signals kind `sue`, model `edgar`;
  entry at the first open at or after the availability time (after 09:30 means the next
  session; skipped if the stock's next bar is more than 10 calendar days away); the stock must
  be in `universe-liquid-w.csv.gz` on the entry day; quintiles from the trailing 365 days of
  earlier eligible events (`events.assign_quantiles`, minimum 30); long the top quintile; hold
  60 trading days (entry day counts as day 1, exit at the close of day 60; overlapping events
  in one stock extend the holding); equal weight across the names held each day. Daily return
  = mean over held names of close/previous close - 1 (close/open - 1 on the entry day). Costs:
  clipped `cs-neg` half spread (2..300 bps, 100 if missing) + 5 bps impact, charged on the
  entry day and on the exit day, each divided by the number of names held (as in `events.py`).
  This net series is r_p.
- Evaluation window: 2014-01-02 to the end of the data. Every hedge ratio for day t uses
  returns through day t-1 only (trailing 252 trading days unless stated) and is applied to the
  close-to-close return of day t. Hedge trading costs: |change in hedge weight| x (the
  instrument's clipped `cs-neg` half spread + 5 bps), plus 1%/yr borrow on the hedge's short
  notional. All figures are per $1 of PEAD book.
  1. **Unhedged**: r_p.
  2. **IWM beta**: beta = OLS slope (with intercept) of r_p on IWM, trailing 252 days;
     r = r_p - beta x r_IWM. Re-estimated daily.
  3. **PCA factors**: on the estimation set of Test A (universe members with 252 complete
     returns), the k Marchenko-Pastur-significant eigenportfolios (cap 15, minimum 1) of the
     trailing 252-day correlation matrix; r_p regressed (with intercept) on the k eigenportfolio
     returns over the same 252 days; hedge = short sum_j beta_j x eigenportfolio j, a portfolio
     of single stocks. Re-estimated **every 5 trading days** and held in between (it trades
     about 2,000 stocks; the daily version would mostly measure cost). Costs on every stock's
     weight change at each re-estimation; borrow on the short side of the hedge portfolio.
  4. **Ledoit-Wolf minimum-variance overlay**: instruments SPY, IWM and the SPDR sector ETFs
     XLB XLC XLE XLF XLI XLK XLP XLRE XLU XLV XLY. (The sector ETFs were not in the price set;
     all 11 were downloaded from Yahoo on 2026-12-11 into `data/research/prices-etf`. An ETF is
     used on day t only if it has all 252 trailing returns, so XLRE joins about a year after
     its October 2015 listing and XLC a year after June 2018.) Covariance of [r_p, ETFs] over the trailing
     252 days by `quantmath.ledoit_wolf` (constant-correlation target, analytic intensity);
     hedge weights h = -Sigma_EE^-1 Sigma_Ep; r = r_p + h'r_ETF. Re-estimated daily.
  5. **Kalman beta, IWM**: beta_t a random walk, r_p,t = beta_t r_IWM,t + noise
     (`quantmath.kalman_beta`). Fixed in advance, not tuned: q = 0.2^2/252 (beta wanders
     about 0.2 a year); r = residual variance of the OLS fit on the 252 days before
     2014-01-02; initial beta and its variance from that same fit. The hedge on day t uses
     the predicted beta (data through t-1).
- Report for each: annualised return (mean x 252), volatility, Sharpe, max drawdown, PSR
  against zero, deflated Sharpe at 27 trials (`stats.psr`, `stats.deflated_sharpe`), and the
  hedge's cost drag and average gross notional.
- Caveats known in advance: survivorship (the hedged variants short instruments whose history
  includes dead companies while the book does not; see "How big is the survivorship gap?"),
  the unhedged Sharpe is mostly market beta and is shown for scale only, and this
  calendar-time book (every top-quintile name) is not the capped 150-name engine book.

### Results (run once on 2026-12-11, exactly as registered)

`cd engine && python3 -m mtc.research.hedging`. The book: 146,733 SUE events, 96,946 eligible
(in the liquid universe with a price), 19,589 in the top quintile, 17,856 positions after
merging overlaps; 329 names held on average (105 to 822); gross +15.6%/yr, entry and exit
costs 1.05%/yr. All 13 hedge instruments were available (XLRE entered the overlay on
2016-10-10, XLC on 2019-06-21). Output verbatim:

2014-01-02 to 2026-12-10, 3255 days; deflated Sharpe at 27 trials; per $1 of PEAD book.

| variant | annual return | vol | Sharpe | max drawdown | PSR | deflated Sharpe | NW t (60) | hedge cost/yr | hedge gross | corr to IWM |
|---|---|---|---|---|---|---|---|---|---|---|
| unhedged | +14.6% | 20.5% | 0.71 | 43.4% | 0.994 | 0.695 | 3.1 | 0.00% | 0.00 | +0.97 |
| IWM beta | +3.9% | 5.1% | 0.76 | 14.7% | 0.996 | 0.749 | 2.7 | 0.90% | 0.88 | +0.00 |
| PCA factors | -0.5% | 3.3% | -0.15 | 14.8% | 0.293 | 0.005 | -0.6 | 1.68% | 1.09 | -0.01 |
| Ledoit-Wolf min-variance ETFs | +1.4% | 5.2% | 0.28 | 18.1% | 0.837 | 0.152 | 1.2 | 1.39% | 1.11 | +0.21 |
| Kalman beta IWM | +4.6% | 4.6% | 1.00 | 11.9% | 1.000 | 0.931 | 4.0 | 1.05% | 0.86 | +0.02 |

| year | unhedged | IWM beta | PCA factors | Ledoit-Wolf min-variance ETFs | Kalman beta IWM |
|---|---|---|---|---|---|
| 2014 | +13.7% | +7.4% | +0.5% | +3.3% | +6.7% |
| 2015 | +6.8% | +8.8% | +3.6% | +6.3% | +8.7% |
| 2016 | +20.8% | +1.2% | +2.2% | +3.5% | +2.9% |
| 2017 | +22.1% | +9.5% | +0.4% | +1.8% | +8.4% |
| 2018 | -5.5% | +3.0% | -0.7% | +1.4% | +2.0% |
| 2019 | +26.3% | +3.7% | -2.6% | +0.7% | +3.5% |
| 2020 | +23.5% | -10.3% | -9.5% | -4.7% | -2.9% |
| 2021 | +31.8% | +15.5% | +3.9% | +9.5% | +17.2% |
| 2022 | -8.3% | +6.8% | +4.9% | +7.1% | +6.5% |
| 2023 | +19.5% | +2.7% | -3.3% | -3.7% | +3.3% |
| 2024 | +18.3% | +7.8% | +1.8% | +1.0% | +6.9% |
| 2025 | +11.1% | -4.5% | -5.0% | -6.2% | -3.1% |
| 2026 | +8.7% | -1.6% | -2.5% | -1.6% | -0.4% |

Hedge details: rolling IWM beta averaged 0.88 (sd 0.07 through time); Kalman beta 0.86 (sd
0.09); the PCA hedge used 15 factors every time (the cap, as in the reversion test) with 1.09
of gross single-stock notional; the Ledoit-Wolf overlay averaged shrinkage intensity 0.16 and
mean weights IWM -0.49, XLI -0.12, XLY -0.09, XLF -0.07, SPY -0.06, XLB -0.05, XLK -0.05,
XLRE -0.03, XLV -0.02, XLC -0.02, XLP +0.01, XLU 0.00, XLE 0.00 (1.11 gross).

**Verdict by the registered decision rule: nothing replaces the IWM beta hedge.**

- **PCA factor hedge: does not help; it removes the return.** Volatility falls the most (3.3%)
  but the return goes to -0.5%/yr (Sharpe -0.15). Fifteen statistical factors of the same
  universe span most of what a diversified 330-name book earns, including whatever part of
  the PEAD return is common to good-news stocks, and the hedge costs 1.7%/yr to carry.
- **Ledoit-Wolf minimum-variance ETF overlay: does not help.** Sharpe 0.28 against 0.76,
  volatility no lower than the plain IWM hedge (5.2% vs 5.1%), a deeper drawdown (18.1%), and
  it leaves 0.21 correlation to IWM. Thirteen collinear instruments on 252 days are too many
  even after shrinkage: the extra weights are estimation noise that costs 1.4%/yr and gives
  back return. This agrees with the earlier rejected SPY+IWM overlay (PEAD entry, item 8).
- **Kalman beta: better, but short of the bar.** Sharpe 1.00 against 0.76 (+0.24, above the
  0.15 threshold), max drawdown 11.9% against 14.7% (better), deflated Sharpe 0.931 at 27
  trials (below the 0.95 the rule requires). So it does not replace the IWM beta hedge on
  this evidence. Most of the gap is one year: 2020, -2.9% against -10.3%, when the book's
  beta moved faster than a 252-day window can follow. Excluding 2020 the two are within 0.2%/yr
  of each other (+5.1% and +5.3%/yr; Sharpe 1.18 and 1.31). A one-episode advantage with a pre-set q is a reason to carry the
  Kalman beta alongside the rolling beta in the paper run and compare, not to switch.
- The plain IWM hedge here (Sharpe 0.76, +3.9%/yr, deflated Sharpe 0.75 at 27 trials) is
  weaker than the engine book in item 8 of the PEAD entry (0.85): this is the uncapped
  calendar-time book, it charges 1%/yr borrow on the hedge (nearly all of the 0.9%/yr hedge
  cost), and it counts 27 trials. It is also weak recently: 2025 and 2026 are negative for
  every hedged variant.
- Survivorship applies to every hedged row as written in the pre-registration: the hedges'
  history includes dead companies and the book's does not, which flatters them all by a
  similar amount and so matters less for the comparison than for the levels.

**Decision (2026-12-11).** Keep the single IWM beta hedge. Do not build the PCA or
minimum-variance overlays. Log the Kalman beta next to the rolling beta during the paper run;
revisit only with out-of-sample (paper) data. PEAD-family trials so far: 27.

## Placebo and bootstrap tests of the earnings drift   (2026-12-11)

Rebuilt in numpy for speed: every liquid-universe SUE event since mid-2012 (93,883), a 60-day
path of returns against the equal-weight universe from the entry open, top quintile by
trailing-year breakpoints, equal-weight calendar-time portfolio, gross of costs. Days with
fewer than 20 holdings are dropped. (A first run kept them and reported Sharpe 0.54: in the
last week of data only 1 to 9 events had complete 60-day paths, and a single stock's -9% day
became the portfolio's return. Corrected.)

- Real portfolio: +4.2%/yr over the benchmark gross, Sharpe 0.96 (3,606 days).
- Placebo: 10,000 runs that shuffle the SUE values among events in the same month. Same
  dates, same stocks, same number of holdings; only the link between surprise and stock is
  broken. Null Sharpe: mean 0.37, 95th percentile 0.63, 99th 0.74, max 1.02. p = 0.0002
  (2 of 10,000 shuffles did as well).
- The placebo mean is not zero: buying any stock that just announced earnings beats the
  universe by about Sharpe 0.37. That's the known earnings-announcement premium (Frazzini &
  Lamont 2007). Part of what the PEAD book earns comes from it rather than from the surprise.
- Stationary block bootstrap (mean block 20 days, 5,000 resamples), which respects the
  autocorrelation from overlapping 60-day holdings: Sharpe 95% interval [0.37, 1.56],
  P(Sharpe <= 0) = 0.0002.

### Parameter grid and probability of backtest overfitting

Same construction, 4 selection cut-offs x 7 holding periods (gross Sharpe):

| | 5d | 10d | 20d | 40d | 60d | 90d | 120d |
|---|---|---|---|---|---|---|---|
| top 10% | 0.49 | 0.24 | 0.79 | 0.86 | 0.78 | 0.83 | 0.50 |
| top 20% | 0.69 | 0.79 | 0.90 | 0.99 | **1.00** | 1.03 | 0.78 |
| top 30% | 0.59 | 0.53 | 0.75 | 0.93 | 1.08 | 1.04 | 0.75 |
| top 50% | 0.57 | 0.37 | 0.54 | 0.85 | 0.98 | 0.93 | 0.71 |

Bold is the pre-registered cell. All 28 cells are positive; 40 to 90-day holds are best in every
row. PBO by combinatorially symmetric cross-validation (16 blocks, 12,870 splits) is 0.67:
picking the best cell in-sample doesn't beat the median cell out of sample. That's expected when
the cells are this similar. It says don't tune these parameters (we didn't), not that the edge
is absent. Deflated Sharpe of the best cell counting all 28: 0.98.

Reading: the surprise carries real information, and the result is a broad plateau rather than a
lucky spike. What still isn't settled is size after costs and survivorship.

## Earnings-announcement premium   status: dead after costs (pre-registered and run 2026-12-11)

**Claim.** Stocks earn abnormal returns in the days around their scheduled earnings
announcement (Frazzini & Lamont 2008; Barber, De George, Lehavy & Trueman 2013), and the date
can be predicted from last year's announcement alone, so a book that holds stocks through their
predicted announcement beats the equal-weight universe after costs.

**Specification (fixed before running).**
- For every SUE event (kind `sue`, model `edgar`) announced at time A, predict the same
  quarter's next announcement at A + 364 days (same weekday). Only A is used: no lookahead.
- Signal `eap` with ts = predicted date - 7 calendar days, 09:00 ET; entry at that day's open
  (the event-study tool's rule). Holding period 7 trading days, so the position spans the
  predicted date with a day or two of slack.
- Liquid universe, equal-weight benchmark, costs = cs-neg half spread with 2 bps floor + 5 bps
  impact per side (the tool's default). Event values are random tie-breaks; the result read is
  "long - benchmark (net)" of the calendar-time portfolio (one random half of events) and the
  pooled mean abnormal return at 1, 3, 5 and 7 days.
- Pass: long minus benchmark net Sharpe >= 0.5 and t >= 2. Trials: 1 (new family).

**Result (run once as registered).** 91,298 predicted announcements measured. The premium is
there gross: +0.18% abnormal over the 7-day window, positive at every horizon in both random
halves (+0.02% at 1 day, +0.07% at 3, +0.09% at 5). But the book turns over 38 times a year and
a round trip costs more than the premium. Long minus benchmark net: -11.8%/yr, Sharpe -0.87,
t -3.2. Fails. The premium only pays for a holder who is in the stock anyway, which is the
PEAD book's case: it explains part of PEAD's placebo baseline, not a separate trade.

## 10-K text change ("Lazy Prices"): shelved

Cohen, Malloy and Nguyen find that firms whose 10-K barely changes from last year outperform firms whose 10-K changes a lot. We tested this on 42,343 10-Ks (2012–2026, 3,924 firms) with three similarity signals: the whole document, Risk Factors (Item 1A) and MD&A (Item 7). Results are net of costs, with days that held fewer than 20 names dropped.

- **Pre-specified test** (whole document, 60-day hold, liquid names): long−short −3.6%/yr, Sharpe −0.35. Long−bench −0.3%/yr.
- **Best of 24 books** (Risk Factors, 120-day hold, long−bench): +3.3%/yr, Sharpe 0.59, t 2.2. DSR is 0.68 at 12 trials and 0.57 at 24, well below the 0.95 bar.
- **Quintiles** are not monotone, and similarity barely varies (quintile means 0.994–0.999).
- **Verdict:** no edge in 2013–26 10-Ks; shelved. Full numbers: docs/EDGAR.md, "10-K text change". The signals stay in signals.db (`lazy_sim*`) in case they are useful as a filter later.
