"""Private per-exam explanations. No media under the public asset root."""
import hashlib
import json
import os
import shutil
import re
import subprocess
import tempfile
from html import escape
from pathlib import Path
from urllib.parse import quote

from .errors import InvalidRequest, PermissionDenied, ResourceNotFound
from .question_content import snapshot_content
from .question_seal import StudentSeal
from .repository import PhysicsRepository


def migrate(c):
    c.execute("""create table if not exists exam_video(
        snapshot_id text primary key, digest text not null, chapters text not null,
        published integer not null default 0, editor text not null)""")
    c.execute("""create table if not exists video_library(
        school_id text not null, series text not null, title text not null, number integer not null,
        question_ids text not null, digest text not null, chapters text not null,
        published integer not null, primary key(school_id,series,number))""")
    c.execute("""create table if not exists bank_video_link(
        question_id text primary key, series text not null, number integer not null)""")


def groups(repo, user, aid, *, seal=None):
    c = repo.conn
    student = user['role'] == 'student'
    if user['role'] not in ('teacher', 'admin', 'student'):
        raise PermissionDenied('无法访问讲解')
    a = repo.assessment_detail(user['id'], aid, 'view' if student else 'grade')
    if a['school_id'] != user['school_id'] or '高考' in a['title'] and '真题' in a['title']:
        raise PermissionDenied('该试卷未开放讲解')
    if student:
        if a['grading_status'] != 'published' or not c.execute(
            "select 1 from assessment_participants where student_id=? and assessment_id=? and status='present'",
            (user['id'], aid)).fetchone():
            raise PermissionDenied('讲解未开放')
        seal = seal or StudentSeal(c, user['school_id'])
    items = {}
    for row in c.execute("""select s.*, q.original_question_number, rev.group_id
            from question_version_snapshots s join questions q on q.id=s.question_id
            left join snapshot_content_bindings b on b.snapshot_id=s.id
            left join question_content_revisions rev on rev.id=b.revision_id
            where s.assessment_id=? order by s.position""", (aid,)):
        items.setdefault(row['group_id'] or row['id'], []).append(dict(row))
    result = {}
    for rows in items.values():
        first = rows[0]
        sid = first['id']
        media = c.execute('select * from exam_video where snapshot_id=?', (sid,)).fetchone()
        if student and (not media or not media['published'] or any(
                seal.blocks(r['question_id'], snapshot=r) for r in rows)):
            continue
        doc = {} if student else (snapshot_content(c, sid, user['school_id']) or {}).get('document') or {}
        result[sid] = dict(ids=[r['id'] for r in rows],
            number=str(doc.get('number') or first['original_question_number'] or first['position']),
            stem=str(doc.get('stem_md') or first['stem'])[:90], media=dict(media) if media else None)
    return a, result


def badge(aid, sid):
    return (' <a style="display:inline-block;background:#075e61;color:white;border-radius:20px;'
            'padding:6px 12px;text-decoration:none" href="videos?exam=%s&amp;q=%s">▶ 视频讲解</a>'
            % (quote(aid, safe=''), quote(sid, safe='')))


def inspect_video(path, *, dimensions=None):
    try:
        info = json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-f', 'mov',
            '-show_entries', 'stream=codec_name,codec_type,width,height:format=duration:chapter=start_time:chapter_tags=title',
            '-of', 'json', str(path)], timeout=25, stderr=subprocess.DEVNULL))
        duration = float(info['format']['duration'])
        streams = info['streams']
        videos = [s for s in streams if s['codec_type']=='video']
        if not (0 < duration <= 3600 and len(videos)==1 and videos[0]['codec_name']=='h264'
                and videos[0]['width']<=1920 and videos[0]['height']<=1080
                and [s['codec_name'] for s in streams if s['codec_type']=='audio']==['aac']):
            raise ValueError()
        chapters = []
        for ch in info['chapters']:
            t = float(ch['start_time'])
            title = ch['tags']['title'].strip()
            if not title or not 0 <= t < duration or chapters and t <= chapters[-1][0]:
                raise ValueError()
            chapters.append([t, title[:90]])
        if not 2 <= len(chapters) <= 100:
            raise ValueError()
        if dimensions is not None:
            dimensions.extend([videos[0]['width'], videos[0]['height']])
        return chapters
    except FileNotFoundError:
        raise InvalidRequest('服务器需要安装 ffprobe')
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        raise InvalidRequest('请上传含至少两个有标题小节的 H.264 / AAC MP4，最高 1080p')


