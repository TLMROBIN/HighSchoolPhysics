"""Daily review tasks: turn a large wrong-question backlog into achievable daily targets.

The spaced-review rule stays in ``learning.progress`` (customizable intervals,
default 1 -> 3 -> 7 -> 14 -> 30 days = 5 cumulative passes without resetting prior
progress on a single wrong retry).  This module handles:
- Separating choice/fill tasks from major (experiment/calculation/structured) tasks
- Prioritizing yesterday's missed retries, then mixing spaced reviews (60%) with fresh errors (40%)
- Tracking daily target completion across all redo entry points (Today, Wrong Book, Similar)
"""
import hashlib
import re
import sqlite3
from datetime import datetime, timedelta
from urllib.parse import quote

from .errors import InvalidRequest, StateConflict
from .exam_views import esc
from .repository import loads, dumps
from . import learning

DEFAULT_SIZE = learning.DEFAULT_CHOICE_LIMIT
MAJOR_KINDS = frozenset({'experiment', 'structured', 'solution', 'short_answer'})

# Report only direct bank work or one verified step from an exam/bank wrong.
# Pre-migration links can be labelled legacy. A linked parent is never a root,
# even if its own source was imported as bank/legacy. Do not follow cycles.
REPORT_TRIAL = """(
    (t.source in ('legacy','bank') and t.request_key not like 'similar-%'
      and not exists(select 1 from daily_similar_links l0 where l0.trial_id=t.id))
    or (t.source in ('legacy','similar') and exists (
      select 1 from daily_similar_links link
      where link.trial_id=t.id and link.student_id=t.student_id and (
        (exists(select 1 from wrong_questions ow where ow.id=link.wrong_id
           and ow.school_id=t.school_id and ow.student_id=t.student_id and ow.question_id=link.question_id)
         and not exists(select 1 from student_personal_wrongs pw where pw.id=link.wrong_id))
        or (exists(select 1 from student_personal_wrongs pw join student_bank_trials ot on ot.id=pw.trial_id
           where pw.id=link.wrong_id and pw.student_id=t.student_id and ot.student_id=t.student_id
             and ot.school_id=t.school_id and ot.question_id=link.question_id
             and ot.source in ('legacy','bank') and ot.request_key not like 'similar-%'
             and not exists(select 1 from daily_similar_links parent where parent.trial_id=ot.id))
         and not exists(select 1 from wrong_questions ow where ow.id=link.wrong_id))
      )
    ))
)"""


def migrate(c):
    c.execute('''create table if not exists student_daily_plans(
        student_id text not null references users(id),plan_date text not null,
        items_json text not null default '[]',created_at text not null,updated_at text not null,
        primary key(student_id,plan_date))''')
    c.execute('''create table if not exists daily_similar_links(
        id text primary key,student_id text not null references users(id),
        wrong_id text not null,question_id text not null,
        trial_id text not null unique references student_bank_trials(id),created_at text not null)''')
    c.execute('create index if not exists idx_daily_similar_student_question on daily_similar_links(student_id,question_id)')
    c.execute('''create table if not exists learning_settings(
        class_id text primary key,
        daily_limit integer not null default 5,
        daily_choice_limit integer not null default 5,
        daily_major_limit integer not null default 1,
        review_intervals_json text not null default '[1,3,7,14,30]',
        reset_on_wrong integer not null default 0)''')
    cols = {r['name'] for r in c.execute('pragma table_info(learning_settings)')}
    if 'daily_choice_limit' not in cols:
        c.execute('alter table learning_settings add column daily_choice_limit integer not null default 5')
        c.execute('update learning_settings set daily_choice_limit=daily_limit where daily_limit between 1 and 30')
    if 'daily_major_limit' not in cols:
        c.execute('alter table learning_settings add column daily_major_limit integer not null default 1')
    if 'review_intervals_json' not in cols:
        c.execute("alter table learning_settings add column review_intervals_json text not null default '[1,3,7,14,30]'")
    if 'reset_on_wrong' not in cols:
        c.execute('alter table learning_settings add column reset_on_wrong integer not null default 0')
    c.commit()


def today():
    return datetime.now(learning.TZ).date()


def group_category(g):
    """Classify a wrong group as 'major' (experiment/calculation/structured) or 'choice'."""
    for m in g.get('members', ()):
        kind = m.get('filter_kind') or m.get('kind') or ''
        if kind in MAJOR_KINDS or m.get('kind') in MAJOR_KINDS:
            return 'major'
    return 'choice'


