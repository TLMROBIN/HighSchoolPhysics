"""Outcome-only classroom workflow. Scores are not learning evidence."""
import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from .errors import InvalidRequest, PermissionDenied, ResourceNotFound, StateConflict
from .repository import loads, dumps
from .question_content import render_snapshot_content, render_snapshot_solution, snapshot_content

LABELS = {'correct':'本次正确','wrong':'需再练','blank':'空白','pending':'待教师确认'}
TZ = ZoneInfo('Asia/Shanghai')
DEFAULT_INTERVALS = (1, 3, 7, 14, 30)
DEFAULT_CHOICE_LIMIT = 5
DEFAULT_MAJOR_LIMIT = 1
DEFAULT_RESET_ON_WRONG = False


def parse_review_intervals(raw):
    if isinstance(raw, (list, tuple)):
        tokens = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str):
        tokens = [t for t in re.split(r'[\s,，、;；\->→]+', raw.strip()) if t]
    else:
        raise InvalidRequest('复习间隔格式无效，请使用逗号分隔的天数（如 1,3,7,14,30）')
    if not tokens or len(tokens) > 10:
        raise InvalidRequest('复习次数应在 1—10 次之间（例如 1,3,7,14,30）')
    values = []
    for tok in tokens:
        if not re.fullmatch(r'\d+', tok):
            raise InvalidRequest('复习间隔必须是正整数天数（例如 1,3,7,14,30）')
        v = int(tok)
        if not 1 <= v <= 180:
            raise InvalidRequest('每次复习间隔天数应在 1—180 天之间')
        values.append(v)
    return values


def class_policy(conn, class_id=None):
    default = {
        'daily_choice_limit': DEFAULT_CHOICE_LIMIT,
        'daily_major_limit': DEFAULT_MAJOR_LIMIT,
        'intervals': list(DEFAULT_INTERVALS),
        'target_count': len(DEFAULT_INTERVALS),
        'reset_on_wrong': DEFAULT_RESET_ON_WRONG,
    }
    if not class_id:
        return default
    try:
        row = conn.execute('select * from learning_settings where class_id=?', (class_id,)).fetchone()
    except sqlite3.OperationalError:
        return default
    if not row:
        return default
    keys = row.keys()
    choice_limit = (
        row['daily_choice_limit']
        if 'daily_choice_limit' in keys and row['daily_choice_limit'] is not None
        else row['daily_limit']
    )
    major_limit = (
        row['daily_major_limit']
        if 'daily_major_limit' in keys and row['daily_major_limit'] is not None
        else DEFAULT_MAJOR_LIMIT
    )
    raw_intervals = loads(row['review_intervals_json'], None) if 'review_intervals_json' in keys else None
    try:
        intervals = parse_review_intervals(raw_intervals) if raw_intervals else list(DEFAULT_INTERVALS)
    except InvalidRequest:
        intervals = list(DEFAULT_INTERVALS)
    reset_on_wrong = bool(row['reset_on_wrong']) if 'reset_on_wrong' in keys else DEFAULT_RESET_ON_WRONG
    return {
        'daily_choice_limit': max(1, min(30, int(choice_limit or DEFAULT_CHOICE_LIMIT))),
        'daily_major_limit': max(1, min(10, int(major_limit or DEFAULT_MAJOR_LIMIT))),
        'intervals': intervals,
        'target_count': len(intervals),
        'reset_on_wrong': reset_on_wrong,
    }


def student_policy(conn, student_id):
    row = conn.execute('select class_id from users where id=?', (student_id,)).fetchone()
    return class_policy(conn, row['class_id'] if row else None)

def now():
    return datetime.now(timezone.utc).isoformat()

def instant(value):
    dt = datetime.fromisoformat(value.replace('Z','+00:00'))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

def day(value):
    return instant(value).astimezone(TZ).date()

def enabled(conn):
    return bool(conn.execute("select 1 from sqlite_master where name='learning_state'").fetchone())