def prepare_sections(source, root, key, chapters):
    """Remux once on upload so a cold seek need not fetch preceding minutes."""
    target = root / key
    if not shutil.which('ffmpeg') or target.exists():
        return
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp) / 'parts'
        folder.mkdir()
        for i, (start, _) in enumerate(chapters):
            end = ['-t', str(chapters[i+1][0]-start)] if i+1<len(chapters) else []
            try:
                subprocess.run(['ffmpeg','-v','error','-nostdin','-protocol_whitelist','file',
                    '-ss',str(start),'-f','mov','-i',str(source),*end,'-map','0:v:0','-map','0:a:0',
                    '-map_chapters','-1','-c','copy','-movflags','+faststart',str(folder/f'{i}.mp4')],
                    timeout=10, check=True, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                return
        if sum(p.stat().st_size for p in folder.iterdir()) <= 2 * Path(source).stat().st_size and not target.exists():
            folder.rename(target)


def playback_file(source, folder, quality):
    """Keep smaller originals bit-for-bit. Convert larger sources only once."""
    dimensions = []
    chapters = inspect_video(source, dimensions=dimensions)
    if quality == 'source' or not dimensions or (dimensions[0] <= 1280 and dimensions[1] <= 720):
        return source, chapters
    output = folder / '720.mp4'
    try:
        subprocess.run([
            'ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file',
            '-threads', '2', '-f', 'mov', '-i', str(source), '-map', '0:v:0',
            '-map', '0:a:0', '-map_chapters', '0', '-filter_threads', '1',
            '-vf', 'scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos',
            '-c:v', 'libx264', '-threads:v', '2', '-crf', '21', '-preset', 'fast',
            '-pix_fmt', 'yuv420p', '-force_key_frames', 'expr:gte(t,n_forced*2)',
            '-c:a', 'copy', '-movflags', '+faststart', str(output)],
            check=True, timeout=300, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise InvalidRequest('720p 转换失败，请检查 FFmpeg 或直接上传 720p 文件')
    if inspect_video(output) != chapters:
        raise InvalidRequest('转换后章节不一致，请直接上传 720p 文件')
    return output, chapters


def upload(h, root, quality='720'):
    if quality not in ('720', 'source'):
        raise InvalidRequest('清晰度选项无效')
    size = h.headers.get('Content-Length', '')
    if (not size.isdecimal() or not 0 < int(size) <= 48*1024*1024
            or h.headers.get('Content-Type') != 'video/mp4' or h.headers.get('Transfer-Encoding')):
        raise InvalidRequest('每题限 48 MB 的 MP4')
    root.mkdir(exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=root) as tmp, tempfile.NamedTemporaryFile(dir=tmp) as f:
        left = int(size)
        digest = hashlib.sha256()
        while left:
            buf = h.rfile.read(min(65536, left))
            if not buf:
                raise InvalidRequest('上传中断')
            f.write(buf)
            digest.update(buf)
            left -= len(buf)
        f.flush()
        source, chapters = playback_file(Path(f.name), Path(tmp), quality)
        if source != Path(f.name):
            digest = hashlib.sha256()
            with source.open('rb') as encoded:
                for chunk in iter(lambda: encoded.read(65536), b''):
                    digest.update(chunk)
        key = digest.hexdigest()
        if not (root / (key+".mp4")).exists():
            os.link(source, root / (key+".mp4"))
        prepare_sections(source, root, key, chapters)
        return key, json.dumps(chapters, ensure_ascii=False)


def stream(h, path):
    with path.open('rb') as f:
        size = path.stat().st_size
        start, end = 0, size-1
        value = h.headers.get('Range')
        if value:
            m = re.fullmatch(r'bytes=([0-9]{0,15})-([0-9]{0,15})', value)
            if m and m[1]:
                start, end = int(m[1]), min(end, int(m[2])) if m[2] else end
            elif m and m[2]:
                start = max(0, size-int(m[2]))
            else:
                start = size
            if start > end:
                h.send_response(416)
                h.send_header('Content-Range', 'bytes */%s' % size)
                h.send_header('Content-Length', '0')
                h.end_headers()
                return
        h.send_response(206 if value else 200)
        if value:
            h.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        h.send_header('Content-Type','video/mp4')
        h.send_header('Accept-Ranges','bytes')
        h.send_header('Cache-Control','private, no-store')
        h.send_header('X-Content-Type-Options','nosniff')
        h.send_header('Content-Length',str(end-start+1))
        h.end_headers()
        f.seek(start)
        try:
            while start <= end:
                buf = f.read(min(65536, end-start+1))
                if not buf:
                    break
                h.wfile.write(buf)
                start += len(buf)
        except (BrokenPipeError, ConnectionResetError):
            pass


def library_groups(c, user, aid, *, seal=None):
    """Only explicitly indexed videos, with live paper membership and seal checks."""
    school = user['school_id']
    if user['role'] not in ('student', 'teacher', 'admin'):
        raise PermissionDenied('无法访问讲解')
    seal = (seal or StudentSeal(c, school)) if user['role'] == 'student' else None
    result = {}
    title = ''
    for row in c.execute('''select * from video_library where school_id=? and series=?
                            order by number''', (school, aid)):
        ids = json.loads(row['question_ids'])
        if aid.startswith('bank:'):
            if not row['published']:
                continue
            if not ids or any(not c.execute('''select 1 from paper_questions pq
                    join questions q on q.id=pq.question_id join papers p on p.id=pq.paper_id
                    where p.id=? and p.school_id=? and q.school_id=? and q.id=?
                    and q.original_question_number=?''',
                    (aid[5:], school, school, q, str(row['number']))).fetchone()
                    or (seal and seal.blocks(q)) for q in ids):
                continue
        elif not aid.startswith('pending:') or user['role'] != 'admin':
            continue
        title = row['title']
        result[str(row['number'])] = dict(ids=ids, number=str(row['number']), stem='', media=dict(row))
    if not result:
        raise PermissionDenied('讲解未开放')
    return {'title': title}, result


def catalog(h, c, user):
    if user['role'] not in ('teacher', 'admin', 'student'):
        raise PermissionDenied('无法访问讲解')
    body = ['<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
            '<title>物理视频讲解</title><link rel="stylesheet" href="assets/exam-video.css">',
            '<header><a href="app">‹ 返回首页</a> 物理视频讲解</header><div style="padding:16px">']
    repo = PhysicsRepository(c)
    body.append('<h2>校内试卷</h2>')
    seal = StudentSeal(c, user['school_id']) if user['role'] == 'student' else None
    for row in c.execute("""select distinct a.id,a.title,a.created_at from assessment_sessions a
            join question_version_snapshots s on s.assessment_id=a.id join exam_video v on v.snapshot_id=s.id
            where a.school_id=? and v.published=1 order by a.created_at desc""", (user['school_id'],)):
        try:
            if links(repo, user, row['id'], seal=seal):
                body.append('<p><a href="videos?exam=%s">▶ %s</a></p>' %
                            (quote(row['id']), escape(row['title'])))
        except ResourceNotFound:
            continue
    body.append('<h2>高考真题</h2>')
    for row in c.execute('''select distinct series,title from video_library where school_id=?
                             order by series like 'pending:%',title desc''', (user['school_id'],)):
        if not row['series'].startswith('bank:') and user['role'] != 'admin':
            continue
        body.append('<p><a href="videos?exam=%s">▶ %s</a></p>' %
                    (quote(row['series']), escape(row['title'])))
    h._send_html(''.join(body)+'</div>')


def handle(h, c, user, params, post=False):
    if not user or user.get('must_change_password'):
        raise PermissionDenied('请重新登录')
    aid, sid, op = [(params.get(k) or [''])[0] for k in ('exam','q','op')]
    staff = user['role'] in ('teacher','admin')
    if post:
        h._require_same_origin()
        if not staff:
            raise PermissionDenied('仅教师可管理讲解')
    root = Path(h.db_path).resolve().parent / 'exam-videos'
    library = aid.startswith(('bank:', 'pending:'))
    if library:
        if post:
            raise PermissionDenied('只读讲解')
        a, items = library_groups(c, user, aid)
        staff = False
    elif not aid and not post and not op:
        return catalog(h, c, user)
    else:
        a, items = groups(PhysicsRepository(c), user, aid)
    if post or op:
        if sid not in items:
            raise PermissionDenied('讲解不可用')
        media = items[sid]['media']
        if not post:
            if op != 'play' or not media:
                raise PermissionDenied('讲解不可用')
            part = (params.get('part') or [''])[0]
            if part:
                if not re.fullmatch('[0-9]{1,2}',part) or int(part)>=len(json.loads(media['chapters'])):
                    raise InvalidRequest('小节不存在')
                path = root / media['digest'] / (part+'.mp4')
            else:
                path = root / (media['digest']+'.mp4')
            if not path.is_file():
                raise InvalidRequest('视频文件缺失')
            return stream(h, path)
        if op == 'upload':
            key, chapters = upload(h, root, (params.get('quality') or ['720'])[0])
            c.execute('insert or replace into exam_video values(?,?,?,0,?)',
                      (sid, key, chapters, user['id']))
        elif op in ('publish','hide') and media:
            if op=='publish' and a['grading_status']!='published':
                raise InvalidRequest('成绩发布后才能开放讲解')
            if not c.execute('update exam_video set published=?,editor=? where snapshot_id=? and digest=?',
                             (int(op=='publish'),user['id'],sid,(params.get('version') or [''])[0])).rowcount:
                raise InvalidRequest('视频已更换，请刷新核对')
        else:
            raise InvalidRequest('操作无效')
        c.commit()
        return h._send_json({'ok':True}, no_store=True)
    data = []
    for key, item in items.items():
        m = item['media']
        data.append(dict(id=key, number=item['number'], stem=item['stem'] if staff else '',
            parts=bool(m and (root/m['digest']).is_dir()),
            chapters=json.loads(m['chapters']) if m else [], published=bool(m and m['published']),
            version=m['digest'] if staff and m else ''))
    payload = json.dumps(dict(staff=staff, items=data, exam=aid, selected=sid)).replace('<',r'\u003c')
    back = 'videos' if library else 'exams?id='+quote(aid, safe='')
    h._send_html(f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>试卷讲解</title>
    <link rel="stylesheet" href="assets/exam-video.css"><body>
    <header><a href="{back}">‹ 返回</a><b>{escape(a['title'])}</b> · 视频讲解</header>
    <main><section><video controls playsinline preload="none"></video>
    <div id="speed"></div></section><aside><nav></nav><div id="manage"></div>
    <h3 id="title"></h3><div id="chapters"></div><p role="status"></p></aside></main>
    <script type="application/json" id="data">{payload}</script><script src="assets/exam-video.js"></script></body></html>''')


def links(repo, user, aid, *, seal=None):
    if not repo.conn.execute("""select 1 from exam_video v join question_version_snapshots s
            on s.id=v.snapshot_id where s.assessment_id=? and v.published=1 limit 1""", (aid,)).fetchone():
        return {}
    try:
        _, items = groups(repo, user, aid, seal=seal)
    except PermissionDenied:
        return {}
    return {i: badge(aid, key) for key, item in items.items() for i in item['ids']}