def similar_events(conn, student_id, wrong_id):
    """Submitted similar-question verifications linked to one wrong question."""
    try:
        rows = conn.execute('''select t.submitted_at,t.outcome,t.question_type,t.viewed_at,t.purpose from daily_similar_links l
            join student_bank_trials t on t.id=l.trial_id
            where l.student_id=? and l.wrong_id=? and t.student_id=l.student_id and t.outcome is not null and t.submitted_at is not null''',
            (student_id, wrong_id)).fetchall()
        return [(submitted, outcome) for submitted, outcome, kind, viewed, purpose in rows
                if similar_purpose(kind, viewed, submitted, purpose) == 'verify']
    except sqlite3.OperationalError:
        return []


def similar_purpose(kind, viewed_at, submitted_at, purpose='legacy'):
    if purpose!='legacy':return purpose
    if kind in ('single_choice', 'multiple_choice') and viewed_at and learning.instant(viewed_at) < learning.instant(submitted_at):
        return 'learn'
    return 'verify'


def policy(c, user):
    return learning.class_policy(c, user.get('class_id') or '')


def size(c, user):
    return policy(c, user)['daily_choice_limit']


def _class_rates(c, user, groups):
    """Class first-attempt accuracy per (assessment, question) for the student's own class."""
    class_id = user.get('class_id') or ''
    if not class_id:return {}
    wanted = {(w['assessment_id'], w['question_id']) for g in groups for w in g['members'] if not w.get('personal')}
    rates = {}
    for aid in sorted({a for a, _ in wanted}):
        rows = c.execute('''select r.question_id,
                avg(case when r.outcome='correct' then 1.0 else 0.0 end),count(*)
            from student_responses r
            join assessment_participants p on p.assessment_id=r.assessment_id and p.student_id=r.student_id
            join users u on u.id=r.student_id
            where r.assessment_id=? and p.status='present' and r.outcome in ('correct','wrong','blank')
              and u.class_id=?
            group by r.question_id''', (aid, class_id)).fetchall()
        for qid, rate, n in rows:
            if (aid, qid) in wanted and n:
                rates[(aid, qid)] = rate
    return rates


def _group_rate(g, rates):
    values = [rates[(w['assessment_id'], w['question_id'])] for w in g['members']
              if not w.get('personal') and (w['assessment_id'], w['question_id']) in rates]
    return sum(values) / len(values) if values else None


def _started(g):
    return max((w['progress']['count'] for w in g['members']), default=0) >= 1


def _is_retry_priority(g):
    return any(w['progress'].get('retry_priority') for w in g['members'])


def _overdue_days(g, ref_date):
    dues = []
    for w in g['members']:
        raw = w['progress'].get('due')
        if raw:
            try:
                dues.append(datetime.strptime(raw[:10], '%Y-%m-%d').date())
            except ValueError:
                pass
    if not dues:
        return 0
    return max(0, (ref_date - min(dues)).days)


def pick(groups, rates, n, exclude=(), today_date=None):
    """Pick up to n groups:
    1) Yesterday's missed retries come first (highest priority).
    2) Remaining slots mix spaced reviews (up to 60%) and fresh errors (at least 40%).
    3) Within spaced reviews, active <=14-day overdue items precede >14-day stale backlog.
    4) Within fresh errors, highest class accuracy (easiest points to reclaim) comes first.
    """
    if n <= 0:
        return []
    ref_date = today_date or today()
    pool = [g for g in groups if g['id'] not in exclude]
    pool.sort(key=lambda g: g['anchor'].get('created_at') or '', reverse=True)

    retries = [g for g in pool if _is_retry_priority(g)]
    retries.sort(key=lambda g: (
        min((w['progress'].get('retry_due') or w['progress'].get('due') or '' for w in g['members']), default=''),
        g['anchor'].get('created_at') or '',
    ))
    chosen = retries[:n]
    chosen_ids = {g['id'] for g in chosen}
    rem = n - len(chosen)
    if rem <= 0:
        return chosen

    rest = [g for g in pool if g['id'] not in chosen_ids]
    reviews = [g for g in rest if _started(g)]
    fresh = [g for g in rest if not _started(g)]

    reviews.sort(key=lambda g: (
        1 if _overdue_days(g, ref_date) > 14 else 0,
        min((w['progress'].get('due') or '' for w in g['members']), default=''),
    ))
    fresh.sort(key=lambda g: -(
        _group_rate(g, rates) if _group_rate(g, rates) is not None else 0.5
    ))

    if rem == 1:
        review_quota = 1 if reviews else 0
    else:
        review_quota = max(1, round(rem * 0.6))
        fresh_floor = rem - review_quota
        if len(fresh) < fresh_floor:
            review_quota = min(len(reviews), rem - len(fresh))
    picked_reviews = reviews[:review_quota]
    picked_fresh = fresh[:rem - len(picked_reviews)]
    if len(picked_reviews) + len(picked_fresh) < rem:
        used = {g['id'] for g in picked_reviews + picked_fresh}
        leftovers = [g for g in reviews + fresh if g['id'] not in used]
        picked_fresh.extend(leftovers[:rem - len(picked_reviews) - len(picked_fresh)])

    return chosen + picked_reviews + picked_fresh


