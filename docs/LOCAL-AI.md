# Local AI

The firm runs its own language models on the research Mac minis. Research uses those, not a
cloud API: nothing you ask leaves the Tailscale network, it costs nothing per request, and the
same model answers the same way next month.

## What runs where

| Piece | Where | Port | What it does |
|---|---|---|---|
| Model server (`mlx_lm.server` or Ollama) | every research mini | 8080+ (MLX), 11434 (Ollama) | holds a model in memory and answers OpenAI-style requests. No login. |
| Router (LiteLLM) | one research mini | 4000 | one address for everything. Spreads requests across minis, skips a dead one, checks keys. |
| You | laptop or a research mini | | talk to the router only |

Members reach port 4000 and nothing else. The model ports are for the router.

Memory does not pool. Eight 64 GB minis are 512 GB in total, but each model has to fit inside
one mini. What the total buys is *copies*: the same model on four minis answers four times as
many requests at once, which is what the alpha miner and news scoring need.

## Using it

You need two things from a founder: the router address and your key.

```sh
export MTC_LLM_URL=http://research-1:4000/v1
export MTC_LLM_KEY=sk-...            # yours; don't share it or commit it
```

From Python (standard library only, see `engine/mtc/llm.py`):

```python
from mtc import llm
llm.ask("Summarize this filing in three bullets: ...")                  # -> str
llm.ask("...", model="big", temperature=0, max_tokens=400)
llm.ask_json("Score this headline for AAPL", {"sentiment": float, "reason": str})   # -> dict
llm.stats()                                                             # calls, cache hits, tokens/sec
```

Model names are aliases defined in `infra/llm/machines.toml`: `fast` (small, quick), `default`,
`coder`, `big` (slow, best). Ask for the alias, never a specific model, so models can be
swapped without touching your code.

Things worth knowing:

- **Temperature 0 is cached.** The reply is saved on disk (`engine/state/llm-cache`), keyed by
  model, system prompt, prompt, temperature and max tokens. Run the same research twice and you
  get the same answers instantly. Set `MTC_LLM_CACHE=off` to turn it off, or to a directory to
  move it. Anything above temperature 0 is never cached.
- **More than one address:** `MTC_LLM_URLS=http://research-1:4000/v1,http://research-2:4000/v1`
  takes turns between them and moves on if one is down. `MTC_LLM_TIMEOUT` (seconds, default 600)
  and `MTC_LLM_RETRIES` (default 2) control patience.
- **`ask_json`** takes the first `{...}` in the reply, checks the keys and types you asked for,
  and asks once more with "return only JSON" if the model rambled. After that it raises
  `llm.LLMError`. Small models ramble more.

### Other tools

The router speaks the OpenAI API, so anything that lets you set a custom OpenAI-compatible
base URL works: the `openai` Python package (`OpenAI(base_url=..., api_key=...)`), `curl`, and
local coding assistants that support a custom endpoint (editor extensions and terminal agents
usually call the setting "OpenAI-compatible", "custom provider" or "base URL"). Give them the
same URL and key, and model `coder`.

```sh
curl $MTC_LLM_URL/chat/completions -H "Authorization: Bearer $MTC_LLM_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "hello"}]}'
```

Don't paste strategy code or positions into a cloud assistant. The local endpoint exists so
you don't have to.

## Picking models

A 4-bit model needs roughly **0.6 GB per billion parameters**, plus a few GB of working room
that grows with how much text you send. Leave about 8 GB for macOS.

| Mini memory | What fits at 4-bit | Speed to expect (estimate, measure it) |
|---|---|---|
| 16 GB | one 7-8B model (about 5 GB) | 30-60 tokens/sec |
| 32 GB | one 14B, or a 32B with little room to spare (about 20 GB) | 14B: 20-35; 32B: 8-15 |
| 64 GB | one 70B (about 42 GB), or a 32B and a 7B together | 70B: 3-8; 32B: 10-18 |
| 128 GB+ (Studio-class) | a 70B at 8-bit, a 100B+ at 4-bit, or several models at once | depends on the chip more than the size |

