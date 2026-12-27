import json
import os
import unittest
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

from highschoolphysics import (
    db,
    learning,
    learning_views,
    student_learning as sl,
    daily,
    teacher_progress,
    question_difficulty,
    starmap,
    exam_statistics,
    wrong_causes,
    self_practice as sp,
)
from highschoolphysics.integration_protocol import Error, jcs, sha
from highschoolphysics.repository import PhysicsRepository
from highschoolphysics.errors import StateConflict, InvalidRequest, ResourceNotFound

CODE = "K.PEP2019.R1.C01.S01"
SCHOOL = "school-demo"
TEACHER = "user-teacher-li"


def req(**kw):
    return dict(request_id=str(uuid.uuid4()), **kw)


def question(repo, kind="single_choice", answer="B", tag=True, stem="合成题面"):
    q = repo.create_question(
        TEACHER,
        stem,
        {"A": "甲", "B": "乙", "C": "丙"} if kind in sl.CHOICE else {},
        {"answer": answer},
        "",
        kind,
        "单元测试",
        "高三",
        "",
        "medium",
        quality_status="reviewed",
    )
    if tag:
        repo.confirm_question_tags(
            TEACHER,
            q["id"],
            knowledge_node_ids=["kn-pep2019-r1-c01-s01"],
            ability_tag_ids=["ab-model-construction"],
            literacy_tag_ids=[repo.literacy_tags()[0]["id"]],
        )
    return q["id"]


