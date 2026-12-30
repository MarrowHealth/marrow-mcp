#!/usr/bin/env python3
"""Packaging checks for 0.4.8, offline, with made-up values only. No
network, no mirror, no user data.

    python3 tests/release_048_check.py
"""
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import marrow_server as ms  # noqa: E402

WANT = "0.4.8"
TITLE = "Marrow Health: self-hosted Apple Health MCP server"
DESCRIPTION = ("Connect AI to Apple Health, meals and workouts from Marrow "
               "on iPhone. Free, on your own server.")

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("ok   " if ok else "FAIL ") + name + (f" ({detail})" if detail and not ok else ""))
    if not ok:
        failures += 1


def load(rel):
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def versions(node):
    """Every value under a "version" key, at any depth."""
    out = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "version" and isinstance(v, str):
                out.append(v)
            else:
                out.extend(versions(v))
    elif isinstance(node, list):
        for v in node:
            out.extend(versions(v))
    return out


def release_versions():
    check("version: the server says " + WANT, ms.__version__ == WANT, ms.__version__)
    toml = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    found = re.findall(r'(?m)^version = "([^"]+)"$', toml)
    check("version: pyproject says " + WANT, found == [WANT], str(found))
    server = load("server.json")
    check("version: server.json and its PyPI package say " + WANT,
          server["version"] == WANT
          and [p["version"] for p in server["packages"]] == [WANT], str(versions(server)))
    check("version: the bundle manifest says " + WANT,
          load("mcpb/manifest.json")["version"] == WANT)
    for rel in ("plugins/marrow-health/.claude-plugin/plugin.json",
                "plugins/marrow-health/.cursor-plugin/plugin.json"):
        check(f"version: {rel} says {WANT}", load(rel)["version"] == WANT)
    for rel in (".claude-plugin/marketplace.json", ".cursor-plugin/marketplace.json"):
        got = [v for v in versions(load(rel)) if v.startswith("0.4.")]
        check(f"version: {rel} says {WANT} everywhere",
              bool(got) and set(got) == {WANT}, str(got))
    log = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    heads = re.findall(r"(?m)^## (\S+)", log)
    check("changelog: 0.4.8 is the newest entry, above 0.4.7",
          heads[:2] == [WANT, "0.4.7"], str(heads[:3]))
    entry = log.split("## " + WANT, 1)[-1].split("## 0.4.7", 1)[0]
    for word in ("metric", "insulin", "permissions", "pairing"):
        check(f"changelog: the 0.4.8 entry covers {word}", word in entry)
    check("changelog: no em dash and no semicolon in the 0.4.8 entry",
          "—" not in entry and ";" not in entry)


def registry():
    server = load("server.json")
    check("registry: the title is the current registry title", server.get("title") == TITLE)
    check("registry: the description is the current registry description",
          server.get("description") == DESCRIPTION)
    check("registry: the description fits the 100 character limit",
          len(server["description"]) <= 100, str(len(server["description"])))
    check("registry: name and PyPI identifier are unchanged",
          server["name"] == "tech.skeletonarmy/marrow"
          and server["packages"][0]["identifier"] == "marrow-mcp"
          and server["packages"][0]["registryType"] == "pypi")
    check("registry: the endpoint is still port 8800, path /mcp",
          server["packages"][0]["transport"]
          == {"type": "streamable-http", "url": "http://localhost:8800/mcp"})
    check("registry: the site link is the one the server sends",
          server["websiteUrl"] == ms.SERVER_WEBSITE)


def entrypoints():
    toml = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    check("entry: marrow-server still runs marrow_server:main",
          'marrow-server = "marrow_server:main"' in toml and callable(ms.main))
    check("entry: the package name is still marrow-mcp", 'name = "marrow-mcp"' in toml)
    args = ms.parse_args([])
    check("entry: the quickstart defaults hold (port 8800, ./data)",
          args.port == 8800 and args.data == "./data")
    args = ms.parse_args(["--port", "8800", "--data", "./data"])
    check("entry: the README command line is taken",
          args.port == 8800 and args.data == "./data")
    check("entry: --host and --bind are both taken",
          ms.parse_args(["--host", "127.0.0.1"]).host == "127.0.0.1"
          and ms.parse_args(["--bind", "127.0.0.1"]).host == "127.0.0.1")
    check("entry: --url is taken",
          ms.parse_args(["--url", "http://192.168.1.20:8800"]).url
          == "http://192.168.1.20:8800")
    check("entry: the README's LAN address pairs without a warning",
          ms.pairing_problem("http://192.168.1.20:8800") is None)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    check("docs: the quickstart installs marrow-mcp and runs marrow-server",
          'pip install "marrow-mcp[qr]"' in readme
          and "marrow-server --port 8800 --data ./data" in readme)
    check("docs: the server sends an icon for the connect screen",
          isinstance(ms.SERVER_ICONS, list) and ms.SERVER_ICONS
          and ms.SERVER_ICONS[0]["mimeType"] == "image/png")


def privacy():
    label = ms.ai_source_label
    check("privacy: a named watch reads as Apple Watch",
          label("Test Person’s Apple Watch") == "Apple Watch")
    check("privacy: a named phone reads as iPhone", label("Made Up iPhone") == "iPhone")
    check("privacy: an unknown name is not echoed",
          label("Totally Custom Tracker 9000") == "Other app")
    check("privacy: a known app keeps its name", label("strava") == "Strava")
    check("privacy: a Garmin model keeps its name",
          label("Garmin Forerunner 265") == "Garmin Forerunner 265")
    check("privacy: another Garmin name reads as Garmin",
          label("Garmin of Test Person") == "Garmin")
    check("privacy: a trailing id is dropped",
          label("Strava #" + "0123456789abcdef" * 2) == "Strava")
    check("privacy: nothing stays nothing", label("") == "" and label(None) is None)


def numbers():
    check("numbers: infinity and NaN are refused",
          ms._finite(float("inf")) is None and ms._finite(float("nan")) is None)
    check("numbers: a real number is kept", ms._finite(1.5) == 1.5 and ms._finite(3) == 3)
    check("numbers: nested values are stored as strict JSON",
          ms._json_text({"a": float("inf")}) == "{}"
          and json.loads(ms._json_text({"a": 1})) == {"a": 1})
    day = "2026-01-05"
    bad = [(day, "Watch", 0.0, 60.0, float("nan")), (day, "Watch", 0.0, 60.0, float("inf"))]
    check("numbers: a day with only invalid amounts has no total",
          list(ms.activity_totals(bad)) == [])
    mixed = bad + [(day, "Watch", 100.0, 160.0, 12.0)]
    out = list(ms.activity_totals(mixed))
    check("numbers: an invalid amount does not hide the valid one",
          len(out) == 1 and out[0][0] == day
          and isinstance(out[0][1], (int, float)) and math.isfinite(out[0][1])
          and abs(out[0][1] - 12.0) < 1e-9, str(out))


release_versions()
registry()
entrypoints()
privacy()
numbers()
print("release 0.4.8 checks: " + ("FAILED" if failures else "passed"))
sys.exit(1 if failures else 0)
