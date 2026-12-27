#!/usr/bin/env python3
"""MCP dialogue regression tests for the packaged server.

Each test talks to a throwaway server on 127.0.0.1 the way an AI client
does: initialize, notifications/initialized, tools/list, then tools/call.
All data is made up in this file. Tokens are generated in a temp folder
that is removed at the end. Nothing leaves the machine.

    python3 tests/test_dialogue.py
    python3 -m unittest tests/test_dialogue.py -v
    python3 -m pytest tests/test_dialogue.py -v
"""
import atexit
import importlib.util
import json
import math
import shutil
import socket
import sys
import tempfile
import threading
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

# No __pycache__ next to the supplied servers.
sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent
MODULES = {
    "package": ROOT.parent / "marrow_server.py",
}
TZ = 3600  # the made-up phone lives at UTC+1
WATCH = "Fixture Apple Watch"
PHONE = "Fixture iPhone"
RING = "Fixture Ring"
SCALE = "Fixture Scale 9000"
GARMIN_RUN = "Garmin Forerunner 265"
GARMIN_BIKE = "Garmin Edge 840"
YESTERDAY = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()


# ---------------------------------------------------------------- strict JSON

def _no_constant(name):
    raise ValueError("not JSON: " + name)


def _all_finite(value):
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_all_finite(v) for v in value.values())
    if isinstance(value, list):
        return all(_all_finite(v) for v in value)
    return True


def strict(text):
    """Parse as RFC 8259 JSON. NaN, Infinity and overflowing numbers fail."""
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    value = json.loads(text, parse_constant=_no_constant)
    if not _all_finite(value):
        raise ValueError("not JSON: a number outside the double range")
    return value


# ------------------------------------------------------------------ fixtures

def z(day, clock):
    return f"{day}T{clock}:00Z"


def hex_id(n):
    """A Health store style id, 8-4-4-4-12 hex."""
    return "F1F7C0DE-0000-4000-8000-%012X" % n


def sample(uid, day, start, end, value=None, source=WATCH, unit="", stage=None,
           end_day=None):
    out = {"uuid": uid, "start": z(day, start), "end": z(end_day or day, end),
           "source": source}
    if value is not None:
        out["value"] = value
    if unit:
        out["unit"] = unit
    if stage is not None:
        out["stage"] = stage
    return out


def step(uid, day, start, end, value, source=WATCH):
    return sample("fx-step-" + uid, day, start, end, value, source, "count")


STEPS = [
    # 2026-11-03: one device, three walks. 7100 in total.
    step("a1", "2026-11-03", "07:00", "07:10", 1200),
    step("a2", "2026-11-03", "11:00", "11:12", 3400),
    step("a3", "2026-11-03", "17:00", "17:09", 2500),
    # 2026-11-04: watch and phone both count the same walk, the phone has
    # one more walk alone. 1000 + 300, never 1000 + 800 + 300.
    step("b1", "2026-11-04", "09:00", "09:10", 1000),
    step("b2", "2026-11-04", "09:00", "09:10", 800, PHONE),
    step("b3", "2026-11-04", "14:00", "14:05", 300, PHONE),
    # 23:30 UTC is 00:30 the next day on the phone.
    step("c1", "2026-11-04", "23:30", "23:40", 450),
    # 2026-11-06: the phone also sends its own day value, which wins.
    step("d1", "2026-11-06", "10:00", "10:10", 500),
    step("e1", "2026-11-09", "10:00", "10:10", 640),
    step("y1", YESTERDAY, "12:00", "12:10", 4321),
]

WEIGHT = [
    sample("fx-mass-1", "2026-11-03", "06:15", "06:15", 81.4, SCALE, "kg"),
    sample("fx-mass-2", "2026-11-07", "06:20", "06:20", 80.9, SCALE, "kg"),
]

