import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from highschoolphysics import daily, learning, student_learning, teacher_progress
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer, seed_other_class


class TeacherProgressTests(unittest.TestCase):
    def setUp(self):
        self.c = connect(':memory:')
        initialize_database(self.c)
        seed_demo_data(self.c)
        self.repo = PhysicsRepository(self.c)
        self.repo.resolve_review_item('user-teacher-li', 'resp-1001-q2', 'C', '核对')
        self.repo.grade_assessment('user-teacher-li', 'assess-week-1', publish=True)
        learning.migrate(self.c)
        self.c.execute("update student_responses set created_at='2026-01-01T00:00:00+00:00',effective_from='2026-01-01T00:00:00+00:00'")
        seed_other_class(self.c)
        # This test exercises review statistics with already published shared questions.
        self.c.execute("update assessment_sessions set status='已发布',grading_status='published' where id='assess-week-2'")
        self.c.commit()

    def tearDown(self):
        self.c.close()

    def test_teacher_streak_uses_the_same_calendar_as_student_streak(self):
        teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        student = dict(self.c.execute("select * from users where id='stu-1001'").fetchone())
        wrong = student_learning.wrongs(self.repo, student)[0]
        self.c.execute(
            """insert into redo_attempts(id,school_id,wrong_question_id,student_id,outcome,purpose,submitted_at)
               values(?,?,?,?,?,?,?)""",
            ('holiday', student['school_id'], wrong['id'], student['id'], 'correct', 'verify', '2026-12-31T12:00:00+08:00'),
        )
        self.c.commit()

        with patch.object(daily, 'today', return_value=date(2027, 1, 5)), \
                patch.dict('os.environ', {'HSP_PRACTICE_HOLIDAYS': ''}):
            for as_of, expected in [('2027-01-04', 1), ('2027-01-05', 0)]:
                with self.subTest(as_of=as_of):
                    data = teacher_progress.build(self.repo, teacher, {'period': ['day'], 'date': [as_of]})
                    row = next(row for row in data['students'] if row['id'] == student['id'])
                    self.assertEqual(expected, row['streak'])

    def test_historical_progress_uses_only_evidence_available_on_each_day(self):
        teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        student = dict(self.c.execute("select * from users where id='stu-1001'").fetchone())
        wrong = student_learning.wrongs(self.repo, student)[0]
        today = datetime.now(learning.TZ).date()
        monday = today - timedelta(days=today.weekday() + 7)
        tuesday = monday + timedelta(days=1)
        thursday = monday + timedelta(days=3)
        friday = monday + timedelta(days=4)
        learning.api(self.repo, teacher, 'settings', dict(class_id=student['class_id'], review_intervals='1'))
        self.c.execute('update student_responses set effective_from=? where id=?', (str(tuesday), wrong['response_id']))
        self.c.execute(
            """insert into redo_attempts(id,school_id,wrong_question_id,student_id,outcome,purpose,submitted_at,reviewed_at)
               values(?,?,?,?,?,?,?,?)""",
            ('historical', student['school_id'], wrong['id'], student['id'], 'correct', 'verify', str(thursday), str(friday)),
        )
        self.c.commit()

        def record(ref_date):
            data = teacher_progress.build(self.repo, teacher, {'period': ['day'], 'date': [str(ref_date)]})
            return next(row for row in data['students'] if row['id'] == student['id'])

        self.assertEqual(0, record(monday)['total_active'])
        self.assertEqual(0, record(tuesday)['auto_mastered'])
        self.assertEqual(0, record(thursday)['period_attempts'])
        self.assertEqual(1, record(thursday)['pending'])
        self.assertEqual(1, record(friday)['auto_mastered'])
        grid = {row['date']: row for row in record(tuesday)['week_grid']}
        self.assertEqual('no_due', grid[str(monday)]['status'])
        self.assertEqual('none', grid[str(monday + timedelta(days=2))]['status'])
        self.assertEqual('met', grid[str(thursday)]['status'])

    def test_http_review_progress_api_auth_supervision_metrics_and_policy_save(self):
        today = datetime.now(learning.TZ).date()
        today_str = str(today)
        teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        stu1 = dict(self.c.execute("select * from users where id='stu-1001'").fetchone())
        stu2 = dict(self.c.execute("select * from users where id='stu-1002'").fetchone())

        # Tag questions so weak_topics & topic comparisons populate cleanly.
        tags = json.dumps([{'tag_type': 'knowledge', 'tag_id': 'kn-pep2019-r1-c02', 'name': '匀变速直线运动的研究'}], ensure_ascii=False)
        self.c.execute('update question_version_snapshots set tag_snapshot_json=?', (tags,))

        # Add a major (solution) wrong and a choice wrong for stu-1001 so today/week metrics test both auto and self grading.
        w_stu1 = student_learning.wrongs(self.repo, stu1)[0]
        self.c.execute('update question_version_snapshots set grading_rule_json=? where id=?', (json.dumps({'type': 'solution'}), w_stu1['snapshot']['id']))
        self.c.commit()
        learning.api(self.repo, stu1, 'solution', dict(wrong_id=w_stu1['id']))
        learning.submit(self.repo, stu1['id'], dict(wrong_id=w_stu1['id'], unified='1', self_outcome='correct', request_key='tp-self-ok'))

        # Mark an item manually mastered and delete one item for stu-1002 to verify alerts/items exposure.
        w_stu2 = student_learning.wrongs(self.repo, stu2)[0]
        learning.api(self.repo, stu2, 'wrong-mastered', dict(wrong_id=w_stu2['id'], confirmed=True))
        # Seed an extra student in class-physics-1 with 0 attempts so roster completeness is tested.
        from highschoolphysics.security import hash_password
        self.c.execute(
            """insert into users(id,school_id,username,display_name,role,class_id,student_no,enrollment_year,status,password_hash,must_change_password)
               values(?,?,?,?,?,?,?,?,?,?,?)""",
            ('stu-1009', 'school-demo', 'stu_1009', '高三(1)班零重做学生', 'student', 'class-physics-1', '1009', '2024', 'active', hash_password('student123'), 0),
        )
        self.c.commit()

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / 'tp.sqlite3'
            with sqlite3.connect(db_path) as dest:
                self.c.backup(dest)
            with LivePhysicsServer(db_path, seed=False) as server:
                # 1. Auth & class isolation checks.
                code, _, _ = server.request('GET', '/api/teacher/review-progress')
                self.assertEqual(401, code)
                _, stu_cookie, _ = server.login('stu_1001', 'student123')
                code, _, _ = server.request('GET', '/api/teacher/review-progress', headers={'Cookie': stu_cookie})
                self.assertEqual(403, code)
                _, tea_cookie, _ = server.login('teacher_li', 'teacher123')
                code, _, _ = server.request('GET', '/api/teacher/review-progress?class_id=class-physics-2', headers={'Cookie': tea_cookie})
                self.assertEqual(403, code)

                # 2. Teacher progress HTML page & script data check.
                status, _, page_bytes = server.request('GET', '/teacher?module=progress', headers={'Cookie': tea_cookie})
                self.assertEqual(200, status)
                html = page_bytes.decode()
                self.assertIn('data-review-v2', html)
                self.assertIn('data-class-policies', html)
                self.assertIn('teacher-progress.js', html)

                # 3. API day / week / all queries.
                status, headers, raw = server.request('GET', f'/api/teacher/review-progress?period=day&date={today_str}', headers={'Cookie': tea_cookie})
                self.assertEqual(200, status)
                self.assertEqual('private, no-store', headers.get('Cache-Control'))
                day_data = json.loads(raw)['result']
                self.assertEqual('day', day_data['period'])
                self.assertEqual(today_str, day_data['date'])
                by_id = {st['id']: st for st in day_data['students']}
                # All enrolled active students including 0-attempt student appear!
                self.assertIn(stu1['id'], by_id)
                self.assertIn(stu2['id'], by_id)
                self.assertTrue(any(st['name'] == '高三(1)班零重做学生' for st in day_data['students']))

                s1 = by_id[stu1['id']]
                self.assertEqual('met', s1['day_status'])
                self.assertEqual(1, s1['period_major_done'])
                self.assertEqual(1, s1['self_attempts'])
                self.assertEqual(1, s1['self_correct'])
                self.assertEqual(7, len(s1['week_grid']))
                self.assertEqual('teacher?module=starmap&class_id=class-physics-1&student_id=' + stu1['id'], s1['starmap_url'])

                s2 = by_id[stu2['id']]
                self.assertGreaterEqual(s2['manual_mastered'], 1)
                self.assertTrue(s2['manual_items'])

                # Week & overall periods return valid summaries and preserve same enrolled student set.
                for p in ('week', 'all'):
                    st_code, _, p_raw = server.request('GET', f'/api/teacher/review-progress?period={p}&date={today_str}', headers={'Cookie': tea_cookie})
                    self.assertEqual(200, st_code)
                    p_res = json.loads(p_raw)['result']
                    self.assertEqual(p, p_res['period'])
                    self.assertEqual(len(day_data['students']), len(p_res['students']))

                # 4. Updating class review policy via POST /api/learning/settings updates subsequent API response.
                p_code, _, _ = server.post_json(
                    '/api/learning/settings',
                    dict(
                        class_id='class-physics-1',
                        daily_choice_limit='6',
                        daily_major_limit='2',
                        review_intervals='1,2,4',
                        reset_on_wrong='1',
                    ),
                    tea_cookie,
                )
                self.assertEqual(200, p_code)
                st_code, _, after_raw = server.request('GET', '/api/teacher/review-progress', headers={'Cookie': tea_cookie})
                self.assertEqual(200, st_code)
                after = json.loads(after_raw)['result']
                cls1 = next(c for c in after['classes'] if c['id'] == 'class-physics-1')
                self.assertEqual(6, cls1['policy']['daily_choice_limit'])
                self.assertEqual(2, cls1['policy']['daily_major_limit'])
                self.assertEqual([1, 2, 4], cls1['policy']['intervals'])
                self.assertTrue(cls1['policy']['reset_on_wrong'])
