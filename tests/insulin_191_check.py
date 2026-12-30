#!/usr/bin/env python3
"""Insulin and a direct source's single records (app 1.9.1), with made-up data.

Four things a person who logs through an AI asked for, on a mirror
(self-host and Cloud MCP):

  - log_insulin: a dose is recorded only with the exact units and the kind
    (basal or bolus) the person gave, inside limits, never twice, and only
    for a phone that says it takes insulin entries,
  - an insulin record reads with its kind: basal, bolus or unknown,
  - Nightscout's glucose readings, insulin and carbs read one by one,
  - an older phone and an older server keep working with the newer other
    side: nothing is logged twice and nothing is dropped without a word.

    python3 tests/insulin_191_check.py
"""
import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for where in (ROOT / "server" / "selfhost", ROOT):
    if (where / "marrow_server.py").exists():
        sys.path.insert(0, str(where))
        break
import marrow_server as ms  # noqa: E402

try:
    sys.path.insert(0, str(ROOT / "server" / "connect"))
    import marrow_connect as mc  # noqa: E402
except ImportError:
    mc = None                    # the open-source package: no Connect

HOSTED = hasattr(ms.Mirror, "trim_targets")
INSULIN = "HKQuantityTypeIdentifierInsulinDelivery"
fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  {detail}" if not ok and detail != "" else ""))
    if not ok:
        fails.append(name)


def refused(name, call, *words):
    try:
        out = call()
    except ValueError as e:
        text = str(e)
        check(name, all(w.lower() in text.lower() for w in words), text)
        return text
    check(name, False, f"not refused: {out}")
    return ""


# A phone on 1.9: every kind it knew, insulin not among them.
OLD_PHONE = {"write_enabled": True, "app_version": "1.9", "tz_offset_seconds": 3600,
             "kinds": ["meal", "water", "weight", "undo", "edit", "delete", "workout", "strength",
                       "sleep", "symptom", "targets", "bodyfat", "setkind", "sampleids", "mood"]}
# 1.9.1 with Insulin entries turned on.
NEW_PHONE = {**OLD_PHONE, "app_version": "1.9.1", "kinds": OLD_PHONE["kinds"] + ["insulin"]}


def names(tools):
    return [t["name"] for t in tools]


def queued(m):
    return [i for i in m.inbox_items()["items"] if i["kind"] == "insulin"]


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def insulin_push(m, rows, deleted=(), seq=1):
    """Apple Health insulin samples as the phone sends them: units as the
    value, basal or bolus in `stage` when Apple Health marks it."""
    return m.ingest({"schema": 1, "seq": seq, "stream": "insulin_delivery", "hk_type": INSULIN,
                     "native_scale": 1, "tz_offset_seconds": 3600,
                     "added": [{"uuid": u, "type": "insulin_delivery", "start": iso(at), "end": iso(at),
                                "value": v, "unit": "IU", "source": src, "device": "",
                                **({"stage": stage} if stage else {}),
                                **({"entry": entry} if entry else {})}
                               for u, at, v, stage, src, entry in rows],
                     "deleted": list(deleted)})


def source_push(m, key, rows, deleted=(), unit="mg/dL"):
    """A direct source's single records: the source's own key as the
    stream and no Apple type."""
    return m.ingest({"schema": 1, "seq": 1, "stream": key, "hk_type": "", "native_scale": 1,
                     "tz_offset_seconds": 3600,
                     "added": [{"uuid": u, "type": key, "start": iso(at), "end": iso(at), "value": v,
                                "unit": unit, "source": "Nightscout", "device": "",
                                **({"stage": stage} if stage else {})}
                               for u, at, v, stage in rows],
                     "deleted": list(deleted)})


