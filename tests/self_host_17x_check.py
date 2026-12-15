#!/usr/bin/env python3
"""What a phone on Marrow 1.7.x sends a self-hosted server, each piece with
made-up data: medications, the day values of a direct source (Polar, Garmin
and the rest), entry ids on the water and weight an AI logs, and a
compressed push.

    python3 tests/self_host_17x_check.py
"""
import gzip
import json
import re
import sys
import tempfile
import threading
import time
import zlib
from http.client import HTTPConnection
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


def raises(name, fn, words):
    try:
        fn()
        check(name, False, "nothing was refused")
    except ValueError as e:
        check(name, words in str(e), str(e))


def mirror(name="data"):
    return ms.Mirror(Path(tempfile.mkdtemp()) / name)


def medications():
    m = mirror()
    today = m.today()
    yday = ms._shift(today, -1)
    t0 = time.time()
    d3 = {"id": "i1", "name": "Vitamin D3", "dose": "2000 IU", "kind": "vitamin",
          "usual_time": "08:00", "archived": False}
    mag = {"id": "i2", "name": "Magnesium", "dose": "400 mg", "kind": "supplement",
           "archived": False}

    def dose(did, item, at):
        return {"id": did, "item_id": item["id"], "name": item["name"],
                "dose": item["dose"], "kind": item["kind"], "taken_at": at}

    def push(items, days):
        return m.ingest({"schema": 1, "seq": 1, "stream": "medications",
                         "tz_offset_seconds": 0, "added": [], "deleted": [],
                         "items": items, "days": days})

    got = push([d3, mag], {yday: [dose("a", d3, t0 - 86400)],
                           today: [dose("b", d3, t0), dose("c", mag, t0 + 60)]})
    check("medications: the push is taken", got.get("ok") is True and got.get("added") == 5
          and got.get("days") == 2, str(got))
    out = ms.call_tool(m, "medications", {"days": 7})
    check("medications: the list reads back with dose, kind and usual time",
          [(i["name"], i["dose"], i["kind"], i.get("usual_time")) for i in out["items"]]
          == [("Magnesium", "400 mg", "supplement", None),
              ("Vitamin D3", "2000 IU", "vitamin", "08:00")], str(out["items"]))
    check("medications: every dose, oldest first, and by day",
          [d["name"] for d in out["doses"]] == ["Vitamin D3", "Vitamin D3", "Magnesium"]
          and out["daily"].get(today) == ["Vitamin D3 (2000 IU)", "Magnesium (400 mg)"]
          and out["daily"].get(yday) == ["Vitamin D3 (2000 IU)"], str(out))
    push([d3], {today: [dose("b", d3, t0)]})
    out = ms.call_tool(m, "medications", {"days": 7})
    check("medications: a named day is replaced whole, the list too, other days stay",
          [i["name"] for i in out["items"]] == ["Vitamin D3"]
          and out["daily"] == {yday: ["Vitamin D3 (2000 IU)"], today: ["Vitamin D3 (2000 IU)"]},
          str(out))
    push([d3], {today: []})
    check("medications: an empty day clears that day",
          list(ms.call_tool(m, "medications", {"from": today, "to": today})["daily"]) == [])
    got = push([{"id": "", "name": "x"}, "junk",
                {"id": "i9", "name": "  Iron   tablets ", "kind": "potion"}],
               {"not-a-day": [], today: ["junk", {"id": "z", "name": "Iron"},
                                         dose("d", d3, float("nan"))]})
    out = ms.call_tool(m, "medications", {"from": today, "to": today})
    check("medications: junk rows are stepped over, text is tidied, an unknown kind is a medication",
          got.get("ok") is True
          and [(i["name"], i["kind"]) for i in out["items"]] == [("Iron tablets", "medication")]
          and out["doses"] == [], str((got, out)))
    raises("medications: a malformed push is refused, not a crash",
           lambda: m.ingest({"stream": "medications", "items": "nope"}), "")
    check("medications: the tool is listed as a read",
          any(t["name"] == "medications" and t["annotations"]["readOnlyHint"] is True
              for t in ms.ANNOTATED_TOOLS))


