#!/usr/bin/env python3
"""The 1.7.7 server audit fixes, with made-up data.

A diary entry moved to another day follows its day. A push the server
cannot read is refused whole (a 4xx, so the app drops that one entry and
keeps going) and leaves nothing half written. last_sync is on the phone's
clock. The self-hosted handler answers what an MCP client expects where it
used to drop the connection.

    python3 tests/server_hardening_check.py
"""
import http.client
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for where in (ROOT / "server" / "selfhost", ROOT):
    if (where / "marrow_server.py").exists():
        sys.path.insert(0, str(where))
        break
import marrow_server as ms  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  {detail}" if not ok and detail != "" else ""))
    if not ok:
        fails.append(name)


def entry(eid, name, kcal, protein=10.0):
    return {"id": eid, "meal": "lunch", "name": name, "grams": 100, "kcal": kcal,
            "protein": protein, "carbs": 20.0, "fat": 5.0, "created": 1765000000.0}


def diary_push(m, day, entries, seq=1):
    return m.ingest({"schema": 1, "seq": seq, "stream": "diary_day",
                     "tz_offset_seconds": 0, "day": day, "entries": entries})


def rows(m, day):
    return m.conn.execute(
        "SELECT entry_id, name, kcal, protein, logged_at FROM diary WHERE day=? "
        "ORDER BY entry_id", (day,)).fetchall()


def refused(m, payload):
    """True when the push is refused the way the handlers turn into a 4xx."""
    try:
        m.ingest(payload)
    except ValueError:
        return True
    except Exception as e:           # anything else drops the connection
        return "%s: %s" % (type(e).__name__, e)
    return False


def diary_moves(tmp):
    m = ms.Mirror(tmp / "diary")
    a, b = "2026-12-01", "2026-12-02"
    diary_push(m, a, [entry("e1", "Rice", 200), entry("e2", "Egg", 90)])
    # e1 is moved to the next day on the phone. The new day arrives first.
    diary_push(m, b, [entry("e1", "Rice", 200)])
    check("diary: an entry moved to another day is filed under the new day",
          [r[0] for r in rows(m, b)] == ["e1"] and [r[0] for r in rows(m, a)] == ["e2"])
    diary_push(m, a, [entry("e2", "Egg", 90)])
    check("diary: the old day's push then leaves the moved entry alone",
          [r[0] for r in rows(m, b)] == ["e1"] and [r[0] for r in rows(m, a)] == ["e2"])
    # The other order: the old day first.
    diary_push(m, b, [])
    diary_push(m, a, [entry("e1", "Rice", 200), entry("e2", "Egg", 90)])
    diary_push(m, a, [entry("e2", "Egg", 90)])
    diary_push(m, b, [entry("e1", "Rice", 200)])
    check("diary: old day first, same end",
          [r[0] for r in rows(m, b)] == ["e1"] and [r[0] for r in rows(m, a)] == ["e2"])
    # An id that is still filed under another day when its edit arrives.
    e = entry("e2", "Egg, two", 180, protein=12.5)
    e["created"] = 1765000500.0
    diary_push(m, b, [entry("e1", "Rice", 200), e])
    got = [r for r in rows(m, b) if r[0] == "e2"]
    check("diary: an edit takes every column with it, not only the name and calories",
          got == [("e2", "Egg, two", 180, 12.5, 1765000500.0)], str(got))
    check("diary: and it is in one place only",
          m.conn.execute("SELECT COUNT(*) FROM diary WHERE entry_id='e2'").fetchone()[0] == 1
          and rows(m, a) == [])