def _find(groups, wid):
    return next((g for g in groups if any(w['id'] == wid for w in g['members'])), None)


def _normalize_plan_data(raw, all_groups):
    """Convert stored items_json (list or dict) into {'choice': [...], 'major': [...]}."""
    if isinstance(raw, dict):
        return {
            'choice': [str(x) for x in raw.get('choice', []) if isinstance(x, str)],
            'major': [str(x) for x in raw.get('major', []) if isinstance(x, str)],
        }
    if isinstance(raw, list):
        data = {'choice': [], 'major': []}
        for gid in raw:
            g = _find(all_groups, gid)
            cat = group_category(g) if g else 'choice'
            data[cat].append(str(gid))
        return data
    return {'choice': [], 'major': []}


def _student_wrong_activity_dates(c, uid, question_ids=None):
    """Local dates of wrong-question redo submissions (including similar-question verifications)."""
    filt, args = '', ()
    if question_ids is not None:
        if not question_ids:
            return set()
        filt = ' and %s in (' + ','.join('?' for _ in question_ids) + ')'
        args = tuple(question_ids)
    rows = c.execute(
        'select a.submitted_at from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id where a.student_id=?'
        + (filt % 'w.question_id' if filt else ''),
        (uid, *args),
    ).fetchall()
    rows += c.execute(
        '''select r.submitted_at from student_personal_redos r join student_personal_wrongs w on w.id=r.wrong_id
           join student_bank_trials t on t.id=w.trial_id where r.student_id=?'''
        + (filt % 't.question_id' if filt else ''),
        (uid, *args),
    ).fetchall()
    try:
        rows += c.execute(
            '''select t.submitted_at from daily_similar_links l join student_bank_trials t on t.id=l.trial_id
               where l.student_id=? and t.outcome is not null and t.submitted_at is not null'''
            + (filt % 'l.question_id' if filt else ''),
            (uid, *args),
        ).fetchall()
    except sqlite3.OperationalError:
        pass
    return {learning.day(r[0]) for r in rows if r[0]}


def _activity_dates(c, uid, question_ids=None):
    """Local dates of every independent practice submission (optionally limited to questions)."""
    dates = _student_wrong_activity_dates(c, uid, question_ids=question_ids)
    if question_ids is None:
        rows = c.execute(
            'select submitted_at from student_bank_trials where student_id=? and submitted_at is not null',
            (uid,),
        ).fetchall()
        dates.update(learning.day(r[0]) for r in rows if r[0])
    return dates


def _completed_attempts(c, uid, target_date):
    """Keep the exact submission behind each daily credit, including similar trials."""
    rows = c.execute("""
        select w.question_id, a.submitted_at, 'redo', a.id, w.id
        from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id
        join assessment_sessions e on e.id=w.assessment_id
        join assessment_participants p on p.assessment_id=e.id and p.student_id=w.student_id
        where a.student_id=? and w.student_id=a.student_id and e.grading_status='published' and p.status='present'
        union all
        select t.question_id, r.submitted_at, 'personal', r.id, w.id
        from student_personal_redos r join student_personal_wrongs w on w.id=r.wrong_id
        join student_bank_trials t on t.id=w.trial_id
        where r.student_id=? and w.student_id=r.student_id and t.student_id=r.student_id
        union all
        select l.question_id, t.submitted_at, 'trial', t.id, l.wrong_id
        from daily_similar_links l join student_bank_trials t on t.id=l.trial_id
        where l.student_id=? and t.student_id=l.student_id and t.outcome is not null
        order by 2 desc, 4 desc""", (uid, uid, uid))
    attempts = {}
    for qid, stamp, kind, aid, wid in rows:
        if stamp and learning.day(stamp) == target_date:
            attempts.setdefault(qid, []).append((kind, aid, wid))
    return attempts


