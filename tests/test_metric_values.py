#!/usr/bin/env python3
"""Non-finite metric values, in the standalone package. Made-up data only, a temp folder per test, loopback only.

    python3 tests/test_metric_values.py
"""
import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "marrow_server.py"

RHR = "HKQuantityTypeIdentifierRestingHeartRate"
STEPS = "HKQuantityTypeIdentifierStepCount"
INF = float("inf")


def load(path, name):
    """Each server file under its own module name, so both can be loaded."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(path.parent))
    return mod


def day(back):
    """A recent day, so the 400 day window always holds it."""
    return (datetime.now(timezone.utc).date() - timedelta(days=back)).isoformat()


D1, D2, D3, D4, D5 = day(6), day(5), day(4), day(3), day(2)


class MetricValues:
    path = None
    name = None

    def setUp(self):
        self.ms = load(self.path, self.name)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        self.app = self.ms.load_token(d / ".app-token")
        mcp = self.ms.load_token(d / ".mcp-token")
        self.mirror = self.ms.Mirror(d)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.ms.make_handler(
            self.mirror, self.app, mcp,
            {"url": "http://127.0.0.1", "token": self.app, "name": "t"}))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.mirror.conn.close()

    # The body is sent as text: Infinity, NaN and 1e999 are not JSON that
    # json.dumps writes, but the server's parser reads them.
    def ingest(self, body):
        c = HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.request("POST", "/ingest", body=body, headers={
            "X-HealthBridge-Token": self.app, "Content-Type": "application/json"})
        r = c.getresponse()
        out = r.read()
        c.close()
        self.assertEqual(r.status, 200, out)
        return json.loads(out)

    def sample(self, uuid, on, raw, hk=RHR, stream="resting_hr", hour=10):
        return self.ingest(
            '{"stream":"%s","hk_type":"%s","tz_offset_seconds":0,"added":'
            '[{"uuid":"%s","start":"%sT%02d:00:00Z","end":"%sT%02d:10:00Z","value":%s}]}'
            % (stream, hk, uuid, on, hour, on, hour, raw))

    def series(self, days_text):
        return self.ingest('{"stream":"daily_series","type":"resting_heart_rate",'
                           '"days":{%s}}' % days_text)

    def daily(self):
        out = self.ms.call_tool(self.mirror, "metric_daily",
                                {"metric": "resting_heart_rate", "days": 400})
        json.dumps(out, allow_nan=False)
        return out["days"]

    def spoil(self, uuid, value):
        """Turn a stored sample into what a mirror from before the fix holds."""
        cur = self.mirror.conn.execute(
            "UPDATE records SET num=?, value=? WHERE uuid=?", (value, repr(value), uuid))
        self.mirror.conn.commit()
        self.assertEqual(cur.rowcount, 1, "fixture row not found: " + uuid)

    def spoil_day(self, on, value):
        cur = self.mirror.conn.execute(
            "UPDATE daily_verified SET value=? WHERE day=?", (value, on))
        self.mirror.conn.commit()
        self.assertEqual(cur.rowcount, 1, "fixture day not found: " + on)

    def test_new_non_finite_values_are_left_out(self):
        for i, raw in enumerate(("1e999", "Infinity", "-Infinity", "NaN", "9"*500)):
            self.assertEqual(self.sample("bad-%d" % i, D2, raw)["ignored"], 1, raw)
        self.assertEqual(self.sample("good", D2, "61")["added"], 1)
        out = self.series('"%s":Infinity,"%s":-Infinity,"%s":NaN,"%s":60' % (D1, D4, D5, D3))
        self.assertEqual((out["added"], out["ignored"]), (1, 3))
        self.assertEqual(self.daily(), {D2: 61.0, D3: 60.0})
        samples = self.ms.call_tool(self.mirror, "metric_samples",
                                    {"metric": "resting_heart_rate", "days": 400})
        json.dumps(samples, allow_nan=False)
        self.assertEqual([s["value"] for s in samples], [61.0])
        for table, col in (("records", "num"), ("daily_verified", "value")):
            n = self.mirror.conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {col} IS NOT NULL "
                f"AND NOT ABS({col}) < 1e308").fetchone()[0]
            self.assertEqual(n, 0, table)

    def test_sample_pagination_and_oversize_day(self):
        self.sample("first", D1, "64")
        self.sample("invalid", D3, "72")
        self.spoil("invalid", INF)
        self.sample("invalid2", D4, "73")
        self.spoil("invalid2", float("nan"))
        rows = self.ms.call_tool(self.mirror, "metric_samples",
                                {"metric":"resting_heart_rate","days":400,"limit":1})
        json.dumps(rows, allow_nan=False)
        self.assertEqual([r["value"] for r in rows], [64.0])
        result = self.series('"%s":%s,"%s":59' % (D4, "9"*500, D2))
        self.assertEqual((result["added"],result["ignored"]), (1,1))
        self.assertEqual(self.daily(), {D1:64.0, D2:59.0})

    def test_stored_non_finite_samples_do_not_break_the_day(self):
        for uuid, on, raw in (("a", D2, "50"), ("b", D2, "70"), ("c", D2, "64"),
                              ("d", D4, "58"), ("e", D5, "66")):
            self.assertEqual(self.sample(uuid, on, raw)["added"], 1)
        self.series('"%s":60' % D3)
        self.assertEqual(self.daily(), {D2: 61.333, D3: 60.0, D4: 58.0, D5: 66.0})
        # Infinity and -Infinity on one day average to NULL in SQLite: this
        # is the round(None, 3) case. A lone Infinity averages to Infinity.
        self.spoil("a", INF)
        self.spoil("b", -INF)
        self.spoil("e", INF)
        self.assertEqual(self.daily(), {D2: 64.0, D3: 60.0, D4: 58.0})

    def test_stored_non_finite_day_value_falls_back_to_samples(self):
        self.assertEqual(self.sample("a", D1, "52")["added"], 1)
        self.series('"%s":55,"%s":60,"%s":57' % (D1, D3, D4))
        self.assertEqual(self.daily(), {D1: 55.0, D3: 60.0, D4: 57.0})
        self.spoil_day(D1, INF)
        self.spoil_day(D4, -INF)
        self.assertEqual(self.daily(), {D1: 52.0, D3: 60.0})

    def test_stored_non_finite_sample_does_not_break_a_total(self):
        for uuid, raw, hour in (("s1", "1000", 8), ("s2", "2000", 10)):
            self.sample(uuid, D2, raw, hk=STEPS, stream="synthetic_steps", hour=hour)
        self.sample("s0", D3, "700", hk=STEPS, stream="synthetic_steps")
        before = dict(self.mirror.daily(STEPS, 400))
        if D2 not in before or D3 not in before:
            self.fail("valid synthetic steps missing")
        self.sample("s3", D2, "500", hk=STEPS, stream="synthetic_steps", hour=12)
        self.sample("s4", D2, "400", hk=STEPS, stream="synthetic_steps", hour=14)
        self.spoil("s3", INF)
        self.spoil("s4", -INF)
        self.assertEqual(dict(self.mirror.daily(STEPS, 400)), before)


class PackageMetricValues(MetricValues, unittest.TestCase):
    path, name = PACKAGE, "marrow_server_package"


if __name__ == "__main__":
    unittest.main()
