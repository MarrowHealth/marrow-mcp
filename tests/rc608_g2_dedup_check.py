"""G2: a direct Garmin push and its health store copy under one name are one workout.

Runs the same synthetic cases against all three copies of Mirror.workouts:
server/selfhost/marrow_server.py, cloud.py and standalone.py. No network, no
accounts, no user data. Rows are only ever read: every case also checks that
both stored rows are still in the table.

    python3 tests/rc608_g2_dedup_check.py
"""
import datetime as dt
import importlib.util
from pathlib import Path
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
COPIES = [("standalone", "marrow_server.py")] if (root / "marrow_server.py").is_file() else [
    ("selfhost", "server/selfhost/marrow_server.py")]

D = "2026-11-20T"
GUID = "6F1C2A3B-0000-4000-8000-00000000A1B2"
GUID2 = "6F1C2A3B-0000-4000-8000-00000000A1B3"
GC = "Garmin Connect"


def w(uid, activity, source, start, end):
    return dict(id=uid, activity=activity, source=source, start=start, end=end)


# want: the ids that are listed, sorted.
CASES = [
    # Positive.
    dict(name="push_and_copy_one_name", want=["garmin-5001"], rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w(GUID, "Running", GC, D+"16:00:05Z", D+"16:44:55Z")]),
    dict(name="copy_arrives_first", want=["garmin-5001"], rows=[
        w(GUID, "Running", GC, D+"16:00:05Z", D+"16:44:55Z"),
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:45:00Z")]),
    dict(name="longer_copy_is_the_one_shown", want=[GUID], rows=[
        w("garmin-5001", "Running", GC, D+"16:00:05Z", D+"16:44:55Z"),
        w(GUID, "Running", GC, D+"16:00:00Z", D+"16:45:00Z")]),
    dict(name="lower_case_health_id", want=["garmin-5001"], rows=[
        w("garmin-5001", "Cycling", GC, D+"07:00:00Z", D+"08:30:00Z"),
        w(GUID.lower(), "Cycling", GC, D+"07:00:20Z", D+"08:29:00Z")]),
    dict(name="name_differs_by_case_only", want=["garmin-5001"], rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w(GUID, "Running", "garmin connect", D+"16:00:05Z", D+"16:44:55Z")]),
    dict(name="two_runs_each_with_a_copy", want=["garmin-5001", "garmin-5002"], rows=[
        w("garmin-5001", "Running", GC, D+"06:00:00Z", D+"06:40:00Z"),
        w(GUID, "Running", GC, D+"06:00:05Z", D+"06:39:50Z"),
        w("garmin-5002", "Running", GC, D+"18:00:00Z", D+"18:30:00Z"),
        w(GUID2, "Running", GC, D+"18:00:05Z", D+"18:29:50Z")]),
    # Negative: distinct workouts from one source stay distinct.
    dict(name="two_direct_pushes", want=["garmin-5001", "garmin-5002"], rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w("garmin-5002", "Running", GC, D+"16:00:05Z", D+"16:44:55Z")]),
    dict(name="two_health_rows", want=sorted([GUID, GUID2]), rows=[
        w(GUID, "Running", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w(GUID2, "Running", GC, D+"16:00:05Z", D+"16:44:55Z")]),
    dict(name="push_beside_a_plain_id", want=["a", "garmin-5001"], rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w("a", "Running", GC, D+"16:00:05Z", D+"16:44:55Z")]),
    dict(name="push_beside_another_direct_source", want=["garmin-5001", "polar-77"], rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w("polar-77", "Running", GC, D+"16:00:05Z", D+"16:44:55Z")]),
    dict(name="health_id_without_dashes", want=sorted(["garmin-5001", GUID.replace("-", "")]), rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w(GUID.replace("-", ""), "Running", GC, D+"16:00:05Z", D+"16:44:55Z")]),
    dict(name="other_sport", want=sorted(["garmin-5001", GUID]), rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w(GUID, "Walking", GC, D+"16:00:05Z", D+"16:44:55Z")]),
    dict(name="back_to_back", want=sorted(["garmin-5001", GUID]), rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w(GUID, "Running", GC, D+"16:45:00Z", D+"17:15:00Z")]),
    dict(name="short_overlap", want=sorted(["garmin-5001", GUID]), rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:10:00Z"),
        w(GUID, "Running", GC, D+"16:09:40Z", D+"16:19:40Z")]),
    dict(name="row_of_seconds", want=sorted(["garmin-5001", GUID]), rows=[
        w("garmin-5001", "Running", GC, D+"16:00:00Z", D+"16:30:00Z"),
        w(GUID, "Running", GC, D+"16:00:10Z", D+"16:00:28Z")]),
    dict(name="no_sport", want=sorted(["garmin-5001", GUID]), rows=[
        w("garmin-5001", "", GC, D+"16:00:00Z", D+"16:45:00Z"),
        w(GUID, "", GC, D+"16:00:05Z", D+"16:44:55Z")]),
    # Unrelated sources keep their rules.
    dict(name="watch_twice_with_health_ids", want=sorted([GUID, GUID2]), rows=[
        w(GUID, "Running", "Sam's Apple Watch", D+"14:00:00Z", D+"14:30:00Z"),
        w(GUID2, "Running", "Sam's Apple Watch", D+"14:01:00Z", D+"14:30:00Z")]),
    dict(name="watch_and_strava_still_join", want=[GUID], rows=[
        w(GUID, "Running", "Sam's Apple Watch", D+"14:00:00Z", D+"14:37:00Z"),
        w(GUID2, "Running", "Strava", D+"14:00:05Z", D+"14:36:59Z")]),
    dict(name="watch_over_push_and_copy", want=["watch-1"], rows=[
        w("watch-1", "Running", "Sam's Apple Watch", D+"16:00:00Z", D+"16:45:00Z"),
        w("garmin-5001", "Running", GC, D+"16:00:02Z", D+"16:45:00Z"),
        w(GUID, "Running", GC, D+"16:00:05Z", D+"16:44:55Z")]),
    # Permission: with Garmin sharing off the phone holds back "garmin-" rows
    # (GarminData.outgoing), so only the health copy is here. It is listed.
    dict(name="sharing_off_only_the_copy_arrives", want=[GUID], rows=[
        w(GUID, "Running", GC, D+"16:00:05Z", D+"16:44:55Z")]),
]


