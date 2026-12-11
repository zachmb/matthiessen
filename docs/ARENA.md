# The Arena

A demo-trading game for people who want to join. A recruit signs up with an invite code, gets
$100,000 of pretend money, trades a made-up market, and is ranked on a leaderboard. Founders
use the standings to decide who to talk to.

It lives in `arena/`. Python 3.11+, standard library only (`http.server` + `sqlite3`), plain
HTML/CSS/JS with no CDNs. It imports two things from the engine and changes nothing there:
`mtc.data.synthetic` (price paths) and `mtc.research.stats` (Sharpe, PSR).

## How it works

- **Challenge.** Eight anonymous stocks (Stock A to H) and an index, generated from a secret
  seed. Each stock follows a different process: a steady trend, a momentum stock whose drift
  flips every 30 to 70 days, a mean-reverting one, one with jumps, a cointegrated pair, a
  high-beta stock and a plain random walk. All share a market factor. Which letter gets which
  process is shuffled per challenge.
- **Clock.** The server reveals one trading day every N seconds (252 days at 5 seconds is 21
  minutes). Everyone sees the same day at the same moment. The server never serves a bar past
  the current one; a request for one gets a 403.
- **Orders.** A market order fills at the *next* day's open, half a spread worse, plus
  commission. Limit orders rest until they trade, are cancelled, or the challenge ends. Fills
  are worked out by the clock, never by a client request, so a late or early poll changes
  nothing. If the server was down for a few bars it catches up and fills at the right bars.
- **Limits.** Shorting is allowed. Gross exposure is capped at 2x equity and one stock at 100%
  of equity, checked when the order is placed and again when it fills. Trades that only shrink
  a position always pass. If losses push gross past 3x equity the account is closed out at
  that day's close.
- **Leaderboard.** Ranked by daily Sharpe ratio among players with a minimum number of trades
  and days in the market. It also shows return, max drawdown and PSR. The page explains why
  it is not ranked by return. Other players' positions are hidden until the end.
- **After the end.** The final standings show everyone's positions and equity curve, and a
  table of how each stock was made, with the parameters and the seed.
- **No code upload.** The arena never runs anything a player sends. The "Submit a strategy"
  section tells them to email a GitHub link.

Defaults (per challenge, set at creation): $100,000 cash, 2x gross leverage, 100% of equity per
stock, 5 bps half-spread, 1 bp commission, 5 trades and 10% of the days in the market to be
ranked, 100,000 shares per order, 50 open orders.

## Running a recruiting challenge

From the repo root:

```sh
python3 -m arena create-admin zach            # asks for a password (10+ characters)
python3 -m arena new-challenge --name "Fall 2026 #1" --days 252 --seconds-per-day 5 \
        --start "2026-12-15 19:00"            # local time of the machine
python3 -m arena invite --uses 20 --note "CS 441 info session"
python3 -m arena serve                        # 127.0.0.1:8790, Secure cookies on
python3 -m arena list                         # challenges and invite codes
python3 -m arena set-password USERNAME        # a recruit forgot theirs
```

All commands take `--db PATH` (default `arena/arena.db`, which is git-ignored). For local
testing over plain http add `--insecure-cookies` to `serve`, or the browser will drop the
cookie.

A typical evening:

1. A few days ahead, create the challenge with its start time. It shows as "upcoming" with a
   countdown, so the schedule is announced by the site itself. A short practice challenge
   the day before (`--days 60 --seconds-per-day 2`) lets people learn the screen.
2. Create invite codes. One multi-use code per event is easiest, and the admin page shows
   which code each user came in on. Revoke a code there if it leaks.
3. Recruits sign up, open the challenge and press Join before the start.
4. During the run, `/admin` shows live standings with usernames and positions.
5. When it ends, download the CSV from `/admin`, and send people to the final standings page
   to read how the prices were made.
6. If someone picks an abusive display name, press Disable. They are logged out, cannot log
   in, and vanish from every leaderboard.

Everything above except `create-admin` and `set-password` can also be done from `/admin`.

Founders can join challenges too. Admin accounts show on the board marked "staff" and are
never ranked.

## Deploying

Run it on a Mac mini that is **not** the trading box, under its own macOS user with no admin
rights and no access to the engine's state, keys or ledgers. The arena needs only a copy of
this repo (for `arena/` and `engine/mtc`) and Python.

```sh
# once, as an admin on that Mac
sudo sysadminctl -addUser arena -fullName "Arena" -password -     # standard user, not admin
# then as the arena user
git clone <repo> ~/matthtc && cd ~/matthtc
python3 -m arena create-admin zach
python3 -m arena serve --trust-proxy          # stays on 127.0.0.1:8790
```

Keep it bound to 127.0.0.1. Never forward a router port to it. Put one of these in front, on
the same machine; both terminate TLS, which is why the session cookie is `Secure`:

**Cloudflare Tunnel**

```sh
brew install cloudflared
cloudflared tunnel login
cloudflared tunnel create arena
cloudflared tunnel route dns arena arena.matthtc.com
cloudflared tunnel run --url http://127.0.0.1:8790 arena
```

In the Cloudflare dashboard turn on "Always Use HTTPS", and add a rate-limiting rule on
`/api/login` and `/api/signup` as a second layer. Cloudflare sends the visitor's address in
`CF-Connecting-IP`; `--trust-proxy` makes the arena use it for rate limits.

**Tailscale Funnel**

```sh
tailscale funnel --bg 8790        # https://<machine>.<tailnet>.ts.net
```

Funnel sends `X-Forwarded-For`, which `--trust-proxy` also reads.

