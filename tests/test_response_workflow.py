import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from highschoolphysics import learning, learning_views, response_workflow as workflow
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.errors import InvalidRequest, PermissionDenied, StateConflict
from highschoolphysics.outcomes import decide
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer, seed_other_class


class ResponseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.c=connect(':memory:');initialize_database(self.c);seed_demo_data(self.c)
        self.repo=PhysicsRepository(self.c)
        self.repo.resolve_review_item('user-teacher-li','resp-1001-q2','C','核对')
        self.repo.grade_assessment('user-teacher-li','assess-week-1',publish=True)
        learning.migrate(self.c)
        self.admin=dict(self.c.execute("select * from users where role='admin'").fetchone())
        self.teacher=dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        self.student=dict(self.c.execute("select * from users where id='stu-1001'").fetchone())
        self.paper=self.repo.assemble_paper(self.admin['id'],'test','fixture',[{'question_id':'q-newton-1','points':0}])['paper']['id']
        self.a=self.repo.create_assessment_from_paper(self.admin['id'],self.paper,'class-physics-1','test','','高二','')['id']
        self.c.execute("update assessment_participants set status='not_included' where assessment_id=? and student_id<>'stu-1001'",(self.a,));self.c.commit()

    def tearDown(self): self.c.close()

    def payload(self,answer='B',result='',**kw):
        return dict(assessment_id=self.a,csv='学生,题号,作答,结果\nstu_1001,1,%s,%s\n'%(answer,result),request_key='import-1',**kw)

    def save(self,p):
        preview=learning.api(self.repo,self.admin,'answers',p)
        result=learning.api(self.repo,self.admin,'answers',dict(p,confirm=True,preview_token=preview['preview_token']))
        return preview,result

    def response(self,aid=None):
        return dict(self.c.execute("select * from student_responses where assessment_id=? and student_id='stu-1001' and question_id='q-newton-1'",(aid or self.a,)).fetchone())

    def correction(self,r,answer,outcome,key='correction-1'):
        p=dict(response_id=r['id'],answer=answer,outcome=outcome,reason='核对原图确认转录错误',reason_code='extraction_error',request_key=key,expected_decision_id=r['effective_decision_id'])
        preview=learning.api(self.repo,self.admin,'response-correct',p)
        self.assertTrue(preview['preview'])
        learning.api(self.repo,self.admin,'response-correct',dict(p,confirm=True,preview_token=preview['preview_token']))
        return p,preview

    def unmatched_fixture(self, record):
        self.c.execute("""insert into unmatched_answer_cards
            (id,school_id,assessment_id,created_by,request_key,payload_hash,class_name,
             source_file,front_page,back_page,detected_name,records_json,front_image,back_image,created_at)
            values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ('card-format',self.admin['school_id'],self.a,self.admin['id'],'card-format','hash',
             self.c.execute("select name from class_groups where id='class-physics-1'").fetchone()[0],'test.pdf',1,2,'待指定',json.dumps([record]),b'front',b'back',workflow.timestamp()))
        self.c.commit()

    def test_assign_choice_ignores_legacy_scores_and_grades_from_key(self):
        self.unmatched_fixture(dict(number=1,answer='B',score=0,max_score=4))
        learning.api(self.repo,self.admin,'unmatched-cards',dict(operation='assign',card_id='card-format',student_id='stu-1001'))
        self.assertEqual(self.response()['initial_answer'],'B')
        self.assertEqual(self.response()['outcome'],'correct')
        evidence=self.c.execute('select imported_score from response_evidence where response_id=?',(self.response()['id'],)).fetchone()
        self.assertIsNone(evidence[0])
        self.assertEqual(json.loads(self.c.execute("select records_json from unmatched_answer_cards where id='card-format'").fetchone()[0])[0]['score'],0)

    def test_assign_blank_choice_with_score_keeps_blank_result(self):
        self.unmatched_fixture(dict(number=1,answer='',score=0,max_score=4,answer_blank=True))
        learning.api(self.repo,self.admin,'unmatched-cards',dict(operation='assign',card_id='card-format',student_id='stu-1001'))
        self.assertEqual(self.response()['outcome'],'blank')

    def test_assign_preserves_blank_score_only_and_pending_states(self):
        import base64
        import io
        from PIL import Image
        image=io.BytesIO();Image.new('RGB',(2,2),'white').save(image,format='PNG')
        encoded=base64.b64encode(image.getvalue()).decode()
        self.c.execute("update questions set bank_type='solution' where id='q-newton-1'")
        self.c.execute("update question_version_snapshots set grading_rule_json=? where assessment_id=?",
                       (json.dumps(dict(type='short_answer',bank_type='solution',answer='正确解答',points=5)),self.a))
        self.c.commit()
        cases=[(dict(answer='',score=0,max_score=5,answer_blank=True),'blank'),
               (dict(answer='',score=0,max_score=5),'wrong'),
               (dict(answer='字迹待核',supplied_outcome='pending'),'pending')]
        for index,(record,expected) in enumerate(cases):
            aid=self.repo.create_assessment_from_paper(self.admin['id'],self.paper,'class-physics-1','test','','高二','')['id']
            self.c.execute("update question_version_snapshots set grading_rule_json=? where assessment_id=?",
                           (json.dumps(dict(type='short_answer',bank_type='solution',answer='正确解答',points=5)),aid))
            self.c.commit()
            self.c.execute("update assessment_sessions set scope_json=? where id=?",
                           (json.dumps(dict(class_names=[self.c.execute("select name from class_groups where id=\'class-physics-1\'").fetchone()[0]])),aid))
            self.c.commit()
            record.update(number=1)
            learning.api(self.repo,self.admin,'unmatched-cards',dict(operation='save',assessment_id=aid,request_key='state-'+str(index),cards=[dict(card_key='card',class_name=self.c.execute("select name from class_groups where id='class-physics-1'").fetchone()[0],source_file='test.pdf',front_page=1,back_page=2,records=[record],front_image_base64=encoded,back_image_base64=encoded)]))
            card=self.c.execute('select id,records_json from unmatched_answer_cards where assessment_id=?',(aid,)).fetchone()
            for flag in ['answer_blank','supplied_outcome']:
                if flag in record:self.assertEqual(json.loads(card['records_json'])[0][flag],record[flag])
            learning.api(self.repo,self.admin,'unmatched-cards',dict(operation='assign',card_id=card['id'],student_id='stu-1001'))
            self.assertEqual(self.response(aid)['outcome'],expected)

    def test_delete_unmatched_card_requires_confirmation_and_preserves_responses(self):
        self.save(self.payload())
        before = dict(self.response())
        self.c.execute("""insert into unmatched_answer_cards
            (id,school_id,assessment_id,created_by,request_key,payload_hash,class_name,
             source_file,front_page,back_page,detected_name,records_json,front_image,back_image,created_at)
            values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ('unmatched-test',self.admin['school_id'],self.a,self.admin['id'],'card-test','hash',
             '高二物理1班','test.pdf',1,2,'李雨曦','[]',b'front',b'back',workflow.timestamp()))
        self.c.commit()
        p = dict(operation='delete',card_id='unmatched-test',confirm=True)
        self.assertIn('data-delete-unmatched-card="李雨曦"',learning_views._unmatched_answer_cards(self.c,self.a))
        with self.assertRaises(InvalidRequest):
            learning.api(self.repo,self.admin,'unmatched-cards',dict(p,confirm=False))
        with self.assertRaises(PermissionDenied):
            learning.api(self.repo,self.student,'unmatched-cards',p)
        with self.assertRaises(InvalidRequest):
            learning.api(self.repo,dict(self.admin,school_id='other-school'),'unmatched-cards',p)
        self.c.execute("update unmatched_answer_cards set status='assigned',assigned_student_id='stu-1001' where id='unmatched-test'")
        self.c.commit()
        self.assertNotIn('data-delete-unmatched-card',learning_views._unmatched_answer_cards(self.c,self.a))
        with self.assertRaises(StateConflict):learning.api(self.repo,self.admin,'unmatched-cards',p)
        self.c.execute("update unmatched_answer_cards set status='awaiting_student',assigned_student_id=null where id='unmatched-test'")
        self.c.commit()
        result=learning.api(self.repo,self.admin,'unmatched-cards',p)
        self.assertTrue(result['deleted'])
        self.assertEqual(self.c.execute("select count(*) from unmatched_answer_cards where id='unmatched-test'").fetchone()[0],0)
        self.assertEqual(dict(self.response()),before)
        event=self.c.execute("select detail_json from audit_events where action='unmatched_answer_card_deleted'").fetchone()
        self.assertEqual(json.loads(event[0])['detected_name'],'李雨曦')
        with self.assertRaises(InvalidRequest):workflow.unmatched_card_image(self.repo,self.admin,'unmatched-test','front')

    def test_bulk_absence_optional_reason_and_atomic_validation(self):
        self.c.execute("update assessment_participants set status='present' where assessment_id=? and student_id='stu-1002'",(self.a,));self.c.commit()
        self.save(self.payload())
        html=learning_views.exams(self.repo,self.admin,self.a)
        self.assertIn('data-action="missing-students-batch"',html)
        self.assertIn('缺缴备注（选填）',html)
        with self.assertRaises(PermissionDenied):
            learning.api(self.repo,self.student,'missing-students-batch',dict(assessment_id=self.a,student_ids=['stu-1002']))
        with self.assertRaises(StateConflict):
            learning.api(self.repo,self.admin,'missing-students-batch',dict(assessment_id=self.a,student_ids=['stu-1002','stu-1001']))
        self.assertEqual(self.c.execute("select status from assessment_participants where assessment_id=? and student_id='stu-1002'",(self.a,)).fetchone()[0],'present')
        result=learning.api(self.repo,self.admin,'missing-students-batch',dict(assessment_id=self.a,student_ids=['stu-1002']))
        self.assertEqual(result['count'],1)
        self.assertEqual(self.c.execute("select status from assessment_participants where assessment_id=? and student_id='stu-1002'",(self.a,)).fetchone()[0],'absent')

    def test_non_submission_confirmation_audit_restore_and_publish(self):
        self.c.execute("update assessment_participants set status='present' where assessment_id=? and student_id='stu-1002'",(self.a,));self.c.commit()
        self.save(self.payload())
        html=learning_views.exams(self.repo,self.admin,self.a)
        self.assertIn('name="status" value="not_submitted"',html)
        self.assertIn('确认所选学生缺缴',html)
        payload=dict(assessment_id=self.a,student_ids=['stu-1002'],status='not_submitted',reason='未交答卷')
        with self.assertRaises(PermissionDenied):
            learning.api(self.repo,self.student,'missing-students-batch',payload)
        with self.assertRaises(StateConflict):
            learning.api(self.repo,self.admin,'missing-students-batch',{**payload,'student_ids':['stu-1002','stu-1001']})
        self.assertEqual(self.c.execute("select status from assessment_participants where assessment_id=? and student_id='stu-1002'",(self.a,)).fetchone()[0],'present')
        result=learning.api(self.repo,self.admin,'missing-students-batch',payload)
        self.assertEqual(result['count'],1)
        self.assertEqual(self.c.execute("select status from assessment_participants where assessment_id=? and student_id='stu-1002'",(self.a,)).fetchone()[0],'not_submitted')
        self.assertEqual(self.c.execute("select count(*) from student_responses where assessment_id=? and student_id='stu-1002'",(self.a,)).fetchone()[0],0)
        event=self.c.execute("select * from audit_events where action='missing_submission_confirmed' and resource_id=?",(self.a,)).fetchone()
        self.assertEqual(event['actor_id'],self.admin['id'])
        self.assertTrue(event['created_at'])
        self.assertEqual(json.loads(event['detail_json'])['reason'],'未交答卷')
        html=learning_views.exams(self.repo,self.admin,self.a)
        self.assertIn('已确认缺缴（1人',html)
        self.assertIn('未交答卷',html)
        self.assertIn('撤销缺缴',html)
        learning.api(self.repo,self.admin,'missing-student',dict(assessment_id=self.a,student_id='stu-1002',status='present'))
        with self.assertRaises(StateConflict):
            learning.api(self.repo,self.admin,'publish',dict(assessment_id=self.a))
        learning.api(self.repo,self.admin,'missing-students-batch',payload)
        learning.api(self.repo,self.admin,'publish',dict(assessment_id=self.a))
        html=learning_views.exams(self.repo,self.admin,self.a)
        self.assertIn('已确认缺缴（1人',html)
        self.assertNotIn('撤销缺缴',html)
        self.assertEqual(self.c.execute("select count(*) from wrong_questions where assessment_id=? and student_id='stu-1002'",(self.a,)).fetchone()[0],0)
        with self.assertRaises(StateConflict):
            learning.api(self.repo,self.admin,'missing-student',dict(assessment_id=self.a,student_id='stu-1002',status='present'))

    def test_add_assessment_participant_is_scoped_and_audited(self):
        student_id=self.repo.import_student(self.admin['id'],'transfer14','转入学生','2024111422','class-physics-1','sso-managed')
        payload=dict(assessment_id=self.a,student_id=student_id)
        result=learning.api(self.repo,self.admin,'participant-add',payload)
        self.assertTrue(result['added'])
        self.assertEqual(self.c.execute('select status from assessment_participants where assessment_id=? and student_id=?',(self.a,student_id)).fetchone()[0],'present')
        event=self.c.execute("select * from audit_events where action='assessment_participant_added' and resource_id=?",(self.a,)).fetchone()
        self.assertEqual(event['actor_id'],self.admin['id'])
        self.assertEqual(json.loads(event['detail_json'])['student_id'],student_id)
        self.assertFalse(learning.api(self.repo,self.admin,'participant-add',payload)['added'])
        self.assertEqual(self.c.execute("select count(*) from audit_events where action='assessment_participant_added' and resource_id=?",(self.a,)).fetchone()[0],1)
        seed_other_class(self.c)
        outside_id=self.repo.import_student(self.admin['id'],'outside14','范围外学生','outside','class-physics-2','sso-managed')
        with self.assertRaises(InvalidRequest):
            learning.api(self.repo,self.admin,'participant-add',dict(assessment_id=self.a,student_id=outside_id))
        with self.assertRaises(PermissionDenied):
            learning.api(self.repo,self.student,'participant-add',payload)

    def test_non_submission_does_not_bypass_pending_review(self):
        self.c.execute("update assessment_participants set status='present' where assessment_id=? and student_id='stu-1002'",(self.a,));self.c.commit()
        self.save(self.payload('E'))
        learning.api(self.repo,self.admin,'missing-students-batch',dict(assessment_id=self.a,student_ids=['stu-1002'],status='not_submitted'))
        with self.assertRaisesRegex(StateConflict,'0条作答、1条待复核'):
            learning.api(self.repo,self.admin,'publish',dict(assessment_id=self.a))

    def test_bulk_review_optional_reason_atomic_stale_and_retry(self):
        self.c.execute("update assessment_participants set status='present' where assessment_id=? and student_id='stu-1002'",(self.a,));self.c.commit()
        self.save(dict(assessment_id=self.a,request_key='pending-bulk',records=[dict(student_id=i,number=1,answer='E') for i in ['stu-1001','stu-1002']]))
        rows=self.c.execute('select * from student_responses where assessment_id=? order by student_id',(self.a,)).fetchall()
        records=[dict(response_id=r['id'],expected_decision_id=r['effective_decision_id'],answer='B',outcome='correct') for r in rows]
        payload=dict(assessment_id=self.a,request_key='review-bulk',records=records)
        invalid=dict(payload,records=[records[0],dict(records[1],expected_decision_id='stale')])
        with self.assertRaises(StateConflict):learning.api(self.repo,self.admin,'response-review-batch',invalid)
        self.assertEqual(self.c.execute("select count(*) from student_responses where assessment_id=? and outcome='pending'",(self.a,)).fetchone()[0],2)
        html=learning_views.exams(self.repo,self.admin,self.a)
        self.assertIn('data-action="response-review-batch"',html)
        self.assertEqual(html.count('<option value="wrong" selected>错误</option>'), 4)
        for row in rows:
            self.assertIn('<option value="wrong" selected>错误</option>',learning_views.response_controls(row,False))
            self.assertNotIn(' selected',learning_views.response_controls(dict(row,outcome='wrong'),True))
        self.assertEqual(self.c.execute("select count(*) from student_responses where assessment_id=? and outcome='pending'",(self.a,)).fetchone()[0],2)
        self.assertIn('data-bulk-all',html)
        self.assertIn('核对依据（选填）',html)
        self.assertIn('<details class="exam-card-details"><summary>查看答题卡</summary>',html)
        self.assertNotIn('<details class="exam-card-details" open',html)
        result=learning.api(self.repo,self.admin,'response-review-batch',payload);self.assertEqual(result['count'],2)
        decision_count=self.c.execute('select count(*) from response_decisions').fetchone()[0]
        learning.api(self.repo,self.admin,'response-review-batch',payload)
        self.assertEqual(self.c.execute('select count(*) from response_decisions').fetchone()[0],decision_count)
        self.assertEqual(self.c.execute("select count(*) from student_responses where assessment_id=? and outcome='correct'",(self.a,)).fetchone()[0],2)

    def test_pending_subjective_answer_can_be_confirmed_as_wrong_or_blank(self):
        self.c.execute("update assessment_participants set status='present' where assessment_id=? and student_id='stu-1002'", (self.a,))
        rule = dict(type='short_answer', bank_type='solution', answer='正确解答')
        self.c.execute('update question_version_snapshots set grading_rule_json=? where assessment_id=?',
                       (json.dumps(rule), self.a))
        self.c.commit()
        payload = dict(assessment_id=self.a, request_key='unreadable-import', source_type='external',
                       source_name='答题卡', source_reason='手写答案待核对',
                       records=[dict(student_id=student, number=1, answer='', supplied_outcome='pending')
                                for student in ('stu-1001', 'stu-1002')])
        preview, _ = self.save(payload)
        self.assertEqual([(r['raw_answer'], r['outcome'], r['score']) for r in preview['records']],
                         [(workflow.UNREADABLE_ANSWER, 'pending', None)] * 2)
        rows = self.c.execute('select * from student_responses where assessment_id=? order by student_id', (self.a,)).fetchall()
        batch = dict(assessment_id=self.a, request_key='unreadable-review',
                     records=[dict(response_id=r['id'], expected_decision_id=r['effective_decision_id'],
                                   answer=r['final_answer'], outcome=outcome)
                              for r, outcome in zip(rows, ('wrong', 'blank'))])
        self.assertEqual(learning.api(self.repo, self.admin, 'response-review-batch', batch)['count'], 2)
        saved = self.c.execute('select final_answer,outcome from student_responses where assessment_id=? order by student_id', (self.a,))
        self.assertEqual([tuple(r) for r in saved], [(workflow.UNREADABLE_ANSWER, 'wrong'), ('', 'blank')])

    def test_import_preview_required_and_immutable_evidence(self):
        p=self.payload()
        with self.assertRaises(StateConflict):learning.api(self.repo,self.admin,'answers',dict(p,confirm=True))
        preview,result=self.save(p)
        self.assertEqual(preview['records'][0]['outcome'],'correct')
        evidence=self.c.execute('select * from response_evidence where batch_id=?',(result['batch_id'],)).fetchone()
        self.assertIsNone(evidence['extraction_confidence'])
        self.assertEqual(evidence['source_row'],2)
        with self.assertRaises(sqlite3.IntegrityError):self.c.execute("update response_evidence set raw_answer='C' where id=?",(evidence['id'],))
        self.c.rollback()
        with self.assertRaises(sqlite3.IntegrityError):self.c.execute('delete from response_decisions where response_id=?',(self.response()['id'],))
        self.c.rollback()

    def test_preview_is_invalidated_when_decision_algorithm_changes(self):
        p=self.payload()
        preview=learning.api(self.repo,self.admin,'answers',p)
        with patch.object(workflow,'VERSION','next-version'):
            with self.assertRaises(StateConflict):
                learning.api(self.repo,self.admin,'answers',dict(p,confirm=True,preview_token=preview['preview_token']))
        self.assertEqual(self.c.execute('select count(*) from student_responses where assessment_id=?',(self.a,)).fetchone()[0],0)

    def test_external_agreement_and_conflict_review(self):
        p=self.payload('A','正确',source_type='external',source_name='教师核对表',source_reason='已逐项核对原卡')
        preview,_=self.save(p)
        self.assertEqual(preview['records'][0]['category'],'external_conflict')
        r=self.response()
        with self.assertRaises(StateConflict):learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        learning.api(self.repo,self.admin,'response-review',dict(response_id=r['id'],answer='A',outcome='wrong',reason='按原图确认 A，标准答案 B',request_key='review-1',expected_decision_id=r['effective_decision_id']))
        learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        self.assertEqual(self.response()['outcome'],'wrong')
        self.assertEqual(self.c.execute("select count(*) from response_review_items where response_id=? and status='open'",(r['id'],)).fetchone()[0],0)

    def test_source_is_required_and_no_result_only_import(self):
        for p in [self.payload('A','错误',source_type='external'),self.payload('','正确',source_type='external',source_name='表',source_reason='核对')]:
            with self.assertRaises(InvalidRequest):learning.api(self.repo,self.admin,'answers',p)
        with self.assertRaises(InvalidRequest):learning.api(self.repo,self.admin,'answers',dict(assessment_id=self.a,request_key='rows',records=[dict(student_id='stu-1001',number=1,supplied_outcome='wrong')]))

    def test_external_agreement_uses_same_effective_result(self):
        preview,_=self.save(self.payload('B','正确',source_type='external',source_name='教师确认表',source_reason='已复核'))
        self.assertEqual(preview['records'][0]['method'],'external_rule_agreement')
        self.assertEqual(self.response()['outcome'],'correct')

    def test_missing_cells_and_duplicates_are_atomic(self):
        for text in ['学生,题号,作答,结果\nstu_1001,1', '学生,题号,作答,结果\nstu_1001,1,B,\nstu_1001,1,A,', '学生,题号,作答,结果\n未知学生,1,B,']:
            with self.assertRaises(InvalidRequest):learning.api(self.repo,self.admin,'answers',dict(self.payload(),csv=text))
        self.assertEqual(self.c.execute('select count(*) from student_responses where assessment_id=?',(self.a,)).fetchone()[0],0)

    def test_stale_preview_and_key_content_conflict(self):
        p=self.payload();preview=learning.api(self.repo,self.admin,'answers',p)
        self.c.execute("update assessment_participants set status='absent' where assessment_id=? and student_id='stu-1001'",(self.a,));self.c.commit()
        with self.assertRaises((InvalidRequest,StateConflict)):learning.api(self.repo,self.admin,'answers',dict(p,confirm=True,preview_token=preview['preview_token']))
        with self.assertRaises(StateConflict):learning.api(self.repo,self.admin,'answers',dict(p,csv=p['csv'].replace(',B,',',A,')))

    def test_preview_is_bound_to_responses_changed_by_another_import(self):
        p=self.payload();preview=learning.api(self.repo,self.admin,'answers',p)
        self.save(dict(self.payload('A'),request_key='another-import'))
        with self.assertRaises(StateConflict):learning.api(self.repo,self.admin,'answers',dict(p,confirm=True,preview_token=preview['preview_token']))

    def test_blank_not_missing_and_absent_not_wrong(self):
        self.save(self.payload(''))
        learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        self.assertEqual(self.response()['outcome'],'blank')
        self.assertEqual(self.c.execute('select count(*) from wrong_questions where assessment_id=?',(self.a,)).fetchone()[0],1)

    def test_excluded_after_import_does_not_enter_learning_statistics(self):
        before=learning_views.metrics(self.repo,'stu-1001')
        self.c.execute("update assessment_participants set status='present' where assessment_id=? and student_id='stu-1002'",(self.a,));self.c.commit()
        p=dict(self.payload(),csv='学生,题号,作答,结果\nstu_1001,1,A,\nstu_1002,1,B,')
        self.save(p)
        learning.api(self.repo,self.admin,'participant',dict(assessment_id=self.a,student_id='stu-1001',status='absent'))
        learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        self.assertEqual(learning_views.metrics(self.repo,'stu-1001'),before)
        self.assertEqual(self.c.execute('select count(*) from wrong_questions where assessment_id=?',(self.a,)).fetchone()[0],0)
        publication=self.c.execute('select decisions_json from response_publications where assessment_id=?',(self.a,)).fetchone()[0]
        self.assertEqual(len(json.loads(publication)),1)

    def test_import_replay_after_publication_and_publish_protected(self):
        p=self.payload();preview,_=self.save(p)
        learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        self.assertTrue(learning.api(self.repo,self.admin,'answers',dict(p,confirm=True,preview_token=preview['preview_token']))['already_saved'])
        with self.assertRaises(StateConflict):learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        self.assertEqual(self.c.execute('select count(*) from response_publications where assessment_id=?',(self.a,)).fetchone()[0],1)

    def test_correct_misjudgment_preserves_first_and_redo_history(self):
        self.save(self.payload('A'));learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        r=self.response();w=dict(self.c.execute('select * from wrong_questions where response_id=?',(r['id'],)).fetchone())
        learning.submit(self.repo,self.student['id'],dict(wrong_id=w['id'],answer='B',request_key='redo-1',purpose='verify'))
        p,preview=self.correction(r,'B','correct')
        after=self.response()
        self.assertEqual(after['initial_answer'],'A');self.assertEqual(after['final_answer'],'B')
        self.assertEqual(self.c.execute('select is_active from wrong_questions where id=?',(w['id'],)).fetchone()[0],0)
        self.assertEqual(self.c.execute('select count(*) from redo_attempts where wrong_question_id=?',(w['id'],)).fetchone()[0],1)
        with self.assertRaises(StateConflict):learning.submit(self.repo,self.student['id'],dict(wrong_id=w['id'],answer='A',request_key='redo-2'))
        self.assertTrue(learning.api(self.repo,self.admin,'response-correct',dict(p,confirm=True,preview_token=preview['preview_token']))['message'].startswith('已处理'))
        self.assertEqual(self.c.execute('select count(*) from response_publications where assessment_id=?',(self.a,)).fetchone()[0],2)
        html=learning_views.exams(self.repo,self.student,self.a)
        self.assertIn('经更正的作答',html);self.assertIn('教师更正说明',html)
        self.assertNotIn(w['id'],learning_views.student(self.repo,self.student,{'module':['wrong']}))

    def test_new_error_scheduled_from_correction_not_historical_date(self):
        self.save(self.payload('B'));learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        r=self.response();self.c.execute("update student_responses set created_at='2020-01-01' where id=?",(r['id'],));self.c.commit()
        self.correction(r,'A','wrong')
        w=dict(self.c.execute('select * from wrong_questions where response_id=?',(r['id'],)).fetchone())
        p=learning.progress(self.c,w)
        self.assertEqual(p['due'],str(datetime.now(learning.TZ).date()+timedelta(days=1)))
        self.assertFalse(p['available'])

    def test_other_error_sources_keep_practice(self):
        r=self.response('assess-week-1')
        self.assertEqual(r['outcome'],'wrong')
        self.save(self.payload('A'));learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        self.correction(self.response(),'B','correct')
        html=learning_views.student(self.repo,self.student,{'module':['wrong']})
        original=self.c.execute('select id from wrong_questions where response_id=?',(r['id'],)).fetchone()[0]
        self.assertIn(original,html)

    def test_stale_correction_and_unconfirmed_write_rejected(self):
        self.save(self.payload('A'));learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})
        r=self.response();p,preview=self.correction(r,'B','correct')
        with self.assertRaises(StateConflict):learning.api(self.repo,self.admin,'response-correct',dict(p,request_key='different',confirm=True,preview_token=preview['preview_token']))
        with self.assertRaises(InvalidRequest):learning.api(self.repo,self.admin,'response-correct',dict(p,reason_code='identity_error'))

    def test_student_and_other_teacher_cannot_read_evidence(self):
        self.save(self.payload());r=self.response()
        with self.assertRaises(PermissionDenied):learning.api(self.repo,self.student,'response-history',{'response_id':r['id']})
        seed_other_class(self.c)
        other=dict(self.c.execute("select * from users where id='user-teacher-wang'").fetchone())
        with self.assertRaises(PermissionDenied):learning.api(self.repo,other,'response-history',{'response_id':r['id']})

    def test_evidence_asset_must_match_student_and_assessment(self):
        self.c.execute("insert into exam_assets(id,school_id,assessment_id,student_id,png) values('other','school-demo',?,'stu-1002',?)",(self.a,b'png'));self.c.commit()
        with self.assertRaises(PermissionDenied):learning.api(self.repo,self.admin,'answers',dict(assessment_id=self.a,request_key='asset-key',records=[dict(student_id='stu-1001',number=1,answer='B',source_asset_id='other')]))

    def test_migration_repeated_preserves_core_data(self):
        before=[tuple(r) for r in self.c.execute('select id,initial_answer,outcome from student_responses order by id')]
        count=self.c.execute('select count(*) from response_evidence').fetchone()[0]
        learning.migrate(self.c)
        self.assertEqual(before,[tuple(r) for r in self.c.execute('select id,initial_answer,outcome from student_responses order by id')])
        self.assertEqual(count,self.c.execute('select count(*) from response_evidence').fetchone()[0])
        self.assertEqual(self.c.execute('pragma integrity_check').fetchone()[0],'ok')
        self.assertFalse(self.c.execute('pragma foreign_key_check').fetchall())

    def test_concurrent_publication_creates_one_snapshot(self):
        import threading
        self.save(self.payload('A'))
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'concurrent.sqlite3'
            with sqlite3.connect(path) as target:self.c.backup(target)
            barrier=threading.Barrier(2);results=[]
            def run():
                conn=connect(path)
                try:
                    barrier.wait()
                    workflow.publish(PhysicsRepository(conn),self.admin,{'assessment_id':self.a})
                    results.append('published')
                except StateConflict: results.append('blocked')
                finally: conn.close()
            threads=[threading.Thread(target=run) for _ in range(2)]
            for thread in threads:thread.start()
            for thread in threads:thread.join(timeout=10)
            self.assertEqual(sorted(results),['blocked','published'])
            conn=connect(path)
            self.assertEqual(conn.execute('select count(*) from response_publications where assessment_id=?',(self.a,)).fetchone()[0],1)
            self.assertEqual(conn.execute('select count(*) from wrong_questions where assessment_id=?',(self.a,)).fetchone()[0],1)
            conn.close()

    def test_changed_rule_cannot_publish_old_decision(self):
        self.save(self.payload())
        self.c.execute("update question_version_snapshots set grading_rule_json=? where assessment_id=?",(json.dumps({'type':'single_choice','answer':'A'}),self.a));self.c.commit()
        with self.assertRaises(StateConflict):learning.api(self.repo,self.admin,'publish',{'assessment_id':self.a})

    def test_evidence_migration_failure_rolls_back_additions(self):
        conn=connect(':memory:');initialize_database(conn);seed_demo_data(conn)
        real=workflow._execute_sqlite_script
        def fail_after_ddl(c,script):
            real(c,script)
            raise sqlite3.OperationalError('injected migration failure')
        with patch.object(workflow,'_execute_sqlite_script',fail_after_ddl):
            with self.assertRaises(sqlite3.OperationalError):learning.migrate(conn)
        self.assertIsNone(conn.execute("select 1 from sqlite_master where name='response_evidence'").fetchone())
        self.assertNotIn('effective_decision_id',[r[1] for r in conn.execute('pragma table_info(student_responses)')])
        learning.migrate(conn)
        self.assertEqual(conn.execute("select version from app_schema_migrations where feature='response_evidence'").fetchone()[0],14)
        conn.close()

    def test_http_review_and_history_require_teacher(self):
        self.save(self.payload('A','正确',source_type='external',source_name='review sheet',source_reason='核对'))
        r=self.response()
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'test.sqlite3'
            with sqlite3.connect(path) as dest:self.c.backup(dest)
            with LivePhysicsServer(path,seed=False) as server:
                _,cookie,_=server.login('teacher_li','teacher123')
                status,_,body=server.request('GET','/exams?id='+self.a,headers={'Cookie':cookie})
                self.assertEqual(status,200);self.assertIn('确认待复核作答',body.decode())
                status,_,body=server.post_json('/api/learning/response-review',dict(response_id=r['id'],answer='A',outcome='wrong',reason='核对原图',request_key='http-review',expected_decision_id=r['effective_decision_id']),cookie)
                self.assertEqual(status,200)
                status,_,body=server.post_json('/api/learning/response-history',{'response_id':r['id']},cookie)
                self.assertEqual(status,200);self.assertGreater(len(json.loads(body)['result']['decisions']),1)
                _,cookie,_=server.login('stu_1001','student123')
                status,_,_=server.post_json('/api/learning/response-history',{'response_id':r['id']},cookie)
                self.assertEqual(status,403)


class OutcomeTests(unittest.TestCase):
    def test_choice_validation_and_uncertain_rules(self):
        self.assertEqual(decide({'type':'single_choice','answer':'B'},'BD')['outcome'],'pending')
        self.assertEqual(decide({'type':'single_choice','answer':'B'},'E',{'A':'a','B':'b'})['outcome'],'pending')
        self.assertEqual(decide({'type':'single_choice'},'A')['outcome'],'pending')
        self.assertEqual(decide({'type':'multiple_choice','answer':['B','D']},'D B')['outcome'],'correct')
        self.assertEqual(decide({'type':'multiple_choice','answer':['B','D']},'B')['outcome'],'wrong')
        self.assertEqual(decide({'type':'fill','answer':'2','match':'numeric_tolerance','tolerance':'NaN'},'2')['outcome'],'pending')
        self.assertEqual(decide({'type':'fill','answer':'2','match':'numeric_tolerance','tolerance':'0.1'},'2.05')['outcome'],'correct')
        self.assertEqual(decide({'type':'fill','answer':'10 m/s'},'10 m')['outcome'],'pending')
        self.assertEqual(decide({'type':'fill','answer':'10 m/s'},'-10 m/s')['outcome'],'pending')


if __name__=='__main__': unittest.main()
