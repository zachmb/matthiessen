# EDGAR data: earnings surprises and insider buying

Free data from SEC EDGAR, turned into signals that strategies read with `ctx.signals()`.
Code is in `mtc/edgar/`, commands in `mtc/commands/edgar.py`, tests in `tests/test_edgar.py`.

## Commands

    export MTC_SEC_USER_AGENT="your-org contact@your-org.edu"   # SEC asks every client to say who it is

    mtc edgar-show AAPL                       # quarterly EPS / SUE / announcement table, to eyeball
    mtc edgar-sue --symbols AAPL,MSFT         # or --symbols-file tickers.txt
    mtc edgar-insiders --symbols CROX,POOL --start 2022-01-01 --max-filings 200

Options: `--start` (default 2012-01-01), `--cache DIR` (default `engine/data/edgar`, gitignored),
`--signals-db PATH` (default `<state>/signals.db`), `--workers 4`, `--max-rps 8`, `--latency-min 5`.
`edgar-insiders` also takes `--end`.

## Signals written

| kind | one per | ts | value | meta |
|---|---|---|---|---|
| `sue` | company-quarter | announcement time + latency | SUE | eps, eps_lag4, period_end, source, form, ue, ue_std, n_hist, derived_q4, n_releases |
| `insider_buy` | Form 4 with purchases | acceptance time + latency | dollars bought | owner, title, is_officer, is_director, is_ten_pct, shares, price, cluster, n_insiders_30d, accession |

`ts` is when the information could first be acted on, never earlier. Times are naive
America/New_York. Signals are stored with model `edgar`, prompt_version `v1`; re-running
overwrites the same rows. Nothing is added to the `items` table (the store doesn't need it,
and `signals-score` would send those rows to the LLM).

## Timezone of acceptanceDateTime

Checked on real filings: the `acceptanceDateTime` in the submissions JSON is **true UTC**.

| AAPL 8-K | JSON | filing index page "Accepted" (Eastern) | offset |
|---|---|---|---|
| 0000320193-26-000005 | 2026-01-29T21:30:33.000Z | 2026-01-29 16:30:33 | 5 h (EST) |
| 0000320193-26-000018 | 2026-07-30T20:30:28.000Z | 2026-07-30 16:30:28 | 4 h (EDT) |

The offset follows daylight saving, so it is UTC, not Eastern labelled "Z". `to_et()` converts
with the America/New_York zone. Across 1,800 real announcements the hour-of-day histogram
peaks at 16:00–16:59 with a second cluster at 06:00–09:59, which is what earnings look like.

## How SUE is built

1. **EPS** from companyfacts: `EarningsPerShareDiluted`, else `EarningsPerShareBasic`, else
   `EarningsPerShareBasicAndDiluted` (per period, whichever tag reported it first). Only facts
   spanning 80–100 days count as quarters. Q4 = FY − Q1 − Q2 − Q3 when the 10-K gives no Q4.
2. **Point-in-time**: a quarter's EPS is the value in the first filing that reported it.
   Restated comparatives in later filings are ignored. A period first seen more than 135 days
   after it ended (only ever a comparative) is used as history but gets no event.
3. **Splits**: first-filed numbers sit on the share basis of their filing date. When a later
   filing re-reports old periods at a clean multiple (≥ 1.45x), that is recorded as a split on
   that filing's date and older history is rescaled before differencing.
4. **Announcement time**: the last 8-K with item 2.02 accepted after the period end (within
   100 days), after the previous quarter's announcement, and no later than the day the
   10-Q/10-K was filed. If there is none: the acceptance time of the 10-Q/10-K. `source` says
   which (`8-K`, `10-Q`, `10-K`, or `filed_date` = 17:30 on the filing date when the filing
   isn't in the list).
5. **SUE** (seasonal random walk, Bernard & Thomas): UE = EPS − EPS four quarters earlier;
   SUE = UE / stdev(UE of the previous 8 quarters), at least 4 needed. Only facts filed on or
   before the quarter's own report are used.

Why the *last* 2.02 8-K and not the first: some companies pre-announce (AAPL on 2019-01-02;
IPAR files a sales release before nearly every earnings release). The EPS we attach is the
final number, so stamping it at the pre-announcement would be lookahead. `n_releases > 1`
marks those quarters; `match_announcements(..., pick="first")` gives the other behaviour.

## Insider buys

Form 4s come from the company's submissions list; each one is one request for its XML. Only
non-derivative transactions with code `P` (purchase) count; grants, option exercises, sales
and tax withholding are ignored. `cluster` is true when at least 2 different filers bought
within the 30 days up to and including that filing (later filings don't count).
`--max-filings` keeps the most recent N Form 4s per company inside the date range.

## Rate limits and cache

SEC allows 10 requests/second. The client spaces requests at 8/second across all threads and
retries 429/5xx with backoff. Every response is cached on disk by URL: filings forever,
submissions and companyfacts for a day, ticker lists for a week. Measured: SUE needs about
4 requests per company (0.6 s each cold, instant warm); insiders need one per Form 4.

## Known limitations

- **Survivorship bias.** SEC's ticker files list only companies that exist today. Delisted,
  acquired and bankrupt names cannot be looked up by ticker (e.g. HIBB), so a universe built
  from them overstates returns. Exchange is today's exchange, not the historical one.
- **GAAP EPS, not analyst surprise.** SUE compares against the year-ago quarter, not
  consensus. One-off items (impairments, tax changes) make large SUEs; rank or winsorize.
- **EPS comes from the 10-Q/10-K, filed after the press release.** We assume the press
  release showed the same GAAP EPS.
- **8-K acceptance time can lag the newswire** by minutes to hours, and a company with a
  later 2.02 8-K before its 10-Q gets the later time. The signal can be late, not early.
- **Derived Q4** diluted EPS can be off by a cent (share counts change during the year).
- **Split detection is a heuristic.** Splits under 1.45x (5:4, stock dividends) are not
  adjusted; a restatement that scales EPS by a clean multiple would be mistaken for a split.
- **No data for some companies**: EPS reported only per share class (e.g. PLNT) is not in
  companyfacts. XBRL starts around 2009–2011, so SUE starts about two years after that.
- **Fiscal-year changes and odd quarter lengths** outside 80–100 days are dropped (a 16-week
  Q4 like COST's is kept when derived from the 10-K).
- **Insider buys**: code P includes private purchases; 10% holders (funds) are included and
  flagged; Form 4/A amendments are ignored; pre-2003 paper-style filings have no XML.
