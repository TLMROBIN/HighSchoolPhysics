"""Student reports about the exact question unit rendered on a page."""
import hashlib
import hmac
import html
import json
import secrets
from urllib.parse import quote

from .errors import InvalidRequest, PermissionDenied

REASONS = {
    'missing_image': '图片缺失',
    'formula': '公式渲染错误',
    'stem': '题干文本错误/缺失',
    'other': '其他',
}
SOURCES = {
    'bank': '公共题库',
    'trial': '题库试做',
    'personal_wrong': '错题本（题库）',
    'assessment': '已发布测评',
    'exam_wrong': '错题本（测评）',
    'legacy_wrong': '错题本（旧版）',
    'study_sheet': '错题学习单',
    'diagnosis': '错题诊断',
}
TRIAL_SOURCES = {'trial', 'personal_wrong'}
SNAPSHOT_SOURCES = {'assessment', 'exam_wrong', 'study_sheet'}
# Unicode White_Space. Keep this in sync with question-reports.js.
WHITESPACE = '\u0009\u000a\u000b\u000c\u000d\u0020\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000'


def migrate(conn):
    with conn:
        conn.execute('begin immediate')
        conn.execute("""create table if not exists question_report_config (
            id integer primary key check(id=1),
            signing_key blob not null
        )""")
        conn.execute('insert or ignore into question_report_config values(1,?)', (secrets.token_bytes(32),))
        conn.execute("""create table if not exists student_question_reports (
            id integer primary key,
            school_id text not null,
            student_id text not null,
            question_id text not null,
            source text not null,
            context_id text not null,
            assessment_id text not null default '',
            snapshot_id text not null default '',
            question_version integer,
            revision_id text not null default '',
            child_key text not null default '',
            question_label text not null default '',
            category text not null,
            detail text not null,
            fingerprint text not null unique,
            diagnostic_display_json text not null default '',
            created_at text not null default current_timestamp
        )""")
        columns = {row['name'] for row in conn.execute('pragma table_info(student_question_reports)')}
        if 'diagnostic_display_json' not in columns:
            conn.execute("alter table student_question_reports add column diagnostic_display_json text not null default ''")
        conn.execute("""create index if not exists student_question_reports_school
                        on student_question_reports(school_id,id desc)""")


def _signature(conn, user, body):
    # The browser receives a signed description, so it cannot change the source,
    # question, or version. Bind it to the authenticated student and school.
    owner = json.dumps([user['school_id'], user['id']], separators=(',', ':'))
    key = conn.execute('select signing_key from question_report_config where id=1').fetchone()[0]
    return hmac.digest(key, (owner + '\n' + body).encode(errors='surrogatepass'), 'sha256').hex()


def revision_units(conn, school_id, revision):
    return conn.execute("""select b.child_key,b.question_id from question_content_bindings b
        join question_content_revisions r on r.group_id=b.group_id
        join questions q on q.id=b.question_id
        where r.id=? and q.school_id=?""", (revision, school_id)).fetchall()


def button(conn, user, source, question_id, version, *, revision='', child='', label='',
           context='', snapshot='', assessment='', visible_question_id='', diagnostic_display=None):
    if user['role'] != 'student':
        return ''
    values = [source, question_id, version, revision or '', child or '', label or '',
              context or '', snapshot or '', assessment or '', visible_question_id or question_id]
    if diagnostic_display is not None:
        values.append(diagnostic_display)
    body = json.dumps(values, separators=(',', ':'), ensure_ascii=diagnostic_display is None)
    token = _signature(conn, user, body) + '.' + body
    return ('<button type="button" class="secondary question-report-button" '
            'data-question-report="%s" aria-label="%s">题目报错</button>') % (
                html.escape(token, quote=True), html.escape('题目报错 ' + (label or '本题'), quote=True))


