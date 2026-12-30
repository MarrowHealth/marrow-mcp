"""The deploy script, run on made-up folders with stand-ins for systemctl
and curl. No service, no network, nothing outside a temporary folder.

    python3 tests/deploy_script_check.py
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/deploy.sh"
TEXT = SCRIPT.read_text()


def table(name):
    m = re.search(rf'^{name}="\n(.*?)\n"$', TEXT, re.M | re.S)
    return [line.split() for line in m.group(1).splitlines()] if m else []


def value(name):
    m = re.search(rf"^{name}=(.*)$", TEXT, re.M).group(1).strip('"')
    return re.sub(r"^\$\{\w+:-(.*)\}$", r"\1", m)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Deploy(unittest.TestCase):
    """The live files are stand-ins, so a copy of the script with their
    hashes in place of the real ones is run."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.live = self.root / value("LIVE").lstrip("/")
        self.live.mkdir(parents=True)
        self.back = self.root / value("BACK").lstrip("/") if value("BACK") else None
        # The whole checkout beside the script, as it is brought over.
        top = SCRIPT.parents[len(Path("deploy/deploy.sh").parts) - 1]
        self.new = self.root / "new"
        for folder in ("deploy", "marrow_server.py"):
            src = top / folder
            if src.is_dir():
                shutil.copytree(src, self.new / folder, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                self.new.mkdir(exist_ok=True)
                shutil.copy(src, self.new / folder)
        self.script = self.new / "deploy/deploy.sh"
        text = TEXT
        for row in table("FILES"):
            name, old = row[0], row[3]
            if old != "missing":
                (self.live / name).write_text(f"old {name}\n")
                text = text.replace(old, sha(self.live / name))
        for name, want in table("SAME"):
            (self.live / name).write_text(f"same {name}\n")
            text = text.replace(want, sha(self.live / name))
        if self.back:
            self.back.mkdir(parents=True)
            for name, want in table("BACK_FILES"):
                (self.back / name).write_text(f"back {name}\n")
                # Only in the way back's own table: a hash can be in both.
                head, tail = text.split('BACK_FILES="', 1)
                text = head + 'BACK_FILES="' + tail.replace(want, sha(self.back / name), 1)
        self.script.write_text(text)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "log"
        self.stub("curl", 'echo "{\\"ok\\": true}"')
        self.stub("systemctl", "true")

    def stub(self, name, does):
        p = self.bin / name
        p.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\n{does}\n')
        p.chmod(0o755)

    def run_it(self, *args, base="0.4.6"):
        r = subprocess.run(["bash", str(self.script), *args], capture_output=True, text=True, env={
            "PATH": f"{self.bin}:{os.environ['PATH']}", "MARROW_DEPLOY_TEST_ROOT": str(self.root),
            "MARROW_STANDALONE_BASE": base, "MARROW_DEPLOY_TEST_PAUSE": "0", "PY": sys.executable, "HOME": os.environ.get("HOME", ""),
            "TMPDIR": str(self.root)})
        return r.returncode, r.stdout + r.stderr

    def state(self):
        return {str(p.relative_to(self.live)): sha(p) for p in self.live.rglob("*") if p.is_file()}

    def commands(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_the_hashes_in_the_script_are_these_files(self):
        for name, where, new, old in table("FILES"):
            self.assertEqual(sha(SCRIPT.parent / where), new,
                             f"{name} was changed after deploy.sh was written: put its new hash in")
            self.assertRegex(old, r"^([0-9a-f]{64}|missing)$")

    def test_legacy_must_be_explicit_and_exact(self):
        initial = self.state()
        for base in ("084068c", "other"):
            self.assertNotEqual(self.run_it("--dry-run", base=base)[0], 0)
        self.script.write_text(self.script.read_text().replace(
            "afa1d3be6f9dd4844eee18db28e1874faa0f21ae59bec6e248bffef4b55ea7bf",
            sha(self.live / "marrow_server.py")))
        self.assertEqual(self.run_it("--dry-run", base="084068c")[0], 0)
        self.assertEqual(self.state(), initial)
        self.assertFalse(self.commands())

    def test_refuses_without_the_flag(self):
        before = self.state()
        for args in ((), ("--yes",), ("--yes-deploy", "--dry-run"), ("--dry-run", "--yes-deploy"), ("",)):
            code, out = self.run_it(*args)
            self.assertEqual(code, 2, out)
        self.assertEqual((self.state(), self.commands()), (before, []))

    def test_dry_run_changes_nothing(self):
        before = self.state()
        code, out = self.run_it("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("Nothing was changed.", out)
        self.assertIn("to go back", out)
        for row in table("FILES"):
            self.assertRegex(out, rf"cp \S+ {re.escape(str(self.live))}/{re.escape(row[0])}\n")
        self.assertEqual((self.state(), self.commands()), (before, []))

    def test_deploys_and_the_way_back_works(self):
        before = self.state()
        code, out = self.run_it("--yes-deploy")
        self.assertEqual(code, 0, out)
        after = self.state()
        for name, _, new, old in table("FILES"):
            self.assertEqual(after[name], new)
        kept = {k.split("/", 2)[2]: v for k, v in after.items() if k.startswith("backups/")}
        self.assertEqual(kept, {r[0]: before[r[0]] for r in table("FILES") if r[3] != "missing"})
        self.assertIn(f"systemctl restart {value('SERVICE')}", self.commands())
        back = [line for line in out.split("run exactly this ----")[1].splitlines() if line.startswith("cp ")]
        subprocess.run(["bash", "-ec", "\n".join(back)], check=True)
        for name, *_ in table("BACK_FILES") or [r for r in table("FILES") if r[3] != "missing"]:
            want = sha(self.back / name) if self.back else before[name]
            self.assertEqual(sha(self.live / name), want, name)
        # Run again on a finished deploy: nothing to do.
        self.run_it("--yes-deploy")

    def test_a_second_run_does_nothing(self):
        self.run_it("--yes-deploy")
        before, said = self.state(), len(self.commands())
        code, out = self.run_it("--yes-deploy")
        self.assertEqual((code, self.state(), len(self.commands())), (0, before, said), out)
        self.assertIn("already in place", out)

    def refused(self):
        before = self.state()
        code, out = self.run_it("--yes-deploy")
        self.assertEqual(code, 1, out)
        self.assertIn("Nothing was changed.", out)
        self.assertEqual((self.state(), self.commands()), (before, []))

    def test_refuses_an_unknown_live_file(self):
        for name in [r[0] for r in table("FILES")] + [r[0] for r in table("SAME")]:
            p = self.live / name
            kept = p.read_bytes() if p.exists() else None
            p.write_text("someone else's change\n")
            self.refused()
            p.unlink() if kept is None else p.write_bytes(kept)

    def test_refuses_a_missing_live_file(self):
        (self.live / next(r[0] for r in table("FILES") if r[3] != "missing")).unlink()
        self.refused()

    def test_refuses_a_damaged_new_file(self):
        with open(self.script.parent / table("FILES")[-1][1], "a") as f:
            f.write("#\n")
        self.refused()

    def test_refuses_without_the_way_back(self):
        if self.back:
            (self.back / table("BACK_FILES")[0][0]).write_text("the plain old code\n")
            self.refused()

    def test_a_service_that_does_not_answer(self):
        self.stub("curl", "exit 22")
        code, out = self.run_it("--yes-deploy")
        self.assertEqual(code, 1, out)
        self.assertIn("IT DID NOT FINISH", out)
        self.assertIn("run exactly this", out)

    def test_a_restart_that_fails(self):
        self.stub("systemctl", "exit 1")
        code, out = self.run_it("--yes-deploy")
        self.assertNotEqual(code, 0, out)
        self.assertIn("run exactly this", out)


if __name__ == "__main__":
    unittest.main()