Those speeds are guesses from the size of the model and how fast the chip can read memory, not
measurements of our machines. Chip generation, Pro vs base, prompt length and whether two
requests run at once all move them by a factor of two. **Measure**:

```sh
python3 infra/llm/healthcheck.py            # every server: up?, seconds, tokens/sec
python3 infra/llm/healthcheck.py --router   # also through the router with your key
```

Run it twice; the first request after a restart includes loading the model. Write the measured
numbers next to the machine in `machines.toml` as a comment.

Rules of thumb: scoring headlines and extracting fields wants `fast` on many minis (throughput).
Proposing hypotheses wants `default` or `big` (judgement). A bigger model at 4-bit usually
beats a smaller one at 8-bit. Model names go stale within months, so they live in one file.

## Setting it up (founders)

Everything is in `infra/llm/`:

| File | What it is |
|---|---|
| `machines.toml` | the inventory: each mini, its memory, which model aliases it serves, and what each alias means |
| `serve-mlx.sh` | run one model with mlx-lm (one process and port per model) |
| `serve-ollama.sh` | run Ollama and pull the models (one process serves several) |
| `gen_litellm.py` | write `litellm.yaml`, the router config, from the inventory |
| `run-router.sh` | run the router; reads the master key from `/opt/mtc/llm.env` |
| `healthcheck.py` | check every server and print speed; exits 1 if any is down |
| `com.matthiessen.llm-server.plist`, `com.matthiessen.llm-router.plist` | launchd jobs so both survive a reboot |

1. **Edit `machines.toml`.** One `[[machines]]` block per mini. The generator refuses a mini
   whose models need more memory than it has.
2. **On each mini**, start the server. MLX is faster on Apple silicon; Ollama is easier when one
   mini should hold several models.
   ```sh
   LLM_MODEL=mlx-community/Qwen2.5-32B-Instruct-4bit LLM_PORT=8080 infra/llm/serve-mlx.sh
   # or
   LLM_OLLAMA_MODELS="qwen2.5:32b qwen2.5:7b" infra/llm/serve-ollama.sh
   ```
   The first start downloads the model. To keep it running, put the settings in
   `/opt/mtc/llm.env` and install the launchd job (instructions are at the top of the plist).
3. **On the router mini**, put the secret in `/opt/mtc/llm.env` (mode 600, never committed):
   ```sh
   LITELLM_MASTER_KEY=sk-<run: openssl rand -hex 24>
   ```
   then
   ```sh
   python3 infra/llm/gen_litellm.py     # machines.toml -> litellm.yaml
   infra/llm/run-router.sh              # or install com.matthiessen.llm-router.plist
   python3 infra/llm/healthcheck.py --router
   ```
4. **Keys.** With only a master key, everyone shares it. For one key per member and usage per
   person, LiteLLM needs a Postgres database: set `DATABASE_URL` in `llm.env`, uncomment the
   line in the generated config, and create keys with LiteLLM's `/key/generate`.

The same alias on several minis is load-balanced: the router sends each request to the mini
with the fewest in flight, rests a mini that fails twice, and falls back to another alias
(`big` → `default` → `fast`) if a model is entirely unavailable. After any change to the
inventory, regenerate and restart the router.

The model servers have no authentication. They must only be reachable over Tailscale, and the
ACL should let members reach port 4000 only.

## The alpha miner

`mtc alpha-mine` has a local model propose trading signals and tests each one. The model is
good at producing plausible ideas quickly. It is not evidence that any of them work. The
machinery around it exists to keep us honest about that.

```sh
mtc alpha-mine --rounds 5 --per-round 8 --model default --band 500-3000
mtc alpha-eval "rank(-delta(close, 5))"              # test your own formula (it is logged too)
mtc alpha-eval --reference                           # the formula language
mtc alpha-log --top 20                               # what has been tried, and what it's worth
mtc alpha-holdout 37                                 # the one final test of candidate #37
```