def whole_or_nothing(tmp):
    m = ms.Mirror(tmp / "atomic")
    day = "2026-12-03"
    diary_push(m, day, [entry("k1", "Oats", 300), entry("k2", "Milk", 120)])
    before = rows(m, day)
    logged = m.conn.execute("SELECT COUNT(*) FROM ingest_log").fetchone()[0]

    bad = [
        ("a list where a number belongs",
         {"stream": "diary_day", "day": day,
          "entries": [entry("k1", "Oats", 300), {**entry("k9", "Bad", 1), "kcal": [1, 2]}]}),
        ("an object where a number belongs",
         {"stream": "diary_day", "day": day,
          "entries": [{**entry("k9", "Bad", 1), "grams": {"g": 1}}]}),
        ("an integer past 64 bits",
         {"stream": "diary_day", "day": day,
          "entries": [{**entry("k9", "Bad", 1), "kcal": 10 ** 30}]}),
    ]
    for label, payload in bad:
        r = refused(m, payload)
        check("ingest: a diary day with %s is refused" % label, r is True, str(r))
        check("ingest: and the day it would have replaced is untouched (%s)" % label,
              rows(m, day) == before, str(rows(m, day)))
    # The next good push must not commit a refused one's leftovers.
    m.ingest({"stream": "steps", "tz_offset_seconds": 0, "deleted": [], "added": [
        {"uuid": "u1", "start": "2026-12-03T10:00:00Z", "end": "2026-12-03T10:05:00Z",
         "value": 100, "unit": "count", "source": "Phone"}]})
    check("ingest: a later good push commits only itself",
          rows(m, day) == before
          and m.conn.execute("SELECT COUNT(*) FROM ingest_log").fetchone()[0] == logged + 1)

    shapes = [
        ("session that is not an object",
         {"stream": "strength_session", "session": "abc", "sets": []}),
        ("sets with a list for a weight",
         {"stream": "strength_session", "session": {"id": "s1"},
          "sets": [{"id": "x", "exercise": "Squat", "idx": 0, "weight": [100],
                    "reps": 5, "done_at": "2026-12-03T10:00:00Z"}]}),
        ("a sample with an object for its unit kept as text, a list for its value",
         {"stream": "workout", "added": [
             {"uuid": "w1", "start": "2026-12-03T10:00:00Z", "end": "2026-12-03T10:30:00Z",
              "value": [30]}], "deleted": []}),
        ("a number too large to be a clock offset",
         {"stream": "steps", "tz_offset_seconds": 10 ** 30, "deleted": [], "added": [
             {"uuid": "u2", "start": "2026-12-03T10:00:00Z", "end": "2026-12-03T10:05:00Z",
              "value": 1}]}),
        ("a deleted list of objects", {"stream": "steps", "added": [], "deleted": [{"a": [1]}]}),
        ("a medications day keyed to a number too large",
         {"stream": "medications", "items": [], "tz_offset_seconds": 10 ** 30,
          "days": {"2026-12-03": [{"id": "d1", "name": "D3", "taken_at": 1765000000}]}}),
        ("a body that is not an object", ["steps"]),
    ]
    for label, payload in shapes:
        r = refused(m, payload)
        # Refused, or read with the bad part skipped. Never an exception
        # that is not ValueError: that one makes the phone retry for ever.
        check("ingest: %s never drops the connection" % label, r in (True, False), str(r))
    check("ingest: nothing of those is left half written",
          not m.conn.in_transaction and rows(m, day) == before)

    # A fault that is the server's own stays a server error: the phone must
    # keep the entry and try again, not drop it.
    class Locked:
        def __init__(self, conn):
            self._c = conn

        def cursor(self):
            raise sqlite3.OperationalError("database is locked")

        def __getattr__(self, k):
            return getattr(self._c, k)

    real = m.conn
    m.conn = Locked(real)
    try:
        r = refused(m, {"stream": "diary_day", "day": day, "entries": []})
    finally:
        m.conn = real
    check("ingest: a locked database is not blamed on the payload",
          isinstance(r, str) and r.startswith("OperationalError"), str(r))

    check("clamps: Infinity for a count falls back instead of raising",
          ms.clamp_int({"days": float("inf")}, "days", 7, 1, 90) == 7
          and ms.clamp_int({"days": "x"}, "days", 7, 1, 90) == 7
          and ms.clamp_int({"days": 500}, "days", 7, 1, 90) == 90)
    try:
        out = ms.call_tool(m, "health_summary", {"days": float("inf")})
        ok = isinstance(out, (dict, list, str))
    except ValueError:
        ok = True
    except Exception as e:
        ok = repr(e)
    check("clamps: a tool call with Infinity answers", ok is True, str(ok))


