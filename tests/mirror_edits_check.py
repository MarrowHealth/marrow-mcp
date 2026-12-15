#!/usr/bin/env python3
"""The mirror (self-host and Cloud MCP) after an edit or a delete: nothing
stale, nothing counted twice (support, 2026-12-08, Cloud MCP on 1.7.4).

What was reported, each rebuilt here from made-up data:
  - a dinner an AI edited twice read as three calorie samples in
    metric_samples and health_summary (523 + 915.25 + 1068.1) while
    nutrition_log and the app said 1068.1,
  - a food an AI removed was still listed by nutrition_log,
  - data_quality said verified_days 0 for calories, fat and carbs.
And the same kind of fault found next to them: a deleted sample left its
day's total as it was.

    python3 tests/mirror_edits_check.py
"""
import re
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

ENERGY = "HKQuantityTypeIdentifierDietaryEnergyConsumed"
PROTEIN = "HKQuantityTypeIdentifierDietaryProtein"
FIBER = "HKQuantityTypeIdentifierDietaryFiber"
WATER = "HKQuantityTypeIdentifierDietaryWater"
DAY = "2026-12-07"
TZ = 3600
fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  {detail}" if not ok and detail != "" else ""))
    if not ok:
        fails.append(name)


def mirror():
    m = ms.Mirror(Path(tempfile.mkdtemp()) / "data")
    m.set_device({"write_enabled": True, "tz_offset_seconds": TZ,
                  "kinds": ["meal", "edit", "delete", "undo", "water", "sampleids"]})
    m.local_now = lambda: ms.datetime(2026, 12, 7, 22, 0)
    return m


def epoch(clock, day=DAY):
    """A phone-local clock time on a day, as the instant the phone stores."""
    return ms.datetime.fromisoformat(f"{day}T{clock}+01:00").timestamp()


def iso(clock, day=DAY):
    at = ms.datetime.fromtimestamp(int(epoch(clock, day)), ms.timezone.utc)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def push(m, stream, hk_type, added=(), deleted=()):
    return m.ingest({"schema": 1, "stream": stream, "hk_type": hk_type,
                     "tz_offset_seconds": TZ, "native_scale": 1,
                     "added": list(added), "deleted": list(deleted)})


def sample(uuid, clock, value, source="Marrow", unit="kcal", day=DAY):
    return {"uuid": uuid, "start": iso(clock, day), "end": iso(clock, day),
            "value": value, "unit": unit, "source": source, "device": ""}


def diary(m, entries, day=DAY):
    return m.ingest({"schema": 1, "stream": "diary_day", "day": day,
                     "tz_offset_seconds": TZ, "entries": entries})


def row(entry_id, clock, kcal, protein=0.0, carbs=0.0, fat=0.0, extra=None,
        name="Dinner", day=DAY):
    e = {"id": entry_id, "meal": "dinner", "name": name, "kcal": kcal,
         "protein": protein, "carbs": carbs, "fat": fat,
         "created": epoch(clock, day) + 0.4}
    if extra:
        e["extra"] = extra
    return e


def day_values(m, key, values):
    return m.ingest({"schema": 1, "stream": "daily_series", "type": key,
                     "unit": "", "tz_offset_seconds": TZ, "days": values})


def tool(m, name, **args):
    return ms.call_tool(m, name, args)


def kcal_of(m, day=DAY):
    return tool(m, "metric_daily", metric="dietary_energy_consumed",
                **{"from": day, "to": day})["days"].get(day)


# ---- 1. A dinner edited twice while Apple Health kept the old copies ----
m = mirror()
# Breakfast, untouched. Another app's calories, never Marrow's to judge.
push(m, "dietary_energy", ENERGY, [sample("B1", "08:10:00", 410.0),
                                   sample("X1", "13:00:00", 300.0, source="Other App")])
# The dinner as logged, then as each edit rewrote it. The phone could not
# take the earlier copies out of Apple Health, so no deletion ever came.
push(m, "dietary_energy", ENERGY, [sample("D1", "19:30:00", 523.0)])
push(m, "dietary_energy", ENERGY, [sample("D2", "19:30:00", 915.25)])
push(m, "dietary_energy", ENERGY, [sample("D3", "19:30:00", 1068.09675)])
push(m, "dietary_protein", PROTEIN, [
    sample("PB", "08:10:00", 20.0, unit="g"), sample("P1", "19:30:00", 30.0, unit="g"),
    sample("P2", "19:30:00", 52.5, unit="g"), sample("P3", "19:30:00", 61.3, unit="g")])
