#!/usr/bin/env python3
"""Medications on a mirror (self-host and Cloud MCP), with made-up data.

The phone's `medications` push is filed (the list replaces the list, a named
day replaces that day), the `medications` tool reads it back, and the tool
is listed only for a mirror whose phone has sent some: through app 1.7.6
medications stay on the phone, and an empty list must not read as "this
person takes nothing". On Cloud MCP the same data follows the copy rules:
the raw window and the daily trim leave it alone, the push is journaled and
pruned with the rest, and an emptied copy holds none of it.

    python3 tests/medications_check.py
"""
import json
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for where in (ROOT / "server" / "selfhost", ROOT):
    if (where / "marrow_server.py").exists():
        sys.path.insert(0, str(where))
        break
import marrow_server as ms  # noqa: E402

try:
    sys.path.insert(0, str(ROOT / "server" / "connect"))
    import marrow_connect as mc  # noqa: E402
except ImportError:
    mc = None                    # the open-source package: no Connect

HOSTED = hasattr(ms.Mirror, "trim_targets")
HR = "HKQuantityTypeIdentifierHeartRate"
fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  {detail}" if not ok and detail != "" else ""))
    if not ok:
        fails.append(name)


D3 = {"id": "i1", "name": "Vitamin D3", "dose": "2000 IU", "kind": "vitamin",
      "usual_time": "08:00", "archived": False}
MAG = {"id": "i2", "name": "Magnesium", "dose": "400 mg", "kind": "supplement",
       "archived": False}


def dose(did, item, at):
    return {"id": did, "item_id": item["id"], "name": item["name"],
            "dose": item["dose"], "kind": item["kind"], "taken_at": at}


def meds_push(m, items, days):
    return m.ingest({"schema": 1, "seq": 1, "stream": "medications",
                     "tz_offset_seconds": 0, "added": [], "deleted": [],
                     "items": items, "days": days})


def names(tools):
    return [t["name"] for t in tools]


