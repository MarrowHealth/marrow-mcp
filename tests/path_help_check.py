"""Offline check of the setup and write permission wording (Marrow 1.8.2).

Reads source text only. Nothing is imported from the server, nothing is
started and no network or user data is touched. The expected labels below are
synthetic fixtures typed from the 1.8.2 release notes.

Run either way:
    python3 package/tests/path_help_check.py
    python3 -m pytest package/tests/path_help_check.py
"""
import ast
import re
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
SELFHOST = PACKAGE.parent / "server" / "selfhost" / "marrow_server.py"
SERVERS = [PACKAGE / "marrow_server.py"] + ([SELFHOST] if SELFHOST.is_file() else [])

IOS_SWITCH = "Writes to Apple Health"
ANDROID_SWITCH = "Writes to Health Connect"
OLD_SWITCH = "Allow AI write"
TAIL = "Self-hosted → Your own server → Pair a server"
PAGE_PATH = "Connects → AI (iPhone) or AI &amp; Exports (Android) → " + TAIL
STALE = [
    "Allow AI write (Android)",
    "On your iPhone:",
    "Connects → AI → Server MCP → Pair a server → scan.",
    "Connects, AI, Allow AI write",
]


def flat(text):
    return re.sub(r"\s+", " ", text)


def load(path):
    """Return (every string literal joined, WB_DISABLED) without importing."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    strings = [n.value for n in ast.walk(tree)
               if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    disabled = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "WB_DISABLED"
                for t in node.targets):
            disabled = ast.literal_eval(node.value)
    return flat("\n".join(strings)), disabled


def check_server(path):
    text, disabled = load(path)
    assert disabled, f"{path}: WB_DISABLED not found"
    for want in (IOS_SWITCH, ANDROID_SWITCH, OLD_SWITCH,
                 "AI (iPhone) or AI & Exports (Android", "permissions"):
        assert want in disabled, f"{path}: WB_DISABLED lacks {want!r}"
    for want in (PAGE_PATH, TAIL,
                 "Connects → AI on iPhone, Connects → AI & Exports on Android",
                 "iPhone 1.8 and 1.8.1: Connects → AI &amp; Exports",
                 "Before 1.8: Connects → AI → Server MCP",
                 "Pairing alone does not mean writing is on",
                 "New connections allow writing by default",
                 "read-only or switched off stays that way",
                 "A paired server can still have it off",
                 "AI on iPhone or AI & Exports on Android"):
        assert want in text, f"{path}: missing {want!r}"
    for old in STALE:
        assert old not in text, f"{path}: stale wording {old!r}"


def test_servers_use_current_labels():
    assert SERVERS[0].is_file()
    for path in SERVERS:
        check_server(path)


def test_both_copies_say_the_same():
    if len(SERVERS) < 2:
        return
    a, b = (load(p)[1] for p in SERVERS)
    assert a == b, "WB_DISABLED differs between package and selfhost"


def test_readme_and_description():
    readme = flat((PACKAGE / "README.md").read_text(encoding="utf-8"))
    for want in (IOS_SWITCH, ANDROID_SWITCH, OLD_SWITCH,
                 "**Connects, AI** on iPhone",
                 "**Connects, AI & Exports** on Android",
                 "Self-hosted, Your own server, Pair a server",
                 "iPhone 1.8 and 1.8.1",
                 "Before Marrow 1.8: Connects, AI, Server MCP",
                 "allows writing by default",
                 "Paired does not mean write-enabled",
                 "stays that way after updating"):
        assert want in readme, f"README.md: missing {want!r}"
    toml = (PACKAGE / "pyproject.toml").read_text(encoding="utf-8")
    desc = [ln for ln in toml.splitlines() if ln.startswith("description")]
    assert len(desc) == 1
    assert IOS_SWITCH in desc[0] and ANDROID_SWITCH in desc[0]
    assert OLD_SWITCH not in desc[0]
    assert 'name = "marrow-mcp"' in toml


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print("ok", fn.__name__)
    print(f"{len(tests)} checks passed over {len(SERVERS)} server file(s)")
    sys.exit(0)
