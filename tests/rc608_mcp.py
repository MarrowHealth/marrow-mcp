#!/usr/bin/env python3
"""Marrow 1.8.2 (rc608): MCP reliability on the self-hosted server, run the
same way against both copies of it (server/selfhost/marrow_server.py and
marrow_server.py in the marrow-mcp package):

  - initialize answers with the revision the client asked for when the
    server speaks it, else its newest,
  - a tool answer never carries NaN or Infinity (not JSON: the client
    fails to read the whole reply),
  - a client's own JSON-RPC reply is taken with a 202, a request with no
    method is -32600, an unknown method stays -32601,
  - a prompts or resources call that fails answers with a JSON-RPC error,
    a tool call that fails stays an isError result with no internals,
  - the Bearer scheme is case-insensitive, the token is not,
  - an oversized body is refused and the connection closed,
  - every tool with an outputSchema answers a no-data mirror in that shape,
  - /mcp-counts holds counts only: nothing a caller typed.

Throwaway port and data folder, synthetic values only. Nothing leaves this
machine.

    python3 tests/rc608_mcp.py
"""
import http.client
import importlib.util
import inspect
import json
import socket
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ([("standalone", ROOT / "marrow_server.py")] if (ROOT / "marrow_server.py").is_file()
           else [("selfhost", ROOT / "server" / "selfhost" / "marrow_server.py")])
# Only run a cross-repository comparison when the coordinator selected a trusted copy explicitly.
if __name__ == "__main__" and len(sys.argv) > 1:
    assert len(sys.argv) == 3 and sys.argv[1] == "--compare-package" and TARGETS[0][0] == "selfhost"
    TARGETS.append(("standalone", Path(sys.argv[2]).resolve(strict=True)))
CLOUD = ROOT / "server" / "connect" / "marrow_connect.py"
SHARED = ("tool_result", "json_safe", "negotiate_protocol", "McpCounts")
MARK = "SYNTHETIC-rc608-MARK"       # must never show up in the counts

failures = 0
count = 0


def check(name, ok, detail=""):
    global failures, count
    count += 1
    if not ok:
        failures += 1
    print(("  ok   " if ok else "  FAIL ") + name
          + (f"  {detail}" if not ok and detail != "" else ""))