push(m, "dietary_fiber", FIBER, [
    sample("F1", "19:30:00", 4.0, unit="g"), sample("F3", "19:30:00", 8.2, unit="g")])
diary(m, [row("m-breakfast", "08:10:00", 410.0, protein=20.0, name="Oats"),
          row("wb_df3e8aca35903348-0", "19:30:00", 1068.09675, protein=61.3,
              extra={"dietary_fiber": 8.2})])
# The phone's own day values counted the leftovers too.
day_values(m, "dietary_energy", {DAY: 410.0 + 523.0 + 915.25 + 1068.09675})
day_values(m, "dietary_protein", {DAY: 20.0 + 30.0 + 52.5 + 61.3})

got = tool(m, "metric_samples", metric="dietary_energy_consumed", **{"from": DAY, "to": DAY})
values = sorted(r["value"] for r in got)
check("metric_samples: the edited dinner is one sample, not three",
      values == [300.0, 410.0, 1068.09675], values)
check("metric_daily: calories are breakfast plus the dinner as it is now",
      abs((kcal_of(m) or 0) - 1478.09675) < 0.01, kcal_of(m))
summary = tool(m, "health_summary", **{"from": DAY, "to": DAY})
check("health_summary agrees with nutrition_log",
      abs(summary.get("dietary_energy_consumed", {}).get(DAY, 0) - 1478.1) < 0.01,
      summary.get("dietary_energy_consumed"))
logged = sum(e["kcal"] for d in tool(m, "nutrition_log", **{"from": DAY, "to": DAY})
             for e in d["entries"])
check("nutrition_log is unchanged", abs(logged - 1478.09675) < 0.01, logged)
protein = tool(m, "metric_daily", metric="dietary_protein", **{"from": DAY, "to": DAY})
check("protein: the same rule (its day value came from the phone before)",
      abs(protein["days"].get(DAY, 0) - 81.3) < 0.01, protein)
fiber = tool(m, "metric_samples", metric="dietary_fiber", **{"from": DAY, "to": DAY})
check("a nutrient kept in the row's extras: the same rule",
      [r["value"] for r in fiber] == [8.2], fiber)
check("the app's own key names the metric too",
      tool(m, "metric_daily", metric="dietary_energy", **{"from": DAY, "to": DAY})["days"]
      == tool(m, "metric_daily", metric="dietary_energy_consumed",
              **{"from": DAY, "to": DAY})["days"])
check("nothing was deleted from the mirror",
      m.conn.execute("SELECT COUNT(*) FROM records WHERE type=?", (ENERGY,)).fetchone()[0] == 5)

# The phone (1.7.7) takes the leftovers out of Apple Health and says so.
push(m, "dietary_energy", ENERGY, deleted=["D1", "D2"])
day_values(m, "dietary_energy", {DAY: 1478.09675})
check("after the phone's own clean-up: the same answer, now the phone's",
      abs((kcal_of(m) or 0) - 1478.09675) < 0.01 and not m.diet_leftovers(ENERGY))

# ---- 2. What must not be touched ----
m = mirror()
OLD = "2026-11-20"
push(m, "dietary_energy", ENERGY, [
    sample("H1", "12:00:00", 700.0, day=OLD),            # a day with no diary here
    sample("N1", "12:30:00", 640.0),                     # logged, diary row below
    sample("N2", "13:00:00", 222.0, source="Other App"),
    # Marrow's sample whose row was given another time afterwards.
    sample("N3", "15:00:00", 150.0)])
push(m, "dietary_water", WATER, [sample("W1", "10:00:00", 250.0, unit="mL"),
                                 sample("W2", "16:00:00", 500.0, unit="mL")])
diary(m, [row("a", "12:30:00", 640.0), row("b", "17:45:00", 150.0, name="Snack")])
got = tool(m, "metric_samples", metric="dietary_energy_consumed",
           **{"from": OLD, "to": DAY})
