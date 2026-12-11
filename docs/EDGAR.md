# EDGAR data: earnings surprises, revenue surprises and insider buying

Free data from SEC EDGAR, turned into signals that strategies read with `ctx.signals()`.
Code is in `mtc/edgar/`, commands in `mtc/commands/edgar.py`, tests in `tests/test_edgar.py`.

## Commands

    export MTC_SEC_USER_AGENT="your-org contact@your-org.edu"   # SEC asks every client to say who it is

    mtc edgar-show AAPL                       # quarterly EPS / SUE / announcement table, to eyeball
    mtc edgar-sue --symbols AAPL,MSFT         # or --symbols-file tickers.txt
    mtc edgar-insiders --symbols CROX,POOL --start 2022-01-01 --max-filings 200
    mtc edgar-revenue --symbols-file tickers.txt --signals-db PATH --workers 6   # cache only, no network
    mtc edgar-show AAPL --revenue             # quarterly revenue / SURGE / growth-surprise table
    mtc edgar-compact [--cache DIR] [--recompress]    # one-off cache compaction, see below

Options: `--start` (default 2012-01-01), `--cache DIR` (default `engine/data/edgar`, gitignored),
`--signals-db PATH` (default `<state>/signals.db`), `--workers 4`, `--max-rps 8`, `--latency-min 5`,
`--cache-only` (never use the network; a symbol whose data is not cached fails or is skipped).
`edgar-insiders` also takes `--end`. `edgar-revenue` is cache-only unless `--fetch` is given
(it reads the companyfacts and submissions that `edgar-sue` already downloaded; run it with the
same `--start` as `edgar-sue`), uses worker processes rather than threads, and takes `--verbose`
for one line per symbol.

## Signals written

| kind | one per | ts | value | meta |
|---|---|---|---|---|
| `sue` | company-quarter | announcement time + latency | SUE | eps, eps_lag4, period_end, source, form, ue, ue_std, n_hist, derived_q4, n_releases |
| `surge` | company-quarter | same as that quarter's `sue` | SURGE | revenue, revenue_lag4, tag, tag_lag4, period_end, source, form, ue, ue_std, n_hist, derived_q4, q4_method, n_releases, announced, announce_from |
| `rev_growth_surprise` | company-quarter | same | standardized growth surprise | revenue, revenue_lag4, growth, growth_mean, growth_std, n_growth, plus the same tag/period/source fields |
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

## How revenue surprise is built

Code: `mtc/edgar/revenue.py`. Same point-in-time rules as EPS, on revenue in USD.

1. **Revenue** per period is the first-filed value under whichever of these us-gaap tags
   reported the period first (same filing: the earlier one in this list): `Revenues`,
   `RevenueFromContractWithCustomerExcludingAssessedTax`,
   `RevenueFromContractWithCustomerIncludingAssessedTax`, `SalesRevenueNet`,
   `SalesRevenueGoodsNet`, `RevenuesNetOfInterestExpense`. Quarters are facts of 80–100 days.