def today_completions(c, uid, all_groups, target_date=None):
    """Return completion summary across all redo entry points for target_date."""
    target_date = target_date or today()
    qids = _completed_attempts(c, uid, target_date)
    done_ids = set()
    done_choice = 0
    done_major = 0
    for g in all_groups:
        if g.get('is_deleted'):
            continue
        if any(w['question_id'] in qids for w in g['members']):
            done_ids.add(g['id'])
            if group_category(g) == 'major':
                done_major += 1
            else:
                done_choice += 1
    return {
        'done_ids': done_ids,
        'attempts': qids,
        'done_choice': done_choice,
        'done_major': done_major,
        'total_done': len(done_ids),
    }


def daily_status(done_choice, done_major, avail_choice, avail_major, pol):
    c_lim = pol['daily_choice_limit']
    m_lim = pol['daily_major_limit']
    if avail_choice == 0 and avail_major == 0 and done_choice == 0 and done_major == 0:
        return 'no_due'
    ratio = (done_choice / c_lim if c_lim else 0.0) + (done_major / m_lim if m_lim else 0.0)
    if done_choice >= c_lim or done_major >= m_lim or ratio >= 1.0:
        return 'met'
    if avail_choice < c_lim and avail_major < m_lim and done_choice >= avail_choice and done_major >= avail_major:
        return 'met'
    if done_choice + done_major > 0:
        return 'partial'
    return 'none'


def plan(repo, user, all_groups, due):
    c, uid, d = repo.conn, user['id'], str(today())
    pol = policy(c, user)
    row = c.execute('select items_json from student_daily_plans where student_id=? and plan_date=?', (uid, d)).fetchone()
    if row is not None:
        data = _normalize_plan_data(loads(row[0], {}), all_groups)
        active_by_id = {}
        for g in all_groups:
            if not g.get('is_deleted'):
                for m in g['members']:
                    active_by_id[m['id']] = g
        done_map = today_completions(c, uid, all_groups)['done_ids']
        changed = isinstance(loads(row[0], {}), list)
        for cat in ('choice', 'major'):
            cleaned = []
            seen = set()
            for gid in data[cat]:
                g = active_by_id.get(gid)
                if not g or g['id'] in seen:
                    changed = True
                    continue
                if g.get('is_mastered') and g['id'] not in done_map:
                    changed = True
                    continue
                seen.add(g['id'])
                cleaned.append(gid)
            data[cat] = cleaned
        # A refresh can fill vacant slots with newly due retries while keeping
        # the saved group size and any explicitly added practice groups.
        planned_group_ids = {
            active_by_id[gid]['id']
            for cat in ('choice', 'major')
            for gid in data[cat]
            if gid in active_by_id
        }
        for cat in ('choice', 'major'):
            vacant = pol['daily_' + cat + '_limit'] - len(data[cat])
            if vacant <= 0:
                continue
            retries = [g for g in due if group_category(g) == cat]
            extra = [g['id'] for g in pick(retries, _class_rates(c,user,retries), vacant, exclude=planned_group_ids)]
            if extra:
                data[cat] = extra + data[cat]
                changed = True
        if changed:
            c.execute(
                'update student_daily_plans set items_json=?,updated_at=? where student_id=? and plan_date=?',
                (dumps(data), learning.now(), uid, d),
            )
            c.commit()
        return data

    rates = _class_rates(c, user, due)
    due_choice = [g for g in due if group_category(g) == 'choice']
    due_major = [g for g in due if group_category(g) == 'major']
    data = {
        'choice': [g['id'] for g in pick(due_choice, rates, pol['daily_choice_limit'], today_date=today())],
        'major': [g['id'] for g in pick(due_major, rates, pol['daily_major_limit'], today_date=today())],
    }
    now = learning.now()
    c.execute('insert or ignore into student_daily_plans values(?,?,?,?,?)', (uid, d, dumps(data), now, now))
    c.commit()
    stored = c.execute('select items_json from student_daily_plans where student_id=? and plan_date=?', (uid, d)).fetchone()[0]
    return _normalize_plan_data(loads(stored, {}), all_groups)


def done_today(c, uid, g):
    return today() in _student_wrong_activity_dates(c, uid, [w['question_id'] for w in g['members']])