def writes(tmp):
    m = ms.Mirror(tmp / "writes")
    call = lambda name, **args: ms.call_tool(m, name, args, client="Claude")  # noqa: E731

    # ---- who is offered the tool ----
    check("the tool exists, with units and kind required",
          next(t for t in ms.TOOLS if t["name"] == "log_insulin")["inputSchema"]["required"]
          == ["units", "kind"])
    text = next(t for t in ms.TOOLS if t["name"] == "log_insulin")["description"].lower()
    check("its text forbids estimating, working a dose out and advice, and says to ask",
          all(w in text for w in ("never estimate", "carbs", "never suggest", "ask", "advice",
                                  "exact number")), text)
    check("not listed before any phone registers", "log_insulin" not in names(ms.listed_tools(m)))
    m.set_device({**OLD_PHONE, "write_enabled": False})
    refused("writes off: refused like every write", lambda: call("log_insulin", units=6, kind="bolus"),
            "turned off")
    m.set_device(OLD_PHONE)
    check("a 1.9 phone: not listed, the other writes are",
          "log_insulin" not in names(ms.listed_tools(m)) and "log_water" in names(ms.listed_tools(m)))
    refused("a 1.9 phone: called anyway, refused with where to turn it on",
            lambda: call("log_insulin", units=6, kind="bolus"), "Insulin entries", "Nothing was logged")
    check("a 1.9 phone: nothing was queued", queued(m) == [])
    m.set_device(NEW_PHONE)
    check("1.9.1 with insulin on: listed", "log_insulin" in names(ms.listed_tools(m))
          and "log_insulin" not in names(ms.listed_tools(m, writes=False)))
    listed = next(t for t in ms.listed_tools(m) if t["name"] == "log_insulin")
    check("it is a write that adds: not read only, not destructive, not idempotent",
          listed["annotations"]["readOnlyHint"] is False
          and listed["annotations"]["destructiveHint"] is False
          and listed["annotations"]["idempotentHint"] is False)

    # ---- the guardrails ----
    now = m.local_now()
    today = now.strftime("%Y-%m-%d")
    hhmm = lambda d: d.strftime("%H:%M")  # noqa: E731
    refused("no units: asked for, never made up", lambda: call("log_insulin", kind="bolus"),
            "units is required", "Never estimate")
    refused("no kind: asked for, never guessed", lambda: call("log_insulin", units=6),
            "kind is required", "basal or bolus")
    refused("a kind that is neither", lambda: call("log_insulin", units=6, kind="rapid"),
            "basal or bolus")
    refused("units as text", lambda: call("log_insulin", units="6", kind="bolus"), "must be a number")
    refused("units as true", lambda: call("log_insulin", units=True, kind="bolus"), "must be a number")
    refused("zero units", lambda: call("log_insulin", units=0, kind="bolus"), "more than 0")
    refused("negative units", lambda: call("log_insulin", units=-4, kind="bolus"), "more than 0")
    refused("not a number at all", lambda: call("log_insulin", units=float("nan"), kind="bolus"),
            "more than 0")
    refused("more than the limit", lambda: call("log_insulin", units=100.5, kind="basal"),
            "more than 100")
    refused("600 for 60", lambda: call("log_insulin", units=600, kind="bolus"), "more than 100")
    refused("three decimals: refused, not rounded", lambda: call("log_insulin", units=1.234, kind="bolus"),
            "two decimals")
    refused("a billionth of a unit is not more than 0 (it would round to 0)",
            lambda: call("log_insulin", units=1e-9, kind="bolus"), "two decimals")
    refused("99.999999999 is not 100", lambda: call("log_insulin", units=99.999999999, kind="bolus"),
            "two decimals")
    refused("0.004 is not a dose", lambda: call("log_insulin", units=0.004, kind="bolus"), "two decimals")
    refused("a time given as a number", lambda: call("log_insulin", units=6, kind="bolus", time=1230),
            "HH:MM")
    refused("a time later today", lambda: call("log_insulin", units=6, kind="bolus",
                                               time=hhmm(now + timedelta(minutes=30)))
            if (now + timedelta(minutes=30)).date() == now.date()
            else call("log_insulin", units=6, kind="bolus", day=ms._shift(today, 1)), "future")
    refused("tomorrow", lambda: call("log_insulin", units=6, kind="bolus", day=ms._shift(today, 1),
                                     time="08:00"), "future")
    refused("too long ago", lambda: call("log_insulin", units=6, kind="bolus",
                                         day=ms._shift(today, -(ms.WB_DAYS_BACK + 1)), time="08:00"),
            "days back")
    refused("an earlier day without its time", lambda: call("log_insulin", units=6, kind="bolus",
                                                            day=ms._shift(today, -1)),
            "time is required", "do not make one up")
    check("none of the refused calls left anything in the queue", queued(m) == [])

    # ---- a dose ----
    at = now - timedelta(minutes=40)
    if at.date() != now.date():       # just after midnight on the phone
        at = now
    out = call("log_insulin", units=6.5, kind="bolus", time=hhmm(at))
    check("a dose is queued with its units, kind, day and minute",
          out["status"] == "queued" and out["units"] == 6.5 and out["kind"] == "bolus"
          and out["day"] == today and out["time"] == hhmm(at), str(out))
    check("it names the entry it will be, and how to take it back",
          out.get("entry_ids") == [out["id"] + "-0"] and "undo" in out, str(out))
    item = queued(m)[0]
    check("the phone gets exactly that, nothing rounded, and reads a given time on its own clock",
          item["payload"] == {"day": today, "time": hhmm(at), "units": 6.5, "reason": "bolus"}
          and item["client"] == "Claude", str(item))
    check("a whole number and two decimals both pass",
          call("log_insulin", units=12, kind="basal", time=hhmm(at))["status"] == "queued"
          and call("log_insulin", units=0.05, kind="bolus", time=hhmm(at))["status"] == "queued")

    # ---- never twice ----
    said = refused("the same call again: refused, with the entry it is",
                   lambda: call("log_insulin", units=6.5, kind="bolus", time=hhmm(at)),
                   "already here", "Nothing was added", out["id"])
    check("and it says what is there", "6.5 units, bolus" in said, said)
    refused("the same minute with confirm_repeat: still refused",
            lambda: call("log_insulin", units=6.5, kind="bolus", time=hhmm(at), confirm_repeat=True),
            "already here")
    check("three doses queued so far, not four", len(queued(m)) == 3, str(len(queued(m))))
    near = at - timedelta(minutes=3)
    if near.date() == at.date():
        refused("the same dose three minutes apart: waits for the person's word",
                lambda: call("log_insulin", units=6.5, kind="bolus", time=hhmm(near)),
                "confirm", "Nothing was added")
        again = call("log_insulin", units=6.5, kind="bolus", time=hhmm(near), confirm_repeat=True)
        check("with their word it is a second dose", again["status"] == "queued"
              and again["id"] != out["id"], str(again))
    check("other units in the same minute are another dose",
          call("log_insulin", units=7, kind="bolus", time=hhmm(at))["status"] == "queued")
    check("the same units as the other kind are another dose",
          call("log_insulin", units=6.5, kind="basal", time=hhmm(at))["status"] == "queued")
    # A used key with another dose: said out loud, never a silent "duplicate".
    call("log_insulin", units=2.5, kind="bolus", time=hhmm(at), idempotency_key="dose-0")
    refused("a used idempotency key with another dose is refused, not answered as a duplicate",
            lambda: call("log_insulin", units=9, kind="basal", time=hhmm(at), idempotency_key="dose-0"),
            "idempotency_key", "nothing was logged")
    keyed = call("log_insulin", units=3, kind="bolus", time=hhmm(at), idempotency_key="dose-1")
    again = call("log_insulin", units=3, kind="bolus", time=hhmm(at), idempotency_key="dose-1")
    check("a call repeated under its idempotency key answers with the first entry",
          keyed["status"] == "queued" and again["status"] == "duplicate" and again["id"] == keyed["id"],
          str(again))
    refused("the same dose under another key is still refused",
            lambda: call("log_insulin", units=3, kind="bolus", time=hhmm(at), idempotency_key="dose-2"),
            "already here")
    n = len(queued(m))

    # ---- taken back before the phone had it ----
    undone = call("undo_entry", id=keyed["id"])
    check("undo before the phone fetched: cancelled", undone["status"] == "cancelled", str(undone))
    relog = call("log_insulin", units=3, kind="bolus", time=hhmm(at))
    check("a cancelled dose can be logged again", relog["status"] == "queued" and len(queued(m)) == n)

    # ---- the phone applies it ----
    entry = out["id"] + "-0"
    m.inbox_ack([{"id": out["id"], "ok": True, "entry_ids": [entry]}])
    seen = next(e for e in call("pending_entries") if e["id"] == out["id"])
    check("pending_entries shows the dose and that it is applied",
          seen["state"] == "applied" and seen["units"] == 6.5 and seen["insulin_kind"] == "bolus"
          and seen["time"] == hhmm(at) and seen["entry_ids"] == [entry], str(seen))
    refused("applied: the same dose is still refused",
            lambda: call("log_insulin", units=6.5, kind="bolus", time=hhmm(at)), "already here")
    # Its Apple Health sample arrives, with the entry id and the mark.
    when = datetime.strptime(f"{today} {hhmm(at)}", "%Y-%m-%d %H:%M").replace(
        tzinfo=timezone(timedelta(seconds=3600)))
    insulin_push(m, [("U-1", when, 6.5, "bolus", "Marrow", entry)])
    rows = call("metric_samples", metric="insulin_delivery", days=2)
    check("metric_samples: the dose with its id, units and kind",
          len(rows) == 1 and rows[0]["id"] == entry and rows[0]["value"] == 6.5
          and rows[0]["kind"] == "bolus" and rows[0]["source"] == "Marrow", str(rows))

    # ---- corrected, removed, restored ----
    refused("edit: food words on an insulin entry", lambda: call("edit_entry", entry_id=entry, grams=10),
            "That entry is insulin")
    refused("edit: nothing to change", lambda: call("edit_entry", entry_id=entry), "That entry is insulin")
    refused("edit: the limits hold", lambda: call("edit_entry", entry_id=entry, units=250), "more than 100")
    refused("edit: no rounding", lambda: call("edit_entry", entry_id=entry, units=6.555), "two decimals")
    refused("edit: a kind that is neither", lambda: call("edit_entry", entry_id=entry, kind="fast"),
            "basal or bolus")
    edit = call("edit_entry", entry_id=entry, units=7.5)
    sent = next(i for i in m.inbox_items()["items"] if i["id"] == edit["id"])
    check("edit: the corrected units go to the phone", edit["status"] == "queued"
          and sent["kind"] == "edit" and sent["payload"]["set"] == {"units": 7.5}
          and sent["payload"]["entry_id"] == entry, str(sent))
    edit = call("edit_entry", entry_id=entry, kind="basal")
    sent = next(i for i in m.inbox_items()["items"] if i["id"] == edit["id"])
    check("edit: the corrected kind goes to the phone", sent["payload"]["set"] == {"reason": "basal"},
          str(sent))
    gone = call("delete_entry", entry_id=entry)
    sent = next(i for i in m.inbox_items()["items"] if i["id"] == gone["id"])
    check("delete: by its id", gone["status"] == "queued" and sent["kind"] == "delete"
          and sent["payload"]["entry_id"] == entry, str(gone))
    m.inbox_ack([{"id": gone["id"], "ok": True, "entry_ids": []}])
    # (The second dose three minutes away is still there, so this one
    # comes with the person's word.)
    check("a dose removed through the AI can be logged again",
          call("log_insulin", units=6.5, kind="bolus", time=hhmm(at), confirm_repeat=True)["status"] == "queued")
    took = call("undo_entry", id=out["id"])
    check("undo of an applied dose is queued for the phone, with its entry",
          took["status"] == "queued" and took["removes"] == out["id"], str(took))
    sent = next(i for i in m.inbox_items()["items"] if i["id"] == took["id"])
    check("the undo names the sample's entry", sent["payload"] == {"target": out["id"], "entry_ids": [entry]},
          str(sent))

    # ---- taking a removal back writes the dose again (review, finding 1) ----
    undo_checks(tmp)
    now_checks(tmp)

    # ---- the words around it ----
    check("log_from_text never estimates insulin",
          "Never for insulin" in ms.PROMPT_TEXT["log_from_text"])
    check("the instructions say how insulin is logged and that nothing is advised",
          "log_insulin" in ms.INSTRUCTIONS and "never advice" in ms.INSTRUCTIONS)
    check("the server says what it takes", set(ms.SERVER_TAKES) == {"insulin_kind", "source_samples"})