def migrate(conn):
    if conn.execute("select 1 from sqlite_master where name='learning_state'").fetchone():
        from .response_workflow import migrate as migrate_evidence
        migrate_evidence(conn)
        from .student_learning import migrate as migrate_student
        migrate_student(conn)
        return
    # Keep a private, reversible pre-migration archive; never overwrite one.
    path = conn.execute('pragma database_list').fetchone()[2]
    if path:
        from pathlib import Path
        backup = Path(path).with_name('pre-outcome-' + uuid.uuid4().hex[:8] + '.sqlite3')
        with sqlite3.connect(str(backup)) as target: conn.backup(target)
        backup.chmod(0o600)
    conn.commit()
    conn.execute('pragma foreign_keys=off')
    try:
        conn.execute('begin immediate')
        schema = conn.execute("select sql from sqlite_master where name='wrong_questions'").fetchone()[0]
        schema = re.sub(r'CREATE TABLE (?:IF NOT EXISTS )?["`]?wrong_questions["`]?', 'CREATE TABLE wrong_questions_new', schema, flags=re.I)
        schema = re.sub(r'\b(score|max_score) integer not null', r'\1 integer', schema, flags=re.I)
        indexes = [r[0] for r in conn.execute("select sql from sqlite_master where tbl_name='wrong_questions' and type='index' and sql is not null")]
        conn.execute(schema)
        conn.execute('insert into wrong_questions_new select * from wrong_questions')
        conn.execute('drop table wrong_questions')
        conn.execute('alter table wrong_questions_new rename to wrong_questions')
        for sql in indexes: conn.execute(sql)
        for table in ('student_responses','redo_attempts'):
            conn.execute("alter table %s add column outcome text not null default 'pending'" % table)
            conn.execute("update %s set outcome=case when score is null then 'pending' when trim(coalesce(%s,''))='' then 'blank' when score=max_score then 'correct' else 'wrong' end" % (table,'final_answer' if table=='student_responses' else 'answer'))
        conn.execute("alter table student_responses add column initial_answer text")
        conn.execute("update student_responses set initial_answer=coalesce(final_answer,raw_answer,'')")
        conn.execute("alter table redo_attempts add column purpose text not null default 'legacy'")
        conn.execute("alter table redo_attempts add column request_key text")
        conn.execute('create unique index redo_request_key on redo_attempts(student_id,request_key) where request_key is not null')
        conn.execute('create table learning_views(student_id text, question_id text, viewed_at text, primary key(student_id,question_id))')
        conn.execute("create table learning_settings(class_id text primary key, daily_limit integer not null default 5, daily_choice_limit integer not null default 5, daily_major_limit integer not null default 1, review_intervals_json text not null default '[1,3,7,14,30]', reset_on_wrong integer not null default 0)")
        for table in ('student_responses','redo_attempts','wrong_questions'):
            conn.execute('update %s set score=null,max_score=null' % table)
        conn.execute("update student_responses set confirmed_score=null,score_reason=''")
        # Remove numeric grading metadata from active stores; retain original private archive.
        for table,cols in (('assessment_sessions',['full_score']),('paper_questions',['points']),('question_version_snapshots',['points'])):
            for col in cols: conn.execute('update %s set %s=0' % (table,col))
        for table,col in (('question_version_snapshots','grading_rule_json'),('question_version_snapshots','answer_json'),('questions','answer_json')):
            for row in conn.execute('select rowid,%s from %s' % (col,table)).fetchall():
                value=loads(row[1],{})
                if isinstance(value,dict):
                    for key in ('points','partial_points','score','max_score'): value.pop(key,None)
                    conn.execute('update %s set %s=? where rowid=?' % (table,col),(dumps(value),row[0]))
        conn.execute('delete from exam_upload_chunks')
        for row in conn.execute('select id,title from assessment_sessions').fetchall():
            title=re.sub(r'[（(]\s*\d+(?:\.\d+)?分范围\s*[）)]','',row['title']).strip()
            conn.execute('update assessment_sessions set title=? where id=?',(title,row['id']))

        for row in conn.execute('select rowid,result_json from exam_imports').fetchall():
            value=loads(row[1],{})
            def clean(v):
                if isinstance(v,dict): return {k:clean(x) for k,x in v.items() if k not in ('score','max_score','full_score','average','confirmed_score')}
                if isinstance(v,list): return [clean(x) for x in v]
                return v
            conn.execute('update exam_imports set result_json=? where rowid=?',(dumps(clean(value)),row[0]))
        conn.execute("create trigger immutable_first_answer before update of initial_answer on student_responses when (select grading_status from assessment_sessions where id=old.assessment_id)='published' and new.initial_answer is not old.initial_answer begin select raise(abort,'Published first answers are immutable'); end")
        conn.execute('create table learning_state(version integer, migrated_at text)')
        conn.execute('insert into learning_state values(1,?)',(now(),))
        if conn.execute('pragma foreign_key_check').fetchall(): raise RuntimeError('Outcome migration foreign-key check failed')
        conn.commit()
    except Exception:
        conn.rollback(); raise
    finally: conn.execute('pragma foreign_keys=on')
    from .response_workflow import migrate as migrate_evidence
    migrate_evidence(conn)
    from .student_learning import migrate as migrate_student
    migrate_student(conn)

def check(rule, answer):
    from .outcomes import decide
    return decide(rule, answer)['outcome']

def outcome_for_snapshot(conn, snapshot_row, school_id, answer):
    from .response_workflow import snapshot_decision
    return snapshot_decision(conn,snapshot_row,school_id,answer)['outcome']

def progress_feedback_message(before, after, outcome, purpose, *, reset_on_wrong=False, replay=False):
    if outcome == 'pending':
        return '已提交，等待教师确认结果。'
    if purpose == 'learn':
        return '本次重做已记为今日练习，不增加巩固次数。下次复习时，请先独立作答。'
    if outcome in ('wrong', 'blank'):
        if after.get('manually_mastered'):
            return '本次做错了；如需重新纳入复习计划，可点击「恢复为待掌握」。'
        retry = '下次重练到期日为 %s，可在「今日任务」或错题本重练。' % after['due']
        if after['count'] > 0 and not reset_on_wrong:
            return '本次做错了：已保留之前的 %s 次做对记录。%s' % (after['count'], retry)
        return '本次做错了。' + retry
    if after.get('manually_mastered'):
        return '本次做对，已计入今日练习记录。'
    if after.get('auto_mastered'):
        return '恭喜！累计独立做对 %s / %s 次，本题已自动标记为「已掌握」。' % (after['count'], after['target'])
    if replay or after['count'] > before['count']:
        return '本次做对！巩固进度 %s / %s 次，下次复测安排在 %s。' % (after['count'], after['target'], after['due'])
    return '本次做对，已计入今日复习进度！距离下次正式间隔复测（%s）还可再做巩固。' % after['due']


