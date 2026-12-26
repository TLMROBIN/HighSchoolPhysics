import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from highschoolphysics import challenge, challenge_selection as pool, daily, db, learning, self_practice as sp, student_learning as sl, starmap, teacher_progress
from highschoolphysics.repository import PhysicsRepository
from tests import test_self_practice as fixtures
from tests.test_self_practice import CODE, SCHOOL, TEACHER, question, req


def prepare_pool(repo, ids):
    c = repo.conn
    for qid in ids:
        c.execute("""UPDATE questions SET original_paper_id='paper-origin-week-1',
            import_batch_id='import-week-1',original_question_number=? WHERE id=?""", ('fixture-' + qid, qid))
    c.commit()
    specs = {}
    for qid in ids:
        t = sp.eligible_question(repo, SCHOOL, qid, strict=True)
        assert t is not None
        specs[qid] = dict(version_key=pool.key(t), digest=pool.content_stamp(c,SCHOOL,t),
                          tag_revision=pool.question_bank.tag_revision(c,qid),reviewer=TEACHER,
                          source='repository test fixture',batch='import-week-1',nodes=[CODE],
                          practice=True,reveal=True)
    return dict(version=1,schools={SCHOOL:dict(students=['stu-1001','stu-1002'],pilot_students=['stu-1001'],
                                               batches=['import-week-1'],nodes=[CODE],items=specs)})


class ChallengeTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.Practice()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.c, self.repo, self.user, self.q = fixture.c, fixture.repo, fixture.user, fixture.q
        self.q2 = question(self.repo, 'multiple_choice', 'AC', stem='互通既有回归夹具')
        self.config = prepare_pool(self.repo, [self.q,self.q2])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'grants.json'
        self.save_config()
        env = patch.dict(os.environ,HSP_CHALLENGE_MODE='pilot',HSP_CHALLENGE_GRANTS_FILE=str(self.path))
        env.start()
        self.addCleanup(env.stop)

    def save_config(self):
        self.path.write_text(pool.dump(self.config))

    def call(self, operation, body=None, user=None, conn=None):
        c = conn if conn is not None else self.c
        try:
            c.execute('BEGIN IMMEDIATE' if body is not None else 'BEGIN')
            service = challenge.authorize(PhysicsRepository(c),user or self.user,'/physics',body is not None)
            result = service.post(operation.split('/'),body) if body is not None else service.get(operation.split('/'),{})
            c.commit()
            return result
        except Exception:
            c.rollback()
            raise

    def start(self, **kw):
        return self.call('next',req(action='start',entry='node',node_code=CODE,difficulty='any',**kw))

    def submit(self, item, correct):
        t = self.c.execute('SELECT frozen FROM challenge_attempts WHERE id=?',(item['attempt_id'],)).fetchone()
        import json
        keys = set(json.loads(json.loads(t[0])['rule_json'])['answer'])
        answer = sorted(keys) if correct else [next(o['key'] for o in item['options'] if o['key'] not in keys)]
        return self.call('attempts/'+item['attempt_id']+'/submit',req(revision=item['revision'],options=answer))

    def snapshot(self):
        tables = ('student_responses','response_evidence','question_version_snapshots','wrong_questions','redo_attempts',
                  'student_personal_wrongs','student_bank_trials','student_personal_redos','student_mastered_wrongs',
                  'student_deleted_wrongs','daily_similar_links','student_daily_plans','learning_views')
        groups = sl.group_wrongs(self.repo,self.user,include_difficulty=False)
        teacher=dict(self.c.execute('SELECT * FROM users WHERE id=?',(TEACHER,)).fetchone())
        return ({table:[tuple(row) for row in self.c.execute(f'SELECT * FROM {table} ORDER BY rowid')] for table in tables},
                [(w['id'],w['progress']) for g in groups for w in g['members']],
                daily._activity_dates(self.c,self.user['id']),daily.today_completions(self.c,self.user['id'],groups),
                starmap.build(self.repo,self.user),starmap.build(self.repo,teacher),teacher_progress.build(self.repo,teacher))

    def test_outcome_book_history_revoke_replay_and_statistics(self):
        groups = sl.group_wrongs(self.repo,self.user)
        daily.plan(self.repo,self.user,groups,sl.due_groups(self.c,self.user['id'],groups))
        self.c.commit()
        baseline = self.snapshot()
        for correct in (True,False):
            opened=self.start()
            self.assertNotIn('answer',opened)
            path='attempts/'+opened['attempt_id']
            with self.assertRaisesRegex(challenge.Error,'state_conflict'):
                self.call(path+'/reveal',req(revision=opened['revision']))
            submitted=self.submit(opened,correct)
            self.assertEqual('correct' if correct else 'wrong',submitted['outcome'])
            self.assertFalse(submitted['in_book'])
            self.assertEqual('unset',submitted['book_decision'])
            revealed=self.call(path+'/reveal',req(revision=submitted['revision']))
            self.assertIn('answer',revealed)
            self.assertFalse(revealed['in_book'])
            declined=self.call(path+'/book',req(action='decline',book_revision=0))
            self.assertFalse(declined['in_book'])
            add=req(action='add',book_revision=1)
            added=self.call(path+'/book',add)
            self.assertTrue(added['created'])
            self.assertEqual(added,self.call(path+'/book',add))
            replay=self.call('entries/'+added['entry_id']+'/replay',req())
            self.assertEqual('replay',replay['novelty'])
            self.submit(replay,not correct)
            remove=req(action='remove',book_revision=2,entry_id=added['entry_id'])
            self.assertFalse(self.call(path+'/book',remove)['in_book'])
            self.assertFalse(self.call(path+'/book',add)['in_book'])
            with self.assertRaisesRegex(challenge.Error,'confirmation_required'):
                self.call(path+'/book',req(action='add',book_revision=3))
            new=self.call(path+'/book',req(action='add',book_revision=3,confirm=True))
            self.assertNotEqual(added['entry_id'],new['entry_id'])
            self.assertEqual(new['entry_id'],self.call(path+'/book',remove)['entry_id'])
        self.assertEqual(4,len(self.call('history')['items']))
        self.assertEqual(2,self.call('book')['total'])
        self.assertEqual('exhausted',self.start()['state'])
        self.assertEqual(baseline,self.snapshot())

    def test_seen_idempotency_ownership_withdrawal_and_read_only(self):
        body=req(action='start',entry='node',node_code=CODE,difficulty='any')
        opened=self.call('next',body)
        self.assertEqual(opened,self.call('next',body))
        with self.assertRaisesRegex(challenge.Error,'request_conflict'):
            self.call('next',dict(body,difficulty='basic'))
        with self.assertRaisesRegex(challenge.Error,'open_attempt'):
            self.start()
        nxt=self.call('next',req(action='seen',previous_id=opened['attempt_id'],revision=1))
        self.assertNotEqual(opened['attempt_id'],nxt['attempt_id'])
        self.assertEqual('seen',self.call('attempts/'+opened['attempt_id'])['state'])
        other=dict(self.c.execute("SELECT * FROM users WHERE id='stu-1002'").fetchone())
        with patch.dict(os.environ,HSP_CHALLENGE_MODE='on'):
            with self.assertRaisesRegex(challenge.Error,'not_found'):
                self.call('attempts/'+nxt['attempt_id'],user=other)
        with patch.dict(os.environ,HSP_CHALLENGE_MODE='read_only'):
            self.assertTrue(self.call('options')['read_only'])
            with self.assertRaisesRegex(challenge.Error,'disabled'):
                self.submit(nxt,True)
        scope=self.config['schools'][SCHOOL]
        for spec in scope['items'].values():
            spec['reveal']=False
        self.save_config()
        with self.assertRaisesRegex(challenge.Error,'resource_withdrawn'):
            self.call('attempts/'+nxt['attempt_id'])
        with self.assertRaisesRegex(challenge.Error,'resource_withdrawn'):
            self.call('next',body)

    def test_schema_idempotent_and_concurrent_same_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'demo.sqlite3'
            with closing(db.connect(path)) as target:
                self.c.backup(target)
                before=list(target.iterdump())
                challenge.migrate(target)
                self.assertEqual(before,list(target.iterdump()))
            payload=req(action='start',entry='node',node_code=CODE,difficulty='any')

            def worker():
                with closing(db.connect(path)) as c:
                    return self.call('next',payload,conn=c)
            with ThreadPoolExecutor(max_workers=2) as threads:
                futures=[threads.submit(worker) for _ in range(2)]
                one,two=[future.result() for future in futures]
            self.assertEqual(one,two)
            with closing(db.connect(path)) as target:
                self.assertEqual(1,target.execute('SELECT COUNT(*) FROM challenge_attempts').fetchone()[0])
                self.assertEqual([],target.execute('PRAGMA foreign_key_check').fetchall())

    def test_old_display_requires_age_and_consent_but_seen_never_relaxes(self):
        first=self.start()
        second=self.call('next',req(action='skip',previous_id=first['attempt_id'],revision=1))
        self.c.execute('UPDATE challenge_attempts SET opened_at=? WHERE id=?',
                       ((learning.instant(learning.now())-timedelta(days=8)).isoformat(),first['attempt_id']))
        self.c.commit()
        self.call('next',req(action='seen',previous_id=second['attempt_id'],revision=1))
        self.assertEqual('exhausted',self.start()['state'])
        again=self.start(allow=['shown_before'])
        self.assertEqual('shown_before',again['novelty'])

    def test_correction_consent_and_difficulty_are_separate_and_owned(self):
        wrong = next(w for w in sl.wrongs(self.repo,self.user) if w['question_id']=='q-newton-1')
        receipt=learning.submit(self.repo,self.user['id'],dict(wrong_id=wrong['id'],unified='1',answer='B',request_key='challenge-source'))
        source=receipt['correction']
        # Reuse the repository exam fixture and its saved snapshot, adjusting only the synthetic tag metadata.
        self.c.execute("UPDATE question_version_snapshots SET tag_snapshot_json=? WHERE id='snap-q1'",
                       (pool.dump([{'tag_type':'knowledge','tag_id':'kn-pep2019-r1-c01-s01','name':'fixture'}]),))
        self.c.commit()
        base=dict(action='start',entry='correction',node_code=CODE,**{'from':source})
        first=self.call('next',req(**base,difficulty='basic'))
        self.assertEqual('exhausted',first['state'])
        self.assertIn('same_node',first['choices'])
        second=self.call('next',req(**base,difficulty='basic',allow=['same_node']))
        self.assertEqual('exhausted',second['state'])
        self.assertIn('unrated',second['choices'])
        self.assertEqual('exhausted',self.call('next',req(**base,difficulty='basic',allow=['same_node','any']))['state'])
        third=self.call('next',req(**base,difficulty='basic',allow=['same_node','unrated']))
        self.assertEqual(('open','C','unrated'),(third['state'],third['match'],third['difficulty_band']))
        other=dict(self.c.execute("SELECT * FROM users WHERE id='stu-1002'").fetchone())
        with patch.dict(os.environ,HSP_CHALLENGE_MODE='on'):
            with self.assertRaisesRegex(challenge.Error,'not_found'):
                self.call('next',req(**base,difficulty='any'),user=other)

    def test_no_prompt_choice_migration_from_bare_schema_and_disabled_legacy(self):
        with closing(db.connect(':memory:')) as c:
            db.initialize_database(c)
            db.seed_demo_data(c)
            self.assertFalse(c.execute("SELECT 1 FROM sqlite_schema WHERE name='challenge_attempts'").fetchone())
            learning.migrate(c)
            self.assertTrue(c.execute("SELECT 1 FROM sqlite_schema WHERE name='challenge_attempts'").fetchone())
            self.assertEqual([],c.execute('PRAGMA foreign_key_check').fetchall())
        with patch.dict(os.environ,HSP_CHALLENGE_MODE='off'):
            with self.assertRaisesRegex(challenge.Error,'disabled'):
                self.start()
            self.assertTrue(sl.api(self.repo,self.user,'bank-start',dict(question_id=self.q,request_key='old-off'))['url'])

    def test_legacy_exposure_and_confirmed_receipt_downgrade(self):
        from highschoolphysics.integration_identity import user_key
        opened=self.start()
        row=self.c.execute('SELECT * FROM challenge_attempts WHERE id=?',(opened['attempt_id'],)).fetchone()
        import json
        t=json.loads(row['frozen'])
        self.c.execute('INSERT INTO learning_views VALUES (?,?,?)',
                       (self.user['id'],t['question_id'],learning.now()))
        self.c.commit()
        self.assertEqual('assisted',self.submit(opened,True)['evidence'])
        next_=self.start()
        row=self.c.execute('SELECT * FROM challenge_attempts WHERE id=?',(next_['attempt_id'],)).fetchone()
        t=json.loads(row['frozen'])
        res=self.submit(next_,True)
        self.assertEqual('independent',res['evidence'])
        time_ms=int(learning.instant(learning.now()).timestamp()*1000)-1000
        self.c.execute("""INSERT INTO integration_shown(event_id,revision,user_key,hint_id,question_id,version,child_key,
                           day,receipt_json,received_ms) VALUES ('fixture-event',1,?,'fixture-hint',?,?,?,?,?,?)""",
                       (user_key(self.user),t['question_id'],sp.version(t),t['child_key'],str(daily.today()),
                        pool.dump({'earliest_ms':time_ms,'latest_ms':time_ms}),time_ms))
        self.c.commit()
        history=self.call('attempts/'+next_['attempt_id'])
        self.assertEqual(('assisted','correct'),(history['evidence'],history['outcome']))

    def test_version_tag_binding_and_higher_match_requires_audited_data(self):
        qid=self.q
        spec=self.config['schools'][SCHOOL]['items'][qid]
        spec.update(core_node=CODE,judgment='fixture-judgment',context='fixture-context')
        self.save_config()
        opened=self.start()
        # With no audited source a node entry can at most get B.
        self.assertEqual('B',opened['match'])
        original=self.c.execute('SELECT revision FROM question_tag_revisions WHERE question_id=?',(qid,)).fetchone()[0]
        self.c.execute('UPDATE question_tag_revisions SET revision=? WHERE question_id=?',(original+1,qid))
        self.c.commit()
        with self.assertRaisesRegex(challenge.Error,'resource_withdrawn'):
            self.call('attempts/'+opened['attempt_id'])
        self.assertEqual('A',pool.match(spec,dict(spec,context='fixture-other'),CODE))
        self.assertEqual('C',pool.match(spec,dict(spec,judgment='different'),CODE))

    def test_multiselect_requires_exact_set_and_cannot_regrade(self):
        grant=self.config['schools'][SCHOOL]['items'][self.q]
        grant['practice']=False
        self.save_config()
        item=self.start()
        self.assertEqual('multiple_choice',item['question_type'])
        path='attempts/'+item['attempt_id']
        bad=req(revision=1,options=['A','A'])
        with self.assertRaisesRegex(challenge.Error,'invalid_request'):
            self.call(path+'/submit',bad)
        self.assertEqual('open',self.call(path)['state'])
        good=req(revision=1,options=['C','A'])
        result=self.call(path+'/submit',good)
        self.assertEqual('correct',result['outcome'])
        self.assertEqual(result,self.call(path+'/submit',dict(good,options=['A','C'])))
        with self.assertRaisesRegex(challenge.Error,'state_conflict'):
            self.call(path+'/submit',req(revision=1,options=['B']))

    def test_concurrent_submit_and_book_replay_do_not_duplicate_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'demo.sqlite3'
            opened = self.start()
            action = 'attempts/' + opened['attempt_id']
            with closing(db.connect(path)) as target:
                self.c.backup(target)
            rule = self.c.execute('SELECT frozen FROM challenge_attempts WHERE id=?',(opened['attempt_id'],)).fetchone()[0]
            from json import loads
            submit = req(revision=1, options=sorted(loads(loads(rule)['rule_json'])['answer']))
            add = req(action='add', book_revision=0)

            def call(op, payload):
                with closing(db.connect(path)) as c:
                    return self.call(op, payload, conn=c)

            for op, payload in ((action + '/submit', submit), (action + '/book', add)):
                with ThreadPoolExecutor(max_workers=2) as threads:
                    results = list(threads.map(lambda _: call(op, payload), range(2)))
                self.assertEqual(results[0], results[1])
                with self.assertRaisesRegex(challenge.Error, 'request_conflict'):
                    call(op, dict(payload, revision=99))
            with closing(db.connect(path)) as c:
                self.assertEqual(1, c.execute("SELECT COUNT(*) FROM challenge_attempts WHERE state='submitted'").fetchone()[0])
                self.assertEqual(1, c.execute("SELECT COUNT(*) FROM challenge_book_entries").fetchone()[0])
                self.assertEqual(3, c.execute("SELECT COUNT(*) FROM challenge_requests").fetchone()[0])

    def test_two_successors_and_submit_skip_have_one_winner(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'demo.sqlite3'
            opened = self.start()
            self.submit(opened, True)
            with closing(db.connect(target)) as dst:
                self.c.backup(dst)

            def compete(commands):
                def run(command):
                    op, payload = command
                    with closing(db.connect(target)) as c:
                        try:
                            return self.call(op, payload, conn=c)
                        except challenge.Error as exc:
                            return str(exc)
                with ThreadPoolExecutor(max_workers=2) as threads:
                    return list(threads.map(run, commands))

            again = [('next', req(action='again', previous_id=opened['attempt_id'], revision=2)) for _ in range(2)]
            first = compete(again)
            self.assertEqual(1, first.count('state_conflict'))
            next_id = next(item['attempt_id'] for item in first if isinstance(item, dict))
            last = compete([
                ('attempts/' + next_id + '/submit', req(revision=1, options=['A'])),
                ('next', req(action='skip', previous_id=next_id, revision=1)),
            ])
            self.assertEqual(1, last.count('state_conflict'))
            with closing(db.connect(target)) as c:
                self.assertEqual(1, c.execute('SELECT COUNT(*) FROM challenge_attempts WHERE predecessor=?',
                                              (opened['attempt_id'],)).fetchone()[0])
                row = c.execute('SELECT state,outcome FROM challenge_attempts WHERE id=?',(next_id,)).fetchone()
                self.assertIn(row['state'], ('submitted', 'skipped'))
                self.assertEqual(row['outcome'] is not None, row['state'] == 'submitted')

    def test_stem_identity_keeps_initial_decimal_values(self):
        self.assertNotEqual(pool.normalized('1.5 m/s'), pool.normalized('2.5 m/s'))
        self.assertEqual(pool.normalized('1. 物体'), pool.normalized('第2、物体'))

    def test_history_cursor_stable_for_same_timestamp(self):
        opened = self.start()
        self.submit(opened, True)
        row = dict(self.c.execute('SELECT * FROM challenge_attempts WHERE id=?',(opened['attempt_id'],)).fetchone())
        columns = ','.join(row)
        values = ','.join('?' for _ in row)
        self.c.executemany(f'INSERT INTO challenge_attempts ({columns}) VALUES ({values})',
                           [tuple(dict(row,id=f'cursor-fixture-{n:02d}').values()) for n in range(20)])
        self.c.commit()
        self.c.execute('BEGIN')
        try:
            service = challenge.authorize(self.repo,self.user,'',False)
            first = service.get(['history'],{'outcome':'correct'})
            second = service.get(['history'],{'outcome':'correct','cursor':first['next_cursor']})
            self.assertEqual((21,21),(first['total'],second['total']))
            self.assertEqual((20,1),(len(first['items']),len(second['items'])))
            self.assertIsNone(second['next_cursor'])
            self.assertEqual(21,len({item['attempt_id'] for item in first['items'] + second['items']}))
        finally:
            self.c.rollback()

    def test_disabled_stale_and_parent_nodes_cannot_admit_candidates(self):
        scope = self.config['schools'][SCHOOL]
        parent = CODE.rsplit('.',1)[0]
        scope['nodes'].append(parent)
        self.save_config()
        self.assertEqual([CODE], [entry['code'] for entry in self.call('options')['nodes']])
        with self.assertRaisesRegex(challenge.Error, 'invalid_request'):
            self.call('next',req(action='start',entry='node',node_code=parent,difficulty='any'))
        self.c.execute("UPDATE knowledge_nodes SET enabled=0 WHERE id='kn-pep2019-r1-c01-s01'")
        self.c.execute("INSERT INTO knowledge_ontology_versions (id,school_id,version_label,status,source_summary) VALUES ('old-fixture',?,'旧体系','draft','测试')",(SCHOOL,))
        self.c.execute("""INSERT INTO knowledge_nodes (id,school_id,ontology_version_id,stable_code,name,node_type,level)
            VALUES ('old-fixture-node',?,'old-fixture',?,'旧体系同码节','section',3)""",(SCHOOL,CODE))
        self.c.commit()
        self.assertEqual([], self.call('options')['nodes'])
        with self.assertRaisesRegex(challenge.Error, 'invalid_request'):
            self.start()
        self.c.execute("UPDATE knowledge_nodes SET enabled=1 WHERE id='kn-pep2019-r1-c01-s01'")
        self.c.execute("UPDATE question_tags SET enabled=0 WHERE tag_type='knowledge' AND question_id IN (?,?)",(self.q,self.q2))
        self.c.commit()
        self.assertEqual('exhausted',self.start()['state'])

    def test_same_id_new_version_and_option_reordered_reimport_remain_seen(self):
        scope = self.config['schools'][SCHOOL]
        scope['items'].pop(self.q2)
        self.save_config()
        first = self.start()
        self.assertEqual('exhausted',self.call('next',req(action='seen',previous_id=first['attempt_id'],revision=1))['state'])
        reimport = question(self.repo)
        self.c.execute("UPDATE questions SET version=version+1 WHERE id=?",(self.q,))
        self.c.execute("UPDATE questions SET options_json=? WHERE id=?",
                       (pool.dump({'A':'丙','B':'乙','C':'甲'}),reimport))
        self.c.commit()
        self.config = prepare_pool(self.repo,[self.q,reimport])
        self.save_config()
        self.assertEqual('exhausted',self.start(allow=sorted(challenge.ALLOW))['state'])
        issued = self.c.execute('SELECT question_id,state FROM challenge_attempts').fetchall()
        self.assertEqual([(self.q,'seen')],list(map(tuple,issued)))

    def test_attendance_blank_responses_and_no_response_have_distinct_exposure(self):
        snap = dict(self.c.execute("SELECT * FROM question_version_snapshots WHERE id='snap-q1'").fetchone())
        snap.update(id='snap-challenge-fixture',question_id=self.q,position=9)
        self.c.execute('INSERT INTO question_version_snapshots ('+','.join(snap)+') VALUES ('+
                       ','.join('?' for _ in snap)+')',tuple(snap.values()))
        self.c.execute("UPDATE student_responses SET final_answer='',outcome='blank' WHERE id='resp-1001-q1'")
        self.c.commit()
        aliases = lambda: pool.student_exposure(self.c,SCHOOL,self.user['id'])[0]
        self.assertIn('q:'+self.q,aliases())
        self.assertIn('q:q-newton-1',aliases())
        self.c.execute("UPDATE assessment_participants SET status='absent' WHERE assessment_id='assess-week-1' AND student_id=?",
                       (self.user['id'],))
        self.c.commit()
        self.assertNotIn('q:'+self.q,aliases())
        self.assertIn('q:q-newton-1',aliases())
        self.config['schools'][SCHOOL]['items'].pop(self.q2)
        self.save_config()
        self.assertEqual('open',self.start()['state'])

    def test_only_old_display_at_exact_seven_day_boundary_relaxes(self):
        first = self.start()
        second = self.call('next',req(action='skip',previous_id=first['attempt_id'],revision=1))
        self.call('next',req(action='seen',previous_id=second['attempt_id'],revision=1))
        boundary = learning.instant(learning.now())
        self.c.execute('UPDATE challenge_attempts SET opened_at=? WHERE id=?',
                       ((boundary-timedelta(days=7)).isoformat(),first['attempt_id']))
        self.c.commit()
        with patch.object(learning,'now',return_value=(boundary-timedelta(hours=1)).isoformat()):
            self.assertEqual('exhausted', self.start(allow=['shown_before'])['state'])
        with patch.object(learning,'now',return_value=boundary.isoformat()):
            self.assertEqual('exhausted', self.start()['state'])
            result = self.start(allow=['shown_before'])
            self.assertEqual(('open','shown_before'),(result['state'],result['novelty']))
            old_row = self.c.execute("SELECT state FROM challenge_attempts WHERE id=?",(second['attempt_id'],)).fetchone()
            self.assertEqual('seen',old_row[0])

    def test_mastered_legacy_wrong_survives_confirmed_challenge_add_and_remove(self):
        self.config['schools'][SCHOOL]['items'].pop(self.q2)
        self.save_config()
        opened = self.start()
        trial = sl.api(self.repo,self.user,'bank-start',dict(question_id=self.q,request_key='legacy-book-fixture'))['url'].split('=')[1]
        sl.api(self.repo,self.user,'bank-submit',dict(trial_id=trial,answer='A'))
        sl.api(self.repo,self.user,'bank-add-wrong',dict(trial_id=trial))
        wid = self.c.execute('SELECT id FROM student_personal_wrongs WHERE trial_id=?',(trial,)).fetchone()[0]
        self.submit(opened,True)
        path = 'attempts/'+opened['attempt_id']+'/book'
        already = self.call(path,req(action='add',book_revision=0))
        self.assertEqual(('already_present',wid,False),(already['book_decision'],already['existing_wrong_id'],already['can_remove']))
        sl.api(self.repo,self.user,'wrong-mastered',dict(wrong_id=wid,confirmed=True))
        self.c.commit()
        with self.assertRaisesRegex(challenge.Error,'confirmation_required'):
            self.call(path,req(action='add',book_revision=1))
        added = self.call(path,req(action='add',book_revision=1,confirm=True))
        self.assertTrue(added['created'])
        self.assertFalse(self.call(path,req(action='remove',book_revision=2,entry_id=added['entry_id']))['in_book'])
        self.assertEqual(wid,self.c.execute('SELECT id FROM student_personal_wrongs WHERE trial_id=?',(trial,)).fetchone()[0])
        self.assertEqual(1,self.c.execute('SELECT COUNT(*) FROM student_mastered_wrongs WHERE wrong_id=?',(wid,)).fetchone()[0])

    def test_expired_attempt_is_not_graded_and_can_be_replaced(self):
        opened = self.start()
        self.c.execute("UPDATE challenge_attempts SET opened_at=? WHERE id=?",
                       ((learning.instant(learning.now()) - timedelta(hours=25)).isoformat(), opened['attempt_id']))
        self.c.commit()
        self.assertEqual('expired', self.call('attempts/' + opened['attempt_id'])['state'])
        with self.assertRaisesRegex(challenge.Error, 'state_conflict'):
            self.submit(opened, False)
        with patch.dict(os.environ, HSP_CHALLENGE_MODE='read_only'):
            self.assertEqual([], self.call('attempts/' + opened['attempt_id'])['actions'])
        new = self.start()
        self.assertNotEqual(opened['attempt_id'], new['attempt_id'])
        row = self.c.execute('SELECT state,outcome,submitted_at FROM challenge_attempts WHERE id=?',
                             (opened['attempt_id'],)).fetchone()
        self.assertEqual(('expired', None, None), tuple(row))

    def test_lock_and_failed_receipt_do_not_commit_partial_state(self):
        with patch.object(challenge.Challenge,'receipt',side_effect=RuntimeError('test rollback')):
            with self.assertRaisesRegex(RuntimeError,'test rollback'):
                self.start()
        self.assertEqual(0,self.c.execute('SELECT COUNT(*) FROM challenge_attempts').fetchone()[0])
        self.assertEqual(0,self.c.execute('SELECT COUNT(*) FROM challenge_requests').fetchone()[0])
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'demo.sqlite3'
            with closing(db.connect(path)) as writer, closing(db.connect(path,busy_timeout_ms=20)) as other:
                self.c.backup(writer)
                writer.execute('BEGIN IMMEDIATE')
                with self.assertRaisesRegex(db.sqlite3.OperationalError,'locked'):
                    self.call('next',req(action='start',entry='node',node_code=CODE),conn=other)
                writer.rollback()
                self.assertEqual(0,writer.execute('SELECT COUNT(*) FROM challenge_attempts').fetchone()[0])