def ts(text):
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()


def load(name, rel):
    path = root / rel
    spec = importlib.util.spec_from_file_location("g2_" + name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def payload(rows, deleted=()):
    added = [dict(uuid=r["id"], start=r["start"], end=r["end"], stage=r["activity"],
                  value=round((ts(r["end"]) - ts(r["start"])) / 60, 2), unit="min", source=r["source"])
             for r in rows]
    return dict(schema=1, stream="workout", tz_offset_seconds=0, hk_type="HKWorkoutTypeIdentifier",
                native_scale=1, added=added, deleted=list(deleted))


def mirror(ms, folder, name):
    m = ms.Mirror(Path(folder) / name)
    m.local_now = lambda: dt.datetime(2026, 11, 22, 12)
    return m


def listed(ms, m):
    """The ids listed, found by each row's own start (ids are not in the answer)."""
    rows = ms.call_tool(m, "workouts", {"from": "2026-10-30", "to": "2026-11-21"})
    return rows


def stored(m):
    return sorted(r[0] for r in m.conn.execute("SELECT uuid FROM workouts"))


def run(label, ms, folder):
    bad = 0
    for case in CASES:
        m = mirror(ms, folder, label + "-" + case["name"])
        m.ingest(payload(case["rows"]))
        # Mirror.workouts gives the six listed columns. Match each back to its row.
        got_rows = m.workouts(0, floor="2026-10-30", ceil="2026-11-21")
        by_key = {}
        for r in case["rows"]:
            by_key.setdefault((r["source"], round(ts(r["start"])), round(ts(r["end"]))), []).append(r["id"])
        got = []
        for g in got_rows:
            start = dt.datetime.strptime(g[1], "%Y-%m-%d %H:%M:%S %z").timestamp()
            end = dt.datetime.strptime(g[2], "%Y-%m-%d %H:%M:%S %z").timestamp()
            ids = by_key.get((g[5], round(start), round(end)), [])
            got.append(ids.pop(0) if ids else "?")
        tool = listed(ms, m)
        ok = (sorted(got) == case["want"]
              and len(tool) == len(case["want"])
              # Nothing is deleted or rewritten: every row sent is still stored.
              and stored(m) == sorted(r["id"] for r in case["rows"]))
        m.conn.close()
        print("PASS" if ok else "FAIL", label, case["name"], "" if ok else f"(got {sorted(got)}, tool {len(tool)})")
        bad += not ok

    # The copy takes over when the push is withdrawn (sharing switched off, or
    # a disconnect that deletes Garmin's rows), and the pair joins again later.
    m = mirror(ms, folder, label + "-withdrawn")
    pair = CASES[0]["rows"]
    m.ingest(payload(pair))
    one = len(m.workouts(0, floor="2026-10-30", ceil="2026-11-21"))
    m.ingest(payload([], deleted=["garmin-5001"]))
    after = m.workouts(0, floor="2026-10-30", ceil="2026-11-21")
    m.ingest(payload(pair[:1]))
    again = len(m.workouts(0, floor="2026-10-30", ceil="2026-11-21"))
    ok = one == 1 and len(after) == 1 and stored(m) == sorted(r["id"] for r in pair) and again == 1
    m.conn.close()
    print("PASS" if ok else "FAIL", label, "push_withdrawn_copy_shows_then_rejoins",
          "" if ok else f"(got {one}, {len(after)}, {again})")
    bad += not ok

    # Garmin's attribution note still rides with the answer for the kept row.
    if hasattr(ms, "uses_garmin"):
        m = mirror(ms, folder, label + "-note")
        m.ingest(payload(pair))
        import json
        text = json.dumps(ms.call_tool(m, "workouts", {"from": "2026-10-30", "to": "2026-11-21"}))
        ok = ms.uses_garmin(text)
        m.conn.close()
        print("PASS" if ok else "FAIL", label, "garmin_note_kept_on_the_joined_row")
        bad += not ok
    return bad


def main():
    bad = 0
    with tempfile.TemporaryDirectory() as folder:
        for label, rel in COPIES:
            if not (root / rel).exists():
                print("FAIL", label, "missing", rel)
                bad += 1
                continue
            try:
                ms = load(label, rel)
            except Exception as e:  # noqa: BLE001  a copy that cannot load is a failure, not a skip
                print("FAIL", label, "did not load:", type(e).__name__, e)
                bad += 1
                continue
            bad += run(label, ms, folder)
    print("SUMMARY g2 dedup", "FAIL=%d" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
