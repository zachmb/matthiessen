# Price data

Two sources, for two different jobs.

| | Research | Paper and live trading |
|---|---|---|
| Source | Yahoo Finance chart API | Alpaca (`mtc/feeds/alpaca.py`) |
| Needs keys | no | yes |
| History | decades, daily | what the Alpaca plan allows |
| Files | `engine/data/research/prices/` | `engine/data/bars/` |
| Code | `mtc/feeds/yahoo.py` | `mtc/feeds/alpaca.py` |

## Yahoo is for research only

Yahoo's endpoint is public but unofficial. It can change or block us without notice, and
Yahoo's terms do not allow redistributing the data. So:

- Never run paper or live trading on it. Use Alpaca.
- The files stay on your machine. `engine/data/` is gitignored; do not commit, upload or share
  what is in it. Everyone records their own copy with the command below.
- Be polite: the recorder sends at most 4 requests a second and backs off when Yahoo answers 429.
  Leave that limit alone.

Before a result from Yahoo data is trusted with money, re-run it on Alpaca data.

## Recording prices

```
mtc prices-record --symbols AAPL,BRK.B --start 2012-01-01
mtc prices-record --symbols-file my_list.txt
mtc prices-record --candidates              # every current NYSE/Nasdaq common stock, about 5,600
mtc prices-record --candidates --limit 200  # 200 of them, evenly spaced from largest to smallest
```

Each run also records SPY, IWM, QQQ, MDY and IJR as benchmarks. One request per symbol, about
240 symbols a minute, so 3,000 symbols take about 13 minutes. Symbols that fail are listed and
skipped. Share classes are written with a dot (`BRK.B`).

Each symbol gets two files:

- `prices/SYMBOL.csv`: adjusted bars. Use these for returns.
- `prices/raw/SYMBOL.csv`: prices and volume as they actually traded. Use these for "was this
  stock above $5 and liquid on that date".

Both use the normal bar format (`ts,open,high,low,close,volume`). Timestamps follow the project
convention: New York local time with no timezone attached, daily bars stamped 16:00 of their date.

If Python reports `CERTIFICATE_VERIFY_FAILED` on a Mac, the python.org installer has not set up
its certificates. Run its "Install Certificates" script, or start the command with
`SSL_CERT_FILE=/etc/ssl/cert.pem`.

## Adjustment

The adjusted files are a total-return series: splits and dividends are both removed, so the
percentage change between any two closes is what a holder who reinvested dividends earned.

Yahoo's open, high, low and close are already split-adjusted, and its `adjclose` also accounts
for dividends. We multiply each day's four prices by `adjclose / close`. Volume is left
split-adjusted only.

Two things follow:

- Every new dividend changes all earlier adjusted prices slightly, so the recorder rewrites the
  whole file each time. Do not append to these files, and do not compare price levels between
  two recordings made on different days.
- An adjusted price is not the price anyone saw. A stock that did a 1-for-100 reverse split
  shows adjusted prices in the thousands years earlier. Filters on price and dollar volume must
  use the `raw/` files, which is what the universe builder does.

Cleaning done while recording: rows with missing prices are dropped; rows with a zero or
negative price, or a high below the low, are dropped; a high or low that misses the open or close
by under 1% is corrected, by more the row is dropped; today's bar is left out until the market
has closed. A move of more than 60% that reverses the next day is reported as a suspect split but
kept. Most of those reports are real moves in penny stocks, so look before deleting anything.

## Survivorship bias

`--candidates` comes from the SEC's list of companies listed today. Companies that went
bankrupt, were delisted or were acquired are not on it, and Yahoo mostly does not serve them
anyway. In our 200-symbol sample only about half the names have data back to 2012; the 2012
"universe" is the half that survived.

This flatters almost every backtest, and it flatters small-cap, value and reversal strategies
most, because the stocks that went to zero are exactly the ones those strategies would have
bought. Treat results on this data as an upper bound. A strategy that only works here has not
been shown to work. Fixing this needs a paid point-in-time source (CRSP, or a vendor with
delisted names).

The list is also filtered by ticker and name to remove warrants, units, rights, preferreds, SPAC
shells, ETFs and closed-end funds. The filter is not perfect: some notes, preferreds and foreign
listings get through.

## Universes

A universe says which stocks were tradable on each date.

```
mtc universe-build --out data/research/universe.csv
mtc universe-build --min-price 5 --min-dv 1e6 --rank-lo 500 --rank-hi 3000 --freq M --out small_mid.csv
```

A stock is in the universe on date d when, looking only at bars **before** d:

- its median close over the last 20 bars is at least `--min-price` (default $5),
- its median daily dollar volume (close x volume) over those 20 bars is at least `--min-dv`
  (default $1 million) and at most `--max-dv` if given,
- it has at least 60 bars of history,
- its last bar is no more than 7 days old, so halted and dead stocks drop out,
- and, if a rank band is given, its dollar-volume rank that day is inside it (1 = most liquid).

