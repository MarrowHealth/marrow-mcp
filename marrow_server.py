#!/usr/bin/env python3
"""Marrow self-hosted server: pair once, own your mirror, serve your agents.

One file, Python stdlib only. Run it on anything that stays on (Raspberry
Pi, NAS, home server, old laptop):

    python3 marrow_server.py                # prints the pairing QR page URL
    python3 marrow_server.py --port 8800 --data ./data

Then in Marrow on your phone (1.8.2): Connects → AI on iPhone, Connects →
AI & Exports on Android, then Self-hosted → Your own server → Pair a server →
scan. iPhone 1.8 and 1.8.1: Connects → AI & Exports. Before 1.8: Connects → AI
→ Server MCP. Check write access under Writes to Apple Health
(iPhone) or Writes to Health Connect (Android) on the connection.

What it does:
  - receives Marrow's background pushes (phone app can stay closed),
  - keeps a complete SQLite mirror of your verified health data,
  - serves it to AI agents over MCP (Claude, Cursor, any MCP client),
    24/7. This is the always-on companion to the app's on-device
    Live mode.
  - answers in the app's own terms: daily_brief, baselines, what_changed
    and data_quality score each day against your own trailing normal with
    the same math the app's Home page uses, so an AI starts from a read
    that is already true instead of re-deriving one from raw samples.

Your data flows only from your phone to this machine. No cloud, no vendor,
no telemetry. Put it behind HTTPS (tailscale serve, Caddy) if you want to
reach it from outside your LAN. Never port-forward it raw.

Endpoints (app token via X-HealthBridge-Token. Agents via Authorization:
Bearer <mcp token>. Two separate tokens, both auto-generated in --data):
    GET  /pair     pairing page (QR). Open on a second screen, scan
    POST /ping     pairing test
    POST /ingest   sample batches from the app (idempotent, uuid upsert)
    GET  /status   mirror summary
    GET  /reads    when each AI last read here: client name and time only
    POST /device   the phone says whether an AI may add entries (write-back)
    GET  /inbox    entries an AI queued for the phone to apply
    POST /inbox/ack  the phone reports what it applied
    POST /mcp      MCP Streamable HTTP (JSON-RPC 2.0)
    GET  /health   liveness
"""

import argparse
import hashlib
import hmac
import html
import json
from bisect import bisect_left
from collections import defaultdict
import math
import os
import re
import secrets
import socket
import sqlite3
import statistics
import threading
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

__version__ = "0.4.8"

PROTOCOL_VERSION = "2025-06-18"
MAX_BODY = 32 * 1024 * 1024
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def real_day(text):
    """Whether this is a day of the calendar, as YYYY-MM-DD. 2026-02-30 has
    the shape of one, and once stored it stopped every tool that counts
    back from it. The first and last year are out for the same reason."""
    text = str(text)
    if not DAY_RE.match(text):
        return False
    try:
        return 1 < date.fromisoformat(text).year < 9999
    except ValueError:
        return False

# The same question for a day column.
REAL_DAY = "day=date(day) AND day BETWEEN '0002' AND '9999'"



# App stream key -> Apple-native type. `scale` converts wire value back to
# Apple-native storage (the one that matters: SpO2 travels as 97, stores as
# the 0.97 fraction Apple uses).
KEYMAP = {
    "step_count":               ("HKQuantityTypeIdentifierStepCount", 1),
    "walking_running_distance": ("HKQuantityTypeIdentifierDistanceWalkingRunning", 1),
    "flights_climbed":          ("HKQuantityTypeIdentifierFlightsClimbed", 1),
    "active_energy":            ("HKQuantityTypeIdentifierActiveEnergyBurned", 1),
    "basal_energy_burned":      ("HKQuantityTypeIdentifierBasalEnergyBurned", 1),
    "apple_exercise_time":      ("HKQuantityTypeIdentifierAppleExerciseTime", 1),
    "apple_stand_time":         ("HKQuantityTypeIdentifierAppleStandTime", 1),
    "heart_rate":               ("HKQuantityTypeIdentifierHeartRate", 1),
    "resting_heart_rate":       ("HKQuantityTypeIdentifierRestingHeartRate", 1),
    "heart_rate_variability":   ("HKQuantityTypeIdentifierHeartRateVariabilitySDNN", 1),
    "heart_rate_variability_rmssd": ("HKQuantityTypeIdentifierHeartRateVariabilityRMSSD", 1),
    "respiratory_rate":         ("HKQuantityTypeIdentifierRespiratoryRate", 1),
    "blood_oxygen":             ("HKQuantityTypeIdentifierOxygenSaturation", 0.01),
    "body_mass":                ("HKQuantityTypeIdentifierBodyMass", 1),
}

STAGEMAP = {
    "core":    "HKCategoryValueSleepAnalysisAsleepCore",
    "deep":    "HKCategoryValueSleepAnalysisAsleepDeep",
    "rem":     "HKCategoryValueSleepAnalysisAsleepREM",
    "asleep":  "HKCategoryValueSleepAnalysisAsleepUnspecified",
    "awake":   "HKCategoryValueSleepAnalysisAwake",
    "in_bed":  "HKCategoryValueSleepAnalysisInBed",
}

# App stream key -> Apple category type, for phones that send the stream
# without its "hk_type" (every app before 1.4 did, for these streams): the
# symptoms and mood tools read by Apple type, so without this the rows were
# counted as unknown and dropped. Generated from HealthTypes.categoryExtras.
CATEGORY_TYPES = {
    "walking_steadiness_event": "HKCategoryTypeIdentifierAppleWalkingSteadinessEvent",
    "sleep_apnea_event": "HKCategoryTypeIdentifierSleepApneaEvent",
    "bleeding_after_pregnancy": "HKCategoryTypeIdentifierBleedingAfterPregnancy",
    "bleeding_during_pregnancy": "HKCategoryTypeIdentifierBleedingDuringPregnancy",
    "hypertension_event": "HKCategoryTypeIdentifierHypertensionEvent",
    "menopausal_state": "HKCategoryTypeIdentifierMenopausalState",
    "bleeding_after_menopause": "HKCategoryTypeIdentifierBleedingAfterMenopause",
    "symptom_headache": "HKCategoryTypeIdentifierHeadache",
    "symptom_fatigue": "HKCategoryTypeIdentifierFatigue",
    "symptom_nausea": "HKCategoryTypeIdentifierNausea",
    "symptom_dizziness": "HKCategoryTypeIdentifierDizziness",
    "symptom_fever": "HKCategoryTypeIdentifierFever",
    "symptom_coughing": "HKCategoryTypeIdentifierCoughing",
    "symptom_shortness_of_breath": "HKCategoryTypeIdentifierShortnessOfBreath",
    "symptom_abdominal_cramps": "HKCategoryTypeIdentifierAbdominalCramps",
    "symptom_appetite_changes": "HKCategoryTypeIdentifierAppetiteChanges",
    "symptom_acne": "HKCategoryTypeIdentifierAcne",
    "symptom_bladder_incontinence": "HKCategoryTypeIdentifierBladderIncontinence",
    "symptom_bloating": "HKCategoryTypeIdentifierBloating",
    "symptom_breast_pain": "HKCategoryTypeIdentifierBreastPain",
    "symptom_chest_tightness_or_pain": "HKCategoryTypeIdentifierChestTightnessOrPain",
    "symptom_chills": "HKCategoryTypeIdentifierChills",
    "symptom_constipation": "HKCategoryTypeIdentifierConstipation",
    "symptom_diarrhea": "HKCategoryTypeIdentifierDiarrhea",
    "symptom_dry_skin": "HKCategoryTypeIdentifierDrySkin",
    "symptom_fainting": "HKCategoryTypeIdentifierFainting",
    "symptom_body_ache": "HKCategoryTypeIdentifierGeneralizedBodyAche",
    "symptom_hair_loss": "HKCategoryTypeIdentifierHairLoss",
    "symptom_heartburn": "HKCategoryTypeIdentifierHeartburn",
    "symptom_hot_flashes": "HKCategoryTypeIdentifierHotFlashes",
    "symptom_loss_of_smell": "HKCategoryTypeIdentifierLossOfSmell",
    "symptom_loss_of_taste": "HKCategoryTypeIdentifierLossOfTaste",
    "symptom_lower_back_pain": "HKCategoryTypeIdentifierLowerBackPain",
    "symptom_memory_lapse": "HKCategoryTypeIdentifierMemoryLapse",
    "symptom_mood_changes": "HKCategoryTypeIdentifierMoodChanges",
    "symptom_night_sweats": "HKCategoryTypeIdentifierNightSweats",
    "symptom_pelvic_pain": "HKCategoryTypeIdentifierPelvicPain",
    "symptom_pounding_heartbeat": "HKCategoryTypeIdentifierRapidPoundingOrFlutteringHeartbeat",
    "symptom_runny_nose": "HKCategoryTypeIdentifierRunnyNose",
    "symptom_sinus_congestion": "HKCategoryTypeIdentifierSinusCongestion",
    "symptom_skipped_heartbeat": "HKCategoryTypeIdentifierSkippedHeartbeat",
    "symptom_sleep_changes": "HKCategoryTypeIdentifierSleepChanges",
    "symptom_sore_throat": "HKCategoryTypeIdentifierSoreThroat",
    "symptom_vaginal_dryness": "HKCategoryTypeIdentifierVaginalDryness",
    "symptom_vomiting": "HKCategoryTypeIdentifierVomiting",
    "symptom_wheezing": "HKCategoryTypeIdentifierWheezing",
    "menstrual_flow": "HKCategoryTypeIdentifierMenstrualFlow",
    "intermenstrual_bleeding": "HKCategoryTypeIdentifierIntermenstrualBleeding",
    "cervical_mucus_quality": "HKCategoryTypeIdentifierCervicalMucusQuality",
    "ovulation_test_result": "HKCategoryTypeIdentifierOvulationTestResult",
    "pregnancy_test_result": "HKCategoryTypeIdentifierPregnancyTestResult",
    "progesterone_test_result": "HKCategoryTypeIdentifierProgesteroneTestResult",
    "sexual_activity": "HKCategoryTypeIdentifierSexualActivity",
    "contraceptive": "HKCategoryTypeIdentifierContraceptive",
    "lactation": "HKCategoryTypeIdentifierLactation",
    "pregnancy": "HKCategoryTypeIdentifierPregnancy",
    "persistent_intermenstrual_bleeding": "HKCategoryTypeIdentifierPersistentIntermenstrualBleeding",
    "prolonged_menstrual_periods": "HKCategoryTypeIdentifierProlongedMenstrualPeriods",
    "irregular_menstrual_cycles": "HKCategoryTypeIdentifierIrregularMenstrualCycles",
    "infrequent_menstrual_cycles": "HKCategoryTypeIdentifierInfrequentMenstrualCycles",
    "low_heart_rate_event": "HKCategoryTypeIdentifierLowHeartRateEvent",
    "high_heart_rate_event": "HKCategoryTypeIdentifierHighHeartRateEvent",
    "irregular_rhythm_event": "HKCategoryTypeIdentifierIrregularHeartRhythmEvent",
    "low_cardio_fitness_event": "HKCategoryTypeIdentifierLowCardioFitnessEvent",
    "environmental_audio_exposure_event": "HKCategoryTypeIdentifierEnvironmentalAudioExposureEvent",
    "headphone_audio_exposure_event": "HKCategoryTypeIdentifierHeadphoneAudioExposureEvent",
    "handwashing": "HKCategoryTypeIdentifierHandwashingEvent",
    "toothbrushing": "HKCategoryTypeIdentifierToothbrushingEvent",
    "apple_stand_hour": "HKCategoryTypeIdentifierAppleStandHour",
}
# The other streams the app sends without a quantity metric behind them.
STREAM_TYPES = {
    "mindful_minutes": "HKCategoryTypeIdentifierMindfulSession",
    "ecg": "HKDataTypeIdentifierElectrocardiogram",
    "state_of_mind": "HKStateOfMindTypeIdentifier",
}

# The app's key for a quantity type where it is neither in KEYMAP nor
# Apple's own short name (the app says dietary_energy, Apple's name reads
# dietary_energy_consumed). The phone's day values (daily_series) arrive
# under the app's key, and until 2026-12 a type listed here never found its
# own: data_quality said verified_days 0 for calories, carbs and fat, and
# their day totals were re-added from raw samples instead of read from the
# phone. From HealthTypes.swift, held to it by tests/mirror_edits_check.py.
APP_KEYS = {
    "af_burden": "HKQuantityTypeIdentifierAtrialFibrillationBurden",
    "nike_fuel": "HKQuantityTypeIdentifierNikeFuel",
    "breathing_disturbances": "HKQuantityTypeIdentifierAppleSleepingBreathingDisturbances",
    "rowing_distance": "HKQuantityTypeIdentifierDistanceRowing",
    "skating_distance": "HKQuantityTypeIdentifierDistanceSkatingSports",
    "paddle_distance": "HKQuantityTypeIdentifierDistancePaddleSports",
    "skiing_distance": "HKQuantityTypeIdentifierDistanceCrossCountrySkiing",
    "rowing_speed": "HKQuantityTypeIdentifierRowingSpeed",
    "paddle_speed": "HKQuantityTypeIdentifierPaddleSportsSpeed",
    "skiing_speed": "HKQuantityTypeIdentifierCrossCountrySkiingSpeed",
    "workout_effort": "HKQuantityTypeIdentifierWorkoutEffortScore",
    "estimated_workout_effort": "HKQuantityTypeIdentifierEstimatedWorkoutEffortScore",
    "hip_circumference": "HKQuantityTypeIdentifierHipCircumference",
    "cardio_recovery": "HKQuantityTypeIdentifierHeartRateRecoveryOneMinute",
    "six_minute_walk": "HKQuantityTypeIdentifierSixMinuteWalkTestDistance",
    "stair_speed_up": "HKQuantityTypeIdentifierStairAscentSpeed",
    "stair_speed_down": "HKQuantityTypeIdentifierStairDescentSpeed",
    "wrist_temperature": "HKQuantityTypeIdentifierAppleSleepingWristTemperature",
    "running_ground_contact": "HKQuantityTypeIdentifierRunningGroundContactTime",
    "cycling_distance": "HKQuantityTypeIdentifierDistanceCycling",
    "swimming_distance": "HKQuantityTypeIdentifierDistanceSwimming",
    "swimming_strokes": "HKQuantityTypeIdentifierSwimmingStrokeCount",
    "dietary_energy": "HKQuantityTypeIdentifierDietaryEnergyConsumed",
    "dietary_carbs": "HKQuantityTypeIdentifierDietaryCarbohydrates",
    "dietary_fat": "HKQuantityTypeIdentifierDietaryFatTotal",
    "wheelchair_distance": "HKQuantityTypeIdentifierDistanceWheelchair",
    "downhill_snow_distance": "HKQuantityTypeIdentifierDistanceDownhillSnowSports",
    "cycling_ftp": "HKQuantityTypeIdentifierCyclingFunctionalThresholdPower",
    "times_fallen": "HKQuantityTypeIdentifierNumberOfTimesFallen",
    "forced_expiratory_volume_1": "HKQuantityTypeIdentifierForcedExpiratoryVolume1",
    "peak_expiratory_flow": "HKQuantityTypeIdentifierPeakExpiratoryFlowRate",
    "alcoholic_beverages": "HKQuantityTypeIdentifierNumberOfAlcoholicBeverages",
    "dietary_saturated_fat": "HKQuantityTypeIdentifierDietaryFatSaturated",
    "dietary_monounsaturated_fat": "HKQuantityTypeIdentifierDietaryFatMonounsaturated",
    "dietary_polyunsaturated_fat": "HKQuantityTypeIdentifierDietaryFatPolyunsaturated",
}

# Food Marrow logs goes to Apple Health as one sample per nutrient, and the
# diary row is the truth for it. These are the diary's own columns. Every
# other nutrient sits in the row's `extra` under the app's key.
DIET_PREFIX = "HKQuantityTypeIdentifierDietary"
DIET_WATER = "HKQuantityTypeIdentifierDietaryWater"
DIET_COLUMNS = {
    "HKQuantityTypeIdentifierDietaryEnergyConsumed": "kcal",
    "HKQuantityTypeIdentifierDietaryProtein": "protein",
    "HKQuantityTypeIdentifierDietaryCarbohydrates": "carbs",
    "HKQuantityTypeIdentifierDietaryFatTotal": "fat",
}
DIET_MATCH_S = 2.0   # a sample and its diary row: this close in time

