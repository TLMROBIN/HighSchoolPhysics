import copy
import json
import tempfile
import unittest
from pathlib import Path

from highschoolphysics import learning, starmap, student_learning, weak_knowledge
from highschoolphysics.backup import export_tables, restore_backup
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.errors import InvalidRequest, PermissionDenied, StateConflict
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer, seed_other_class


class WeakKnowledgeTests(unittest.TestCase):
    def setUp(self):
        from tests.test_student_learning import StudentLearningTests

        StudentLearningTests.setUp(self)
        self.group = student_learning.group_wrongs(self.repo, self.user)[0]
        self.catalog = weak_knowledge.catalog(self.repo, self.user)
        self.tags = [t['id'] for t in self.catalog if t['selectable']][:3]
        self.assertGreaterEqual(len(self.tags), 2)

    def tearDown(self):
        self.c.close()

    def save(self, tag_ids, **changes):
        state = weak_knowledge.state(self.c, self.user, self.group)
        payload = dict(
            wrong_id=self.group['id'],
            scope_key=state['scope_key'],
            revision=state['revision'],
            tag_ids=tag_ids,
            request_key='wk-save-' + str(state['revision']),
        )
        payload.update(changes)
        return learning.api(self.repo, self.user, 'weak-knowledge', payload)

    def test_multiselect_cancel_reload_and_official_evidence_unchanged(self):
        tables = (
            'student_responses',
            'redo_attempts',
            'wrong_question_error_tags',
            'diagnostic_sessions',
            'question_tags',
            'student_mastery_metrics',
        )
        before = {t: [tuple(r) for r in self.c.execute('select * from ' + t)] for t in tables}

        result = self.save([self.tags[1], self.tags[0]])
        self.assertEqual(sorted([self.tags[0], self.tags[1]]), sorted(result['tag_ids']))
        self.assertEqual(2, len(result['tags']))

        panel = weak_knowledge.panel(self.repo, self.user, self.group, catalog_items=self.catalog)
        self.assertEqual(2, panel.count('aria-pressed="true"'))
        self.assertIn('已标记薄弱知识点：', panel)

        self.save([self.tags[0]])
        self.assertEqual([self.tags[0]], weak_knowledge.state(self.c, self.user, self.group)['tag_ids'])

        self.save([])
        self.assertEqual([], weak_knowledge.state(self.c, self.user, self.group)['tag_ids'])
        self.assertEqual(
            3, self.c.execute('select count(*) from student_weak_knowledge_events').fetchone()[0]
        )

        for t in tables:
            self.assertEqual(
                before[t], [tuple(r) for r in self.c.execute('select * from ' + t)], t
            )

    def test_page_presence_in_wrong_book_and_diagnosis_only(self):
        wrong_page = student_learning.page(self.repo, self.user, {'module': ['wrong']})
        self.assertIn('data-weak-knowledge=', wrong_page)
        self.assertIn('data-weak-knowledge-catalog', wrong_page)
        self.assertIn('name="weak_knowledge"', wrong_page)

        practice_page = student_learning.page(self.repo, self.user, {'practice': [self.group['id']]})
        self.assertIn('data-weak-knowledge=', practice_page)
        self.assertIn('data-weak-knowledge-catalog', practice_page)
        self.assertIn('主动标记薄弱知识点（可选）', practice_page)
        self.assertNotIn('<textarea', practice_page)
        self.assertNotIn('练习方式', practice_page)

        # Shared scope_key between wrong book and diagnosis practice view.
        self.save([self.tags[0]])
        refreshed_practice = student_learning.page(
            self.repo, self.user, {'practice': [self.group['id']]}
        )
        self.assertIn('aria-pressed="true"', refreshed_practice)

        for params in ({'module': ['history']}, {'module': ['bank']}, {'module': ['today']}):
            other_page = student_learning.page(self.repo, self.user, params)
            self.assertNotIn('data-weak-knowledge=', other_page)

        from tests.test_student_learning import StudentLearningTests

        trial = StudentLearningTests.trial(self)
        trial_page = student_learning.page(self.repo, self.user, {'trial': [trial['id']]})
        self.assertNotIn('data-weak-knowledge=', trial_page)

    def test_validation_cross_school_disabled_and_uncheck_existing_disabled(self):
        for bad in (['not-a-tag'], [''], 'tag-1', [None], [['a']], ['a'] * 21):
            with self.assertRaises(InvalidRequest):
                self.save(bad)
        with self.assertRaises(InvalidRequest):
            self.save([], revision=True)

        # Cross-school knowledge node must be rejected.
        self.c.execute(
            "insert into schools(id, name, org_scope) values('school-other', 'Other', 'hs')"
        )
        self.c.execute(
            """insert into knowledge_ontology_versions(id, school_id, version_label, status, source_summary)
               values('onto-other', 'school-other', 'v1', 'active', 'test')"""
        )
        self.c.execute(
            """insert into knowledge_nodes(id, school_id, ontology_version_id, parent_id, stable_code, name, node_type, level)
               values('kn-other-school', 'school-other', 'onto-other', null, '99.99', '外校知识点', 'concept', 2)"""
        )
        self.c.commit()
        with self.assertRaises(InvalidRequest):
            self.save(['kn-other-school'])

        # Disable a previously-marked tag: student cannot add a new disabled tag,
        # but can still uncheck another tag while the old disabled tag remains in state.
        self.save([self.tags[0], self.tags[1]])
        self.c.execute('update knowledge_nodes set enabled=0 where id=?', (self.tags[0],))
        self.c.commit()
        self.c.execute('update knowledge_nodes set enabled=0 where id=?', (self.tags[2],))
        self.c.commit()
        with self.assertRaises(InvalidRequest):
            self.save([self.tags[0], self.tags[2]])
        # Unchecking tags[1] while keeping already-saved disabled tags[0] succeeds.
        res = self.save([self.tags[0]])
        self.assertEqual([self.tags[0]], res['tag_ids'])

    def test_student_scope_and_role_permissions(self):
        state = weak_knowledge.state(self.c, self.user, self.group)
        p = dict(
            wrong_id=self.group['id'],
            scope_key=state['scope_key'],
            revision=0,
            tag_ids=[self.tags[0]],
            request_key='foreign',
        )
        with self.assertRaises(PermissionDenied):
            learning.api(self.repo, self.other, 'weak-knowledge', p)
        teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        with self.assertRaises(PermissionDenied):
            learning.api(self.repo, teacher, 'weak-knowledge', p)
        admin = dict(self.c.execute("select * from users where role='admin' limit 1").fetchone())
        with self.assertRaises(PermissionDenied):
            learning.api(self.repo, admin, 'weak-knowledge', p)
        self.assertEqual(
            0, self.c.execute('select count(*) from student_weak_knowledge_events').fetchone()[0]
        )

    def test_idempotency_stale_revision_and_frozen_source_isolation(self):
        result = self.save([self.tags[0]], request_key='stable')
        self.assertEqual(result, self.save([self.tags[0]], revision=0, request_key='stable'))
        with self.assertRaises(StateConflict):
            self.save([self.tags[1]], revision=0, request_key='stable')
        with self.assertRaises(StateConflict):
            self.save([self.tags[1]], revision=0, request_key='stale')
        with self.assertRaises(StateConflict):
            self.save([self.tags[0]], scope_key='old-source')

        revised = copy.deepcopy(self.group)
        revised['members'][0]['snapshot']['id'] = 'a-new-published-snapshot'
        self.assertEqual([], weak_knowledge.state(self.c, self.user, revised)['tag_ids'])
        self.assertEqual([self.tags[0]], weak_knowledge.state(self.c, self.user, self.group)['tag_ids'])

    def test_personal_wrong_and_grouped_wrong_supported(self):
        from tests.test_student_learning import StudentLearningTests

        trial = StudentLearningTests.trial(self)
        student_learning.api(self.repo, self.user, 'bank-submit', dict(trial_id=trial['id'], answer='A'))
        student_learning.api(self.repo, self.user, 'bank-add-wrong', dict(trial_id=trial['id']))
        personal = next(g for g in student_learning.group_wrongs(self.repo, self.user) if g['anchor']['personal'])
        state = weak_knowledge.state(self.c, self.user, personal)
        res = learning.api(
            self.repo,
            self.user,
            'weak-knowledge',
            dict(
                wrong_id=personal['id'],
                scope_key=state['scope_key'],
                revision=0,
                tag_ids=[self.tags[0]],
                request_key='personal-wk',
            ),
        )
        self.assertEqual([self.tags[0]], res['tag_ids'])

    def test_wrong_book_filters(self):
        self.assertTrue(weak_knowledge.matches(self.c, self.user, self.group, 'unmarked'))
        self.assertFalse(weak_knowledge.matches(self.c, self.user, self.group, 'marked'))

        self.save([self.tags[0], self.tags[1]])
        self.assertTrue(weak_knowledge.matches(self.c, self.user, self.group, 'marked'))
        self.assertTrue(weak_knowledge.matches(self.c, self.user, self.group, self.tags[0]))
        self.assertFalse(weak_knowledge.matches(self.c, self.user, self.group, 'invalid-tag'))

        filtered = student_learning.page(
            self.repo, self.user, {'module': ['wrong'], 'weak_knowledge': [self.tags[0]]}
        )
        self.assertIn('data-weak-knowledge="' + self.group['id'] + '"', filtered)
        self.assertIn('name="weak_knowledge"', filtered)

        self.save([])
        self.assertTrue(weak_knowledge.matches(self.c, self.user, self.group, 'unmarked'))

    def test_starmap_self_weak_integration_and_isolation(self):
        seed_other_class(self.c)
        # Keep the shared question visible in this published-results scenario.
        self.c.execute("update assessment_sessions set status='已发布',grading_status='published' where id='assess-week-2'")
        self.c.commit()
        before = [tuple(r) for r in self.c.execute('select * from student_responses')]
        self.save([self.tags[0]])

        sdata = starmap.build(self.repo, self.user, {})
        self.assertIn(self.tags[0], sdata['self_weak'])
        entry = sdata['self_weak'][self.tags[0]]
        self.assertEqual(1, entry['count'])
        self.assertTrue(any(it['active'] and it['url'].startswith('app?original=wrong&id=') for it in entry['items']))

        # Mastering the wrong removes the active practice link without deleting the historical self-mark.
        learning.api(self.repo, self.user, 'wrong-mastered', dict(wrong_id=self.group['id'], confirmed=True))
        sdata_after = starmap.build(self.repo, self.user, {})
        entry_after = sdata_after['self_weak'][self.tags[0]]
        self.assertTrue(all(not it['active'] and it['url'] == '' for it in entry_after['items']))

        teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        cdata = starmap.build(self.repo, teacher, {})
        self.assertIn(self.tags[0], cdata['self_weak'])
        self.assertEqual(1, cdata['self_weak'][self.tags[0]]['students'])
        self.assertNotIn('items', cdata['self_weak'][self.tags[0]])

        single = starmap.build(self.repo, teacher, {'student_id': [self.user['id']]})
        self.assertIn(self.tags[0], single['self_weak'])
        self.assertTrue(all(it['url'] == '' for it in single['self_weak'][self.tags[0]]['items']))

        self.assertEqual(before, [tuple(r) for r in self.c.execute('select * from student_responses')])

    def test_backup_restore_roundtrip(self):
        self.save([self.tags[0], self.tags[1]])
        backup = export_tables(self.c)
        self.assertEqual(1, len(backup['student_weak_knowledge_events']))
        dest = connect(':memory:')
        try:
            initialize_database(dest)
            learning.migrate(dest)
            restore_backup(dest, backup)
            self.assertEqual(
                1, dest.execute('select count(*) from student_weak_knowledge_events').fetchone()[0]
            )
        finally:
            dest.close()

    def test_http_end_to_end_wrong_book_and_diagnosis_flow(self):
        with tempfile.TemporaryDirectory() as root:
            db_path = Path(root) / 'http.sqlite3'
            with LivePhysicsServer(db_path) as srv:
                c = connect(db_path)
                try:
                    repo = PhysicsRepository(c)
                    repo.resolve_review_item('user-teacher-li', 'resp-1001-q2', 'C', '核对')
                    repo.grade_assessment('user-teacher-li', 'assess-week-1', publish=True)
                    learning.migrate(c)
                    user = dict(c.execute("select * from users where id='stu-1001'").fetchone())
                    g = student_learning.group_wrongs(repo, user)[0]
                    state = weak_knowledge.state(c, user, g)
                    tag_id = [t['id'] for t in weak_knowledge.catalog(repo, user) if t['selectable']][0]
                finally:
                    c.close()

                _, cookie, _ = srv.login('stu_1001', 'student123')
                status, _, wrong_html = srv.request('GET', '/app?module=wrong', headers={'Cookie': cookie})
                self.assertEqual(200, status)
                self.assertIn(b'data-weak-knowledge=', wrong_html)

                status, _, diag_html = srv.request(
                    'GET', '/app?practice=' + g['id'], headers={'Cookie': cookie, 'X-Campus-Request':'1'}
                )
                self.assertEqual(200, status)
                self.assertIn(b'data-weak-knowledge=', diag_html)

                status, _, res_bytes = srv.post_json(
                    '/api/learning/weak-knowledge',
                    {
                        'wrong_id': g['id'],
                        'scope_key': state['scope_key'],
                        'revision': state['revision'],
                        'tag_ids': [tag_id],
                        'request_key': 'http-wk-1',
                    },
                    cookie,
                )
                self.assertEqual(200, status)
                data = json.loads(res_bytes.decode('utf-8'))
                self.assertTrue(data['ok'])
                self.assertEqual([tag_id], data['result']['tag_ids'])

                status, _, reloaded = srv.request(
                    'GET', '/app?practice=' + g['id'], headers={'Cookie': cookie, 'X-Campus-Request':'1'}
                )
                self.assertEqual(200, status)
                self.assertIn(b'aria-pressed="true"', reloaded)


if __name__ == '__main__':
    unittest.main()