2. **Q4 = FY − first nine months** when the 10-K has no fourth quarter (which may then be up
   to 125 days long, like COST's 16 weeks). The year and its parts use one tag: the three
   quarters under the FY's tag (`q4_method` `3q`), else a nine-month year-to-date fact under
   that tag (`9m`), else the three quarters whatever their tags (`3q-mixed`). A derived
   quarter that comes out negative is dropped (the 10-K restated the year).
3. **Announcement time** is copied from the same quarter's EPS, so `surge` and `sue` have the
   same `ts`. A revenue quarter with no EPS quarter (or first filed after it) is matched
   against the 8-K list by the same code (`announce_from` = `eps` or `revenue`).
4. **`surge`** (Jegadeesh & Livnat 2006): (Rev − Rev four quarters earlier) / stdev of that
   difference over the previous 8 quarters, at least 4 needed.
5. **`rev_growth_surprise`** (scale-free): g = Rev / Rev four quarters earlier − 1;
   value = (g − mean of the previous 4 quarters' g) / their stdev. All 4 are required, each
   needs a positive year-ago revenue.

Run of 2026-12-11 on `data/research/candidates.txt` (5,624 symbols, `--start 2010-01-01`,
cache only, 26 s with 6 workers): 148,973 announced quarters → 132,707 `surge` and 126,607
`rev_growth_surprise` signals for 3,380 companies. 247 symbols had no cached data and 1,622
had no quarterly USD revenue under these tags. Tag that won, per `surge` signal:

| tag | signals | share |
|---|---|---|
| Revenues | 59,555 | 44.9% |
| RevenueFromContractWithCustomerExcludingAssessedTax | 43,465 | 32.8% |
| SalesRevenueNet | 17,001 | 12.8% |
| RevenueFromContractWithCustomerIncludingAssessedTax | 7,792 | 5.9% |
| SalesRevenueGoodsNet | 4,408 | 3.3% |
| RevenuesNetOfInterestExpense | 486 | 0.4% |

85.9% of those quarters were reported directly, 13.5% are Q4 by `3q`, 0.5% by `9m`, 0.1% by
`3q-mixed`. In 7.8% the quarter and its year-ago quarter use different tags (`tag` vs
`tag_lag4`), mostly around the 2018 switch to the ASC 606 tags. Against `sue`: 118,190 of
146,733 SUE quarters (80.5%) also have a `surge`, all but 7 with the identical `ts`; 3,169 of
3,641 SUE companies have at least one; 14,517 `surge` quarters have no SUE.

Limits specific to revenue:

- **Banks, insurers, REITs and pre-revenue companies are mostly missing.** Of the 472 SUE
  companies with no `surge`, about a third report `InterestAndDividendIncomeOperating` and no
  total-revenue tag, and a quarter have no revenue tag at all. Only JPM-style filers use
  `RevenuesNetOfInterestExpense`.
- **Tags are not interchangeable in every company.** `Revenues` can include items (leases,
  interest) that the contract-revenue tags exclude, so a year-over-year difference across a
  tag change can be off. Filter on `tag == tag_lag4` to be strict.
- **Derived Q4 inherits restatements**: if the 10-K's year excludes a business the 10-Qs
  included, Q4 comes out too low (dropped only when negative).
- **Fat tails.** The stdev of 4–8 numbers can be tiny: 1.4% of `surge` and 1.8% of
  `rev_growth_surprise` values exceed 10 in absolute value. Rank or winsorize.
- **53-week years** (COST fiscal 2023) make one Q4 a week longer than the next year's.
- Foreign filers reporting in another currency have no USD facts and are skipped.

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

Cache entries are gzip files, `<host>/<url tail>__<hash>.gz`, written at level 9 through a
temp file, fsync and rename. An entry without `.gz` is a legacy uncompressed one and is read
the same way; if both exist the `.gz` is used when it decompresses cleanly, otherwise the
original. `EdgarClient(cache_only=True)` (`--cache-only`) serves whatever is cached, whatever
its age, and raises `EdgarCacheMiss` instead of fetching.

`mtc edgar-compact` converts legacy entries in place, one at a time: write the `.gz`, fsync,
verify it reads back identical, delete the original. It can be stopped and re-run at any
point without losing an entry, and it keeps file times (the cache's age). `--recompress` also
rewrites existing `.gz` entries when level 9 is smaller. On 2026-12-11 the cache had no
legacy entries (it was already gzip level 5: 13,724 entries, 972.8 MB, about 12:1), so plain
compaction saved nothing; `--recompress` took it to 826.4 MB (146.3 MB, 15.0% saved).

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

## Insider signals from the bulk data sets

`mtc edgar-insiders` costs one request per Form 4. For the whole market use SEC's quarterly
[Insider Transactions Data Sets](https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets)
instead (Forms 3/4/5 since 2006, one zip of tab-separated tables per quarter):

    mtc insider-bulk --start 2013Q1 [--end 2026Q3] --signals-db data/research/signals.db [--keep DIR]

Each zip is downloaded to a temp file, three tables are streamed out of it and the zip is
deleted before the next one. The compact result (one row per filing, code and transaction
date) is kept as `data/research/insiders/<yyyy>q<n>.csv.gz` (39 MB for 2013Q1–2026Q3); a
quarter that is already there is not downloaded again. The zip links are read from SEC's page
because their directory has changed over time. `--end` defaults to the newest quarter posted.

Tables and columns used (dates are `DD-MON-YYYY`):

| table | columns |
|---|---|
| `SUBMISSION` | `ACCESSION_NUMBER`, `FILING_DATE`, `DATE_OF_ORIG_SUB`, `DOCUMENT_TYPE`, `ISSUERCIK`, `ISSUERNAME`, `ISSUERTRADINGSYMBOL` |
| `REPORTINGOWNER` | `ACCESSION_NUMBER`, `RPTOWNERCIK`, `RPTOWNERNAME`, `RPTOWNER_RELATIONSHIP`, `RPTOWNER_TITLE` |
| `NONDERIV_TRANS` | `ACCESSION_NUMBER`, `TRANS_DATE`, `TRANS_CODE`, `TRANS_SHARES`, `TRANS_PRICEPERSHARE`, `TRANS_ACQUIRED_DISP_CD` |

**Availability.** `FILING_DATE` is a date; the data sets have no acceptance time. EDGAR takes
Form 4s until 22:00 ET under that day's date, so every signal's `ts` is the filing date at
22:00 and is traded at the next open. The transaction date is never used for timing.

**What is kept.** Document types `4` and `4/A`, codes `P` and `S`, dollars = shares × price.
Lines are dropped when price or shares are missing or ≤ 0, the price is above $1,000,000 a
share, one line is above $1bn, a `P` is marked disposed (or an `S` acquired), or the
transaction date is after the filing date. "Officer/director" means at least one reporting
owner of the filing is an officer or director. Filers who are only 10% owners (funds) are
flagged (`ten_pct_only`) and feed no signal; neither do "Other"-only filers.

**Amendments.** Originals win. A group of lines in a 4/A is dropped when the same owner
already reported that code for that transaction date, when the owner filed an original Form 4
with that code on `DATE_OF_ORIG_SUB` (the amendment corrects a figure; the original's stand),
or when the original predates the data loaded. Anything left is a trade first made public by
the amendment and carries the amendment's filing date.

**Tickers.** The issuer CIK is looked up in the cached `company_tickers.json` (survives
renames such as FB → META; the reported class is kept when the CIK has several tickers). A
CIK not in today's list falls back to the symbol typed on the form, normalised to the price
files' style (`BRK.B`), unless that symbol now belongs to another company. Issuers with no
mapping get no signal.

Signals, model `sec-bulk`, prompt_version `v1` (the per-filing `edgar-insiders` rows use model
`edgar`; both use kind `insider_buy`, so don't load both into one store for an event study):

| kind | one per | value | meta |
|---|---|---|---|
| `insider_buy` | filing with officer/director purchases | dollars bought | accession, form, owner, title, is_officer, is_director, is_ten_pct, shares, price, n_trades, first_trade, last_trade |
| `insider_cluster` | issuer-day on which a buyer not seen in the previous 30 days files and the trailing 30 days (filing dates, both ends included) hold ≥ 3 distinct officer/director buyers | number of distinct buyers | n_buyers, total_dollars, n_filings, window_start, accessions |
| `insider_net` | issuer-day with an officer/director purchase or sale filing | (buy $ − sell $) / (buy $ + sell $) over the trailing 90 days, −1..1 | buy, sell, n_filings |

Filings that share a reporting owner count as one buyer (a director and his trust). When
`--start` is later than the first kept quarter, up to two earlier kept quarters warm the
windows and emit nothing.

Limitations: the newest quarter appears a few days after quarter end, so the data can be up to
three months stale; the first 30 (cluster) and 90 (net) days after the first quarter loaded
see a short history; wrong prices typed on the form survive when they are under the caps (a
few `insider_buy` values above $1bn are typos); code `P` includes private purchases and
directors' monthly purchase plans, so some small banks and utilities fire `insider_cluster`
many times a year; SEC's ticker list has only today's companies, so delisted issuers are
mapped by the symbol on the form or not at all.