def streak(c, uid):
    dates = _activity_dates(c, uid)
    day = today() if today() in dates else today() - timedelta(days=1)
    count = 0
    while day in dates:
        count += 1
        day -= timedelta(days=1)
    return count


def _eligible_member(g):
    """A redone-once exam question that is due again can be verified with a similar question."""
    return next((w for w in g['members'] if not w['personal'] and w['progress']['count'] >= 1
                 and w['progress']['available']), None)


def similar_question(repo, user, w):
    c, uid = repo.conn, user['id']
    tags = loads(w['snapshot'].get('tag_snapshot_json'), []) if w.get('snapshot') else w.get('tag_list', [])
    know = {t['tag_id'] for t in tags if t.get('tag_type') == 'knowledge'}
    ability = {t['tag_id'] for t in tags if t.get('tag_type') == 'ability'}
    if not know:
        return None
    excluded = {w['question_id']}
    excluded.update(r[0] for r in c.execute('select question_id from wrong_questions where student_id=?', (uid,)))
    excluded.update(r[0] for r in c.execute('select question_id from student_bank_trials where student_id=?', (uid,)))
    group = c.execute('select group_id from question_content_bindings where question_id=?', (w['question_id'],)).fetchone()
    if group:
        excluded.update(r[0] for r in c.execute('select question_id from question_content_bindings where group_id=?', (group[0],)))
    unverified = {r[0] for r in c.execute('''select b.question_id from question_content_bindings b
        join question_content_groups g on g.id=b.group_id join question_content_revisions r on r.id=g.current_revision_id
        where r.review_state!='verified' ''')}
    scores = {}
    for qid, kind, tag in c.execute('''select qt.question_id,qt.tag_type,qt.tag_id from question_tags qt
            join questions q on q.id=qt.question_id
            where q.school_id=? and qt.enabled=1 and qt.tag_type in ('knowledge','ability')''', (user['school_id'],)):
        if qid in excluded or qid in unverified:
            continue
        k, a = scores.get(qid, (0, 0))
        scores[qid] = (k + (tag in know and kind == 'knowledge'), a + (tag in ability and kind == 'ability'))
    ranked = [(k * 3 + a, hashlib.sha256((uid + qid).encode()).hexdigest(), qid) for qid, (k, a) in scores.items() if k]
    if not ranked:
        return None
    ranked.sort(key=lambda r: (-r[0], r[1]))
    from .question_seal import StudentSeal
    seal = StudentSeal(c, user['school_id'])
    from .challenge import exposure_for_legacy
    from .challenge_selection import family
    challenge_exposure = exposure_for_legacy(c, user)
    return next((qid for _,_,qid in ranked if not seal.blocks(qid)
                 and not (challenge_exposure and family(c,user['school_id'],qid) & challenge_exposure)),None)


def api(repo, user, action, p, groups, due):
    """Runs inside student_learning.api's transaction."""
    from . import student_learning
    c, uid = repo.conn, user['id']
    key = str(p.get('request_key', ''))
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', key):
        raise InvalidRequest('缺少有效提交标识')
    if action == 'daily-more':
        pol = policy(c, user)
        data = plan(repo, user, groups, due)
        cat = str(p.get('category') or '').strip()
        if cat not in ('choice', 'major'):
            cat = 'major' if (not data['choice'] and due and any(group_category(g) == 'major' for g in due)) else 'choice'
        ids = data[cat]
        current = [g for g in (_find(groups, i) for i in ids) if g]
        comp = today_completions(c, uid, groups)
        if any(g['id'] not in comp['done_ids'] for g in current):
            return {'url': 'app?module=today'}
        existing_ids = {w['id'] for c_key in ('choice', 'major') for i in data[c_key] for g in (_find(groups, i),) if g for w in g['members']}
        existing_ids.update(data['choice'])
        existing_ids.update(data['major'])
        pool = [g for g in due if group_category(g) == cat]
        n = pol['daily_choice_limit'] if cat == 'choice' else pol['daily_major_limit']
        extra = [g['id'] for g in pick(pool, _class_rates(c, user, pool), n, exclude=existing_ids)]
        if not extra:
            return {'url': 'app?module=today&empty=1'}
        data[cat] = ids + extra
        c.execute(
            'update student_daily_plans set items_json=?,updated_at=? where student_id=? and plan_date=?',
            (dumps(data), learning.now(), uid, str(today())),
        )
        return {'url': 'app?module=today'}
    if action == 'daily-similar':
        g = _find(groups, str(p.get('wrong_id', '')))
        if not g:
            raise StateConflict('错题不存在或已移出待复习队列')
        trial_key = 'similar-' + key
        old = c.execute(f'''select l.trial_id,l.wrong_id from daily_similar_links l
            join student_bank_trials t on t.id=l.trial_id
            where l.student_id=? and t.school_id=? and t.request_key=? and {REPORT_TRIAL}''',
            (uid, user['school_id'], trial_key)).fetchone()
        if old:
            if not any(w['id'] == old['wrong_id'] and not w['personal'] for w in g['members']):
                raise StateConflict('重复请求内容不一致')
            return {'url': 'app?trial=' + quote(old[0]) + '&back=today'}
        w = _eligible_member(g)
        if not w:
            raise StateConflict('先完成一次原题订正，下次复测时再换相似题')
        qid = similar_question(repo, user, w)
        if not qid:
            raise StateConflict('题库中暂时没有考查内容相似的题，请重做原题')
        url = student_learning._api(repo, user, 'bank-start', {'question_id': qid, 'request_key': trial_key}, similar=True)['url']
        tid = url.split('trial=', 1)[1]
        c.execute('insert into daily_similar_links values(?,?,?,?,?,?)',
                  ('similar-' + hashlib.sha256((uid + tid).encode()).hexdigest()[:20], uid, w['id'], w['question_id'], tid, learning.now()))
        return {'url': 'app?trial=' + quote(tid) + '&back=today'}
    raise InvalidRequest('未知学生操作')


