import base64
from copy import deepcopy
import json
import os
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from highschoolphysics import challenge, challenge_selection as pool, db, learning, self_practice as sp
from highschoolphysics.auth import AuthService
from highschoolphysics.repository import PhysicsRepository
from highschoolphysics.security import hash_token
from tests.http_support import LivePhysicsServer
from tests.test_challenge import prepare_pool
from tests.test_self_practice import CODE, SCHOOL, TEACHER, question, req

# Existing loopback fixture image format, no source documents.
PIXEL = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC')


class ChallengeHttpTests(unittest.TestCase):
    def test_v_submission_reveal_in_receipt_is_permanent_exposure(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            grants = directory / 'grants.json'
            db_path = directory / 'demo.sqlite3'
            with patch.dict(os.environ,HSP_CHALLENGE_MODE='on',HSP_CHALLENGE_GRANTS_FILE=str(grants),
                            HSP_SELF_PRACTICE_ENABLED='1',INTEGRATION_USER_KEYS='*',INTEGRATION_SCHOOL_ID=SCHOOL):
                with LivePhysicsServer(db_path) as server:
                    with closing(db.connect(db_path)) as c:
                        repo = PhysicsRepository(c)
                        repo.resolve_review_item(TEACHER,'resp-1001-q2','C','核对')
                        repo.grade_assessment(TEACHER,'assess-week-1',publish=True)
                        learning.migrate(c)
                        qid = question(repo)
                        grants.write_text(pool.dump(prepare_pool(repo,[qid])))
                        user = dict(c.execute("SELECT * FROM users WHERE id='stu-1001'").fetchone())
                        trial = sp.api(repo,user,'next',req(question_id=qid))['trial']['trial_id']
                        result = sp.api(repo,user,'submit',req(options=['B']),trial)
                        self.assertEqual('correct',result['trial']['outcome'])
                        self.assertIn('B',result['solution']['answer_html'])
                        self.assertIsNone(c.execute("SELECT viewed_at FROM student_bank_trials WHERE id=?",
                                                    (trial,)).fetchone()[0])
                    base = 'http://%s:%s' % server.address
                    def start(cookie, allow):
                        body = req(action='start',entry='node',node_code=CODE,difficulty='any',allow=allow)
                        status, _, raw = server.request('POST',challenge.ROOT+'/next',json.dumps(body),{
                            'Cookie':cookie,'Origin':base,'Content-Type':'application/json'})
                        self.assertEqual(200,status,raw)
                        return json.loads(raw)['result']
                    _, mine, _ = server.login('stu_1001','student123')
                    _, other, _ = server.login('stu_1002','student123')
                    self.assertEqual('exhausted',start(mine,[])['state'])
                    self.assertEqual('open',start(other,[])['state'])
                    server.request('GET','/logout',headers={'Cookie':mine})
                    _, fresh, _ = server.login('stu_1001','student123')
                    self.assertNotEqual(mine,fresh)
                    for elapsed in (timedelta(hours=25),timedelta(days=8)):
                        future = learning.instant(learning.now()) + elapsed
                        with patch.object(learning,'now',return_value=future.isoformat()):
                            self.assertEqual('exhausted',start(fresh,sorted(challenge.ALLOW))['state'])
                    with closing(db.connect(db_path)) as c:
                        self.assertEqual(0,c.execute("SELECT COUNT(*) FROM challenge_attempts WHERE student_id='stu-1001'").fetchone()[0])
                        self.assertEqual(1,c.execute("SELECT COUNT(*) FROM challenge_attempts WHERE student_id='stu-1002'").fetchone()[0])

    def test_cross_school_and_disabled_sessions_cannot_see_other_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            grants = directory / 'grants.json'
            db_path = directory / 'demo.sqlite3'
            with patch.dict(os.environ,HSP_CHALLENGE_MODE='on',HSP_CHALLENGE_GRANTS_FILE=str(grants),
                            HSP_SELF_PRACTICE_ENABLED='1',INTEGRATION_USER_KEYS='*'):
                with LivePhysicsServer(db_path) as server:
                    with closing(db.connect(db_path)) as c:
                        repo = PhysicsRepository(c)
                        repo.resolve_review_item(TEACHER,'resp-1001-q2','C','核对')
                        repo.grade_assessment(TEACHER,'assess-week-1',publish=True)
                        learning.migrate(c)
                        qid = question(repo)
                        c.execute("INSERT INTO schools (id,name,org_scope) VALUES ('other-fixture','另一演示学校','fixture')")
                        c.execute("""INSERT INTO users (id,school_id,username,display_name,role,password_hash)
                            SELECT 'other-student','other-fixture','other_student',display_name,role,password_hash
                            FROM users WHERE id='stu-1002'""")
                        c.execute("""INSERT INTO knowledge_ontology_versions (id,school_id,version_label,status,source_summary)
                            VALUES ('other-ontology','other-fixture','fixture','active','fixture')""")
                        c.execute("""INSERT INTO knowledge_nodes (id,school_id,ontology_version_id,stable_code,name,node_type,level)
                            VALUES ('other-node','other-fixture','other-ontology',?,'另一校同码节','section',3)""",(CODE,))
                        c.commit()
                        config = prepare_pool(repo,[qid])
                        config['schools']['other-fixture'] = dict(students=['other-student'],pilot_students=[],
                            batches=['import-week-1'],nodes=[CODE],items=config['schools'][SCHOOL]['items'])
                        grants.write_text(pool.dump(config))
                    _, mine, _ = server.login('stu_1001','student123')
                    _, other, _ = server.login('other_student','student123')
                    origin = 'http://%s:%s'%server.address
                    def call(path, cookie, payload=None):
                        method = 'POST' if payload is not None else 'GET'
                        status, _, raw = server.request(method,challenge.ROOT+path,
                            json.dumps(payload) if payload is not None else None,
                            {'Cookie':cookie,'Origin':origin,'Content-Type':'application/json'})
                        return status,json.loads(raw)
                    start = req(action='start',entry='node',node_code=CODE,difficulty='any')
                    status, raw = call('/next',mine,start)
                    self.assertEqual(200,status)
                    attempt = '/attempts/'+raw['result']['attempt_id']
                    self.assertEqual(CODE,call('/options',other)[1]['result']['nodes'][0]['code'])
                    self.assertEqual('exhausted',call('/next',other,req(action='start',entry='node',node_code=CODE,difficulty='any'))[1]['result']['state'])
                    self.assertEqual(404,call(attempt,other)[0])
                    self.assertEqual(404,call(attempt+'/submit',other,req(revision=1,options=['B']))[0])
                    self.assertEqual([],call('/history',other)[1]['result']['items'])
                    with closing(db.connect(db_path)) as c:
                        c.execute("UPDATE users SET status='disabled' WHERE id='stu-1001'")
                        c.commit()
                    self.assertEqual(401,call(attempt,mine)[0])
                    self.assertEqual(401,call(attempt+'/submit',mine,req(revision=1,options=['B']))[0])

    def test_auth_csrf_payload_asset_history_and_exam_embargo(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            grants = directory / 'grants.json'
            db_path = directory / 'demo.sqlite3'
            with patch.dict(os.environ,HSP_CHALLENGE_MODE='on',HSP_CHALLENGE_GRANTS_FILE=str(grants),
                            HSP_SELF_PRACTICE_ENABLED='1',INTEGRATION_USER_KEYS='*',INTEGRATION_SCHOOL_ID=SCHOOL):
                with LivePhysicsServer(db_path) as server:
                    with closing(db.connect(db_path)) as c:
                        repo=PhysicsRepository(c)
                        repo.resolve_review_item(TEACHER,'resp-1001-q2','C','核对')
                        repo.grade_assessment(TEACHER,'assess-week-1',publish=True)
                        learning.migrate(c)
                        qid=question(repo)
                        c.execute("UPDATE questions SET analysis='解析夹具 ![解析图](asset:solution-fixture)' WHERE id=?",(qid,))
                        c.executemany('INSERT INTO exam_assets(id,school_id,question_id,png) VALUES (?,?,?,?)',
                                      [(name,SCHOOL,qid,PIXEL) for name in ('stem-fixture','solution-fixture')])
                        c.commit()
                        config=prepare_pool(repo,[qid])
                        grants.write_text(pool.dump(config))
                    _, mine, _=server.login('stu_1001','student123')
                    _, other, _=server.login('stu_1002','student123')
                    _, teacher, _=server.login('teacher_li','teacher123')
                    base='http://%s:%s'%server.address
                    def request(path, body=None, cookie=mine, origin=base, prefix=True):
                        headers={'Content-Type':'application/json','Origin':origin}
                        if cookie:
                            headers['Cookie']=cookie
                        root=challenge.ROOT
                        if prefix:
                            headers['X-Forwarded-Prefix']='/physics'
                            root='/physics'+root
                        return server.request('POST' if body is not None else 'GET',root+path,
                                              json.dumps(body) if body is not None else None,headers)
                    self.assertEqual(401,request('/options',cookie=None)[0])
                    self.assertEqual(403,request('/options',cookie=teacher)[0])
                    self.assertEqual(200,request('/options',prefix=False)[0])
                    with closing(db.connect(db_path)) as c:
                        c.execute("UPDATE users SET must_change_password=1 WHERE id='stu-1002'")
                        c.commit()
                    self.assertEqual(403,request('/options',cookie=other)[0])
                    with closing(db.connect(db_path)) as c:
                        c.execute("UPDATE users SET must_change_password=0 WHERE id='stu-1002'")
                        c.commit()
                    start=req(action='start',entry='node',node_code=CODE,difficulty='any')
                    self.assertEqual(403,request('/next',start,origin='https://invalid.example')[0])
                    self.assertEqual(404,request('/fake/submit',req())[0])
                    self.assertEqual(413,request('/next',req(stuff='a'*17000))[0])
                    with closing(db.connect(db_path)) as writer:
                        writer.execute('BEGIN IMMEDIATE')
                        try:
                            self.assertEqual(200,request('/options')[0])
                            blocked, headers, raw = request('/next',start)
                            self.assertEqual(503,blocked)
                            self.assertEqual('private, no-store',headers['Cache-Control'])
                            self.assertEqual('retryable',json.loads(raw)['error']['code'])
                            self.assertEqual(0,writer.execute('SELECT COUNT(*) FROM challenge_requests').fetchone()[0])
                        finally:
                            writer.rollback()
                    status, headers, raw=request('/next',start)
                    self.assertEqual(200,status,raw)
                    self.assertEqual('private, no-store',headers['Cache-Control'])
                    self.assertNotIn(b'solution-fixture',raw)
                    self.assertNotIn(b'grading_rule',raw)
                    result=json.loads(raw)['result']
                    attempt='/attempts/'+result['attempt_id']
                    self.assertIn('/physics'+challenge.ROOT,result['stem_html'])
                    self.assertEqual(404,request(attempt,cookie=other)[0])
                    self.assertEqual(404,request(attempt+'/assets/solution-fixture?solution=1')[0])
                    self.assertEqual(200,request(attempt+'/assets/stem-fixture')[0])
                    with patch.dict(os.environ,HSP_CHALLENGE_MODE='read_only'):
                        self.assertIsNone(json.loads(request('/options')[2])['result']['current_attempt_id'])
                        self.assertEqual(404,request(attempt)[0])
                        self.assertEqual(404,request(attempt+'/assets/stem-fixture')[0])
                        self.assertEqual(403,request(attempt+'/submit',req(revision=1,options=['B']))[0])
                    self.assertEqual(200,request(attempt+'/assets/stem-fixture')[0])
                    self.assertEqual(400,request(attempt+'/submit',req(revision=1,options=['B'],book=True))[0])
                    self.assertEqual(400,request(attempt+'/submit',req(revision=1,options=['B','B']))[0])
                    status, _, raw=request(attempt+'/submit',req(revision=1,options=['B']))
                    self.assertEqual(200,status,raw)
                    self.assertNotIn(b'solution-fixture',raw)
                    self.assertEqual(404,request(attempt+'/assets/solution-fixture')[0])
                    status, _, raw=request(attempt+'/reveal',req(revision=2))
                    self.assertEqual(200,status,raw)
                    self.assertIn(b'solution-fixture',raw)
                    self.assertEqual(PIXEL,request(attempt+'/assets/solution-fixture')[2])
                    with patch.dict(os.environ,HSP_CHALLENGE_MODE='read_only'):
                        self.assertEqual(200,request(attempt+'/assets/solution-fixture')[0])
                        status, _, raw = request(attempt)
                        self.assertEqual(200,status)
                        self.assertEqual([],json.loads(raw)['result']['actions'])
                        self.assertEqual(403,request(attempt+'/book',req(action='add',book_revision=0))[0])
                    self.assertEqual(200,request('/history')[0])
                    status, _, raw=request(attempt+'/book',req(action='add',book_revision=0))
                    self.assertEqual(200,status,raw)
                    self.assertTrue(json.loads(raw)['result']['created'])
                    _, _, raw=server.request('GET','/api/student/wrongs?view=all',headers={'Cookie':mine})
                    self.assertEqual(1,json.loads(raw)['result']['challenge_total'])

                    def overlay(cookie, view='all'):
                        return server.request('GET','/api/student/wrongs?view='+view,headers={'Cookie':cookie})

                    def allowed_payload(reply):
                        self.assertEqual(200,reply[0],reply[2])
                        return json.loads(reply[2])['result']

                    outsider=allowed_payload(request('/next',req(action='start',entry='node',node_code=CODE,
                                                                difficulty='any'),cookie=other))
                    outside='/attempts/'+outsider['attempt_id']
                    allowed_payload(request(outside+'/submit',req(revision=1,options=['B']),cookie=other))
                    outside_receipt=req(revision=2)
                    allowed_payload(request(outside+'/reveal',outside_receipt,cookie=other))
                    allowed_payload(request(outside+'/book',req(action='add',book_revision=0),cookie=other))
                    solution='/assets/solution-fixture'
                    self.assertEqual(PIXEL,request(outside+solution,cookie=other)[2])

                    tables=('challenge_attempts','challenge_book_entries','challenge_requests')
                    def counts():
                        with closing(db.connect(db_path)) as c:
                            return tuple(c.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in tables)
                    before=counts()
                    for mode in ('pilot','off','read_only'):
                        with self.subTest(mode=mode), patch.dict(os.environ,HSP_CHALLENGE_MODE=mode):
                            for path in ('/options','/history','/book',outside,outside+solution):
                                self.assertEqual(403,request(path,cookie=other)[0],path)
                            self.assertEqual(403,request(outside+'/reveal',outside_receipt,cookie=other)[0])
                            self.assertNotIn('challenge_items',allowed_payload(overlay(other)))
                            self.assertEqual(404,overlay(other,'collected')[0])
                            if mode != 'off':
                                self.assertIn('answer',allowed_payload(request(attempt)))
                                self.assertIn('answer',allowed_payload(overlay(mine,'collected'))['challenge_items'][0])
                                self.assertEqual(PIXEL,request(attempt+solution)[2])
                            if mode == 'read_only':
                                self.assertEqual([],allowed_payload(request(attempt))['actions'])
                                for write_path, payload in (('/next',start),(attempt+'/reveal',req(revision=2)),
                                                           (attempt+'/book',req(action='remove',book_revision=1))):
                                    self.assertEqual(403,request(write_path,payload)[0])
                    self.assertEqual(PIXEL,request(outside+solution,cookie=other)[2])

                    old_scope_revoked = (
                        ('HSP_SELF_PRACTICE_ENABLED','0'),('INTEGRATION_USER_KEYS',''),
                        ('INTEGRATION_SCHOOL_ID','other-fixture'),('INTEGRATION_ALLOWED_CLASSES','另一演示班'),
                    )
                    for mode in ('on','pilot','read_only'):
                        for field,value in old_scope_revoked:
                            with self.subTest(mode=mode,legacy_gate=field), patch.dict(
                                    os.environ,{'HSP_CHALLENGE_MODE':mode,field:value}):
                                for path in ('/options','/history','/book',attempt,attempt+solution):
                                    self.assertEqual(403,request(path)[0],path)
                                for path,payload in (('/next',start),(attempt+'/reveal',req(revision=2)),
                                                     (attempt+'/submit',req(revision=1,options=['B']))):
                                    self.assertEqual(403,request(path,payload)[0])
                                self.assertNotIn('challenge_items',allowed_payload(overlay(mine)))
                                self.assertEqual(404,overlay(mine,'collected')[0])
                    self.assertEqual(PIXEL,request(attempt+solution)[2])

                    def use_grants(value):
                        replacement=grants.with_suffix('.next')
                        replacement.write_text(pool.dump(value))
                        replacement.replace(grants)

                    for field in ('students','pilot_students','nodes','batches','items','school'):
                        withdrawn=deepcopy(config)
                        if field == 'school':
                            del withdrawn['schools'][SCHOOL]
                        else:
                            withdrawn['schools'][SCHOOL][field].clear()
                        use_grants(withdrawn)
                        with self.subTest(empty=field), patch.dict(os.environ,HSP_CHALLENGE_MODE='read_only'):
                            for path in ('/options','/history','/book',attempt,attempt+solution):
                                self.assertEqual(403,request(path)[0],path)
                            self.assertNotIn('challenge_items',allowed_payload(overlay(mine)))
                            self.assertEqual(404,overlay(mine,'collected')[0])

                    for field,value in (('version_key','different-version'),('reveal',False),
                                        ('nodes',[]),('batch','unapproved-batch'),('tag_revision','old-tags'),
                                        ('expires_at','2000-01-01T00:00:00+00:00')):
                        withdrawn=deepcopy(config)
                        withdrawn['schools'][SCHOOL]['items'][qid][field]=value
                        use_grants(withdrawn)
                        with self.subTest(revoked=field):
                            self.assertEqual(404,request(attempt)[0])
                            self.assertEqual(404,request(attempt+solution)[0])
                            self.assertEqual(404,request('/next',start)[0])
                            for listing in (allowed_payload(request('/history'))['items'],
                                            allowed_payload(request('/book'))['items'],
                                            allowed_payload(overlay(mine,'collected'))['challenge_items']):
                                self.assertEqual('withdrawn',listing[0]['state'])
                                for secret in ('stem_html','options','selected_options','answer','answer_html','analysis_html'):
                                    self.assertNotIn(secret,listing[0])
                            self.assertIn(qid.encode(),server.request('GET','/api/learning/bank',headers={'Cookie':mine})[2])
                    use_grants(config)
                    self.assertEqual(before,counts())
                    with patch.dict(os.environ,HSP_CHALLENGE_MODE='read_only'):
                        self.assertIn('answer',allowed_payload(request(attempt)))
                        self.assertEqual(PIXEL,request(attempt+solution)[2])
                    with closing(db.connect(db_path)) as c:
                        c.execute("UPDATE assessment_sessions SET grading_status='pending' WHERE id='assess-week-1'")
                        c.execute("INSERT INTO paper_questions(paper_id,question_id,position,points) VALUES ('paper-week-1',?,4,1)",(qid,))
                        c.commit()
                    self.assertEqual(404,request(attempt+'/assets/stem-fixture')[0])
                    self.assertEqual(404,request('/next',start)[0])
                    status, _, raw=request('/history')
                    self.assertEqual(200,status)
                    self.assertEqual('withdrawn',json.loads(raw)['result']['items'][0]['state'])
                    self.assertNotIn(b'solution-fixture',raw)
                    _, _, raw=server.request('GET','/api/learning/bank',headers={'Cookie':mine})
                    self.assertNotIn(qid.encode(),raw)

    def test_composite_choice_cannot_be_issued_or_used_from_an_old_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            grants = Path(tmp) / 'grants.json'
            db_path = Path(tmp) / 'demo.sqlite3'
            with patch.dict(os.environ,HSP_CHALLENGE_MODE='pilot',HSP_CHALLENGE_GRANTS_FILE=str(grants),
                            HSP_SELF_PRACTICE_ENABLED='1',INTEGRATION_USER_KEYS='*',INTEGRATION_SCHOOL_ID=SCHOOL):
                with LivePhysicsServer(db_path) as server, closing(db.connect(db_path)) as c:
                    repo = PhysicsRepository(c)
                    repo.resolve_review_item(TEACHER,'resp-1001-q2','C','核对')
                    repo.grade_assessment(TEACHER,'assess-week-1',publish=True)
                    learning.migrate(c)
                    qid = question(repo)
                    grants.write_text(pool.dump(prepare_pool(repo,[qid])))
                    _, mine, _ = server.login('stu_1001','student123')
                    headers = {'Cookie':mine,'Origin':'http://%s:%s'%server.address,'Content-Type':'application/json'}

                    def call(path, body=None, expected=200):
                        status, _, raw = server.request('POST' if body is not None else 'GET',challenge.ROOT+path,
                                                        json.dumps(body) if body is not None else None,headers)
                        self.assertEqual(expected,status,raw)
                        return json.loads(raw)

                    start = req(action='start',entry='node',node_code=CODE,difficulty='any')
                    result = call('/next',start)['result']
                    self.assertEqual('open',result['state'])
                    aid = result['attempt_id']
                    attempt = '/attempts/'+aid
                    frozen = sp.eligible_question(repo,SCHOOL,qid,strict=True)
                    root, _ = sp.fields(frozen)
                    child = dict(root,key='choice',label='(1)')
                    fill = dict(key='fill',label='(2)',kind='fill',stem_md='公共条件夹具',
                                options=[],answer_md='参考值',answer_state='verified',analysis_md='')
                    parent = dict(kind='experiment',stem_md='公共条件',answer_state='missing',
                                  options=[],children=[child,fill])
                    c.execute("INSERT INTO question_content_groups(id,school_id,created_by) VALUES ('g-composite',?,?)",
                              (SCHOOL,TEACHER))
                    c.execute("""INSERT INTO question_content_revisions
                        (id,group_id,revision_no,document_json,content_sha256,review_state,answer_state,created_by,change_reason)
                        VALUES ('r-composite','g-composite',1,?,?,'verified','missing',?,'fixture')""",
                              (pool.dump(parent),pool.digest(parent),TEACHER))
                    c.execute("UPDATE question_content_groups SET current_revision_id='r-composite' WHERE id='g-composite'")
                    c.execute("INSERT INTO question_content_bindings VALUES (?,'g-composite','choice')",(qid,))
                    c.commit()
                    grants.write_text(pool.dump(prepare_pool(repo,[qid])))
                    # Reuse the old row and receipt to represent an attempt already issued from this child.
                    frozen = sp.eligible_question(repo,SCHOOL,qid,strict=True)
                    self.assertEqual('choice',frozen['child_key'])
                    c.execute("UPDATE challenge_attempts SET version_key=?,frozen=? WHERE id=?",
                              (pool.key(frozen),pool.dump(frozen),aid))
                    c.commit()
                    for path, body in ((attempt,None),('/next',start),(attempt+'/submit',req(revision=1,options=['B']))):
                        self.assertEqual('resource_withdrawn',call(path,body,404)['error']['code'])
                    self.assertIsNone(c.execute('SELECT submitted_at FROM challenge_attempts WHERE id=?',(aid,)).fetchone()[0])
                    fresh = req(action='start',entry='node',node_code=CODE,difficulty='any')
                    self.assertEqual('exhausted',call('/next',fresh)['result']['state'])
                    self.assertEqual('withdrawn',c.execute('SELECT state FROM challenge_attempts WHERE id=?',(aid,)).fetchone()[0])
                    c.execute("DELETE FROM question_content_bindings WHERE question_id=?",(qid,))
                    c.commit()
                    grants.write_text(pool.dump(prepare_pool(repo,[qid])))
                    _, other, _ = server.login('stu_1002','student123')
                    headers['Cookie'] = other
                    with patch.dict(os.environ,HSP_CHALLENGE_MODE='on'):
                        result = call('/next',req(action='start',entry='node',node_code=CODE,difficulty='any'))['result']
                        outcome = call('/attempts/'+result['attempt_id']+'/submit',req(revision=1,options=['B']))['result']
                        self.assertEqual('correct',outcome['outcome'])

    def test_sso_uses_verified_live_binding_and_all_challenge_routes_recheck(self):
        uid, other_id = 'stu-1001', 'stu-1002'
        issuer, campus_school = 'https://challenge-fixture.invalid/oidc', 'campus-fixture'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grants, directory, campus_file = (root / name for name in ('grants.json', 'directory.json', 'campus.json'))
            campus_file.write_text(json.dumps(dict(school_id=campus_school, project_id='fixture',
                                                  token_url='https://challenge-fixture.invalid/token', roster={})))
            db_path = root / 'demo.sqlite3'
            with patch.dict(os.environ,HSP_CHALLENGE_MODE='pilot',HSP_CHALLENGE_GRANTS_FILE=str(grants),
                            HSP_SELF_PRACTICE_ENABLED='1',INTEGRATION_USER_KEYS='*',INTEGRATION_SCHOOL_ID=SCHOOL,
                            INTEGRATION_IDENTITY_FILE='',INTEGRATION_ALLOWED_CLASSES='',
                            HSP_CAMPUS_SSO_CONFIG_FILE=str(campus_file)):
                with LivePhysicsServer(db_path) as server, closing(db.connect(db_path)) as c:
                    repo = PhysicsRepository(c)
                    repo.resolve_review_item(TEACHER,'resp-1001-q2','C','核对')
                    repo.grade_assessment(TEACHER,'assess-week-1',publish=True)
                    learning.migrate(c)
                    qid = question(repo)
                    c.execute("UPDATE questions SET analysis='解析夹具 ![图](asset:sso-solution)' WHERE id=?",(qid,))
                    c.execute('INSERT INTO exam_assets(id,school_id,question_id,png) VALUES (?,?,?,?)',
                              ('sso-solution',SCHOOL,qid,PIXEL))
                    c.execute("""INSERT INTO auth_provider_configs(id,school_id,provider_name,issuer,client_config_json,enabled)
                                 VALUES ('sso-issuer',?,'oidc',?,'{}',1)""",(SCHOOL,issuer))
                    c.execute("""INSERT INTO identity_accounts(id,user_id,provider,issuer,subject,status)
                                 VALUES ('sso-mapping',?,'oidc',?,'fixture-owner','active')""",(uid,issuer))
                    c.execute("""INSERT INTO campus_accounts(school_id,external_id,number,user_id)
                                 VALUES (?,'fixture-campus-person','fixture-number',?)""",(campus_school,uid))
                    c.commit()
                    scope = prepare_pool(repo,[qid])
                    scope['schools'][SCHOOL]['pilot_students'].append(other_id)
                    grants.write_text(pool.dump(scope))
                    local = server.login('stu_1001','student123')[1]
                    other = server.login('stu_1002','student123')[1]
                    auth = AuthService(c)
                    oidc = auth.session_for_user(uid,source='sso',binding=(issuer,'fixture-owner'))
                    campus = auth.session_for_user(uid,source='campus_sso',binding=(campus_school,'fixture-campus-person'))
                    stale_campus = auth.session_for_user(uid,source='campus_sso',binding=(campus_school,'old-campus-person'))
                    legacy_campus = auth.session_for_user(uid,source='campus_sso')
                    wrong_oidc = auth.session_for_user(uid,source='sso',binding=(issuer,'other-person'))
                    expired = auth.session_for_user(uid,source='sso',binding=(issuer,'fixture-owner'))
                    revoked = auth.session_for_user(uid,source='campus_sso',binding=(campus_school,'fixture-campus-person'))
                    c.execute("UPDATE users SET must_change_password=1 WHERE id=?",(uid,))
                    c.execute("UPDATE auth_sessions SET expires_at='2000-01-01' WHERE token_hash=?",(hash_token(expired.token),))
                    auth.logout(revoked.token,uid)

                    origin = 'http://%s:%s' % server.address
                    def call(path, session=oidc, payload=None, expected=200, *, external_route=False):
                        cookie = session if isinstance(session,str) else 'hsp_session='+session.token
                        status, _, raw = server.request('POST' if payload is not None else 'GET',
                            path if external_route else challenge.ROOT+path,
                            json.dumps(payload) if payload is not None else None,
                            {'Cookie':cookie,'Origin':origin,'Content-Type':'application/json','X-Session-Source':'sso'})
                        self.assertEqual(expected,status,raw)
                        return raw

                    for session in (oidc,campus):
                        call('/api/learning/practice/filters',session,external_route=True)
                        call('/options',session)
                    for session in (local,local+'; hsp_session_source=sso',wrong_oidc,stale_campus,legacy_campus):
                        call('/options',session,expected=403)
                    for session in (expired,revoked,'hsp_session=not-a-session'):
                        call('/options',session,expected=401)

                    start = req(action='start',entry='node',node_code=CODE,difficulty='any')
                    result = json.loads(call('/next',payload=start))['result']
                    detail = '/attempts/'+result['attempt_id']
                    photo = detail+'/assets/sso-solution'
                    call(photo,campus,expected=404)
                    submitted = req(revision=1,options=['B'])
                    call(detail+'/submit',campus,submitted)
                    call(photo,expected=404)
                    reveal = req(revision=2)
                    self.assertIn('answer',json.loads(call(detail+'/reveal',payload=reveal))['result'])
                    self.assertEqual(PIXEL,call(photo,campus))
                    self.assertIn('answer',json.loads(call('/next',campus,start))['result'])
                    book = req(action='add',book_revision=0)
                    collected = json.loads(call(detail+'/book',campus,book))['result']
                    entry = '/entries/'+collected['entry_id']+'/replay'
                    replay = req()
                    replay_result = call(entry,payload=replay)
                    self.assertEqual(replay_result,call(entry,campus,replay))
                    overlay = '/api/student/wrongs?view=collected'
                    call(overlay,campus,external_route=True)
                    call(detail,other,expected=404)
                    call(photo,other,expected=404)

                    def denied(session, status=403):
                        for path in ('/options','/history','/book',detail,photo):
                            call(path,session,expected=status)
                        for path,payload in (('/next',start),(detail+'/submit',submitted),(detail+'/reveal',reveal),
                                             (detail+'/book',book),(entry,replay)):
                            call(path,session,payload,expected=status)
                        call(overlay,session,expected=401 if status==401 else 404,external_route=True)

                    counts = lambda: tuple(c.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in
                                           ('challenge_attempts','challenge_book_entries','challenge_requests'))
                    before = counts()
                    for session in (expired,revoked):
                        denied(session,401)
                    with patch.dict(os.environ,INTEGRATION_ALLOWED_CLASSES='不在演示班级范围'):
                        for session in (oidc,campus):
                            denied(session)
                    key = '00000000-0000-4000-8000-000000000001'
                    named = dict(expected_user_key=key,expected_subject='fixture-owner',local_user_id=uid,
                                 oidc_username=None,campus_school_id=campus_school,campus_external_id='fixture-campus-person')
                    directory.write_text(json.dumps(dict(version=1,school_id=SCHOOL,issuer=issuer,rows=[named])))
                    directory.chmod(0o600)
                    with patch.dict(os.environ,INTEGRATION_USER_KEYS=key,INTEGRATION_IDENTITY_FILE=str(directory)):
                        self.assertEqual(PIXEL,call(photo))
                        self.assertEqual(PIXEL,call(photo,campus))
                        c.execute("UPDATE campus_accounts SET user_id=? WHERE school_id=?",(other_id,campus_school))
                        c.commit()
                        denied(campus)
                        c.execute("UPDATE campus_accounts SET user_id=? WHERE school_id=?",(uid,campus_school))
                        c.execute("DELETE FROM identity_accounts WHERE id='sso-mapping'")
                        c.commit()
                        # A matching directory record alone cannot keep an old session active.
                        denied(oidc)
                        c.execute("""INSERT INTO identity_accounts(id,user_id,provider,issuer,subject,status)
                                     VALUES ('sso-mapping',?,'oidc',?,'fixture-owner','active')""",(uid,issuer))
                        c.commit()
                        self.assertEqual(PIXEL,call(photo))
                    for fields in (dict(campus_school_id=None,campus_external_id=None),dict(expected_subject=None)):
                        replacement=directory.with_suffix('.next')
                        replacement.write_text(json.dumps(dict(version=1,school_id=SCHOOL,issuer=issuer,
                                                              rows=[dict(named,**fields)])))
                        replacement.chmod(0o600)
                        replacement.replace(directory)
                        for gray_key in (key,'*'):
                            with patch.dict(os.environ,INTEGRATION_USER_KEYS=gray_key,INTEGRATION_IDENTITY_FILE=str(directory)):
                                self.assertEqual(PIXEL,call(photo))
                                self.assertEqual(PIXEL,call(photo,campus))
                                call(photo,wrong_oidc,expected=403)
                                call(photo,stale_campus,expected=403)
                    with patch.dict(os.environ,HSP_CHALLENGE_MODE='read_only'):
                        self.assertEqual(PIXEL,call(photo,campus))
                        call(entry,campus,replay,expected=403)
                    self.assertEqual(before,counts())
                    self.assertEqual(1,c.execute('SELECT must_change_password FROM users WHERE id=?',(uid,)).fetchone()[0])
