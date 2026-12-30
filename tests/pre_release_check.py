#!/usr/bin/env python3
"""Review fixes before the app's 1.8 release, with made-up data. The same
file runs in the marrow-mcp package and in the app repo (server/selfhost).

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
for where in (ROOT / "server" / "selfhost", ROOT):
    if (where / "marrow_server.py").exists():
        sys.path.insert(0, str(where))
import marrow_server as ms  # noqa: E402

if __name__ == "__main__":
    import subprocess
    subprocess.run([sys.executable, str(ROOT / "tests/rc608_mcp.py")], check=True)
    from pairing_check import check as check_pairing
    check_pairing()
    for name in ("test_launch.py", "test_metric_values.py", "test_dialogue.py", "test_continuity.py",
                 "activity_reads_check.py", "mcp_reliability_check.py", "insulin_191_check.py",
                 "deploy_script_check.py", "release_048_check.py", "path_help_check.py"):
        subprocess.run([sys.executable, str(ROOT / "tests" / name)], check=True)
    subprocess.run(["node", str(ROOT / "tests/recipes_check.js")], check=True)
    from webhook_receipts_check import check as check_receipts
    check_receipts()
    from connection_integrity_check import check as check_connections
    with tempfile.TemporaryDirectory() as folder:
        check_connections(folder)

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

def startup():
    base = Path(tempfile.mkdtemp())
    old = base / "data"
    old.mkdir(mode=0o755)
    (old / "mirror.sqlite").write_text("")
    (old / "staging").mkdir(mode=0o755)
    (old / "staging" / "2026-12-01.jsonl").write_text("{}")
    for f in (old / "mirror.sqlite", old / "staging" / "2026-12-01.jsonl"):
        os.chmod(f, 0o644)
    os.chmod(old, 0o755)
    keep = os.umask(0o022)
    try:
        data = ms.private_data_dir(old)
        mode = lambda p: stat.S_IMODE(p.stat().st_mode)  # noqa: E731
        check("data: the folder is owner-only", mode(data) == 0o700)
        check("data: an older mirror readable by others is tightened",
              mode(data / "mirror.sqlite") == 0o600
              and mode(data / "staging") == 0o700
              and mode(data / "staging" / "2026-12-01.jsonl") == 0o600)
        ms.Mirror(data)
        new = data / "staging" / "2026-12-02.jsonl"
        new.write_text("{}")
        check("data: a file made after start is owner-only", mode(new) == 0o600)
        fresh = ms.private_data_dir(base / "fresh" / "data")
        check("data: a new folder is made owner-only", mode(fresh) == 0o700)
    finally:
        os.umask(keep)
    env = os.environ.pop("MARROW_HOST", None)
    try:
        check("host: every interface by default, so the phone can reach it",
              ms.parse_args([]).host == "0.0.0.0")
        check("host: --host 127.0.0.1 listens on loopback only",
              ms.parse_args(["--host", "127.0.0.1"]).host == "127.0.0.1")
        check("host: --bind is the same option (the app repo's name for it)",
              ms.parse_args(["--bind", "127.0.0.1"]).host == "127.0.0.1"
              and ms.parse_args(["--bind=::1"]).host == "::1")
        check("host: the 0.4.4 options are all still taken",
              vars(ms.parse_args(["--port", "9900", "--data", "/x", "--url", "http://h:9900"]))
              == {"host": "0.0.0.0", "port": 9900, "data": "/x", "url": "http://h:9900"})
        check("host: the 0.4.4 defaults are unchanged (port 8800, ./data)",
              ms.parse_args([]).port == 8800 and ms.parse_args([]).data == "./data")
        os.environ["MARROW_HOST"] = "127.0.0.1"
        check("host: MARROW_HOST sets it too", ms.parse_args([]).host == "127.0.0.1")
        check("host: the command line wins over MARROW_HOST",
              ms.parse_args(["--bind", "0.0.0.0"]).host == "0.0.0.0")
    finally:
        os.environ.pop("MARROW_HOST", None)
        if env is not None:
            os.environ["MARROW_HOST"] = env


startup()

def pairing_line_in_logs():
    """Under Docker or systemd stdout is a pipe, not a terminal: the
    pairing link must reach it while the server runs."""
    import subprocess
    import time
    d = Path(tempfile.mkdtemp())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    proc = subprocess.Popen([sys.executable, str(Path(ms.__file__).resolve()),
                             "--host", "127.0.0.1", "--port", str(port),
                             "--data", str(d / "data")],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    try:
        os.set_blocking(proc.stdout.fileno(), False)
        out, end = b"", time.time() + 5
        while time.time() < end and b"agents:" not in out:
            out += proc.stdout.read() or b""
            time.sleep(0.1)
        check("logs: the pairing link reaches a piped stdout while running",
              b"/pair?token=" in out and b"agents:" in out)
    finally:
        proc.terminate()
        proc.wait(5)


pairing_line_in_logs()

def pair_page():
    page = ms.pair_page({"url": "http://x/</pre><script>alert(1)</script>",
                         "token": "t", "name": "n"}).decode()
    check("pair: the pairing JSON is escaped in the page",
          "<script>" not in page and "&lt;script&gt;" in page)
    check("pair: the page names the app 1.8 path",
          "AI &amp; Exports" in page and "Pair a server" in page)
    c = HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request("GET", "/pair?token=" + APP)
    r = c.getresponse()
    r.read()
    c.close()
    check("pair: the page is not cached and sends no referrer",
          r.status == 200 and r.getheader("Cache-Control") == "no-store"
          and r.getheader("Referrer-Policy") == "no-referrer")
    check("pair: the page may not be framed",
          r.getheader("X-Frame-Options") == "DENY"
          and "frame-ancestors 'none'" in (r.getheader("Content-Security-Policy") or ""))


pair_page()

if failures:
    print(f"FAIL (pre-release): {failures} failures")
    sys.exit(1)
print("PASS (pre-release): review fixes hold")
