"""Synthetic receiver conformance check with lost replies and a restart."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
import runpy
import sqlite3
import tempfile

apply_once = runpy.run_path(str(Path(__file__).resolve().parents[1] / "recipes/webhook_receipts.py"))["apply_once"]


def check():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fixture.sqlite"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE effects(n INTEGER)")
        def add(c):
            c.execute("INSERT INTO effects VALUES(1)")
        def fail(c):
            add(c)
            raise RuntimeError("simulated interruption")
        try:
            apply_once(db, "first", "test", b"fixture", fail)
        except RuntimeError:
            pass
        else:
            raise AssertionError("failed write accepted")
        assert apply_once(db, "first", "test", b"fixture", add)
        db.close()  # receiver committed, app never saw the success
        db = sqlite3.connect(path)
        assert not apply_once(db, "first", "test", b"fixture", add)
        assert apply_once(db, "second", "test", b"fixture", add)
        try:
            apply_once(db, "first", "test", b"changed", add)
        except ValueError:
            pass
        else:
            raise AssertionError("conflicting delivery accepted")
        assert db.execute("SELECT COUNT(*) FROM effects").fetchone() == (2,)
        db.execute("CREATE TABLE workouts(id TEXT PRIMARY KEY, meters INTEGER)")
        db.close()

        # Several workers can receive the same delivery before any returns.
        # A changed batch has its own key and still needs row-level upserts.
        def update(meters):
            def save(connection):
                connection.execute(
                    "INSERT INTO workouts VALUES ('ride', ?) ON CONFLICT(id) DO UPDATE SET meters=excluded.meters",
                    (meters,),
                )
            return save

        together = Barrier(6, timeout=15)
        def retry(_):
            with closing(sqlite3.connect(path, timeout=15)) as worker:
                together.wait()
                return apply_once(worker, "first", "ride-v1", b"ride,19700", update(19700))

        with ThreadPoolExecutor(max_workers=together.parties) as pool:
            accepted = list(pool.map(retry, range(together.parties)))
        assert accepted.count(True) == 1 and accepted.count(False) == 5
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT * FROM workouts").fetchall() == [("ride", 19700)]
            assert apply_once(db, "first", "ride-v2", b"ride,20800", update(20800))
            assert not apply_once(db, "first", "ride-v1", b"ride,19700", update(19700))
            assert db.execute("SELECT * FROM workouts").fetchall() == [("ride", 20800)]
    print("PASS webhook receiver rollback, lost reply, restart, conflict and destination isolation")
    print("PASS six concurrent retries, one committed write and a later edit protected from delayed replay")


if __name__ == "__main__":
    check()
