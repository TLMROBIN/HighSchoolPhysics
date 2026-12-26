"""Teacher supervision workspace: daily/weekly wrong-question progress, accuracy,
weak knowledge points, class review policy settings, and direct links to each student's star map.
"""
from collections import defaultdict
from datetime import datetime, timedelta
from html import escape
import json
import sqlite3
from urllib.parse import quote

from .errors import InvalidRequest, PermissionDenied
from .repository import loads
from . import daily, learning
from .question_content import snapshot_contents_bulk
from .question_types import BANK_TYPES

ASSET_VERSION = '20261207-teacher-supervision-v2'
MAJOR_KINDS = daily.MAJOR_KINDS


def _stamp_date(ts):
    if not ts:
        return None
    try:
        return learning.day(ts)
    except ValueError:
        return None


def _redo_outcome_on(attempt, ref_date):
    reviewed_on = _stamp_date(attempt.get('reviewed_at'))
    return 'pending' if reviewed_on and reviewed_on > ref_date else attempt['outcome']


def _week_bounds(ref_date):
    start = ref_date - timedelta(days=ref_date.weekday())
    end = start + timedelta(days=6)
    days = [{'date': str(start + timedelta(days=i)), 'label': '周' + '一二三四五六日'[i]} for i in range(7)]
    return start, end, days


def _node_catalog(c, school_id):
    rows = c.execute(
        '''select id, parent_id, name, level, stable_code
           from knowledge_nodes
           where school_id=? and enabled=1 and deleted_at is null
           order by stable_code, id''',
        (school_id,),
    ).fetchall()
    by_id = {r['id']: dict(r) for r in rows}
    result = {}
    for nid, node in by_id.items():
        curr = node
        seen = set()
        chapter = node['name']
        while curr and curr['id'] not in seen:
            seen.add(curr['id'])
            if curr['level'] == 2:
                chapter = curr['name']
                break
            parent = by_id.get(curr.get('parent_id'))
            if not parent:
                chapter = curr['name']
                break
            curr = parent
        result[nid] = {
            'id': nid,
            'name': node['name'],
            'level': node['level'],
            'chapter': chapter,
            'sort': node.get('stable_code') or nid,
        }
    return result


# A similar trial belongs to its original wrong, even though its question differs.
_REPORT_TRIAL = """t.source in ('legacy','bank','similar') and not exists (
    select 1 from daily_similar_links link where link.trial_id=t.id and
      (link.student_id!=t.student_id or not (
      exists(select 1 from wrong_questions ow where ow.student_id=t.student_id
        and ow.school_id=t.school_id and ow.id=link.wrong_id and ow.question_id=link.question_id)
      or exists(select 1 from student_personal_wrongs pw join student_bank_trials ot on ot.id=pw.trial_id
        where pw.id=link.wrong_id and pw.student_id=t.student_id and ot.student_id=t.student_id
          and ot.school_id=t.school_id and ot.question_id=link.question_id and ot.source in ('legacy','bank','similar')))))"""


