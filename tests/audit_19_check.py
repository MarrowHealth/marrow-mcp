#!/usr/bin/env python3
"""What the end to end run before app 1.9 found in the mirror, with made-up
data (own server and Cloud MCP, the same file in both repos):

  - an AI set a food to 300, then 350, then 300 and it stayed at 350,
  - one diary day that no calendar has (2026-02-30) stopped four tools for
    good, also after the day was sent again,
  - a metric that had not arrived yet was called unknown,
  - day values and samples came without their unit.

    python3 tests/audit_19_check.py
"""
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for where in (ROOT / "server" / "selfhost", ROOT):
    if (where / "marrow_server.py").exists():
        sys.path.insert(0, str(where))
        break
import marrow_server as ms  # noqa: E402

fails = []
TODAY = "2026-12-07"
KINDS = ["meal", "water", "weight", "edit", "delete", "undo", "targets", "sampleids"]


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  {detail}" if not ok and detail != "" else ""))
    if not ok:
        fails.append(name)


def mirror():
    m = ms.Mirror(Path(tempfile.mkdtemp()) / "data")
    m.set_device({"write_enabled": True, "tz_offset_seconds": 0, "kinds": KINDS})
    m.local_now = lambda: ms.datetime(2026, 12, 7, 22, 0)
    return m


def food(eid, day=TODAY, kcal=200.0):
    return {"id": eid, "meal": "lunch", "name": "Rice", "grams": 100, "kcal": kcal, "protein": 4.0,
            "carbs": 40.0, "fat": 1.0,
            "created": ms.datetime.fromisoformat(day + "T12:00:00+00:00").timestamp()}


def diary(m, day, entries):
    return m.ingest({"stream": "diary_day", "day": day, "tz_offset_seconds": 0, "entries": entries})


def values(m, key, days, unit="count"):
    return m.ingest({"stream": "daily_series", "type": key, "unit": unit, "days": days, "deleted": []})


def samples(m, stream, day, value, unit, uid):
    at = day + "T12:00:00Z"
    return m.ingest({"stream": stream, "native_scale": 1, "tz_offset_seconds": 0,
                     "deleted": [], "added": [{"uuid": uid, "start": at, "end": at, "value": value,
                                               "unit": unit, "source": "Marrow"}]})


def call(m, name, **args):
    return ms.call_tool(m, name, args)


def error(fn):
    try:
        fn()
    except ValueError as e:
        return str(e)
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return ""


def waiting(m, kind):
    return [i["payload"] for i in m.inbox_items()["items"] if i["kind"] == kind]


def corrections():
    m = mirror()
    diary(m, TODAY, [food("a"), food("b")])

    def edit(eid, **v):
        return call(m, "edit_entry", entry_id=eid, **v)["status"]

    said = [edit("a", kcal=k) for k in (300, 350, 300)]
    check("edit: 300, 350, 300 is three changes", said == ["queued"] * 3, said)
    check("edit: the phone applies 300 last",
          [p["set"]["kcal"] for p in waiting(m, "edit")] == [300, 350, 300], waiting(m, "edit"))
    check("edit: the last one sent again is a repeat",
          edit("a", kcal=300) == "duplicate" and len(waiting(m, "edit")) == 3)
    check("edit: another entry does not come between",
          edit("b", kcal=90) == "queued" and edit("a", kcal=300) == "duplicate")
    check("edit: a scale sent twice in a row counts once",
          [edit("b", scale=2), edit("b", scale=2)] == ["queued", "duplicate"])
    said = [call(m, "set_targets", kcal=k)["status"] for k in (2000, 2200, 2000, 2000)]
    check("targets: the same, back and forth", said == ["queued"] * 3 + ["duplicate"], said)
    # A key the AI passes means the same call, whatever came between.
    said = [edit("a", kcal=k, idempotency_key=i) for k, i in ((410, "x"), (420, "y"), (410, "x"))]
    check("edit: a key still names one call", said == ["queued", "queued", "duplicate"], said)

    # What adds something new must not add up when two calls are both repeated.
    def meal(n):
        return call(m, "log_meal", day=TODAY, meal="dinner", items=[
            {"name": n, "kcal": 100, "protein_g": 1, "carbs_g": 1, "fat_g": 1}])["status"]

    said = [meal(n) for n in ("Soup", "Bread", "Soup", "Bread")]
    check("meals: two sent together and both sent again are two",
          said == ["queued", "queued", "duplicate", "duplicate"], said)


