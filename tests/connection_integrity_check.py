"""Production mirror, entirely synthetic. No pairing, credentials or external servers."""
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "server/selfhost" if (root / "server/selfhost").exists() else root))
import marrow_server as ms


def catalog(m, read, day):
    expected = json.loads(Path(__file__).with_name("connection_metrics.json").read_text())
    assert len({row[0] for row in expected["quantities"]}) >= 122
    for key, name, kind, units, scale in expected["quantities"]:
        added = [dict(uuid=key+str(i), start=day+t, end=day+t, unit=units, source="Test", value=i)
                 for i, t in [(10, "T09:00:00Z"), (20, "T10:00:00Z")]]
        wire = "HKQuantityTypeIdentifier" + name
        m.ingest(dict(schema=1, stream=key, tz_offset_seconds=0, native_scale=scale,
                      hk_type=wire, added=added, deleted=[]))
        want = 30 if kind == "cumulative" else 15
        for alias in {key, ms.short_key(wire)}:
            assert read("metric_daily", metric=alias)["days"][day] == want, key
        assert [r["value"] for r in read("metric_samples", metric=key)] == [20, 10], key
        if name in {"DistanceRowing", "DistanceSkatingSports", "DistancePaddleSports",
                    "DistanceCrossCountrySkiing", "NikeFuel"}:
            def write(rows, deleted):
                m.ingest(dict(schema=1, stream=key, tz_offset_seconds=0, native_scale=scale,
                              hk_type=wire, added=rows, deleted=deleted))
            def total():
                return read("metric_daily", metric=key)["days"].get(day)
            # Replay, an edit with the same ID, deletion, empty day and recovery.
            write(added, [])
            assert total() == 30, key
            write([dict(added[0], value=9)], [])
            assert total() == 29, key
            write([], [added[1]["uuid"]])
            assert total() == 9, key
            write([], [added[0]["uuid"]])
            assert not m.daily(wire, 7), key
            if name.startswith("Distance"):
                primary = dict(added[0], end=day+"T09:10:00Z")
                other = dict(primary, uuid=key+"B", source="Watch", value=6)
                write([primary, other], [])
                assert total() == 10, key
                write([dict(other, start=day+"T10:00:00Z", end=day+"T10:10:00Z")], [])
                assert total() == 16, key
            else:
                write(added, [])
        m.ingest(dict(schema=1, stream="daily_series", type=key, unit=units, days={day: 27.5}))
        assert read("metric_daily", metric=key)["days"][day] == 27.5
    for key, units in expected["direct"].items():
        m.ingest(dict(schema=1, stream="daily_series", type=key, unit=units, days={day: 25.5}))
        assert read("metric_daily", metric=key)["days"][day] == 25.5, key
    listed = {item["key"]: item["unit"] for item in ms.call_tool(m, "list_metrics", {})}
    assert all(listed.get(k) == u for k, u in expected["direct"].items())


def time_zone_replay(folder):
    """Authoritative offsets survive legacy replays, never a real time edit."""
    target = Path(folder) / "zone-replay"
    def event(m, item, workout, offset=-18000):
        m.ingest(dict(schema=1, stream="workout" if workout else "heart_rate",
                      hk_type="HKWorkoutTypeIdentifier" if workout else "HKQuantityTypeIdentifierHeartRate",
                      added=[item], deleted=[], native_scale=1, tz_offset_seconds=offset))
    for workout, table in ((True, "workouts"), (False, "records")):
        m = ms.Mirror(target)
        entry = dict(uuid="boundary", stage="Walking", value=23, unit="min" if workout else "bpm",
                     source="Synthetic", start="2026-07-03T04:30:00Z", end="2026-07-03T05:01:00Z")
        richer = dict(entry, tz_offset_seconds=-14400, end_tz_offset_seconds=-10800)
        def times():
            return m.conn.execute("SELECT day,start_date,end_date FROM " + table +
                                  " WHERE uuid='boundary'").fetchone()
        event(m, entry, workout)
        assert times()[0] == "2026-07-02"
        event(m, richer, workout)
        expected = times()
        assert expected[0] == "2026-07-03" and expected[2].endswith("-0300")
        m.conn.close()
        m = ms.Mirror(target)
        for invalid in (None, -999999, False, "bad"):
            event(m, dict(entry, start="2026-07-03T04:30:00.000+00:00", value=30,
                          tz_offset_seconds=invalid), workout)
            assert times() == expected
        event(m, dict(entry, end="2026-07-03T06:00:00Z"), workout)
        assert times()[1] == expected[1] and times()[2].endswith("-0400")
        event(m, dict(entry, start="2026-07-03T04:30:00.001Z"), workout)
        assert times()[0] == "2026-07-02"
        event(m, richer, workout)
        event(m, dict(richer, tz_offset_seconds=0), workout)
        event(m, entry, workout)
        assert times()[1].endswith("+0000") and times()[2].endswith("-0300")
        # Delete, reuse the UUID without an explicit offset and verify no stale zone.
        m.ingest(dict(schema=1, stream="workout" if workout else "heart_rate",
                      added=[], deleted=["boundary"], tz_offset_seconds=-18000))
        event(m, entry, workout)
        assert times()[0] == "2026-07-02"
        m.conn.close()