check("a day with no diary, another app's sample and a re-timed row all stay",
      sorted(r["value"] for r in got) == [150.0, 222.0, 640.0, 700.0], got)
check("water is never judged against the diary",
      len(tool(m, "metric_samples", metric="dietary_water", **{"from": DAY, "to": DAY})) == 2)
day_values(m, "dietary_energy", {DAY: 790.0})
check("a day with no leftover reads the phone's own value", kcal_of(m) == 790.0, kcal_of(m))

# A source never seen writing a diary row is not Marrow, whatever it is called.
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("Q1", "09:00:00", 333.0),
                                   sample("Q2", "09:00:00", 444.0)])
diary(m, [row("z", "20:00:00", 100.0)])
check("no sample ever matched a diary row: nothing is judged",
      len(tool(m, "metric_samples", metric="dietary_energy_consumed",
               **{"from": DAY, "to": DAY})) == 2)

# A new sample whose diary push has not arrived yet is hidden only until it does.
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("E1", "08:00:00", 400.0)])
diary(m, [row("e1", "08:00:00", 400.0)])
push(m, "dietary_energy", ENERGY, [sample("E2", "12:00:00", 600.0)])
diary(m, [row("e1", "08:00:00", 400.0), row("e2", "12:00:00", 600.0)])
check("a meal and its diary row arriving in either order end up counted",
      kcal_of(m) == 1000.0, kcal_of(m))

# ---- 3. A removed food's sample that Apple Health kept ----
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("K1", "12:00:00", 500.0),
                                   sample("K2", "12:00:00", 72.0)])
diary(m, [row("wb_3e10ee7ceb6d9ec7-0", "12:00:00", 500.0)])
check("a removed food's leftover sample is not counted", kcal_of(m) == 500.0, kcal_of(m))

# ---- 4. nutrition_log after an AI removes a food ----
m = mirror()
meal = {"day": DAY, "meal": "lunch", "items": [
    {"name": "Rice", "kcal": 300.0}, {"name": "Chicken", "kcal": 250.0},
    {"name": "Sauce", "kcal": 72.0}]}
wid = m.queue_write("meal", meal, "ChatGPT")["id"]
ids = [f"{wid}-{n}" for n in range(3)]
gone = m.queue_write("delete", {"entry_id": ids[2], "day": DAY}, "ChatGPT")["id"]
# The phone was closed: it applies both in one pass and says so at once.
m.inbox_ack([{"id": wid, "ok": True, "entry_ids": ids},
             {"id": gone, "ok": True, "entry_ids": []}])
# Its diary push follows inside the slack after the acknowledgement.
diary(m, [row(ids[0], "12:00:00", 300.0, name="Rice"),
          row(ids[1], "12:00:01", 250.0, name="Chicken")])
names = [e["name"] for d in tool(m, "nutrition_log", **{"from": DAY, "to": DAY})
         for e in d["entries"]]
check("a food removed in the same pass as its meal is not listed",
      names == ["Rice", "Chicken"], names)

m = mirror()
wid = m.queue_write("meal", {"day": DAY, "meal": "snack",
                             "items": [{"name": "Bar", "kcal": 72.0}]}, "ChatGPT")["id"]
gone = m.queue_write("delete", {"entry_id": f"{wid}-0", "day": DAY}, "ChatGPT")["id"]
m.inbox_ack([{"id": wid, "ok": True, "entry_ids": [f"{wid}-0"]},
             {"id": gone, "ok": True, "entry_ids": []}])
diary(m, [])
check("a one-food meal removed in the same pass is not listed",
      tool(m, "nutrition_log", **{"from": DAY, "to": DAY}) == [])

# The removal is applied, the day's diary push has not arrived.
m = mirror()
diary(m, [row("wb_aaaa000011112222-0", "12:00:00", 300.0, name="Rice"),
          row("wb_aaaa000011112222-1", "12:00:01", 72.0, name="Sauce")])
push(m, "dietary_energy", ENERGY, [sample("R1", "12:00:00", 300.0),
                                   sample("R2", "12:00:01", 72.0)])
m.conn.execute("UPDATE wb_state SET v=? WHERE k=?", (time.time() - 3600, "diary_day:" + DAY))
gone = m.queue_write("delete", {"entry_id": "wb_aaaa000011112222-1", "day": DAY}, "ChatGPT")["id"]
check("still listed while the removal waits for the phone",
      len(tool(m, "nutrition_log", **{"from": DAY, "to": DAY})[0]["entries"]) == 2)