def applied(m, out, uuid, when, units, kind):
    """The phone applied a dose: its acknowledgement and its Apple Health sample."""
    entry = out["id"] + "-0"
    m.inbox_ack([{"id": out["id"], "ok": True, "entry_ids": [entry]}])
    insulin_push(m, [(uuid, when, units, kind, "Marrow", entry)])
    return entry


def undo_checks(tmp):
    """Scenario A: log, delete, log again, undo the delete: the server must
    not send the phone an undo that puts the same dose there twice.
    Scenario B: log, delete, the person turns insulin off, undo the
    delete: no insulin is written with the switch off."""
    m = ms.Mirror(tmp / "undo")
    m.set_device(NEW_PHONE)
    call = lambda name, **args: ms.call_tool(m, name, args, client="Claude")  # noqa: E731
    now = m.local_now().replace(second=0, microsecond=0)
    at = now - timedelta(minutes=50) if (now - timedelta(minutes=50)).date() == now.date() else now
    when = at.replace(tzinfo=timezone(timedelta(seconds=3600)))
    clock = at.strftime("%H:%M")

    a = call("log_insulin", units=6, kind="bolus", time=clock)
    entry_a = applied(m, a, "UA", when, 6, "bolus")
    gone = call("delete_entry", entry_id=entry_a)
    m.inbox_ack([{"id": gone["id"], "ok": True, "entry_ids": []}])
    insulin_push(m, [], deleted=["UA"])
    b = call("log_insulin", units=6, kind="bolus", time=clock)
    check("A: after the removal the same dose can be logged again", b["status"] == "queued", str(b))
    applied(m, b, "UB", when, 6, "bolus")
    before = len(m.inbox_items()["items"])
    said = refused("A: taking the removal back now is refused: the dose would be there twice",
                   lambda: call("undo_entry", id=gone["id"]), "twice", "Nothing was changed")
    check("A: and nothing was queued for the phone", len(m.inbox_items()["items"]) == before, said)
    batch = call("undo_entry", ids=[gone["id"]])
    check("A: the list form refuses it too, by name",
          batch["results"][0]["status"] == "not_allowed" and "twice" in batch["results"][0]["error"], str(batch))
    # Once the second one is removed, the first can come back.
    gone_b = call("delete_entry", entry_id=b["id"] + "-0")
    m.inbox_ack([{"id": gone_b["id"], "ok": True, "entry_ids": []}])
    back = call("undo_entry", id=gone["id"])
    check("A: with the other entry removed, the removal can be taken back", back["status"] == "queued", str(back))

    m2 = ms.Mirror(tmp / "undo-off")
    m2.set_device(NEW_PHONE)
    call2 = lambda name, **args: ms.call_tool(m2, name, args, client="Claude")  # noqa: E731
    c = call2("log_insulin", units=4, kind="basal", time=clock)
    entry_c = applied(m2, c, "UC", when, 4, "basal")
    fixed = call2("edit_entry", entry_id=entry_c, units=5)
    m2.inbox_ack([{"id": fixed["id"], "ok": True, "entry_ids": [entry_c]}])
    gone = call2("delete_entry", entry_id=entry_c)
    m2.inbox_ack([{"id": gone["id"], "ok": True, "entry_ids": []}])
    m2.set_device(OLD_PHONE)                  # the person turned Insulin entries off
    before = len(m2.inbox_items()["items"])
    refused("B: with insulin off, taking a removal back is refused",
            lambda: call2("undo_entry", id=gone["id"]), "Insulin entries", "Nothing was changed")
    refused("B: with insulin off, taking a correction back is refused",
            lambda: call2("undo_entry", id=fixed["id"]), "Insulin entries")
    refused("B: with insulin off, a correction is refused",
            lambda: call2("edit_entry", entry_id=entry_c, units=6), "Insulin entries")
    check("B: nothing was queued with the switch off", len(m2.inbox_items()["items"]) == before)
    water = call2("log_water", ml=250)
    m2.inbox_ack([{"id": water["id"], "ok": True, "entry_ids": [water["id"] + "-0"]}])
    gone_w = call2("delete_entry", entry_id=water["id"] + "-0")
    m2.inbox_ack([{"id": gone_w["id"], "ok": True, "entry_ids": []}])
    check("B: a water removal is taken back as always", call2("undo_entry", id=gone_w["id"])["status"] == "queued")

    # Scenario C (decided 2026-12-29): with Insulin entries off an AI does
    # not touch an insulin entry at all. Two doses stand, a third waits.
    m3 = ms.Mirror(tmp / "touch-off")
    m3.set_device(NEW_PHONE)
    call3 = lambda name, **args: ms.call_tool(m3, name, args, client="Claude")  # noqa: E731
    d1 = call3("log_insulin", units=4, kind="basal", time=clock)
    e1 = applied(m3, d1, "T1", when, 4, "basal")
    d2 = call3("log_insulin", units=7, kind="bolus", time=clock)
    e2 = applied(m3, d2, "T2", when, 7, "bolus")
    d3 = call3("log_insulin", units=2, kind="bolus", time=clock)          # not applied yet
    glass = call3("log_water", ml=300)
    m3.inbox_ack([{"id": glass["id"], "ok": True, "entry_ids": [glass["id"] + "-0"]}])
    m3.set_device(OLD_PHONE)                  # the person turned Insulin entries off
    before = len(m3.inbox_items()["items"])
    said = refused("C: switch off, taking a logged dose back is refused",
                   lambda: call3("undo_entry", id=d1["id"]), "Insulin entries are turned off", "Nothing was changed")
    check("C: the refusal names the switch and where the person can remove an entry",
          "What your AI can read" in said and "Insulin page" in said, said)
    refused("C: switch off, removing a dose is refused",
            lambda: call3("delete_entry", entry_id=e2), "Insulin entries are turned off", "Nothing was changed")
    refused("C: switch off, correcting a dose is refused, in the same words",
            lambda: call3("edit_entry", entry_id=e1, units=5), "Insulin entries are turned off", "Nothing was changed")
    check("C: nothing was queued for the phone", len(m3.inbox_items()["items"]) == before)
    both = call3("undo_entry", ids=[d1["id"], d2["id"]])
    check("C: the list form of undo refuses each dose by name",
          [r["status"] for r in both["results"]] == ["not_allowed", "not_allowed"]
          and all("Insulin entries are turned off" in r["error"] for r in both["results"]), str(both))
    mixed = call3("delete_entry", entry_ids=[e1, glass["id"] + "-0", e2])
    check("C: a list of removals takes the water and leaves both doses",
          [r["status"] for r in mixed["results"]] == ["not_allowed", "queued", "not_allowed"]
          and "Insulin entries are turned off" in mixed["results"][0]["error"], str(mixed))
    waiting = call3("undo_entry", id=d3["id"])
    check("C: a dose that never reached the phone can still be cancelled",
          waiting["status"] == "cancelled", str(waiting))
    doses = m3.insulin_doses()
    check("C: both doses stand as they were",
          not doses[e1]["gone"] and not doses[e2]["gone"] and doses[e1]["units"] == 4 and doses[e2]["units"] == 7, str(doses))
    m3.set_device({**OLD_PHONE, "write_enabled": False})
    refused("C: with writing off altogether the general refusal answers, as before",
            lambda: call3("delete_entry", entry_id=e2), "Writes to Apple Health")
    m3.set_device(NEW_PHONE)                  # on again: as it always was
    check("C: switch on again, a dose can be removed", call3("delete_entry", entry_id=e2)["status"] == "queued")
    check("C: and a logged dose taken back", call3("undo_entry", id=d1["id"])["status"] == "queued")
    m2.set_device({**OLD_PHONE, "push_platform": "fcm", "push_token": "a" * 40})
    refused("an Android phone is not sent to a switch it does not have",
            lambda: call2("log_insulin", units=4, kind="basal"), "Android")

    # A correction that would make two doses the same.
    m3 = ms.Mirror(tmp / "undo-edit")
    m3.set_device(NEW_PHONE)
    call3 = lambda name, **args: ms.call_tool(m3, name, args, client="Claude")  # noqa: E731
    d = call3("log_insulin", units=6, kind="bolus", time=clock)
    e = call3("log_insulin", units=7, kind="bolus", time=clock)
    applied(m3, d, "UD", when, 6, "bolus")
    entry_e = applied(m3, e, "UE", when, 7, "bolus")
    refused("a correction into the same units, kind and minute as another dose is refused",
            lambda: call3("edit_entry", entry_id=entry_e, units=6), "same as another dose", "Nothing was changed")
    ok = call3("edit_entry", entry_id=entry_e, units=8)
    m3.inbox_ack([{"id": ok["id"], "ok": True, "entry_ids": [entry_e]}])
    refused("the repeat rule reads a dose as corrected, not as first sent",
            lambda: call3("log_insulin", units=8, kind="bolus", time=clock), "already here")
    f = call3("log_insulin", units=7, kind="bolus", time=clock)
    check("and the value it no longer has is free again", f["status"] == "queued")
    refused("taking the correction back would now collide with that new dose: refused",
            lambda: call3("undo_entry", id=ok["id"]), "twice")
    call3("undo_entry", id=f["id"])            # still waiting for the phone: cancelled
    took = call3("undo_entry", id=ok["id"])
    check("taking a correction back is queued once nothing collides", took["status"] == "queued", str(took))