def _authorize(conn, user, source, qid, context, snapshot, assessment, visible_question_id):
    student, school = user['id'], user['school_id']
    if source == 'bank':
        from .self_practice import blocked
        if blocked(conn,qid,school):raise PermissionDenied('当前无法访问这道题')
        row = conn.execute('select 1 from questions where id=? and school_id=?', (qid, school)).fetchone()
    elif source in TRIAL_SOURCES:
        from .student_learning import owned_trial
        trial = owned_trial(conn, user, context)
        if trial['source'] in ('self','studyagent','edusimu') and (trial['question_id']!=qid or trial['skipped_at_ms'] is not None):
            raise PermissionDenied('无权提交此题反馈')
        if source == 'trial':
            return
        row = conn.execute("""select 1 from student_personal_wrongs
                              where trial_id=? and student_id=?""", (trial['id'], student)).fetchone()
    elif source in SNAPSHOT_SOURCES or source == 'legacy_wrong':
        row = conn.execute("""select 1 from question_version_snapshots s
            join assessment_sessions a on a.id=s.assessment_id
            join assessment_participants p on p.assessment_id=a.id
            join questions q on q.id=? and q.school_id=a.school_id
            where s.id=? and s.question_id=? and a.id=? and a.school_id=?
              and a.grading_status='published' and p.student_id=? and p.status='present'""",
                           (qid, snapshot, visible_question_id, assessment, school, student)).fetchone()
        if row and source != 'assessment':
            active = '' if source == 'legacy_wrong' else ' and is_active=1'
            row = conn.execute("""select 1 from wrong_questions
                where id=? and student_id=? and assessment_id=?""" + active,
                               (context, student, assessment)).fetchone()
    else:
        row = None
    if row is None:
        raise PermissionDenied('当前无法访问这道题')


def _authorize_diagnostic(conn, user, qid, context, snapshot, assessment, display):
    from .repository import PhysicsRepository
    from .student_learning import group_for

    session = conn.execute("""select wrong_id from diagnostic_sessions
        where id=? and school_id=? and student_id=? and question_id=?""",
        (context, user['school_id'], user['id'], qid)).fetchone()
    if not session:
        raise PermissionDenied('当前无法访问这道诊断题')
    group = group_for(PhysicsRepository(conn), user, session['wrong_id'])
    wrong = next((w for w in group['members'] if w['question_id'] == qid), None)
    if wrong and wrong['personal'] and wrong['trial_id'] == display['trial_id']:
        _authorize(conn, user, 'personal_wrong', qid, wrong['trial_id'], '', '', qid)
    elif wrong and not wrong['personal'] and wrong['snapshot']['id'] == snapshot:
        _authorize(conn, user, 'exam_wrong', qid, wrong['id'], snapshot, assessment, qid)
    else:
        raise PermissionDenied('当前无法访问这道诊断题')


def submit(conn, user, payload):
    if user['role'] != 'student' or user.get('status', 'active') != 'active':
        raise PermissionDenied('仅学生可提交题目报错')
    if not isinstance(payload, dict):
        raise InvalidRequest('请求必须为 JSON 对象')
    category, detail = payload.get('category'), payload.get('detail', '')
    if not isinstance(category, str) or category not in REASONS or not isinstance(detail, str):
        raise InvalidRequest('请选择有效的报错原因')
    detail = detail.strip(WHITESPACE)
    if category == 'other':
        if not 1 <= len(detail) <= 20 or any(0xD800 <= ord(char) <= 0xDFFF for char in detail):
            raise InvalidRequest('请填写 1–20 字')
    elif detail:
        raise InvalidRequest('仅「其他」可填写说明')

    token = payload.get('ticket')
    if not isinstance(token, str):
        raise InvalidRequest('请从题目打开报错')
    signature, separator, body = token.partition('.')
    if not separator or not hmac.compare_digest(signature.encode(errors='surrogatepass'), _signature(conn, user, body).encode()):
        raise PermissionDenied('报错入口已失效，请刷新题目后重试')
    source, qid, version, revision, child, label, context, snapshot, assessment, visible_question_id, *extra = json.loads(body)
    display = extra[0] if extra else None
    # Omit the label and transient wrong-card anchor from the idempotency key.
    # A revision correction or a different frozen trial remains distinct.
    identity = [
        user['id'], user['school_id'], source, qid, version, revision, child,
        context if source in TRIAL_SOURCES else '', snapshot, category, detail,
    ]
    if display is not None:
        identity.extend((context, display))
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    with conn:
        conn.execute('begin immediate')
        if source == 'diagnosis':
            _authorize_diagnostic(conn, user, qid, context, snapshot, assessment, display)
        else:
            _authorize(conn, user, source, qid, context, snapshot, assessment, visible_question_id)
        conn.execute("""insert into student_question_reports
            (school_id,student_id,question_id,source,context_id,assessment_id,snapshot_id,
             question_version,revision_id,child_key,question_label,category,detail,fingerprint,diagnostic_display_json)
            values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) on conflict(fingerprint) do nothing""",
                     (user['school_id'], user['id'], qid, source, context, assessment, snapshot,
                      version, revision, child, label, category, detail, fingerprint,
                      json.dumps(display, ensure_ascii=False) if display is not None else ''))
    return {'ok': True}