def load(label, path):
    spec = importlib.util.spec_from_file_location(f"rc608_{label}", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _no_constant(word):
    raise ValueError(f"not JSON: {word}")


def strict(raw):
    """The body as a strict client reads it: NaN and Infinity refused."""
    return json.loads(raw, parse_constant=_no_constant)


def conforms(value, schema):
    """A small reading of the output schemas this server declares: type,
    properties, additionalProperties and items. None when `value` fits,
    else where it does not."""
    kinds = schema.get("type")
    if kinds:
        kinds = kinds if isinstance(kinds, list) else [kinds]
        is_num = isinstance(value, (int, float)) and not isinstance(value, bool)
        fits = {"object": isinstance(value, dict), "array": isinstance(value, list),
                "string": isinstance(value, str), "number": is_num,
                "integer": isinstance(value, int) and not isinstance(value, bool),
                "boolean": isinstance(value, bool), "null": value is None}
        if not any(fits.get(k) for k in kinds):
            return f"{type(value).__name__} is not {'/'.join(kinds)}"
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        extra = schema.get("additionalProperties")
        for k, v in value.items():
            sub = props.get(k) or (extra if isinstance(extra, dict) else None)
            wrong = conforms(v, sub) if sub else None
            if wrong:
                return f"{k}: {wrong}"
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, v in enumerate(value):
            wrong = conforms(v, schema["items"])
            if wrong:
                return f"[{i}]: {wrong}"
    return None


def run(label, ms):
    print(f"{label}:")
    tmp = Path(tempfile.mkdtemp(prefix=f"rc608-{label}-"))
    mirror = ms.Mirror(tmp)
    pairing = {"url": "http://192.168.1.20:8800", "token": "app-tok", "name": "Synthetic"}
    srv = ms.ThreadingHTTPServer(("127.0.0.1", 0),
                                 ms.make_handler(mirror, "app-tok", "mcp-tok", pairing))
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    A = {"Authorization": "Bearer mcp-tok"}
    P = {"X-HealthBridge-Token": "app-tok"}

    def call(verb, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        data = json.dumps(body).encode() if body is not None else None
        conn.request(verb, path, data, {"Content-Type": "application/json", **(headers or {})})
        r = conn.getresponse()
        out = (r.status, r.read())
        conn.close()
        return out

    def rpc(method, params=None, headers=A, rid=1):
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        st, raw = call("POST", "/mcp", msg, headers)
        return st, (strict(raw) if raw else None)

    def tool(name, args=None):
        st, doc = rpc("tools/call", {"name": name, "arguments": args or {}})
        return st, doc

    try:
        # ---- initialize: the revision asked for ----
        def version(asked, name="claude-ai"):
            params = {"capabilities": {}, "clientInfo": {"name": name, "version": "0"}}
            if asked is not None:
                params["protocolVersion"] = asked
            st, doc = rpc("initialize", params)
            return doc["result"] if st == 200 and "result" in doc else {}

        for asked in ("2025-06-18", "2025-03-26", "2024-11-05"):
            got = version(asked)
            check(f"initialize: {asked} asked for is {asked} answered",
                  got.get("protocolVersion") == asked, str(got.get("protocolVersion")))
        got = version("2025-11-25", name=MARK)
        check("initialize: a newer revision gets this server's newest",
              got.get("protocolVersion") == ms.PROTOCOL_VERSION, str(got.get("protocolVersion")))
        check("initialize: an unknown, absent or non-string revision gets the newest",
              all(version(a).get("protocolVersion") == ms.PROTOCOL_VERSION
                  for a in ("2020-01-01", None, 7, MARK)))
        check("initialize: capabilities, serverInfo and instructions are still there",
              isinstance(got.get("capabilities"), dict) and got.get("serverInfo", {}).get("name")
              and isinstance(got.get("instructions"), str))
        check("initialize: the newest revision is the first one supported",
              ms.SUPPORTED_PROTOCOLS[0] == ms.PROTOCOL_VERSION)

        # ---- no NaN or Infinity in a tool answer ----
        inf, nan = float("inf"), float("nan")
        res = ms.tool_result({"metric": "step_count",
                              "days": {"2026-01-01": inf, "2026-01-02": 5.0, "2026-01-03": nan},
                              "rows": [1.5, -inf, {"value": nan, "unit": "kg"}]})
        try:
            strict(json.dumps(res))
            clean = True
        except ValueError:
            clean = False
        check("tool_result: an answer holding Infinity and NaN is still JSON", clean)
        sc = res.get("structuredContent") or {}
        check("tool_result: a non-finite value leaves its key out, the rest stays",
              sc.get("days") == {"2026-01-02": 5.0} and sc.get("metric") == "step_count",
              str(sc.get("days")))
        check("tool_result: a list keeps its length, null in that place",
              sc.get("rows") == [1.5, None, {"unit": "kg"}], str(sc.get("rows")))
        check("tool_result: the text and structuredContent agree",
              strict(res["content"][0]["text"]) == sc)
        plain = {"a": 1, "b": [1.5, None, "x"], "c": {"d": True}}
        res = ms.tool_result(plain)
        check("tool_result: an ordinary answer is passed through untouched",
              res["structuredContent"] is plain and res["isError"] is False
              and strict(res["content"][0]["text"]) == plain)
        check("tool_result: a list answer has no structuredContent",
              "structuredContent" not in ms.tool_result([1, 2]))

        real_call, real_extra = ms.call_tool, ms.mcp_extra
        try:
            ms.call_tool = lambda *a, **k: {"metric": "step_count",
                                            "days": {"2026-01-01": inf, "2026-01-02": 5.0}}
            st, raw = call("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "metric_daily",
                                                       "arguments": {"metric": "step_count"}}}, A)
            try:
                doc = strict(raw)
            except ValueError:
                doc = None
            check("http: a stored Infinity reaches the client as valid JSON",
                  st == 200 and doc is not None
                  and doc["result"]["structuredContent"]["days"] == {"2026-01-02": 5.0},
                  raw[:120].decode("utf-8", "replace"))

            ms.call_tool = lambda *a, **k: []
            st, doc = tool("workouts")
            check("http: an empty answer is a result, not an error",
                  st == 200 and doc["result"]["isError"] is False
                  and strict(doc["result"]["content"][0]["text"]) == [])

            # ---- failures keep the shape the method promises ----
            def boom(*a, **k):
                raise RuntimeError(f"/synthetic/path/{MARK}.db is locked")
            ms.call_tool = boom
            st, doc = tool("data_quality")
            text = json.dumps(doc)
            check("tools/call: a server fault is an isError result",
                  st == 200 and doc.get("result", {}).get("isError") is True, text[:160])
            check("tools/call: a server fault carries no internals", MARK not in text)
            ms.mcp_extra = boom
            for method in ("resources/list", "prompts/list", "resources/read"):
                st, doc = rpc(method, {"uri": "marrow://today"})
                check(f"{method}: a server fault is a JSON-RPC error, not a tool result",
                      st == 200 and "result" not in doc
                      and doc.get("error", {}).get("code") == -32603
                      and MARK not in json.dumps(doc), json.dumps(doc)[:160])
        finally:
            ms.call_tool, ms.mcp_extra = real_call, real_extra

        # ---- message shapes ----
        st, raw = call("POST", "/mcp", {"jsonrpc": "2.0", "id": 9, "result": {}}, A)
        check("mcp: a client's reply is taken with a 202 and no body",
              st == 202 and raw == b"", str((st, raw[:80])))
        st, raw = call("POST", "/mcp", {"jsonrpc": "2.0", "id": 9,
                                        "error": {"code": -32601, "message": "no"}}, A)
        check("mcp: a client's error reply is taken with a 202", st == 202 and raw == b"")
        st, raw = call("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, A)
        check("mcp: a notification is still a 202", st == 202 and raw == b"")
        st, raw = call("POST", "/mcp", {"jsonrpc": "2.0", "id": 3}, A)
        doc = strict(raw)
        check("mcp: an id with no method is -32600",
              st == 200 and doc.get("error", {}).get("code") == -32600 and doc.get("id") == 3,
              str(doc))
        st, raw = call("POST", "/mcp", {"jsonrpc": "2.0", "id": 4, "method": 7}, A)
        check("mcp: a method that is not a string is -32600",
              st == 200 and strict(raw).get("error", {}).get("code") == -32600)
        st, doc = rpc("sampling/createMessage")
        check("mcp: an unknown method is still -32601",
              st == 200 and doc.get("error", {}).get("code") == -32601, str(doc))
        st, doc = rpc("ping")
        check("mcp: ping answers an empty result", st == 200 and doc.get("result") == {})
        st, doc = rpc("prompts/get", {"name": MARK})
        check("mcp: an unknown prompt is still -32602",
              st == 200 and doc.get("error", {}).get("code") == -32602)
        st, raw = call("POST", "/mcp", [{"jsonrpc": "2.0", "id": 1, "method": "ping"}], A)
        check("mcp: a batch is still refused with -32600",
              st == 400 and strict(raw)["error"]["code"] == -32600)

        # ---- tools on a mirror with no data ----
        st, doc = rpc("tools/list")
        tools = doc["result"]["tools"] if st == 200 else []
        check("tools/list: the read tools are listed", len(tools) >= 13, str(len(tools)))
        check("tools/list: every schema is an object schema",
              all(t["inputSchema"].get("type") == "object"
                  and t.get("outputSchema", {"type": "object"}).get("type") == "object"
                  for t in tools))
        for t in tools:
            if "outputSchema" not in t:
                continue
            args = {"metric": "step_count"} if "metric" in t["inputSchema"].get("required", []) else {}
            st, doc = tool(t["name"], args)
            result = doc.get("result", {}) if st == 200 else {}
            if result.get("isError"):
                # Only a refusal written for the AI is fine here (a metric
                # this empty mirror has not been sent yet).
                text = result["content"][0]["text"]
                check(f"{t['name']}: no data is refused in words, not a fault",
                      "nothing is here yet" in text, text[:120])
                continue
            sc = result.get("structuredContent")
            wrong = conforms(sc, t["outputSchema"]) if isinstance(sc, dict) else "no structuredContent"
            check(f"{t['name']}: no data still answers in its outputSchema", wrong is None, str(wrong))
        st, doc = tool(MARK, {"metric": MARK})
        check("tools/call: an unknown tool is an isError result",
              st == 200 and doc["result"]["isError"] is True)
        st, doc = tool("metric_daily", {"days": 3})
        check("tools/call: a missing required argument says which",
              st == 200 and doc["result"]["isError"] is True
              and "metric is required" in doc["result"]["content"][0]["text"])

        # ---- authorization ----
        for name, header, want in (
                ("the right bearer", "Bearer mcp-tok", 200),
                ("a lower-case scheme", "bearer mcp-tok", 200),
                ("an upper-case scheme", "BEARER mcp-tok", 200),
                ("a token in the wrong case", "Bearer MCP-TOK", 401),
                ("a wrong token", f"Bearer {MARK}", 401),
                ("a longer token", "Bearer mcp-tok2", 401),
                ("the app token", "Bearer app-tok", 401),
                ("another scheme", "Basic mcp-tok", 401),
                ("a scheme with no token", "Bearer", 401),
                ("the token with no scheme", "mcp-tok", 401)):
            st, _ = rpc("ping", headers={"Authorization": header})
            check(f"auth: {name} is a {want}", st == want, str(st))
        st, _ = rpc("ping", headers={})
        check("auth: no Authorization header is a 401", st == 401, str(st))
        check("auth: an empty expected secret matches nothing",
              ms.same_secret("", "") is False and ms.same_secret("x", "") is False
              and ms.same_secret("x", "x") is True)
        st, _ = call("GET", "/mcp", None, A)
        check("auth: GET /mcp is still a 405", st == 405, str(st))

        # ---- an oversized body ----
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        s.sendall((f"POST /mcp HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer mcp-tok\r\n"
                   f"Content-Type: application/json\r\n"
                   f"Content-Length: {ms.MAX_BODY + 1}\r\n\r\n").encode())
        got, closed = b"", False
        try:
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    closed = True
                    break
                got += chunk
        except OSError:
            pass
        s.close()
        check("http: a body over the limit is a 413", got.startswith(b"HTTP/1.1 413"),
              got[:40].decode("latin-1"))
        check("http: and the connection is closed, the body never read as a request", closed)

        # ---- counts only ----
        st, raw = call("GET", "/mcp-counts", None, P)
        snap = strict(raw) if st == 200 else {}
        check("counts: the phone's token reads them", st == 200 and isinstance(snap.get("calls"), list),
              str(st))
        st, _ = call("GET", "/mcp-counts")
        check("counts: no token is a 401", st == 401, str(st))
        st, _ = call("GET", "/mcp-counts", None, A)
        check("counts: the AI's token does not read them", st == 401, str(st))
        text = json.dumps(snap)
        check("counts: nothing a caller typed is kept", MARK not in text and "mcp-tok" not in text
              and "app-tok" not in text and "synthetic" not in text.lower())
        check("counts: every row is method, tool, outcome and a count",
              bool(snap.get("calls")) and all(
                  set(r) == {"method", "tool", "outcome", "count"}
                  and r["method"] in ms.McpCounts.METHODS + ("other", "")
                  and r["outcome"] in ms.McpCounts.OUTCOMES
                  and isinstance(r["count"], int) for r in snap["calls"]))
        names = {t["name"] for t in ms.TOOLS} | {"pending_entries", "other", ""}
        check("counts: a tool is one of this server's own or other",
              all(r["tool"] in names for r in snap.get("calls", [])))

        def n(method, tool_name, outcome):
            return sum(r["count"] for r in snap.get("calls", [])
                       if (r["method"], r["tool"], r["outcome"]) == (method, tool_name, outcome))
        check("counts: the total is the sum of the rows",
              snap.get("total") == sum(r["count"] for r in snap.get("calls", [])))
        check("counts: an unknown tool", n("tools/call", "other", "unknown_tool") == 1)
        check("counts: a missing argument", n("tools/call", "metric_daily", "bad_arguments") >= 1)
        check("counts: an empty answer", n("tools/call", "workouts", "empty") == 1)
        check("counts: a server fault", n("tools/call", "data_quality", "server_error") == 1)
        check("counts: a working call", n("tools/call", "data_quality", "ok") >= 1)
        check("counts: a refused bearer", n("other", "", "unauthorized") >= 8)
        check("counts: an unknown method", n("other", "", "rpc_error") == 1)
        check("counts: a failed resources call", n("resources/read", "", "server_error") == 1)
        check("counts: the client family, never its name",
              set(snap.get("clients", {})) == {"claude", "other"}, str(snap.get("clients")))
        check("counts: the revision asked for, or newer, older, other",
              set(snap.get("protocols", {})) == {"2025-06-18", "2025-03-26", "2024-11-05",
                                                 "newer", "older", "other"},
              str(snap.get("protocols")))
        c = ms.McpCounts()
        c.note(MARK, MARK, MARK)
        c.note("tools/call", MARK, "ok")
        c.hello({"clientInfo": {"name": MARK}, "protocolVersion": MARK})
        c.hello("not an object")
        check("counts: unit, anything unknown is other",
              MARK not in json.dumps(c.snapshot()) and c.snapshot()["total"] == 2)
        check("counts: unit, a refused write is told from a bad argument",
              c.refusal("log_water") == "write_refused" and c.refusal("sleep_log") == "bad_arguments"
              and c.refusal(MARK) == "unknown_tool")

        # ---- pairing still served ----
        st, raw = call("GET", "/pair?token=app-tok")
        check("pair: the page is served to the phone's token",
              st == 200 and b"Pair Marrow" in raw, str(st))
        st, _ = call("GET", "/pair?token=mcp-tok")
        check("pair: the AI's token does not open it", st == 401, str(st))
        st, raw = call("POST", "/ping", {}, P)
        check("ping: the app's ping still answers", st == 200 and strict(raw)["status"] == "ok")
    finally:
        srv.shutdown()
        srv.server_close()


def main():
    import subprocess
    subprocess.run([sys.executable, str(ROOT / "tests/rc608_g2_dedup_check.py")], check=True)
    mods = {}
    for label, path in TARGETS:
        if not path.exists():
            check(f"{label}: {path.name} is here", False)
            continue
        mods[label] = load(label, path)
        run(label, mods[label])

    print("parity:")
    if len(mods) == 2:
        a, b = mods["selfhost"], mods["standalone"]
        for name in SHARED:
            check(f"{name} is the same in both copies",
                  inspect.getsource(getattr(a, name)) == inspect.getsource(getattr(b, name)))
        check("both copies speak the same revisions",
              a.SUPPORTED_PROTOCOLS == b.SUPPORTED_PROTOCOLS)
    if CLOUD.exists():
        src = CLOUD.read_text()
        check("Marrow Connect answers initialize with the negotiated revision",
              '"protocolVersion": negotiate_protocol(params)' in src)

    print(f"\n{count - failures}/{count} checks passed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
