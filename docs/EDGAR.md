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

## Live EPS from the press release

The backtest's `sue` takes EPS from XBRL in the 10-Q/10-K, which is filed after the earnings
release (often days later). Live, the number has to come from the release itself: Exhibit 99.1
of the item-2.02 8-K. Code: `mtc/edgar/press.py` (find and read the exhibit, extract EPS, the
ground-truth harness), `mtc/edgar/live.py` (feed, SUE, signals), `mtc/commands/edgar_live.py`,
tests in `tests/test_press.py`.

    mtc edgar-live --symbols-file tickers.txt --signals-db PATH [--once] [--every 60] [--llm]
                   [--since "2026-12-10 16:00"] [--lookback-hours 24] [--latency-min 5]
                   [--min-confidence medium] [--dry-run]
    mtc edgar-press-eval --n 300 [--llm] [--half dev|holdout|both] [--no-anchor] [--save-json F]

**Where new filings come from.** EDGAR's latest-filings Atom feed,
`browse-edgar?action=getcurrent&type=8-K&output=atom` (100 entries a page, newest first, paged
with `start=`). One request covers every filer and each entry has the form, CIK, accession
number, item list and acceptance time (`<updated>`, with a UTC offset; converted to naive
Eastern). The daily index was not used: it has no item numbers and is complete only after the
day ends. The feed is refetched on every poll (`max_age=0`), never served from the cache.
Only form `8-K` with item 2.02 counts (not 8-K/A), as in `match_announcements`. The feed
holds only the last few days; after a longer outage run `edgar-sue` to backfill from XBRL.

**The exhibit.** `index.json` of the filing lists files and sizes but not document types, so
`<accession>-index-headers.html` (the SGML `<TYPE>`/`<FILENAME>` pairs) picks the document:
EX-99.1, else the first EX-99.x described as a release, else the first EX-99.x. Three requests
per release, all cached. `html_to_text` (stdlib `html.parser`) writes one line per table row
with the non-empty cells joined by ` | `, glues `$`, `)` and `%` cells back onto their number,
drops footnote superscripts, and puts a blank line around each table.

**Regex extractor** (`extract_eps_regex`), no model needed:

- Table rows labelled diluted EPS ("Diluted earnings per share", "Net loss per share, basic
  and diluted", or a bare "Diluted" under a per-share heading, never under a share-count
  heading). The current quarter is the column the header rows say: the three-month / 13-week
  group, newest date; column 1 when there are no headers. Tables with only annual or
  year-to-date columns give nothing. Rows labelled adjusted / non-GAAP / core / FFO are
  skipped; rows inside a reconciliation or non-GAAP table are used only when nothing better
  exists; "from continuing operations" loses to the total.
- Sentences: "$0.45 per diluted share", "diluted EPS of $(0.12)", "loss of 12 cents per
  share" (negative when the nearest earnings word is "loss"). Skipped: adjusted figures,
  amounts after "compared to", full-year / year-to-date sentences, guidance and ranges,
  dividends, offering prices, per-share charges, basic EPS.