def phone_clock(tmp):
    m = ms.Mirror(tmp / "clock")
    off = 9 * 3600
    m.set_device({"write_enabled": False, "tz_offset_seconds": off})
    diary_push(m, m.today(), [entry("c1", "Tea", 2)])
    got = m.last_sync()
    want = datetime.now(timezone(timedelta(seconds=off)))
    try:
        t = datetime.strptime(got, "%Y-%m-%d %H:%M").replace(
            tzinfo=timezone(timedelta(seconds=off)))
        near = abs((want - t).total_seconds()) < 180
    except (TypeError, ValueError):
        near = False
    check("last_sync: on the phone's clock, in the shape of as_of", near, str(got))
    dq = ms.call_tool(m, "data_quality", {})
    brief = ms.call_tool(m, "daily_brief", {})
    check("last_sync: data_quality and daily_brief say the same",
          dq["last_sync"] == got or dq["last_sync"][:13] == got[:13],
          "%s / %s" % (dq.get("last_sync"), got))
    check("last_sync: daily_brief too",
          brief["data"]["last_sync"][:13] == dq["last_sync"][:13])
    check("last_sync: as_of and last_sync agree to the minute or two",
          dq["as_of"][:13] == dq["last_sync"][:13] or near)
    m.diet_state("HKQuantityTypeIdentifierDietaryEnergyConsumed")
    before = ms.call_tool(m, "nutrition_log", {})
    m.release_memory()
    m.release_memory()
    check("memory: a mirror that gave its memory back reads the same",
          not m.__dict__.get("_diet_cache") and ms.call_tool(m, "nutrition_log", {}) == before)
    empty = ms.Mirror(tmp / "never")
    check("last_sync: None for a mirror that never got a push", empty.last_sync() is None)


class Client:
    def __init__(self, port):
        self.port = port

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.putrequest(method, path)
            for k, v in (headers or {}).items():
                c.putheader(k, v)
            data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
            if data is not None:
                c.putheader("Content-Length", str(len(data)))
            c.endheaders()
            if data is not None:
                c.send(data)
            r = c.getresponse()
            raw = r.read()
            try:
                doc = json.loads(raw) if raw else None
            except ValueError:
                doc = raw
            return r.status, doc, dict(r.getheaders())
        except Exception as e:
            return "%s: %s" % (type(e).__name__, e), None, {}
        finally:
            c.close()


