import unittest
from datetime import datetime

from highschoolphysics import learning, starmap, student_learning
from highschoolphysics.errors import InvalidRequest, PermissionDenied
from tests import test_diagnosis_adaptive as adaptive_tests
from tests.http_support import seed_other_class


class StarMapTests(unittest.TestCase):
    setUp = adaptive_tests.AdaptiveTests.setUp
    tearDown = adaptive_tests.AdaptiveTests.tearDown

    def teacher(self):
        return dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())

    def test_student_and_teacher_views_scope_permissions_and_preserve_data(self):
        seed_other_class(self.c)
        self.c.commit()
        before = [tuple(r) for r in self.c.execute('select * from student_responses')]
        with self.assertRaises(PermissionDenied):
            starmap.build(self.repo, self.user, {'student_id': [self.other['id']]})
        with self.assertRaises(PermissionDenied):
            starmap.build(self.repo, self.teacher(), {'class_id': ['class-physics-2']})
        with self.assertRaises(PermissionDenied):
            starmap.build(self.repo, self.teacher(), {'student_id': ['stu-2001']})
        with self.assertRaises(InvalidRequest):
            starmap.build(self.repo, self.user, {'window': ['7']})

        sdata = starmap.build(self.repo, self.other, {})
        self.assertEqual('student', sdata['mode'])
        self.assertEqual('all', sdata['window'])
        self.assertEqual([], sdata['students'])
        self.assertTrue(any(n['kind'] == 'knowledge' for n in sdata['nodes']))
        self.assertTrue(any(n['kind'] == 'ability' for n in sdata['nodes']))
        self.assertTrue(any(e['kind'] == 'ability' for e in sdata['edges']))
        # Review opens the frozen response. Active wrongs also offer practice.
        wrong_urls = [q['url'] for k, q in sdata['questions'].items()
                      if any(r[0] == k and r[1] != 'c' for r in sdata['records'])]
        self.assertTrue(wrong_urls)
        self.assertTrue(all(u.startswith('app?original=response&id=') for u in wrong_urls))
        self.assertTrue(any(q.get('practice_url', '').startswith('app?practice=') for q in sdata['questions'].values()))

        cdata = starmap.build(self.repo, self.teacher(), {})
        self.assertEqual('class', cdata['mode'])
        self.assertEqual(self.user['class_id'], cdata['class_id'])
        self.assertTrue(all(len(r) == 3 and r[2] >= r[1] for r in cdata['records']))

        single = starmap.build(self.repo, self.teacher(), {'student_id': [self.user['id']]})
        self.assertEqual('student', single['mode'])
        self.assertIn(self.user['display_name'], single['label'])
        self.assertEqual(before, [tuple(r) for r in self.c.execute('select * from student_responses')])

    def test_grouped_parts_count_once_per_task_family(self):
        from tests.test_student_learning import StudentLearningTests
        group = StudentLearningTests.grouped_fixture(self)
        learning.api(self.repo, self.teacher(), 'settings', dict(class_id=self.user['class_id'], review_intervals='1'))
        data = starmap.build(self.repo, self.user, {})
        grouped = [r for r in data['records'] if r[0].startswith('group:student-group-fixture@')]
        self.assertEqual(1, len(grouped))
        key, outcome = grouped[0]
        self.assertEqual('w', outcome)
        for credit, wrong in zip((0.5, 1.0), group['members']):
            self.c.execute(
                'insert into redo_attempts(id,school_id,wrong_question_id,student_id,outcome,purpose,submitted_at) values(?,?,?,?,?,?,?)',
                ('star-' + wrong['id'], self.user['school_id'], wrong['id'], self.user['id'],
                 'correct', 'verify', datetime.now(learning.TZ).isoformat()),
            )
            result = starmap.build(self.repo, self.user, {})
            self.assertEqual(credit, result['review_state'][key]['credit'])
            self.assertEqual('auto' if credit == 1.0 else 'progress', result['review_state'][key]['status'])
        self.c.commit()
        html = starmap.page(self.repo, self.user, {})
        self.assertIn('data-starmap', html)
        self.assertIn('对比同班同题', html)

    def test_starmap_option_a_manual_does_not_inflate_deleted_excluded_and_teacher_nav(self):
        # self.other (stu-1002) has seeded wrong responses on tagged questions in assess-week-1.
        sdata_0 = starmap.build(self.repo, self.other, {})
        wrong_keys = {r[0] for r in sdata_0['records'] if r[1] != 'c'}
        self.assertTrue(wrong_keys)
        wrongs = student_learning.wrongs(self.repo, self.other)
        w1 = next(w for w in wrongs if any(k.startswith('question:' + w['question_id'] + '@') for k in wrong_keys))

        # Manual mastery: Option A keeps credit=0.0, manual_only=True, status='manual', and removes from active practice url.
        learning.api(self.repo, self.other, 'wrong-mastered', dict(wrong_id=w1['id'], confirmed=True))
        sdata = starmap.build(self.repo, self.other, {})
        manual_entries = [rs for rs in sdata['review_state'].values() if rs.get('status') == 'manual']
        self.assertTrue(manual_entries)
        self.assertEqual(0.0, manual_entries[0]['credit'])
        self.assertTrue(manual_entries[0]['manual_only'])
        self.assertFalse(any(u.startswith('app?practice=' + w1['id']) for u in [q.get('practice_url', '') for q in sdata['questions'].values()]))

        # Unmaster & instead reach 5-step auto mastery: credit becomes 1.0, status='auto', manual_only=False.
        learning.api(self.repo, self.other, 'wrong-unmaster', dict(wrong_id=w1['id']))
        self.c.execute("update student_responses set created_at='2026-01-01T00:00:00+00:00',effective_from='2026-01-01T00:00:00+00:00'")
        for idx, day_str in enumerate(('2026-01-02', '2026-01-05', '2026-01-12', '2026-01-26', '2026-02-25')):
            self.c.execute(
                'insert into redo_attempts(id,school_id,wrong_question_id,student_id,answer,outcome,purpose,submitted_at) values(?,?,?,?,?,?,?,?)',
                (f'auto-{idx}', w1['school_id'], w1['id'], self.other['id'], '2', 'correct', 'verify', day_str + 'T00:00:00+00:00'),
            )
        self.c.commit()
        sdata_auto = starmap.build(self.repo, self.other, {})
        self.assertTrue(any(rs.get('status') == 'auto' and rs.get('credit') == 1.0 and not rs.get('manual_only') for rs in sdata_auto['review_state'].values()))

        # Delete wrong question: deleted wrongs stay excluded from practice URL and credit stays 0.0.
        self.c.execute('delete from redo_attempts where wrong_question_id=?', (w1['id'],))
        self.c.commit()
        learning.api(self.repo, self.other, 'wrong-delete', dict(wrong_id=w1['id'], confirmed=True))
        sdata_del = starmap.build(self.repo, self.other, {})
        self.assertFalse(any(u.startswith('app?practice=' + w1['id']) for u in [q.get('practice_url', '') for q in sdata_del['questions'].values()]))
        del_key = next(k for k in sdata_del['review_state'] if k.startswith('question:' + w1['question_id'] + '@'))
        self.assertEqual(0.0, sdata_del['review_state'][del_key]['credit'])

        # Teacher single-student StarMap navigation links and upgraded toolbar labels.
        t_single = starmap.build(self.repo, self.teacher(), {'student_id': [self.other['id']]})
        self.assertTrue(t_single['back_progress_url'].startswith('teacher?module=progress'))
        self.assertTrue(t_single['prev_student_url'] or t_single['next_student_url'])
        t_html = starmap.page(self.repo, self.teacher(), {'student_id': [self.other['id']]})
        for expected in ('综合掌握（首考+复习）', '仅看考试首考', '章节热力矩阵', 'data-starmap-matrix', '返回复习督学'):
            self.assertIn(expected, t_html)
