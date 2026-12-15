#!/usr/bin/env python3
"""Review fixes before the app's 1.8 release, with made-up data.

    python3 tests/pre_release_check.py
"""
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import marrow_server as ms  # noqa: E402

failures = 0


def check(name, ok):
    global failures
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        failures += 1


def tokens():
    d = Path(tempfile.mkdtemp())
    empty = d / ".app-token"
    empty.write_text("  \n")
    tok = ms.load_token(empty)
    check("tokens: a blank token file gets a new token", len(tok) >= 20)
    check("tokens: and it is saved", empty.read_text().strip() == tok)
    check("tokens: an empty expected token matches nothing",
          not ms.same_secret("", "") and not ms.same_secret("x", ""))
    fresh = d / ".mcp-token"
    ms.load_token(fresh)
    check("tokens: a new token file is owner-only",
          stat.S_IMODE(fresh.stat().st_mode) == 0o600)
    loose = d / ".old-token"
    loose.write_text("abc123")
    os.chmod(loose, 0o644)
    check("tokens: an existing token keeps its value",
          ms.load_token(loose) == "abc123")
    check("tokens: and is made owner-only",
          stat.S_IMODE(loose.stat().st_mode) == 0o600)


tokens()

if failures:
    print(f"FAIL (pre-release): {failures} failures")
    sys.exit(1)
print("PASS (pre-release): review fixes hold")