SLEEP = [
    # Night ending 2026-11-03. Bed 23:10, up 06:10 local, 10 minutes awake.
    sample("fx-sleep-1", "2026-11-02", "22:10", "00:10", source=RING,
           stage="core", end_day="2026-11-03"),
    sample("fx-sleep-2", "2026-11-03", "00:10", "01:10", source=RING, stage="deep"),
    sample("fx-sleep-3", "2026-11-03", "01:10", "01:20", source=RING, stage="awake"),
    sample("fx-sleep-4", "2026-11-03", "01:20", "02:50", source=RING, stage="rem"),
    sample("fx-sleep-5", "2026-11-03", "02:50", "05:10", source=RING, stage="core"),
    # Three nights with nothing at all, then a night two devices both saw.
    sample("fx-sleep-6", "2026-11-06", "22:00", "05:00", source=WATCH,
           stage="core", end_day="2026-11-07"),
    sample("fx-sleep-7", "2026-11-06", "22:30", "04:30", source=RING,
           stage="core", end_day="2026-11-07"),
    # And a 40 minute nap that afternoon.
    sample("fx-sleep-8", "2026-11-07", "13:00", "13:40", source=RING, stage="core"),
]

WORKOUTS = [
    # One run, recorded by a watch and by a Garmin.
    sample(hex_id(1), "2026-11-04", "06:00", "06:45", 45, WATCH, "min", "Running"),
    sample("garmin-fixture-run-1", "2026-11-04", "06:01", "06:44", 43,
           GARMIN_RUN, "min", "Running"),
    # One ride, as Garmin's direct push and as its Health store copy.
    sample("garmin-fixture-ride-1", "2026-11-05", "16:00", "17:00", 60,
           GARMIN_BIKE, "min", "Cycling"),
    sample(hex_id(2), "2026-11-05", "16:00", "17:00", 60, GARMIN_BIKE, "min",
           "Cycling"),
    # Two runs back to back from one Garmin. Two workouts.
    sample("garmin-fixture-run-2", "2026-11-06", "05:00", "05:30", 30,
           GARMIN_RUN, "min", "Running"),
    sample("garmin-fixture-run-3", "2026-11-06", "05:35", "06:00", 25,
           GARMIN_RUN, "min", "Running"),
]

# Sent as raw text: 1e999 is legal JSON grammar and reads as Infinity.
POISON_STEP = (
    '{"stream":"step_count","tz_offset_seconds":3600,"added":[{"uuid":"fx-step-poison",'
    '"start":"2026-11-09T11:00:00Z","end":"2026-11-09T11:05:00Z","value":1e999,'
    '"source":"Fixture Apple Watch","unit":"count"}]}')
POISON_WORKOUT = (
    '{"stream":"workout","tz_offset_seconds":3600,"added":[{"uuid":"%s",'
    '"start":"2026-11-09T08:00:00Z","end":"2026-11-09T09:00:00Z","value":1e999,'
    '"unit":"min","stage":"Hiking","source":"Fixture Apple Watch"}]}' % hex_id(9))


# ----------------------------------------------------------------- the rig

