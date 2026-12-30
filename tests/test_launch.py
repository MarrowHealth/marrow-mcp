"""Launch acceptance check for the marrow-mcp 0.4.8 candidate.

Synthetic data only. No sockets, no requests, no real health records.
Run from the tests directory:

    python3 -m unittest test_launch -v

Three things an end user asks an AI about:
  1. overlapping workouts (the same session seen by two apps)
  2. sparse sleep data (few nights, a nap, gaps)
  3. logging on a read-only connection
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import marrow_server as ms  # noqa: E402

# The phone's clock for every test: noon on 2026-12-20, one hour east of UTC.
PHONE_NOW = datetime(2026, 12, 20, 12, 0)
OFFSET = 3600


class LaunchCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="marrow-launch-")
        self.mirror = ms.Mirror(Path(self.tmp) / "data")
        clock = mock.patch.object(ms.Mirror, "local_now", return_value=PHONE_NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def tearDown(self):
        self.mirror.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, name, args=None):
        return ms.call_tool(self.mirror, name, args or {}, client="Synthetic AI")

    def push(self, stream, added, deleted=()):
        return self.mirror.ingest({"stream": stream, "tz_offset_seconds": OFFSET,
                                   "added": list(added), "deleted": list(deleted)})


def workout(uid, activity, start, end, source, minutes):
    return {"uuid": uid, "stage": activity, "start": start, "end": end,
            "source": source, "value": minutes, "unit": "min"}


def asleep(uid, stage, start, end, source="Apple Watch"):
    return {"uuid": uid, "stage": stage, "start": start, "end": end,
            "source": source}


class OverlappingWorkouts(LaunchCase):
    """A run recorded by the watch and copied in by a second app is one run."""

    MORNING = [
        workout("w-watch-run", "Running", "2026-12-18T06:00:00Z",
                "2026-12-18T06:45:00Z", "Apple Watch", 45),
        workout("w-strava-run", "Running", "2026-12-18T06:01:00Z",
                "2026-12-18T06:44:00Z", "Strava", 43),
        workout("w-watch-yoga", "Yoga", "2026-12-18T06:30:00Z",
                "2026-12-18T07:00:00Z", "Apple Watch", 30),
        workout("w-strava-late", "Running", "2026-12-18T06:40:00Z",
                "2026-12-18T07:15:00Z", "Strava", 35),
    ]
    EVENING = [
        workout("w-ride-a", "Cycling", "2026-12-19T17:00:00Z",
                "2026-12-19T18:00:00Z", "Apple Watch", 60),
        workout("w-ride-b", "Cycling", "2026-12-19T17:10:00Z",
                "2026-12-19T17:50:00Z", "Apple Watch", 40),
    ]

    def setUp(self):
        super().setUp()
        self.push("workout", self.MORNING + self.EVENING)

    def day(self, day):
        return self.call("workouts", {"from": day, "to": day})

    def test_same_run_from_two_apps_is_listed_once(self):
        rows = self.day("2026-12-18")
        seen = sorted((r["activity"], r["start"][:16], r["source"]) for r in rows)
        self.assertEqual(seen, [
            ("HKWorkoutActivityTypeRunning", "2026-12-18 07:00", "Apple Watch"),
            ("HKWorkoutActivityTypeRunning", "2026-12-18 07:40", "Strava"),
            ("HKWorkoutActivityTypeYoga", "2026-12-18 07:30", "Apple Watch"),
        ])

    def test_kept_row_has_the_documented_fields_on_the_phone_clock(self):
        run = [r for r in self.day("2026-12-18")
               if r["start"].startswith("2026-12-18 07:00")][0]
        self.assertEqual(set(run), {"activity", "start", "end", "duration",
                                    "unit", "source"})
        self.assertEqual(run["start"], "2026-12-18 07:00:00 +0100")
        self.assertEqual(run["end"], "2026-12-18 07:45:00 +0100")
        self.assertEqual((run["duration"], run["unit"]), (45.0, "min"))

    def test_two_sessions_from_one_source_stay_two(self):
        rows = self.day("2026-12-19")
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["duration"] for r in rows}, {60.0, 40.0})

    def test_replayed_push_does_not_double_anything(self):
        before = self.day("2026-12-18")
        self.push("workout", self.MORNING)
        self.assertEqual(self.day("2026-12-18"), before)

    def test_summaries_count_the_merged_list(self):
        brief = self.call("daily_brief", {"day": "2026-12-18"})
        self.assertEqual(len(brief["training"]["workouts"]), 3)
        self.assertFalse(brief["training"]["rest_day"])
        quality = self.call("data_quality", {"days": 14})
        self.assertEqual(quality["training"]["workouts"], 5)

    def test_removing_the_watch_copy_brings_back_the_other_one(self):
        self.push("workout", [], deleted=["w-watch-run"])
        rows = self.day("2026-12-18")
        starts = sorted(r["start"][:16] for r in rows
                        if r["activity"].endswith("Running"))
        self.assertEqual(starts, ["2026-12-18 07:01", "2026-12-18 07:40"])
        self.assertEqual({r["source"] for r in rows if r["activity"].endswith("Running")},
                         {"Strava"})


class SparseSleep(LaunchCase):
    """Three sleep days in a week: the answer says what is there and no more."""

    def setUp(self):
        super().setUp()
        self.push("sleep", [
            # Night ending 2026-12-14, one plain block, 7 h.
            asleep("s-n1", "core", "2026-12-13T22:00:00Z", "2026-12-14T05:00:00Z"),
            # In bed only on the 15th to 16th. Not sleep.
            asleep("s-bed", "in_bed", "2026-12-15T21:00:00Z", "2026-12-16T05:00:00Z"),
            # A ten minute blip on the 16th. Too short to be a nap.
            asleep("s-blip", "asleep", "2026-12-16T01:00:00Z", "2026-12-16T01:10:00Z"),
            # Night ending 2026-12-18 with stages, 7 h 20 m asleep.
            asleep("s-n2a", "core", "2026-12-17T22:10:00Z", "2026-12-18T00:00:00Z"),
            asleep("s-n2b", "deep", "2026-12-18T00:00:00Z", "2026-12-18T01:00:00Z"),
            asleep("s-n2c", "awake", "2026-12-18T01:00:00Z", "2026-12-18T01:10:00Z"),
            asleep("s-n2d", "rem", "2026-12-18T01:10:00Z", "2026-12-18T02:10:00Z"),
            asleep("s-n2e", "core", "2026-12-18T02:10:00Z", "2026-12-18T05:40:00Z"),
            # A 40 minute nap on the 19th and no night.
            asleep("s-nap", "asleep", "2026-12-19T13:00:00Z", "2026-12-19T13:40:00Z"),
        ])

    def test_only_days_with_sleep_are_listed(self):
        nights = self.call("sleep_log", {"from": "2026-12-13", "to": "2026-12-20"})
        self.assertEqual([n["night"] for n in nights],
                         ["2026-12-14", "2026-12-18", "2026-12-19"])
        self.assertEqual(self.call("sleep_log", {"days": 7}), nights)

    def test_a_staged_night_adds_up(self):
        night = self.call("sleep_log", {"from": "2026-12-18", "to": "2026-12-18"})[0]
        self.assertEqual(night["bedtime"], "2026-12-17 23:10")
        self.assertEqual(night["wake"], "2026-12-18 06:40")
        self.assertEqual(night["asleep_hours"], 7.33)
        self.assertEqual(night["stages_min"],
                         {"awake": 10, "core": 320, "deep": 60, "rem": 60})
        self.assertNotIn("naps", night)
        self.assertNotIn("nap_only", night)

    def test_a_nap_only_day_says_so(self):
        day = self.call("sleep_log", {"from": "2026-12-19", "to": "2026-12-19"})[0]
        self.assertTrue(day["nap_only"])
        self.assertEqual(day["night_hours"], 0.0)
        self.assertEqual(day["asleep_hours"], 0.67)
        self.assertEqual(day["naps"], [{"start": "2026-12-19 14:00",
                                        "end": "2026-12-19 14:40", "hours": 0.67}])

    def test_a_missing_night_is_flagged_not_invented(self):
        brief = self.call("daily_brief", {"day": "2026-12-16"})
        self.assertIsNone(brief["sleep"])
        self.assertIn("No sleep recorded for the night ending 2026-12-16",
                      brief["flags"])

    def test_no_score_without_enough_history(self):
        base = self.call("baselines", {"metrics": ["sleep_hours"],
                                       "day": "2026-12-20"})
        self.assertEqual(base["missing"], [])
        entry = base["metrics"][0]
        self.assertIsNone(entry["baseline"])
        self.assertIsNone(entry["z"])
        self.assertEqual(entry["context"], "building your baseline")
        self.assertEqual(entry["direction"], "unknown")

    def test_weekly_review_does_not_claim_a_sleep_change(self):
        review = self.call("what_changed", {"day": "2026-12-20"})
        self.assertEqual(review["sleep"], {"recent_nights": 3, "prior_nights": 0})
        hours = [m for m in review["metrics"] if m["key"] == "sleep_hours"][0]
        self.assertEqual(hours["change"], "not enough data")
        self.assertFalse([n for n in review["notable"] if "leep" in n or "edtime" in n])

    def test_coverage_is_reported_as_low(self):
        sleep = self.call("data_quality", {"days": 14})["sleep"]
        self.assertEqual(sleep["nights"], 3)
        self.assertEqual(sleep["latest_night"], "2026-12-19")
        self.assertEqual(sleep["coverage_pct"], 21)

    def test_two_devices_on_one_night_are_not_added_together(self):
        self.push("sleep", [asleep("s-ring", "asleep", "2026-12-17T22:30:00Z",
                                   "2026-12-18T05:30:00Z", source="Oura")])
        night = self.call("sleep_log", {"from": "2026-12-18", "to": "2026-12-18"})[0]
        # In bed 23:10 to 06:40 is 7.5 h. Asleep can never be more.
        self.assertGreaterEqual(night["asleep_hours"], 7.33)
        self.assertLessEqual(night["asleep_hours"], 7.5)
        staged = sum(v for k, v in night["stages_min"].items() if k != "awake")
        self.assertLessEqual(staged, 450)

    def test_answer_is_valid_json_for_the_client(self):
        result = ms.tool_result(self.call("sleep_log", {"days": 7}))
        self.assertFalse(result["isError"])
        self.assertEqual(len(json.loads(result["content"][0]["text"])), 3)


class NoSleepSynced(LaunchCase):
    def test_an_empty_mirror_says_sleep_is_not_synced(self):
        self.assertEqual(self.call("sleep_log", {"days": 7}), [])
        quality = self.call("data_quality", {"days": 14})
        self.assertIn("Sleep is not synced to this mirror", quality["issues"])
        self.assertEqual(quality["sleep"]["nights"], 0)
        brief = self.call("daily_brief", {"day": "2026-12-19"})
        self.assertIsNone(brief["sleep"])
        self.assertFalse([f for f in brief["flags"] if f.startswith("No sleep recorded")])
        base = self.call("baselines", {"metrics": ["sleep_hours"]})
        self.assertEqual(base["missing"], ["sleep_hours"])


WRITE_CALLS = [
    ("log_meal", {"items": [{"name": "Synthetic oats", "kcal": 300, "protein_g": 10,
                             "carbs_g": 50, "fat_g": 6}]}),
    ("log_water", {"ml": 250}),
    ("log_weight", {"kg": 70}),
    ("log_workout", {"activity": "running", "minutes": 30}),
    ("log_strength", {"exercises": [{"name": "Squat",
                                     "sets": [{"reps": 5, "weight_kg": 100}]}]}),
    ("log_sleep", {"bedtime": "2026-12-19 23:00", "wake": "2026-12-20 07:00"}),
    ("log_symptom", {"symptom": "headache", "severity": "mild"}),
    ("log_mood", {"feeling": "pleasant"}),
    ("set_targets", {"kcal": 2200}),
    ("edit_entry", {"entry_id": "syn-soup", "scale": 0.5}),
    ("delete_entry", {"entry_id": "syn-soup"}),
    ("delete_entry", {"entry_ids": ["syn-soup"]}),
]


class ReadOnlyLogging(LaunchCase):
    """A read-only connection reads everything and queues nothing."""

    def setUp(self):
        super().setUp()
        self.mirror.ingest({"stream": "diary_day", "day": "2026-12-19", "entries": [
            {"id": "syn-soup", "meal": "lunch", "name": "Synthetic soup",
             "kcal": 200, "protein": 8, "carbs": 20, "fat": 6}]})

    def listed(self):
        # What tools/list answers: the handler passes the phone's switch.
        writes = bool(self.mirror.device().get("write_enabled"))
        return ms.listed_tools(self.mirror, writes)

    def waiting(self):
        return self.mirror.inbox_items()["items"]

    def assert_all_refused(self):
        for name, args in WRITE_CALLS:
            with self.subTest(tool=name, args=sorted(args)):
                with self.assertRaises(ValueError) as refused:
                    self.call(name, dict(args))
                self.assertEqual(str(refused.exception), ms.WB_DISABLED)
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.call("pending_entries"), [])

    def test_candidate_version(self):
        self.assertEqual(ms.__version__, "0.4.8")

    def test_queued_is_not_a_delivery_receipt(self):
        self.assertIn("Queued", ms.WB_DELIVERY)
        self.assertIn("sync", ms.WB_DELIVERY)
        self.assertNotIn("within seconds", ms.WB_DELIVERY)
        self.assertNotIn("Sent to the phone", ms.WB_DELIVERY)

    def test_a_server_the_phone_never_enabled_lists_reads_only(self):
        tools = self.listed()
        names = {t["name"] for t in tools}
        self.assertEqual(len(tools), 13)
        self.assertFalse(names & ms.WRITE_TOOL_NAMES)
        self.assertNotIn("medications", names)
        self.assertTrue({"workouts", "sleep_log", "data_quality"} <= names)
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))

    def test_every_write_is_refused_before_the_phone_enables_it(self):
        self.assert_all_refused()

    def test_every_write_is_refused_when_the_switch_is_off(self):
        self.mirror.set_device({"write_enabled": False,
                                "kinds": list(ms.WRITE_KINDS + ms.WRITE_CAPS),
                                "tz_offset_seconds": OFFSET})
        self.assert_all_refused()
        quality = self.call("data_quality")
        self.assertFalse(quality["write_back"]["enabled"])

    def test_only_a_real_true_turns_writing_on(self):
        for value in ("true", 1, "yes", None):
            with self.subTest(value=value):
                saved = self.mirror.set_device({"write_enabled": value,
                                                "kinds": list(ms.WRITE_KINDS)})
                self.assertIs(saved["write_enabled"], False)
                self.assertFalse({t["name"] for t in self.listed()} & ms.WRITE_TOOL_NAMES)

    def test_the_refusal_tells_the_user_where_the_switch_is(self):
        self.assertIn("Writes to Apple Health", ms.WB_DISABLED)
        self.assertIn("Writes to Health Connect", ms.WB_DISABLED)

    def test_reads_still_work_while_read_only(self):
        log = self.call("nutrition_log", {"from": "2026-12-19", "to": "2026-12-19"})
        self.assertIn("Synthetic soup", json.dumps(log))
        self.assertIn("food", self.call("daily_brief", {"day": "2026-12-19"}))

    def test_an_unknown_undo_is_refused_and_queues_nothing(self):
        with self.assertRaises(ValueError):
            self.call("undo_entry", {"id": "wb_0000000000000000"})
        self.assertEqual(self.waiting(), [])

    def test_enabled_then_switched_off(self):
        self.mirror.set_device({"write_enabled": True, "kinds": ["water", "undo"],
                                "tz_offset_seconds": OFFSET})
        names = {t["name"] for t in self.listed()}
        # log_insulin only once the phone says it takes insulin (1.9.1).
        self.assertTrue(ms.WRITE_TOOL_NAMES - set(ms.OPT_IN_TOOLS) <= names)
        self.assertFalse(set(ms.OPT_IN_TOOLS) & names)

        first = self.call("log_water", {"ml": 250})
        self.assertEqual(first["status"], "queued")
        self.assertEqual(first["day"], "2026-12-20")
        again = self.call("log_water", {"ml": 250})
        self.assertEqual(again["status"], "duplicate")
        queued = self.waiting()
        self.assertEqual([(q["kind"], q["payload"]["ml"]) for q in queued],
                         [("water", 250.0)])
        # Queued for the phone only. Nothing lands in the mirror itself.
        self.assertEqual(self.mirror.status()["records"], 0)
        self.assertEqual(self.call("list_metrics"), [])

        # A kind this phone did not report is refused with the update text.
        with self.assertRaises(ValueError) as old_app:
            self.call("log_mood", {"feeling": "pleasant"})
        self.assertEqual(str(old_app.exception), ms.WB_UPDATE)

        # Taking back an entry that has not reached the phone cancels it.
        undone = self.call("undo_entry", {"id": first["id"]})
        self.assertEqual(undone["status"], "cancelled")
        self.assertEqual(self.waiting(), [])

        # The user switches the connection back to read-only.
        self.mirror.set_device({"write_enabled": False, "kinds": ["water", "undo"],
                                "tz_offset_seconds": OFFSET})
        self.assertFalse({t["name"] for t in self.listed()} & ms.WRITE_TOOL_NAMES)
        with self.assertRaises(ValueError) as refused:
            self.call("log_water", {"ml": 500})
        self.assertEqual(str(refused.exception), ms.WB_DISABLED)
        self.assertEqual(self.waiting(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