Using only earlier bars is the point. Volume often jumps on the day of the news a strategy wants
to trade; a universe that used that day's volume would be selecting stocks with knowledge of the
event. A stock whose liquidity jumps on d joins on a later day, never on d.

We have no market caps, so the rank band stands in for size: with the full candidate list
recorded, ranks 500 to 3000 are roughly small and mid caps. With only a few hundred symbols
recorded the ranks mean nothing; use the dollar-volume limits instead.

The output is a CSV of `date,symbol` rows (or JSON with a `.json` name; add `.gz` to compress).
`--freq M` keeps only the first trading day of each month, which is much smaller and enough for
most studies. In code: `mtc.universe.build_universe`, `load_universe`, `liquidity_stats`.

## Spread and cost estimates

We have no quote history, so the bid-ask spread is estimated from daily high, low and close
(`mtc/research/spread.py`):

- **Corwin-Schultz (2012)** compares two one-day high-low ranges with the two-day range.
  Volatility grows with time and the spread does not, which separates them.
- **Abdi-Ranaldo (2017)** uses how far the close sits from the middle of the day's range,
  today and tomorrow.

`mtc spread AAPL` prints recent estimates. `estimate_half_spread_bps(bars, window=21)` returns a
half spread in basis points per date; `method` is `"cs"`, `"cs-neg"` or `"ar"`. An estimate dated
d uses the bar of d, so use the previous day's value when deciding a trade.

What we measured on our own sample (190 stocks, last 12 months, by dollar-volume decile, median
half spread in basis points):

| Decile | Dollar volume a day | Price | Daily vol | CS | CS-neg | AR |
|---|---|---|---|---|---|---|
| 1 (most liquid) | $524m | $165 | 2.4% | 37 | 4 | 20 |
| 2 | $131m | $76 | 2.2% | 34 | 8 | 0 |
| 3 | $56m | $43 | 2.7% | 49 | 9 | 21 |
| 4 | $26m | $30 | 2.9% | 54 | 10 | 27 |
| 5 | $5.9m | $11 | 3.3% | 57 | 14 | 16 |
| 6 | $2.4m | $10 | 3.9% | 58 | 19 | 24 |
| 7 | $0.8m | $9 | 3.9% | 58 | 19 | 33 |
| 8 | $0.2m | $4 | 5.2% | 82 | 42 | 66 |
| 9 | $0.09m | $1.7 | 6.5% | 132 | 62 | 127 |
| 10 | $0.01m | $2.0 | 4.8% | 82 | 52 | 125 |

How to read it:

- All three rise as liquidity falls, as they should.
- Plain Corwin-Schultz (`"cs"`, each negative two-day value set to zero, as in the paper) cannot
  go below roughly 30 basis points for a stock with 2% daily volatility. It says 37 for the most
  liquid decile and 11 for SPY, where the real half spread is under 1. It is noise, not spread.
- `"cs-neg"` keeps the negative values in the 21-day average and floors only the average. It
  reads 4 for the top decile and about 0 for SPY, and it is the only one of the three that rises
  smoothly. Use it for stocks trading more than a few million dollars a day.
- For the least liquid stocks all of them are rough, and days with no trading pull the estimate
  down (decile 10). Assume costs there are higher than shown.

These are estimates to rank stocks and to stop a backtest from trading illiquid names for free.
They are not measurements. Once we trade, `mtc tca` gives real costs and should replace them.

`cost_bps(price, dollar_adv, half_spread_bps, trade_dollars, impact_coef=0.8, daily_vol=0.02)`
turns this into a one-way cost per trade:

```
cost = half spread + impact_coef x daily_vol x sqrt(trade_dollars / dollar_adv)
```

Example: a $10,000 trade in a stock with $1 million daily volume, 2% daily volatility and a
10 bp half spread costs 10 + 0.8 x 2% x sqrt(0.01) = 10 + 16 = 26 basis points. The half spread
is never taken below half a cent per share.

## Speed: the bar cache

The first time a price CSV is read, its parsed columns are written to `.mtc-cache/` beside it (`SYMBOL.csv.pkl`). Each symbol's spread estimates are cached there too. Each cache file is keyed to the CSV's size and modification time, so editing or re-downloading a CSV rebuilds it on the next read. The folder is safe to delete. For `data/research/prices` it takes about 700 MB. Set `MTC_NO_BAR_CACHE=1` to turn it off.

Backtests also freeze the signal store: each signal kind is read into memory once, and `ctx.signals()` is answered from that copy. Paper and live runs never do this, because they have to see signals written while they run.

Timings on the 10-core Mac, measured December 2026, with identical results before and after:

| Run | Before | After |
|---|---|---|
| `mtc event-study --kind sue`, liquid universe, ew benchmark | about 5 min | 46 s |
| PEAD book, one year (2014), engine backtest | 2.8 min | 0.9 min |
| PEAD book, 2014–2026, engine backtest | 14.6 min | 4.2 min |