m.inbox_ack([{"id": gone, "ok": True, "entry_ids": []}])
names = [e["name"] for d in tool(m, "nutrition_log", **{"from": DAY, "to": DAY})
         for e in d["entries"]]
check("a removed food is gone from nutrition_log before the diary push", names == ["Rice"], names)
check("and from the calories", kcal_of(m) == 300.0, kcal_of(m))
undo = m.undo_write(gone, "ChatGPT")
m.inbox_ack([{"id": undo["id"], "ok": True, "entry_ids": []}])
check("an undone removal lists the food again",
      len(tool(m, "nutrition_log", **{"from": DAY, "to": DAY})[0]["entries"]) == 2)

# ---- 5. verified_days and the app's keys ----
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("V1", "12:00:00", 500.0)])
push(m, "dietary_protein", PROTEIN, [sample("V2", "12:00:00", 30.0, unit="g")])
for key in ("dietary_energy", "dietary_protein"):
    day_values(m, key, {DAY: 505.0, "2026-12-06": 480.0})
quality = {x["key"]: x for x in tool(m, "data_quality")["metrics"]}
check("data_quality: calories have verified days, as protein does",
      quality["dietary_energy_consumed"]["verified_days"] == 2
      and quality["dietary_protein"]["verified_days"] == 2,
      {k: v["verified_days"] for k, v in quality.items()})
check("calories read the phone's day value", kcal_of(m) == 505.0, kcal_of(m))
swift = ROOT / "ios" / "HealthBridge" / "Health" / "HealthTypes.swift"
if swift.exists():
    missing = []
    for ident, key in re.findall(r'\bq\(\.(\w+),\s*"(\w+)"', swift.read_text()):
        apple = "HKQuantityTypeIdentifier" + ident[0].upper() + ident[1:]
        if key not in ms.app_keys(apple):
            missing.append(key)
    check("every quantity key of the app finds its Apple type", not missing, missing)

# ---- 6. A deleted sample changes its day ----
m = mirror()
push(m, "dietary_water", WATER, [sample("W0", "10:00:00", 400.0, unit="mL", day="2026-12-06"),
                                 sample("W1", "10:00:00", 250.0, unit="mL"),
                                 sample("W2", "16:00:00", 500.0, unit="mL")])
day_values(m, "dietary_water", {DAY: 750.0, "2026-12-06": 400.0})
push(m, "dietary_water", WATER, deleted=["W2"])
water = tool(m, "metric_daily", metric="dietary_water", **{"from": DAY, "to": DAY})["days"]
check("a deleted pour leaves the day's water", water.get(DAY) == 250.0, water)
push(m, "dietary_water", WATER, deleted=["W1"])
water = tool(m, "metric_daily", metric="dietary_water", **{"from": DAY, "to": DAY})["days"]
check("the last sample of a day deleted: the day has no value", DAY not in water, water)
day_values(m, "dietary_water", {DAY: 300.0})
water = tool(m, "metric_daily", metric="dietary_water", **{"from": DAY, "to": DAY})["days"]
check("the phone's next value for the day is taken as always", water.get(DAY) == 300.0, water)
m = mirror()
push(m, "step_count", "HKQuantityTypeIdentifierStepCount",
     [sample("S1", "09:00:00", 4000, unit="count", source="iPhone"),
      sample("S2", "09:00:00", 4100, unit="count", source="Watch")])
day_values(m, "step_count", {DAY: 4300.0})
push(m, "step_count", "HKQuantityTypeIdentifierStepCount",
     [sample("S3", "09:30:00", 100, unit="count", source="Watch")], deleted=["unknown-uuid"])
steps = tool(m, "metric_daily", metric="step_count", **{"from": DAY, "to": DAY})["days"]
check("a deletion the mirror never held changes nothing", steps.get(DAY) == 4300.0, steps)
r = push(m, "step_count", "HKQuantityTypeIdentifierStepCount", deleted=["S1", "S3"])
check("deletions are counted in the reply", r["deleted"] == 2, r)