def _evaluate_progress(
    originals,
    attempts,
    similar,
    is_mastered,
    today,
    *,
    is_deleted=False,
    intervals=DEFAULT_INTERVALS,
    reset_on_wrong=False,
    as_of=False,
):
    intervals = list(intervals) or list(DEFAULT_INTERVALS)
    target = len(intervals)
    if as_of:
        originals = [ts for ts in originals if day(ts) <= today]
        attempts = [a for a in attempts if day(a[0]) <= today]
        similar = [a for a in similar if day(a[0]) <= today]
    events = [(ts, 'wrong', 'original') for ts in originals]
    events += [(submitted_at, outcome, purpose) for submitted_at, outcome, purpose, _ in attempts if purpose == 'verify']
    events += [(ts, outcome, 'similar') for ts, outcome in similar]
    count = 0
    due = today
    last = '需再练'
    retry_due = None
    for date, result, purpose in sorted(events, key=lambda event: instant(event[0])):
        d = day(date)
        if result == 'pending':
            continue
        last = LABELS[result]
        if result in ('wrong', 'blank'):
            if reset_on_wrong:
                count = 0
                due = d + timedelta(days=intervals[0])
                retry_due = None
            else:
                if count >= target:
                    count = max(0, target - 1)
                if purpose == 'original' and count == 0:
                    due = d + timedelta(days=intervals[0])
                    retry_due = None
                else:
                    due = d + timedelta(days=1)
                    retry_due = due
        elif count < target and d >= due and (purpose != 'similar' or count >= 1):
            count += 1
            retry_due = None
            if count < target:
                due = d + timedelta(days=intervals[count])
    pending = any(outcome == 'pending' and active for _, outcome, _, active in attempts)
    if not originals:
        return dict(
            count=0,
            target=target,
            intervals=intervals,
            due=str(today),
            status='本次错误记录已撤销',
            last='已更正',
            pending=False,
            available=False,
            manually_mastered=False,
            auto_mastered=False,
            is_mastered=False,
            is_deleted=False,
            retry_due='',
            retry_priority=False,
        )
    if is_deleted:
        return dict(
            count=count,
            target=target,
            intervals=intervals,
            due=str(due),
            status='已删除',
            last=last,
            pending=pending,
            available=False,
            manually_mastered=False,
            auto_mastered=False,
            is_mastered=False,
            is_deleted=True,
            retry_due='',
            retry_priority=False,
        )
    if is_mastered:
        return dict(
            count=count,
            target=target,
            intervals=intervals,
            due=str(due),
            status='学生标记已掌握',
            last=last,
            pending=pending,
            available=False,
            manually_mastered=True,
            auto_mastered=count >= target,
            is_mastered=True,
            is_deleted=False,
            retry_due='',
            retry_priority=False,
        )
    auto_mastered = count >= target
    retry_priority = bool(retry_due is not None and retry_due <= today and not auto_mastered)
    if pending:
        status = '待教师确认'
    elif auto_mastered:
        status = '本题已掌握'
    elif due > today:
        status = '等待下次验证'
    elif retry_priority:
        status = '昨日错题重练'
    else:
        status = '需再练'
    return dict(
        count=count,
        target=target,
        intervals=intervals,
        due=str(due),
        status=status,
        last=last,
        pending=pending,
        available=not pending and not auto_mastered and due <= today,
        manually_mastered=False,
        auto_mastered=auto_mastered,
        is_mastered=auto_mastered,
        is_deleted=False,
        retry_due=str(retry_due) if retry_due else '',
        retry_priority=retry_priority,
    )


def progress(conn, wrong, today=None, *, policy=None):
    today = today or datetime.now(TZ).date()
    policy = policy or student_policy(conn, wrong['student_id'])
    version = snapshot(conn, wrong)['question_version']
    originals = [r[0] for r in conn.execute("select coalesce(r.effective_from,r.created_at) from student_responses r join assessment_sessions a on a.id=r.assessment_id join question_version_snapshots s on s.id=r.snapshot_id join assessment_participants participant on participant.assessment_id=r.assessment_id and participant.student_id=r.student_id where participant.status='present' and r.student_id=? and r.question_id=? and s.question_version=? and r.outcome in ('wrong','blank') and a.grading_status='published'", (wrong['student_id'], wrong['question_id'], version)).fetchall()]
    attempt_rows = conn.execute('select a.submitted_at,a.outcome,a.purpose,w.is_active from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id join student_responses r on r.id=w.response_id join question_version_snapshots s on s.id=r.snapshot_id where a.student_id=? and w.question_id=? and s.question_version=? order by a.submitted_at,a.id', (wrong['student_id'], wrong['question_id'], version)).fetchall()
    attempts = [(a['submitted_at'], a['outcome'], a['purpose'], bool(a['is_active'])) for a in attempt_rows]
    # A similar bank question chosen from the daily task may stand in for a later verification.
    from .daily import similar_events
    similar = [(s[0], s[1]) for s in similar_events(conn, wrong['student_id'], wrong['id'])]
    is_mastered = bool(conn.execute('select 1 from student_mastered_wrongs where student_id=? and wrong_id=?', (wrong['student_id'], wrong['id'])).fetchone())
    try:
        is_deleted = bool(conn.execute('select 1 from student_deleted_wrongs where student_id=? and wrong_id=?', (wrong['student_id'], wrong['id'])).fetchone())
    except sqlite3.OperationalError:
        is_deleted = False
    return _evaluate_progress(
        originals,
        attempts,
        similar,
        is_mastered,
        today,
        is_deleted=is_deleted,
        intervals=policy['intervals'],
        reset_on_wrong=policy['reset_on_wrong'],
    )


