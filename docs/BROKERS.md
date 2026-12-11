# Connecting a real broker or exchange

Live trading needs one adapter class implementing `mtc.brokers.base.Broker`:

```python
from mtc.brokers.base import Broker

class MyVenue(Broker):
    name = "myvenue"
    live = True                      # required: the engine refuses live mode otherwise

    def __init__(self):
        key = os.environ["MYVENUE_KEY"]       # from the production box's environment only
        ...

    def submit(self, order):          # send, don't wait for the fill
        ...

    def on_bar(self, bar):            # return fills since the last call (poll or drain a websocket queue)
        ...

    def cancel(self, order_id): ...
    def positions(self): ...          # venue's view, for reconciliation
```

Run it with:

```sh
MTC_ALLOW_LIVE=1 mtc live --broker mypackage.myvenue:MyVenue
```

## Before the first real dollar

- [ ] The adapter's `submit` maps our order ids to the venue's (use client order ids).
- [ ] On startup it reconciles open orders and positions with the venue and refuses to trade
      if they don't match the ledger.
- [ ] Partial fills become one `Fill` each.
- [ ] Rejections from the venue are recorded as events and alerted.
- [ ] Tested end to end against the venue's paper or sandbox environment.
- [ ] Live limits in `allocations.toml` are small (a few hundred dollars of daily loss).
- [ ] `MTC_DISCORD_WEBHOOK` is set, and someone sees the alerts.
- [ ] The kill switch was tested on the production box.

## Candidate venues

Which one depends on what we trade. All have paper or demo environments:

| Market | Venue | Notes |
|---|---|---|
| US stocks and ETFs | Alpaca, Interactive Brokers | Alpaca is the simplest API; IBKR covers options and futures too. |
| Options, futures | Interactive Brokers | Needs the TWS/Gateway process running on the box. |
| Prediction markets | Kalshi | US-regulated, REST + websocket API, demo environment. |
| Crypto | Coinbase Advanced, Kraken | Check state availability and API key permissions (trade-only, no withdrawals). |