# ---- 6b. One push that deletes an id and writes it again ----
# Health Connect keeps a record's id through an edit. Android 1.7.4 sends
# the edited meal as a delete and a rewrite of the same id in one push,
# and the lists carry no order, so the rewrite is what stays.
def held(m, uuid, table="records"):
    col = "num" if table == "records" else "duration"
    got = m.conn.execute(f"SELECT {col}, day FROM {table} WHERE uuid=?", (uuid,)).fetchone()
    return tuple(got) if got else None


m = mirror()
HC = "5f0c1d2e-meal:dietary_energy"
push(m, "dietary_energy", ENERGY, [sample(HC, "19:00:00", 500.0, source="Lose It"),
                                   sample("HC-other", "08:00:00", 300.0, source="Lose It")])
day_values(m, "dietary_energy", {DAY: 800.0})
r = push(m, "dietary_energy", ENERGY, [sample(HC, "19:00:00", 650.0, source="Lose It")],
         deleted=[HC])
check("an id deleted and written again in one push stays, with the new value",
      held(m, HC) == (650.0, DAY), held(m, HC))
check("the reply counts it as stored, not as deleted",
      r["added"] == 1 and r["deleted"] == 0, r)
check("its day reads the new value, not the phone's older total",
      kcal_of(m) == 950.0, kcal_of(m))
check("the other sample of the day is untouched", held(m, "HC-other") == (300.0, DAY))
day_values(m, "dietary_energy", {DAY: 950.0})
check("the phone's next value for the day is taken as always", kcal_of(m) == 950.0, kcal_of(m))

# The edit moved the meal to the day before: both days change.
r = push(m, "dietary_energy", ENERGY,
         [sample(HC, "19:00:00", 650.0, source="Lose It", day="2026-12-06")], deleted=[HC])
check("written again on another day: it is there, and gone from the first day",
      held(m, HC) == (650.0, "2026-12-06") and kcal_of(m) == 300.0,
      (held(m, HC), kcal_of(m)))

# What a delete still does.
r = push(m, "dietary_energy", ENERGY, deleted=[HC])
check("a delete on its own, of an id an earlier push stored, deletes",
      held(m, HC) is None and r["deleted"] == 1, r)
r = push(m, "dietary_energy", ENERGY, [sample("HC-new", "12:00:00", 200.0)],
         deleted=["HC-other"])
check("a push that stores one id and deletes another does both",
      held(m, "HC-new") == (200.0, DAY) and held(m, "HC-other") is None
      and r["added"] == 1 and r["deleted"] == 1, r)
r = push(m, "dietary_energy", ENERGY, [sample("HC-first", "13:00:00", 120.0)],
         deleted=["HC-first"])
check("an id first seen in a push that names it in both lists is stored",
      held(m, "HC-first") == (120.0, DAY) and r["deleted"] == 0, r)
bad = dict(sample("HC-new", "12:00:00", 999.0), start="")
r = push(m, "dietary_energy", ENERGY, [bad], deleted=["HC-new"])
check("a rewrite the mirror cannot read does not stop the delete",
      held(m, "HC-new") is None and r["deleted"] == 1 and r["ignored"] == 1, r)
r = push(m, "dietary_energy", ENERGY, [sample("HC-first", "13:00:00", 130.0)])
r = push(m, "dietary_energy", ENERGY, deleted=["HC-first"])
check("a rewrite in one push and a delete in the next: deleted",
      held(m, "HC-first") is None and r["deleted"] == 1, r)

RUN = {"uuid": "hc-run-1", "start": iso("07:00:00"), "end": iso("07:30:00"),
       "value": 1800, "unit": "s", "source": "Fitbit", "device": "", "stage": "Running"}
push(m, "workout", "HKWorkoutTypeIdentifier", [RUN])
r = push(m, "workout", "HKWorkoutTypeIdentifier", [dict(RUN, value=2400)],
         deleted=["hc-run-1"])
check("a workout deleted and written again in one push stays, with the new length",
      held(m, "hc-run-1", "workouts") == (2400.0, DAY) and r["deleted"] == 0,
      held(m, "hc-run-1", "workouts"))
r = push(m, "workout", "HKWorkoutTypeIdentifier", deleted=["hc-run-1"])
check("and a delete on its own takes the workout away",
      held(m, "hc-run-1", "workouts") is None and r["deleted"] == 1, r)

