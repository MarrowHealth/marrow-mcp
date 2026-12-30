<img src="https://raw.githubusercontent.com/MarrowHealth/marrow-mcp/main/mcpb/icon.png" alt="Marrow Health" width="72" align="left">

# Marrow Health MCP server (`marrow-mcp`)

[![MarrowHealth/marrow-mcp MCP server](https://glama.ai/mcp/servers/MarrowHealth/marrow-mcp/badges/score.svg)](https://glama.ai/mcp/servers/MarrowHealth/marrow-mcp)

Let your AI agents read your own Apple Health data.

[Marrow](https://marrowhealthapp.com/) is a free iOS app that tracks 178
health data series - 172 Apple Health types plus its own meal diary and
set-by-set weightlifting log. This repo is
its **self-hosted companion server**: one Python file, standard library only,
that keeps a SQLite mirror of your data on hardware you own and serves it over
the Model Context Protocol so agents can query it 24/7, phone in your pocket.

Nothing here talks to a cloud. Data flows phone → your machine, full stop.

![An agent querying Marrow over MCP: sleep and workout data answered from the phone](demo.gif)

## Run it

```sh
pip install "marrow-mcp[qr]"                  # [qr] adds segno, which draws the pairing QR
marrow-server --port 8800 --data ./data       # prints a pairing URL
```

Without `[qr]` the pairing page shows the pairing JSON instead of a code.

or from a clone

```sh
python3 marrow_server.py                      # prints a pairing URL
python3 marrow_server.py --port 8800 --data ./data
```

or with Docker

```sh
MARROW_URL=http://192.168.1.20:8800 docker compose up -d   # this machine's own address
docker compose logs marrow                                  # prints the pairing URL
```

Inside a container the server only sees the container's inner address, so
tell it the address your phone reaches this machine at with `MARROW_URL`
(the same as `--url`). Without it the pairing URL and QR code point at an
address nothing outside Docker can open.

Open the pairing URL on any screen, then in Marrow 1.8.2: **Connects, AI**
on iPhone or **Connects, AI & Exports** on Android, then **Self-hosted, Your
own server, Pair a server**, and scan (iPhone 1.8 and 1.8.1: Connects, AI &
Exports. Before Marrow 1.8: Connects, AI, Server MCP). From then on the app's background pushes keep
the mirror current with the app closed.

### Choosing the address for your phone

The QR uses the advertised server address, which may differ from the address
in your browser. Set it with `--url` or `MARROW_URL` and restart the server.
Use the base address without a pairing link, token or query string.

- On trusted home Wi-Fi, iOS accepts HTTP with a private IPv4 address,
  a `.local` name or a short LAN name, for example `http://192.168.1.20:8800`.
- For Tailscale, use the HTTPS URL from Tailscale Serve. HTTP with a
  100.64.0.0/10 address or a `.ts.net` name will fail on iOS. Use HTTPS
  for public servers, IPv6, `.lan` and `.home.arpa` names too.
- In Docker, use the host address and published port reachable from the phone.
  Loopback on the phone points back to the phone.

Keep the QR, pairing link and tokens private. For support, share only the
address format and error message.

### Upgrading

Stop the old server and start the new one on the same `--data` directory
with the same command line. The tokens in `--data` carry over, so the phone
stays paired and agents keep their token.

From 0.4.5 the server makes `--data` owner-only on start (the folder 0700,
the mirror, raw pushes and token files 0600). The account that runs the
server keeps full access. Under Docker the bind-mounted `./data` on the host
ends up readable by root only, so read it with `sudo` or through the
container.

Upgrading from before 0.3.0: an existing `mirror.sqlite` gains the new
columns on first start. Sets logged by Marrow 1.4 carry a `set_type` (work,
warmup, failure or drop). Warm-ups are still listed but no longer count toward
volume or records, and rows mirrored before the upgrade read as work sets.

## Connect an agent

The server speaks MCP over Streamable HTTP (JSON-RPC 2.0, protocol version
`2025-06-18`), authenticated with a bearer token it generates on first run and
prints alongside the pairing link.

**Claude Code**

```sh
claude mcp add --transport http marrow \
  http://<server-ip>:8800/mcp \
  --header "Authorization: Bearer <mcp token>"
```

**Claude Desktop, one click**

Download [`marrow.mcpb`](https://github.com/MarrowHealth/marrow-mcp/releases/latest/download/marrow.mcpb),
double-click it, and Claude Desktop installs the extension and asks for the
URL and token. No terminal involved. (The bundle is a tiny zero-dependency
bridge in `mcpb/`. It forwards Claude's stdio to your Marrow URL and nothing
else.)

**Claude Desktop (manual), Cursor, or anything using an `mcp.json`**

```json
{
  "mcpServers": {
    "marrow": {
      "type": "http",
      "url": "http://<server-ip>:8800/mcp",
      "headers": { "Authorization": "Bearer <mcp token>" }
    }
  }
}
```

**Check it by hand**

```sh
curl -s http://<server-ip>:8800/mcp \
  -H "Authorization: Bearer <mcp token>" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Tools

Thirteen read tools. The server also carries write tools (log a meal, water,
weight, a workout, lifting sets, sleep, a symptom or a mood, change or remove
a diary entry, undo), and lists them only while writing is allowed for this
connection. In Marrow open Connects, AI (iPhone) or Connects, AI & Exports
(Android), then Self-hosted, Your own server, and check **Writes to Apple
Health** (iPhone) or **Writes to Health Connect** (Android). Earlier versions
may say **Allow AI write** (Marrow 1.7.1 or later, under AI & Exports on
iPhone 1.8 and 1.8.1).

In Marrow 1.8.2 a new connection allows writing by default, subject to the
phone's health permissions. A connection that was read-only or that you
switched off stays that way after updating. Paired does not mean
write-enabled: while the switch or the permission is off, a self-hosted
server serves the reads and nothing an agent can call writes to your health
record.

A write waits on the server until the phone picks it up, which is the next
time Marrow opens or wakes in the background. A self-hosted server cannot
send a push to the phone, so it is not instant. The tool's answer says so,
and `pending_entries` shows what is still waiting.

Four of them answer in the app's own terms, scored against your own trailing
normal with the same math the app's Home page uses (the day itself excluded),
so an agent starts from a read that is already true for you instead of
judging a number against the population:

| Tool | Returns |
|---|---|
| `daily_brief` | One day: each key metric with its value and a phrase (normal for you, above your normal, well below your normal), food and water against your targets, last night's sleep, training done, mood and symptoms, and flags worth mentioning |
| `baselines` | Your own normal per metric: mean and spread over the window, the latest value's z and phrase, the 7-day mean and the 90-day trend per month |
| `what_changed` | The recent days against the period before them: what moved and how notable it is for you, food, training, sleep and bedtime shifts, and streams that started or stopped arriving |
| `data_quality` | What the mirror holds and how fresh it is: per metric the latest day, coverage, cadence, sources and whether it has gone stale, plus diary, sleep and training coverage and when the phone last synced |

The nine raw reads:

| Tool | Returns |
|---|---|
| `health_summary` | Recent days across activity, heart, sleep and nutrition |
| `list_metrics` | Every metric in the mirror, with units and coverage |
| `metric_daily` | Daily values for any metric, up to 400 days |
| `metric_samples` | Raw records with timestamps and source devices |
| `workouts` | Workouts from every source: activity, start, end, duration and source |
| `nutrition_log` | The meal diary: every logged food with full nutrient detail, by day |
| `strength_log` | Every lifting set with its set type and estimated 1RM, per-exercise progression, and volume per muscle group (warm-ups left out) |
| `sleep_log` | Sleep per wake day: bedtime, wake time, hours asleep including naps (each nap listed), minutes per stage |
| `symptoms_and_mood` | Symptoms with their severity, and State of Mind entries with valence, feelings and what they were about |

A fourteenth read, `medications` (the medications and supplements list and
every dose ticked as taken, by day), is listed once the phone sends them.
Marrow 1.8 sends them. Through app 1.7.6 they stayed on the phone.

Every read takes `days` back from the phone's today, or `from` and `to` on
the phone's calendar. `metric_samples` pages with `before` (the start of the
last record you have). Tools with an output schema also answer with
`structuredContent`.

Four prompts come with the server (`how_am_i_doing`, `weekly_review`,
`doctor_prep`, `log_from_text`) and four resources (`marrow://today`,
`marrow://metrics`, `marrow://targets`, `marrow://quality`), for the clients
that show them.

Metric keys: `list_metrics` shows Apple's short names (`active_energy_burned`),
and the tools also accept the app's own keys (`active_energy`,
`heart_rate_variability`), so an agent moved over from the phone keeps its
vocabulary.

Then ask your agent things like *"how did my sleep change once I started
training in the mornings?"* and let it go and look.

## Kits, recipes and the Claude Code plugin

- [kits/](kits/): copy-and-paste setup for Claude Code, Claude Desktop,
  Cursor, OpenClaw and Hermes Agent.
- [recipes/](recipes/): receivers for Marrow's Automations (the app POSTs
  your data to any URL on a schedule, with the app closed): Home Assistant,
  n8n, Google Sheets through Apps Script, InfluxDB.
- [Built with Marrow](https://github.com/MarrowHealth/built-with-marrow):
  complete projects people run on these connections, starting with Body
  Ops, a Grafana dashboard for every kind of data Marrow sends. Submit
  yours there.
- The Claude Code plugin: `/plugin marketplace add MarrowHealth/marrow-mcp`
  then `/plugin install marrow-health@marrow`. It adds the Marrow Connect
  server and four commands (`/marrow-health:how-am-i-doing`, `weekly-review`,
  `doctor-prep`, `log`) plus a skill that knows which tool answers what.

## Why not the built-in Claude or ChatGPT connector?

Both Claude (Pro/Max, US) and ChatGPT now read Apple Health natively. Use them
if that is all you need. They stop where this server starts:

| | Claude / ChatGPT connector | Marrow + this server |
|---|---|---|
| Where it works | The iOS app only | Claude Code, Claude Desktop, Cursor, OpenClaw, Hermes, any MCP client, on any machine |
| When it works | While you are in the chat on the phone | 24/7, phone in your pocket, from your own box |
| What the model sees | Raw HealthKit numbers | Daily values reconciled against Apple's own totals, meal diary, set-by-set lifts |
| Where the data lives | Their cloud, per conversation | SQLite on hardware you own |
| Cost | Subscription | Free, MIT |

**OpenClaw / Hermes / any agent on a home machine.** Point the agent's MCP
config at the server URL with the bearer token, exactly as in the `mcp.json`
block above. Reach it from outside the LAN with `tailscale serve --bg
--https=8800 http://127.0.0.1:8800` and use the tailnet URL. Start the
server with `--host 127.0.0.1` so the plain http port stays off the LAN.

## The other ways in

This server is one of the doors on Marrow's Connects tab, and you do not need it
to give agents access:

1. **This phone** (Local MCP before Marrow 1.8). Marrow runs an MCP server on the iPhone itself at
   `http://<phone-ip>:21212/mcp`, answering while the app is running. Seven of
   the raw reads above, zero extra hardware.
2. **Your own server** (Server MCP before Marrow 1.8). This package: an always-on mirror on your own box.
3. **Automated.** Scheduled pushes to any URL (Home Assistant, n8n, your own
   endpoint).
4. **Manual.** CSV, JSON and GPX files out of the share sheet.

All four are in the free tier. Setup for all of them:
<https://marrowhealthapp.com/guides>.

**Marrow Connect** is the hosted Pro path: Marrow runs the mirror, and
ChatGPT, Claude or Gemini read it with the phone asleep and nothing to run.
It can log for you as well, while Writes to Apple Health or Writes to Health
Connect is on for that connection (Allow AI write in earlier versions), and
it reaches the phone with a push, so an entry lands in seconds.
<https://marrowhealthapp.com/connect>

## Security

- Both servers are built for a LAN or a tailnet. **Do not port-forward this to
  the open internet.** If you need it remotely, front it with
  `tailscale serve`, Caddy, or an equivalent so the transport is HTTPS and the
  device is authenticated before the bearer token is ever presented.
- The server listens on every interface by default so the phone can reach
  it. Behind `tailscale serve` or a reverse proxy on the same machine, start
  it with `--host 127.0.0.1` (or `--bind 127.0.0.1`, or
  `MARROW_HOST=127.0.0.1`) so only the proxy can reach it, and with `--url` set to the proxy's https address so the
  phone pairs through it.
- Two separate tokens live in `--data`: `.app-token` for the phone's pushes and
  `.mcp-token` for agents. Rotating one does not disturb the other. To rotate
  one, stop the server, delete the file and start it again. A new token is
  made, and the phone pairs again (app token) or each agent gets the new one
  (MCP token).
- `--data` is owner-only. It holds your mirror, the raw pushes of the last
  30 days and both tokens. The startup lines print both tokens, so treat the
  server's log the same way.
- Ingest is idempotent and UUID-keyed, so a replayed batch cannot double-count.

## Reading metrics and checking errors

Use `list_metrics` to find the available keys and their coverage.
For daily values, individual samples and baselines, you can also use
`steps`, `HRV` (SDNN), `weight`, `resting HR` or `active calories`.
Split longer periods into consecutive, non-overlapping ranges within each
tool's limit. After enabling writes in Marrow, refresh the client's tools
if it still shows read-only access.

For a temporary breakdown of MCP outcomes, set `MARROW_MCP_COUNT_UNTIL`
before starting the server. Use a Unix timestamp in seconds within the next
72 hours. The default is off. The authenticated `/mcp-counts` endpoint
includes the optional `reliability` array with daily totals by reason.
These totals stay in memory on your own server. They stop growing at the
deadline and disappear on restart. Existing lifetime process counters
continue as before. No results are uploaded.

## Status

Marrow is on the App Store, iOS 17+, and requires Apple Health.
[Get it on the App Store.](https://apps.apple.com/app/id6800819435)

The iOS app is closed source. This server is not, because you should be able to
read anything you are asked to run on your own hardware.

## Registry

Listed in the [official MCP registry](https://registry.modelcontextprotocol.io)
as `tech.skeletonarmy/marrow`, verified by DNS on skeletonarmy.tech.

mcp-name: tech.skeletonarmy/marrow

## Help and policies

- [Agent setup guide](https://marrowhealthapp.com/mcp), the full client-by-client
  walkthrough
- [Support and troubleshooting](https://marrowhealthapp.com/support), or email
  <support@skeletonarmy.tech>
- [Privacy policy](https://marrowhealthapp.com/privacy). Short version: your
  health data stays on your device, this server runs on hardware you own, and
  nothing here reports to us.
- [Terms of use](https://marrowhealthapp.com/terms)

## Licence

MIT. See [LICENSE](LICENSE).