def progress_bulk(conn, student_id, items, mastered_ids=None, deleted_ids=None, today=None, policy=None):
    """Compute learning.progress for many (wrong, snapshot) pairs in batched queries."""
    if not items:
        return {}
    today = today or datetime.now(TZ).date()
    policy = policy or student_policy(conn, student_id)
    if mastered_ids is None:
        mastered_ids = {r[0] for r in conn.execute('select wrong_id from student_mastered_wrongs where student_id=?', (student_id,))}
    if deleted_ids is None:
        try:
            deleted_ids = {r[0] for r in conn.execute('select wrong_id from student_deleted_wrongs where student_id=?', (student_id,))}
        except sqlite3.OperationalError:
            deleted_ids = set()
    qids = list(dict.fromkeys(w['question_id'] for w, _ in items))
    from .daily import similar_purpose
    originals_map = {}
    attempts_map = {}
    similar_map = {}
    for start in range(0, len(qids), 400):
        batch = qids[start:start + 400]
        placeholders = ','.join('?' for _ in batch)
        for qid, version, ts in conn.execute(
            """select r.question_id,s.question_version,coalesce(r.effective_from,r.created_at)
               from student_responses r
               join assessment_sessions a on a.id=r.assessment_id
               join question_version_snapshots s on s.id=r.snapshot_id
               join assessment_participants participant on participant.assessment_id=r.assessment_id and participant.student_id=r.student_id
               where participant.status='present' and r.student_id=? and r.question_id in (%s)
                 and r.outcome in ('wrong','blank') and a.grading_status='published'""" % placeholders,
            (student_id, *batch),
        ):
            originals_map.setdefault((qid, version), []).append(ts)
        for qid, version, submitted_at, outcome, purpose, is_active in conn.execute(
            """select w.question_id,s.question_version,a.submitted_at,a.outcome,a.purpose,w.is_active
               from redo_attempts a
               join wrong_questions w on w.id=a.wrong_question_id
               join student_responses r on r.id=w.response_id
               join question_version_snapshots s on s.id=r.snapshot_id
               where a.student_id=? and w.question_id in (%s)
               order by a.submitted_at,a.id""" % placeholders,
            (student_id, *batch),
        ):
            attempts_map.setdefault((qid, version), []).append((submitted_at, outcome, purpose, bool(is_active)))
        try:
            for wid, submitted_at, outcome, kind, viewed_at, purpose in conn.execute(
                """select l.wrong_id,t.submitted_at,t.outcome,t.question_type,t.viewed_at,t.purpose
                   from daily_similar_links l
                   join student_bank_trials t on t.id=l.trial_id
                   where l.student_id=? and l.student_id=t.student_id and l.question_id in (%s)
                     and t.outcome is not null and t.submitted_at is not null""" % placeholders,
                (student_id, *batch),
            ):
                if similar_purpose(kind, viewed_at, submitted_at,purpose) == 'verify':
                    similar_map.setdefault(wid, []).append((submitted_at, outcome))
        except sqlite3.OperationalError:
            pass
    return {
        w['id']: _evaluate_progress(
            originals_map.get((w['question_id'], snap['question_version']), ()),
            attempts_map.get((w['question_id'], snap['question_version']), ()),
            similar_map.get(w['id'], ()),
            w['id'] in mastered_ids,
            today,
            is_deleted=w['id'] in deleted_ids,
            intervals=policy['intervals'],
            reset_on_wrong=policy['reset_on_wrong'],
        )
        for w, snap in items
    }

def c_active(conn, wrong_id):
    row=conn.execute('select is_active from wrong_questions where id=?',(wrong_id,)).fetchone()
    return bool(row and row[0])

def snapshot(conn, wrong):
    result=dict(conn.execute('select s.* from student_responses r join question_version_snapshots s on s.id=r.snapshot_id where r.id=?',(wrong['response_id'],)).fetchone())
    result['question_type']=loads(result['grading_rule_json'],{}).get('type','fill')
    return result

def choice_feedback_for_rule(kind, rule, answer, outcome, *, verified=True):
    if kind not in ('single_choice', 'multiple_choice'):
        return None
    selected = sorted(set(re.findall(r'[A-F]', str(answer or '').upper())))
    if outcome == 'pending' or not verified:
        return {
            'question_type': kind,
            'selected': selected,
            'correct': [],
            'wrong_selected': [],
            'missed': [],
            'outcome': outcome,
        }
    expected = sorted(set(re.findall(r'[A-F]', str((rule or {}).get('answer') or '').upper())))
    return {
        'question_type': kind,
        'selected': selected,
        'correct': expected,
        'wrong_selected': [k for k in selected if k not in expected],
        'missed': [k for k in expected if k not in selected],
        'outcome': outcome,
    }


def knowledge_tags_summary(tag_list):
    seen = set()
    items = []
    for t in tag_list or ():
        if t.get('tag_type') != 'knowledge':
            continue
        tid = t.get('tag_id') or t.get('id')
        name = t.get('name')
        if not tid or not name or tid in seen:
            continue
        seen.add(tid)
        items.append({'id': tid, 'name': name})
    return items


