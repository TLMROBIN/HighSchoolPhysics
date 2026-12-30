import base64
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from PIL import Image

from highschoolphysics import (
    challenge_selection, exam_review, learning, learning_graph, learning_graph_storage,
    response_media, response_scans, response_workflow, starmap, student_learning,
)
from highschoolphysics.db import connect
from highschoolphysics.errors import PermissionDenied
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer, seed_other_class


class AssessmentAppendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "school.sqlite3"
        self.server = self.enterContext(LivePhysicsServer(self.path))
        self.conn = connect(self.path)
        self.addCleanup(self.conn.close)
        self.repo = PhysicsRepository(self.conn)
        self.repo.resolve_review_item("user-teacher-li", "resp-1001-q2", "C", "核对")
        self.repo.grade_assessment("user-teacher-li", "assess-week-1", publish=True)
        learning.migrate(self.conn)
        seed_other_class(self.conn)
        # The helper's unrelated assessment must not embargo this fixture's reused question.
        self.conn.execute("update assessment_sessions set grading_status='published',status='published' where id='assess-week-2'")
        self.conn.commit()
        self.admin = self.user("user-admin")
        self.new_student = self.user("stu-2001")
        self.teacher_cookie = self.server.login("admin", "admin123")[1]
        self.student_cookie = self.server.login("stu_2001", "student123")[1]
        self.conn.execute("""insert into question_tags(id,school_id,question_id,tag_type,tag_id,ontology_version_id,
                source,confirmed_by,confidence,rationale)
            select 'append-test-tag',school_id,'q-newton-1',tag_type,tag_id,ontology_version_id,
                source,confirmed_by,confidence,rationale from question_tags where id='tag-q2-kn'""")
        self.conn.commit()
        paper = self.repo.assemble_paper(
            self.admin["id"], "追加作答用考试", "fixture", [{"question_id": "q-newton-1", "points": 1}],
        )["paper"]["id"]
        self.aid = self.repo.create_assessment_from_paper(
            self.admin["id"], paper, "class-physics-1", "追加测试", "", "高二", "",
            class_ids=["class-physics-1"],
        )["id"]
        self.snap = self.conn.execute(
            "select id from question_version_snapshots where assessment_id=?", (self.aid,),
        ).fetchone()[0]

    def user(self, sid):
        return dict(self.conn.execute("select * from users where id=?", (sid,)).fetchone())

    def call(self, endpoint, expected=200, cookie=None, **payload):
        code, _, body = self.server.post_json(
            "/api/learning/" + endpoint, dict(assessment_id=self.aid, **payload),
            cookie or self.teacher_cookie,
        )
        result = json.loads(body)
        self.assertEqual(expected, code, result)
        return result.get("result", result)

    def save(self, payload):
        preview = self.call("answers", **payload)
        return self.call("answers", **payload, confirm=True, preview_token=preview["preview_token"])

    def rows(self, table, student):
        return [tuple(row) for row in self.conn.execute(
            f"select * from {table} where student_id=? order by rowid", (student,),
        )]

    def publish(self, status="not_submitted"):
        self.call("publish", 409)
        self.call("missing-students-batch", student_ids=["stu-1002", "stu-1003"], reason="首次收卷时未收到", status=status)
        self.save(dict(request_key="initial", csv="学生,题号,作答\nstu_1001,1,A\n"))
        return self.call("publish")["review_package_id"]

    def exam_page(self, cookie, path=None):
        return self.server.request("GET", path or "/exams?id=" + self.aid, headers={"Cookie": cookie})

    def test_expand_draft_is_additive_and_only_valid_classes(self):
        self.conn.execute("insert into schools(id,name,org_scope) values('other','另一校','other')")
        self.conn.executemany("insert into class_groups(id,school_id,name,grade,school_year,status) values(?,?,?,?,?,?)", [
            ("foreign", "other", "高二3班", "高二", "2025-2026", "active"),
            ("inactive", "school-demo", "高二3班", "高二", "2025-2026", "inactive"),
            ("old-year", "school-demo", "高二4班", "高二", "2024-2025", "active"),
            ("other-grade", "school-demo", "高三1班", "高三", "2025-2026", "active"),
        ])
        self.conn.commit()
        teacher = self.server.login("teacher_li", "teacher123")[1]
        self.call("assessment-expand", 403, teacher, class_ids=["class-physics-2"])
        self.call("assessment-expand", 403, self.student_cookie, class_ids=["class-physics-2"])
        for bad in ("foreign", "inactive", "old-year", "other-grade"):
            self.call("assessment-expand", 403, class_ids=["class-physics-2", bad])
        self.assertEqual(self.call("assessment-expand", class_ids=["class-physics-2"])["added_class_ids"], ["class-physics-2"])
        self.assertEqual(self.call("assessment-expand", class_ids="class-physics-2")["added_class_ids"], [])
        scope = json.loads(self.conn.execute("select scope_json from assessment_sessions where id=?", (self.aid,)).fetchone()[0])
        self.assertEqual(scope["class_ids"], ["class-physics-1", "class-physics-2"])
        self.assertEqual(self.conn.execute("select count(*) from assessment_participants where assessment_id=?", (self.aid,)).fetchone()[0], 4)
        audits = self.conn.execute("select detail_json from audit_events where action='assessment_classes_expanded'").fetchall()
        self.assertEqual(len(audits), 1)
        self.assertEqual(json.loads(audits[0][0])["student_count"], 1)
        self.assertEqual(self.exam_page(self.student_cookie)[0], 403)
        self.call("publish", 409)
        self.call("missing-students-batch", student_ids=["stu-1001", "stu-1002", "stu-1003", "stu-2001"])
        self.call("publish", 409)

    def test_published_expansion_video_graph_review_and_undo_preserve_history(self):
        self.conn.execute("update assessment_sessions set title=? where id=?", ("高考物理真题讲评", self.aid))
        self.conn.commit()
        package = self.publish()
        original_student = self.user("stu-1001")
        old_wrong = self.conn.execute("select id from wrong_questions where assessment_id=? and student_id=?",
                                      (self.aid, original_student["id"])).fetchone()[0]
        learning.submit(self.repo, original_student["id"], dict(
            wrong_id=old_wrong, answer="B", request_key="practice-before-append", purpose="verify",
        ))
        preserved = {table: self.rows(table, original_student["id"])
                     for table in ("student_responses", "wrong_questions", "redo_attempts")}
        original_releases = [tuple(row) for row in self.conn.execute(
            "select * from response_publications where assessment_id=?", (self.aid,))]
        data = b"fixture-playback"
        file_hash = hashlib.sha256(data).hexdigest()
        root = self.path.parent / "exam-videos"
        root.mkdir()
        (root / f"{file_hash}.mp4").write_bytes(data)
        self.conn.execute("insert into exam_video values(?,?,?,?,?)",
                          (self.snap, file_hash, '[[0,"讲解"]]', 1, self.admin["id"]))
        self.conn.commit()
        video_url = "/videos?" + urlencode(dict(exam=self.aid, q=self.snap, op="play"))
        self.assertEqual(self.exam_page(self.student_cookie)[0], 403)
        self.assertNotIn(self.aid.encode(), self.exam_page(self.student_cookie, "/exams")[2])
        self.assertEqual(self.exam_page(self.student_cookie, video_url)[::2], (200, data))
        self.call("assessment-expand", class_ids=["class-physics-2"])
        self.assertIn(self.aid.encode(), self.exam_page(self.student_cookie, "/exams")[2])
        status, _, exam_html = self.exam_page(self.student_cookie)
        self.assertEqual(status, 200)
        self.assertIn(('videos?exam=' + self.aid).encode(), exam_html)
        self.assertEqual(self.exam_page(self.student_cookie, video_url)[::2], (200, data))
        self.assertNotIn(self.aid, str(starmap.build(self.repo, self.new_student)["records"]))
        self.assertIn("高二(2)班", self.exam_page(self.teacher_cookie)[2].decode())
        initial_snapshot = tuple(self.conn.execute("select * from question_version_snapshots where id=?", (self.snap,)).fetchone())

        self.call("answers", 409, request_key="ordinary", csv="学生,题号,作答\nstu_2001,1,A\n")
        payload = dict(request_key="append", append=True, csv="学生,题号,作答\nstu_2001,1,A\nstu_1002,1,B\n")
        preview = self.call("answers", **payload)
        self.assertEqual({row["student_id"]: row["previous_status"] for row in preview["students"]},
                         {"stu-2001": "present", "stu-1002": "not_submitted"})
        self.assertEqual(self.conn.execute("select count(*) from student_responses where assessment_id=?", (self.aid,)).fetchone()[0], 1)
        confirmation = dict(payload, confirm=True, preview_token=preview["preview_token"])
        batch = self.call("answers", **confirmation)["batch_id"]
        self.assertTrue(self.call("answers", **confirmation)["already_saved"])
        self.assertEqual(self.conn.execute("select status from assessment_participants where assessment_id=? and student_id='stu-1002'",
                                           (self.aid,)).fetchone()[0], "present")
        self.assertIn(self.aid, {w["assessment_id"] for w in student_learning.wrongs(self.repo, self.new_student)})
        self.assertTrue(any(self.aid in row[0] and row[1] == "w"
                            for row in starmap.build(self.repo, self.new_student)["records"]))
        self.assertTrue(exam_review.get(self.repo, self.admin, package)["stale"])
        new_package = exam_review.create(self.repo, self.admin, dict(
            assessment_id=self.aid, class_ids=["class-physics-2"], request_key="expanded-review",
        ))
        self.assertEqual(new_package["items"][0]["source"]["statistics"]["confirmed_count"], 1)
        self.assertEqual(tuple(self.conn.execute("select * from question_version_snapshots where id=?", (self.snap,)).fetchone()), initial_snapshot)

        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("update student_responses set initial_answer='B' where assessment_id=?", (self.aid,))
        self.conn.rollback()
        self.call("response-append-rollback", 403, self.student_cookie, batch_id=batch)
        undo = self.call("response-append-rollback", batch_id=batch)
        self.call("response-append-rollback", 409, batch_id=batch, rollback_token="invalid")
        self.assertTrue(self.call("response-append-rollback", batch_id=batch, rollback_token=undo["preview_token"])["rolled_back"])
        self.assertTrue(self.call("response-append-rollback", batch_id=batch, rollback_token=undo["preview_token"])["already_rolled_back"])
        self.call("answers", 409, **confirmation)
        self.assertEqual(self.conn.execute("select status from assessment_participants where assessment_id=? and student_id='stu-1002'",
                                           (self.aid,)).fetchone()[0], "not_submitted")
        self.assertNotIn(self.aid, str(starmap.build(self.repo, self.new_student)["records"]))
        self.assertEqual(self.exam_page(self.student_cookie, video_url)[0], 200)
        for table, rows in preserved.items():
            self.assertEqual(self.rows(table, original_student["id"]), rows)
        self.assertEqual([tuple(row) for row in self.conn.execute("select * from response_publications where assessment_id=?", (self.aid,))],
                         original_releases)

    def test_mixed_and_stale_batches_are_atomic_and_undo_respects_later_practice(self):
        self.publish("absent")
        self.call("assessment-expand", class_ids=["class-physics-2"])
        payload = dict(append=True, request_key="mixed", csv="学生,题号,作答\nstu_2001,1,A\nstu_1001,1,B\n")
        self.call("answers", 409, **payload)
        self.assertFalse(self.conn.execute("select 1 from student_responses where assessment_id=? and student_id='stu-2001'",
                                           (self.aid,)).fetchone())
        payload = dict(append=True, request_key="new", csv="学生,题号,作答\nstu_2001,1,A\n")
        with self.assertRaises(PermissionDenied):
            response_workflow.import_answers(self.repo, self.admin, dict(payload, assessment_id=self.aid))
        stale = self.call("answers", **dict(payload, request_key="stale"))
        batch = self.save(payload)["batch_id"]
        self.call("answers", 409, **dict(payload, request_key="stale", confirm=True, preview_token=stale["preview_token"]))
        wrong = self.conn.execute("select id from wrong_questions where assessment_id=? and student_id='stu-2001'",
                                  (self.aid,)).fetchone()[0]
        undo = self.call("response-append-rollback", batch_id=batch)
        learning.submit(self.repo, self.new_student["id"], dict(wrong_id=wrong, answer="B", request_key="practice-after", purpose="verify"))
        self.call("response-append-rollback", 409, batch_id=batch, rollback_token=undo["preview_token"])
        makeup = self.save(dict(append=True, request_key="makeup", csv="学生,题号,作答\nstu_1002,1,B\n"))
        self.call("response-append-rollback", 409, batch_id=batch)
        self.assertNotEqual(batch, makeup["batch_id"])

    def test_original_class_late_addition_keeps_seal_and_b8_compatible(self):
        self.publish()
        self.conn.execute("""insert into users(id,school_id,username,display_name,role,class_id,student_no,status,password_hash)
            select 'stu-late',school_id,'stu_late','后入班学生',role,class_id,'1004',status,password_hash
            from users where id='stu-1001'""")
        self.conn.execute("drop table learning_graph_releases")
        learning_graph_storage.create_schema(self.conn, 20)
        self.conn.execute("update app_schema_migrations set version=20 where feature=?", (learning_graph_storage.FEATURE,))
        empty_graph = learning_graph.latest(self.conn, self.admin["school_id"])[1]
        learning_graph.publish(self.conn, self.admin["school_id"], empty_graph, self.admin["id"], expected=None)
        release = learning_graph.latest(self.conn, self.admin["school_id"])
        self.conn.commit()
        student = self.user("stu-late")
        with patch.dict(os.environ, HSP_CHALLENGE_MODE="on"):
            self.assertNotIn("q:q-newton-1", challenge_selection.student_exposure(self.conn, student["school_id"], student["id"])[0])
            self.save(dict(append=True, request_key="late-student", csv="学生,题号,作答\nstu_late,1,A\n"))
            self.assertIn("q:q-newton-1", challenge_selection.student_exposure(self.conn, student["school_id"], student["id"])[0])
        self.assertEqual(learning_graph_storage.schema_version(self.conn), 20)
        self.assertEqual(learning_graph.latest(self.conn, self.admin["school_id"]), release)

    def test_incomplete_card_never_becomes_a_published_response(self):
        paper = self.repo.assemble_paper(
            self.admin["id"], "两道小题", "fixture", [{"question_id": q, "points": 1}
                                                    for q in ("q-newton-1", "q-newton-2")],
        )["paper"]["id"]
        self.aid = self.repo.create_assessment_from_paper(
            self.admin["id"], paper, "class-physics-1", "整卷要求", "", "高二", "",
        )["id"]
        self.call("missing-students-batch", student_ids=["stu-1002", "stu-1003"], status="not_submitted")
        self.save(dict(request_key="initial-pair", csv="学生,题号,作答\nstu_1001,1,B\nstu_1001,2,C\n"))
        self.call("publish")
        self.call("answers", 409, append=True, request_key="one-of-two", csv="学生,题号,作答\nstu_1002,1,B\n")
        self.assertEqual(self.conn.execute("select count(*) from student_responses where assessment_id=?", (self.aid,)).fetchone()[0], 2)
        self.assertEqual(self.conn.execute("select count(*) from response_publications where assessment_id=?", (self.aid,)).fetchone()[0], 1)

    def test_published_scan_external_image_and_review_keep_raw_evidence(self):
        self.publish()
        output = io.BytesIO()
        Image.new("RGB", (16, 16), "white").save(output, "PNG")
        image = base64.b64encode(output.getvalue()).decode()
        file_payload = dict(request_key="late-scan", files=[dict(name="late.png", data=image)], append=True)
        pending = dict(records=[dict(student="1002", snapshot_id=self.snap, answer="A",
                                     supplied_outcome="pending", confidence=0.5)])
        config = {"id": "test-provider", "secret_ciphertext": ""}
        with patch.dict(os.environ, HSP_RESPONSE_MEDIA_EXTERNAL="1"), \
                patch.object(response_scans, "model_provider", return_value=config), \
                patch.object(response_scans.ProviderSecretStore, "for_connection"), \
                patch.object(PhysicsRepository, "provider_budget_status", return_value={"allowed": True}), \
                patch.object(PhysicsRepository, "record_provider_usage"), \
                patch("highschoolphysics.ocr.run_paddleocr", return_value=[{"text": "A"}]), \
                patch.object(response_scans, "_vision", return_value=pending):
            job = self.call("scan-upload", **file_payload)["job_id"]
            self.assertEqual(self.call("scan-upload", **file_payload)["job_id"], job)
            self.assertEqual(response_scans.run_once(self.path), dict(scan_job_id=job, status="completed"))
        preview = self.call("scan-status", job_id=job)
        self.assertEqual(preview["records"][0]["outcome"], "pending")
        asset = preview["records"][0]["source_asset_id"]
        ref = self.conn.execute("select png from exam_assets where id=?", (asset,)).fetchone()[0]
        self.assertIsInstance(ref, str)
        self.assertTrue(response_media.read_image(response_media.root_for_db(self.path), ref))
        student = self.server.login("stu_1002", "student123")[1]
        self.assertEqual(self.exam_page(student, "/exam-media?id=" + asset)[0], 403)
        self.assertEqual(self.exam_page(self.teacher_cookie, "/exam-media?id=" + asset)[0], 200)
        self.assertFalse(self.conn.execute("select 1 from student_responses where assessment_id=? and student_id='stu-1002'",
                                           (self.aid,)).fetchone())
        confirmation = dict(scan_job_id=job, confirm=True, preview_token=preview["preview_token"])
        self.call("answers", 409, **confirmation)
        review = dict(student_id="stu-1002", snapshot_id=self.snap, answer="B", outcome="correct", reason="核对原图")
        saved = self.call("answers", **confirmation, append_reviews=[review])
        self.assertTrue(self.call("answers", **confirmation, append_reviews=[review])["already_saved"])
        self.call("answers", 409, **confirmation, append_reviews=[dict(review, reason="不同的依据")])
        r = self.conn.execute("select * from student_responses where assessment_id=? and student_id='stu-1002'", (self.aid,)).fetchone()
        self.assertEqual((r["initial_answer"], r["final_answer"], r["outcome"]), ("B", "B", "correct"))
        history = self.call("response-history", response_id=r["id"])
        self.assertEqual([e["raw_answer"] for e in history["evidence"]], ["A"])
        self.assertEqual(history["evidence"][0]["source_asset_id"], asset)
        self.assertEqual([d["method"] for d in history["decisions"]][-1], "teacher_review")
        undo = self.call("response-append-rollback", batch_id=saved["batch_id"])
        self.call("response-append-rollback", batch_id=saved["batch_id"], rollback_token=undo["preview_token"])
        self.assertEqual(self.exam_page(self.teacher_cookie, "/exam-media?id=" + asset)[0], 200)


if __name__ == "__main__":
    unittest.main()
