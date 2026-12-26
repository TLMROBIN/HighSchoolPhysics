"""Destructive crash rehearsal only on disposable synthetic files."""
from contextlib import closing, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from highschoolphysics import diagnosis, learning_graph as graph, learning_graph_storage as storage
from highschoolphysics.batch_files import Halt, atomic_json, digest_file, locked, sync_directory
from highschoolphysics.daily_training_maintenance import Maintenance
from highschoolphysics.db import connect, initialize_database
from highschoolphysics.repository import PhysicsRepository
from scripts import hsp_graph_storage as tool
from tests import test_diagnosis, test_learning_graph
from tests.http_support import LivePhysicsServer


def stamp(path):
    tool.closed(path)
    return [*tool.identity(path)[1:], digest_file(path)]


class Rehearsal(unittest.TestCase):
    def tool(self, command, source, target, version=None):
        args = [sys.executable, "-B", tool.__file__, command, "--source", source,
                "--target", target, "--reserve-bytes", "0"]
        if version:
            args.extend(["--version", str(version)])
        process = subprocess.run(args, capture_output=True, text=True, timeout=60)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        return json.loads(process.stdout)

    def cutover(self, root, version):
        active, saved, new = root/"active", root/"saved", root/"new"
        gate = root/"active.graph-pending"
        record = dict(old=stamp(active), new=stamp(new), stage="PREPARED")
        atomic_json(gate, record, exclusive=True)
        # Exit between a rename and its journal update, once on either side.
        for index, (source, dest, tag) in enumerate(((active, saved, "OLD_SAVED"),
                                                    (new, active, "NEW_INSTALLED"))):
            self.assertFalse(dest.exists())
            if index == version-19:
                crash = subprocess.run([sys.executable, "-B", "-c",
                    "import sys,os;os.rename(*sys.argv[1:]);os._exit(73)", source, dest])
                self.assertEqual(crash.returncode, 73)
                self.assertEqual(json.loads(gate.read_text()), record)
            else:
                source.rename(dest)
            sync_directory(root)
            with self.assertRaises(RuntimeError):
                connect(active)
            self.assertEqual(stamp(saved), record["old"])
            self.assertEqual(stamp(new if index == 0 else active), record["new"])
            record["stage"] = tag
            atomic_json(gate, record)
        self.tool("verify", saved, active)
        record["stage"] = "OPENED"
        atomic_json(root/"phases.json", record)
        gate.unlink()
        sync_directory(root)

    def snapshot(self, active, store, output):
        store.mkdir(mode=0o700)
        with locked(store), redirect_stderr(io.StringIO()):
            point = Maintenance(active, store).backup("2026-12-23")
            Maintenance(None, store).restore(Path(point["backup"]).name, output)
        # Backup opens the source read-only and can leave WAL sidecars. Quiesce
        # only this disposable source through SQLite before the offline tool.
        with closing(connect(active)) as c:
            self.assertEqual(tuple(c.execute("pragma wal_checkpoint(truncate)").fetchone()), (0, 0, 0))
        with tool.readonly(active) as src, tool.readonly(output) as dst:
            self.assertEqual(tool.inventory(src), tool.inventory(dst))
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def exercise(self, root, version):
        active = root/"active"
        case = test_learning_graph.LearningGraphTests()
        case.setUp()
        with closing(case.c), closing(connect(active)) as dst:
            for n in range(9):
                case.save("审核 " + str(n))
            case.c.backup(dst)
        self.snapshot(active, root/"old-store", root/"old-restore")
        start = time.monotonic()
        result = self.tool("build", active, root/"new", version)
        self.assertEqual(result["releases"], 9)
        self.cutover(root, version)
        self.assertRaises(Halt, Maintenance, active, root/"old-store")
        with LivePhysicsServer(active, seed=False) as server:
            self.assertEqual(200, server.request("GET", "/readyz")[0])
            marker = root/"active.graph-pending"
            marker.touch()
            try:
                self.assertEqual(503, server.request("GET", "/readyz")[0])
            finally:
                marker.unlink()
            for username, password, path, status in (
                    ("stu_1001", "student123", "/app?module=graph", 200),
                    ("stu_1001", "student123", "/teacher?module=graph", 403),
                    ("teacher_li", "teacher123", "/teacher?module=graph", 200)):
                code, cookie, _ = server.login(username, password)
                self.assertEqual(303, code)
                self.assertEqual(status, server.request("GET", path, headers={"Cookie": cookie})[0])
            _, cookie, _ = server.login("admin", "admin123")
            code, headers, payload = server.request("GET", "/backup/download", headers={"Cookie": cookie})
            self.assertEqual(200, code)
            self.assertEqual("chunked", headers["Transfer-Encoding"])
            exported = json.loads(payload)
            self.assertEqual("highschoolphysics-backup-v2", exported["_metadata"]["format"])
            self.assertEqual(9, len(exported[storage.TABLE]))
            self.assertEqual(set(storage.COLUMNS), set(exported[storage.TABLE][-1]))
            self.assertNotIn("learning_graph_heads", exported)
            for excluded in ("exam_assets", "response_import_batches", "response_evidence", "document_files"):
                self.assertNotIn(excluded, exported)
            self.assertTrue(all(u["password_hash"] == "<redacted>" for u in exported["users"]))
        with closing(connect(active)) as c:
            case.c = c
            case.repo = repo = PhysicsRepository(c)
            state = diagnosis.api(repo, case.user, "diagnosis-start",
                                  dict(case.p, protocol_version=1, mode="deep"))["state"]
            diagnosis.api(repo, case.user, "diagnosis-event", dict(case.p, protocol_version=1,
                          session_id=state["session_id"], cursor=0, event="answer", answer=0, request_key="one"))
            case.save("切后审核")
            with c:
                diagnosis.store_card(repo, case.w["question_id"], {"fixture": True},
                                     test_diagnosis.card(), "model:synthetic")
                repo.audit("user-admin", "cutover_test", "graph")
            self.assertEqual(11, storage.verify(c))
            self.assertEqual("审核 8", graph.session_card(c, c.execute("select * from diagnostic_sessions").fetchone())["title"])
        self.snapshot(active, root/"new-store", root/"new-restore")
        rollback = root/"rollback"
        back = self.tool("reverse", active, rollback)
        self.tool("verify", active, rollback)
        with closing(connect(rollback)) as c:
            initialize_database(c)
            self.assertEqual(18, storage.schema_version(c))
            self.assertEqual(11, storage.verify(c))
            self.assertEqual("model-candidate", graph.latest(c, case.user["school_id"])[0]["source"])
            self.assertEqual(1, c.execute("select count(*) from diagnostic_events").fetchone()[0])
            self.assertEqual(1, c.execute("select count(*) from audit_events where action='cutover_test'").fetchone()[0])
        self.snapshot(rollback, root/"reverse-store", root/"reverse-restore")
        if os.getenv("HSP_REHEARSAL_REPORT"):
            print(json.dumps(dict(version=version, total_s=time.monotonic()-start,
                build_s=result["elapsed_s"], reverse_s=back["elapsed_s"],
                sizes=[result["source"]["allocated_bytes"], result["allocated_bytes"], back["allocated_bytes"]],
                peak=[result["peak_allocated"], back["peak_allocated"]],
                coexist=sum(p.stat().st_blocks * 512 for p in root.rglob("*") if p.is_file()))))

    def test_application_backup_crash_and_reverse(self):
        for version in (19, 20):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as work:
                root = Path(work).resolve()
                with locked(root):
                    self.exercise(root, version)
