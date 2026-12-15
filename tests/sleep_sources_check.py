#!/usr/bin/env python3
"""Sleep nights in the mirror (self-host and Cloud MCP) when more than one
app writes sleep: a watch and a ring recording the same night must read as
one night, not two added together (2026-11-29: 17 h asleep inside
an 8.7 h window). Synthetic records only.

    python3 tests/sleep_sources_check.py
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for where in (ROOT / "server" / "selfhost", ROOT):
    if (where / "marrow_server.py").exists():
        sys.path.insert(0, str(where))
import marrow_server as ms  # noqa: E402

T = "HKCategoryTypeIdentifierSleepAnalysis"
P = "HKCategoryValueSleepAnalysis"
fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  {detail}" if detail and not ok else ""))
    if not ok:
        fails.append(name)


def mirror_with(rows):
    m = ms.Mirror(Path(tempfile.mkdtemp()) / "data")
    for i, (src, start, end, stage) in enumerate(rows):
        m.conn.execute(
            "INSERT INTO records (uuid, type, source_name, start_date, end_date, value, day) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"u{i}", T, src, start + ":00 +0100", end + ":00 +0100", P + stage, start[:10]))
    m.conn.commit()
    return m


def night(m, day="2026-11-29"):
    out = m.sleep(0, floor=day, ceil=day)
    return out[0] if out else None


WATCH = [
    ("Apple Watch", "2026-11-28 23:47", "2026-11-29 01:30", "AsleepCore"),
    ("Apple Watch", "2026-11-29 01:30", "2026-11-29 02:30", "AsleepDeep"),
    ("Apple Watch", "2026-11-29 02:30", "2026-11-29 02:50", "Awake"),
    ("Apple Watch", "2026-11-29 02:50", "2026-11-29 05:00", "AsleepCore"),
    ("Apple Watch", "2026-11-29 05:00", "2026-11-29 07:00", "AsleepREM"),
    ("Apple Watch", "2026-11-29 07:00", "2026-11-29 08:29", "AsleepCore"),
]
RING = [
    ("Oura", "2026-11-28 23:50", "2026-11-29 02:00", "AsleepCore"),
    ("Oura", "2026-11-29 02:00", "2026-11-29 03:00", "AsleepDeep"),
    ("Oura", "2026-11-29 03:00", "2026-11-29 06:00", "AsleepCore"),
    ("Oura", "2026-11-29 06:00", "2026-11-29 08:25", "AsleepREM"),
]

# 1. One source: the night as before.
n = night(mirror_with(WATCH))
check("one source: wake day, bed and wake", n and n["bedtime"] == "2026-11-28 23:47"
      and n["wake"] == "2026-11-29 08:29", str(n))
# 23:47 to 08:29 is 8 h 42 m, the 20 m awake does not count.
check("one source: asleep hours", n and abs(n["asleep_hours"] - (8.7 - 20 / 60)) < 0.02, str(n))
check("one source: stages", n and n["stages_min"] == {"awake": 20, "core": 322, "deep": 60, "rem": 120},
      str(n))

# 2. Watch and ring, same night: one night, never more than the window.
n = night(mirror_with(WATCH + RING))
window_h = 8.7
check("two sources: one night with the full window", n and n["bedtime"] == "2026-11-28 23:47"
      and n["wake"] == "2026-11-29 08:29", str(n))
check("two sources: asleep hours fit inside the window",
      n and n["asleep_hours"] <= window_h + 0.01, str(n))
# The ring covers the watch's awake gap, so the union is the whole window.
check("two sources: asleep hours are the time either app saw asleep",
      n and abs(n["asleep_hours"] - window_h) < 0.02, str(n))
stage_h = sum(v for k, v in n["stages_min"].items() if k != "awake") / 60 if n else 99
check("two sources: stages from one app, inside the window", stage_h <= window_h + 0.01,
      str(n and n["stages_min"]))
check("two sources: the app with the most sleep gives the stages",
      n and n["stages_min"] == {"core": 310, "deep": 60, "rem": 145}, str(n and n["stages_min"]))

# 3. Order of rows does not matter.
n2 = night(mirror_with(RING + WATCH))
check("two sources: same answer in any order", n2 == n, f"{n2} vs {n}")

# 4. Ring alone before midnight, watch alone after: the gap-free union adds both.
SPLIT = [
    ("Oura", "2026-11-28 23:00", "2026-11-29 02:00", "AsleepCore"),
    ("Apple Watch", "2026-11-29 02:00", "2026-11-29 07:00", "AsleepCore"),
]
n = night(mirror_with(SPLIT))
check("hand-off between apps: both halves count", n and abs(n["asleep_hours"] - 8.0) < 0.01, str(n))

# 5. Naps count toward the day (1.7.8), like the app's DailyMath.sleepSessions.
NIGHT = [("Apple Watch", "2026-11-28 23:00", "2026-11-29 07:00", "AsleepCore")]
n = night(mirror_with(NIGHT + [("Apple Watch", "2026-11-29 14:00", "2026-11-29 14:45", "AsleepCore")]))
check("night + nap: total counts the nap", n and abs(n["asleep_hours"] - 8.75) < 0.01, str(n))
check("night + nap: night alone and the nap listed",
      n and n.get("night_hours") == 8.0 and len(n.get("naps", [])) == 1
      and n["naps"][0]["start"] == "2026-11-29 14:00", str(n))
check("night + nap: bedtime and wake stay the night's",
      n and n["bedtime"] == "2026-11-28 23:00" and n["wake"] == "2026-11-29 07:00", str(n))
check("night + nap: the nap's stage minutes count", n and n["stages_min"].get("core") == 525, str(n))

n = night(mirror_with([("Apple Watch", "2026-11-29 13:00", "2026-11-29 13:40", "AsleepCore")]))
check("nap only: the day counts, marked nap_only",
      n and abs(n["asleep_hours"] - 0.67) < 0.01 and n.get("nap_only") is True
      and n.get("night_hours") == 0.0 and len(n.get("naps", [])) == 1, str(n))

n = night(mirror_with(NIGHT + [("Apple Watch", "2026-11-29 12:00", "2026-11-29 12:30", "AsleepCore"),
                               ("Apple Watch", "2026-11-29 17:00", "2026-11-29 17:20", "AsleepCore")]))
check("two naps: both count", n and abs(n["asleep_hours"] - (8.5 + 20 / 60)) < 0.01
      and len(n.get("naps", [])) == 2, str(n))

n = night(mirror_with(NIGHT + [("Oura", "2026-11-29 06:30", "2026-11-29 07:20", "AsleepCore")]))
check("nap over the night: only its new minutes, no nap of its own",
      n and abs(n["asleep_hours"] - (8 + 20 / 60)) < 0.01 and "naps" not in n, str(n))

n = night(mirror_with(NIGHT + [("Pillow", "2026-11-29 15:00", "2026-11-29 15:30", "AsleepCore"),
                               ("AutoSleep", "2026-11-29 15:05", "2026-11-29 15:35", "AsleepCore")]))
check("nap from a second app (and a third): counted once",
      n and abs(n["asleep_hours"] - (8 + 35 / 60)) < 0.01 and len(n.get("naps", [])) == 1, str(n))

n = night(mirror_with(NIGHT + [("Apple Watch", "2026-11-29 15:00", "2026-11-29 15:10", "AsleepCore")]))
check("a 10 minute blip is not a nap", n and n["asleep_hours"] == 8.0 and "naps" not in n, str(n))

if fails:
    print(f"\nsleep sources: {len(fails)} FAILED")
    sys.exit(1)
print("\nPASS (sleep sources): one night per night, however many apps write sleep")
