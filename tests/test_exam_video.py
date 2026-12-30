import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from highschoolphysics import learning, exam_video
from highschoolphysics.db import connect
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer


class ExamVideoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)/'demo.sqlite3'
        self.server = LivePhysicsServer(path)
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        self.c = connect(path)
        self.addCleanup(self.c.close)
        repo = PhysicsRepository(self.c)
        repo.resolve_review_item('user-teacher-li','resp-1001-q2','C','核对')
        self.aid = 'assess-week-1'
        repo.grade_assessment('user-teacher-li', self.aid, publish=True)
        learning.migrate(self.c)
        self.c.commit()
        self.sid = self.c.execute('select id from question_version_snapshots where assessment_id=? order by position',(self.aid,)).fetchone()[0]
        self.path = '/videos?'+urlencode(dict(exam=self.aid,q=self.sid))
        self.teacher = self.server.login('teacher_li','teacher123')[1]
        self.student = self.server.login('stu_1001','student123')[1]
        self.origin = 'http://%s:%s'%self.server.address

    def request(self, op='', body=None, cookie=None, **extra):
        return self.server.request('GET' if body is None else 'POST',self.path+'&op='+op,body,
            {'Cookie':cookie or self.student,'Origin':self.origin,'Content-Type':'video/mp4',**extra})

    def test_playback_quality(self):
        src = Path('input.mp4')
        sections = [[0,'读题'],[4,'分析']]
        for size, quality, convert in [
            ((1920,1080),'720',True), ((1280,720),'720',False),
            ((960,540),'720',False), ((1920,1080),'source',False)
        ]:
            def probe(path, *, dimensions=None):
                if dimensions is not None:
                    dimensions.extend(size)
                return sections
            with self.subTest(size=size,quality=quality), patch.object(
                    exam_video,'inspect_video',side_effect=probe), patch.object(
                    exam_video.subprocess,'run') as run:
                result = exam_video.playback_file(src,Path('.'),quality)
                self.assertEqual(result,(Path('720.mp4') if convert else src,sections))
                self.assertEqual(run.call_count,int(convert))
                if convert:
                    self.assertIn('scale=1280:720', ' '.join(run.call_args.args[0]))
        self.assertEqual(self.request('upload&quality=bad',b'x',self.teacher)[0],400)

    def test_video(self):
        data = b'0123456789'
        action = 'publish&version='+hashlib.sha256(data).hexdigest()
        with patch.object(exam_video,'prepare_sections'), patch.object(exam_video,'inspect_video',return_value=[[0,'开头'],[4,'分步分析']]):
            self.assertEqual(self.request('upload',data)[0],403)
            res = self.request('upload',data,self.teacher)
            self.assertEqual(res[0],200,res)
        self.assertEqual(self.request('play')[0],200)
        self.assertIn(b'"chapters": [[',self.request()[2])
        self.assertEqual(self.request(action,b'',self.teacher)[0],200)
        self.assertEqual(self.request('play',Range='bytes=2-5')[::2],(206,b'2345'))
        self.assertEqual(self.request('play',Range='bytes=-3')[::2],(206,b'789'))
        self.assertEqual(self.request('play',Range='bytes=10-')[0],416)
        self.assertIn('视频讲解'.encode(),self.server.request('GET','/exams?id='+self.aid,headers={'Cookie':self.student})[2])
        with patch('highschoolphysics.question_seal.StudentSeal.blocks',return_value=True):
            self.assertEqual(self.request('play')[0],200)
        self.assertEqual(self.request(action.replace('publish','hide'),b'',self.teacher)[0],200)
        self.assertEqual(self.request('play')[0],403)

    def test_denials(self):
        self.assertEqual(self.request('upload',b'bad',self.teacher,Origin='https://invalid.example')[0],403)
        self.assertEqual(self.request('upload',b'bad',self.teacher)[0],400)
        self.c.execute("update assessment_sessions set grading_status='not_started' where id=?",(self.aid,))
        self.c.commit()
        self.assertEqual(self.request()[0],403)
        with patch.object(exam_video,'prepare_sections'), patch.object(exam_video,'inspect_video',return_value=[[0,'一'],[1,'二']]):
            self.assertEqual(self.request('upload',b'draft',self.teacher)[0],200)
        self.assertEqual(self.request('publish&version='+hashlib.sha256(b'draft').hexdigest(),b'',self.teacher)[0],200)
        self.c.execute("delete from assessment_participants where assessment_id=?", (self.aid,))
        self.c.commit()
        self.assertEqual(self.request('play')[0],200)
        self.assertEqual(self.server.request('GET','/exams?id='+self.aid,headers={'Cookie':self.student})[0],403)
        with self.assertRaises(exam_video.PermissionDenied):
            exam_video.groups(PhysicsRepository(self.c),dict(role='student',school_id='other'),self.aid)

    def test_title_does_not_determine_access(self):
        self.c.execute("update assessment_sessions set title='2025 年高考物理真题' where id=?",(self.aid,))
        self.c.commit()
        self.assertEqual(self.request(cookie=self.teacher)[0],200)

    def test_library_access_and_seal(self):
        import json
        school, paper, qid = self.c.execute("""select a.school_id,a.paper_id,s.question_id
              from assessment_sessions a join question_version_snapshots s on a.id=s.assessment_id
              where s.id=?""",(self.sid,)).fetchone()
        self.c.execute("update questions set original_question_number='1' where id=?", (qid,))
        series = 'bank:'+paper
        for key in [series,'pending:trial']:
            self.c.execute("insert into video_library values(?,?,?,?,?,?,?,?)",
                (school,key,'测试卷',1,json.dumps([qid]),'b'*64,'[[0,"读题"],[2,"推导"]]',1))
        self.c.commit()
        self.path='/videos?exam='+series+'&q=1'
        self.assertIn(json.dumps('推导').encode(),self.request()[2])
        self.assertEqual(self.request('publish',b'',self.teacher)[0],403)
        with patch('highschoolphysics.question_seal.StudentSeal.blocks',return_value=True):
            self.assertEqual(self.request()[0],200)
        self.c.execute("update video_library set published=0 where series=?", (series,))
        self.c.commit()
        self.assertEqual(self.request()[0],403)
        self.path='/videos?exam=pending:trial&q=1'
        self.assertEqual(self.request()[0],403)
        self.assertEqual(self.request(cookie=self.teacher)[0],403)

    def test_uploaded_paper_without_exam(self):
        school = self.c.execute("select school_id from assessment_sessions where id=?", (self.aid,)).fetchone()[0]
        root = Path(self.c.execute('pragma database_list').fetchone()[2]).parent/'exam-videos'
        d = 'd'*64
        (root/d).mkdir(parents=True)
        (root/(d+'.pdf')).write_bytes(b'%PDF')
        (root/d/'1.jpg').write_bytes(b'page')
        (root/(d+'.mp4')).write_bytes(b'movie')
        self.c.execute("insert into video_paper values(?,?,?,?,?)",(school,'paper:test',d,None,'[[1]]'))
        self.c.execute("insert into video_library values(?,?,?,?,?,?,?,?)",
                (school,'paper:test','试卷',1,'[]',d,'[[0,"题目"],[2,"推导"]]',1))
        self.c.commit()
        self.path='/videos?exam=paper:test&q=1'
        self.assertEqual(self.request('play')[2],b'movie')
        self.assertEqual(self.request('pdf')[2],b'%PDF')
        self.assertIn(b'page=1',self.request('paper')[2])
        self.assertEqual(self.request('page&page=1')[2],b'page')
        self.assertEqual(self.request('page&page=2')[0],400)
        self.assertEqual(self.request('pdf',cookie='no-session')[0],403)
