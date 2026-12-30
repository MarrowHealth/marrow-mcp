# Changelog

Earlier releases are described on the
[GitHub releases page](https://github.com/MarrowHealth/marrow-mcp/releases).

## 0.4.8 (2026-12-30)

- Recognize more metric names and explain date ranges and permissions.
- Support insulin logging only when enabled on a compatible phone.
- Keep existing pairing, tokens and data. Optional local diagnostics stay on your server.

## 0.4.7 (2026-12)

- Daily activity queries skip work for days already verified by the phone.
  Concurrent reads of steps, distance and active energy are faster on large
  histories. Older timestamps and overlapping sources keep interval handling.
- Step totals account for short gaps in regularly spaced device readings.
  Totals may change where a second device counted the same movement.
- Daily summaries can find older totals even when no raw samples remain.
  Daily and sample results include units when known. Ask for sleep hours
  by wake day with `metric_daily` and `sleep_hours`.
- The server explains when the first phone sync is still arriving and
  labels UTC until a phone time offset is available.
- Correcting a meal back to an earlier amount works again. Invalid dates
  in older diary entries no longer stop summaries.

Keep the same data directory and restart with the same command after
updating. Your pairing and write settings stay in place.

## 0.4.6 (2026-12)

A privacy and accuracy update. Nothing changes in how the server is run:
the same command line, the same port (8800), the same data folder and the
same tokens. The phone stays paired and agents keep their token.

### Changed

- Privacy: source and device names in answers to an AI are reduced to a
  known app or device name. A watch or phone you named yourself reads as
  "Apple Watch" or "iPhone", a Garmin model keeps its model name, and
  anything else reads as "Other app". Grouping, edits and overlap still
  use the original source. An agent that matched on an exact device name
  will now see the short name.

### Fixed

- The server tells your AI when a write is waiting for the next sync.
  Open Marrow while connected to pick it up.

- Garmin: a workout pushed directly from Garmin and its copy from the
  health store now count as one workout.
- Activity recorded by more than one source: overlapping activity counts
  once and separate intervals add up, for the totals the app counts this
  way. A day value from the phone still wins.
- Sleep: overlapping recordings of one sleep use the richest source.
  Separate parts from another device, naps included, are kept.
- An infinite or NaN value saved by an older version no longer breaks
  reads. It is left out of day values and totals, the rest is read.
- The pairing page says "Check the server address" and what to set
  (`--url` or `MARROW_URL`) when the advertised address is not one the
  phone can reach.

### Added

- The server sends the Marrow icon and its guide link when an AI app
  connects, so apps that show a server icon no longer show a placeholder.

## 0.4.5 (2026-12)

A security and Docker update, ready for Marrow 1.8. Nothing changes in how
the server is run: the same command line, the same port (8800), the same
data folder and the same tokens. The phone stays paired and agents keep
their token.

**Who should update:** everyone whose server can be reached from more than
their own machine (a home network, a tailnet, a reverse proxy), and every
Docker user.

### Fixed

- A blank `.app-token` or `.mcp-token` file no longer turns off the token
  check. The server now makes a new token in its place.
- The token is checked before a request body is read. Before, anyone who
  could reach the port could make the server hold up to 32 MB per request.
  A refused request now ends its connection.
- Docker: the pairing link and the tokens now show in `docker compose logs`
  while the server runs. They were held back in a buffer before.
- A push with an infinite or NaN number no longer breaks every read of that
  metric. Such a value is left out, the rest of the push lands.
- A diary day that is not a real date (YYYY-MM-DD) is refused.
- Day values from COROS, Ride with GPS, FatSecret and Tanita are read and
  named as soon as the app sends them.
- The read log no longer grows without end when an agent keeps changing
  its name.
- A caller that drops the connection no longer prints a traceback.

### Changed

- The data folder is owner-only: the folder becomes 0700 and the mirror,
  raw pushes and token files 0600 on start. Files an older version left
  readable by other accounts are tightened. The account that runs the
  server keeps full access. Under Docker the bind-mounted `./data` on the
  host is then readable by root only.
- The pairing page is kept out of caches, sends no referrer,
  cannot be framed and shows its pairing details as plain text.
- The bearer scheme is accepted in any letter case (`bearer` or `Bearer`).
- Words follow the Marrow 1.8 menus: Connects, AI & Exports, Self-hosted,
  Your own server, Pair a server. The old path is still given for Marrow
  1.7 and earlier.

### Added

- `--host` (also `--bind`, or the `MARROW_HOST` environment variable) picks
  the address the server listens on. The default is still every interface.
  Use `--host 127.0.0.1` behind `tailscale serve` or a reverse proxy on the
  same machine.