# The plain server (server/healthbridge_server.py) follows the same rule.
plain_dir = ROOT / "server"
if (plain_dir / "healthbridge_server.py").exists():
    sys.path.insert(0, str(plain_dir))
    import healthbridge_server as hb  # noqa: E402
    plain = hb.Server(Path(tempfile.mkdtemp()) / "server.sqlite", "t")

    def plain_push(added=(), deleted=()):
        return plain.ingest({"schema": 1, "stream": "dietary_energy", "hk_type": ENERGY,
                             "tz_offset_seconds": TZ, "native_scale": 1,
                             "added": list(added), "deleted": list(deleted)})

    def plain_held(uuid):
        got = plain.conn.execute("SELECT num FROM records WHERE uuid=?", (uuid,)).fetchone()
        return got[0] if got else None

    plain_push([sample(HC, "19:00:00", 500.0)])
    plain_push([sample(HC, "19:00:00", 650.0)], deleted=[HC])
    check("plain server: deleted and written again in one push stays", plain_held(HC) == 650.0,
          plain_held(HC))
    plain_push(deleted=[HC])
    check("plain server: a delete on its own deletes", plain_held(HC) is None)

# ---- 7. Only what the diary shows to be replaced or removed is left out ----
def arrived(m, uuid, ago):
    """When a sample first reached the mirror, as seconds before now."""
    m.conn.execute("UPDATE records SET seen=? WHERE uuid=?", (time.time() - ago, uuid))
    m.conn.commit()


def pushed(m, ago, day=DAY):
    """When the day's diary last reached the mirror."""
    m.conn.execute("UPDATE wb_state SET v=? WHERE k=?",
                   (time.time() - ago, "diary_day:" + day))
    m.conn.commit()


# A dinner edited twice on a locked iPhone, read before it is unlocked: the
# diary pushes get out, the new copies cannot be read from Apple Health yet.
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("B1", "08:10:00", 410.0),
                                   sample("D1", "19:30:00", 523.0)])
for uuid in ("B1", "D1"):
    arrived(m, uuid, 7200)
breakfast = row("m-breakfast", "08:10:00", 410.0, name="Oats")
diary(m, [breakfast, row("wb_df3e8aca35903348-0", "19:30:00", 915.25)])
check("an edited dinner whose new copy is not here yet reads as it was, never as nothing",
      abs((kcal_of(m) or 0) - 933.0) < 0.01, kcal_of(m))
diary(m, [breakfast, row("wb_df3e8aca35903348-0", "19:30:00", 1068.09675)])
check("and after a second edit", abs((kcal_of(m) or 0) - 933.0) < 0.01, kcal_of(m))
# Unlocked: Apple Health hands over both new copies, the old ones are still in it.
push(m, "dietary_energy", ENERGY, [sample("D2", "19:30:00", 915.25),
                                   sample("D3", "19:30:00", 1068.09675)])
got = sorted(r["value"] for r in tool(m, "metric_samples", metric="dietary_energy_consumed",
                                      **{"from": DAY, "to": DAY}))
check("once the new copy arrives the dinner is that copy alone",
      got == [410.0, 1068.09675] and abs((kcal_of(m) or 0) - 1478.09675) < 0.01, got)
# One of two edits' copies arrived: the newest stands in, the older is left out.
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("D1", "19:30:00", 523.0)])
push(m, "dietary_energy", ENERGY, [sample("D2", "19:30:00", 915.25)])
push(m, "dietary_energy", ENERGY, [sample("B1", "08:10:00", 410.0)])
diary(m, [breakfast, row("wb_df3e8aca35903348-0", "19:30:00", 1068.09675)])
check("two old copies and no new one: the dinner reads as the newer of them",
      abs((kcal_of(m) or 0) - 1325.25) < 0.01, kcal_of(m))

# A food logged while the app was in the background: its sample is here,
# the day's diary push is not (it follows at the app's next wake).
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("E1", "08:00:00", 400.0)])
diary(m, [row("e1", "08:00:00", 400.0)])
pushed(m, 600)
push(m, "dietary_energy", ENERGY, [sample("E2", "12:00:00", 600.0)])
check("a new food is counted before its diary row arrives",
      kcal_of(m) == 1000.0, kcal_of(m))
