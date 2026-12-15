# Changelog

Earlier releases are described on the
[GitHub releases page](https://github.com/MarrowHealth/marrow-mcp/releases).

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
