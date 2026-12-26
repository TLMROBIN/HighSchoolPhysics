import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from highschoolphysics import learning, learning_views, student_learning, question_bank
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.repository import PhysicsRepository
from highschoolphysics.errors import InvalidRequest, PermissionDenied, ResourceNotFound, StateConflict


class StudentLearningTests(unittest.TestCase):
    def setUp(self):
        self.c=connect(':memory:');initialize_database(self.c);seed_demo_data(self.c)
        self.repo=PhysicsRepository(self.c)
        self.repo.resolve_review_item('user-teacher-li','resp-1001-q2','C','核对')
        self.repo.grade_assessment('user-teacher-li','assess-week-1',publish=True)
        learning.migrate(self.c)
        self.user=dict(self.c.execute("select * from users where id='stu-1001'").fetchone())
        self.other=dict(self.c.execute("select * from users where id='stu-1002'").fetchone())
        self.c.execute("update student_responses set created_at='2026-01-01T00:00:00+00:00',effective_from='2026-01-01T00:00:00+00:00'")
        self.c.commit()

    def tearDown(self):self.c.close()

    def trial(self,kind='single_choice'):
        q=(self.repo.create_question('user-teacher-li','试做独立新题',{'A':'甲','B':'乙'}, {'answer':'B'},'解析',kind,'测试','高三','','medium')['id'],)
        result=student_learning.api(self.repo,self.user,'bank-start',dict(question_id=q[0],request_key='start-'+kind))
        return student_learning.owned_trial(self.c,self.user,result['url'].split('=')[1])

    def test_original_uses_exact_submission_and_frozen_source_without_writes(self):
        from html import unescape
        from urllib.parse import parse_qs, urlsplit
        import re
        w = student_learning.group_wrongs(self.repo, self.user)[0]['anchor']
        for answer in ('A', 'B'):
            learning.submit(self.repo, self.user['id'], dict(wrong_id=w['id'], answer=answer,
                            unified='1', request_key='redo-' + answer))
        self.c.execute("update questions set stem='新版题干',analysis='新版解析' where id=?", (w['question_id'],))
        self.c.commit()
        home = student_learning.page(self.repo, self.user, {})
        links = re.findall(r'href="(app\?original=redo[^"]+)"', home)
        self.assertEqual(2, len(links))
        self.assertIn('今日已完成', home)
        self.assertIn(links[0], student_learning.page(self.repo, self.user, {}))
        self.assertIn('original=redo', student_learning.history(self.repo, self.user))
        changes = self.c.total_changes
        for link in links:
            params = parse_qs(urlsplit(unescape(link)).query)
            answer = self.c.execute('select answer from redo_attempts where id=?', params['id']).fetchone()[0]
            page = student_learning.page(self.repo, self.user, params)
            self.assertIn('我的作答：' + answer, page)
            self.assertIn(w['snapshot']['stem'], page)
            self.assertIn('href="app?module=today"', page)
            self.assertIn('<summary>查看参考答案与解析</summary>', page)
            self.assertIn('参考答案：', page)
            self.assertIn('此版本未收录解析。', page)
            for hidden in ('新版题干', '新版解析', 'data-student-solution', '<form', 'diagnosis'):
                self.assertNotIn(hidden, page)
            with self.assertRaises(ResourceNotFound):
                student_learning.page(self.repo, self.other, params)
            with self.assertRaises(PermissionDenied):
                student_learning.page(self.repo, self.user, dict(params, student_id=[self.other['id']]))
        for source, key in [('response', w['response_id']), ('wrong', w['id'])]:
            with self.assertRaises(ResourceNotFound):
                student_learning.page(self.repo, self.other, dict(original=[source], id=[key]))
        self.assertEqual(changes, self.c.total_changes)
        self.c.execute("update assessment_sessions set grading_status='draft' where id=?", (w['assessment_id'],))
        for source, key in [('response', w['response_id']), ('wrong', w['id']), ('redo', params['id'][0])]:
            with self.assertRaises(ResourceNotFound):
                student_learning.page(self.repo, self.user, dict(original=[source], id=[key]))
        self.assertNotIn('original=redo', student_learning.history(self.repo, self.user))

    def test_personal_original_keeps_trial_version_after_mastery(self):
        trial = self.trial()
        params = dict(original=['trial'], id=[trial['id']])
        for opened in (False, True):
            if opened:
                student_learning.api(self.repo, self.user, 'bank-solution', dict(trial_id=trial['id']))
            page = student_learning.page(self.repo, self.user, params)
            self.assertNotIn('查看参考答案与解析', page)
            self.assertNotIn('question-solution', page)
        student_learning.api(self.repo, self.user, 'bank-submit', dict(trial_id=trial['id'], answer='A'))
        student_learning.api(self.repo, self.user, 'bank-add-wrong', dict(trial_id=trial['id']))
        w = next(w for w in student_learning.wrongs(self.repo, self.user) if w['personal'])
        student_learning.api(self.repo, self.user, 'personal-submit', dict(wrong_id=w['id'], answer='B', request_key='personal'))
        learning.api(self.repo, self.user, 'wrong-mastered', dict(wrong_id=w['id'], confirmed=True))
        self.c.execute("update questions set stem='修改后',analysis='修改后的解析',version=version+1 where id=?", (trial['question_id'],))
        self.c.commit()
        rid = self.c.execute('select id from student_personal_redos').fetchone()[0]
        self.assertIn('original=personal', student_learning.page(self.repo, self.user, {}))
        changes = self.c.total_changes
        for kind, key, answer in [('personal', rid, 'B'), ('trial', trial['id'], 'A'), ('wrong', w['id'], 'A')]:
            params = dict(original=[kind], id=[key], back=['https://invalid.invalid/'])
            page = student_learning.page(self.repo, self.user, params)
            self.assertIn('试做独立新题', page)
            self.assertIn('我的作答：' + answer, page)
            self.assertIn('href="app?module=history"', page)
            self.assertIn('<summary>查看参考答案与解析</summary>', page)
            self.assertIn('<p>解析</p>', page)
            for hidden in ('修改后', 'answer-review-note', '<form', 'data-student-solution', 'invalid.invalid'):
                self.assertNotIn(hidden, page)
            with self.assertRaises(ResourceNotFound):
                student_learning.page(self.repo, self.other, params)
        self.assertEqual(changes, self.c.total_changes)

    def test_original_response_preserves_child_and_exam_return(self):
        group = self.grouped_fixture()
        w = group['members'][1]
        document = json.loads(self.c.execute('select document_json from question_content_revisions where id=?', (group['revision_id'],)).fetchone()[0])
        document['children'][0]['analysis_md'] = '其余小问解析'
        document['children'][1]['analysis_md'] = '本小问解析 $R=2\\Omega$\n\n![解析图](asset:solution-figure)'
        self.c.execute('update question_content_revisions set document_json=? where id=?', (json.dumps(document), group['revision_id']))
        params = dict(original=['response'], id=[w['response_id']], back=['exam'])
        before = self.c.total_changes
        page = student_learning.page(self.repo, self.user, params, '/physics')
        self.assertIn(w['part_label'] + '小问', page)
        self.assertIn('exams?id=%s#exam-question-%s' % (w['assessment_id'], w['snapshot']['position']), page)
        self.assertIn('本小问解析', page)
        self.assertIn('/physics/api/question-assets/solution-figure?snapshot_id=' + w['snapshot']['id'] + '&amp;solution=1', page)
        self.assertNotIn('其余小问解析', page)
        self.assertNotIn('此版本未收录解析', page)
        self.assertEqual(before, self.c.total_changes)
        self.c.execute("update student_responses set outcome='pending' where id=?", (w['response_id'],))
        self.assertNotIn('本小问解析', student_learning.page(self.repo, self.user, params))
        self.c.execute("update assessment_participants set status='not_submitted' where assessment_id=? and student_id=?",
                       (w['assessment_id'], self.user['id']))
        with self.assertRaises(ResourceNotFound):
            student_learning.page(self.repo, self.user, params)

    def test_question_reports_keep_child_identity_source_and_rendered_version(self):
        from html import unescape
        import re
        from highschoolphysics import question_reports

        def tickets(page):
            return [unescape(value) for value in re.findall(r'data-question-report="([^"]+)"', page)]

        group = self.grouped_fixture()
        assessment = group['anchor']['assessment_id']
        rows = self.c.execute('select * from question_version_snapshots where assessment_id=? order by position', (assessment,)).fetchall()
        bank = student_learning.bank_page_data(self.repo, self.user, {'search': ['实验小问']})['items_html']
        review = learning_views.exams(self.repo, self.user, assessment)
        redo = learning_views.student(self.repo, self.user, {'practice': [group['id']]})
        for source, page in (('bank', bank), ('assessment', review), ('exam_wrong', redo)):
            rendered = tickets(page)
            self.assertEqual(3, len(rendered), source)
            for ticket in rendered:
                self.assertEqual({'ok': True}, question_reports.submit(self.c, self.user, {'ticket': ticket, 'category': 'formula'}))
            saved = self.c.execute('select * from student_question_reports where source=? order by id', (source,)).fetchall()
            self.assertEqual({row['question_id'] for row in rows}, {row['question_id'] for row in saved})
            self.assertEqual({'part-1', 'part-2', 'part-3'}, {row['child_key'] for row in saved})
            self.assertEqual({group['revision_id']}, {row['revision_id'] for row in saved})
            if source != 'bank':
                self.assertEqual({row['id'] for row in rows}, {row['snapshot_id'] for row in saved})

        trial = self.trial()
        start = tickets(student_learning.practice(self.repo, self.user, trial, '', 'app'))[0]
        self.c.execute('update questions set version=version+1 where id=?', (trial['question_id'],))
        self.c.commit()
        question_reports.submit(self.c, self.user, {'ticket': start, 'category': 'missing_image'})
        student_learning.api(self.repo, self.user, 'bank-submit', {'trial_id': trial['id'], 'answer': 'A'})
        student_learning.api(self.repo, self.user, 'bank-add-wrong', {'trial_id': trial['id']})
        personal = next(w for w in student_learning.wrongs(self.repo, self.user) if w['personal'])
        personal_page = learning_views.student(self.repo, self.user, {'practice': [personal['id']]})
        question_reports.submit(self.c, self.user, {'ticket': tickets(personal_page)[0], 'category': 'stem'})
        for row in self.c.execute("select * from student_question_reports where source in ('trial','personal_wrong')"):
            self.assertEqual(trial['id'], row['context_id'])
            self.assertEqual(trial['question_version'], row['question_version'])

    def test_question_report_http_validation_retries_permissions_and_migration(self):
        from concurrent.futures import ThreadPoolExecutor
        from html import unescape
        import re
        import sqlite3
        import tempfile
        from pathlib import Path
        from tests.http_support import LivePhysicsServer, seed_other_class

        seed_other_class(self.c)
        # This shared paper must be released in both classes for the report test.
        self.c.execute("update assessment_sessions set status='已发布', grading_status='published' where id='assess-week-2'")
        self.c.commit()
        baseline = [tuple(row) for row in self.c.execute('select * from student_responses')]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'question-reports.sqlite3'
            with sqlite3.connect(path) as dest:
                self.c.backup(dest)
                dest.execute('drop table student_question_reports')
                dest.execute('drop table question_report_config')
            with LivePhysicsServer(path, seed=False) as server:
                _, student, _ = server.login('stu_1001', 'student123')
                _, other, _ = server.login('stu_1002', 'student123')
                _, teacher, _ = server.login('teacher_li', 'teacher123')
                _, outside, _ = server.login('teacher_wang', 'teacher123')
                headers = {'Cookie': student, 'X-Forwarded-Prefix': '/physics'}
                status, _, page = server.request('GET', '/exams?id=assess-week-1', headers=headers)
                self.assertEqual(200, status)
                self.assertIn(b'action="/physics/api/student/question-reports"', page)
                ticket = unescape(re.search(r'data-question-report="([^"]+)"', page.decode())[1])
                origin = 'http://%s:%s' % server.address
                endpoint = '/api/student/question-reports'

                def post(payload, cookie=student, submitted_origin=origin):
                    return server.request('POST', endpoint, json.dumps(payload).encode(),
                                          {'Cookie': cookie, 'Origin': submitted_origin,
                                           'Content-Type': 'application/json'})[0]

                detail = '图' * 19 + '😀'
                payload = {'ticket': ticket, 'category': 'other', 'detail': '\u0085' + detail + '\u3000'}
                with ThreadPoolExecutor(max_workers=2) as workers:
                    self.assertEqual([200, 200], list(workers.map(post, (payload, payload))))
                db = connect(path)
                try:
                    initialize_database(db)
                finally:
                    db.close()
                self.assertEqual(200, post(dict(payload, detail=detail)))
                self.assertEqual(400, post(dict(payload, detail=detail + '错')))
                self.assertEqual(400, post(dict(payload, detail='\u3000 ')))
                self.assertEqual(403, post(payload, other))
                self.assertEqual(403, post(payload, teacher))
                self.assertEqual(403, post(payload, submitted_origin='http://example.test'))
                self.assertEqual(403, post(dict(payload, ticket=ticket.replace('assessment', 'exam_wrong', 1))))
                self.assertEqual(403, server.request('GET', '/question-bank/reports', headers={'Cookie': student})[0])
                status, staff_headers, staff_page = server.request('GET', '/question-bank/reports', headers={'Cookie': teacher})
                self.assertEqual(200, status)
                self.assertEqual('private, no-store', staff_headers['Cache-Control'])
                self.assertIn(detail.encode(), staff_page)
                self.assertNotIn(b'stu-1001', staff_page)
                status, _, outside_page = server.request('GET', '/question-bank/reports', headers={'Cookie': outside})
                self.assertEqual(200, status)
                self.assertNotIn(detail.encode(), outside_page)
                db = connect(path)
                try:
                    with db:
                        db.execute("update assessment_sessions set grading_status='draft' where id='assess-week-1'")
                finally:
                    db.close()
                self.assertEqual(403, post(dict(payload, detail='状态变更')))
            db = connect(path)
            try:
                initialize_database(db)
                initialize_database(db)
                self.assertEqual([detail], [r[0] for r in db.execute('select detail from student_question_reports')])
                self.assertEqual(baseline, [tuple(row) for row in db.execute('select * from student_responses')])
            finally:
                db.close()

    def test_home_is_wrong_book_and_settings_filter_only_queue(self):
        page=learning_views.student(self.repo,self.user,{})
        for label in ('待复习','错题本','知识星图','历史测试','题库','关注设置'):self.assertIn(label,page)
        self.assertIn('app?module=starmap',page)
        self.assertNotIn('我的学习地图',page)
        self.assertIn('daily-tasks',page)
        self.assertIn('student-wrong',learning_views.student(self.repo,self.user,{'module':['wrong']}))
        originals=[tuple(r) for r in self.c.execute('select * from student_responses')]
        student_learning.api(self.repo,self.user,'student-preferences',dict(types=['experiment'],levels=['挑战']))
        page=learning_views.student(self.repo,self.user,{})
        self.assertIn('今日目标：完成 5 道选择题，或 1 道大题',page)
        self.assertIn('开始今日任务',page)
        self.assertEqual(originals,[tuple(r) for r in self.c.execute('select * from student_responses')])
        self.assertIn('student-wrong',learning_views.student(self.repo,self.user,{'module':['wrong']}))
        with self.assertRaises(InvalidRequest):student_learning.api(self.repo,self.user,'student-preferences',dict(types=['fake']))

    def test_map_reuses_groups_and_refreshes_evidence_on_next_request(self):
        with patch.object(student_learning,'group_wrongs',wraps=student_learning.group_wrongs) as groups:
            with patch.object(self.repo,'get_question',side_effect=AssertionError('redundant per-question statistics')):
                page=learning_views.student(self.repo,self.user,{'module':['graph']})
            self.assertEqual(1,groups.call_count)
        self.assertIn('知识星图',page)
        # Request reuse must not freeze later progress or mastered state.
        wrongs=student_learning.group_wrongs(self.repo,self.user)
        for group in wrongs:
            for wrong in group['members']:
                self.c.execute('insert into student_mastered_wrongs(student_id,wrong_id,mastered_at) values (?,?,?)',
                    (self.user['id'],wrong['id'],learning.now()))
        self.c.commit()
        refreshed=learning_views.student(self.repo,self.user,{})
        self.assertIn('今天没有到期的错题',refreshed)

    def test_response_indexes_survive_existing_database_initialization(self):
        for name in ('idx_responses_student_question','idx_responses_question'):
            self.c.execute('drop index '+name)
        self.c.commit()
        before=[tuple(row) for row in self.c.execute('select * from student_responses')]
        initialize_database(self.c)
        initialize_database(self.c)
        plan=self.c.execute('explain query plan select * from student_responses where student_id=? and question_id=?',
            (self.user['id'],'question')).fetchall()
        self.assertTrue(any('idx_responses_student_question' in row[3] for row in plan))
        self.assertEqual(before,[tuple(row) for row in self.c.execute('select * from student_responses')])

    def test_choice_trial_requires_answer_freezes_and_idempotent_add(self):
        t=self.trial();before=self.c.execute('select count(*) from student_responses').fetchone()[0]
        with self.assertRaises(InvalidRequest):student_learning.api(self.repo,self.user,'bank-submit',dict(trial_id=t['id']))
        with self.assertRaises(InvalidRequest):student_learning.api(self.repo,self.user,'bank-submit',dict(trial_id=t['id'],answer='A',self_outcome='correct'))
        self.c.execute("update questions set answer_json='{}' where id=?",(t['question_id'],));self.c.commit()
        frozen=student_learning.owned_trial(self.c,self.user,t['id']);self.assertEqual(frozen['rule_json'],t['rule_json'])
        result=student_learning.api(self.repo,self.user,'bank-submit',dict(trial_id=t['id'],answer='A'))
        self.assertIn(result['outcome'],('correct','wrong'))
        if result['outcome']=='wrong':
            for _ in range(2):student_learning.api(self.repo,self.user,'bank-add-wrong',dict(trial_id=t['id']))
            self.assertEqual(1,self.c.execute('select count(*) from student_personal_wrongs').fetchone()[0])
            self.assertTrue(any(w['personal'] for w in student_learning.wrongs(self.repo,self.user)))
        self.assertEqual(before,self.c.execute('select count(*) from student_responses').fetchone()[0])
        with self.assertRaises(ResourceNotFound):student_learning.owned_trial(self.c,self.other,t['id'])
        with self.assertRaises(PermissionDenied):question_bank.staff(self.user)
        self.assertTrue(question_bank.library(self.repo,self.user)['total'])

    def test_fill_self_report_requires_solution_and_preserves_initial_exam_answer(self):
        w=student_learning.wrongs(self.repo,self.user)[0]
        self.c.execute('update question_version_snapshots set grading_rule_json=? where id=?',(json.dumps({'type':'fill','answer':'2'}),w['snapshot']['id']));self.c.commit()
        before=tuple(self.c.execute('select initial_answer,outcome from student_responses where id=?',(w['response_id'],)).fetchone())
        payload=dict(wrong_id=w['id'],unified='1',self_outcome='correct',request_key='self-report')
        with self.assertRaises(InvalidRequest):learning.submit(self.repo,self.user['id'],payload)
        learning.api(self.repo,self.user,'solution',dict(wrong_id=w['id']))
        a=learning.submit(self.repo,self.user['id'],payload)
        self.assertEqual('correct',a['outcome']);self.assertEqual(1,a['self_reported']);self.assertEqual('verify',a['purpose'])
        self.assertEqual(a['id'],learning.submit(self.repo,self.user['id'],payload)['id'])
        with self.assertRaises(StateConflict):learning.submit(self.repo,self.user['id'],dict(payload,self_outcome='wrong'))
        self.assertEqual(before,tuple(self.c.execute('select initial_answer,outcome from student_responses where id=?',(w['response_id'],)).fetchone()))
        html=learning_views.student(self.repo,self.user,{'practice':[w['id']]})
        self.assertNotIn('textarea',html);self.assertNotIn('练习方式',html);self.assertIn('第 2 次重做',html)

    def test_mastered_requires_confirmation_and_preserves_exam_evidence(self):
        g=student_learning.group_wrongs(self.repo,self.user)[0]
        wid=g['id']
        before=[tuple(r) for r in self.c.execute('select * from student_responses')]
        wrongs=[tuple(r) for r in self.c.execute('select * from wrong_questions')]
        attempts=[tuple(r) for r in self.c.execute('select * from redo_attempts')]
        with self.assertRaises(InvalidRequest):learning.api(self.repo,self.user,'wrong-mastered',dict(wrong_id=wid))
        with self.assertRaises(PermissionDenied):learning.api(self.repo,self.other,'wrong-mastered',dict(wrong_id=wid,confirmed=True))
        result=learning.api(self.repo,self.user,'wrong-mastered',dict(wrong_id=wid,confirmed=True))
        self.assertEqual(result,learning.api(self.repo,self.user,'wrong-mastered',dict(wrong_id=wid,confirmed=True)))
        self.assertFalse(any(w['id']==wid for w in student_learning.wrongs(self.repo,self.user)))
        self.assertFalse(learning.progress(self.c,g['anchor'])['available'])
        self.assertEqual(before,[tuple(r) for r in self.c.execute('select * from student_responses')])
        self.assertEqual(wrongs,[tuple(r) for r in self.c.execute('select * from wrong_questions')])
        self.assertEqual(attempts,[tuple(r) for r in self.c.execute('select * from redo_attempts')])
        with self.assertRaises(PermissionDenied):student_learning.page(self.repo,self.user,{'practice':[wid]})
        learning.migrate(self.c)
        self.assertFalse(any(w['id']==wid for w in student_learning.wrongs(self.repo,self.user)))

    def test_mastered_personal_question_removed_from_review(self):
        t=self.trial()
        student_learning.api(self.repo,self.user,'bank-submit',dict(trial_id=t['id'],answer='A'))
        student_learning.api(self.repo,self.user,'bank-add-wrong',dict(trial_id=t['id']))
        w=next(w for w in student_learning.wrongs(self.repo,self.user) if w['personal'])
        learning.api(self.repo,self.user,'wrong-mastered',dict(wrong_id=w['id'],confirmed=True))
        self.assertFalse(any(item['personal'] for item in student_learning.wrongs(self.repo,self.user)))
        self.assertEqual(1,self.c.execute('select count(*) from student_personal_wrongs').fetchone()[0])
        self.assertEqual('wrong',student_learning.owned_trial(self.c,self.user,t['id'])['outcome'])

    def test_mastered_group_removes_every_wrong_part(self):
        g=self.grouped_fixture()
        learning.api(self.repo,self.user,'wrong-mastered',dict(wrong_id=g['id'],confirmed=True))
        ids={w['id'] for w in g['members']}
        self.assertTrue(len(ids)>1)
        self.assertFalse(ids & {w['id'] for w in student_learning.wrongs(self.repo,self.user)})
        page=student_learning.page(self.repo,self.user,{'module':['wrong'],'mastered':['1']})
        self.assertIn('已移出错题本，不再提示复习',page)
        for wid in ids:self.assertNotIn('practice='+wid,page)

    def test_first_choice_record_folded_and_fill_score_from_evidence(self):
        rows=student_learning.wrongs(self.repo,self.user)
        choice=next(w for w in rows if w['kind'] in student_learning.CHOICE)
        self.assertIn('<summary>首次作答记录</summary>',student_learning.first_record(self.c,choice))
        fill=dict(choice,kind='fill')
        self.assertIn('首次作答得分',student_learning.first_record(self.c,fill))
        self.assertNotIn('首次作答记录',student_learning.first_record(self.c,fill))
        self.c.execute("insert into response_evidence(id,response_id,raw_answer,extraction_method,imported_score,imported_max_score,created_at) values(?,?,'','test',2,4,?)", ('score-fixture',fill['response_id'],learning.now()));self.c.commit()
        self.assertIn('2.0 / 4.0',student_learning.first_record(self.c,fill))

    def test_graph_all_three_sorted_rates_links_and_history_separation(self):
        g=student_learning.graph(self.repo,self.user)
        for name in student_learning.KINDS.values():self.assertIn(name,g)
        self.assertIn('<meter',g);self.assertIn('app?module=bank&knowledge=',g)
        history=student_learning.history(self.repo,self.user)
        self.assertIn('历史考试',history);self.assertIn('最近练习结果',history)
        self.assertNotIn('李华',history)
        bank=learning_views.student(self.repo,self.user,{'module':['bank']})
        self.assertIn('data-action="bank-start"',bank);self.assertIn('素养点',bank)
        with self.assertRaises(ResourceNotFound):student_learning.own_question(self.repo,self.other,'does-not-exist')

    def test_http_student_routes_trial_ownership_and_staff_mutations_blocked(self):
        import tempfile,sqlite3
        from pathlib import Path
        from tests.http_support import LivePhysicsServer
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'student.sqlite3'
            with sqlite3.connect(path) as dest:self.c.backup(dest)
            with LivePhysicsServer(path,seed=False) as server:
                _,cookie,_=server.login('stu_1001','student123')
                for route in ('/app','/app?module=wrong','/app?module=history','/app?module=graph','/app?module=bank','/app?review=1'):
                    code,_,html=server.request('GET',route,headers={'Cookie':cookie,'X-Forwarded-Prefix':'/physics'})
                    self.assertEqual(200,code,route);self.assertNotIn('李华',html.decode())
                qid=self.c.execute("select id from questions where question_type='single_choice' limit 1").fetchone()[0]
                code,_,body=server.post_json('/api/learning/bank-start',dict(question_id=qid,request_key='http-start'),cookie)
                self.assertEqual(200,code);tid=json.loads(body)['result']['url'].split('=')[1]
                code,_,_=server.request('GET','/app?trial='+tid,headers={'Cookie':cookie})
                self.assertEqual(200,code)
                _,other,_=server.login('stu_1002','student123')
                code,_,_=server.post_json('/api/learning/bank-solution',dict(trial_id=tid),other)
                self.assertEqual(404,code)
                code,_,_=server.post_json('/api/learning/student-preferences',dict(types=['single_choice'],levels=['基础']),cookie)
                self.assertEqual(200,code)
                code,_,_=server.post_json('/api/learning/question',dict(stem='禁止学生建题'),cookie)
                self.assertEqual(403,code)
                code,_,_=server.request('GET','/question-bank',headers={'Cookie':cookie})
                self.assertEqual(403,code)

    def grouped_fixture(self):
        from highschoolphysics.document_models import canonical_sha256
        teacher=dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        ids=[]
        for n in range(1,4):
            q=self.repo.create_question(teacher['id'],'实验小问%s'%n,{}, {'answer':'2'},'小问解析','experiment','分组测试','高三','','medium')
            self.repo.confirm_question_tags(teacher['id'],q['id'],knowledge_node_ids=['kn-pep2019-r1-c04-s03'],ability_tag_ids=['ab-model-construction'],literacy_tag_ids=[self.repo.literacy_tags()[0]['id']])
            ids.append(q['id'])
        doc=dict(schema_version=1,number='13',kind='experiment',stem_md='同一道完整实验题的公共条件 $R_1=2\\,\\Omega$。',options=[],answer_md='',analysis_md='',answer_state='verified',grading_rule=None,source_spans=[],asset_refs=[],issues=[],children=[dict(key='part-%s'%n,label='(%s)'%n,kind='experiment',stem_md='第%s小问的完整问题。'%n,options=[],answer_md='参考答案：2',analysis_md='按电路规律分析。',answer_state='verified',source_spans=[]) for n in range(1,4)])
        self.c.execute('insert into question_content_groups(id,school_id,current_revision_id,created_by) values(?,?,NULL,?)',('student-group-fixture',teacher['school_id'],teacher['id']))
        self.c.execute('insert into question_content_revisions(id,group_id,revision_no,schema_version,document_json,content_sha256,review_state,answer_state,created_by,change_reason) values(?,?,1,1,?,?,?,?,?,?)',('student-group-revision','student-group-fixture',json.dumps(doc),canonical_sha256(doc),'verified','verified',teacher['id'],'fixture'))
        self.c.execute('update question_content_groups set current_revision_id=? where id=?',('student-group-revision','student-group-fixture'))
        for n,qid in enumerate(ids,1):self.c.execute('insert into question_content_bindings(question_id,group_id,child_key) values(?,?,?)',(qid,'student-group-fixture','part-%s'%n))
        self.c.commit()
        aid=learning.api(self.repo,teacher,'assessment',dict(title='整题合并复习',class_id='class-physics-1',questions=ids))['url'].split('=')[1]
        students=self.c.execute('select u.username from users u join assessment_participants p on p.student_id=u.id where p.assessment_id=?',(aid,)).fetchall()
        records=[dict(student=u[0],number=str(n),score=0 if n==1 else 1 if n==2 else 2,max_score=2) for u in students for n in range(1,4)]
        payload=dict(assessment_id=aid,records=records,request_key='group-import')
        preview=learning.api(self.repo,teacher,'answers',payload)
        learning.api(self.repo,teacher,'answers',dict(payload,confirm=True,preview_token=preview['preview_token']))
        learning.api(self.repo,teacher,'publish',dict(assessment_id=aid))
        self.c.execute("update student_responses set effective_from='2026-01-01T00:00:00+00:00' where assessment_id=?",(aid,));self.c.commit()
        g=next(g for g in student_learning.group_wrongs(self.repo,self.user) if g['revision_id']=='student-group-revision')
        return g

    def test_grouped_parent_shown_once_with_child_scores_and_sidebars(self):
        g=self.grouped_fixture();self.assertEqual(2,len(g['members']))
        page=learning_views.student(self.repo,self.user,{'module':['wrong']})
        self.assertEqual(1,page.count('同一道完整实验题的公共条件'))
        self.assertIn('<article class="student-wrong">',page)
        self.assertNotIn('<details class="student-wrong">',page)
        self.assertIn('student-filter-sidebar',page);self.assertIn('data-filter-scope="wrong"',page)
        scores=student_learning.group_first_record(self.c,g,self.user)
        self.assertEqual(2,scores.count('需要复习'));self.assertEqual(1,scores.count('无需复习'))
        for score in ('0.0 / 2.0','1.0 / 2.0','2.0 / 2.0'):self.assertIn(score,scores)
        practice=learning_views.student(self.repo,self.user,{'practice':[g['members'][1]['id']]})
        self.assertEqual(1,practice.count('同一道完整实验题的公共条件'))
        self.assertEqual(1,practice.count('data-action="group-submit"'))
        self.assertIn('name="member_ids"',practice)

    def test_active_practice_loads_figures_without_waiting_for_viewport(self):
        g=self.grouped_fixture()
        document=json.loads(self.c.execute('select document_json from question_content_revisions where id=?',(g['revision_id'],)).fetchone()[0])
        document['stem_md']+='\n\n![电路图](asset:figure1)'
        self.c.execute('update question_content_revisions set document_json=? where id=?',(json.dumps(document),g['revision_id']))
        self.c.commit()
        notebook=learning_views.student(self.repo,self.user,{'module':['wrong']})
        self.assertIn('loading="lazy"',notebook)
        practice=learning_views.student(self.repo,self.user,{'practice':[g['id']]})
        self.assertIn('loading="eager"',practice)
        self.assertNotIn('loading="lazy"',practice)
        trial=self.trial()
        document=json.loads(trial['document_json'])
        document['stem_md']+='\n\n![示意图](asset:figure2)'
        trial['document_json']=json.dumps(document)
        rendered=student_learning.practice(self.repo,self.user,trial,'/physics','app')
        self.assertIn('loading="eager"',rendered)
        self.assertNotIn('loading="lazy"',rendered)

    def test_hierarchical_knowledge_opens_selection_and_parent_includes_children(self):
        items=[dict(id='book',name='教材'),dict(id='chapter',name='章节',parent_id='book'),dict(id='point',name='知识点',parent_id='chapter')]
        html=student_learning.knowledge_picker(items,'point')
        self.assertEqual(2,html.count('class="student-knowledge-branch" open'))
        self.assertIn('value="point" checked',html)
        self.assertIn('全部：章节',html)
        self.grouped_fixture()
        parent='kn-pep2019-r1-c04'
        params={'module':['wrong'],'knowledge':[parent]}
        self.assertIn('同一道完整实验题',learning_views.student(self.repo,self.user,params))
        bank=learning_views.student(self.repo,self.user,dict(params,module=['bank']))
        self.assertIn('同一道完整实验题',bank)
        self.assertNotIn('<select name="knowledge"',bank)

    def test_group_submit_atomic_and_idempotent_after_mastery(self):
        g=self.grouped_fixture();members=student_learning.review_members(g)
        first_answers=[tuple(r) for r in self.c.execute('select id,initial_answer,outcome from student_responses')]
        payload=dict(wrong_id=g['id'],member_ids=json.dumps([w['id'] for w in members]),result_0='correct',result_1='wrong',request_key='group-redo-fixture')
        learning.api(self.repo,self.user,'solution',dict(wrong_id=members[0]['id']))
        with self.assertRaises(InvalidRequest):student_learning.api(self.repo,self.user,'group-submit',payload)
        self.assertEqual(0,self.c.execute('select count(*) from redo_attempts').fetchone()[0])
        student_learning.api(self.repo,self.user,'group-solution',dict(wrong_id=g['id']))
        result=student_learning.api(self.repo,self.user,'group-submit',payload)
        self.assertEqual(['correct','wrong'],[p['outcome'] for p in result['parts']])
        self.assertEqual(result,student_learning.api(self.repo,self.user,'group-submit',payload))
        self.assertEqual(2,self.c.execute('select count(*) from redo_attempts').fetchone()[0])
        self.assertEqual(1,student_learning.group_attempt_count(self.c,self.user,g))
        self.assertEqual(first_answers,[tuple(r) for r in self.c.execute('select id,initial_answer,outcome from student_responses')])
        with self.assertRaises(StateConflict):student_learning.api(self.repo,self.user,'group-submit',dict(payload,result_1='correct'))
        # An acknowledged group batch can be retried after all members leave review.
        for w in members:
            self.c.execute('delete from redo_attempts where wrong_question_id=?',(w['id'],))
            for n,date in enumerate(('2026-01-02','2026-01-05','2026-01-12','2026-01-26')):
                self.c.execute('insert into redo_attempts(id,school_id,wrong_question_id,student_id,outcome,purpose,submitted_at) values(?,?,?,?,?,?,?)',('pre-%s-%s'%(w['id'],n),self.user['school_id'],w['id'],self.user['id'],'correct','verify',date+'T00:00:00+00:00'))
        self.c.commit()
        done=dict(payload,request_key='group-mastered',result_1='correct')
        result=student_learning.api(self.repo,self.user,'group-submit',done)
        self.assertEqual('correct',result['outcome'])
        self.assertEqual([],student_learning.review_members(student_learning.group_for(self.repo,self.user,g['id'])))
        self.assertEqual(result,student_learning.api(self.repo,self.user,'group-submit',done))

    def test_automatically_mastered_group_can_be_reopened_and_redone(self):
        group = self.grouped_fixture()
        teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        learning.api(self.repo, teacher, 'settings', dict(class_id=self.user['class_id'], review_intervals='1'))
        yesterday = datetime.now(learning.TZ) - timedelta(days=1)
        for w in group['members']:
            self.c.execute(
                'insert into redo_attempts(id,school_id,wrong_question_id,student_id,outcome,purpose,submitted_at) values(?,?,?,?,?,?,?)',
                ('mastered-' + w['id'], self.user['school_id'], w['id'], self.user['id'], 'correct', 'verify', yesterday.isoformat()),
            )
        self.c.commit()
        wrong_id = group['id']
        self.assertTrue(student_learning.group_for(self.repo, self.user, wrong_id)['auto_mastered'])
        html = learning_views.student(self.repo, self.user, {'practice': [wrong_id]})
        self.assertIn('data-action="group-submit"', html)
        solution = student_learning.api(self.repo, self.user, 'group-solution', dict(wrong_id=wrong_id))
        self.assertTrue(solution['can_self_report'])
        payload = dict(wrong_id=wrong_id, member_ids=json.dumps([w['id'] for w in group['members']]),
                       result_0='correct', result_1='wrong', request_key='redo-mastered-group')
        result = student_learning.api(self.repo, self.user, 'group-submit', payload)
        self.assertEqual('wrong', result['outcome'])
        self.assertFalse(student_learning.group_for(self.repo, self.user, wrong_id)['auto_mastered'])
        self.assertEqual(result, student_learning.api(self.repo, self.user, 'group-submit', payload))

    def test_looking_at_choice_solution_before_redo_only_records_practice(self):
        exam = next(w for w in student_learning.wrongs(self.repo, self.user) if w['kind'] in student_learning.CHOICE)
        answer = learning.api(self.repo, self.user, 'solution', dict(wrong_id=exam['id']))['answer']
        result = learning.submit(self.repo, self.user['id'], dict(
            wrong_id=exam['id'], unified='1', answer=answer, request_key='seen-exam-choice'
        ))
        self.assertEqual(('correct', 'learn', 0), (result['outcome'], result['purpose'], result['progress']['count']))

        trial = self.trial()
        student_learning.api(self.repo, self.user, 'bank-submit', dict(trial_id=trial['id'], answer='A'))
        student_learning.api(self.repo, self.user, 'bank-add-wrong', dict(trial_id=trial['id']))
        personal = next(w for w in student_learning.wrongs(self.repo, self.user) if w['personal'])
        old_date = datetime.now(learning.TZ).date() - timedelta(days=3)
        self.c.execute('update student_bank_trials set submitted_at=? where id=?', (str(old_date), trial['id']))
        self.c.commit()
        student_learning.api(self.repo, self.user, 'personal-solution', dict(wrong_id=personal['id']))
        result = student_learning.api(self.repo, self.user, 'personal-submit', dict(
            wrong_id=personal['id'], answer='B', request_key='seen-personal-choice'
        ))
        self.assertEqual(('correct', 0), (result['outcome'], result['progress']['count']))
        self.assertIn('已记为今日练习', result['progress_message'])

    def test_bank_pagination_avoids_full_bank_loading_and_keeps_groups_intact(self):
        from highschoolphysics.document_models import canonical_sha256
        teacher=dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        part_ids=[]
        for n in range(1,4):
            q=self.repo.create_question(teacher['id'],'分页实验小问%s'%n,{},{'answer':'2'},'解析','experiment','分页测试','高三','','medium')
            part_ids.append(q['id'])
        doc=dict(schema_version=1,number='99',kind='experiment',stem_md='分页完整大题题干。',options=[],answer_md='',analysis_md='',answer_state='verified',grading_rule=None,source_spans=[],asset_refs=[],issues=[],children=[dict(key='part-%s'%n,label='(%s)'%n,kind='experiment',stem_md='小问%s'%n,options=[],answer_md='2',analysis_md='',answer_state='verified',source_spans=[]) for n in range(1,4)])
        self.c.execute('insert into question_content_groups(id,school_id,current_revision_id,created_by) values(?,?,NULL,?)',('bank-page-group',teacher['school_id'],teacher['id']))
        self.c.execute('insert into question_content_revisions(id,group_id,revision_no,schema_version,document_json,content_sha256,review_state,answer_state,created_by,change_reason) values(?,?,1,1,?,?,?,?,?,?)',('bank-page-rev','bank-page-group',json.dumps(doc),canonical_sha256(doc),'verified','verified',teacher['id'],'fixture'))
        self.c.execute('update question_content_groups set current_revision_id=? where id=?',('bank-page-rev','bank-page-group'))
        for n,qid in enumerate(part_ids,1):
            self.c.execute('insert into question_content_bindings(question_id,group_id,child_key) values(?,?,?)',(qid,'bank-page-group','part-%s'%n))
        for i in range(12):
            self.repo.create_question(teacher['id'],'分页独立题%02d'%i,{'A':'甲','B':'乙'},{'answer':'A'},'解析','single_choice','分页测试','高三','','medium')
        self.c.commit()
        total_qids=self.c.execute('select count(*) from questions where school_id=?',(self.user['school_id'],)).fetchone()[0]
        seen_stats_counts=[]
        orig_stats=student_learning.statistics
        def tracked_stats(conn,qids):
            seen_stats_counts.append(len(list(dict.fromkeys(qids))))
            return orig_stats(conn,qids)
        with patch.object(question_bank,'library',side_effect=AssertionError('bank must not call full library()')):
            with patch.object(self.repo,'get_question',side_effect=AssertionError('bank must not call get_question per item')):
                with patch.object(student_learning,'statistics',side_effect=tracked_stats):
                    page1=student_learning.bank_page_data(self.repo,self.user,{'module':['bank'],'page':['1']})
                    page2=student_learning.bank_page_data(self.repo,self.user,{'module':['bank'],'page':['2']})
                    page20=student_learning.bank_page_data(self.repo,self.user,{'module':['bank'],'page':['1'],'page_size':['20']})
                    level_page=student_learning.bank_page_data(self.repo,self.user,{'module':['bank'],'level':['未分级']})
        self.assertEqual(10,page1['shown_groups'])
        self.assertTrue(page1['has_next'])
        self.assertFalse(page1['has_prev'])
        self.assertEqual(page1['total_groups'],page2['total_groups'])
        self.assertEqual(page1['total_groups']-10,page2['shown_groups'])
        self.assertTrue(page2['has_prev'])
        self.assertLess(seen_stats_counts[0],total_qids)
        self.assertLess(seen_stats_counts[1],total_qids)
        self.assertEqual(page1['total_groups'],page20['shown_groups'])
        self.assertEqual(1,level_page['page'])
        self.assertGreater(level_page['total_groups'],0)
        # Ensure multi-part group appears intact on one page, never split across pages.
        in_p1='分页完整大题题干' in page1['items_html']
        in_p2='分页完整大题题干' in page2['items_html']
        self.assertNotEqual(in_p1,in_p2)
        target_html=page1['items_html'] if in_p1 else page2['items_html']
        for n in range(1,4):
            self.assertIn('试做小问 (%s)'%n,target_html)
        with self.assertRaises(InvalidRequest):
            student_learning.bank_page_data(self.repo,self.user,{'module':['bank'],'page':['bad']})
        with self.assertRaises(InvalidRequest):
            student_learning.bank_page_data(self.repo,self.user,{'module':['bank'],'page_size':['999']})

    def test_http_student_bank_api_pagination_and_auth(self):
        import tempfile,sqlite3
        from pathlib import Path
        from tests.http_support import LivePhysicsServer
        teacher=dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        for i in range(12):
            self.repo.create_question(teacher['id'],'接口分页题%02d'%i,{'A':'甲','B':'乙'},{'answer':'A'},'解析','single_choice','接口测试','高三','','medium')
        self.c.commit()
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'bank_api.sqlite3'
            with sqlite3.connect(path) as dest:self.c.backup(dest)
            with LivePhysicsServer(path,seed=False) as server:
                code,_,_=server.request('GET','/api/learning/bank')
                self.assertEqual(401,code)
                _,teacher_cookie,_=server.login('teacher_li','teacher123')
                code,_,_=server.request('GET','/api/learning/bank',headers={'Cookie':teacher_cookie})
                self.assertEqual(403,code)
                _,cookie,_=server.login('stu_1001','student123')
                code,_,body1=server.request('GET','/api/learning/bank?page=1&page_size=10',headers={'Cookie':cookie,'X-Forwarded-Prefix':'/physics'})
                self.assertEqual(200,code)
                d1=json.loads(body1)['result']
                self.assertEqual(1,d1['page'])
                self.assertEqual(10,d1['shown_groups'])
                self.assertTrue(d1['has_next'])
                code,_,body2=server.request('GET','/api/learning/bank?page=2&page_size=10',headers={'Cookie':cookie,'X-Forwarded-Prefix':'/physics'})
                self.assertEqual(200,code)
                d2=json.loads(body2)['result']
                self.assertEqual(2,d2['page'])
                self.assertGreater(d2['shown_groups'],0)
                self.assertNotEqual(d1['items_html'],d2['items_html'])
                code,_,_=server.request('GET','/api/learning/bank?page=abc',headers={'Cookie':cookie})
                self.assertEqual(400,code)
                code,_,_=server.request('GET','/api/learning/bank?page_size=15',headers={'Cookie':cookie})
                self.assertEqual(400,code)

    def test_tag_links_across_wrong_bank_and_practice_and_active_banner(self):
        teacher=dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        kn='kn-pep2019-r1-c02'
        ab='ab-model-construction'
        tags=[
            {'tag_type':'knowledge','tag_id':kn,'name':'牛顿第二定律'},
            {'tag_type':'ability','tag_id':ab,'name':'模型建构'},
        ]
        self.c.execute('update question_version_snapshots set tag_snapshot_json=?',(json.dumps(tags,ensure_ascii=False),))
        self.c.commit()
        for n in range(13):
            qid=self.repo.create_question(teacher['id'],'标签联动分页题 %02d'%n,{'A':'1','B':'2'},{'answer':'A'},'解析','single_choice','测试','高三','','medium')['id']
            self.repo.confirm_question_tags(teacher['id'],qid,knowledge_node_ids=[kn],ability_tag_ids=[ab],literacy_tag_ids=[])
        wrong_page=learning_views.student(self.repo,self.user,{'module':['wrong']})
        self.assertIn('app?module=bank&amp;knowledge=',wrong_page)
        self.assertIn('app?module=bank&amp;ability=',wrong_page)
        wid=student_learning.group_wrongs(self.repo,self.user)[0]['id']
        practice_page=learning_views.student(self.repo,self.user,{'practice':[wid]})
        self.assertIn('app?module=bank&amp;knowledge=',practice_page)
        with patch.object(self.repo,'get_question',side_effect=AssertionError('bank must not call get_question per row')):
            bank1=learning_views.student(self.repo,self.user,{'module':['bank'],'knowledge':[kn]})
            bank2=learning_views.student(self.repo,self.user,{'module':['bank'],'knowledge':[kn],'page':['2']})
        self.assertIn('student-active-filter',bank1)
        self.assertIn('查看全部题目',bank1)
        self.assertEqual(10,bank1.count('<article class="student-bank-question">'))
        self.assertIn('app?module=bank&amp;knowledge='+kn,bank1)
        self.assertIn('app?module=bank&amp;ability='+ab,bank1)
        self.assertGreaterEqual(bank2.count('<article class="student-bank-question">'),3)
        self.assertLessEqual(bank2.count('<article class="student-bank-question">'),10)

    def _seed_many_wrongs(self, count=15):
        teacher=dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        qids=[]
        for i in range(count):
            kind='single_choice' if i%2==0 else 'experiment'
            opts={'A':'甲','B':'乙'} if kind=='single_choice' else {}
            q=self.repo.create_question(teacher['id'],'分页错题%02d'%i,opts,{'answer':'B'},'解析',kind,'分页测试','高三','','medium')
            kn='kn-pep2019-r1-c02' if i%3==0 else 'kn-pep2019-r1-c04-s03'
            self.repo.confirm_question_tags(teacher['id'],q['id'],knowledge_node_ids=[kn],ability_tag_ids=['ab-calculation'],literacy_tag_ids=[])
            qids.append(q['id'])
        aid=learning.api(self.repo,teacher,'assessment',dict(title='错题分页测试卷',class_id='class-physics-1',questions=qids))['url'].split('=')[1]
        students=self.c.execute('select u.username from users u join assessment_participants p on p.student_id=u.id where p.assessment_id=?',(aid,)).fetchall()
        records=[dict(student=u[0],number=str(n),answer='A') if n%2==1 else dict(student=u[0],number=str(n),score=0,max_score=2) for u in students for n in range(1,count+1)]
        payload=dict(assessment_id=aid,records=records,request_key='wrong-page-import')
        preview=learning.api(self.repo,teacher,'answers',payload)
        learning.api(self.repo,teacher,'answers',dict(payload,confirm=True,preview_token=preview['preview_token']))
        learning.api(self.repo,teacher,'publish',dict(assessment_id=aid))
        self.c.execute("update student_responses set effective_from='2026-01-01T00:00:00+00:00' where assessment_id=?",(aid,))
        self.c.commit()
        return qids

    def test_wrong_book_pagination_filtering_and_batched_stats(self):
        self._seed_many_wrongs(15)
        all_wrongs=student_learning.group_wrongs(self.repo,self.user,include_difficulty=False)
        total=len(all_wrongs)
        self.assertGreaterEqual(total,15)
        seen_stats=[]
        orig_stats=student_learning.statistics
        def tracked_stats(conn,qids):
            seen_stats.append(len(list(dict.fromkeys(qids))))
            return orig_stats(conn,qids)
        with patch.object(student_learning,'statistics',side_effect=tracked_stats):
            p1=learning_views.student(self.repo,self.user,{'module':['wrong']})
            p2=learning_views.student(self.repo,self.user,{'module':['wrong'],'page':['2']})
            p_clamp=student_learning.wrong_book_page_data(self.repo,self.user,{'module':['wrong'],'page':['99']})
            p5=student_learning.wrong_book_page_data(self.repo,self.user,{'module':['wrong'],'page':['1'],'page_size':['5']})
            filtered=student_learning.wrong_book_page_data(self.repo,self.user,{'module':['wrong'],'type':['single_choice'],'page_size':['5'],'page':['1']})
            k_filtered=student_learning.wrong_book_page_data(self.repo,self.user,{'module':['wrong'],'knowledge':['kn-pep2019-r1-c02'],'page':['1']})
            s_filtered=student_learning.wrong_book_page_data(self.repo,self.user,{'module':['wrong'],'search':['分页错题00']})
            l_filtered=student_learning.wrong_book_page_data(self.repo,self.user,{'module':['wrong'],'level':['挑战']})
        self.assertEqual(10,p1.count('<article class="student-wrong">'))
        self.assertEqual(total-10,p2.count('<article class="student-wrong">'))
        self.assertIn('data-wrong-results',p1)
        self.assertIn('data-wrong-pagination',p1)
        self.assertEqual(2,p_clamp['page'])
        self.assertEqual(total-10,p_clamp['html'].count('<article class="student-wrong">'))
        self.assertEqual(5,p5['html'].count('<article class="student-wrong">'))
        self.assertIn('type=single_choice',filtered['html'])
        self.assertEqual(5,filtered['html'].count('<article class="student-wrong">'))
        self.assertGreater(k_filtered['total'],0)
        self.assertLess(k_filtered['total'],total)
        self.assertEqual(1,s_filtered['total'])
        self.assertGreater(l_filtered['total'],0)
        self.assertEqual(10,seen_stats[0])
        self.assertLessEqual(seen_stats[1],10)
        with self.assertRaises(InvalidRequest):
            student_learning.wrong_book_page_data(self.repo,self.user,{'module':['wrong'],'page':['bad']})
        with self.assertRaises(InvalidRequest):
            student_learning.wrong_book_page_data(self.repo,self.user,{'module':['wrong'],'page_size':['99']})

    def test_progress_bulk_matches_single_progress_and_indexes_exist(self):
        self._seed_many_wrongs(3)
        ws=student_learning.wrongs(self.repo,self.user,include_difficulty=False)
        for w in ws:
            if not w['personal']:
                single=learning.progress(self.c,w)
                self.assertEqual(single,w['progress'])
        indexes={r[0] for r in self.c.execute("select name from sqlite_master where type='index'")}
        for name in ('idx_wrong_questions_student_active','idx_response_evidence_response','idx_snapshot_bindings_revision','idx_redo_attempts_student','idx_snapshots_assessment'):
            self.assertIn(name,indexes)

    def test_http_student_wrongs_api_pagination_auth_and_mastery_clamp(self):
        import tempfile,sqlite3
        from pathlib import Path
        from tests.http_support import LivePhysicsServer
        self._seed_many_wrongs(10)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'wrongs_api.sqlite3'
            with sqlite3.connect(path) as dest:self.c.backup(dest)
            with LivePhysicsServer(path,seed=False) as server:
                code,_,_=server.request('GET','/api/student/wrongs')
                self.assertEqual(401,code)
                _,teacher_cookie,_=server.login('teacher_li','teacher123')
                code,_,_=server.request('GET','/api/student/wrongs',headers={'Cookie':teacher_cookie})
                self.assertEqual(403,code)
                _,cookie,_=server.login('stu_1001','student123')
                code,headers,body=server.request('GET','/api/student/wrongs?page=1&page_size=10',headers={'Cookie':cookie,'X-Forwarded-Prefix':'/physics'})
                self.assertEqual(200,code)
                self.assertEqual('private, no-store',headers.get('Cache-Control'))
                d1=json.loads(body)['result']
                self.assertEqual(1,d1['page'])
                self.assertEqual(10,d1['page_size'])
                self.assertEqual(10,d1['html'].count('<article class="student-wrong">'))
                self.assertGreater(d1['total'],10)
                self.assertIn('本题对我没有帮助，我要删除',d1['html'])
                self.assertIn('本题我已掌握，不需要再复习',d1['html'])
                code,_,_=server.request('GET','/api/student/wrongs?page=abc',headers={'Cookie':cookie})
                self.assertEqual(400,code)
                code,_,_=server.request('GET','/api/student/wrongs?page_size=99',headers={'Cookie':cookie})
                self.assertEqual(400,code)
                code,_,b2=server.request('GET','/api/student/wrongs?page=2&page_size=10',headers={'Cookie':cookie})
                self.assertEqual(200,code)
                d2=json.loads(b2)['result']
                import re
                wids=list(dict.fromkeys(re.findall(r'name="wrong_id" value="([^"]+)"',d2['html'])))
                self.assertTrue(wids)
                for wid in wids:
                    code,_,_=server.post_json('/api/learning/wrong-mastered',dict(wrong_id=wid,confirmed=True),cookie)
                    self.assertEqual(200,code)
                code,_,b_after=server.request('GET','/api/student/wrongs?page=2&page_size=10&mastered=1',headers={'Cookie':cookie})
                self.assertEqual(200,code)
                d_after=json.loads(b_after)['result']
                self.assertEqual(1,d_after['page'])
                self.assertIn('已移出错题本',d_after['html'])
                self.assertEqual(d1['due_count']-len(wids),d_after['due_count'])

    def test_delete_vs_mastered_lifecycle_filters_persistence_and_linked_counts(self):
        before = student_learning.wrong_book_page_data(self.repo, self.user, {}, '')
        self.assertIn('本题对我没有帮助，我要删除', before['html'])
        self.assertIn('本题我已掌握，不需要再复习', before['html'])
        self.assertLess(before['html'].index('href="app?practice='), before['html'].index('class="wrong-notes"'))
        self.assertIn('data-wrong-causes=', before['html'])
        self.assertIn('data-weak-knowledge=', before['html'])
        initial_total = before['filtered_total']
        w = next(item for item in student_learning.wrongs(self.repo, self.user))
        wid = w['id']
        # Delete requires explicit confirmation, hides from queue & denominators, and blocks submit.
        with self.assertRaises(InvalidRequest):
            learning.api(self.repo, self.user, 'wrong-delete', dict(wrong_id=wid))
        learning.api(self.repo, self.user, 'wrong-delete', dict(wrong_id=wid, confirmed=True))
        after_del = student_learning.wrong_book_page_data(self.repo, self.user, {}, '')
        self.assertEqual(initial_total - 1, after_del['filtered_total'])
        self.assertEqual(1, after_del['deleted_total'])
        with self.assertRaises(StateConflict):
            learning.submit(self.repo, self.user['id'], dict(wrong_id=wid, unified='1', answer='A', request_key='del-block'))
        with self.assertRaises(PermissionDenied):
            student_learning.page(self.repo, self.user, {'practice': [wid]})
        trash = student_learning.wrong_book_page_data(self.repo, self.user, {'view': ['deleted']}, '')
        self.assertEqual(1, trash['total'])
        self.assertIn('恢复到错题本', trash['html'])
        # Restore deleted item and then mark mastered -> unmaster roundtrip.
        learning.api(self.repo, self.user, 'wrong-restore', dict(wrong_id=wid))
        after_restored = student_learning.wrong_book_page_data(self.repo, self.user, {}, '')
        self.assertEqual(initial_total, after_restored['filtered_total'])
        self.assertEqual(0, after_restored['deleted_total'])
        learning.api(self.repo, self.user, 'wrong-mastered', dict(wrong_id=wid, confirmed=True))
        after_master = student_learning.wrong_book_page_data(self.repo, self.user, {}, '')
        self.assertEqual(initial_total, after_master['filtered_total'])
        self.assertEqual(after_restored['filtered_unmastered'] - 1, after_master['filtered_unmastered'])
        self.assertEqual(after_restored['filtered_mastered'] + 1, after_master['filtered_mastered'])
        master_tab = student_learning.wrong_book_page_data(self.repo, self.user, {'view': ['mastered']}, '')
        self.assertEqual(master_tab['filtered_mastered'], master_tab['total'])
        self.assertIn('恢复为待掌握', master_tab['html'])
        learning.api(self.repo, self.user, 'wrong-unmaster', dict(wrong_id=wid))
        self.assertEqual(
            after_restored['filtered_unmastered'],
            student_learning.wrong_book_page_data(self.repo, self.user, {}, '')['filtered_unmastered'],
        )
        # Filter persistence: saving type='fill' persists to DB and restores cleanly on next bare ?module=wrong load.
        filtered = student_learning.wrong_book_page_data(self.repo, self.user, {'type': ['fill'], 'save': ['1']}, '')
        saved_row = self.c.execute('select wrong_filters_json from student_learning_preferences where student_id=?', (self.user['id'],)).fetchone()
        self.assertEqual('fill', json.loads(saved_row[0])['type'])
        self.assertEqual(filtered['filtered_total'], filtered['filtered_unmastered'] + filtered['filtered_mastered'])
        restored_page = student_learning.page(self.repo, self.user, {'module': ['wrong']})
        self.assertIn('<option value="fill" selected>', restored_page)
        student_learning.wrong_book_page_data(self.repo, self.user, {'filters': ['1'], 'reset': ['1']}, '')
        cleared_row = self.c.execute('select wrong_filters_json from student_learning_preferences where student_id=?', (self.user['id'],)).fetchone()
        self.assertEqual({}, json.loads(cleared_row[0]))

    def test_subjective_paper_checked_self_report_without_online_solution(self):
        g = self.grouped_fixture()
        members = student_learning.review_members(g)
        self.c.execute('delete from learning_views where student_id=?', (self.user['id'],))
        self.c.commit()
        before = [tuple(r) for r in self.c.execute('select id,initial_answer,outcome from student_responses')]
        # Student marks "我已对照纸质答案/讲评" (paper_checked=1) without calling group-solution.
        res = student_learning.api(
            self.repo,
            self.user,
            'group-submit',
            dict(
                wrong_id=g['id'],
                member_ids=json.dumps([w['id'] for w in members]),
                result_0='correct',
                result_1='wrong',
                paper_checked='1',
                request_key='paper-check-group',
            ),
        )
        self.assertEqual(['correct', 'wrong'], [p['outcome'] for p in res['parts']])
        self.assertTrue(res['progress_message'])
        self.assertEqual(before, [tuple(r) for r in self.c.execute('select id,initial_answer,outcome from student_responses')])
        # Single non-grouped subjective wrong also supports paper_checked self-report.
        single = next(w for w in student_learning.wrongs(self.repo, self.user)
                      if w['assessment_id'] != g['anchor']['assessment_id'])
        self.c.execute('update question_version_snapshots set grading_rule_json=? where id=?', (json.dumps({'type': 'solution'}), single['snapshot']['id']))
        self.c.execute('delete from learning_views where student_id=? and question_id=?', (self.user['id'], single['question_id']))
        self.c.commit()
        attempt = learning.submit(
            self.repo,
            self.user['id'],
            dict(wrong_id=single['id'], unified='1', self_outcome='correct', paper_checked='1', request_key='paper-check-single'),
        )
        self.assertEqual('correct', attempt['outcome'])
        self.assertEqual(1, attempt['self_reported'])
        self.assertIn('巩固进度 1 / 5', attempt['progress_message'])

    def test_choice_submit_returns_feedback_and_auto_expands_solution_only_when_wrong(self):
        exam = next(w for w in student_learning.wrongs(self.repo, self.user) if w['kind'] in student_learning.CHOICE)
        self.repo.confirm_question_tags(
            'user-teacher-li',
            exam['question_id'],
            knowledge_node_ids=['kn-pep2019-r1-c04-s03'],
            ability_tag_ids=[],
            literacy_tag_ids=[],
        )
        rule = json.loads(exam['snapshot']['grading_rule_json'])
        correct_ans = ''.join(sorted(set(str(rule['answer']))))
        wrong_ans = next(k for k in ('A', 'B', 'C', 'D') if k not in correct_ans)
        self.c.execute('delete from learning_views where student_id=? and question_id=?', (self.user['id'], exam['question_id']))
        self.c.commit()

        # Submitting wrong choice returns immediate feedback, auto-expanded solution, and knowledge tags.
        wrong_res = learning.submit(
            self.repo,
            self.user['id'],
            dict(wrong_id=exam['id'], unified='1', answer=wrong_ans, request_key='choice-fb-wrong'),
        )
        self.assertEqual('wrong', wrong_res['outcome'])
        self.assertEqual('verify', wrong_res['purpose'])
        self.assertTrue(wrong_res['auto_show_solution'])
        self.assertIn('solution', wrong_res)
        self.assertEqual([wrong_ans], wrong_res['choice_feedback']['wrong_selected'])
        self.assertEqual(list(correct_ans), wrong_res['choice_feedback']['correct'])
        self.assertTrue(wrong_res['knowledge_tags'])
        # Idempotent replay matches identically.
        replay = learning.submit(
            self.repo,
            self.user['id'],
            dict(wrong_id=exam['id'], unified='1', answer=wrong_ans, request_key='choice-fb-wrong'),
        )
        self.assertEqual(wrong_res['choice_feedback'], replay['choice_feedback'])
        self.assertEqual(wrong_res['auto_show_solution'], replay['auto_show_solution'])
        self.assertEqual(wrong_res['solution'], replay['solution'])
        # Because solution was auto-shown on wrong submit, an immediate same-day retry records purpose='learn'.
        same_day_retry = learning.submit(
            self.repo,
            self.user['id'],
            dict(wrong_id=exam['id'], unified='1', answer=correct_ans, request_key='choice-fb-retry-today'),
        )
        self.assertEqual('correct', same_day_retry['outcome'])
        self.assertEqual('learn', same_day_retry['purpose'])
        self.assertFalse(same_day_retry['auto_show_solution'])
        self.assertNotIn('solution', same_day_retry)
        self.assertEqual([], same_day_retry['choice_feedback']['wrong_selected'])

        # Correct choice on fresh trial does NOT auto-expand solution and does not touch learning_views.
        trial_ok = self.trial()
        ok_res = student_learning.api(self.repo, self.user, 'bank-submit', dict(trial_id=trial_ok['id'], answer='B'))
        self.assertEqual('correct', ok_res['outcome'])
        self.assertFalse(ok_res['auto_show_solution'])
        self.assertNotIn('solution', ok_res)
        self.assertEqual(['B'], ok_res['choice_feedback']['correct'])

        # Wrong choice on trial returns auto_show_solution without setting student_bank_trials.viewed_at.
        q_bad = self.repo.create_question('user-teacher-li', '试做答错新题', {'A': '甲', 'B': '乙'}, {'answer': 'B'}, '解析', 'single_choice', '测试', '高三', '', 'medium')['id']
        start_bad = student_learning.api(self.repo, self.user, 'bank-start', dict(question_id=q_bad, request_key='start-bad-choice'))
        trial_bad = student_learning.owned_trial(self.c, self.user, start_bad['url'].split('=')[1])
        bad_res = student_learning.api(self.repo, self.user, 'bank-submit', dict(trial_id=trial_bad['id'], answer='A'))
        self.assertEqual('wrong', bad_res['outcome'])
        self.assertTrue(bad_res['auto_show_solution'])
        self.assertIn('solution_html', bad_res['solution'])
        self.assertEqual(['A'], bad_res['choice_feedback']['wrong_selected'])
        self.assertEqual(['B'], bad_res['choice_feedback']['correct'])
        row = self.c.execute('select viewed_at from student_bank_trials where id=?', (trial_bad['id'],)).fetchone()
        self.assertIsNone(row['viewed_at'])

        # Multiple-choice partial selection distinguishes missed options from wrong selections.
        mc_fb = learning.choice_feedback_for_rule('multiple_choice', {'answer': 'AC'}, 'A', 'wrong')
        self.assertEqual(['A'], mc_fb['selected'])
        self.assertEqual(['A', 'C'], mc_fb['correct'])
        self.assertEqual([], mc_fb['wrong_selected'])
        self.assertEqual(['C'], mc_fb['missed'])