day_values(m, "dietary_energy", {DAY: 1000.0})
check("and the phone's value for the day stands", kcal_of(m) == 1000.0, kcal_of(m))
diary(m, [row("e1", "08:00:00", 400.0), row("e2", "12:00:00", 600.0)])
check("and after it", kcal_of(m) == 1000.0 and not m.diet_leftovers(ENERGY), kcal_of(m))
# The same sample once the day's diary has arrived again without a row for it.
diary(m, [row("e1", "08:00:00", 400.0)])
check("a food the diary listed and no longer lists is left out",
      kcal_of(m) == 400.0, kcal_of(m))

# Samples stored before the mirror noted arrivals read as old.
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("L1", "08:00:00", 400.0),
                                   sample("L2", "12:00:00", 72.0)])
m.conn.execute("UPDATE records SET seen=NULL")
diary(m, [row("l1", "08:00:00", 400.0)])
check("a sample from before arrivals were noted: the diary decides",
      kcal_of(m) == 400.0, kcal_of(m))

# A mirror made by an older server gains the column and keeps its rows.
import sqlite3  # noqa: E402
old_dir = Path(tempfile.mkdtemp()) / "data"
old_dir.mkdir(parents=True)
legacy = sqlite3.connect(old_dir / "mirror.sqlite")
legacy.execute("CREATE TABLE records (uuid TEXT UNIQUE, type TEXT NOT NULL, "
               "source_name TEXT, source_version TEXT, device TEXT, unit TEXT, "
               "creation_date TEXT, start_date TEXT, end_date TEXT, value TEXT, "
               "num REAL, day TEXT)")
legacy.execute("INSERT INTO records(uuid,type,source_name,start_date,end_date,value,num,day) "
               "VALUES('OLD1',?,'Marrow','2026-12-07 08:00:00 +0100',"
               "'2026-12-07 08:00:00 +0100','400.0',400.0,?)", (ENERGY, DAY))
legacy.commit()
legacy.close()
m = ms.Mirror(old_dir)
m.local_now = lambda: ms.datetime(2026, 12, 7, 22, 0)
push(m, "dietary_energy", ENERGY, [sample("NEW1", "12:00:00", 600.0)])
check("an older mirror opens, keeps its rows and takes new ones",
      kcal_of(m) == 1000.0, kcal_of(m))

# ---- 8. A day value the phone never worked out again (up to 1.7.6) ----
# A food deleted on the phone as the day's last change: its sample went,
# the phone's day value kept it. Calories read that value once the app's
# key found its type, so the day would have gone from right to wrong.
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("A1", "08:00:00", 410.0)])
diary(m, [row("a1", "08:00:00", 410.0)])
day_values(m, "dietary_energy", {DAY: 1210.0})
check("a day the diary accounts for sample by sample reads as its samples",
      kcal_of(m) == 410.0, kcal_of(m))
# The phone's value stands wherever the mirror cannot account for the day.
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("A1", "08:00:00", 410.0)])
diary(m, [row("a1", "08:00:00", 410.0), row("a2", "13:00:00", 300.0)])
day_values(m, "dietary_energy", {DAY: 710.0})
check("a row whose sample the mirror does not hold: the phone's value stands",
      kcal_of(m) == 710.0, kcal_of(m))
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("A1", "08:00:00", 410.0),
                                   sample("A2", "13:00:00", 300.0, source="Other App")])
diary(m, [row("a1", "08:00:00", 410.0)])
day_values(m, "dietary_energy", {DAY: 710.0})
check("another app's food that day: the phone's value stands",
      kcal_of(m) == 710.0, kcal_of(m))
m = mirror()
push(m, "dietary_energy", ENERGY, [sample("A1", "08:00:00", 410.0, day="2026-12-06")])
day_values(m, "dietary_energy", {"2026-12-06": 999.0})
diary(m, [row("z", "08:00:00", 50.0)])
check("a day with no diary: the phone's value stands",
      kcal_of(m, "2026-12-06") == 999.0, kcal_of(m, "2026-12-06"))

