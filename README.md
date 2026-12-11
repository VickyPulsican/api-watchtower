# API Watchtower

An open-source uptime monitor for public GenesisL1 API nodes (RPC, REST, EVM, WebSocket, gRPC). It checks them **from the
outside**, the way a wallet or dApp would, keeps every result in a local database, and
tells you through Telegram when something goes down and how much of the day's downtime
allowance is left.

Python 3.8+, standard library only (`curl` is used for the gRPC probe). It opens no port
and needs no account except a Telegram bot for alerts.

## Two ways to use it

1. **Personal monitoring for your own nodes (the main use).** Any API provider can run it
   on a small server to watch their own endpoints, keep their own uptime record and get
   Telegram alerts and a daily summary. This is what *Install* and *Alerts* below describe.
2. **Public status page (optional).** The same tool can also watch other operators' public
   endpoints (record only, no alerts) and publish a summary page. See *Observer mode and
   public status page*.

You can use only the first one and ignore the second.

## What it does

1. **Probes.** Every 30 seconds it sends one real request to each endpoint you list
   (RPC, REST, EVM, WebSocket, gRPC).
2. **Decides up or down.** An answer that is wrong, late or stale counts as down. A single
   lost packet does not (see *Rules* below).
3. **Records.** Each result goes into a SQLite file (`probes` table), kept for 130 days.
4. **Counts the budget.** It adds up the downtime of each endpoint per UTC day and compares
   it with the allowance. The allowance follows the daily rule of the
   [GenesisL1 API registry](https://github.com/GenesisL1/api-registry): each endpoint may be
   down for `(1 - target) x 86,400 s`. At the default target of **99.5 %** that is **7:12**
   per endpoint per day, about 3 h 43 min per 31-day month.
5. **Alerts.** It posts to Telegram when an endpoint goes down, comes back, or crosses a
   budget level, and sends a summary once a day.

A node's daily usage is the downtime of its **worst endpoint** that day; its monthly
usage is the sum of those daily figures.

## How many probes

| | |
|---|---|
| Probe cycle | every 30 s (`--interval`) |
| Per endpoint | **2 probes a minute, 120 an hour, 2,880 a day** |
| A node with 5 endpoints | 14,400 probes a day |
| Failed probe | one extra retry after 4 s |
| Two monitors on two machines | each keeps its own count; the figures above are per monitor |

Every probe is one small request. Each result is stored, and each probe is charged for the
time since the previous probe (at most two intervals, 60 s). A 5-minute outage therefore
shows as about 5:00, give or take one interval.

## What it checks

| Kind | Probe | Counts as up when |
|---|---|---|
| `evm` | `eth_blockNumber`, then `eth_getBlockByNumber(latest, true)` over HTTPS | HTTP 200, a block number and a real block |
| `comet` | `/status`, then `/block` | HTTP 200, `catching_up` is false and a block comes back |
| `lcd` | `/cosmos/base/node/v1beta1/status`, then `/cosmos/base/tendermint/v1beta1/blocks/latest` | HTTP 200, a height and a block |
| `wss` | WebSocket upgrade handshake | `101 Switching Protocols` |
| `grpc` | HTTP/2 POST with `application/grpc` | HTTP/2 and status `200` or `415` |

## Request tiers (v1.4)

A block number alone says little about whether a node can really answer. Three tiers:

| Tier | Request | How often | Counts toward the downtime budget |
|---|---|---|---|
| small | block height / status | every cycle (30 s) | yes |
| middle | a whole latest block (`eth_getBlockByNumber(latest, true)`, `/block`, ...) | every cycle, right after the small one | yes: both must pass for the endpoint to be up |
| heavy | `eth_call` that burns about `--heavy-gas` of EVM compute (default 25M) | every `--heavy-interval` (300 s), EVM endpoints only | no: shown separately as "heavy request" |

- The heavy call needs no deployed contract: it sends a tiny counting loop as init code (26 gas per turn), so it
  works on any EVM node and returns nothing. Change the size with `--heavy-gas` (for example 50000000).
- If a node's `eth_call` gas cap or timeout is **lower** than `--heavy-gas`, it answers with a limit error. That
  is shown as **capped** and is not counted as a failure (the operator chose that limit). Any other error is a failure.
- `--heavy own` (default) runs the heavy request against your own endpoints only. `--heavy all` also runs it
  against observed endpoints, which is real load on other operators' nodes: use it only with their consent.
  `--heavy off` disables it.
- Heavy results are stored under the key `node/name#heavy` and exported as `heavy` on each EVM endpoint.
- Changed in v1.4: the middle request also has to pass, so uptime numbers recorded before v1.4 are not
  directly comparable.

## Rules that keep the numbers honest

- A failed probe is retried once (after 4 s) before it counts.
- **Two consecutive failures** are needed before a DOWN alert is sent, so a blip is not an outage.
- A height that does not move for 180 s counts as a failure: a node that answers but has
  stopped importing blocks is not up.
- If the monitor's *own* network or DNS is down, that cycle is skipped and **not** counted
  as node downtime. The monitor checks three public IPs and the resolver to tell.
- HTTP 429 is "throttled" and never counted. HTTP 503 counts as downtime unless you start
  with `--exclude-503`.
- While the monitor itself was off, those minutes are not downtime. The report says how
  much of the day was actually covered.

## What happens next

| Situation | What the monitor does | Alert |
|---|---|---|
| Everything answers | Stores the result, adds no downtime | None. Only the daily summary arrives |
| One probe fails, the retry works | Counts it as up | None |
| A probe fails after its retry | Counts the time as down | None yet, it could be a blip |
| **Two failed cycles in a row** (about a minute) | Counts the downtime and marks the endpoint down | 🔴 DOWN |
| Downtime keeps adding up | Compares with the daily allowance | 🟡 / 🟠 at 25, 50, 75, 90 %, once each |
| The endpoint answers again | Stops counting | ✅ back up, with the downtime and what is left |
| Today's allowance is gone (100 %) | Keeps counting | 🔴 plus `🚩 over budget: this endpoint would be flagged for today` |
| The monitor's own network or DNS is down | Skips the cycle, counts nothing | None |

With two monitors, an outage is real when **both** report it. If only one reports it, look
at that monitor's own connection first.

## Alerts

| Alert | When |
|---|---|
| `🔴 <node> DOWN: evm (HTTP 503), rpc (...)` | An endpoint failed twice in a row |
| `✅ <node> back up: evm (~5:00)` | It recovered. Also shows today's worst endpoint and the month's usage |
| `🟡 <node>: 50% of today's downtime budget used (3:36 / 7:12), left 3:36` | Today's budget crosses 25, 50, 75, 90 and 100 %, once each. At 100 % it adds `🚩 over budget: this endpoint would be flagged for today` |
| `🗓` / `📆` allowance alerts | The month's or the 3-month period's allowance crosses 25 to 100 % |
| `Daily summary` | Shortly after 00:00 UTC: yesterday's table, month to date, 3-month period |

Icons: ✅ under 50 %, 🟡 under 90 %, 🟠 under 100 %, 🔴 100 % or more.
If Telegram is unreachable, alerts are kept (the newest 50) and sent later, marked as delayed.

## Sample messages

Names here are examples. `[probe-1]` is the label from `GL1_TG_PREFIX`.

```
[probe-1] 🔴 RPC-1 DOWN: evm (HTTP 503), rpc (HTTP 503), api (HTTP 503)

[probe-1] ✅ RPC-1: 25% of today's downtime budget used (1:48 / 7:12), left 5:24

[probe-1] ✅ RPC-1 back up: evm (~2:00), rpc (~2:00), api (~2:00)
Today worst endpoint: down 2:00 of 7:12, left 5:12
Month: used 9:00 of 223:12, remaining 214:12
```

The daily summary, sent shortly after 00:00 UTC for the day that just ended:

```
[probe-1] Daily summary
📊 2026-12-04 UTC  |  budget per endpoint: 7:12 (99.50% uptime)

✅ RPC-1: worst endpoint 'evm' down 2:00 of 7:12 (28% used), left 5:12
   evm   down   2:00   used  27.8%   probes 2880
   rpc   down   2:00   used  27.8%   probes 2880
   api   down   2:00   used  27.8%   probes 2880
   wss   down   2:00   used  27.8%   probes 2880
   grpc  down   2:00   used  27.8%   probes 2880

✅ RPC-2: worst endpoint 'grpc' down 0:30 of 7:12 (7% used), left 6:42
   evm   down   0:00   used   0.0%   probes 2880
   rpc   down   0:00   used   0.0%   probes 2880
   api   down   0:00   used   0.0%   probes 2880
   wss   down   0:00   used   0.0%   probes 2880
   grpc  down   0:30   used   6.9%   probes 2880

🗓 Dec 2026 (UTC) monthly downtime allowance per node: 223:12 min:sec (0.5% of 31 days)
✅ RPC-1: used 9:00 (4.0%), remaining 214:12
✅ RPC-2: used 0:30 (0.2%), remaining 222:42

📆 3-month period 2026-12-01 → 2027-03-01 (UTC, 90 days): allowance per node 648:00 min:sec (0.5%)
✅ RPC-1: used 9:00 (1.4%), remaining 639:00; day 3/90, at this pace 270:00 by the end (42% of allowance)
✅ RPC-2: used 0:30 (0.1%), remaining 647:30; day 3/90, at this pace 15:00 by the end (2% of allowance)
```

## When an alert arrives

1. **Check it yourself** from another place:
   ```bash
   curl -s -o /dev/null -w "%{http_code}\n" https://rpc.example.org/status
   ```
2. **Look at the other monitor.** Both reporting means a real outage.
3. **On the server:** is the node running and synced (`systemctl status`, `journalctl -u <node>`), is the reverse proxy up (Caddy or nginx), is the disk full, did a restart just happen?
4. **Fix it, then watch the ✅ back up message.** It shows how much of today's allowance is left.
5. **Plan around the allowance.** At 99.5 % an endpoint has 7:12 a day. A planned restart or upgrade uses it, so do not stack them on the same day.

## Install

You need a Linux machine with Python 3.8+ and `curl`, and a Telegram bot token and chat id
(create a bot with @BotFather, add it to your chat, read the chat id).

```bash
sudo install -d /opt/api-watchtower
sudo install -m 755 api_watchtower.py /opt/api-watchtower/api_watchtower.py
sudo install -m 644 endpoints.example.json /opt/api-watchtower/endpoints.json
sudoedit /opt/api-watchtower/endpoints.json   # your endpoints (see "Your endpoints")

sudo install -m 600 api-watchtower.env.example /etc/api-watchtower.env
sudoedit /etc/api-watchtower.env           # token, chat id, label

sudo install -m 644 api-watchtower.service /etc/systemd/system/api-watchtower.service
sudo systemctl daemon-reload
sudo systemctl enable --now api-watchtower
journalctl -fu api-watchtower
```

History is stored in `/var/lib/api-watchtower/probes.sqlite3`.
With no token set, alerts are printed to the log instead of sent.

## Your endpoints

The script has no built-in list: you tell it what to watch with `--endpoints FILE`
(the service file already points at `/opt/api-watchtower/endpoints.json`). Start from
`endpoints.example.json`.

Each row is `[node, name, kind, url]`, with `kind` one of `evm`, `comet`, `lcd`, `wss`, `grpc`.
Alerts and budgets are grouped by `node`. After editing the file run
`sudo systemctl restart api-watchtower`.

## Observer mode and public status page (v1.3)

Besides your own nodes, the tool can watch **other operators' public endpoints** (for example the ones listed on Chainlist for chain 29) and publish what it measured.

- `--observe observed.json` lists the other endpoints (same format as `--endpoints`, see `observed.example.json`). `--observe-url URL` reads the same kind of list from a public URL and re-reads it every 10 minutes, so a new operator needs no restart. This repository's own public list is `listed-endpoints.json`. Listed hosts must resolve to public addresses (loopback and private addresses are refused), and if the URL cannot be fetched the last good copy is used.
- They are probed every 30 s by default (`--observe-interval`), the same 2 probes per minute as your own nodes, with the same small and middle request as your own nodes (see request tiers below).
- Observed endpoints are **record only**: no Telegram alerts, no budget messages. Alerts stay for your own nodes.
- `export` turns the recorded data into `status.json`; the pages in `web/` show it: **Summary** (`index.html`, the budget table) and **Endpoints** (`endpoints.html`, 30-day bars, stage badge, age of the last probe).

```
python3 api_watchtower.py run    --endpoints endpoints.json --observe-url https://raw.githubusercontent.com/VickyPulsican/api-watchtower/main/listed-endpoints.json
python3 api_watchtower.py export --endpoints endpoints.json --observe-url https://raw.githubusercontent.com/VickyPulsican/api-watchtower/main/listed-endpoints.json --out web/status.json
```

Run `export` every 10 minutes (cron or a systemd timer; probing never stops in between, the page only shows data up to the last export, and each endpoint shows how old its last probe is) and serve the `web/` folder from any static host (GitHub Pages, nginx, ...). `publish_pages.sh` pushes the pages to a `gh-pages` branch for GitHub Pages (needs a deploy key with write access). `--probe-name` sets the label shown for this probe.

**Downtime budget summary.** `status.json` and the page judge every node (and every endpoint in the JSON) against its downtime allowance for four windows, all in UTC:

| Window | Allowance |
|---|---|
| Today | `(1 - target) x 86400 s` (7:12 at 99.5%) |
| Last 7 days | the same share of 7 days |
| This month | the same share of the month (`--month-budget-minutes` overrides it) |
| Long period | the same share of 3 months (`--period-months`, `--period-start`) |

Each cell shows downtime used, the allowance, the percentage used, how many days were monitored, and how many days were *flagged* (over the daily budget). Status is `within` or `exceeded`; a window with no recorded day says `no data`. As in the alert bot, a node's day is as bad as its worst endpoint that day, and time the monitor did not observe is not counted as downtime. For windows that are still running, `within` means "so far".

### Add your endpoints (for operators)

Open an issue with the form **Add, update or remove my endpoints**: operator name, your public endpoints (types `evm`, `comet`, `lcd`, `wss`, `grpc`), a contact, and the agreement that they are probed every 30 seconds and the results are published. To prove the endpoints are yours, put a file at `https://YOUR-HOST/.well-known/api-watchtower.txt` with the line `watchtower-owner=YOUR-GITHUB-NAME` and name the host in the issue. After a check, your endpoints are added to `listed-endpoints.json` and appear on the page within about 10 minutes. To be removed, open an issue with the same form; it is done the same day. Endpoints that were already public on Chainlist may be listed without a request, and are removed on request. Only public hosts are accepted.

**Stages** (per endpoint, a node shows its lowest stage). A day counts only when at least 20 h of it were monitored. A day is *flagged* when its downtime is above the budget (0.5% by default, `--threshold`).

| Stage | Rule |
|---|---|
| Listed | seen, fewer than 7 monitored days |
| Verified | at least 7 monitored days |
| Reliable | at least 14 monitored days, 30-day uptime at least 99%, no flagged day in the last 7 days |
| Preferred | at least 28 monitored days, 30-day uptime at least 99.9%, no flagged day in the last 30 days |

Be fair when you publish other people's numbers: say how you measure (this README), keep the raw data, probe lightly, and treat one probe location as one opinion. A second independent probe running the same tool makes the result stronger.

## Reports

```bash
python3 api_watchtower.py report --endpoints endpoints.json --db /var/lib/api-watchtower/probes.sqlite3
python3 api_watchtower.py report --history --endpoints endpoints.json --db ...    # plus every day of the month
python3 api_watchtower.py report --day 2026-12-05 --endpoints endpoints.json --db ...
```

A report shows today's usage per endpoint, the month to date, and the 3-month period with
a projection of where it will end at the current pace.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--threshold` | `0.995` | Daily uptime target (`0.99` gives 14:24 per day) |
| `--interval` | `30` | Seconds between probe cycles |
| `--stall-seconds` | `180` | Height must advance within this time |
| `--timeout` | `10` | Seconds per probe |
| `--retries`, `--retry-delay` | `1`, `4.0` | Re-probe a failure before counting it |
| `--exclude-503` | off | Treat HTTP 503 as throttled |
| `--endpoints FILE` | required | JSON file of endpoints |
| `--db FILE` | `~/api_watchtower.sqlite3` | SQLite history |
| `--month-budget-minutes` | derived | Override the monthly allowance |
| `--period-months`, `--period-start` | `3`, first data day | Long-period allowance |
| `--once` | off | One cycle, then exit |

## Use two independent probes

One monitor can be wrong when *its own* connection is the problem. Run it on two machines
in different places, each with its own label in `GL1_TG_PREFIX` (`[probe-1]`, `[probe-2]`),
posting to the same chat. An outage is real when both agree. Planned maintenance, such as a
network upgrade, will show up on both and use part of the budget, so plan it.

## Security

- The Telegram token lives only in `/etc/api-watchtower.env` (mode `600`). It is read from the
  environment; nothing is hard-coded and nothing is committed.
- The monitor only makes outbound requests. It opens no port.
- If a token is ever committed by mistake, revoke it with @BotFather and make a new one.
  Deleting the file is not enough, the repository history keeps it.

## Troubleshooting

| Problem | Check |
|---|---|
| No alerts arrive | `journalctl -u api-watchtower` for `telegram send failed`; token and chat id in the env file; the bot is in the chat |
| An endpoint is always down | Open its URL from the machine with `curl`; wrong `kind`; a firewall blocking the monitor's IP |
| gRPC always fails | `curl --http2` must be installed and the server must speak HTTP/2 |
| `monitor network down` in the log | The monitor's own connection is broken; cycles are skipped on purpose |
| Report says the monitor covered only X % of the day | The service was stopped or restarted; those gaps are not counted as downtime |