**1. The model writes formulas, not code.** A signal is a formula in a small language
(`engine/mtc/research/alpha_dsl.py`): price and volume fields, `+ - * /`, and about twenty
functions such as `ts_mean(x, n)`, `rank(x)`, `ts_corr(x, y, n)`. A formula is parsed and
checked against that list; nothing the model writes is ever executed, so a confused or
manipulated model cannot touch the machine. Every function only looks backwards, so a formula
cannot peek at the future even by accident.

**2. Each round,** the model sees the language, the firm's known factors, and the best and
worst results so far, and proposes new hypotheses. Each needs a formula *and* an economic
rationale: who is on the losing side and why they keep doing it. No rationale, no test.
Formulas that are re-spellings of something already tried are recognized and skipped.

**3. Three periods of data.**

| Period | Dates | Who may look |
|---|---|---|
| Train | start to about 3 years before the end | the miner, as often as it likes |
| Validation | the next 1.5 years | only candidates that pass the train bar (net t ≥ 3, turnover ≤ 150% per rebalance, quintile returns in order), once each |
| Holdout | the last 1.5 years | nobody, until `mtc alpha-holdout` |

The dates are fixed the first time the log is used and stored in it. New data extends the
holdout; it never slides old holdout days into the search.

**4. Everything is logged.** Every proposal, valid or not, from the miner or from
`alpha-eval`, by every member, goes into `state/alpha.db` with its formula, rationale, model,
prompt version and results. The log cannot be pruned through the tool.

### Why the trial count matters

Test 200 worthless formulas and the best one will have a Sharpe ratio around 2 on a few years
of data, from luck alone. A model can propose 200 formulas before lunch. So "the best formula
has a Sharpe of 2" means nothing until you say how many were tried.

The report answers that. It takes the best validation result and computes its **deflated
Sharpe**: the probability that it beats what the best of *N worthless formulas* would show,
where N is every formula in the log, across all rounds and all members. Under 95% means it
cannot be told apart from the luckiest of the junk. It also prints **PBO** once 8 formulas have
been tested: how often the in-sample winner ends up in the bottom half out of sample (see
[RESEARCH.md](RESEARCH.md)).

That is why testing a formula outside the tool, in a notebook, is the one thing not to do. It
is a trial nobody counted, and it makes every number in the report too generous.

### Why the holdout is locked

Validation gets used up. Each time a result on it changes what you try next, it becomes a
little more like training data. The holdout is the only period no decision has touched, so it
is the only honest estimate of what a signal does on new data, and it only stays honest if it
is used once.

`mtc alpha-holdout ID` therefore:

- works only for a candidate that already has a validation result,
- asks you to confirm,
- writes a permanent record of the test (who, when, the result, how many trials came before),
- refuses to test that idea ever again, including the same formula under a new id.

If the holdout result is bad, the idea is dead. Tweaking it and trying again is searching on
the holdout, and after a few rounds of that there is no clean data left for anyone. Every
holdout test anyone runs also makes the next one slightly less convincing, so spend them on
candidates you would actually trade.

The lock is a rule the tool enforces, not cryptography: someone with the price files and a
notebook can go around it. If that worries you, keep the holdout dates out of the shared
price directory altogether and run `alpha-holdout` from a founder's machine.

### An idea still needs a story

Passing every test above is necessary, not sufficient. Before a mined signal goes anywhere
near `mtc review`:

- **Write down the economics yourself.** The model's rationale is a starting point, and models
  write convincing rationales for noise. Who loses money to this trade? Why don't they stop?
  Why hasn't a bigger firm taken it? If you can't answer, treat it as luck.
- **Check it's not an old factor in disguise.** Most price-volume formulas are reversal,
  momentum, low volatility or liquidity. Compare with `mtc factor-test`.
- **Check you can trade it.** High turnover in small stocks looks best on paper and worst in
  real fills. The test charges an estimated spread; it does not charge market impact or
  borrow fees, and the price files only contain companies that still exist.
- **Then** paper trade it like any other strategy. The promotion rules don't change because a
  model had the idea.