def snapshot_solution_payload(repo, wrong, s, school_id, base_path=''):
    c = repo.conn
    q = repo.get_question(wrong['question_id'])
    content = snapshot_content(c, s['id'], school_id)
    if content is not None:
        item = content['document']
        if content['child_key']:
            child = next((row for row in item['children'] if row['key'] == content['child_key']), {})
            answer = child.get('answer_md', '')
            analysis = child.get('analysis_md', '')
        else:
            answer = item.get('answer_md', '')
            analysis = item.get('analysis_md', '')
        return {
            'answer': answer,
            'analysis': analysis,
            'solution_html': render_snapshot_solution(c, s['id'], school_id, base_path),
            'message': '答案与解析已显示',
            'solution_available': bool(render_snapshot_content(c, s['id'], school_id, base_path, include_solution=True) and (answer or analysis)),
        }
    from .fill_rules import reference_answer
    return dict(
        answer=reference_answer(loads(s['grading_rule_json'], {})),
        analysis=q['analysis'] if q else '',
        message='答案与解析已显示',
    )


def _attach_choice_submit_feedback(repo, wrong, question_snapshot, res, answer, base_path=''):
    kind = question_snapshot['question_type']
    if kind not in ('single_choice', 'multiple_choice'):
        return
    c = repo.conn
    content = snapshot_content(c, question_snapshot['id'], wrong['school_id'])
    verified = content is None or content['answer_state'] == 'verified'
    rule = loads(question_snapshot['grading_rule_json'], {})
    res['choice_feedback'] = choice_feedback_for_rule(kind, rule, answer, res['outcome'], verified=verified)
    tags = knowledge_tags_summary(loads(question_snapshot.get('tag_snapshot_json'), []))
    if not tags:
        tags = knowledge_tags_summary(repo.tags_for_question(wrong['question_id']))
    res['knowledge_tags'] = tags
    if res['outcome'] in ('wrong', 'blank'):
        res['auto_show_solution'] = True
        res['solution'] = snapshot_solution_payload(repo, wrong, question_snapshot, wrong['school_id'], base_path)
    else:
        res['auto_show_solution'] = False


def submit(repo, actor, payload, _transaction=True, base_path=''):
    wrong=repo._require_wrong_question_student(actor,payload['wrong_id'])
    if repo.conn.execute('select grading_status from assessment_sessions where id=?',(wrong['assessment_id'],)).fetchone()[0]!='published': raise PermissionDenied('尚未发布')
    if not c_active(repo.conn,wrong['id']): raise StateConflict('该错误来源已撤销，请刷新错题本')
    try:
        if repo.conn.execute('select 1 from student_deleted_wrongs where student_id=? and wrong_id=?',(actor,wrong['id'])).fetchone():
            raise StateConflict('该错题已删除，如需重做请先在已删除列表中恢复')
    except sqlite3.OperationalError:
        pass
    if payload.get('self_outcome') and payload.get('unified')!='1':
        raise InvalidRequest('请通过学生自评入口提交')
    answer=payload.get('answer','')
    if isinstance(answer,list): answer=','.join(sorted(set(answer)))
    key=str(payload.get('request_key',''))
    if not key or len(key)>100: raise InvalidRequest('缺少提交标识，请刷新后重试')
    c=repo.conn
    if _transaction:c.execute('begin immediate')
    try:
        policy = student_policy(c, actor)
        question_snapshot = snapshot(c, wrong)
        from .question_seal import StudentSeal
        if StudentSeal(c, wrong['school_id']).blocks(wrong['question_id'], snapshot=question_snapshot):
            raise ResourceNotFound('原题不存在或尚未发布')
        old=c.execute('select * from redo_attempts where student_id=? and request_key=?',(actor,key)).fetchone()
        if old:
            if old['answer']!=answer or old['wrong_question_id']!=wrong['id'] or (payload.get('self_outcome') and old['outcome']!=payload['self_outcome']): raise StateConflict('重复请求内容不一致')
            res = dict(old, correction={'kind':'exam_redo','id':old['id']})
            p_after = progress(c, wrong, policy=policy)
            res['progress'] = p_after
            res['progress_message'] = progress_feedback_message(p_after, p_after, res['outcome'], res['purpose'], reset_on_wrong=policy['reset_on_wrong'], replay=True)
            _attach_choice_submit_feedback(repo, wrong, question_snapshot, res, old['answer'], base_path)
            if _transaction:c.rollback()
            return res
        if c.execute("select 1 from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id where a.student_id=? and w.question_id=? and w.is_active=1 and a.outcome='pending'",(actor,wrong['question_id'])).fetchone(): raise StateConflict('这道题有一次作答待教师确认，请勿重复提交')
        p_before = progress(c, wrong, policy=policy)
        viewed=c.execute('select viewed_at from learning_views where student_id=? and question_id=?',(actor,wrong['question_id'])).fetchone()
        unified = payload.get('unified') == '1'
        choice = question_snapshot['question_type'] in ('single_choice', 'multiple_choice')
        verify = unified or payload.get('purpose') == 'verify'
        # A subjective self-report requires an answer check. A choice answer is
        # independently machine-graded only if the solution has stayed hidden.
        viewed_today = viewed and day(viewed[0]) == datetime.now(TZ).date()
        from .diagnosis import assisted_today
        assisted = (viewed_today and (choice or not unified)) or assisted_today(c, actor, wrong['question_id'])
        purpose = 'verify' if verify and not assisted else 'learn'
        if question_snapshot["question_type"] in ("single_choice", "multiple_choice") and not str(answer).strip():
            raise InvalidRequest("请先选择选项，再提交作答")
        if payload.get('unified')=='1':
            from .student_learning import self_outcome
            outcome = self_outcome(question_snapshot['question_type'],payload,viewed)
        else:
            outcome = None
        outcome = outcome or outcome_for_snapshot(c, question_snapshot, wrong["school_id"], answer)
        aid='redo-'+uuid.uuid4().hex[:12]
        c.execute('insert into redo_attempts(id,school_id,wrong_question_id,student_id,answer,status,outcome,purpose,request_key,submitted_at) values(?,?,?,?,?,?,?,?,?,?)',(aid,wrong['school_id'],wrong['id'],actor,answer,'submitted' if outcome=='pending' else 'reviewed',outcome,purpose,key,now()))
        from .integration_receipts import record
        purpose = record(c,"exam_redo",aid,purpose)
        if payload.get('self_outcome'):
            c.execute('update redo_attempts set self_reported=1 where id=?',(aid,))
        res = dict(c.execute('select * from redo_attempts where id=?',(aid,)).fetchone(), correction={'kind':'exam_redo','id':aid})
        p_after = progress(c, wrong, policy=policy)
        res['progress'] = p_after
        res['progress_message'] = progress_feedback_message(p_before, p_after, outcome, purpose, reset_on_wrong=policy['reset_on_wrong'])
        _attach_choice_submit_feedback(repo, wrong, question_snapshot, res, answer, base_path)
        if res.get('auto_show_solution'):
            c.execute('insert into learning_views values(?,?,?) on conflict(student_id,question_id) do update set viewed_at=excluded.viewed_at',(actor,wrong['question_id'],now()))
        if _transaction:c.commit()
        return res
    except Exception:
        if _transaction:c.rollback()
        raise

