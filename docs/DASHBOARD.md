# Dashboard

A web page on the prod box showing every strategy's P&L, positions, how much of its loss limit
and exposure limit it has used, halts, crashes, recent fills, and kill-switch buttons. It reads
the ledgers read-only, so it can never change the books. The only thing it can change is the
kill switch, and only with a token.

```sh
mtc dash                                  # http://127.0.0.1:8787, paper + live ledgers from state/
mtc dash --paper-db state/alpaca-paper.db # point a tab at a different ledger
```

It refreshes every 5 seconds and works on a phone.

## Token

```sh
export MTC_DASH_TOKEN=$(openssl rand -hex 24)   # put it in /opt/mtc/env
```

- With a token set, every API call needs `Authorization: Bearer <token>`. The page asks for it
  once per browser tab.
- With no token, the page is readable but the kill/resume buttons are disabled.
- Kill and resume also post to Discord (`MTC_DISCORD_WEBHOOK`).

## Reaching it from your phone (never from the internet)

The prod box is on Tailscale. Pick one:

**`tailscale serve` (recommended).** Keep the dashboard on localhost and let Tailscale give it
an HTTPS address that only your tailnet can reach:

```sh
mtc dash                                  # binds 127.0.0.1:8787
tailscale serve --bg --https=443 http://127.0.0.1:8787
# then open https://<prod-box-name>.<tailnet>.ts.net on your phone (Tailscale app on)
```

**Bind to the Tailscale IP.**

```sh
mtc dash --host "$(tailscale ip -4)"
```

Plain HTTP over Tailscale is encrypted by WireGuard, but `tailscale serve` also gives you a real
certificate. Either way:
- never bind to `0.0.0.0` or a public IP, and never use `tailscale funnel` for this
- restrict who can reach the prod box in the Tailscale ACL (`infra/tailscale-acl.json`):
  founders only

## Keep it running (launchd)

`/Library/LaunchDaemons/com.matthiessen.dash.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.matthiessen.dash</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string><string>-c</string>
    <string>set -a; source /opt/mtc/env; set +a; cd /opt/mtc/engine; exec .venv/bin/mtc dash --host 127.0.0.1 --port 8787</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/opt/mtc/engine/state/dash.log</string>
  <key>StandardErrorPath</key><string>/opt/mtc/engine/state/dash.log</string>
</dict>
</plist>
```

```sh
sudo launchctl bootstrap system /Library/LaunchDaemons/com.matthiessen.dash.plist
```

## What the numbers mean

| Column | Meaning |
|---|---|
| P&L | Realized + unrealized, net of fees, since the strategy started in this ledger. |
| Today | P&L minus the equity recorded at the end of the previous trading day. "Today" is the ledger's last processed day. |
| Loss limit used | Today's loss as a share of the strategy's `daily_loss_limit`. Red at 90%. |
| Exposure used | Gross position value as a share of `max_gross`. |
| HALTED | The strategy hit its daily loss limit and is stopped until tomorrow. |
| KILLED | Its kill switch file is on. Stays on until someone resumes it. |

P&L comes from the engine's end-of-day mark when that mark covers every fill (shown as "at last
close"), because it values open positions at the real closing price. If there are fills after
the last mark (during the trading day), open positions are valued at their last fill price
instead, which can lag the market until the next close. If the engine ever writes a
`prices(symbol, price)` table to the ledger, the dashboard uses those prices instead.

## API

| Method | Path | |
|---|---|---|
| GET | `/api/summary` | All ledgers: per-strategy numbers, totals, kill status |
| GET | `/api/equity?db=paper&strategy=NAME` | Daily equity `[[day, equity], ...]` |
| GET | `/api/fills?db=paper&limit=50` | Most recent fills (optional `strategy=`) |
| GET | `/api/events?db=paper&limit=50` | Halts, crashes, rejections, reconcile problems |
| POST | `/api/kill` | `{"strategy": "NAME", "reason": "..."}`; omit `strategy` to stop everything |
| POST | `/api/unkill` | `{"strategy": "NAME"}`; omit to clear the firm-wide kill switch |
