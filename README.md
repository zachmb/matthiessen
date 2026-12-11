# Matthiessen Trading Company

Everything for [matthtc.com](https://matthtc.com) and the trading engine behind it.

```
site/      the website (static HTML, deployed to Vercel)
engine/    the trading engine: strategy runtime, risk gateway, paper broker, ledger, payouts
infra/     setting up the Mac mini cluster: production box, access, local AI endpoint
docs/      how it all works, for members and for founders
```

## How trading works here

```
 member strategy ──targets──▶ gateway ──orders──▶ risk checks ──▶ broker (paper or live)
  (on_bar → {sym: qty})          │                    │                     │
                                 └──────── ledger (every order, fill, halt, payout) ◀──┘
```

- A **strategy** only says what positions it wants. It never places orders or sees API keys.
- The **gateway** is the only thing that talks to a broker. It turns targets into orders and
  runs every order through **risk checks**: position, order size, exposure, price band, rate,
  daily loss limit, firm loss limit, kill switch.
- **Backtest, paper and live run the same code.** Only the data feed and the broker change.
- Strategies move **backtest → paper → live** by an edit to `engine/config/allocations.toml`,
  approved by a founder in review.
- Members whose strategies run live get a **share of profits above a high-water mark**.

## Quick start

```sh
cd engine
python3 -m mtc.cli synth          # sample data in data/bars
python3 -m mtc.cli backtest       # run every strategy over it
python3 -m mtc.cli paper          # paper-trade the paper/live-stage ones (resumable)
python3 -m mtc.cli report         # positions, P&L, halts
python3 -m mtc.cli review ou-reversion-example
python3 -m unittest discover -s tests -t .
```

Python 3.11+, no dependencies. `pip install -e engine` gives you the `mtc` command.

## Docs

- [Architecture](docs/ARCHITECTURE.md)
- [Onboarding: writing your first strategy](docs/ONBOARDING.md)
- [Operations: promoting, halting, payouts](docs/OPERATIONS.md)
- [Connecting a real broker](docs/BROKERS.md)
- [Cluster setup](infra/README.md)
- [Things to settle with a lawyer before paying anyone](docs/LEGAL-CHECKLIST.md)

## Website

Pages are plain HTML in `site/`. Shared header, footer and the Research page are generated:
edit `site/tools/gen.py` (or `research_page.py`, `pitch.html`), then

```sh
python3 site/tools/gen.py
cd site && vercel deploy --prod --yes --scope deo-favente-corp
```

## This repo is public

Keep it to the framework. **Never commit** API keys, account numbers, real strategies, real
ledgers (`state/`) or member agreements. Real strategies go in a private repo (see
[docs/OPERATIONS.md](docs/OPERATIONS.md)).