def impossible_days():
    m = mirror()
    for day in ("2026-02-30", "2026-13-45", "9999-99-99", "2025-02-29", "0001-01-01"):
        said = error(lambda: diary(m, day, [food("x")]))
        check(f"day: a diary day {day} is refused in words", "is not a real date" in said, said)
    check("day: a leap day is taken", diary(m, "2024-02-29", [food("x", "2024-02-29")])["added"] == 1)
    check("day: a day value for one is left out",
          values(m, "step_count", {"2026-11-31": 5, TODAY: 7})["added"] == 1)

    def filled():
        m = mirror()
        for n in range(1, 8):
            day = f"2026-12-0{n}"
            diary(m, day, [food(f"f{n}", day)])
            samples(m, "dietary_energy", day, 200, "kcal", f"e{n}")
            samples(m, "step_count", day, 1000 + n, "count", f"s{n}")
        values(m, "polar_steps", {TODAY: 900})
        return m

    asks = []
    for t in ms.READ_TOOLS:
        name = t["name"]
        if name.startswith("metric_"):
            asks.append((name, {"metric": "step_count"}))
        elif name == "baselines":
            asks.append((name, {"metrics": ["dietary_energy_consumed", "step_count", "polar_steps"]}))
        elif name != "lab_results" and not t["inputSchema"].get("required"):
            asks.append((name, {}))

    def answers(m):
        out = {}
        for name, args in asks:
            try:
                out[name] = json.dumps(ms.call_tool(m, name, args), sort_keys=True)
            except Exception as e:
                out[name] = f"FAILED {type(e).__name__}: {e}"
        return out

    # As an earlier version stored them: before every other day, inside the
    # window the tools look at, and past the end of the calendar.
    clean, m = answers(filled()), filled()
    bad = ("2026-02-30", "2026-11-31", "2026-13-45", "9999-99-99", "0001-01-01", "tomorrow")
    for n, day in enumerate(bad):
        m.conn.execute("INSERT INTO diary(entry_id,day,meal,name,kcal,protein,carbs,fat,logged_at) "
                       "VALUES(?,?,'lunch','Rice',500,1,1,1,?)", (f"bad{n}", day, food("x")["created"]))
        m.conn.execute("INSERT INTO wb_state(k,v) VALUES(?,?)", ("diary_day:" + day, str(time.time())))
        for key in ("step_count", "dietary_energy", "polar_steps", "wahoo_ride_km"):
            m.conn.execute("INSERT INTO daily_verified(type,day,value,unit) VALUES(?,?,5,'count')", (key, day))
        m.conn.execute("INSERT INTO med_doses(dose_id,name,day,taken_at) VALUES(?,'Vitamin D',?,1)",
                       (f"bd{n}", day))
    m.conn.commit()
    got = answers(m)
    for name in clean:
        check(f"day: {name} works in the made-up store", not clean[name].startswith("FAILED"), clean[name])
        check(f"day: {name} reads past stored ones as if they were not there",
              clean[name] == got[name], f"\n  {clean[name][:600]}\n  {got[name][:600]}")


def not_here_yet():
    m = mirror()
    line = "The first copy is on its way."
    for name in ("metric_daily", "metric_samples"):
        said = error(lambda: ms.call_tool(m, name, {"metric": "step_count"}, copying=line))
        check(f"copy: {name} says not here yet, and why", "unknown metric" not in said and line in said, said)
        said = error(lambda: ms.call_tool(m, name, {"metric": "step_count"}))
        check(f"copy: {name} keeps its words once the copy is in",
              said.startswith("unknown metric: step_count"), said)
    if not hasattr(m, "copy_note"):      # Cloud MCP has its own: connect_storage_check.py
        return
    check("copy: nothing here says so", m.copy_note() == ms.COPY_MISSING_NOTE)
    values(m, "step_count", {TODAY: 7})
    check("copy: the first push is here", m.copy_note() == ms.COPY_STARTED_NOTE)
    for minutes, want in ((59, ms.COPY_STARTED_NOTE), (61, None), (60 * 24 * 200, None)):
        at = ms.datetime.fromtimestamp(time.time() - minutes * 60).isoformat(timespec="seconds")
        m.conn.execute("UPDATE ingest_log SET ts=?", (at,))
        values(m, "step_count", {TODAY: 7})
        check(f"copy: {minutes} minutes after the first push", m.copy_note() == want, m.copy_note())


def units():
    if not hasattr(ms, "_unit"):         # the way back answers as it always did
        return
    m = mirror()
    samples(m, "walking_running_distance", TODAY, 9762.39, "m", "w1")
    samples(m, "step_count", TODAY, 97, "count", "o1")
    values(m, "polar_steps", {TODAY: 900})
    for key, unit, value in (("walking_running_distance", "m", 9762.39), ("step_count", "count", 97)):
        d = call(m, "metric_daily", metric=key)
        check(f"unit: {key} by day", d.get("unit") == unit and d["days"] == {TODAY: value}, d)
        s = call(m, "metric_samples", metric=key)[0]
        check(f"unit: {key} by reading", s.get("unit") == unit and s["value"] == value, s)
    d = call(m, "metric_daily", metric="polar_steps")
    check("unit: a direct source's day values", d.get("unit") == "count", d)
    m.ingest({"stream": "sleep", "tz_offset_seconds": 0, "deleted": [], "added": [
        {"uuid": "z", "start": "2026-12-07T01:00:00Z", "end": "2026-12-07T02:00:00Z",
         "stage": "core", "source": "Ring"}]})
    s = call(m, "metric_samples", metric="sleep_analysis")[0]
    check("unit: a stage of sleep is a word and has none", "unit" not in s, s)