def now_checks(tmp):
    """A dose with no time goes to the phone as the instant itself, so a
    stale clock offset on the server cannot file it at a wrong hour."""
    m = ms.Mirror(tmp / "now")
    m.set_device(NEW_PHONE)
    call = lambda name, **args: ms.call_tool(m, name, args, client="Claude")  # noqa: E731
    t0 = int(time.time() // 60) * 60
    out = call("log_insulin", units=6, kind="bolus")
    sent = queued(m)[0]["payload"]
    check("no time given: the instant itself is sent, to the minute",
          isinstance(sent.get("at"), int) and sent["at"] % 60 == 0 and abs(sent["at"] - t0) <= 60, str(sent))
    stamp = ms.insulin_instant_text(sent["at"])
    check("the reply names the instant, and no clock time the server cannot vouch for",
          out.get("at") == stamp and stamp.endswith("Z") and "time" not in out and "day" not in out
          and out["units"] == 6 and out["kind"] == "bolus", str(out))
    seen = next(e for e in call("pending_entries") if e["id"] == out["id"])
    check("pending_entries names it the same way",
          seen.get("at") == stamp and "time" not in seen and "day" not in seen and seen["units"] == 6, str(seen))
    said = refused("sent again, the refusal names the standing dose by its instant",
                   lambda: call("log_insulin", units=6, kind="bolus"), "already here", stamp)
    check("and not by a clock time", f"{sent['day']} {sent['time']}" not in said, said)
    # Clocks went forward and Marrow has not registered since: the server's
    # wall clock is an hour behind the phone's, the instant is not.
    stale = ms.Mirror(tmp / "now-stale")
    stale.set_device({**NEW_PHONE, "tz_offset_seconds": 0})
    scall = lambda name, **args: ms.call_tool(stale, name, args, client="Claude")  # noqa: E731
    scall("log_insulin", units=6, kind="bolus")
    p = queued(stale)[0]["payload"]
    check("a stale offset changes the clock text, never the instant",
          abs(p["at"] - t0) <= 60 and p["time"] == datetime.fromtimestamp(p["at"], timezone.utc).strftime("%H:%M"), str(p))
    refused("sent again at once it is the same minute, by the instant",
            lambda: scall("log_insulin", units=6, kind="bolus"), "already here")
    # A time the person gave is theirs: wall clock, read by the phone.
    given = (stale.local_now() - timedelta(minutes=30))
    if given.date() == stale.local_now().date():
        scall("log_insulin", units=2, kind="bolus", time=given.strftime("%H:%M"))
        p2 = [i["payload"] for i in queued(stale) if i["payload"]["units"] == 2][0]
        check("a given time carries no instant", "at" not in p2 and p2["time"] == given.strftime("%H:%M"), str(p2))
        back = scall("log_insulin", units=3, kind="bolus", time=given.strftime("%H:%M"))
        check("and its reply says the day and time the person gave, with no instant",
              back.get("time") == given.strftime("%H:%M") and back.get("day") == given.strftime("%Y-%m-%d")
              and "at" not in back, str(back))
    late = stale.local_now() + timedelta(minutes=40)
    if late.date() == stale.local_now().date():
        refused("a future time says which clock it was judged by",
                lambda: scall("log_insulin", units=3, kind="bolus", time=late.strftime("%H:%M")),
                "future", "last", "open Marrow")
    again = scall("log_insulin", units=5, kind="basal", idempotency_key="k1")
    time.sleep(0.01)
    same = scall("log_insulin", units=5, kind="basal", idempotency_key="k1")
    check("a no-time dose repeated under its key is the first entry", same["status"] == "duplicate"
          and same["id"] == again["id"], str(same))


def reads(tmp):
    m = ms.Mirror(tmp / "reads")
    m.set_device(OLD_PHONE)
    call = lambda name, **args: ms.call_tool(m, name, args, client="Claude")  # noqa: E731
    now = datetime.now(timezone(timedelta(seconds=3600))).replace(second=0, microsecond=0)
    day0, day1 = now.strftime("%Y-%m-%d"), (now - timedelta(days=1)).strftime("%Y-%m-%d")
    y = now - timedelta(days=1)

    # A 1.9 phone: no mark on any row.
    insulin_push(m, [("A", y.replace(hour=8, minute=0), 14, None, "Pen app", None),
                     ("B", y.replace(hour=12, minute=30), 5, None, "Pen app", None)])
    rows = call("metric_samples", metric="insulin_delivery", days=3)
    check("rows from before read as unknown, never as a guess",
          [r["kind"] for r in rows] == ["unknown", "unknown"], str(rows))
    daily = call("metric_daily", metric="insulin_delivery", days=3)
    check("no mark anywhere: the day total is as it was and there is no split",
          daily["days"] == {day1: 19.0} and "by_kind" not in daily, str(daily))

    # 1.9.1 sends the same rows again with Apple Health's mark.
    insulin_push(m, [("A", y.replace(hour=8, minute=0), 14, "basal", "Pen app", None),
                     ("B", y.replace(hour=12, minute=30), 5, "bolus", "Pen app", None),
                     ("C", y.replace(hour=19, minute=0), 6, "bolus", "Pen app", None),
                     ("D", y.replace(hour=21, minute=0), 1, "weird", "Pen app", None)])
    rows = call("metric_samples", metric="insulin_delivery", days=3)
    check("each record says its kind, newest first",
          [(r["value"], r["kind"]) for r in rows] == [(1.0, "unknown"), (6.0, "bolus"), (5.0, "bolus"),
                                                      (14.0, "basal")], str(rows))
    check("an insulin record keeps time, units and source",
          rows[-1]["unit"] == "IU" and rows[-1]["source"] == "Other app" and "start" in rows[-1], str(rows[-1]))
    daily = call("metric_daily", metric="insulin_delivery", days=3)
    check("the day's total with its split",
          daily["days"] == {day1: 26.0}
          and daily["by_kind"] == {day1: {"basal": 14.0, "bolus": 11.0, "unknown": 1.0}}, str(daily))
    # A resend from an older app (no stage) does not erase what is known.
    insulin_push(m, [("A", y.replace(hour=8, minute=0), 14, None, "Pen app", None)])
    check("a row sent again without its mark keeps it",
          call("metric_samples", metric="insulin_delivery", days=3)[-1]["kind"] == "basal")
    # Two other writers on one day: the split follows the one the total counts.
    insulin_push(m, [("E", y.replace(hour=9, minute=0), 2, "bolus", "Other pump", None)])
    daily = call("metric_daily", metric="insulin_delivery", days=3)
    check("two other writers: the split is the counted writer's, as the total is",
          daily["days"][day1] == 26.0 and sum(daily["by_kind"][day1].values()) == 26.0, str(daily))
    # What an AI logged through Marrow is on top of it, in the total and in
    # the split (review, finding 8: 20 U basal in Health, 6 U bolus by Claude).
    w = ms.Mirror(tmp / "writers")
    w.set_device(OLD_PHONE)
    wcall = lambda name, **args: ms.call_tool(w, name, args, client="Claude")  # noqa: E731
    insulin_push(w, [("H1", y.replace(hour=7, minute=0), 20, "basal", "Health", None),
                     ("M1", y.replace(hour=12, minute=0), 6, "bolus", "Marrow", "wb_aaaa1111-0")])
    both = wcall("metric_daily", metric="insulin_delivery", days=3)
    check("a dose logged through Marrow counts beside another writer's: 26, basal 20 and bolus 6",
          both["days"] == {day1: 26.0} and both["by_kind"] == {day1: {"basal": 20.0, "bolus": 6.0}}, str(both))
    check("the split adds up to the day", sum(both["by_kind"][day1].values()) == both["days"][day1])
    # The phone's own day value where its rule counted otherwise (a pump's
    # basal as intervals, say): no split is given rather than one that
    # disagrees.
    w.ingest({"schema": 1, "seq": 2, "stream": "daily_series", "tz_offset_seconds": 3600,
              "type": "insulin_delivery", "unit": "IU", "days": {day1: 31.5}, "deleted": []})
    other = wcall("metric_daily", metric="insulin_delivery", days=3)
    check("a day whose records do not add up to its value has no split, never a wrong one",
          other["days"] == {day1: 31.5} and "by_kind" not in other, str(other))
    w.ingest({"schema": 1, "seq": 3, "stream": "daily_series", "tz_offset_seconds": 3600,
              "type": "insulin_delivery", "unit": "IU", "days": {day1: 26}, "deleted": []})
    check("and has it again when they do",
          wcall("metric_daily", metric="insulin_delivery", days=3).get("by_kind") == {day1: {"basal": 20.0, "bolus": 6.0}})
    insulin_push(m, [], deleted=["C"])
    daily = call("metric_daily", metric="insulin_delivery", days=3)
    check("a record taken away leaves the split",
          daily["by_kind"][day1] == {"basal": 14.0, "bolus": 5.0, "unknown": 1.0}, str(daily))
    other = call("metric_samples", metric="step_count", days=3) if m.resolve("step_count") else []
    check("no other metric grows a kind", all("kind" not in r for r in other))
    return day0


def source_records(tmp):
    m = ms.Mirror(tmp / "source")
    m.set_device(OLD_PHONE)
    call = lambda name, **args: ms.call_tool(m, name, args, client="Claude")  # noqa: E731
    now = datetime.now(timezone(timedelta(seconds=3600))).replace(second=0, microsecond=0)
    y = (now - timedelta(days=1)).replace(hour=0, minute=0)
    day1 = y.strftime("%Y-%m-%d")

    def daily_push(key, days, unit):
        return m.ingest({"schema": 1, "seq": 1, "stream": "daily_series", "tz_offset_seconds": 3600,
                         "type": key, "unit": unit, "days": days, "deleted": []})

    # What a 1.9 phone sends: one value a day.
    daily_push("nightscout_glucose", {day1: 118}, "mg/dL")
    daily_push("nightscout_bolus", {day1: 11.5}, "U")
    daily_push("nightscout_carbs", {day1: 140}, "g")
    listed_before = call("list_metrics")
    refused("a 1.9 phone: single readings are not there, and the answer says why",
            lambda: call("metric_samples", metric="nightscout_glucose"),
            "one value a day", "1.9.1")

    # 1.9.1: a day of five-minute readings.
    readings = [(f"nightscout:sgv:{i:04d}", y + timedelta(minutes=5 * i), 90 + (i % 60), None)
                for i in range(288)]
    got = source_push(m, "nightscout_glucose", readings)
    check("a day of five-minute readings is taken", got.get("added") == 288 and got.get("ignored") == 0,
          str(got))
    check("sent again, nothing doubles",
          source_push(m, "nightscout_glucose", readings).get("added") == 288
          and m.conn.execute("SELECT COUNT(*) FROM source_samples").fetchone()[0] == 288)
    rows = call("metric_samples", metric="nightscout_glucose", days=3)
    check("metric_samples: single readings, newest first, 200 by default",
          len(rows) == 200 and rows[0]["value"] == 90 + (287 % 60) and rows[0]["unit"] == "mg/dL"
          and rows[0]["source"] == "Nightscout" and rows[0]["start"] > rows[1]["start"], str(rows[:2]))
    check("a glucose reading has no kind and no entry id", "kind" not in rows[0] and "id" not in rows[0])
    more = call("metric_samples", metric="nightscout_glucose", days=3, before=rows[-1]["start"])
    check("the next page starts where the first ended",
          len(more) == 88 and more[0]["start"] < rows[-1]["start"]
          and {r["start"] for r in more}.isdisjoint({r["start"] for r in rows}), str(len(more)))
    check("limit is held to 1000",
          len(call("metric_samples", metric="nightscout_glucose", days=3, limit=5000)) == 288
          and len(call("metric_samples", metric="nightscout_glucose", days=3, limit=10)) == 10)
    check("the day value is the phone's, untouched by the readings",
          call("metric_daily", metric="nightscout_glucose", days=3)["days"] == {day1: 118.0})
    check("list_metrics is as it was: one entry per key, counted in days",
          call("list_metrics") == listed_before, str(call("list_metrics")))
    check("nothing of a source lands among Apple Health's records",
          m.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 0)

    # Treatments: insulin with what Nightscout said it was, and carbs.
    source_push(m, "nightscout_bolus", [("nightscout:ins:a", y + timedelta(hours=8), 4.5, "bolus"),
                                        ("nightscout:ins:b", y + timedelta(hours=9), 0.4, "basal"),
                                        ("nightscout:ins:c", y + timedelta(hours=13), 2, None)], unit="U")
    source_push(m, "nightscout_carbs", [("nightscout:carb:a", y + timedelta(hours=8), 45, None)], unit="g")
    rows = call("metric_samples", metric="nightscout_bolus", days=3)
    check("Nightscout insulin: each entry with its kind, unknown when Nightscout said neither",
          [(r["value"], r["kind"], r["unit"]) for r in rows]
          == [(2.0, "unknown", "U"), (0.4, "basal", "U"), (4.5, "bolus", "U")], str(rows))
    rows = call("metric_samples", metric="nightscout_carbs", days=3)
    check("Nightscout carbs: single entries", [(r["value"], r["unit"]) for r in rows] == [(45.0, "g")]
          and "kind" not in rows[0], str(rows))
    check("the insulin and carb day values are the phone's",
          call("metric_daily", metric="nightscout_bolus", days=3)["days"] == {day1: 11.5}
          and call("metric_daily", metric="nightscout_carbs", days=3)["days"] == {day1: 140.0})

    # Deleted at the source.
    got = source_push(m, "nightscout_glucose", [], deleted=["nightscout:sgv:0287", "nightscout:ins:a"])
    check("a reading deleted at the source goes, another key's row stays",
          got.get("deleted") == 1
          and len(call("metric_samples", metric="nightscout_glucose", days=3, limit=1000)) == 287
          and len(call("metric_samples", metric="nightscout_bolus", days=3)) == 3, str(got))

    # What is not a record is not stored.
    got = source_push(m, "nightscout_glucose", [("", y, 100, None), ("nightscout:sgv:bad", y, float("inf"), None)])
    check("a row without an id or with no number is left out", got.get("added") == 0 and got.get("ignored") == 2,
          str(got))
    got = m.ingest({"schema": 1, "seq": 1, "stream": "madeup_glucose", "hk_type": "", "tz_offset_seconds": 0,
                    "added": [{"uuid": "x", "start": iso(y), "end": iso(y), "value": 1}], "deleted": []})
    check("a key of no known source is ignored, as before", got.get("added") == 0 and got.get("ignored") == 1,
          str(got))
    got = m.ingest({"schema": 1, "seq": 1, "stream": "polar_steps", "hk_type": "", "tz_offset_seconds": 0,
                    "added": [{"uuid": "x", "start": iso(y), "end": iso(y), "value": 1}], "deleted": []})
    check("another source's key is not taken as single records", got.get("added") == 0
          and m.conn.execute("SELECT COUNT(*) FROM source_samples WHERE type='polar_steps'").fetchone()[0] == 0,
          str(got))

    if HOSTED:
        # The hosted copy keeps single records for the raw window only.
        h = ms.Mirror(tmp / "hosted", raw_days=30)
        h.set_device(OLD_PHONE)
        old = now - timedelta(days=45)
        got = source_push(h, "nightscout_glucose", [("old", old, 100, None), ("new", y, 101, None)])
        check("hosted: a reading older than the raw window is not kept",
              got.get("added") == 1 and got.get("deep_dropped") == 1, str(got))
        h.clear_data()
        check("hosted: an emptied copy holds no single records",
              h.conn.execute("SELECT COUNT(*) FROM source_samples").fetchone()[0] == 0
              and not h.has_data())


def http(method, url, body=None, headers=None):
    req = urllib.request.Request(url, method=method, headers={"Content-Type": "application/json",
                                                              **(headers or {})},
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def over_http(tmp):
    """A phone and an AI against the running self-host server."""
    m = ms.Mirror(tmp / "http")
    srv, base = serve(ms.make_handler(m, "apptok", "aitok", None))
    app, ai = {"X-HealthBridge-Token": "apptok"}, {"Authorization": "Bearer aitok"}

    def rpc(method, params=None):
        return http("POST", base + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": method,
                                            "params": params or {}}, ai)[1]["result"]

    def tool(name, args):
        res = rpc("tools/call", {"name": name, "arguments": args})
        text = res["content"][0]["text"]
        return res["isError"], (text if res["isError"] else json.loads(text))

    code, r = http("POST", base + "/device", OLD_PHONE, app)
    check("self-host: the answer to /device says what this server takes",
          code == 200 and r.get("takes") == list(ms.SERVER_TAKES) and r.get("write_enabled") is True, str(r))
    check("self-host, 1.9 phone: log_insulin is not offered",
          "log_insulin" not in names(rpc("tools/list")["tools"]))
    err, text = tool("log_insulin", {"units": 6, "kind": "bolus"})
    check("self-host, 1.9 phone: called anyway it fails safe, and the inbox stays empty",
          err is True and "Insulin entries" in text
          and http("GET", base + "/inbox", None, app)[1]["items"] == [], text)
    http("POST", base + "/device", NEW_PHONE, app)
    check("self-host, 1.9.1 with insulin on: offered", "log_insulin" in names(rpc("tools/list")["tools"]))
    err, out = tool("log_insulin", {"units": 6, "kind": "bolus"})
    code, inbox = http("GET", base + "/inbox", None, app)
    check("self-host: the dose waits in the phone's inbox",
          err is False and out["status"] == "queued" and len(inbox["items"]) == 1
          and inbox["items"][0]["kind"] == "insulin" and inbox["items"][0]["payload"]["units"] == 6.0,
          str(inbox))
    err, text = tool("log_insulin", {"units": 6, "kind": "bolus"})
    check("self-host: the call sent again is refused, one dose in the inbox",
          err is True and "Nothing was added" in text
          and len(http("GET", base + "/inbox", None, app)[1]["items"]) == 1, text)
    # A phone that does not know the kind answers that it cannot apply it.
    code, r = http("POST", base + "/inbox/ack",
                   {"results": [{"id": out["id"], "ok": False,
                                 "error": "This version of Marrow cannot apply that"}]}, app)
    err, pending = tool("pending_entries", {})
    check("self-host: a phone that cannot apply it says so, and the AI sees failed, not logged",
          code == 200 and pending[0]["state"] == "failed"
          and pending[0]["error"] == "This version of Marrow cannot apply that", str(pending))
    err, out = tool("log_insulin", {"units": 6, "kind": "bolus"})
    check("self-host: a failed dose can be sent again", err is False and out["status"] == "queued", str(out))
    srv.shutdown()


class Pushes:
    def __init__(self):
        self.sent = []


def hosted(tmp):
    """Cloud MCP: the same tool behind the hosted door."""
    class FakePusher(mc.Pusher):
        def __init__(self):
            super().__init__(None)
            self.sent = []

        def ready(self):
            return True

        def notify(self, tenant, kind, client, wake=False):
            self.sent.append((tenant.id, kind, client))

    reg = mc.Registry(tmp / "connect")
    t = reg.create()
    t.grants["clients"]["c1"] = {"client_name": "Claude"}
    t.grants["tokens"][mc.h("tok-" + t.id)] = {"client_id": "c1", "iat": mc.now(), "exp": mc.now() + 3600}
    t.save_grants()
    pusher = FakePusher()
    srv, base = serve(mc.make_handler(reg, "http://127.0.0.1", b"secret", mc.RateLimiter(), pusher=pusher))
    app, ai = {"X-HealthBridge-Token": t.app_token}, {"Authorization": "Bearer tok-" + t.id}

    def rpc(method, params=None):
        return http("POST", f"{base}/t/{t.id}/mcp", {"jsonrpc": "2.0", "id": 1, "method": method,
                                                     "params": params or {}}, ai)[1]["result"]

    def tool(name, args):
        res = rpc("tools/call", {"name": name, "arguments": args})
        text = res["content"][0]["text"]
        return res["isError"], (text if res["isError"] else json.loads(text))

    code, r = http("POST", f"{base}/t/{t.id}/device", {**OLD_PHONE, "push_token": "ab" * 32}, app)
    check("cloud: the answer to /device says what this server takes",
          code == 200 and r.get("takes") == list(ms.SERVER_TAKES) and r.get("push") == "ready", str(r))
    check("cloud, 1.9 phone: log_insulin is not offered", "log_insulin" not in names(rpc("tools/list")["tools"]))
    err, text = tool("log_insulin", {"units": 6, "kind": "bolus"})
    check("cloud, 1.9 phone: called anyway it is refused, with no push and nothing queued",
          err is True and "Insulin entries" in text and pusher.sent == []
          and http("GET", f"{base}/t/{t.id}/inbox", None, app)[1]["items"] == [], text)
    http("POST", f"{base}/t/{t.id}/device", {**NEW_PHONE, "push_token": "ab" * 32}, app)
    check("cloud, 1.9.1 with insulin on: offered", "log_insulin" in names(rpc("tools/list")["tools"]))
    err, text = tool("log_insulin", {"units": "6", "kind": "bolus"})
    check("cloud: units as text are refused by name", err is True and "units" in text, text)
    err, text = tool("log_insulin", {"units": 6})
    check("cloud: no kind, asked for", err is True and "basal or bolus" in text, text)
    err, out = tool("log_insulin", {"units": 6, "kind": "bolus"})
    check("cloud: a dose is queued and the phone is pushed once, as insulin",
          err is False and out["status"] == "queued" and pusher.sent == [(t.id, "insulin", "Claude")],
          str((out, pusher.sent)))
    err, text = tool("log_insulin", {"units": 6, "kind": "bolus"})
    check("cloud: the call sent again is refused and pushes nothing",
          err is True and "Nothing was added" in text and len(pusher.sent) == 1, text)
    check("cloud: the push for a dose names no number and does not say logged",
          mc.PUSH_BODY["insulin"] == "sent an insulin entry" and "logged" not in mc.PUSH_BODY["insulin"])
    argv, config, payload = mc.Pusher.request({"topic": "x"}, "b", "ab" * 32, "production", "insulin", "Claude")
    check("cloud: its alert reads Claude sent an insulin entry and wakes the app",
          json.loads(payload)["aps"]["alert"]["body"] == "Claude sent an insulin entry"
          and json.loads(payload)["aps"]["content-available"] == 1, payload)
    # Applied on the phone, then removed by the AI while Nutrition is shared,
    # and a glass of water next to it.
    with t.lock:
        t.mirror.inbox_ack([{"id": out["id"], "ok": True, "entry_ids": [out["id"] + "-0"]}])
    err, gone = tool("delete_entry", {"entry_id": out["id"] + "-0"})
    check("cloud: the AI removes the dose it logged", err is False and gone["status"] == "queued", str(gone))
    err, glass = tool("log_water", {"ml": 200})
    with t.lock:
        t.mirror.inbox_ack([{"id": gone["id"], "ok": True, "entry_ids": []},
                            {"id": glass["id"], "ok": True, "entry_ids": [glass["id"] + "-0"]}])
    # Nutrition off for this person's AIs: no insulin write, the other writes as before.
    code, r = http("POST", f"{base}/t/{t.id}/sharing", {"off": ["nutrition"], "rev": 1}, app)
    check("cloud: Nutrition switched off", code == 200, str(r))
    n, waiting = len(pusher.sent), len(http("GET", f"{base}/t/{t.id}/inbox", None, app)[1]["items"])
    err, text = tool("undo_entry", {"id": gone["id"]})
    check("cloud, Nutrition off: taking the removal back would write the dose again, refused",
          err is True and "Nutrition is not shared" in text and "Nothing was changed" in text, text)
    err, text = tool("undo_entry", {"ids": [glass["id"], gone["id"]]})
    check("cloud, Nutrition off: in a list too, and nothing of the list is done",
          err is True and "Nutrition is not shared" in text, text)
    check("cloud, Nutrition off: neither pushed nor queued anything",
          len(pusher.sent) == n
          and len(http("GET", f"{base}/t/{t.id}/inbox", None, app)[1]["items"]) == waiting, str(pusher.sent))
    err, text = tool("undo_entry", {"id": glass["id"]})
    check("cloud, Nutrition off: an undo of water goes through as before", err is False, str(text))
    listed = names(rpc("tools/list")["tools"])
    check("cloud, Nutrition off: log_insulin is not offered, log_water still is",
          "log_insulin" not in listed and "log_water" in listed, str(listed))
    n = len(pusher.sent)
    err, text = tool("log_insulin", {"units": 2, "kind": "basal"})
    check("cloud, Nutrition off: log_insulin is refused, with no push",
          err is True and "Nutrition is not shared" in text and len(pusher.sent) == n, text)
    err, text = tool("edit_entry", {"entry_id": out["id"] + "-0", "units": 9})
    check("cloud, Nutrition off: correcting an insulin entry is refused too",
          err is True and "Nutrition is not shared" in text, text)
    err, wat = tool("log_water", {"ml": 250})
    check("cloud, Nutrition off: water is logged as before (writes have their own switch)",
          err is False and wat["status"] == "queued", str(wat))
    http("POST", f"{base}/t/{t.id}/sharing", {"off": [], "rev": 2}, app)
    check("cloud, Nutrition on again: offered again", "log_insulin" in names(rpc("tools/list")["tools"]))
    err, text = tool("undo_entry", {"id": gone["id"]})
    check("cloud, Nutrition on again: the removal can be taken back", err is False, str(text))
    with t.lock:
        activity = t.activity.entries() if hasattr(t, "activity") and hasattr(t.activity, "entries") else None
    if activity is not None:
        check("cloud: AI activity names the tool and its area, never a number",
              any(e.get("tool") == "log_insulin" for e in activity)
              and not any("6" == str(v) for e in activity for v in e.values()), str(activity[-3:]))
    import ai_scope
    check("cloud: an insulin write belongs to Nutrition, where insulin is read",
          ai_scope.WRITE_AREAS["log_insulin"] == ("nutrition",)
          and ai_scope.KIND_AREAS["insulin"] == ("nutrition",)
          and ai_scope.area_of_metric("insulin_delivery") == "nutrition"
          and ai_scope.area_of_metric("nightscout_glucose") == "nutrition")
    import api_v1
    check("cloud: the key API has an address for it", ("POST", "/insulin", "log_insulin") in api_v1.ROUTES)
    srv.shutdown()


def main():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        writes(tmp)
        reads(tmp)
        source_records(tmp)
        over_http(tmp)
        if mc is not None:
            hosted(tmp)
    if fails:
        print(f"\n{len(fails)} FAILED: " + ", ".join(fails))
        sys.exit(1)
    print("\ninsulin 1.9.1: all checks passed")


if __name__ == "__main__":
    main()