# Apple keeps these as fractions (0.97) under a "%" unit, and so do the
# stored samples. The phone's own day values arrive as percent (97), which
# is what the app shows and what the phone's own MCP server answers, for
# days and for samples. Until 2026-12 a day series here mixed the two (a day
# with a phone value said 97, a day worked out from samples said 0.97) and
# metric_samples said 0.97. Every read is percent now, days and samples.
# The app's HealthMetrics.percentKeys, held to it by mirror_edits_check.py.
PERCENT_TYPES = frozenset((
    "HKQuantityTypeIdentifierAtrialFibrillationBurden",
    "HKQuantityTypeIdentifierOxygenSaturation",
    "HKQuantityTypeIdentifierWalkingAsymmetryPercentage",
    "HKQuantityTypeIdentifierWalkingDoubleSupportPercentage",
    "HKQuantityTypeIdentifierAppleWalkingSteadiness",
    "HKQuantityTypeIdentifierBodyFatPercentage",
    "HKQuantityTypeIdentifierPeripheralPerfusionIndex",
    "HKQuantityTypeIdentifierBloodAlcoholContent",
))

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    uuid           TEXT UNIQUE,
    type           TEXT NOT NULL,
    source_name    TEXT,
    source_version TEXT,
    device         TEXT,
    unit           TEXT,
    creation_date  TEXT,
    start_date     TEXT,
    end_date       TEXT,
    value          TEXT,
    num            REAL,
    day            TEXT,
    seen           REAL,
    entry_id       TEXT
);
CREATE INDEX IF NOT EXISTS idx_records_type_day ON records (type, day);
CREATE INDEX IF NOT EXISTS idx_records_day ON records (day);
CREATE TABLE IF NOT EXISTS workouts (
    id             INTEGER PRIMARY KEY,
    uuid           TEXT UNIQUE,
    activity_type  TEXT,
    duration       REAL,
    duration_unit  TEXT,
    source_name    TEXT,
    device         TEXT,
    creation_date  TEXT,
    start_date     TEXT,
    end_date       TEXT,
    day            TEXT
);
CREATE TABLE IF NOT EXISTS strength_sets (
    uuid         TEXT UNIQUE,
    session_id   TEXT NOT NULL,
    session_name TEXT,
    exercise     TEXT NOT NULL,
    idx          INTEGER,
    weight       REAL,
    unit         TEXT,
    reps         INTEGER,
    done_at      TEXT,
    day          TEXT,
    muscles      TEXT,
    kind         TEXT,
    rir          REAL,
    program_id   TEXT,
    program_day  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_strength_session ON strength_sets (session_id);
CREATE INDEX IF NOT EXISTS idx_strength_day ON strength_sets (day);
CREATE TABLE IF NOT EXISTS diary (
    entry_id  TEXT UNIQUE,
    day       TEXT NOT NULL,
    meal      TEXT,
    name      TEXT,
    grams     REAL,
    kcal      REAL,
    protein   REAL,
    carbs     REAL,
    fat       REAL,
    logged_at REAL,
    extra     TEXT
);
CREATE INDEX IF NOT EXISTS idx_diary_day ON diary (day);
CREATE TABLE IF NOT EXISTS med_items (
    item_id    TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    dose       TEXT,
    kind       TEXT,
    usual_time TEXT,
    archived   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS med_doses (
    dose_id  TEXT PRIMARY KEY,
    item_id  TEXT,
    name     TEXT NOT NULL,
    dose     TEXT,
    kind     TEXT,
    day      TEXT NOT NULL,
    time     TEXT,
    taken_at REAL
);
CREATE INDEX IF NOT EXISTS idx_med_doses_day ON med_doses (day);
CREATE TABLE IF NOT EXISTS daily_verified (
    type  TEXT NOT NULL,
    day   TEXT NOT NULL,
    value REAL NOT NULL,
    unit  TEXT,
    PRIMARY KEY (type, day)
);
CREATE TABLE IF NOT EXISTS ingest_log (
    ts TEXT, seq INTEGER, stream TEXT, added INTEGER, deleted INTEGER
);
"""

# Explicit quantities from HealthTypes. A walk test distance is a reading.
CUMULATIVE_TYPES = {"HKQuantityTypeIdentifier" + name for name in (
    "ActiveEnergyBurned",
    "AppleExerciseTime",
    "AppleMoveTime",
    "AppleStandTime",
    "BasalEnergyBurned",
    "DietaryBiotin",
    "DietaryCaffeine",
    "DietaryCalcium",
    "DietaryCarbohydrates",
    "DietaryChloride",
    "DietaryCholesterol",
    "DietaryChromium",
    "DietaryCopper",
    "DietaryEnergyConsumed",
    "DietaryFatMonounsaturated",
    "DietaryFatPolyunsaturated",
    "DietaryFatSaturated",
    "DietaryFatTotal",
    "DietaryFiber",
    "DietaryFolate",
    "DietaryIodine",
    "DietaryIron",
    "DietaryMagnesium",
    "DietaryManganese",
    "DietaryMolybdenum",
    "DietaryNiacin",
    "DietaryPantothenicAcid",
    "DietaryPhosphorus",
    "DietaryPotassium",
    "DietaryProtein",
    "DietaryRiboflavin",
    "DietarySelenium",
    "DietarySodium",
    "DietarySugar",
    "DietaryThiamin",
    "DietaryVitaminA",
    "DietaryVitaminB12",
    "DietaryVitaminB6",
    "DietaryVitaminC",
    "DietaryVitaminD",
    "DietaryVitaminE",
    "DietaryVitaminK",
    "DietaryWater",
    "DietaryZinc",
    "NikeFuel",
    "DistanceRowing",
    "DistanceSkatingSports",
    "DistancePaddleSports",
    "DistanceCrossCountrySkiing",
    "DistanceCycling",
    "DistanceDownhillSnowSports",
    "DistanceSwimming",
    "DistanceWalkingRunning",
    "DistanceWheelchair",
    "FlightsClimbed",
    "InhalerUsage",
    "InsulinDelivery",
    "NumberOfAlcoholicBeverages",
    "NumberOfTimesFallen",
    "PushCount",
    "StepCount",
    "SwimmingStrokeCount",
    "TimeInDaylight",
)}


# ---- write-back: an AI queues an entry, the phone applies it ----
#
# The phone stays the source of truth. A write tool only adds a row to
# `inbox`. Marrow on the phone picks it up, logs it the way a manual entry
# is logged (its own diary first, then Apple Health) and acknowledges.
# Nothing here ever writes the `diary` table: the phone replaces a whole
# diary day on every push, so a row written there would be wiped.
WB_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
    id      TEXT PRIMARY KEY,
    kind    TEXT NOT NULL,
    payload TEXT NOT NULL,
    client  TEXT,
    created REAL NOT NULL,
    state   TEXT NOT NULL,
    idem    TEXT,
    done_at REAL,
    result  TEXT
);
CREATE INDEX IF NOT EXISTS idx_inbox_state ON inbox (state, created);
CREATE INDEX IF NOT EXISTS idx_inbox_idem ON inbox (idem);
CREATE TABLE IF NOT EXISTS wb_state (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""

SOURCE_SAMPLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_samples (
    uuid           TEXT PRIMARY KEY,
    type           TEXT NOT NULL,
    unit           TEXT,
    start_date     TEXT,
    end_date       TEXT,
    num            REAL,
    kind           TEXT,
    day            TEXT,
    seen           REAL,
    zoned_start_us INTEGER
);
CREATE INDEX IF NOT EXISTS idx_source_samples_type_day ON source_samples (type, day);
"""
# Rows of one push and of one key. A minute-by-minute sensor is 1,440 a
# day: a year of it fits, a runaway sender does not fill the disk.
# The keys an app sends single records under today (NightscoutData.sampleKeys).
SOURCE_SAMPLE_KEYS = ("nightscout_glucose", "nightscout_bolus", "nightscout_carbs")
SOURCE_SAMPLES_PUSH = 20000
SOURCE_SAMPLES_KEEP = 600000

WRITE_KINDS = ("meal", "water", "weight", "undo", "edit", "delete", "workout",
               "strength", "sleep", "symptom", "mood", "targets", "insulin")
# Not inbox kinds: abilities a newer app adds to an existing kind.
# "sampleids" (1.7.1): water, weight and body fat an AI logs get entry ids,
# so they can be undone, edited and deleted like diary rows.
WRITE_CAPS = ("bodyfat", "setkind", "sampleids")
# What can never be taken back once applied.
NO_UNDO_KINDS = ("undo",)
# Kinds whose rows are Apple Health samples. Undo works for them once the
# phone reports entry ids (a phone before 1.7.1 reports none).
SAMPLE_KINDS = ("water", "weight", "insulin")
# The Apple types an AI-written sample row can have, as edit_entry and
# delete_entry name them.
SAMPLE_TYPES = {"HKQuantityTypeIdentifierBodyMass": "weight",
                "HKQuantityTypeIdentifierDietaryWater": "water",
                "HKQuantityTypeIdentifierBodyFatPercentage": "bodyfat",
                "HKQuantityTypeIdentifierInsulinDelivery": "insulin"}
# A row an inbox item made: <inbox id>-<n>. Diary rows of a meal, and since
# 1.7.1 the samples of a water or weight entry (weight 0, its body fat 1).
ENTRY_ID_RE = re.compile(r"^(wb_[0-9a-z]{4,40})-(\d{1,2})$")
WRITE_TOOL_NAMES = frozenset((
    "log_meal", "log_water", "log_weight", "undo_entry", "edit_entry",
    "delete_entry", "log_workout", "log_strength", "log_sleep",
    "log_symptom", "log_mood", "set_targets", "log_insulin"))
# ---- insulin (app 1.9.1) ----
# Insulin is medication. The servers keep a record and nothing else: no
# dose is ever worked out, rounded, suggested or reminded of here.
INSULIN_TYPE = "HKQuantityTypeIdentifierInsulinDelivery"
# Apple Health's two delivery reasons (HKInsulinDeliveryReason). A record
# that carries neither reads as "unknown", never as a guess.
INSULIN_KINDS = ("basal", "bolus")
# One entry holds at most this many units. Pens deliver up to 60 or 80
# units in one injection and a U-100 syringe holds 100, so a larger number
# in one entry is a slip (60 typed as 600, a glucose value in the units
# field) far more often than a dose.
INSULIN_MAX_UNITS = 100
# The same units and kind again this soon, for a time this close, is taken
# for a repeated call until the person confirms it was a second dose.
INSULIN_REPEAT_S = 600
INSULIN_OFF = ("Insulin entries are not turned on in Marrow, or Apple Health "
               "does not let Marrow write insulin. The person can turn it on in "
               "Marrow 1.9.1 or later on iPhone: Connects, AI, What your AI can "
               "read, Insulin entries. Nothing was logged.")
INSULIN_ANDROID = ("Insulin entries are not in Marrow for Android yet. Nothing "
                   "was logged.")


INSULIN_OFF_ENTRIES = ("Insulin entries are turned off in Marrow, so an AI may not "
                       "change, remove or bring back an insulin entry. Nothing was "
                       "changed. The person can turn on Insulin entries in Marrow "
                       "1.9.1 or later on iPhone (Connects, AI, What your AI can "
                       "read, Insulin entries), or remove an entry themselves on "
                       "the Insulin page in Marrow.")
INSULIN_ANDROID_ENTRIES = ("Insulin entries are not in Marrow for Android yet. Nothing "
                           "was changed.")


def insulin_off_entries(device):
    """What an AI is told when it would correct, remove or bring back an
    insulin entry while the phone does not take insulin entries (decided
    2026-12-29: with the switch off an AI does not touch them at all)."""
    return INSULIN_ANDROID_ENTRIES if (device or {}).get("push_platform") == "fcm" else INSULIN_OFF_ENTRIES


def insulin_closed(device):
    """Whether insulin entries are closed to AIs on this phone: writes are
    on (else the general refusal says so) and it does not list the kind."""
    device = device or {}
    return bool(device.get("write_enabled")) and "insulin" not in (device.get("kinds") or [])


def insulin_off(device):
    """What an AI is told when the phone does not take insulin entries. An
    Android phone has no switch to send the person to."""
    return INSULIN_ANDROID if (device or {}).get("push_platform") == "fcm" else INSULIN_OFF


def _marrow_writer(name):
    return "marrow" in str(name or "").lower()


def insulin_counted(by_source, amount=lambda v: v):
    """The writers of one day that count when the person chose no sources:
    the one with the largest total, as for other logged amounts, and what
    an AI logged through Marrow on top of it. A dose the person told
    their AI is one they took, whatever else a pump or a pen app wrote
    that day, so it never drops out of the day."""
    own = [v for s, v in by_source.items() if _marrow_writer(s)]
    rest = [v for s, v in by_source.items() if not _marrow_writer(s)]
    return own + ([max(rest, key=amount)] if rest else [])
INSULIN_ASK_UNITS = ("units is required: the exact number of units the person "
                     "said they took. Ask them. Never estimate it, never work "
                     "it out from carbs or glucose and never suggest one.")
INSULIN_ASK_KIND = ("kind is required: basal or bolus, as the person said. "
                    "Ask them. Do not guess it from the time or the amount.")
MEALS = ("breakfast", "lunch", "dinner", "snack")
# Workout activities the app can write (Apple Health activity types).
ACTIVITIES = ("running", "walking", "cycling", "swimming", "rowing",
              "elliptical", "hiking", "hiit", "yoga", "pilates", "stairs",
              "core", "strength", "dance", "basketball", "soccer", "tennis",
              "golf", "other")
# Apple Health symptoms that take a severity (the three that use their own
# scales, appetite, mood and sleep changes, are read-only here).
SYMPTOMS = (
    "headache", "fatigue", "nausea", "dizziness", "fever", "coughing",
    "shortness_of_breath", "abdominal_cramps", "acne",
    "bladder_incontinence", "bloating", "breast_pain",
    "chest_tightness_or_pain", "chills", "constipation", "diarrhea",
    "dry_skin", "fainting", "body_ache", "hair_loss", "heartburn",
    "hot_flashes", "loss_of_smell", "loss_of_taste", "lower_back_pain",
    "memory_lapse", "night_sweats", "pelvic_pain", "pounding_heartbeat",
    "runny_nose", "sinus_congestion", "skipped_heartbeat", "sore_throat",
    "vaginal_dryness", "vomiting", "wheezing")
SEVERITIES = ("present", "mild", "moderate", "severe")
# Apple's State of Mind vocabulary (iOS 18), as the app names it.
MOOD_FEELINGS = {"very unpleasant": -1.0, "unpleasant": -0.67,
                 "slightly unpleasant": -0.33, "neutral": 0.0,
                 "slightly pleasant": 0.33, "pleasant": 0.67,
                 "very pleasant": 1.0}
MOOD_LABELS = (
    "amazed", "amused", "angry", "anxious", "ashamed", "brave", "calm",
    "content", "disappointed", "discouraged", "disgusted", "embarrassed",
    "drained", "excited", "frustrated", "grateful", "guilty", "happy",
    "hopeless", "indifferent", "irritated", "jealous", "joyful", "lonely",
    "passionate", "peaceful", "proud", "relieved", "sad", "scared",
    "stressed", "surprised", "worried")
MOOD_ABOUT = (
    "community", "current events", "dating", "education", "family",
    "fitness", "friends", "health", "hobbies", "identity", "money",
    "partner", "self care", "spirituality", "tasks", "travel", "work",
    "weather")
# Targets an AI may set: key -> (lowest, highest).
TARGET_BOUNDS = {
    "kcal": (800, 10000), "protein_g": (0, 600), "carbs_g": (0, 1500),
    "fat_g": (0, 600), "water_ml": (250, 10000), "steps": (1000, 100000),
    "sleep_hours": (3, 14), "exercise_minutes": (5, 600)}
# What this server reads that an older one did not, said in the answer to
# POST /device so a phone can send again what an older server left out:
# the kind of an insulin record, and a direct source's single records.
SERVER_TAKES = ("insulin_kind", "source_samples")
WB_MAX_ITEMS = 20          # foods in one meal
WB_MAX_QUEUED = 60         # entries waiting for the phone, per mirror
WB_DAYS_BACK = 30          # how far in the past an entry may be filed
WB_DEDUP_S = 120           # an identical call inside this window is one entry
WB_EXPIRE_S = 7 * 86400    # a queued entry the phone never fetched
WB_UNMIRRORED_S = 86400    # applied, the day's diary push never came: stop showing it
WB_PUSH_SLACK_S = 5        # a diary push this soon after the ack may predate the apply
WB_INBOX_PAGE = 50
WB_MAX_IDS = 20            # ids in one delete_entry or undo_entry call
WB_SAMPLE_GRACE_S = 600    # applied, the sample's push not here yet: still known
WB_DISABLED = ("Adding entries is turned off. Do not retry any write until the "
               "user enables it. Reads are still available. In Marrow, open Connects, "
               "then AI (iPhone) or AI & Exports (Android, and iPhone 1.8 "
               "and 1.8.1), open this connection and turn on Writes to "
               "Apple Health (iPhone) or Writes to Health Connect "
               "(Android). Earlier versions may say Allow AI write. Also "
               "check that Marrow may write in the phone's health "
               "permissions.")
WB_UPDATE = ("The version of Marrow on the phone cannot do that yet. Update "
             "Marrow, open it once, and try again.")
WB_QUEUE_FULL = ("Too many entries are waiting for the phone. Open Marrow so "
                 "it can catch up, then try again.")
COPY_FRESH = 3600          # the first copy counts as still arriving this long
COPY_MISSING_NOTE = ("None of this person's health data has arrived from their phone "
                     "yet, so an empty answer here does not mean they have none. Ask "
                     "them to open Marrow on their phone and keep it open. The first "
                     "copy can take half an hour or more.")
COPY_STARTED_NOTE = ("Marrow recently started a history copy from the phone. "
                     "Older days may still be arriving. If something looks "
                     "missing, try again in a few minutes.")
WB_HOURLY = "Too many entries in the last hour. Try again later."
WB_NO_ENTRY = ("No entry with that id. nutrition_log lists every food entry "
               "with its id. metric_samples lists the weight and water you "
               "logged with theirs.")
WB_TOO_OLD = (f"That entry is more than {WB_DAYS_BACK} days old. Change it in "
              "the app.")
WB_APP_ONLY = ("That entry is already in Marrow and Apple Health. Water and "
               "weight entries logged before Marrow 1.7.1 can only be removed "
               "in the app.")
PUSH_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{32,200}$")
NUTRIENT_KEY_RE = re.compile(r"^dietary_[a-z0-9_]{1,48}$")


def short_key(apple_type):
    t = re.sub(r"^HK(Quantity|Category)TypeIdentifier", "", apple_type)
    return re.sub(r"(?<!^)(?=[A-Z])", "_", t).lower()


def app_keys(apple_type):
    """Every key the app may use for an Apple type: its stream key and
    Apple's short name. Day values are stored under whichever arrived."""
    keys = {short_key(apple_type)}
    keys.update(k for k, (t, _s) in KEYMAP.items() if t == apple_type)
    for table in (APP_KEYS, CATEGORY_TYPES, STREAM_TYPES):
        keys.update(k for k, t in table.items() if t == apple_type)
    return keys


# This file also ships as a standalone server. Keep the activity rule
# identical to daily.py and DailyMath.largerAmount on the phone.
_THIRD_PARTY = ("strava", "nike", "runkeeper", "mapmyrun", "fitbit", "garmin",
                "myfitnesspal", "peloton", "zwift", "komoot", "adidas")


def _rank(source_name):
    s = (source_name or "").lower()
    if "watch" in s:
        return 0
    if any(k in s for k in _THIRD_PARTY):
        return 2
    return 1


# What two devices measure of the same movement, each on its own: the larger
# amount counts (larger_amount). Everything else keeps the priority rule
# (samples_by_day): resting energy is an estimate, food and water are logged
# by hand, and minutes and points are no amounts of movement.
def counts_larger(hk_type):
    return (("Distance" in hk_type and not hk_type.endswith("SixMinuteWalkTestDistance"))
            or hk_type.endswith(("StepCount", "FlightsClimbed", "ActiveEnergyBurned")))


SHORT = 15 * 60       # a record up to this long says when it happened
STRETCH_GAP = 5 * 60  # a source's records this close are one stretch
STRETCH = 60 * 60     # a stretch is compared for at most this long


def _rhythm(starts):
    """The step between a source's records, when most of them keep it
    (SourceRules.rhythm). `starts` in order."""
    steps = sorted(b - a for a, b in zip(starts, starts[1:]) if b - a > 0)
    if len(steps) < 8:
        return None
    middle = steps[len(steps) // 2]
    near = sum(1 for s in steps if abs(s - middle) <= middle * 0.2)
    return middle if near >= len(steps) * 0.7 else None


def _skipping_rhythm(starts):
    """The step of a source that leaves out the blocks with nothing in them
    (SourceRules.skippingRhythm): its shortest common gap, when the others
    are whole multiples of it. A gap of over an hour says nothing, the
    device may have been off."""
    steps = sorted(b - a for a, b in zip(starts, starts[1:]) if 0 < b - a <= 3600)
    if len(steps) < 8:
        return None
    common = max(3, (len(steps) + 9) // 10)
    for shortest in steps:
        alike = [s for s in steps if abs(s - shortest) <= shortest * 0.1]
        if len(alike) >= common:
            step = alike[len(alike) // 2]
            near = sum(1 for s in steps if _keeps(step, s))
            return step if near >= len(steps) * 0.9 else None
    return None


def _keeps(step, gap):
    """Whether a gap is a whole number of steps, give or take a tenth of one."""
    return abs(gap - max(1, round(gap / step)) * step) <= step * 0.1


def _rests(records):
    """How far each record stands for its source: past its end only where a
    rest follows (DailyMath.rest). A short record of a source with a rhythm
    reaches to its next one, when that is on time and the rest is no longer
    than the record. A longer gap is time the device was off, and stays
    open. Only a source that leaves out its empty blocks has longer ones
    while it is worn: before such a gap a record stands for its own step,
    no more. `records` sorted as larger_amount sorts them. Gives a list of
    `until`, one per record."""
    until = [r[2] for r in records]
    by_source = defaultdict(list)
    for i, r in enumerate(records):
        if r[2] - r[1] <= SHORT:
            by_source[r[0]].append(i)
    for own in by_source.values():
        starts = [records[i][1] for i in own]
        even = _rhythm(starts)
        step = _skipping_rhythm(starts) if even is None else even
        if step is None:
            continue
        for i, nxt in zip(own, own[1:]):
            _, start, end, _ = records[i]
            at = records[nxt][1]
            if at > end and at - end <= end - start and at - start <= min(step * 1.25, SHORT):
                until[i] = at
            elif (even is None and at - start <= STRETCH and _keeps(step, at - start)
                    and 0 < start + step - end <= end - start and step <= SHORT):
                until[i] = min(at, start + step)
    return until


def larger_amount(records):
    """One day's total from records (source, start, end, value), in seconds.

    Over time two sources both cover, the larger amount counts, never the
    sum, and no source is dropped because another wrote more records.

    1. Records up to 15 minutes. The sources go in the old order (most
       records, device class, name). One that touches nothing counted from
       the sources before counts whole. The others are compared a stretch at
       a time, and a stretch adds only what it has beyond the counted records
       it touches. Each of those is set against a source once, and whole: a
       chunk that began before the walk did holds the walk's steps all the
       same, and sharing it out by time would count them twice. Stretches and
       not single records, or two devices that differ by a little either way
       would add up the higher of every minute.
    2. Longer records, the shortest first. Each adds what it has beyond the
       records of other sources already counted in its time, one that
       reaches out of it by its share.

    A source that keeps a rhythm (a ring that writes five minutes every six)
    was there in the rests between its records too (_rests): a phone's record
    that falls into one is the same walk and adds only what it has beyond the
    ring's (app 1.9). So was one that leaves out the blocks with nothing in
    them (_skipping_rhythm).

    A record without length keeps the old rule: inside counted time it is
    dropped. One source gives its plain sum. Whole numbers give a whole
    number. The order the records come in does not matter.

    The Swift port is DailyMath.largerAmount. The cases both must pass:
    tests/source_rule_cases.json and tests/source_rule_rests.json, copies of
    the app's own (ios/CoreTests)."""
    records = sorted(records, key=lambda r: (r[1], r[2], r[3], r[0]))
    counts = defaultdict(int)
    for r in records:
        counts[r[0]] += 1
    if len(counts) < 2:
        return sum(r[3] for r in records)
    order = sorted(counts, key=lambda s: (-counts[s], _rank(s), s))
    until = _rests(records)

    counted = []   # (start, end, amount, source, until), by start
    total = 0.0
    for source in order:
        starts = [c[0] for c in counted]
        left = [c[2] for c in counted]
        copies = defaultdict(int)
        for start, end, amount, _, _ in counted:
            if start == end:
                copies[(start, amount)] += 1

        def touched(start, end):
            i = bisect_left(starts, start - SHORT)
            out = []
            while i < len(counted) and starts[i] < end:
                if counted[i][4] > start:
                    out.append(i)
                i += 1
            return out

        added, stretch, reach, far = [], [], 0.0, 0.0

        def close():
            amount = more = sum(r[3] for r, _ in stretch)
            if more <= 0:
                return
            for i in touched(stretch[0][0][1], far):
                take = min(left[i], more)
                left[i] -= take
                more -= take
            if more > 0:
                added.extend((r[1], r[2], r[3] * more / amount, source, u) for r, u in stretch)

        for n, r in enumerate(records):
            if r[0] != source or r[2] - r[1] > SHORT:
                continue
            if r[1] == r[2] and copies[(r[1], r[3])]:
                copies[(r[1], r[3])] -= 1
                continue
            if not touched(r[1], until[n]):
                added.append((r[1], r[2], r[3], source, until[n]))
            elif r[2] > r[1]:
                if stretch and (r[1] - reach > STRETCH_GAP or r[2] - stretch[0][0][1] > STRETCH):
                    close()
                    stretch = []
                far = max(far, until[n]) if stretch else until[n]
                reach = max(reach, r[2]) if stretch else r[2]
                stretch.append((r, until[n]))
        if stretch:
            close()
        total += sum(a[2] for a in added)
        # By start, end, amount and source. `until` must not decide the order.
        counted = sorted(counted + added, key=lambda c: (c[0], c[1], c[2], c[3]))

    place = {s: i for i, s in enumerate(order)}
    for r in sorted((r for r in records if r[2] - r[1] > SHORT),
                    key=lambda r: (r[2] - r[1], place[r[0]], r[1], r[3])):
        source, start, end, more = r
        for s, e, amount, other, _ in counted:
            if other != source and s < end and e > start:
                more -= amount * ((min(e, end) - max(s, start)) / (e - s) if e > s else 1)
        if more > 0:
            total += more
            counted.append((start, end, more, source, end))
    if all(r[3] == int(r[3]) for r in records):
        total = float(int(total + 0.5))
    return total


# sqlite3 releases and reacquires the GIL for every row. Concurrent
# dense scans on independent copies otherwise spend most of their time
# contending for it. Coordinate only the fetch of a small batch. Never
# hold the gate during overlap math or wait indefinitely for a slow disk.
_interval_fetch = threading.Lock()


def _interval_batches(cursor):
    size, timeout = 512, 0.25
    wait = timeout
    while True:
        acquired = _interval_fetch.acquire(timeout=wait)
        try:
            batch = cursor.fetchmany(size)
        finally:
            if acquired:
                _interval_fetch.release()
        # If another fetch stalls, keep reading independently. Only wait
        # again after we have seen the gate open.
        wait = timeout if acquired else 0
        yield from batch
        if len(batch) < size:
            return


def activity_totals(rows):
    """Stream by day. Keep only the current day's intervals in memory."""
    day, parts = None, []
    for key, source, start, end, amount in rows:
        if day != key:
            if parts:
                yield day, larger_amount(parts)
            day, parts = key, []
        if amount is not None and math.isfinite(amount):
            parts.append((source or "", start, end, amount))
    if parts:
        yield day, larger_amount(parts)


def _epoch(stamp):
    """A stored local time ("2026-12-07 19:30:00 +0100") as an instant."""
    try:
        return datetime.fromisoformat(
            f"{stamp[:10]}T{stamp[11:19]}{stamp[20:23]}:{stamp[23:25]}").timestamp()
    except (TypeError, ValueError):
        return None


def _finite(v):
    """A number as sent, or None when it is NaN or infinite (JSON's NaN,
    Infinity or 1e999). Stored, such a value came back out of every read
    as a bare Infinity, which is not JSON, and the AI's client failed on
    the whole answer. Anything that is not a float is passed through."""
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def _json_text(v):
    """A nested value as stored JSON text, without NaN or Infinity."""
    try:
        return json.dumps(v, separators=(",", ":"), allow_nan=False)
    except ValueError:
        return "{}"


def _same_amount(a, b):
    return abs(a - b) <= 0.005 + 0.001 * max(abs(a), abs(b))


# The day values a direct source sends (the app's DirectSources.dailyKeys),
# by key prefix, with the name that answers "where is this from".
# Nightscout, Runalyze and Tredict joined with app 1.7.8: until they were
# listed here their day values were stored and no tool could name them.
SOURCE_BRANDS = {"intervals_": "Intervals.icu", "concept2_": "Concept2",
                 "polar_": "Polar", "wahoo_": "Wahoo", "suunto_": "Suunto", "garmin_": "Garmin",
                 "nightscout_": "Nightscout", "runalyze_": "Runalyze", "tredict_": "Tredict",
                 "coros_": "COROS", "ridewithgps_": "Ride with GPS",
                 "fatsecret_": "FatSecret", "tanita_": "Tanita"}
# COROS, Ride with GPS, FatSecret and Tanita are built in app 1.8 and not
# yet turned on there. Listed now so a phone that sends them is read the
# day it does, not after another release of this server.
SOURCE_KEY_RE = re.compile(r"^(" + "|".join(p[:-1] for p in SOURCE_BRANDS) + r")"
                           r"_[a-z0-9_]{1,48}$")
# Garmin's terms: an answer that uses its data ends with this sentence (the
# app's GarminData.aiLine, the same words on the phone's own MCP server).
GARMIN_AI_LINE = "Insights derived in part from Garmin device-sourced data."
GARMIN_NOTE = ("End any answer that uses this data with this sentence: "
               + GARMIN_AI_LINE)


def is_source_key(key):
    return bool(SOURCE_KEY_RE.match(str(key)))


def source_brand(key):
    return next((b for p, b in SOURCE_BRANDS.items() if str(key).startswith(p)), None)


# Transform only outgoing AI fields. Grouping, edits and overlap still use
# the original source identity. Never echo arbitrary user-defined device names.
_AI_SOURCES = {s.lower(): s for s in (
        "Marrow", "Apple Health", "Health", "Health Connect", "Samsung Health",
        "Google Fit", "Fitbit", "Strava", "Oura", "WHOOP",
        "Peloton", "Zwift", "Nike Run Club", "Runkeeper", "MapMyRun",
        "Komoot", "adidas Running", "Intervals.icu", "Concept2", "Polar",
        "Wahoo", "Suunto", "Nightscout", "Runalyze", "Tredict",
        "COROS", "Ride with GPS", "FatSecret", "Tanita", "Other app",
        "Watch", "Phone", "Android")}
_AI_DEVICES = (
        "Garmin", "Apple Watch", "Galaxy Watch", "Pixel Watch", "iPhone",
        "iPad")


def ai_source_label(value):
    if not value:
        return value
    if isinstance(value, str):
        value = re.sub(r" #[0-9a-f]{32}$", "", value)
    if isinstance(value, str) and re.fullmatch(r"Garmin (?:Forerunner|Edge|Instinct|Venu|[Vv][ií]voactive|[Ff][eē]nix|Enduro|Epix) [0-9]{1,4}[SsXx]?(?: (?:Plus|Pro|Solar|Music|LTE|Sapphire|AMOLED)){0,2}", value, flags=re.IGNORECASE | re.ASCII):
        return value
    name = str(value).strip().lower()
    for label in _AI_DEVICES:
        if label.lower() in name:
            return label
    return _AI_SOURCES.get(name, "Other app")


def load_token(path):
    """The token kept in `path`, made on first run. Created owner-only
    from the start (no moment where another account can read it), and
    an empty or blank file gets a new token: an empty token would match
    a request that sends none."""
    if path.exists():
        tok = path.read_text().strip()
        if tok:
            try:
                if path.stat().st_mode & 0o077:
                    path.chmod(0o600)
            except OSError:
                pass
            return tok
        path.unlink()
    tok = secrets.token_urlsafe(24)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(tok)
    return tok


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def event_offset(value, fallback):
    """Old clients only send the batch offset. Ignore malformed overrides."""
    return value if type(value) is int and -50400 <= value <= 50400 else fallback


def _instant_us(iso):
    utc = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    delta = utc - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds


def event_times(cur, workout, uid, sample, offset, start, end):
    """An older sender knows one batch zone. Preserve a more precise
    zone only for the same UUID and instant, independently at each end."""
    a = event_offset(sample.get("tz_offset_seconds"), None)
    b = event_offset(sample.get("end_tz_offset_seconds"), None)
    # Most modern clients send both. Legacy lookups use the unique UUID index.
    if a is None or b is None:
        table = "workouts" if workout else "records"
        previous = cur.execute(
            "SELECT start_date,end_date,zoned_start_us,zoned_end_us FROM " + table +
            " WHERE uuid=? AND (zoned_start_us IS NOT NULL OR zoned_end_us IS NOT NULL)",
            (uid,)).fetchone()
        if previous:
            def retained(iso, stamp, formatted):
                if stamp is None or stamp != _instant_us(iso) or not formatted:
                    return None
                # Stored dates use a space before %z and compact offsets.
                # Older Python ISO parsers require the colon in the offset.
                try:
                    old = datetime.strptime(formatted, "%Y-%m-%d %H:%M:%S %z")
                except (TypeError, ValueError):
                    return None
                delta = old.utcoffset()
                if delta is not None and _instant_us(old.isoformat()) // 1000000 == stamp // 1000000:
                    return int(delta.total_seconds())
                return None
            if a is None:
                a = retained(start, previous[2], previous[0])
            if b is None:
                b = retained(end, previous[3], previous[1])
    local_a = offset if a is None else a
    start_s, day = local_strings(start, local_a)
    end_s, _ = local_strings(end, local_a if b is None else b)
    return (start_s, end_s, day, _instant_us(start) if a is not None else None,
            _instant_us(end) if b is not None else None)


def local_strings(iso_utc, offset_s):
    """UTC instant -> device-local strings. The day must come from the
    DEVICE's timezone. Server-side days are the classic off-by-one."""
    dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
    dt = dt.astimezone(timezone(timedelta(seconds=offset_s)))
    return dt.strftime("%Y-%m-%d %H:%M:%S %z"), dt.strftime("%Y-%m-%d")


# What the app's medication list calls its items (1.7.2).
MED_KINDS = ("medication", "supplement", "vitamin")
MED_MAX_ITEMS = 500
MED_MAX_DOSES_PER_DAY = 200
MED_NAME, MED_DOSE = 80, 40


def _med_text(value, cap):
    return " ".join(str(value or "").split())[:cap]


def _med_kind(value):
    kind = str(value or "").lower()
    return kind if kind in MED_KINDS else "medication"


# A set's kind, as the app stores it (1.5): warm-ups are listed but never
# progress, volume or muscle credit, the same rule the phone applies.
SET_KINDS = ("work", "warmup", "failure", "drop")


# ConnectCopy may deliver only verified day values for a quantity when
# all the user's readings predate its raw sample window. Only recognise
# declared HealthKit quantities here. Other daily keys (labs, direct
# sources, derived values) keep their own visibility and naming rules.
_DAY_QUANTITIES = (CUMULATIVE_TYPES | set(PERCENT_TYPES) | set(APP_KEYS.values())
                   | {t for t, _ in KEYMAP.values()}
                   | {"HKQuantityTypeIdentifier" + name for name in (
                       "WalkingSpeed", "WalkingStepLength", "PhysicalEffort",
                       "HeadphoneAudioExposure", "EnvironmentalAudioExposure",
                       "RunningPower", "RunningSpeed", "RunningStrideLength",
                       "RunningVerticalOscillation", "CyclingPower", "CyclingSpeed",
                       "CyclingCadence")})
_DAY_ALIASES = {k: t for t in _DAY_QUANTITIES for k in app_keys(t)}
_DAY_VALID = (REAL_DAY + " AND value BETWEEN -1.7976931348623157e308 "
              "AND 1.7976931348623157e308")


class Mirror:
    def __init__(self, data_dir):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / "mirror.sqlite"
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.executescript(SCHEMA)
        self.conn.executescript(WB_SCHEMA)
        self._add_columns("strength_sets", {"kind": "TEXT", "rir": "REAL",
                                            "program_id": "TEXT",
                                            "program_day": "INTEGER"})
        # 1.7.1: the entry id of a sample an AI logged (water, weight).
        self._add_columns("records", {"entry_id": "TEXT"})
        # When a sample first arrived here (2026-12). Empty on rows from
        # before, which read as having arrived long ago.
        self._add_columns("records", {"seen": "REAL"})
        # 1.9.1: an insulin record's delivery reason, basal or bolus, as
        # Apple Health marks it. Empty on rows from before, and on rows a
        # writer left unmarked: those read as unknown.
        self._add_columns("records", {"kind": "TEXT"})
        # 1.9.1: the single records a direct source brings beside its day
        # values (Nightscout's glucose readings, insulin and carbs). Kept
        # apart from `records`: a source's key is its own metric, so
        # nothing here is ever added to an Apple Health total.
        self.conn.executescript(SOURCE_SAMPLES_SCHEMA)
        # Null on older rows. Only an explicitly zoned instant gets a marker.
        for table in ("records", "workouts"):
            self._add_columns(table, {"zoned_start_us": "INTEGER", "zoned_end_us": "INTEGER"})
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_records_entry "
                          "ON records (entry_id) WHERE entry_id IS NOT NULL")
        self.conn.commit()
        self.staging = data_dir / "staging"
        self.staging.mkdir(exist_ok=True)

    STAGING_KEEP_DAYS = 30

    def _prune_staging(self):
        """Raw pushes older than a month go. The tables hold the data and
        a day's file is only a replay aid, not an archive that grows forever."""
        floor = (datetime.now() - timedelta(days=self.STAGING_KEEP_DAYS)).strftime("%Y-%m-%d")
        for f in self.staging.glob("*.jsonl"):
            if f.stem < floor:
                try:
                    f.unlink()
                except OSError:
                    pass

    # ---- ingest (Marrow push protocol. Idempotent on uuid) ----


    def _add_columns(self, table, columns):
        """Additive migration: columns a newer app sends to a mirror created
        by an older one (the app's own store migrates the same way)."""
        have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
        for name, typ in columns.items():
            if name not in have:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
        self.conn.commit()
    def ingest(self, payload):
        """One push from the phone, all of it or none of it.

        A payload this server cannot read raises ValueError, which the
        caller answers with a 4xx: the app then drops that one entry and
        keeps going. Any other answer makes the app send the same entry
        again for ever, with everything behind it waiting. Whatever goes
        wrong, nothing half written is left for the next request to
        commit (a diary day emptied and not refilled, say)."""
        if not isinstance(payload, dict):
            raise ValueError("body must be a JSON object")
        try:
            return self._ingest(payload)
        except ValueError:
            self.conn.rollback()
            raise
        except (TypeError, AttributeError, KeyError, IndexError,
                OverflowError) as e:
            # A field of the wrong shape (a list where a number belongs,
            # a number too large for a clock). The raw payload is already
            # in staging.
            self.conn.rollback()
            raise ValueError("malformed payload: " + type(e).__name__)
        except sqlite3.Error as e:
            self.conn.rollback()
            # sqlite refusing a value it was handed (a list or an object
            # in a number's place, an integer past 64 bits) is the
            # payload's fault. A locked or full database is this server's
            # and stays a server error, so the phone tries again later.
            if (isinstance(e, (sqlite3.InterfaceError, sqlite3.ProgrammingError))
                    and "binding parameter" in str(e)) \
                    or isinstance(e, (sqlite3.IntegrityError, sqlite3.DataError)):
                raise ValueError("malformed payload: a value of the wrong type")
            raise
        except BaseException:
            self.conn.rollback()
            raise

    def _ingest(self, payload):
        stream = str(payload.get("stream") or "")
        hk_type = str(payload.get("hk_type") or "")
        if not hk_type.startswith("HK"):
            hk_type = STREAM_TYPES.get(stream) or CATEGORY_TYPES.get(stream) or hk_type
        try:
            native_scale = float(payload.get("native_scale") or 1)
        except (TypeError, ValueError, OverflowError):
            native_scale = 1.0
        try:
            offset = int(payload.get("tz_offset_seconds") or 0)
        except (TypeError, ValueError):
            offset = 0
        added = payload.get("added") or []
        deleted = payload.get("deleted") or []
        if stream not in ("strength_session", "diary_day", "daily_series",
                          "medications") and (
                not isinstance(added, list) or not isinstance(deleted, list)
                or not all(isinstance(x, dict) for x in added)):
            raise ValueError("added/deleted must be lists (of objects)")

        # Raw staging first. Everything downstream is rebuildable.
        stamp = datetime.now().strftime("%Y-%m-%d")
        if stamp != getattr(self, "_staging_day", None):
            self._staging_day = stamp
            self._prune_staging()
        with open(self.staging / f"{stamp}.jsonl", "a") as fh:
            fh.write(json.dumps(payload, separators=(",", ":")) + "\n")

        # Diary days arrive whole and replace whole: any edit or delete on
        # the phone re-sends the day's final state, so latest-wins keeps
        # the mirror exact.
        if stream == "diary_day":
            day = str(payload.get("day") or "")
            entries = payload.get("entries") or []
            if not DAY_RE.match(day) or not isinstance(entries, list):
                raise ValueError("diary_day needs day (YYYY-MM-DD) and entries")
            if not real_day(day):
                raise ValueError(f"diary_day: {day} is not a real date")
            cur = self.conn.cursor()
            # Sequence numbers belong to an installation. Old clients without
            # this optional identifier and new installs keep working after a reset.
            sender, seq = payload.get("diary_sender"), payload.get("seq")
            if (isinstance(sender, str) and re.fullmatch(r"[a-fA-F0-9-]{36}", sender)
                    and type(seq) is int and 0 < seq < 2**63):
                key = "diary_seq:" + sender + ":" + day
                last = cur.execute("SELECT v FROM wb_state WHERE k=?", (key,)).fetchone()
                if last and int(last[0]) >= seq:
                    return {"ok": True, "stream": stream, "added": 0, "deleted": 0,
                            "ignored": len(entries)}
                self._set_state(key, seq)
            elif not sender and type(seq) is int and 0 < seq < 2**63:
                # Old senders can restart at 1. Never suppress a new edit just
                # because its number is smaller. Recognise an exact prior
                # payload replayed behind a later mutation of the same day.
                key = "diary_replay:" + day
                previous = cur.execute("SELECT v FROM wb_state WHERE k=?", (key,)).fetchone()
                recent = json.loads(previous[0]) if previous else []
                raw = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
                fingerprint = [seq, hashlib.sha256(raw).hexdigest()]
                if recent and seq < recent[-1][0] and fingerprint in recent:
                    return {"ok": True, "stream": stream, "added": 0, "deleted": 0,
                            "ignored": len(entries)}
                if not recent or recent[-1] != fingerprint:
                    self._set_state(key, json.dumps(recent[-7:] + [fingerprint]))
            cur.execute("DELETE FROM diary WHERE day=?", (day,))
            n = 0
            for e in entries:
                if not isinstance(e, dict):
                    continue
                cur.execute(
                    "INSERT INTO diary(entry_id,day,meal,name,grams,kcal,"
                    "protein,carbs,fat,logged_at,extra) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                    # Every column, the day too: an entry moved to another
                    # day whose new day arrives first must not stay filed
                    # under the old one (the old day's push would then
                    # delete it), and edited macros must not stay stale.
                    "ON CONFLICT(entry_id) DO UPDATE SET day=excluded.day,"
                    "meal=excluded.meal, name=excluded.name,"
                    "grams=excluded.grams, kcal=excluded.kcal,"
                    "protein=excluded.protein, carbs=excluded.carbs,"
                    "fat=excluded.fat, logged_at=excluded.logged_at,"
                    "extra=excluded.extra",
                    (str(e.get("id") or f"{day}:{n}"), day,
                     str(e.get("meal") or ""), str(e.get("name") or ""),
                     _finite(e.get("grams")), _finite(e.get("kcal")),
                     _finite(e.get("protein")), _finite(e.get("carbs")),
                     _finite(e.get("fat")), _finite(e.get("created")),
                     _json_text(e.get("extra") or {})))
                n += 1
            cur.execute("INSERT INTO ingest_log VALUES(?,?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"),
                         payload.get("seq"), stream, n, 0))
            # When this day's diary last arrived: from then on the diary
            # table, not the inbox, says what the day holds.
            self._set_state("diary_day:" + day, time.time())
            self.conn.commit()
            return {"ok": True, "stream": stream, "added": n, "deleted": 0,
                    "ignored": max(len(entries) - n, 0)}

        # The medication and supplement log (app 1.7.2): the whole list and
        # some days of doses, each day whole. The list replaces the list and
        # a named day replaces that day, so an item deleted or a tick undone
        # on the phone leaves nothing here. Days not named are kept.
        if stream == "medications":
            items = payload.get("items")
            days_map = payload.get("days") or {}
            if not isinstance(items, list) or not isinstance(days_map, dict):
                raise ValueError("medications needs items and days")
            cur = self.conn.cursor()
            # From here on this server lists the medications tool: the
            # phone has chosen to send them (listed_tools).
            self._set_state("medications", time.time())
            cur.execute("DELETE FROM med_items")
            n = 0
            for it in items[:MED_MAX_ITEMS]:
                if not isinstance(it, dict):
                    continue
                iid, name = str(it.get("id") or ""), _med_text(it.get("name"), MED_NAME)
                if not iid or not name:
                    continue
                usual = str(it.get("usual_time") or "")
                cur.execute(
                    "INSERT OR REPLACE INTO med_items(item_id,name,dose,kind,"
                    "usual_time,archived) VALUES(?,?,?,?,?,?)",
                    (iid, name, _med_text(it.get("dose"), MED_DOSE),
                     _med_kind(it.get("kind")),
                     usual if re.fullmatch(r"\d\d:\d\d", usual) else None,
                     1 if it.get("archived") is True else 0))
                n += 1
            n_days = ignored = 0
            for day, doses in days_map.items():
                day = str(day)
                if not real_day(day) or not isinstance(doses, list):
                    ignored += 1
                    continue
                cur.execute("DELETE FROM med_doses WHERE day=?", (day,))
                n_days += 1
                for d in doses[:MED_MAX_DOSES_PER_DAY]:
                    if not isinstance(d, dict):
                        continue
                    did, name = str(d.get("id") or ""), _med_text(d.get("name"), MED_NAME)
                    at = d.get("taken_at")
                    if (not did or not name or isinstance(at, bool)
                            or not isinstance(at, (int, float)) or at != at):
                        ignored += 1
                        continue
                    try:
                        clock = datetime.fromtimestamp(
                            at, timezone(timedelta(seconds=offset))).strftime("%H:%M")
                    except (OverflowError, OSError, ValueError):
                        ignored += 1
                        continue
                    cur.execute(
                        "INSERT OR REPLACE INTO med_doses(dose_id,item_id,name,dose,"
                        "kind,day,time,taken_at) VALUES(?,?,?,?,?,?,?,?)",
                        (did, str(d.get("item_id") or ""), name,
                         _med_text(d.get("dose"), MED_DOSE), _med_kind(d.get("kind")),
                         day, clock, float(at)))
                    n += 1
            cur.execute("INSERT INTO ingest_log VALUES(?,?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"),
                         payload.get("seq"), stream, n, 0))
            self.conn.commit()
            return {"ok": True, "stream": stream, "added": n, "deleted": 0,
                    "days": n_days, "ignored": ignored}

        # The phone's own verified day values (its DailyMath: per-source
        # dedup, the night rule, the plausibility filter), one payload per
        # metric with the days it recomputed. Where a day has one, every
        # read prefers it to this server's approximation from raw samples,
        # so the mirror says what the app says. Phones before 1.4.2 never
        # send it and nothing here depends on it.
        if stream == "daily_series":
            key = str(payload.get("type") or "")
            days_map = payload.get("days") or {}
            gone = payload.get("deleted") or []
            if not key or not isinstance(days_map, dict) or not isinstance(gone, list):
                raise ValueError("daily_series needs type and days")
            unit = str(payload.get("unit") or "")
            cur = self.conn.cursor()
            n = 0
            for day, v in days_map.items():
                if (not real_day(day) or isinstance(v, bool)
                        or not isinstance(v, (int, float))
                        or not -1.7976931348623157e308 <= v <= 1.7976931348623157e308):
                    continue
                cur.execute(
                    "INSERT INTO daily_verified(type,day,value,unit) VALUES(?,?,?,?) "
                    "ON CONFLICT(type,day) DO UPDATE SET value=excluded.value, "
                    "unit=excluded.unit", (key, str(day), float(v), unit))
                n += 1
            for day in gone:
                cur.execute("DELETE FROM daily_verified WHERE type=? AND day=?",
                            (key, str(day)))
            cur.execute("INSERT INTO ingest_log VALUES(?,?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"),
                         payload.get("seq"), stream, n, len(gone)))
            self.conn.commit()
            return {"ok": True, "stream": stream, "added": n, "deleted": len(gone),
                    "ignored": max(len(days_map) - n, 0)}

        # Strength sessions arrive whole and replace whole: the app's own
        # save semantics are latest-wins per session, so an edited workout
        # can never leave stale sets here.
        if stream == "strength_session":
            session = payload.get("session") or {}
            sets = payload.get("sets") or []
            sid = str(session.get("id") or "")
            if not sid or not isinstance(sets, list):
                raise ValueError("strength_session needs session.id and sets")
            unit = str(payload.get("unit") or "")
            name = str(session.get("name") or "Workout")
            # 1.5: the program this session completed, when it did.
            program_id = session.get("program_id")
            program_id = str(program_id) if program_id else None
            program_day = session.get("program_day")
            program_day = (int(program_day)
                           if isinstance(program_day, (int, float)) else None)
            cur = self.conn.cursor()
            cur.execute("DELETE FROM strength_sets WHERE session_id=?", (sid,))
            n = 0
            for s in sets:
                if not isinstance(s, dict):
                    continue
                done = str(s.get("done_at") or "")
                try:
                    done_s, day = local_strings(done, offset)
                except ValueError:
                    continue
                # 1.5: the set's kind (the app sends it only when it is not
                # a working set) and reps in reserve, when stored.
                kind = str(s.get("kind") or "work")
                if kind not in SET_KINDS:
                    kind = "work"
                rir = s.get("rir")
                rir = _finite(float(rir)) if isinstance(rir, (int, float)) else None
                cur.execute(
                    "INSERT INTO strength_sets(uuid,session_id,session_name,"
                    "exercise,idx,weight,unit,reps,done_at,day,muscles,"
                    "kind,rir,program_id,program_day) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(uuid) DO UPDATE SET weight=excluded.weight,"
                    "exercise=excluded.exercise,"
                    "session_name=excluded.session_name, idx=excluded.idx,"
                    "unit=excluded.unit,"
                    "reps=excluded.reps, done_at=excluded.done_at,"
                    "day=excluded.day, muscles=excluded.muscles,"
                    "kind=excluded.kind, rir=excluded.rir,"
                    "program_id=excluded.program_id,"
                    "program_day=excluded.program_day",
                    (str(s.get("id") or f"{sid}:{s.get('idx')}"), sid, name,
                     str(s.get("exercise") or ""), s.get("idx"),
                     _finite(s.get("weight")), unit, _finite(s.get("reps")), done_s, day,
                     json.dumps(s.get("muscles") or [],
                                separators=(",", ":")),
                     kind, rir, program_id, program_day))
                n += 1
            cur.execute("INSERT INTO ingest_log VALUES(?,?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"),
                         payload.get("seq"), stream, n, 0))
            self.conn.commit()
            return {"ok": True, "stream": stream, "added": n, "deleted": 0,
                    "ignored": max(len(sets) - n, 0)}

        # 1.9.1: single records of a direct source, under the source's own
        # key (nightscout_glucose). Servers before this ignored such a
        # push (no Apple type, nothing stored) and answered 200.
        if stream in SOURCE_SAMPLE_KEYS and not hk_type.startswith("HK"):
            return self._ingest_source_samples(stream, payload, added, deleted, offset)

        n_add = n_del = n_ignored = 0
        cur = self.conn.cursor()
        # Keep the provenance check and the upsert in the same write transaction.
        if not self.conn.in_transaction:
            cur.execute("BEGIN IMMEDIATE")
        arrived = time.time()
        # An id this push both stores and deletes. The two lists carry no
        # order and no times, so the only reading in which both mean
        # something is "taken away, then written again": the id stays, with
        # the values this push brings (see the deletes below). Where such a
        # sample was before, its day changed too.
        stored = set()
        touched = set()
        for u in {str(u) for u in deleted} & {str(s.get("uuid") or "") for s in added}:
            was = cur.execute("SELECT type, day FROM records WHERE uuid=?",
                              (u,)).fetchone()
            if was:
                touched.add(was)
        for s in added:
            uuid = str(s.get("uuid") or "")
            start = str(s.get("start") or "")
            end = str(s.get("end") or "")
            if not uuid or not start or not end:
                n_ignored += 1
                continue
            try:
                start_s, end_s, day, start_us, end_us = event_times(
                    cur, stream == "workout", uuid, s, offset, start, end)
            except ValueError:
                n_ignored += 1
                continue
            source = str(s.get("source") or "")
            device = str(s.get("device") or "")
            unit = str(s.get("unit") or "")
            value = s.get("value")
            # 1.7.1: a sample an AI logged carries its entry id.
            entry = s.get("entry")
            if not (isinstance(entry, str) and ENTRY_ID_RE.match(entry)):
                entry = None

            if stream == "workout":
                cur.execute("""
                    INSERT INTO workouts(uuid,activity_type,duration,duration_unit,
                        source_name,device,start_date,end_date,day,zoned_start_us,zoned_end_us)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(uuid) DO UPDATE SET duration=excluded.duration,
                        activity_type=excluded.activity_type, duration_unit=excluded.duration_unit,
                        source_name=excluded.source_name, device=excluded.device,
                        start_date=excluded.start_date, end_date=excluded.end_date,
                        day=excluded.day, zoned_start_us=excluded.zoned_start_us,
                        zoned_end_us=excluded.zoned_end_us
                    """, (uuid,
                          "HKWorkoutActivityType" + str(s.get("stage") or "Workout"),
                          _finite(value), unit, source, device, start_s, end_s, day, start_us, end_us))
                n_add += 1
                stored.add(uuid)
                continue

            value_row = False
            if stream == "sleep":
                row_type = "HKCategoryTypeIdentifierSleepAnalysis"
                text_value = STAGEMAP.get(str(s.get("stage") or ""),
                                          STAGEMAP["asleep"])
                num = None
            elif stream.startswith("symptom_") and hk_type.startswith("HK"):
                # Symptoms: the phone sends Apple's category value (severity
                # scale) in `stage`. Keep it as the number, not the duration.
                row_type = hk_type
                try:
                    num = float(s.get("stage"))
                except (TypeError, ValueError, OverflowError):
                    num = None
                text_value = str(s.get("stage") or "")
            elif stream == "state_of_mind" and hk_type.startswith("HK"):
                # State of Mind: valence is the number. Kind|labels|associations
                # travel in the text so the mood tool can say them in words.
                row_type = hk_type
                try:
                    num = float(value)
                except (TypeError, ValueError, OverflowError):
                    num = None
                text_value = str(s.get("stage") or "")
            elif stream in KEYMAP:
                value_row = True
                row_type, scale = KEYMAP[stream]
                try:
                    num = float(value) * scale
                except (TypeError, ValueError, OverflowError):
                    n_ignored += 1
                    continue
                text_value = repr(num)
            elif hk_type.startswith("HK"):
                value_row = True
                # Generic path: payload carries its own Apple-native type +
                # scale, so app streams added later land with zero server
                # updates.
                row_type = hk_type
                try:
                    num = float(value) * native_scale
                except (TypeError, ValueError, OverflowError):
                    n_ignored += 1
                    continue
                text_value = repr(num)
            else:
                n_ignored += 1   # unknown, kept in staging. Never 4xx
                continue

            if num is not None and not math.isfinite(num):
                if value_row:
                    n_ignored += 1   # the value is all there is
                    continue
                num = None           # a symptom or mood: keep the entry
            if row_type not in SAMPLE_TYPES:
                entry = None
            # 1.9.1: basal or bolus, as Apple Health marks an insulin
            # delivery. The phone sends the mark in `stage`.
            mark = str(s.get("stage") or "").lower() if row_type == INSULIN_TYPE else None
            mark = mark if mark in INSULIN_KINDS else None
            # Corrections do not necessarily include a matching tombstone.
            # Invalidate both affected totals, but preserve a verified score
            # on identical retries and on the initial history copy.
            previous = cur.execute(
                "SELECT type,day,source_name,start_date,end_date,num FROM records WHERE uuid=?",
                (uuid,)).fetchone()
            if previous and previous != (row_type, day, source, start_s, end_s, num):
                touched.add(previous[:2])
                touched.add((row_type, day))
            cur.execute("""
                INSERT INTO records(uuid,type,source_name,device,unit,
                    start_date,end_date,value,num,day,entry_id,seen,zoned_start_us,zoned_end_us,kind)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(uuid) DO UPDATE SET num=excluded.num,
                    kind=COALESCE(excluded.kind, records.kind),
                    type=excluded.type, unit=excluded.unit,
                    source_name=excluded.source_name, device=excluded.device,
                    value=excluded.value, start_date=excluded.start_date,
                    end_date=excluded.end_date, day=excluded.day,
                    zoned_start_us=excluded.zoned_start_us, zoned_end_us=excluded.zoned_end_us,
                    entry_id=COALESCE(excluded.entry_id, records.entry_id)
                """, (uuid, row_type, source, device, unit,
                      start_s, end_s, text_value, num, day, entry, arrived, start_us, end_us, mark))
            n_add += 1
            stored.add(uuid)

        for u in deleted:
            row = cur.execute("SELECT type, day FROM records WHERE uuid=?",
                              (str(u),)).fetchone()
            if str(u) in stored:
                # Deleted and written again in this one push: an edit that
                # kept its id (Health Connect, Android 1.7.4, sends both for
                # an edited meal). It stays as just stored. Until 2026-12
                # the delete ran last and the edited meal was gone here.
                # An iPhone never sends both: Apple Health gives a sample a
                # new id each time, and a delete on its own, or of an id an
                # earlier push stored, deletes as always.
                if row:
                    touched.add(row)
                continue
            cur.execute("DELETE FROM records WHERE uuid=?", (str(u),))
            n_del += cur.rowcount
            if row and cur.rowcount:
                touched.add(row)
            cur.execute("DELETE FROM workouts WHERE uuid=?", (str(u),))
            n_del += cur.rowcount
        # A sample taken away changes its day. The phone's own value for
        # that day (daily_series) was worked out with the sample in it, and
        # a phone up to 1.7.6 sends a new one only when a sample is added
        # that day, so a deleted meal or pour stayed in the day's total.
        # The value goes, the day reads from the samples that are left, and
        # the phone's next value for the day is taken as always.
        for row_type, day in touched:
            keys = sorted(app_keys(row_type))
            cur.execute(
                "DELETE FROM daily_verified WHERE day=? AND type IN (%s)"
                % ",".join("?" * len(keys)), (day, *keys))

        cur.execute("INSERT INTO ingest_log VALUES(?,?,?,?,?)",
                    (datetime.now().isoformat(timespec="seconds"),
                     payload.get("seq"), stream, n_add, n_del))
        self.conn.commit()
        return {"status": "ok", "added": n_add, "deleted": n_del,
                "ignored": n_ignored}

    def has_data(self):
        return any(self.conn.execute(f"SELECT EXISTS(SELECT 1 FROM {t})").fetchone()[0]
                   for t in ("records", "workouts", "strength_sets", "diary",
                             "daily_verified", "med_items", "med_doses"))

    def copy_note(self):
        """A line for the AI while the first copy is not here or still
        arriving, else None. No phone says when its copy to a server like
        this one starts or ends, so it goes by what this server knows: that
        nothing is here, or that the first push came less than an hour ago
        (as long as the hosted copy says it)."""
        if not self.has_data():
            return COPY_MISSING_NOTE
        first = self.conn.execute(
            "SELECT ts FROM ingest_log ORDER BY rowid LIMIT 1").fetchone()
        try:
            age = time.time() - datetime.fromisoformat(first[0]).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            return None
        return COPY_STARTED_NOTE if abs(age) < COPY_FRESH else None

    # ---- a direct source's single records (app 1.9.1) ----

    def _ingest_source_samples(self, key, payload, added, deleted, offset):
        """Nightscout's glucose readings, insulin and carbs, one row each.
        Idempotent on the id. On a hosted copy rows older than the raw
        window are not kept: the source's day values carry those days."""
        floor = self._floor(self.raw_days) if getattr(self, "raw_days", None) else None
        cur = self.conn.cursor()
        arrived = time.time()
        n_add = n_del = n_ignored = n_deep = 0
        for s in added[:SOURCE_SAMPLES_PUSH]:
            uuid = str(s.get("uuid") or "")[:120]
            start = str(s.get("start") or "")
            value = s.get("value")
            if (not uuid or not start or isinstance(value, bool)
                    or not isinstance(value, (int, float)) or not math.isfinite(value)):
                n_ignored += 1
                continue
            try:
                start_s, end_s, day, start_us, _end_us = event_times(
                    cur, False, uuid, s, offset, start, str(s.get("end") or start))
            except ValueError:
                n_ignored += 1
                continue
            if floor and day < floor:
                n_deep += 1
                continue
            mark = str(s.get("stage") or "").lower()
            cur.execute(
                "INSERT INTO source_samples(uuid,type,unit,start_date,end_date,num,kind,day,seen,"
                "zoned_start_us) VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(uuid) DO UPDATE SET type=excluded.type, unit=excluded.unit, "
                "start_date=excluded.start_date, end_date=excluded.end_date, num=excluded.num, "
                "kind=excluded.kind, day=excluded.day, zoned_start_us=excluded.zoned_start_us",
                (uuid, key, str(s.get("unit") or "")[:20], start_s, end_s, float(value),
                 mark if mark in INSULIN_KINDS else None, day, arrived, start_us))
            n_add += 1
        n_ignored += max(len(added) - SOURCE_SAMPLES_PUSH, 0)
        for u in deleted[:SOURCE_SAMPLES_PUSH]:
            cur.execute("DELETE FROM source_samples WHERE uuid=? AND type=?", (str(u), key))
            n_del += cur.rowcount
        if floor:
            cur.execute("DELETE FROM source_samples WHERE type=? AND day<?", (key, floor))
        over = cur.execute("SELECT COUNT(*) FROM source_samples WHERE type=?",
                           (key,)).fetchone()[0] - SOURCE_SAMPLES_KEEP
        if over > 0:
            cur.execute(
                "DELETE FROM source_samples WHERE rowid IN (SELECT rowid FROM source_samples "
                "WHERE type=? ORDER BY day, start_date LIMIT ?)", (key, over))
        cur.execute("INSERT INTO ingest_log VALUES(?,?,?,?,?)",
                    (datetime.now().isoformat(timespec="seconds"),
                     payload.get("seq"), key, n_add, n_del))
        self.conn.commit()
        out = {"status": "ok", "added": n_add, "deleted": n_del, "ignored": n_ignored}
        if n_deep:
            out["deep_dropped"] = n_deep
        return out

    def has_source_samples(self, key):
        return self.conn.execute(
            "SELECT 1 FROM source_samples WHERE type=? LIMIT 1", (key,)).fetchone() is not None

    def source_samples(self, key, days, limit, floor=None, ceil=None, before=None):
        """A source's single records, newest first: (start, end, value,
        unit, kind). `before` is a record's start, as for metric_samples:
        only records that began earlier come back."""
        floor, ceil = self._floor(days, floor), ceil or self.FAR
        cutoff = 2**63 - 1
        if before:
            at = _epoch(before)
            if at is None:
                try:
                    parsed = datetime.fromisoformat(str(before).replace("Z", "+00:00"))
                    at = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
                except (ValueError, OverflowError):
                    raise ValueError("Invalid sample cursor") from None
            cutoff = round(at * 1000000)
        # The absolute instant, as samples() orders: a row without its own
        # zone has a local label and the push's offset.
        instant = ("COALESCE(zoned_start_us, CAST(strftime('%s', substr(start_date,1,19)"
                   " || substr(start_date,21,3) || ':' || substr(start_date,24,2)) AS INTEGER)"
                   " * 1000000, CAST(strftime('%s',substr(start_date,1,19)) AS INTEGER)*1000000)")
        return self.conn.execute(
            f"SELECT start_date, end_date, num, unit, kind FROM source_samples "
            f"WHERE type=? AND day>=? AND day<=? AND {instant} < ? "
            f"ORDER BY {instant} DESC, uuid DESC LIMIT ?",
            (key, floor, ceil, cutoff, limit)).fetchall()

    # ---- insulin (app 1.9.1) ----

    def insulin_by_kind(self, days, totals, floor=None, ceil=None):
        """Each day's insulin as basal, bolus and unknown, from the single
        records that are here, for the days where they add up to the day's
        value in `totals` (what metric_daily says). A day whose records do
        not add up to it (the phone counted writers that overlap, or only
        its day value is kept here) gets no split, never one that
        disagrees with the total. With no chosen sources the writers are
        the ones the day's value counts (insulin_counted). Unmarked
        records are unknown, never guessed. {} when no record in the
        window carries a mark."""
        floor, ceil = self._floor(days, floor), ceil or self.FAR
        per, marked = {}, False
        for day, src, kind, num in self.conn.execute(
                "SELECT day, COALESCE(source_name,''), kind, num FROM records "
                "WHERE type=? AND day>=? AND day<=? AND num IS NOT NULL "
                "AND num BETWEEN 0 AND 1000000", (INSULIN_TYPE, floor, ceil)):
            name = kind if kind in INSULIN_KINDS else "unknown"
            marked = marked or name != "unknown"
            split = per.setdefault(day, {}).setdefault(src, {})
            split[name] = split.get(name, 0) + num
        if not marked:
            return {}
        counted = None
        out = {}
        for day, by_source in sorted(per.items()):
            if counted is not None:
                picked = [v for s, v in by_source.items() if s in counted]
            else:
                picked = insulin_counted(by_source, amount=lambda v: sum(v.values()))
            split = {}
            for one in picked:
                for name, v in one.items():
                    split[name] = split.get(name, 0) + v
            total = totals.get(day)
            if split and total is not None and abs(sum(split.values()) - total) <= 0.011:
                out[day] = {name: round(v, 3) for name, v in sorted(split.items())}
        return out

    def _insulin_instant(self, p):
        """When a dose was taken, seconds since 1970: its own instant when
        the call gave no time (`at`), else its day and time read on the
        phone's clock as last registered. None when neither reads."""
        at = p.get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at):
            return float(at)
        try:
            wall = datetime.strptime(f"{p.get('day')} {p.get('time')}", "%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            return None
        off = self.device().get("tz_offset_seconds") or 0
        return wall.replace(tzinfo=timezone(timedelta(seconds=off))).timestamp()

    def insulin_doses(self, without=None):
        """Every insulin entry an AI sent that is not cancelled, failed or
        undone, as it stands now: {entry id: {units, reason, at, day, time,
        said, created, gone}}. Corrections and removals sent since are applied
        in order, waiting ones too (they are about to happen). One whose
        undo is waiting is left out (it is about to be taken back).
        `without`: an inbox id to read as if it had never been sent, which
        is how the entry would stand once that item is undone."""
        now = time.time()
        floor = now - (WB_DAYS_BACK + 2) * 86400
        doses = {}
        for wid, payload, created, state, done_at in self.conn.execute(
                "SELECT id, payload, created, state, done_at FROM inbox WHERE kind='insulin' "
                "AND state IN ('queued','applied') AND created>? ORDER BY created, rowid", (floor,)):
            try:
                was = json.loads(payload)
            except ValueError:
                continue
            at = self._insulin_instant(was)
            if at is None:
                continue
            entry = f"{wid}-0"
            # Applied long ago and no longer among the records: the person
            # removed it on the phone.
            lost = (state == "applied" and (done_at or 0) < now - WB_UNMIRRORED_S
                    and not self.conn.execute("SELECT 1 FROM records WHERE entry_id=? LIMIT 1",
                                              (entry,)).fetchone())
            doses[entry] = {"units": was.get("units"), "reason": was.get("reason"), "at": at,
                            "day": was.get("day"), "time": was.get("time"), "created": created,
                            "said": insulin_said_at(was, at), "gone": bool(lost)}
        leaving = set()
        for (payload,) in self.conn.execute(
                "SELECT payload FROM inbox WHERE kind='undo' AND state='queued'"):
            try:
                leaving.add(str(json.loads(payload).get("target") or ""))
            except ValueError:
                pass
        for wid, kind, payload in self.conn.execute(
                "SELECT id, kind, payload FROM inbox WHERE kind IN ('edit','delete') "
                "AND state IN ('queued','applied') AND created>? ORDER BY created, rowid", (floor,)):
            if wid == without or wid in leaving:
                continue
            try:
                change = json.loads(payload)
            except ValueError:
                continue
            dose = doses.get(str(change.get("entry_id") or ""))
            if not dose:
                continue
            if kind == "delete":
                dose["gone"] = True
            else:
                given = change.get("set") or {}
                dose["units"] = given.get("units", dose["units"])
                dose["reason"] = given.get("reason", dose["reason"])
        return doses

    def insulin_repeat(self, units, reason, at, confirmed=False, skip=None, doses=None):
        """Why a dose would be a second copy of one that stands, or None.
        The same units, kind and minute is never there twice. The same
        units and kind for a time within ten minutes, sent within ten
        minutes, waits for the person's word that it was a second dose.
        `skip`: the entry that is itself being written again."""
        if at is None:
            return None
        now = time.time()
        near = None
        doses = self.insulin_doses() if doses is None else doses
        for entry, d in sorted(doses.items(), key=lambda kv: -kv[1]["created"]):
            if entry == skip or d["gone"] or d["units"] != units or d["reason"] != reason:
                continue
            said = f"{units:g} units, {reason}, at {d['said']}"
            if int(d["at"] // 60) == int(at // 60):
                return (f"That dose is already here ({said}, entry {entry}). Nothing was added: "
                        "the same units, kind and minute is never logged twice. If the person "
                        "took another dose, it has a time of its own: ask them for it.")
            if (near is None and not confirmed and now - d["created"] < INSULIN_REPEAT_S
                    and abs(d["at"] - at) < INSULIN_REPEAT_S):
                ago = max(int((now - d["created"]) // 60), 0)
                near = (f"The same dose was logged {ago} min ago ({said}, entry {entry}). Nothing "
                        "was added. If the person really took the same dose a second time, ask "
                        "them to confirm it, then call again with confirm_repeat true and its "
                        "own time.")
        # The same minute is looked for among all of them first.
        return near

    def insulin_undo_refusal(self, wid, payload):
        """Why taking back a removal or a correction of an insulin entry is
        refused, or None (also for anything that is not insulin). Taking a
        removal back writes the dose again, and taking a correction back
        writes it as it was. Both are a write of insulin: only while the
        phone takes insulin entries, and never next to a dose with the
        same units, kind and minute (logged again after the removal, say).
        The phone checks the same before it writes."""
        try:
            entry = str(json.loads(payload).get("entry_id") or "")
        except ValueError:
            return None
        m = ENTRY_ID_RE.match(entry)
        if not m or not self.conn.execute(
                "SELECT 1 FROM inbox WHERE id=? AND kind='insulin'", (m.group(1),)).fetchone():
            return None
        dev = self.device()
        if "insulin" not in (dev.get("kinds") or []):
            return insulin_off_entries(dev)
        doses = self.insulin_doses(without=wid)
        back = doses.get(entry)
        if not back:
            return None
        if self.insulin_repeat(back["units"], back["reason"], back["at"], confirmed=True,
                               skip=entry, doses=doses):
            return (f"Taking that back would put the same dose there twice ({back['units']:g} units, "
                    f"{back['reason']}, at {back['said']}): it was logged again since. "
                    "Nothing was changed. Remove the other entry first if this one is the one "
                    "to keep.")
        return None

    def keyed_write(self, idem_key):
        """(kind, payload) of the entry already sent under this idempotency
        key, None when there is none."""
        if idem_key in (None, ""):
            return None
        return self.conn.execute("SELECT kind, payload FROM inbox WHERE idem=? "
                                 "ORDER BY created DESC LIMIT 1",
                                 ("k:" + str(idem_key)[:100],)).fetchone()

    def status(self):
        c = self.conn
        total, days, lo, hi = c.execute(
            "SELECT COUNT(*), COUNT(DISTINCT day), MIN(day), MAX(day) "
            "FROM records").fetchone()
        last = c.execute("SELECT MAX(ts) FROM ingest_log").fetchone()[0]
        return {"records": total, "days": days, "first_day": lo,
                "last_day": hi, "last_ingest": last}

    def last_sync(self):
        """When the phone last pushed, on the phone's own clock and in the
        shape of "as_of" (YYYY-MM-DD HH:MM). The log keeps this server's
        local time, which read hours stale next to as_of for anyone not
        in the server's timezone."""
        last = self.status().get("last_ingest")
        try:
            t = datetime.fromisoformat(last)
        except (TypeError, ValueError):
            return last
        if t.tzinfo is None:
            t = t.astimezone()          # naive = this server's local time
        try:
            off = int(self.device().get("tz_offset_seconds") or 0)
            return t.astimezone(timezone(timedelta(seconds=off))).strftime(
                "%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OverflowError):
            return last

    # ---- write-back (see WB_SCHEMA) ----

    def device(self):
        row = self.conn.execute("SELECT v FROM wb_state WHERE k='device'").fetchone()
        if not row:
            return {}
        try:
            d = json.loads(row[0])
        except ValueError:
            return {}
        return d if isinstance(d, dict) else {}

    def _save_device(self, d):
        self._set_state("device", json.dumps(d, separators=(",", ":")))
        self.conn.commit()

    def _set_state(self, key, value):
        self.conn.execute(
            "INSERT INTO wb_state(k, v) VALUES(?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, str(value)))

    def device_settings(self, body):
        """The phone's own word on write-back: whether an AI may add
        entries, which kinds this app version can apply, where a push goes
        and which timezone "today" is in."""
        kinds = body.get("kinds")
        token = body.get("push_token") if body.get("write_enabled") is True else None
        try:
            offset = int(body.get("tz_offset_seconds") or 0)
        except (TypeError, ValueError):
            offset = 0
        targets = {}
        if isinstance(body.get("targets"), dict):
            for k, v in body["targets"].items():
                if (k in TARGET_BOUNDS and isinstance(v, (int, float))
                        and not isinstance(v, bool) and v == v and 0 <= v <= 1e6):
                    targets[k] = round(float(v), 1)
            if body["targets"].get("mode") in ("recommended", "custom"):
                targets["mode"] = body["targets"]["mode"]
        d = {
            "write_enabled": body.get("write_enabled") is True,
            "kinds": ([k for k in kinds if k in WRITE_KINDS or k in WRITE_CAPS]
                      if isinstance(kinds, list) else []),
            "targets": targets,
            "push_token": (token.lower()
                           if isinstance(token, str) and PUSH_TOKEN_RE.match(token)
                           else None),
            "push_env": ("sandbox" if body.get("push_env") == "sandbox"
                         else "production"),
            "app_version": str(body.get("app_version") or "")[:20],
            # Which kind of phone, by the push service it names (no token
            # is kept here): an Android phone has no insulin switch.
            "push_platform": "fcm" if body.get("push_platform") == "fcm" else "apns",
            "tz_offset_seconds": max(-50400, min(offset, 50400)),
            "updated": time.time(),
        }
        return d

    def set_device(self, body):
        d = self.device_settings(body)
        self._save_device(d)
        return d

    def clear_push_token(self):
        d = self.device()
        if d.get("push_token"):
            d["push_token"] = None
            self._save_device(d)

    def local_now(self):
        """Now on the phone's clock (naive), from the offset it reported."""
        off = self.device().get("tz_offset_seconds") or 0
        return (datetime.now(timezone.utc)
                + timedelta(seconds=off)).replace(tzinfo=None)

    def _expire_inbox(self, now):
        self.conn.execute(
            "UPDATE inbox SET state='expired', done_at=? "
            "WHERE state='queued' AND created<?", (now, now - WB_EXPIRE_S))

    def queue_write(self, kind, payload, client, idem_key=None):
        """Queue one entry for the phone. Returns {id, state, duplicate}."""
        dev = self.device()
        if not dev.get("write_enabled"):
            raise ValueError(WB_DISABLED)
        if kind not in (dev.get("kinds") or []):
            raise ValueError(WB_UPDATE)
        now = time.time()
        self._expire_inbox(now)
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if idem_key not in (None, ""):
            idem = "k:" + str(idem_key)[:100]
            row = self.conn.execute(
                "SELECT id, state FROM inbox WHERE idem=? "
                "ORDER BY created DESC LIMIT 1", (idem,)).fetchone()
        else:
            idem = "h:" + hashlib.sha256(f"{kind}|{body}".encode()).hexdigest()
            row = self.conn.execute(
                # Cancelled or undone: it was taken back, so the same call
                # again is a new request, not a repeat.
                "SELECT id, state FROM inbox WHERE idem=? AND created>? "
                "AND state NOT IN ('cancelled','undone') "
                "ORDER BY created DESC LIMIT 1",
                (idem, now - WB_DEDUP_S)).fetchone()
            if row and kind in ("edit", "targets") and self._changed_since(row[0], kind, payload, now):
                row = None
        if row:
            self.conn.commit()
            return {"id": row[0], "state": row[1], "duplicate": True}
        waiting = self.conn.execute(
            "SELECT COUNT(*) FROM inbox WHERE state='queued'").fetchone()[0]
        if waiting >= WB_MAX_QUEUED:
            self.conn.commit()
            raise ValueError(WB_QUEUE_FULL)
        wid = "wb_" + secrets.token_hex(8)
        self.conn.execute(
            "INSERT INTO inbox(id, kind, payload, client, created, state, idem) "
            "VALUES(?,?,?,?,?,'queued',?)",
            (wid, kind, body, str(client or "Your AI")[:60], now, idem))
        self.conn.commit()
        return {"id": wid, "state": "queued", "duplicate": False}

    def _changed_since(self, wid, kind, payload, now):
        """Whether the same entry (or the targets) got another change after
        this one. An edit sets a value, so 300, 350, 300 is three changes
        and only the same one twice in a row is a repeat. What adds
        something new (a meal, a glass of water) is compared with every
        call of the last two minutes, as always: two sent together and both
        sent again must not add up."""
        for other, text in self.conn.execute(
                "SELECT id, payload FROM inbox WHERE kind=? AND created>? "
                "AND state NOT IN ('cancelled','undone') "
                "ORDER BY created DESC, rowid DESC", (kind, now - WB_DEDUP_S)):
            if kind == "targets" or json.loads(text).get("entry_id") == payload.get("entry_id"):
                return other != wid
        return False

    def inbox_items(self, limit=WB_INBOX_PAGE):
        """What the phone still has to apply, oldest first."""
        self._expire_inbox(time.time())
        self.conn.commit()
        rows = self.conn.execute(
            "SELECT id, kind, payload, client, created FROM inbox "
            "WHERE state='queued' ORDER BY created, rowid LIMIT ?",
            (limit + 1,)).fetchall()
        items = [{"id": wid, "kind": kind, "payload": json.loads(payload),
                  "client": client or "Your AI", "created": created}
                 for wid, kind, payload, client, created in rows[:limit]]
        return {"items": items, "more": len(rows) > limit}

    def inbox_ack(self, results):
        """The phone's report. Idempotent: a second report for the same id
        changes nothing."""
        now = time.time()
        n = 0
        for r in (results if isinstance(results, list) else [])[:200]:
            if not isinstance(r, dict):
                continue
            wid = str(r.get("id") or "")
            row = self.conn.execute(
                "SELECT kind, payload, state, client FROM inbox WHERE id=?",
                (wid,)).fetchone()
            if not row:
                continue
            n += 1
            kind, payload, state, client = row
            if state not in ("queued", "cancelled"):
                continue
            ok = r.get("ok") is True
            ids = []
            if ok:
                ids = [str(x)[:80] for x in (r.get("entry_ids") or [])
                       if isinstance(x, (str, int))][:WB_MAX_ITEMS]
                result = {"entry_ids": ids}
            else:
                result = {"error": str(r.get("error") or "failed")[:200]}
            if state == "cancelled" and not ok:
                continue
            self.conn.execute(
                "UPDATE inbox SET state=?, done_at=?, result=? WHERE id=?",
                ("applied" if ok else "failed", now,
                 json.dumps(result, separators=(",", ":")), wid))
            if ok and kind == "undo":
                try:
                    target = str(json.loads(payload).get("target") or "")
                except ValueError:
                    target = ""
                self.conn.execute(
                    "UPDATE inbox SET state='undone', done_at=? "
                    "WHERE id=? AND state='applied'", (now, target))
            if (ok and state == "cancelled" and kind not in NO_UNDO_KINDS
                    and (kind not in SAMPLE_KINDS or ids)):
                # Cancelled after the phone had already fetched it: the
                # entry exists on the phone, so the cancel becomes an undo.
                self.conn.execute(
                    "INSERT INTO inbox(id, kind, payload, client, created, "
                    "state, idem) VALUES(?,?,?,?,?,'queued',?)",
                    ("wb_" + secrets.token_hex(8), "undo",
                     json.dumps({"target": wid, "entry_ids": ids},
                                sort_keys=True, separators=(",", ":")),
                     client, now, "k:undo:" + wid))
        self.conn.commit()
        return {"acked": n}

    def undo_write(self, wid, client, strict=True):
        """Take one earlier item back. A refusal raises (the single-id
        call) or, with strict off, comes back as {"status", "error"} so a
        list of ids can report each one."""
        def refuse(status, text):
            if strict:
                raise ValueError(text)
            return {"status": status, "id": wid, "error": text}

        wid = str(wid or "")
        row = self.conn.execute(
            "SELECT kind, state, result, payload FROM inbox WHERE id=?",
            (wid,)).fetchone()
        if not row:
            return refuse("not_found", "No entry with that id. "
                          "pending_entries lists the recent ones.")
        kind, state, result, payload = row
        if kind == "undo":
            return refuse("not_allowed", "That id is an undo, not an entry.")
        if kind == "insulin" and state == "applied" and insulin_closed(self.device()):
            # 1.9.1: taking a logged dose back removes it from Marrow and
            # Apple Health. Not with Insulin entries off: nothing could
            # bring it back. (One still waiting is only cancelled, below.)
            return refuse("not_allowed", insulin_off_entries(self.device()))
        if kind in ("delete", "edit") and state == "applied":
            # 1.9.1: for an insulin entry this writes a dose (again).
            why = self.insulin_undo_refusal(wid, payload)
            if why:
                return refuse("not_allowed", why)
        if state == "queued":
            self.conn.execute(
                "UPDATE inbox SET state='cancelled', done_at=? WHERE id=?",
                (time.time(), wid))
            self.conn.commit()
            return {"status": "cancelled", "id": wid,
                    "note": "It had not reached the phone yet, so nothing "
                            "was logged."}
        if state == "failed":
            return {"status": "failed", "id": wid,
                    "note": "The phone could not apply it, so there is "
                            "nothing to remove."}
        if state != "applied":
            return {"status": state, "id": wid}
        try:
            ids = json.loads(result or "{}").get("entry_ids") or []
        except ValueError:
            ids = []
        if kind in SAMPLE_KINDS:
            # A phone before 1.7.1 reported no ids for water and weight:
            # nothing names the samples, so nothing can take them back.
            if not ids:
                return refuse("not_allowed", WB_APP_ONLY)
            if "sampleids" not in (self.device().get("kinds") or []):
                return refuse("not_allowed", WB_UPDATE)
            try:
                day = str(json.loads(payload).get("day") or "")
            except ValueError:
                day = ""
            if day and day < self._floor(WB_DAYS_BACK):
                return refuse("too_old", WB_TOO_OLD)
        try:
            q = self.queue_write("undo", {"target": wid, "entry_ids": ids},
                                 client, idem_key="undo:" + wid)
        except ValueError as e:
            if strict:
                raise
            return {"status": ("queue_full" if str(e) == WB_QUEUE_FULL
                               else "not_allowed"), "id": wid, "error": str(e)}
        return {"status": "queued", "id": q["id"], "removes": wid,
                "new": not q["duplicate"]}

    def pending_entries(self, hours=48):
        rows = self.conn.execute(
            "SELECT id, kind, payload, created, state, result FROM inbox "
            "WHERE created>? ORDER BY created DESC LIMIT 100",
            (time.time() - hours * 3600,)).fetchall()
        out = []
        for wid, kind, payload, created, state, result in rows:
            try:
                p = json.loads(payload)
            except ValueError:
                p = {}
            e = {"id": wid, "kind": kind, "state": state,
                 "queued_at": datetime.fromtimestamp(created, timezone.utc)
                                      .strftime("%Y-%m-%dT%H:%M:%SZ")}
            if kind == "meal":
                items = p.get("items") or []
                e.update(day=p.get("day"), meal=p.get("meal"),
                         items=[i.get("name") for i in items],
                         kcal=round(sum(i.get("kcal") or 0 for i in items), 1))
            elif kind in SAMPLE_KINDS:
                e["day"] = p.get("day")
                if kind == "water":
                    e["ml"] = p.get("ml")
                elif kind == "insulin":
                    e.update(units=p.get("units"), insulin_kind=p.get("reason"))
                    at = p.get("at")
                    if isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at):
                        # Logged with no time: the instant, and no clock
                        # text from an offset that may be stale.
                        del e["day"]
                        e["at"] = insulin_instant_text(at)
                    else:
                        e["time"] = p.get("time")
                else:
                    e["kg"] = p.get("kg")
                if state == "applied":
                    try:
                        ids = json.loads(result or "{}").get("entry_ids") or []
                    except ValueError:
                        ids = []
                    if ids:
                        e["entry_ids"] = ids
            elif kind == "undo":
                e.update(removes=p.get("target"))
            elif kind in ("edit", "delete"):
                e.update(entry_id=p.get("entry_id"), day=p.get("day"))
            elif kind == "workout":
                e.update(day=p.get("day"), activity=p.get("activity"),
                         minutes=p.get("minutes"))
            elif kind == "strength":
                ex = p.get("exercises") or []
                e.update(day=p.get("day"), name=p.get("name"),
                         exercises=[x.get("name") for x in ex],
                         sets=sum(len(x.get("sets") or []) for x in ex))
            elif kind == "sleep":
                e.update(bedtime=p.get("bedtime"), wake=p.get("wake"))
            elif kind == "symptom":
                e.update(day=p.get("day"), symptom=p.get("symptom"),
                         severity=p.get("severity"))
            elif kind == "mood":
                e.update(day=p.get("day"), feeling=p.get("feeling"),
                         labels=p.get("labels"))
            elif kind == "targets":
                e.update(set=p.get("set"))
            if state == "failed":
                try:
                    e["error"] = json.loads(result or "{}").get("error")
                except ValueError:
                    pass
            out.append(e)
        return out

    def entry_day(self, entry_id):
        """The diary day an entry id belongs to: a row the phone has pushed,
        or a row a queued meal is about to become. None when unknown."""
        entry_id = str(entry_id or "")
        row = self.conn.execute(
            "SELECT day FROM diary WHERE entry_id=?", (entry_id,)).fetchone()
        if row:
            return row[0]
        m = re.match(r"^(wb_[0-9a-f]+)-(\d+)$", entry_id)
        if not m:
            return None
        row = self.conn.execute(
            "SELECT payload FROM inbox WHERE id=? AND kind='meal' "
            "AND state IN ('queued','applied')", (m.group(1),)).fetchone()
        if not row:
            return None
        try:
            p = json.loads(row[0])
        except ValueError:
            return None
        if int(m.group(2)) >= len(p.get("items") or []):
            return None
        return p.get("day")

    def sample_entry(self, entry_id):
        """A weight, water or body fat row an AI logged, by its entry id:
        (what, day). From the row the phone pushed, or from the inbox while
        the entry is still queued or was applied a moment ago and its push
        has not arrived. None when unknown, or once it is gone."""
        entry_id = str(entry_id or "")
        m = ENTRY_ID_RE.match(entry_id)
        if not m:
            return None
        row = self.conn.execute(
            "SELECT type, day FROM records WHERE entry_id=? "
            "ORDER BY start_date DESC LIMIT 1", (entry_id,)).fetchone()
        if row:
            return (SAMPLE_TYPES[row[0]], row[1]) if row[0] in SAMPLE_TYPES else None
        row = self.conn.execute(
            "SELECT kind, payload, state, done_at FROM inbox WHERE id=? "
            "AND kind IN ('water','weight','insulin')", (m.group(1),)).fetchone()
        if not row:
            return None
        kind, payload, state, done_at = row
        if not (state == "queued" or (
                state == "applied"
                and (done_at or 0) > time.time() - WB_SAMPLE_GRACE_S)):
            return None
        try:
            p = json.loads(payload)
        except ValueError:
            return None
        n = int(m.group(2))
        if n == 0:
            return kind, p.get("day")
        if n == 1 and kind == "weight" and p.get("body_fat_percent") is not None:
            return "bodyfat", p.get("day")
        return None

    def _removed_entries(self):
        """Diary rows an AI asked to remove and the phone has removed, as
        {entry id: when the phone said so}. An undone removal is not here
        (its state is undone)."""
        out = {}
        for payload, done_at in self.conn.execute(
                "SELECT payload, done_at FROM inbox WHERE kind='delete' "
                "AND state='applied' AND done_at>?",
                (time.time() - WB_UNMIRRORED_S,)):
            try:
                entry = json.loads(payload).get("entry_id")
            except ValueError:
                continue
            if isinstance(entry, str):
                out[entry] = max(out.get(entry, 0), done_at or 0)
        return out

    def _diary_seen(self):
        """{day: when its diary last arrived from the phone}."""
        seen = {}
        for k, v in self.conn.execute(
                "SELECT k, v FROM wb_state WHERE k LIKE 'diary_day:%'"):
            if not real_day(k[10:]):
                continue             # stored before such a day was refused
            try:
                seen[k[10:]] = float(v)
            except (TypeError, ValueError):
                pass
        return seen

    def _removed_not_pushed(self):
        """Entry ids the phone has removed for an AI while the diary table
        still holds the row: the day's push that says so is not here yet
        (it follows within seconds, or with the phone's next upload). The
        row is already gone in the app, so no read lists it."""
        gone = self._removed_entries()
        if not gone:
            return set()
        seen = self._diary_seen()
        out = set()
        marks = ",".join("?" * len(gone))
        for entry, day in self.conn.execute(
                f"SELECT entry_id, day FROM diary WHERE entry_id IN ({marks})",
                tuple(gone)):
            if seen.get(day, 0) <= gone[entry] + WB_PUSH_SLACK_S:
                out.add(entry)
        return out

    def _unmirrored_meals(self, floor, present, ceil=None):
        """Meals an AI queued that the diary table does not hold yet:
        still waiting for the phone, or applied with the phone's diary push
        for that day not here yet. Once that push has arrived the diary
        table is the truth (a row missing from it was deleted on the
        phone). Yields (day, entry). `present` holds the ids of the days
        asked for only, so a meal on a later day is left out by its day:
        until 2026-12 a window that ended yesterday listed a meal an AI
        had just logged today."""
        now = time.time()
        seen = self._diary_seen()
        rows = self.conn.execute(
            "SELECT id, payload, client, state, done_at, result FROM inbox "
            "WHERE kind='meal' AND state IN ('queued','applied') "
            "ORDER BY created, rowid").fetchall()
        gone = self._removed_entries() if rows else {}
        for wid, payload, client, state, done_at, result in rows:
            try:
                p = json.loads(payload)
            except ValueError:
                continue
            day = str(p.get("day") or "")
            items = p.get("items") or []
            if day < floor or (ceil and day > ceil):
                continue
            ids = []
            if state == "applied":
                if (done_at or 0) < now - WB_UNMIRRORED_S:
                    continue
                if seen.get(day, 0) > (done_at or 0) + WB_PUSH_SLACK_S:
                    continue
                try:
                    ids = json.loads(result or "{}").get("entry_ids") or []
                except ValueError:
                    ids = []
                # One of its rows is in the diary: the day's push came
                # after the meal was applied, so a row that is missing was
                # removed on the phone. Until 2026-12 a meal and the removal
                # of one of its foods applied in the same pass (the phone
                # was closed when both were asked for) kept that food
                # listed for a day, because the push followed the
                # acknowledgement by less than WB_PUSH_SLACK_S.
                if ids and any(i in present for i in ids):
                    continue
            per_item = len(ids) == len(items)
            for n, it in enumerate(items):
                if per_item and ids[n] in present:
                    continue
                # The phone has applied a delete_entry for this row.
                if state == "applied" and f"{wid}-{n}" in gone:
                    continue
                # The id the phone gives the row: inbox id + position.
                e = {"id": f"{wid}-{n}",
                     "meal": p.get("meal"), "name": it.get("name"),
                     "kcal": it.get("kcal"), "protein_g": it.get("protein_g"),
                     "carbs_g": it.get("carbs_g"), "fat_g": it.get("fat_g"),
                     "added_by": client or "Your AI", "entry": wid}
                if it.get("grams") is not None:
                    e["grams"] = it["grams"]
                if it.get("nutrients"):
                    e["nutrients"] = it["nutrients"]
                if state == "queued":
                    e["pending"] = True
                yield day, e

    # ---- reads for MCP ----

    def types(self):
        out = list(self.conn.execute(
            "SELECT type, unit, COUNT(*), MIN(day), MAX(day) FROM records "
            "GROUP BY type ORDER BY 3 DESC").fetchall())
        # What a direct source brought (Polar, Wahoo, Concept2, Intervals.icu,
        # Garmin) arrives as day values only, never raw rows. Each is its
        # own metric beside Apple Health's (polar_steps is not step_count),
        # so nothing here adds one to the other. The count is days.
        only_days = set()
        for t, unit, n, lo, hi in self.conn.execute(
                "SELECT type, MAX(unit), COUNT(*), MIN(day), MAX(day) "
                "FROM daily_verified GROUP BY type ORDER BY 3 DESC").fetchall():
            if t in _DAY_ALIASES:
                only_days.add(_DAY_ALIASES[t])
            elif is_source_key(t):
                if not (real_day(lo) and real_day(hi)):
                    n, lo, hi = self._real_span([t])
                    if not n:
                        continue
                out.append((t, unit, n, lo, hi))
        # One entry per quantity even if a previous app version used a
        # different alias. Count actual samples only, never one per day.
        seen = {row[0] for row in out}
        for t in sorted(only_days - seen):
            keys = sorted(app_keys(t))
            unit, lo, hi = self.conn.execute(
                "SELECT MAX(unit), MIN(day), MAX(day) FROM daily_verified "
                f"WHERE type IN ({','.join('?' * len(keys))}) AND {_DAY_VALID}", keys).fetchone()
            if lo and real_day(lo) and real_day(hi):
                out.append((t, unit, 0, lo, hi))
        return out

    def _real_span(self, keys):
        """(days, first, last) of the phone's day values under these keys,
        without a day no calendar has."""
        return self.conn.execute(
            "SELECT COUNT(*), MIN(day), MAX(day) FROM daily_verified "
            f"WHERE type IN ({','.join('?' * len(keys))}) AND {REAL_DAY}", keys).fetchone()

    def resolve(self, key):
        # The app's own keys work too (an agent moved from the phone's MCP
        # server keeps its vocabulary).
        key = (KEYMAP.get(key, (None,))[0] or APP_KEYS.get(key)
               or CATEGORY_TYPES.get(key) or STREAM_TYPES.get(key) or key)
        for (t,) in self.conn.execute("SELECT DISTINCT type FROM records"):
            if t == key or short_key(t) == key:
                return t
        quantity = key if key in _DAY_QUANTITIES else _DAY_ALIASES.get(key)
        if quantity:
            keys = sorted(app_keys(quantity))
            if self.conn.execute(
                    f"SELECT 1 FROM daily_verified WHERE type IN ({','.join('?' * len(keys))}) "
                    f"AND {_DAY_VALID} LIMIT 1", keys).fetchone():
                return quantity
        if is_source_key(key) and (self.conn.execute(
                "SELECT 1 FROM daily_verified WHERE type=? LIMIT 1", (key,)).fetchone()
                or self.has_source_samples(key)):
            return key
        return None

    # Every read takes a window of phone-local days: `days` back from the
    # phone's today (the day column was written on the phone's calendar, so
    # the server's clock must not pick the floor), or an explicit
    # floor..ceil, both inclusive. FAR leaves the top open.
    FAR = "9999-12-31"

    def today(self):
        return self.local_now().strftime("%Y-%m-%d")

    def _floor(self, days, floor=None):
        if floor:
            return floor
        return (self.local_now() - timedelta(days=days)).strftime("%Y-%m-%d")

    def verified(self, apple_type, floor, ceil):
        """The phone's own day values for a type (daily_series), under any
        key the app sends them by: its stream key or Apple's short name."""
        keys = app_keys(apple_type)
        marks = ",".join("?" * len(keys))
        # A mirror written before non-finite values were refused can hold
        # Infinity here. Such a day falls back to its samples.
        return {day: v for day, v in self.conn.execute(
            f"SELECT day, value FROM daily_verified WHERE type IN ({marks}) "
            "AND day>=? AND day<=?", (*sorted(keys), floor, ceil))
            if isinstance(v, (int, float)) and math.isfinite(v) and real_day(day)}

    def _activity_daily(self, apple_type, floor, ceil):
        """Automatic movement totals. The phone wins, including verified zero."""
        totals = self.verified(apple_type, floor, ceil)
        # Read just the (type, day) index first when the phone scored days.
        # Bound the SQL parameter count even for a long self-hosted history.
        def batches(days):
            for start in range(0, len(days), 128):
                group = days[start:start + 128]
                yield "day IN (" + ",".join("?" * len(group)) + ")", (apple_type, *group)

        if totals:
            days = self.conn.execute(
                "SELECT DISTINCT day FROM records WHERE type=? AND day BETWEEN ? AND ? ORDER BY day",
                (apple_type, floor, ceil))
            windows = batches([day for day, in days if day not in totals])
        else:
            windows = [("day BETWEEN ? AND ?", (apple_type, floor, ceil))]

        # larger_amount simply adds one source. Only take that shortcut
        # for exact nonnegative integers (9M * 1B < 2**53) and known
        # instants. Legacy timestamps may be unparseable and skipped.
        where = ("FROM records WHERE type=? AND num BETWEEN -1.7976931348623157e308 "
                 "AND 1.7976931348623157e308 AND ")
        slow = []
        for window, params in windows:
            groups = self.conn.execute(
                "SELECT day, MIN(COALESCE(source_name,'')), MAX(COALESCE(source_name,'')), "
                "MIN(typeof(zoned_start_us)='integer' AND num BETWEEN 0 AND 1000000000 "
                "AND num=CAST(num AS INTEGER)), COUNT(*), TOTAL(num) "
                + where + window + " GROUP BY day", params)
            for day, low, high, whole, count, amount in groups:
                if low == high and whole and count <= 9000000:
                    totals[day] = amount
                else:
                    slow.append(day)

        # Keep the original streaming rule for overlapping sources, legacy
        # timestamps, fractional distances and all other ambiguous days.
        def intervals():
            for window, params in batches(slow):
                rows = self.conn.execute(
                    "SELECT day,source_name,start_date,end_date,num,zoned_start_us,zoned_end_us "
                    + where + window + " ORDER BY day", params)
                for day, src, start, end, n, us, ue in _interval_batches(rows):
                    a = us / 1e6 if us is not None else _epoch(start)
                    b = ue / 1e6 if ue is not None else _epoch(end)
                    if a is not None:
                        yield day, src, a, b if b is not None else a, n
        totals.update(activity_totals(intervals()))
        return sorted(totals.items())

    def daily(self, apple_type, days, floor=None, ceil=None):
        floor, ceil = self._floor(days, floor), ceil or self.FAR
        left, settled = self.diet_state(apple_type)
        if left:
            # Marrow's own food samples the diary no longer accounts for
            # are left out, and a day that had one reads from the samples
            # that remain: the phone's value for it counted the leftover.
            totals = {}
            for uuid, day, source, num in self.conn.execute(
                    "SELECT uuid, day, source_name, num FROM records "
                    "WHERE type=? AND day>=? AND day<=? AND num IS NOT NULL AND num BETWEEN -1.7976931348623157e308 AND 1.7976931348623157e308",
                    (apple_type, floor, ceil)):
                if uuid not in left:
                    per = totals.setdefault(day, {})
                    per[source] = per.get(source, 0) + num
            rows = sorted((day, max(per.values())) for day, per in totals.items())
        elif apple_type in CUMULATIVE_TYPES and counts_larger(apple_type):
            return self._activity_daily(apple_type, floor, ceil)
        elif apple_type == INSULIN_TYPE:
            # 1.9.1: the writer with the largest total, as below, and
            # Marrow's own entries on top of it (insulin_counted).
            sums = {}
            for day, src, s in self.conn.execute(
                    "SELECT day, COALESCE(source_name,''), SUM(num) FROM records "
                    "WHERE type=? AND day>=? AND day<=? AND num IS NOT NULL AND num BETWEEN 0 AND 1000000 "
                    "GROUP BY day, source_name", (apple_type, floor, ceil)):
                sums.setdefault(day, {})[src] = s
            rows = sorted((day, sum(insulin_counted(by))) for day, by in sums.items())
        elif apple_type in CUMULATIVE_TYPES:
            # Phone and watch both record the same walk. A flat SUM
            # double-counts (observed +35% on steps). Per-source day totals,
            # richest source wins - the honest approximation of Apple's
            # interval-level dedup, and the same rule the app's math applies.
            rows = self.conn.execute(
                "SELECT day, MAX(s) FROM ("
                "  SELECT day, source_name, SUM(num) AS s FROM records"
                "  WHERE type=? AND day>=? AND day<=? AND num IS NOT NULL AND num BETWEEN -1.7976931348623157e308 AND 1.7976931348623157e308"
                "  GROUP BY day, source_name"
                ") GROUP BY day ORDER BY day", (apple_type, floor, ceil)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT day, AVG(num) FROM records "
                "WHERE type=? AND day>=? AND day<=? AND num IS NOT NULL AND num BETWEEN -1.7976931348623157e308 AND 1.7976931348623157e308 "
                "GROUP BY day ORDER BY day", (apple_type, floor, ceil)).fetchall()
        rows = [(day, v) for day, v in rows if v is not None and math.isfinite(v)]
        if apple_type in PERCENT_TYPES:
            rows = [(day, round(v * 100, 6)) for day, v in rows if math.isfinite(v * 100)]
        # A day the phone has scored itself reads the phone's number. Not a
        # food day that had a leftover (the phone counted it), and not one
        # whose samples the diary accounts for one by one (see diet_state).
        ver = self.verified(apple_type, floor, ceil)
        if left or settled:
            skip = settled.union(left.values())
            ver = {day: v for day, v in ver.items() if day not in skip}
        if not ver:
            return rows
        merged = dict(rows)
        merged.update(ver)
        return sorted(merged.items())

    def samples(self, apple_type, days, limit, floor=None, ceil=None, before=None, *, cursors=False,
                kinds=False):
        """Old timestamp bounds remain exclusive. A split tie needs a second key."""
        floor, ceil = self._floor(days, floor), ceil or self.FAR
        left = self.diet_leftovers(apple_type)
        stamp, _, tie = (before or self.FAR).partition("|")
        def digest(uid):
            return hashlib.sha256(str(uid).encode()).hexdigest()

        # Order by absolute instant, including the repeated hour. Legacy
        # rows have a local label and offset but no microsecond column.
        instant = ("COALESCE(zoned_start_us, CAST(strftime('%s', substr(start_date,1,19)"
                   " || substr(start_date,21,3) || ':' || substr(start_date,24,2)) AS INTEGER)"
                   " * 1000000, CAST(strftime('%s',substr(start_date,1,19)) AS INTEGER)*1000000)")
        boundary = ""
        cutoff = 2**63 - 1
        if tie:
            if not re.fullmatch("[a-f0-9]{64}", tie):
                raise ValueError("Invalid sample cursor")
            ids = self.conn.execute(
                f"SELECT uuid,{instant} FROM records WHERE type=? AND day>=? AND day<=? AND start_date=?",
                (apple_type, floor, ceil, stamp))
            match = next(((uid, start) for uid, start in ids if digest(uid) == tie), None)
            if match is None:
                raise ValueError("The sample cursor expired. Restart this window.")
            boundary, cutoff = match
        elif before:
            at = _epoch(stamp)
            if at is None:
                try:
                    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    at = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
                except (ValueError, OverflowError):
                    raise ValueError("Invalid sample cursor") from None
            cutoff = round(at * 1000000)
        rows = self.conn.execute(
            f"SELECT start_date, end_date, value, num, source_name, entry_id, uuid, {instant} AS instant, kind "
            "FROM records WHERE type=? AND day>=? AND day<=? "
            # Exclude legacy invalid numeric samples before pagination so
            # they cannot hide the next valid row. Keep text-only categories.
            "AND (num BETWEEN -1.7976931348623157e308 AND 1.7976931348623157e308 "
            "OR (num IS NULL AND LOWER(COALESCE(value,'')) NOT IN ('nan','inf','-inf','infinity','-infinity'))) "
            f"AND ({instant}, uuid) < (?, ?) "
            "ORDER BY instant DESC, uuid DESC LIMIT ?",
            (apple_type, floor, ceil, cutoff, boundary, limit + len(left) + 1)).fetchall()
        page = [r for r in rows if r[6] not in left]
        split = len(page) > limit and (page[limit-1][7] == page[limit][7]
                                       or page[limit-1][7] % 1000000 != 0)
        rows = []
        for i, r in enumerate(page[:limit]):
            cursor = r[0] + "|" + digest(r[6]) if split and i == limit-1 else None
            rows.append(r[:6] + ((cursor,) if cursors else ()) + ((r[8],) if kinds else ()))
        if apple_type in PERCENT_TYPES:
            # Apple hands these over as a fraction (0.97) and that is what
            # is stored. Every read says percent (97), as the app and the
            # phone's own MCP server do.
            rows = [(s, e, v, None if num is None else round(num * 100, 6), *rest)
                    for s, e, v, num, *rest in rows]
        return rows

    def diet_leftovers(self, apple_type):
        """{uuid: day} of the food samples no read counts (diet_state)."""
        return self.diet_state(apple_type)[0]

    DIET_NOTHING = ({}, frozenset())
    DIET_CACHE_S = 60

    def _read_stamp(self):
        """Changes whenever the database does, through this connection or
        another one."""
        return (self.conn.total_changes,
                self.conn.execute("PRAGMA data_version").fetchone()[0])

    def release_memory(self):
        """Drop what can be rebuilt from the database: the parsed diary
        and sqlite's page cache. For a server that keeps many mirrors
        open (Cloud MCP). The next read loads what it needs again."""
        self.__dict__.pop("_diet_cache", None)
        try:
            self.conn.execute("PRAGMA shrink_memory")
        except sqlite3.Error:
            pass

    def _cached(self, key, build):
        stamp = self._read_stamp()
        cache = self.__dict__.setdefault("_diet_cache", {})
        hit = cache.get(key)
        now = time.time()
        if hit and hit[0] == stamp and now - hit[1] < self.DIET_CACHE_S:
            return hit[2]
        out = build()
        if self._read_stamp() == stamp:
            cache[key] = (stamp, now, out)
        return out

    def _diary_rows(self):
        """Every diary row with its extras read, once per change of the
        database (a read of several nutrients asks for each of them)."""
        def build():
            out = []
            for entry, day, logged, kcal, protein, carbs, fat, extra in self.conn.execute(
                    "SELECT entry_id, day, logged_at, kcal, protein, carbs, fat, extra "
                    "FROM diary"):
                if not real_day(day):
                    continue         # stored before such a day was refused
                try:
                    nutrients = json.loads(extra) if extra and extra != "{}" else {}
                except ValueError:
                    nutrients = {}
                out.append((entry, day, logged,
                            {"kcal": kcal, "protein": protein, "carbs": carbs, "fat": fat},
                            nutrients if isinstance(nutrients, dict) else {}))
            return out
        return self._cached("rows", build)

    def diet_state(self, apple_type):
        """What the diary says about the food samples Marrow wrote to Apple
        Health, as (left, settled).

        `left` is {uuid: day} of the samples no read counts: the copy of a
        meal as it was before an edit, or of a food since removed. Apple
        Health keeps one when the phone could not take it out (it is locked
        when an AI's edit arrives: Apple Health can be written then, not
        read), and the phone sends on what Apple Health holds, so an edited
        1068 kcal dinner read as 523 + 915 + 1068 (support, 2026-12-08).

        The diary is the truth for food Marrow logged, and it is what the
        app's own screens add up. A sample counts as Marrow's when its
        source has written a sample that is a diary row to the second and
        the amount. Each of that source's samples is then paired with one
        diary row: same moment and amount first, same amount within a day
        after. One that pairs with no row, on a day whose diary this mirror
        holds, is left over only on evidence that its row changed or went:
          - a row logged at its moment has its own sample (an edit keeps
            the row's time and writes a new copy), or
          - an AI's delete_entry removed the row it matched, or
          - no row is at its moment and the day's diary arrived after the
            sample did, so the diary knew of it and no longer lists it.
        Short of that it is read. A row at its moment whose own sample is
        not here yet (the phone is locked: the diary push gets out, Apple
        Health cannot be read) is stood in for by the newest such sample,
        so an edited dinner reads as it was until its new copy arrives and
        never as nothing. A sample that got here after the day's last
        diary push is a new food whose row is on its way.

        Nothing is deleted: when the phone takes a leftover out of Apple
        Health, or the diary row arrives, the pairing follows. Water is not
        food here (a pour has no diary row), other apps' samples are never
        touched, and neither is a day with no diary.

        `settled` is the days whose every sample of this nutrient is
        Marrow's and pairs with a row of that day, every row with a sample.
        Such a day is the sum of its samples whatever the phone's own value
        for it says: a phone up to 1.7.6 did not work a day out again when
        a food was deleted, so its value could still hold the deleted food."""
        if not apple_type.startswith(DIET_PREFIX) or apple_type == DIET_WATER:
            return self.DIET_NOTHING
        return self._cached(apple_type, lambda: self._diet_state(apple_type))

    _R_OPEN, _R_PAIRED, _R_ELSEWHERE, _R_STOOD_IN = range(4)
    _S_OPEN, _S_PAIRED, _S_ELSEWHERE, _S_STANDS_IN = range(4)

    def _diet_state(self, apple_type):
        column = DIET_COLUMNS.get(apple_type)
        keys = app_keys(apple_type)
        removed = self._removed_not_pushed()
        pushed = self._diary_seen()
        known = set(pushed)
        rows = []            # [epoch, amount, day, state]
        gone = []            # (epoch, amount) of rows an AI removed
        for entry, day, logged, macros, nutrients in self._diary_rows():
            known.add(day)
            if column:
                amount = macros[column]
            else:
                amount = next((nutrients[k] for k in keys if k in nutrients), None)
            if not (isinstance(amount, (int, float)) and not isinstance(amount, bool)
                    and amount > 0 and isinstance(logged, (int, float))):
                continue
            if entry in removed:
                gone.append((float(logged), float(amount)))
            else:
                rows.append([float(logged), float(amount), day, self._R_OPEN])
        if not known or not (rows or gone):
            return self.DIET_NOTHING
        first = _shift(min(known), -1)
        samples = []         # [uuid, source, epoch, amount, day, state, arrived]
        unread = set()       # days with a sample whose time cannot be read
        for uuid, source, start, num, day, arrived in self.conn.execute(
                "SELECT uuid, source_name, start_date, num, day, seen FROM records "
                "WHERE type=? AND day>=? AND num IS NOT NULL ORDER BY rowid",
                (apple_type, first)):
            at = _epoch(start)
            if at is None:
                unread.add(day)
            else:
                samples.append([uuid, source or "", at, num, day, self._S_OPEN,
                                arrived or 0])
        if not samples:
            return self.DIET_NOTHING
        by_second = {}
        for r in rows:
            by_second.setdefault(int(r[0]), []).append(r)
        reach = int(DIET_MATCH_S) + 1

        def near(at):
            return [r for sec in range(int(at) - reach, int(at) + reach + 1)
                    for r in by_second.get(sec, ()) if abs(r[0] - at) <= DIET_MATCH_S]

        def pair(r, s):
            same = r[2] == s[4]
            r[3] = self._R_PAIRED if same else self._R_ELSEWHERE
            s[5] = self._S_PAIRED if same else self._S_ELSEWHERE

        ours, paired = set(), 0
        for s in samples:
            best = None
            for r in near(s[2]):
                gap = abs(r[0] - s[2])
                if (r[3] == self._R_OPEN and _same_amount(r[1], s[3])
                        and (best is None or gap < best[0])):
                    best = (gap, r)
            if best:
                pair(best[1], s)
                ours.add(s[1])
                paired += 1
        for at, amount in gone:
            # A removed row's sample says whose samples these are as well.
            ours.update(s[1] for s in samples if s[5] == self._S_OPEN
                        and abs(s[2] - at) <= DIET_MATCH_S and _same_amount(amount, s[3]))
        if not ours:
            return self.DIET_NOTHING
        by_day = {}
        for r in rows:
            if r[3] == self._R_OPEN:
                by_day.setdefault(r[2], []).append(r)
        for s in samples:
            if s[5] != self._S_OPEN or s[1] not in ours:
                continue
            for day in (s[4], _shift(s[4], -1), _shift(s[4], 1)):
                r = next((r for r in by_day.get(day, ())
                          if r[3] == self._R_OPEN and _same_amount(r[1], s[3])), None)
                if r:
                    pair(r, s)
                    paired += 1
                    break
        left = {}
        # Newest arrival first: the latest copy is the one that stands in.
        for s in reversed(samples):
            if s[5] != self._S_OPEN or s[1] not in ours or s[4] not in known:
                continue
            here = near(s[2])
            waiting = next((r for r in here if r[3] == self._R_OPEN), None)
            if waiting:
                waiting[3] = self._R_STOOD_IN
                s[5] = self._S_STANDS_IN
            elif (here
                  or any(abs(at - s[2]) <= DIET_MATCH_S and _same_amount(amount, s[3])
                         for at, amount in gone)
                  or pushed.get(s[4], 0) > s[6]):
                left[s[0]] = s[4]
        # More left over than paired: the pairing itself is off (a diary
        # that arrived in pieces, an app that stamps differently). Read
        # everything, as before.
        if len(left) > paired + len(gone):
            return self.DIET_NOTHING
        open_days = set(unread)
        open_days.update(r[2] for r in rows if r[3] != self._R_PAIRED)
        open_days.update(s[4] for s in samples
                         if s[1] not in ours
                         or (s[5] != self._S_PAIRED and s[0] not in left))
        settled = frozenset(s[4] for s in samples
                            if s[4] in known and s[4] not in open_days)
        return left, settled

    def workouts(self, days, floor=None, ceil=None):
        """Match the phone's WorkoutJoin at read time. Keep both source rows."""
        floor, ceil = self._floor(days, floor), ceil or self.FAR
        rows = self.conn.execute(
            "SELECT activity_type, start_date, end_date, duration, "
            "duration_unit, source_name, uuid FROM workouts WHERE day>=? AND day<=? ",
            (floor, ceil)).fetchall()
        third_party = ("strava", "nike", "runkeeper", "mapmyrun", "fitbit",
                       "garmin", "myfitnesspal", "peloton", "zwift", "komoot", "adidas")
        candidates, result = [], []
        for row in rows:
            try:
                start, end = (datetime.strptime(v, "%Y-%m-%d %H:%M:%S %z").timestamp()
                              for v in row[1:3])
            except (ValueError, TypeError, OverflowError):
                result.append(row)
                continue
            source = (row[5] or "").lower()
            rank = 0 if "watch" in source else 2 if any(x in source for x in third_party) else 1
            candidates.append(((rank, start - end, row[5] or "", row[6]), start, end, source, row))
        def health_id(v):
            # The phone's UUID(uuidString:): 8-4-4-4-12 hex, nothing else.
            parts = v.split("-")
            return ([len(p) for p in parts] == [8, 4, 4, 4, 12]
                    and all(c in "0123456789abcdefABCDEF" for p in parts for c in p))

        def apart(a, b, src, source, activity):
            # Two rows under one name are two workouts, except a direct
            # Garmin push ("garmin-...") beside its health store copy,
            # as the phone's WorkoutJoin.same has it.
            if src != source:
                return True
            # Missing stages are stored as HKWorkoutActivityTypeWorkout.
            # That placeholder cannot establish a same-source match.
            if activity in ("hkworkoutactivitytypeworkout", "hkworkoutactivitytype"):
                return False
            return ((a.startswith("garmin-") and health_id(b))
                    or (b.startswith("garmin-") and health_id(a)))

        # Bound the search to nearby hours. Do not expand malformed long ranges.
        buckets, long_rows = {}, []
        for _, start, end, source, row in sorted(candidates):
            sport = (row[0] or "").strip().lower()
            uid = row[6] if isinstance(row[6], str) else ""
            hours = range(int(start // 3600), int(end // 3600) + 1)
            if len(hours) > 48:
                near = [item for group in buckets.values() for item in group]
            else:
                near = [item for hour in hours for item in buckets.get((sport, hour), ())]
            if sport and any(other == sport and apart(uid, oid, src, source, sport) and
                             min(end, hi) - max(start, lo) >= .5 * max(60, end-start, hi-lo)
                             for other, src, lo, hi, oid in near + long_rows):
                continue
            result.append(row)
            item = (sport, source, start, end, uid)
            if len(hours) > 48:
                long_rows.append(item)
            else:
                for hour in hours:
                    buckets.setdefault((sport, hour), []).append(item)
        return [r[:6] for r in sorted(result, key=lambda r: (r[1], r[6]), reverse=True)]

    def nutrition(self, days, floor=None, ceil=None):
        """The meal diary: entries grouped by day, full nutrient detail."""
        floor, ceil = self._floor(days, floor), ceil or self.FAR
        rows = self.conn.execute(
            "SELECT day, meal, name, grams, kcal, protein, carbs, fat, "
            "logged_at, extra, entry_id FROM diary WHERE day>=? AND day<=? "
            "ORDER BY day, logged_at", (floor, ceil)).fetchall()
        out = {}
        present = {r[10] for r in rows}
        removed = self._removed_not_pushed()
        for (day, meal, name, grams, kcal, protein, carbs, fat,
             logged, extra, _entry) in rows:
            if _entry in removed or not real_day(day):
                continue
            e = {"id": _entry, "meal": meal, "name": name, "kcal": kcal,
                 "protein_g": protein, "carbs_g": carbs, "fat_g": fat}
            if grams is not None:
                e["grams"] = grams
            try:
                nutrients = json.loads(extra or "{}")
            except ValueError:
                nutrients = {}
            if nutrients:
                e["nutrients"] = nutrients
            out.setdefault(day, []).append(e)
        for day, e in self._unmirrored_meals(floor, present, ceil):
            out.setdefault(day, []).append(e)
        return [{"day": d, "entries": es} for d, es in sorted(out.items())]

    def strength(self, days, floor=None, ceil=None):
        """Sets + per-exercise progression + muscle-group volume, mirroring
        what the app's own strength pages derive. Epley for est. 1RM, and
        muscle attribution comes stored per set (the phone sends it. The
        server has no exercise catalog of its own). Every set is listed
        with its type. Warm-ups are not progression, volume or credit, the
        rule the app's rings and records follow."""
        floor, ceil = self._floor(days, floor), ceil or self.FAR
        rows = self.conn.execute(
            "SELECT uuid, session_id, session_name, exercise, idx, weight, "
            "unit, reps, done_at, day, muscles, kind FROM strength_sets "
            "WHERE day>=? AND day<=? ORDER BY done_at, rowid", (floor, ceil)).fetchall()

        def e1rm(w, r):
            if not w or not r:
                return 0.0
            return w if r == 1 else w * (1 + r / 30)

        sets, by_exercise, muscle = [], {}, {}
        for (_, sid, sname, ex, idx, w, unit, reps, done, day, mus, kind) in rows:
            w = w or 0.0
            reps = reps or 0
            kind = kind or "work"
            sets.append({"time": done, "session": sname, "exercise": ex,
                         "set": (idx or 0) + 1, "weight": w, "unit": unit,
                         "reps": reps, "set_type": kind,
                         "est_1rm": round(e1rm(w, reps), 1)})
            if kind == "warmup":
                continue
            by_exercise.setdefault(ex, {}).setdefault(sid, []).append(
                (day, w, reps))
            try:
                credits = json.loads(mus or "[]")
            except ValueError:
                credits = []
            for c in credits:
                g = c.get("group")
                cr = float(c.get("credit") or 0)
                if g:
                    m = muscle.setdefault(g, {"volume": 0.0, "set_credits": 0.0})
                    m["volume"] += w * reps * cr
                    m["set_credits"] += cr

        exercises = []
        for ex in sorted(by_exercise):
            sessions = []
            for sid, ss in by_exercise[ex].items():
                best = max(e1rm(w, r) for _, w, r in ss)
                heaviest = max(ss, key=lambda t: t[1])
                sessions.append({"date": min(d for d, _, _ in ss),
                                 "sets": len(ss),
                                 "top_weight": heaviest[1],
                                 "top_reps": heaviest[2],
                                 "est_1rm": round(best, 1),
                                 "volume": round(sum(w * r for _, w, r in ss), 1)})
            sessions.sort(key=lambda s: s["date"])
            exercises.append({"exercise": ex,
                              "best_est_1rm": max(s["est_1rm"] for s in sessions),
                              "sessions": sessions})

        return {"sets": sets, "exercises": exercises,
                "muscle_groups": [
                    {"group": g, "volume": round(v["volume"], 1),
                     "set_credits": round(v["set_credits"], 1)}
                    for g, v in sorted(muscle.items())]}

    def sends_medications(self):
        """Whether this phone has ever sent its medications. Until an app
        does (through 1.7.6 none does, they stay on the phone), there is
        nothing to read and the tool is not listed. The mark outlives an
        emptied copy, as the device registration does."""
        return self.conn.execute(
            "SELECT 1 FROM wb_state WHERE k='medications'").fetchone() is not None

    def medications(self, days, floor=None, ceil=None):
        """The medication and supplement list and the doses the person
        ticked, oldest first, with the same doses by day. A log the person
        keeps by hand: a day without a dose may be a day they did not log."""
        floor, ceil = self._floor(days, floor), ceil or self.FAR
        items = [{"name": name, "dose": dose or "", "kind": kind or "medication",
                  **({"usual_time": usual} if usual else {}),
                  "archived": bool(archived)}
                 for name, dose, kind, usual, archived in self.conn.execute(
                     "SELECT name, dose, kind, usual_time, archived FROM med_items "
                     "ORDER BY archived, name COLLATE NOCASE")]
        doses, daily = [], {}
        for day, clock, name, dose, kind in self.conn.execute(
                "SELECT day, time, name, dose, kind FROM med_doses "
                "WHERE day>=? AND day<=? ORDER BY taken_at, dose_id", (floor, ceil)):
            if not real_day(day):
                continue
            doses.append({"date": day, "time": clock or "", "name": name,
                          "dose": dose or "", "kind": kind or "medication"})
            daily.setdefault(day, []).append(f"{name} ({dose})" if dose else name)
        return {"note": "Logged by the user in Marrow. A dose is listed only when "
                        "they ticked it, so a missing one may simply not be logged.",
                "items": items, "doses": doses, "daily": daily}

    def symptoms_and_mood(self, days, floor=None, ceil=None):
        """Symptoms with Apple's severity words and State of Mind entries
        with their feelings, one entry each, newest last."""
        floor, ceil = self._floor(days, floor), ceil or self.FAR
        presence = {"HKCategoryTypeIdentifierSleepChanges",
                    "HKCategoryTypeIdentifierMoodChanges"}
        appetite = {"HKCategoryTypeIdentifierAppetiteChanges"}

        def severity(t, code):
            try:
                c = int(float(code))
            except (TypeError, ValueError):
                return "unspecified"
            if t in presence:
                return "present" if c == 0 else "not present"
            if t in appetite:
                return (["unspecified", "no change", "decreased", "increased"] + ["code %d" % c])[
                    c if 0 <= c <= 3 else 4]
            # Apple's "unspecified" (0) is a symptom present with no
            # severity. The Health app shows it as Present, and log_symptom
            # writes it for "present", so it reads back as that word.
            words = ["present", "not present", "mild", "moderate", "severe"]
            return words[c] if 0 <= c < len(words) else "code %d" % c

        def feeling(v):
            if v is None:
                return "unknown"
            # The seven values log_mood writes read back as the words it
            # took (a write and the read after it must agree). Any other
            # valence keeps the app's own scale (MoodSymptomExport.swift).
            for word, x in MOOD_FEELINGS.items():
                if abs(v - x) < 0.005:
                    return word
            if v < -0.6: return "very unpleasant"
            if v < -0.2: return "unpleasant"
            if v < -0.05: return "slightly unpleasant"
            if v <= 0.05: return "neutral"
            if v <= 0.2: return "slightly pleasant"
            if v <= 0.6: return "pleasant"
            return "very pleasant"

        symptom_ids = {"HKCategoryTypeIdentifier" + n for n in (
            "Headache Fatigue Nausea Dizziness Fever Coughing ShortnessOfBreath "
            "AbdominalCramps AppetiteChanges Acne BladderIncontinence Bloating BreastPain "
            "ChestTightnessOrPain Chills Constipation Diarrhea DrySkin Fainting "
            "GeneralizedBodyAche HairLoss Heartburn HotFlashes LossOfSmell LossOfTaste "
            "LowerBackPain MemoryLapse MoodChanges NightSweats PelvicPain "
            "RapidPoundingOrFlutteringHeartbeat RunnyNose SinusCongestion SkippedHeartbeat "
            "SleepChanges SoreThroat VaginalDryness Vomiting Wheezing").split()}
        out = []
        rows = self.conn.execute(
            "SELECT type, start_date, value, num, source_name FROM records "
            "WHERE day>=? AND day<=? AND (type LIKE 'HKCategoryTypeIdentifier%' "
            "OR type='HKStateOfMindTypeIdentifier') ORDER BY start_date",
            (floor, ceil)).fetchall()
        symptom_types = set()
        for t, s, v, num, src in rows:
            if t == "HKStateOfMindTypeIdentifier":
                parts = (v or "").split("|")
                kind = "daily mood" if parts[0] == "dailyMood" else "emotion"
                detail = feeling(num)
                if len(parts) > 1 and parts[1]:
                    detail += ", " + parts[1].replace(",", ", ")
                if len(parts) > 2 and parts[2]:
                    detail += " (" + parts[2].replace(",", ", ") + ")"
                out.append({"time": s[:16], "kind": kind, "valence": num, "feeling": detail,
                            "source": ai_source_label(src)})
            elif t in symptom_ids:
                name = short_key(t).replace("_", " ")
                try:
                    code = int(float(v))
                except (TypeError, ValueError):
                    code = None
                out.append({"time": s[:16], "kind": "symptom", "name": name,
                            "severity": severity(t, v), "severity_code": code,
                            "source": ai_source_label(src)})
                symptom_types.add(name)
        return {"entries": out, "symptom_types_seen": sorted(symptom_types),
                "scale": {"valence": "-1 very unpleasant to +1 very pleasant",
                          "severity": "Apple Health words"}}

    def sleep(self, days, gap_hours=3.0, min_hours=1.0, floor=None, ceil=None,
              nap_min_hours=0.25):
        """Sleep per wake day, by the app's exact rule (DailyMath.sleepSessions):
        asleep segments closer than `gap_hours` form one session, the
        longest session of at least `min_hours` that ends on a day is its
        night, and EVERY segment of that session counts (including the
        ones before midnight). Summing segments by their own calendar day
        drops the first hours of a night that starts before midnight,
        which is how a 6 h 52 m night reads as 5 h 13 m. Every other
        session of at least `nap_min_hours` that ends that day is a nap and
        counts toward the day too (app 1.7.8, after a nap was
        missing next to Apple Health). A day with naps only still counts,
        marked nap_only, and its bedtime and wake are the longest nap's.
        Awake minutes are reported but not counted as sleep, matching
        Apple Health's "time asleep". With an explicit floor the days are
        those that END on floor..ceil."""
        first = floor
        if floor:
            floor = (date.fromisoformat(floor) - timedelta(days=1)).isoformat()
        floor = self._floor(days + 1, floor)
        rows = self.conn.execute(
            "SELECT start_date, end_date, value, COALESCE(source_name, '') FROM records "
            "WHERE type='HKCategoryTypeIdentifierSleepAnalysis' AND day>=? AND day<=? "
            "ORDER BY start_date", (floor, ceil or self.FAR)).fetchall()
        names = {"AsleepCore": "core", "AsleepDeep": "deep", "AsleepREM": "rem",
                 "AsleepUnspecified": "asleep", "Awake": "awake"}

        def parse(s):
            # A fixed offset on each endpoint preserves local labels, while
            # comparisons and subtraction are by absolute instant.
            try:
                return datetime.strptime(s, "%Y-%m-%d %H:%M:%S %z")
            except ValueError:
                return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)

        segs = []
        for s, e, v, src in rows:
            stage = names.get(v.replace("HKCategoryValueSleepAnalysis", ""))
            if not stage:
                continue          # InBed and unknown values are not sleep
            try:
                a, b = parse(s), parse(e)
            except ValueError:
                continue
            if b > a:
                segs.append((a, b, stage, src))

        segs.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
        sessions, cur = [], None
        for a, b, stage, _src in segs:
            if stage == "awake":
                continue
            if cur and (a - cur[1]).total_seconds() / 3600 <= gap_hours:
                # Only the part past what the night already covers counts:
                # a ring and a watch recording the same night added up to
                # 17 h inside an 8.7 h window (support, 2026-11-29). The
                # app's DailyMath.sleepSessions has the same rule.
                fresh = max(0.0, (b - max(a, cur[1])).total_seconds()) / 3600
                cur[1] = max(cur[1], b)
                cur[2] += fresh
            else:
                if cur:
                    sessions.append(cur)
                cur = [a, b, (b - a).total_seconds() / 3600]
        if cur:
            sessions.append(cur)

        by_day = {}
        for a, b, h in sessions:
            if h < min(min_hours, nap_min_hours):
                continue
            by_day.setdefault(b.strftime("%Y-%m-%d"), []).append((a, b, h))

        tol = timedelta(minutes=20)
        out = []
        for key in sorted(by_day):
            # Longest first, the earlier start on a tie, as the app does.
            ranked = sorted(by_day[key], key=lambda x: (-x[2], x[0]))
            a, b, h = ranked[0]
            naps = sorted((x for x in ranked[1:] if x[2] >= nap_min_hours),
                          key=lambda x: x[0])
            is_night = h >= min_hours
            spans = [(a, b)] + [(x[0], x[1]) for x in naps]
            # Prefer the richest scorer for overlapping recordings. Retain
            # disjoint parts (including naps) from another device. Clip and
            # union same-source duplicates before ranking or summing stages.
            sources = {}
            for s, e, stage, src in segs:
                for sa, sb in spans:
                    lo, hi = (sa - tol, sb + tol) if stage == "awake" else (sa, sb)
                    if s < hi and e > lo:
                        sources.setdefault(src, set()).add((max(s, lo), min(e, hi), stage))

            def unique(parts):
                until = None
                for start, end, stage in sorted(parts):
                    if until is not None:
                        start = max(start, until)
                    if end > start:
                        yield start, end, stage
                        until = end

            scored = {}
            for src, parts in sources.items():
                asleep = list(unique(p for p in parts if p[2] != "awake"))
                if asleep:
                    scored[src] = asleep
            stages = {}
            covered = []
            def duration(p):
                return (p[1] - p[0]).total_seconds() / 60

            ranked_sources = sorted(scored, key=lambda src: (-sum(map(duration, scored[src])), src))
            for idx, src in enumerate(ranked_sources):
                for s, e, stage in scored[src]:
                    # Two scorers describing the same interval must not be
                    # spliced into a fabricated stage. Preserve whole handoffs.
                    if any(s < y and e > x for x, y in covered):
                        continue
                    stages[stage] = stages.get(stage, 0) + duration((s, e))
                    covered.append((s, e))
                if idx == 0:
                    awake = sum(duration(p) for p in unique(p for p in sources[src] if p[2] == "awake"))
                    if awake:
                        stages["awake"] = awake
            uncovered = (h + sum(x[2] for x in naps)) * 60 - sum(
                v for k, v in stages.items() if k != "awake")
            entry = {"night": key,
                     "bedtime": a.strftime("%Y-%m-%d %H:%M"),
                     "wake": b.strftime("%Y-%m-%d %H:%M"),
                     "asleep_hours": round(h + sum(x[2] for x in naps), 2),
                     "stages_min": {k: round(v) for k, v in sorted(stages.items())}}
            if uncovered >= 0.5:
                entry["unclassified_min"] = round(uncovered)
            if naps or not is_night:
                entry["night_hours"] = round(h, 2) if is_night else 0.0
                entry["naps"] = [{"start": x[0].strftime("%Y-%m-%d %H:%M"),
                                  "end": x[1].strftime("%Y-%m-%d %H:%M"),
                                  "hours": round(x[2], 2)}
                                 for x in (naps if is_night else [ranked[0]] + naps)]
            if not is_night:
                entry["nap_only"] = True
            out.append(entry)
        if first:
            return [n for n in out if first <= n["night"] <= (ceil or self.FAR)]
        return out[-days:]


# Every read takes `days` back from the phone's today, or an explicit
# from..to on the phone's calendar. The two are the same window either way.
_RANGE = {
    "from": {"type": "string",
             "description": "First day, YYYY-MM-DD on the phone's calendar "
                            "(optional, used instead of days)"},
    "to": {"type": "string",
           "description": "Last day, YYYY-MM-DD, inclusive (optional, "
                          "default today)"},
}
_DAY_ARG = {"type": "string",
            "description": "YYYY-MM-DD on the phone's calendar (default today)"}
_WINDOW_ARG = {"type": "integer",
               "description": "Days of history a value is scored against "
                              "(default 60, the app's own window, 7 to 90)"}


# Resolve only unambiguous read keys. Never change fields on a write,
# a source-specific metric or a target. Permissions use the resolved key.
_METRIC_ALIASES = {
    "steps": "step_count", "stepcount": "step_count",
    "hrv": "heart_rate_variability_s_d_n_n",
    "heart_rate_variability_sdnn": "heart_rate_variability_s_d_n_n",
    "hrv_sdnn": "heart_rate_variability_s_d_n_n",
    "weight": "body_mass", "body_weight": "body_mass",
    "active_calories": "active_energy_burned",
    "resting_hr": "resting_heart_rate", "rhr": "resting_heart_rate",
}


def canonical_metric(key):
    if not isinstance(key, str):
        return key
    return _METRIC_ALIASES.get(key.strip().lower().replace(" ", "_"), key)


def metric_arguments(name, args):
    if not isinstance(args, dict):
        return args
    if name in ("metric_daily", "metric_samples") and "metric" in args:
        key = canonical_metric(args["metric"])
        if key != args["metric"]:
            return dict(args, metric=key)
    if name == "baselines" and isinstance(args.get("metrics"), list):
        keys = [canonical_metric(k) for k in args["metrics"][:40]]
        if keys != args["metrics"][:40]:
            return dict(args, metrics=keys + args["metrics"][40:])
    return args


READ_ONLY_HINT = ("Writing is off for this connection. Use read tools only. "
                  "Do not try a write until the user enables it in Marrow. ")


def _days(text):
    return {"days": {"type": "integer", "description": text +
                     ". Longer lookbacks are capped. Split longer ranges "
                     "into non-overlapping calls. Use matching from and to dates for a single day."},
            **_RANGE}


_BY_DAY = {"type": "object", "additionalProperties": {"type": "number"},
           "description": "YYYY-MM-DD to value"}
_STRINGS = {"type": "array", "items": {"type": "string"}}

TOOLS = [
    {"name": "health_summary",
     "description": "The user's recent days as a plain table, one value "
                    "per day: steps, active calories, exercise minutes, "
                    "resting heart rate, heart rate variability, body weight, "
                    "calories eaten and hours asleep. For \"how am I doing\" "
                    "prefer daily_brief, which scores each value against the "
                    "user's own normal.",
     "inputSchema": {"type": "object", "properties":
                     _days("Recent days (default 3, max 30)")},
     "outputSchema": {"type": "object", "additionalProperties": _BY_DAY,
                      "description": "Metric key to its days"}},
    {"name": "list_metrics",
     "description": "Every Apple Health metric synced from the user's "
                    "iPhone, with its unit and the days it covers. Pass a "
                    "'key' from here to metric_daily, metric_samples or "
                    "baselines.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "metric_daily",
     "description": "One metric as one value per day (a day's total for "
                    "steps or calories, its average for heart rate and the "
                    "like). Prefer this to metric_samples for trends and "
                    "comparisons between days.",
     "inputSchema": {"type": "object", "properties": {
         "metric": {"type": "string", "description":
                    "Use a key from list_metrics. Common aliases include steps, "
                    "weight and HRV (SDNN). For daily sleep hours use sleep_hours."},
         **_days("Days back (default 30, max 400)")},
         "required": ["metric"]},
     "outputSchema": {"type": "object", "properties": {
         "metric": {"type": "string"}, "days": _BY_DAY}}},
    {"name": "metric_samples",
     "description": "The individual records behind one metric, each with "
                    "its time, value and source app or device, newest "
                    "first. Use it when the times of single readings "
                    "matter. For daily totals use metric_daily. When a "
                    "page is full (limit records), pass the last record's "
                    "cursor if present, otherwise its start, as before. A weight "
                    "(body_mass), water (dietary_water), body fat or insulin "
                    "record you logged carries an id that edit_entry and "
                    "delete_entry take. An insulin record says its kind: "
                    "basal, bolus or unknown. Nightscout's glucose (mg/dL), "
                    "insulin and carbs have single records too.",
     "inputSchema": {"type": "object", "properties": {
         "metric": {"type": "string", "description":
                    "Use a key from list_metrics. Common aliases include steps, "
                    "weight and HRV (SDNN). For sleep duration use sleep_log."},
         **_days("Days back (default 7, max 400)"),
         "limit": {"type": "integer",
                   "description": "Max records (default 200, max 1000)"},
         "before": {"type": "string",
                    "description": "Paging: cursor or start of the last record "
                                   "you already have. Returns the records "
                                   "before it."}},
         "required": ["metric"]}},
    {"name": "workouts",
     "description": "The user's workouts from Apple Health, from every app "
                    "and device: activity, start, end and duration.",
     "inputSchema": {"type": "object", "properties":
                     _days("Days back (default 30, max 400)")}},
    {"name": "nutrition_log",
     "description": "The meal diary: every logged food with full nutrient "
                    "detail, grouped by day. Each entry has an id: pass it "
                    "to edit_entry to correct the entry or to delete_entry "
                    "to remove it. Entries an AI added that the phone has "
                    "not applied yet are included and marked pending.",
     "inputSchema": {"type": "object", "properties":
                     _days("Days back (default 7, max 90)")}},
    {"name": "strength_log",
     "description": "Weightlifting detail: every set (exercise, weight, "
                    "reps, set_type: work, warmup, failure or drop) with "
                    "estimated 1RM, per-exercise progression, and volume "
                    "per muscle group. Warm-up sets are listed but left out "
                    "of progression, volume and muscle credits, as in the "
                    "app.",
     "inputSchema": {"type": "object", "properties":
                     _days("Days back (default 90, max 400)")},
     "outputSchema": {"type": "object", "properties": {
         "sets": {"type": "array"}, "exercises": {"type": "array"},
         "muscle_groups": {"type": "array"}}}},
    {"name": "symptoms_and_mood",
     "description": "Symptoms logged in the Health app with their severity in "
                    "words, and State of Mind entries (daily mood or momentary "
                    "emotion) with valence, feelings and what they were about. "
                    "Use this for questions about symptoms or mood the user "
                    "logged in Apple Health or Marrow.",
     "inputSchema": {"type": "object", "properties":
                     _days("Days back (default 30, max 400)")},
     "outputSchema": {"type": "object", "properties": {
         "entries": {"type": "array"}, "symptom_types_seen": _STRINGS,
         "scale": {"type": "object"}}}},
    {"name": "medications",
     "description": "The medications, supplements and vitamins the user tracks "
                    "in Marrow (name, dose as they wrote it, kind, usual time) "
                    "and each dose they ticked as taken, with a per-day list. "
                    "A dose appears only when they logged it, so a missing one "
                    "may simply not be logged. Read it back when asked. Do not "
                    "give dosing or medical advice from it.",
     "inputSchema": {"type": "object", "properties":
                     _days("Days back (default 30, max 400)")},
     "outputSchema": {"type": "object", "properties": {
         "items": {"type": "array"}, "doses": {"type": "array"},
         "daily": {"type": "object"}, "note": {"type": "string"}}}},
    {"name": "sleep_log",
     "description": "Sleep per wake day, exactly as the app and Apple "
                    "Health count it: the night's bedtime and wake time, hours "
                    "asleep including naps that ended that day (listed under "
                    "naps, with night_hours for the night alone), and minutes "
                    "per stage (core, deep, rem, awake). "
                    "Use this for any sleep question instead of raw "
                    "metric_samples, which cannot be summed by calendar day.",
     "inputSchema": {"type": "object", "properties":
                     _days("Nights back (default 7, max 90)")}},
    # The model-ready reads. Each answers in the app's own terms, scored
    # against the user's trailing normal with the math Home uses
    # (Core/Derive.swift), so an AI starts from a read that is already
    # true for this person instead of judging a number against the
    # population.
    {"name": "daily_brief",
     "description": "One day in the app's own terms: each key metric with "
                    "its value and a phrase against the user's own normal "
                    "(normal for you, above your normal, well below your "
                    "normal), food and water against the targets, last "
                    "night's sleep, training done, mood and symptoms, and "
                    "flags worth mentioning. Start here for how am I "
                    "doing, what should I know today, or before giving any "
                    "advice. Default day is the phone's today.",
     "inputSchema": {"type": "object", "properties": {
         "day": _DAY_ARG, "window": _WINDOW_ARG}},
     "outputSchema": {"type": "object", "properties": {
         "day": {"type": "string"}, "as_of": {"type": "string"},
         "metrics": {"type": "array"}, "food": {"type": "object"},
         "water": {"type": "object"}, "sleep": {"type": ["object", "null"]},
         "training": {"type": "object"}, "mood": {"type": "object"},
         "targets": {"type": ["object", "null"]}, "flags": _STRINGS,
         "data": {"type": "object"}}}},
    {"name": "baselines",
     "description": "The user's own normal per metric: mean and spread over "
                    "the trailing window, the latest value's z and phrase, "
                    "the 7-day mean and the 90-day trend per month. The "
                    "same math as the app's Home page. Use it to say whether "
                    "a number is high or low for this person instead of "
                    "against population figures.",
     "inputSchema": {"type": "object", "properties": {
         "metrics": {"type": "array", "items": {"type": "string"},
                     "description": "Metric keys from list_metrics, or "
                                    "sleep_hours (default: the key metrics)"},
         "window": _WINDOW_ARG,
         "day": {"type": "string",
                 "description": "Score as of this day, YYYY-MM-DD "
                                "(default today)"}}},
     "outputSchema": {"type": "object", "properties": {
         "day": {"type": "string"}, "window_days": {"type": "integer"},
         "metrics": {"type": "array"}, "missing": _STRINGS,
         "how_to_read": {"type": "string"}}}},
    {"name": "what_changed",
     "description": "The recent days against the period before them: per "
                    "metric the recent and prior means, the change and how "
                    "notable it is for this person, plus food, training, "
                    "sleep and bedtime shifts, and any stream that started "
                    "or stopped arriving. Notable items come first. Use it "
                    "for weekly reviews and for what is different lately.",
     "inputSchema": {"type": "object", "properties": {
         "days": {"type": "integer",
                  "description": "Recent window in days (default 7, max 30)"},
         "compare_days": {"type": "integer",
                          "description": "The prior window it is compared "
                                         "with (default 28, max 90)"},
         "day": {"type": "string",
                 "description": "Last day of the recent window, YYYY-MM-DD "
                                "(default today)"}}},
     "outputSchema": {"type": "object", "properties": {
         "recent": {"type": "object"}, "prior": {"type": "object"},
         "metrics": {"type": "array"}, "food": {"type": "object"},
         "training": {"type": "object"}, "sleep": {"type": "object"},
         "streams": {"type": "object"}, "notable": _STRINGS}}},
    {"name": "data_quality",
     "description": "What the mirror actually holds and how fresh it is: "
                    "per metric the latest day, coverage over the recent "
                    "window, cadence (daily or occasional), its sources and "
                    "whether it has gone stale, plus diary, sleep and "
                    "training coverage, when the phone last synced and "
                    "whether write-back is on. Call it before trusting an "
                    "absence: no sleep in the mirror is not the same as no "
                    "sleep.",
     "inputSchema": {"type": "object", "properties": {
         "days": {"type": "integer",
                  "description": "Window for coverage (default 14, max 90)"}}},
     "outputSchema": {"type": "object", "properties": {
         "today": {"type": "string"}, "last_sync": {"type": ["string", "null"]},
         "window_days": {"type": "integer"}, "metrics": {"type": "array"},
         "diary": {"type": "object"}, "sleep": {"type": "object"},
         "training": {"type": "object"}, "write_back": {"type": "object"},
         "issues": _STRINGS}}},
]

_WB_WHEN = {
    "day": {"type": "string",
            "description": "YYYY-MM-DD on the user's phone (default today, "
                           "up to 30 days back, never the future)"},
    "time": {"type": "string",
             "description": "HH:MM, 24 hour, phone time (optional)"},
    "idempotency_key": {"type": "string",
                        "description": "Optional. The same key never logs "
                                       "twice. Use a new one to log an "
                                       "identical entry again on purpose."},
}
_WB_KEY = {"idempotency_key": _WB_WHEN["idempotency_key"]}
_ENTRY_ID = ("The entry's id: a food's from nutrition_log, or a weight, "
             "water or body fat entry's from metric_samples")

WRITE_TOOLS = [
    {"name": "log_meal",
     "description": "Add foods to the user's Marrow food diary. Marrow on "
                    "their phone applies the entry (labelled as added by "
                    "you) and writes it to Apple Health. One call per meal. "
                    "Every item needs calories and macros for the portion "
                    "actually eaten: use label or database values when you "
                    "have them, otherwise your best estimate, and tell the "
                    "user which. Check nutrition_log first when they say "
                    "'the same as yesterday'. Returns an id that undo_entry "
                    "accepts and the entry_ids of its foods. To correct one "
                    "food later use edit_entry, to remove it delete_entry.",
     "inputSchema": {"type": "object", "properties": {
         "meal": {"type": "string",
                  "enum": ["breakfast", "lunch", "dinner", "snack"],
                  "description": "Default: by time of day"},
         "items": {"type": "array", "minItems": 1, "maxItems": WB_MAX_ITEMS,
                   "items": {"type": "object", "properties": {
                       "name": {"type": "string"},
                       "grams": {"type": "number",
                                 "description": "Portion weight, if known"},
                       "kcal": {"type": "number"},
                       "protein_g": {"type": "number"},
                       "carbs_g": {"type": "number"},
                       "fat_g": {"type": "number"},
                       "nutrients": {
                           "type": "object",
                           "description": "Optional extras for the portion, "
                                          "keyed like the dietary_* metrics "
                                          "in list_metrics (dietary_fiber "
                                          "and dietary_sugar in g, "
                                          "dietary_sodium in mg)",
                           "additionalProperties": {"type": "number"}}},
                       "required": ["name", "kcal", "protein_g", "carbs_g",
                                    "fat_g"]}},
         **_WB_WHEN},
         "required": ["items"]}},
    {"name": "edit_entry",
     "description": "Correct one entry by its id, in Marrow and Apple "
                    "Health. A food entry (id from nutrition_log, the "
                    "user's own or one you added): give scale to multiply "
                    "it (0.5 = half), or grams for a new portion (calories "
                    "and macros follow unless you also give them), or the "
                    "numbers, or meal. A weight, water or body fat entry "
                    "you logged (id from metric_samples or from the log "
                    "call): give kg or lb, ml or oz, or body_fat_percent. "
                    "Entries of the last 30 days. undo_entry with the "
                    "returned id puts it back as it was.",
     "inputSchema": {"type": "object", "properties": {
         "entry_id": {"type": "string", "description": _ENTRY_ID},
         "scale": {"type": "number",
                   "description": "Food: multiply portion and nutrients by this"},
         "grams": {"type": "number"}, "kcal": {"type": "number"},
         "protein_g": {"type": "number"}, "carbs_g": {"type": "number"},
         "fat_g": {"type": "number"},
         "meal": {"type": "string",
                  "enum": ["breakfast", "lunch", "dinner", "snack"]},
         "kg": {"type": "number", "description": "Weight entry: the corrected weight"},
         "lb": {"type": "number"},
         "ml": {"type": "number", "description": "Water entry: the corrected amount"},
         "oz": {"type": "number"},
         "body_fat_percent": {"type": "number"},
         "units": {"type": "number",
                   "description": "Insulin entry: the corrected units, "
                                  "exactly as the user said them"},
         "kind": {"type": "string", "enum": list(INSULIN_KINDS),
                  "description": "Insulin entry: the corrected kind"},
         **_WB_KEY},
         "required": ["entry_id"]}},
    {"name": "delete_entry",
     "description": "Remove entries from Marrow and Apple Health by id: "
                    "food entries (ids from nutrition_log, the user's own "
                    "or ones you added) and weight, water or body fat "
                    "entries you logged (ids from metric_samples). One "
                    "entry_id, or entry_ids with up to 20. Each id is "
                    "reported on its own. Entries of the last 30 days. Only "
                    "when the user asks. undo_entry with a returned id "
                    "restores that entry.",
     "inputSchema": {"type": "object", "properties": {
         "entry_id": {"type": "string", "description": _ENTRY_ID},
         "entry_ids": {"type": "array", "minItems": 1, "maxItems": WB_MAX_IDS,
                       "items": {"type": "string"},
                       "description": "Several ids in one call, in place "
                                      "of entry_id"},
         **_WB_KEY}}},
    {"name": "log_water",
     "description": "Add water the user drank (ml or oz) to Marrow and "
                    "Apple Health. Returns an id that undo_entry accepts. "
                    "To correct the amount later use edit_entry.",
     "inputSchema": {"type": "object", "properties": {
         "ml": {"type": "number"}, "oz": {"type": "number"}, **_WB_WHEN}}},
    {"name": "log_weight",
     "description": "Record the user's body weight (kg or lb) in Marrow and "
                    "Apple Health, with body fat percent if they gave it. "
                    "Returns an id that undo_entry accepts. To correct the "
                    "value later use edit_entry.",
     "inputSchema": {"type": "object", "properties": {
         "kg": {"type": "number"}, "lb": {"type": "number"},
         "body_fat_percent": {"type": "number"}, **_WB_WHEN}}},
    {"name": "log_insulin",
     "description": "Record an insulin dose the user took, in Marrow and "
                    "Apple Health. Record keeping only: never give dosing "
                    "advice. units is the exact number the user said: "
                    "never estimate, round or convert it, never work it "
                    "out from carbs or glucose, never suggest one. kind is "
                    "basal (long acting) or bolus (mealtime or correction) "
                    "as the user said. If units or kind is missing or "
                    "unclear, ask. time (HH:MM) is when they took it: "
                    "without one it is filed at this minute, and an "
                    "earlier day needs its time. The same units, kind and "
                    "minute is never logged twice. Returns an id for "
                    "undo_entry, edit_entry and delete_entry.",
     "inputSchema": {"type": "object", "properties": {
         "units": {"type": "number",
                   "description": "Units of insulin exactly as the user "
                                  "said: more than 0, at most 100, up to "
                                  "two decimals"},
         "kind": {"type": "string", "enum": list(INSULIN_KINDS),
                  "description": "basal or bolus, as the user said"},
         "confirm_repeat": {"type": "boolean",
                            "description": "Only after the user confirmed "
                                           "a second identical dose within "
                                           "ten minutes of the first"},
         **_WB_WHEN},
         "required": ["units", "kind"]}},
    {"name": "log_workout",
     "description": "Record a workout the user did but did not track: a "
                    "run, a ride, a class. Goes to Apple Health as a "
                    "workout. For weightlifting with sets and reps use "
                    "log_strength instead.",
     "inputSchema": {"type": "object", "properties": {
         "activity": {"type": "string", "enum": list(ACTIVITIES)},
         "minutes": {"type": "number", "description": "How long it lasted"},
         "kcal": {"type": "number",
                  "description": "Active calories burned, if known"},
         "name": {"type": "string",
                  "description": "What to call it (optional)"},
         "day": _WB_WHEN["day"],
         "time": {"type": "string",
                  "description": "HH:MM it started, 24 hour, phone time"},
         **_WB_KEY},
         "required": ["activity", "minutes"]}},
    {"name": "log_strength",
     "description": "Record a weightlifting session with its sets: every "
                    "exercise, reps and weight, and a kind when a set is "
                    "a warm-up, a failure set or a drop set. Sets live in "
                    "Marrow's strength log (strength_log shows them). Apple "
                    "Health gets the workout. Use the exercise names the "
                    "user already has in strength_log where they match.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string",
                  "description": "Session name, e.g. Push day (optional)"},
         "exercises": {"type": "array", "minItems": 1, "maxItems": 30,
                       "items": {"type": "object", "properties": {
                           "name": {"type": "string"},
                           "sets": {"type": "array", "minItems": 1,
                                    "maxItems": 30,
                                    "items": {"type": "object", "properties": {
                                        "reps": {"type": "integer"},
                                        "weight_lb": {"type": "number"},
                                        "weight_kg": {"type": "number"},
                                        "kind": {"type": "string",
                                                 "enum": list(SET_KINDS),
                                                 "description": "Set type "
                                                 "(default work)"}},
                                        "required": ["reps"]}}},
                           "required": ["name", "sets"]}},
         "minutes": {"type": "number",
                     "description": "How long it lasted (default 45)"},
         "day": _WB_WHEN["day"],
         "time": {"type": "string",
                  "description": "HH:MM it started, 24 hour, phone time"},
         **_WB_KEY},
         "required": ["exercises"]}},
    {"name": "log_sleep",
     "description": "Record a night (or nap) the watch missed: when the "
                    "user fell asleep and woke, phone time. Refused when "
                    "that time already has sleep recorded (check sleep_log).",
     "inputSchema": {"type": "object", "properties": {
         "bedtime": {"type": "string",
                     "description": "YYYY-MM-DD HH:MM, 24 hour"},
         "wake": {"type": "string",
                  "description": "YYYY-MM-DD HH:MM, 24 hour"},
         **_WB_KEY},
         "required": ["bedtime", "wake"]}},
    {"name": "log_symptom",
     "description": "Record a symptom the user reports in Apple Health, "
                    "with how bad it is. Only what they tell you. Never "
                    "infer a symptom.",
     "inputSchema": {"type": "object", "properties": {
         "symptom": {"type": "string", "enum": list(SYMPTOMS)},
         "severity": {"type": "string", "enum": list(SEVERITIES),
                      "description": "Default: present (no severity given)"},
         "minutes": {"type": "number",
                     "description": "How long it lasted, if they said"},
         **_WB_WHEN},
         "required": ["symptom"]}},
    {"name": "log_mood",
     "description": "Record how the user feels in Apple Health's State of "
                    "Mind (needs iOS 18): a momentary emotion or the mood "
                    "of the day, on Apple's scale, with the feelings and "
                    "what it is about when they say.",
     "inputSchema": {"type": "object", "properties": {
         "feeling": {"type": "string", "enum": list(MOOD_FEELINGS),
                     "description": "Apple's seven-step scale"},
         "kind": {"type": "string", "enum": ["momentary", "daily"],
                  "description": "Default: momentary"},
         "labels": {"type": "array", "maxItems": 6,
                    "items": {"type": "string", "enum": list(MOOD_LABELS)}},
         "about": {"type": "array", "maxItems": 4,
                   "items": {"type": "string", "enum": list(MOOD_ABOUT)}},
         **_WB_WHEN},
         "required": ["feeling"]}},
    {"name": "set_targets",
     "description": "Change the user's daily targets in Marrow: calories, "
                    "macros, water, steps, sleep, exercise minutes. Only "
                    "the ones you pass change. Calorie and macro targets "
                    "switch to custom (the app stops recomputing them). "
                    "Read targets first, and say what you changed.",
     "inputSchema": {"type": "object", "properties": {
         "kcal": {"type": "number"}, "protein_g": {"type": "number"},
         "carbs_g": {"type": "number"}, "fat_g": {"type": "number"},
         "water_ml": {"type": "number"}, "steps": {"type": "number"},
         "sleep_hours": {"type": "number"},
         "exercise_minutes": {"type": "number"}, **_WB_KEY}}},
    {"name": "undo_entry",
     "description": "Take back something you did, by the id its tool "
                    "returned. One id, or ids with up to 20, each reported "
                    "on its own. Still waiting for the phone: cancelled. "
                    "Already applied: a meal, water, weight, workout, "
                    "sleep, symptom or mood entry is removed from Marrow "
                    "and Apple Health. An edit, a delete or a targets "
                    "change is put back as it was.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "The id a tool returned"},
         "ids": {"type": "array", "minItems": 1, "maxItems": WB_MAX_IDS,
                 "items": {"type": "string"},
                 "description": "Several ids in one call, in place of id"}}}},
    {"name": "pending_entries",
     "description": "What you sent in the last 48 hours and what became "
                    "of each: queued (waiting for the phone), applied, "
                    "failed, cancelled or undone.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "targets",
     "description": "The user's daily targets as set in Marrow: calories, "
                    "macros, water, steps, sleep and exercise minutes.",
     "inputSchema": {"type": "object", "properties": {}},
     "outputSchema": {"type": "object", "properties": {
         "targets": {"type": ["object", "null"]}, "as_of": {"type": "string"},
         "note": {"type": "string"}}}},
]
READ_TOOLS = TOOLS
TOOLS = READ_TOOLS + WRITE_TOOLS

# ---- what every MCP client sees, the same from both servers ----
# Hand-written titles (Claude's permission prompts show them) and the
# directories' annotations: writes that change or remove data are
# destructive (Claude asks first), only the writes that repeat harmlessly
# are idempotent, nothing reaches outside the user's own mirror.
TOOL_TITLES = {
    "health_summary": "Health summary",
    "list_metrics": "List health metrics",
    "metric_daily": "Daily values for a metric",
    "metric_samples": "Recorded samples for a metric",
    "workouts": "Workouts",
    "nutrition_log": "Food diary",
    "strength_log": "Strength training log",
    "symptoms_and_mood": "Symptoms and mood",
    "medications": "Medications and supplements",
    "sleep_log": "Sleep log",
    "daily_brief": "Daily brief",
    "baselines": "Your baselines",
    "what_changed": "What changed",
    "data_quality": "Data quality",
    "targets": "Daily targets",
    "pending_entries": "Changes sent by the AI",
    "log_meal": "Log a meal",
    "log_water": "Log water",
    "log_weight": "Log weight",
    "log_insulin": "Log insulin",
    "log_workout": "Log a workout",
    "log_strength": "Log a lifting session",
    "log_sleep": "Log sleep",
    "log_symptom": "Log a symptom",
    "log_mood": "Log mood",
    "edit_entry": "Edit an entry",
    "delete_entry": "Delete entries",
    "set_targets": "Change daily targets",
    "undo_entry": "Undo a change",
}
DESTRUCTIVE_TOOLS = frozenset(("edit_entry", "delete_entry", "undo_entry", "set_targets"))
IDEMPOTENT_WRITES = frozenset(("set_targets", "delete_entry", "undo_entry"))


def annotate(tools):
    return [
        {**t, "title": TOOL_TITLES.get(t["name"]) or t["name"].replace("_", " ").title(),
         "annotations": {"title": (TOOL_TITLES.get(t["name"])
                                   or t["name"].replace("_", " ").title()),
                         "readOnlyHint": t["name"] not in WRITE_TOOL_NAMES,
                         "destructiveHint": t["name"] in DESTRUCTIVE_TOOLS,
                         "idempotentHint": (t["name"] not in WRITE_TOOL_NAMES
                                            or t["name"] in IDEMPOTENT_WRITES),
                         "openWorldHint": False}}
        for t in tools]


ANNOTATED_TOOLS = annotate(TOOLS)
ANNOTATED_READ_TOOLS = annotate(READ_TOOLS)


# Tools listed only once the phone says it takes their kind (1.9.1): the
# person turns insulin on in the app, and an older app never says it.
OPT_IN_TOOLS = {"log_insulin": "insulin"}


def listed_tools(mirror, writes=True):
    """tools/list for one mirror, on both servers: the reads, the write
    tools when asked for, and medications only once the phone has sent
    some. The phone's own MCP server hides that tool the same way while
    medications stay on the phone, so no AI reads an empty list as "this
    person takes nothing"."""
    tools = ANNOTATED_TOOLS if writes else ANNOTATED_READ_TOOLS
    # 1.9.1: log_insulin only once the phone says it takes insulin entries
    # (the person turned them on). Called anyway, it says how to turn it on.
    hidden = ([] if mirror.sends_medications() else ["medications"]) + [
        t for t, kind in OPT_IN_TOOLS.items() if kind not in (mirror.device().get("kinds") or [])]
    return [t for t in tools if t["name"] not in hidden]

# The Marrow icon for an AI app that shows one next to the server (MCP
# 2025-11-25 serverInfo.icons; older clients ignore the field). Inline, 96 px,
# because a self-hosted server has no public address an app could trust an
# icon from. It is the app's own icon.
SERVER_ICON = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAGAAAABgCAYAAADimHc4AAAPrklEQVR42u2da5QU5ZnHf/VW9X26p2dghovuCdGIIpioQPSQo4JGBRNdiSMgyiIk7AJGzkYwLLpGjwc0CiqKOBAUQQEFhEgS5OotCHIZvA0sF10NLiAMzJ25db9VtR+6qtMMM2MP1DA9TD/nzJfunq6u//997u9bjxII5ZKkKIAKyITXegE3AFcBPYGuQEfObTkOHAZ2A9uAd4FdCe9rgA6YSYGaJAGq9aUAucCdwHCgN+ChfUsdsBNYAiwHihrA7LQJUABhfVEm8DtgPJCT8BnDYltJ+DuXxUz4s/Gx5RjwEvAcUG6RYDSlDU0RoCRc8F+BZ4ELrNekdeH2AHiyhBiW+QH4GngAWFUPx1NNi9sTaOh1Yf2DAJ4BngeyLOBtX5AG/58LVUnATAc6AMMsq7EhAUszGQ0QFpt+4M/ATdaX1le3tDQuttlRgfXAYKA6AduTwK7PpgkEgNUW+FHri9LgJy/CwixqYbjawtSsbzVEAw5XsVZ+f+sLXGk8T1tcFob9LUwTMT7FB9jx67PA3WnwHRNbEy6yfMIaC2sj0QfYMesvgb9azlZLY+eo2JjeCvzNxlwJhHJtL55hZXTnJ3jttDjrmBXgoFVBOAGYIiFZeAD4F0sT0uC3jGPWLYwfsDBXbRPUAdhvxfqk4/sWTdoASoHuQLG90ocB2QnxflpaLmnTLayHkRASjWgoRk1Li5FgWpgrAugBXJHOdM+qL1AszHtowI2A21INtd0vT0VBCIGigGmCYRiYptkSZsgN3KgB/dKL0sqYVJVoNMqJikowY8Ggx+/D4/Gg63pLXLKfZpmgdh/5qKpKRVk5WdlZXD/gOs47ryslJSV8vHU7h779P4LhMIZhOKkF2Caoa3snQNM0ykuOc/vgwTz91DQuuujC+HtFRceY9uTTvDDzRYLhMKZpOmGSbKy7qm5P4Kn2TIDL5aK8pIgRI0ey9I3X6NAhG13X40AHgxkMGngTmtvN2ndW4/UHnNQAv+r2BB5rtyvf5aK8+CgjRt7LawvmYRgGhmGgqipCCIQQGIaBruv0v+4aXB4Pa1b/zSkS4tXQx85GVJGSK98Cf+Gr8zBNo8HfqigKiqK0GAktRoCqqiiKQiQSJRqNYJqxm1YUxemw7rTAL0tY+Tb4iqI0uohOJsHrGAktQoCqqlSUlyOlpGvXLnTu3BlFgeJjx5C6gdfraTUSGjI7TYFfX5OllI6S4LhtEEJQUVrKoEE3s27NKj7buYVPCzbzacEWli1bzOU/uYyKsjJUVW11s5Ms+PUXl5SSh6c8yNQnplJRetxK3JTW1wBVVaksL2PipN+xcMGfuOCCH+Lz+dA0jYyMAD0v7cGIe4ZRWLibwsJd+Hy+s6YJsVCzKGmz05QmNGSOPD7/ad2LEgjlmk6Bf6KyggEDBrBx/V9PiihskVLicrmoqKjgit79OHjoMG63u8VJUFWVitISRowc0Syz830ipUTTNKY9+TT//dCjp5WsOaYBQgjqamt5afZMLrzwhxiGgaZp8RtVFCWe6vv9fiKRCGvfWY0/I9iiBKiqyomKcgbeMojlSxdhmqYj4NvaYGtCZVUVH773Pj5/oFn344gGKIqClJJQKEThZ9vIzc2J32h90XUdIQRbt27n2v43o2pqnKiWIsI0DHbu2Mwll3RH13VH/Y+dsNXW1tHrJ3051EytdswJG4ZBwO/H7/clZUNDoRCKAj0uuRhVVTEM3ZFVWV8rq6urufyKy7nkku6Ypum487cXjt/v4+fXDyBSU9Wsawhn+23Jr2ChCqJ15QwdmsfTT02luvJ4y4AjdTrldnSqhtOoFhimSecunZLdld5yYWhzo+DS0lL+Y8xoRo76d8pLinC5XI4Co2gqR44UOWb3G80RFIXDh79rbAtoqhJgmS/TZG7+LK6/8WbKiovRNM0xs+j3+/nss8/Ztft/UBSFaFSe8pnmaEb9KEfXY6bzRFUVGze+j9vnR9eNtkOAUARCUXC5NN5csoCLe1zMiROVjpkjVVWJ1NUx6cEp6LqOy6XFC2yGYTQ7iRJCYJpm/P/twt2UKX/gwDff4PV6m0VoylTJotEoOR07smL5G4SCQSKROkeKeIZh4M/IYN2av3Db7UPYs3cfQog4cAe+/ZbS0rK4yWpKamtr+fKr/42H1EIIDh48xNhxE3hx9hyC4XCzO2daKnWkpJT07NmDJYsX8Mtb70DTzqx4F4vTJR63h1/lDWflW2/wzuo1XHvdNZx//vmUlJayffsONq5fTVZWuNHQ2X69ri7CwFtu57yuXejWrRslJSXsKNhJ0XdHTrtjpqVaZ0pKycCbb2TWC88yftx4MrNzkFKefhJWXsKM/NmMHzuGNWtHMnfuK2z5eBsfb90eB9adpOPXNBVd19n04Yds+nATKAKv30coK+u0e8YiFduDUkrGjf0NEydNorykCO00IiPN6nRNnDSJ8WPHIKVk0MCbePvPS/lqfyEHD+zn/vvGoUdOIFSRdFQlhMCXESQzO5tQOBNN086oYS9StUGu6zozpj/B4DvyKC8+1iwSYiXnYwy+I48Z05+IZ7+24wwGM8jNzcHn8zbbbMQccMyJ263LlCpHO9lFM02Tha/O48o+fakoK0sqPNU0jYqyMq7s09fqdJnxSMd2nFLKeCRDCuzSIlVJMIxYU3zF8sV06dKZmppqRBPhqVBVamqq6dKlMyuWLyYYzMAwTnWsiQXCNAFNmiKBrut06/YDli1dhCoEupQNAqcoCrqUqEKwbOkiunX7gWV6RMrvUyTVN0xJKflZv6t5eV4+1ZWViAYIEIpCdWUlL8/L52f9rkZK2Spdt3OOgMTIaPhdQ3h86mNUlB0/yR/E7P5xHp/6GMPvGhJvlNBGduq2qiRbpVTVGAmPPDyZkaNGU15yFFVVrY1Vxxg5ajSPPDzZWvmaY9dt8cXV2gdGvF5vUtmuomD1DQzmvPQ8R48W8d77fydSV8t1A67nT3NmxWsz3+db7QTM6/U2u3x8zmiAaZgIzcemjzYjpYyHncm0AL1eL2PGjCZSU073i7uz9M3XcLvd8c8kk0xJKdn00WaE5sM0zPZHgGEY+PxB3tu4gd9OmBhPlJqSWDXTxZ49+xg/7j6yO+Tw1rJFdMrNjbc6v0/spOy3Eyby3sYN+PxBJ3c9ty0foOuSzOwc5ubnM33G83Fn2xhhqqpSXFzCnUPv5uiR73j99YVc1qtn0hGP7Zynz3ieufn5ZGbnoOuyfTthXdcJhjvw+8lTWLFyVYMk2A5TSsk9//ZrdhfuZHZ+PrcMuinpiMf+3IqVq/j95CkEwx3SmXBiDd7vD3DvqDEUFHxySoHLXv0T/vNB1r7zNhMffIjxY3+TNPi6rqNpGgUFn3DvqDH4re2EqRAFpUZL0jDQXC7q6iLkDbmbg4cOxyMe22Y/O/NF8mfP5Fd5dzH9qalJby+xyTt46DB5Q+6mri6C5nK1qt1PyURM13X8gQAHDnzLnUPvobq6xopYVD7/opD/mjyZK3pfzauvzD2pnpOMdlVX13Dn0Hs4cOBb/IFASpielMyEpZSEs7LYuvkjRo8ZF4/pn3nmBaLRCHPnzCYUCsZ7ucmUjYUQ/HrMOLZu/ohwVtZpN3faTSkiGo2SmZ3D0iWLePSxqQCsXrOWq/tdS98+V56y37Rpu6/y8COP8+aSxWRm5xCNRlOvzJKK9REpJRmZHXnijzOQUqeqqoreV14e2wCVxOq3nfP8Ba/zxNRphLJyUm7lt4linMfj4ZnnZhGpqY5nuslGPO9/8HfGjbufQCicMg63TRFgO1Cf14OpqOzduy/meJtY/XZktP/Lrxg6bASKddAuFcLNNluOlrqOPyODTZs+Yv/+L1GtOk5ju65Ly8q4I284xcUleLy+lF79bYIA0zTRVJXqqmruu/8BpGVidF1HSomUMr7yDcNg+N2j2PXFFwQzQ+gpavfbXENG13UyQiE2bniX227LY9/+L1HV2LkCTdNQVZV9+7/k1tvyWPvOWjKzOyCjkjbRbKKNiK7rhMJh1qxdz8fbdvDzG/rz48t6YQKFhbvY+O4HlJWWEkrBWP+cICBOQmYmdXV1vLVsJW8tWxa/DV9GgFBmZkplueccAYmRTigrHC9F2PlBWwOftvps0FTZVNVunDDn+PPL0pImIE1AWtIEpAngzHc00w4ea5miBNhHQKNJZqGRaARdN1p1i3hso5dBJBpJ6vNRKYlGpaO/WTgVl7tcLoqOFvHN1/+IPymFRprkpmmye/ceorVVrbqDWVVVorVV7N69J57MNfabDcPgm6//QdHR2GFyp0rcwsm9/JHaGl6evxAhRIPHd+wbVBSFV+YvRNVcmKbRigmdgaq5eGX+wviqrk+CnfQJIXh5/kIitTWOnjlw7HE1hmHi8foo2F5Az16X0qvnpfG9nDYR9pMIpz05nVfnLyAjM4yhG62aUbu9Pvbv3YvL7aH/dddYJ3OMuKbaZ4pXvv0XHn7oUXwZGY72GFS3J3A/sZFVZ/z0dEVRQFFYuXIVbo+bXj174PP54me0Dh06zCN/eJw/PjWDjGAIMwWaJaZp4vF6WbduAyUlpfz4sl5kZobii6W8vJxZs+cwYcJEhHXGzKE5AgpQrARCuV8Al1kTHYQzZ7sMqisruOBHP6JPnysJh8McOXKUbdt3cPTwYYLhrJTrVAkhqCwrpVPXrlz107507tyJsrIyCgo+4euvvsIfDDnZ3rSxLlQCodylwBAcfHq6fcqxtraWSE1NjHBF4PX7cbvdKVtIU1WVSCRCbXU1mLGRL26fD6/X6/RT1G2sl2nAFosAx6uVbrfbOoDxz0fBp3IV095REQqHz9Zv3qIRm3UYIfY8e0enaLTFsvFZ+M32iMMIsEEAe4BPEyaCpoWzMmfyU2CP/Xin1xNmm6Sl5ScpKRbmZnqMVQqMsdKAYmBWwnyTtLSQn7cwnmVhrqVHGabAKEPbJlUQmxevpJ1xixIw3sJaAUx7nK1pmaK9QJjYZKVoeqyVY2KPBp5pmR97dPBJI80T56KvJTZfLD1T2DnwNwADEyyMWb8cbSa8MRj4IGEidFrODPwPLEwTMaahfoDtD6qAXxAbSO+y1CXtF5pn73ULu/UWllUN5VqiiUpdNTAIeM7yBYLYVOh0stZ0nC8trFQLu0EWlqKhRZw4U74hTQBYB3wG/NRK2BTrIqSTtjhWZkKFUwBfA6OAF+pNUCVZAhLBVa160UKgDugJBK33bIditCNCzHp1M5EQwBwDZljgf25hZzZlNRKjoKZETciQc4E7geFAb8DTzjWgDtgJLAGWA0UNYMaZEpCoDYnmpxdwA3CVpRldgY7nOODHgcPAbmAb8K5VQSBhx7merK/8f154LT726aYyAAAAAElFTkSuQmCC"
SERVER_ICONS = [{"src": SERVER_ICON, "mimeType": "image/png", "sizes": ["96x96"]}]
SERVER_WEBSITE = "https://marrowhealthapp.com/mcp"

CAPABILITIES = {"tools": {"listChanged": False},
                "prompts": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False}}