def reliability(folder):
    """Independent expected values, using actual readers and throwaway SQLite."""
    m = ms.Mirror(Path(folder) / "returning")
    def read(name, day, **kw):
        return ms.call_tool(m, name, {"from": day, "to": day, **kw})
    def push(key, rows):
        m.ingest(dict(stream=key, tz_offset_seconds=0, added=rows, deleted=[]))
    def sample(uid, a, b, value=0, source="Watch", **kw):
        return dict(uuid=uid, start=a, end=b, source=source, value=value, **kw)

    for day, start, end, east, west, hours in (
        ("2026-03-08", "05:30", "11:30", -5, -4, 6),
        ("2026-11-01", "04:30", "12:30", -4, -5, 8),
        ("2026-11-04", "05:30", "12:30", -5, -5, 7),
    ):
        row = sample(day, day+"T"+start+":00Z", day+"T"+end+":00Z",
                     hours*60, stage="core", tz_offset_seconds=east*3600,
                     end_tz_offset_seconds=west*3600)
        push("sleep", [row, dict(row, uuid=day+"-duplicate")])
        night = read("sleep_log", day)[0]
        assert night["asleep_hours"] == hours and night["stages_min"] == {"core": hours*60}
        assert night["bedtime"].endswith("00:30") and night["wake"].endswith("07:30")
        assert read("health_summary", day)["sleep_hours"][day] == hours

    d = "2026-11-01"
    push("heart_rate", [sample("pulse1", d+"T05:50:00Z", d+"T05:50:00Z", 71, tz_offset_seconds=-14400),
                        sample("pulse2", d+"T06:10:00Z", d+"T06:10:00Z", 86, tz_offset_seconds=-18000)])
    page = read("metric_samples", d, metric="heart_rate", limit=1)
    assert page[0]["value"] == 86
    assert read("metric_samples", d, metric="heart_rate", limit=1, before=page[0]["start"])[0]["value"] == 71
    d = "2026-11-12"
    push("sleep", [sample("s1", d+"T01:00:00Z", d+"T04:00:00Z", 180, stage="core"),
                   sample("s2", d+"T04:00:00Z", d+"T09:00:00Z", 300, source="Ring", stage="rem")])
    assert sum(read("sleep_log", d)[0]["stages_min"].values()) == 480

    x = sample("steps1", d+"T01:00:00Z", d+"T01:01:00Z", 500, unit="count")
    y = sample("steps2", d+"T01:02:00Z", d+"T01:03:00Z", 400, source="Phone", unit="count")
    def steps():
        return read("metric_daily", d, metric="step_count")["days"].get(d)
    push("step_count", [x, y])
    assert steps() == 900
    overlap = dict(x, uuid="duplicate", source="Phone", value=450)
    push("step_count", [overlap])
    assert steps() == 900
    m.ingest(dict(stream="step_count", deleted=["duplicate"], added=[]))
    m.ingest(dict(stream="daily_series", type="step_count", days={d:950}))
    push("step_count", [x, y])
    assert steps() == 950
    push("step_count", [dict(x, value=300)])
    assert steps() == 700
    m.ingest(dict(stream="daily_series", type="step_count", days={d:700}))
    push("step_count", [dict(x, start="2026-11-13T01:00:00Z", end="2026-11-13T01:01:00Z")])
    assert steps() == 400

    def meal(seq, kcal, writer=None):
        payload = dict(stream="diary_day", day=d, seq=seq, entries=(
            [dict(id="fixture", meal="lunch", name="Test", kcal=kcal, created=1234)] if kcal else []))
        if writer:
            payload["diary_sender"] = writer
        m.ingest(payload)
    def total():
        return sum(e["kcal"] for r in read("nutrition_log", d) for e in r["entries"])
    meal(7, 320)
    meal(8, 0)
    meal(7, 320)
    assert total() == 0
    meal(1, 222)
    assert total() == 222
    writer = "a"*36
    meal(10, 190, writer)
    meal(9, 320, writer)
    assert total() == 190
    meal(11, 0, writer)
    m.conn.close()
    m = ms.Mirror(Path(folder) / "returning")
    meal(10, 190, writer)
    assert total() == 0
    meal(1, 320, "b"*36)
    assert total() == 320
    m.conn.close()


