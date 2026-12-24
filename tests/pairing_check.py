"""Offline pairing contract. No socket listener, real keys, Apple account or persistent store."""
import contextlib
import html
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "server/selfhost"), str(ROOT)]
import marrow_server as srv

LAN = "192.168.1.20"
# route, MARROW_URL, --url, expected iOS outcome
CASES = [
    (LAN, None, None, "ok"),
    ("172.17.0.2", None, None, "ok"),
    ("203.0.113.4", None, None, "needsHTTPS"),
    ("100.82.1.8", None, None, "needsHTTPS"),
    (LAN, "http://[fd12::5]:8800", None, "needsHTTPS"),
    (LAN, "http://nas.lan:8800", None, "needsHTTPS"),
    (LAN, "http://nas.home.arpa:8800", None, "needsHTTPS"),
    (LAN, "http://nas.local:8800", None, "ok"),
    (LAN, "192.168.1.20:8800", None, "missingScheme"),
    (LAN, " http://192.168.1.20:8800 ", None, "ok"),
    (LAN, "http://box.example.ts.net:8800", None, "needsHTTPS"),
    (LAN, "http://box.example.ts.net:8800", "https://box.example.ts.net/", "ok"),
    (LAN, "https://server.example.com/", None, "ok"),
    ("127.0.0.1", None, None, "ok"),
    (LAN, "http://0.0.0.0:8800", None, "needsHTTPS"),
    (LAN, "http://nas.local.:8800", None, "needsHTTPS"),
    ("100.64.1.1", None, None, "needsHTTPS"),
    ("172.17.0.2", "http://192.168.1.20:8800", None, "ok"),
    (LAN, "https://example.com:99999", None, "invalidAddress"),
    (LAN, "https://example.com/pair?token=fixture", None, "invalidAddress"),
    (LAN, "http://nas", None, "ok"),
    (LAN, "https://[fd12::5]:8800", None, "ok"),
    (LAN, "https://example.com/health", None, "ok"),
    (LAN, "http://172.32.0.1", None, "needsHTTPS"),
    (LAN, "http://172.31.0.1", None, "ok"),
    (LAN, "http://169.254.1.1", None, "ok"),
    (LAN, "https://person@example.com", None, "invalidAddress"),
    (LAN, "ftp://example.com", None, "invalidAddress"),
    (LAN, "https://", None, "invalidAddress"),
    (LAN, "https://bad host", None, "invalidAddress"),
]


def exercise(route, env, cli, outcome):
    args = ["marrow-server"] + (["--url", cli] if cli else [])
    capture = io.StringIO()
    with contextlib.ExitStack() as stack:
        enter = stack.enter_context
        folder = enter(tempfile.TemporaryDirectory())
        enter(patch.dict(os.environ, {"MARROW_URL": env or ""}, clear=True))
        enter(patch.object(sys, "argv", args + ["--data", folder]))
        enter(patch.object(srv, "load_token", return_value="fixture"))
        enter(patch.object(srv, "lan_ip", return_value=route))
        enter(patch.object(srv, "Mirror"))
        if hasattr(srv, "ReadLog"):
            enter(patch.object(srv, "ReadLog"))
        server = enter(patch.object(srv, "ThreadingHTTPServer"))
        handler = enter(patch.object(srv, "make_handler"))
        enter(contextlib.redirect_stdout(capture))
        srv.main()
        server.return_value.serve_forever.assert_called_once()
        payload = handler.call_args.args[3]
        page = srv.pair_page(payload).decode()
    address = cli or env or f"http://{route}:8800"
    printed = capture.getvalue()
    if outcome == "ok":
        match = re.search(r"<pre[^>]*>(.*?)</pre>", page)
        assert match and json.loads(html.unescape(match[1])) == payload
        assert payload["url"] == address.strip().rstrip("/")
        assert payload["url"] + "/pair?token=" in printed
    else:
        assert "fixture" not in page + printed and "Pairing unavailable" in printed
        assert "<img" not in page and "<pre" not in page and "MARROW_URL" in page
    return [address, outcome, payload["url"]]


def check():
    rows = [exercise(*case) for case in CASES]
    print("PASS", len(rows), "server configurations")


if __name__ == "__main__":
    check()
