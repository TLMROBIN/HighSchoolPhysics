"""Knowledge star map: knowledge points and abilities coloured by first-attempt evidence.

Every published, present first attempt counts once per task family. A question
credits each knowledge tag (and its textbook ancestors) and each ability tag.
Students are compared with their own class on exactly the same tasks, which
removes question difficulty from the colour. Links come from the curriculum
tree and from tags that occur together in published questions.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html import escape as esc
from itertools import combinations
import json
from urllib.parse import quote

from . import learning
from .errors import InvalidRequest, PermissionDenied
from .repository import loads

ASSET_VERSION = '20261226-challenge-v1'
WINDOWS = (('all', '全部测评'), ('90', '最近90天'), ('30', '最近30天'))


def _window(params):
    value = (params.get('window') or ['all'])[0]
    if value not in ('all', '90', '30'):
        raise InvalidRequest('请选择全部测评、最近90天或最近30天')
    if value == 'all':
        return value, None
    return value, datetime.now(timezone.utc) - timedelta(days=int(value))


def _nodes(c, school):
    nodes = []
    for r in c.execute('select id,name,level,parent_id,stable_code from knowledge_nodes '
                       'where school_id=? and enabled=1 and deleted_at is null', (school,)):
        nodes.append(dict(id=r['id'], kind='knowledge', name=r['name'], level=r['level'],
                          parent=r['parent_id'], sort=r['stable_code'] or r['id']))
    for r in c.execute('select id,name,stable_code from ability_tags '
                       'where school_id=? and enabled=1 and deleted_at is null', (school,)):
        nodes.append(dict(id=r['id'], kind='ability', name=r['name'], level=0, parent=None,
                          sort=r['stable_code'] or r['id']))
    return nodes


def _scope(repo, user, params):
    """Return (students in the comparison class, viewed student id or None, classes, class id)."""
    c = repo.conn
    value = lambda k: (params.get(k) or [''])[0]
    if user.get('status', 'active') != 'active':
        raise PermissionDenied('需要有效的用户身份')
    if user['role'] == 'student':
        if value('student_id') and value('student_id') != user['id']:
            raise PermissionDenied('只能查看自己的学习证据')
        class_id = user.get('class_id') or ''
        peers = {r['id']: dict(r) for r in c.execute(
            "select id,display_name,student_no from users where school_id=? and role='student' "
            "and status='active' and class_id=?", (user['school_id'], class_id))} if class_id else {}
        peers[user['id']] = dict(id=user['id'], display_name=user.get('display_name', ''), student_no='')
        return peers, user['id'], [], class_id
    if user['role'] not in ('teacher', 'admin'):
        raise PermissionDenied('需要学生、教师或管理员身份')
    available = {r['id'] for r in repo.class_groups(user['id'])}
    classes = [dict(r) for r in c.execute(
        'select g.id,g.name,g.grade from class_groups g where g.school_id=? order by '
        "exists(select 1 from users u where u.class_id=g.id and u.role='student' and u.status='active') desc,"
        'grade,name,id', (user['school_id'],)) if r['id'] in available]
    class_id = value('class_id') or (classes[0]['id'] if classes else '')
    if class_id and class_id not in {r['id'] for r in classes}:
        raise PermissionDenied('不能查看未授权班级的学情')
    peers = {r['id']: dict(r) for r in c.execute(
        "select id,display_name,student_no from users where school_id=? and role='student' "
        "and status='active' and class_id=? order by student_no,id", (user['school_id'], class_id))}
    selected = value('student_id') or None
    if selected and selected not in peers:
        raise PermissionDenied('不能查看未授权学生的学情')
    return peers, selected, classes, class_id


def build(repo, user, params=None):
    params = params or {}
    c = repo.conn
    school = user['school_id']
    peers, viewed, classes, class_id = _scope(repo, user, params)
    window, cutoff = _window(params)
    nodes = _nodes(c, school)
    ids = {n['id'] for n in nodes}
    from .learning_regions import _stamp, task_family
    from .question_content import snapshot_contents_bulk

    published = {r['id']: dict(r) for r in c.execute(
        "select id,title,published_at,created_at from assessment_sessions "
        "where school_id=? and grading_status='published'", (school,))
        if not cutoff or _stamp(r['published_at'] or r['created_at']) >= cutoff}
    snaps = {}
    for r in c.execute('select s.id,s.question_id,s.assessment_id,s.position,s.tag_snapshot_json '
                       'from question_version_snapshots s join assessment_sessions a on a.id=s.assessment_id '
                       "where a.school_id=? and a.grading_status='published'", (school,)):
        tags = loads(r['tag_snapshot_json'], [])
        k = sorted({t.get('tag_id') for t in tags if t.get('tag_type') == 'knowledge' and t.get('tag_id') in ids})
        a = sorted({t.get('tag_id') for t in tags if t.get('tag_type') == 'ability' and t.get('tag_id') in ids})
        snaps[r['id']] = dict(question_id=r['question_id'], assessment_id=r['assessment_id'],
                              position=r['position'], k=k, a=a)

    # Links: question co-occurrence across all published school questions, one vote per task family.
    contents = snapshot_contents_bulk(c, list(snaps), school)
    families = {}
    def family(sid):
        if sid not in families:
            s = snaps[sid]
            content = contents.get(sid) or {}
            number = str((content.get('document') or {}).get('number') or s['position'])
            label = (number + ' ' + (content.get('child_label') or '')).strip()
            families[sid] = (task_family(c, content, s['question_id']), label)
        return families[sid]
    linked = {}
    task_keys = {}
    for sid, s in snaps.items():
        key = family(sid)[0] + '@' + s['assessment_id']
        task_keys[sid] = key
        tags = linked.setdefault(key, {'k': set(), 'a': set()})
        tags['k'].update(s['k'])
        tags['a'].update(s['a'])
    kk, ka, aa = defaultdict(int), defaultdict(int), defaultdict(int)
    for s in linked.values():
        for p in combinations(sorted(s['k']), 2): kk[p] += 1
        for p in combinations(sorted(s['a']), 2): aa[p] += 1
        for x in s['k']:
            for y in s['a']: ka[(x, y)] += 1
    edges = [dict(s=a, t=b, kind='cotest', w=n) for (a, b), n in kk.items()]
    edges += [dict(s=a, t=b, kind='ability', w=n) for (a, b), n in ka.items()]
    edges += [dict(s=a, t=b, kind='ability', w=n, aa=1) for (a, b), n in aa.items() if n >= 3]

    # First attempts of the comparison class, one per student and task.
    first_parts = defaultdict(list)
    if peers:
        marks = ','.join('?' for _ in peers)
        for r in c.execute(
                'select r.id,r.student_id,r.snapshot_id,r.outcome,r.assessment_id from student_responses r '
                'join assessment_participants p on p.assessment_id=r.assessment_id and p.student_id=r.student_id '
                f"where r.school_id=? and p.status='present' and r.student_id in ({marks}) "
                "and r.outcome in ('correct','wrong','blank') order by r.id", [school, *peers]):
            if r['assessment_id'] not in published or r['snapshot_id'] not in snaps:
                continue
            key = task_keys[r['snapshot_id']]
            if not (linked[key]['k'] or linked[key]['a']):
                continue
            first_parts[r['student_id'], key].append((r['id'], r['snapshot_id'], r['outcome']))

    wrong_by_response = {}
    wrong_row_by_response = {}
    active_wrong_ids = set()
    wrong_progress = {}
    if peers:
        marks = ','.join('?' for _ in peers)
        deleted_by_stu = defaultdict(set)
        for sid, wid in c.execute(
            f'select student_id, wrong_id from student_deleted_wrongs where student_id in ({marks})',
            [*peers],
        ):
            deleted_by_stu[sid].add(wid)
        mastered_by_stu = defaultdict(set)
        for sid, wid in c.execute(
            f'select student_id, wrong_id from student_mastered_wrongs where student_id in ({marks})',
            [*peers],
        ):
            mastered_by_stu[sid].add(wid)
        wrong_items_by_stu = defaultdict(list)
        for r in c.execute(
            f'select w.*, s.question_version from wrong_questions w '
            f'join student_responses r on r.id=w.response_id '
            f'join question_version_snapshots s on s.id=r.snapshot_id '
            f'where w.school_id=? and w.is_active=1 and w.student_id in ({marks})',
            [school, *peers],
        ):
            wr = dict(r)
            sid = wr['student_id']
            if wr.get('response_id') and wr['id'] not in deleted_by_stu.get(sid, set()):
                wrong_row_by_response[wr['response_id']] = wr
            wrong_items_by_stu[sid].append((wr, {'question_version': wr['question_version']}))
        pol = learning.class_policy(c, class_id)
        for sid, stu_items in wrong_items_by_stu.items():
            wrong_progress.update(
                learning.progress_bulk(
                    c,
                    sid,
                    stu_items,
                    mastered_ids=mastered_by_stu.get(sid, set()),
                    deleted_ids=deleted_by_stu.get(sid, set()),
                    policy=pol,
                )
            )

    if user['role'] == 'student' and viewed:
        wrong_by_response = {
            r['response_id']: r['id'] for r in c.execute(
                'select id,response_id from wrong_questions where school_id=? and student_id=? and is_active=1 '
                'and id not in (select wrong_id from student_mastered_wrongs where student_id=?) '
                'and id not in (select wrong_id from student_deleted_wrongs where student_id=?)',
                (school, viewed, viewed, viewed),
            ) if r['response_id']
        }
        active_wrong_ids.update(wrong_by_response.values())
        active_wrong_ids.update(
            r[0] for r in c.execute(
                'select w.id from student_personal_wrongs w join student_bank_trials t on t.id=w.trial_id '
                'where w.student_id=? and t.student_id=w.student_id and t.school_id=? '
                'and w.id not in (select wrong_id from student_mastered_wrongs where student_id=?) '
                'and w.id not in (select wrong_id from student_deleted_wrongs where student_id=?)',
                (viewed, school, viewed, viewed),
            )
        )

    from .weak_knowledge import summary_for_starmap
    self_weak = {
        k: v for k, v in summary_for_starmap(
            c, school, peers, viewed, cutoff=cutoff,
            active_wrong_ids=active_wrong_ids, audience=user['role']
        ).items() if k in ids
    }

    def _entry_review_credit(wrong_parts):
        if not wrong_parts:
            return 1.0, 'correct', 0, 0, False
        states = []
        for resp_id, _, _ in wrong_parts:
            wrong = wrong_row_by_response.get(resp_id)
            states.append(wrong_progress.get(wrong['id'], {}) if wrong else {})
        cnt = min(s.get('count', 0) for s in states)
        target = next((s['target'] for s in states if s), len(learning.DEFAULT_INTERVALS))
        if all(s.get('auto_mastered') for s in states):
            return 1.0, 'auto', cnt, target, False
        manual = any(s.get('manually_mastered') for s in states)
        if any(s.get('count', 0) for s in states):
            # Real spaced redo evidence counts 0.5; manual marking never adds bonus credit.
            return 0.5, 'progress', cnt, target, manual
        if manual:
            return 0.0, 'manual', 0, target, True
        return 0.0, 'wrong', 0, target, False

    tally = defaultdict(lambda: [0, 0])
    class_rev = defaultdict(lambda: {'curr': 0.0, 'auto': 0, 'progress': 0, 'manual_only': 0, 'pending': 0})
    student_rev = {}
    first = {}
    for (sid, key), parts in first_parts.items():
        wrong_parts = [part for part in parts if part[2] != 'correct']
        primary = next((part for part in wrong_parts if part[0] in wrong_by_response), (wrong_parts or parts)[0])
        outcome = 'wrong' if any(part[2] == 'wrong' for part in wrong_parts) else 'blank' if wrong_parts else 'correct'
        first[sid, key] = (*primary[:2], outcome)
        tally[key][0] += not wrong_parts
        tally[key][1] += 1
        credit, rstatus, cnt, target, man_only = _entry_review_credit(wrong_parts)
        cr = class_rev[key]
        cr['curr'] += credit
        if rstatus == 'auto':
            cr['auto'] += 1
        elif rstatus == 'progress':
            cr['progress'] += 1
        elif rstatus == 'manual':
            cr['manual_only'] += 1
            cr['pending'] += 1
        elif rstatus == 'wrong':
            cr['pending'] += 1
        if viewed and sid == viewed:
            student_rev[key] = {
                'status': rstatus,
                'credit': credit,
                'count': cnt,
                'target': target,
                'manual_only': man_only,
            }

    questions = {}
    def question(key, snap_id, response_id=None):
        if key not in questions:
            s = snaps[snap_id]
            a = published[s['assessment_id']]
            right, total = tally[key]
            if user['role'] == 'student':
                url = 'app?original=response&id=' + quote(response_id) + '&back=starmap'
            else:
                url = 'exams?id=' + quote(s['assessment_id'])
                if viewed:
                    url += '#student-card-' + quote(viewed)
            questions[key] = dict(title=a['title'], no=family(snap_id)[1], k=sorted(linked[key]['k']), a=sorted(linked[key]['a']),
                                  cr=round(right / total, 3) if total else None, url=url,
                                  date=(a['published_at'] or a['created_at'] or '')[:10])
            if response_id in wrong_by_response:
                questions[key]['practice_url'] = 'app?practice=' + quote(wrong_by_response[response_id]) + '&back=starmap'
        return key
    records = []
    review_state = {}
    if viewed:
        for (sid, key), (resp_id, snap_id, outcome) in first.items():
            if sid == viewed:
                qkey = question(key, snap_id, resp_id)
                records.append([qkey, outcome[0]])
                if qkey in student_rev:
                    review_state[qkey] = student_rev[qkey]
    else:
        seen = set()
        for (sid, key), (_, snap_id, _) in first.items():
            if key not in seen:
                seen.add(key)
                right, total = tally[key]
                qkey = question(key, snap_id)
                records.append([qkey, right, total])
                cr = class_rev[key]
                review_state[qkey] = {
                    'first_sum': right,
                    'current_sum': round(cr['curr'], 2),
                    'total': total,
                    'auto': cr['auto'],
                    'progress': cr['progress'],
                    'manual_only': cr['manual_only'],
                    'pending': cr['pending'],
                }
    records.sort(key=lambda r: (questions[r[0]]['date'], r[0]))

    if viewed:
        person = peers.get(viewed, {})
        label = '我的知识星图' if user['role'] == 'student' else (person.get('display_name') or '学生') + ' 的知识星图'
    else:
        label = '班级整体星图'
    class_name = next((x['name'] for x in classes if x['id'] == class_id), '')
    student_list = sorted(
        [dict(id=k, name=v.get('display_name') or '', no=v.get('student_no') or '') for k, v in peers.items()],
        key=lambda x: (x['no'], x['name'], x['id']),
    ) if user['role'] != 'student' else []
    prev_student_url = ''
    next_student_url = ''
    if user['role'] != 'student' and viewed and student_list:
        ids_order = [s['id'] for s in student_list]
        if viewed in ids_order:
            idx = ids_order.index(viewed)
            base_qs = f'teacher?module=starmap&class_id={quote(class_id)}&window={quote(window)}'
            if idx > 0:
                prev_student_url = base_qs + '&student_id=' + quote(ids_order[idx - 1])
            if idx + 1 < len(ids_order):
                next_student_url = base_qs + '&student_id=' + quote(ids_order[idx + 1])
    back_progress_url = ('teacher?module=progress&class_id=' + quote(class_id)) if user['role'] != 'student' and class_id else ''
    return dict(nodes=nodes, edges=edges, questions=questions, records=records,
                review_state=review_state,
                mode='student' if viewed else 'class', label=label, audience=user['role'],
                class_size=len(peers), class_name=class_name, classes=classes, class_id=class_id,
                students=student_list,
                prev_student_url=prev_student_url, next_student_url=next_student_url,
                back_progress_url=back_progress_url,
                viewed=viewed or '', window=window, self_weak=self_weak,
                assessments=len({questions[r[0]]['title'] for r in records}))


def assets():
    return ('<link rel="stylesheet" href="assets/starmap.css?v=%s">'
            '<script src="assets/starmap.js?v=%s" defer></script>' % (ASSET_VERSION, ASSET_VERSION))


def _picker(data, teacher):
    if not teacher:
        return ''
    out = ['<form method="get" class="starmap-picker"><input type="hidden" name="module" value="starmap">'
           '<label>班级<select name="class_id" data-starmap-autosubmit>']
    for g in data['classes']:
        out.append('<option value="%s"%s>%s</option>' % (esc(g['id']), ' selected' if g['id'] == data['class_id'] else '',
                                                       esc((g.get('grade') or '') + ' ' + g['name']).strip()))
    out.append('</select></label><label>查看<select name="student_id" data-starmap-autosubmit>'
               '<option value="">全班整体</option>')
    for s in data['students']:
        out.append('<option value="%s"%s>%s</option>' % (esc(s['id']), ' selected' if s['id'] == data['viewed'] else '',
                                                       esc((s['no'] + ' ' + s['name']).strip())))
    out.append('</select></label><label>范围<select name="window" data-starmap-autosubmit>')
    for k, label in WINDOWS:
        out.append('<option value="%s"%s>%s</option>' % (k, ' selected' if k == data['window'] else '', label))
    out.append('</select></label><noscript><button>查看</button></noscript>')
    if data.get('prev_student_url') or data.get('next_student_url') or data.get('back_progress_url'):
        out.append('<span class="starmap-nav-links">')
        if data.get('prev_student_url'):
            out.append('<a class="secondary button" href="%s">← 上一位</a>' % esc(data['prev_student_url']))
        if data.get('next_student_url'):
            out.append('<a class="secondary button" href="%s">下一位 →</a>' % esc(data['next_student_url']))
        if data.get('back_progress_url'):
            out.append('<a class="secondary button" href="%s">返回复习督学</a>' % esc(data['back_progress_url']))
        out.append('</span>')
    out.append('</form>')
    return ''.join(out)


def page(repo, user, params=None):
    data = build(repo, user, params)
    data['selected_node'] = ((params or {}).get('node') or [''])[0]
    teacher = user['role'] != 'student'
    encoded = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c').replace('&', '\\u0026')
    empty = '' if data['records'] else ('<p class="starmap-empty-note">还没有已发布测评的作答记录，星星暂时都是暗色。'
                                        '测评发布后，这里会按作答情况自动点亮。</p>')
    noscript = ''.join('<li>%s</li>' % esc(n['name']) for n in data['nodes'] if n['kind'] == 'ability' or n.get('level') == 2)
    return ('<section class="starmap" data-starmap aria-label="知识星图">'
            '<header class="starmap-head"><div><h2>知识星图</h2><p>每颗星代表一个知识点或能力，支持“综合掌握（首考+复习）”与“仅看考试首考”双口径，'
            '直观展示错题复习后的真实提升。</p></div>' + _picker(data, teacher) + '</header>' + empty +
            '<div class="starmap-toolbar">'
            '<div class="starmap-seg" role="group" aria-label="着色口径" data-starmap-modes>'
            '<button type="button" data-mode="comprehensive" aria-pressed="true" title="综合考试首考与错题间隔复习巩固表现；仅手动标记已掌握不加分">综合掌握（首考+复习）</button>'
            '<button type="button" data-mode="absolute" aria-pressed="false" title="仅按已发布测评首次作答正确率着色">仅看考试首考</button>'
            '<button type="button" data-mode="relative" aria-pressed="false" title="与同班同学做同样题目时的首考正确率比较">对比同班同题</button></div>'
            '<div class="starmap-seg" role="group" aria-label="视图切换" data-starmap-views>'
            '<button type="button" data-view="canvas" aria-pressed="true">知识星图</button>'
            '<button type="button" data-view="matrix" aria-pressed="false">章节热力矩阵</button></div>'
            '<div class="starmap-search"><label>查找<input type="search" data-starmap-search placeholder="搜索知识点或能力" autocomplete="off" maxlength="50"></label>'
            '<div class="starmap-results" data-starmap-results hidden></div></div>'
            '<button type="button" class="secondary" data-starmap-reset>全景</button></div>'
            '<div class="starmap-body"><div class="starmap-stage" data-starmap-stage>'
            '<canvas data-starmap-canvas role="img" aria-label="知识星图画布：拖动平移，滚轮或双指缩放，点击星星查看详情；右侧列表提供同样内容"></canvas>'
            '<div class="starmap-tip" data-starmap-tip hidden></div>'
            '<div class="starmap-overlay starmap-layers" role="group" aria-label="连线图层"><span>连线</span>'
            '<label><input type="checkbox" data-layer="tree" checked><i class="line tree"></i>教材脉络</label>'
            '<label><input type="checkbox" data-layer="cotest" checked><i class="line cotest"></i>知识关联</label>'
            '<label><input type="checkbox" data-layer="ability" checked><i class="line ability"></i>能力关联</label></div>'
            '<div class="starmap-overlay starmap-legend"><div><span><i class="dot weak"></i>薄弱 (&lt;50%)</span><span><i class="dot shaky"></i>待巩固 (50%–79%)</span>'
            '<span><i class="dot solid"></i>掌握较好 (≥80%)</span><span><i class="dot none"></i>样本不足 (&lt;2题)</span><span><i class="dot self-weak"></i>主动标记薄弱</span></div>'
            '<div class="starmap-legend-shapes"><span>● 知识点（越大题越多）</span><span>✦ 能力</span><span>◎ 章节/教材</span><span>星云 = 章节整体</span></div></div>'
            '<div class="starmap-overlay starmap-zoom"><button type="button" data-zoom="in" aria-label="放大">＋</button>'
            '<button type="button" data-zoom="out" aria-label="缩小">−</button></div>'
            '</div>'
            '<div class="starmap-matrix" data-starmap-matrix hidden></div>'
            '<aside class="starmap-panel" data-starmap-panel tabindex="-1" aria-live="polite"></aside></div>'
            '<noscript><p>启用脚本后可查看知识星图。章节与能力：</p><ul>' + noscript + '</ul></noscript>'
            '<script type="application/json" data-starmap-data>' + encoded + '</script></section>' + assets())
