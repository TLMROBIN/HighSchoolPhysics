import base64
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from highschoolphysics import daily_training_maintenance as backup
from highschoolphysics import learning, response_media as media, response_scans
from highschoolphysics import response_workflow as workflow
from highschoolphysics.batch_files import Halt, digest_file, locked
from highschoolphysics.daily_training_rollback import journal, rollback
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.errors import PermissionDenied
from highschoolphysics.exam_import import get_asset
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer


class ResponseMediaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="hsp-response-media-")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.db = self.directory / "fixture.sqlite3"
        self.conn = connect(self.db)
        self.addCleanup(self.conn.close)
        initialize_database(self.conn)
        seed_demo_data(self.conn)
        learning.migrate(self.conn)
        self.repo = PhysicsRepository(self.conn)
        self.admin = dict(self.conn.execute("select * from users where role='admin'").fetchone())
        self.student = dict(self.conn.execute("select * from users where id='stu-1001'").fetchone())
        paper = self.repo.assemble_paper(
            self.admin["id"], "fixture", "fixture", [{"question_id": "q-newton-1", "points": 1}],
        )["paper"]["id"]
        self.aid = self.repo.create_assessment_from_paper(
            self.admin["id"], paper, "class-physics-1", "fixture", "", "高二", "",
        )["id"]
        self.class_name = self.conn.execute("select name from class_groups where id='class-physics-1'").fetchone()[0]
        self.conn.execute("update assessment_sessions set scope_json=? where id=?",
                          (json.dumps({"class_names": [self.class_name]}), self.aid))
        self.conn.commit()
        image = io.BytesIO()
        Image.new("RGB", (256, 256), "white").save(image, format="PNG", compress_level=0)
        self.png = image.getvalue()
        self.image = base64.b64encode(self.png).decode()
        self.media_root = media.root_for_db(self.db)
        self.env = patch.dict(os.environ, {"HSP_RESPONSE_MEDIA_EXTERNAL": "0", "HSP_BACKUP_RATE_MIB_S": "1000"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def save_card(self, front=None, back=None):
        return workflow.unmatched_cards(self.repo, self.admin, dict(
            operation="save", assessment_id=self.aid, request_key="fixture-card", cards=[dict(
                card_key="pair", class_name=self.class_name, source_file="fixture.pdf", front_page=1,
                back_page=2, records=[{"number": 1, "answer": "B"}],
                front_image_base64=front or self.image, back_image_base64=back or self.image)]))["card_ids"][0]

    def queue(self, key="fixture-scan", image=None):
        with patch.object(response_scans, "model_provider", return_value={"id": "test-provider"}):
            return response_scans.api(self.repo, self.admin, "scan", dict(
                assessment_id=self.aid, request_key=key,
                files=[{"name": "fixture.png", "data": image or self.image}]))["job_id"]

    def add_asset(self, name, value):
        self.conn.execute(
            "insert into exam_assets(id,school_id,assessment_id,student_id,png) values(?,?,?,?,?)",
            (name, self.admin["school_id"], self.aid, self.student["id"], value),
        )

    def stored_files(self, job):
        return self.conn.execute("select files_json from response_scan_jobs where id=?", (job,)).fetchone()[0]

    def manager(self):
        store = self.directory / "backups"
        store.mkdir(mode=0o700)
        return backup.Maintenance(self.db, store)

    def test_api_deduplicates_scan_and_card_and_retains_auth_and_original_bytes(self):
        with patch.dict(os.environ, HSP_RESPONSE_MEDIA_EXTERNAL="1"):
            card = self.save_card()
            self.assertEqual(self.save_card(), card)
            job = self.queue()
            self.assertEqual(self.queue(), job)
        ref = media.reference(self.png)
        self.assertEqual(media.snapshot_references(self.conn), {ref})
        stored, raw = media.load_object(self.media_root, ref)
        self.assertEqual(raw, self.png)
        self.assertEqual(stored[:1], b"z")
        self.assertLess(len(stored), len(raw))
        random_bytes = os.urandom(16384)
        self.assertEqual(media.pack(random_bytes), b"r" + random_bytes)
        obj = media.object_path(self.media_root, ref)
        self.assertEqual(obj.stat().st_mode & 0o777, 0o600)
        self.assertEqual(obj.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(workflow.unmatched_card_image(self.repo, self.admin, card, "front"), (self.png, "image/png"))
        with self.assertRaises(PermissionDenied):
            workflow.unmatched_card_image(self.repo, self.student, card, "front")
        files = json.loads(self.stored_files(job))
        pages = response_scans._pages(files, self.directory, media_root=self.media_root)
        with Image.open(pages[0]) as page:
            self.assertEqual(page.size, (256, 256))
        self.add_asset("card-fixture", ref)
        self.conn.commit()
        self.assertEqual(get_asset(self.repo, self.admin["id"], "card-fixture"), self.png)
        with self.assertRaises(PermissionDenied):
            get_asset(self.repo, self.student["id"], "card-fixture")
        workflow.delete_unmatched_card(self.repo, self.admin, {"card_id": card, "confirm": True})
        audit = self.conn.execute(
            "select detail_json from audit_events where action='unmatched_answer_card_deleted'"
        ).fetchone()[0]
        self.assertEqual(json.loads(audit)["image_sha256"], {side: media.key_for(ref) for side in ("front", "back")})
        self.assertTrue(obj.is_file())

    def test_failed_card_write_rolls_back_both_faces_and_retry_reuses_object(self):
        different = base64.b64encode(self.png + b"second").decode()
        original = media.publish_object

        def fail_second(root, ref, stored):
            if ref == media.reference(self.png + b"second"):
                raise OSError("fixture disk failure")
            return original(root, ref, stored)

        with patch.dict(os.environ, HSP_RESPONSE_MEDIA_EXTERNAL="1"):
            with patch.object(media, "publish_object", side_effect=fail_second), self.assertRaises(OSError):
                self.save_card(back=different)
            self.assertEqual(self.conn.execute("select count(*) from unmatched_answer_cards").fetchone()[0], 0)
            self.assertEqual(media.snapshot_references(self.conn), set())
            obj = media.object_path(self.media_root, media.reference(self.png))
            inode = obj.stat().st_ino
            card = self.save_card(back=different)
        self.assertEqual(obj.stat().st_ino, inode)
        self.assertEqual(workflow.unmatched_card_image(self.repo, self.admin, card, "back")[0], self.png + b"second")

    def test_worker_and_http_keep_original_scan_access_private(self):
        snapshot = self.conn.execute(
            "select id from question_version_snapshots where assessment_id=?", (self.aid,),
        ).fetchone()[0]
        result = dict(records=[dict(student=self.student["student_no"], snapshot_id=snapshot,
                                    answer="B", supplied_outcome="correct", confidence=1.0)])
        with patch.dict(os.environ, HSP_RESPONSE_MEDIA_EXTERNAL="1"):
            card = self.save_card()
            job = self.queue()
            with patch.object(response_scans, "model_provider", return_value={"id": "test-provider", "secret_ciphertext": ""}), \
                    patch.object(response_scans.ProviderSecretStore, "for_connection") as secret, \
                    patch.object(PhysicsRepository, "provider_budget_status", return_value={"allowed": True}), \
                    patch.object(PhysicsRepository, "record_provider_usage"), \
                    patch("highschoolphysics.ocr.run_paddleocr", return_value=[{"text": "B"}]), \
                    patch.object(response_scans, "_vision", return_value=result):
                secret.return_value.decrypt.return_value = "fixture"
                self.assertEqual(response_scans.run_once(self.db), {"scan_job_id": job, "status": "completed"})
        asset, ref = self.conn.execute(
            "select id,png from exam_assets where assessment_id=? and student_id=?", (self.aid, self.student["id"]),
        ).fetchone()
        self.assertIsInstance(ref, str)
        converted = media.read_image(self.media_root, ref)
        self.assertNotEqual(converted, self.png)
        with LivePhysicsServer(self.db, seed=False) as server:
            login, teacher, _ = server.login("admin", "admin123")
            self.assertEqual(login, 303)
            login, student, _ = server.login("stu_1001", "student123")
            self.assertEqual(login, 303)
            for url, raw in (("/exam-media?id=" + asset, converted),
                             ("/exam-unmatched-card-media?id=" + card + "&side=back", self.png)):
                self.assertEqual(server.request("GET", url)[0], 403)
                self.assertEqual(server.request("GET", url, headers={"Cookie": student})[0], 403)
                status, headers, body = server.request("GET", url, headers={"Cookie": teacher})
                self.assertEqual((status, headers["Cache-Control"], body), (200, "private, no-store", raw))

    def test_legacy_migration_resumes_and_prior_training_undo_matches_original_content(self):
        card = self.save_card()
        job = self.queue()
        with journal(self.conn, self.admin, "fixture-journal"):
            self.add_asset("card-legacy", self.png)
            self.conn.commit()
        originals = (self.stored_files(job), self.png)
        self.assertEqual(get_asset(self.repo, self.admin["id"], "card-legacy"), self.png)
        planned = media.migrate(self.conn, self.media_root)
        self.assertEqual(planned["rows_changed"], 3)
        self.assertEqual(planned["new_objects"], 1)
        self.assertFalse(self.media_root.exists())
        self.assertEqual(self.stored_files(job), originals[0])
        first = media.migrate(self.conn, self.media_root, apply=True, limit=1)
        self.assertEqual(first["rows_changed"], 1)
        self.assertTrue(first["reached_limit"])
        self.assertEqual(rollback(self.conn, self.admin, "fixture-journal")["deltas"], 1)
        with patch.object(media, "publish_object", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.add_asset("card-other", self.png + b"other")
            self.conn.commit()
            media.migrate(self.conn, self.media_root, apply=True)
        self.assertEqual(self.conn.execute("select png from exam_assets where id='card-other'").fetchone()[0],
                         self.png + b"other")
        remaining = media.migrate(self.conn, self.media_root, apply=True)
        self.assertEqual(remaining["rows_changed"], 3)
        self.assertEqual(remaining["new_objects"], 1)
        self.assertEqual(media.migrate(self.conn, self.media_root, apply=True)["rows_changed"], 0)
        self.assertEqual(workflow.unmatched_card_image(self.repo, self.admin, card, "front")[0], self.png)
        self.assertEqual(media.migrate(self.conn, self.media_root, apply=True, inline=True)["rows_changed"], 4)
        self.assertEqual(json.loads(self.stored_files(job)), json.loads(originals[0]))
        self.assertIsInstance(self.stored_files(job), str)
        self.assertFalse(media.snapshot_references(self.conn))
        token = rollback(self.conn, self.admin, "fixture-journal")["rollback_token"]
        self.assertTrue(rollback(self.conn, self.admin, "fixture-journal", token)["rolled_back"])

    def test_incremental_backups_restore_consistent_points_and_reject_missing_media(self):
        with patch.dict(os.environ, HSP_RESPONSE_MEDIA_EXTERNAL="1"):
            card = self.save_card()
            job = self.queue()
        manager = self.manager()
        with locked(manager.root), redirect_stderr(io.StringIO()):
            first = manager.backup("2026-12-24")
            existing = media.object_path(manager.media, media.reference(self.png))
            inode = existing.stat().st_ino
            second = manager.backup("2026-12-25")
            self.assertEqual(first["media_objects"], 1)
            self.assertGreater(first["media_new_bytes"], 0)
            self.assertEqual(second["media_new_bytes"], 0)
            self.assertEqual(existing.stat().st_ino, inode)
            new = self.png + b"new"
            ref = media.write_image(self.media_root, new)
            self.add_asset("card-new", ref)
            self.conn.commit()
            self.assertEqual(manager.backup("2026-12-26")["media_objects"], 2)
            result = self.directory / "restored.sqlite3"
            restored = manager.restore("daily-2026-12-26.sqlite3", result)
            self.assertEqual(restored["media_objects"], 2)
            with backup.database(result) as conn:
                self.assertEqual(conn.execute("pragma integrity_check").fetchone(), ("ok",))
                self.assertFalse(conn.execute("pragma foreign_key_check").fetchall())
                images = conn.execute("select front_image,back_image from unmatched_answer_cards where id=?",
                                      (card,)).fetchone()
                self.assertEqual([media.read_image(media.root_for_db(result), value) for value in images],
                                 [self.png, self.png])
                stored_files = conn.execute("select files_json from response_scan_jobs where id=?", (job,)).fetchone()[0]
                self.assertEqual(media.read_scan_file(media.root_for_db(result),
                                                      json.loads(stored_files)[0]["data"]), self.png)
            renamed = existing.with_suffix(".missing")
            existing.rename(renamed)
            broken = self.directory / "broken.sqlite3"
            with self.assertRaisesRegex(Halt, "缺失"):
                manager.restore("daily-2026-12-26.sqlite3", broken)
            self.assertFalse(broken.exists())
            with self.assertRaisesRegex(Halt, "恢复点的答卷图片缺失|压缩内容无效|完整性校验失败|存储格式无效"):
                existing.write_bytes(b"rbroken")
                existing.chmod(0o600)
                manager.restore("daily-2026-12-26.sqlite3", broken)
            self.assertFalse(broken.exists())
            renamed.replace(existing)
            live_only = media.write_image(self.media_root, self.png + b"not copied")
            self.add_asset("card-live-only", live_only)
            self.conn.commit()
            media.object_path(self.media_root, live_only).rename(self.directory / "missing-source")
            saved = {Path(p["backup"]): digest_file(Path(p["backup"])) for p in (first, second)}
            with self.assertRaises(Halt):
                manager.backup("2026-12-27", rotate=True)
            self.assertFalse((manager.root / "daily-2026-12-27.json").exists())
            self.assertEqual({path: digest_file(path) for path in saved}, saved)
            self.assertEqual(manager.eligible(), [
                manager.root / "daily-2026-12-26.sqlite3", Path(second["backup"]), Path(first["backup"]),
            ])

    def test_compact_restore_reclaims_pages_without_changing_rowids_or_media(self):
        self.add_asset("card-removable-blob", self.png * 8)
        self.add_asset("card-gap-blob", self.png)
        self.conn.execute("delete from exam_assets where id='card-gap-blob'")
        self.add_asset("card-second", self.png)
        self.conn.execute("update exam_assets set rowid=1000 where id='card-second'")
        self.conn.commit()
        media.migrate(self.conn, self.media_root, apply=True)
        expected = [tuple(row) for row in self.conn.execute("select rowid,id,png from exam_assets order by rowid")]
        manager = self.manager()
        with locked(manager.root), redirect_stderr(io.StringIO()):
            point = Path(manager.backup("2026-12-26")["backup"])
            output = self.directory / "compact.sqlite3"
            manager.restore(point.name, output, compact=True)
        self.assertLess(output.stat().st_size, point.stat().st_size)
        with backup.database(output) as conn:
            self.assertEqual(conn.execute("select rowid,id,png from exam_assets order by rowid").fetchall(), expected)
            for name, original in (("card-removable-blob", self.png * 8), ("card-second", self.png)):
                ref = conn.execute("select png from exam_assets where id=?", (name,)).fetchone()[0]
                self.assertEqual(media.read_image(media.root_for_db(output), ref), original)

    def test_internal_export_preserves_original_image_and_public_export_omits_it(self):
        from highschoolphysics import backup as logical
        ref = media.write_image(self.media_root, self.png)
        self.add_asset("export-fixture", ref)
        with patch.dict(logical._REQUIRED, {"exam_assets": "select 'export-fixture'"}):
            self.assertEqual(next(logical._rows(self.conn, "exam_assets"))["png"], self.image)
            self.assertNotIn("exam_assets", logical.BACKUP_TABLES)

    def test_cutover_standalone_backup_restore_and_reverse(self):
        import shutil
        import subprocess
        import sys
        from contextlib import closing
        from tests.test_graph_cutover import Rehearsal
        from highschoolphysics import learning_graph_storage as storage
        package = self.directory / "package" / "highschoolphysics"
        package.mkdir(parents=True)
        for file in ("__init__.py", "batch_files.py", "daily_training_maintenance.py",
                     "learning_graph_storage.py", "response_media.py"):
            shutil.copyfile(Path(backup.__file__).parent / file, package / file)

        def cli(store, *args, error=None):
            proc = subprocess.run(
                [sys.executable, "-B", "-S", "-m", "highschoolphysics.daily_training_maintenance",
                 "--store", store, *args], cwd=package.parent, env=dict(os.environ, PYTHONPATH=""),
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 2 if error else 0, proc.stderr[-400:])
            if error:
                self.assertIn(error, proc.stderr)
                return
            return json.loads(proc.stdout)

        old = self.directory / "original-store"
        new = self.directory / "successor-store"
        self.conn.close()
        args = ("--db", self.db, "backup", "--date", "2026-12-24", "--rotate")
        cli(old, *args)
        old_manifest = (old / "maintenance.json").read_bytes()
        with closing(connect(self.db)) as c:
            c.execute("pragma wal_checkpoint(truncate)")
        target = self.directory / "converted"
        Rehearsal().tool("build", self.db, target, 20)
        self.db.rename(self.directory / "original")
        target.rename(self.db)
        cli(old, *args, error="已绑定其他主库")
        cli(new, *args, "--expect-source", "0:0", error="身份")
        self.assertFalse((new / "maintenance.json").exists())
        self.conn = connect(self.db)
        self.repo = PhysicsRepository(self.conn)
        self.addCleanup(self.conn.close)
        with patch.dict(os.environ, HSP_RESPONSE_MEDIA_EXTERNAL="1"):
            card = self.save_card()
            job = self.queue()
        # A legacy serializer may change a BLOB back into JSON text.
        self.conn.execute("update response_scan_jobs set files_json=cast(files_json as text) where id=?", (job,))
        self.conn.commit()
        self.conn.close()
        ident = self.db.stat()
        pin = ("--expect-source", f"{ident.st_dev}:{ident.st_ino}")
        self.assertEqual(cli(new, *args, *pin)["media_objects"], 1)
        for day in ("25", "26"):
            result = cli(new, "--db", self.db, "backup", "--rotate", "--date", "2026-12-" + day, *pin)
            self.assertEqual(result["media_new_bytes"], 0)
        self.assertEqual(result["removed"], ["daily-2026-12-24.sqlite3"])
        self.assertEqual((old / "maintenance.json").read_bytes(), old_manifest)
        cli(old, "restore", "--from", "daily-2026-12-24.sqlite3", "--output", self.directory / "pre")
        out = self.directory / "post"
        cli(new, "restore", "--from", "daily-2026-12-26.sqlite3", "--output", out)
        with closing(connect(out)) as c:
            self.assertEqual(storage.schema_version(c), 20)
            ref = c.execute("select front_image from unmatched_answer_cards where id=?", (card,)).fetchone()[0]
            self.assertEqual(media.read_image(media.root_for_db(out), ref), self.png)
            c.execute("pragma wal_checkpoint(truncate)")
        with self.assertRaisesRegex(AssertionError, "inline_response_media_before_conversion"):
            Rehearsal().tool("reverse", out, self.directory / "unsafe")
        self.assertFalse((self.directory / "unsafe").exists())

        with closing(connect(out)) as c:
            root = media.root_for_db(out)
            media.migrate(c, root, apply=True, inline=True)
            self.assertFalse(media.snapshot_references(c))
            c.execute("pragma wal_checkpoint(truncate)")
        reverse = self.directory / "reverse"
        Rehearsal().tool("reverse", out, reverse)
        with closing(connect(reverse)) as c:
            self.assertEqual(storage.schema_version(c), 18)
            files = c.execute("select files_json from response_scan_jobs where id=?", (job,)).fetchone()[0]
            self.assertEqual(json.loads(files)[0]["data"], self.image)
            self.assertEqual(c.execute("select front_image from unmatched_answer_cards where id=?",
                                       (card,)).fetchone()[0], self.png)


if __name__ == "__main__":
    unittest.main()