def reads_and_writes(tmp):
    m = ms.Mirror(tmp / "meds")
    today = m.today()
    yday = ms._shift(today, -1)
    t0 = time.time()

    # ---- before the phone sends any ----
    check("not listed for a mirror that never got medications",
          "medications" not in names(ms.listed_tools(m))
          and "medications" not in names(ms.listed_tools(m, writes=False)))
    check("the rest of the list is as it was",
          names(ms.listed_tools(m)) == [n for n in names(ms.ANNOTATED_TOOLS)
                                        if n != "medications" and n not in ms.OPT_IN_TOOLS]
          and names(ms.listed_tools(m, writes=False))
          == [n for n in names(ms.ANNOTATED_READ_TOOLS) if n != "medications"])
    empty = ms.call_tool(m, "medications", {})
    check("called anyway it answers with nothing, no fault",
          empty["items"] == [] and empty["doses"] == [] and empty["daily"] == {}, str(empty))

    # ---- the push ----
    got = meds_push(m, [D3, MAG], {yday: [dose("a", D3, t0 - 86400)],
                                   today: [dose("b", D3, t0), dose("c", MAG, t0 + 60)]})
    check("the push is taken", got.get("ok") is True and got.get("added") == 5
          and got.get("days") == 2, str(got))
    check("now the tool is listed, with the reads and with the writes",
          "medications" in names(ms.listed_tools(m))
          and "medications" in names(ms.listed_tools(m, writes=False))
          and ms.listed_tools(m) == [t for t in ms.ANNOTATED_TOOLS if t["name"] not in ms.OPT_IN_TOOLS])
    tool = next(t for t in ms.ANNOTATED_TOOLS if t["name"] == "medications")
    check("it is a read with a title",
          tool["annotations"]["readOnlyHint"] is True and tool.get("title")
          and "—" not in tool["description"] and ";" not in tool["description"], str(tool))
    out = ms.call_tool(m, "medications", {"days": 7})
    check("the list reads back with dose, kind and usual time",
          [(i["name"], i["dose"], i["kind"], i.get("usual_time")) for i in out["items"]]
          == [("Magnesium", "400 mg", "supplement", None),
              ("Vitamin D3", "2000 IU", "vitamin", "08:00")], str(out["items"]))
    check("every dose, oldest first, and by day",
          [d["name"] for d in out["doses"]] == ["Vitamin D3", "Vitamin D3", "Magnesium"]
          and out["daily"].get(today) == ["Vitamin D3 (2000 IU)", "Magnesium (400 mg)"]
          and out["daily"].get(yday) == ["Vitamin D3 (2000 IU)"], str(out))
    check("a window leaves out the days outside it",
          list(ms.call_tool(m, "medications", {"from": today, "to": today})["daily"]) == [today])
    meds_push(m, [D3], {today: [dose("b", D3, t0)]})
    out = ms.call_tool(m, "medications", {"days": 7})
    check("a named day is replaced whole, the list too, other days stay",
          [i["name"] for i in out["items"]] == ["Vitamin D3"]
          and out["daily"] == {yday: ["Vitamin D3 (2000 IU)"], today: ["Vitamin D3 (2000 IU)"]},
          str(out))
    meds_push(m, [D3], {today: []})
    check("an empty day clears that day",
          list(ms.call_tool(m, "medications", {"from": today, "to": today})["daily"]) == [])
    got = meds_push(m, [{"id": "", "name": "x"}, "junk",
                        {"id": "i9", "name": "  Iron   tablets ", "kind": "potion"}],
                    {"not-a-day": [], today: ["junk", {"id": "z", "name": "Iron"},
                                              dose("d", D3, float("nan"))]})
    out = ms.call_tool(m, "medications", {"from": today, "to": today})
    check("junk rows are stepped over, text is tidied, an unknown kind is a medication",
          got.get("ok") is True
          and [(i["name"], i["kind"]) for i in out["items"]] == [("Iron tablets", "medication")]
          and out["doses"] == [], str((got, out)))
    try:
        m.ingest({"stream": "medications", "items": "nope"})
        refused = False
    except ValueError:
        refused = True
    check("a malformed push is refused, not a crash", refused)
    huge = [{"id": f"i{n}", "name": f"Item {n}"} for n in range(ms.MED_MAX_ITEMS + 50)]
    many = [dose(f"d{n}", D3, t0 + n) for n in range(ms.MED_MAX_DOSES_PER_DAY + 50)]
    meds_push(m, huge, {today: many})
    out = ms.call_tool(m, "medications", {"from": today, "to": today})
    check("the list and a day's doses are capped",
          len(out["items"]) == ms.MED_MAX_ITEMS and len(out["doses"]) == ms.MED_MAX_DOSES_PER_DAY,
          f"{len(out['items'])} {len(out['doses'])}")
    meds_push(m, [], {today: []})
    check("a phone that removed everything still lists the tool, which answers with nothing",
          "medications" in names(ms.listed_tools(m))
          and ms.call_tool(m, "medications", {"days": 7})["items"] == [])