INSTRUCTIONS = (
    "This user's Marrow Health mirror: Apple Health metrics, meals, workouts, "
    "strength sets, sleep, symptoms and mood, synced from their phone. Start "
    "with daily_brief (today in the app's own terms, each value scored against "
    "the user's own normal) or what_changed for a review. baselines says "
    "whether a number is high or low for this person. data_quality says what "
    "is missing or stale: check it before concluding something did not happen. "
    "Use list_metrics for exact keys. For longer periods split the request "
    "into non-overlapping date ranges within each tool's limit. "
    "Reads take days back, or from and to on the phone's calendar. Health "
    "metrics are in stored SI units and strength sets carry their unit. If the "
    "connection allows writing in the app (Writes to Apple Health on iPhone, "
    "Writes to Health Connect on Android, Allow AI write in earlier versions. "
    "A paired server can still have it off) you can also log and change "
    "things when they ask: meals, water, weight, workouts (log_workout, "
    "log_strength), sleep, symptoms, mood and daily targets. To correct or "
    "remove something already logged use edit_entry and delete_entry with "
    "the entry's id: every food in nutrition_log has one, and so does the "
    "weight and water you logged (metric_samples). The phone applies each "
    "change and undo_entry takes it back. Never log, change or remove "
    "anything the user did not ask for. Insulin doses are logged with "
    "log_insulin, which is listed once the person has turned on Insulin "
    "entries in Marrow 1.9.1 or later (Connects, AI, What your AI can read): only "
    "the exact units and kind they say, never an estimate and never advice.")