def handler(tmp):
    m = ms.Mirror(tmp / "http")
    app, mcp = "app-token-123", "mcp-token-456"
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ms.make_handler(
        m, app, mcp, {"url": "http://x", "token": app, "name": "t"}))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = Client(srv.server_address[1])
    A = {"Authorization": "Bearer " + mcp}
    P = {"X-HealthBridge-Token": app}
    try:
        st, _, h = c.call("GET", "/mcp")
        check("http: GET /mcp is 405 with Allow: POST, not a 401",
              st == 405 and h.get("Allow") == "POST", str(st))
        st, _, h = c.call("DELETE", "/mcp", headers=A)
        check("http: DELETE /mcp is 405", st == 405 and h.get("Allow") == "POST", str(st))
        st, _, _ = c.call("GET", "/status")
        check("http: other reads still need the token", st == 401, str(st))

        st, _, _ = c.call("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                          {"Authorization": "Bearer café".encode().decode("latin-1")})
        check("http: a non-ASCII bearer is a 401, not a dropped connection", st == 401, str(st))
        st, _, _ = c.call("POST", "/ping", {}, {"X-HealthBridge-Token": "é".encode().decode("latin-1")})
        check("http: a non-ASCII app token is a 401", st == 401, str(st))
        st, _, _ = c.call("GET", "/status?token=%C3%A9%E2%82%AC")
        check("http: a non-ASCII ?token= is a 401", st == 401, str(st))
        st, doc, _ = c.call("POST", "/ping", {}, P)
        check("http: the right tokens still work", st == 200 and doc["status"] == "ok", str(st))

        st, doc, _ = c.call("POST", "/mcp", [{"jsonrpc": "2.0", "id": 1, "method": "ping"}], A)
        check("mcp: a batch is a 400 with a JSON-RPC error",
              st == 400 and doc["error"]["code"] == -32600, str((st, doc)))
        st, doc, _ = c.call("POST", "/mcp", "ping", A)
        check("mcp: a bare string is a 400", st == 400, str(st))
        st, doc, _ = c.call("POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": 7}, A)
        check("mcp: a method that is not a string is an error answer",
              st == 200 and "error" in doc, str((st, doc)))
        st, doc, _ = c.call("POST", "/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                             "params": {"name": "data_quality", "arguments": [1]}}, A)
        check("mcp: arguments that are not an object say so",
              st == 200 and doc["result"]["isError"] is True
              and "arguments must be an object" in doc["result"]["content"][0]["text"], str(doc))
        st, doc, _ = c.call("POST", "/mcp", {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                             "params": {"name": "data_quality"}}, A)
        check("mcp: a call with no arguments works",
              st == 200 and not doc["result"].get("isError"), str(st))
        st, doc, _ = c.call("POST", "/mcp", {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, A)
        check("mcp: tools/list answers", st == 200 and len(doc["result"]["tools"]) >= 13, str(st))

        st, doc, _ = c.call("POST", "/ingest", {"stream": "diary_day", "day": "2026-12-03",
                                                "entries": [{"id": "z", "kcal": {"a": 1}}]}, P)
        check("http: a push the server cannot read is a 400", st == 400, str((st, doc)))
        st, doc, _ = c.call("POST", "/ingest", {"stream": "strength_session", "session": 5,
                                                "sets": []}, P)
        check("http: so is a session of the wrong shape", st == 400, str((st, doc)))
        st, doc, _ = c.call("POST", "/ingest", {"stream": "diary_day", "day": "2026-12-03",
                                                "entries": [entry("z", "Soup", 150)]}, P)
        check("http: and the next good push is taken", st == 200 and doc["added"] == 1, str((st, doc)))
    finally:
        srv.shutdown()
        srv.server_close()

    page = ms.pair_page({"url": "http://x", "token": app, "name": "t"}).decode()
    check("words: the pairing page names the tab the app has",
          "Connects" in page and "Pair a server" in page
          and re.search(r"Export(?!s)", page) is None)
    check("words: how to turn writing on names Connects, not the old Export tab",
          "Connects" in ms.WB_DISABLED and re.search(r"Export(?!s)", ms.WB_DISABLED) is None)

    old = os.environ.get("MARROW_URL")
    os.environ["MARROW_URL"] = "http://192.168.1.20:8800/"
    try:
        import argparse
        seen = {}
        real_parse = argparse.ArgumentParser.parse_args

        def spy(self, *a, **k):
            ns = real_parse(self, [])
            seen["url"] = ns.url
            raise SystemExit(0)
        argparse.ArgumentParser.parse_args = spy
        try:
            ms.main()
        except SystemExit:
            pass
        finally:
            argparse.ArgumentParser.parse_args = real_parse
    finally:
        if old is None:
            del os.environ["MARROW_URL"]
        else:
            os.environ["MARROW_URL"] = old
    check("docker: MARROW_URL is the advertised address when --url is not given",
          seen.get("url") == "http://192.168.1.20:8800/", str(seen))


def main():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        diary_moves(tmp)
        whole_or_nothing(tmp)
        phone_clock(tmp)
        handler(tmp)
    print()
    if fails:
        print(f"{len(fails)} FAILED: " + ", ".join(fails))
        sys.exit(1)
    print("PASS (server hardening): moved entries, whole-or-nothing pushes, "
          "phone clock, handler answers")


if __name__ == "__main__":
    main()
