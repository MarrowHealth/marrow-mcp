"""One day's steps from several devices: the server must name the number the
app names. Runs larger_amount on the app's own made-up cases, which are
copies of ios/CoreTests/source_rule_cases.json and source_rule_rests.json
(app commit 5ce63f7). Take both again whenever the app's rule changes.

    python3 tests/step_rule_check.py
"""
import json
import random
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parent / "server" / "selfhost")]
import marrow_server as ms  # noqa: E402

DAY = 1440


def days(case):
    """{day: [(source, start, end, value)]}, minutes turned into seconds."""
    out = defaultdict(list)
    for run in case["records"]:
        every, at = run["every"], run["from"]
        while at < run["to"] or (every == 0 and at == run["from"]):
            end = at + run.get("long", every)
            out[int(at // DAY)].append((run["source"], at * 60, end * 60, run["value"]))
            if every == 0:
                break
            at += every
    return out


def main():
    bad, ran = [], 0
    for name in ("source_rule_cases.json", "source_rule_rests.json"):
        cases = json.loads((HERE / name).read_text())["cases"]
        assert len(cases) > 10, name
        for case in cases:
            by_day = days(case)
            for order in range(3):
                got = []
                for day in sorted(by_day):
                    records = list(by_day[day])
                    random.Random(order).shuffle(records)
                    got.append(dict(ms.activity_totals((day, *r) for r in records))[day])
                ran += 1
                if len(got) != len(case["want"]) or any(
                        abs(a - b) > 0.01 for a, b in zip(got, case["want"])):
                    bad.append(f"{case['name']}: {got}, the app says {case['want']}")
    if bad:
        print("FAIL (step rule):")
        for line in bad:
            print("  - " + line)
        return 1
    print(f"PASS (step rule): {ran} runs of the app's own cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())
