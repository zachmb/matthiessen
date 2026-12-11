# AI signals: news in, numbers out

Strategies can trade on text (news, filings, anything) scored by the local models running on
the Mac minis. The code is in `engine/mtc/signals/`.

```
Alpaca news / JSONL  ──▶  signal store (SQLite)  ──▶  local model scores each item  ──▶  ctx.signals() in strategies
   signals-fetch            state/signals.db            signals-score                    signals-backtest / paper / live
   signals-import
```

## 1. Where text comes from

- **Alpaca news.** `mtc signals-fetch --symbols AAPL,MSFT --start 2026-01-01` pulls headlines and
  summaries from Alpaca's news API, using `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` from the
  environment. Re-running only adds new items.
- **Anything else.** Write one JSON object per line with `id`, `ts`, `symbols`, `headline` and
  `body`, then run `mtc signals-import file.jsonl`. Use this for filings, transcripts, Reddit
  posts and so on. Timestamps can carry a timezone (`Z`, `-05:00`). Everything is stored as naive US/Eastern, the same clock as the bars; a timestamp without a zone is taken as Eastern.

## 2. Scoring on the Mac minis

`mtc signals-score` asks the local model endpoint (`MTC_LLM_URL`, see `infra/README.md`) about
each (item, symbol) pair that hasn't been scored yet. The model must answer with JSON only:

```json
{"sentiment": -1..1, "relevance": 0..1, "horizon": "intraday|days|weeks", "reason": "under 15 words"}
```

The stored signal value is `sentiment × relevance`, so an article that barely mentions a stock
counts for little. Scoring handles bad model output gracefully:
- prose around the JSON is ignored
- numbers outside the range are clamped
- garbage answers and timeouts are counted and skipped, so one bad answer never stops the batch

`--workers 4` runs requests in parallel, so several minis (or several models behind LiteLLM)
can work at once. `--model big` picks which model.

## 3. Reproducibility

Every score is stored with its `model` and `prompt_version`, and a pair is never asked twice
for the same model and version. That means:
- backtests are repeatable: the same store gives the same signals
- re-running `signals-score` only scores new items
- comparing models is easy: score with `--model big`, then backtest with `--model big`

**Changing the prompt changes the signal.** Don't edit `PROMPT_V1` in `mtc/signals/score.py`.
Add a `PROMPT_V2`, register it in `PROMPTS`, and score with `--prompt-version v2`. Old scores
stay as they were.

By default strategies see the most recently scored version of each item. Pin one with
`--model` / `--prompt-version` on `signals-backtest` and `signals-show`.

## 4. The availability rule (no lookahead)

A signal is stamped with the time it **could have been acted on**: publish time plus a
latency (`--latency-min`, default 5 minutes) for fetching and scoring. It is never stamped
with the publish time itself.

`ctx.signals(symbol, kind, lookback)` only returns signals stamped at or before the current
bar. So in a backtest:
- a headline published at 15:58 with 5 minutes of latency is not visible on the 16:00 bar
- an order placed because of it fills on the bar after that

`tests/test_signals.py` checks this both ways:
- a signal that knows tomorrow's move, available before it happens, makes money
- the same signal available only after the move makes nothing

If you import text from a source whose timestamps are when it was *written* rather than
*published*, raise the latency.

## 5. Using it in a strategy

```python
from datetime import timedelta
from mtc.strategy import Strategy

class MyNews(Strategy):
    def on_bar(self, bar, ctx):
        sig = ctx.signals(bar.symbol, "news_sentiment", timedelta(hours=24))   # [(ts, value, meta)]
        if len(sig) < 2:
            return {bar.symbol: 0}
        avg = sum(v for _, v, _ in sig) / len(sig)
        return {bar.symbol: round(100 * avg)}
```

`meta` has the model's full answer (`horizon`, `reason`, `headline`). There's a complete toy
example in `strategies/examples/news_sentiment.py`.

## Commands

```sh
mtc signals-fetch --symbols AAPL,MSFT --start 2026-01-01 [--end 2026-06-30]
mtc signals-import my-text.jsonl
mtc signals-score [--model default] [--prompt-version v1] [--workers 4] [--latency-min 5] [--symbols AAPL] [--limit 500]
mtc signals-show AAPL [--days 7] [--end 2026-06-30]
mtc signals-backtest [-s NAME] [--data data/bars] [--start ...] [--end ...] [--model ...]
```

All of them take `--signals-db PATH` (default `state/signals.db`).