def check(folder):
    reliability(folder)
    time_zone_replay(folder)
    m = ms.Mirror(Path(folder) / "fixture")
    m.local_now = lambda: dt.datetime(2026, 7, 5, 12)
    day = "2026-07-03"
    def push(rows, deletes=(), stream="workout", hk="HKWorkoutTypeIdentifier"):
        m.ingest(dict(schema=1, stream=stream, tz_offset_seconds=-18000,
                      hk_type=hk, native_scale=1, added=rows, deleted=list(deletes)))
    def read(tool="workouts", **args):
        return ms.call_tool(m, tool, dict({"from": day, "to": day}, **args))
    w = dict(uuid="watch", start=day+"T04:30:00Z", end=day+"T05:00:00Z",
             stage="Running", value=30, source="Watch", unit="min", tz_offset_seconds=-14400)
    replica = dict(w, uuid="copy", source="Strava")
    for rows in ([replica, w], [w, replica]):
        push(rows)
        assert len(read()) == 1 and read()[0]["source"] == "Watch"
    push([], ["watch"])
    assert read()[0]["source"] == "Strava"
    push([dict(replica, stage="Walking", source="Revised", value=28, end=day+"T04:58:00Z"), w])
    assert sorted((r["activity"], r["duration"], r["source"]) for r in read()) == [
        ("HKWorkoutActivityTypeRunning", 30, "Watch"), ("HKWorkoutActivityTypeWalking", 28, "Other app")]
    # The original source still identifies the revised replica to the mirror.
    # Free-form source names must no longer go to an AI tool.
    assert m.conn.execute("SELECT source_name FROM workouts WHERE uuid=?", ("copy",)).fetchone()[0] == "Revised"
    assert "Revised" not in str(read())
    push([dict(replica, end=day+"T04:36:00Z", value=6)])
    assert len(read()) == 2
    push([dict(w, uuid="legacy", start=day+"T07:00:00Z", end=day+"T07:10:00Z",
               tz_offset_seconds=999999, end_tz_offset_seconds=-14400)])
    assert read()[0]["start"].endswith("-0500") and read()[0]["end"].endswith("-0400")
    k = "six_minute_walk_test_distance"
    push([dict(w, uuid=str(i), unit="m", value=i) for i in [10, 20]], stream=k,
         hk="HKQuantityTypeIdentifierSixMinuteWalkTestDistance")
    assert read("metric_daily", metric=k)["days"][day] == 15
    push([dict(w, uuid="hr"+str(i), unit="bpm", value=i) for i in range(70, 74)],
         stream="heart_rate", hk="HKQuantityTypeIdentifierHeartRate")
    values, before = [], None
    for _ in range(5):
        page = read("metric_samples", metric="heart_rate", limit=1, before=before)
        if not page:
            break
        values.append(page[0]["value"])
        before = page[0].get("cursor", page[0]["start"])
    assert sorted(values) == [70, 71, 72, 73]
    first = read("metric_samples", metric="heart_rate", limit=2)
    assert "cursor" not in first[0] and "cursor" in first[1]
    assert read("metric_samples", metric="heart_rate", before=first[-1]["start"]) == []
    try:
        read("metric_samples", metric="heart_rate", before=first[-1]["start"]+"|bad")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid cursor accepted")
    for key in ("coros_steps", "fatsecret_kcal", "tanita_weight", "ridewithgps_distance"):
        assert ms.is_source_key(key) and ms.source_brand(key)
    m.conn.close()
    m = ms.Mirror(Path(folder) / "catalog")
    m.local_now = lambda: dt.datetime(2026, 7, 5, 12)
    catalog(m, read, day)
    m.conn.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        check(folder)
    print("PASS connection integrity")
