"""Run the standalone online backup against disposable SQLite databases."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from highschoolphysics import daily_training_maintenance as backup
from highschoolphysics.batch_files import digest_file, Halt, locked


class OnlineBackupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="hsp-online-backup-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source.sqlite3"
        self.store = self.root / "store"
        self.store.mkdir(mode=0o700)
        self.logs = io.StringIO()
        stderr = redirect_stderr(self.logs)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)
        with backup.database(self.source, "rwc") as conn:
            conn.executescript("""
                pragma page_size=4096;
                create table assessment_sessions(id integer primary key, payload blob);
                create table child(id integer references assessment_sessions);
                with recursive ids(i) as (
                    values(1) union all select i+1 from ids where i<640
                ) insert into assessment_sessions select i, zeroblob(3600) from ids;
                insert into child values (1);
            """)
        self.manager = backup.Maintenance(self.source, self.store)
        env = patch.dict(os.environ, {"HSP_BACKUP_RATE_MIB_S": "1000",
                                      "HSP_BACKUP_COPY_SECONDS": "10",
                                      "HSP_BACKUP_STALL_SECONDS": "5"})
        env.start()
        self.addCleanup(env.stop)

    def events(self, stage, event):
        return [row for line in self.logs.getvalue().splitlines() if line.startswith("{")
                for row in [json.loads(line)] if row["stage"] == stage and row["event"] == event]

    def assert_no_partial(self, day):
        self.assertFalse(list(self.store.glob(".copy-*")))
        self.assertFalse(list(self.store.glob(".pending-*")))
        self.assertFalse(list(self.store.glob(f"daily-{day}.*")))

    def test_standalone_cli_real_rate_manifest_and_read_only_restore(self):
        package = self.root / "package" / "highschoolphysics"
        package.mkdir(parents=True)
        for file in ("__init__.py", "batch_files.py", "daily_training_maintenance.py",
                     "learning_graph_storage.py", "response_media.py"):
            shutil.copyfile(Path(backup.__file__).parent / file, package / file)
        command = [sys.executable, "-B", "-S", "-m", "highschoolphysics.daily_training_maintenance"]
        env = dict(os.environ, HSP_BACKUP_RATE_MIB_S="4", PYTHONPATH="")

        def cli(*args):
            result = subprocess.run(command + list(args), cwd=package.parent, env=env,
                                    check=True, capture_output=True, text=True, timeout=15)
            return json.loads(result.stdout), [json.loads(line) for line in result.stderr.splitlines()]

        with locked(self.store):
            blocked = subprocess.run(command + ["--db", str(self.source), "--store", str(self.store), "backup"],
                                     cwd=package.parent, env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(blocked.returncode, 2)
            self.assertIn("runner_already_active", blocked.stderr)
        result, rows = cli("--db", str(self.source), "--store", str(self.store), "backup", "--date", "2026-12-21")
        point = Path(result["backup"])
        self.assertTrue(result["verified"] and result["retained"])
        self.assertEqual({row["stage"] for row in rows if row["event"] == "done"},
                         {"open", "copy", "finalize_journal", "integrity_check", "sha256", "media", "manifest"})
        copy = next(row for row in rows if row["stage"] == "copy" and row["event"] == "done")
        # A final step is allowed to complete immediately, leaving a one-step burst.
        self.assertGreaterEqual(copy["stage_elapsed_s"], (point.stat().st_size / backup.MIB - .5) / 4 - .005)
        self.assertGreater(copy["mib_s"], 0)
        self.assertEqual(copy["remaining"], 0)
        record = json.loads(point.with_suffix(".json").read_text())
        self.assertEqual(record, dict(kind="daily", file=point.name,
                                      owner=self.manager.owner, sha256=digest_file(point)))
        self.assertEqual(point.stat().st_mode & 0o777, 0o600)
        dest = self.root / "restore"
        dest.mkdir(mode=0o700)
        out = dest / "school.sqlite3"
        result, _ = cli("--store", str(self.store), "restore", "--from", point.name, "--output", str(out))
        self.assertTrue(result["verified"])
        with backup.database(out) as conn:
            self.assertEqual(conn.execute("pragma integrity_check").fetchall(), [("ok",)])
            self.assertEqual(conn.execute("pragma foreign_key_check").fetchall(), [])
            self.assertEqual(conn.execute("pragma journal_mode").fetchone(), ("delete",))
            self.assertEqual(conn.execute("select count(*) from assessment_sessions").fetchone(), (640,))
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                conn.execute("delete from assessment_sessions")
        self.assertEqual(list(dest.iterdir()), [out])

    def test_done_after_copy_deadline_and_native_fatal_priority(self):
        original = backup.CopyProgress.__call__

        def late_done(progress, status, remaining, total):
            if status == backup.SQLITE_DONE:
                progress.started -= 20
            original(progress, status, remaining, total)

        with patch.object(backup.CopyProgress, "__call__", late_done):
            self.assertTrue(self.manager.backup("2026-12-21")["verified"])
        self.assertGreater(self.events("copy", "done")[-1]["stage_elapsed_s"], 10)
        run = backup.BackupRun()
        for code in (backup.SQLITE_DONE, backup.SQLITE_OK):
            progress = backup.CopyProgress(run, 4096)
            progress.started -= 20
            progress(code, 0, 100)
        progress = backup.CopyProgress(run, 4096)
        progress.started -= 20
        progress(266, 0, 100)  # SQLITE_IOERR_READ extended result code
        error = self.events("copy", "sqlite_error")[-1]
        self.assertEqual((error["sqlite_status"], error["sqlite_status_name"]), (266, "IOERR"))

    def test_wal_writer_restarts_until_no_net_progress_deadline(self):
        original = backup.CopyProgress.__call__
        with backup.database(self.source, "rw") as writer:
            self.assertEqual(writer.execute("pragma journal_mode=wal").fetchone(), ("wal",))

            def write_between_steps(progress, status, remaining, total):
                original(progress, status, remaining, total)
                if status == backup.SQLITE_OK:
                    # Update actual bytes, so each transaction advances the WAL.
                    writer.execute("update assessment_sessions set payload=randomblob(3600) where id=1")
                    writer.commit()

            with patch.object(backup.CopyProgress, "__call__", write_between_steps), patch.dict(
                    os.environ, {"HSP_BACKUP_STALL_SECONDS": ".15", "HSP_BACKUP_RATE_MIB_S": "50"}):
                with self.assertRaisesRegex(Halt, "backup_stalled_no_net_progress"):
                    self.manager.backup("2026-12-21")
        event = self.events("copy", "error")[-1]
        self.assertEqual(event["sqlite_status"], 0)
        self.assertEqual(event["remaining"], event["min_remaining"])
        self.assertGreater(event["recopy_steps"], 2)
        self.assertEqual(event["busy"], 0)
        self.assertGreaterEqual(event["no_net_progress_s"], .15)
        self.assertLess(event["no_net_progress_s"], .50)
        self.assert_no_partial("2026-12-21")

    def test_rollback_exclusive_lock_reports_busy_and_locked_is_counted(self):
        with backup.database(self.source, "rw") as writer:
            writer.execute("begin exclusive")
            with patch.dict(os.environ, {"HSP_BACKUP_STALL_SECONDS": ".13"}):
                with self.assertRaisesRegex(Halt, "backup_busy_timeout: sqlite_status=5"):
                    self.manager.backup("2026-12-21")
        row = self.events("copy", "error")[-1]
        self.assertGreaterEqual(row["busy"], 2)
        self.assertEqual(row["sqlite_status_name"], "BUSY")
        self.assertIsNone(row["remaining"])
        progress = backup.CopyProgress(backup.BackupRun(), 4096)
        progress.last_net -= 6
        with self.assertRaisesRegex(Halt, "sqlite_status=6"):
            progress(backup.SQLITE_LOCKED, 0, 0)
        self.assertEqual(self.events("copy", "error")[-1]["locked"], 1)
        self.assert_no_partial("2026-12-21")

    def test_slow_steps_with_net_progress_can_pass_or_exceed_total_budget(self):
        original = backup.CopyProgress.__call__

        def slow_step(progress, status, remaining, total):
            time.sleep(.025)
            original(progress, status, remaining, total)

        with patch.object(backup.CopyProgress, "__call__", slow_step), patch.dict(
                os.environ, {"HSP_BACKUP_COPY_SECONDS": ".8", "HSP_BACKUP_STALL_SECONDS": ".12"}):
            self.assertTrue(self.manager.backup("2026-12-20")["verified"])
            with patch.dict(os.environ, {"HSP_BACKUP_COPY_SECONDS": ".09"}):
                with self.assertRaisesRegex(Halt, r"backup_copy_timeout.*remaining=[1-9]\d*"):
                    self.manager.backup("2026-12-21")
        row = self.events("copy", "error")[-1]
        self.assertLess(row["remaining"], row["total_pages"] - backup.COPY_PAGES)
        self.assert_no_partial("2026-12-21")

    def test_interrupt_or_phase_timeout_keeps_old_points_and_cannot_rotate(self):
        for day in ("2026-12-16", "2026-12-17"):
            self.manager.backup(day)
        original = {p.name: (digest_file(p), p.stat().st_mtime_ns, p.stat().st_ino)
                    for p in self.store.glob("daily-*")}
        with patch.object(backup.CopyProgress, "__call__", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.manager.backup("2026-12-21", rotate=True)
        self.assert_no_partial("2026-12-21")
        for stage in ("open", "finalize_journal", "integrity_check", "sha256", "manifest"):
            with self.subTest(stage=stage), patch.dict(os.environ, {f"HSP_BACKUP_{stage.upper()}_SECONDS": "1e-12"}):
                with self.assertRaisesRegex(Halt, f"backup_{stage}_timeout"):
                    self.manager.backup("2026-12-21", rotate=True)
                self.assert_no_partial("2026-12-21")
        with patch.object(self.manager, "restore", side_effect=Halt("restore failed")):
            with self.assertRaisesRegex(Halt, "restore failed"):
                self.manager.backup("2026-12-21", rotate=True)
        self.assertTrue((self.store / "daily-2026-12-21.json").is_file())
        self.assertFalse(list(self.store.glob(".pending-*")))
        for name, state in original.items():
            p = self.store / name
            self.assertEqual((digest_file(p), p.stat().st_mtime_ns, p.stat().st_ino), state)
