#!/usr/bin/env python3
"""The 1.8 pre-release review of the self-hosted server (marrow_server.py,
the same file in the app repo's server/selfhost and the marrow-mcp
package), on a throwaway port and data folder:

  - the token is checked before the body is read, and a refusal that
    leaves a body unread closes the connection,
  - the pairing page is not cached, sends no referrer and shows its JSON
    as text,
  - the read log forgets what it wrote for a client it no longer lists,
  - --bind (or --host, the same option) picks the address, every
    interface by default,
  - a caller that resets the connection leaves no traceback.

Nothing leaves this machine.

    python3 tests/selfhost_review_check.py
"""
import http.client
import io
import json
import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for where in (ROOT / "server" / "selfhost", ROOT):
    if (where / "marrow_server.py").exists():
        sys.path.insert(0, str(where))
import marrow_server as ms  # noqa: E402

failures = 0
count = 0


def check(name, ok, detail=""):
    global failures, count
    count += 1
    if not ok:
        failures += 1
    print(("  ok   " if ok else "  FAIL ") + name + (f"  {detail}" if not ok and detail != "" else ""))


def selfhost_checks(log):
    tmp = Path(tempfile.mkdtemp(prefix="selfhost-review-"))
    mirror = ms.Mirror(tmp)
    reads = ms.ReadLog(tmp / ".mcp-reads.json")
    pairing = {"url": "http://192.168.1.20:8800", "token": "app-tok", "name": "<b>Home</b> & \"NAS\""}
    srv = ms.ThreadingHTTPServer(("127.0.0.1", 0), ms.make_handler(mirror, "app-tok", "mcp-tok", pairing, reads))
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    n0 = log.getvalue().count("Traceback")

    def post(path, body, headers):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        conn.request("POST", path, body, {"Content-Type": "application/json", **headers})
        r = conn.getresponse()
        out = (r.status, r.read(), r.getheader("Connection"))
        conn.close()
        return out

    def unread(path, headers, size=30 * 1024 * 1024):
        """Headers that declare `size` and no body at all. Returns (first
        line, seconds, whether the server closed the connection)."""
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        head = f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {size}\r\n"
        head += "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        t0 = time.time()
        s.sendall(head.encode())
        s.settimeout(4)
        try:
            data = s.recv(4096)
            took = time.time() - t0
            closed = False
            try:
                while True:
                    more = s.recv(4096)
                    if not more:
                        closed = True
                        break
            except OSError:
                closed = False
        except OSError:
            data, took, closed = b"", time.time() - t0, False
        s.close()
        return data.split(b"\r\n", 1)[0], took, closed

    for name, path, headers in (
            ("no token on /ingest", "/ingest", {}),
            ("a wrong token on /ingest", "/ingest", {"X-HealthBridge-Token": "nope"}),
            ("a wrong token on /device", "/device", {"X-HealthBridge-Token": "nope"}),
            ("the MCP token on /ingest", "/ingest", {"Authorization": "Bearer mcp-tok"}),
            ("no bearer on /mcp", "/mcp", {}),
            ("the app token on /mcp", "/mcp", {"X-HealthBridge-Token": "app-tok"}),
            ("a wrong bearer on /mcp", "/mcp", {"Authorization": "Bearer nope"}),
            ("no token on a path that is not there", "/nothing", {})):
        line, took, closed = unread(path, headers)
        check(f"token first: {name} is a 401 before the body, and the connection ends",
              line.startswith(b"HTTP/1.1 401") and took < 2 and closed, f"{line} {took:.1f}s closed={closed}")
    line, took, closed = unread("/ingest", {"X-HealthBridge-Token": "app-tok"}, size=40 * 1024 * 1024)
    check("too large: a 413 ends the connection too", line.startswith(b"HTTP/1.1 413") and closed,
          f"{line} closed={closed}")
    # What follows a refused request's headers is never read as a request.
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    smuggled = b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n"
    s.sendall(b"POST /ingest HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(smuggled) + smuggled)
    s.settimeout(3)
    data = b""
    try:
        while True:
            more = s.recv(4096)
            if not more:
                break
            data += more
    except OSError:
        pass
    s.close()
    check("token first: an unread body is not answered as a second request",
          data.count(b"HTTP/1.1 ") == 1 and data.startswith(b"HTTP/1.1 401"), str(data[:200]))

    app = {"X-HealthBridge-Token": "app-tok"}
    code, body, _ = post("/ping", b"{}", app)
    check("with the token everything is as before: ping", code == 200 and b'"accepts"' in body, f"{code} {body}")
    push = json.dumps({"stream": "daily_series", "type": "step_count", "unit": "count",
                       "days": {"2026-12-14": 8000}, "deleted": []}).encode()
    code, body, _ = post("/ingest", push, app)
    check("with the token everything is as before: a push", code == 200 and json.loads(body).get("added") == 1,
          f"{code} {body}")
    code, body, _ = post("/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                             "params": {"clientInfo": {"name": "Review AI"}}}).encode(),
                         {"Authorization": "Bearer mcp-tok"})
    check("with the token everything is as before: an AI", code == 200 and b"marrow-selfhost" in body, f"{code}")
    code, body, _ = post("/nothing", b"{}", app)
    check("with the token a path that is not there is still a 404", code == 404, f"{code}")

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request("GET", "/pair?token=app-tok")
    r = conn.getresponse()
    page = r.read().decode()
    check("pairing page: not cached, no referrer, not framed",
          r.getheader("Cache-Control") == "no-store" and r.getheader("Referrer-Policy") == "no-referrer"
          and r.getheader("X-Frame-Options") == "DENY" and r.getheader("X-Content-Type-Options") == "nosniff",
          str(r.getheaders()))
    check("pairing page: its JSON is shown as text", "<b>Home</b>" not in page and "&lt;b&gt;Home" in page, page[-300:])
    conn.close()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request("GET", "/pair")
    check("pairing page: still needs the phone's token", conn.getresponse().status == 401)
    conn.close()

    log_ = ms.ReadLog()
    for i in range(ms.ReadLog.MAX_CLIENTS * 4):
        log_.note(f"client-{i}", now=1000.0 + i)
    check("read log: lists at most its cap of clients", len(log_.clients) == ms.ReadLog.MAX_CLIENTS)
    check("read log: remembers a write only for clients it lists",
          len(log_.written) <= ms.ReadLog.MAX_CLIENTS + 1, str(len(log_.written)))

    import argparse
    seen = {}
    real_parse, real_server = argparse.ArgumentParser.parse_args, ms.ThreadingHTTPServer

    class Spy:
        def __init__(self, addr, handler):
            seen.setdefault("binds", []).append(addr[0])

        def serve_forever(self):
            raise SystemExit(0)
    ms.ThreadingHTTPServer = Spy
    out, sys.stdout = sys.stdout, io.StringIO()
    try:
        for argv in ([], ["--bind", "127.0.0.1"], ["--host", "127.0.0.1"]):
            argparse.ArgumentParser.parse_args = lambda self, *a, _argv=argv, **k: real_parse(
                self, _argv + ["--data", str(tmp / "main"), "--port", "1"])
            try:
                ms.main()
            except SystemExit:
                pass
        printed = sys.stdout.getvalue()
    finally:
        sys.stdout = out
        argparse.ArgumentParser.parse_args, ms.ThreadingHTTPServer = real_parse, real_server
    check("bind: every interface by default, as before", seen.get("binds", [None])[0] == "0.0.0.0", str(seen))
    check("bind: --bind 127.0.0.1 listens there only",
          seen.get("binds", [None, None])[1] == "127.0.0.1" and "on 127.0.0.1:1" in printed, str(seen))
    check("bind: --host 127.0.0.1 is the same",
          seen.get("binds", [])[2:3] == ["127.0.0.1"], str(seen))
    # A caller that resets the connection instead of closing it.
    for request in (b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n",
                    b"POST /ingest HTTP/1.1\r\nHost: x\r\nX-HealthBridge-Token: app-tok\r\n"
                    b"Content-Length: 5000\r\n\r\n{"):
        k = socket.create_connection(("127.0.0.1", port), timeout=10)
        k.sendall(request)
        if request.startswith(b"GET"):
            k.recv(1)
        k.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        k.close()
    time.sleep(0.3)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request("GET", "/health")
    check("reset: the server answers the next caller", conn.getresponse().status == 200)
    conn.close()
    check("the self-hosted server: no traceback from any of it", log.getvalue().count("Traceback") == n0,
          log.getvalue()[-800:])
    srv.shutdown()


def main():
    log = io.StringIO()
    real = sys.stderr
    sys.stderr = log
    try:
        selfhost_checks(log)
    finally:
        sys.stderr = real
    if failures:
        print(f"FAIL (self-host review): {failures} of {count} failed")
        sys.exit(1)
    print(f"PASS (self-host review): {count} checks")


if __name__ == "__main__":
    main()
