import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from highschoolphysics import diagnosis, learning, student_learning
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.repository import PhysicsRepository
from highschoolphysics.errors import InvalidRequest, PermissionDenied, StateConflict
from highschoolphysics.server import render_admin_app


def card():
    return {'title':'受力检查','steps':[dict(stage=stage,prompt='合力为零意味着什么？',options=['加速度为零','每个力为零'],correct=0,explanation='合力决定加速度，各个力可以互相平衡。',hints=['先写牛顿第二定律。','合力为零意味着加速度为零。']) for stage in diagnosis.STAGES]}

class DiagnosisTests(unittest.TestCase):
    def setUp(self):
        self.c=connect(':memory:');initialize_database(self.c);seed_demo_data(self.c)
        self.repo=PhysicsRepository(self.c)
        self.repo.resolve_review_item('user-teacher-li','resp-1001-q2','C','核对')
        self.repo.grade_assessment('user-teacher-li','assess-week-1',publish=True);learning.migrate(self.c)
        self.user=dict(self.c.execute("select * from users where id='stu-1001'").fetchone())
        self.other=dict(self.c.execute("select * from users where id='stu-1002'").fetchone())
        self.admin=dict(self.c.execute("select * from users where role='admin' limit 1").fetchone())
        self.w=student_learning.wrongs(self.repo,self.user)[0]
        self.data=diagnosis.question_input(self.repo,self.w['question_id'],snapshot=self.w['snapshot'])
        diagnosis.store_card(self.repo,self.w['question_id'],self.data,card(),'test-reviewed');self.c.commit()
        self.p={'wrong_id':self.w['id'],'question_id':self.w['question_id']}
    def tearDown(self):self.c.close()
    def api(self,action,**p):return diagnosis.api(self.repo,self.user,'diagnosis-'+action,{**self.p,'protocol_version':1,**p})
    def start(self,mode='quick',report='unsure'):return self.api('start',mode=mode,self_report=report)['state']
    def event(self,s,event,key=None,**p):return self.api('event',session_id=s['session_id'],cursor=s['cursor'],event=event,request_key=key or event+str(s['cursor']),**p)['state']

    def leased_job(self):
        from datetime import datetime, timedelta, timezone
        fp=diagnosis.fingerprint(self.data)
        self.c.execute("""insert into diagnostic_jobs(id,school_id,question_id,fingerprint,input_json,status,
                attempts,lease_until,lease_token,updated_at) values(?,?,?,?,?,'running',1,?,'test',?)
                on conflict(school_id,question_id,fingerprint) do update set status='running',attempts=1,
                lease_until=excluded.lease_until,lease_token='test'""",
                ('test-job',self.user['school_id'],self.w['question_id'],fp,'{}',
                 (datetime.now(timezone.utc)+timedelta(minutes=4)).isoformat(),diagnosis.now()))
        return dict(self.c.execute("select * from diagnostic_jobs where id='test-job'").fetchone())

    def test_quick_deep_no_original_changes_or_premature_answer(self):
        before=[tuple(r) for r in self.c.execute('select * from student_responses')]
        s=self.start();self.assertEqual(2,s['total']);self.assertNotIn('correct',json.dumps(s));self.assertNotIn('explanation',s['step'])
        s=self.event(s,'answer',answer=1);self.assertFalse(s['feedback']['passed']);self.assertTrue(s['assisted'])
        s=self.event(s,'next');s=self.event(s,'answer',answer=0);s=self.event(s,'next');self.assertEqual('completed',s['status'])
        s=self.event(s,'deepen');self.assertEqual(4,s['total']);self.assertEqual(2,s['cursor']);self.assertEqual('deep',s['mode'])
        self.assertEqual(before,[tuple(r) for r in self.c.execute('select * from student_responses')]);self.assertEqual(0,self.c.execute('select count(*) from redo_attempts').fetchone()[0])
        self.assertEqual(s,self.api('state')['state'])

    def test_hint_order_idempotence_and_stale_cursor(self):
        s=self.start('deep');s=self.event(s,'hint','hint-1');self.assertEqual(1,s['step']['hint_level'])
        same=self.event(s,'hint','hint-1');self.assertEqual(1,same['step']['hint_level'])
        s=self.event(s,'hint','hint-2');self.assertEqual(2,s['step']['hint_level'])
        with self.assertRaises(InvalidRequest):self.event(s,'hint','hint-3')
        with self.assertRaises(StateConflict):self.api('event',session_id=s['session_id'],cursor=99,event='answer',answer=0,request_key='stale')
        s=self.event(s,'answer',answer=0);self.assertTrue(s['feedback']['assisted'])
        with self.assertRaises(StateConflict):self.event(s,'answer','another-answer',answer=0)

    def test_ownership_role_and_config_privileges(self):
        with self.assertRaises(PermissionDenied):diagnosis.api(self.repo,self.other,'diagnosis-state',self.p)
        with self.assertRaises(PermissionDenied):diagnosis.api(self.repo,self.admin,'diagnosis-state',self.p)
        with self.assertRaises(PermissionDenied):diagnosis.save_config(self.repo,self.user,dict(baseurl='https://api.example.com/v1',model='x',apikey='secret'))
        with self.assertRaises(PermissionDenied):self.api('state',question_id='q1')

    def test_ending_can_deepen_and_confirmation_is_saved(self):
        s=self.start();s=self.event(s,'finish',confirmation='different');self.assertEqual('ended',s['status'])
        s=self.event(s,'deepen');self.assertEqual('active',s['status']);self.assertEqual(4,s['total'])
        self.assertEqual(1,self.c.execute("select count(*) from diagnostic_events where result_json like '%different%'").fetchone()[0])

    def test_started_self_report_does_not_mark_assisted_but_checks_do(self):
        s=self.start();self.assertFalse(diagnosis.assisted_today(self.c,self.user['id'],self.w['question_id']))
        self.event(s,'answer',answer=0)
        self.assertTrue(diagnosis.assisted_today(self.c,self.user['id'],self.w['question_id']))
        result=learning.submit(self.repo,self.user['id'],dict(wrong_id=self.w['id'],unified='1',answer='A',request_key='after-diagnosis'))
        self.assertEqual('learn',result['purpose'])

    def test_stale_fingerprint_never_serves_old_card(self):
        with patch.object(diagnosis,'question_input',return_value={'stem':'new revision'}):
            result=self.api('state');self.assertFalse(result['available'])
        self.assertEqual('waiting_config',self.c.execute('select status from diagnostic_jobs').fetchone()[0])

    def test_admin_three_fields_preserve_secret_and_check_locally(self):
        payload=dict(baseurl='https://api.example.com/v1',model='model-a',apikey='secret-test-value')
        diagnosis.save_config(self.repo,self.admin,payload)
        cfg=diagnosis.provider(self.c,self.admin['school_id']);self.assertNotEqual(payload['apikey'],cfg['secret_ciphertext'])
        payload.update(model='model-b',apikey='');diagnosis.save_config(self.repo,self.admin,payload)
        cfg=diagnosis.provider(self.c,self.admin['school_id']);self.assertEqual('secret-test-value',self.repo._provider_secret_store().decrypt(cfg['secret_ciphertext']))
        self.assertEqual(1,self.c.execute("select count(*) from provider_configs where provider_kind='diagnosis' and enabled=1").fetchone()[0])
        html=render_admin_app(self.admin,self.repo.admin_dashboard(self.admin['id']));self.assertIn('name="api_endpoint"',html);self.assertNotIn('secret-test-value',html)
        with patch.object(diagnosis.request,'urlopen',side_effect=AssertionError('network')) as call:
            self.assertIn('本机检查',diagnosis.test_config(self.repo,self.admin)['message'])
            call.assert_not_called()
        self.assertEqual(0,self.c.execute('select count(*) from provider_usage_events').fetchone()[0])

    def test_invalid_model_output_and_failure_hide_provider_error(self):
        bad=copy.deepcopy(card());bad['steps'][0]['correct']=True
        with self.assertRaises(InvalidRequest):diagnosis.validate_card(bad)
        diagnosis.save_config(self.repo,self.admin,dict(baseurl='https://api.example.com/v1',model='x',apikey='secret-test'))
        with patch.object(diagnosis.request,'urlopen',side_effect=RuntimeError('Authorization: secret-test')):
            with self.assertRaisesRegex(Exception,'诊断调用或内容校验失败'):
                diagnosis.generate(self.repo,diagnosis.provider(self.c,self.admin['school_id']),self.leased_job())
        usage=self.c.execute('select detail_json from provider_usage_events').fetchone()[0];self.assertNotIn('secret-test',usage)

    def test_model_http_error_is_classified_and_sanitized(self):
        from io import BytesIO
        from urllib.error import HTTPError
        diagnosis.save_config(self.repo,self.admin,dict(baseurl='https://api.example.com/v1',model='x',apikey='secret-test'))
        failure=HTTPError('https://api.example.com/v1/chat/completions',503,'secret-test',{},BytesIO(b'secret-test'))
        with patch.object(diagnosis.request,'urlopen',side_effect=failure):
            with self.assertRaisesRegex(Exception,'HTTP 503.*当前模型不可用') as caught:
                diagnosis.generate(self.repo,diagnosis.provider(self.c,self.admin['school_id']),self.leased_job())
        self.assertNotIn('secret-test',str(caught.exception))
        usage=self.c.execute('select error_category,detail_json from provider_usage_events').fetchone()
        self.assertEqual('diagnosis_http_503',usage[0]);self.assertNotIn('secret-test',usage[1])

    def test_backfill_all_reviewed_cards_and_fingerprint_validation(self):
        manifest=json.loads(Path('highschoolphysics/diagnostic_data/reviewed-20261007.json').read_text())
        self.assertEqual(23,len(manifest));self.assertEqual(92,sum(len(diagnosis.validate_card(x['card'])['steps']) for x in manifest))
        item={'question_id':self.w['question_id'],'fingerprint':'wrong-version','card':card()}
        with tempfile.TemporaryDirectory() as root:
            p=Path(root)/'cards.json';p.write_text(json.dumps([item]));result=diagnosis.backfill(self.repo,p)
        self.assertEqual(0,result['covered']);self.assertEqual(1,result['skipped'])

    def test_worker_legacy_jobs_shared_config_and_bounded_transient_backoff(self):
        from highschoolphysics.llm import LLMProviderError
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'db.sqlite'
            c=connect(path);self.addCleanup(c.close);initialize_database(c);seed_demo_data(c)
            repo=PhysicsRepository(c)
            repo.resolve_review_item('user-teacher-li','resp-1001-q2','C','核对')
            repo.grade_assessment('user-teacher-li','assess-week-1',publish=True)
            learning.migrate(c)
            wrong=student_learning.wrongs(repo,self.user)[0]
            eligible=diagnosis.question_input(repo,wrong['question_id'],snapshot=wrong['snapshot'])
            diagnosis.enqueue(repo,wrong['question_id'],eligible)
            diagnosis.enqueue(repo,wrong['question_id'],{'legacy':'wrong fingerprint'})
            c.commit()
            self.assertIsNone(diagnosis.run_once(path))
            repo.save_provider_config(self.admin['id'],'llm','Shared','shared-model','test-secret',
                                      'https://api.example.invalid/v1',True)
            self.assertEqual('llm',diagnosis.provider(c,self.user['school_id'])['provider_kind'])
            # Invalid JSON/shape is terminal, even when the student checks again or config is saved.
            bad=LLMProviderError('diagnosis_invalid_output','invalid')
            with patch.object(diagnosis,'generate',side_effect=bad) as call:
                self.assertIsNotNone(diagnosis.run_once(path))
                self.assertIsNone(diagnosis.run_once(path))
                self.assertEqual(1,call.call_count)
            statuses={r['error_code']:r for r in c.execute('select * from diagnostic_jobs')}
            self.assertEqual('waiting_wrong',statuses['diagnosis_wrong_ineligible']['status'])
            self.assertEqual(0,statuses['diagnosis_wrong_ineligible']['attempts'])
            self.assertEqual(1,statuses['diagnosis_invalid_output']['attempts'])
            c.execute("update diagnostic_jobs set status='queued',attempts=0 where error_code='diagnosis_invalid_output'")
            c.commit()
            with patch.object(diagnosis,'generate',side_effect=LLMProviderError('diagnosis_http_503','temporary')) as call:
                for attempt in (1,2,3):
                    self.assertIsNotNone(diagnosis.run_once(path))
                    row=c.execute('select * from diagnostic_jobs where fingerprint=?',(diagnosis.fingerprint(eligible),)).fetchone()
                    self.assertEqual(attempt,row['attempts'])
                    self.assertIsNone(diagnosis.run_once(path))
                    c.execute("update diagnostic_jobs set lease_until='2000-01-01' where id=?",(row['id'],));c.commit()
                self.assertEqual('failed',row['status'])
                self.assertEqual(3,call.call_count)

    def test_generate_disables_deepseek_thinking_and_normalizes_aliases(self):
        from tests.test_diagnosis_adaptive import sample
        self.repo.save_provider_config(self.admin['id'],'llm','Shared test','deepseek-v4-flash','secret-test',
                                       'https://api.example.invalid/v1',True)
        cfg=diagnosis.provider(self.c,self.admin['school_id'])
        raw_card=copy.deepcopy(card())
        raw_card['steps'][0]['stage']='check'
        raw_ad=copy.deepcopy(sample())
        raw_ad['actions'][0]['kind']='execution'
        raw_ad['actions'][0]['prerequisites']=[0,2]
        raw_card['adaptive']=raw_ad
        with self.assertRaises(InvalidRequest):
            diagnosis.validate_card(copy.deepcopy(raw_card))
        response=unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value=json.dumps({'choices':[{'message':{'content':json.dumps(raw_card)}}],'usage':{'prompt_tokens':10,'completion_tokens':20}}).encode()
        with patch.object(diagnosis.request,'urlopen',return_value=response) as call:
            cleaned=diagnosis.generate(self.repo,cfg,self.leased_job())
        sent=json.loads(call.call_args[0][0].data)
        self.assertEqual(self.data,json.loads(sent['messages'][1]['content']))
        self.assertNotIn(self.user['id'],sent['messages'][1]['content'])
        self.assertEqual({'type':'disabled'},sent['thinking'])
        self.assertEqual({'type':'json_object'},sent['response_format'])
        self.assertEqual('execution',cleaned['steps'][0]['stage'])
        self.assertEqual('calculation',cleaned['adaptive']['actions'][0]['kind'])
        self.assertEqual([],cleaned['adaptive']['actions'][0]['prerequisites'])

    def test_unavailable_state_does_not_requeue_terminal_failure(self):
        with patch.object(diagnosis,'question_input',return_value={'stem':'new revision'}):
            r_wait=self.api('state')
            self.assertFalse(r_wait['available'])
            self.assertEqual('waiting_config',r_wait['job_status'])
            self.assertIn('尚未配置',r_wait['message'])
            diagnosis.save_config(self.repo,self.admin,dict(baseurl='https://api.example.com/v1',model='deepseek-v4-flash',apikey='secret-test'))
            r_queued=self.api('state')
            self.assertEqual('queued',r_queued['job_status'])
            self.assertIn('自动刷新',r_queued['message'])
            job=self.c.execute("select id,status,error_code from diagnostic_jobs where question_id=? and status='queued'",(self.w['question_id'],)).fetchone()
            self.assertEqual('student_requested',job['error_code'])
            self.c.execute("update diagnostic_jobs set status='failed',attempts=3,error_code='diagnosis_http_403',updated_at='2020-01-01T00:00:00+00:00' where id=?",(job['id'],))
            self.c.commit()
            self.c.execute("update provider_configs set updated_at='2019-01-01 00:00:00' where id=(select id from provider_configs where provider_kind='diagnosis' and enabled=1)")
            self.c.commit()
            r_failed=self.api('state')
            self.assertEqual('failed',r_failed['job_status'])
            self.assertIn('未能生成',r_failed['message'])
            self.c.execute("update provider_configs set updated_at='2099-01-01 00:00:00' where id=(select id from provider_configs where provider_kind='diagnosis' and enabled=1)")
            self.c.commit()
            self.assertEqual('failed',self.api('state')['job_status'])

    def test_personal_wrong_requires_submitted_frozen_version(self):
        c=self.c
        c.execute("""insert into student_bank_trials(id,school_id,student_id,question_id,question_version,
            child_key,document_json,rule_json,tags_json,question_type,outcome,submitted_at,request_key)
            values(?,?,?,?,1,'',?,'{}','[]','single','wrong',?,'synthetic-trial')""",
            ('trial-local',self.user['school_id'],self.user['id'],self.w['question_id'],
             json.dumps({'stem_md':'个人错题版本','kind':'single'}),diagnosis.now()))
        c.execute("insert into student_personal_wrongs values('personal-local',?,'trial-local',?)",
                  (self.user['id'],diagnosis.now()))
        trial=dict(c.execute("select * from student_bank_trials where id='trial-local'").fetchone())
        data=diagnosis.question_input(self.repo,self.w['question_id'],trial=trial)
        args=(self.repo,self.user['school_id'],self.w['question_id'],diagnosis.fingerprint(data),'personal-local')
        self.assertEqual(data,diagnosis.eligible_input(*args))
        c.execute("update student_bank_trials set outcome='pending' where id='trial-local'")
        self.assertIsNone(diagnosis.eligible_input(*args))

    def test_admin_panel_surfaces_latest_diagnosis_failure_without_secret(self):
        diagnosis.save_config(self.repo,self.admin,dict(baseurl='https://api.example.com/v1',model='deepseek-v4-flash',apikey='secret-test'))
        cfg=diagnosis.provider(self.c,self.admin['school_id'])
        job=self.leased_job()
        self.c.execute("update diagnostic_jobs set status='failed',attempts=3 where id=?",(job['id'],))
        self.repo.record_provider_usage(self.admin['id'],cfg['id'],'diagnosis',diagnosis.PROMPT_VERSION,outcome='failed',error_category='diagnosis_http_403',detail={'message':'诊断模型服务返回 HTTP 403：API Key 无权调用此模型'})
        self.c.commit()
        html=render_admin_app(self.admin,self.repo.admin_dashboard(self.admin['id']))
        self.assertIn('HTTP 403 · 服务商拒绝访问',html)
        self.assertNotIn('secret-test',html)

    def test_generate_repairs_unescaped_latex_and_missing_top_adaptive_fields(self):
        from tests.test_diagnosis_adaptive import sample
        diagnosis.save_config(self.repo,self.admin,dict(baseurl='https://api.example.com/v1',model='deepseek-v4-flash',apikey='secret-test'))
        cfg=diagnosis.provider(self.c,self.admin['school_id'])
        raw_card=copy.deepcopy(card())
        raw_card['steps'][0]['prompt']=r'已知摩擦因数 \mu 与速度 \sqrt{2gh}'
        raw_ad=copy.deepcopy(sample())
        del raw_ad['foundation']
        del raw_ad['practice']
        del raw_ad['verify']
        raw_card['adaptive']=raw_ad
        with self.assertRaises(InvalidRequest):
            diagnosis.validate_card(copy.deepcopy(raw_card))
        raw_json=json.dumps(raw_card,ensure_ascii=False).replace(r'\\mu',r'\mu').replace(r'\\sqrt',r'\sqrt')
        response=unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value=json.dumps({'choices':[{'message':{'content':raw_json}}],'usage':{'prompt_tokens':10,'completion_tokens':20}}).encode()
        with patch.object(diagnosis.request,'urlopen',return_value=response):
            cleaned=diagnosis.generate(self.repo,cfg,self.leased_job())
        self.assertIn(r'\mu',cleaned['steps'][0]['prompt'])
        self.assertEqual(raw_ad['actions'][0]['foundation'],cleaned['adaptive']['foundation'])
        self.assertEqual(raw_ad['actions'][0]['practice'],cleaned['adaptive']['practice'])
        self.assertEqual(raw_ad['actions'][0]['verify'],cleaned['adaptive']['verify'])
