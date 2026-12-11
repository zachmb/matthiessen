# Onboarding: your first strategy

Welcome. Here's how you go from an idea to trading it with firm money.

## 1. Set up

```sh
git clone <the strategies repo you were added to>
cd matthiessen/engine
python3 -m mtc.cli synth        # sample data
python3 -m mtc.cli backtest     # make sure everything runs
```

You also get:
- a login on the research Mac minis (over Tailscale; a founder will send the invite)
- a personal key for the local AI models (`MTC_LLM_URL`, `MTC_LLM_KEY`, see `mtc/llm.py`)

## 2. Write a strategy

A strategy is one class. It sees each new bar and returns the positions it wants.

```python
from mtc.strategy import Strategy

class MyIdea(Strategy):
    def on_bar(self, bar, ctx):
        closes = ctx.history(bar.symbol, 20)       # last 20 closes, oldest first
        if len(closes) < 20:
            return None                             # not enough data yet: do nothing
        if closes[-1] < min(closes[:-1]):
            return {bar.symbol: 50}                 # want to be long 50
        return {bar.symbol: 0}                      # otherwise flat
```

Rules:
- Return target **positions**, not orders. The gateway works out the trades.
- Return `None` (or leave a symbol out) to keep your current position.
- Use only `bar` and `ctx`. No network calls, no reading files, no API keys.
- Read parameters from `self.params`, so they live in the config, not the code.
- Don't use future data. `ctx.history` only ever contains bars up to now.

See `strategies/examples/` for two complete examples.

## 3. Register it

Add a block to `config/allocations.toml`:

```toml
[strategy.yourname-myidea]
path = "strategies.yourname.myidea:MyIdea"
owner = "your-github-username"
stage = "backtest"
symbols = ["AAA"]
params = { size = 50 }
limits = { max_position = 50, max_order_qty = 50, max_gross = 10000, daily_loss_limit = 300 }
```

## 4. Backtest honestly

```sh
python3 -m mtc.cli backtest -s yourname-myidea
python3 -m mtc.cli backtest -s yourname-myidea --start 2026-01-01   # hold-out period
```

Read [Statistics & Overfitting](https://matthtc.com/statistics.html) first. Count every
variant you tried. A Sharpe of 2 from the best of 50 tries is probably nothing.

## 5. Paper, then live

Open a pull request moving your strategy to `stage = "paper"`. Once it has run in paper for a
few weeks:

```sh
python3 -m mtc.cli review yourname-myidea
```

If it passes, open a PR moving it to `live` with a small allocation. A founder reviews the
results with you. Strategies that keep tracking their paper results get more capital.

## Money

You never put in your own money. Live strategies earn their owner a share of net profit above
the strategy's previous high-water mark, as set out in your written agreement.