def staff_assessment(repo,user,aid):
    if user['role'] not in ('admin','teacher'): raise PermissionDenied('需要教师身份')
    a=repo.assessment_detail(user['id'],aid)
    if a['school_id']!=user['school_id']: raise PermissionDenied('不可跨学校操作')
    return a


def _validate_complete_question_selection(repo, question_ids, school_id):
    supported_types = {'single_choice', 'multiple_choice', 'fill', 'short_answer', 'structured', 'experiment'}
    if len(question_ids) != len(set(question_ids)):
        raise InvalidRequest('题目列表包含重复小问')
    selected_by_group = {}
    for question_id in question_ids:
        question = repo.get_question(question_id)
        if question is None or question['school_id'] != school_id:
            raise InvalidRequest('题目不在本次范围')
        if question['question_type'] not in supported_types:
            raise InvalidRequest('暂不支持该题型，请先完成题型规范化')
        tags = repo.tags_for_question(question_id)
        from .question_bank import tags_ready
        if not tags_ready(repo,question_id,tags):
            raise InvalidRequest('请先在题库确认标签，每道题至少需要一个知识点；能力和素养可按实际依据留空')
        binding = repo.conn.execute(
            """select binding.group_id,binding.child_key,revision.document_json,revision.review_state
               from question_content_bindings binding
               join question_content_groups content_group on content_group.id=binding.group_id
               join question_content_revisions revision on revision.id=content_group.current_revision_id
               where binding.question_id=? and content_group.school_id=?""",
            (question_id, school_id),
        ).fetchone()
        if not binding:
            continue
        if binding['review_state'] != 'verified':
            raise InvalidRequest('原题结构尚未完成复核，暂不能加入试卷')
        document = loads(binding['document_json'], {})
        children = document.get('children', []) if isinstance(document, dict) else []
        if not children:
            continue
        group_id = binding['group_id']
        selected_by_group.setdefault(group_id, []).append((question_id, binding['child_key']))

    for group_id, selected in selected_by_group.items():
        binding_rows = repo.conn.execute(
            """select binding.question_id,binding.child_key,revision.document_json
               from question_content_bindings binding
               join question_content_groups content_group on content_group.id=binding.group_id
               join question_content_revisions revision on revision.id=content_group.current_revision_id
               where binding.group_id=? and content_group.school_id=? and revision.review_state='verified'""",
            (group_id, school_id),
        ).fetchall()
        document = loads(binding_rows[0]['document_json'], {}) if binding_rows else {}
        expected_keys = [child.get('key') for child in document.get('children', [])]
        expected_by_key = {row['child_key']: row['question_id'] for row in binding_rows}
        if (
            not expected_keys
            or len(binding_rows) != len(expected_keys)
            or set(expected_by_key) != set(expected_keys)
            or {question_id for question_id, _ in selected} != set(expected_by_key.values())
        ):
            raise InvalidRequest('请把整道大题及其全部小问一起加入试卷')
        expected_ids = [expected_by_key[key] for key in expected_keys]
        positions = [question_ids.index(question_id) for question_id in expected_ids]
        if positions != list(range(positions[0], positions[0] + len(positions))):
            raise InvalidRequest('同一道大题的小问必须相邻排列')
        if [question_ids[position] for position in positions] != expected_ids:
            raise InvalidRequest('请按原题顺序排列大题中的小问')

