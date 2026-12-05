# API Watchtower

An open-source uptime monitor for public GenesisL1 API nodes (RPC, REST, EVM, WebSocket, gRPC). It checks them **from the
outside**, the way a wallet or dApp would, keeps every result in a local database, and
tells you through Telegram when something goes down and how much of the day's downtime
allowance is left.

Python 3.8+, standard library only (`curl` is used for the gRPC probe). It opens no port
and needs no account except a Telegram bot for alerts.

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

## What it checks

| Kind | Probe | Counts as up when |
|---|---|---|
| `evm` | `eth_blockNumber` over HTTPS | HTTP 200 and a block number |
| `comet` | `/status` | HTTP 200 and `catching_up` is false |
| `lcd` | `/cosmos/base/node/v1beta1/status` | HTTP 200 and a height |
| `wss` | WebSocket upgrade handshake | `101 Switching Protocols` |
| `grpc` | HTTP/2 POST with `application/grpc` | HTTP/2 and status `200` or `415` |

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