Use `--trust-proxy` only when every request arrives through your own tunnel. If the port were
reachable directly, anyone could forge those headers and dodge the per-IP limits. Without the
flag, every visitor appears to come from 127.0.0.1 and shares one per-IP budget.

To keep it running, wrap `serve` in a LaunchAgent for the arena user (`KeepAlive` true,
working directory the repo root) and another for the tunnel.

`AlpacaLiveSource` in `arena/markets.py` is a stub for a later live-quotes mode. It is off
unless `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` are set, and no challenge uses it. Do not
set trading keys on the arena machine. Before showing real-time prices on a public page, read
Alpaca's market data agreement and the exchange display rules; redistribution of real-time
data to the public is restricted, and a delay or a members-only page may be required.

## Backups

Everything is in one SQLite file in WAL mode. Do not copy it with `cp` while the server runs.
Use SQLite's online backup:

```sh
sqlite3 arena/arena.db ".backup '/Users/arena/backups/arena-$(date +%F-%H%M).db'"
```

Run that from cron or a LaunchAgent nightly and right after each challenge, and keep the
copies off the machine. The file holds password hashes, so treat backups as secrets (the CLI
creates the database with mode 600). To restore, stop the server and put a backup in place of
`arena.db`, deleting any `arena.db-wal` and `arena.db-shm` next to it.

## Security model

Assume the whole internet can reach it. What it has to protect: accounts, the fairness of the
game (no future prices, no editing the ledger), and the machine it runs on.

| Threat | What stops it |
|---|---|
| Running attacker code | There is no upload, no template engine, no `eval`, no shell. Inputs are numbers, a symbol from a fixed list, and a few short strings. |
| Seeing future prices | Paths are generated at creation and never leave the server ahead of time. Every read goes through `ReplaySource.bars`, which refuses an index past the clock. The seed and the reveal notes are served only after the end. |
| Trading on a stale price | Fills happen only in the clock tick, at the next bar's open plus spread. |
| Password theft | `hashlib.scrypt` (n=2^14, r=8, p=1), 16-byte salt per user, constant-time compare. An unknown username costs the same time as a wrong password and gives the same message. |
| Password guessing | 8 failed logins per username and 30 per IP in 15 minutes, then 429. At most 4 scrypt runs at once. |
| Invite guessing | Codes are 80 random bits. 20 bad sign-ups per IP per hour. Uses are counted atomically, and a failed sign-up does not burn one. |
| Session theft | Cookie is a random 32-byte token, `HttpOnly`, `SameSite=Lax`, `Secure`, with the `__Host-` prefix. Only its SHA-256 is stored. A new token is issued at login. Sessions last 7 days and die on logout, disable or password reset. |
| CSRF | Every POST needs `X-CSRF-Token`, an HMAC of the cookie under a server secret, including login and sign-up. A POST whose `Origin` is another site is refused. POST bodies must be JSON. |
| XSS | Pages are static files with no user data in them. Data arrives as JSON and is written with `textContent`; no script uses `innerHTML`. CSP is `default-src 'self'` with no inline scripts or styles. Display names allow only letters, digits, space, dot, dash and underscore. |
| SQL injection | Every statement uses `?` parameters. |
| Clickjacking, sniffing, leaks | `X-Frame-Options: DENY`, `frame-ancestors 'none'`, `nosniff`, `Referrer-Policy: no-referrer`, HSTS, `Cache-Control: no-store`. Errors are short JSON, never tracebacks. |
| Flooding | 16 KB body limit, 2 KB URL limit, 20-second socket timeout, 256 connections, 6000 requests per IP per minute, 60 orders per user per minute, 50 open orders. |
| Privilege escalation | Sign-up always creates a plain user. Admins are made only from the CLI. Every `/api/admin/*` call checks the role on the server; `/admin` is a 404 for everyone else. Admins cannot be disabled from the web. |
| Impersonation on the board | Display names are unique ignoring case, spaces and punctuation, and names containing "admin", "staff", "matthiessen" and the like are reserved. |
| Privacy | Stored per user: username, display name, password hash, which invite they used. No email, no IP addresses in the database. Request logs go to stderr with the client IP and path only. |

Known limits, on purpose for v1:

- Rate-limit counters are in memory and reset on restart.
- The per-username lockout lets someone who knows a username keep that user locked out for 15
  minutes at a time. Usernames are not shown publicly (the board shows display names).
- It is a single process with one SQLite file. That is plenty for a few hundred players
  polling once a second. Let the tunnel absorb anything heavier.
- No short-borrow fee, no partial fills, no market impact. A very large order fills in full at
  the open.
- There is no profanity filter; founders disable accounts by hand.
- No self-service password reset, because no email is collected.

## Tests

```sh
cd /path/to/repo && PYTHONPATH=engine python3 -m unittest discover -s arena/tests -t .
```

57 tests: password hashing, sessions and CSRF, invite limits, login rate limits, no future
bars, fills at the next open with spread, leverage and position limits, margin calls,
leaderboard maths, XSS and SQL injection attempts, admin-only endpoints, and an end-to-end run
against a real server on an ephemeral port.

## Link for the careers page

Not added yet. When the arena has a public address, a line like this fits at the end of the
"Here's how it works" paragraph in `site/careers.html`:

```html
<p>Want to show us how you trade? Ask for an invite code to <a href="https://arena.matthtc.com/">the arena</a>, our paper-trading game. It uses pretend money and made-up prices.</p>
```

or, shorter, in the email line: `... and your puzzle answer if you did it. You can also ask
for an invite to <a href="https://arena.matthtc.com/">the arena</a>.`
