"""Loopback regression with the built-in school, exam, and practice fixtures."""
import base64
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from highschoolphysics import db, learning
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer, seed_other_class
from tests.test_self_practice import SCHOOL, TEACHER, question, req


PIXEL = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC'
)
FIXTURE_ENV = {
    'HSP_SELF_PRACTICE_ENABLED': '1',
    'INTEGRATION_USER_KEYS': '*',
    'INTEGRATION_SCHOOL_ID': SCHOOL,
}


def prepare(c):
    repo = PhysicsRepository(c)
    repo.resolve_review_item(TEACHER, 'resp-1001-q2', 'C', '核对')
    repo.grade_assessment(TEACHER, 'assess-week-1', publish=True)
    seed_other_class(c)
    c.execute("UPDATE assessment_sessions SET status='已发布',grading_status='published' WHERE id='assess-week-2'")
    c.commit()
    learning.migrate(c)
    root = question(repo, stem='合成夹具甲 ![图](asset:seal-image)')
    sibling = question(repo, stem='合成夹具乙')
    unrelated = question(repo, stem='合成夹具丙')
    c.executemany("INSERT INTO original_papers(id,school_id,title,document_name) VALUES (?,?,'演示','演示')",
                  [(name, SCHOOL) for name in ('seal-paper', 'other-paper')])
    c.executemany("UPDATE questions SET original_paper_id=?,original_question_number='1' WHERE id=?",
                  [('seal-paper', root), ('seal-paper', sibling), ('other-paper', unrelated)])
    c.execute('INSERT INTO exam_assets(id,school_id,question_id,png) VALUES (?,?,?,?)',
              ('seal-image', SCHOOL, root, PIXEL))
    c.execute("INSERT INTO paper_questions(paper_id,question_id,position,points) VALUES ('paper-week-1',?,4,1)", (root,))
    c.commit()
    return root, sibling, unrelated


def open_session(server):
    mine = server.login('stu_1001', 'student123')[1]
    teacher = server.login('teacher_li', 'teacher123')[1]
    origin = 'http://%s:%s' % server.address
    os.environ['INTEGRATION_PUBLIC_ORIGIN'] = origin

    def request(path, body=None, cookie=mine):
        headers = {'Cookie': cookie, 'Origin': origin, 'Content-Type': 'application/json', 'X-Campus-Request': '1'}
        return server.request('GET' if body is None else 'POST', path,
                              json.dumps(body).encode() if body is not None else None, headers)

    return request, teacher


def practice_id(request, qid):
    status, _, raw = request('/api/learning/practice/next', req(question_id=qid))
    assert status == 200 and json.loads(raw)['state'] == 'open', (status, raw)
    return json.loads(raw)['trial']['trial_id']


