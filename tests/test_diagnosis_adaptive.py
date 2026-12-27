import copy
import json
import unittest
from datetime import datetime,timedelta,timezone
from unittest.mock import patch
from highschoolphysics import diagnosis,diagnosis_adaptive as adaptive,student_learning
from highschoolphysics.errors import InvalidRequest,StateConflict,PermissionDenied


def sample():
    def probe(prompt,options):return dict(prompt=prompt,options=options,correct=0,explanation='合外力决定加速度，匀速直线运动加速度为零。')
    foundation=probe('牛顿第二定律里的力是什么？',['所有外力的合力','只取最大一个力'])
    practice=probe('2kg物体受合力4N，加速度多少？',['2m/s²','8m/s²'])
    verify=probe('3kg物体受合力6N，加速度多少？',['2m/s²','18m/s²'])
    actions=[]
    for i,(kind,name,prompt,options) in enumerate([
        ('condition','条件转译','匀速直线运动时加速度如何？',['为零','沿速度方向']),
        ('model','研究对象与模型','确定物体加速度，应该分析哪个力？',['合外力','只看重力']),
        ('formula','公式与列式','质量m、合力F，怎样求加速度？',['F/m','Fm'])]):
        actions.append(dict(probe(prompt,options),kind=kind,name=name,cue='先区分每个外力与它们的合力。',prerequisites=list(range(i)),foundation=foundation,practice=practice,verify=verify))
    return dict(version='adaptive-v1',title='牛顿第二定律',actions=actions,foundation=foundation,practice=practice,verify=verify)