- `prior_year_eps` (the year-ago quarter from XBRL, on today's share basis): a row that also
  shows that number is "anchored", which confirms the row without needing a sentence.

**The decision** (`extract_eps`): table and sentence agree, or an anchored row → `high`.
One clean source → `medium`. Conflicting evidence → `low`, which is not an answer. Nothing is
returned below `--min-confidence` (default medium).

**LLM path** (`--llm`, endpoints from `MTC_LLM_URL(S)`/`MTC_LLM_KEY`, `mtc.llm.ask_json` at
temperature 0, so answers are cached). The model is asked only when the regex is not `high`.
It gets the opening of the release plus every per-share line with its column headers (about
14k characters) and must return `{"gaap_diluted_eps_current_quarter", "period_end",
"is_gaap", "quote"}`. The answer is rejected unless the quote is a real substring of the
release, the number is in the quote with a sign that fits it (parentheses or "loss"), the
quote is not about an adjusted figure, and `is_gaap` is true. Then: agrees with the regex →
`high`; picks one of the regex's conflicting candidates → `medium`; regex found nothing →
`medium` (`llm`); disagrees → no signal, logged. A model failure leaves the regex result.

**Live SUE.** `live_event` appends the new quarter (EPS from the release, "filed" on the 8-K
date) to the history from `quarterly_eps(companyfacts)` and calls `earnings.compute_sue`, so
the lag-4 rule, 8-quarter window, minimum history and split rescaling are the backtest's own
code; a test checks equality with `compute_sue` given the same EPS. History is the quarters
filed strictly before the release day. The quarter's end date is the date read from the
release when it is within 20 days of the expected one, else one year after the year-ago
quarter's end. A release is skipped when it is not within 100 days after that date.

**Signals written**, both model `live`, prompt_version `v1`, `ts` = acceptance + latency (or
the time it was found, if later):

| kind | item id | why |
|---|---|---|
| `sue_live` | `sue_live:<cik>:<period_end>` | the live series on its own, for comparing with `sue` |
| `sue` | `sue:<cik>:<period_end>` | `strategies/pead.py` reads kind `sue` and needs no change |

The `sue` row uses the item id `write_sue` uses, so when `edgar-sue` later writes the XBRL row
(model `edgar`) the store serves one signal per quarter, the newer XBRL one;
`SignalStore(model="edgar")` sees only backtest rows and `model="live"` only live ones. The
first release of a quarter wins and an existing row for the quarter is never overwritten.
Meta adds `accession`, `eps_source`, `confidence`, `method`, `snippet`, `llm_value`.

**Measured** (`mtc edgar-press-eval --n 300`, seed 7, quarters from 2018, one random 2.02
release per company, 2026-12-11; regex only, with the prior-year anchor). The sample is split
by a hash of the accession number; the regex was tuned on the dev half only and the held-out
half was run once at the end. Correct = within $0.005 of XBRL diluted EPS, sign included.

| | dev (159) | held-out (141) |
|---|---|---|
| quarters XBRL reports directly: coverage | 115/135 = 85.2% | 95/109 = 87.2% |
| accuracy of those answers | 114/115 = 99.1% | 92/95 = 96.8% |
| confidence high | 102/103 | 82/83 |
| confidence medium | 12/12 | 10/12 |
| derived Q4: coverage | 16/24 | 27/31 |
| derived Q4: strict / within 5 cents | 3/16 / 75% | 13/27 / 89% |
| all rows: coverage, accuracy | 82.4%, 89.3% | 87.1%, 86.1% |
| without the anchor (`--no-anchor`), reported quarters | 79.3%, 98.1% | 84.5%, 96.8% |

The LLM path could not be measured here (no model server reachable); run the same command
with `--llm` on a mini. A replay of the live feed of 2026-12-09/10 (41 releases in the
5,624-symbol list): 34 produced an EPS and SUE; of the 21 whose 10-Q was already in XBRL, 19
matched, both misses being derived Q4s.

What goes wrong:

- **Derived Q4 is not a clean truth.** XBRL's Q4 = FY − Q1 − Q2 − Q3 differs from the Q4 EPS
  the release prints by a cent or more in over half the cases (share counts change during the
  year). The release is usually the right one, so the backtest's Q4 SUE and the live one
  differ slightly.
- **No answer (13–18%)**: mostly releases with no income statement or no EPS at all (small
  biotech and mining companies, the wrong 2.02 8-K matched), then conflicting tables.
- **Wrong (1–3% of answers on reported quarters)**: a full-year number in a headline with no
  "full year" in the sentence; column order the headers did not reveal (year-to-date first);
  flattened tables read as prose; EPS per ADS or restated by a later reverse split (the XBRL
  number is then on another share basis); real one-cent differences between release and 10-Q.
- **Splits.** A split first reported in this very quarter is not in the XBRL history yet.
  When the release's EPS row shows last year's number at a clean split multiple of the one on
  file, the release is skipped ("possible split, wait for the 10-Q"). A release with no
  comparative column cannot be checked that way.
- **52/53-week filers**: the period end read from the release can be a day off XBRL's, so the
  live and XBRL `sue` rows get different item ids and both stay in the store.
- A company that pre-announces with a 2.02 8-K carrying a GAAP EPS gets its signal then; the
  backtest stamps the last 2.02 8-K instead.

### Today's PEAD list

`mtc pead-today` reads the surprises `mtc edgar-live` wrote (default `state/live-signals.db`),
ranks each against the trailing year in the research store, applies the book's price and
liquidity filters from `config/pead.toml`, and prints what the book would buy at the next open,
in whole shares, plus the IWM hedge. Prices come from Yahoo (research use). It places no
orders and keeps no positions; it's the list to check or paper trade by hand until the
strategy runs under `mtc alpaca-run`.

## 10-K text change ("Lazy Prices")

Cohen, Malloy & Nguyen (Journal of Finance 2020): companies whose annual report reads like
last year's outperform companies that rewrote it; the effect sits mostly in Risk Factors and
MD&A and arrives slowly. Code: `mtc/edgar/textchange.py`, command `mtc/commands/textchange.py`,
tests `tests/test_textchange.py`.

    mtc text-change --start 2012 [--symbols A,B | --symbols-file FILE] --signals-db PATH
                    [--workers 8] [--max-rps 8] [--latency-min 5] [--limit N] [--fetch-lists]
                    [--min-free-gb 2]

Symbols default to `data/research/candidates.txt`. Filing lists are read from the cache only
(a company whose submissions are not cached is skipped; `--fetch-lists` fetches them).

**Nothing large is kept.** A 10-K's primary document averages 3.6 MB (up to 30 MB), so
documents go through `NoCacheClient` (same User-Agent, rate limit and retries, no disk
cache), are parsed in memory and dropped. A company's 10-Ks are processed oldest first and
the previous one survives only as word counts and a set of hashed shingles until the next
has been compared with it. The worker processes share `--max-rps` (each gets rate / workers).
The run stops by itself when free disk falls under `--min-free-gb`.

**Text.** `html_to_text` (stdlib `html.parser`): the inline-XBRL header, scripts and styles
are removed, attributes are stripped before parsing (they are most of the bytes), every block
element and table row becomes one line, source line breaks are not line breaks. A table is
dropped when it is mostly numbers (at least 4 numeric cells, at least 20% of its cells, and
labels averaging 12 words or fewer): financial statements and the table of contents with its
page numbers. Layout tables that hold prose keep their text.

**Sections.** A heading is `Item 1A` / `Item 7` at the start of a line (optionally after
`Part II`). Each such line is a candidate start and its section runs to the next heading of
a different item; the table of contents, running page headers and cross-references are
candidates too, so the candidate followed by the most text wins. Status per section: `ok`;
`title` (no numbered heading worked; found by "Risk Factors" / "Management's Discussion and
Analysis…" alone on a line, ending at the next item or the next section title); `short`
(a heading exists but fewer than 200 words follow: not required for smaller reporting
companies, or incorporated by reference); `missing`.

**Similarity** with the previous 10-K, for the whole document and each section: cosine of
term-frequency vectors (words = lowercase runs of letters; the paper's main measure), Jaccard
on word 5-gram shingles, and the relative change in word count. "Previous" is the 10-K just
before it if it was filed 240 to 490 days earlier; otherwise the filing is `no_prev`. Only
form `10-K` counts (not 10-K/A, not 10-KT). A section is compared only when both years have
it (`ok` or `title`).

**Signals**, model `edgar`, prompt_version `v1`, `ts` = acceptance time (UTC in the JSON,
converted to naive Eastern) + latency, 17:30 on the filing date when the list has no
acceptance time. Value = cosine similarity, so high = unchanged = the predicted outperformer.

| kind | one per | value | meta |
|---|---|---|---|
| `lazy_sim` | 10-K with a predecessor | whole-document cosine | accession, prev_accession, jaccard, words, dlen, filed, report_date |
| `lazy_sim_rf` | same, both years have Item 1A | Risk Factors cosine | the same plus section_status |
| `lazy_sim_mda` | same, both years have Item 7 | MD&A cosine | the same plus section_status |

Item id `<kind>:<cik>:<accession>`; a company with several listed symbols gets one row per
symbol. **Progress table** `textchange_filings` in the same database, one row per 10-K:
status (`scored`, `base` = a company's first 10-K, `no_prev`, `empty` = under 1,000 words,
`not_found`, `no_document`, `error:…`), document bytes, word counts and status per section,
the three cosines, Jaccards and length changes. A filing with a final status is never
fetched again; `error:…` rows are retried on the next run. When a new 10-K arrives its
predecessor is fetched once more to rebuild the comparison (2 requests).

**Run of 2026-12-11** (`--start 2012`, 8 workers): 5,411 CIKs from the candidates file,
3,924 with a 10-K (211 without a cached filing list, 1,276 file no 10-K: funds, foreign
filers). 42,343 10-Ks, 42,486 requests in 97 minutes (7.3/s), 150 GB streamed, nothing
written but the database (signals.db grew by about 107 MB). After one re-run for two
transient errors: 38,112 scored, 3,924 baselines, 307 without a predecessor in range, no
fetch failures, no empty documents. 116,640 signal rows (39,740 `lazy_sim`, 38,282
`lazy_sim_rf`, 38,618 `lazy_sim_mda`) for 3,862 symbols.

| filed | 10-Ks | scored | Item 1A found | Item 7 found |
|---|---|---|---|---|
| 2012 | 1,967 | 6 (baseline year) | 94.2% | 94.7% |
| 2013 | 2,030 | 1,938 | 94.2% | 95.0% |
| 2014 | 2,139 | 2,019 | 94.6% | 95.7% |
| 2015 | 2,271 | 2,119 | 95.1% | 96.3% |
| 2016 | 2,354 | 2,239 | 95.5% | 96.6% |
| 2017 | 2,454 | 2,328 | 95.8% | 96.9% |
| 2018 | 2,575 | 2,439 | 96.1% | 97.2% |
| 2019 | 2,680 | 2,546 | 96.5% | 97.6% |
| 2020 | 2,812 | 2,662 | 96.9% | 97.9% |
| 2021 | 3,074 | 2,802 | 96.7% | 98.3% |
| 2022 | 3,371 | 3,037 | 97.3% | 98.7% |
| 2023 | 3,478 | 3,353 | 97.2% | 98.8% |
| 2024 | 3,576 | 3,442 | 97.5% | 98.9% |
| 2025 | 3,716 | 3,545 | 97.5% | 98.8% |
| 2026 | 3,846 | 3,635 | 97.6% | 98.9% |

Over all years Item 1A: 40,612 `ok`, 214 `title`, 1,133 `short`, 383 `missing` (96.4%
usable); Item 7: 41,039 `ok`, 305 `title`, 824 `short`, 174 `missing` (97.6%).

**Result: no edge here** (event studies of 2026-12-11, quintiles on trailing-365-day
breakpoints, equal-weight benchmark, spread + 5 bps costs). The pre-specified test, whole
document, liquid universe, 60-day hold: top minus bottom quintile −0.24% at day 60, not
monotone; long−short net −1.2%/yr (Sharpe −0.10, NW t −0.4), long−benchmark net −0.3%/yr.
Best of the 24 books looked at (3 signals + the small universe, holds 20/60/120, long−short
and long−benchmark): Risk Factors, 120-day hold, long−benchmark net +3.3%/yr, Sharpe 0.59,
t 2.2, deflated Sharpe 0.68 at 12 trials and 0.57 at 24, under the 0.95 bar.

Limits:

- **Cosine on raw word counts barely moves.** Mean `lazy_sim` is 0.997 and the quintile
  means run from 0.994 to 0.999, so the ranking leans on small differences; boilerplate
  dominates the vectors. The paper also uses 10-Qs (four events a year) and a 1995–2014
  sample; this is 10-Ks only, 2013–2026, almost all after the paper circulated.
- **10-Ks cluster in February and March**, so a 20- or 60-day book holds fewer than 20 names
  on most days of the year; only the 120-day book is populated nearly all year.
- **Survivorship** as everywhere else: today's ticker list. A company that moved to a new
  CIK (a holding-company reorganisation, e.g. XOM here) has only the filings under the
  current CIK.
- **Free-form 10-Ks** (GE since 2018, parts of JPM) have no `Item` headings in the body; the
  title fallback finds some, the rest are `short`/`missing` and get only `lazy_sim`.
- **Section ends** rely on the next `Item` heading at the start of a line: a cross-reference
  that happens to start a line cuts a section short, and a missing next heading lets one run
  long (ETR's Item 1A is 60k words).
- **Exhibit 13**: a 10-K that incorporates MD&A from the annual report exhibit has a `short`
  Item 7; the exhibit is not read.
- Shingle hashes are per process and never stored, so Jaccard cannot be recomputed from the
  database; only the numbers are kept.
