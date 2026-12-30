import base64
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from PIL import Image

from highschoolphysics import (
    daily_training,
    daily_training_cards,
    document_ingestion,
    exam_video,
    ingestion_pipeline,
    learning,
    question_bank,
    response_workflow,
)
from highschoolphysics.db import connect
from highschoolphysics.document_adapters.docx_native import _reconcile_markitdown_blocks
from highschoolphysics.question_splitter import split_document_ir
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer


def _make_docx(paragraphs):
    buf = io.BytesIO()
    body = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{p}</w:t></w:r></w:p>'
        for p in paragraphs
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{body}<w:sectPr/></w:body></w:document>'
    )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def _make_large_png(width=900, height=900):
    rng = random.Random(42)
    raw = rng.randbytes(width * height * 3)
    img = Image.frombytes("RGB", (width, height), raw)
    out = io.BytesIO()
    img.save(out, format="PNG")
    data = out.getvalue()
    assert len(data) > 700_000, f"Expected >700KB PNG, got {len(data)}"
    return data


def _make_small_png(color=(250, 250, 250)):
    out = io.BytesIO()
    Image.new("RGB", (120, 120), color).save(out, format="PNG")
    return out.getvalue()


class ParserAndDailyHardeningTests(unittest.TestCase):
    def test_source_numbers_keeps_fullwidth_dot_followed_by_year_and_skips_decimals(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "paper.docx"
            path.write_bytes(_make_docx([
                "一、单选题",
                "1．第一题题干",
                "3.14是圆周率",
                "5．2025年中国航天将迎来更多突破",
                "11．（8分）实验题",
            ]))
            self.assertEqual(ingestion_pipeline.source_numbers(path), ["1", "5", "11"])

    def test_markitdown_reconcile_suppresses_omml_duplicate_block(self):
        native_blocks = [
            {
                "id": "b000004",
                "type": "paragraph",
                "page": 1,
                "column": 0,
                "order": 1,
                "bbox": None,
                "markdown": "1．我国首座钍基熔盐实验堆采用钍$90232Th$作为燃料，并使用熔盐冷却剂，避免了核污水排放。",
                "asset_ids": [],
                "source_locator": {"kind": "word"},
                "issues": [],
            }
        ]
        md = "1．我国首座钍基熔盐实验堆采用钍$h$作为燃料，并使用熔盐冷却剂，避免了核污水排放。"
        merged, stats, _ = _reconcile_markitdown_blocks(native_blocks, md)
        self.assertEqual([b["id"] for b in merged], ["b000004"])
        self.assertEqual(stats["unmapped_text_block_count"], 0)

    def test_question_splitter_reads_section_kind_with_image_prefix(self):
        ir = {
            "schema_version": 1,
            "document_id": "doc-1",
            "conversion_id": "conv-1",
            "source_sha256": "a" * 64,
            "pages": [{"page": 1, "width": 100, "height": 100, "rotation_applied": 0}],
            "assets": [{"id": "asset_1", "sha256": "b" * 64, "mime_type": "image/png", "byte_size": 10, "width_px": 10, "height_px": 10},
                       {"id": "asset_2", "sha256": "c" * 64, "mime_type": "image/png", "byte_size": 10, "width_px": 10, "height_px": 10}],
            "blocks": [
                {"id": "b1", "type": "paragraph", "page": 1, "column": 0, "order": 1, "bbox": None,
                 "markdown": "![插图](asset:asset_1)二、多选题", "asset_ids": ["asset_1"],
                 "source_locator": {"kind": "word"}, "issues": []},
                {"id": "b2", "type": "paragraph", "page": 1, "column": 0, "order": 2, "bbox": None,
                 "markdown": "8．下列说法正确的是（）\nA. 甲\nB. 乙\nC. 丙\nD. 丁", "asset_ids": [],
                 "source_locator": {"kind": "word"}, "issues": []},
                {"id": "b3", "type": "paragraph", "page": 1, "column": 0, "order": 3, "bbox": None,
                 "markdown": "![插图](asset:asset_2)三、实验题", "asset_ids": ["asset_2"],
                 "source_locator": {"kind": "word"}, "issues": []},
                {"id": "b4", "type": "paragraph", "page": 1, "column": 0, "order": 4, "bbox": None,
                 "markdown": "11．（8分）某同学测量电源电动势。", "asset_ids": [],
                 "source_locator": {"kind": "word"}, "issues": []},
            ],
            "issues": [],
        }
        split = split_document_ir(ir)
        kinds = {q["document"]["number"]: q["document"]["kind"] for q in split["questions"]}
        self.assertEqual(kinds["8"], "multiple_choice")
        self.assertEqual(kinds["11"], "experiment")

    def test_split_answer_groups_keeps_multiline_q11_and_analysis(self):
        blocks = [
            {"id": "p1", "type": "paragraph", "page": 1, "column": 0, "order": 1, "bbox": None,
             "markdown": "1．原卷题干", "asset_ids": [], "source_locator": {"kind": "word"}, "issues": []},
            {"id": "h1", "type": "paragraph", "page": 2, "column": 0, "order": 2, "bbox": None,
             "markdown": "**参考答案**", "asset_ids": [], "source_locator": {"kind": "word"}, "issues": []},
        ]
        order = 3
        for num in (1, 2, 3, 4, 5):
            blocks.append({"id": f"a{num}", "type": "paragraph", "page": 2, "column": 0, "order": order, "bbox": None,
                           "markdown": f"{num}．A", "asset_ids": [], "source_locator": {"kind": "word"}, "issues": []})
            order += 1
            blocks.append({"id": f"ex{num}", "type": "paragraph", "page": 2, "column": 0, "order": order, "bbox": None,
                           "markdown": f"【详解】第{num}题详解内容。", "asset_ids": [], "source_locator": {"kind": "word"}, "issues": []})
            order += 1
        blocks.append({"id": "a11", "type": "paragraph", "page": 3, "column": 0, "order": order, "bbox": None,
                       "markdown": "11．     ", "asset_ids": [], "source_locator": {"kind": "word"}, "issues": []})
        blocks.append({"id": "a11_next", "type": "paragraph", "page": 3, "column": 0, "order": order + 1, "bbox": None,
                       "markdown": "（1）大 （2）C （3）6.0  1.5", "asset_ids": [], "source_locator": {"kind": "word"}, "issues": []})
        blocks.append({"id": "a11_ex", "type": "paragraph", "page": 3, "column": 0, "order": order + 2, "bbox": None,
                       "markdown": "【详解】实验详解（每空2分，共4分）", "asset_ids": [], "source_locator": {"kind": "word"}, "issues": []})
        ir = {
            "schema_version": 1, "document_id": "d", "conversion_id": "c", "source_sha256": "0" * 64,
            "pages": [{"page": 1, "width": 100, "height": 100, "rotation_applied": 0},
                      {"page": 2, "width": 100, "height": 100, "rotation_applied": 0},
                      {"page": 3, "width": 100, "height": 100, "rotation_applied": 0}],
            "assets": [], "blocks": blocks, "issues": [],
        }
        groups = document_ingestion._split_answer_groups("task-a", json.dumps(ir).encode("utf-8"), None)
        self.assertIn("11", groups)
        self.assertIn("6.0", groups["11"][0]["markdown"])
        self.assertIn("【详解】", groups["11"][0]["markdown"])
        self.assertIn("【详解】第1题详解内容", groups["1"][0]["markdown"])

    def test_apply_patches_uses_unique_asset_set_conservation(self):
        doc = {
            "schema_version": 1,
            "number": "11",
            "kind": "experiment",
            "stem_md": "![图](asset:asset_dup)\n\n![图](asset:asset_dup)\n\n题干",
            "options": [],
            "answer_md": "",
            "analysis_md": "",
            "answer_state": "missing",
            "children": [],
            "source_spans": [{"block_id": "b1"}],
            "asset_refs": ["asset_dup"],
            "issues": [],
        }
        ok_result = {
            "verdict": "pass",
            "reason": "移除重复图片标记保留唯一物理图",
            "checks": {"number": True, "stem": True, "options": True, "formulas": True, "children": True},
            "patches": [{"target": "parent", "field": "stem_md", "value": "![图](asset:asset_dup)\n\n题干"}],
        }
        patched = ingestion_pipeline.apply_patches(doc, ok_result, stage="paper")
        self.assertEqual(patched["stem_md"].count("asset_dup"), 1)
        bad_result = {
            "verdict": "pass",
            "reason": "错误删除唯一物理图应拦截",
            "checks": {"number": True, "stem": True, "options": True, "formulas": True, "children": True},
            "patches": [{"target": "parent", "field": "stem_md", "value": "删掉了唯一图"}],
        }
        with self.assertRaises(ingestion_pipeline.Halt):
            ingestion_pipeline.apply_patches(doc, bad_result, stage="paper")

    def test_decode_card_image_auto_compresses_large_png(self):
        data = _make_large_png()
        b64 = base64.b64encode(data).decode("ascii")
        out_bytes, mime = response_workflow._decode_card_image(b64, "正面")
        self.assertEqual(mime, "image/jpeg")
        self.assertLessEqual(len(out_bytes), 700_000)

    def test_daily_training_allows_zero_point_choice_only(self):
        choice_item = {
            "id": "i1",
            "revision": 1,
            "issues": [],
            "document": {
                "number": "1",
                "kind": "single_choice",
                "stem_md": "单选",
                "options": [{"key": "A", "markdown": "a"}, {"key": "B", "markdown": "b"}],
                "answer_md": "A",
                "analysis_md": "解析",
                "children": [],
            },
        }
        reviewed = daily_training.review_question(
            choice_item,
            {"checked_source": True, "note": "已对照原卷和答案核验完毕", "resolved_issues": [], "points": {"": 0}},
        )
        self.assertEqual(reviewed["points"], [0])

        solution_item = json.loads(json.dumps(choice_item))
        solution_item["document"]["kind"] = "short_answer"
        solution_item["document"]["options"] = []
        with self.assertRaises(Exception):
            daily_training.review_question(
                solution_item,
                {"checked_source": True, "note": "已对照原卷和答案核验完毕", "resolved_issues": [], "points": {"": 0}},
            )

    def test_daily_training_cards_matches_null_student_no_by_name_and_skips_back(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            tmp_db = td / "cards.sqlite3"
            conn = connect(tmp_db)
            from highschoolphysics.db import initialize_database, seed_demo_data
            initialize_database(conn)
            seed_demo_data(conn)
            learning.migrate(conn)
            cls_row = conn.execute("select id, name, school_id from class_groups limit 1").fetchone()
            conn.execute(
                "insert into users(id,school_id,username,password_hash,role,display_name,student_no,class_id,status) values(?,?,?,?,?,?,?,?,?)",
                ("stu-sso-null", cls_row["school_id"], "sso_null", "x", "student", "林清浅", None, cls_row["id"], "active"),
            )
            conn.commit()
            front = _make_small_png()
            back = _make_small_png((255, 255, 255))
            (td / "front.png").write_bytes(front)
            (td / "back.png").write_bytes(back)
            sources = [
                {"path": "front.png", "sha": hashlib.sha256(front).hexdigest()},
                {"path": "back.png", "sha": hashlib.sha256(back).hexdigest()},
            ]
            # Verify back page skipped and name-only SSO student resolved.
            repo = PhysicsRepository(conn)
            actor = dict(conn.execute("select * from users where username='teacher_li'").fetchone())
            class DummyBatch:
                def __init__(self):
                    self.conn = conn
                    self.actor = actor
                    self.scope = [cls_row["id"]]
                    self.classes = [dict(id=cls_row["id"], name=cls_row["name"])]
                    self.folder = td
            paper = repo.assemble_paper(actor["id"], "测试", "test", [{"question_id": "q-newton-1", "points": 2}])
            aid = repo.create_assessment_from_paper(actor["id"], paper["paper"]["id"], cls_row["id"], "测试", "", "高一", "2026-12-28", class_ids=[cls_row["id"]])["id"]
            snap = conn.execute("select id from question_version_snapshots where assessment_id=?", (aid,)).fetchone()["id"]
            work = td / "work"
            work.mkdir()
            pages = daily_training_cards.render_cards(td, sources, work, [])
            self.assertEqual(len(pages), 2)
            units = {
                "1": {
                    "label": "1",
                    "snapshot_id": snap,
                    "rule": {"type": "short_answer", "bank_type": "solution", "points": 2},
                    "options": {},
                    "question_sha": "abc",
                }
            }
            receipt = {
                "pages": {
                    pages[0]["sha"]: {"checked_source": True, "class_id": cls_row["id"], "observed_name": "林清浅", "layout": "L1"},
                    pages[1]["sha"]: {"checked_source": True, "side": "back"},
                },
                "layouts": {"L1": {"1": {"box": [0.1, 0.1, 0.9, 0.9]}}},
                "rubrics": {"1": "标准"},
                "grades": {},
            }
            issues = []
            records, _, _ = daily_training_cards.build_records(DummyBatch(), aid, sources, work, receipt, issues, units=units)
            self.assertTrue(any(pair[0] == "stu-sso-null" for pair in records))
            self.assertFalse(any(i.get("code") == "awaiting_student" for i in issues))
            conn.close()


class AgentGatewayEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"HSP_DOCUMENT_INGESTION_ENABLED": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.context = LivePhysicsServer(Path(self.tmp.name) / "agent.sqlite3")
        self.server = self.context.__enter__()
        self.addCleanup(lambda: self.context.__exit__(None, None, None))
        self.conn = connect(self.server.db_path)
        self.addCleanup(self.conn.close)
        learning.migrate(self.conn)
        self.repo = PhysicsRepository(self.conn)
        self.teacher = dict(self.conn.execute("select * from users where username='teacher_li'").fetchone())
        _, self.cookie, _ = self.server.login("teacher_li", "teacher123")
        self.origin = "http://%s:%s" % self.server.address

        # Ensure class has 4 students + 1 suspected test account
        cls = self.conn.execute("select id,name,grade,school_id from class_groups where school_id=? limit 1", (self.teacher["school_id"],)).fetchone()
        self.cls_id = cls["id"]
        self.cls_name = cls["name"]
        self.grade = cls["grade"]
        for sid, uname, name in (
            ("stu-ag-1", "ag1", "陈甲"),
            ("stu-ag-2", "ag2", "林乙"),
            ("stu-ag-3", "ag3", "邹丙"),
            ("stu-ag-4", "ag4", "鄢丁"),
            ("stu-ag-test", "ag_test", "测试学生"),
        ):
            self.conn.execute(
                "insert or ignore into users(id,school_id,username,password_hash,role,display_name,student_no,class_id,status) values(?,?,?,?,?,?,?,?,?)",
                (sid, self.teacher["school_id"], uname, "x", "student", name, None, self.cls_id, "active"),
            )
        self.conn.commit()

    def req(self, method, path, payload=None, headers=None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        status, resp_headers, raw = self.server.request(method, path, body, headers)
        return status, resp_headers, raw

    def issue(self, name, scopes=None):
        payload = {"name": name, "days": 7}
        if scopes is not None:
            payload["scopes"] = scopes
        status, _, raw = self.req(
            "POST",
            "/api/question-bank/tokens",
            payload,
            {"Cookie": self.cookie, "Origin": self.origin, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, raw)
        return json.loads(raw)["result"]

    def bearer(self, token):
        return {"Authorization": "Bearer " + token, "Content-Type": "application/json"}

    def agent(self, scopes):
        return self.bearer(self.issue("带权限的测试凭证", scopes=scopes)["token"])

    def assessment(self):
        paper = self.repo.assemble_paper(self.teacher["id"], "补录用一题", "test",
                                        [{"question_id": "q-newton-1", "points": 1}])["paper"]["id"]
        row = self.repo.create_assessment_from_paper(
            self.teacher["id"], paper, self.cls_id, "发布边界测试", "", self.grade, "2026-12-30",
            class_ids=[self.cls_id],
        )
        return row["id"], self.conn.execute(
            "select id from question_version_snapshots where assessment_id=?", (row["id"],)).fetchone()[0]

    def agent_call(self, path, headers, payload=None, expected=200):
        status, _, raw = self.req("POST" if payload is not None else "GET",
                                  "/api/agent/assessments/" + path, payload, headers)
        self.assertEqual(status, expected, raw)
        return json.loads(raw).get("result") if status == 200 else None

    def other_class(self):
        self.conn.execute("""insert into class_groups(id,school_id,name,grade,school_year,status)
            select 'agent-new-class',school_id,'合成扩班',grade,school_year,status from class_groups where id=?""",
                          (self.cls_id,))
        self.conn.execute("""insert into users(id,school_id,username,password_hash,role,display_name,class_id,status)
            values('stu-ag-expanded',?,'ag_expanded','x','student','扩班学生','agent-new-class','active')""",
                          (self.teacher["school_id"],))
        self.conn.commit()
        return "agent-new-class"

    def test_expansion_preview_scope_school_and_idempotency(self):
        aid, _ = self.assessment()
        route = aid + "/classes/expand"
        payload = {"class_ids": [self.other_class()]}
        expand = self.agent(["assessment:expand"])
        self.agent_call(route, self.agent(["assessment:manage"]), payload, 403)
        self.agent_call(route, self.agent(["bank:tag"]), payload, 403)
        self.agent_call(route, expand, dict(payload, confirm=True), 400)
        self.agent_call(route, expand, dict(payload, confirm=True, preview_token="wrong"), 409)
        preview = self.agent_call(route, expand, payload)
        self.assertTrue(preview["preview"])
        self.assertEqual(preview["added_class_ids"], payload["class_ids"])
        self.assertEqual(self.conn.execute("select 1 from assessment_participants where assessment_id=? and student_id='stu-ag-expanded'",
                                           (aid,)).fetchone(), None)
        other_exam, _ = self.assessment()
        confirm = dict(payload, confirm=True, preview_token=preview["preview_token"])
        self.agent_call(other_exam + "/classes/expand", expand, confirm, 409)
        self.agent_call(route, expand, dict(confirm, class_ids=[self.cls_id]), 409)
        self.assertEqual(self.agent_call(route, expand, confirm)["added_class_ids"], payload["class_ids"])
        self.assertEqual(self.agent_call(route, expand, confirm)["added_class_ids"], [])
        self.conn.execute("insert into schools(id,name,org_scope) values('outside','另一校','outside')")
        self.conn.execute("""insert into class_groups(id,school_id,name,grade,school_year,status)
            select 'outside-class','outside','他校班级',grade,school_year,status from class_groups where id=?""", (self.cls_id,))
        self.conn.execute("""insert into users(id,school_id,username,password_hash,role,display_name,status)
            values('outside-agent','outside','outside_agent','x','admin','外校管理','active')""")
        self.conn.commit()
        self.agent_call(route, expand, {"class_ids": ["outside-class"]}, 403)
        foreign = dict(self.conn.execute("select * from users where id='outside-agent'").fetchone())
        outsider = self.bearer(question_bank.issue_token(self.repo, foreign, {
            "name": "outside", "days": 1, "scopes": [
                "assessment:expand", "card:grade", "assessment:append", "video:manage", "video:publish",
            ],
        })["token"])
        self.agent_call(route, outsider, payload, 403)
        self.agent_call(aid + "/videos", outsider, expected=403)
        self.agent_call(aid + "/videos", outsider, {"operation": "hide"}, 403)
        code, _, _ = self.server.request("POST", f"/api/agent/assessments/{aid}/videos?snapshot_id=snap-q1",
                                         b"fixture", dict(outsider, **{"Content-Type": "video/mp4"}))
        self.assertEqual(code, 403)
        self.agent_call(aid + "/responses/import", outsider, {"append": True, "request_key": "test-outside"}, 403)
        self.agent_call(aid + "/responses/append-rollback", outsider, {"batch_id": "outside-batch"}, 403)

    def test_published_append_missing_singular_and_guarded_rollback(self):
        self.conn.execute("update assessment_sessions set status='published',grading_status='published' where id='assess-week-1'")
        self.conn.commit()
        aid, sid = self.assessment()
        append = self.agent(["card:grade", "assessment:append", "decision:resolve", "assessment:publish", "assessment:expand"])
        missing = aid + "/missing-students/confirm"
        self.agent_call(missing, append, {"student_id": "stu-ag-2", "status": "not_submitted"})
        others = [r[0] for r in self.conn.execute("""select student_id from assessment_participants where assessment_id=?
            and student_id not in ('stu-ag-1','stu-ag-2')""", (aid,))]
        self.agent_call(missing, append, {"student_ids": others, "status": "absent"})
        route = aid + "/responses/import"
        initial = {"request_key": "first-real", "records": [
            {"student_id": "stu-ag-1", "snapshot_id": sid, "answer": "B"},
        ]}
        preview = self.agent_call(route, append, initial)
        self.agent_call(route, append, dict(initial, confirm=True, preview_token=preview["preview_token"]))
        self.agent_call(aid + "/publish", append, {"confirm": True})
        self.agent_call(missing, append, {"student_id": "stu-ag-2"}, 409)
        expand_route = aid + "/classes/expand"
        expansion = {"class_ids": [self.other_class()]}
        preview = self.agent_call(expand_route, append, expansion)
        self.agent_call(expand_route, append, dict(expansion, confirm=True, preview_token=preview["preview_token"]))
        self.conn.execute("""insert into users(id,school_id,username,password_hash,role,display_name,class_id,status)
            values('stu-ag-omitted',?,'ag_omitted','x','student','原班漏录',?,'active')""",
                          (self.teacher["school_id"], self.cls_id))
        self.conn.commit()
        records = [{"student_id": student, "snapshot_id": sid, "answer": "A"}
                   for student in ("stu-ag-2", "stu-ag-expanded", "stu-ag-omitted")]
        batch = {"request_key": "supplement", "append": True, "records": records}
        self.agent_call(route, self.agent(["card:grade"]), batch, 403)
        self.agent_call(route, self.agent(["assessment:append"]), batch, 403)
        self.agent_call(route, append, dict(batch, records=records + initial["records"]), 409)
        disputed = dict(batch, request_key="manual-review", source_type="external", source_name="识别",
                       source_reason="答案不清", records=[dict(records[0], supplied_outcome="pending")])
        review_preview = self.agent_call(route, append, disputed)
        self.assertEqual(review_preview["records"][0]["outcome"], "pending")
        review = dict(disputed, confirm=True, preview_token=review_preview["preview_token"])
        self.agent_call(route, append, review, 409)
        self.agent_call(route, append, dict(review, append_reviews=[
            {"student_id": "stu-ag-2", "snapshot_id": sid, "answer": "A", "outcome": "wrong", "reason": "自行确认"},
        ]), 403)

        def append_batch(data):
            preview = self.agent_call(route, append, data)
            confirmation = dict(data, confirm=True, preview_token=preview["preview_token"])
            return self.agent_call(route, append, confirmation)["batch_id"]

        batch_id = append_batch(batch)
        statuses = dict(self.conn.execute("select student_id,status from assessment_participants where assessment_id=?", (aid,)))
        self.assertTrue(all(statuses[row["student_id"]] == "present" for row in records))
        self.assertEqual(self.conn.execute("select count(*) from student_responses where assessment_id=?", (aid,)).fetchone()[0], 4)
        rollback = aid + "/responses/append-rollback"
        self.agent_call(rollback, self.agent(["card:grade"]), {"batch_id": batch_id}, 403)
        self.agent_call(rollback, append, {"batch_id": batch_id, "confirm": True}, 400)
        undo = self.agent_call(rollback, append, {"batch_id": batch_id})
        self.agent_call(rollback, append, {"batch_id": batch_id, "confirm": True, "preview_token": "wrong"}, 409)
        self.assertTrue(self.agent_call(rollback, append, {
            "batch_id": batch_id, "confirm": True, "preview_token": undo["preview_token"],
        })["rolled_back"])
        self.assertEqual(self.conn.execute("select status from assessment_participants where assessment_id=? and student_id='stu-ag-2'",
                                           (aid,)).fetchone()[0], "not_submitted")
        self.assertEqual(self.conn.execute("select initial_answer from student_responses where assessment_id=?", (aid,)).fetchall()[0][0], "B")
        batch_id = append_batch(dict(batch, request_key="supplement-after-undo"))
        wrong = self.conn.execute("select id from wrong_questions where assessment_id=? and student_id='stu-ag-2'", (aid,)).fetchone()[0]
        undo = self.agent_call(rollback, append, {"batch_id": batch_id})
        learning.submit(self.repo, "stu-ag-2", {"wrong_id": wrong, "answer": "B", "request_key": "practice", "purpose": "verify"})
        self.agent_call(rollback, append, {"batch_id": batch_id, "confirm": True, "preview_token": undo["preview_token"]}, 409)

    def test_exam_video_stage_and_publish_scopes_with_binary_http(self):
        aid, sid = self.assessment()
        route = aid + "/videos"
        manage = self.agent(["video:manage"])
        publish = self.agent(["video:publish"])
        creator = self.agent(["assessment:manage"])
        legacy = self.agent(["bank:tag"])
        self.agent_call(route, legacy, expected=403)
        self.assertIsNone(self.agent_call(route, creator)["videos"][0]["digest"])
        upload_path = "/api/agent/assessments/" + route + "?snapshot_id=" + sid
        data = b"fixture mp4 bytes"
        with patch.object(exam_video, "inspect_video", return_value=[[0, "看题"], [2, "讲解"]]), \
                patch.object(exam_video, "prepare_sections"):
            for h in (legacy, publish):
                self.assertEqual(self.server.request("POST", upload_path, data, dict(h, **{"Content-Type": "video/mp4"}))[0], 403)
            self.assertEqual(self.server.request("POST", upload_path.replace(sid, "wrong-snapshot"),
                                                 data, dict(manage, **{"Content-Type": "video/mp4"}))[0], 400)
            code, _, raw = self.server.request("POST", upload_path, data, dict(manage, **{"Content-Type": "video/mp4"}))
            self.assertEqual(code, 200, raw)
            staged = json.loads(raw)["result"]
            digest = staged["digest"]
            self.assertEqual(digest, hashlib.sha256(data).hexdigest())
            self.assertEqual(staged["chapters"], [[0, "看题"], [2, "讲解"]])
            self.assertFalse(staged["published"])
            read_back = self.agent_call(route, publish)["videos"][0]
            self.assertFalse(read_back["published"])
            self.assertEqual(read_back["chapters"], staged["chapters"])
            self.assertNotIn(str(self.server.db_path.parent), json.dumps(self.agent_call(route, manage)))
            _, cookie, _ = self.server.login("stu_1001", "student123")
            play = f"/videos?exam={aid}&q={sid}&op=play"
            self.assertEqual(self.server.request("GET", play, headers={"Cookie": cookie})[0], 403)
            change = {"snapshot_id": sid, "digest": digest, "confirm": True}
            for op in ("publish", "hide", "unbind"):
                self.agent_call(route, manage, dict(change, operation=op), 403)
            self.agent_call(route, publish, dict(change, operation="publish", confirm=False), 400)
            self.agent_call(route, publish, dict(change, operation="publish", digest="stale"), 409)
            self.assertTrue(self.agent_call(route, publish, dict(change, operation="publish"))["published"])
            self.assertEqual(self.server.request("GET", play)[0], 403)
            self.assertEqual(self.server.request("GET", play, headers={"Cookie": cookie, "Range": "bytes=0-6"})[::2],
                             (206, b"fixture"))
            self.assertEqual(self.server.request("POST", upload_path, data, dict(manage, **{"Content-Type": "video/mp4"}))[0], 409)
            self.assertNotEqual(self.conn.execute("select grading_status from assessment_sessions where id=?", (aid,)).fetchone()[0], "published")
            self.assertFalse(self.agent_call(route, publish, dict(change, operation="hide"))["published"])
            self.assertEqual(self.server.request("GET", play, headers={"Cookie": cookie})[0], 403)
            self.assertFalse(self.agent_call(route, publish, dict(change, operation="unbind"))["bound"])
            self.assertIsNone(self.agent_call(route, manage)["videos"][0]["digest"])

    def test_scope_gating_and_hub_downloads_and_mcp(self):
        # Default token keeps bank:tag only
        default_tok = self.issue("tag-only")
        self.assertEqual(default_tok["scopes"], ["bank:tag"])
        h_tag = self.bearer(default_tok["token"])
        st, _, raw = self.req("GET", "/api/agent/me", headers=h_tag)
        self.assertEqual(st, 200, raw)
        self.assertEqual(json.loads(raw)["result"]["scopes"], ["bank:tag"])
        st, _, _ = self.req("POST", "/api/agent/papers", {"title": "x", "items": []}, headers=h_tag)
        self.assertEqual(st, 403)
        st, _, _ = self.req("POST", "/api/agent/documents/upload", {"filename": "a.docx", "title": "a", "role": "paper", "data_base64": "eA=="}, headers=h_tag)
        self.assertEqual(st, 403)

        # Teacher Hub with reverse proxy prefix
        st, _, raw = self.req("GET", "/agent-hub", headers={"Cookie": self.cookie, "X-Forwarded-Prefix": "/physics"})
        self.assertEqual(st, 200)
        html_text = raw.decode("utf-8")
        self.assertIn("/physics/agent-hub/guide.md", html_text)
        self.assertIn("/physics/assets/agent-hub.js", html_text)
        boxes = dict(re.findall(r'<input type="checkbox" name="scopes" value="([^"]+)"( checked)?>', html_text))
        self.assertEqual({name for name, checked in boxes.items() if checked}, set(question_bank.FULL_WORKFLOW_SCOPES))
        for scope in ("assessment:expand", "assessment:append", "video:manage", "video:publish"):
            self.assertEqual(boxes[scope], "")

        # Downloadable guide embeds live URL
        st, hdrs, raw = self.req("GET", "/agent-hub/guide.md", headers={"Authorization": "Bearer " + default_tok["token"], "X-Forwarded-Prefix": "/physics"})
        self.assertEqual(st, 200)
        self.assertIn("attachment", hdrs.get("Content-Disposition", ""))
        self.assertIn("text/markdown", hdrs.get("Content-Type", ""))
        md = raw.decode("utf-8")
        self.assertNotIn("{{BASE_URL}}", md)
        self.assertIn("/physics/api/agent/me", md)

        # Downloadable MCP script valid Python + stdio initialize / tools/list
        st, _, raw = self.req("GET", "/agent-hub/mcp-server.py", headers=h_tag)
        self.assertEqual(st, 200)
        compile(raw.decode("utf-8"), "hsp_agent_mcp.py", "exec")

        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "tools" / "hsp_agent_mcp.py")],
            input=(
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
            ),
            text=True,
            capture_output=True,
            timeout=10,
            check=True,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "highschoolphysics-agent")
        tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
        self.assertIn("hsp_get_decision_inbox", tool_names)
        self.assertIn("hsp_apply_decision_rule", tool_names)

    def test_full_agent_workflow_decision_inbox_and_publish(self):
        full_scopes = ["paper:ingest", "bank:tag", "assessment:manage", "card:grade", "decision:resolve"]
        tok = self.issue("WorkBuddy-Full", scopes=full_scopes)
        h = self.bearer(tok["token"])

        # Health & classes
        st, _, raw = self.req("GET", "/api/agent/health", headers=h)
        self.assertEqual(st, 200, raw)
        st, _, raw = self.req("GET", "/api/agent/classes", headers=h)
        self.assertEqual(st, 200, raw)
        cls_item = next(c for c in json.loads(raw)["result"]["classes"] if c["id"] == self.cls_id)
        self.assertEqual(cls_item["real_student_count"], cls_item["student_count"] - 1)

        # Create job
        st, _, raw = self.req("POST", "/api/agent/jobs", {"title": "限时训练测试", "mode": "routine", "class_ids": [self.cls_name]}, headers=h)
        self.assertEqual(st, 200, raw)
        job_id = json.loads(raw)["result"]["job"]["id"]

        # Upload DOCX paper via single-shot API
        paper_bytes = _make_docx([
            "一、单选题",
            "1．测试单选题干（）",
            "A. 选项甲",
            "B. 选项乙",
            "C. 选项丙",
            "D. 选项丁",
        ])
        st, _, raw = self.req("POST", "/api/agent/documents/upload", {
            "filename": "test-paper.docx",
            "title": "Agent 上传测试卷",
            "role": "paper",
            "data_base64": base64.b64encode(paper_bytes).decode("ascii"),
            "import_mode": "paper",
            "auto_parse": True,
        }, headers=h)
        self.assertEqual(st, 200, raw)
        task_id = json.loads(raw)["result"]["task_id"]
        st, _, raw = self.req("GET", f"/api/agent/documents/tasks/{task_id}/items", headers=h)
        self.assertEqual(st, 200, raw)
        items = json.loads(raw)["result"]["items"]
        self.assertGreaterEqual(len(items), 1)

        # Create paper with choice (points=0), experiment (4 pts), short_answer (5 pts)
        q_choice = "q-choice-ag"
        q_exp = "q-exp-ag"
        q_sol = "q-sol-ag"
        self.conn.executemany(
            """insert or ignore into questions(id,school_id,stem,options_json,answer_json,analysis,question_type,bank_type,source,grade,chapter,difficulty,version)
               values(?,?,?,?,?,?,?,?,?,?,?,?,1)""",
            [
                (q_choice, self.teacher["school_id"], "单选", json.dumps({"A": "a", "B": "b", "C": "c", "D": "d"}), json.dumps("B"), "详解", "single_choice", "single_choice", "test", self.grade, "ch1", 2),
                (q_exp, self.teacher["school_id"], "测电动势", "{}", json.dumps("E=6.0 V；r=1.5 Ω"), "详解", "fill", "experiment", "test", self.grade, "ch1", 3),
                (q_sol, self.teacher["school_id"], "动能损失", "{}", json.dumps("ΔEk=qU-2B^2q^2l^2/m"), "详解", "short_answer", "solution", "test", self.grade, "ch1", 4),
            ],
        )
        self.conn.commit()
        st, _, raw = self.req("POST", "/api/agent/papers", {
            "title": "限时训练DecisionInbox",
            "items": [
                {"question_id": q_choice, "points": 0},
                {"question_id": q_exp, "points": 4},
                {"question_id": q_sol, "points": 5},
            ],
        }, headers=h)
        self.assertEqual(st, 200, raw)
        paper_id = json.loads(raw)["result"]["id"]

        st, _, raw = self.req("POST", "/api/agent/assessments", {
            "paper_id": paper_id,
            "title": "限时训练DecisionInbox",
            "class_ids": [self.cls_name],
            "scheduled_at": "2026-12-28",
        }, headers=h)
        self.assertEqual(st, 200, raw)
        created = json.loads(raw)["result"]
        aid = created["assessment"]["id"]
        snaps = {s["position"]: s["id"] for s in created["snapshots"]}

        # Update job
        st, _, raw = self.req("POST", f"/api/agent/jobs/{job_id}/update", {"status": "awaiting_decisions", "assessment_id": aid, "paper_id": paper_id}, headers=h)
        self.assertEqual(st, 200, raw)

        # Restrict participants to our 4 real students + 1 test student for clean assertion
        self.conn.execute(
            "delete from assessment_participants where assessment_id=? and student_id not in ('stu-ag-1','stu-ag-2','stu-ag-3','stu-ag-4','stu-ag-test')",
            (aid,),
        )
        self.conn.commit()

        # Check roster flags test account
        st, _, raw = self.req("GET", f"/api/agent/assessments/{aid}/roster", headers=h)
        self.assertEqual(st, 200, raw)
        roster_map = {r["student_id"]: r for r in json.loads(raw)["result"]["roster"]}
        self.assertTrue(roster_map["stu-ag-test"]["is_test_account"])
        self.assertFalse(roster_map["stu-ag-1"]["is_test_account"])

        # Upload >700KB card image (auto-compressed)
        big_b64 = base64.b64encode(_make_large_png()).decode("ascii")
        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/assets", {"student_id": "stu-ag-1", "image_base64": big_b64}, headers=h)
        self.assertEqual(st, 200, raw)
        asset1 = json.loads(raw)["result"]["asset_id"]
        self.assertLessEqual(json.loads(raw)["result"]["bytes"], 700_000)

        # Import 2 matched students with 3 types of pending disputes
        records = [
            {"student_id": "stu-ag-1", "snapshot_id": snaps[1], "source_asset_id": asset1, "source_row": 1, "answer": "BD", "supplied_outcome": "pending", "reason": "单选多涂"},
            {"student_id": "stu-ag-1", "snapshot_id": snaps[2], "source_asset_id": asset1, "source_row": 2, "answer": "", "supplied_outcome": "pending", "reason": "E=6.0, r=1.8"},
            {"student_id": "stu-ag-1", "snapshot_id": snaps[3], "source_asset_id": asset1, "source_row": 3, "answer": "", "supplied_outcome": "pending", "reason": "反号"},
            {"student_id": "stu-ag-2", "snapshot_id": snaps[1], "source_row": 1, "answer": "B"},
            {"student_id": "stu-ag-2", "snapshot_id": snaps[2], "source_row": 2, "answer": "", "supplied_outcome": "pending", "reason": "E=6, r=1.5"},
            {"student_id": "stu-ag-2", "snapshot_id": snaps[3], "source_row": 3, "answer": "", "supplied_outcome": "pending", "reason": "未代换"},
        ]
        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/responses/import", {
            "request_key": "ag-resp-v1",
            "source_type": "external",
            "source_name": "Agent 批改",
            "source_reason": "视觉批改保留争议项",
            "records": records,
            "confirm": False,
        }, headers=h)
        self.assertEqual(st, 200, raw)
        preview_tok = json.loads(raw)["result"]["preview_token"]
        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/responses/import", {
            "request_key": "ag-resp-v1",
            "source_type": "external",
            "source_name": "Agent 批改",
            "source_reason": "视觉批改保留争议项",
            "records": records,
            "confirm": True,
            "preview_token": preview_tok,
        }, headers=h)
        self.assertEqual(st, 200, raw)

        # Save 1 unnamed card with >700KB images (auto-compressed server-side!)
        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/unmatched-cards", {
            "request_key": "ag-um-v1",
            "cards": [{
                "card_key": "p47",
                "class_name": self.cls_name,
                "source_file": "cards.pdf",
                "front_page": 47,
                "back_page": 48,
                "detected_name": "",
                "identity_note": "未写姓名",
                "front_image_base64": big_b64,
                "back_image_base64": big_b64,
                "records": [
                    {"number": 1, "answer": "B"},
                    {"number": 2, "answer": "", "score": 2.0, "max_score": 4.0, "marking_note": "E=6.0对"},
                    {"number": 3, "answer": "", "answer_blank": True, "score": 0.0, "max_score": 5.0, "marking_note": "空"},
                ],
            }],
        }, headers=h)
        self.assertEqual(st, 200, raw)

        # Register 3 decision rules
        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/decision-rules", {
            "rule_key": "q1-multi",
            "snapshot_id": snaps[1],
            "rule_type": "choice_multi_mark",
            "title": "第1题单选多涂",
            "options": [{"key": "wrong", "label": "算错", "policy_mode": "choice_outcome", "outcome": "wrong"}],
            "items": [{"student_id": "stu-ag-1", "answer": "BD", "reason": "多涂判错"}],
        }, headers=h)
        self.assertEqual(st, 200, raw)
        r_choice = json.loads(raw)["result"]["rule_id"]

        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/decision-rules", {
            "rule_key": "q2-reading",
            "snapshot_id": snaps[2],
            "rule_type": "reading_tolerance",
            "title": "第2题读数口径",
            "options": [{
                "key": "strict",
                "label": "严格标准值与有效数字",
                "policy_mode": "reading_standard",
                "targets": {
                    "E": {"expected": "6.0", "points": 2, "tolerance": 0, "require_sig_figs": True},
                    "r": {"expected": "1.5", "points": 2, "tolerance": 0, "require_sig_figs": True},
                },
            }],
            "items": [
                {"student_id": "stu-ag-1", "raw_values": {"E": "6.0", "r": "1.8"}},
                {"student_id": "stu-ag-2", "raw_values": {"E": "6", "r": "1.5"}},
            ],
        }, headers=h)
        self.assertEqual(st, 200, raw)
        r_read = json.loads(raw)["result"]["rule_id"]

        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/decision-rules", {
            "rule_key": "q3-rubric",
            "snapshot_id": snaps[3],
            "rule_type": "rubric_deduction",
            "title": "第3题反号与未代换",
            "options": [{
                "key": "strict_deduct",
                "label": "反号扣2分，未代换扣1分",
                "policy_mode": "rubric_deduction",
                "flag_adjustments": {"sign_reversed": -2, "unsubstituted": -1},
            }],
            "items": [
                {"student_id": "stu-ag-1", "base_score": 5, "flags": ["sign_reversed"], "reason": "反号"},
                {"student_id": "stu-ag-2", "base_score": 5, "flags": ["unsubstituted"], "reason": "未代换"},
            ],
        }, headers=h)
        self.assertEqual(st, 200, raw)
        r_rubric = json.loads(raw)["result"]["rule_id"]

        # Read Decision Inbox
        st, _, raw = self.req("GET", f"/api/agent/assessments/{aid}/decision-inbox", headers=h)
        self.assertEqual(st, 200, raw)
        inbox = json.loads(raw)["result"]
        self.assertEqual(inbox["summary"]["open_policy_rules"], 3)
        self.assertEqual(inbox["summary"]["open_item_disputes"], 0)
        self.assertEqual(inbox["summary"]["open_unmatched_cards"], 1)
        self.assertEqual({c["display_name"] for c in inbox["unmatched_cards"][0]["candidate_students"]["real_candidates"]}, {"邹丙", "鄢丁"})
        self.assertEqual({c["display_name"] for c in inbox["missing_students"]["suspected_test_accounts"]}, {"测试学生"})
        card_id = inbox["unmatched_cards"][0]["card_id"]

        # Apply all 3 rules
        for rid, key in ((r_choice, "wrong"), (r_read, "strict"), (r_rubric, "strict_deduct")):
            st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/decisions/apply-rule", {"rule_id": rid, "option_key": key}, headers=h)
            self.assertEqual(st, 200, raw)

        # Verify exact computed scores
        def score_of(sid, snap_id):
            row = self.conn.execute(
                """select re.imported_score, sr.outcome from student_responses sr
                   join response_decisions rd on rd.id=sr.effective_decision_id
                   join response_evidence re on re.id=rd.evidence_id
                   where sr.assessment_id=? and sr.student_id=? and sr.snapshot_id=?""",
                (aid, sid, snap_id),
            ).fetchone()
            return row["imported_score"], row["outcome"]

        self.assertEqual(score_of("stu-ag-1", snaps[1])[1], "wrong")
        self.assertEqual(score_of("stu-ag-1", snaps[2])[0], 2.0)  # E=6.0 exact (+2), r=1.8 wrong (0)
        self.assertEqual(score_of("stu-ag-2", snaps[2])[0], 2.0)  # E=6 wrong sig figs (0), r=1.5 exact (+2)
        self.assertEqual(score_of("stu-ag-1", snaps[3])[0], 3.0)  # 5-2=3
        self.assertEqual(score_of("stu-ag-2", snaps[3])[0], 4.0)  # 5-1=4

        # Assign unnamed card to 邹丙 and confirm 鄢丁 + 测试学生 absent/not_submitted
        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/unmatched-cards/assign", {"card_id": card_id, "student_id": "stu-ag-3"}, headers=h)
        self.assertEqual(st, 200, raw)
        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/missing-students/confirm", {
            "student_ids": ["stu-ag-4", "stu-ag-test"],
            "status": "absent",
            "reason": "教师确认缺考/测试账号跳过",
        }, headers=h)
        self.assertEqual(st, 200, raw)

        # Inbox now ready_to_publish
        st, _, raw = self.req("GET", f"/api/agent/assessments/{aid}/decision-inbox", headers=h)
        self.assertEqual(st, 200, raw)
        self.assertTrue(json.loads(raw)["result"]["summary"]["ready_to_publish"])

        # Publish blocked without assessment:publish scope
        st, _, _ = self.req("POST", f"/api/agent/assessments/{aid}/publish", {"confirm": True}, headers=h)
        self.assertEqual(st, 403)

        # Publish allowed with assessment:publish scope + confirm=True
        pub_tok = self.issue("publisher", scopes=["assessment:publish"])
        st, _, raw = self.req("POST", f"/api/agent/assessments/{aid}/publish", {"confirm": True}, headers=self.bearer(pub_tok["token"]))
        self.assertEqual(st, 200, raw)
        self.assertEqual(
            self.conn.execute("select grading_status from assessment_sessions where id=?", (aid,)).fetchone()[0],
            "published",
        )


if __name__ == "__main__":
    unittest.main()