def api(repo,user,action,p,base_path=""):
    c=repo.conn;actor=user['id']
    from . import response_workflow
    if action.startswith('review-'):
        from .exam_review import api as review_api
        return review_api(repo,user,action,p)
    if action.startswith('graph-'):
        from .learning_graph import api as graph_api
        return graph_api(repo,user,action,p)
    if action.startswith('diagnosis-'):
        from .diagnosis import api as diagnosis_api
        return diagnosis_api(repo,user,action,p,include_report_buttons=True)
    if action in ('student-preferences','bank-start','bank-solution','bank-submit','bank-add-wrong','personal-solution','personal-submit','group-solution','group-submit','wrong-mastered','wrong-unmaster','wrong-delete','wrong-restore','wrong-causes','weak-knowledge','daily-similar','daily-more'):
        from .student_learning import api as student_api
        return student_api(repo,user,action,p,base_path)
    if action=='answers':
        if p.get('upload_id'):
            from .exam_import import staged_bundle
            p=staged_bundle(repo,actor,p['upload_id'])
        return response_workflow.import_answers(repo,user,p,allow_append=True)
    if action=='missing-student':
        return response_workflow.confirm_missing_student(repo,user,p)
    if action=='unmatched-cards':
        return response_workflow.unmatched_cards(repo,user,p)
    if action=='participant-add':
        return response_workflow.add_assessment_participant(repo,user,p)
    if action=='assessment-expand':
        return response_workflow.expand_classes(repo,user,p)
    if action=='response-append-rollback':
        return response_workflow.rollback_append(repo,user,p)
    if action in ('scan-upload','scan-status'):
        from .response_scans import api as scan_api
        return scan_api(repo,user,action,p)
    if action=='response-upload-chunk':
        from .exam_import import stage_chunk
        return stage_chunk(repo,actor,p)
    if action=='answers-file':
        repo._require_question_bank_actor(actor)
        from .response_files import read_file
        if p.get('upload_id'):
            from .exam_import import staged_bundle
            p=staged_bundle(repo,actor,p['upload_id'])
        return {'csv':read_file(p)}
    if action=='publish':
        result = response_workflow.publish(repo,user,p)
        from .exam_review import create as create_review
        try:
            package = create_review(repo,user,dict(assessment_id=p['assessment_id'],
                request_key='auto-review-'+p['assessment_id']))
            result['review_package_id'] = package['id']
        except Exception:
            # Publication already committed; a review-material failure must not
            # masquerade as a grading failure or roll back the published exam.
            repo.conn.rollback()
            result['message'] += '；讲评资料未自动建立，可在考试详情页重新生成'
        return result
    if action=='response-history': return response_workflow.history(repo,user,p)
    if action=='missing-students-batch': return response_workflow.confirm_missing_students(repo,user,p)
    if action=='response-review-batch': return response_workflow.review_batch(repo,user,p)
    if action=='response-review': return response_workflow.review_or_correct(repo,user,p)
    if action=='response-correct': return response_workflow.review_or_correct(repo,user,p,correction=True)
    if action=='submit': return submit(repo,actor,p,base_path=base_path)
    if action=='solution':
        w=repo._require_wrong_question_student(actor,p['wrong_id'])
        if c.execute('select grading_status from assessment_sessions where id=?',(w['assessment_id'],)).fetchone()[0]!='published': raise PermissionDenied('尚未发布')
        s = snapshot(c, w)
        school_id = w['school_id']
        from .question_seal import StudentSeal
        if StudentSeal(c, school_id).blocks(w['question_id'], snapshot=s):
            raise ResourceNotFound('原题不存在或尚未发布')
        c.execute('insert into learning_views values(?,?,?) on conflict(student_id,question_id) do update set viewed_at=excluded.viewed_at',(actor,w['question_id'],now()));c.commit()
        return snapshot_solution_payload(repo, w, s, school_id, base_path)
    if user['role'] not in ('admin','teacher'): raise PermissionDenied('需要教师身份')
    if action=='settings':
        group=c.execute('select * from class_groups where id=? and school_id=?',(p['class_id'],user['school_id'])).fetchone()
        if not group: raise InvalidRequest('班级不存在')
        repo._require_assessment_class_actor(actor,group['id'])
        raw_choice = p.get('daily_choice_limit', p.get('daily_limit', DEFAULT_CHOICE_LIMIT))
        try:
            choice_limit = int(raw_choice)
        except (TypeError, ValueError):
            raise InvalidRequest('每日选择题题数应为 1—30 之间的整数')
        if not 1 <= choice_limit <= 30:
            raise InvalidRequest('每日选择题题数应在 1—30 之间')
        raw_major = p.get('daily_major_limit', DEFAULT_MAJOR_LIMIT)
        try:
            major_limit = int(raw_major)
        except (TypeError, ValueError):
            raise InvalidRequest('每日大题题数应为 1—10 之间的整数')
        if not 1 <= major_limit <= 10:
            raise InvalidRequest('每日大题题数应在 1—10 之间')
        if 'review_intervals' in p and p.get('review_intervals') not in (None, ''):
            intervals = parse_review_intervals(p.get('review_intervals'))
        else:
            intervals = class_policy(c, group['id'])['intervals']
        raw_reset = p.get('reset_on_wrong', 0)
        reset_on_wrong = int(str(raw_reset).strip().lower() in ('1', 'true', 'yes', 'on'))
        c.execute(
            '''insert into learning_settings(
                   class_id, daily_limit, daily_choice_limit, daily_major_limit, review_intervals_json, reset_on_wrong
               ) values(?,?,?,?,?,?)
               on conflict(class_id) do update set
                   daily_limit=excluded.daily_limit,
                   daily_choice_limit=excluded.daily_choice_limit,
                   daily_major_limit=excluded.daily_major_limit,
                   review_intervals_json=excluded.review_intervals_json,
                   reset_on_wrong=excluded.reset_on_wrong''',
            (group['id'], choice_limit, choice_limit, major_limit, dumps(intervals), reset_on_wrong),
        )
        c.commit()
        return {
            'message': '班级复习设置已更新：每日 %s 道选择题或 %s 道大题；间隔 %s 天（累计 %s 次掌握）'
            % (choice_limit, major_limit, '→'.join(str(x) for x in intervals), len(intervals)),
            'policy': class_policy(c, group['id']),
        }
    if action=='tags':
        ids=p.get('questions',[]);ids=[ids] if isinstance(ids,str) else ids
        if not ids: raise InvalidRequest('请先选择题目')
        for qid in ids:
            if repo.get_question(qid)['school_id']!=user['school_id']: raise PermissionDenied('不可跨学校操作')
        if not p.get('knowledge') or not p.get('ability') or not p.get('literacy'):
            raise InvalidRequest('请同时选择知识点、能力和素养标签')
        for qid in ids:
            repo.confirm_question_tags(
                actor,
                qid,
                knowledge_node_ids=[p['knowledge']],
                ability_tag_ids=[p['ability']],
                literacy_tag_ids=[p['literacy']],
            )
        return {'message':'题库标签已确认；已发布周测的标签快照保持原样'}
    if action=='review':
        outcome=p.get('outcome')
        if outcome not in ('correct','wrong','blank'): raise InvalidRequest('请选择正确、错误或空白')
        a=c.execute('select * from redo_attempts where id=?',(p['attempt_id'],)).fetchone()
        if not a: raise InvalidRequest('作答不存在')
        repo._require_wrong_question_reviewer(actor,a['wrong_question_id'])
        c.execute('update redo_attempts set outcome=?,status=\'reviewed\',feedback=?,reviewed_by=?,reviewed_at=? where id=?',(outcome,p.get('feedback',''),actor,now(),a['id']));c.commit()
        return {'message':'已复核；复习进度按原提交时间重新计算'}
    if action=='question':
        kind=p.get('question_type')
        if kind not in ('single_choice','multiple_choice','fill'): raise InvalidRequest('只支持选择题、填空题')
        options={chr(65+i):x.strip() for i,x in enumerate(p.get('options','').splitlines()) if x.strip()}
        if not p.get('knowledge') or not p.get('ability') or not p.get('literacy') or not p.get('stem','').strip() or not p.get('answer','').strip(): raise InvalidRequest('请填写题干、答案并明确选择知识点、能力和素养标签')
        from .fill_rules import teacher_rule
        try:
            rule=teacher_rule(p) if kind=='fill' else {'answer':p['answer'],'match':'exact'}
        except (ValueError, ArithmeticError) as exc:
            raise InvalidRequest(str(exc)) from exc
        q=repo.create_question(actor,p['stem'],options,rule,p.get('analysis',''),kind,'教师录入','高三','', 'medium')
        repo.confirm_question_tags(actor,q['id'],knowledge_node_ids=[p['knowledge']],ability_tag_ids=[p['ability']],literacy_tag_ids=[p['literacy']])
        if p.get('image'):
            import base64
            raw=base64.b64decode(p['image'],validate=True)
            if len(raw)>650000 or not raw.startswith(b'\x89PNG\r\n\x1a\n'): raise InvalidRequest('原题图片需为 PNG 且小于 650KB')
            c.execute('insert into exam_assets(id,school_id,question_id,png) values(?,?,?,?)',('asset-'+uuid.uuid4().hex[:16],user['school_id'],q['id'],raw));c.commit()

        return {'message':'题目与标签已保存'}
    if action=='assessment':
        from .exam_workflow import resolve_scope
        grade, groups, whole_grade = resolve_scope(c,user,p)
        group=groups[0]
        paper_id = p.get('paper_id')
        if paper_id:
            if not c.execute('select 1 from papers where id=? and school_id=?',(paper_id,user['school_id'])).fetchone():
                raise InvalidRequest('试卷不存在')
            ids=[r[0] for r in c.execute('select question_id from paper_questions where paper_id=? order by position',(paper_id,))]
        else:
            ids=p.get('questions',[]);ids=[ids] if isinstance(ids,str) else ids
        if not ids: raise InvalidRequest('请至少选择一道题')
        _validate_complete_question_selection(repo, ids, user['school_id'])
        if not c.execute("select 1 from knowledge_ontology_versions where status='active'").fetchone(): raise InvalidRequest('请管理员先在系统管理中发布知识体系，再创建周测')
        if not paper_id:
            paper=repo.assemble_paper(actor,p['title'],'教师录入',[dict(question_id=q,points=0) for q in ids])
            paper_id=paper['paper']['id']
        a=repo.create_assessment_from_paper(actor,paper_id,group['id'],p['title'],'',grade,p.get('date',''),class_ids=[r['id'] for r in groups],whole_grade=whole_grade)
        return {'message':'周测已建立，请录入并核对作答','url':'exams?id='+a['id']}
    a=staff_assessment(repo,user,p['assessment_id'])
    if action in ('answers','participant','publish') and a['grading_status']=='published': raise StateConflict('已发布的首次作答不可覆盖；请保留原记录')
    if action=='participant':
        if p['status'] not in ('present','absent','not_included'): raise InvalidRequest('无效状态')
        c.execute('update assessment_participants set status=? where assessment_id=? and student_id=?',(p['status'],a['id'],p['student_id']));c.commit();return {'message':'纳入范围已更新'}
    raise InvalidRequest('未知操作')
