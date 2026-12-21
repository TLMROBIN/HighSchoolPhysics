import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape
import zipfile

from PIL import Image, ImageDraw

from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.ingestion_pipeline import atomic_json
from highschoolphysics.batch_files import digest_file
from highschoolphysics import learning
from tests.test_document_adapters import A, M, R, W, tiny_png


def make_paper(path, paragraphs):
    body = "".join(f"<w:p><w:r><w:t>{escape(str(value))}</w:t></w:r>{extra}</w:p>"
                   for value, extra in paragraphs)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{W}" xmlns:m="{M}" xmlns:a="{A}" xmlns:r="{R}"><w:body>{body}</w:body></w:document>')
        archive.writestr("word/_rels/document.xml.rels", '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/picture.png"/>
          </Relationships>''')
        archive.writestr("word/media/picture.png", tiny_png())


class DailyTrainingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "school.sqlite3"
        self.folder = self.root / "input"
        self.folder.mkdir()
        self.work = self.root / "work"
        self.conn = connect(self.db)
        self.addCleanup(self.conn.close)
        initialize_database(self.conn)
        seed_demo_data(self.conn)
        learning.migrate(self.conn)
        picture = '<w:r><w:drawing><a:graphic><a:graphicData><a:blip r:embed="rId1"/></a:graphicData></a:graphic></w:drawing></w:r>'
        equation = '<m:oMath><m:r><m:t>F=ma</m:t></m:r></m:oMath>'
        pagebreak = '<w:r><w:br w:type="page"/></w:r>'
        make_paper(self.folder / "示例（原卷版）.docx", [
            ("一、单项选择题", ""), ("1. 当质量不变时，合力增大，加速度如何变化？", equation),
            ("A. 增大", ""), ("B. 减小", ""), ("C. 不变", pagebreak), ("D. 无法判断", picture),
            ("2. 缺失答案的题目？", ""), ("A. 甲", ""), ("B. 乙", ""),
            ("二、计算题", ""), ("3. 质量为 2 kg 的小车沿水平面运动。", ""),
            ("（1）合力为 4 N，求加速度。", ""), ("（2）如果合力改变，求速度。", ""),
        ])
        make_paper(self.folder / "示例（解析版）.docx", [
            ("1. 【答案】A", ""), ("【解析】由牛顿第二定律得到。", picture),
            ("3. （1）2 m/s²", equation),
        ])
        make_paper(self.folder / "缺件（原卷版）.docx", [("1. 只有原卷", "")])
        self.draw_card("a", 0)
        self.draw_card("b", 1, gray=True)
        self.draw_card("c", 2)

    def draw_card(self, index, shift, gray=False):
        image = Image.new("RGB", (240, 240), "white")
        draw = ImageDraw.Draw(image)
        shades = [0, 0, 0]
        if gray:
            shades = [65, 65, 65]
        draw.rectangle((30 + 36 * shift, 30, 55 + 36 * shift, 55), fill=tuple(shades))
        if gray:
            draw.rectangle((30 + 36 * shift, 30, 44 + 36 * shift, 55), fill="white")
        draw.line((28, 158, 170 + shift, 175), fill="black", width=5)
        image.save(self.folder / f"示例（答题卡）-{index}.png")

    def command(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-m", "highschoolphysics.ingestion_pipeline", "daily-training", str(self.folder),
             "--db", str(self.db), "--actor", "user-teacher-li", "--class", "class-physics-1",
             "--date", "2026-12-15", "--work", str(self.work), *args],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0 if success else 2, result.stderr + result.stdout)
        return json.loads(result.stdout) if result.stdout else result.stderr

    def maintenance(self, *args, success=True, source=True):
        source_db = ["--db", str(self.db)] if source else []
        result = subprocess.run(
            [sys.executable, "-S", "-m", "highschoolphysics.daily_training_maintenance",
             *source_db, "--store", str(self.root / "backups"), *args],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0 if success else 2, result.stderr + result.stdout)
        return json.loads(result.stdout) if result.stdout else result.stderr

    def packet(self, directory, name):
        return json.loads((directory / name).read_text())

    def stage(self):
        first = self.command()
        self.assertIsNone(first["apply_token"])
        directory = next(self.work.glob("volume-*"))
        packet = self.packet(directory, "questions.json")
        self.assertIn("question_or_answer_missing_or_ambiguous", {i["code"] for i in packet["issues"]})
        one = next(item for item in packet["entries"] if item["document"]["number"] == "1")
        self.assertTrue(one["document"]["asset_refs"])
        self.assertIn("F=ma", one["document"]["stem_md"])
        self.assertTrue(len(one["document"]["source_spans"]) > 3)
        questions = {}
        for item in packet["entries"]:
            doc = item["document"]
            issues = [i["id"] for i in item["issues"] if i["issue"]["severity"] in {"review", "blocking"}]
            points, omit = {"": 4}, {}
            if doc["children"]:
                labels = [str(child["label"]) for child in doc["children"]]
                points = {labels[0]: 6}
                omit = {label: "原答案缺少此小问" for label in labels[1:]}
            questions[item["token"]] = dict(checked_source=True, note="合成卷逐项核对原卷题号、插图、公式与答案",
                                            resolved_issues=issues, points=points, omit=omit)
        atomic_json(directory / "question-review.json", dict(questions=questions))
        self.command()
        return directory

    def card_receipt(self, directory):
        cards = self.packet(directory, "cards.json")
        subjective = next(label for label in cards["units"] if label.startswith("3"))
        cells = {"1": dict(box=[.08, .08, .77, .31], bubbles={
            letter: [(.125 + .15 * i), .125, (.229 + .15 * i), .229] for i, letter in enumerate("ABCD")}),
            subjective: dict(box=[.08, .54, .77, .85])}
        pages = {}
        for page in cards["pages"]:
            part = page["file"].rsplit("-", 1)[1][0]
            pages[page["sha"]] = dict(checked_source=True, class_id="class-physics-1",
                                             student_no={"a": "1001", "b": "1002", "c": "UNKNOWN"}[part],
                                             layout="fixture")
        return subjective, dict(layouts={"fixture": cells}, pages=pages, rubrics={subjective: "正确列式 2 分，正确结果 4 分"})

    def test_batch_entry_save_readback_and_local_invalidation(self):
        directory = self.stage()
        subjective, receipt = self.card_receipt(directory)
        atomic_json(directory / "card-review.json", receipt)
        self.command()
        marks = self.packet(directory, "marking.json")[subjective]["cards"]
        self.assertEqual(len(marks), 2)
        receipt["grades"] = {item["token"]: dict(checked_source=True, state="graded", score=2,
                                                reason="裁片可辨认列式，结果错误") for item in marks}
        atomic_json(directory / "card-review.json", receipt)
        preview = self.command()
        self.assertEqual(preview["preview_records"], 4)
        self.assertFalse(self.conn.execute("select 1 from student_responses where assessment_id like 'assess-daily-%'").fetchone())
        token = preview["apply_token"]
        saved = self.command("--apply", token)
        self.assertEqual(saved["saved"][0]["records"], 4)
        self.assertTrue(self.command("--apply", token)["saved"][0]["replay"])
        report = self.packet(self.work, "report.json")
        codes = {i["code"] for v in report["volumes"] for i in v["issues"]}
        self.assertTrue({"awaiting_student", "ambiguous_mark", "no_card_or_missing_units",
                         "subquestion_deferred", "paper_or_answer_missing_or_ambiguous"} <= codes)
        scores = self.conn.execute("""select e.imported_score,r.outcome from student_responses r
            join response_decisions d on d.id=r.effective_decision_id join response_evidence e on e.id=d.evidence_id
            where r.assessment_id like 'assess-daily-%' order by e.imported_score""").fetchall()
        self.assertEqual([tuple(row) for row in scores], [(None, "pending"), (2.0, "wrong"),
                                                          (2.0, "wrong"), (4.0, "correct")])
        self.assertEqual(self.command()["preview_records"], 0)
        receipt["rubrics"][subjective] += "，容许等效列式"
        atomic_json(directory / "card-review.json", receipt)
        stale = self.command("--apply", token, success=False)
        self.assertIn("回执已变化", stale["failed"][0]["detail"])
        changed = self.command()
        self.assertEqual(changed["preview_records"], 2)
        self.assertEqual(self.command("--apply", changed["apply_token"])["saved"][0]["records"], 2)
        self.assertEqual(self.command()["preview_records"], 0)
        self.maintenance("backup")
        status = self.command("--preview-rollback")
        self.assertGreater(status["deltas"], 0)
        args = ["--rollback", status["rollback_token"], "--recovery-store", str(self.root / "backups")]
        self.assertTrue(self.command(*args)["rolled_back"])
        self.assertTrue(self.command(*args)["already_rolled_back"])
        self.assertFalse(self.conn.execute("select 1 from assessment_sessions where id like 'assess-daily-%'").fetchone())
        self.assertFalse(self.conn.execute("pragma foreign_key_check").fetchall())
        self.assertTrue(self.conn.execute(
            "select 1 from sqlite_master where type='trigger' and name='evidence_no_delete'").fetchone())
        self.assertTrue(self.conn.execute("select 1 from document_files where role='answers'").fetchone())
        self.assertTrue(list((directory / "pages").glob("*/*.png")))

    def test_read_only_wal_backup_restores_all_rows(self):
        self.conn.execute("pragma wal_autocheckpoint=0")
        self.conn.execute("create table restore_fixture (id integer primary key, marker text, image blob)")
        self.conn.commit()
        self.assertEqual(self.conn.execute("pragma wal_checkpoint(truncate)").fetchone()[0], 0)
        self.conn.execute("insert into restore_fixture values (1, 'WAL 中已提交', X'0102FF')")
        self.conn.commit()
        wal = self.db.with_name(self.db.name + "-wal")
        self.assertGreater(wal.stat().st_size, 0)
        partial = self.root / "source-without-wal.sqlite3"
        shutil.copyfile(self.db, partial)
        with sqlite3.connect(partial) as incomplete:
            self.assertEqual(incomplete.execute("select count(*) from restore_fixture").fetchone()[0], 0)

        self.db.chmod(0o400)
        wal.chmod(0o400)
        before = (digest_file(self.db), digest_file(wal))
        try:
            captured = self.maintenance("backup", "--date", "2026-12-15")
            copy = Path(captured["backup"])
            captured_hash = digest_file(copy)
            self.assertTrue(self.maintenance("backup", "--date", "2026-12-15")["retained"])
            self.assertEqual(digest_file(copy), captured_hash)
            restore = self.root / "restore"
            restore.mkdir(mode=0o700)
            restored_db = restore / "restored.sqlite3"
            self.assertFalse(restored_db.exists())
            output = self.maintenance("restore", "--from", copy.name, "--output", str(restored_db), source=False)
            self.assertTrue(output["verified"])
            with sqlite3.connect(restored_db) as restored:
                self.assertEqual(restored.execute("select marker,image from restore_fixture").fetchall(),
                                 [("WAL 中已提交", b"\x01\x02\xff")])
                self.assertEqual(list(restored.iterdump()), list(self.conn.iterdump()))
                self.assertEqual(restored.execute("pragma integrity_check").fetchall(), [("ok",)])
                self.assertFalse(restored.execute("pragma foreign_key_check").fetchall())
            self.assertIn("已存在", self.maintenance(
                "restore", "--from", copy.name, "--output", str(restored_db), success=False))
            self.assertEqual((digest_file(self.db), digest_file(wal)), before)
            self.assertEqual(digest_file(copy), captured_hash)
        finally:
            self.db.chmod(0o600)
            wal.chmod(0o600)

    def test_no_fallback_when_source_reviews_are_missing(self):
        self.command()
        self.assertFalse(self.conn.execute("select 1 from assessment_sessions where id like 'assess-daily-%'").fetchone())
        with (self.work / "report.json").open() as stream:
            report = json.load(stream)
        self.assertIn("question_review_pending", [v.get("status") for v in report["volumes"]])

    def test_pdf_original_requires_mineru_api_without_local_fallback(self):
        Image.new("RGB", (240, 240), "white").save(self.folder / "API配置缺失（原卷版）.pdf")
        make_paper(self.folder / "API配置缺失（解析版）.docx", [("1. 【答案】A", "")])
        self.command()
        report = self.packet(self.work, "report.json")
        volume = next(v for v in report["volumes"] if v["title"] == "API配置缺失")
        self.assertIn("mineru_api_not_ready", {issue["code"] for issue in volume["issues"]})
        self.assertFalse(self.conn.execute(
            "select 1 from document_parse_tasks where file_name='API配置缺失（原卷版）.pdf'").fetchone())
        self.assertTrue(any(v.get("status") == "question_review_pending" for v in report["volumes"]))

    @unittest.skipUnless(shutil.which("soffice") and shutil.which("pdfinfo") and shutil.which("pdftoppm"),
                         "requires local LibreOffice and Poppler")
    def test_libreoffice_docx_and_multipage_pdf_card_entry(self):
        self.folder = self.root / "office-input"
        self.folder.mkdir()
        staging = self.root / "office-fixture"
        staging.mkdir()
        pap = staging / "真实格式（原卷版）.html"
        ans = staging / "真实格式（解析版）.html"
        head = '<html><meta charset="UTF-8"><body>'
        pap.write_text(head + "<p>一、单项选择题</p><p>1. 质量不变时，合力增大，加速度怎样变化？</p>"
                       "<p>A. 增大</p><p>B. 减小</p><p>C. 不变</p><p>D. 无法判断</p></body></html>")
        ans.write_text(head + "<p>1. 【答案】A</p><p>由牛顿第二定律判断。</p></body></html>")
        subprocess.run(["soffice", "-env:UserInstallation=" + (staging / "profile").as_uri(),
                        "--headless", "--convert-to", "docx:Office Open XML Text", "--outdir",
                        str(self.folder), str(pap), str(ans)], capture_output=True, check=True, timeout=40)
        first = Image.new("RGB", (240, 240), "white")
        second = first.copy()
        ImageDraw.Draw(first).rectangle((30, 30, 53, 53), fill="black")
        ImageDraw.Draw(second).rectangle((66, 30, 90, 53), fill="black")
        first.save(self.folder / "真实格式（答题卡）.pdf", save_all=True, append_images=[second])
        self.command()
        directory = next(self.work.glob("volume-*"))
        packet = self.packet(directory, "questions.json")
        for role in ("paper", "answers"):
            pdf = packet["conversions"][role]["preview_pdf"]
            self.assertTrue(Path(pdf["path"]).read_bytes().startswith(b"%PDF-"))
        item = packet["entries"][0]
        self.assertEqual(item["document"]["number"], "1")
        issues = [i["id"] for i in item["issues"] if i["issue"]["severity"] in {"review", "blocking"}]
        atomic_json(directory / "question-review.json", {"questions": {
            item["token"]: dict(checked_source=True, note="对照合成 Word 原卷和参考答案",
                                resolved_issues=issues, points={"": 4}),
        }})
        self.command()
        cards = self.packet(directory, "cards.json")
        self.assertEqual([page["page"] for page in cards["pages"]], [1, 2])
        self.assertEqual(len({page["sha"] for page in cards["pages"]}), 2)
        layout = {"1": dict(box=[.08, .08, .77, .31], bubbles={
            letter: [(.125 + .15 * i), .125, (.229 + .15 * i), .229] for i, letter in enumerate("ABCD")})}
        atomic_json(directory / "card-review.json", dict(layouts={"fixture": layout}, pages={
            page["sha"]: dict(checked_source=True, class_id="class-physics-1",
                              student_no=str(1000 + page["page"]), layout="fixture")
            for page in cards["pages"]
        }))
        preview = self.command()
        self.assertEqual(preview["preview_records"], 2)
        self.assertEqual(self.command("--apply", preview["apply_token"])["saved"][0]["records"], 2)
        outcomes = self.conn.execute(
            "select outcome from student_responses where assessment_id like 'assess-daily-%' order by student_id"
        ).fetchall()
        self.assertEqual([row[0] for row in outcomes], ["correct", "wrong"])

    def test_rollback_refuses_later_changes_and_dependencies(self):
        self.stage()
        assessment = self.conn.execute(
            "select id,paper_id,title from assessment_sessions where id like 'assess-daily-%'").fetchone()
        self.maintenance("backup")
        preview = self.command("--preview-rollback")
        self.conn.execute("update assessment_sessions set title='后续修改' where id=?", (assessment["id"],))
        self.conn.commit()
        self.assertIn("后续修改", self.command("--preview-rollback", success=False))
        denied = self.command("--rollback", preview["rollback_token"], "--recovery-store",
                              str(self.root / "backups"), success=False)
        self.assertIn("后续修改", denied)
        self.assertEqual(self.conn.execute("select title from assessment_sessions where id=?",
                                           (assessment["id"],)).fetchone()[0], "后续修改")
        self.conn.execute("update assessment_sessions set title=?,grading_status='published' where id=?",
                          (assessment["title"], assessment["id"]))
        self.conn.commit()
        self.assertIn("已经发布", self.command("--preview-rollback", success=False))
        self.conn.execute("update assessment_sessions set grading_status='not_started' where id=?", (assessment["id"],))
        from highschoolphysics.repository import PhysicsRepository
        self.conn.commit()
        repo = PhysicsRepository(self.conn)
        other = repo.create_assessment_from_paper(
            "user-teacher-li", assessment["paper_id"], "class-physics-1", "后续考试", "", "高二", "2026-12-16")
        self.assertIn("跨批次", self.command("--preview-rollback", success=False))
        self.assertTrue(self.conn.execute("select 1 from assessment_sessions where id=?", (other["id"],)).fetchone())

    def test_verified_backup_rotation_and_scratch_cleanup(self):
        self.maintenance("backup", "--date", "2026-12-11", "--before-migration", "schema-test")
        first = self.maintenance("backup", "--date", "2026-12-12")
        self.assertEqual(self.maintenance("backup", "--date", "2026-12-12")["backup"], first["backup"])
        scratch = self.maintenance("scratch", "fixture")
        self.assertIn("scratch-fixture.sqlite3", self.maintenance("cleanup")["protected"])
        self.maintenance("finish-scratch", "fixture")
        self.assertIn("scratch-fixture.sqlite3", self.maintenance("cleanup")["candidates"])
        self.assertTrue(Path(scratch["scratch"]).is_file())
        self.assertEqual(self.maintenance("cleanup", "--apply")["removed"], ["scratch-fixture.sqlite3"])
        self.maintenance("backup", "--date", "2026-12-13")
        store = self.root / "backups"
        manual = store / "daily-2026-12-10.sqlite3"
        manual.write_text("manual")
        third = self.maintenance("backup", "--date", "2026-12-14", "--rotate")
        self.assertEqual(third["removed"], ["daily-2026-12-12.sqlite3"])
        self.assertTrue(manual.is_file())
        self.assertTrue((store / "migration-2026-12-11-schema-test.sqlite3").is_file())
        blocked = store / "daily-2026-12-15.sqlite3"
        blocked.write_text("manual collision")
        self.assertIn("同名文件", self.maintenance("backup", "--date", "2026-12-15", success=False))
        self.assertTrue((store / "daily-2026-12-13.sqlite3").is_file())
        scratch = self.maintenance("scratch", "changed")
        self.maintenance("finish-scratch", "changed")
        modified = connect(scratch["scratch"])
        modified.execute("update schools set name='临时库独有数据'")
        modified.commit()
        modified.close()
        self.assertEqual(self.maintenance("cleanup", "--apply")["protected"], ["scratch-changed.sqlite3"])

    def test_corrupt_backup_does_not_rotate_and_old_locked_copies_are_preserved(self):
        store = self.root / "backups"
        for day in ("10", "11"):
            self.maintenance("backup", "--date", f"2026-12-{day}")
        old = store / "daily-2026-12-10.sqlite3"
        middle = store / "daily-2026-12-11.sqlite3"
        protected = old.with_name(old.name + ".keep")
        protected.touch()
        current = Path(self.maintenance("backup", "--date", "2026-12-12")["backup"])
        current.write_bytes(b"damaged database")
        receipt = self.packet(store, "daily-2026-12-12.json")
        # A matching transport checksum alone must never qualify a backup.
        atomic_json(current.with_suffix(".json"), dict(receipt, sha256=digest_file(current)))
        self.maintenance("backup", "--date", "2026-12-12", success=False)
        self.assertTrue(old.exists() and middle.exists())

        self.conn.execute("create table invalid_fixture (student text references users(id))")
        self.conn.commit()
        self.conn.execute("pragma foreign_keys=off")
        self.conn.execute("insert into invalid_fixture values ('not-a-student')")
        self.conn.commit()
        self.assertIn("外键校验失败", self.maintenance("backup", "--date", "2026-12-13", success=False))
        self.assertTrue(old.exists() and middle.exists())
        self.assertFalse((store / "daily-2026-12-13.sqlite3").exists())
        self.conn.execute("delete from invalid_fixture")
        self.conn.commit()
        self.conn.execute("pragma foreign_keys=on")
        self.maintenance("backup", "--date", "2026-12-13")
        self.assertTrue(old.exists())
        protected.unlink()
        lock = sqlite3.connect(old)
        try:
            lock.execute("begin")
            lock.execute("select * from assessment_sessions").fetchall()
            next_day = self.maintenance("backup", "--date", "2026-12-14", "--rotate")
            self.assertIn(old.name, next_day["protected"])
            self.assertIn(middle.name, next_day["removed"])
        finally:
            lock.close()
        same_day = self.maintenance("backup", "--date", "2026-12-14", "--rotate")
        self.assertIn(old.name, same_day["removed"])
        self.assertEqual(sorted(p.name for p in store.glob("daily-*.sqlite3")),
                         [current.name, "daily-2026-12-13.sqlite3", "daily-2026-12-14.sqlite3"])

    def test_backup_resumes_after_file_publish_before_manifest(self):
        from highschoolphysics import daily_training_maintenance as maintenance

        self.maintenance("backup", "--date", "2026-12-14")
        store = self.root / "backups"
        manager = maintenance.Maintenance(self.db, store)
        name = "daily-2026-12-15"

        original_link = maintenance.os.link

        def interrupt(source, destination):
            if destination.name == name + ".json":
                raise OSError("interrupted before manifest publish")
            return original_link(source, destination)

        with patch.object(maintenance.os, "link", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "interrupted"):
                manager.backup("2026-12-15")
        point = store / (name + ".sqlite3")
        self.assertTrue(point.is_file())
        self.assertFalse(point.with_suffix(".json").exists())
        before = digest_file(point)
        self.assertTrue(self.maintenance("backup", "--date", "2026-12-15")["retained"])
        self.assertEqual(digest_file(point), before)
        self.assertTrue(point.with_suffix(".json").is_file())
        self.assertFalse((store / f".pending-{point.name}.json").exists())
