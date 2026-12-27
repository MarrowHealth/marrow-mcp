"""Daily activity read costs and results, with synthetic data only.

Run in either server checkout with python3 tests/activity_reads_check.py.
"""
import random
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "server/selfhost"), str(ROOT)]
import marrow_server as ms

STEPS = ms.KEYMAP["step_count"][0]
DAY = "2026-12-01"


class ActivityReads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.m = self.new(Path(tmp.name) / "one")

    def new(self, directory):
        m = ms.Mirror(directory)
        self.addCleanup(m.conn.close)
        return m

    def records(self, rows, kind=STEPS):
        self.m.conn.executemany(
            "INSERT INTO records(type,day,source_name,num,zoned_start_us,start_date) "
            "VALUES(?,?,?,?,?,?)", ((kind, *row) for row in rows))

    def read(self, kind=STEPS, lo=DAY, hi="2026-12-31"):
        return self.m.daily(kind, 31, lo, hi)

    def test_verified_and_exact_days_skip_decoding(self):
        # Verified zero, verified-only day, exact single source incl. unnamed,
        # silent gap, invalid verified value that must fall back to raw.
        self.records([(DAY, "watch", 2.5, 0, None), (DAY, "phone", 3, 1, None),
                      ("2026-12-02", "", 4, 0, None), ("2026-12-02", None, 5, 1, None),
                      ("2026-12-05", "ring", 0, 9, None),
                      ("2026-12-06", "ring", float("inf"), 5, None)])
        self.m.conn.executemany("INSERT INTO daily_verified(type, day, value) VALUES('step_count',?,?)",
                                [(DAY, 0), ("2026-12-04", 42), ("2026-12-05", float("inf"))])
        seen = []
        self.m.conn.set_trace_callback(seen.append)
        with patch.object(ms, "larger_amount", side_effect=AssertionError("decoded exact day")):
            self.assertEqual(self.read(), [(DAY, 0), ("2026-12-02", 9), ("2026-12-04", 42),
                                           ("2026-12-05", 0)])
            self.assertEqual(self.read(hi=DAY), [(DAY, 0)])
        self.assertFalse(any("start_date" in s.lower() and "from records" in s.lower() for s in seen))

    def test_fallback_preserves_interval_rules(self):
        stamp = DAY + " 12:00:00 +0000"
        # Old times, fractions, very large and negative numbers, different
        # sources and malformed legacy rows must never take a plain SQL sum.
        for values in [
            [("watch", 9, None, stamp), ("watch", 1000, None, "bad")],
            [("watch", 1.5, 0, None)], [("watch", -4, 0, None)],
            [("watch", 10**13, 0, None)],
            [("watch", 40, 0, None), ("phone", 40, 0, None)],
        ]:
            self.m.conn.execute("DELETE FROM records")
            self.records([(DAY, *r) for r in values])
            expected = ms.larger_amount([(s, 0, 0, n) for s, n, _, date in values if date != "bad"])
            with patch.object(ms, "larger_amount", wraps=ms.larger_amount) as calc:
                self.assertEqual(self.read(), [(DAY, expected)])
                calc.assert_called_once()
        self.m.conn.execute("DELETE FROM records")
        self.records([(DAY, "watch", 100, None, "bad")])
        self.assertEqual(self.read(), [])

    def test_mixed_windows_match_streaming_reference(self):
        rng = random.Random(419)
        kinds = sorted(t for t in ms.CUMULATIVE_TYPES if ms.counts_larger(t))
        self.assertIn(STEPS, kinds)
        for kind in kinds:
            for i in range(1, 13):
                day = f"2026-12-{i:02d}"
                for j in range(i * 2):
                    zone = None if i % 4 == 0 else rng.randrange(10) * 1000000
                    source = rng.choice(["ring", "watch", "phone"]) if i % 3 == 0 else "watch"
                    num = rng.randrange(50) if i % 5 else rng.random()
                    self.m.conn.execute(
                        "INSERT INTO records(type,day,source_name,num,zoned_start_us,zoned_end_us,"
                        "start_date,end_date) VALUES(?,?,?,?,?,?,?,?)",
                        (kind, day, source, num, zone, zone + 180000000 if zone is not None else None,
                         day + " 01:35:00 -0400", day + " 01:40:00 -0400"))
                if i % 7 == 0:
                    key = sorted(ms.app_keys(kind))[0]
                    self.m.conn.execute("INSERT INTO daily_verified(type,day,value) VALUES(?,?,?)",
                                        (key, day, 0))
            for low in range(1, 14):
                lo, hi = f"2026-12-{low:02d}", f"2026-12-{min(low+5, 13):02d}"
                verified = self.m.verified(kind, lo, hi)
                rows = self.m.conn.execute(
                    "SELECT day,source_name,start_date,end_date,num,zoned_start_us,zoned_end_us "
                    "FROM records WHERE type=? AND day BETWEEN ? AND ? ORDER BY day", (kind, lo, hi))
                parts = ((day, src, a / 1e6 if a is not None else ms._epoch(start),
                          b / 1e6 if b is not None else ms._epoch(end), n)
                         for day, src, start, end, n, a, b in rows if day not in verified)
                expected = sorted([*ms.activity_totals(parts), *verified.items()])
                self.assertEqual(self.read(kind, lo, hi), expected, (kind, lo, hi))

    def test_long_windows_skip_verified_days_and_bound_queries(self):
        days = [str(date.fromisoformat(DAY) + timedelta(days=i)) for i in range(401)]
        self.records((d, "ring", 5.5, 0, None) for d in days)
        self.m.conn.executemany("INSERT INTO daily_verified(type, day, value) VALUES('step_count',?,?)",
                                [(d, 1) for d in days[::7]])
        seen = []
        self.m.conn.set_trace_callback(seen.append)
        self.assertEqual(self.read(hi=days[-1]), [(d, 1 if i % 7 == 0 else 5.5)
                                                for i, d in enumerate(days)])
        self.assertLess(sum("from records" in q.lower() for q in seen), 12)

    def test_fetch_gate_timeout_and_exception_release(self):
        # A stalled disk read in another copy must not stop this one.
        self.records([(DAY, "watch", 1.5, 0, None)] * 1100)
        with ThreadPoolExecutor(1) as pool:
            with ms._interval_fetch:
                self.assertEqual(pool.submit(self.read).result(2), [(DAY, 1650)])
        cursor, busy = Mock(), Mock()
        cursor.fetchmany.side_effect = [range(512), range(512), []]
        busy.acquire.return_value = False
        with patch.object(ms, "_interval_fetch", busy):
            self.assertEqual(len(list(ms._interval_batches(cursor))), 1024)
        waits = [c.kwargs["timeout"] for c in busy.acquire.call_args_list]
        self.assertTrue(0 < waits[0] <= 0.25)
        self.assertEqual(waits[1:], [0, 0])
        busy.release.assert_not_called()
        with self.assertRaises(RuntimeError):
            cursor = Mock()
            cursor.fetchmany.side_effect = RuntimeError("test interruption")
            list(ms._interval_batches(cursor))
        self.assertFalse(ms._interval_fetch.locked())

    def test_replay_change_delete_reopen(self):
        msg = {"stream": "step_count", "hk_type": STEPS, "added": [
            {"uuid": "sample", "value": 123, "start": DAY + "T01:00:00+00:00",
             "end": DAY + "T01:01:00+00:00", "tz_offset_seconds": 0,
             "end_tz_offset_seconds": 0, "unit": "count", "source": "test watch"}]}
        for value in [123, 123, 321]:
            msg["added"][0]["value"] = value
            self.m.ingest(msg)
            self.assertEqual(self.read(), [(DAY, value)])
        for override in (0, 77, None):
            self.m.ingest({"stream": "daily_series", "type": "step_count",
                           "days": {DAY: override} if override is not None else {},
                           "deleted": [DAY] if override is None else []})
            self.assertEqual(self.read(), [(DAY, 321 if override is None else override)])
        directory = self.m.db_path.parent
        self.m.conn.close()
        self.m = self.new(directory)
        self.assertEqual(self.read(), [(DAY, 321)])
        self.m.ingest({"stream": "step_count", "hk_type": STEPS, "deleted": ["sample"], "added": []})
        self.assertEqual(self.read(), [])

    def test_unrelated_read_does_not_wait_for_another_calculation(self):
        self.records([(DAY, "watch", 6, 0, None), (DAY, "phone", 6, 0, None)])
        other = self.new(self.m.db_path.parent.parent / "two")
        other.conn.execute("INSERT INTO records(type,day,num,start_date) VALUES(?,?,?,?)",
                           (STEPS, DAY, 89, DAY + " 01:00:00 +0000"))
        started, resume = threading.Event(), threading.Event()
        original = ms.larger_amount

        def pause(parts):
            if parts[0][-1] == 6:
                started.set()
                self.assertTrue(resume.wait(5))
            return original(parts)

        with patch.object(ms, "larger_amount", pause), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.read)
            try:
                self.assertTrue(started.wait(2))
                second = pool.submit(other.daily, STEPS, 1, DAY, DAY)
                self.assertEqual(second.result(2), [(DAY, 89)])
            finally:
                resume.set()
            self.assertEqual(first.result(2), [(DAY, 6)])


if __name__ == "__main__":
    unittest.main()
