#!/usr/bin/env python3
"""data_quality windows end today: future-dated rows are not coverage.

A phone clock that ran ahead can sync rows dated after today. They are
kept in the mirror (latest_day still names them), but they must not
count toward the last `days` days: one day of steps today plus twenty
future days read as 150% coverage of a 14-day window.

    python3 -m unittest tests.test_data_quality_future -v
    (or from the tests directory: python3 -m unittest test_data_quality_future)
"""
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import marrow_server as ms  # noqa: E402

PHONE_NOW = datetime(2026, 12, 20, 12, 0)
OFFSET = 3600


class FutureDatedRows(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="marrow-future-")
        self.mirror = ms.Mirror(Path(self.tmp) / "data")
        clock = mock.patch.object(ms.Mirror, "local_now",
                                  return_value=PHONE_NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def tearDown(self):
        self.mirror.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def push_steps(self, first, count):
        added = []
        for i in range(count):
            day = (first + timedelta(days=i)).isoformat()
            added.append({"uuid": f"step-{day}", "stage": "x",
                          "start": f"{day}T06:00:00Z",
                          "end": f"{day}T06:10:00Z",
                          "value": 100, "unit": "count",
                          "source": "Apple Watch"})
        self.mirror.ingest({"stream": "step_count",
                            "tz_offset_seconds": OFFSET,
                            "added": added, "deleted": []})

    def quality(self, days=14):
        return ms.call_tool(self.mirror, "data_quality", {"days": days})

    def test_future_days_do_not_inflate_metric_coverage(self):
        # Today plus twenty future days, nothing before today.
        self.push_steps(date(2026, 12, 20), 21)
        steps = [m for m in self.quality()["metrics"]
                 if m["key"] == "step_count"][0]
        self.assertEqual(steps["days_with_data"], 1)
        self.assertEqual(steps["coverage_pct"], 7)
        # The future rows are still in the mirror and named as such.
        self.assertEqual(steps["latest_day"], "2027-01-09")

    def test_future_diary_and_workout_do_not_count_in_window(self):
        self.mirror.ingest({
            "stream": "diary_day", "day": "2026-12-25",
            "tz_offset_seconds": OFFSET,
            "entries": [{"id": "future-meal", "meal": "lunch",
                         "name": "Test", "kcal": 500}]})
        self.mirror.ingest({
            "stream": "workout", "tz_offset_seconds": OFFSET,
            "added": [{"uuid": "future-run", "stage": "Running",
                       "start": "2026-12-25T06:00:00Z",
                       "end": "2026-12-25T06:45:00Z",
                       "source": "Apple Watch", "value": 45,
                       "unit": "min"}],
            "deleted": []})
        quality = self.quality()
        self.assertEqual(quality["diary"]["days_logged"], 0)
        self.assertEqual(quality["diary"]["coverage_pct"], 0)
        self.assertEqual(quality["training"]["workouts"], 0)


if __name__ == "__main__":
    unittest.main()