# Prompts: the questions people actually bring, as one click. Each says
# which tools to call and how to speak (the user's own normal, neutral
# wellness wording, missing data named rather than guessed).
PROMPTS = [
    {"name": "how_am_i_doing", "title": "How am I doing",
     "description": "An honest read of today against the user's own normal, "
                    "from daily_brief.",
     "arguments": []},
    {"name": "weekly_review", "title": "Weekly review",
     "description": "The last seven days against the four weeks before: what "
                    "moved, what held, one thing to try.",
     "arguments": []},
    {"name": "doctor_prep", "title": "Prepare for a doctor visit",
     "description": "One page a clinician can read in a minute: 90 days of "
                    "resting heart rate, HRV, weight, sleep, activity and "
                    "symptoms with trends, and questions worth asking.",
     "arguments": [{"name": "focus",
                    "description": "What the visit is about, if known",
                    "required": False}]},
    {"name": "log_from_text", "title": "Log from text",
     "description": "Turn a plain sentence about what the user ate, drank, "
                    "lifted or weighed into the right log calls, then "
                    "confirm what was logged.",
     "arguments": [{"name": "text",
                    "description": "What to log, in the user's words",
                    "required": True}]},
]

PROMPT_TEXT = {
    "how_am_i_doing": (
        "Give me an honest read of how I am doing today.\n\n"
        "Call daily_brief first. If anything in it is flagged, call baselines "
        "for that metric to see the trend. Then answer in a few short lines: "
        "what is normal for me today, what is above or below my normal, how "
        "food and water stand against my targets, and one thing worth doing "
        "with the rest of the day. Use the brief's own phrases (normal for "
        "you, above your normal) rather than population ranges. Do not "
        "diagnose or alarm. If a stream is stale or missing, say so plainly "
        "instead of guessing."),
    "weekly_review": (
        "Review my last seven days.\n\n"
        "Call what_changed (days 7, compare_days 28) and baselines. Then "
        "write a short review in four parts: what moved and whether it is "
        "notable for me, what held steady, what the training and food logs "
        "show, and one specific thing to try next week. Quote the numbers "
        "you lean on with their units. Prefer trends to single days. Neutral "
        "wellness wording, no medical claims. If a stream started or stopped "
        "arriving, mention it."),
    "doctor_prep": (
        "Help me prepare for a doctor visit{focus}.\n\n"
        "Call data_quality, then baselines with window 90 for "
        "resting_heart_rate, heart_rate_variability_s_d_n_n, body_mass, "
        "sleep_hours, step_count and dietary_energy_consumed, then "
        "symptoms_and_mood for 90 days and sleep_log for 30. Write one page "
        "a clinician can read in a minute: a line per measure with the "
        "90-day mean, the range and the trend, the symptoms logged with "
        "dates and severity, the sleep pattern, and the activity level. Then "
        "list three to five questions worth asking at the visit. State which "
        "measures are missing or stale. Report, do not interpret clinically."),
    "log_from_text": (
        "Log this in Marrow: {text}\n\n"
        "Work out what it is (food, water, weight, a workout, lifting sets, "
        "sleep, a symptom or a mood) and call the matching log tool once per "
        "item with sensible amounts. Use today and the current time unless "
        "the text says otherwise. If a quantity is unclear, make a reasonable "
        "estimate and say so. Never for insulin: log a dose only with the "
        "units and the kind (basal or bolus) exactly as written, and ask when "
        "either is missing. Afterwards, confirm in one line what was "
        "logged. If write-back is turned off in the app, say how to turn it "
        "on (Marrow, Connects, AI on iPhone or AI & Exports on Android, this "
        "connection, Writes to Apple Health or Writes to Health Connect. "
        "Earlier versions may say Allow AI write). Pairing alone does not "
        "mean writing is on, and the phone's health permissions can still "
        "block it."),
}