# ---- 9. A percent metric's days are all percent, from samples or from the phone ----
OXYGEN = "HKQuantityTypeIdentifierOxygenSaturation"
FAT = "HKQuantityTypeIdentifierBodyFatPercentage"
m = mirror()
push(m, "blood_oxygen", OXYGEN, [
    sample("O1", "03:00:00", 96.0, unit="%", source="Watch", day="2026-12-06"),
    sample("O2", "03:00:00", 97.0, unit="%", source="Watch"),
    sample("O3", "04:00:00", 98.0, unit="%", source="Watch")])
day_values(m, "blood_oxygen", {DAY: 97.5})
check("blood oxygen is stored as Apple's fraction",
      m.conn.execute("SELECT num FROM records WHERE uuid='O1'").fetchone()[0] == 0.96)
oxygen = tool(m, "metric_daily", metric="blood_oxygen", **{"from": "2026-12-06", "to": DAY})
check("a day from samples and a day from the phone are both percent",
      oxygen["days"] == {"2026-12-06": 96.0, DAY: 97.5}, oxygen)
got = [r["value"] for r in tool(m, "metric_samples", metric="blood_oxygen",
                                **{"from": "2026-12-06", "to": DAY})]
check("its samples read as percent too, as the phone's own MCP server gives them",
      got == [98.0, 97.0, 96.0], got)
check("and what is stored did not change",
      m.conn.execute("SELECT num FROM records WHERE uuid='O2'").fetchone()[0] == 0.97)
push(m, "step_count", "HKQuantityTypeIdentifierStepCount",
     [sample("ST1", "09:00:00", 1200, unit="count", source="iPhone")])
got = [r["value"] for r in tool(m, "metric_samples", metric="step_count",
                                **{"from": DAY, "to": DAY})]
check("a metric that is no percent reads as before", got == [1200.0], got)
m.ingest({"schema": 1, "stream": "body_fat_percentage", "hk_type": FAT,
          "tz_offset_seconds": TZ, "native_scale": 0.01, "deleted": [],
          "added": [sample("F1", "07:00:00", 22.4, unit="%", day="2026-12-06"),
                    sample("F2", "07:00:00", 22.1, unit="%")]})
day_values(m, "body_fat_percentage", {DAY: 22.1})
fat = tool(m, "metric_daily", metric="body_fat_percentage", **{"from": "2026-12-06", "to": DAY})
check("body fat: the same", fat["days"] == {"2026-12-06": 22.4, DAY: 22.1}, fat)
base = tool(m, "baselines", metrics=["blood_oxygen"], day=DAY)
check("a baseline over both kinds of day is on one scale",
      base["metrics"] and 90 < base["metrics"][0]["mean_7"] < 100, base)
if swift.exists():
    block = re.search(r"percentKeys: Set<String> = \[(.*?)\]", swift.read_text(), re.S)
    keys = re.findall(r'"(\w+)"', block.group(1)) if block else []
    table = {key: "HKQuantityTypeIdentifier" + ident[0].upper() + ident[1:]
             for ident, key in re.findall(r'\bq\(\.(\w+),\s*"(\w+)"', swift.read_text())}
    check("every percent key of the app is known here",
          bool(keys) and {table.get(k) for k in keys} == set(ms.PERCENT_TYPES),
          sorted({table.get(k) for k in keys} ^ set(ms.PERCENT_TYPES)))

# ---- 10. A removed food is in no total while its diary push is on the way ----
m = mirror()
diary(m, [row("wb_aaaa000011112222-0", "12:00:00", 300.0, name="Rice"),
          row("wb_aaaa000011112222-1", "12:00:01", 72.0, name="Sauce")])
m.conn.execute("UPDATE wb_state SET v=? WHERE k=?", (time.time() - 3600, "diary_day:" + DAY))
gone = m.queue_write("delete", {"entry_id": "wb_aaaa000011112222-1", "day": DAY}, "ChatGPT")["id"]
m.inbox_ack([{"id": gone, "ok": True, "entry_ids": []}])
brief = tool(m, "daily_brief", day=DAY)
check("daily_brief's food total leaves the removed food out",
      brief["food"]["kcal"] == 300.0 and brief["food"]["entries"] == 1, brief["food"])
changed = tool(m, "what_changed", day=DAY)
check("what_changed's too", "372" not in str(changed), changed)

print()
if fails:
    print(f"{len(fails)} FAILED: " + "; ".join(fails))
    sys.exit(1)
print("mirror edits: all checks passed")