def source_metrics():
    m = mirror()
    today = m.today()
    yday = ms._shift(today, -1)

    def push(key, days, unit="count"):
        return m.ingest({"schema": 1, "seq": 1, "stream": "daily_series", "type": key,
                         "unit": unit, "tz_offset_seconds": 0, "days": days, "deleted": []})

    push("polar_steps", {yday: 9120, today: 4310})
    push("garmin_body_battery_high", {today: 82})
    # Apple Health's own steps for the same day, a different number.
    at = ms.datetime.now(ms.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    m.ingest({"stream": "step_count", "tz_offset_seconds": 0, "deleted": [],
              "added": [{"uuid": "S1", "start": at, "end": at, "value": 5000,
                         "unit": "count", "source": "iPhone"}]})
    listed = json.dumps(ms.call_tool(m, "list_metrics", {}))
    check("source metrics: each is listed as its own metric",
          "polar_steps" in listed and "garmin_body_battery_high" in listed, listed[:300])
    out = ms.call_tool(m, "metric_daily", {"metric": "polar_steps", "days": 7})
    text = json.dumps(out)
    check("source metrics: metric_daily reads the day values",
          out["metric"] == "polar_steps" and "9120" in text and "4310" in text, text[:300])
    steps = json.dumps(ms.call_tool(m, "metric_daily", {"metric": "step_count", "days": 7}))
    check("source metrics: nothing is added to Apple Health's steps",
          "5000" in steps and "9310" not in steps and "4310" not in steps, steps[:300])
    raises("source metrics: metric_samples says to use metric_daily",
           lambda: ms.call_tool(m, "metric_samples", {"metric": "polar_steps"}),
           "comes from Polar as one value a day")
    raises("source metrics: a source key with no data is unknown",
           lambda: ms.call_tool(m, "metric_daily", {"metric": "wahoo_ride_km"}), "unknown metric")
    polar = ms.tool_result(out)
    garmin = ms.tool_result(ms.call_tool(
        m, "metric_daily", {"metric": "garmin_body_battery_high", "days": 7}))
    check("source metrics: Garmin data carries Garmin's sentence, beside the data",
          len(polar["content"]) == 1 and len(garmin["content"]) == 2
          and garmin["content"][1]["text"] == ms.GARMIN_NOTE
          and "Garmin device-sourced" not in json.dumps(garmin["structuredContent"]),
          str(garmin["content"]))
    check("the RMSSD key of 1.7.x is known",
          ms.KEYMAP["heart_rate_variability_rmssd"][0]
          == "HKQuantityTypeIdentifierHeartRateVariabilityRMSSD")


def entry_ids():
    m = mirror()
    queued = []
    call = lambda name, args=None, **kw: ms.call_tool(
        m, name, args or {}, on_queued=lambda k, i: queued.append((k, i)), **kw)
    kinds = ["meal", "edit", "delete", "undo", "water", "weight", "bodyfat"]

    def sample(stream, uuid, value, entry=None):
        at = (ms.datetime.now(ms.timezone.utc) - ms.timedelta(minutes=1)
              ).strftime("%Y-%m-%dT%H:%M:%SZ")
        row = {"uuid": uuid, "start": at, "end": at, "value": value, "source": "Marrow"}
        if entry:
            row["entry"] = entry
        return m.ingest({"stream": stream, "tz_offset_seconds": 0, "added": [row],
                         "deleted": []})

    # A phone before 1.7.1 names no ids.
    m.set_device({"write_enabled": True, "tz_offset_seconds": 0, "kinds": kinds})
    old = call("log_water", {"ml": 300})
    check("entry ids: an older phone gets no id and no undo promise",
          old["status"] == "queued" and "entry_ids" not in old and "undo" not in old, str(old))
    m.inbox_ack([{"id": old["id"], "ok": True, "entry_ids": []}])
    raises("entry ids: its applied water can only be removed in the app",
           lambda: call("undo_entry", {"id": old["id"]}), "only be removed in the app")

    # A 1.7.1 or later phone.
    m.set_device({"write_enabled": True, "tz_offset_seconds": 0, "kinds": kinds + ["sampleids"]})
    water = call("log_water", {"ml": 500})
    wid = water["id"] + "-0"
    check("entry ids: log_water returns its entry id and the undo hint",
          water.get("entry_ids") == [wid] and "undo" in water, str(water))
    weight = call("log_weight", {"kg": 81.4, "body_fat_percent": 18.5})
    kid = weight["id"] + "-0"
    check("entry ids: log_weight returns the weight's id and its body fat's",
          weight.get("entry_ids") == [kid, weight["id"] + "-1"], str(weight))
    m.inbox_ack([{"id": water["id"], "ok": True, "entry_ids": [wid]},
                 {"id": weight["id"], "ok": True,
                  "entry_ids": [kid, weight["id"] + "-1"]}])
    sample("dietary_water", "W-AI", 0.5, wid)
    sample("body_mass", "K-AI", 81.4, kid)
    sample("body_mass", "K-OWN", 80.0)
    rows = call("metric_samples", {"metric": "body_mass", "days": 3})
    text = json.dumps(rows)
    check("entry ids: the AI's weight row carries its id, the user's own does not",
          text.count('"id"') == 1 and kid in text, text[:400])
    check("entry ids: the server finds the sample by its id",
          m.sample_entry(kid) is not None and m.sample_entry(kid)[0] == "weight"
          and m.sample_entry(wid)[0] == "water", str(m.sample_entry(kid)))
    undo = call("undo_entry", {"id": water["id"]})
    check("entry ids: applied water can now be undone from the server",
          undo.get("status") == "queued", str(undo))
    waiting = [i for i in m.inbox_items(limit=50)["items"] if i["kind"] == "undo"]
    check("entry ids: the phone is told which sample to remove",
          len(waiting) == 1 and waiting[0]["payload"].get("entry_ids") == [wid], str(waiting))


def compressed_push():
    body = json.dumps({"stream": "step_count", "added": [], "deleted": []}).encode()
    raw = zlib.compressobj(wbits=-15)
    deflated = raw.compress(body) + raw.flush()
    check("inflate: raw DEFLATE as the iPhone sends it", ms.inflate(deflated, 1 << 20) == body)
    check("inflate: zlib and gzip too",
          ms.inflate(zlib.compress(body), 1 << 20) == body
          and ms.inflate(gzip.compress(body), 1 << 20) == body)
    check("inflate: a body over the limit is refused",
          ms.inflate(zlib.compress(b"0" * 5000), 1000) is None)
    check("inflate: junk and a cut body are refused",
          ms.inflate(b"not compressed", 1000) is None
          and ms.inflate(deflated[:-4], 1 << 20) is None)

    # Over HTTP, as a paired phone does it.
    m = mirror("http")
    at = ms.datetime.now(ms.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    push = json.dumps({"schema": 1, "seq": 1, "stream": "step_count",
                       "tz_offset_seconds": 0, "deleted": [],
                       "added": [{"uuid": "Z1", "start": at, "end": at, "value": 1234,
                                  "unit": "count", "source": "iPhone"}]}).encode()
    comp = zlib.compressobj(wbits=-15)
    packed = comp.compress(push) + comp.flush()
    handler = ms.make_handler(m, "app-token", "mcp-token", {})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        def post(data, headers):
            c = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            c.request("POST", "/ingest", body=data,
                      headers={"Content-Type": "application/json", **headers})
            r = c.getresponse()
            out = (r.status, r.read())
            c.close()
            return out
        code, _ = post(packed, {"Content-Encoding": "deflate"})
        check("a compressed push without the token is refused before anything is inflated",
              code == 401, str(code))
        code, text = post(packed, {"Content-Encoding": "deflate",
                                   "X-HealthBridge-Token": "app-token"})
        check("a compressed push from the paired phone is taken",
              code == 200 and json.loads(text).get("added") == 1, f"{code} {text[:200]}")
        code, _ = post(push, {"Content-Encoding": "br", "X-HealthBridge-Token": "app-token"})
        check("an encoding the server does not know is a 415", code == 415, str(code))
        code, text = post(push, {"X-HealthBridge-Token": "app-token"})
        check("a plain push still works", code == 200, f"{code} {text[:200]}")
    finally:
        srv.shutdown()
        srv.server_close()
    steps = json.dumps(ms.call_tool(m, "metric_daily", {"metric": "step_count", "days": 3}))
    check("and its data reads back", "1234" in steps, steps[:300])


def release():
    # The package says its version in pyproject.toml. The app repo's copy
    # of this file may carry its own (the one place the two may differ).
    project = ROOT / "pyproject.toml"
    if project.exists():
        want = re.search(r'^version = "([^"]+)"', project.read_text(), re.M).group(1)
        check(f"the server says {want}, as pyproject.toml does", ms.__version__ == want, ms.__version__)
        others = {"server.json": re.findall(r'"version": "([^"]+)"', (ROOT / "server.json").read_text()),
                  "mcpb/manifest.json": json.loads((ROOT / "mcpb" / "manifest.json").read_text())["version"]}
        check("server.json and the bundle manifest carry the same version",
              others["server.json"] == [want, want] and others["mcpb/manifest.json"] == want, str(others))
    else:
        check("the server says a version", re.fullmatch(r"\d+\.\d+\.\d+", ms.__version__) is not None,
              ms.__version__)
    reads = [t["name"] for t in ms.ANNOTATED_READ_TOOLS]
    listed = [t["name"] for t in ms.listed_tools(mirror("fresh"), writes=False)]
    check("a fresh self-hosted server lists thirteen reads, medications not among them",
          len(listed) == 13 and "medications" not in listed
          and listed == [n for n in reads if n != "medications"], str(listed))
    src = (Path(ms.__file__)).read_text()
    check("no em dash in the server file", "—" not in src)


def main():
    for part in (medications, source_metrics, entry_ids, compressed_push, release):
        part()
    print()
    if fails:
        print(f"{len(fails)} FAILED: " + ", ".join(fails))
        sys.exit(1)
    print("all passed")


if __name__ == "__main__":
    main()