def load(key):
    name = "marrow_dialogue_" + key
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, MODULES[key])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class Rig:
    """One module, one empty mirror in a temp folder, one loopback server."""

    def __init__(self, key):
        self.key = key
        self.ms = load(key)
        self.dir = Path(tempfile.mkdtemp(prefix="marrow-dialogue-"))
        self.app = self.ms.load_token(self.dir / ".app-token")
        self.mcp = self.ms.load_token(self.dir / ".mcp-token")
        self.mirror = self.ms.Mirror(self.dir)
        handler = self.ms.make_handler(
            self.mirror, self.app, self.mcp,
            {"url": "http://127.0.0.1", "token": self.app, "name": "fixture"})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self._id = 0
        self.seed()
        self.init = self.rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "dialogue-fixture", "version": "1.0"}})
        self.initialized = self.http(
            "POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"},
            self.bearer())

    def close(self):
        try:
            self.srv.shutdown()
            self.srv.server_close()
        finally:
            try:
                self.mirror.conn.close()
            except Exception:
                pass
            shutil.rmtree(self.dir, ignore_errors=True)

    # transport

    def http(self, method, path, body=None, headers=None):
        data = None
        if body is not None:
            data = body if isinstance(body, (str, bytes)) else json.dumps(
                body, allow_nan=False)
            if isinstance(data, str):
                data = data.encode("utf-8")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(method, path, body=data, headers=headers or {})
            reply = conn.getresponse()
            raw = reply.read()
            return reply.status, {k.lower(): v for k, v in reply.getheaders()}, raw
        finally:
            conn.close()

    def bearer(self, token=None):
        return {"Authorization": "Bearer " + (token or self.mcp),
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-06-18"}

    def rpc(self, method, params=None, token=None):
        """One JSON-RPC request. (status, headers, strictly parsed body)."""
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        status, headers, raw = self.http("POST", "/mcp", msg, self.bearer(token))
        body = strict(raw) if raw else None
        if status == 200 and (body.get("jsonrpc") != "2.0" or body.get("id") != self._id):
            raise AssertionError(f"{self.key}: not a reply to request {self._id}: {body}")
        return status, headers, body

    def push(self, payload, added=None):
        status, _, raw = self.http(
            "POST", "/ingest", payload,
            {"X-HealthBridge-Token": self.app, "Content-Type": "application/json"})
        if status != 200:
            raise AssertionError(f"{self.key}: /ingest answered {status}: {raw[:200]}")
        reply = strict(raw)
        if added is not None and reply.get("added") != added:
            raise AssertionError(f"{self.key}: /ingest stored {reply} of {added}")
        return reply

    def seed(self):
        status, _, raw = self.http(
            "POST", "/device",
            {"write_enabled": False, "kinds": [], "tz_offset_seconds": TZ,
             "app_version": "1.8.0"},
            {"X-HealthBridge-Token": self.app, "Content-Type": "application/json"})
        if status != 200:
            raise AssertionError(f"{self.key}: /device answered {status}: {raw[:200]}")
        for seq, (stream, rows) in enumerate((
                ("step_count", STEPS), ("body_mass", WEIGHT), ("sleep", SLEEP),
                ("workout", WORKOUTS)), 1):
            self.push({"stream": stream, "tz_offset_seconds": TZ, "seq": seq,
                       "added": rows}, added=len(rows))
        self.push({"stream": "daily_series", "type": "step_count", "unit": "count",
                   "days": {"2026-11-06": 9876}}, added=1)
        self.push({"stream": "daily_series", "type": "garmin_steps", "unit": "count",
                   "days": {"2026-11-04": 9050}}, added=1)
        self.push(POISON_STEP)
        self.push(POISON_WORKOUT)
        # A server of some weeks. A new one adds a line about its first copy
        # to every answer (audit_19_check.py).
        self.mirror.conn.execute("UPDATE ingest_log SET ts='2026-11-10T08:00:00'")
        self.mirror.conn.commit()


_RIGS = {}


def rig_for(key):
    if key not in _RIGS:
        _RIGS[key] = Rig(key)
    return _RIGS[key]


def _close_rigs():
    while _RIGS:
        _RIGS.popitem()[1].close()


def tearDownModule():
    _close_rigs()


atexit.register(_close_rigs)


def listed(rig):
    status, _, body = rig.rpc("tools/list")
    assert status == 200 and "result" in body, body
    return {t["name"]: t for t in body["result"]["tools"]}


def ask(rig, tool, args):
    """What a client does for one question: tools/list, check the call
    against the listed schema, tools/call. Returns the tool result."""
    tools = listed(rig)
    if tool not in tools:
        raise AssertionError(f"{rig.key}: {tool} is not in tools/list")
    schema = tools[tool]["inputSchema"]
    unknown = set(args) - set(schema.get("properties", {}))
    missing = set(schema.get("required", [])) - set(args)
    if unknown or missing:
        raise AssertionError(f"{rig.key}: {tool} call does not fit its schema: "
                             f"unknown {sorted(unknown)}, missing {sorted(missing)}")
    status, headers, body = rig.rpc("tools/call", {"name": tool, "arguments": args})
    if status != 200 or "result" not in body:
        raise AssertionError(f"{rig.key}: {tool} answered {status}: {body}")
    if "application/json" not in headers.get("content-type", ""):
        raise AssertionError(f"{rig.key}: {tool} reply is not application/json")
    return body["result"]


def data_of(result):
    """The payload of a successful tool result, strictly parsed."""
    if result.get("isError") is not False:
        raise AssertionError(f"tool refused: {result}")
    first = result["content"][0]
    if first.get("type") != "text":
        raise AssertionError(f"first content block is not text: {first}")
    payload = strict(first["text"])
    if isinstance(payload, dict):
        if result.get("structuredContent") != payload:
            raise AssertionError("structuredContent differs from the text block")
    elif "structuredContent" in result:
        raise AssertionError("structuredContent must be an object")
    return payload


def error_of(result):
    if result.get("isError") is not True:
        raise AssertionError(f"expected a refusal, got: {result}")
    text = result["content"][0]["text"]
    if not text.startswith("Error: "):
        raise AssertionError(f"a refusal should start with Error: {text}")
    return text


def texts(result):
    return [c["text"] for c in result["content"]]


# ------------------------------------------------------------------- tests

class DialogueCases:
    KEY = ""

    @classmethod
    def setUpClass(cls):
        cls.rig = rig_for(cls.KEY)
        cls.ms = cls.rig.ms

    def read(self, tool, args):
        return data_of(ask(self.rig, tool, args))

    # handshake

    def test_handshake_initialize_then_initialized(self):
        status, headers, body = self.rig.init
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("content-type", ""))
        result = body["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertIn("tools", result["capabilities"])
        self.assertTrue(result["serverInfo"]["name"])
        self.assertTrue(result["serverInfo"]["version"])
        self.assertIsInstance(result["instructions"], str)
        status, _, raw = self.rig.initialized
        self.assertEqual((status, raw), (202, b""))

    def test_handshake_keeps_an_older_protocol_revision(self):
        _, _, body = self.rig.rpc("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "older-fixture", "version": "0.1"}})
        self.assertEqual(body["result"]["protocolVersion"], "2025-03-26")

    def test_tools_list_is_read_only_until_the_phone_allows_writes(self):
        tools = listed(self.rig)
        for name in ("health_summary", "list_metrics", "metric_daily",
                     "metric_samples", "workouts", "sleep_log", "daily_brief",
                     "baselines", "what_changed", "data_quality"):
            self.assertIn(name, tools)
        self.assertFalse(set(tools) & set(self.ms.WRITE_TOOL_NAMES))
        self.assertNotIn("medications", tools, "no medications were sent")
        for name, tool in tools.items():
            self.assertEqual(tool["inputSchema"]["type"], "object", name)
            self.assertTrue(tool["description"].strip(), name)
            self.assertIs(tool["annotations"]["readOnlyHint"], True, name)

    # steps

    def test_steps_one_device_day_total(self):
        got = self.read("metric_daily", {"metric": "step_count",
                                         "from": "2026-11-03", "to": "2026-11-03"})
        self.assertEqual(got, {"metric": "step_count", "unit": "count",
                               "days": {"2026-11-03": 7100}})

    def test_steps_two_devices_same_walk_counted_once(self):
        got = self.read("metric_daily", {"metric": "step_count",
                                         "from": "2026-11-04", "to": "2026-11-04"})
        # Flat sum would be 2100. Richest source alone would be 1100.
        self.assertEqual(got["days"], {"2026-11-04": 1300})

    def test_steps_after_midnight_land_on_the_phones_day(self):
        got = self.read("metric_daily", {"metric": "step_count",
                                         "from": "2026-11-05", "to": "2026-11-05"})
        self.assertEqual(got["days"], {"2026-11-05": 450})

    def test_steps_the_phones_own_day_value_wins(self):
        got = self.read("metric_daily", {"metric": "step_count",
                                         "from": "2026-11-06", "to": "2026-11-06"})
        self.assertEqual(got["days"], {"2026-11-06": 9876})

    def test_steps_default_lookback_reaches_yesterday(self):
        got = self.read("metric_daily", {"metric": "step_count", "days": 3})
        self.assertEqual(got["days"].get(YESTERDAY), 4321)
        self.assertNotIn("2026-11-03", got["days"])

    def test_steps_single_records_carry_local_time_and_no_device_name(self):
        result = ask(self.rig, "metric_samples", {
            "metric": "step_count", "from": "2026-11-04", "to": "2026-11-04"})
        rows = data_of(result)
        self.assertEqual(sorted(r["value"] for r in rows), [300, 800, 1000])
        starts = [r["start"] for r in rows]
        self.assertEqual(starts, sorted(starts, reverse=True), "newest first")
        self.assertIn("2026-11-04 10:00:00 +0100", starts)
        self.assertEqual({r["source"] for r in rows}, {"Apple Watch", "iPhone"})
        self.assertNotIn("Fixture", result["content"][0]["text"])

    def test_steps_from_garmin_stay_their_own_metric(self):
        result = ask(self.rig, "metric_daily", {
            "metric": "garmin_steps", "from": "2026-11-04", "to": "2026-11-04"})
        self.assertEqual(data_of(result),
                         {"metric": "garmin_steps", "unit": "count", "days": {"2026-11-04": 9050}})
        self.assertIn(self.ms.GARMIN_AI_LINE, texts(result)[-1])
        self.assertEqual(len(result["content"]), 2)
        refused = error_of(ask(self.rig, "metric_samples", {
            "metric": "garmin_steps", "from": "2026-11-04", "to": "2026-11-04"}))
        self.assertIn("metric_daily", refused)

    # units

    def test_units_list_metrics_names_unit_and_covered_days(self):
        rows = {r["key"]: r for r in self.read("list_metrics", {})}
        steps = rows["step_count"]
        self.assertEqual((steps["unit"], steps["first_day"], steps["latest_day"]),
                         ("count", "2026-11-03", YESTERDAY))
        self.assertGreaterEqual(steps["records"], len(STEPS))
        mass = rows["body_mass"]
        self.assertEqual((mass["unit"], mass["records"], mass["first_day"],
                          mass["latest_day"]), ("kg", 2, "2026-11-03", "2026-11-07"))
        garmin = rows["garmin_steps"]
        self.assertEqual((garmin["unit"], garmin["records"]), ("count", 1))

    def test_units_sparse_weight_is_not_filled_in(self):
        got = self.read("metric_daily", {"metric": "body_mass",
                                         "from": "2026-11-01", "to": "2026-11-08"})
        self.assertEqual(got["days"], {"2026-11-03": 81.4, "2026-11-07": 80.9})
        result = ask(self.rig, "metric_samples", {
            "metric": "body_mass", "from": "2026-11-03", "to": "2026-11-03"})
        rows = data_of(result)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 81.4)
        self.assertEqual(rows[0]["start"], "2026-11-03 07:15:00 +0100")
        self.assertNotIn(SCALE, result["content"][0]["text"],
                         "a device name the user chose is not sent to the AI")

    # sleep

    def test_sleep_sparse_history_lists_only_recorded_nights(self):
        nights = self.read("sleep_log", {"from": "2026-11-01", "to": "2026-11-08"})
        self.assertEqual([n["night"] for n in nights], ["2026-11-03", "2026-11-07"])
        first, second = nights
        self.assertEqual(first, {
            "night": "2026-11-03", "bedtime": "2026-11-02 23:10",
            "wake": "2026-11-03 06:10", "asleep_hours": 6.83,
            "stages_min": {"awake": 10, "core": 260, "deep": 60, "rem": 90}})
        # Two devices on one night: 7 h, not 13 h. The nap adds 40 minutes.
        self.assertEqual(second["bedtime"], "2026-11-06 23:00")
        self.assertEqual(second["wake"], "2026-11-07 06:00")
        self.assertEqual(second["night_hours"], 7.0)
        self.assertEqual(second["asleep_hours"], 7.67)
        self.assertEqual(second["naps"], [{"start": "2026-11-07 14:00",
                                           "end": "2026-11-07 14:40", "hours": 0.67}])
        self.assertEqual(second["stages_min"], {"core": 460})
        self.assertNotIn("nap_only", second)

    def test_sleep_window_without_data_is_an_empty_list_not_an_error(self):
        result = ask(self.rig, "sleep_log", {"from": "2026-11-04", "to": "2026-11-05"})
        self.assertEqual(data_of(result), [])
        self.assertEqual(result["content"][0]["text"], "[]")

    def test_sleep_one_calendar_date(self):
        nights = self.read("sleep_log", {"from": "2026-11-03", "to": "2026-11-03"})
        self.assertEqual([(n["night"], n["asleep_hours"]) for n in nights],
                         [("2026-11-03", 6.83)])

    def test_summary_table_agrees_with_the_single_reads(self):
        got = self.read("health_summary", {"from": "2026-11-03", "to": "2026-11-07"})
        self.assertEqual(got["step_count"], {
            "2026-11-03": 7100, "2026-11-04": 1300, "2026-11-05": 450,
            "2026-11-06": 9876})
        self.assertEqual(got["sleep_hours"], {"2026-11-03": 6.83, "2026-11-07": 7.67})

    # workouts

    def test_workouts_overlapping_garmin_copies_are_one_workout(self):
        result = ask(self.rig, "workouts", {"from": "2026-11-04", "to": "2026-11-06"})
        rows = data_of(result)
        starts = [r["start"] for r in rows]
        self.assertEqual(starts, ["2026-11-06 06:35:00 +0100", "2026-11-06 06:00:00 +0100",
                                  "2026-11-05 17:00:00 +0100", "2026-11-04 07:00:00 +0100"])
        run_b, run_a, ride, run = rows
        self.assertEqual((run["activity"], run["duration"], run["unit"], run["source"]),
                         ("HKWorkoutActivityTypeRunning", 45, "min", "Apple Watch"))
        self.assertEqual(run["end"], "2026-11-04 07:45:00 +0100")
        self.assertEqual((ride["activity"], ride["duration"], ride["source"]),
                         ("HKWorkoutActivityTypeCycling", 60, GARMIN_BIKE))
        self.assertEqual([(r["duration"], r["source"]) for r in (run_a, run_b)],
                         [(30, GARMIN_RUN), (25, GARMIN_RUN)])
        # Garmin's sentence rides beside the data, never inside it.
        self.assertEqual(len(result["content"]), 2)
        self.assertIn(self.ms.GARMIN_AI_LINE, result["content"][1]["text"])
        self.assertNotIn(self.ms.GARMIN_AI_LINE, result["content"][0]["text"])

    def test_workouts_without_garmin_data_carry_no_garmin_sentence(self):
        result = ask(self.rig, "workouts", {"from": "2026-11-04", "to": "2026-11-04"})
        rows = data_of(result)
        self.assertEqual([r["source"] for r in rows], ["Apple Watch"])
        self.assertEqual(len(result["content"]), 1)

    # strict JSON

    def test_json_an_infinite_value_from_the_phone_never_reaches_the_client(self):
        got = self.read("metric_daily", {"metric": "step_count",
                                         "from": "2026-11-09", "to": "2026-11-09"})
        self.assertEqual(got["days"], {"2026-11-09": 640})
        rows = self.read("workouts", {"from": "2026-11-09", "to": "2026-11-09"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["activity"], "HKWorkoutActivityTypeHiking")
        self.assertIsNone(rows[0].get("duration"))
        self.read("metric_samples", {"metric": "step_count",
                                     "from": "2026-11-09", "to": "2026-11-09"})

    def test_json_every_listed_read_answers_on_a_sparse_mirror(self):
        window = {"from": "2026-11-01", "to": "2026-11-08"}
        special = {"metric_daily": {"metric": "step_count", **window},
                   "metric_samples": {"metric": "step_count", **window}}
        for name, tool in sorted(listed(self.rig).items()):
            args = special.get(name)
            if args is None:
                if tool["inputSchema"].get("required"):
                    continue
                args = {}
            with self.subTest(tool=name):
                payload = self.read(name, args)
                self.assertIsInstance(payload, (dict, list))

    def test_json_model_ready_reads_hold_up_on_sparse_history(self):
        brief = self.read("daily_brief", {"day": "2026-11-07"})
        self.assertEqual(brief["day"], "2026-11-07")
        base = self.read("baselines", {"metrics": ["step_count", "sleep_hours"],
                                       "day": "2026-11-07"})
        self.assertEqual(base["day"], "2026-11-07")
        changed = self.read("what_changed", {"days": 7, "day": "2026-11-09"})
        self.assertIsInstance(changed, dict)
        quality = self.read("data_quality", {"days": 14})
        self.assertTrue(quality.get("last_sync"))

    # dates

    def test_dates_bad_ranges_are_refused_in_words(self):
        for args, needle in (
                ({"from": "2026-11-08", "to": "2026-11-01"}, "from must not be after to"),
                ({"from": "2026-01-01", "to": "2026-11-08"}, "at most 90 days apart"),
                ({"from": "11/04/2026", "to": "2026-11-08"}, ""),
                ({"from": "2026-02-30", "to": "2026-03-02"}, "")):
            with self.subTest(args=args):
                text = error_of(ask(self.rig, "sleep_log", args))
                self.assertIn(needle, text)
                self.assertNotIn("Traceback", text)

    def test_errors_unknown_metric_tool_and_method(self):
        text = error_of(ask(self.rig, "metric_daily", {"metric": "blood_glucose"}))
        self.assertIn("unknown metric", text)
        self.assertIn("list_metrics", text)
        status, _, body = self.rig.rpc("tools/call", {"name": "steps_please",
                                                      "arguments": {}})
        self.assertEqual(status, 200)
        self.assertIn("unknown tool", error_of(body["result"]))
        status, _, body = self.rig.rpc("tools/call", {"name": "workouts",
                                                      "arguments": ["2026-11-04"]})
        self.assertIn("arguments must be an object", error_of(body["result"]))
        status, _, body = self.rig.rpc("tools/destroy")
        self.assertEqual((status, body["error"]["code"]), (200, -32601))
        status, _, raw = self.rig.http(
            "POST", "/mcp", [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
            self.rig.bearer())
        self.assertEqual((status, strict(raw)["error"]["code"]), (400, -32600))

    # auth

    def test_auth_tokens_are_separate_and_never_echoed(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        plain = {"Content-Type": "application/json"}
        for name, headers in (
                ("no token", plain),
                ("wrong token", self.rig.bearer("x" + self.rig.mcp)),
                ("the phone's token", self.rig.bearer(self.rig.app))):
            with self.subTest(case=name):
                status, _, raw = self.rig.http("POST", "/mcp", ping, headers)
                self.assertEqual(status, 401)
                self.assertIn("error", strict(raw))
                self.assertNotIn(self.rig.mcp.encode(), raw)
        status, _, _ = self.rig.http(
            "POST", "/ingest", {"stream": "step_count", "added": []},
            {"X-HealthBridge-Token": self.rig.mcp, "Content-Type": "application/json"})
        self.assertEqual(status, 401, "the AI's token must not push data")
        status, _, body = self.rig.rpc("ping")
        self.assertEqual((status, body["result"]), (200, {}))

    def test_auth_get_mcp_is_405_not_401(self):
        status, headers, _ = self.rig.http("GET", "/mcp", None, self.rig.bearer())
        self.assertEqual(status, 405)
        self.assertEqual(headers.get("allow"), "POST")

    def test_auth_is_checked_before_the_body(self):
        s = socket.create_connection(("127.0.0.1", self.rig.port), timeout=3)
        try:
            s.sendall(b"POST /mcp HTTP/1.1\r\nHost: fixture\r\n"
                      b"Content-Type: application/json\r\n"
                      b"Content-Length: 1048576\r\n\r\n")
            try:
                head = s.recv(64)
            except socket.timeout:
                head = b""
        finally:
            s.close()
        self.assertTrue(head.startswith(b"HTTP/1.1 401"),
                        "a caller without a token waits on a body nobody should read")


    def test_auth_phone_token_is_checked_before_the_body(self):
        s = socket.create_connection(("127.0.0.1", self.rig.port), timeout=3)
        try:
            s.sendall(b"POST /ingest HTTP/1.1\r\nHost: fixture\r\n"
                      b"Content-Type: application/json\r\n"
                      b"Content-Length: 1048576\r\n\r\n")
            try:
                head = s.recv(64)
            except socket.timeout:
                head = b""
        finally:
            s.close()
        self.assertTrue(head.startswith(b"HTTP/1.1 401"))

    # compressed bodies

    @staticmethod
    def packed(data, encoding):
        wbits = {"deflate": -15, "zlib": 15, "gzip": 31}[encoding]
        c = zlib.compressobj(6, zlib.DEFLATED, wbits)
        return c.compress(data) + c.flush()

    def app_headers(self, encoding=None, token=None):
        headers = {"X-HealthBridge-Token": token or self.rig.app,
                   "Content-Type": "application/json"}
        if encoding:
            headers["Content-Encoding"] = encoding
        return headers

    def test_compression_every_advertised_encoding_is_read(self):
        status, _, raw = self.rig.http("POST", "/ping", "{}", self.app_headers())
        reply = strict(raw)
        self.assertEqual(status, 200)
        self.assertEqual((reply["status"], reply["server"]), ("ok", "marrow"))
        self.assertEqual(reply["version"], self.ms.__version__)
        self.assertEqual(reply["accepts"], ["deflate", "gzip"])
        # A sample the mirror already holds: the push changes no read.
        body = json.dumps({"stream": "step_count", "tz_offset_seconds": TZ,
                           "added": [STEPS[0]]}).encode()
        for encoding in reply["accepts"] + ["zlib"]:
            with self.subTest(encoding=encoding):
                status, _, raw = self.rig.http(
                    "POST", "/ingest", self.packed(body, encoding),
                    self.app_headers(encoding))
                self.assertEqual(status, 200, raw[:200])
                self.assertIn("added", strict(raw))
                status, _, raw = self.rig.http(
                    "POST", "/ping", self.packed(b"{}", encoding),
                    self.app_headers(encoding))
                self.assertEqual(status, 200, raw[:200])
        got = self.read("metric_daily", {"metric": "step_count",
                                         "from": "2026-11-03", "to": "2026-11-03"})
        self.assertEqual(got["days"], {"2026-11-03": 7100})
        ping = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode()
        status, _, raw = self.rig.http(
            "POST", "/mcp", self.packed(ping, "gzip"),
            dict(self.rig.bearer(), **{"Content-Encoding": "gzip"}))
        self.assertEqual((status, strict(raw).get("result")), (200, {}))

    def test_compression_limits_and_refusals(self):
        bomb = self.packed(b" " * (256 * 1024), "deflate")
        fits = self.packed(b"{}" + b" " * 1024, "deflate")
        keep = self.ms.MAX_BODY
        self.ms.MAX_BODY = 64 * 1024      # the handler reads it per request
        try:
            over = [self.rig.http("POST", "/ingest", bomb, self.app_headers("deflate")),
                    self.rig.http("POST", "/mcp", bomb, dict(
                        self.rig.bearer(), **{"Content-Encoding": "deflate"}))]
            under = self.rig.http("POST", "/ping", fits, self.app_headers("deflate"))
        finally:
            self.ms.MAX_BODY = keep
        for status, _, raw in over:
            self.assertEqual(status, 400)
            self.assertEqual(strict(raw), {"error": "body did not inflate"})
        self.assertEqual(under[0], 200)
        for name, body, encoding, want in (
                ("cut short", self.packed(b"{}" * 400, "deflate")[:-3], "deflate", 400),
                ("not compressed", b"{}", "gzip", 400),
                ("unknown encoding", b"{}", "br", 415),
                ("identity", b"{}", "identity", 200)):
            with self.subTest(case=name):
                status, _, raw = self.rig.http("POST", "/ping", body,
                                               self.app_headers(encoding))
                self.assertEqual(status, want, raw[:200])
        status, _, raw = self.rig.http(
            "POST", "/ingest", bomb, self.app_headers("deflate", "x" + self.rig.app))
        self.assertEqual(status, 401, "no token, nothing inflated")


class PackageDialogue(DialogueCases, unittest.TestCase):
    KEY = "package"


if __name__ == "__main__":
    unittest.main(verbosity=2)
