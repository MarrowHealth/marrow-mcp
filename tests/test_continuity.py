#!/usr/bin/env python3
"""Continuity checks for the packaged server.

All data is made up. Each test builds its own mirror in a temp folder,
plays the phone by hand (inbox fetch, ack, pushes) and talks to the server
only through call_tool, the function the MCP endpoint dispatches to. No
socket is opened and no existing mirror, journal, upload or backup is read.

    python3 -B tests/test_continuity.py -v
"""
import importlib.util
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

# The source folders stay as they are: no __pycache__ next to the originals.
sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
VARIANTS = {
    "package": HERE.parent / "marrow_server.py",
}
_LOADED = {}

NOW = datetime(2026, 12, 21, 22, 0)      # the phone's clock in every test
DAY = "2026-12-21"
TZ = 3600
POSIX = os.name == "posix"

MEAL = {"day": DAY, "meal": "breakfast", "items": [
    {"name": "Oats", "grams": 80, "kcal": 300, "protein_g": 10,
     "carbs_g": 54, "fat_g": 5},
    {"name": "Banana", "kcal": 105, "protein_g": 1.3, "carbs_g": 27,
     "fat_g": 0.4}]}
OLD_PHONE = ["meal", "water", "weight", "undo", "edit", "delete"]


def load(variant):
    """One variant's module, under its own name so both can be loaded."""
    if variant not in _LOADED:
        path = VARIANTS[variant]
        if not path.exists():
            _LOADED[variant] = None
        else:
            name = "marrow_variant_" + variant
            spec = importlib.util.spec_from_file_location(name, path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            _LOADED[variant] = mod
    return _LOADED[variant]


def epoch(clock, day=DAY):
    return datetime.fromisoformat(f"{day}T{clock}+01:00").timestamp()


def iso(clock, day=DAY):
    at = datetime.fromtimestamp(int(epoch(clock, day)), timezone.utc)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def sample(uuid, clock, value, unit, source, entry=None, day=DAY):
    s = {"uuid": uuid, "start": iso(clock, day), "end": iso(clock, day),
         "value": value, "unit": unit, "source": source, "device": ""}
    if entry:
        s["entry"] = entry
    return s


def push(m, stream, hk_type, added=(), deleted=()):
    return m.ingest({"schema": 1, "stream": stream, "hk_type": hk_type,
                     "tz_offset_seconds": TZ, "native_scale": 1,
                     "added": list(added), "deleted": list(deleted)})


def diary_row(entry_id, clock, name, kcal, meal="breakfast", day=DAY):
    return {"id": entry_id, "meal": meal, "name": name, "kcal": kcal,
            "protein": 0.0, "carbs": 0.0, "fat": 0.0,
            "created": epoch(clock, day) + 0.4}


def push_diary(m, rows, day=DAY):
    return m.ingest({"schema": 1, "stream": "diary_day", "day": day,
                     "tz_offset_seconds": TZ, "entries": rows})


def diary_arrived(m, seconds_ago, day=DAY):
    """When the day's diary last reached the mirror (fixture bookkeeping)."""
    m.conn.execute("UPDATE wb_state SET v=? WHERE k=?",
                   (time.time() - seconds_ago, "diary_day:" + day))
    m.conn.commit()


def open_mirror(ms, data_dir, device=None):
    m = ms.Mirror(Path(data_dir))
    if device is not None:
        m.set_device(device)
    m.local_now = lambda: NOW
    return m


def device(ms, kinds=None, write=True, version="1.8.0"):
    if kinds is None:
        kinds = list(ms.WRITE_KINDS) + list(ms.WRITE_CAPS)
    return {"write_enabled": write, "tz_offset_seconds": TZ, "kinds": kinds,
            "app_version": version}


def phone_apply(m, sample_ids=None):
    """The phone opens: it fetches the inbox, applies all of it and reports.
    Returns what it fetched."""
    if sample_ids is None:
        sample_ids = "sampleids" in (m.device().get("kinds") or [])
    items = m.inbox_items()["items"]
    results = []
    for it in items:
        ids = []
        if it["kind"] == "meal":
            ids = [f"{it['id']}-{n}" for n in range(len(it["payload"]["items"]))]
        elif it["kind"] in ("water", "weight") and sample_ids:
            ids = [f"{it['id']}-0"]
            if it["payload"].get("body_fat_percent") is not None:
                ids.append(f"{it['id']}-1")
        results.append({"id": it["id"], "ok": True, "entry_ids": ids})
    m.inbox_ack(results)
    return items


def sample_type(ms, what):
    return next(t for t, k in ms.SAMPLE_TYPES.items() if k == what)


class ContinuityMixin:
    variant = None

    @classmethod
    def setUpClass(cls):
        cls.ms = load(cls.variant)
        if cls.ms is None:
            raise unittest.SkipTest(f"{cls.variant} server not in this folder")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._open = []
        self.addCleanup(self._cleanup)
        self.root = Path(self._tmp.name)

    def _cleanup(self):
        for m in self._open:
            try:
                m.conn.close()
            except Exception:
                pass
        self._tmp.cleanup()

    def mirror(self, name="data", **dev):
        m = open_mirror(self.ms, self.root / name, device(self.ms, **dev))
        self._open.append(m)
        return m

    def reopen(self, m, name="data"):
        """The server process stops and starts again on the same folder."""
        m.conn.close()
        again = open_mirror(self.ms, self.root / name)
        self._open.append(again)
        return again

    def tool(self, m, name, args=None, **kw):
        kw.setdefault("client", "Claude")
        return self.ms.call_tool(m, name, dict(args or {}), **kw)

    def refused(self, m, name, args, text=None):
        with self.assertRaises(ValueError) as caught:
            self.tool(m, name, args)
        if text is not None:
            self.assertEqual(str(caught.exception), text)
        return str(caught.exception)

    def log(self, m):
        return self.tool(m, "nutrition_log", {"from": DAY, "to": DAY})

    def names(self, m):
        return [e["name"] for d in self.log(m) for e in d["entries"]]

    def states(self, m):
        return {e["id"]: e["state"] for e in self.tool(m, "pending_entries")}

    # ---- an ordinary day: log, read back, correct, remove, restore ----

    def test_meal_logged_read_back_edited_deleted_restored(self):
        m = self.mirror()
        out = self.tool(m, "log_meal", MEAL)
        wid = out["id"]
        ids = [f"{wid}-0", f"{wid}-1"]
        self.assertEqual(out["status"], "queued")
        self.assertEqual(out["entry_ids"], ids)
        self.assertEqual((out["day"], out["meal"]), (DAY, "breakfast"))
        self.assertEqual(out["totals"]["kcal"], 405.0)
        self.assertIn("undo", out)

        waiting = self.tool(m, "pending_entries")
        self.assertEqual(len(waiting), 1)
        self.assertEqual((waiting[0]["id"], waiting[0]["kind"], waiting[0]["state"]),
                         (wid, "meal", "queued"))
        self.assertEqual(waiting[0]["items"], ["Oats", "Banana"])
        self.assertEqual(waiting[0]["kcal"], 405.0)

        # Corrected before the phone has even fetched it.
        edit = self.tool(m, "edit_entry", {"entry_id": ids[0], "kcal": 320})
        self.assertEqual((edit["status"], edit["entry_id"], edit["day"]),
                         ("queued", ids[0], DAY))
        fetched = phone_apply(m)
        self.assertEqual([it["kind"] for it in fetched], ["meal", "edit"])
        self.assertEqual(fetched[0]["client"], "Claude")
        self.assertEqual(fetched[1]["payload"],
                         {"entry_id": ids[0], "day": DAY, "scale": None,
                          "set": {"kcal": 320.0}})
        push_diary(m, [diary_row(ids[0], "08:10:00", "Oats", 320.0),
                       diary_row(ids[1], "08:10:01", "Banana", 105.0)])

        days = self.log(m)
        self.assertEqual([d["day"] for d in days], [DAY])
        rows = days[0]["entries"]
        self.assertEqual([(e["id"], e["name"], e["kcal"]) for e in rows],
                         [(ids[0], "Oats", 320.0), (ids[1], "Banana", 105.0)])
        self.assertEqual(set(self.states(m).values()), {"applied"})

        # Removed. The day's diary push is an hour old, the next one is late.
        diary_arrived(m, 3600)
        gone = self.tool(m, "delete_entry", {"entry_id": ids[1]})
        self.assertEqual((gone["status"], gone["entry_id"]), ("queued", ids[1]))
        self.assertEqual(self.names(m), ["Oats", "Banana"])
        phone_apply(m)
        self.assertEqual(self.names(m), ["Oats"])

        # Taken back.
        undo = self.tool(m, "undo_entry", {"id": gone["id"]})
        self.assertEqual((undo["status"], undo["removes"]), ("queued", gone["id"]))
        self.assertIn("delivery", undo)
        self.assertNotIn("new", undo)
        phone_apply(m)
        self.assertEqual(self.names(m), ["Oats", "Banana"])
        self.assertEqual(self.states(m)[gone["id"]], "undone")

    def test_other_ordinary_logs_reach_the_inbox_as_sent(self):
        m = self.mirror()
        weight = self.tool(m, "log_weight", {"lb": 180, "body_fat_percent": 18.5,
                                             "day": DAY, "time": "7:05"})
        self.assertEqual(weight["kg"], 81.647)
        self.assertEqual(weight["entry_ids"],
                         [f"{weight['id']}-0", f"{weight['id']}-1"])
        run = self.tool(m, "log_workout", {"activity": "Running", "minutes": 30,
                                           "day": DAY})
        self.assertEqual((run["status"], run["activity"]), ("queued", "running"))
        items = {it["kind"]: it["payload"] for it in m.inbox_items()["items"]}
        self.assertEqual(items["weight"], {"day": DAY, "time": "07:05",
                                           "kg": 81.647, "body_fat_percent": 18.5})
        self.assertEqual(items["workout"]["minutes"], 30.0)
        listed = {e["kind"]: e for e in self.tool(m, "pending_entries")}
        self.assertEqual(listed["weight"]["kg"], 81.647)
        self.assertEqual(listed["workout"]["activity"], "running")

    def test_targets_change_is_queued(self):
        if "targets" not in self.ms.WRITE_KINDS:
            self.skipTest("this variant has no targets kind")
        m = self.mirror()
        field, (lo, hi) = next(iter(self.ms.TARGET_BOUNDS.items()))
        value = float(int((lo + hi) / 2))
        out = self.tool(m, "set_targets", {field: value})
        self.assertEqual((out["status"], out["set"]), ("queued", {field: value}))
        self.refused(m, "set_targets", {})

    def test_bad_arguments_queue_nothing(self):
        m = self.mirror()
        for args in (
                dict(MEAL, day="2026-12-22"),                       # tomorrow
                dict(MEAL, day="2026-11-01"),                       # too far back
                dict(MEAL, time="25:00"),
                dict(MEAL, meal="brunch"),
                dict(MEAL, items=[]),
                dict(MEAL, items=[{"name": "Toast", "protein_g": 3,
                                   "carbs_g": 15, "fat_g": 1}]),    # no kcal
                dict(MEAL, items=[{"name": "Toast", "kcal": True, "protein_g": 3,
                                   "carbs_g": 15, "fat_g": 1}])):
            with self.subTest(args=args):
                self.refused(m, "log_meal", args)
        self.refused(m, "log_water", {"day": DAY})
        self.refused(m, "log_weight", {"kg": 5})
        self.assertIn("unknown tool", self.refused(m, "drop_everything", {}))
        self.assertEqual(m.inbox_items()["items"], [])
        self.assertEqual(self.tool(m, "pending_entries"), [])

    def test_edit_rules(self):
        m = self.mirror()
        ids = self.tool(m, "log_meal", MEAL)["entry_ids"]
        self.refused(m, "edit_entry", {"entry_id": ids[0]})
        self.refused(m, "edit_entry", {"entry_id": ids[0], "scale": 0.5, "kcal": 100})
        self.refused(m, "edit_entry", {"entry_id": ids[0], "grams": 0})
        self.refused(m, "edit_entry", {"entry_id": "wb_0000000000000000-0",
                                       "kcal": 100}, self.ms.WB_NO_ENTRY)
        # The meal has two foods: there is no third row to change.
        self.refused(m, "delete_entry", {"entry_id": ids[0][:-1] + "2"},
                     self.ms.WB_NO_ENTRY)
        half = self.tool(m, "edit_entry", {"entry_id": ids[1], "scale": 0.5,
                                           "meal": "snacks"})
        self.assertEqual(half["status"], "queued")
        last = m.inbox_items()["items"][-1]["payload"]
        self.assertEqual((last["scale"], last["set"]), (0.5, {"meal": "snack"}))

    def test_an_old_diary_row_is_changed_in_the_app_only(self):
        m = self.mirror()
        old = "2026-11-01"
        push_diary(m, [diary_row("m-old-1", "12:00:00", "Soup", 250.0,
                                 meal="lunch", day=old)], day=old)
        self.refused(m, "edit_entry", {"entry_id": "m-old-1", "kcal": 300},
                     self.ms.WB_TOO_OLD)
        self.refused(m, "delete_entry", {"entry_id": "m-old-1"},
                     self.ms.WB_TOO_OLD)
        self.assertEqual(m.inbox_items()["items"], [])

    # ---- a sample an AI logged, and the names sources are read back by ----

    def test_water_logged_read_back_edited_deleted(self):
        ms = self.ms
        m = self.mirror()
        water = sample_type(ms, "water")
        out = self.tool(m, "log_water", {"ml": 300, "day": DAY, "time": "09:15"})
        entry = f"{out['id']}-0"
        self.assertEqual((out["status"], out["ml"], out["entry_ids"]),
                         ("queued", 300.0, [entry]))
        self.assertIn("undo", out)
        self.refused(m, "edit_entry", {"entry_id": entry, "kcal": 5},
                     ms.SAMPLE_EDIT["water"])
        fixed = self.tool(m, "edit_entry", {"entry_id": entry, "ml": 350})
        self.assertEqual((fixed["status"], fixed["ml"]), ("queued", 350.0))
        phone_apply(m)
        # The phone's own source name carries an install suffix.
        push(m, "dietary_water", water,
             [sample("W-1", "09:15:00", 350.0, "mL", "Marrow #" + "ab" * 16,
                     entry=entry)])
        got = self.tool(m, "metric_samples", {"metric": "dietary_water",
                                              "from": DAY, "to": DAY})
        self.assertEqual(len(got), 1, got)
        self.assertEqual((got[0]["value"], got[0]["id"], got[0]["source"]),
                         (350.0, entry, "Marrow"))
        self.assertNotIn("ab" * 16, json.dumps(got))
        listed = {e["id"]: e for e in self.tool(m, "pending_entries")}
        self.assertEqual(listed[out["id"]]["entry_ids"], [entry])

        self.assertEqual(m.resolve("dietary_water"), water)
        self.assertIn("dietary_water",
                      [r["key"] for r in self.tool(m, "list_metrics")])

        gone = self.tool(m, "delete_entry", {"entry_id": entry})
        self.assertEqual(gone["status"], "queued")
        phone_apply(m)
        push(m, "dietary_water", water, deleted=["W-1"])
        # That was the last water record. resolve() knows a metric only
        # while the mirror holds data for it, so the metric is no longer
        # listed and a read by name says so instead of answering [].
        self.assertEqual(m.conn.execute(
            "SELECT COUNT(*) FROM records WHERE type=?", (water,)).fetchone()[0], 0)
        self.assertEqual(m.conn.execute(
            "SELECT COUNT(*) FROM records WHERE entry_id=?", (entry,)).fetchone()[0], 0)
        self.assertIsNone(m.resolve("dietary_water"))
        self.assertNotIn("dietary_water",
                         [r["key"] for r in self.tool(m, "list_metrics")])
        for name in ("metric_samples", "metric_daily"):
            with self.subTest(tool=name):
                self.refused(m, name, {"metric": "dietary_water", "from": DAY,
                                       "to": DAY},
                             "unknown metric: dietary_water (see list_metrics)")

    def test_water_deleted_while_another_day_remains(self):
        ms = self.ms
        m = self.mirror()
        water = sample_type(ms, "water")
        before = "2026-12-20"
        out = self.tool(m, "log_water", {"ml": 300, "day": DAY, "time": "09:15"})
        entry = f"{out['id']}-0"
        phone_apply(m)
        push(m, "dietary_water", water, [
            sample("W-0", "18:30:00", 250.0, "mL", "Marrow", day=before),
            sample("W-1", "09:15:00", 300.0, "mL", "Marrow", entry=entry)])
        window = {"metric": "dietary_water", "from": before, "to": DAY}
        self.assertEqual(sorted(r["value"] for r in
                                self.tool(m, "metric_samples", window)),
                         [250.0, 300.0])

        gone = self.tool(m, "delete_entry", {"entry_id": entry})
        self.assertEqual(gone["status"], "queued")
        phone_apply(m)
        push(m, "dietary_water", water, deleted=["W-1"])
        self.assertEqual([r[0] for r in m.conn.execute(
            "SELECT uuid FROM records WHERE type=?", (water,))], ["W-0"])
        # The metric still exists: the emptied day reads as empty, not unknown.
        self.assertEqual(m.resolve("dietary_water"), water)
        self.assertEqual(self.tool(m, "metric_samples", {
            "metric": "dietary_water", "from": DAY, "to": DAY}), [])
        left = self.tool(m, "metric_samples", window)
        self.assertEqual([(r["value"], r.get("id")) for r in left], [(250.0, None)])
        self.assertEqual(left[0]["start"][:10], before)
        listed = {r["key"]: r for r in self.tool(m, "list_metrics")}
        self.assertEqual((listed["dietary_water"]["records"],
                          listed["dietary_water"]["first_day"],
                          listed["dietary_water"]["latest_day"]),
                         (1, before, before))
        days = self.tool(m, "metric_daily", window)["days"]
        self.assertEqual(days, {before: 250.0})

    def test_source_names_an_ai_is_shown(self):
        label = self.ms.ai_source_label
        cases = {
            "Marrow": "Marrow",
            "marrow": "Marrow",
            "Marrow #" + "0f" * 16: "Marrow",
            "Apple Health": "Apple Health",
            "Health Connect": "Health Connect",
            "Sam's Apple Watch": "Apple Watch",
            "Galaxy Watch6 Classic": "Galaxy Watch",
            "Robin's iPhone": "iPhone",
            "Garmin Forerunner 265": "Garmin Forerunner 265",
            "Garmin Connect": "Garmin",
            "Pedometer Pro": "Other app",
            "Marrow #not-a-suffix": "Other app",
            "": "",
        }
        for raw, shown in cases.items():
            with self.subTest(source=raw):
                self.assertEqual(label(raw), shown)
        self.assertIsNone(label(None))

    def test_a_read_never_echoes_a_personal_device_name(self):
        m = self.mirror()
        steps = "HKQuantityTypeIdentifierStepCount"
        push(m, "step_count", steps, [
            sample("S-1", "09:00:00", 900, "count", "Robin's iPhone"),
            sample("S-2", "10:00:00", 700, "count", "Pedometer Pro"),
            sample("S-3", "11:00:00", 500, "count", "Sam's Apple Watch")])
        got = self.tool(m, "metric_samples", {"metric": "step_count",
                                              "from": DAY, "to": DAY})
        self.assertEqual(sorted(r["source"] for r in got),
                         ["Apple Watch", "Other app", "iPhone"])
        text = json.dumps(got)
        for private in ("Robin", "Sam's", "Pedometer"):
            self.assertNotIn(private, text)
        # What is stored keeps the original identity (grouping and overlap).
        stored = {r[0] for r in m.conn.execute(
            "SELECT source_name FROM records WHERE type=?", (steps,))}
        self.assertEqual(stored, {"Robin's iPhone", "Pedometer Pro",
                                  "Sam's Apple Watch"})

    # ---- retries ----

    def test_retries_do_not_log_twice(self):
        m = self.mirror()
        fired = []

        def cb(kind, wid):
            fired.append((kind, wid))

        first = self.tool(m, "log_meal", MEAL, on_queued=cb)
        again = self.tool(m, "log_meal", MEAL, on_queued=cb)
        self.assertEqual((again["status"], again["id"], again["state"]),
                         ("duplicate", first["id"], "queued"))
        self.assertEqual(fired, [("meal", first["id"])])
        self.assertEqual(len(m.inbox_items()["items"]), 1)

        a = self.tool(m, "log_water", {"ml": 250, "day": DAY,
                                       "idempotency_key": "turn-17"})
        b = self.tool(m, "log_water", {"ml": 250, "day": DAY,
                                       "idempotency_key": "turn-17"})
        c = self.tool(m, "log_water", {"ml": 250, "day": DAY,
                                       "idempotency_key": "turn-18"})
        self.assertEqual((b["status"], b["id"]), ("duplicate", a["id"]))
        self.assertEqual(c["status"], "queued")
        self.assertNotEqual(c["id"], a["id"])

        # Taken back, then asked for again: a new request, not a repeat.
        undo = self.tool(m, "undo_entry", {"id": first["id"]}, on_queued=cb)
        self.assertEqual(undo["status"], "cancelled")
        relog = self.tool(m, "log_meal", MEAL, on_queued=cb)
        self.assertEqual(relog["status"], "queued")
        self.assertNotEqual(relog["id"], first["id"])
        ids = relog["entry_ids"]

        phone_apply(m)
        states = self.states(m)
        self.assertEqual((states[first["id"]], states[relog["id"]]),
                         ("cancelled", "applied"))
        # The phone's report arrives twice, the second time garbled.
        m.inbox_ack([{"id": relog["id"], "ok": False, "error": "late report"}])
        m.inbox_ack([{"id": relog["id"], "ok": True, "entry_ids": []}])
        self.assertEqual(self.states(m)[relog["id"]], "applied")

        d1 = self.tool(m, "delete_entry", {"entry_ids": ids,
                                           "idempotency_key": "del-1"})
        d2 = self.tool(m, "delete_entry", {"entry_ids": ids,
                                           "idempotency_key": "del-1"})
        self.assertEqual([r["status"] for r in d1["results"]], ["queued", "queued"])
        self.assertEqual([r["status"] for r in d2["results"]],
                         ["duplicate", "duplicate"])
        self.assertEqual([r["id"] for r in d2["results"]],
                         [r["id"] for r in d1["results"]])
        kinds = [it["kind"] for it in m.inbox_items()["items"]]
        self.assertEqual(kinds.count("delete"), 2)

        u1 = self.tool(m, "undo_entry", {"id": relog["id"]}, on_queued=cb)
        u2 = self.tool(m, "undo_entry", {"id": relog["id"]}, on_queued=cb)
        self.assertEqual((u1["status"], u2["status"]), ("queued", "queued"))
        self.assertEqual(u1["id"], u2["id"])
        self.assertEqual(fired.count(("undo", u1["id"])), 1)
        undos = [it for it in m.inbox_items()["items"] if it["kind"] == "undo"]
        self.assertEqual([it["payload"] for it in undos],
                         [{"target": relog["id"], "entry_ids": ids}])

    def test_cancel_that_loses_the_race_becomes_an_undo(self):
        m = self.mirror()
        out = self.tool(m, "log_meal", MEAL)
        fetched = m.inbox_items()["items"]          # the phone has it now
        self.assertEqual(self.tool(m, "undo_entry", {"id": out["id"]})["status"],
                         "cancelled")
        m.inbox_ack([{"id": fetched[0]["id"], "ok": True,
                      "entry_ids": out["entry_ids"]}])
        self.assertEqual(self.states(m)[out["id"]], "applied")
        undos = [it for it in m.inbox_items()["items"] if it["kind"] == "undo"]
        self.assertEqual([it["payload"] for it in undos],
                         [{"target": out["id"], "entry_ids": out["entry_ids"]}])
        phone_apply(m)
        self.assertEqual(self.states(m)[out["id"]], "undone")

    def test_lists_of_ids(self):
        ms = self.ms
        m = self.mirror()
        meal = dict(MEAL, items=MEAL["items"] + [
            {"name": "Honey", "kcal": 60, "protein_g": 0, "carbs_g": 17, "fat_g": 0}])
        ids = self.tool(m, "log_meal", meal)["entry_ids"]
        self.assertEqual(ms.write_cost("delete_entry", {"entry_ids": ids}), 3)
        self.assertEqual(ms.write_cost("delete_entry",
                                       {"entry_ids": ids + [ids[0]]}), 3)
        self.assertEqual(ms.write_cost("log_meal", meal), 1)
        self.refused(m, "delete_entry", {"entry_id": ids[0], "entry_ids": [ids[1]]})
        self.refused(m, "delete_entry", {"entry_ids": []})
        self.refused(m, "delete_entry", {"entry_ids": [
            f"wb_{n:016x}-0" for n in range(ms.WB_MAX_IDS + 1)]})

        missing = "wb_0000000000000000-0"
        out = self.tool(m, "delete_entry", {"entry_ids": [ids[0], missing, ids[1], ids[2]]},
                        max_ids=3)
        self.assertEqual([r["status"] for r in out["results"]],
                         ["queued", "not_found", "queued", "rate_limited"])
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["results"][3]["error"], ms.WB_HOURLY)
        self.assertIn("undo", out)
        # A list given where the single id goes is read as the list form.
        guessed = self.tool(m, "delete_entry", {"entry_id": [ids[2]]})
        self.assertEqual([r["entry_id"] for r in guessed["results"]], [ids[2]])

        undone = self.tool(m, "undo_entry", {"ids": [
            out["results"][0]["id"], "wb_ffffffffffffffff"]})
        self.assertEqual([r["status"] for r in undone["results"]],
                         ["cancelled", "not_found"])
        self.assertEqual(undone["status"], "partial")

    # ---- restart ----

    def test_restart_keeps_the_queue_the_diary_and_the_switch(self):
        m = self.mirror()
        meal = self.tool(m, "log_meal", MEAL)
        ids = meal["entry_ids"]
        phone_apply(m)
        push_diary(m, [diary_row(ids[0], "08:10:00", "Oats", 300.0),
                       diary_row(ids[1], "08:10:01", "Banana", 105.0)])
        water = self.tool(m, "log_water", {"ml": 400, "day": DAY})
        before = (self.tool(m, "pending_entries"), self.log(m), m.device())

        m = self.reopen(m)
        self.assertEqual((self.tool(m, "pending_entries"), self.log(m), m.device()),
                         before)
        self.assertEqual([it["id"] for it in m.inbox_items()["items"]],
                         [water["id"]])
        # The client never saw the first answer and sends the call again.
        again = self.tool(m, "log_water", {"ml": 400, "day": DAY})
        self.assertEqual((again["status"], again["id"]), ("duplicate", water["id"]))
        edit = self.tool(m, "edit_entry", {"entry_id": ids[0], "scale": 2})
        self.assertEqual(edit["status"], "queued")
        phone_apply(m)

        m = self.reopen(m)
        self.assertEqual(self.states(m)[water["id"]], "applied")
        self.assertEqual(m.inbox_items()["items"], [])
        undo = self.tool(m, "undo_entry", {"id": meal["id"]})
        self.assertEqual((undo["status"], undo["removes"]), ("queued", meal["id"]))

        # Turned off on the phone while the server was down.
        m.set_device(device(self.ms, write=False))
        m = self.reopen(m)
        self.refused(m, "log_water", {"ml": 100, "day": DAY}, self.ms.WB_DISABLED)
        self.assertEqual(self.names(m), ["Oats", "Banana"])

    def test_a_mirror_from_an_older_server_takes_ai_entries(self):
        ms = self.ms
        water = sample_type(ms, "water")
        folder = self.root / "legacy"
        folder.mkdir(parents=True)
        legacy = sqlite3.connect(folder / "mirror.sqlite")
        # The records table as it was before entry ids and arrival times.
        legacy.execute(
            "CREATE TABLE records (uuid TEXT UNIQUE, type TEXT NOT NULL, "
            "source_name TEXT, source_version TEXT, device TEXT, unit TEXT, "
            "creation_date TEXT, start_date TEXT, end_date TEXT, value TEXT, "
            "num REAL, day TEXT)")
        legacy.execute(
            "INSERT INTO records(uuid,type,source_name,start_date,end_date,value,num,day) "
            "VALUES('OLD-W',?,'Marrow','2026-12-21 08:00:00 +0100',"
            "'2026-12-21 08:00:00 +0100','200.0',200.0,?)", (water, DAY))
        legacy.commit()
        legacy.close()

        m = open_mirror(ms, folder, device(ms))
        self._open.append(m)
        out = self.tool(m, "log_water", {"ml": 300, "day": DAY})
        entry = out["entry_ids"][0]
        phone_apply(m)
        push(m, "dietary_water", water,
             [sample("NEW-W", "12:00:00", 300.0, "mL", "Marrow", entry=entry)])
        got = self.tool(m, "metric_samples", {"metric": "dietary_water",
                                              "from": DAY, "to": DAY})
        self.assertEqual(sorted(r["value"] for r in got), [200.0, 300.0])
        self.assertEqual([r.get("id") for r in got if r["value"] == 300.0], [entry])
        self.assertEqual([r.get("id") for r in got if r["value"] == 200.0], [None])
        # The old row has no entry id: an AI cannot name it, so cannot change it.
        self.refused(m, "delete_entry", {"entry_id": "OLD-W"}, ms.WB_NO_ENTRY)

    # ---- permissions ----

    def test_switch_off_refuses_every_write_and_keeps_reads(self):
        ms = self.ms
        m = self.mirror(write=False)
        push_diary(m, [diary_row("m-1", "08:10:00", "Oats", 300.0)])
        for name, args in (
                ("log_meal", MEAL),
                ("log_water", {"ml": 250, "day": DAY}),
                ("log_weight", {"kg": 80, "day": DAY}),
                ("edit_entry", {"entry_id": "m-1", "kcal": 310}),
                ("delete_entry", {"entry_id": "m-1"}),
                ("delete_entry", {"entry_ids": ["m-1"]})):
            with self.subTest(tool=name, args=args):
                self.refused(m, name, args, ms.WB_DISABLED)
        self.assertEqual(m.inbox_items()["items"], [])
        self.assertEqual(self.names(m), ["Oats"])
        self.assertEqual(self.tool(m, "pending_entries"), [])

    def test_only_the_phone_literal_true_turns_writes_on(self):
        m = self.mirror()
        for value in ("true", 1, None):
            with self.subTest(write_enabled=value):
                m.set_device(dict(device(self.ms), write_enabled=value))
                self.assertIs(m.device()["write_enabled"], False)
                self.refused(m, "log_water", {"ml": 250, "day": DAY},
                             self.ms.WB_DISABLED)
        m.set_device(dict(device(self.ms), kinds=["meal", "root", 7, "sampleids"]))
        self.assertEqual(m.device()["kinds"], ["meal", "sampleids"])
        m.set_device(dict(device(self.ms), kinds="meal"))
        self.assertEqual(m.device()["kinds"], [])
        self.refused(m, "log_meal", MEAL, self.ms.WB_UPDATE)

    def test_an_older_phone_is_asked_only_for_what_it_can_apply(self):
        ms = self.ms
        m = self.mirror(kinds=["meal", "undo"], version="1.6.0")
        ids = self.tool(m, "log_meal", MEAL)["entry_ids"]
        for name, args in (
                ("log_water", {"ml": 250, "day": DAY}),
                ("log_workout", {"activity": "running", "minutes": 20, "day": DAY}),
                ("edit_entry", {"entry_id": ids[0], "kcal": 310}),
                ("delete_entry", {"entry_id": ids[0]}),
                ("delete_entry", {"entry_ids": ids})):
            with self.subTest(tool=name, args=args):
                self.refused(m, name, args, ms.WB_UPDATE)
        self.assertEqual([it["kind"] for it in m.inbox_items()["items"]], ["meal"])

    def test_phone_before_sample_ids(self):
        ms = self.ms
        m = self.mirror(kinds=OLD_PHONE, version="1.7.0")
        self.refused(m, "log_weight", {"kg": 80, "body_fat_percent": 20, "day": DAY},
                     ms.WB_UPDATE)
        out = self.tool(m, "log_water", {"ml": 200, "day": DAY})
        self.assertEqual(out["status"], "queued")
        self.assertNotIn("entry_ids", out)
        self.assertNotIn("undo", out)
        self.refused(m, "edit_entry", {"entry_id": f"{out['id']}-0", "ml": 250},
                     ms.WB_UPDATE)
        phone_apply(m)                      # it reports no ids for a sample
        self.refused(m, "undo_entry", {"id": out["id"]}, ms.WB_APP_ONLY)
        many = self.tool(m, "undo_entry", {"ids": [out["id"], "wb_ffffffffffffffff"]})
        self.assertEqual([r["status"] for r in many["results"]],
                         ["not_allowed", "not_found"])
        self.assertEqual(many["status"], "failed")
        self.assertNotIn("undo", [it["kind"] for it in m.inbox_items()["items"]])

        # The phone is updated: the same server now hands out ids.
        m.set_device(device(ms))
        newer = self.tool(m, "log_water", {"ml": 220, "day": DAY})
        self.assertEqual(newer["entry_ids"], [f"{newer['id']}-0"])
        self.assertIn("undo", newer)
        # The entry from before the update still has no id to take it back by.
        self.refused(m, "undo_entry", {"id": out["id"]}, ms.WB_APP_ONLY)

    def test_undo_of_an_undo_is_refused(self):
        m = self.mirror()
        out = self.tool(m, "log_meal", MEAL)
        phone_apply(m)
        undo = self.tool(m, "undo_entry", {"id": out["id"]})
        self.refused(m, "undo_entry", {"id": undo["id"]})
        self.refused(m, "undo_entry", {"id": "wb_ffffffffffffffff"})

    # ---- who may call at all ----

    def test_secret_comparison(self):
        same = self.ms.same_secret
        self.assertTrue(same("tok-synthetic", "tok-synthetic"))
        self.assertFalse(same("tok-synthetic", "tok-other"))
        self.assertFalse(same("", ""))
        self.assertFalse(same("", None))
        self.assertFalse(same("tök", "tok"))

    def test_new_token_file_is_private_and_stable(self):
        path = self.root / "mcp.token"
        token = self.ms.load_token(path)
        self.assertTrue(token)
        self.assertEqual(self.ms.load_token(path), token)
        if POSIX:
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_blank_token_file_never_yields_an_empty_token(self):
        path = self.root / "mcp.token"
        path.write_text("\n")
        token = self.ms.load_token(path)
        self.assertTrue(token, "a blank token file must be replaced by a new token")
        self.assertEqual(self.ms.load_token(path), token)

    @unittest.skipUnless(POSIX, "file modes are POSIX only")
    def test_token_file_left_readable_by_others_is_tightened(self):
        path = self.root / "mcp.token"
        path.write_text("tok-synthetic")
        path.chmod(0o644)
        self.assertEqual(self.ms.load_token(path), "tok-synthetic")
        self.assertEqual(path.stat().st_mode & 0o077, 0)


class PackageContinuity(ContinuityMixin, unittest.TestCase):
    variant = "package"


if __name__ == "__main__":
    unittest.main(verbosity=2)