def build(repo, user, params=None):
    """Build scoped daily/weekly/overall supervision data for all enrolled students."""
    params = params or {}
    if user.get('role') not in ('teacher', 'admin') or user.get('status', 'active') != 'active':
        raise PermissionDenied('需要教师或管理员身份')

    c = repo.conn
    school_id = user['school_id']
    value = lambda k: (params.get(k) or [''])[0]

    available_ids = {r['id'] for r in repo.class_groups(user['id'])}
    classes = [
        dict(r)
        for r in c.execute(
            '''select g.id, g.name, g.grade
               from class_groups g
               where g.school_id=?
               order by exists(
                   select 1 from users u where u.class_id=g.id and u.role='student' and u.status='active'
               ) desc, g.grade, g.name, g.id''',
            (school_id,),
        )
        if r['id'] in available_ids
    ]
    class_map = {cls['id']: cls for cls in classes}
    class_id = value('class_id')
    if class_id and class_id not in class_map:
        raise PermissionDenied('不能查看未授权班级的学情')

    period = value('period') or 'day'
    if period not in ('day', 'week', 'all'):
        raise InvalidRequest('请选择按日、按周或总体进度')

    today_local = daily.today()
    raw_date = value('date') or str(today_local)
    try:
        target_date = datetime.strptime(raw_date, '%Y-%m-%d').date()
    except ValueError:
        raise InvalidRequest('日期格式无效，请使用 YYYY-MM-DD')

    week_start, week_end, week_days = _week_bounds(target_date)
    if period == 'day':
        win_start, win_end = target_date, target_date
    elif period == 'week':
        win_start, win_end = week_start, week_end
    else:
        win_start, win_end = None, None

    as_of = min(win_end or today_local, today_local)

    target_class_ids = [class_id] if class_id else [cls['id'] for cls in classes]
    class_policies = {cid: learning.class_policy(c, cid) for cid in [cls['id'] for cls in classes]}

    students_rows = []
    if target_class_ids:
        marks = ','.join('?' for _ in target_class_ids)
        students_rows = [
            dict(r)
            for r in c.execute(
                f'''select id, display_name, student_no, class_id
                    from users
                    where school_id=? and role='student' and status='active' and class_id in ({marks})
                    order by class_id, student_no, display_name, id''',
                (school_id, *target_class_ids),
            )
        ]

    node_catalog = _node_catalog(c, school_id)
    student_ids = [r['id'] for r in students_rows]
    if not student_ids:
        return {
            'classes': [
                dict(cls, policy=class_policies[cls['id']])
                for cls in classes
            ],
            'selected_class_id': class_id,
            'period': period,
            'date': str(target_date),
            'today': str(today_local),
            'week_start': str(week_start),
            'week_end': str(week_end),
            'week_days': week_days,
            'summary': {
                'total_students': 0,
                'met_students': 0,
                'partial_students': 0,
                'none_students': 0,
                'no_due_students': 0,
                'met_rate': None,
                'period_attempts': 0,
                'period_correct': 0,
                'period_accuracy': None,
                'auto_attempts': 0,
                'auto_correct': 0,
                'self_attempts': 0,
                'self_correct': 0,
                'auto_mastered_total': 0,
                'manual_mastered_total': 0,
                'unmastered_total': 0,
                'deleted_total': 0,
                'weak_topics': [],
            },
            'students': [],
            'topics_summary': [],
        }

    # Batch load all scoped data in chunks of 400 student IDs.
    responses_by_student = defaultdict(list)
    exam_wrongs_by_student = defaultdict(list)
    personal_wrongs_by_student = defaultdict(list)
    mastered_by_student = defaultdict(dict)
    deleted_by_student = defaultdict(dict)
    exam_redos_by_student = defaultdict(list)
    personal_redos_by_student = defaultdict(list)
    similar_links_by_student = defaultdict(list)
    bank_trial_dates_by_student = defaultdict(set)
    self_weak_by_student = defaultdict(lambda: defaultdict(int))

    snapshot_ids_all = set()
    question_ids_all = set()

    for start in range(0, len(student_ids), 400):
        batch = student_ids[start:start + 400]
        ph = ','.join('?' for _ in batch)

        for r in c.execute(
            f'''select r.id, r.student_id, r.assessment_id, r.question_id, r.snapshot_id, r.outcome,
                       coalesce(r.effective_from, r.created_at) as ts,
                       s.question_version, s.tag_snapshot_json, s.stem, s.grading_rule_json
                from student_responses r
                join assessment_sessions a on a.id=r.assessment_id
                join assessment_participants p on p.assessment_id=r.assessment_id and p.student_id=r.student_id
                join question_version_snapshots s on s.id=r.snapshot_id
                where r.school_id=? and a.grading_status='published' and p.status='present'
                  and r.student_id in ({ph})''',
            (school_id, *batch),
        ):
            d = dict(r)
            responses_by_student[d['student_id']].append(d)
            snapshot_ids_all.add(d['snapshot_id'])
            question_ids_all.add(d['question_id'])

        for r in c.execute(
            f'''select w.id, w.student_id, w.assessment_id, w.question_id, w.response_id, w.created_at,
                       s.id as snapshot_id, s.question_version, s.stem, s.grading_rule_json, s.tag_snapshot_json,
                       coalesce(r.effective_from, r.created_at) as ts, a.title as assessment_title
                from wrong_questions w
                join assessment_sessions a on a.id=w.assessment_id
                join student_responses r on r.id=w.response_id
                join question_version_snapshots s on s.id=r.snapshot_id
                where w.school_id=? and w.is_active=1 and a.grading_status='published'
                  and w.student_id in ({ph})
                order by w.created_at desc, w.id''',
            (school_id, *batch),
        ):
            d = dict(r)
            d['kind'] = loads(d['grading_rule_json'], {}).get('type', 'fill')
            d['tag_list'] = loads(d['tag_snapshot_json'], [])
            d['personal'] = False
            exam_wrongs_by_student[d['student_id']].append(d)
            snapshot_ids_all.add(d['snapshot_id'])
            question_ids_all.add(d['question_id'])

        for r in c.execute(
            f'''select w.id, w.student_id, w.trial_id, w.created_at,
                       t.question_id, t.question_version, t.revision_id, t.child_key,
                       t.document_json, t.tags_json, t.question_type, t.submitted_at
                from student_personal_wrongs w
                join student_bank_trials t on t.id=w.trial_id
                where {_REPORT_TRIAL} and t.student_id=w.student_id and t.school_id=? and w.student_id in ({ph})
                order by w.created_at desc, w.id''',
            (school_id, *batch),
        ):
            d = dict(r)
            doc = loads(d['document_json'], {})
            d['stem'] = doc.get('stem_md', '')
            d['kind'] = d['question_type']
            d['tag_list'] = loads(d['tags_json'], [])
            d['personal'] = True
            d['assessment_title'] = '题库试做'
            personal_wrongs_by_student[d['student_id']].append(d)
            question_ids_all.add(d['question_id'])

        for r in c.execute(
            f'select student_id, wrong_id, mastered_at from student_mastered_wrongs where student_id in ({ph})',
            batch,
        ):
            mastered_by_student[r['student_id']][r['wrong_id']] = r['mastered_at']

        try:
            for r in c.execute(
                f'select student_id, wrong_id, deleted_at from student_deleted_wrongs where student_id in ({ph})',
                batch,
            ):
                deleted_by_student[r['student_id']][r['wrong_id']] = r['deleted_at']
        except sqlite3.OperationalError:
            pass

        for r in c.execute(
            f'''select a.id, a.student_id, a.wrong_question_id, a.outcome, a.purpose, a.self_reported,
                       a.submitted_at, a.request_key, a.reviewed_at,
                       w.question_id, w.is_active, s.question_version, s.stem, s.grading_rule_json, s.tag_snapshot_json
                from redo_attempts a
                join wrong_questions w on w.id=a.wrong_question_id
                join student_responses r on r.id=w.response_id
                join question_version_snapshots s on s.id=r.snapshot_id
                where a.school_id=? and a.student_id in ({ph})
                order by a.submitted_at, a.id''',
            (school_id, *batch),
        ):
            d = dict(r)
            d['kind'] = loads(d['grading_rule_json'], {}).get('type', 'fill')
            d['tag_list'] = loads(d['tag_snapshot_json'], [])
            exam_redos_by_student[d['student_id']].append(d)
            question_ids_all.add(d['question_id'])

        for r in c.execute(
            f'''select pr.id, pr.student_id, pr.wrong_id, pr.outcome, pr.purpose, pr.self_reported,
                       pr.submitted_at, pr.request_key,
                       t.question_id, t.question_version, t.question_type, t.document_json, t.tags_json
                from student_personal_redos pr
                join student_personal_wrongs pw on pw.id=pr.wrong_id
                join student_bank_trials t on t.id=pw.trial_id
                where {_REPORT_TRIAL} and pw.student_id=pr.student_id and t.student_id=pr.student_id and t.school_id=? and pr.student_id in ({ph})
                order by pr.submitted_at, pr.id''',
            (school_id, *batch),
        ):
            d = dict(r)
            d['kind'] = d['question_type']
            d['stem'] = loads(d['document_json'], {}).get('stem_md', '')
            d['tag_list'] = loads(d['tags_json'], [])
            personal_redos_by_student[d['student_id']].append(d)
            question_ids_all.add(d['question_id'])

        try:
            for r in c.execute(
                f'''select l.student_id, l.wrong_id, l.question_id, t.submitted_at, t.outcome, t.viewed_at, t.purpose,
                           t.question_type, t.document_json, t.tags_json
                    from daily_similar_links l
                    join student_bank_trials t on t.id=l.trial_id
                    where {_REPORT_TRIAL} and l.student_id=t.student_id and t.school_id=? and l.student_id in ({ph})
                      and t.outcome is not null and t.submitted_at is not null
                    order by t.submitted_at''',
                (school_id, *batch),
            ):
                d = dict(r)
                d['kind'] = d['question_type']
                d['purpose'] = daily.similar_purpose(d['kind'], d['viewed_at'], d['submitted_at'],d['purpose'])
                d['stem'] = loads(d['document_json'], {}).get('stem_md', '')
                d['tag_list'] = loads(d['tags_json'], [])
                similar_links_by_student[d['student_id']].append(d)
                question_ids_all.add(d['question_id'])
        except sqlite3.OperationalError:
            pass

        for r in c.execute(
            f'''select t.student_id, t.submitted_at from student_bank_trials t
                where {_REPORT_TRIAL} and t.school_id=? and t.student_id in ({ph}) and t.submitted_at is not null''',
            (school_id, *batch),
        ):
            ld = _stamp_date(r['submitted_at'])
            if ld:
                bank_trial_dates_by_student[r['student_id']].add(ld)

        try:
            seen_scopes = set()
            for r in c.execute(
                f'''select e.student_id, e.scope_key, e.tag_ids_json, e.created_at,e.sources_json
                    from student_weak_knowledge_events e
                    where e.school_id=? and e.student_id in ({ph})
                    order by e.revision desc''',
                (school_id, *batch),
            ):
                from .wrong_causes import teacher_sources
                if not teacher_sources(c,school_id,r['student_id'],r['sources_json']):continue
                scope = (r['student_id'], r['scope_key'])
                marked_on = _stamp_date(r['created_at'])
                if scope in seen_scopes or not marked_on or marked_on > as_of:
                    continue
                seen_scopes.add(scope)
                for tid in loads(r['tag_ids_json'], []):
                    self_weak_by_student[r['student_id']][tid] += 1
        except sqlite3.OperationalError:
            pass

    bank_kinds = {}
    qlist = list(question_ids_all)
    for start in range(0, len(qlist), 400):
        chunk = qlist[start:start + 400]
        ph = ','.join('?' for _ in chunk)
        bank_kinds.update(c.execute(f'select id, bank_type from questions where id in ({ph})', chunk).fetchall())

    contents = snapshot_contents_bulk(c, list(snapshot_ids_all), school_id) if snapshot_ids_all else {}

    def _category_for(qid, fallback_kind):
        bk = bank_kinds.get(qid, 'unknown')
        fk = 'structured' if bk == 'solution' else bk if bk != 'unknown' else fallback_kind
        return 'major' if (fk in MAJOR_KINDS or fallback_kind in MAJOR_KINDS) else 'choice'

    student_records = []
    class_topic_agg = {}

    for stu in students_rows:
        sid = stu['id']
        cid = stu['class_id'] or ''
        cls_name = (class_map.get(cid) or {}).get('name', '未分班')
        pol = class_policies.get(cid, learning.class_policy(c, None))
        mastered_map = mastered_by_student[sid]
        deleted_map = deleted_by_student[sid]

        originals_map = defaultdict(list)
        for r in responses_by_student[sid]:
            if r['outcome'] in ('wrong', 'blank'):
                originals_map[(r['question_id'], r['question_version'])].append(r['ts'])

        attempts_map = defaultdict(list)
        for a in exam_redos_by_student[sid]:
            attempts_map[(a['question_id'], a['question_version'])].append(a)

        similar_map = defaultdict(list)
        for s_item in similar_links_by_student[sid]:
            if s_item['purpose'] == 'verify':
                similar_map[s_item['wrong_id']].append((s_item['submitted_at'], s_item['outcome']))

        personal_redos_by_wid = defaultdict(list)
        for pr in personal_redos_by_student[sid]:
            personal_redos_by_wid[pr['wrong_id']].append(pr)

        # Keep older sources as fallbacks for dates before a duplicate wrong was recorded.
        candidates = []
        for source in (*exam_wrongs_by_student[sid], *personal_wrongs_by_student[sid]):
            w = dict(source)
            qid = w['question_id']
            if w['personal']:
                doc = loads(w['document_json'], {})
                w['source_date'] = _stamp_date(w['created_at'])
                w['originals'] = [w['submitted_at'] or w['created_at']]
                w['attempts'] = personal_redos_by_wid.get(w['id'], ())
                w['similar'] = similar_map.get(w['id'], ())
            else:
                content = contents.get(w['snapshot_id']) or {}
                w['revision_id'] = content.get('revision_id')
                doc = content.get('document', {})
                w['source_date'] = _stamp_date(w['ts'])
                key = (qid, w['question_version'])
                w['originals'] = originals_map.get(key, ())
                w['attempts'] = attempts_map.get(key, ())
                w['similar'] = similar_map.get(w['id'], ())
            w['group_key'] = ('revision:' + w['revision_id']) if w['revision_id'] and doc.get('children') else 'question:' + qid
            w['category'] = _category_for(qid, w['kind'])
            w['mastered_at'] = mastered_map.get(w['id'], '')
            w['deleted_at'] = deleted_map.get(w['id'], '')
            w['mastered_on'] = _stamp_date(w['mastered_at'])
            w['deleted_on'] = _stamp_date(w['deleted_at'])
            candidates.append(w)

        def groups_on(ref_date):
            unique = {}
            groups = {}
            for w in candidates:
                qid = w['question_id']
                if qid in unique or not w['source_date'] or w['source_date'] > ref_date:
                    continue
                prog = learning._evaluate_progress(
                    w['originals'],
                    [(a['submitted_at'], _redo_outcome_on(a, ref_date), a['purpose'], bool(a.get('is_active', True)))
                     for a in w['attempts']],
                    w['similar'],
                    bool(w['mastered_on'] and w['mastered_on'] <= ref_date),
                    ref_date,
                    is_deleted=bool(w['deleted_on'] and w['deleted_on'] <= ref_date),
                    intervals=pol['intervals'],
                    reset_on_wrong=pol['reset_on_wrong'],
                    as_of=True,
                )
                item = dict(w, progress=prog)
                unique[qid] = item
                g = groups.setdefault(w['group_key'], {
                    'key': w['group_key'], 'members': [], 'stem': w['stem'],
                    'title': w.get('assessment_title') or '', 'category': 'choice',
                })
                g['members'].append(item)
                if w['category'] == 'major':
                    g['category'] = 'major'

            for g in groups.values():
                states = [m['progress'] for m in g['members']]
                g['is_deleted'] = any(p['is_deleted'] for p in states)
                g['manually_mastered'] = not g['is_deleted'] and any(p['manually_mastered'] for p in states)
                g['auto_mastered'] = not g['is_deleted'] and all(p['auto_mastered'] for p in states)
                g['is_mastered'] = not g['is_deleted'] and (
                    g['manually_mastered'] or all(p['is_mastered'] for p in states)
                )
                g['available'] = not g['is_deleted'] and not g['is_mastered'] and any(p['available'] for p in states)
                g['pending'] = not g['is_deleted'] and any(p['pending'] for p in states)
                g['min_count'] = min(p['count'] for p in states)
            return unique, groups

        unique_wrongs, groups = groups_on(as_of)
        active_groups = [g for g in groups.values() if not g['is_deleted']]
        deleted_groups = [g for g in groups.values() if g['is_deleted']]
        qid_to_group = {qid: w['group_key'] for qid, w in unique_wrongs.items()}

        # Redo events by date (exam redos + personal redos + similar links).
        redo_events = []
        activity_dates = set(bank_trial_dates_by_student[sid])

        for a in exam_redos_by_student[sid]:
            ld = _stamp_date(a['submitted_at'])
            if not ld:
                continue
            activity_dates.add(ld)
            gkey = qid_to_group.get(a['question_id'], 'question:' + a['question_id'])
            rk = a.get('request_key') or ''
            batch_key = (ld, 'group:' + rk.split(':')[1] + ':' + gkey) if rk.startswith('group:') and ':' in rk else (ld, 'attempt:' + a['id'])
            redo_events.append({
                'date': ld,
                'ts': a['submitted_at'],
                'question_id': a['question_id'],
                'group_key': gkey,
                'batch_key': batch_key,
                'category': _category_for(a['question_id'], a['kind']),
                'kind': a['kind'],
                'outcome': a['outcome'],
                'reviewed_at': a['reviewed_at'],
                'purpose': a['purpose'],
                'self_reported': bool(a['self_reported']),
                'stem': a['stem'],
                'tag_list': a['tag_list'],
                'source': '重做',
            })

        for pr in personal_redos_by_student[sid]:
            ld = _stamp_date(pr['submitted_at'])
            if not ld:
                continue
            activity_dates.add(ld)
            gkey = qid_to_group.get(pr['question_id'], 'question:' + pr['question_id'])
            rk = pr.get('request_key') or ''
            batch_key = (ld, 'group:' + rk.split(':')[1] + ':' + gkey) if rk.startswith('group:') and ':' in rk else (ld, 'personal:' + pr['id'])
            redo_events.append({
                'date': ld,
                'ts': pr['submitted_at'],
                'question_id': pr['question_id'],
                'group_key': gkey,
                'batch_key': batch_key,
                'category': _category_for(pr['question_id'], pr['kind']),
                'kind': pr['kind'],
                'outcome': pr['outcome'],
                'purpose': pr['purpose'],
                'self_reported': bool(pr['self_reported']),
                'stem': pr['stem'],
                'tag_list': pr['tag_list'],
                'source': '题库重做',
            })

        for sm in similar_links_by_student[sid]:
            ld = _stamp_date(sm['submitted_at'])
            if not ld:
                continue
            activity_dates.add(ld)
            gkey = qid_to_group.get(sm['question_id'], 'question:' + sm['question_id'])
            redo_events.append({
                'date': ld,
                'ts': sm['submitted_at'],
                'question_id': sm['question_id'],
                'group_key': gkey,
                'batch_key': (ld, 'similar:' + sm['question_id'] + ':' + sm['submitted_at']),
                'category': _category_for(sm['question_id'], sm['kind']),
                'kind': sm['kind'],
                'outcome': sm['outcome'],
                'purpose': sm['purpose'],
                'self_reported': sm['kind'] not in ('single_choice', 'multiple_choice'),
                'stem': sm['stem'],
                'tag_list': sm['tag_list'],
                'source': '相似题复测',
            })

        streak_day = as_of if as_of in activity_dates else as_of - timedelta(days=1)
        streak_count = 0
        while streak_day in activity_dates:
            streak_count += 1
            streak_day -= timedelta(days=1)

        # Daily breakdown for the 7-day week grid.
        events_by_day = defaultdict(list)
        for ev in redo_events:
            events_by_day[ev['date']].append(ev)

        avail_choice_now = sum(1 for g in active_groups if g['available'] and g['category'] == 'choice')
        avail_major_now = sum(1 for g in active_groups if g['available'] and g['category'] == 'major')

        week_grid = []
        days_met = 0
        for wd in week_days:
            d_obj = datetime.strptime(wd['date'], '%Y-%m-%d').date()
            day_evs = events_by_day.get(d_obj, [])
            confirmed_evs = [ev for ev in day_evs if _redo_outcome_on(ev, d_obj) in ('correct', 'wrong', 'blank')]
            dc = dm = 0
            if d_obj > today_local:
                d_status = 'future'
            else:
                daily_wrongs, daily_groups = (unique_wrongs, groups) if d_obj == as_of else groups_on(d_obj)
                practiced_qids = {ev['question_id'] for ev in day_evs}
                done = {'choice': set(), 'major': set()}
                available = {'choice': set(), 'major': set()}
                for qid in practiced_qids & daily_wrongs.keys():
                    g = daily_groups[daily_wrongs[qid]['group_key']]
                    if not g['is_deleted']:
                        done[g['category']].add(g['key'])
                for g in daily_groups.values():
                    if g['available']:
                        available[g['category']].add(g['key'])
                dc, dm = len(done['choice']), len(done['major'])
                d_status = daily.daily_status(
                    dc, dm, len(available['choice'] | done['choice']), len(available['major'] | done['major']), pol
                )
            if d_status == 'met':
                days_met += 1
            week_grid.append({
                'date': wd['date'],
                'label': wd['label'],
                'done_choice': dc,
                'done_major': dm,
                'attempts': len(confirmed_evs),
                'correct': sum(1 for ev in confirmed_evs if _redo_outcome_on(ev, d_obj) == 'correct'),
                'status': d_status,
            })

        # Period metrics.
        period_events = [
            dict(ev, outcome=_redo_outcome_on(ev, as_of)) for ev in redo_events
            if ev['date'] <= as_of and (not win_start or ev['date'] >= win_start)
        ]
        # Distinct (date, group_key) completions in period so multi-day practice accumulates across days in a week.
        period_choice_done = len({(ev['date'], ev['group_key']) for ev in period_events if ev['category'] == 'choice'})
        period_major_done = len({(ev['date'], ev['group_key']) for ev in period_events if ev['category'] == 'major'})

        # Deduplicate group multi-part sub-submissions into logical attempt stats OR count each unit?
        # Count confirmed submission units so multi-part accuracy reflects actual subquestions; also track distinct questions.
        confirmed_period = [ev for ev in period_events if ev['outcome'] in ('correct', 'wrong', 'blank')]
        p_attempts = len(confirmed_period)
        p_correct = sum(1 for ev in confirmed_period if ev['outcome'] == 'correct')
        auto_evs = [ev for ev in confirmed_period if not ev['self_reported']]
        self_evs = [ev for ev in confirmed_period if ev['self_reported']]
        auto_attempts, auto_correct = len(auto_evs), sum(1 for ev in auto_evs if ev['outcome'] == 'correct')
        self_attempts, self_correct = len(self_evs), sum(1 for ev in self_evs if ev['outcome'] == 'correct')

        if period == 'day':
            day_grid_entry = next((g for g in week_grid if g['date'] == str(target_date)), None)
            day_status = day_grid_entry['status'] if day_grid_entry else 'none'
        elif period == 'week':
            if days_met >= 5 or (days_met > 0 and not any(g['available'] for g in active_groups)):
                day_status = 'met'
            elif days_met > 0 or p_attempts > 0:
                day_status = 'partial'
            elif not active_groups:
                day_status = 'no_due'
            else:
                day_status = 'none'
        else:
            if active_groups and all(g['is_mastered'] for g in active_groups):
                day_status = 'met'
            elif p_attempts > 0 or any(g['min_count'] >= 1 for g in active_groups):
                day_status = 'partial'
            elif not active_groups:
                day_status = 'no_due'
            else:
                day_status = 'none'

        unmastered_groups = [g for g in active_groups if not g['is_mastered']]
        mastered_groups = [g for g in active_groups if g['is_mastered']]
        auto_mastered_cnt = sum(1 for g in mastered_groups if g['auto_mastered'])
        manual_mastered_cnt = len(mastered_groups) - auto_mastered_cnt
        deleted_cnt = len(deleted_groups)
        due_cnt = sum(1 for g in unmastered_groups if g['available'])
        pending_cnt = sum(1 for g in active_groups if g['pending'])

        # Stage distribution (legacy compatibility: 0=0 passes, 1=1 pass, 2=2..(target-1) passes, 3=mastered).
        stages = [0, 0, 0, 0]
        for g in active_groups:
            if g['is_mastered']:
                stages[3] += 1
            elif g['min_count'] >= 2:
                stages[2] += 1
            elif g['min_count'] == 1:
                stages[1] += 1
            else:
                stages[0] += 1

        # Unified per-knowledge-topic evidence (initial vs review-updated mastery).
        topic_stats = {}
        def _tstat(tid):
            if tid not in topic_stats:
                meta = node_catalog.get(tid, {})
                topic_stats[tid] = {
                    'id': tid,
                    'tag': meta.get('name') or tid,
                    'chapter': meta.get('chapter') or '',
                    'sort': meta.get('sort') or tid,
                    'questions': set(),
                    'initial': 0,
                    'correct': 0,
                    'review_sum': 0.0,
                    'verify': 0,
                    'verified': 0,
                    'pending': 0,
                    'consolidated': set(),
                    'manual_only': 0,
                    'pending_wrong': 0,
                    'redo_wrong': 0,
                    'self_weak': self_weak_by_student[sid].get(tid, 0),
                }
            return topic_stats[tid]

        for r in responses_by_student[sid]:
            response_date = _stamp_date(r['ts'])
            if not response_date or response_date > as_of or r['outcome'] not in ('correct', 'wrong', 'blank'):
                continue
            qid = r['question_id']
            w = unique_wrongs.get(qid)
            if r['outcome'] == 'correct':
                rev_credit = 1.0
                manual_only = False
                pending_w = False
            elif w and not w['progress'].get('is_deleted'):
                p = w['progress']
                if p.get('auto_mastered'):
                    rev_credit = 1.0
                    manual_only = False
                    pending_w = False
                elif p['count'] >= 1:
                    rev_credit = 0.5
                    manual_only = False
                    pending_w = not p.get('manually_mastered')
                else:
                    rev_credit = 0.0
                    manual_only = bool(p.get('manually_mastered'))
                    pending_w = not p.get('manually_mastered')
            else:
                rev_credit = 0.0
                manual_only = False
                pending_w = False

            seen_tags = set()
            for t in loads(r['tag_snapshot_json'], []):
                if t.get('tag_type') != 'knowledge' or not t.get('tag_id'):
                    continue
                tid = t['tag_id']
                if tid in seen_tags:
                    continue
                seen_tags.add(tid)
                ts = _tstat(tid)
                if tid not in node_catalog and t.get('name'):
                    ts['tag'] = t['name']
                ts['questions'].add(qid)
                ts['initial'] += 1
                ts['correct'] += int(r['outcome'] == 'correct')
                ts['review_sum'] += rev_credit
                if manual_only:
                    ts['manual_only'] += 1
                if pending_w:
                    ts['pending_wrong'] += 1
                if rev_credit >= 1.0 and r['outcome'] != 'correct':
                    ts['consolidated'].add(qid)

        # Count verify attempts & period wrong redos per tag.
        for a in exam_redos_by_student[sid]:
            seen_tags = set()
            ld = _stamp_date(a['submitted_at'])
            if not ld or ld > as_of:
                continue
            outcome = _redo_outcome_on(a, as_of)
            in_period = not win_start or ld >= win_start
            for t in a['tag_list']:
                if t.get('tag_type') != 'knowledge' or not t.get('tag_id'):
                    continue
                tid = t['tag_id']
                if tid in seen_tags:
                    continue
                seen_tags.add(tid)
                ts = _tstat(tid)
                if a['purpose'] == 'verify':
                    if outcome == 'pending':
                        ts['pending'] += 1
                    else:
                        ts['verify'] += 1
                        ts['verified'] += int(outcome == 'correct')
                if in_period and outcome in ('wrong', 'blank'):
                    ts['redo_wrong'] += 1

        for tid, sw_cnt in self_weak_by_student[sid].items():
            if sw_cnt > 0:
                _tstat(tid)

        topics_list = []
        for tid, ts in topic_stats.items():
            qcount = len(ts['questions'])
            first_rate = (ts['correct'] / ts['initial']) if ts['initial'] else None
            current_rate = (ts['review_sum'] / ts['initial']) if ts['initial'] else None
            if ts['initial'] < 2 or qcount < 2:
                level = 'none'
            elif current_rate < 0.50:
                level = 'weak'
            elif current_rate < 0.80:
                level = 'shaky'
            else:
                level = 'solid'
            topics_list.append({
                'id': tid,
                'tag': ts['tag'],
                'chapter': ts['chapter'],
                'questions': qcount,
                'initial': ts['initial'],
                'correct': ts['correct'],
                'first_rate': round(first_rate, 3) if first_rate is not None else None,
                'current_rate': round(current_rate, 3) if current_rate is not None else None,
                'level': level,
                'verify': ts['verify'],
                'verified': ts['verified'],
                'pending': ts['pending'],
                'consolidated': len(ts['consolidated']),
                'manual_only': ts['manual_only'],
                'pending_wrong': ts['pending_wrong'],
                'redo_wrong': ts['redo_wrong'],
                'self_weak': ts['self_weak'],
            })

            agg = class_topic_agg.setdefault(tid, {
                'id': tid,
                'tag': ts['tag'],
                'chapter': ts['chapter'],
                'students': set(),
                'weak_students': set(),
                'initial': 0,
                'correct': 0,
                'review_sum': 0.0,
                'verify': 0,
                'verified': 0,
                'pending': 0,
                'manual_only': 0,
                'self_weak_students': set(),
            })
            if ts['initial'] > 0:
                agg['students'].add(sid)
            if level == 'weak' or (ts['initial'] > 0 and current_rate is not None and current_rate < 0.5) or ts['redo_wrong'] > 0:
                agg['weak_students'].add(sid)
            if ts['self_weak'] > 0:
                agg['self_weak_students'].add(sid)
            agg['initial'] += ts['initial']
            agg['correct'] += ts['correct']
            agg['review_sum'] += ts['review_sum']
            agg['verify'] += ts['verify']
            agg['verified'] += ts['verified']
            agg['pending'] += ts['pending']
            agg['manual_only'] += ts['manual_only']

        topics_list.sort(key=lambda t: (
            0 if t['level'] == 'weak' else 1 if t['level'] == 'shaky' else 2 if t['self_weak'] else 3,
            t['current_rate'] if t['current_rate'] is not None else 2.0,
            -t['self_weak'],
            t['tag'],
        ))
        weak_topics = [
            t for t in topics_list
            if t['level'] in ('weak', 'shaky') or t['self_weak'] > 0 or t['redo_wrong'] > 0 or (t['first_rate'] is not None and t['first_rate'] < 0.6 and t['level'] != 'solid')
        ][:5]

        recent_redos = sorted(period_events, key=lambda ev: ev['ts'], reverse=True)[:30]
        recent_redos_view = [
            {
                'date': str(ev['date']),
                'time': (ev['ts'] or '')[11:16],
                'stem': (ev['stem'] or '')[:70],
                'category': '大题' if ev['category'] == 'major' else '选择题/填空',
                'source': ev['source'],
                'method': '学生自评' if ev['self_reported'] else '系统判题',
                'outcome': ev['outcome'],
                'outcome_label': learning.LABELS.get(ev['outcome'], ev['outcome']),
            }
            for ev in recent_redos
        ]

        manual_items = [
            {'stem': (g['stem'] or '')[:80], 'mastered_at': max((m.get('mastered_at') or '' for m in g['members']), default='')[:10]}
            for g in mastered_groups if g['manually_mastered']
        ][:20]
        deleted_items = [
            {'stem': (g['stem'] or '')[:80], 'deleted_at': max((m.get('deleted_at') or '' for m in g['members']), default='')[:10]}
            for g in deleted_groups
        ][:20]

        alert_deleted = bool(deleted_cnt >= 3 and (deleted_cnt > len(mastered_groups) or deleted_cnt >= 0.4 * max(1, len(active_groups) + deleted_cnt)))
        alert_manual_heavy = bool(manual_mastered_cnt >= 3 and manual_mastered_cnt > auto_mastered_cnt * 2 and p_attempts == 0)

        student_records.append({
            'id': sid,
            'name': stu['display_name'],
            'student_no': stu['student_no'] or '',
            'class_id': cid,
            'class_name': cls_name,
            'starmap_url': 'teacher?module=starmap&class_id=%s&student_id=%s' % (quote(cid), quote(sid)),
            'policy': pol,
            'total_active': len(active_groups),
            'unmastered': len(unmastered_groups),
            'mastered': len(mastered_groups),
            'auto_mastered': auto_mastered_cnt,
            'manual_mastered': manual_mastered_cnt,
            'deleted': deleted_cnt,
            'due': due_cnt,
            'due_choice': avail_choice_now,
            'due_major': avail_major_now,
            'pending': pending_cnt,
            'consolidated': len(mastered_groups),
            'wrong': len(active_groups),
            'stages': stages,
            'period_choice_done': period_choice_done,
            'period_major_done': period_major_done,
            'period_attempts': p_attempts,
            'period_correct': p_correct,
            'period_accuracy': round(p_correct / p_attempts, 3) if p_attempts else None,
            'auto_attempts': auto_attempts,
            'auto_correct': auto_correct,
            'self_attempts': self_attempts,
            'self_correct': self_correct,
            'day_status': day_status,
            'streak': streak_count,
            'days_met': days_met,
            'week_grid': week_grid,
            'alert_deleted': alert_deleted,
            'alert_manual_heavy': alert_manual_heavy,
            'weak_topics': weak_topics,
            'recent_redos': recent_redos_view,
            'manual_items': manual_items,
            'deleted_items': deleted_items,
            'topics': topics_list,
        })

    # Overall summary.
    total_stu = len(student_records)
    met_stu = sum(1 for s in student_records if s['day_status'] == 'met')
    partial_stu = sum(1 for s in student_records if s['day_status'] == 'partial')
    none_stu = sum(1 for s in student_records if s['day_status'] == 'none')
    no_due_stu = sum(1 for s in student_records if s['day_status'] == 'no_due')
    sum_attempts = sum(s['period_attempts'] for s in student_records)
    sum_correct = sum(s['period_correct'] for s in student_records)
    sum_auto_att = sum(s['auto_attempts'] for s in student_records)
    sum_auto_cor = sum(s['auto_correct'] for s in student_records)
    sum_self_att = sum(s['self_attempts'] for s in student_records)
    sum_self_cor = sum(s['self_correct'] for s in student_records)

    topics_summary = []
    for tid, agg in class_topic_agg.items():
        first_rate = (agg['correct'] / agg['initial']) if agg['initial'] else None
        current_rate = (agg['review_sum'] / agg['initial']) if agg['initial'] else None
        topics_summary.append({
            'id': tid,
            'tag': agg['tag'],
            'chapter': agg['chapter'],
            'students': len(agg['students']),
            'weak_students': len(agg['weak_students']),
            'self_weak_students': len(agg['self_weak_students']),
            'initial': agg['initial'],
            'correct': agg['correct'],
            'first_rate': round(first_rate, 3) if first_rate is not None else None,
            'current_rate': round(current_rate, 3) if current_rate is not None else None,
            'verify': agg['verify'],
            'verified': agg['verified'],
            'pending': agg['pending'],
            'manual_only': agg['manual_only'],
        })
    topics_summary.sort(key=lambda t: (
        -t['weak_students'],
        t['current_rate'] if t['current_rate'] is not None else 2.0,
        -t['self_weak_students'],
        t['tag'],
    ))

    active_need_review = total_stu - no_due_stu
    return {
        'classes': [dict(cls, policy=class_policies[cls['id']]) for cls in classes],
        'selected_class_id': class_id,
        'period': period,
        'date': str(target_date),
        'today': str(today_local),
        'week_start': str(week_start),
        'week_end': str(week_end),
        'week_days': week_days,
        'summary': {
            'total_students': total_stu,
            'met_students': met_stu,
            'partial_students': partial_stu,
            'none_students': none_stu,
            'no_due_students': no_due_stu,
            'met_rate': round(met_stu / active_need_review, 3) if active_need_review else None,
            'period_attempts': sum_attempts,
            'period_correct': sum_correct,
            'period_accuracy': round(sum_correct / sum_attempts, 3) if sum_attempts else None,
            'auto_attempts': sum_auto_att,
            'auto_correct': sum_auto_cor,
            'self_attempts': sum_self_att,
            'self_correct': sum_self_cor,
            'auto_mastered_total': sum(s['auto_mastered'] for s in student_records),
            'manual_mastered_total': sum(s['manual_mastered'] for s in student_records),
            'unmastered_total': sum(s['unmastered'] for s in student_records),
            'deleted_total': sum(s['deleted'] for s in student_records),
            'weak_topics': [t for t in topics_summary if t['weak_students'] > 0 or t['self_weak_students'] > 0][:8],
        },
        'students': student_records,
        'topics_summary': topics_summary,
    }