class QuestionSealTests(unittest.TestCase):
    def test_paper_link_and_snapshot_protect_existing_trials_and_picture(self):
        with patch.dict(os.environ, FIXTURE_ENV), tempfile.TemporaryDirectory() as tmp:
            os.environ.pop('HSP_CHALLENGE_GRANTS_FILE', None)
            path = Path(tmp) / 'seal.sqlite3'
            with LivePhysicsServer(path) as server, closing(db.connect(path)) as c:
                root, sibling, unrelated = prepare(c)
                request, teacher = open_session(server)

                def bank():
                    status, _, body = request('/api/learning/bank')
                    self.assertEqual(200, status)
                    return body

                tid = practice_id(request, root)
                legacy_status, _, legacy_body = request('/api/learning/bank-start',
                                                       dict(question_id=sibling, request_key='legacy-seal'))
                self.assertEqual(200, legacy_status)
                legacy = json.loads(legacy_body)['result']['url'].split('=')[-1]
                self.assertEqual(200, request('/api/learning/bank-submit', dict(trial_id=legacy, answer='A'))[0])
                self.assertEqual(200, request('/api/learning/bank-solution', dict(trial_id=legacy))[0])
                exam = '/exams?id=assess-week-1'
                exam_stem = c.execute("SELECT stem FROM question_version_snapshots WHERE id='snap-q1'").fetchone()
                if not exam_stem:
                    exam_stem = c.execute("SELECT stem FROM question_version_snapshots "
                                          "WHERE question_id='q-newton-1' AND assessment_id='assess-week-1'").fetchone()
                exam_stem = exam_stem[0].encode()
                baseline = request(exam)[2]
                self.assertIn(exam_stem, baseline)
                self.assertIn('首次作答记录'.encode(), baseline)
                with patch.object(learning, 'enabled', return_value=False):
                    legacy_baseline = request(exam)[2]
                    self.assertIn(exam_stem, legacy_baseline)
                    self.assertIn('实际作答'.encode(), legacy_baseline)
                trial = '/api/learning/practice/trials/' + tid
                image = '/api/student-question-assets/seal-image?trial_id=' + tid
                original = '/app?original=trial&id=' + tid
                self.assertIn(sibling.encode(), bank())
                self.assertEqual(PIXEL, request(image)[2])
                self.assertEqual(200, request(trial + '/submit', req(options=['A']))[0])
                self.assertEqual(200, request(trial + '/reveal', req())[0])
                self.assertEqual(200, request(original)[0])
                wrong_url = '/api/student/wrongs?view=all'
                before_wrongs = json.loads(request(wrong_url)[2])['result']
                self.assertGreater(before_wrongs['total'], 0)
                wrong_ids = [r[0] for r in c.execute("SELECT id FROM wrong_questions WHERE student_id='stu-1001'")]
                c.execute("UPDATE assessment_sessions SET status='待复核' WHERE id='assess-week-2'")
                c.commit()
                for mode in ('off', 'pilot', 'read_only', ''):
                    with self.subTest(mode=mode), patch.dict(os.environ, HSP_CHALLENGE_MODE=mode):
                        blocked = bank()
                        for qid in (root, sibling, 'q-newton-1'):
                            self.assertNotIn(qid.encode(), blocked)
                        self.assertIn(unrelated.encode(), blocked)
                        self.assertEqual(410, request(trial)[0])
                        self.assertEqual(410, request(trial + '/submit', req(options=['A']))[0])
                        self.assertEqual(410, request(trial + '/reveal', req())[0])
                        self.assertEqual(404, request(image)[0])
                        self.assertEqual(404, request(original)[0])
                        self.assertEqual(404, request('/api/learning/bank-solution', dict(trial_id=legacy))[0])
                        status, _, teacher_body = request('/api/question-bank/question?id=' + root, cookie=teacher)
                        self.assertEqual(200, status)
                        self.assertIn(root.encode(), teacher_body)
                        status, _, exam_body = request(exam)
                        self.assertEqual(200, status)
                        self.assertNotIn(exam_stem, exam_body)
                        self.assertEqual(baseline.count(b'data-outcome='), exam_body.count(b'data-outcome='))
                        self.assertEqual(baseline.count(b'<th scope="col">'), exam_body.count(b'<th scope="col">'))
                        for secret in (b'data-exam-question', b'assessment-question-details',
                                       '首次作答记录'.encode(), '标准答案'.encode(), b'exam-media?id='):
                            self.assertNotIn(secret, exam_body)
                wrong_html = request('/app?module=wrong&view=all')[2]
                wrong_page = json.loads(request(wrong_url)[2])['result']
                self.assertEqual(before_wrongs['total'], wrong_page['total'])
                self.assertEqual(before_wrongs['total'], wrong_html.count(b'data-wrong-sealed'))
                self.assertEqual(before_wrongs['total'], wrong_page['html'].count('data-wrong-sealed'))
                for secret in ('app?practice=', 'app?original=', 'exam-media?', 'campus-actions', '查看、诊断与重做'):
                    self.assertNotIn(secret, wrong_page['html'])
                for wid in wrong_ids:
                    self.assertIn(request('/app?practice='+wid)[0], (403,404))
                    self.assertIn(request('/app?original=wrong&id='+wid)[0], (403,404))
                self.assertEqual(0, json.loads(request(wrong_url+'&search=fixture')[2])['result']['total'])
                with patch.object(learning, 'enabled', return_value=False):
                    status, _, sealed_legacy = request(exam)
                    self.assertEqual(200, status)
                    self.assertEqual(legacy_baseline.count(b'class="exam-question"'),
                                     sealed_legacy.count(b'class="exam-question"'))
                    self.assertEqual(baseline.count(b'data-outcome='), sealed_legacy.count(b'data-outcome='))
                    self.assertIn('我的得分'.encode(), sealed_legacy)
                    self.assertIn(' 分</p>'.encode(), sealed_legacy)
                    for secret in (exam_stem, '实际作答'.encode(), '标准答案'.encode(), b'exam-media?id='):
                        self.assertNotIn(secret, sealed_legacy)
                self.assertEqual('A', c.execute('SELECT answer FROM student_bank_trials WHERE id=?',
                                                (tid,)).fetchone()[0])
                c.execute("UPDATE assessment_sessions SET paper_id=NULL WHERE id='assess-week-2'")
                c.commit()
                self.assertIn(root.encode(), bank())
                self.assertNotIn(b'q-newton-1', bank())
                self.assertEqual(200, request(trial)[0])
                self.assertEqual(200, request(image)[0])
                c.execute("UPDATE assessment_sessions SET status='已归档',grading_status='published',"
                          "paper_id='paper-week-1' WHERE id='assess-week-2'")
                c.commit()
                self.assertIn(root.encode(), bank())
