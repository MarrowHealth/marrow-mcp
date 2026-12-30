"""Offline MCP checks for both server trees using only temporary data."""
import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT if (ROOT / "marrow_server.py").exists() else ROOT / "server/selfhost"))
import marrow_server as ms


class Reliability(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.m = ms.Mirror(Path(tmp.name))
        self.addCleanup(self.m.conn.close)
        with patch.dict(os.environ, MARROW_MCP_COUNT_UNTIL=str(int(time.time()) + 120)):
            self.counts = ms.McpCounts()
        handler = ms.make_handler(self.m, "fixture", "fixture", {}, counts=self.counts)
        self.h = handler.__new__(handler)
        self.h._json = lambda status, msg: msg["result"]

    def rpc(self, method, **params):
        return self.h.mcp(json.dumps(dict(id=1, method=method, params=params)).encode())

    def call(self, name, **arguments):
        return self.rpc("tools/call", name=name, arguments=arguments)

    def test_metrics(self):
        today = self.m.today()
        for name, hk in (("step_count", "StepCount"), ("body_mass", "BodyMass"),
                         ("heart_rate_variability_s_d_n_n", "HeartRateVariabilitySDNN"),
                         ("active_energy_burned", "ActiveEnergyBurned"),
                         ("resting_heart_rate", "RestingHeartRate")):
            self.m.ingest(dict(stream=name, hk_type="HKQuantityTypeIdentifier" + hk,
                               tz_offset_seconds=0, added=[dict(uuid="test-" + hk, value=60,
                               start=today+"T01:00:00Z", end=today+"T01:10:00Z")]))
        for key, exact in ms._METRIC_ALIASES.items():
            for tool in ("metric_daily", "metric_samples"):
                ref = self.call(tool, metric=exact)
                self.assertFalse(ref["isError"], exact)
                self.assertTrue(json.loads(ref["content"][0]["text"]))
                self.assertEqual(ref, self.call(tool, metric=key.upper()), key)
        self.assertEqual(self.call("baselines", metrics=["steps", "HRV", "weight"]),
                         self.call("baselines", metrics=["step_count", "heart_rate_variability_s_d_n_n", "body_mass"]))
        for name in ["log_meal", "edit_entry", "set_targets", "log_insulin"]:
            args = dict(metric="steps", weight=50)
            self.assertIs(ms.metric_arguments(name, args), args)
        self.assertEqual(ms.canonical_metric("garmin_stress_avg"), "garmin_stress_avg")
        self.assertIn("sleep_log", self.call("metric_samples", metric="sleep_hours")["content"][0]["text"])
        self.assertEqual(ms.refusal_reason(ValueError(ms.WB_QUEUE_FULL)), "queue_full")
        self.assertEqual(ms.refusal_reason(ValueError(ms.WB_HOURLY)), "rate_limit")
        self.assertEqual(ms.refusal_reason(ValueError("nothing is here yet for demo")), "sync_pending")
        self.assertEqual(ms.refusal_reason(RuntimeError("private-canary")), "server_error")
        self.assertTrue(self.call("metric_daily", metric="calories")["isError"])

    def test_write_and_count(self):
        def names():
            return {x["name"] for x in self.rpc("tools/list")["tools"]}
        self.assertFalse(names() & ms.WRITE_TOOL_NAMES)
        self.assertIn(ms.READ_ONLY_HINT, self.rpc("initialize")["instructions"])
        self.assertIn("Do not retry", self.call("log_water", ml=100)["content"][0]["text"])
        self.m.set_device({"write_enabled": True, "kinds": ["water"]})
        self.assertIn("log_water", names())
        self.assertNotIn("log_insulin", names())
        self.assertFalse(self.call("log_water", ml=100)["isError"])
        # Model a completed first sync when testing an unknown spelling.
        with patch.object(self.m, "copy_note", return_value=None, create=True):
            self.assertTrue(self.call("metric_daily", metric="synthetic-canary")["isError"])
        self.assertTrue(self.call("health_summary", **{"from":"2025-01-01", "to":"2025-03-01"})["isError"])
        rows = self.counts.snapshot()["reliability"]
        self.assertEqual({r["reason"]: r["count"] for r in rows},
                         dict(unknown_metric=1, date_range=1, writes_off=1, ok=1))
        self.assertNotIn("synthetic-canary", json.dumps(rows))
        self.assertNotIn("log_water", json.dumps(rows))

    def test_cutoff_and_privacy(self):
        with patch.object(ms.time, "time", return_value=999):
            for invalid in ("", "0", "998", "junk", str(999 + 72 * 3600 + 1)):
                with patch.dict(os.environ, MARROW_MCP_COUNT_UNTIL=invalid):
                    self.assertIsNone(ms.ReliabilityWindow.configured())
            w = ms.ReliabilityWindow(1000)
            w.note("test-private")
            w.note("ok", "test-private")
            w.note("ok")
        with patch.object(ms.time, "time", return_value=1000):
            w.note("ok")
        self.assertEqual(w.snapshot(), [dict(utc_day="1970-01-01", group="local", reason="ok", count=1)])
        w = ms.ReliabilityWindow(time.time()+100)
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(w.note, ["ok"]*300))
        self.assertEqual(w.snapshot()[0]["count"], 300)


if __name__ == "__main__":
    unittest.main()