def page(repo, user, params=None):
    """Render the upgraded teacher supervision workspace."""
    from .learning_views import form
    data = build(repo, user, params)
    classes = data['classes']
    if not classes:
        return (
            '<section class="review-workspace">'
            '<p class="review-empty">暂无已发布考试的学生复习记录（当前账号未分配授课班级或本校尚未建班）。</p>'
            '</section>'
        )

    selected_cid = data['selected_class_id']
    default_cid = selected_cid or classes[0]['id']
    default_pol = next((c['policy'] for c in classes if c['id'] == default_cid), learning.class_policy(repo.conn, None))
    intervals_str = ','.join(str(x) for x in default_pol['intervals'])

    class_opts = '<option value="">全部授权班级</option>' + ''.join(
        '<option value="%s"%s>%s</option>'
        % (escape(c['id']), ' selected' if c['id'] == selected_cid else '', escape((c.get('grade') or '') + ' ' + c['name']).strip())
        for c in classes
    )
    settings_class_opts = ''.join(
        '<option value="%s"%s>%s</option>'
        % (escape(c['id']), ' selected' if c['id'] == default_cid else '', escape((c.get('grade') or '') + ' ' + c['name']).strip())
        for c in classes
    )
    class_policies_json = json.dumps({c['id']: c['policy'] for c in classes}, ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    payload = json.dumps(data, ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')

    settings_form = form(
        'settings',
        '<div class="review-policy-grid">'
        '<label>班级<select name="class_id" data-policy-class>%s</select></label>'
        '<label>每日选择题题数<input name="daily_choice_limit" type="number" min="1" max="30" value="%s" required></label>'
        '<label>每日大题题数（实验/计算）<input name="daily_major_limit" type="number" min="1" max="10" value="%s" required></label>'
        '<label>复习间隔（天，逗号分隔决定巩固次数）<input name="review_intervals" type="text" value="%s" placeholder="例如 1,3,7,14,30" required data-policy-intervals></label>'
        '</div>'
        '<label class="review-policy-check"><input type="checkbox" name="reset_on_wrong" value="1"%s>做错一次清空前面已累计的正确次数（不勾选则保留已做对次数，做错仅次日优先重练）</label>'
        '<p class="review-policy-preview" data-policy-preview>当前规则：累计做对 %s 次自动掌握（间隔 %s 天）</p>'
        '<button type="submit">保存班级复习设置</button>'
        % (
            settings_class_opts,
            default_pol['daily_choice_limit'],
            default_pol['daily_major_limit'],
            escape(intervals_str),
            ' checked' if default_pol['reset_on_wrong'] else '',
            default_pol['target_count'],
            ' → '.join(str(x) for x in default_pol['intervals']),
        )
    )

    return '''<section class="review-workspace" data-review-workspace data-review-v2>
      <div class="review-heading">
        <div>
          <h2 id="progress">班级复习督学与进度总览</h2>
          <p>按日或按周查看全班每位学生的错题重做进度、正确率（机判与自评拆分）、薄弱知识点，并一键查看该生知识星图。</p>
        </div>
        <div class="review-top-filters">
          <label>班级<select data-review-class-id>%s</select></label>
          <div class="review-period-seg" role="group" aria-label="统计周期">
            <button type="button" data-review-period="day" aria-pressed="%s">按日查看</button>
            <button type="button" data-review-period="week" aria-pressed="%s">按周查看</button>
            <button type="button" data-review-period="all" aria-pressed="%s">总体进度</button>
          </div>
          <div class="review-date-nav" data-review-date-nav>
            <button type="button" class="secondary" data-review-step="-1" aria-label="上一周期">←</button>
            <input type="date" value="%s" max="%s" data-review-date aria-label="选择日期">
            <button type="button" class="secondary" data-review-step="1" aria-label="下一周期">→</button>
            <button type="button" class="secondary" data-review-today>今天</button>
          </div>
        </div>
      </div>

      <details class="teacher-settings-details">
        <summary>每日复习目标与间隔次数设置</summary>
        <p class="review-note">可按班级自定义每日选择题或大题目标题量，以及自动掌握所需的复习间隔天数与次数（默认：5 道选择题或 1 道大题；间隔 1→3→7→14→30 天累计 5 次掌握，做错不清空累计次数并在次日优先重练）。</p>
        %s
        <script type="application/json" data-class-policies>%s</script>
      </details>

      <div data-review-overview></div>
      <div data-review-class-weak></div>

      <div class="review-switch" role="group" aria-label="查看方式">
        <button type="button" data-review-view="students" aria-pressed="true">学生复习督学</button>
        <button type="button" data-review-view="topics" aria-pressed="false">知识点掌握总览</button>
      </div>
      <div class="review-controls">
        <label class="review-search">查找<input type="search" data-review-search placeholder="输入学生姓名或学号" autocomplete="off"></label>
        <label>筛选<select data-review-state></select></label>
        <label>排序<select data-review-sort></select></label>
        <button type="button" data-review-reset>重置筛选</button>
      </div>
      <p data-review-count role="status" aria-live="polite"></p>
      <div data-review-list></div>
      <nav class="review-pagination" aria-label="结果分页">
        <button type="button" data-review-page="prev">上一页</button>
        <span data-review-page-label></span>
        <button type="button" data-review-page="next">下一页</button>
        <label>每页<select data-review-size><option>12</option><option>24</option><option>48</option></select></label>
      </nav>
      <details class="review-explanation">
        <summary>如何理解复习进度与知识点掌握度</summary>
        <p>每日达标口径：当天在任意入口（今日任务、错题本或相似题复测）完成达到本班选择题目标或大题目标即算达标；待掌握错题不足目标时全部清零即达标。知识点掌握度按「首考表现 → 复习巩固后」计算：重做累计掌握后计入掌握，学生手动标记「已掌握」的题目会在待掌握队列中移除，但不会直接洗绿实测掌握度，并在明细中单独提示。</p>
      </details>
      <noscript><p>请启用 JavaScript 以查看交互筛选、图表和个人详情。</p></noscript>
      <script type="application/json" data-review-data>%s</script>
    </section>
    <link rel="stylesheet" href="assets/teacher-progress.css?v=%s">
    <script src="assets/teacher-progress.js?v=%s" defer></script>''' % (
        class_opts,
        'true' if data['period'] == 'day' else 'false',
        'true' if data['period'] == 'week' else 'false',
        'true' if data['period'] == 'all' else 'false',
        escape(data['date']),
        escape(data['today']),
        settings_form,
        class_policies_json,
        payload,
        ASSET_VERSION,
        ASSET_VERSION,
    )


def workspace(students, knowledge):
    """Legacy helper retained for backward compatibility with _teacher_learning_evidence."""
    records = []
    topics_by_student = {}
    for (class_name, student_id, tag_id), evidence in knowledge.items():
        topics_by_student.setdefault((class_name, student_id), []).append((tag_id, evidence))
    for (class_name, student_id), item in students.items():
        topics = []
        for tag_id, evidence in topics_by_student.get((class_name, student_id), []):
            topics.append(dict(id=tag_id, tag=evidence['tag'], questions=len(evidence['questions']),
                initial=evidence['initial'], correct=evidence['correct'], verify=evidence['verify'],
                verified=evidence['verified'], pending=evidence['pending'], consolidated=len(evidence['consolidated'])))
        records.append(dict(id=student_id, class_name=class_name, **item, topics=topics))
    payload = json.dumps(records, ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    class_options = ''.join('<option>%s</option>' % escape(name) for name in sorted({key[0] for key in students}))
    return '''<section class="review-workspace" data-review-workspace>
      <div class="review-heading"><div><h2 id="progress">班级复习概览</h2><p>先看复习分布，再定位学生或知识点。仅统计已发布考试中有作答记录的学生。</p></div>
      <label>班级<select data-review-class><option value="">全部班级</option>''' + class_options + '''</select></label></div>
      <div data-review-overview>''' + ('<p>暂无已发布考试的学生复习记录。</p>' if not records else '') + '''</div>
      <div class="review-legend"><span class="stage-0">未完成有效验证</span><span class="stage-1">验证 1 次</span><span class="stage-2">验证 2 次以上</span><span class="stage-3">已掌握巩固</span></div>
      <p class="review-note">色条表示错题记录的间隔验证次数；到期和待确认单独计数。相同题目在不同考试中的错题记录分别计算。</p>
      <div class="review-switch" role="group" aria-label="查看方式"><button type="button" data-review-view="students" aria-pressed="true">学生复习情况</button><button type="button" data-review-view="topics" aria-pressed="false">知识点掌握依据</button></div>
      <div class="review-controls"><label class="review-search">查找<input type="search" data-review-search placeholder="输入学生姓名或学号" autocomplete="off"></label>
      <label>筛选<select data-review-state><option value="">全部学生</option><option value="due">有到期题</option><option value="pending">重做待确认</option><option value="started">已开始有效验证</option><option value="unstarted">尚无有效验证</option><option value="consolidated">有已巩固题</option></select></label>
      <label>排序<select data-review-sort><option value="due">到期题优先</option><option value="pending">待确认优先</option><option value="name">班级 / 姓名</option><option value="consolidated">已巩固题优先</option></select></label><button type="button" data-review-reset>重置筛选</button></div>
      <p data-review-count role="status" aria-live="polite"></p>
      <div data-review-list></div>
      <nav class="review-pagination" aria-label="结果分页"><button type="button" data-review-page="prev">上一页</button><span data-review-page-label></span><button type="button" data-review-page="next">下一页</button><label>每页<select data-review-size><option>12</option><option>24</option><option>48</option></select></label></nav>
      <details class="review-explanation"><summary>如何理解复习和知识点数据</summary><p>首次作答正确率与独立验证正确率分别计算。看过解析后的学习练习不计入验证；独立验证答对也须满足间隔要求才增加进度。一次答对不代表整个知识点已掌握，多次间隔巩固只对应具体题目。未标注知识点的题目不参与知识点统计；待确认记录不参与正确率分母。</p></details>
      <noscript><p>请启用 JavaScript 以查看筛选、图表和个人详情。</p></noscript>
      <script type="application/json" data-review-data>''' + payload + '''</script>
    </section><link rel="stylesheet" href="assets/teacher-progress.css?v=''' + ASSET_VERSION + '''"><script src="assets/teacher-progress.js?v=''' + ASSET_VERSION + '''" defer></script>'''