def staff_page(repo, user, before=None, question_id='', base_path=''):
    from . import question_bank
    from .teacher_workspace import navigation

    question_bank.staff(user)
    esc = lambda value: html.escape(str(value if value is not None else ''))
    assessments = {a['id']: a['title'] for a in repo.assessment_overview(user['id'])}
    limit = min(int(before), 2**63-1) if before else 2**63-1
    rows = repo.conn.execute("""select r.*,s.position from student_question_reports r
        left join question_version_snapshots s on s.id=r.snapshot_id
        where r.school_id=? and r.id<?
          and (r.assessment_id='' or r.assessment_id in (select value from json_each(?)))
        order by r.id desc limit 51""",
                             (user['school_id'], limit, json.dumps(list(assessments)))).fetchall()
    body = ['<section class="panel learning"><h1>学生题目报错</h1>', navigation('bank'),
            '<p><a href="/question-bank">返回题库管理</a></p>']
    if question_id:
        question = question_bank.detail(repo, user, question_id, base_path)
        body += ['<h2>当前题库题目</h2><p>题目 ID <code>', esc(question_id), '</code></p>', question['html']]
    if not rows:
        body.append('<p>当前没有题目报错。</p>')
    for row in rows[:50]:
        if row['assessment_id'] and row['source'] != 'legacy_wrong':
            url = '/exams?id=%s#exam-question-%s' % (quote(row['assessment_id']), row['position'])
            title = assessments.get(row['assessment_id'], '查看测评') + ' · 作答序号 ' + str(row['position'])
        else:
            url = '/question-bank/reports?question_id=' + quote(row['question_id'])
            title = '查看当前题库题目'
        display = json.loads(row['diagnostic_display_json']) if row['diagnostic_display_json'] else {}
        diagnostic = ''
        if display:
            diagnostic = '<details><summary>查看学生当时看到的诊断题面</summary><p>%s</p><ol>%s</ol></details>' % (
                esc(display['prompt']), ''.join('<li>%s</li>' % esc(option) for option in display['options']))
        body.append('<article><h2>%s · %s</h2><p>%s %s</p><p><a href="%s">%s</a> · %s</p>'
                    '<p>题目 <code>%s</code> · 版本 %s%s%s%s</p>%s</article>' % (
                        esc(REASONS[row['category']]), esc(SOURCES[row['source']]),
                        esc(row['question_label']), esc(row['detail']), esc(url), esc(title), esc(row['created_at']),
                        esc(row['question_id']), esc(row['question_version'] if row['question_version'] is not None else '见内容修订'),
                        ' · 内容修订 <code>%s</code>' % esc(row['revision_id']) if row['revision_id'] else '',
                        ' · 快照 <code>%s</code>' % esc(row['snapshot_id']) if row['snapshot_id'] else '',
                        ' · 冻结试做 <code>%s</code>' % esc(display.get('trial_id') or row['context_id'])
                        if display.get('trial_id') or row['source'] in TRIAL_SOURCES else '',
                        diagnostic))
    if len(rows) > 50:
        body.append('<p><a href="/question-bank/reports?before=%d">更早的报错</a></p>' % rows[49]['id'])
    return ''.join(body) + '</section>'


def dialog_html():
    choices = ''.join('<option value="%s">%s</option>' % item for item in REASONS.items())
    return ('''<dialog id="question-report-dialog" aria-labelledby="question-report-title">
      <h2 id="question-report-title">题目报错</h2>
      <form method="post" action="/api/student/question-reports">
        <label>原因<select name="category" required autofocus>
          <option value="">请选择</option>%s</select></label>
        <div data-report-other hidden><label>说明（1–20 字）
          <input name="detail" aria-describedby="question-report-count" disabled></label>
          <small id="question-report-count" data-report-count></small>
        </div>
        <p role="status"></p>
        <button type="submit" disabled>提交报错</button>
        <button type="button" class="secondary" data-report-cancel>取消</button>
      </form>
    </dialog><script defer src="/assets/question-reports.js?v=1"></script>''' % choices)