class Practice(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ, HSP_SELF_PRACTICE_ENABLED="1", INTEGRATION_USER_KEYS="*", INTEGRATION_SCHOOL_ID=SCHOOL
        )
        env.start()
        self.addCleanup(env.stop)
        c = self.c = db.connect(":memory:")
        self.addCleanup(c.close)
        db.initialize_database(c)
        db.seed_demo_data(c)
        self.repo = PhysicsRepository(c)
        self.repo.resolve_review_item(TEACHER, "resp-1001-q2", "C", "核对")
        self.repo.grade_assessment(TEACHER, "assess-week-1", publish=True)
        learning.migrate(c)
        self.user = dict(c.execute("select * from users where id='stu-1001'").fetchone())
        self.teacher = dict(c.execute("select * from users where id=?", (TEACHER,)).fetchone())
        self.q = question(self.repo)

    def call(self, op, p=None, tid=None, **kw):
        return sp.api(self.repo, self.user, op, p, tid, **kw)

    def start(self, q=None, **kw):
        return self.call("next", req(question_id=q or self.q, **kw))["trial"]["trial_id"]

    def test_migration_empty_existing_legacy_and_conflict_rollback(self):
        c = self.c
        for existing in (False, True):
            if existing:
                sl.api(self.repo, self.user, "bank-start", dict(question_id=self.q, request_key="bank-old"))
            before = list(c.iterdump())
            for _ in range(2):
                db.migrate_integration_v1(c)
                self.assertEqual(before, list(c.iterdump()))
                self.assertEqual([], c.execute("pragma foreign_key_check").fetchall())
                self.assertEqual("ok", c.execute("pragma integrity_check").fetchone()[0])
        self.assertEqual("bank", c.execute("select source from student_bank_trials").fetchone()[0])
        c.execute("drop table integration_nonce")
        c.execute("drop table integration_base_purpose")
        c.execute("create table integration_base_purpose (other text)")
        with self.assertRaises(RuntimeError):
            db.migrate_integration_v1(c)
        self.assertFalse(c.execute("select 1 from sqlite_master where name='integration_nonce'").fetchone())

    def test_migration_from_baseline_and_no_implicit_learning(self):
        for populated in (False, True):
            c = db.connect(":memory:")
            self.addCleanup(c.close)
            db.initialize_database(c)
            with self.assertRaises(RuntimeError):
                db.migrate_integration_v1(c)
            db.seed_demo_data(c)
            with patch.object(db, "migrate_integration_v1"):
                learning.migrate(c)
            if populated:
                c.execute("""insert into student_bank_trials(id,school_id,student_id,question_id,question_version,
                    document_json,rule_json,tags_json,question_type,request_key)
                    values('legacy','school-demo','stu-1001','q-newton-1',1,'{}','{}','[]','fill','old')""")
                c.commit()
            nodes = [tuple(r) for r in c.execute("select * from knowledge_nodes")]
            db.migrate_integration_v1(c)
            after = list(c.iterdump())
            db.migrate_integration_v1(c)
            self.assertEqual(after, list(c.iterdump()))
            self.assertEqual(nodes, [tuple(r) for r in c.execute("select * from knowledge_nodes")])
            self.assertEqual([], c.execute("pragma foreign_key_check").fetchall())
            self.assertEqual("ok", c.execute("pragma integrity_check").fetchone()[0])
            if populated:
                self.assertEqual(
                    ("legacy", "legacy"),
                    tuple(c.execute("select source,purpose from student_bank_trials").fetchone()),
                )

    def test_migration_checks_first_run_repair_and_forced_restart(self):
        c = db.connect(":memory:")
        self.addCleanup(c.close)
        db.initialize_database(c)
        db.seed_demo_data(c)
        with patch.object(db, "migrate_integration_v1"):
            learning.migrate(c)
        trace = []
        c.set_trace_callback(lambda sql: trace.append(sql.lower()))
        for mode in ("first", "restart", "forced", "repair"):
            with self.subTest(mode=mode):
                if mode == "repair":
                    c.execute("drop index idx_flow_expiry")
                trace.clear()
                db.migrate_integration_v1(c, force_integrity_check=mode == "forced")
                if mode == "restart":
                    self.assertNotIn("pragma integrity_check", trace)
                else:
                    self.assertLess(trace.index("pragma foreign_key_check"), trace.index("commit"))
                    self.assertLess(trace.index("commit"), trace.index("pragma integrity_check"))

    def test_practice_class_scope_rechecks_membership_before_replay(self):
        from highschoolphysics.integration_identity import practice_enabled

        os.environ.pop("INTEGRATION_ALLOWED_CLASSES", None)
        payload = req(question_id=self.q)
        tid = self.call("next", payload)["trial"]["trial_id"]
        os.environ["INTEGRATION_ALLOWED_CLASSES"] = "   "
        self.assertTrue(practice_enabled(self.c, self.user))
        os.environ["INTEGRATION_ALLOWED_CLASSES"] = ",".join(f" 高三{i} 班 " for i in range(1, 19))
        for i in range(1, 19):
            self.c.execute("update class_groups set name=?", (f"高三{i}班",))
            self.assertTrue(practice_enabled(self.c, self.user))
        for name in ("高一19 班", "高一19班", "高三压测班"):
            with self.subTest(name=name):
                self.c.execute("update class_groups set name=?", (name,))
                self.c.commit()
                self.assertFalse(practice_enabled(self.c, self.user))
                for args in (("next", payload), ("get", None, tid), ("reveal", req(), tid), ("submit", req(), tid)):
                    with self.assertRaises(Error) as caught:
                        self.call(*args)
                    self.assertEqual(403, caught.exception.status)
        self.c.execute("update class_groups set name='高三18 班',status='inactive'")
        self.assertFalse(practice_enabled(self.c, self.user))
        self.c.execute("update class_groups set status='active'")
        self.assertTrue(practice_enabled(self.c, self.user))
        self.c.execute("update users set class_id=null where id=?", (self.user["id"],))
        self.assertFalse(practice_enabled(self.c, self.user))

    def test_allowed_name_in_other_school_or_old_year_is_insufficient(self):
        from highschoolphysics.integration_identity import practice_enabled

        os.environ["INTEGRATION_ALLOWED_CLASSES"] = "高三18班"
        self.c.execute("insert into schools(id,name,org_scope) values ('other','other','single-school')")
        for school, year in (("other", "2025-2026"), (SCHOOL, "2024-2025")):
            self.c.execute(
                "insert into class_groups(id,school_id,name,grade,school_year) values (?,?, '高三18班','高三',?)",
                (school, school, year),
            )
            self.c.execute("update users set class_id=? where id=?", (school, self.user["id"]))
            self.assertFalse(practice_enabled(self.c, self.user))

    def test_class_change_hides_practice_previews_in_history_and_wrongs(self):
        tid = self.start()
        self.call("submit", req(options=["A"]), tid)
        self.assertIn("合成题面", sl.history(self.repo, self.user))
        self.assertTrue(any(w["question_id"] == self.q for w in sl.wrongs(self.repo, self.user)))
        os.environ["INTEGRATION_ALLOWED_CLASSES"] = "高三18班"
        self.assertNotIn("合成题面", sl.history(self.repo, self.user))
        self.assertFalse(any(w["question_id"] == self.q for w in sl.wrongs(self.repo, self.user)))

    def test_zero_history_and_due(self):
        self.c.execute("update wrong_questions set is_active=0 where student_id=?", (self.user["id"],))
        self.c.commit()
        for module in ("today", "wrong", "home"):
            html = sl.page(self.repo, self.user, dict(module=[module]), "/physics")
            self.assertIn(
                "还没有错题。选一个知识点，先练一道。做错的选择题会自动收好，其他题由你自己决定。", html
            )
            self.assertIn("按知识点和难度练习", html)
        tid = self.start()
        result = self.call("submit", req(options=["A"]), tid)
        self.assertEqual(str(daily.today() + timedelta(days=1)), result["due"])
        self.assertIn(result["due"], sl.page(self.repo, self.user, {"module": ["today"]}))
        self.assertIn("app?trial=" + tid, sl.history(self.repo, self.user))
        groups = sl.group_wrongs(self.repo, self.user)
        self.assertEqual([], sl.due_groups(self.c, self.user["id"], groups))
        self.c.execute(
            "update student_bank_trials set submitted_at=?",
            ((datetime.now(learning.TZ) - timedelta(days=2)).isoformat(),),
        )
        self.c.commit()
        groups = sl.group_wrongs(self.repo, self.user)
        due = sl.due_groups(self.c, self.user["id"], groups)
        self.assertIn(result["trial"]["wrong_id"], daily.plan(self.repo, self.user, groups, due)["choice"])

    def test_filters_thresholds_and_whitelist(self):
        self.assertEqual(158, len(self.call("filters")["nodes"]))
        for credit, expected in [
            (29, "challenge"),
            (30, "advanced"),
            (50, "consolidate"),
            (70, "basic"),
            (90, "easy"),
        ]:
            self.assertEqual(
                (expected, False),
                sp.band(dict(correct_rate=credit / 100, label=question_difficulty.classify(credit, 100)), ""),
            )
        for d, b in [
            ("hard", "advanced"),
            ("容易", "basic"),
            ("送分", "easy"),
            ("待标注", "consolidate"),
            ("未知", "consolidate"),
        ]:
            self.assertEqual((b, True), sp.band({"correct_rate": None}, d))
        self.c.execute("update knowledge_nodes set enabled=0 where stable_code=?", (CODE,))
        self.c.commit()
        with self.assertRaises(Error):
            self.call("next", req(code=CODE, band=None))
        self.assertEqual("exhausted", self.call("next", req(code="K.PEP2019.R1.C01", band=None))["state"])
        self.start()

    def test_choice_idempotency_ownership_conflicts(self):
        p = req(question_id=self.q)
        x = self.call("next", p)
        self.assertEqual(self.call("next", p), x)
        t = x["trial"]
        tid = t["trial_id"]
        self.assertEqual("", t["answer"])
        self.assertNotIn("rule_json", t)
        for op, data in [
            ("reveal", req()),
            ("submit", req(options=["A", "A"])),
            ("submit", req(options=["D"])),
            ("submit", req(options=["A", "C"])),
            ("submit", req(options=["B"], extra=True)),
        ]:
            with self.assertRaises(Error):
                self.call(op, data, tid)
        with self.assertRaises(Error):
            sp.api(self.repo, dict(self.user, id="stu-1002"), "get", None, tid)
        with self.assertRaises(Error):
            self.call("submit", dict(request_id=p["request_id"], options=["A"]), tid)
        for op in ("bank-submit", "bank-add-wrong", "bank-solution"):
            with self.assertRaises(StateConflict):
                sl.api(self.repo, self.user, op, dict(trial_id=tid, answer="B"))
        with self.assertRaises(InvalidRequest):
            sl.api(self.repo, self.user, "bank-start", dict(question_id=self.q, request_key="practice-fake"))
        submit = req(options=["A"])
        result = self.call("submit", submit, tid)
        self.assertEqual(result, self.call("submit", submit, tid))
        self.assertEqual(result["trial"], self.call("next", p)["trial"])
        self.assertEqual(["B"], result["solution"]["missed"])
        self.assertEqual(["A"], result["solution"]["selected_wrong"])
        self.assertEqual([], result["solution"]["diagnostics"])
        with self.assertRaises(Error):
            self.call("submit", req(options=["B"]), tid)
        correct = self.call("submit", req(options=["B"]), self.start(again=True))
        self.assertIsNone(correct["due"])
        self.assertIsNone(correct["trial"]["wrong_id"])
        self.assertEqual(1, self.c.execute("select count(*) from student_personal_wrongs").fetchone()[0])

    def test_multiple_partial_and_diagnostic_fingerprint(self):
        q = question(self.repo, "multiple_choice", "AC")
        tid = self.start(q)
        d = dict(
            key="C",
            option_explanation="回看受力条件",
            knowledge_node_ids=["kn-pep2019-r1-c01-s01"],
            likely_misconception="",
            linked_action_index=None,
        )
        t = sl.owned_trial(self.c, self.user, tid)
        fp = sha(jcs({k: t[k] for k in ("document_json", "rule_json", "child_key")}))
        self.c.execute(
            "create table question_option_diagnostics(school_id,question_id,version,fingerprint,content_json)"
        )
        self.c.execute("insert into question_option_diagnostics values(?,?,1,?,?)", (SCHOOL, q, fp, jcs([d])))
        self.c.commit()
        result = self.call("submit", req(options=["A"]), tid)
        self.assertEqual("wrong", result["trial"]["outcome"])
        self.assertEqual([d], result["solution"]["diagnostics"])
        self.c.execute("update question_option_diagnostics set fingerprint='other'")
        self.c.commit()
        self.assertEqual([], self.call("reveal", req(), tid)["diagnostics"])
        full = self.call("submit", req(options=["C", "A"]), self.start(q, again=True))
        self.assertEqual("AC", full["trial"]["answer"])
        self.assertEqual("correct", full["trial"]["outcome"])

    def test_self_check_without_model(self):
        with patch("highschoolphysics.repository.generate_model_candidate_tags") as model:
            for decision in ("mastered", "add_wrong"):
                tid = self.start(question(self.repo, "experiment", "参考值"))
                with self.assertRaises(Error):
                    self.call("submit", req(decision=decision), tid)
                with self.assertRaises(Error):
                    self.call("submit", req(decision=decision, paper_checked=True), tid)
                self.assertIn("本题未收录评分标准", self.call("reveal", req(), tid)["rubric_html"])
                result = self.call("submit", req(decision=decision), tid)
                self.assertEqual(decision == "add_wrong", bool(result["trial"]["wrong_id"]))
                self.assertEqual("learn", sl.owned_trial(self.c, self.user, tid)["purpose"])
            model.assert_not_called()

    def test_atomic_round_trip_and_skips(self):
        p = req(code="K.PEP2019.R1.C01", band="consolidate")
        tid = self.call("next", p)["trial"]["trial_id"]
        with patch.object(sp, "add_wrong", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.call("submit", req(options=["C"]), tid)
        self.assertEqual("open", self.call("get", None, tid)["state"])
        end = req(code=CODE, band=None, skip_trial_id=tid)
        self.assertEqual("exhausted", self.call("next", end)["state"])
        self.assertEqual("skipped", self.call("get", None, tid)["state"])
        for op, data in [("next", p), ("submit", req(options=["B"])), ("reveal", req())]:
            with self.assertRaises(Error):
                self.call(op, data, tid)
        self.assertNotEqual(tid, self.start())
        self.assertEqual("exhausted", self.call("next", end)["state"])

    def test_active_reuse_mastery_delete_and_version(self):
        def wrong():
            return self.call("submit", req(options=["A"]), self.start(again=True))["trial"]["wrong_id"]

        a = wrong()
        self.assertEqual(a, wrong())
        sl.api(self.repo, self.user, "wrong-mastered", dict(wrong_id=a, confirmed=True))
        b = wrong()
        self.assertNotEqual(a, b)
        sl.api(self.repo, self.user, "wrong-delete", dict(wrong_id=b, confirmed=True))
        d = wrong()
        self.c.execute("update questions set version=version+1 where id=?", (self.q,))
        self.c.commit()
        e = wrong()
        self.assertNotEqual(d, e)
        self.assertEqual(
            {d, e}, {w["id"] for w in sl.wrongs(self.repo, self.user) if w["question_id"] == self.q}
        )
        sl.api(self.repo, self.user, "wrong-delete", dict(wrong_id=d, confirmed=True))
        self.assertIn(e, {w["id"] for w in sl.wrongs(self.repo, self.user)})

    def test_saved_document_child_and_no_analysis(self):
        c = self.c
        qs = [self.q, question(self.repo), question(self.repo)]
        c.execute("update questions set quality_status='draft' where id in (?,?,?)", qs)
        c.execute(
            """insert into parsed_question_items(id,school_id,parse_task_id,import_batch_id,item_index,stem,
            question_type,parser_name,parser_version,review_status,saved_question_id,disposition)
            select 'item',?,id,'import-week-1',1,'公共条件','experiment','test','1','saved',?,'active'
            from document_parse_tasks limit 1""",
            (SCHOOL, self.q),
        )
        c.execute(
            "insert into question_content_groups(id,school_id,source_item_id,created_by) values('g',?,'item',?)",
            (SCHOOL, TEACHER),
        )
        doc = dict(
            stem_md="公共条件",
            children=[
                dict(
                    key=str(i),
                    stem_md="单元" + str(i),
                    kind="fill",
                    answer_md="参考值",
                    answer_state="verified",
                    analysis_md="",
                )
                for i in range(3)
            ],
            answer_state="missing",
            options=[],
        )
        for n in (1, 2):
            c.execute(
                """insert into question_content_revisions(id,group_id,revision_no,document_json,content_sha256,
                review_state,answer_state,created_by,change_reason) values(?,'g',?,?,?,'verified','missing',?,'fixture')""",
                ("r" + str(n), n, jcs(doc), sha(jcs(doc)), TEACHER),
            )
        c.execute("update question_content_groups set current_revision_id='r2'")
        for i, q in enumerate(qs):
            c.execute("insert into question_content_bindings values(?,'g',?)", (q, str(i)))
        c.execute(
            """insert into import_item_publications(parsed_item_id,group_id,revision_id,published_review_revision,
            question_ids_json,published_by) values('item','g','r1',1,?,?)""",
            (jcs(qs), TEACHER),
        )
        c.commit()
        for i, q in enumerate(qs):
            t = sp.current(self.repo, SCHOOL, q)
            self.assertEqual(
                ("fill", "g", str(i), "rev:r2"),
                (t["question_type"], t["group_id"], t["child_key"], sp.version(t)),
            )
        first = self.call("next", req(code=CODE, band=None))
        self.assertEqual("open", first["state"])
        self.assertEqual("exhausted", self.call("next", req(code=CODE, band=None))["state"])
        c.execute("update parsed_question_items set disposition='excluded' where id='item'")
        self.assertIsNone(sp.eligible_question(self.repo, SCHOOL, self.q))
        c.execute("update question_content_groups set source_item_id=null where id='g'")
        self.assertTrue(sp.eligible_question(self.repo, SCHOOL, self.q))
        doc["children"][1]["answer_state"] = "missing"
        c.execute("update question_content_revisions set document_json=? where id='r2'", (jcs(doc),))
        self.assertIsNone(sp.eligible_question(self.repo, SCHOOL, qs[1]))
        self.assertTrue(sp.eligible_question(self.repo, SCHOOL, qs[2]))

    def test_unpublished_not_reachable_from_old_routes(self):
        self.c.execute("update questions set quality_status='reviewed' where id='q-newton-1'")
        self.assertTrue(sp.eligible_question(self.repo, SCHOOL, "q-newton-1"))
        self.c.execute("update assessment_sessions set grading_status='pending' where id='assess-week-1'")
        self.assertIsNone(sp.eligible_question(self.repo, SCHOOL, "q-newton-1"))
        with self.assertRaises(ResourceNotFound):
            sl.own_question(self.repo, self.user, "q-newton-1")
        self.assertNotIn("q-newton-1", sl.bank_page_data(self.repo, self.user, {})["items_html"])

    def test_off_switch_keeps_existing(self):
        tid = self.start()
        with patch.dict(os.environ, HSP_SELF_PRACTICE_ENABLED="0"):
            with self.assertRaises(Error):
                self.start()
            self.assertEqual("correct", self.call("submit", req(options=["B"]), tid)["trial"]["outcome"])

    def test_empty_install_restart_and_legacy_startup_guard(self):
        import tempfile
        from pathlib import Path
        from highschoolphysics import server

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.sqlite3"
            server.ensure_database(path)
            c = db.connect(path)
            before = list(c.iterdump())
            c.close()
            server.ensure_database(path)
            c = db.connect(path)
            self.assertEqual(before, list(c.iterdump()))
            self.assertFalse(c.execute("pragma foreign_key_check").fetchall())
            self.assertEqual("ok", c.execute("pragma integrity_check").fetchone()[0])
            c.close()
            legacy = Path(tmp) / "legacy.sqlite3"
            c = db.connect(legacy)
            db.initialize_database(c)
            db.seed_demo_data(c)
            before = list(c.iterdump())
            c.close()
            with self.assertRaises(RuntimeError):
                server.ensure_database(legacy)
            c = db.connect(legacy)
            self.assertEqual(before, list(c.iterdump()))
            c.close()

    def test_unpublished_after_submit_history_assets_and_wrongs(self):
        self.c.execute("update questions set quality_status='reviewed' where id='q-newton-1'")
        self.c.commit()
        tid = self.start("q-newton-1")
        t = sl.owned_trial(self.c, self.user, tid)
        with self.assertRaises(sl.PermissionDenied):
            sl.trial_solution_payload(t)
        key = sp.fields(t)[1]["options"][0]["key"]
        self.call("submit", req(options=[key]), tid)
        self.assertIn(tid, sl.history(self.repo, self.user))
        self.c.execute("update assessment_sessions set grading_status='pending' where id='assess-week-1'")
        self.c.commit()
        self.assertNotIn(tid, sl.history(self.repo, self.user))
        self.assertFalse(sl.wrongs(self.repo, self.user))
        with self.assertRaises(ResourceNotFound):
            sl.owned_trial(self.c, self.user, tid)
        with self.assertRaises(Error):
            self.call("get", None, tid)

    def test_exam_and_personal_representatives_keep_distinct_evidence(self):
        self.c.execute("update questions set quality_status='reviewed' where id='q-newton-1'")
        self.c.commit()
        tid = self.start("q-newton-1")
        t = sl.owned_trial(self.c, self.user, tid)
        key = next(
            o["key"] for o in sp.fields(t)[1]["options"] if o["key"] != json.loads(t["rule_json"])["answer"]
        )
        wid = self.call("submit", req(options=[key]), tid)["trial"]["wrong_id"]
        w = sl.wrongs(self.repo, self.user)
        self.assertEqual(1, len(w))
        self.assertFalse(w[0]["personal"])
        self.assertIn(wid, w[0]["_related"])
        self.assertNotEqual(wid, w[0]["id"])
        self.c.execute(
            "insert into student_mastered_wrongs values (?,?,?)",
            (self.user["id"], w[0]["id"], learning.now()),
        )
        self.c.commit()
        self.assertEqual(wid, sl.wrongs(self.repo, self.user, include_mastered=True)[0]["id"])

    def test_exam_context_distinguishes_confirmed_blank_score_only_and_correction(self):
        from highschoolphysics import integration_resources as resources
        from highschoolphysics.response_workflow import UNREADABLE_ANSWER

        w = sl.wrongs(self.repo, self.user)[0]
        ref = dict(kind="wrong", wrong_id=w["id"], question_id=w["question_id"])
        for outcome, answer, want in [
            ("wrong", UNREADABLE_ANSWER, None),
            ("wrong", "", None),
            ("wrong", "?", None),
            ("blank", "", dict(status="blank", answer="")),
            ("wrong", "A", dict(status="wrong", answer="A")),
        ]:
            self.c.execute(
                "update student_responses set outcome=?,final_answer=? where id=?",
                (outcome, answer, w["response_id"]),
            )
            t = resources.source(self.repo, self.user, ref)
            self.assertEqual(want, resources.context(self.c, SCHOOL, t)["attempt"])
        self.c.execute("update assessment_sessions set grading_status='pending'")
        with self.assertRaises(Error):
            resources.source(self.repo, self.user, ref)

    def test_report_trial_requires_a_single_unambiguous_root(self):
        c, uid = self.c, self.user["id"]
        now = learning.now()

        def trial(key, source="similar", parent=None):
            c.execute("""insert into student_bank_trials(id,school_id,student_id,question_id,
                question_version,document_json,rule_json,tags_json,question_type,request_key,
                source,submitted_at,outcome) values(?,?,?,?,1,'{}','{}','[]','fill',?,?,?,'wrong')""",
                (key, SCHOOL, uid, self.q, key, source, now))
            c.execute("insert into student_personal_wrongs values(?,?,?,?)", ("w-" + key, uid, key, now))
            if parent:
                c.execute("insert into daily_similar_links values(?,?,?,?,?,?)",
                          ("l-" + key, uid, "w-" + parent, self.q, key, now))

        def visible():
            return {r[0] for r in c.execute(f"select t.id from student_bank_trials t where {teacher_progress._REPORT_TRIAL}")}

        def sources(*keys):
            return wrong_causes.teacher_sources(c, SCHOOL, uid, jcs([["w-" + k, self.q, k] for k in keys]))

        for root in ("bank", "legacy", "self", "studyagent", "edusimu"):
            trial(root, root)
            trial(root + "-child", parent=root)
            trial(root + "-grandchild", parent=root + "-child")
        trial("old-linked", "legacy", "self")
        trial("old-linked-child", parent="old-linked")
        trial("missing")
        trial("dangling", parent="missing-wrong")
        trial("cycle-a", "legacy", "cycle-b")
        trial("cycle-b", "legacy", "cycle-a")
        trial("self-cycle", "legacy", "self-cycle")
        trial("cross-student", parent="bank")
        c.execute("update daily_similar_links set student_id='stu-1002' where trial_id='cross-student'")
        c.commit()
        self.assertEqual({"bank", "legacy", "bank-child", "legacy-child"}, visible())
        self.assertTrue(sources("legacy", "bank-child"))
        for bad in ("self-child", "studyagent-grandchild", "edusimu-grandchild", "bank-grandchild",
                    "old-linked-child", "missing", "dangling", "cycle-a", "cycle-b", "self-cycle"):
            self.assertFalse(sources("bank", bad), bad)
        with self.assertRaises(StateConflict):
            sl.api(self.repo, self.user, "bank-add-wrong", dict(trial_id="self-grandchild"))

    def test_golden_reports(self):
        c = self.c

        def snapshot():
            tables = (
                "papers",
                "assessment_sessions",
                "assessment_participants",
                "student_responses",
                "question_version_snapshots",
                "wrong_questions",
                "redo_attempts",
                "response_evidence",
            )
            rows = {
                t: [tuple(r) for r in c.execute("select * from " + t + " order by rowid")] for t in tables
            }
            rows["difficulty"] = question_difficulty.statistics(c, [self.q, "q-newton-1"])
            rows["class"] = daily._class_rates(c, self.user, sl.group_wrongs(self.repo, self.user))
            rows["teacher"] = teacher_progress.build(self.repo, self.teacher)
            rows["history"] = teacher_progress.build(
                self.repo, self.teacher, {"date": [str(daily.today() - timedelta(days=1))]}
            )
            rows["stars"] = starmap.build(self.repo, self.teacher)
            rows["export"] = learning_views.export_wrong_book(self.repo, self.teacher, "assess-week-1")
            rows["exam"] = learning_views.exams(self.repo, self.teacher, "assess-week-1")
            for s in c.execute("select * from question_version_snapshots"):
                answers = [
                    dict(r)
                    for r in c.execute("select * from student_responses where snapshot_id=?", (s["id"],))
                ]
                rows[s["id"]] = exam_statistics.question_statistics(dict(s), answers, len(answers))
            return rows

        from highschoolphysics import integration_receipts

        who = dict(
            school_id=SCHOOL,
            integration_auth="oidc",
            expected_subject="s1",
            oidc_issuer="https://id.example.test",
            campus_school_id=None,
            campus_external_id=None,
            expected_user_key="00000000-0000-4000-8000-000000000008",
        )
        before = snapshot()
        for i in range(60):
            tid = self.call("next", req(question_id=self.q, again=True), source=sp.NEW[i % 3])["trial"][
                "trial_id"
            ]
            self.call("submit", req(options=["A"]), tid)
        w = next(g for g in sl.group_wrongs(self.repo, self.user) if g["anchor"]["question_id"] == self.q)
        wid = w["id"]
        sl.api(
            self.repo,
            self.user,
            "personal-submit",
            dict(wrong_id=wid, answer="B", request_key="personal-redo"),
        )
        k, sources = wrong_causes.scope(w)
        c.execute(
            "insert into student_weak_knowledge_events(student_id,school_id,scope_key,group_key,sources_json,revision,tag_ids_json,request_key,created_at) values(?,?,?,?,?,1,?,?,?)",
            (
                self.user["id"],
                SCHOOL,
                k,
                w["key"],
                sources,
                jcs(["kn-pep2019-r1-c01-s01"]),
                "test",
                learning.now(),
            ),
        )
        c.execute(
            """insert into student_bank_trials(id,school_id,student_id,question_id,question_version,document_json,
                     rule_json,tags_json,question_type,request_key,source,submitted_at,outcome)
                     values('similar',?,'stu-1001','q-newton-1',1,'{}','{}','[]','fill','similar','similar',?,'correct')""",
            (SCHOOL, learning.now()),
        )
        c.execute(
            "insert into daily_similar_links values('l','stu-1001',?,?,'similar',?)",
            (wid, self.q, learning.now()),
        )
        c.commit()
        self.assertEqual(
            {}, daily._class_rates(c, dict(self.user, class_id=None), sl.group_wrongs(self.repo, self.user))
        )
        day = daily.today()
        stamp = int(datetime(day.year, day.month, day.day, 0, 0, tzinfo=learning.TZ).timestamp() * 1000)
        payload = dict(
            event_id=str(uuid.uuid4()),
            revision=1,
            hint_id=str(uuid.uuid4()),
            identity=who,
            question_id=self.q,
            version="q:1",
            child_key="",
            earliest_ms=stamp - 100,
            latest_ms=stamp + 1,
            day=None,
            status="pending",
            received_ms=stamp + 86400000,
        )
        with patch.object(integration_receipts, "resolve", return_value=self.user):
            integration_receipts.receive(c, payload)
            integration_receipts.receive(
                c, dict(payload, earliest_ms=stamp, day=str(day), revision=2, status="confirmed")
            )
            self.assertEqual(
                60, c.execute("select count(*) from student_bank_trials where purpose='learn'").fetchone()[0]
            )
            self.assertEqual("learn", c.execute("select purpose from student_personal_redos").fetchone()[0])
        after = snapshot()
        self.assertEqual([], [k for k in before if before[k] != after[k]])

    def test_drill_trial_notice_and_asset_versions(self):
        notice_text = "新功能刚上线，可能还不稳定，如遇异常欢迎反馈。"
        drill_html = sl.page(self.repo, self.user, {"module": ["drill"]})
        self.assertIn('data-trial-notice="drill"', drill_html)
        self.assertIn("试行版", drill_html)
        self.assertIn(notice_text, drill_html)
        self.assertIn("assets/student-learning.css?v=challenge-v2", drill_html)
        self.assertIn("assets/student-learning.js?v=challenge-v3", drill_html)

        tid = self.start()
        trial_html = sl.page(self.repo, self.user, {"trial": [tid]})
        self.assertIn('data-trial-notice="drill"', trial_html)
        self.assertIn(notice_text, trial_html)

        home_html = sl.page(self.repo, self.user, {"module": ["home"]})
        self.assertIn("drill-guide", home_html)
        self.assertIn('data-trial-notice="drill"', home_html)

        # Conventional pages & historical pages must not display the drill trial notice.
        for mod in ("history", "bank"):
            html = sl.page(self.repo, self.user, {"module": [mod]})
            self.assertNotIn("data-trial-notice", html)

        # Legacy bank trial must not display the self-practice drill trial notice.
        bank_trial = sl.api(self.repo, self.user, "bank-start", dict(question_id=self.q, request_key="legacy-bank"))
        bank_tid = bank_trial["url"].split("trial=", 1)[1]
        legacy_html = sl.page(self.repo, self.user, {"trial": [bank_tid]})
        self.assertNotIn('data-trial-notice="drill"', legacy_html)

        # Disabled self-practice must not render drill entry or trial notice on home/today.
        with patch.dict(os.environ, HSP_SELF_PRACTICE_ENABLED="0"):
            disabled_home = sl.page(self.repo, self.user, {"module": ["home"]})
            self.assertNotIn("drill-guide", disabled_home)
            self.assertNotIn("data-trial-notice", disabled_home)
