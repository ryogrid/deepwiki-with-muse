"""The wiki.db.b64 state sidecar (dwwm.db): the state DB is delivered
inside the repository as Base64 text; the driver restores it on open
and re-encodes it when the store closes."""

import base64
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from test_generator import make_repo

from dwwm import cli, db as dbm, tasks as taskm


def _state_dir(out: Path) -> Path:
    return out / dbm.STATE_DIR


def _decode(sidecar: Path) -> bytes:
    return base64.b64decode("".join(sidecar.read_text().split()),
                            validate=True)


class SidecarTest(unittest.TestCase):
    def test_close_writes_sidecar_matching_db_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = dbm.open_db(out)
            dbm.set_state(db, "k", "v1")
            db.close()
            sidecar = _state_dir(out) / dbm.SIDECAR_FILE
            self.assertTrue(sidecar.is_file())
            self.assertEqual(_decode(sidecar),
                             (_state_dir(out) / dbm.DB_FILE).read_bytes())

    def test_restore_when_only_sidecar_present(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = dbm.open_db(out)
            dbm.set_state(db, "marker", "carried-state")
            db.close()
            state = _state_dir(out)
            (state / dbm.DB_FILE).unlink()
            for suffix in ("-wal", "-shm"):
                p = state / (dbm.DB_FILE + suffix)
                if p.exists():
                    p.unlink()
            db = dbm.open_db(out)  # restores from the sidecar
            self.assertTrue((state / dbm.DB_FILE).is_file())
            self.assertEqual(dbm.get_state(db, "marker"), "carried-state")
            db.close()

    def test_sidecar_refreshed_when_store_closes_again(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = dbm.open_db(out)
            dbm.set_state(db, "k", "v1")
            db.close()
            sidecar = _state_dir(out) / dbm.SIDECAR_FILE
            first = sidecar.read_bytes()
            db = dbm.open_db(out)
            dbm.set_state(db, "k", "v2-with-more-state")
            db.close()
            self.assertNotEqual(sidecar.read_bytes(), first)
            self.assertEqual(_decode(sidecar),
                             (_state_dir(out) / dbm.DB_FILE).read_bytes())

    def test_both_present_db_wins_and_sidecar_is_refreshed(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            other = Path(d) / "other"
            db = dbm.open_db(out)
            dbm.set_state(db, "origin", "db")
            db.close()
            odb = dbm.open_db(other)
            dbm.set_state(odb, "origin", "sidecar")
            odb.close()
            # Plant the other store's sidecar next to this store's DB.
            sidecar = _state_dir(out) / dbm.SIDECAR_FILE
            sidecar.write_bytes(
                (_state_dir(other) / dbm.SIDECAR_FILE).read_bytes())
            db = dbm.open_db(out)
            self.assertEqual(dbm.get_state(db, "origin"), "db")
            db.close()
            # The stale sidecar was rewritten from the authoritative DB.
            self.assertEqual(_decode(sidecar),
                             (_state_dir(out) / dbm.DB_FILE).read_bytes())

    def test_corrupt_sidecar_fails_and_never_reinitialises(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            state = _state_dir(out)
            state.mkdir(parents=True)
            sidecar = state / dbm.SIDECAR_FILE
            sidecar.write_text("!!! not base64 at all !!!\n")
            with self.assertRaises(dbm.SidecarError) as cm:
                dbm.open_db(out)
            self.assertIn(dbm.SIDECAR_FILE, str(cm.exception))
            self.assertFalse((state / dbm.DB_FILE).exists())
            # Valid Base64 that is not a SQLite DB is also corruption.
            sidecar.write_text(base64.encodebytes(
                b"plain text, definitely not a database").decode())
            with self.assertRaises(dbm.SidecarError) as cm:
                dbm.open_db(out)
            self.assertIn(dbm.SIDECAR_FILE, str(cm.exception))
            self.assertFalse((state / dbm.DB_FILE).exists())

    def test_close_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = dbm.open_db(out)
            dbm.set_state(db, "k", "v")
            db.close()
            db.close()  # a second close is a no-op, not an error
            sidecar = _state_dir(out) / dbm.SIDECAR_FILE
            self.assertEqual(_decode(sidecar),
                             (_state_dir(out) / dbm.DB_FILE).read_bytes())

    def test_restore_drops_orphaned_wal_files(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = dbm.open_db(out)
            dbm.set_state(db, "marker", "carried")
            db.close()
            state = _state_dir(out)
            (state / dbm.DB_FILE).unlink()
            wal = state / (dbm.DB_FILE + "-wal")
            wal.write_bytes(b"stale-wal-from-a-previous-life")
            db = dbm.open_db(out)  # restore must not replay the orphan
            self.assertEqual(dbm.get_state(db, "marker"), "carried")
            db.close()
            if wal.exists():
                self.assertNotEqual(
                    wal.read_bytes(), b"stale-wal-from-a-previous-life")

    def test_readonly_reopen_does_not_rewrite_the_sidecar(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = dbm.open_db(out)
            dbm.set_state(db, "k", "v")
            db.close()
            sidecar = _state_dir(out) / dbm.SIDECAR_FILE
            # Stamp a recognisable old mtime: any rewrite replaces it.
            os.utime(sidecar, (1_000_000, 1_000_000))
            before = sidecar.stat().st_mtime_ns
            db = dbm.open_db(out)  # opened and closed without writes
            db.close()
            self.assertEqual(sidecar.stat().st_mtime_ns, before)

    def test_failed_initialisation_closes_the_connection(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            with mock.patch.object(dbm, "_migrate",
                                   side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    dbm.open_db(out)
            # The cleanup close ran — checkpoint + sidecar save —
            # instead of leaking the half-open connection.
            self.assertTrue(
                (_state_dir(out) / dbm.SIDECAR_FILE).is_file())

    def test_driver_command_saves_sidecar_on_finish(self):
        """A CLI command that opens the store (here `tasks`) leaves a
        sidecar behind when it finishes."""
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["tasks", "--out", str(out)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue()), {"tasks": []})
            sidecar = _state_dir(out) / dbm.SIDECAR_FILE
            self.assertTrue(sidecar.is_file())
            self.assertEqual(_decode(sidecar),
                             (_state_dir(out) / dbm.DB_FILE).read_bytes())


class SidecarCliTeardownTest(unittest.TestCase):
    """The CLI teardown (record the run, close the store) must run on
    every exit path — a tasks-pending stop, an early error return —
    and a sidecar-save failure there must not change the exit code."""

    def test_tasks_pending_stop_still_saves_a_valid_sidecar(self):
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["run", "--repo", str(repo),
                               "--out", str(out)])
            self.assertEqual(rc, taskm.EXIT_PENDING)
            self.assertIn('"tasks-pending"', buf.getvalue())
            sidecar = _state_dir(out) / dbm.SIDECAR_FILE
            self.assertTrue(sidecar.is_file())
            self.assertEqual(_decode(sidecar),
                             (_state_dir(out) / dbm.DB_FILE).read_bytes())

    def test_early_error_return_still_saves_a_valid_sidecar(self):
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            with redirect_stdout(io.StringIO()), \
                    redirect_stderr(io.StringIO()):
                rc = cli.main(["scan", "--repo", str(repo), "--out",
                               str(out), "--at", "no-such-ref"])
            self.assertEqual(rc, 2)
            sidecar = _state_dir(out) / dbm.SIDECAR_FILE
            self.assertTrue(sidecar.is_file())
            self.assertEqual(_decode(sidecar),
                             (_state_dir(out) / dbm.DB_FILE).read_bytes())

    def test_sidecar_save_failure_keeps_the_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = dbm.open_db(out)
            db.close()
            sidecar = _state_dir(out) / dbm.SIDECAR_FILE
            sidecar.unlink()
            sidecar.mkdir()  # the save cannot replace a directory
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = cli.main(["tasks", "--out", str(out)])
            self.assertEqual(rc, 0)
            self.assertIn("warning", err.getvalue())


if __name__ == "__main__":
    unittest.main()
