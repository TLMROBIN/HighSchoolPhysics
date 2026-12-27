import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

from highschoolphysics import db
from scripts.sync_campus_bindings import _apply


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sync_campus_bindings.py"
YEAR = "2026-2027"
STUDENT = {
    "campus_school_id": "test-campus",
    "number": "9527811",
    "external_id": "private-external-1",
    "name": "合成隐私字段甲",
    "grade_level": "高一",
    "class_name": "高一7班",
}


class CampusBindingSyncTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.path = root / "test.sqlite3"
        self.input = root / "audited.json"
        self.rollback = root / "rollback.json"
        self.env = dict(os.environ, HSP_CAMPUS_SSO_CONFIG_FILE=str(root / "absent.json"),
                        HSP_CAMPUS_SSO_BLOCKED_STUDENT_NUMBERS="")
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)
        db.initialize_database(self.conn)
        db.seed_demo_data(self.conn)

    def write(self, records):
        self.input.write_text(json.dumps(records, ensure_ascii=False))

    def sync(self, *args):
        cmd = [sys.executable, str(SCRIPT), "--input", str(self.input), "--db", str(self.path),
               "--school-year", YEAR, "--local-school-id", "school-demo", *args]
        result = subprocess.run(cmd, check=False, capture_output=True, text=True, env=self.env, timeout=15)
        for value in (STUDENT["number"], STUDENT["name"], STUDENT["external_id"], str(self.path)):
            self.assertNotIn(value, result.stdout + result.stderr)
        report = json.loads(result.stdout) if result.stdout else None
        return result.returncode, report

    def test_dry_run_apply_and_idempotence_write_only_opaque_ids(self):
        old_count = self.conn.execute("select count(*) from class_groups").fetchone()[0]
        self.write([STUDENT])
        before = self.path.read_bytes()
        code, dry = self.sync()
        self.assertEqual(0, code)
        self.assertEqual(1, dry["by_grade"]["高一"]["new_classes"])
        self.assertEqual(1, dry["by_grade"]["高一"]["new_users"])
        self.assertEqual(1, dry["by_grade"]["高一"]["new_bindings"])
        self.assertEqual("高一7班", dry["INTEGRATION_ALLOWED_CLASSES"])
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(0, self.conn.execute("select count(*) from campus_accounts").fetchone()[0])
        self.assertFalse(self.rollback.exists())
        self.assertEqual((0, dry), self.sync("--apply", "--rollback-out", str(self.rollback)))
        self.assertEqual(old_count + 1, self.conn.execute("select count(*) from class_groups").fetchone()[0])
        self.assertEqual((STUDENT["external_id"], YEAR), tuple(self.conn.execute(
            """select b.external_id,g.school_year from campus_accounts b join users u on b.user_id=u.id
               join class_groups g on u.class_id=g.id"""
        ).fetchone()))
        artifact = self.rollback.read_text()
        self.assertEqual(0o600, stat.S_IMODE(self.rollback.stat().st_mode))
        for value in (STUDENT["number"], STUDENT["name"], STUDENT["external_id"]):
            self.assertNotIn(value, artifact)
        self.assertEqual(["created_class", "created_user", "created_binding", "created_identity_audit"],
                         [entry["operation"] for entry in json.loads(artifact)["operations"]])
        code, again = self.sync("--dry-run")
        self.assertEqual(0, code)
        self.assertEqual(1, again["by_grade"]["高一"]["skipped"])
        self.assertEqual(0, again["by_grade"]["高一"]["new_bindings"])
        self.assertEqual((0, again), self.sync("--apply", "--rollback-out", str(self.rollback)))
        self.write([dict(STUDENT, name="合成隐私字段乙", number="9527812", external_id="private-external-2")])
        self.assertEqual(2, self.sync("--apply", "--rollback-out", str(self.rollback))[0])
        self.assertEqual(artifact, self.rollback.read_text())
        self.assertEqual(1, self.conn.execute("select count(*) from campus_accounts").fetchone()[0])

    def test_hsp_roster_merge_claims_student_and_upgrades_prebinding_in_current_year(self):
        other = dict(STUDENT, name="合成隐私字段乙", number="9527812", external_id="private-external-2")
        for key, row in (("claim-target", STUDENT), ("prebound-target", other)):
            self.conn.execute(
                """insert into users(id,school_id,username,display_name,role,student_no,class_id,password_hash)
                   values(?,'school-demo',?,?,'student',?,'class-physics-1','fixture')""",
                (key, key, row["name"], row["number"]),
            )
        self.conn.execute("insert into campus_accounts(school_id,number,user_id) values(?,?,'prebound-target')",
                          (other["campus_school_id"], other["number"]))
        self.conn.commit()
        self.input.with_name("roster.json").write_text(json.dumps({
            "school_id": STUDENT["campus_school_id"],
            "roster": {"student": {row["number"]: {k: row[k] for k in ("name", "grade_level", "class_name")}
                                   for row in (STUDENT, other)}},
        }, ensure_ascii=False))
        self.input.with_name("bindings.json").write_text(json.dumps([
            {k: row[k] for k in ("number","external_id")} for row in (STUDENT, other)
        ]))
        self.write({"roster": "roster.json", "bindings": "bindings.json"})
        code, mismatch = self.sync("--expected-school-id", "other-campus", "--apply",
                                   "--rollback-out", str(self.rollback))
        self.assertEqual(1, code)
        self.assertNotIn("INTEGRATION_ALLOWED_CLASSES", mismatch)
        self.assertFalse(self.rollback.exists())
        code, result = self.sync("--expected-school-id", STUDENT["campus_school_id"], "--apply",
                                 "--rollback-out", str(self.rollback))
        self.assertEqual(0, code)
        self.assertEqual({
            "new_classes": 1, "new_users": 0, "claimed_users": 1, "upgraded_prebindings": 1,
            "new_bindings": 1, "skipped": 0, "conflicts": 0,
        }, result["by_grade"]["高一"])
        self.assertEqual("高一7班", result["INTEGRATION_ALLOWED_CLASSES"])
        self.assertEqual([("claim-target",YEAR), ("prebound-target",YEAR)], [tuple(row) for row in self.conn.execute(
            """select b.user_id,g.school_year from campus_accounts b join users u on b.user_id=u.id
               join class_groups g on u.class_id=g.id order by b.user_id"""
        )])
        ops = json.loads(self.rollback.read_text())["operations"]
        self.assertEqual(2, sum(op["operation"] == "updated_user_class" for op in ops))
        self.assertEqual(1, sum(op["operation"] == "upgraded_prebinding" for op in ops))

    def test_conflicts_abort_entire_batch(self):
        with self.conn:
            self.conn.executemany(
                """insert into users(id,school_id,username,display_name,role,student_no,password_hash)
                   values(?,'school-demo',?,'合成隐私字段甲','student','9527815','fixture')""",
                (("duplicate-1","duplicate-1"), ("duplicate-2","duplicate-2")),
            )
        valid = dict(STUDENT, name="可入库的合成记录")
        for bad in (
            dict(valid, external_id="conflicting-id"),
            dict(valid, number="9527812"),
            dict(valid, number="9527813", external_id="excluded-unknown", grade_level="初三", class_name="高三压测班"),
            dict(valid, number="9527814", external_id="blocked-id"),
            dict(valid, number="9527814", external_id="blocked-excluded", grade_level="高三", class_name="高三压测班"),
            dict(valid, number="9527815", external_id="ambiguous-id", name=STUDENT["name"]),
            dict(valid, external_id=""),
        ):
            with self.subTest(case=bad["external_id"]):
                self.write({"students":[valid, bad], "blocked_student_numbers":["9527814"]})
                code, report = self.sync("--apply", "--rollback-out", str(self.rollback))
                self.assertEqual(1, code)
                self.assertEqual(1, sum(row["conflicts"] for row in report["by_grade"].values()))
                self.assertNotIn("INTEGRATION_ALLOWED_CLASSES", report)
                self.assertFalse(self.rollback.exists())
                self.assertEqual(0, self.conn.execute("select count(*) from campus_accounts").fetchone()[0])
                self.assertEqual(0, self.conn.execute("select count(*) from class_groups where school_year=?", (YEAR,)).fetchone()[0])

    def test_expected_school_and_duplicate_ids_reject_flat_batch(self):
        other = dict(STUDENT, number="9527812", name="合成隐私字段乙", external_id="private-external-2")
        for bad in (dict(other, campus_school_id="other-campus"), dict(other, number=STUDENT["number"]),
                    dict(other, external_id=STUDENT["external_id"]), STUDENT):
            with self.subTest(case=bad):
                self.write([STUDENT, bad])
                code, report = self.sync("--expected-school-id", STUDENT["campus_school_id"],
                                         "--apply", "--rollback-out", str(self.rollback))
                self.assertEqual(1, code)
                self.assertNotIn("INTEGRATION_ALLOWED_CLASSES", report)
                self.assertEqual(1, report["by_grade"]["高一"]["conflicts"])
                self.assertFalse(self.rollback.exists())
                self.assertEqual(0, self.conn.execute("select count(*) from campus_accounts").fetchone()[0])

    def test_excluded_class_is_skipped_and_never_advertised(self):
        excluded = dict(STUDENT, number="9527812", name="合成隐私字段乙",
                        external_id="private-external-2", grade_level="高三", class_name="压测班")
        self.write([excluded])
        code, report = self.sync()
        self.assertEqual(0, code)
        self.assertNotIn("INTEGRATION_ALLOWED_CLASSES", report)
        self.assertEqual(1, report["by_grade"]["高三"]["skipped"])

        self.write([STUDENT, excluded])
        code, report = self.sync("--apply", "--rollback-out", str(self.rollback))
        self.assertEqual(0, code)
        self.assertEqual("高一7班", report["INTEGRATION_ALLOWED_CLASSES"])
        self.assertEqual(1, report["by_grade"]["高三"]["skipped"])
        self.assertEqual([STUDENT["external_id"]],
                         [r[0] for r in self.conn.execute("select external_id from campus_accounts")])
        self.assertEqual(0, self.conn.execute("select count(*) from class_groups where name like '%压测班%'").fetchone()[0])

    def test_apply_removes_new_rollback_file_when_commit_fails(self):
        with sqlite3.connect(":memory:") as conn:
            conn.execute("pragma foreign_keys=on")
            conn.execute("create table parent(id integer primary key)")
            conn.execute("create table child(parent_id references parent(id) deferrable initially deferred)")
            conn.execute("insert into child values(1)")
            with self.assertRaises(sqlite3.IntegrityError):
                _apply(conn, self.rollback, [{"operation": "created_binding", "id": 1}])
            self.assertFalse(self.rollback.exists())
            conn.rollback()
            self.assertEqual(0, conn.execute("select count(*) from child").fetchone()[0])

    def test_conflicting_grade_prefix_rolls_back_even_for_excluded_class(self):
        baseline = list(self.conn.iterdump())
        second = dict(STUDENT, number="9527812", name="合成隐私字段乙",
                      external_id="private-external-2", grade_level="高二")
        for class_name in ("高三1班", "高 三 １ 班", "高三压测班"):
            with self.subTest(class_name=class_name):
                self.write([STUDENT, dict(second, class_name=class_name)])
                status, report = self.sync("--apply", "--rollback-out", str(self.rollback))
                self.assertEqual(1, status)
                self.assertEqual(1, report["by_grade"]["高二"]["conflicts"])
                self.assertNotIn("INTEGRATION_ALLOWED_CLASSES", report)
                self.assertEqual(baseline, list(self.conn.iterdump()))
                self.assertFalse(self.rollback.exists())
        for valid in ("1班", "高二1班"):
            with self.subTest(class_name=valid):
                self.write([dict(second, class_name=valid)])
                status, report = self.sync()
                self.assertEqual(0, status)
                self.assertEqual(valid, report["INTEGRATION_ALLOWED_CLASSES"])

    def test_cross_grade_homonym_syncs_cleanly_and_blocks_ambiguous_variants(self):
        self.conn.executemany(
            "insert into class_groups(id,school_id,name,grade,school_year,status) values(?,?,?,?,?,?)",
            [
                ("class-g3-active", "school-demo", "高三1班", "高三", YEAR, "active"),
                ("class-g1-other", "school-demo", "高一2班", "高一", YEAR, "active"),
                ("class-unknown", "school-demo", "实验班", "", YEAR, "active"),
            ],
        )
        self.conn.execute(
            """insert into users(id,school_id,username,display_name,role,student_no,class_id,status,password_hash)
               values('existing-g3','school-demo','existing_g3',?,'student','2023001','class-g3-active','active','keep')""",
            (STUDENT["name"],),
        )
        self.conn.commit()

        # Without unique_name_in_class=True, cross-grade homonym still fails closed
        self.write([dict(STUDENT, unique_name_in_class=False)])
        code, report = self.sync("--apply", "--rollback-out", str(self.rollback))
        self.assertEqual(1, code)
        self.assertEqual(1, report["by_grade"]["高一"]["conflicts"])
        self.assertFalse(self.rollback.exists())

        # With unique_name_in_class=True and only explicit cross-grade existing student, sync creates independent account
        self.write([dict(STUDENT, unique_name_in_class=True)])
        code, dry = self.sync()
        self.assertEqual(0, code)
        self.assertEqual(1, dry["by_grade"]["高一"]["new_users"])
        self.assertEqual(0, dry["by_grade"]["高一"]["conflicts"])
        code, applied = self.sync("--apply", "--rollback-out", str(self.rollback))
        self.assertEqual((0, dry), (code, applied))
        g3 = self.conn.execute("select username, class_id, student_no from users where id='existing-g3'").fetchone()
        self.assertEqual(("existing_g3", "class-g3-active", "2023001"), tuple(g3))
        bound = self.conn.execute(
            "select user_id from campus_accounts where external_id=?", (STUDENT["external_id"],)
        ).fetchone()
        self.assertIsNotNone(bound)
        self.assertNotEqual("existing-g3", bound[0])

        # Adding an unknown-grade or same-grade same-name active student fails closed for a new homonym
        other = dict(STUDENT, number="9527812", external_id="private-external-2",
                     grade_level="高二", class_name="高二3班", unique_name_in_class=True)
        self.conn.execute(
            """insert into users(id,school_id,username,display_name,role,class_id,status,password_hash)
               values('existing-unknown','school-demo','existing_unknown',?,'student','class-unknown','active','keep')""",
            (STUDENT["name"],),
        )
        self.conn.commit()
        self.write([other])
        code, report = self.sync("--dry-run")
        self.assertEqual(1, code)
        self.assertEqual(1, report["by_grade"]["高二"]["conflicts"])

    def test_existing_read_only_source_is_required(self):
        self.write([STUDENT])
        missing = self.path.with_name("missing.sqlite3")
        result = subprocess.run([sys.executable, str(SCRIPT), "--db", str(missing), "--input", str(self.input)],
                                capture_output=True, text=True, env=self.env, timeout=15)
        self.assertEqual(2, result.returncode)
        self.assertFalse(missing.exists())
        self.assertNotIn(str(missing), result.stdout + result.stderr)