def _title(c, g):
    w = g['anchor']
    number = ('第 %s 题' % g['number']) if g.get('number') else '错题'
    if w['personal']:
        return '题库试做 · ' + number
    row = c.execute('select title from assessment_sessions where id=?', (w['assessment_id'],)).fetchone()
    return (row[0] + ' · ' if row else '') + number


def _render_task_items(c, items, rates, attempts):
    from .student_learning import original_link, integration_buttons
    from .learning_views import form, hidden
    out = ['<ol class="daily-list">']
    for g, ok in items:
        top = max((w['progress']['count'] for w in g['members']), default=0)
        target = max((w['progress'].get('target', 5) for w in g['members']), default=5)
        is_retry = _is_retry_priority(g)
        if ok:
            badge, reason = '今日已完成', '明天以后再按间隔安排复测'
        elif is_retry:
            badge = '昨日错题重练 · 累计 %s / %s 次' % (top, target)
            reason = '上次重做错题，今天再次加入任务巩固（保留之前做对次数）' if top > 0 else '上次重做没做对，今天再次加入任务重点巩固'
        elif top >= 1:
            badge, reason = '间隔复测 · 第 %s / %s 次' % (top + 1, target), '之前已做对 %s 次，今天到期继续验证' % top
        else:
            badge = '首次订正'
            rate = _group_rate(g, rates)
            reason = ('同班 %d%% 的同学做对了，最容易拿回来的分' % round(rate * 100) if rate is not None and rate >= 0.6
                      else '同班 %d%% 的同学做对了' % round(rate * 100) if rate is not None else '你在题库试做时做错的题')
        tags_seen = set()
        daily_tags = []
        for kind, limit in (('knowledge', 3), ('ability', 2)):
            count_kind = 0
            for m in g['members']:
                for t in m.get('tag_list', []):
                    if t.get('tag_type') == kind and t.get('tag_id') and t.get('name'):
                        key = (kind, t['tag_id'])
                        if key in tags_seen:
                            continue
                        tags_seen.add(key)
                        daily_tags.append((kind, t['tag_id'], t['name']))
                        count_kind += 1
                        if count_kind >= limit:
                            break
                if count_kind >= limit:
                    break
        actions = ''
        if ok:
            records = [record for w in g['members'] for record in attempts.get(w['question_id'], [])]
            for i, (kind, aid, wid) in enumerate(records, 1):
                label = '重看相似题' if kind == 'trial' else '重看本次作答与原题'
                if len(records) > 1:
                    label += '（%s）' % i
                actions += original_link(kind, aid, 'today', label)
                if kind == 'trial':
                    actions += original_link('wrong', wid, 'today')
        else:
            actions = '<a class="daily-go" href="app?practice=%s&amp;back=today">%s</a>' % (quote(g['id']), '重做原题')
            actions += original_link('wrong', g['id'], 'today')
            if _eligible_member(g):
                actions += form('daily-similar', hidden('wrong_id', g['id']) + '<button type="submit" class="secondary">换一道相似题复测</button>')
        actions += ''.join(integration_buttons('wrong', w['question_id'], w['id'], w.get('part_label', ''))
                           for w in g['members'])
        tags_html = (
            '<p class="daily-tags">'
            + ''.join(
                '<a class="pill tag-link tag-link-%s" href="app?module=bank&amp;%s=%s" title="前往题库查看相关题目">%s</a>'
                % (esc(kind), esc(kind), quote(tid), esc(name))
                for kind, tid, name in daily_tags
            )
            + '</p>'
        ) if daily_tags else ''
        cls = ' is-done' if ok else (' is-retry' if is_retry else '')
        out.append('<li class="daily-item%s"><div class="daily-item-main"><span class="daily-badge">%s</span><h3>%s</h3><p>%s</p>%s</div><div class="daily-actions">%s</div></li>' % (
            cls, esc(badge), esc(_title(c, g)), esc(reason), tags_html, actions))
    out.append('</ol>')
    return ''.join(out)


