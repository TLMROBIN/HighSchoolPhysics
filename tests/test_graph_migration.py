"""Small closed, synthetic files only. No application startup or network."""
from argparse import Namespace
from contextlib import closing, redirect_stderr
from http.client import HTTPResponse, IncompleteRead
import io
import json
import os
from pathlib import Path
import random
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from highschoolphysics import backup, daily_training_maintenance as maintenance
from highschoolphysics import learning_graph_storage as storage
from highschoolphysics.batch_files import Halt, digest_file, locked
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.repository import PhysicsRepository
from highschoolphysics.server import PhysicsHandler
from scripts import hsp_graph_storage as tool


def database(path):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute("pragma foreign_keys=on")
    return closing(c)


def release(school, version):
    body = random.Random(123).randbytes(9000).hex()
    return dict(id=f"gr-{school}-{version}", school_id=school, version=version,
                graph_json=' {"z":"🌏\\u4e00", "x":1.20e-3,"data":"' + body + '","n":' + str(version) + '}\n',
                author_id=None if version % 2 else "teacher", source="teacher-reviewed", created_at="T")


def initialize(c, version=18):
    c.executescript("""
        pragma user_version=11;
        pragma application_id=23;
        create table schools(id text primary key);
        create table users(id text primary key, password_hash text, must_change_password integer);
        create table assessment_sessions(id text primary key);
        create table app_schema_migrations(feature text primary key, version integer, applied_at text);
        insert into app_schema_migrations values('shared_learning_goals',22,'then');
        create table diagnostic_sessions(id text, school_id text, graph_release_id text,
                                         effective_card_json text, graph_mapping_json text);
    """)
    storage.create_schema(c, version)
    c.execute("insert into app_schema_migrations values('connected_learning_graph',?,'T')", (version,))
    c.executescript("""
        create trigger graph_release_no_update before update on learning_graph_releases
            begin select raise(abort,'immutable'); end;
    """)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "source.db"
        self.target = self.root / "new.db"
        with database(self.source) as c:
            c.execute("pragma journal_mode=wal")
            initialize(c)
            c.executescript("""
                insert into schools values ('B'),('A');
                insert into users(id) values ('teacher');
                create table events(at text, value, n real);
                insert into events(rowid,at,value,n) values(-7,'T',x'00ff',1.25),(99,'T',null,2),(4,'T','2',0);
                create index by_time on events(at);
                create view ordered as select rowid,at from events order by at,rowid;
                create table counter(id integer primary key autoincrement);
                insert into counter values(8),(211);
                delete from counter where id=211;
                create trigger new_event after insert on events begin insert into counter values(null); end;
                insert into diagnostic_sessions values('s','B','gr-B-4',' {} ',null);
            """)
            for n in range(1, 11):
                storage.insert_release(c, release("A", n), rowid=100-n)
                if n != 3:
                    storage.insert_release(c, release("B", n), rowid=-n)
            c.commit()

    def run_tool(self, command="build", version=None, **kw):
        opts = dict(command=command, source=self.source, target=self.target, pending=None,
                    version=version, reserve_bytes=0, peak_bytes=0)
        return tool.run(Namespace(**{**opts, **kw}))

    def test_roundtrip_and_post_cutover_writes(self):
        before = digest_file(self.source)
        for version in (19, 20):
            with self.subTest(version=version):
                self.target = self.root / str(version)
                out = self.run_tool(version=version)
                self.assertEqual(out["releases"], 19)
                self.assertNotIn("gr-A", json.dumps(out))
                self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
                proof = Path(str(self.target) + ".graph.json")
                self.assertEqual(proof.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(proof.read_text())["acceptance"]["sha256"], digest_file(self.target))
                self.assertEqual(self.run_tool("verify")["version"], version)
                with self.assertRaises(Halt):
                    self.run_tool()
                with database(self.target) as c:
                    self.assertEqual(c.execute("select seq from sqlite_sequence").fetchone()[0], 211)
                    self.assertEqual([r[0] for r in c.execute("select * from ordered")], [-7, 4, 99])
                    if version == 20:
                        self.assertTrue(c.execute("select 1 from learning_graph_releases where codec='delta-v1'").fetchone())
                    c.execute("insert into events values ('T',1,3.0)")
                    storage.insert_release(c, release("A", 11), policy="raw")
                    c.commit()
                with self.assertRaises(Halt):
                    self.run_tool("verify")
                back = self.root / f"back{version}"
                self.run_tool("reverse", source=self.target, target=back)
                self.run_tool("verify", source=self.target, target=back)
                with database(back) as c:
                    self.assertEqual(storage.schema_version(c), 18)
                    self.assertEqual(storage.get_release(c, "A", "gr-A-11"), release("A", 11))
                    self.assertEqual(c.execute("select max(id) from counter").fetchone()[0], 212)
                    with self.assertRaises(sqlite3.IntegrityError):
                        c.execute("update learning_graph_releases set version=500")
        self.assertEqual(digest_file(self.source), before)
        self.assertFalse(Path(str(self.source) + "-wal").exists())

    def interrupt(self, after):
        save = tool.save

        def stop(dst, state, budget):
            save(dst, state, budget)
            if after(state):
                raise KeyboardInterrupt

        with patch.object(tool, "save", stop), self.assertRaises(KeyboardInterrupt):
            self.run_tool(version=20)
        with self.assertRaises(RuntimeError):
            connect(self.target)
        with database(self.target) as c, self.assertRaises(storage.GraphStorageError):
            storage.preflight(c)

    def test_resume_rechecks_prefix_and_restores_sequences(self):
        for i, stop in enumerate((lambda s: tool.FEATURES in s["done"],
                                  lambda s: s["done"].get(tool.GRAPH, [0])[0] == 8,
                                  lambda s: "counter" in s["done"],
                                  lambda s: s["ready"])):
            self.target = self.root / f"partial{i}"
            self.interrupt(stop)
            self.assertEqual(self.run_tool("resume")["releases"], 19)
            with self.assertRaises(Halt):
                self.run_tool("resume")

    def test_resume_before_and_after_manifest_acceptance(self):
        for written in (False, True):
            self.target = self.root / f"sealing-{written}"
            original = tool.atomic_json

            def interrupt(path, data, **kw):
                if isinstance(data, dict) and "acceptance" in data:
                    if written:
                        original(path, data, **kw)
                    raise KeyboardInterrupt
                original(path, data, **kw)

            with patch.object(tool, "atomic_json", interrupt), self.assertRaises(KeyboardInterrupt):
                self.run_tool(version=20)
            with self.assertRaises(RuntimeError):
                connect(self.target)
            self.assertEqual(self.run_tool("resume")["releases"], 19)
            self.assertEqual(self.run_tool("verify")["version"], 20)
            with self.assertRaises(Halt):
                self.run_tool("resume")

    def test_byte_budget_stops_before_crossing(self):
        with patch.object(tool, "BATCH_BYTES", 20000):
            self.interrupt(lambda s: tool.GRAPH in s["done"])
        with database(self.target) as c:
            self.assertEqual(storage.verify(c), 1)
        self.run_tool("resume")

    def test_stream_holds_one_wal_snapshot_and_exports_no_physical_graph_columns(self):
        self.run_tool(version=20)
        with database(self.target) as c, database(self.target) as writer:
            with backup.snapshot(c):
                parts = backup.iter_json(c)
                first = next(parts)
                storage.insert_release(writer, release("A", 11))
                writer.commit()
                data = json.loads(first + b"".join(parts))
            self.assertFalse(c.in_transaction)
            self.assertEqual(storage.verify(c), 20)
        self.assertEqual(len(data[tool.GRAPH]), 19)
        self.assertEqual(data[tool.GRAPH][0], release("A", 1))
        self.assertNotIn(tool.HEADS, data)
        with database(":memory:") as restored:
            initialize(restored)
            backup.restore_backup(restored, data)
            self.assertEqual(storage.verify(restored), 19)
            self.assertEqual(storage.get_release(restored, "A", "gr-A-8"), release("A", 8))

    def test_refuse_drift_and_conflicts(self):
        self.interrupt(lambda s: "events" in s["done"])
        with self.assertRaises(Halt):
            self.run_tool("resume", version=19)
        with database(self.target) as c:
            c.execute("update events set value=x'01' where rowid=-7")
            c.commit()
        with self.assertRaisesRegex(Halt, "target_row"):
            self.run_tool("resume")
        with database(self.source) as c:
            c.execute("insert into events values('later',1,2.0)")
            c.commit()
        with self.assertRaisesRegex(Halt, "source"):
            self.run_tool("resume")

    def test_refuse_unsafe_files_and_unsupported_schema(self):
        with self.assertRaisesRegex(Halt, "insufficient_disk"):
            self.run_tool(reserve_bytes=2**62)
        self.assertFalse(self.target.exists())
        with self.assertRaises(Halt):
            self.run_tool(target=self.source)
        self.target.symlink_to(self.source)
        with self.assertRaises(Halt):
            self.run_tool()
        self.target.unlink()
        os.link(self.source, self.target)
        with self.assertRaises(Halt):
            self.run_tool()
        self.target.unlink()
        with database(self.source) as c:
            c.execute("create table unusual(id integer primary key) without rowid")
            c.commit()
            with self.assertRaisesRegex(Halt, "not_closed"):
                self.run_tool()
        with self.assertRaisesRegex(Halt, "without_rowid"):
            self.run_tool()
        self.assertFalse(self.target.exists())

    def test_aborted_graph_batch_cannot_advance(self):
        insert = storage.insert_release

        def fail(conn, row, **kw):
            insert(conn, row, **kw)
            if row["version"] == 10:
                raise sqlite3.OperationalError("disk full")

        with patch.object(storage, "insert_release", fail), self.assertRaises(sqlite3.OperationalError):
            self.run_tool(version=20)
        with database(self.target) as c:
            self.assertEqual(storage.verify(c), 8)
        self.run_tool("resume")

    def test_managed_snapshot_and_restored_graph(self):
        self.run_tool(version=20)
        store = self.root / "store"
        store.mkdir(mode=0o700)
        with locked(store), redirect_stderr(io.StringIO()):
            manager = maintenance.Maintenance(self.target, store)
            entry = manager.backup("2026-12-01")
            with self.assertRaises(Halt):
                maintenance.Maintenance(self.source, store)
            out = self.root / "recovered"
            maintenance.Maintenance(None, store).restore(Path(entry["backup"]).name, out)
            with database(out) as c:
                self.assertEqual(storage.verify(c), 19)
                c.execute("update learning_graph_heads set raw_bytes=x'00'")
                c.commit()
                self.assertEqual(c.execute("pragma integrity_check").fetchone()[0], "ok")
            with self.assertRaises(Halt):
                maintenance.verify_copy(out)
            other = self.root / "other"
            other.mkdir(mode=0o700)
            with locked(other), self.assertRaises(Halt):
                maintenance.Maintenance(out, other).backup("2026-12-02")
            self.assertFalse(list(other.glob("daily-*")))

    def test_missing_fk_parent_rolls_back_and_unrelated_scans_are_excluded(self):
        def extra(c):
            c.executescript("""
                create table student_responses(id text primary key,
                    effective_decision_id text references response_decisions(id));
                create table response_decisions(id text primary key,
                    evidence_id text references response_evidence(id), supersedes_id text);
                create table response_evidence(id text primary key,
                    source_asset_id text references exam_assets(id), batch_id text);
                create table exam_assets(id text primary key, png blob);
            """)

        with database(self.source) as c:
            extra(c)
            c.executescript("""
                insert into exam_assets values('used',x'00FF'),('unused',x'FF');
                insert into response_evidence values('e','used',null),('e2','unused',null);
                insert into response_decisions values('d','e',null),('d2',null,'d');
                insert into student_responses values('r','d2');
            """)
            download = json.loads(b"".join(backup.iter_json(c)))
            self.assertTrue(set(backup._REQUIRED).isdisjoint(download))
            payload = backup.export_tables(c)
        self.assertEqual([r["id"] for r in payload["exam_assets"]], ["used"])
        with database(":memory:") as dst:
            initialize(dst)
            extra(dst)
            with self.assertRaisesRegex(ValueError, "foreign key"):
                backup.restore_backup(dst, download)
            with self.assertRaisesRegex(ValueError, "foreign key"):
                backup.restore_backup(dst, {**payload, "response_decisions": []})
            self.assertEqual(dst.execute("pragma foreign_keys").fetchone()[0], 1)
            self.assertEqual(storage.verify(dst), 0)
            backup.restore_backup(dst, payload)
            self.assertEqual(dst.execute("select png from exam_assets").fetchone()[0], bytes([0, 255]))

    def test_old_v2_to_all_formats_and_rollback(self):
        with database(self.source) as c:
            payload = backup.export_tables(c)
        payload[tool.GRAPH].reverse()
        expected = list(reversed(payload[tool.GRAPH]))
        for version in (18, 19, 20):
            with database(":memory:") as dst:
                initialize(dst, version)
                dst.execute("pragma foreign_keys=off")
                broken = {**payload, "diagnostic_sessions": [
                    dict(payload["diagnostic_sessions"][0], school_id="A")]}
                with self.assertRaises(storage.GraphStorageError):
                    backup.restore_backup(dst, broken)
                self.assertEqual(dst.execute("pragma foreign_keys").fetchone()[0], 0)
                self.assertEqual(storage.verify(dst), 0)
                self.assertFalse(dst.execute("select 1 from users").fetchone())
                dst.execute("pragma foreign_keys=on")
                backup.restore_backup(dst, {"tables": payload})
                again = backup.export_tables(dst)
                self.assertEqual(again[tool.GRAPH], expected)
                self.assertNotIn(tool.HEADS, again)
                self.assertEqual(dst.execute("pragma foreign_keys").fetchone()[0], 1)
                with self.assertRaises(ValueError):
                    backup.restore_backup(dst, payload)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        initialize_database(self.conn)
        seed_demo_data(self.conn)
        self.repo = PhysicsRepository(self.conn)

    def handler(self, version="HTTP/1.1"):
        h = object.__new__(PhysicsHandler)
        h.wfile = io.BytesIO()
        h.connection = Mock()
        h.command = "GET"
        h.request_version = version
        h.log_request = Mock()
        h.log_error = Mock()
        return h

    def response(self, h):
        stream = io.BytesIO(h.wfile.getvalue())
        response = HTTPResponse(Mock(makefile=lambda *a, **k: stream))
        response.begin()
        return response

    def test_stream_and_audit(self):
        for version in ("HTTP/1.1", "HTTP/1.0"):
            h = self.handler(version)
            with patch.object(backup, "export_tables", side_effect=AssertionError):
                h._send_backup(self.repo, "user-admin")
            response = self.response(h)
            self.assertEqual(response.chunked, version == "HTTP/1.1")
            self.assertIn("highschoolphysics-backup.json", response.getheader("Content-Disposition"))
            data = json.loads(response.read())
            self.assertEqual(data["_metadata"]["format"], "highschoolphysics-backup-v2")
            self.assertTrue(all(u["password_hash"] == "<redacted>" for u in data["users"]))
            self.assertEqual(data["audit_events"][-1]["action"], "backup_exported")
            self.assertFalse(self.conn.in_transaction)

    def test_disconnected_busy_timeout_and_forbidden(self):
        h = self.handler()
        h._backup_slot.acquire()
        try:
            h._send_backup(self.repo, "user-admin")
        finally:
            h._backup_slot.release()
        self.assertEqual(self.response(h).status, 503)
        h = self.handler()
        h._backup_seconds = 0
        with self.assertRaises(TimeoutError):
            h._send_backup(self.repo, "user-admin")
        self.assertFalse(self.conn.in_transaction)
        h = self.handler()
        h.path, h.db_path, h.headers = "/backup/download", ":memory:", {}
        h._current_user = lambda c: {"must_change_password": False, "role": "student"}
        h._send_error = Mock()
        h._do_GET()
        self.assertEqual(h._send_error.call_args.args[0], 403)

        def disconnect(conn):
            yield b"x" * 70000
            raise BrokenPipeError

        h = self.handler()
        with patch.object(backup, "iter_json", disconnect):
            h._send_backup(self.repo, "user-admin")
        with self.assertRaises(IncompleteRead):
            self.response(h).read()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(h.wfile.getvalue().count(b"HTTP/1."), 1)
