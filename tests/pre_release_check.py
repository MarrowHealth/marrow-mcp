#!/usr/bin/env python3
"""Review fixes before the app's 1.8 release, with made-up data.

    python3 tests/pre_release_check.py
"""
import json
import os
import socket
import stat
import sys
import tempfile
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import marrow_server as ms  # noqa: E402

failures = 0


def check(name, ok):
    global failures
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        failures += 1


def tokens():
    d = Path(tempfile.mkdtemp())
    empty = d / ".app-token"
    empty.write_text("  \n")
    tok = ms.load_token(empty)
    check("tokens: a blank token file gets a new token", len(tok) >= 20)
    check("tokens: and it is saved", empty.read_text().strip() == tok)
    check("tokens: an empty expected token matches nothing",
          not ms.same_secret("", "") and not ms.same_secret("x", ""))
    fresh = d / ".mcp-token"
    ms.load_token(fresh)
    check("tokens: a new token file is owner-only",
          stat.S_IMODE(fresh.stat().st_mode) == 0o600)
    loose = d / ".old-token"
    loose.write_text("abc123")
    os.chmod(loose, 0o644)
    check("tokens: an existing token keeps its value",
          ms.load_token(loose) == "abc123")
    check("tokens: and is made owner-only",
          stat.S_IMODE(loose.stat().st_mode) == 0o600)


tokens()


def serve():
    d = Path(tempfile.mkdtemp())
    app, mcp = ms.load_token(d / ".app-token"), ms.load_token(d / ".mcp-token")
    mirror = ms.Mirror(d)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ms.make_handler(
        mirror, app, mcp, {"url": "http://127.0.0.1", "token": app, "name": "t"}))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1], app, mcp, mirror


SRV, PORT, APP, MCP, MIRROR = serve()


def post(path, body, headers):
    c = HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request("POST", path, body=body if isinstance(body, (str, bytes)) else json.dumps(body),
              headers=headers)
    r = c.getresponse()
    out = r.read()
    c.close()
    return r.status, out


def body_after_auth():
    for path in ("/ingest", "/mcp"):
        s = socket.create_connection(("127.0.0.1", PORT))
        s.settimeout(3)
        s.sendall(f"POST {path} HTTP/1.1\r\nHost: x\r\n"
                  "Content-Length: 30000000\r\n\r\n".encode())
        try:
            head = s.recv(100)
        except socket.timeout:
            head = b""
        s.close()
        check(f"auth first: {path} answers 401 without waiting for the body",
              head.startswith(b"HTTP/1.1 401"))
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    check("auth first: a lower-case bearer scheme is accepted",
          post("/mcp", ping, {"Authorization": "bearer " + MCP})[0] == 200)
    check("auth first: a wrong token is still refused",
          post("/mcp", ping, {"Authorization": "Bearer x" + MCP})[0] == 401)
    check("auth first: the phone's push still lands",
          post("/ping", "{}", {"X-HealthBridge-Token": APP})[0] == 200)


body_after_auth()


def finite_and_days():
    A = {"X-HealthBridge-Token": APP, "Content-Type": "application/json"}
    sample = ('{"stream":"resting_hr","hk_type":"HKQuantityTypeIdentifierRestingHeartRate",'
              '"tz_offset_seconds":0,"added":[{"uuid":"inf-%d","start":"2026-12-02T10:00:00Z",'
              '"end":"2026-12-02T10:00:00Z","value":%s}]}')
    for i, raw in enumerate(("1e999", "Infinity", "-Infinity", "NaN")):
        st, out = post("/ingest", sample % (i, raw), A)
        check(f"finite: a sample of {raw} is answered and left out",
              st == 200 and json.loads(out)["ignored"] == 1)
    post("/ingest", '{"stream":"daily_series","type":"resting_heart_rate",'
                    '"days":{"2026-12-01":Infinity,"2026-12-03":60}}', A)
    post("/ingest", '{"stream":"diary_day","day":"2026-12-02","entries":'
                    '[{"id":"e-inf","name":"x","kcal":1e999,"extra":{"a":NaN}}]}', A)
    post("/ingest", '{"stream":"strength_session","session":{"id":"s-inf"},"sets":'
                    '[{"id":"set-inf","exercise":"Squat","weight":Infinity,"reps":5,'
                    '"done_at":"2026-12-02T10:00:00Z"}]}', A)
    check("finite: a finite sample still lands",
          json.loads(post("/ingest", sample % (9, "61"), A)[1])["added"] == 1)
    for tool, args in (("metric_daily", {"metric": "resting_heart_rate", "days": 400}),
                       ("metric_samples", {"metric": "resting_heart_rate", "days": 400}),
                       ("nutrition_log", {"days": 400}),
                       ("strength_log", {"days": 400}),
                       ("list_metrics", {})):
        out = ms.call_tool(MIRROR, tool, args)
        try:
            json.dumps(out, allow_nan=False)
            ok = True
        except ValueError:
            ok = False
        check(f"finite: {tool} answers valid JSON", ok)
    days = ms.call_tool(MIRROR, "metric_daily", {"metric": "resting_heart_rate", "days": 400})
    check("finite: the finite day value is kept", "2026-12-03" in json.dumps(days))
    check("days: a diary day that is not a date is refused",
          post("/ingest", {"stream": "diary_day", "day": "not-a-day",
                           "entries": [{"id": "e1", "kcal": 5}]}, A)[0] == 400)
    check("days: a real diary day still lands",
          post("/ingest", {"stream": "diary_day", "day": "2026-12-01",
                           "entries": [{"id": "e1", "kcal": 5}]}, A)[0] == 200)


finite_and_days()

if failures:
    print(f"FAIL (pre-release): {failures} failures")
    sys.exit(1)
print("PASS (pre-release): review fixes hold")