class AdaptiveTests(unittest.TestCase):
    def test_next_action_follows_current_mode(self):
        state = self.start(mode='quick')
        self.assertIn('精细诊断', state['summary']['next_action'])
        state = self.event(state, 'select-mode', mode='deep', self_report='unsure')
        state = self.event(state, 'finish')
        self.assertEqual('insufficient', state['summary']['category'])
        self.assertNotIn('精细诊断', state['summary']['next_action'])
        self.assertIn('重做', state['summary']['next_action'])

    def test_completed_deep_check_does_not_offer_deep_again(self):
        state = self.start()
        for _ in range(3):
            state = self.event(state, 'probe', answer=0)
        self.assertEqual('completed', state['status'])
        self.assertNotIn('精细诊断', state['summary']['next_action'])

    def setUp(self):
        from tests.test_diagnosis import DiagnosisTests
        DiagnosisTests.setUp(self)
        self.content=sample();self.card_id=self.c.execute('select id from diagnostic_cards').fetchone()[0]
        self.c.execute('insert into adaptive_diagnostic_cards values(?,?,?,?)',(self.card_id,'adaptive-v1',diagnosis.dumps(self.content),diagnosis.now()));self.c.commit()
    def tearDown(self):self.c.close()
    def api(self,action,**p):return diagnosis.api(self.repo,self.user,'diagnosis-'+action,{**self.p,'protocol_version':3,**p})
    def start(self,mode='deep',report='unsure'):return self.api('start',mode=mode,self_report=report)['state']
    def event(self,s,event,**p):
        key=p.pop('request_key',event+str(s['cursor']))
        return self.api('event',session_id=s['session_id'],event=event,cursor=s['cursor'],request_key=key,**p)['state']
    def block_model(self):
        s=self.start();s=self.event(s,'probe',answer=0);s=self.event(s,'probe',answer=1)
        return self.event(s,'locate',reason='not_recalled')

    def test_format_18_keeps_original_start_transaction(self):
        with patch.object(adaptive, '_start_lock') as lock:
            self.start()
            lock.acquire.assert_not_called()

    def test_b8_parallel_start_keeps_one_frozen_session(self):
        import sqlite3
        import tempfile
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import closing
        from pathlib import Path
        from tests.test_learning_graph_storage import change_format
        from highschoolphysics.db import connect
        from highschoolphysics.repository import PhysicsRepository

        change_format(self.c, 20)
        gate = threading.Barrier(6, timeout=5)
        insert = adaptive._insert_session

        def simultaneous(c, values):
            gate.wait()
            insert(c, values)

        def start(_):
            with closing(connect(path)) as c:
                result = diagnosis.api(PhysicsRepository(c), self.user, 'diagnosis-start',
                                       dict(self.p, protocol_version=3, mode='deep'))
                return result['state']['session_id']

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'sessions.db'
            with closing(sqlite3.connect(path)) as seed:
                self.c.backup(seed)
            with patch.object(adaptive, '_insert_session', simultaneous), ThreadPoolExecutor(6) as pool:
                ids = list(pool.map(start, range(6)))
            self.assertEqual(len(set(ids)), 1)
            with closing(connect(path)) as c:
                rows = c.execute('select id, protocol_version from diagnostic_sessions').fetchall()
                self.assertEqual([tuple(r) for r in rows], [(ids[0], 3)])
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])

    def test_b8_start_failure_rolls_back_and_releases_gate(self):
        import sqlite3
        from tests.test_learning_graph_storage import change_format

        change_format(self.c, 20)
        self.c.execute("create trigger fail_start after insert on diagnostic_sessions "
                       "begin select raise(abort,'test failure'); end")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'test failure'):
            self.start()
        self.assertFalse(self.c.in_transaction)
        self.assertFalse(adaptive._start_lock.locked())
        self.assertEqual(self.c.execute('select count(*) from diagnostic_sessions').fetchone()[0], 0)
        self.c.execute('drop trigger fail_start')
        with patch.object(adaptive, '_start_lock') as lock:
            lock.acquire.return_value = False
            self.start()
            lock.acquire.assert_called_once_with(timeout=1.0)
            lock.release.assert_not_called()

    def test_existing_protocol_uses_frozen_card_without_reading_graph(self):
        from highschoolphysics import learning_graph_storage as storage

        with patch.object(storage, 'diagnostic_view', wraps=storage.diagnostic_view) as read:
            session = self.start()
            read.assert_called_once()
        with patch.object(storage, 'diagnostic_view', side_effect=AssertionError('unexpected graph access')):
            self.assertEqual(session['session_id'], self.api('state')['state']['session_id'])
            self.assertEqual(1, self.event(session, 'probe', answer=0)['cursor'])
            self.assertEqual(1, self.event(session, 'probe', answer=0)['cursor'])
        self.assertEqual(1, self.c.execute('select count(*) from diagnostic_events').fetchone()[0])

    def test_student_report_records_frozen_diagnostic_prompt_without_recording_an_answer(self):
        from html import unescape
        import re
        from highschoolphysics import learning, question_reports

        def visible():
            payload = {**self.p, 'protocol_version': 3}
            return learning.api(self.repo, self.user, 'diagnosis-state', payload)['state']

        self.start()
        first = visible()
        before = {
            table: [tuple(row) for row in self.c.execute('select * from ' + table)]
            for table in ('diagnostic_events', 'diagnostic_sessions', 'student_responses', 'redo_attempts')
        }
        def report(item, repeat=False):
            ticket = unescape(re.search(r'data-question-report="([^"]+)"', item['report_button'])[1])
            payload = {'ticket':ticket, 'category':'formula'}
            self.assertEqual({'ok': True}, question_reports.submit(self.c, self.user, payload))
            if repeat:
                self.assertEqual({'ok': True}, question_reports.submit(self.c, self.user, payload))
                with self.assertRaises(PermissionDenied):
                    question_reports.submit(self.c, self.other, payload)
            return json.loads(ticket.partition('.')[2])[-1]

        display = report(first['step'], repeat=True)
        self.assertEqual({'prompt', 'options', 'trial_id'}, set(display))
        self.assertEqual(first, visible())
        for table, rows in before.items():
            self.assertEqual(rows, [tuple(row) for row in self.c.execute('select * from ' + table)])

        s = self.event(first, 'finish')
        self.assertEqual(self.content['practice']['prompt'], report(visible()['exercise'])['prompt'])
        self.event(s, 'practice', answer=0)
        self.assertNotIn('report_button', visible()['verification'])
        row = self.c.execute("select id,result_json from diagnostic_events where action='practice'").fetchone()
        result = json.loads(row['result_json'])
        result['at'] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        self.c.execute('update diagnostic_events set result_json=? where id=?', (json.dumps(result), row['id']))
        self.c.commit()
        self.assertEqual(self.content['verify']['prompt'], report(visible()['verification'])['prompt'])
        reports = list(self.c.execute('select * from student_question_reports order by id'))
        self.assertEqual(3, len(reports))
        self.assertEqual({self.w['snapshot']['id']}, {row['snapshot_id'] for row in reports})
        self.assertEqual({'a:0', 'practice', 'verify'}, {row['child_key'] for row in reports})
        teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        page = question_reports.staff_page(self.repo, teacher)
        self.assertIn(self.content['verify']['prompt'], page)
        self.assertIn('exams?id=assess-week-1#exam-question-', page)

    def test_adjacent_causes_have_different_branches_and_evidence(self):
        s=self.block_model();self.assertEqual('foundation',s['step']['node']);self.assertNotIn('correct',json.dumps(s))
        s=self.event(s,'probe',answer=1);self.assertEqual('completed',s['status']);self.assertEqual('knowledge_gap',s['summary']['category']);self.assertFalse(s['exercise']['answered'])
        self.c.execute('delete from diagnostic_events');self.c.execute('delete from diagnostic_sessions');self.c.commit()
        s=self.block_model();s=self.event(s,'probe',answer=0);self.assertEqual('cue',s['step']['node']);self.assertTrue(s['assisted'])
        s=self.event(s,'probe',answer=0);self.assertEqual('knowledge_retrieval',s['summary']['category']);self.assertTrue(s['exercise']['answered']);self.assertTrue(any('最小线索' in x for x in s['summary']['evidence']))

    def test_quick_keeps_candidates_deep_checks_prerequisites_and_preserves_records(self):
        s=self.start('quick','model');s=self.event(s,'probe',answer=1);s=self.event(s,'locate',reason='model_unrecognized');self.assertEqual('insufficient',s['summary']['category']);self.assertTrue(s['summary']['alternatives'])
        original=[tuple(r) for r in self.c.execute('select * from diagnostic_events')]
        s=self.event(s,'deepen');self.assertEqual('a:0',s['step']['node']);s=self.event(s,'probe',answer=1)
        self.assertEqual('completed',s['status']);self.assertIn('条件转译',s['summary']['location']);self.assertEqual(original,[tuple(r) for r in self.c.execute('select * from diagnostic_events order by created_at,id')][:len(original)])

    def test_unknown_does_not_force_cause_exit_all_pass_and_time(self):
        s=self.start();s=self.event(s,'probe',answer=-1);s=self.event(s,'locate',reason='unsure');s=self.event(s,'probe',answer=-1);self.assertEqual('insufficient',s['summary']['category'])
        self.c.execute('delete from diagnostic_events');self.c.execute('delete from diagnostic_sessions');self.c.commit()
        s=self.start();s=self.event(s,'finish');self.assertEqual('ended',s['status']);self.assertFalse(s['assisted']);self.assertTrue(any('退出' in x for x in s['summary']['cautions']))
        self.c.execute('delete from diagnostic_events');self.c.execute('delete from diagnostic_sessions');self.c.commit()
        s=self.start(report='time');self.assertIn('reflection',s);s=self.event(s,'locate',reason='ran_out');self.assertEqual('answer_context',s['summary']['category']);self.assertFalse(s['assisted'])

    def test_delayed_verification_cannot_be_done_early_or_change_mastery(self):
        before=[tuple(r) for r in self.c.execute('select * from student_responses')]
        s=self.block_model();s=self.event(s,'probe',answer=1);s=self.event(s,'practice',answer=0)
        self.assertFalse(s['verification']['ready']);self.assertNotIn('options',s['verification'])
        with self.assertRaises(StateConflict):self.event(s,'verify',answer=0)
        row=self.c.execute("select id,result_json from diagnostic_events where action='practice'").fetchone();r=json.loads(row['result_json']);r['at']=(datetime.now(timezone.utc)-timedelta(hours=25)).isoformat();self.c.execute('update diagnostic_events set result_json=? where id=?',(diagnosis.dumps(r),row['id']));self.c.commit()
        s=self.api('state')['state'];self.assertTrue(s['verification']['ready']);self.assertNotEqual(s['exercise']['prompt'],s['verification']['prompt']);s=self.event(s,'verify',answer=0);self.assertTrue(s['verification']['passed'])
        self.assertEqual(before,[tuple(r) for r in self.c.execute('select * from student_responses')]);self.assertEqual(0,self.c.execute('select count(*) from redo_attempts').fetchone()[0])

    def test_idempotency_stale_cursor_permissions_and_tampering(self):
        s=self.start();old=s;s=self.event(s,'probe',answer=0,request_key='stable');self.assertEqual(s,self.event(old,'probe',answer=0,request_key='stable'))
        with self.assertRaises(StateConflict):self.event(old,'probe',answer=1,request_key='stable')
        with self.assertRaises(StateConflict):self.event(old,'probe',answer=0,request_key='stale')
        with self.assertRaises(InvalidRequest):self.event(s,'probe',answer=True)
        with self.assertRaises(PermissionDenied):diagnosis.api(self.repo,self.other,'diagnosis-state',self.p)
        with self.assertRaises(InvalidRequest):self.event(s,'practice',answer=0)

    def test_correction_is_separate_and_session_content_pinned(self):
        s=self.block_model();s=self.event(s,'probe',answer=1);before=s['summary']['category'];s=self.event(s,'finish',confirmation='different');s=self.event(s,'revise',reason='arithmetic')
        self.assertEqual('insufficient',s['summary']['category']);self.assertNotEqual('calculation',s['summary']['category']);self.assertTrue(any('更正' in x for x in s['summary']['evidence']))
        self.c.execute("update adaptive_diagnostic_cards set content_json='{}'");self.c.commit();self.assertEqual(s,self.api('state')['state'])

    def test_no_old_performed_session_rewritten_and_empty_can_upgrade_on_selection(self):
        old=diagnosis.api(self.repo,self.user,'diagnosis-start',{**self.p,'protocol_version':2,'mode':'deep','self_report':'unsure'})['state']
        self.assertEqual(2,self.api('state')['state']['protocol_version'])
        s=self.api('event',session_id=old['session_id'],cursor=0,event='select-mode',mode='quick',self_report='model',request_key='upgrade')['state'];self.assertEqual(3,s['protocol_version'])
        self.c.execute('delete from diagnostic_events');self.c.execute('delete from diagnostic_sessions');self.c.commit()
        old=diagnosis.api(self.repo,self.user,'diagnosis-start',{**self.p,'protocol_version':2,'mode':'deep','self_report':'unsure'})['state']
        diagnosis.api(self.repo,self.user,'diagnosis-event',{**self.p,'session_id':old['session_id'],'cursor':0,'event':'answer','answer':0,'request_key':'old-answer'})
        self.assertEqual(2,self.api('state')['state']['protocol_version']);self.assertEqual(2,self.c.execute('select protocol_version from diagnostic_sessions').fetchone()[0])

    def test_reviewed_content_and_dependency_validation(self):
        items=json.loads((__import__('pathlib').Path(adaptive.__file__).with_name('diagnostic_data')/'adaptive-reviewed-20261008.json').read_text());self.assertEqual(23,len(items))
        for e in items:
            adaptive.validate(e['content'])
            for a in e['content']['actions']:
                self.assertNotEqual(a['practice']['prompt'],a['verify']['prompt'])
        self.assertEqual('knowledge',items[0]['content']['actions'][0]['kind']);self.assertEqual('knowledge',items[0]['content']['actions'][3]['kind']);self.assertEqual(3,len(items[2]['content']['actions']))
        broken=copy.deepcopy(sample());broken['actions'][0]['prerequisites']=[0]
        with self.assertRaises(InvalidRequest):adaptive.validate(broken)
        broken=copy.deepcopy(sample());broken['foundation']['correct']=True
        with self.assertRaises(InvalidRequest):adaptive.validate(broken)

    def test_explanations_before_deepening_do_not_prove_original_retrieval(self):
        s=self.start('quick','model');s=self.event(s,'probe',answer=1);s=self.event(s,'locate',reason='not_recalled');self.assertTrue(s['assisted'])
        s=self.event(s,'deepen');s=self.event(s,'probe',answer=0);s=self.event(s,'probe',answer=0);s=self.event(s,'probe',answer=0)
        self.assertEqual('insufficient',s['summary']['category']);self.assertTrue(any('讲解之后' in x for x in s['summary']['cautions']))

    def test_teacher_correction_takes_priority_over_bundled_supplement(self):
        from tests.test_diagnosis import card
        from highschoolphysics import learning_graph as graph

        changed = dict(card(), title='教师修订的检查')
        release, data = graph.latest(self.c, self.user['school_id'])
        data['cards'][self.card_id] = dict(card=changed, mappings=[])
        graph.publish(self.c, self.user['school_id'], data, expected=release)
        self.assertEqual(2, self.api('state')['protocol_version'])
        changed['adaptive'] = sample()
        release, data = graph.latest(self.c, self.user['school_id'])
        data['cards'][self.card_id]['card'] = changed
        graph.publish(self.c, self.user['school_id'], data, expected=release)
        self.assertEqual(3, self.api('state')['protocol_version'])

    def test_step_immediate_feedback_optional_reveal_and_full_review(self):
        # Step 1 passed: immediate feedback shows passed=True and explanation without setting assisted.
        s=self.start()
        s=self.event(s,'probe',answer=0)
        self.assertTrue(s['last_feedback']['passed'])
        self.assertTrue(s['last_feedback']['revealed'])
        self.assertFalse(s['last_feedback']['can_reveal'])
        self.assertTrue(s['last_feedback']['explanation'])
        self.assertFalse(s['assisted'])
        self.assertNotIn('correct',json.dumps(s))

        # Step 2 failed mid-branch (Plan A): immediate wrong feedback WITHOUT leaking answer/explanation yet.
        s=self.event(s,'probe',answer=1)
        self.assertIn('reflection',s)
        self.assertFalse(s['last_feedback']['passed'])
        self.assertFalse(s['last_feedback']['revealed'])
        self.assertTrue(s['last_feedback']['can_reveal'])
        self.assertEqual('',s['last_feedback']['reference_text'])
        self.assertEqual('',s['last_feedback']['explanation'])
        self.assertEqual('只看重力',s['last_feedback']['selected_text'])
        self.assertFalse(s['assisted'])
        self.assertNotIn('correct',json.dumps(s))

        # Cannot reveal an unanswered step.
        with self.assertRaises(InvalidRequest):
            self.event(s,'reveal',node='foundation')

        # Student optionally clicks "我想先看这一步的答案与解析": reveals answer + explanation and marks assisted.
        s=self.event(s,'reveal',node='a:1')
        self.assertTrue(s['last_feedback']['revealed'])
        self.assertFalse(s['last_feedback']['can_reveal'])
        self.assertEqual('合外力',s['last_feedback']['reference_text'])
        self.assertTrue(s['last_feedback']['explanation'])
        self.assertTrue(s['assisted'])
        self.assertIn('reflection',s)

        # Complete branch and confirm reviews include a:0, a:1, foundation, and cue.
        s=self.event(s,'locate',reason='not_recalled')
        s=self.event(s,'probe',answer=0)
        s=self.event(s,'probe',answer=0)
        self.assertEqual('completed',s['status'])
        nodes=[r['node'] for r in s['reviews']]
        self.assertEqual(['a:0','a:1','foundation','cue'],nodes)
        self.assertTrue(all(r['revealed'] and r['reference_text'] and r['explanation'] for r in s['reviews']))
        self.assertEqual(4,len(s['findings']))
        self.assertEqual('2m/s²',s['exercise']['selected_text'])
        self.assertEqual('2m/s²',s['exercise']['reference_text'])

        # When 24h delayed verification becomes ready, reviews and exercise hide details until answered.
        row=self.c.execute("select id,result_json from diagnostic_events where action='probe' and json_extract(result_json,'$.node')='cue'").fetchone()
        r=json.loads(row['result_json']);r['at']=(datetime.now(timezone.utc)-timedelta(hours=25)).isoformat()
        self.c.execute('update diagnostic_events set result_json=? where id=?',(diagnosis.dumps(r),row['id']));self.c.commit()
        s=self.api('state')['state']
        self.assertTrue(s['verification']['ready'])
        self.assertTrue(all(not item['revealed'] and item['reference_text']=='' and item['explanation']=='' for item in s['reviews']))
        self.assertEqual('',s['exercise']['reference_text'])
        self.assertEqual('',s['exercise']['feedback'])
        # Answering verification restores full details and returns verify feedback.
        s=self.event(s,'verify',answer=1)
        self.assertFalse(s['verification']['passed'])
        self.assertEqual('18m/s²',s['verification']['selected_text'])
        self.assertEqual('2m/s²',s['verification']['reference_text'])
        self.assertTrue(all(item['revealed'] and item['reference_text'] for item in s['reviews']))
