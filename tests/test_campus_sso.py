import http.client
from http.cookies import SimpleCookie
from io import BytesIO
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from highschoolphysics import campus_sso, integration, integration_identity, learning
from highschoolphysics.auth import AuthService
from highschoolphysics.db import bootstrap_admin, connect, initialize_database
from highschoolphysics.security import hash_password, hash_token
from highschoolphysics.integration_protocol import jcs, sha
from tests.http_support import LivePhysicsServer


def _write_config(path, *, project_id="hsp-project", student=None, teacher=None, **extra):
    payload = {
        "token_url": "https://center.example.test/moCenter/mpcmd.ashx",
        "school_id": "school-campus-1",
        "project_id": project_id,
        "roster": {
            "student": student if student is not None else {},
            "teacher": teacher if teacher is not None else {},
        },
        **extra,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return payload


def _parse_set_cookies(set_cookie_values):
    jar = SimpleCookie()
    for value in set_cookie_values:
        jar.load(value)
    return jar


class CampusSsoUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="hsp-campus-sso-")
        self.root = Path(self.tmpdir.name)
        self.db_path = self.root / "test.sqlite3"
        self.conn = connect(self.db_path)
        initialize_database(self.conn)
        bootstrap_admin(
            self.conn,
            username="admin",
            display_name="系统管理员",
            password_hash=hash_password("AdminPass123"),
            school_name="统一学习平台",
        )
        self.school_id = self.conn.execute("select id from schools limit 1").fetchone()["id"]
        self.config_path = self.root / "config.json"
        self.config = _write_config(
            self.config_path,
            student={
                "2026001": {
                    "number": "2026001",
                    "name": "张同学",
                    "grade_level": "高一",
                    "class_name": "高一1班",
                    "unique_name_in_class": True,
                },
                "2026002": {
                    "number": "2026002",
                    "name": "李同学",
                    "grade_level": "高二",
                    "class_name": "高二10班",
                    "unique_name_in_class": True,
                },
                "2026003": {
                    "number": "2026003",
                    "name": "王重名",
                    "grade_level": "高二",
                    "class_name": "高二10班",
                    "unique_name_in_class": False,
                },
                "2026999": {
                    "number": "2026999",
                    "name": "被禁用同学",
                    "grade_level": "高一",
                    "class_name": "高一1班",
                    "unique_name_in_class": True,
                },
            },
            teacher={
                "13800000001": {
                    "number": "13800000001",
                    "name": "赵老师",
                    "uses_staff_id": False,
                },
                "staff-t-02": {
                    "number": "staff-t-02",
                    "name": "钱老师",
                    "uses_staff_id": True,
                },
                "staff-t-03": {
                    "number": "staff-t-03",
                    "name": "孙老师",
                    "uses_staff_id": False,
                },
            },
            blocked_student_numbers=["2026999"],
        )
        self.env_patch = patch.dict(
            os.environ,
            {"HSP_CAMPUS_SSO_CONFIG_FILE": str(self.config_path)},
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def tearDown(self):
        self.conn.close()
        self.tmpdir.cleanup()

    def _student_identity(self, *, external_id="ext-stu-1", number="2026001", name="张同学"):
        return {
            "school_id": "school-campus-1",
            "external_id": external_id,
            "number": number,
            "role": "student",
            "name": name,
        }

    def _teacher_identity(self, *, external_id="ext-tch-1", number="13800000001", name="赵老师"):
        return {
            "school_id": "school-campus-1",
            "external_id": external_id,
            "number": number,
            "role": "teacher",
            "name": name,
        }

    def test_verify_campus_token_checks_url_redirects_scope_role_and_limits(self):
        payload = {
            "result": "0",
            "data": {
                "scid": "school-campus-1",
                "projectID": "hsp-project",
                "_id": "ext-1",
                "number": "2026001",
                "name": "　张同学 ",
                "userType": 3,
            },
        }

        class FakeOpener:
            def open(self, request, *, timeout):
                self.timeout = timeout
                assert timeout == 5
                assert parse_qs(urlsplit(request.full_url).query) == {
                    "cmd": ["API"],
                    "mode": ["getTokenInfo"],
                    "cfg": ["opaque+/="],
                }
                return BytesIO(json.dumps(payload).encode("utf-8"))

        def fake_builder(handler):
            self.assertIsNone(handler.redirect_request(None, None, None, None, None, None))
            return FakeOpener()

        with patch("highschoolphysics.campus_sso.build_opener", fake_builder):
            identity = campus_sso.verify_campus_token("opaque+/=", self.config)
            self.assertEqual(
                identity,
                {
                    "school_id": "school-campus-1",
                    "external_id": "ext-1",
                    "number": "2026001",
                    "role": "student",
                    "name": "张同学",
                },
            )

            # Reject wrong projectID, bool userType, unsupported userType=1
            payload["data"]["projectID"] = "other-project"
            with self.assertRaises(campus_sso.CampusLoginError) as ctx:
                campus_sso.verify_campus_token("opaque+/=", self.config)
            self.assertEqual(ctx.exception.status, 403)

            payload["data"]["projectID"] = "hsp-project"
            payload["data"]["userType"] = True
            with self.assertRaises(campus_sso.CampusLoginError):
                campus_sso.verify_campus_token("opaque+/=", self.config)

            payload["data"]["userType"] = 1
            with self.assertRaises(campus_sso.CampusLoginError):
                campus_sso.verify_campus_token("opaque+/=", self.config)

            # Reject invalid tokens locally
            for bad_token in ("", "has space", "x" * 4097):
                with self.assertRaises(campus_sso.CampusLoginError) as bad_ctx:
                    campus_sso.verify_campus_token(bad_token, self.config)
                self.assertEqual(bad_ctx.exception.status, 401)

    def test_verify_campus_token_handles_network_or_oversized_response(self):
        class OversizedOpener:
            def open(self, request, *, timeout):
                return BytesIO(b"a" * (512 * 1024 + 10))

        with patch("highschoolphysics.campus_sso.build_opener", lambda _h: OversizedOpener()):
            with self.assertRaises(campus_sso.CampusLoginError) as ctx:
                campus_sso.verify_campus_token("tok", self.config)
            self.assertEqual(ctx.exception.status, 503)

        class BrokenOpener:
            def open(self, request, *, timeout):
                raise OSError("connection refused")

        with patch("highschoolphysics.campus_sso.build_opener", lambda _h: BrokenOpener()):
            with self.assertRaises(campus_sso.CampusLoginError) as ctx:
                campus_sso.verify_campus_token("tok", self.config)
            self.assertEqual(ctx.exception.status, 503)

    def test_first_login_binds_existing_student_by_student_no_and_reuses(self):
        self.conn.execute(
            "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
            ("class-old-1", self.school_id, "高一1班", "高一", "2025-2026", "active"),
        )
        self.conn.execute(
            """
            insert into users(id, school_id, username, display_name, role, class_id, student_no, enrollment_year, status, password_hash, must_change_password)
            values(?,?,?,?,?,?,?,?,?,?,1)
            """,
            ("stu-old-1", self.school_id, "old_login_name", "张同学", "student", "class-old-1", "2026001", "1", "active", "keep-hash"),
        )
        self.conn.commit()

        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=self._student_identity()):
            ticket = campus_sso.prepare_campus_login(self.conn, "tok-1")
        user = campus_sso.confirm_campus_login(self.conn, ticket)
        self.assertEqual(user["id"], "stu-old-1")
        self.assertEqual(user["username"], "old_login_name")
        self.assertEqual(user["class_id"], "class-old-1")

        # Password hash and original account count remain intact.
        row = self.conn.execute("select password_hash from users where id = 'stu-old-1'").fetchone()
        self.assertEqual(row["password_hash"], "keep-hash")
        self.assertEqual(self.conn.execute("select count(*) from users where role = 'student'").fetchone()[0], 1)

        # Second login reuses binding and rejects impostor external_id.
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=self._student_identity()):
            ticket2 = campus_sso.prepare_campus_login(self.conn, "tok-2")
        self.assertEqual(campus_sso.confirm_campus_login(self.conn, ticket2)["id"], "stu-old-1")

        with patch(
            "highschoolphysics.campus_sso.verify_campus_token",
            return_value=self._student_identity(external_id="impostor-id"),
        ):
            bad_ticket = campus_sso.prepare_campus_login(self.conn, "tok-3")
        with self.assertRaises(campus_sso.CampusLoginError) as ctx:
            campus_sso.confirm_campus_login(self.conn, bad_ticket)
        self.assertEqual(ctx.exception.status, 403)

    def test_first_login_matches_pinyin_account_by_unique_name_in_class_even_with_class_format_diff(self):
        # Empty legacy duplicate class + populated studyagent-class with "高二10" (without "班")
        self.conn.execute(
            "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
            ("class-studyagent-15", self.school_id, "10", "高二", "2025-2026", "active"),
        )
        self.conn.execute(
            "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
            ("studyagent-class-10", self.school_id, "高二10", "高二", "2025-2026", "active"),
        )
        self.conn.execute(
            """
            insert into users(id, school_id, username, display_name, role, class_id, student_no, enrollment_year, status, password_hash)
            values(?,?,?,?,?,?,?,?,?,?)
            """,
            ("stu-pinyin-1", self.school_id, "litongxue01", "李同学", "student", "studyagent-class-10", "", "2", "active", "sso-managed"),
        )
        self.conn.commit()

        identity = self._student_identity(external_id="ext-li", number="2026002", name="李同学")
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=identity):
            ticket = campus_sso.prepare_campus_login(self.conn, "tok-li")
        user = campus_sso.confirm_campus_login(self.conn, ticket)
        self.assertEqual(user["id"], "stu-pinyin-1")
        self.assertEqual(user["username"], "litongxue01")
        self.assertEqual(self.conn.execute("select count(*) from users where role = 'student'").fetchone()[0], 1)

    def test_ambiguous_or_cross_class_or_inactive_existing_accounts_are_rejected(self):
        self.conn.execute(
            "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
            ("class-g1-2", self.school_id, "高一2班", "高一", "2025-2026", "active"),
        )
        self.conn.execute(
            "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
            ("class-g2-10", self.school_id, "高二10班", "高二", "2025-2026", "active"),
        )
        # Same name in different class of the same grade ("张同学" in 高一2班 instead of 高一1班)
        self.conn.execute(
            "insert into users(id, school_id, username, display_name, role, class_id, status, password_hash) values(?,?,?,?,?,?,?,?)",
            ("stu-diff-class", self.school_id, "zhangtongxue", "张同学", "student", "class-g1-2", "active", "sso-managed"),
        )
        # Same name with unique_name_in_class=False
        self.conn.execute(
            "insert into users(id, school_id, username, display_name, role, class_id, status, password_hash) values(?,?,?,?,?,?,?,?)",
            ("stu-non-unique", self.school_id, "wangcm", "王重名", "student", "class-g2-10", "active", "sso-managed"),
        )
        # Inactive user matching number
        self.conn.execute(
            "insert into users(id, school_id, username, display_name, role, class_id, student_no, status, password_hash) values(?,?,?,?,?,?,?,?,?)",
            ("stu-inactive", self.school_id, "2026002", "李同学", "student", "class-g2-10", "2026002", "inactive", "sso-managed"),
        )
        self.conn.commit()

        for ident in (
            self._student_identity(),
            self._student_identity(external_id="ext-w", number="2026003", name="王重名"),
            self._student_identity(external_id="ext-li", number="2026002", name="李同学"),
        ):
            with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=ident):
                ticket = campus_sso.prepare_campus_login(self.conn, "tok")
            with self.assertRaises(campus_sso.CampusLoginError) as ctx:
                campus_sso.confirm_campus_login(self.conn, ticket)
            self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(self.conn.execute("select count(*) from users where role = 'student'").fetchone()[0], 3)

    def test_cross_grade_real_homonym_creates_independent_account_without_polluting_existing(self):
        self.conn.executemany(
            "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
            [
                ("class-g3-1", self.school_id, "高三1班", "高三", "2025-2026", "active"),
                ("class-g3-18-prefix", self.school_id, "高三18班", "", "2025-2026", "active"),
            ],
        )
        self.conn.executemany(
            """
            insert into users(id, school_id, username, display_name, role, class_id, student_no, enrollment_year, status, password_hash)
            values(?,?,?,?,?,?,?,?,?,?)
            """,
            [
                ("stu-g3-1", self.school_id, "zhang_g3", "张同学", "student", "class-g3-1", "2023001", "3", "active", "keep-g3-hash"),
                ("stu-g3-2", self.school_id, "li_g3", "李同学", "student", "class-g3-18-prefix", "2023002", "3", "active", "keep-g3-li"),
            ],
        )
        self.conn.commit()
        g3_before = dict(self.conn.execute("select * from users where id = 'stu-g3-1'").fetchone())

        # 高一 student with unique_name_in_class=True and explicit cross-grade existing 高三 student
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=self._student_identity()):
            ticket1 = campus_sso.prepare_campus_login(self.conn, "tok-g1")
        user1 = campus_sso.confirm_campus_login(self.conn, ticket1)
        self.assertNotEqual(user1["id"], "stu-g3-1")
        self.assertEqual(user1["username"], "2026001")
        self.assertEqual(user1["student_no"], "2026001")
        self.assertEqual(user1["enrollment_year"], "1")
        cg1 = self.conn.execute("select grade, name from class_groups where id = ?", (user1["class_id"],)).fetchone()
        self.assertEqual((cg1["grade"], cg1["name"]), ("高一", "高一1班"))

        # Existing 高三 student record and campus bindings remain completely untouched
        g3_after = dict(self.conn.execute("select * from users where id = 'stu-g3-1'").fetchone())
        self.assertEqual(g3_before, g3_after)
        self.assertIsNone(self.conn.execute("select 1 from campus_accounts where user_id = 'stu-g3-1'").fetchone())

        # 高二 student vs existing 高三 student whose class has empty grade but explicit "高三" prefix
        li_ident = self._student_identity(external_id="ext-li-g2", number="2026002", name="李同学")
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=li_ident):
            ticket2 = campus_sso.prepare_campus_login(self.conn, "tok-g2")
        user2 = campus_sso.confirm_campus_login(self.conn, ticket2)
        self.assertNotEqual(user2["id"], "stu-g3-2")
        self.assertEqual(user2["username"], "2026002")
        self.assertEqual(user2["enrollment_year"], "2")
        self.assertEqual(self.conn.execute("select count(*) from users where role = 'student'").fetchone()[0], 4)

    def test_cross_grade_homonym_boundaries_fail_closed(self):
        base_entry = {
            "number": "2026001",
            "name": "张同学",
            "grade_level": "高一",
            "class_name": "高一1班",
            "unique_name_in_class": True,
        }
        cases = [
            (
                "same_grade_different_class",
                [("c1", "高一2班", "高一", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry),
            ),
            (
                "existing_empty_grade_no_prefix_numeric",
                [("c1", "2班", "", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry),
            ),
            (
                "existing_empty_grade_no_prefix_named",
                [("c1", "实验班", "", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry),
            ),
            (
                "existing_unknown_grade_label",
                [("c1", "高三1班", "未分班", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry),
            ),
            (
                "existing_conflicting_grade_and_prefix",
                [("c1", "高一2班", "高三", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry),
            ),
            (
                "existing_without_class",
                [("c1", "高三1班", "高三", "2025-2026", "active")],
                [("u1", None, "active")],
                dict(base_entry),
            ),
            (
                "entry_missing_grade_key",
                [("c1", "高三1班", "高三", "2025-2026", "active")],
                [("u1", "c1", "active")],
                {k: v for k, v in base_entry.items() if k != "grade_level"},
            ),
            (
                "entry_empty_grade_even_with_class_prefix",
                [("c1", "高三1班", "高三", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry, grade_level=""),
            ),
            (
                "entry_unknown_grade",
                [("c1", "高三1班", "高三", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry, grade_level="初三"),
            ),
            (
                "entry_conflicting_class_prefix",
                [("c1", "高三1班", "高三", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry, grade_level="高一", class_name="高二1班"),
            ),
            (
                "unique_name_in_class_false",
                [("c1", "高三1班", "高三", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry, unique_name_in_class=False),
            ),
            (
                "unique_name_in_class_missing",
                [("c1", "高三1班", "高三", "2025-2026", "active")],
                [("u1", "c1", "active")],
                {k: v for k, v in base_entry.items() if k != "unique_name_in_class"},
            ),
            (
                "unique_name_in_class_truthy_non_bool",
                [("c1", "高三1班", "高三", "2025-2026", "active")],
                [("u1", "c1", "active")],
                dict(base_entry, unique_name_in_class=1),
            ),
            (
                "multi_match_one_cross_grade_one_unknown_grade",
                [
                    ("c1", "高三1班", "高三", "2025-2026", "active"),
                    ("c2", "实验班", "", "2025-2026", "active"),
                ],
                [("u1", "c1", "active"), ("u2", "c2", "active")],
                dict(base_entry),
            ),
            (
                "multi_match_one_cross_grade_one_same_grade",
                [
                    ("c1", "高三1班", "高三", "2025-2026", "active"),
                    ("c2", "高一2班", "高一", "2025-2026", "active"),
                ],
                [("u1", "c1", "active"), ("u2", "c2", "active")],
                dict(base_entry),
            ),
            (
                "multi_match_one_cross_grade_one_historical_year",
                [
                    ("c1", "高三1班", "高三", "2025-2026", "active"),
                    ("c2", "高三2班", "高三", "2024-2025", "active"),
                ],
                [("u1", "c1", "active"), ("u2", "c2", "active")],
                dict(base_entry),
            ),
            (
                "multi_match_one_cross_grade_one_inactive_user",
                [("c1", "高三1班", "高三", "2025-2026", "active")],
                [("u1", "c1", "active"), ("u2", "c1", "inactive")],
                dict(base_entry),
            ),
        ]

        for label, classes, users, entry in cases:
            with self.subTest(case=label):
                self.conn.execute("delete from campus_accounts")
                self.conn.execute("delete from users where role = 'student'")
                self.conn.execute("delete from class_groups")
                self.conn.executemany(
                    "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
                    [(cid, self.school_id, cname, cgrade, cyear, cstatus) for cid, cname, cgrade, cyear, cstatus in classes],
                )
                self.conn.executemany(
                    "insert into users(id, school_id, username, display_name, role, class_id, status, password_hash) values(?,?,?,?,?,?,?,?)",
                    [(uid, self.school_id, f"old_{uid}", "张同学", "student", cid, ustatus, "keep") for uid, cid, ustatus in users],
                )
                self.conn.commit()
                with self.assertRaises(campus_sso.CampusLoginError) as ctx:
                    campus_sso._existing_account(
                        self.conn, self.school_id, self._student_identity(), entry, school_year="2025-2026",
                    )
                self.assertEqual(ctx.exception.status, 403)

        # Non-student role (teacher) with same name is always rejected even with student-like fields
        self.conn.execute(
            "insert into users(id, school_id, username, display_name, role, status, password_hash) values(?,?,?,?,?,?,?)",
            ("tch-same-name", self.school_id, "other_zhao", "赵老师", "teacher", "active", "keep"),
        )
        self.conn.commit()
        with self.assertRaises(campus_sso.CampusLoginError) as ctx:
            campus_sso._existing_account(
                self.conn,
                self.school_id,
                self._teacher_identity(),
                {"name": "赵老师", "grade_level": "高一", "class_name": "高一1班", "unique_name_in_class": True},
                school_year="2025-2026",
            )
        self.assertEqual(ctx.exception.status, 403)

    def test_prebound_account_claims_existing_user_atomically(self):
        self.conn.execute(
            "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
            ("class-g2-11", self.school_id, "高二11班", "高二", "2025-2026", "active"),
        )
        self.conn.execute(
            "insert into users(id, school_id, username, display_name, role, class_id, status, password_hash) values(?,?,?,?,?,?,?,?)",
            ("stu-prebound", self.school_id, "zhang_old", "张同学", "student", "class-g2-11", "active", "old"),
        )
        self.conn.commit()

        campus_sso.bind_campus_account(self.conn, "school-campus-1", "2026001", "stu-prebound")
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=self._student_identity()):
            ticket = campus_sso.prepare_campus_login(self.conn, "tok")
        user = campus_sso.confirm_campus_login(self.conn, ticket)
        self.assertEqual(user["id"], "stu-prebound")
        acct = self.conn.execute("select * from campus_accounts where user_id = 'stu-prebound'").fetchone()
        self.assertEqual(acct["external_id"], "ext-stu-1")

    def test_auto_creates_new_student_and_class_and_respects_blocked_numbers(self):
        # Empty legacy class vs populated studyagent-class
        self.conn.execute(
            "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
            ("class-studyagent-15", self.school_id, "10", "高二", "2025-2026", "active"),
        )
        self.conn.execute(
            "insert into class_groups(id, school_id, name, grade, school_year, status) values(?,?,?,?,?,?)",
            ("studyagent-class-10", self.school_id, "高二10", "高二", "2025-2026", "active"),
        )
        self.conn.commit()

        # Student 1: class "高一1班" does not exist yet -> auto-creates class_groups row
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=self._student_identity()):
            ticket1 = campus_sso.prepare_campus_login(self.conn, "tok-1")
        user1 = campus_sso.confirm_campus_login(self.conn, ticket1)
        self.assertEqual(user1["username"], "2026001")
        self.assertEqual(user1["student_no"], "2026001")
        self.assertEqual(user1["enrollment_year"], "1")
        cg1 = self.conn.execute("select * from class_groups where id = ?", (user1["class_id"],)).fetchone()
        self.assertIsNotNone(cg1)
        self.assertEqual((cg1["grade"], cg1["name"], cg1["school_year"]), ("高一", "高一1班", "2025-2026"))

        # Student 2: class "高二10班" matches existing studyagent-class-10
        with patch(
            "highschoolphysics.campus_sso.verify_campus_token",
            return_value=self._student_identity(external_id="ext-2", number="2026002", name="李同学"),
        ):
            ticket2 = campus_sso.prepare_campus_login(self.conn, "tok-2")
        user2 = campus_sso.confirm_campus_login(self.conn, ticket2)
        self.assertEqual(user2["class_id"], "studyagent-class-10")
        self.assertEqual(user2["enrollment_year"], "2")

        # Blocked student number cannot auto-create
        with patch(
            "highschoolphysics.campus_sso.verify_campus_token",
            return_value=self._student_identity(external_id="ext-blk", number="2026999", name="被禁用同学"),
        ):
            ticket_blk = campus_sso.prepare_campus_login(self.conn, "tok-blk")
        with self.assertRaises(campus_sso.CampusLoginError) as ctx:
            campus_sso.confirm_campus_login(self.conn, ticket_blk)
        self.assertEqual(ctx.exception.status, 403)
        self.assertIsNone(self.conn.execute("select 1 from users where username = '2026999'").fetchone())

    def test_current_class_resolution_ignores_historical_and_inactive_matches(self):
        grade, name, year = "高一", "高一1班", "2026-2027"
        school = self.school_id
        retired = "campus-class-" + sha(f"{school}:{year}:{grade}:{name}")[:12]
        self.conn.executemany(
            "insert into class_groups(id,school_id,name,grade,school_year,status) values(?,?,?,?,?,?)",
            [("historical", school, name, grade, "2025-2026", "active"),
             ("older", school, name, grade, "2024-2025", "active"),
             (retired, school, name, grade, year, "inactive"),
             ("current-other", school, "高一2班", grade, year, "active")],
        )
        self.conn.commit()
        with patch.object(campus_sso, "verify_campus_token", return_value=self._student_identity()):
            ticket = campus_sso.prepare_campus_login(self.conn, "first")
            user = campus_sso.confirm_campus_login(self.conn, ticket)
            self.assertEqual(retired + "-2", user["class_id"])
            self.conn.execute("update users set class_id='historical' where id=?", (user["id"],))
            self.conn.commit()
            ticket = campus_sso.prepare_campus_login(self.conn, "again")
            user = campus_sso.confirm_campus_login(self.conn, ticket)
            self.assertEqual(retired + "-2", user["class_id"])
        self.assertEqual((year, "active"), tuple(self.conn.execute(
            "select school_year,status from class_groups where id=?", (user["class_id"],)
        ).fetchone()))

    def test_epoch_column_is_nullable_idempotent_and_preserves_legacy_rows(self):
        from contextlib import closing

        with closing(connect(":memory:")) as legacy:
            legacy.execute("create table auth_sessions(token_hash text primary key, source text)")
            legacy.execute("insert into auth_sessions(token_hash,source) values('old','campus_sso')")
            campus_sso.migrate(legacy)
            campus_sso.migrate(legacy)
            legacy.execute("insert into auth_sessions(token_hash,source) values('rollback','sso')")
            self.assertEqual([("old","campus_sso",None,1), ("rollback","sso",None,None)], [tuple(row) for row in legacy.execute(
                "select token_hash,source,campus_epoch_hash,campus_owner_ts from auth_sessions order by token_hash"
            )])

    def test_teacher_phone_and_staff_id_matching_and_auto_creation(self):
        # Pre-existing teacher matching by username == number
        self.conn.execute(
            "insert into users(id, school_id, username, display_name, role, status, password_hash) values(?,?,?,?,?,?,?)",
            ("tch-existing", self.school_id, "13800000001", "赵老师", "teacher", "active", "old-hash"),
        )
        self.conn.commit()

        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=self._teacher_identity()):
            ticket1 = campus_sso.prepare_campus_login(self.conn, "tok-t1")
        tch1 = campus_sso.confirm_campus_login(self.conn, ticket1)
        self.assertEqual(tch1["id"], "tch-existing")

        # Teacher without phone using external_id when uses_staff_id=True -> auto-creates teacher without classes
        staff_ident = self._teacher_identity(external_id="staff-t-02", number="placeholder-no-phone", name="钱老师")
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=staff_ident):
            ticket2 = campus_sso.prepare_campus_login(self.conn, "tok-t2")
        tch2 = campus_sso.confirm_campus_login(self.conn, ticket2)
        self.assertEqual(tch2["role"], "teacher")
        self.assertEqual(tch2["username"], "staff-t-02")
        self.assertIsNone(tch2["class_id"])
        self.assertEqual(
            self.conn.execute("select count(*) from teacher_classes where teacher_id = ?", (tch2["id"],)).fetchone()[0],
            0,
        )

        # Teacher without uses_staff_id=True cannot match by external_id
        disallowed_ident = self._teacher_identity(external_id="staff-t-03", number="placeholder-no-phone", name="孙老师")
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=disallowed_ident):
            with self.assertRaises(campus_sso.CampusLoginError) as ctx:
                campus_sso.prepare_campus_login(self.conn, "tok-t3")
            self.assertEqual(ctx.exception.status, 403)

    def test_confirmation_ticket_is_one_time_and_rejects_expired(self):
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=self._student_identity()):
            ticket = campus_sso.prepare_campus_login(self.conn, "tok")
        campus_sso.confirm_campus_login(self.conn, ticket)
        with self.assertRaises(campus_sso.CampusLoginError) as ctx:
            campus_sso.confirm_campus_login(self.conn, ticket)
        self.assertEqual(ctx.exception.status, 401)

        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=self._student_identity()):
            ticket2 = campus_sso.prepare_campus_login(self.conn, "tok2")
        self.conn.execute("update campus_login_attempts set expires_at = 1")
        self.conn.commit()
        self.assertIsNone(campus_sso.pending_campus_login(self.conn, ticket2))
        with self.assertRaises(campus_sso.CampusLoginError) as exp_ctx:
            campus_sso.confirm_campus_login(self.conn, ticket2)
        self.assertEqual(exp_ctx.exception.status, 401)


class CampusSsoHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="hsp-campus-http-")
        self.root = Path(self.tmpdir.name)
        self.db_path = self.root / "http.sqlite3"
        self.config_path = self.root / "config.json"
        _write_config(
            self.config_path,
            student={
                "2026101": {
                    "number": "2026101",
                    "name": "陈新生",
                    "grade_level": "高一",
                    "class_name": "高一2班",
                    "unique_name_in_class": True,
                },
            },
            teacher={
                "13900000001": {
                    "number": "13900000001",
                    "name": "周新师",
                    "uses_staff_id": False,
                },
            },
        )
        self.env_patch = patch.dict(
            os.environ,
            {
                "HSP_CAMPUS_SSO_CONFIG_FILE": str(self.config_path),
                "HSP_CAMPUS_SSO_ALLOW_HTTP": "true",
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.server = LivePhysicsServer(self.db_path, seed=True)
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.server.address, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            payload = response.read()
            return response.status, response.headers, payload
        finally:
            conn.close()

    def _complete_login(self, entry_path, identity, *, extra_headers=None):
        headers = dict(extra_headers or {})
        with patch("highschoolphysics.campus_sso.verify_campus_token", return_value=identity):
            status, resp_headers, body = self._request("GET", entry_path, headers=headers)
        self.assertEqual(status, 303)
        self.assertEqual(resp_headers["Location"], "/sso/confirm")
        self.assertEqual(resp_headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(resp_headers["X-Frame-Options"], "DENY")
        self.assertIn("no-store", resp_headers["Cache-Control"])
        cookies = _parse_set_cookies(resp_headers.get_all("Set-Cookie") or [])
        ticket = cookies["hsp_campus_confirmation"].value
        expected_cookie_path = (headers.get("X-Forwarded-Prefix", "").rstrip("/")) + "/sso/confirm"
        self.assertEqual(cookies["hsp_campus_confirmation"]["path"], expected_cookie_path)
        self.assertTrue(cookies["hsp_campus_confirmation"]["httponly"])
        if headers.get("X-Forwarded-Proto") == "https":
            self.assertTrue(cookies["hsp_campus_confirmation"]["secure"])
        else:
            self.assertFalse(cookies["hsp_campus_confirmation"]["secure"])

        prior = headers.get("Cookie", "")
        confirm_headers = {**headers, "Cookie": "; ".join(filter(None, (prior, f"hsp_campus_confirmation={ticket}")))}
        status, form_headers, form_body = self._request("GET", "/sso/confirm", headers=confirm_headers)
        self.assertEqual(status, 200)
        self.assertEqual(form_headers["X-Frame-Options"], "DENY")
        form_html = form_body.decode("utf-8")
        self.assertIn(identity["name"], form_html)
        confirmation = re.search(r'name="confirmation" value="([^"]+)"', form_html).group(1)

        # Wrong confirmation token returns 403 and creates no user
        bad_status, _, _ = self._request(
            "POST",
            "/sso/confirm",
            body=urlencode({"confirmation": "wrong-token"}),
            headers={**confirm_headers, "Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(bad_status, 403)

        # Missing confirmation token in empty form also returns 403
        missing_status, _, _ = self._request(
            "POST",
            "/sso/confirm",
            body="",
            headers={**confirm_headers, "Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(missing_status, 403)

        post_status, post_headers, _ = self._request(
            "POST",
            "/sso/confirm",
            body=urlencode({"confirmation": confirmation}),
            headers={**confirm_headers, "Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(post_status, 303)
        post_cookies = _parse_set_cookies(post_headers.get_all("Set-Cookie") or [])
        self.confirm_cookies = post_cookies
        session_cookie = f"hsp_session={post_cookies['hsp_session'].value}"
        self.assertEqual(post_cookies["hsp_id_token_hint"]["max-age"], "0")
        self.assertEqual(post_cookies["hsp_campus_confirmation"]["max-age"], "0")

        # Replaying confirmation with stale cookie must fail
        replay_status, _, _ = self._request(
            "POST",
            "/sso/confirm",
            body=urlencode({"confirmation": confirmation}),
            headers={**confirm_headers, "Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(replay_status, 401)
        return post_headers["Location"], session_cookie

    @patch.dict("os.environ", INTEGRATION_PUBLIC_ORIGIN="https://school.example.test",
                INTEGRATION_SCHOOL_ID="school-demo", INTEGRATION_IDENTITY_FILE="/unused/identity.json")
    @patch("highschoolphysics.auth.time_ns", new=lambda: 1_800_000_000_000_000_000)
    def test_epoch_reuse_rotation_and_trusted_api_invalidation(self):
        from contextlib import closing

        route = "/sso?token=synthetic"
        gateway = {"X-Forwarded-Prefix": "/physics", "X-Forwarded-Proto": "https"}
        student = dict(school_id="school-campus-1", external_id="ext-101", number="2026101",
                       role="student", name="陈新生")
        _, first = self._complete_login(route, student, extra_headers=gateway)
        epoch = self.confirm_cookies[integration.EPOCH]
        previous = epoch.value
        canonical = "auto:" + sha(jcs(["school-demo", "campus", "school-campus-1", "ext-101"]))
        self.assertRegex(previous, r"^[0-9a-f]{48}$")
        self.assertEqual(sha("campus-epoch-tag-v1:" + canonical)[:16], previous[32:])
        self.assertEqual(("/", "Lax"), (epoch["path"], epoch["samesite"]))
        self.assertTrue(epoch["secure"] and epoch["httponly"])
        epoch_cookie = integration.EPOCH + "=" + previous
        owner_pattern = rb'data-hsp-campus-owner="([0-9a-f]{64})"'
        ts_pattern = rb'data-hsp-campus-owner-ts="([0-9]+)"'
        first_page = self._request("GET", "/app", headers=dict(gateway, Cookie=first+"; "+epoch_cookie))[2]
        document_owner = re.search(owner_pattern, first_page).group(1).decode()
        first_ts = int(re.search(ts_pattern, first_page).group(1))
        self.assertIn(b'/physics/assets/campus-owner.js?v=2', first_page)
        _, second = self._complete_login(
            route, student, extra_headers=dict(gateway, Cookie=first + "; " + epoch_cookie)
        )
        self.assertEqual(previous, self.confirm_cookies[integration.EPOCH].value)
        older_status, _, older_page = self._request("GET", "/app", headers=dict(gateway, Cookie=first+"; "+epoch_cookie))
        self.assertEqual(200, older_status)
        self.assertEqual(first_ts, int(re.search(ts_pattern, older_page).group(1)))
        same = dict(gateway, Cookie=second+"; "+epoch_cookie, **{"X-HSP-Document-Owner": document_owner})
        status, _, page = self._request("GET", "/app", headers=same)
        self.assertEqual(200, status)
        self.assertEqual(document_owner, re.search(owner_pattern, page).group(1).decode())
        second_ts = int(re.search(ts_pattern, page).group(1))
        self.assertGreater(second_ts, first_ts)

        teacher = dict(student, external_id="ext-t", number="13900000001", role="teacher", name="周新师")
        _, third = self._complete_login(route, teacher, extra_headers=dict(gateway, Cookie=second + "; " + epoch_cookie))
        rotated = self.confirm_cookies[integration.EPOCH].value
        self.assertNotEqual(previous, rotated)
        self.assertNotEqual(previous[32:], rotated[32:])
        _, _, teacher_page = self._request("GET", "/teacher", headers=dict(gateway, Cookie=f"{third}; {integration.EPOCH}={rotated}"))
        self.assertGreater(int(re.search(ts_pattern, teacher_page).group(1)), second_ts)
        self.assertNotEqual(document_owner, re.search(owner_pattern, teacher_page).group(1).decode())
        _, _, login_page = self._request("GET", "/login", headers=gateway)
        self.assertNotIn(b"data-hsp-campus-owner", login_page)
        switched = dict(same, Cookie=f"{third}; {integration.EPOCH}={rotated}")
        status, response, data = self._request("GET", "/api/student/wrongs", headers=switched)
        self.assertEqual(401, status)
        self.assertEqual("campus_session_invalidated", json.loads(data)["error"])
        self.assertNotIn("Set-Cookie", response)
        with closing(connect(self.db_path)) as conn:
            auth = AuthService(conn)
            self.assertIsNotNone(auth.user_from_token(third.split("=", 1)[1]))
            self.assertIsNone(auth.user_from_token(second.split("=", 1)[1]))
            user = auth.user_from_token(first.split("=", 1)[1])
            legacy = auth.session_for_user(user["id"], source="campus_sso")
            self.assertIsNone(conn.execute("select campus_epoch_hash from auth_sessions where token_hash=?",
                                           (hash_token(legacy.token),)).fetchone()[0])
            legacy_cookie = "hsp_session=" + legacy.token
            for value in (legacy_cookie, legacy_cookie + "; " + epoch_cookie):
                self.assertEqual(200, self._request("GET", "/app", headers=dict(gateway, Cookie=value))[0])
            prefixed = auth.session_for_user(user["id"], source="campus_sso", campus_epoch_hash=sha(previous))
            for endpoint, cookie, use_epoch in (
                ("/api/integration/v1/config", first, ""),
                ("/api/student/wrongs", legacy_cookie, "; " + integration.EPOCH + "=" + rotated),
                ("/physics/api/learning/challenge/options", f"hsp_session={prefixed.token}", ""),
            ):
                self.assertEqual(200, self._request("GET", "/app", headers={"Cookie": cookie + use_epoch})[0])
                status, headers, raw = self._request("GET", endpoint, headers=dict(gateway, Cookie=cookie + use_epoch))
                self.assertEqual(401, status)
                self.assertEqual("campus_session_invalidated", json.loads(raw)["error"])
                self.assertEqual("0", _parse_set_cookies(headers.get_all("Set-Cookie"))["hsp_session"]["max-age"])
                self.assertIsNone(auth.user_from_token(cookie.split("=", 1)[1]))
            stale = auth.session_for_user(user["id"], source="campus_sso", campus_epoch_hash=sha(previous))
            headers = dict(gateway, Cookie=f"hsp_session={stale.token}; {integration.EPOCH}={rotated}")
            status, response, body = self._request("GET", "/app", headers=headers)
            self.assertEqual(401, status)
            self.assertIn("请从学校中控重新打开", body.decode())
            self.assertIn('href="/physics/sso/login"', body.decode())
            self.assertNotIn("Location", response)
            self.assertIsNone(auth.user_from_token(stale.token))
            gone = dict(gateway, Cookie=f"hsp_session=gone; {integration.EPOCH}={rotated}")
            status, _, body = self._request("GET", "/app", headers=gone)
            self.assertEqual(401, status)
            self.assertIn("请从学校中控重新打开", body.decode())
        for malformed in (None, "0" * 47, "0" * 49, "F" * 48, "x" * 48, "0" * 48 + "\n"):
            self.assertIsNone(integration_identity.extract_campus_epoch_tag(malformed))

    def test_confirmation_records_current_campus_binding_with_historical_school(self):
        identity = dict(school_id="school-campus-1", external_id="ext-101", number="2026101",
                        role="student", name="陈新生")
        route = "/sso?token=opaque-campus-tok"
        _, first = self._complete_login(route, identity)
        from contextlib import closing

        with closing(connect(self.db_path)) as c:
            learning.migrate(c)
            user = AuthService(c).user_from_token(first.split("=", 1)[1])
            c.execute("""INSERT INTO campus_accounts(school_id,external_id,number,user_id)
                         VALUES ('historical-campus','historical-subject','historical-number',?)""",(user["id"],))
            c.commit()
            _, current = self._complete_login(route, identity)
            session = c.execute("SELECT user_id,integration_binding FROM auth_sessions WHERE token_hash=?",
                                (hash_token(current.split("=", 1)[1]),)).fetchone()
            self.assertEqual((user["id"],sha(jcs([identity["school_id"],identity["external_id"]]))),tuple(session))

    @patch.dict("os.environ", INTEGRATION_PUBLIC_ORIGIN="https://school.example.test")
    def test_student_entry_variants_toolbox_blocking_and_logout_isolation(self):
        student_identity = {
            "school_id": "school-campus-1",
            "external_id": "ext-101",
            "number": "2026101",
            "role": "student",
            "name": "陈新生",
        }
        # 1) /sso?token=... with X-Forwarded-Prefix: /physics
        location, session_cookie = self._complete_login(
            "/sso?token=opaque-campus-tok",
            student_identity,
            extra_headers={"X-Forwarded-Prefix": "/physics", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(location, "/app")

        # Student workspace loads 200 and blocks toolbox link
        status, _, app_body = self.server.request("GET", "/app", headers={"Cookie": session_cookie})
        self.assertEqual(status, 200)
        app_html = app_body.decode("utf-8")
        self.assertIn('data-action="campus-toolbox-blocked"', app_html)
        self.assertNotIn("https://school.example.test/platform/", app_html)

        # Exams page and 404 error page also block toolbox link
        status, _, exams_body = self.server.request("GET", "/exams", headers={"Cookie": session_cookie})
        self.assertEqual(status, 200)
        self.assertNotIn("https://school.example.test/platform/", exams_body.decode("utf-8"))

        status_404, _, body_404 = self.server.request("GET", "/no-such-campus-page", headers={"Cookie": session_cookie})
        self.assertEqual(status_404, 404)
        html_404 = body_404.decode("utf-8")
        self.assertIn('data-action="campus-toolbox-blocked"', html_404)
        self.assertNotIn("https://school.example.test/platform/", html_404)

        # Handler request logging redacts token query strings
        from highschoolphysics.server import PhysicsHandler
        logged = []
        fake_handler = PhysicsHandler.__new__(PhysicsHandler)
        fake_handler.requestline = "GET /sso?token=secret-campus-token-value HTTP/1.1"
        fake_handler.log_message = lambda fmt, *args: logged.append(fmt % args)
        fake_handler.log_request(303, 0)
        self.assertEqual(len(logged), 1)
        self.assertNotIn("secret-campus-token-value", logged[0])
        self.assertIn("token=[redacted]", logged[0])

        # /change-password and /sso/change-password do not redirect to /platform/
        for pw_path in ("/change-password", "/sso/change-password"):
            st, hdrs, pw_body = self.server.request("GET", pw_path, headers={"Cookie": session_cookie})
            self.assertEqual(st, 200)
            pw_html = pw_body.decode("utf-8")
            self.assertIn("当前入口不支持此跳转方式", pw_html)
            self.assertNotIn("https://school.example.test/platform/", pw_html)

        # /logout revokes local session and goes to /login (NOT Keycloak)
        st, logout_hdrs, _ = self.server.request("GET", "/logout", headers={"Cookie": session_cookie})
        self.assertEqual(st, 303)
        self.assertEqual(logout_hdrs["Location"], "/login")
        st_after, hdrs_after, _ = self.server.request("GET", "/app", headers={"Cookie": session_cookie})
        self.assertEqual(st_after, 303)
        self.assertEqual(hdrs_after["Location"], "/login")

        # 2) /login?token=... and X-HSP-Campus-Token header both enter the same flow
        loc2, cookie2 = self._complete_login("/login?token=opaque-2", student_identity)
        self.assertEqual(loc2, "/app")
        loc3, cookie3 = self._complete_login(
            "/sso",
            student_identity,
            extra_headers={"X-HSP-Campus-Token": "header-tok"},
        )
        self.assertEqual(loc3, "/app")

        # Only 1 student user was created across all 3 logins
        conn = connect(self.db_path)
        try:
            cnt = conn.execute("select count(*) from users where username = '2026101'").fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            conn.close()

        # Plain GET /login still renders normal OIDC login page
        st, _, login_body = self.server.request("GET", "/login")
        self.assertEqual(st, 200)
        self.assertIn("/sso/login", login_body.decode("utf-8"))

        # Cleanup unused cookie warnings
        self.assertTrue(cookie2 and cookie3)

    @patch.dict("os.environ", INTEGRATION_PUBLIC_ORIGIN="https://school.example.test")
    def test_teacher_entry_and_normal_oidc_keeps_toolbox_link(self):
        teacher_identity = {
            "school_id": "school-campus-1",
            "external_id": "ext-t-1",
            "number": "13900000001",
            "role": "teacher",
            "name": "周新师",
        }
        location, campus_cookie = self._complete_login("/sso?token=tch-tok", teacher_identity)
        self.assertEqual(location, "/teacher")
        st, _, tch_body = self.server.request("GET", "/teacher", headers={"Cookie": campus_cookie})
        self.assertEqual(st, 200)
        tch_html = tch_body.decode("utf-8")
        self.assertIn('data-action="campus-toolbox-blocked"', tch_html)
        self.assertNotIn("https://school.example.test/platform/", tch_html)

        # Standard OIDC session still keeps the /platform/ link
        conn = connect(self.db_path)
        try:
            oidc_session = AuthService(conn).session_for_user("stu-1001", "oidc-test")
        finally:
            conn.close()
        st, _, normal_body = self.server.request("GET", "/app", headers={"Cookie": f"hsp_session={oidc_session.token}"})
        self.assertEqual(st, 200)
        normal_html = normal_body.decode("utf-8")
        self.assertIn('href="https://school.example.test/platform/"', normal_html)
        self.assertNotIn('data-action="campus-toolbox-blocked"', normal_html)

    def test_invalid_token_missing_config_and_http_policy(self):
        # Invalid token strips query string immediately and lands on 401
        with patch(
            "highschoolphysics.campus_sso.verify_campus_token",
            side_effect=campus_sso.CampusLoginError("invalid", 401),
        ):
            st, hdrs, _ = self.server.request("GET", "/sso?token=bad-token-secret")
        self.assertEqual(st, 303)
        self.assertEqual(hdrs["Location"], "/sso/confirm?error=invalid")
        st2, _, body2 = self.server.request("GET", "/sso/confirm?error=invalid")
        self.assertEqual(st2, 401)
        self.assertNotIn("bad-token-secret", body2.decode("utf-8"))

        # Missing config redirects to ?error=unavailable -> 503
        with patch.dict(os.environ, {"HSP_CAMPUS_SSO_CONFIG_FILE": str(self.root / "missing.json")}):
            st3, hdrs3, _ = self.server.request("GET", "/sso?token=any")
            self.assertEqual(st3, 303)
            self.assertEqual(hdrs3["Location"], "/sso/confirm?error=unavailable")
            st4, _, _ = self.server.request("GET", "/sso/confirm?error=unavailable")
            self.assertEqual(st4, 503)

        # Disallow HTTP when HSP_CAMPUS_SSO_ALLOW_HTTP=false
        with patch.dict(os.environ, {"HSP_CAMPUS_SSO_ALLOW_HTTP": "false"}):
            st5, _, _ = self.server.request("GET", "/sso?token=any")
            self.assertEqual(st5, 503)
            with patch(
                "highschoolphysics.campus_sso.verify_campus_token",
                side_effect=campus_sso.CampusLoginError("invalid", 401),
            ):
                st6, hdrs6, _ = self.server.request(
                    "GET", "/sso?token=any", headers={"X-Forwarded-Proto": "https"}
                )
            self.assertEqual(st6, 303)
            self.assertEqual(hdrs6["Location"], "/sso/confirm?error=invalid")


if __name__ == "__main__":
    unittest.main()
