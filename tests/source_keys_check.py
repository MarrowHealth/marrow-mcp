#!/usr/bin/env python3
"""Every day value a directly connected source sends has a name here.

The Marrow app sends one value a day per key for sources it reads itself
(Polar, Garmin, Suunto, Nightscout, ...). The server lists and reads such a
key only when its prefix is in SOURCE_KEY_RE, and says where it is from by
SOURCE_BRANDS. A source the app sends and the server does not know is stored
and then invisible to every AI (app 1.7.8: Suunto, Nightscout, Runalyze and
Tredict).

    python3 tests/source_keys_check.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for where in (ROOT / "server" / "selfhost", ROOT):
    if (where / "marrow_server.py").exists():
        sys.path.insert(0, str(where))
import marrow_server as ms  # noqa: E402

failures = 0


def check(name, ok):
    global failures
    if not ok:
        failures += 1
        print(f"  FAIL {name}")


# One real key per source of the app's DirectSources.dailyKeys (1.7.8).
KEYS = ["intervals_ctl", "concept2_meters", "polar_sleep_score", "wahoo_kj",
        "suunto_recovery", "garmin_body_battery", "nightscout_glucose_mean",
        "nightscout_carbs", "runalyze_vo2max", "tredict_fitness",
        # Built in app 1.8 behind a flag (FlaggedSourcesData).
        "coros_hrv", "ridewithgps_km", "fatsecret_kcal", "tanita_body_fat"]
for key in KEYS:
    check(f"{key} is a source key", ms.is_source_key(key))
    check(f"{key} has a brand", bool(ms.source_brand(key)))
check("Nightscout is named", ms.source_brand("nightscout_glucose_mean") == "Nightscout")
check("Apple Health's own keys are not source keys", not ms.is_source_key("step_count"))
check("Ride with GPS is named", ms.source_brand("ridewithgps_km") == "Ride with GPS")
check("a key with capitals is refused", not ms.is_source_key("nightscout_Glucose"))

if failures:
    print(f"FAIL (source keys): {failures} failures")
    sys.exit(1)
print(f"PASS (source keys): {len(KEYS)} source day values have a name")