def time_label():
    blank = ms.Mirror(Path(tempfile.mkdtemp()) / "data")
    check("brief: unknown phone time is UTC", call(blank, "daily_brief")["as_of"].endswith(" UTC"))
    check("brief: confirmed zero offset is phone time", call(mirror(), "daily_brief")["as_of"].endswith(" phone time"))
    note_file = ROOT / "server/connect/marrow_connect.py"
    note = note_file.read_text().split("COPY_STARTED_NOTE = ", 1)[1].split('")', 1)[0] if note_file.exists() else ms.COPY_STARTED_NOTE
    check("recent copy does not promise an unfinished transfer", "may still" in note)


time_label()


def daily_sleep():
    m = mirror()
    m.ingest({"stream": "sleep", "tz_offset_seconds": 0, "deleted": [], "added": [
        {"uuid": "night", "start": "2026-12-06T23:00:00Z", "end": "2026-12-07T06:30:00Z",
         "stage": "core", "source": "Ring"}]})
    args = {"from": TODAY, "to": TODAY}
    summary = call(m, "health_summary", **args)["sleep_hours"]
    actual = call(m, "metric_daily", metric="sleep_hours", **args)
    check("sleep: daily has wake-day hours", actual["days"] == summary == {TODAY: 7.5} and actual["unit"] == "h")
    earlier = call(m, "metric_daily", metric="sleep_hours", **{"from": "2026-12-06", "to": "2026-12-06"})
    check("sleep: no spill into the evening", earlier["days"] == {})
    if (ROOT / "server/connect/ai_scope.py").exists():
        sys.path.insert(0, str(ROOT / "server/connect"))
        import ai_scope
        hidden = ai_scope.Scope(off=["sleep"])
        check("sleep: access off rejects the daily key", bool(ai_scope.refusal(
            "metric_daily", {"metric": "sleep_hours"}, hidden)))


def daily_without_raw():
    # ConnectCopy drops old dense samples, including on the first link.
    # The phone still sends daily_series. No raw row need ever arrive.
    m = mirror()
    old = "2026-09-01"
    values(m, "step_count", {old: 4321})
    values(m, "walking_running_distance", {old: 1950}, "m")
    values(m, "running_speed", {old: 3.25}, "m/s")
    values(m, "not_a_public_metric", {old: 9})
    values(m, "unmapped_private_marker", {old: 9})
    names = {r["key"]: r for r in call(m, "list_metrics")}
    check("old-only: listed with the phone's days and no invented samples",
          "step_count" in names and names["step_count"]["first_day"] == old and
          names["step_count"]["latest_day"] == old and names["step_count"]["records"] == 0)
    check("old-only: unknown and private keys stay out",
          not m.resolve("not_a_public_metric") and not m.resolve("unmapped_private_marker")
          and "not_a_public_metric" not in names and "unmapped_private_marker" not in names)
    window = {"from": old, "to": old}
    for key, want in [("step_count", 4321), ("walking_running_distance", 1950),
                      ("distance_walking_running", 1950), ("running_speed", 3.25)]:
        got = {}
        try:
            got = call(m, "metric_daily", metric=key, **window)
        except ValueError:
            pass
        check("old-only: " + key, got.get("days") == {old: want}, got)
    check("old-only: summary", call(m, "health_summary", **window).get("step_count") == {old: 4321})
    if m.resolve("step_count"):
        check("old-only: no fabricated samples", call(m, "metric_samples", metric="step_count", **window) == [])
    samples(m, "step_count", old, 1234, "count", "one")
    check("raw rows arriving later do not double the day or its type",
          call(m, "metric_daily", metric="step_count", **window)["days"] == {old: 4321}
          and len([r for r in call(m, "list_metrics") if r["key"] == "step_count"]) == 1)
    m.ingest({"stream": "daily_series", "type": "walking_running_distance", "days": {}, "deleted": [old]})
    check("old-only: deleting the last day removes the type",
          not m.resolve("distance_walking_running") and
          "distance_walking_running" not in {r["key"] for r in call(m, "list_metrics")})


daily_without_raw()
daily_sleep()
corrections()

impossible_days()
not_here_yet()
units()
print()
if fails:
    print(f"{len(fails)} FAILED: " + "; ".join(fails))
    sys.exit(1)
print("audit 1.9: all checks passed")
