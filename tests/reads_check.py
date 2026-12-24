#!/usr/bin/env python3
"""GET /reads: when each AI last read this server, for the Marrow app.

The app (1.7.8) shows a Your server connection as connected only once its
AI has really read here. The server notes the client name an AI gives at
initialize and the time of its last tool call, nothing else, and shows them
to the app token only. A server without /reads answers 404 and the app
keeps saying "Server running" for it.

    python3 tests/reads_check.py
"""
import base64
import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for where in (ROOT / "server" / "selfhost", ROOT):
    if (where / "marrow_server.py").exists():
        sys.path.insert(0, str(where))
import marrow_server as ms  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    if not ok:
        failures += 1
        print(f"  FAIL {name} {detail}")


def http(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"{}")
        except ValueError:
            return e.code, {}


tmp = Path(tempfile.mkdtemp(prefix="marrow-reads-"))
mirror = ms.Mirror(tmp)
log = ms.ReadLog(tmp / ".mcp-reads.json")
srv = ThreadingHTTPServer(("127.0.0.1", 0),
                          ms.make_handler(mirror, "apptok", "mcptok", {}, log))
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"
app = {"X-HealthBridge-Token": "apptok"}
ai = {"Authorization": "Bearer mcptok"}

code, r = http("GET", base + "/reads", None, app)
check("nothing read yet", code == 200 and r == {"clients": {}, "last": None}, str(r))
check("/reads needs the app token", http("GET", base + "/reads")[0] == 401)
check("the MCP token does not open /reads", http("GET", base + "/reads", None, ai)[0] == 401)

http("POST", base + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"clientInfo": {"name": "zed"}}},
     {"Authorization": "Bearer wrong"})
check("a refused call notes nothing", http("GET", base + "/reads", None, app)[1]["clients"] == {})

_, init = http("POST", base + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {"protocolVersion": ms.PROTOCOL_VERSION,
                                                 "clientInfo": {"name": "Zed", "version": "0.190"}}}, ai)
info = init["result"]["serverInfo"]
icon = (info.get("icons") or [{}])[0]
png = base64.b64decode(icon.get("src", "").partition("base64,")[2])
check("initialize carries the Marrow icon as an inline 96 px PNG",
      len(info.get("icons", [])) == 1 and icon.get("src", "").startswith("data:image/png;base64,")
      and icon.get("mimeType") == "image/png" and icon.get("sizes") == ["96x96"]
      and png[:8] == b"\x89PNG\r\n\x1a\n" and int.from_bytes(png[16:20], "big") == 96
      and int.from_bytes(png[20:24], "big") == 96 and info.get("websiteUrl") == "https://marrowhealthapp.com/mcp",
      str({k: v for k, v in info.items() if k != "icons"}))
r = http("GET", base + "/reads", None, app)[1]
check("initialize notes the client by name", set(r["clients"]) == {"Zed"} and r["last"], str(r))

http("POST", base + "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                             "params": {"name": "list_metrics", "arguments": {}}}, ai)
r2 = http("GET", base + "/reads", None, app)[1]
check("a tool call moves the last read", r2["last"] is not None and r2["last"] >= r["last"], str(r2))
raw = json.dumps(r2)
check("only names and times, no tool or data", "list_metrics" not in raw and "0.190" not in raw, raw)
srv.shutdown()

again = ms.ReadLog(tmp / ".mcp-reads.json")
check("a restart keeps them", set(again.snapshot()["clients"]) == {"Zed"}, str(again.snapshot()))

cap = ms.ReadLog()
for i in range(ms.ReadLog.MAX_CLIENTS + 5):
    cap.note(f"client-{i}", now=1000 + i)
cap.note("x" * 500)
snap = cap.snapshot()["clients"]
check("at most MAX_CLIENTS names, the oldest go",
      len(snap) == ms.ReadLog.MAX_CLIENTS and "client-0" not in snap, str(len(snap)))
check("a long name is cut", all(len(k) <= ms.ReadLog.NAME_MAX for k in snap))
check("a client with no name still counts as a read",
      ms.ReadLog.client_name({}) == "" and ms.ReadLog.client_name({"clientInfo": {"name": 5}}) == "")

# An older caller that passes no log still serves, with reads in memory.
old = ThreadingHTTPServer(("127.0.0.1", 0), ms.make_handler(ms.Mirror(tmp / "old"), "a", "m", {}))
threading.Thread(target=old.serve_forever, daemon=True).start()
ob = f"http://127.0.0.1:{old.server_address[1]}"
check("make_handler without a log still answers /reads",
      http("GET", ob + "/reads", None, {"X-HealthBridge-Token": "a"})[0] == 200)
old.shutdown()

if failures:
    print(f"FAIL (reads): {failures}")
    sys.exit(1)
print("PASS (reads): names and times only, app token only, kept across restarts")