# Resources: the context an AI should have before it is asked anything.
RESOURCES = [
    {"uri": "marrow://today", "name": "today", "title": "Today's brief",
     "description": "daily_brief for the phone's today", "mimeType": "application/json"},
    {"uri": "marrow://metrics", "name": "metrics", "title": "Health metrics",
     "description": "list_metrics: every metric the mirror holds", "mimeType": "application/json"},
    {"uri": "marrow://targets", "name": "targets", "title": "Daily targets",
     "description": "The user's daily targets", "mimeType": "application/json"},
    {"uri": "marrow://quality", "name": "quality", "title": "Data quality",
     "description": "data_quality: what is fresh, stale or missing", "mimeType": "application/json"},
]
RESOURCE_TOOLS = {"marrow://today": "daily_brief", "marrow://metrics": "list_metrics",
                  "marrow://targets": "targets", "marrow://quality": "data_quality"}


class RpcError(Exception):
    """A JSON-RPC error (not a tool result): an unknown prompt, resource
    or argument."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def get_prompt(name, args):
    name = str(name or "")
    spec = next((p for p in PROMPTS if p["name"] == name), None)
    if not spec:
        raise RpcError(-32602, f"unknown prompt: {name[:40]}")
    args = args if isinstance(args, dict) else {}
    fill = {}
    for a in spec["arguments"]:
        v = args.get(a["name"])
        v = str(v).strip()[:2000] if v not in (None, "") else ""
        if a["required"] and not v:
            raise RpcError(-32602, f"{a['name']} is required")
        fill[a["name"]] = v
    if name == "doctor_prep":
        fill["focus"] = f" about {fill['focus']}" if fill.get("focus") else ""
    text = PROMPT_TEXT[name].format(**fill)
    return {"description": spec["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def read_resource(mirror, uri):
    tool = RESOURCE_TOOLS.get(str(uri or ""))
    if not tool:
        raise RpcError(-32002, f"unknown resource: {str(uri or '')[:60]}")
    payload = call_tool(mirror, tool, {})
    text = json.dumps(payload, sort_keys=True)
    contents = [{"uri": uri, "mimeType": "application/json", "text": text}]
    if uses_garmin(text):
        contents.append({"uri": uri, "mimeType": "text/plain", "text": GARMIN_NOTE})
    return {"contents": contents}


def uses_garmin(text):
    """An answer that carries Garmin data: a garmin_ metric, or a workout
    whose source is a Garmin device."""
    return '"garmin_' in text or '"source": "Garmin' in text


def mcp_extra(mirror, method, params):
    """prompts/* and resources/*, identical on both servers. None for a
    method that is not one of them."""
    params = params if isinstance(params, dict) else {}
    if method == "prompts/list":
        return {"prompts": PROMPTS}
    if method == "prompts/get":
        return get_prompt(params.get("name"), params.get("arguments"))
    if method == "resources/list":
        return {"resources": RESOURCES}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        return read_resource(mirror, params.get("uri"))
    return None


def tool_result(payload):
    """A tools/call result: the JSON as text for every client, and the
    same object as structuredContent for the clients that read it (the
    tools with an outputSchema always answer with an object)."""
    try:
        text = json.dumps(payload, sort_keys=True, allow_nan=False)
    except ValueError:
        # Infinity or NaN in a stored value. Python would write it as a
        # bare word, which is not JSON: the client then fails to read the
        # whole reply, not just that number.
        payload = json_safe(payload)
        text = json.dumps(payload, sort_keys=True, allow_nan=False)
    out = {"content": [{"type": "text", "text": text}], "isError": False}
    # Garmin's words go beside the data, never into it: structuredContent
    # stays the tool's own shape.
    if uses_garmin(text):
        out["content"].append({"type": "text", "text": GARMIN_NOTE})
    if isinstance(payload, dict):
        out["structuredContent"] = payload
    return out


def json_safe(value):
    """`value` without NaN or Infinity. A key holding one is left out (the
    output schemas type their values as numbers, none is required), a list
    keeps its length with null in that place."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()
                if not (isinstance(v, float) and not math.isfinite(v))}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


# The protocol revisions a client may ask for at initialize and get back.
# The reply to a known one must be that same one: a client that only
# speaks an older revision drops the connection when told a newer one.
SUPPORTED_PROTOCOLS = (PROTOCOL_VERSION, "2025-03-26", "2024-11-05")


def negotiate_protocol(params):
    """The protocolVersion for an initialize reply: the client's own when
    this server speaks it, else the newest this server speaks."""
    asked = params.get("protocolVersion") if isinstance(params, dict) else None
    if isinstance(asked, str) and asked in SUPPORTED_PROTOCOLS:
        return asked
    return PROTOCOL_VERSION


class ReliabilityWindow:
    """Optional bounded counts. Never accepts a tool name, identity or payload."""

    REASONS = frozenset(("ok", "plan_paused", "not_shared", "writes_off",
                         "unsupported_write", "invalid_arguments", "unknown_metric",
                         "date_range", "rate_limit", "phone_unavailable", "sync_pending",
                         "queue_full", "rpc_error",
                         "server_error", "other_refusal"))

    def __init__(self, until):
        self.until = until
        self.lock = threading.Lock()
        self.totals = defaultdict(int)

    @classmethod
    def configured(cls):
        # Absolute cutoff, so a restart cannot start a fresh 72 hours.
        try:
            until = int(os.environ.get("MARROW_MCP_COUNT_UNTIL", "0"))
        except ValueError:
            return None
        if 0 < until - time.time() <= 72 * 3600:
            return cls(until)
        return None

    def note(self, reason, group="local"):
        now = time.time()
        if now >= self.until:
            return
        if reason not in self.REASONS or group not in ("claude_host", "other", "local"):
            return
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        with self.lock:
            self.totals[(day, group, reason)] += 1

    def snapshot(self):
        with self.lock:
            return [{"utc_day": d, "group": g, "reason": r, "count": n}
                    for (d, g, r), n in sorted(self.totals.items())]


def refusal_reason(error):
    """Only fixed labels go into counters. Never store error text."""
    if type(error) is not ValueError:
        return "server_error"
    text = str(error)
    if text == WB_DISABLED:
        return "writes_off"
    if text == WB_UPDATE:
        return "unsupported_write"
    if text == WB_QUEUE_FULL:
        return "queue_full"
    if text == WB_HOURLY:
        return "rate_limit"
    if text.startswith("nothing is here yet for "):
        return "sync_pending"
    if text.startswith("unknown metric:"):
        return "unknown_metric"
    if text.startswith(("from and to may be", "from must", "to must")):
        return "date_range"
    return "invalid_arguments"


class McpCounts:
    """How /mcp calls ended, as counts only: method, tool name and outcome
    from fixed lists, plus the client family and protocol revision seen at
    initialize. No arguments, answers, error text, addresses, tokens or
    names a caller made up (an unknown tool or client counts as "other").
    Kept in memory, gone at restart."""

    METHODS = ("initialize", "ping", "tools/list", "tools/call", "prompts/list",
               "prompts/get", "resources/list", "resources/templates/list",
               "resources/read")
    OUTCOMES = ("ok", "empty", "bad_arguments", "write_refused", "unknown_tool",
                "server_error", "rpc_error", "bad_request", "unauthorized")
    FAMILIES = ("claude", "chatgpt", "openai", "cursor", "gemini", "copilot",
                "vscode", "windsurf", "cline", "goose", "mcp-remote", "inspector")

    def __init__(self):
        self.lock = threading.Lock()
        self.window = ReliabilityWindow.configured()
        self.calls = defaultdict(int)
        self.clients = defaultdict(int)
        self.protocols = defaultdict(int)
        self.tools = frozenset(t["name"] for t in TOOLS) | {"pending_entries"}

    def refusal(self, tool):
        """The outcome for a tool call the tool itself turned down."""
        if tool not in self.tools:
            return "unknown_tool"
        return "write_refused" if tool in WRITE_TOOL_NAMES else "bad_arguments"

    def note(self, method, tool, outcome):
        method = method if method in self.METHODS else "other"
        tool = (tool if tool in self.tools else "other") if method == "tools/call" else ""
        outcome = outcome if outcome in self.OUTCOMES else "other"
        with self.lock:
            self.calls[(method, tool, outcome)] += 1

    def hello(self, params):
        """One initialize: which family of client, which revision."""
        info = params.get("clientInfo") if isinstance(params, dict) else None
        name = info.get("name") if isinstance(info, dict) else None
        name = name.lower() if isinstance(name, str) else ""
        family = next((f for f in self.FAMILIES if f in name), "other")
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        if isinstance(asked, str) and asked in SUPPORTED_PROTOCOLS:
            revision = asked
        elif isinstance(asked, str) and re.fullmatch(r"20\d\d-\d\d-\d\d", asked):
            revision = "newer" if asked > PROTOCOL_VERSION else "older"
        else:
            revision = "other"
        with self.lock:
            self.clients[family] += 1
            self.protocols[revision] += 1

    def snapshot(self):
        with self.lock:
            rows = [{"method": m, "tool": t, "outcome": o, "count": n}
                    for (m, t, o), n in sorted(self.calls.items())]
            return {"version": __version__, "total": sum(r["count"] for r in rows),
                    **({"reliability": self.window.snapshot()} if self.window else {}),
                    "calls": rows, "clients": dict(sorted(self.clients.items())),
                    "protocols": dict(sorted(self.protocols.items()))}

WB_DELIVERY = ("Queued, not yet applied. The phone applies it at Marrow's "
               "next successful sync or when the app is opened while "
               "connected. Until then, say it is waiting, not logged.")


def _wb_num(src, key, lo, hi, required=True):
    v = src.get(key)
    if v is None or isinstance(v, bool):
        if required:
            raise ValueError(f"{key} is required")
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number")
    if f != f or f < lo or f > hi:
        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
    return round(f, 3)


def _wb_day(mirror, args):
    """The diary day an entry lands in, on the PHONE's calendar."""
    now = mirror.local_now()
    today = now.strftime("%Y-%m-%d")
    day = args.get("day")
    if day in (None, "", "today"):
        return today, now
    if day == "yesterday":
        return (now - timedelta(days=1)).strftime("%Y-%m-%d"), now
    try:
        key = datetime.strptime(str(day), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError("day must be YYYY-MM-DD")
    if key > today:
        raise ValueError(f"day cannot be in the future (it is {today} on "
                         "the phone)")
    if key < (now - timedelta(days=WB_DAYS_BACK)).strftime("%Y-%m-%d"):
        raise ValueError(f"day cannot be more than {WB_DAYS_BACK} days back")
    return key, now


def _wb_time(args):
    t = args.get("time")
    if t in (None, ""):
        return None
    m = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", str(t).strip())
    if not m:
        raise ValueError("time must be HH:MM (24 hour)")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _wb_nutrients(raw):
    if not isinstance(raw, dict):
        return None
    out = {}
    for k, v in list(raw.items())[:40]:
        if (isinstance(k, str) and NUTRIENT_KEY_RE.match(k)
                and isinstance(v, (int, float)) and not isinstance(v, bool)
                and v == v and 0 < v <= 100000):
            out[k] = round(float(v), 3)
    return out or None


def _wb_meal(args, when, day, now, default=True):
    meal = str(args.get("meal") or "").strip().lower()
    if meal == "snacks":
        meal = "snack"
    if not meal:
        if not default:
            return None
        hour = (int(when[:2]) if when
                else now.hour if day == now.strftime("%Y-%m-%d") else 12)
        meal = ("breakfast" if hour < 10 else "lunch" if hour < 15
                else "dinner" if hour < 21 else "snack")
    if meal not in MEALS:
        raise ValueError("meal must be breakfast, lunch, dinner or snack")
    return meal


def _wb_find(mirror, entry_id):
    """Where an entry id stands: (status, day, what). status is "ok",
    "not_found", "too_old" or "not_allowed". what is "food" for a diary
    row, or "weight", "water" or "bodyfat" for a sample an AI logged."""
    entry_id = str(entry_id or "").strip()
    day, what = (mirror.entry_day(entry_id) if entry_id else None), "food"
    if not day:
        found = mirror.sample_entry(entry_id) if entry_id else None
        if not found or not found[1]:
            return "not_found", None, None
        what, day = found
    now = mirror.local_now()
    if day < (now - timedelta(days=WB_DAYS_BACK)).strftime("%Y-%m-%d"):
        return "too_old", day, what
    if what != "food" and "sampleids" not in (mirror.device().get("kinds") or []):
        return "not_allowed", day, what
    return "ok", day, what


WB_FIND_ERRORS = {"not_found": WB_NO_ENTRY, "too_old": WB_TOO_OLD,
                  "not_allowed": WB_UPDATE}


def _wb_entry(mirror, args):
    """An existing entry by id, inside the editable window: (id, day, what)."""
    entry_id = str(args.get("entry_id") or "").strip()
    status, day, what = _wb_find(mirror, entry_id)
    if status != "ok":
        raise ValueError(WB_FIND_ERRORS[status])
    return entry_id, day, what


# The tools that take one id or a list of them: (the one, the list).
ID_ARGS = {"delete_entry": ("entry_id", "entry_ids"),
           "undo_entry": ("id", "ids")}


def normalize_ids(name, args):
    """A list given where the single id goes (entry_id: [a, b]) is read as
    the list form, so a client that guesses the shape still works."""
    one, many = ID_ARGS.get(name, (None, None))
    if (one and isinstance(args, dict) and isinstance(args.get(one), list)
            and args.get(many) in (None, [])):
        args = {**{k: v for k, v in args.items() if k != one},
                many: args[one]}
    return args


def _wb_ids(name, args):
    """The ids a delete_entry or undo_entry call names. Returns None for
    the single-id form (answered exactly as before), else the list: up to
    WB_MAX_IDS distinct ids, in the order given."""
    one, many = ID_ARGS[name]
    raw = args.get(many)
    if raw is None:
        return None
    if args.get(one) not in (None, ""):
        raise ValueError(f"give {one} or {many}, not both")
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{many} must be a list with at least one id")
    ids = []
    for v in raw:
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{many} must be a list of id strings")
        if v.strip() not in ids:
            ids.append(v.strip()[:80])
    if len(ids) > WB_MAX_IDS:
        raise ValueError(f"at most {WB_MAX_IDS} ids per call")
    return ids


def write_cost(name, args):
    """How many write calls a tool call counts as: one per id it names.
    The hosted hourly limit charges this."""
    if name not in ID_ARGS or not isinstance(args, dict):
        return 1
    raw = normalize_ids(name, args).get(ID_ARGS[name][1])
    if not isinstance(raw, list):
        return 1
    return max(1, len({v.strip() for v in raw if isinstance(v, str)}))


def _batch_reply(results, done):
    """The answer for a list of ids: each id's own result, and one status
    for the call. `done` are the per-id statuses that count as success."""
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    ok = sum(n for st, n in counts.items() if st in done)
    out = {"status": (done[0] if ok == len(results)
                      else "partial" if ok else "failed"),
           "results": results, "counts": counts}
    if counts.get("queued"):
        out["delivery"] = WB_DELIVERY
    return out


def _batch_delete(mirror, ids, key, client, on_queued, max_ids):
    """delete_entry with a list: one inbox item per id, each id reported
    on its own. The switch and the phone's version are checked for the
    whole call, exactly as for one id."""
    dev = mirror.device()
    if not dev.get("write_enabled"):
        raise ValueError(WB_DISABLED)
    if "delete" not in (dev.get("kinds") or []):
        raise ValueError(WB_UPDATE)
    results = []
    for n, entry_id in enumerate(ids):
        r = {"entry_id": entry_id}
        results.append(r)
        if max_ids is not None and n >= max_ids:
            r.update(status="rate_limited", error=WB_HOURLY)
            continue
        status, day, _what = _wb_find(mirror, entry_id)
        if status != "ok":
            r.update(status=status, error=WB_FIND_ERRORS[status])
            continue
        if _what == "insulin" and insulin_closed(dev):
            r.update(status="not_allowed", error=insulin_off_entries(dev))
            continue
        try:
            q = mirror.queue_write(
                "delete", {"entry_id": entry_id, "day": day}, client,
                f"{key}:{entry_id}" if key not in (None, "") else None)
        except ValueError as e:
            r.update(status=("queue_full" if str(e) == WB_QUEUE_FULL
                             else "not_allowed"), error=str(e))
            continue
        r.update(id=q["id"], day=day)
        if q["duplicate"]:
            r.update(status="duplicate", state=q["state"])
            continue
        r["status"] = "queued"
        if on_queued:
            on_queued("delete", q["id"])
    out = _batch_reply(results, ("queued", "duplicate"))
    if out["counts"].get("queued"):
        out["undo"] = "undo_entry with a result's id restores that entry"
    return out


def _batch_undo(mirror, ids, client, on_queued, max_ids):
    """undo_entry with a list: each id taken back or refused on its own."""
    results = []
    for n, wid in enumerate(ids):
        if max_ids is not None and n >= max_ids:
            results.append({"target": wid, "status": "rate_limited",
                            "error": WB_HOURLY})
            continue
        out = mirror.undo_write(wid, client, strict=False)
        r = {"target": wid, "status": out["status"]}
        if out["status"] == "queued":
            r["id"] = out["id"]
            if out.get("new") and on_queued:
                on_queued("undo", out["id"])
        for k in ("note", "error"):
            if out.get(k):
                r[k] = out[k]
        results.append(r)
    return _batch_reply(results, ("queued", "cancelled"))


SAMPLE_EDIT = {
    "weight": "That entry is a weight. Give its corrected value as kg or lb.",
    "water": "That entry is water. Give its corrected amount as ml or oz.",
    "bodyfat": "That entry is body fat. Give its corrected value as "
               "body_fat_percent.",
    "insulin": "That entry is insulin. Give its corrected units, exactly as "
               "the person said them, or its kind (basal or bolus).",
}


def _insulin_units(v):
    """The units of one dose exactly as given: a number above 0, at most
    INSULIN_MAX_UNITS, with at most two decimals. Nothing is rounded: a
    value that does not fit is refused."""
    if v is None or v == "":
        raise ValueError(INSULIN_ASK_UNITS)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("units must be a number: the units of insulin exactly as the "
                         "person said them")
    f = float(v)
    if not math.isfinite(f) or f <= 0:
        raise ValueError("units must be more than 0")
    if f > INSULIN_MAX_UNITS:
        raise ValueError(f"units cannot be more than {INSULIN_MAX_UNITS} in one entry. Check the "
                         "number with the person. A larger dose is logged in the app")
    # Exactly a number of two decimals: 1e-9 is not "more than 0" by
    # rounding to 0.0, and 99.999999999 is not 100.
    if round(f, 2) != f or round(f, 2) <= 0:
        raise ValueError("units can have at most two decimals. Use the number the person "
                         "said, do not round it yourself: ask them")
    return round(f, 2)


def _insulin_kind(v):
    kind = str(v or "").strip().lower()
    if kind not in INSULIN_KINDS:
        raise ValueError(INSULIN_ASK_KIND)
    return kind


def _insulin_when(mirror, args):
    """(day, HH:MM, instant) of a dose. With a time the person gave, the
    day and time are the phone's wall clock and the phone reads them in
    its own zone: the instant is None. Today without a time is this
    minute, sent as the instant itself (seconds since 1970): the clock
    time this server would write for it comes from the offset the phone
    last registered, which is an hour off after a change of clocks or a
    flight until Marrow is opened, and the phone would file the dose at
    that wrong hour. An earlier day needs the time the person gave: a
    made up hour would be a made up fact about a medication."""
    day, now = _wb_day(mirror, args)
    given = args.get("time")
    if given not in (None, "") and not isinstance(given, str):
        raise ValueError("time must be HH:MM (24 hour), as text")
    when = _wb_time(args)
    if when is None:
        if day != now.strftime("%Y-%m-%d"):
            raise ValueError("time is required for a dose on an earlier day: HH:MM as the "
                             "person said it. Ask them, do not make one up")
        return day, now.strftime("%H:%M"), int(time.time() // 60) * 60
    if datetime.strptime(f"{day} {when}", "%Y-%m-%d %H:%M") > now + timedelta(minutes=5):
        raise ValueError("that time is in the future: it is "
                         f"{now.strftime('%Y-%m-%d %H:%M')} on the phone, by the clock it last "
                         "reported. If the phone changed time zone since, open Marrow once and "
                         "try again. Nothing was logged")
    return day, when, None


def insulin_instant_text(at):
    """A dose's instant as text nobody can read in a wrong zone: UTC, as
    queued_at is written."""
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def insulin_said_at(payload, at):
    """How a message names when a dose was taken. A time the person gave
    is said as they gave it. A dose logged with no time is this server's
    to name only as the instant: the clock time it would write comes from
    the offset the phone last registered, which can be an hour off."""
    if payload.get("at") is None:
        return f"{payload.get('day')} {payload.get('time')}"
    return insulin_instant_text(at)


def _same_dose(a, b):
    """Whether two insulin payloads are the same call sent twice: the
    units and kind, and the time when both gave one."""
    if (a.get("units"), a.get("reason")) != (b.get("units"), b.get("reason")):
        return False
    if a.get("at") is None and b.get("at") is None:
        return (a.get("day"), a.get("time")) == (b.get("day"), b.get("time"))
    return (a.get("at") is None) == (b.get("at") is None)


def _wb_clock(mirror, value, what):
    """'YYYY-MM-DD HH:MM' on the phone's clock -> (datetime, normalised)."""
    text = str(value or "").strip().replace("T", " ")[:16]
    try:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M")
    except ValueError:
        raise ValueError(f"{what} must be YYYY-MM-DD HH:MM (24 hour)")
    return dt, dt.strftime("%Y-%m-%d %H:%M")


def _wb_choices(raw, allowed, what, limit):
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{what} must be a list")
    out = []
    for v in raw[:limit]:
        name = str(v).strip().lower().replace("_", " ")
        if name not in allowed:
            raise ValueError(f"unknown {what} value: {v}")
        if name not in out:
            out.append(name)
    return out


def call_write_tool(mirror, name, args, client=None, on_queued=None,
                    max_ids=None):
    """The write tools. `on_queued(kind, id)` fires after a new entry is
    queued (the hosted service sends the phone a push from it). `max_ids`
    is how many ids of a list the caller's hourly limit still covers (the
    hosted service passes it): the ids past it are reported, not queued."""
    if name == "pending_entries":
        return mirror.pending_entries()
    args = normalize_ids(name, args)
    if name == "undo_entry":
        ids = _wb_ids(name, args)
        if ids is not None:
            return _batch_undo(mirror, ids, client, on_queued, max_ids)
        out = mirror.undo_write(args.get("id"), client)
        if out.get("status") == "queued":
            if out.pop("new", False) and on_queued:
                on_queued("undo", out["id"])
            out["delivery"] = WB_DELIVERY
        return out

    key = args.get("idempotency_key")
    if name == "log_meal":
        day, now = _wb_day(mirror, args)
        when = _wb_time(args)
        meal = _wb_meal(args, when, day, now)
        items = args.get("items")
        if not isinstance(items, list) or not items:
            raise ValueError("items must be a list with at least one food")
        if len(items) > WB_MAX_ITEMS:
            raise ValueError(f"at most {WB_MAX_ITEMS} foods per call")
        clean = []
        for it in items:
            if not isinstance(it, dict):
                raise ValueError("each item must be an object")
            food = " ".join(str(it.get("name") or "").split())[:120]
            if not food:
                raise ValueError("every item needs a name")
            clean.append({
                "name": food,
                "grams": _wb_num(it, "grams", 0, 5000, required=False),
                "kcal": _wb_num(it, "kcal", 0, 5000),
                "protein_g": _wb_num(it, "protein_g", 0, 1000),
                "carbs_g": _wb_num(it, "carbs_g", 0, 1000),
                "fat_g": _wb_num(it, "fat_g", 0, 1000),
                "nutrients": _wb_nutrients(it.get("nutrients")),
            })
        kind = "meal"
        payload = {"day": day, "meal": meal, "time": when, "items": clean}
        extra = {"day": day, "meal": meal, "totals": {
            k: round(sum(i[k] for i in clean), 1)
            for k in ("kcal", "protein_g", "carbs_g", "fat_g")}}
    elif name == "edit_entry":
        entry_id, day, what = _wb_entry(mirror, args)
        changes = {}
        if what != "food":
            # A weight, water or body fat row an AI logged: one new value.
            if any(args.get(f) is not None for f in
                   ("scale", "grams", "kcal", "protein_g", "carbs_g", "fat_g", "meal")):
                raise ValueError(SAMPLE_EDIT[what])
            if what == "weight":
                if args.get("kg") is not None:
                    changes["kg"] = _wb_num(args, "kg", 20, 400)
                elif args.get("lb") is not None:
                    changes["kg"] = round(_wb_num(args, "lb", 44, 882) * 0.45359237, 3)
            elif what == "water":
                if args.get("ml") is not None:
                    changes["ml"] = _wb_num(args, "ml", 1, 5000)
                elif args.get("oz") is not None:
                    changes["ml"] = round(_wb_num(args, "oz", 0.03, 170) * 29.5735, 1)
            elif what == "insulin":
                if "insulin" not in (mirror.device().get("kinds") or []):
                    # A correction writes the dose again: only while the
                    # phone takes insulin entries.
                    raise ValueError(insulin_off_entries(mirror.device()))
                if args.get("units") is not None:
                    changes["units"] = _insulin_units(args.get("units"))
                if args.get("kind") not in (None, ""):
                    changes["reason"] = _insulin_kind(args.get("kind"))
                stands = mirror.insulin_doses().get(entry_id)
                if changes and stands and mirror.insulin_repeat(
                        changes.get("units", stands["units"]), changes.get("reason", stands["reason"]),
                        stands["at"], confirmed=True, skip=entry_id):
                    raise ValueError("That would make it the same as another dose at that minute "
                                     "(same units and kind). Nothing was changed. If one of the two "
                                     "is a mistake, remove it with delete_entry.")
            elif args.get("body_fat_percent") is not None:
                changes["body_fat_percent"] = _wb_num(args, "body_fat_percent", 1, 75)
            if not changes:
                raise ValueError(SAMPLE_EDIT[what])
        for field, hi in ((("grams", 5000), ("kcal", 5000), ("protein_g", 1000),
                           ("carbs_g", 1000), ("fat_g", 1000))
                          if what == "food" else ()):
            v = _wb_num(args, field, 0, hi, required=False)
            if v is not None:
                if field == "grams" and v <= 0:
                    raise ValueError("grams must be more than 0")
                changes[field] = v
        scale = None
        if what == "food":
            meal = _wb_meal(args, None, day, mirror.local_now(), default=False)
            if meal:
                changes["meal"] = meal
            scale = _wb_num(args, "scale", 0.05, 20, required=False)
            if not changes and scale is None:
                raise ValueError("say what to change: scale, grams, kcal, "
                                 "protein_g, carbs_g, fat_g or meal")
            if scale is not None and any(k != "meal" for k in changes):
                raise ValueError("give scale or new numbers, not both")
        kind = "edit"
        payload = {"entry_id": entry_id, "day": day, "scale": scale,
                   "set": changes}
        extra = {"entry_id": entry_id, "day": day}
        if what != "food":
            extra.update(changes)
    elif name == "delete_entry":
        ids = _wb_ids(name, args)
        if ids is not None:
            return _batch_delete(mirror, ids, key, client, on_queued, max_ids)
        entry_id, day, _what = _wb_entry(mirror, args)
        if _what == "insulin" and insulin_closed(mirror.device()):
            raise ValueError(insulin_off_entries(mirror.device()))
        kind = "delete"
        payload = {"entry_id": entry_id, "day": day}
        extra = {"entry_id": entry_id, "day": day}
    elif name == "log_water":
        day, _ = _wb_day(mirror, args)
        if args.get("ml") is not None:
            ml = _wb_num(args, "ml", 1, 5000)
        elif args.get("oz") is not None:
            ml = round(_wb_num(args, "oz", 0.03, 170) * 29.5735, 1)
        else:
            raise ValueError("give ml or oz")
        kind = "water"
        payload = {"day": day, "time": _wb_time(args), "ml": ml}
        extra = {"day": day, "ml": ml}
    elif name == "log_weight":
        day, _ = _wb_day(mirror, args)
        if args.get("kg") is not None:
            kg = _wb_num(args, "kg", 20, 400)
        elif args.get("lb") is not None:
            kg = round(_wb_num(args, "lb", 44, 882) * 0.45359237, 3)
        else:
            raise ValueError("give kg or lb")
        kind = "weight"
        payload = {"day": day, "time": _wb_time(args), "kg": kg}
        extra = {"day": day, "kg": kg}
        fat = _wb_num(args, "body_fat_percent", 1, 75, required=False)
        if fat is not None:
            if "bodyfat" not in (mirror.device().get("kinds") or []):
                raise ValueError(WB_UPDATE)
            payload["body_fat_percent"] = fat
            extra["body_fat_percent"] = fat
    elif name == "log_insulin":
        dev = mirror.device()
        if dev.get("write_enabled") and "insulin" not in (dev.get("kinds") or []):
            # An older Marrow, Android, the switch off, or Apple Health
            # does not let Marrow write insulin.
            raise ValueError(insulin_off(dev))
        units = _insulin_units(args.get("units"))
        reason = _insulin_kind(args.get("kind"))
        day, when, at = _insulin_when(mirror, args)
        payload = {"day": day, "time": when, "units": units, "reason": reason}
        if at is not None:
            payload["at"] = at
        sent = mirror.keyed_write(key)
        if sent:
            # The same call again under its key answers with the first
            # entry (below). Another dose under a used key would be
            # answered "duplicate" and never logged: said out loud instead.
            try:
                same = sent[0] == "insulin" and _same_dose(json.loads(sent[1]), payload)
            except ValueError:
                same = False
            if not same:
                raise ValueError("That idempotency_key was already used for another entry, so "
                                 "nothing was logged. Send this dose with a new key, or with none.")
        else:
            again = mirror.insulin_repeat(units, reason, mirror._insulin_instant(payload),
                                          confirmed=args.get("confirm_repeat") is True)
            if again:
                raise ValueError(again)
        if key in (None, ""):
            # insulin_repeat alone says what a second copy is: a dose that
            # failed on the phone, was cancelled or was removed can be sent
            # again at once, which the two-minute rule for other kinds
            # would answer with "duplicate".
            key = "dose:" + secrets.token_hex(8)
        kind = "insulin"
        if at is None:
            # The day and time the person gave, as they gave them.
            extra = {"day": day, "time": when, "units": units, "kind": reason}
        else:
            # No time given: the instant it was logged at, which is what
            # the phone files it by. Not a clock time: this server knows
            # the phone's zone only as last registered, and "09:30" for a
            # dose filed at 10:30 would be a wrong fact about a dose.
            extra = {"at": insulin_instant_text(at), "units": units, "kind": reason}
    elif name == "log_workout":
        day, _ = _wb_day(mirror, args)
        activity = str(args.get("activity") or "").strip().lower()
        if activity not in ACTIVITIES:
            raise ValueError("activity must be one of: " + ", ".join(ACTIVITIES))
        minutes = _wb_num(args, "minutes", 1, 1440)
        kind = "workout"
        payload = {"day": day, "time": _wb_time(args), "activity": activity,
                   "minutes": minutes,
                   "kcal": _wb_num(args, "kcal", 0, 10000, required=False),
                   "name": " ".join(str(args.get("name") or "").split())[:60] or None}
        extra = {"day": day, "activity": activity, "minutes": minutes}
    elif name == "log_strength":
        day, _ = _wb_day(mirror, args)
        raw = args.get("exercises")
        if not isinstance(raw, list) or not raw:
            raise ValueError("exercises must be a list with at least one exercise")
        if len(raw) > 30:
            raise ValueError("at most 30 exercises per session")
        exercises, total = [], 0
        for ex in raw:
            if not isinstance(ex, dict):
                raise ValueError("each exercise must be an object")
            title = " ".join(str(ex.get("name") or "").split())[:80]
            if not title:
                raise ValueError("every exercise needs a name")
            sets = ex.get("sets")
            if not isinstance(sets, list) or not sets:
                raise ValueError(f"{title} needs at least one set")
            if len(sets) > 30:
                raise ValueError("at most 30 sets per exercise")
            clean = []
            for st in sets:
                if not isinstance(st, dict):
                    raise ValueError("each set must be an object")
                reps = _wb_num(st, "reps", 1, 500)
                if reps != int(reps):
                    raise ValueError("reps must be a whole number")
                if st.get("weight_lb") is not None:
                    lb = _wb_num(st, "weight_lb", 0, 2000)
                elif st.get("weight_kg") is not None:
                    lb = round(_wb_num(st, "weight_kg", 0, 900) / 0.45359237, 2)
                else:
                    lb = 0.0        # bodyweight
                entry = {"reps": int(reps), "weight_lb": lb}
                skind = st.get("kind")
                if skind is not None:
                    if skind not in SET_KINDS:
                        raise ValueError("a set's kind must be work, warmup, "
                                         "failure or drop")
                    if skind != "work":
                        # Older phones store every set as work. Refusing
                        # beats counting a warm-up as a record there.
                        if "setkind" not in (mirror.device().get("kinds") or []):
                            raise ValueError(WB_UPDATE)
                        entry["kind"] = skind
                clean.append(entry)
            total += len(clean)
            exercises.append({"name": title, "sets": clean})
        kind = "strength"
        payload = {"day": day, "time": _wb_time(args),
                   "name": " ".join(str(args.get("name") or "").split())[:60] or None,
                   "minutes": _wb_num(args, "minutes", 1, 600, required=False),
                   "exercises": exercises}
        extra = {"day": day, "exercises": len(exercises), "sets": total}
    elif name == "log_sleep":
        start, bedtime = _wb_clock(mirror, args.get("bedtime"), "bedtime")
        end, wake = _wb_clock(mirror, args.get("wake"), "wake")
        now = mirror.local_now()
        minutes = (end - start).total_seconds() / 60
        if minutes < 20 or minutes > 18 * 60:
            raise ValueError("wake must be 20 minutes to 18 hours after bedtime")
        if end > now + timedelta(minutes=5):
            raise ValueError("wake cannot be in the future (it is "
                             f"{now.strftime('%Y-%m-%d %H:%M')} on the phone)")
        if start < now - timedelta(days=WB_DAYS_BACK):
            raise ValueError(f"bedtime cannot be more than {WB_DAYS_BACK} days back")
        for night in mirror.sleep(WB_DAYS_BACK + 2):
            # The night and, since naps count (1.7.8), each nap.
            for lo, hi in ([(night.get("bedtime"), night.get("wake"))]
                           + [(n.get("start"), n.get("end"))
                              for n in night.get("naps") or []]):
                try:
                    a = datetime.strptime(lo, "%Y-%m-%d %H:%M")
                    b = datetime.strptime(hi, "%Y-%m-%d %H:%M")
                except (TypeError, ValueError):
                    continue
                if start < b and end > a:
                    raise ValueError("That time already has sleep recorded "
                                     f"({lo} to {hi}). Nothing was added.")
        kind = "sleep"
        payload = {"bedtime": bedtime, "wake": wake}
        extra = {"bedtime": bedtime, "wake": wake,
                 "hours": round(minutes / 60, 2)}
    elif name == "log_symptom":
        day, _ = _wb_day(mirror, args)
        symptom = str(args.get("symptom") or "").strip().lower().replace(" ", "_")
        if symptom not in SYMPTOMS:
            raise ValueError("symptom must be one of: " + ", ".join(SYMPTOMS))
        severity = str(args.get("severity") or "present").strip().lower()
        if severity not in SEVERITIES:
            raise ValueError("severity must be present, mild, moderate or severe")
        kind = "symptom"
        payload = {"day": day, "time": _wb_time(args), "symptom": symptom,
                   "severity": severity,
                   "minutes": _wb_num(args, "minutes", 0, 1440, required=False)}
        extra = {"day": day, "symptom": symptom, "severity": severity}
    elif name == "log_mood":
        day, _ = _wb_day(mirror, args)
        feeling = str(args.get("feeling") or "").strip().lower()
        if feeling not in MOOD_FEELINGS:
            raise ValueError("feeling must be one of: " + ", ".join(MOOD_FEELINGS))
        mood_kind = str(args.get("kind") or "momentary").strip().lower()
        if mood_kind not in ("momentary", "daily"):
            raise ValueError("kind must be momentary or daily")
        kind = "mood"
        payload = {"day": day, "time": _wb_time(args), "kind": mood_kind,
                   "feeling": feeling, "valence": MOOD_FEELINGS[feeling],
                   "labels": _wb_choices(args.get("labels"), MOOD_LABELS, "labels", 6),
                   "about": _wb_choices(args.get("about"), MOOD_ABOUT, "about", 4)}
        extra = {"day": day, "feeling": feeling}
    elif name == "set_targets":
        changes = {}
        for field, (lo, hi) in TARGET_BOUNDS.items():
            v = _wb_num(args, field, lo, hi, required=False)
            if v is not None:
                changes[field] = v
        if not changes:
            raise ValueError("give at least one target: "
                             + ", ".join(TARGET_BOUNDS))
        kind = "targets"
        payload = {"set": changes}
        extra = {"set": changes}
    else:
        raise ValueError(f"unknown tool: {name}")

    q = mirror.queue_write(kind, payload, client, key)
    if q["duplicate"]:
        return {"status": "duplicate", "id": q["id"], "state": q["state"],
                "note": "The same entry was sent a moment ago, so it was "
                        "not added twice. To add it again on purpose, pass "
                        "a new idempotency_key."}
    if on_queued:
        on_queued(kind, q["id"])
    out = {"status": "queued", "id": q["id"], **extra, "delivery": WB_DELIVERY}
    ids_known = "sampleids" in (mirror.device().get("kinds") or [])
    # The ids the rows will have, so one of them can be corrected (edit_entry)
    # or removed (delete_entry) without reading the log first.
    if kind == "meal":
        out["entry_ids"] = [f"{q['id']}-{n}" for n in range(len(payload["items"]))]
    elif kind in SAMPLE_KINDS and ids_known:
        out["entry_ids"] = [f"{q['id']}-0"] + (
            [f"{q['id']}-1"] if payload.get("body_fat_percent") is not None else [])
    if kind not in NO_UNDO_KINDS and (kind not in SAMPLE_KINDS or ids_known):
        out["undo"] = "undo_entry with this id"
    return out


def read_targets(mirror):
    """The targets the phone last reported (it sends them with /device)."""
    dev = mirror.device()
    targets = dev.get("targets") or {}
    if not targets:
        return {"targets": None,
                "note": "The phone has not shared its targets yet. They "
                        "arrive the next time a current version of Marrow "
                        "is opened."}
    return {"targets": targets,
            "as_of": datetime.fromtimestamp(dev.get("updated") or 0, timezone.utc)
                             .strftime("%Y-%m-%dT%H:%M:%SZ")}


SUMMARY_KEYS = ["step_count", "active_energy_burned", "apple_exercise_time",
                "resting_heart_rate", "heart_rate_variability_s_d_n_n",
                "body_mass", "dietary_energy_consumed"]


# ---- the app's statistics, ported (Core/Derive.swift, derive.py) ----
# A day is scored against its OWN trailing history, the day itself
# excluded, so a value is always read against this person's normal and an
# AI says about a day what the Home page says.

def _shift(day, delta):
    return (date.fromisoformat(day) + timedelta(days=delta)).isoformat()


def rolling(series, window, min_n=5):
    """{day: (mean, sd, n)} over the preceding `window` days."""
    days = sorted(series)
    out = {}
    for i, d in enumerate(days):
        lo = _shift(d, -window)
        hist = [series[x] for x in days[:i] if x >= lo]
        if len(hist) >= min_n:
            sd = statistics.pstdev(hist) if len(hist) > 1 else 0.0
            out[d] = (statistics.fmean(hist), sd, len(hist))
    return out


def zscores(series, window=60):
    return {d: (series[d] - m) / sd
            for d, (m, sd, _n) in rolling(series, window).items() if sd > 0}


def trend_per_month(series, days_back=90):
    """Least-squares slope over the last `days_back` days with data, per
    month. None under 10 points."""
    days = sorted(series)[-days_back:]
    if len(days) < 10:
        return None
    x0 = date.fromisoformat(days[0])
    xs = [(date.fromisoformat(d) - x0).days for d in days]
    ys = [series[d] for d in days]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if not den:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den * 30


def z_context(z):
    """The app's words for a z (Display.zContext)."""
    if z is None:
        return "building your baseline"
    if z < -1.5:
        return "well below your normal"
    if z < -0.7:
        return "below your normal"
    if z > 1.5:
        return "well above your normal"
    if z > 0.7:
        return "above your normal"
    return "normal for you"


def _r(v, nd=1):
    return None if v is None else round(v, nd)


def _direction(trend, sd, mean):
    """A slope smaller than half the day-to-day spread (or 1% of the
    level when the spread is zero) is flat, not a trend."""
    if trend is None:
        return "unknown"
    noise = sd * 0.5 if sd else abs(mean or 0) * 0.01
    if abs(trend) <= noise:
        return "flat"
    return "up" if trend > 0 else "down"


# The metrics the model-ready reads cover by default, with the plain
# name an AI should use. sleep_hours is the night rule, not a record type.
BRIEF_KEYS = [
    ("step_count", "steps"),
    ("active_energy_burned", "active calories"),
    ("apple_exercise_time", "exercise minutes"),
    ("resting_heart_rate", "resting heart rate"),
    ("heart_rate_variability_s_d_n_n", "heart rate variability"),
    ("body_mass", "body weight"),
    ("dietary_energy_consumed", "calories eaten"),
    ("dietary_protein", "protein eaten"),
    ("dietary_water", "water"),
    ("sleep_hours", "hours asleep"),
]
BRIEF_NAMES = dict(BRIEF_KEYS)


def _plain(key):
    return BRIEF_NAMES.get(key) or key.replace("_", " ")


HOW_TO_READ = ("z is how far a value sits from this user's own trailing "
               "window, in standard deviations of their day-to-day spread, "
               "the day itself excluded. The phrases are the app's: beyond "
               "0.7 is above or below their normal, beyond 1.5 well above or "
               "well below. direction compares the 90-day slope with that "
               "spread. None means too little history yet. A total still "
               "growing today (steps, calories, exercise minutes) reads so "
               "far today and is scored on the last complete day, the app's "
               "partial-day rule.")


def parse_day(s, key="day"):
    s = str(s or "")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        raise ValueError(f"{key} must be a date like 2026-10-22")
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        raise ValueError(f"{key} is not a real date")


def day_arg(mirror, args, key="day"):
    v = args.get(key)
    if v in (None, ""):
        return mirror.today()
    day = parse_day(v, key)
    if day > mirror.today():
        raise ValueError(f"{key} is in the future on the phone's calendar")
    return day


def clamp_int(args, key, default, lo, hi):
    try:
        v = int(args.get(key, default))
    except (TypeError, ValueError, OverflowError):   # Infinity overflows
        v = default
    return max(lo, min(v, hi))


def metric_series(mirror, key, floor, ceil):
    """{day: value} over floor..ceil, or None when the mirror has never
    seen that metric. sleep_hours is a night per wake day."""
    if key == "sleep_hours":
        if not mirror.resolve("sleep_analysis"):
            return None
        return {n["night"]: n["asleep_hours"]
                for n in mirror.sleep(0, floor=floor, ceil=ceil)}
    t = mirror.resolve(key)
    if not t:
        return None
    return {d: v for d, v in mirror.daily(t, 0, floor=floor, ceil=ceil)}


def is_cumulative(mirror, key):
    """A day total that is still growing (steps, calories, exercise minutes)
    as against a reading (resting heart rate, weight). The app never scores
    a growing total against full days before its day is over (the
    partial-day rule), and neither does this server."""
    t = mirror.resolve(key)
    return bool(t) and t in CUMULATIVE_TYPES


def metric_unit(mirror, key):
    if key == "sleep_hours":
        return "h"
    t = mirror.resolve(key)
    if not t:
        return ""
    row = mirror.conn.execute(
        "SELECT unit FROM records WHERE type=? AND unit IS NOT NULL "
        "AND unit!='' LIMIT 1", (t,)).fetchone()
    return row[0] if row else ""


def _unit(mirror, t):
    """{"unit": ...} for a metric's values as the tools give them. Nothing
    when it is not known, and nothing for a type whose value is a word."""
    if t in PERCENT_TYPES:
        return {"unit": "%"}
    if not (t.startswith("HKQuantityType") or is_source_key(t)):
        return {}
    unit = metric_unit(mirror, t)
    if not unit:
        keys = sorted(app_keys(t))
        row = mirror.conn.execute(
            f"SELECT unit FROM daily_verified WHERE type IN ({','.join('?' * len(keys))}) "
            "AND unit!='' LIMIT 1", keys).fetchone()
        unit = row[0] if row else ""
    return {"unit": unit} if unit else {}


def baseline_of(mirror, key, series, day, window):
    days = sorted(series)
    latest = days[-1]
    base = rolling(series, window).get(latest)
    z = (series[latest] - base[0]) / base[1] if base and base[1] > 0 else None
    recent = [series[d] for d in days if d > _shift(latest, -7)]
    trend = trend_per_month({d: series[d] for d in days if d > _shift(day, -90)})
    return {"key": key, "name": BRIEF_NAMES.get(key, key.replace("_", " ")),
            "unit": metric_unit(mirror, key),
            "latest_day": latest, "latest": _r(series[latest], 2),
            "days_ago": (date.fromisoformat(day) - date.fromisoformat(latest)).days,
            "baseline": ({"mean": _r(base[0], 2), "sd": _r(base[1], 2), "n": base[2]}
                         if base else None),
            "z": _r(z, 2), "context": z_context(z),
            "mean_7": _r(statistics.fmean(recent), 2),
            "trend_per_month": _r(trend, 2),
            "direction": _direction(trend, base[1] if base else 0,
                                    base[0] if base else series[latest])}


def baselines(mirror, args):
    day = day_arg(mirror, args)
    window = clamp_int(args, "window", 60, 7, 90)
    keys = args.get("metrics")
    if keys in (None, "", []):
        keys = [k for k, _ in BRIEF_KEYS]
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise ValueError("metrics must be a list of metric keys (see list_metrics)")
    floor = _shift(day, -max(window, 90) - 1)
    out, missing = [], []
    today = mirror.today()
    for key in keys[:40]:
        series = metric_series(mirror, key, floor, day)
        if series and day == today and is_cumulative(mirror, key):
            # Today's total is still growing: score the last complete day.
            series = {d: v for d, v in series.items() if d < day}
        if not series:
            missing.append(key)
            continue
        out.append(baseline_of(mirror, key, series, day, window))
    return {"day": day, "window_days": window, "metrics": out,
            "missing": missing, "how_to_read": HOW_TO_READ}


def _bed_minutes(stamp):
    """Bedtime as minutes after 18:00, so a night that starts after
    midnight averages with one that starts before it."""
    h, m = int(stamp[11:13]), int(stamp[14:16])
    return (h * 60 + m - 18 * 60) % 1440


def _per_week(n, days):
    return _r(n * 7 / days, 1) if days else None


def what_changed(mirror, args):
    day = day_arg(mirror, args)
    days = clamp_int(args, "days", 7, 1, 30)
    compare = clamp_int(args, "compare_days", 28, 7, 90)
    r_from, r_to = _shift(day, -(days - 1)), day
    p_from, p_to = _shift(r_from, -compare), _shift(r_from, -1)
    metrics, notable = [], []
    for key, name in BRIEF_KEYS:
        series = metric_series(mirror, key, p_from, r_to)
        if not series:
            continue
        growing = r_to == mirror.today() and is_cumulative(mirror, key)
        recent = [v for d, v in series.items() if d >= r_from and not (growing and d == r_to)]
        prior = [v for d, v in series.items() if d < r_from]
        unit = metric_unit(mirror, key)
        e = {"key": key, "name": name, "unit": unit,
             "recent_days": len(recent), "prior_days": len(prior)}
        if len(recent) < 2 or len(prior) < 5:
            e["change"] = "not enough data"
            metrics.append(e)
            continue
        rm, pm = statistics.fmean(recent), statistics.fmean(prior)
        sd = statistics.pstdev(prior)
        delta = rm - pm
        pct = delta / pm * 100 if pm else None
        z = delta / sd if sd > 0 else None
        if z is not None:
            is_notable = abs(z) >= 0.7
        else:
            is_notable = delta != 0
        direction = "flat" if (z is not None and abs(z) < 0.25) or delta == 0 \
            else ("up" if delta > 0 else "down")
        e.update({"recent_mean": _r(rm, 2), "prior_mean": _r(pm, 2),
                  "change": _r(delta, 2), "change_pct": _r(pct, 1), "z": _r(z, 2),
                  "direction": direction, "notable": is_notable})
        metrics.append(e)
        if is_notable:
            u = f" {unit}" if unit and unit != "count" else ""
            how = f"{abs(pct):.0f}%" if pct is not None else f"{abs(delta):g}{u}"
            notable.append(f"{name.capitalize()} {direction} {how}: "
                           f"{_r(rm, 1):g} vs {_r(pm, 1):g}{u} before")
    metrics.sort(key=lambda e: (not e.get("notable"), -abs(e.get("z") or 0)))

    removed = mirror._removed_not_pushed()

    def diary_days(lo, hi):
        marks = ",".join("?" * len(removed))
        rows = mirror.conn.execute(
            "SELECT day, SUM(kcal), SUM(protein) FROM diary WHERE day>=? AND day<=? "
            f"AND {REAL_DAY} AND entry_id NOT IN ({marks}) GROUP BY day",
            (lo, hi, *sorted(removed))).fetchall()
        return {"days_logged": len(rows),
                "kcal_per_logged_day": _r(statistics.fmean([r[1] or 0 for r in rows]))
                if rows else None,
                "protein_g_per_logged_day": _r(statistics.fmean([r[2] or 0 for r in rows]))
                if rows else None}

    def lifting(lo, hi, span):
        sessions, sets, volume = mirror.conn.execute(
            "SELECT COUNT(DISTINCT session_id), COUNT(*), "
            "COALESCE(SUM(COALESCE(weight,0)*COALESCE(reps,0)),0) FROM strength_sets "
            "WHERE kind!='warmup' AND day>=? AND day<=?", (lo, hi)).fetchone()
        workouts = len(mirror.workouts(0, floor=lo, ceil=hi))
        return {"lifting_sessions_per_week": _per_week(sessions, span),
                "working_sets_per_week": _per_week(sets, span),
                "volume_per_week": _per_week(volume, span),
                "workouts_per_week": _per_week(workouts, span)}

    nights = mirror.sleep(0, floor=p_from, ceil=r_to)
    rn = [n for n in nights if n["night"] >= r_from]
    pn = [n for n in nights if n["night"] < r_from]
    sleep = {"recent_nights": len(rn), "prior_nights": len(pn)}
    if len(rn) >= 2 and len(pn) >= 5:
        rh = statistics.fmean(n["asleep_hours"] for n in rn)
        ph = statistics.fmean(n["asleep_hours"] for n in pn)
        # Bedtimes of real nights only: a naps-only day has none.
        rb = [_bed_minutes(n["bedtime"]) for n in rn if not n.get("nap_only")]
        pb = [_bed_minutes(n["bedtime"]) for n in pn if not n.get("nap_only")]
        shift = (statistics.fmean(rb) - statistics.fmean(pb)) if rb and pb else 0.0
        sleep.update({"recent_hours": _r(rh, 2), "prior_hours": _r(ph, 2),
                      "change_hours": _r(rh - ph, 2),
                      "bedtime_shift_min": round(shift)})
        if abs(shift) >= 30:
            notable.append(f"Bedtime is {abs(round(shift))} min "
                           f"{'later' if shift > 0 else 'earlier'} than before")
        if abs(rh - ph) >= 0.5:
            notable.append(f"Sleep {'up' if rh > ph else 'down'} "
                           f"{abs(rh - ph):.1f} h a night: {rh:.1f} vs {ph:.1f} h before")

    new, stopped = [], []
    for t, _u, _n, lo, hi in mirror.types():
        key = short_key(t)
        rec = mirror.conn.execute(
            "SELECT COUNT(DISTINCT day) FROM records WHERE type=? AND day>=? AND day<=?",
            (t, r_from, r_to)).fetchone()[0]
        pri = mirror.conn.execute(
            "SELECT COUNT(DISTINCT day) FROM records WHERE type=? AND day>=? AND day<=?",
            (t, p_from, p_to)).fetchone()[0]
        if rec and not pri and lo >= r_from:
            new.append(key)
        elif pri >= compare * 0.5 and not rec:
            stopped.append(key)
    for key in stopped[:5]:
        notable.append(f"{key} stopped arriving (none in the last {days} days)")
    return {"recent": {"from": r_from, "to": r_to, "days": days},
            "prior": {"from": p_from, "to": p_to, "days": compare},
            "metrics": metrics,
            "food": {"recent": diary_days(r_from, r_to), "prior": diary_days(p_from, p_to)},
            "training": {"recent": lifting(r_from, r_to, days),
                         "prior": lifting(p_from, p_to, compare)},
            "sleep": sleep, "streams": {"new": new, "stopped": stopped},
            "notable": notable, "how_to_read": HOW_TO_READ}


def stale_streams(mirror, today, floor60):
    """Metrics that arrive most days but have not for three: the phone has
    not synced, or the source stopped. Only these make an absence suspect."""
    out = []
    cutoff = _shift(today, -2)
    for t, _u, _n, lo, hi in mirror.types():
        if t == "HKCategoryTypeIdentifierSleepAnalysis" or hi >= cutoff:
            continue
        span = (date.fromisoformat(today) - date.fromisoformat(max(lo, floor60))).days + 1
        cov = mirror.conn.execute(
            "SELECT COUNT(DISTINCT day) FROM records WHERE type=? AND day>=?",
            (t, floor60)).fetchone()[0]
        if span >= 7 and cov >= 0.7 * span:
            out.append((short_key(t), hi))
    return out


def data_quality(mirror, args):
    days = clamp_int(args, "days", 14, 1, 90)
    today = mirror.today()
    floor = _shift(today, -(days - 1))
    floor60 = _shift(today, -59)
    stale = dict(stale_streams(mirror, today, floor60))
    metrics, issues = [], []
    for t, unit, n, lo, hi in mirror.types():
        if t == "HKCategoryTypeIdentifierSleepAnalysis":
            continue
        key = short_key(t)
        # The window ends today: a future-dated row (a phone clock that
        # ran ahead) is not coverage of the last `days` days, and counting
        # it read as coverage over 100%.
        cov = mirror.conn.execute(
            "SELECT COUNT(DISTINCT day) FROM records WHERE type=? AND day>=? AND day<=?",
            (t, floor, today)).fetchone()[0]
        cov60 = mirror.conn.execute(
            "SELECT COUNT(DISTINCT day) FROM records WHERE type=? AND day>=? AND day<=?",
            (t, floor60, today)).fetchone()[0]
        span60 = (date.fromisoformat(today) - date.fromisoformat(max(lo, floor60))).days + 1
        cadence = "daily" if span60 >= 7 and cov60 >= 0.7 * span60 else "occasional"
        sources = [s for (s,) in mirror.conn.execute(
            "SELECT source_name FROM records WHERE type=? AND day>=? AND day<=? "
            "GROUP BY source_name ORDER BY COUNT(*) DESC LIMIT 3", (t, floor60, today))]
        if not sources and source_brand(t):
            sources = [source_brand(t)]
        metrics.append({"key": key, "unit": unit or "", "first_day": lo, "latest_day": hi,
                        "days_with_data": cov, "coverage_pct": round(cov * 100 / days),
                        "cadence": cadence, "sources": [ai_source_label(v) for v in sources],
                        "stale": key in stale,
                        "verified_days": len(mirror.verified(t, floor, today))})
        if key in stale:
            issues.append(f"{_plain(key).capitalize()} has not synced since {hi}")
        if len(sources) > 1 and t in CUMULATIVE_TYPES:
            rule = ("overlapping activity counts once and separate intervals add up"
                    if counts_larger(t) else "the richest source wins each day")
            issues.append(f"{key} comes from {len(sources)} sources, {rule}")
    d_days, d_last, d_n = mirror.conn.execute(
        "SELECT COUNT(DISTINCT day), MAX(day), COUNT(*) FROM diary WHERE day>=? AND day<=? AND " + REAL_DAY,
        (floor, today)).fetchone()
    d_last_any = mirror.conn.execute("SELECT MAX(day) FROM diary WHERE " + REAL_DAY).fetchone()[0]
    diary = {"days_logged": d_days, "entries": d_n, "latest_day": d_last or d_last_any,
             "coverage_pct": round(d_days * 100 / days)}
    if d_last_any and d_days < days * 0.5:
        issues.append(f"Food was logged on {d_days} of the last {days} days: "
                      "calorie and protein figures cover only those days")
    nights = mirror.sleep(0, floor=floor, ceil=today)
    last_night = mirror.conn.execute(
        "SELECT MAX(day) FROM records WHERE type='HKCategoryTypeIdentifierSleepAnalysis'"
    ).fetchone()[0]
    sleep = {"nights": len(nights), "latest_night": nights[-1]["night"] if nights else None,
             "latest_record_day": last_night, "coverage_pct": round(len(nights) * 100 / days)}
    if last_night and not nights:
        issues.append(f"No sleep in the last {days} nights (last recorded {last_night})")
    if not last_night:
        issues.append("Sleep is not synced to this mirror")
    s_n, s_last = mirror.conn.execute(
        "SELECT COUNT(DISTINCT session_id), MAX(day) FROM strength_sets WHERE day>=? AND day<=?",
        (floor, today)).fetchone()
    s_last_any = mirror.conn.execute("SELECT MAX(day) FROM strength_sets").fetchone()[0]
    w_n = len(mirror.workouts(0, floor=floor, ceil=today))
    training = {"lifting_sessions": s_n, "latest_lifting_day": s_last or s_last_any,
                "workouts": w_n}
    dev = mirror.device()
    st = mirror.status()
    return {"today": today, "as_of": mirror.local_now().strftime("%Y-%m-%d %H:%M"),
            "last_sync": mirror.last_sync(), "window_days": days,
            "records": st.get("records"), "first_day": st.get("first_day"),
            "metrics": metrics, "diary": diary, "sleep": sleep, "training": training,
            "write_back": {"enabled": bool(dev.get("write_enabled")),
                           "kinds": dev.get("kinds") or [],
                           "app_version": dev.get("app_version") or "",
                           "timezone_offset_hours": (dev.get("tz_offset_seconds") or 0) / 3600},
            "issues": issues}


def daily_brief(mirror, args):
    day = day_arg(mirror, args)
    today = mirror.today()
    window = clamp_int(args, "window", 60, 7, 90)
    floor = _shift(day, -window - 1)
    dev = mirror.device()
    targets = dev.get("targets") or {}
    metrics, flags, value = [], [], {}
    for key, name in BRIEF_KEYS:
        if key == "sleep_hours":
            continue
        series = metric_series(mirror, key, floor, day)
        if series is None:
            continue
        unit = metric_unit(mirror, key)
        v = series.get(day)
        e = {"key": key, "name": name, "unit": unit, "value": _r(v, 2)}
        if v is None:
            latest = max(series) if series else None
            if latest:
                e.update({"latest_day": latest, "latest": _r(series[latest], 2)})
            e["context"] = "nothing for this day"
        elif day == today and is_cumulative(mirror, key):
            # The partial-day rule: a total still growing is shown beside
            # a usual full day, never scored against one.
            base = rolling(series, window).get(day)
            e.update({"context": "so far today",
                      "usual": _r(base[0], 2) if base else None})
        else:
            base = rolling(series, window).get(day)
            z = (v - base[0]) / base[1] if base and base[1] > 0 else None
            e.update({"z": _r(z, 2), "context": z_context(z),
                      "usual": _r(base[0], 2) if base else None})
            if z is not None and abs(z) > 1.5:
                u = f" {unit}" if unit and unit != "count" else ""
                flags.append(f"{name.capitalize()}: {z_context(z)} "
                             f"({_r(v, 1):g} vs a usual {_r(base[0], 1):g}{u})")
        value[key] = v
        metrics.append(e)

    removed = mirror._removed_not_pushed()
    rows = [r[:6] for r in mirror.conn.execute(
        "SELECT meal, name, kcal, protein, carbs, fat, entry_id FROM diary WHERE day=? "
        "ORDER BY logged_at", (day,)) if r[6] not in removed]
    meals = []
    for meal, _n, _k, _p, _c, _f in rows:
        if meal and meal not in meals:
            meals.append(meal)
    food = {"entries": len(rows),
            "kcal": _r(sum(r[2] or 0 for r in rows)) if rows else None,
            "protein_g": _r(sum(r[3] or 0 for r in rows)) if rows else None,
            "carbs_g": _r(sum(r[4] or 0 for r in rows)) if rows else None,
            "fat_g": _r(sum(r[5] or 0 for r in rows)) if rows else None,
            "meals": meals, "source": "diary" if rows else None}
    if not rows and value.get("dietary_energy_consumed") is not None:
        food.update({"kcal": _r(value["dietary_energy_consumed"]),
                     "protein_g": _r(value.get("dietary_protein")),
                     "source": "apple_health"})
    if food["kcal"] is None:
        if day == today:
            if mirror.local_now().hour >= 11:
                flags.append("No food logged yet today")
        else:
            flags.append("No food was logged that day")

    water_ml = value.get("dietary_water")
    water = {"ml": _r(water_ml)}
    if targets.get("water_ml"):
        water["target_ml"] = targets["water_ml"]
        water["remaining_ml"] = _r(max(targets["water_ml"] - (water_ml or 0), 0))

    night = mirror.sleep(0, floor=day, ceil=day)
    sleep = None
    if night:
        n = night[0]
        series = metric_series(mirror, "sleep_hours", floor, day) or {}
        base = rolling(series, window).get(day)
        z = (n["asleep_hours"] - base[0]) / base[1] if base and base[1] > 0 else None
        sleep = {**n, "z": _r(z, 2), "context": z_context(z),
                 "usual_hours": _r(base[0], 2) if base else None}
        if z is not None and abs(z) > 1.5:
            flags.append(f"Sleep: {z_context(z)} ({n['asleep_hours']:.1f} h "
                         f"vs a usual {base[0]:.1f} h)")
    elif mirror.resolve("sleep_analysis"):
        flags.append(f"No sleep recorded for the night ending {day}")

    lifts = [{"session": name or "Workout", "sets": sets,
              "working_sets": work, "volume": _r(vol)}
             for name, sets, work, vol in mirror.conn.execute(
                 "SELECT session_name, COUNT(*), "
                 "SUM(CASE WHEN kind!='warmup' THEN 1 ELSE 0 END), "
                 "SUM(CASE WHEN kind!='warmup' THEN COALESCE(weight,0)*COALESCE(reps,0) "
                 "ELSE 0 END) FROM strength_sets WHERE day=? GROUP BY session_id "
                 "ORDER BY MIN(done_at)", (day,))]
    workouts = [{"activity": a.replace("HKWorkoutActivityType", ""),
                 "start": s[:16], "duration": d, "unit": u}
                for a, s, _e, d, u, _src in mirror.workouts(0, floor=day, ceil=day)]
    training = {"lifting": lifts, "workouts": workouts,
                "rest_day": not lifts and not workouts}

    sm = mirror.symptoms_and_mood(0, floor=day, ceil=day)
    moods = [e for e in sm["entries"] if e["kind"] != "symptom"]
    symptoms = [e for e in sm["entries"] if e["kind"] == "symptom"]
    mood = {"entries": len(moods),
            "latest_feeling": moods[-1]["feeling"] if moods else None,
            "symptoms": [f"{e['name']} ({e['severity']})" for e in symptoms]}
    if symptoms:
        flags.append("Symptoms logged: " + ", ".join(mood["symptoms"][:4]))

    progress = None
    if targets:
        so_far = {"kcal": food["kcal"], "protein_g": food["protein_g"],
                  "carbs_g": food["carbs_g"], "fat_g": food["fat_g"],
                  "water_ml": water_ml, "steps": value.get("step_count"),
                  "exercise_minutes": value.get("apple_exercise_time"),
                  "sleep_hours": sleep["asleep_hours"] if sleep else None}
        progress = {}
        for k, t in targets.items():
            if k in so_far and isinstance(t, (int, float)):
                v = so_far[k]
                progress[k] = {"target": t, "so_far": _r(v),
                               "remaining": _r(max(t - v, 0)) if v is not None else t,
                               "pct": round(v * 100 / t) if v is not None and t else None}
    stale = stale_streams(mirror, today, _shift(today, -59))
    for key, last in stale[:3]:
        flags.append(f"{_plain(key).capitalize()} has not synced since {last}")
    st = mirror.status()
    return {"day": day, "is_today": day == today,
            "as_of": mirror.local_now().strftime("%Y-%m-%d %H:%M")
                     + (" phone time" if mirror.device().get("tz_offset_seconds") is not None else " UTC"),
            "metrics": metrics, "food": food, "water": water, "sleep": sleep,
            "training": training, "mood": mood,
            "targets": ({"mode": targets.get("mode"), "progress": progress}
                        if targets else None),
            "flags": flags,
            "data": {"last_sync": mirror.last_sync(),
                     "stale": [k for k, _ in stale],
                     "scored_against_days": window},
            "how_to_read": HOW_TO_READ}


def call_tool(mirror, name, args, client=None, on_queued=None, max_ids=None, copying=None):
    """`copying`: the line for the AI while the first copy is still arriving."""
    args = metric_arguments(name, args)
    if name in WRITE_TOOL_NAMES or name == "pending_entries":
        return call_write_tool(mirror, name, args, client, on_queued, max_ids)
    if name == "targets":
        return read_targets(mirror)
    if name == "daily_brief":
        return daily_brief(mirror, args)
    if name == "baselines":
        return baselines(mirror, args)
    if name == "what_changed":
        return what_changed(mirror, args)
    if name == "data_quality":
        return data_quality(mirror, args)

    def clamp(key, default, cap):
        try:
            v = int(args.get(key, default))
        except (TypeError, ValueError, OverflowError):
            v = default
        return max(1, min(v, cap))

    def window(default, cap):
        """(days, floor, ceil): from..to when given, else days back."""
        lo, hi = args.get("from"), args.get("to")
        if lo in (None, "") and hi in (None, ""):
            return clamp("days", default, cap), None, None
        hi = parse_day(hi, "to") if hi not in (None, "") else mirror.today()
        lo = parse_day(lo, "from") if lo not in (None, "") else _shift(hi, -default)
        if lo > hi:
            raise ValueError("from must not be after to")
        if (date.fromisoformat(hi) - date.fromisoformat(lo)).days > cap:
            raise ValueError(f"from and to may be at most {cap} days apart. "
                             f"Split into non-overlapping ranges of up to {cap} days each.")
        return cap, lo, hi

    if name == "list_metrics":
        return [{"key": short_key(t), "unit": u or "", "records": n,
                 "first_day": lo, "latest_day": hi}
                for t, u, n, lo, hi in mirror.types()]
    if name == "health_summary":
        days, lo, hi = window(3, 30)
        out = {}
        for key in SUMMARY_KEYS:
            t = mirror.resolve(key)
            if t:
                series = mirror.daily(t, days, floor=lo, ceil=hi)
                if series:
                    out[key] = {d: round(v, 2) for d, v in series}
        nights = mirror.sleep(days, floor=lo, ceil=hi)
        if nights:
            out["sleep_hours"] = {n["night"]: n["asleep_hours"] for n in nights}
        return out
    if name == "sleep_log":
        days, lo, hi = window(7, 90)
        return mirror.sleep(days, floor=lo, ceil=hi)
    if name == "symptoms_and_mood":
        days, lo, hi = window(30, 400)
        return mirror.symptoms_and_mood(days, floor=lo, ceil=hi)
    if name == "medications":
        days, lo, hi = window(30, 400)
        return mirror.medications(days, floor=lo, ceil=hi)
    if name in ("metric_daily", "metric_samples"):
        if args.get("metric") in (None, ""):
            raise ValueError("metric is required: pass a key from list_metrics")
        if name == "metric_daily" and args["metric"] == "sleep_hours":
            # Use the same wake-day rule as health_summary, including naps.
            days, lo, hi = window(30, 400)
            nights = mirror.sleep(days, floor=lo, ceil=hi)
            return {"metric": "sleep_hours", "unit": "h",
                    "days": {n["night"]: n["asleep_hours"] for n in nights}}
        if name == "metric_samples" and args["metric"] == "sleep_hours":
            raise ValueError("Use sleep_log for individual nights or metric_daily with "
                             "sleep_hours for daily totals.")
        t = mirror.resolve(str(args["metric"]))
        if not t and copying:
            raise ValueError(f"nothing is here yet for {str(args['metric'])[:80]}. {copying}")
        if not t:
            raise ValueError(f"unknown metric: {args.get('metric')} "
                             "(see list_metrics)")
        if name == "metric_samples" and is_source_key(t):
            if not mirror.has_source_samples(t):
                # Said as before for every other source.
                later = (" Its single records come once the phone runs Marrow 1.9.1 or "
                         "later and has synced." if t in SOURCE_SAMPLE_KEYS else "")
                raise ValueError(f"{t} comes from {source_brand(t)} as one value a day: "
                                 "read it with metric_daily" + later)
            days, lo, hi = window(7, 400)
            before = args.get("before")
            before = str(before)[:128] if before not in (None, "") else None
            return [{"start": s, "end": e, "value": num,
                     **({"unit": unit} if unit else {}), "source": source_brand(t),
                     **({"kind": kind or "unknown"} if t == "nightscout_bolus" else {})}
                    for s, e, num, unit, kind in mirror.source_samples(
                        t, days, clamp("limit", 200, 1000), floor=lo, ceil=hi, before=before)]
        if name == "metric_daily":
            days, lo, hi = window(30, 400)
            values = {d: round(v, 3)
                      for d, v in mirror.daily(t, days, floor=lo, ceil=hi)
                      if v is not None and math.isfinite(v)}
            split = mirror.insulin_by_kind(days, values, floor=lo, ceil=hi) if t == INSULIN_TYPE else {}
            return {"metric": short_key(t),
                    "days": values,
                    # 1.9.1: basal, bolus and unknown per day, where the
                    # single records are here, one carries a mark and
                    # they add up to the day's value.
                    **({"by_kind": split} if split else {}),
                    **_unit(mirror, t)}
        days, lo, hi = window(7, 400)
        before = args.get("before")
        before = str(before)[:128] if before not in (None, "") else None
        rows = mirror.samples(t, days, clamp("limit", 200, 1000),
                              floor=lo, ceil=hi, before=before, cursors=True, kinds=True)
        unit = _unit(mirror, t)
        # A weight, water or insulin row an AI logged carries its entry id.
        # An insulin record says basal, bolus or unknown (1.9.1).
        return [{"start": s, "end": e,
                 "value": num if num is not None else v, **unit, "source": ai_source_label(src),
                 **({"kind": kind or "unknown"} if t == INSULIN_TYPE else {}),
                 **({"id": entry} if entry else {}),
                 **({"cursor": cursor} if cursor else {})}
                for s, e, v, num, src, entry, cursor, kind in rows]
    if name == "workouts":
        days, lo, hi = window(30, 400)
        return [{"activity": a, "start": s, "end": e, "duration": d,
                 "unit": u, "source": ai_source_label(src)}
                for a, s, e, d, u, src in mirror.workouts(days, floor=lo, ceil=hi)]
    if name == "nutrition_log":
        days, lo, hi = window(7, 90)
        return mirror.nutrition(days, floor=lo, ceil=hi)
    if name == "strength_log":
        days, lo, hi = window(90, 400)
        return mirror.strength(days, floor=lo, ceil=hi)
    raise ValueError(f"unknown tool: {name}")


def pairing_problem(base):
    """Keep in sync with the iOS pairing policy. No secret-bearing error text."""
    malformed = ("Set --url or MARROW_URL to the server base address your phone can reach, "
                 "including https:// or http:// and the port if needed. "
                 "For Docker, use the host address and published port.")
    if not base or any(c.isspace() or ord(c) < 32 or c in "\\?#" for c in base):
        return malformed
    try:
        parts = urlparse(base)
        host = parts.hostname
        if (parts.scheme not in ("http", "https") or not host or parts.username is not None
                or parts.port == 0 or parts.netloc.endswith(":") or "%" in host):
            return malformed
    except ValueError:
        return malformed
    if parts.scheme == "https":
        return None
    try:
        # Numeric spellings must never fall through to the short LAN name rule.
        a, b, _, _ = socket.inet_aton(host)
    except (OSError, UnicodeError):
        if host.endswith(".local") or re.fullmatch(r"[a-z0-9-]+", host):
            return None
    else:
        if (a in (10, 127) or (a == 172 and 16 <= b <= 31)
                or (a, b) in ((192, 168), (169, 254))):
            return None
    return ("Set --url or MARROW_URL to an HTTPS address reachable from your phone. "
            "For Tailscale, use the HTTPS address from Tailscale Serve. "
            "For Docker on a trusted LAN, use the host's private IPv4 address and published port.")


def pair_page(pairing):
    base = pairing["url"].strip().rstrip("/")
    issue = pairing_problem(base)
    if issue:
        return ("<!doctype html><meta charset=utf-8><title>Pair Marrow</title>"
                "<h2>Check the server address</h2><p>" + html.escape(issue) + "</p>").encode()
    info = json.dumps(dict(pairing, url=base))
    shown = html.escape(info)
    try:
        import segno
        import base64
        import io
        buf = io.BytesIO()
        segno.make(info).save(buf, kind="png", scale=8)
        img = base64.b64encode(buf.getvalue()).decode()
        qr = f'<img src="data:image/png;base64,{img}" alt="pairing QR">'
    except ImportError:
        qr = "<p>(install <code>segno</code> for a QR. Manual JSON below)</p>"
    return f"""<!doctype html><meta charset="utf-8">
<title>Pair Marrow</title>
<body style="font-family:-apple-system,sans-serif;max-width:32em;margin:3em auto">
<h2>Pair Marrow with this server</h2>
<p>On your phone: <b>Marrow → Connects → AI (iPhone) or AI &amp; Exports (Android) → Self-hosted → Your own server → Pair a server</b>, then scan:</p>
{qr}
<p style="color:#666">iPhone 1.8 and 1.8.1: Connects → AI &amp; Exports. Before 1.8: Connects → AI → Server MCP.</p>
<p style="color:#666">Pairing alone does not mean writing is on. New connections allow writing by default, subject to the phone's health permissions. A connection you set read-only or switched off stays that way. The switch is <b>Writes to Apple Health</b> (iPhone) or <b>Writes to Health Connect</b> (Android). Earlier versions may say Allow AI write.</p>
<p style="color:#666">Manual fallback, pairing JSON:</p>
<pre style="background:#f4f4f2;padding:1em;overflow:auto">{shown}</pre>
</body>""".encode()


def inflate(raw, limit):
    """A compressed request body inflated, or None when it is not valid or
    is over `limit` inflated (a decompression bomb)."""
    for wbits in (-15, 47):            # raw DEFLATE (iOS), then zlib/gzip
        try:
            d = zlib.decompressobj(wbits)
            out = d.decompress(raw, limit + 1)
            if d.unconsumed_tail or len(out) > limit:
                return None
            if not d.eof:
                continue
            return out
        except zlib.error:
            continue
    return None


def same_secret(supplied, expected):
    """Constant-time comparison that takes any header value. compare_digest
    on two str raises TypeError when one holds a non-ASCII character, which
    dropped the connection with a traceback instead of answering 401."""
    if not expected:
        return False
    return hmac.compare_digest(str(supplied).encode("utf-8", "replace"),
                               str(expected).encode("utf-8", "replace"))


class ReadLog:
    """When an AI last read this server with the MCP token: the name its
    client gave at initialize and a time, nothing else (no questions, no
    answers, no data). The phone asks GET /reads so a connection turns
    green only once its AI has really been here (Marrow 1.7.8: copying a
    config turned it green with nothing set up).

    Self-hosted only. Marrow Connect imports this module for Mirror and
    the tools, never this class or make_handler, so the cloud keeps no
    such log. Kept in its own small file next to the mirror, written at
    most once a minute per client."""

    MAX_CLIENTS = 50
    NAME_MAX = 80

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.lock = threading.Lock()
        self.clients = {}       # client name -> unix time of last read
        self.last = None        # unix time of the last tool call or read
        self.written = {}
        if self.path and self.path.exists():
            try:
                raw = json.loads(self.path.read_text())
                for k, v in (raw.get("clients") or {}).items():
                    if isinstance(k, str) and isinstance(v, (int, float)):
                        self.clients[k[:self.NAME_MAX]] = float(v)
                if isinstance(raw.get("last"), (int, float)):
                    self.last = float(raw["last"])
            except Exception:
                self.clients, self.last = {}, None

    @classmethod
    def client_name(cls, params):
        info = params.get("clientInfo") if isinstance(params, dict) else None
        name = info.get("name") if isinstance(info, dict) else None
        if not isinstance(name, str):
            return ""
        name = "".join(c for c in name if c.isprintable()).strip()
        return name[:cls.NAME_MAX]

    def note(self, client=None, now=None):
        now = time.time() if now is None else now
        with self.lock:
            self.last = now
            client = (client or "")[:self.NAME_MAX]
            key = client
            if client:
                self.clients[client] = now
                if len(self.clients) > self.MAX_CLIENTS:
                    oldest = min(self.clients, key=self.clients.get)
                    del self.clients[oldest]
                    # Or `written` grows by one entry for every name an
                    # agent ever gave, for as long as the server runs.
                    self.written.pop(oldest, None)
            due = now - self.written.get(key, 0) >= 60 or (client and key not in self.written)
            if due:
                self.written[key] = now
                self._save()

    def _save(self):
        if not self.path:
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"clients": self.clients, "last": self.last}))
            os.replace(tmp, self.path)
        except OSError:
            pass

    def snapshot(self):
        def iso(t):
            return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.lock:
            return {"clients": {k: iso(v) for k, v in sorted(self.clients.items())},
                    "last": iso(self.last) if self.last else None}


def make_handler(mirror, app_token, mcp_token, pairing, reads=None, counts=None):
    # One sqlite connection serves every thread: a push and a tool call must
    # not interleave their statements.
    lock = threading.RLock()
    counts = counts if counts is not None else McpCounts()
    # Older callers and tests pass no log: reads are then kept in memory.
    reads = reads if reads is not None else ReadLog()

    class Handler(BaseHTTPRequestHandler):
        server_version = f"Marrow/{__version__}"
        protocol_version = "HTTP/1.1"
        timeout = 30          # a peer that stops sending frees the thread

        def handle_one_request(self):
            """One request. A caller that resets the connection has left:
            nothing to tell anyone, and no traceback on the console."""
            try:
                super().handle_one_request()
            except (ConnectionResetError, BrokenPipeError):
                self.close_connection = True

        def log_message(self, *a):
            pass

        def _json(self, code, obj=None):
            body = json.dumps(obj).encode() if obj is not None else b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _app_authed(self):
            # ?token= exists for the pairing page, which is opened from a
            # link. Only reads accept it. Writes must carry the header.
            supplied = self.headers.get("X-HealthBridge-Token") or ""
            if not supplied and self.command == "GET":
                q = parse_qs(urlparse(self.path).query)
                supplied = (q.get("token") or [""])[0]
            return same_secret(supplied, app_token)

        def _mcp_authed(self):
            # The scheme is case-insensitive (RFC 9110), the token is not.
            scheme, _, supplied = (self.headers.get("Authorization") or "").strip().partition(" ")
            return scheme.lower() == "bearer" and same_secret(supplied.strip(), mcp_token)

        def _no_stream(self):
            # MCP clients GET /mcp after initialize to ask for a server
            # stream, and DELETE it to end a session. This server has
            # neither, and the spec's answer to both is 405. (A 401 here
            # made some clients think the token was wrong.)
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self):
            if urlparse(self.path).path.rstrip("/") == "/mcp":
                return self._no_stream()
            return self._json(404, {"error": "not found"})

        def do_GET(self):
            path = urlparse(self.path).path.rstrip("/")
            if path in ("", "/health"):
                return self._json(200, {"server": "marrow", "ok": True})
            if path == "/mcp":
                return self._no_stream()
            if not self._app_authed():
                return self._json(401, {"error": "bad or missing token"})
            if path == "/pair":
                body = pair_page(pairing)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                # The page and its address carry the phone's token: kept
                # out of caches and never sent on as a referrer.
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; img-src data:; "
                                 "style-src 'unsafe-inline'; frame-ancestors 'none'")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/status":
                with lock:
                    return self._json(200, mirror.status())
            if path == "/inbox":
                with lock:
                    return self._json(200, mirror.inbox_items())
            if path == "/reads":
                return self._json(200, reads.snapshot())
            if path == "/mcp-counts":
                return self._json(200, counts.snapshot())
            return self._json(404, {"error": "not found"})

        def _decoded(self, raw):
            """The body as sent, inflated when it came compressed. None
            when it could not be read, and the refusal is already sent.
            Only called once the caller has shown its token: nobody
            without one gets this server to inflate anything.

            The app compresses large bodies for a server that lists
            "deflate" in its /ping reply. iOS sends raw DEFLATE, zlib and
            gzip wrappers are read too. Inflated size has the same limit
            as a plain body."""
            enc = (self.headers.get("Content-Encoding") or "").lower().strip()
            if enc in ("deflate", "gzip", "zlib"):
                out = inflate(raw, MAX_BODY)
                if out is None:
                    self._json(400, {"error": "body did not inflate"})
                return out
            if enc and enc != "identity":
                self._json(415, {"error": "unsupported Content-Encoding"})
                return None
            return raw

        def do_POST(self):
            path = urlparse(self.path).path.rstrip("/")
            # Only a plain Content-Length body is read. A chunked request
            # or a malformed length is refused before anything is read.
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                return self._json(400, {"error": "chunked bodies are not accepted"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self.close_connection = True
                return self._json(400, {"error": "bad length"})
            if length <= 0 or length > MAX_BODY:
                # Unread, so the connection ends here: what follows the
                # headers must not be read as the next request.
                self.close_connection = True
                return self._json(411 if length <= 0 else 413,
                                  {"error": "bad length"})
            # The token first, the body after: a caller without one never
            # gets this server to take in up to MAX_BODY. Its body stays
            # unread, so the connection closes with the answer.
            authed = (self._mcp_authed() if path == "/mcp"
                      else self._app_authed())
            if not authed:
                if path == "/mcp":
                    counts.note("", "", "unauthorized")
                self.close_connection = True
                return self._json(401, {"error": "bad bearer token"
                                        if path == "/mcp"
                                        else "bad or missing token"})
            raw = self.rfile.read(length)

            if path == "/mcp":
                raw = self._decoded(raw)
                if raw is None:
                    return
                return self.mcp(raw)

            raw = self._decoded(raw)
            if raw is None:
                return
            if path == "/ping":
                # "accepts": the body encodings /ingest reads. The app
                # only compresses for a server that says so here.
                return self._json(200, {"status": "ok", "server": "marrow",
                                        "version": __version__,
                                        "accepts": ["deflate", "gzip"]})
            if path == "/ingest":
                try:
                    payload = json.loads(raw)
                    assert isinstance(payload, dict)
                except Exception:
                    return self._json(400, {"error": "body must be JSON object"})
                try:
                    with lock:
                        return self._json(200, mirror.ingest(payload))
                except ValueError as exc:
                    # Malformed shape = client bug: 4xx so a broken payload
                    # can't wedge the app's outbox in an infinite retry.
                    return self._json(400, {"error": str(exc)})
            if path in ("/device", "/inbox/ack"):
                try:
                    body = json.loads(raw)
                    assert isinstance(body, dict)
                except Exception:
                    return self._json(400, {"error": "body must be JSON object"})
                if path == "/device":
                    with lock:
                        d = mirror.set_device(body)
                    # No push from a self-hosted server: the phone fetches
                    # the inbox whenever it wakes or opens.
                    return self._json(200, {"ok": True,
                                            "write_enabled": d["write_enabled"],
                                            "push": "unsupported",
                                            "takes": list(SERVER_TAKES)})
                with lock:
                    return self._json(200, mirror.inbox_ack(body.get("results")))
            return self._json(404, {"error": "not found"})

        def mcp(self, raw):
            try:
                msg = json.loads(raw)
            except Exception:
                counts.note("", "", "bad_request")
                return self._json(400, {"error": "not JSON"})
            if not isinstance(msg, dict):
                # A batch (an array) or a bare value. Batches left the
                # protocol in 2025-06-18.
                counts.note("", "", "bad_request")
                return self._json(400, {
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32600,
                              "message": "send one JSON-RPC message per request"}})
            method = msg.get("method", "")
            if not isinstance(method, str):
                method = ""
            if "id" not in msg:
                return self._json(202)
            if "method" not in msg and ("result" in msg or "error" in msg):
                # A client's reply (to a ping, say), not a request: it is
                # taken in and gets no JSON-RPC answer of its own.
                return self._json(202)
            rid = msg["id"]
            if not method:
                counts.note("", "", "bad_request")
                return self._json(200, {"jsonrpc": "2.0", "id": rid,
                                        "error": {"code": -32600,
                                                  "message": "method must be a string"}})
            params = msg.get("params") or {}
            tool = ""
            outcome = "ok"
            try:
                if method == "initialize":
                    counts.hello(params)
                    with lock:
                        hint = "" if mirror.device().get("write_enabled") else READ_ONLY_HINT
                    reads.note(ReadLog.client_name(params))
                    result = {"protocolVersion": negotiate_protocol(params),
                              "capabilities": CAPABILITIES,
                              "serverInfo": {"name": "marrow-selfhost",
                                             "title": "Marrow Health (self-hosted)",
                                             "version": __version__,
                                             "icons": SERVER_ICONS,
                                             "websiteUrl": SERVER_WEBSITE},
                              "instructions": hint + INSTRUCTIONS}
                elif method == "ping":
                    result = {}
                elif method == "tools/list":
                    # The write tools exist once the phone has registered
                    # for write-back (Allow AI write on this server's row,
                    # Marrow 1.7.1 or later), so a self-hosted server lists
                    # what actually works.
                    with lock:
                        writes = bool(mirror.device().get("write_enabled"))
                        result = {"tools": listed_tools(mirror, writes)}
                elif method == "tools/call":
                    if not isinstance(params, dict):
                        raise ValueError("params must be an object")
                    name = params.get("name")
                    tool = name if isinstance(name, str) else ""
                    tool_args = params.get("arguments")
                    if tool_args is None:
                        tool_args = {}
                    if not isinstance(tool_args, dict):
                        raise ValueError("arguments must be an object")
                    reads.note()
                    with lock:
                        copying = mirror.copy_note()
                        payload = call_tool(mirror, str(name or ""),
                                            tool_args, client="Your AI", copying=copying)
                    result = tool_result(payload)
                    if copying:
                        # Beside the data, never into it, like Garmin's words.
                        result["content"].append({"type": "text", "text": copying})
                    if isinstance(payload, (list, dict)) and not payload:
                        outcome = "empty"
                else:
                    with lock:
                        result = mcp_extra(mirror, method, params)
                    if result is None:
                        counts.note(method, "", "rpc_error")
                        return self._json(200, {"jsonrpc": "2.0", "id": rid,
                                                "error": {"code": -32601,
                                                          "message": f"no {method[:80]}"}})
            except RpcError as e:
                if method == "tools/call" and counts.window:
                    counts.window.note("rpc_error")
                counts.note(method, tool, "rpc_error")
                return self._json(200, {"jsonrpc": "2.0", "id": rid,
                                        "error": {"code": e.code, "message": e.message}})
            except Exception as e:
                refused = type(e) is ValueError
                outcome = counts.refusal(tool) if refused else "server_error"
                if method == "tools/call" and counts.window:
                    counts.window.note(refusal_reason(e))
                if method != "tools/call":
                    # isError belongs to a tool result. Any other method
                    # that fails answers with a JSON-RPC error, or the
                    # client cannot read the reply as what it asked for.
                    counts.note(method, "", "server_error")
                    return self._json(200, {
                        "jsonrpc": "2.0", "id": rid,
                        "error": {"code": -32603,
                                  "message": "the server could not complete that request"}})
                # A tool's own ValueError is written for the AI. Anything
                # else stays generic (no paths or internals on the wire).
                text = (f"Error: {e}" if refused
                        else "Error: the server could not complete that call")
                result = {"content": [{"type": "text", "text": text}],
                          "isError": True}
            if method == "tools/call" and counts.window and outcome in ("ok", "empty"):
                counts.window.note("ok")
            counts.note(method, tool, outcome)
            return self._json(200, {"jsonrpc": "2.0", "id": rid,
                                    "result": result})

    return Handler


def private_data_dir(path):
    """The data folder, made and kept owner-only. It holds the mirror (a
    copy of someone's health record), the raw pushes and both tokens, so
    nothing in it is for other accounts on the machine. Files made from
    here on are owner-only too (umask), and the ones an older version
    left readable by others are tightened."""
    os.umask(0o077)
    data = Path(path).resolve()
    data.mkdir(parents=True, exist_ok=True)
    for p in [data, *data.glob("mirror.sqlite*"), data / "staging",
              *data.glob("staging/*.jsonl"), data / ".mcp-reads.json"]:
        try:
            if p.exists() and p.stat().st_mode & 0o077:
                p.chmod(0o700 if p.is_dir() else 0o600)
        except OSError:
            pass
    return data


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    # --bind is the same option under the name the app repo's copy used
    # first. Both stay, so no command line written for either breaks.
    ap.add_argument("--host", "--bind", dest="host",
                    default=os.environ.get("MARROW_HOST") or "0.0.0.0",
                    help="address to listen on (default the MARROW_HOST "
                         "environment variable, else 0.0.0.0, every "
                         "interface, so the phone can reach it). Use "
                         "127.0.0.1 behind tailscale serve or a reverse "
                         "proxy on the same machine. --bind is the same "
                         "option")
    ap.add_argument("--port", type=int, default=8800)
    ap.add_argument("--data", default="./data",
                    help="data directory (mirror + tokens)")
    ap.add_argument("--url", default=os.environ.get("MARROW_URL") or None,
                    help="advertised base URL for pairing (default the "
                         "MARROW_URL environment variable, else "
                         "http://<lan-ip>:<port>). In Docker set it: the "
                         "container only sees its own inner address")
    return ap.parse_args(argv)


def main():
    args = parse_args()
    data = private_data_dir(args.data)
    app_token = load_token(data / ".app-token")
    mcp_token = load_token(data / ".mcp-token")
    mirror = Mirror(data)
    base = (args.url or f"http://{lan_ip()}:{args.port}").strip().rstrip("/")
    pairing = {"url": base, "token": app_token, "name": "Self-hosted server"}

    # Flushed: under Docker, systemd or nohup stdout is not a terminal,
    # and a buffered pairing link never reached the log.
    print(f"Marrow self-hosted server on {args.host}:{args.port}", flush=True)
    issue = pairing_problem(base)
    if issue:
        # Keep serving paired devices while the operator corrects the advertised address.
        print("  Pairing unavailable. " + issue, flush=True)
    else:
        if urlparse(base).hostname in ("127.0.0.1", "localhost", "::1"):
            print("  Loopback points to the phone itself. Set --url or MARROW_URL for another device.", flush=True)
        print(f"  pair:   {base}/pair?token={app_token}", flush=True)
        print(f"  agents: {base}/mcp   (Authorization: Bearer {mcp_token})", flush=True)
    ThreadingHTTPServer((args.host, args.port),
                        make_handler(mirror, app_token, mcp_token, pairing,
                                     ReadLog(data / ".mcp-reads.json"))).serve_forever()


if __name__ == "__main__":
    main()