def hosted_copy(tmp):
    """Cloud MCP: the copy rules reach medications like everything else."""
    def day(n):
        return (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%d")

    def stamp(n, minute=0):
        t = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
        return (t - timedelta(days=n) + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")

    m = ms.Mirror(tmp / "hosted", raw_days=30)
    old, t0 = day(200), time.time()
    meds_push(m, [D3], {old: [dose("o", D3, t0 - 200 * 86400)], day(0): [dose("n", D3, t0)]})
    # A dense stream beside it, old days scored by the phone, so the trim has work.
    m.ingest({"stream": "daily_series", "type": "heart_rate", "unit": "count/min",
              "tz_offset_seconds": 0, "days": {day(n): 61 for n in range(40, 50)}, "deleted": []})
    rows = [{"uuid": f"h-{n}-{i}", "start": stamp(n, i), "end": stamp(n, i), "value": 60,
             "unit": "count/min", "source": "Watch"}
            for n in list(range(0, 30)) + list(range(40, 50)) for i in range(6)]
    m.raw_days, keep = None, m.raw_days          # let the old rows in, then trim them
    m.ingest({"stream": "heart_rate", "hk_type": HR, "tz_offset_seconds": 0,
              "added": rows, "deleted": []})
    m.raw_days = keep
    trimmed = sum(m.trim_raw(t, floor) for t, floor in m.trim_targets())
    out = ms.call_tool(m, "medications", {"days": 400})
    check("hosted: the trim took old raw rows and no medication",
          trimmed == 60 and sorted(out["daily"]) == [old, day(0)], f"{trimmed} {out['daily']}")
    journal = (m.staging / f"{datetime.now().strftime('%Y-%m-%d')}.jsonl").read_text()
    check("hosted: the push is in the day's journal like any other",
          '"stream": "medications"' in journal or '"stream":"medications"' in journal)
    pm = ms.Mirror(tmp / "prune", staging_days=7)
    meds_push(pm, [D3], {day(0): [dose("p", D3, t0)]})
    today_file = pm.staging / f"{datetime.now().strftime('%Y-%m-%d')}.jsonl"
    aged = pm.staging / f"{(datetime.now() - timedelta(days=9)).strftime('%Y-%m-%d')}.jsonl"
    today_file.rename(aged)
    pm._prune_staging()
    check("hosted: and leaves with it after the staging days", not aged.exists())

    only = ms.Mirror(tmp / "only", raw_days=30)
    check("hosted: an empty copy holds nothing", not only.has_data())
    meds_push(only, [D3], {day(0): [dose("q", D3, t0)]})
    check("hosted: a copy with medications alone counts as holding data", only.has_data())
    only.clear_data()
    check("hosted: emptying the copy removes the list and every dose",
          not only.has_data()
          and only.conn.execute("SELECT COUNT(*) FROM med_items").fetchone()[0] == 0
          and only.conn.execute("SELECT COUNT(*) FROM med_doses").fetchone()[0] == 0)
    check("hosted: the tool stays listed for that phone, and reads nothing until the refill",
          "medications" in names(ms.listed_tools(only))
          and ms.call_tool(only, "medications", {"days": 400})["doses"] == [])
    meds_push(only, [D3], {old: [dose("o", D3, t0 - 200 * 86400)]})
    check("hosted: the refill (every day that has a dose) brings them back",
          list(ms.call_tool(only, "medications", {"days": 400})["daily"]) == [old])


def connect_rules(tmp):
    """Registry.maintain on a copy that holds only medications, and what
    the sign-in page says."""
    reg = mc.Registry(tmp / "reg", mirror_opts={"raw_days": 30})

    def tenant(created_days_ago, last_push_days):
        t = reg.create()
        t.meta.update({"created": mc.now() - created_days_ago * 86400, "copy_cap": mc.now()})
        t.save_meta()
        meds_push(t.mirror, [D3], {t.mirror.today(): [dose("x", D3, time.time())]})
        ts = (datetime.now() - timedelta(days=last_push_days)).isoformat(timespec="seconds")
        t.mirror.conn.execute("UPDATE ingest_log SET ts=?", (ts,))
        t.mirror.conn.commit()
        return t

    no_ai, young = tenant(20, 1), tenant(3, 1)
    idle = tenant(90, 40)
    idle.grants["clients"]["c1"] = {"client_name": "Test AI", "granted_at": mc.now()}
    idle.grants["tokens"][mc.h("tok-" + idle.id)] = {
        "client_id": "c1", "scope": "health:read", "iat": mc.now(),
        "exp": mc.now() + 86400, "calls": 0}
    idle.save_grants()
    counts = reg.maintain()
    check("connect: 14 days without an AI empties a copy of medications alone",
          counts.get("cleared_no_ai") == 1 and not no_ai.mirror.has_data()
          and no_ai.meta.get("copy") == "waiting", str(counts))
    check("connect: 30 days without a push empties one too",
          counts.get("cleared_idle") == 1 and not idle.mirror.has_data()
          and idle.copy_flag() == "refill", str(counts))
    check("connect: a young copy keeps its medications",
          young.mirror.has_data()
          and ms.call_tool(young.mirror, "medications", {})["items"] != [])
    fresh = reg.create()
    check("connect: each tenant's list follows its own phone",
          "medications" in names(ms.listed_tools(young.mirror))
          and "medications" not in names(ms.listed_tools(fresh.mirror)))
    check("connect: the sign-in page names medications among what an AI can read",
          mc.TOOL_DATA.get("medications") == ("read", ("medications and supplements",))
          and "medications and supplements" in mc.disclosure())
    check("connect: every tool has its words for that page",
          all(t["name"] in mc.TOOL_DATA for t in mc.TOOLS),
          str([t["name"] for t in mc.TOOLS if t["name"] not in mc.TOOL_DATA]))


def main():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        reads_and_writes(tmp)
        if HOSTED:
            hosted_copy(tmp)
        if mc is not None and HOSTED:
            connect_rules(tmp)
    print()
    if fails:
        print(f"{len(fails)} FAILED: " + ", ".join(fails))
        sys.exit(1)
    print("PASS (medications): filed, read back, listed once the phone sends them"
          + (", copy rules" if HOSTED else ""))


if __name__ == "__main__":
    main()