def render(repo, user, all_groups, due, params):
    from .learning_views import form, hidden
    c, uid = repo.conn, user['id']
    value = lambda k: (params.get(k) or [''])[0]
    pol = policy(c, user)
    c_lim, m_lim = pol['daily_choice_limit'], pol['daily_major_limit']
    intervals_text = ' → '.join(str(x) for x in pol['intervals'])
    target_count = pol['target_count']

    active_groups = [g for g in all_groups if not g.get('is_deleted')]
    data = plan(repo, user, active_groups, due)
    comp = today_completions(c, uid, active_groups)
    done_ids = comp['done_ids']

    planned_groups = []
    seen_groups = set()
    choice_items = []
    major_items = []
    for cat, bucket in (('choice', choice_items), ('major', major_items)):
        for gid in data[cat]:
            g = _find(active_groups, gid)
            if g and g['id'] not in seen_groups:
                seen_groups.add(g['id'])
                ok = g['id'] in done_ids
                bucket.append((g, ok))
                planned_groups.append((g, ok))

    rates = _class_rates(c, user, [g for g, _ in planned_groups])
    done_choice = comp['done_choice']
    done_major = comp['done_major']
    avail_choice = len({g['id'] for g in due if group_category(g) == 'choice'} | {g['id'] for g, ok in choice_items if ok})
    avail_major = len({g['id'] for g in due if group_category(g) == 'major'} | {g['id'] for g, ok in major_items if ok})
    status = daily_status(done_choice, done_major, avail_choice, avail_major, pol)

    # A wrong-book redo can precede the first visit to today's plan.
    for g in active_groups:
        if g['id'] in done_ids and g['id'] not in seen_groups:
            bucket = major_items if group_category(g) == 'major' else choice_items
            bucket.append((g, True))

    mastered_total = sum(1 for g in active_groups if g.get('is_mastered') or all(w['progress'].get('is_mastered') for w in g['members']))
    reviewing = sum(1 for g in active_groups if not (g.get('is_mastered') or all(w['progress'].get('is_mastered') for w in g['members'])) and max((w['progress']['count'] for w in g['members']), default=0) >= 1)
    fresh = sum(1 for g in active_groups if not (g.get('is_mastered') or all(w['progress'].get('is_mastered') for w in g['members'])) and max((w['progress']['count'] for w in g['members']), default=0) == 0)
    days = streak(c, uid)

    out = ['<section class="daily-tasks" aria-labelledby="daily-title">']
    has_any = bool(planned_groups or comp['total_done'] > 0)
    if has_any:
        subtitle = '今日目标：完成 %s 道选择题，或 %s 道大题（实验/计算） · 错题本重做也自动计入' % (c_lim, m_lim)
    else:
        subtitle = '今天没有到期的错题'
    out.append('<header class="daily-head"><div><h2 id="daily-title">今日任务</h2><p class="daily-sub">%s</p></div>' % esc(subtitle))
    if has_any:
        badge_text = '今日已达标' if status == 'met' else ('进行中' if status == 'partial' else '待开始')
        out.append(
            '<div class="daily-progress daily-progress-dual" role="group" aria-label="今日进度">'
            '<span class="daily-goal-badge status-%s">%s</span>'
            '<div class="daily-progress-tracks">'
            '<div><small>选择题</small><strong>%s / %s</strong><meter min="0" max="%s" value="%s">%s / %s</meter></div>'
            '<div><small>大题（实验/计算）</small><strong>%s / %s</strong><meter min="0" max="%s" value="%s">%s / %s</meter></div>'
            '</div></div>'
            % (
                esc(status), esc(badge_text),
                done_choice, c_lim, c_lim, min(done_choice, c_lim), done_choice, c_lim,
                done_major, m_lim, m_lim, min(done_major, m_lim), done_major, m_lim,
            )
        )
    out.append('</header>')
    if has_any:
        out.append('<ul class="daily-stats"><li><strong>%s</strong><span>连续练习天数</span></li><li><strong>%s</strong><span>已掌握错题</span></li>'
                   '<li><strong>%s</strong><span>复测进行中</span></li><li><strong>%s</strong><span>待首次订正</span></li></ul>' % (days, mastered_total, reviewing, fresh))
    if value('completed'):
        out.append('<p class="daily-status" role="status">本轮练习已提交。</p>')
    if value('empty'):
        out.append('<p class="daily-status" role="status">当前关注范围内没有更多到期的错题了。</p>')

    pending = [g for g, ok in planned_groups if not ok]
    done_in_plan = sum(1 for _, ok in planned_groups if ok)
    if status == 'met':
        out.append('<div class="daily-done"><p><strong>今天的目标已达标！</strong>%s</p><div class="daily-more-actions">' % (
            '还可继续完成其余待练题或加练一组。' if pending else '今天的任务已全部完成，下次复测会按间隔安排。'
        ))
        planned_ids = {g['id'] for g, _ in planned_groups}
        if any(g['id'] not in planned_ids and group_category(g) == 'choice' for g in due) and not any(not ok for _, ok in choice_items):
            out.append(form('daily-more', hidden('category', 'choice') + '<button type="submit">再来 %s 道选择题</button>' % c_lim))
        if any(g['id'] not in planned_ids and group_category(g) == 'major' for g in due) and not any(not ok for _, ok in major_items):
            out.append(form('daily-more', hidden('category', 'major') + '<button type="submit" class="secondary">再来 %s 道大题</button>' % m_lim))
        out.append('</div></div>')
    if pending:
        rest = [g['id'] for g in pending[1:]]
        out.append('<a class="daily-start-all" href="app?practice=%s&amp;queue=%s&amp;back=today">%s</a>' % (
            quote(pending[0]['id']), quote(','.join(rest)), '开始今日任务' if not done_in_plan else '继续今日任务'))
    elif not has_any:
        out.append('<p class="daily-empty">可以去<a href="app?module=bank">题库</a>试做新题，或在<a href="app?module=starmap">知识星图</a>里看看薄弱星区。</p>')

    if choice_items:
        out.append('<section class="daily-bucket"><h3>选择题巩固（每日建议 %s 题）</h3>%s</section>' % (c_lim, _render_task_items(c, choice_items, rates, comp['attempts'])))
    if major_items:
        out.append('<section class="daily-bucket"><h3>实验 / 计算大题（每日建议 %s 题）</h3>%s</section>' % (m_lim, _render_task_items(c, major_items, rates, comp['attempts'])))

    reset_desc = '中途做错会重置进度从头开始。' if pol['reset_on_wrong'] else '中途做错<strong>不清空前面已累计的正确次数</strong>，并会在第二天优先将该题再次加入当天错题。'
    out.append(
        '<details class="daily-rules"><summary>错题怎样才算“已掌握”？</summary><ul>'
        '<li>每日目标：完成 <strong>%s 道选择题</strong>，或者 <strong>%s 道大题（实验/计算）</strong>即算今日达标；从今日任务或错题本自行筛选重做均自动计入。</li>'
        '<li>自动掌握规则：同一道错题需隔天以上独立做对累计 <strong>%s 次</strong>（间隔 <strong>%s</strong> 天），累计达标自动标记为已掌握；也可以在错题本中手动标记「本题我已掌握，不需要再复习」。</li>'
        '<li>%s</li>'
        '<li>选择题由系统判对错；实验、填空与计算大题在纸上完成后，查看参考答案（或对照讲评）如实标注「我做对了 / 我做错了」。</li>'
        '<li>原题订正过一次后，后续复测可换一道考查内容相似的题库题，做对同样计数。</li>'
        '</ul></details>' % (c_lim, m_lim, target_count, esc(intervals_text), reset_desc)
    )
    out.append('</section>')
    return ''.join(out)
