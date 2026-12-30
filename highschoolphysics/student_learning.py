"""Student workspace and personal review evidence, separate from imported exam answers."""
import json
import hashlib
import re
import sqlite3
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode

from .errors import InvalidRequest, PermissionDenied, ResourceNotFound, StateConflict
from .repository import loads, dumps
from . import learning, question_bank, question_reports
from .question_difficulty import statistics, badge
from .question_rendering import render_question, render_markdown
from .question_content import render_snapshot_solution, snapshot_content, snapshot_contents_bulk
from .exam_views import esc

TYPES = {'single_choice': '单选题', 'multiple_choice': '多选题', 'fill': '填空题',
         'experiment': '实验题', 'structured': '解答题', 'short_answer': '简答题'}
LEVELS = ('送分', '基础', '巩固', '拔高', '挑战', '未分级')
KINDS = {'knowledge': '知识点', 'ability': '能力点', 'literacy': '素养点'}
CHOICE = ('single_choice', 'multiple_choice')
WRONG_PAGE_SIZE = 10
WRONG_PAGE_SIZES = (5, 10, 20)
WRONG_FILTER_FIELDS = ('search', 'knowledge', 'ability', 'literacy', 'cause', 'weak_knowledge', 'type', 'level')
WRONG_VIEWS = ('unmastered', 'mastered', 'all', 'deleted')
BANK_PAGE_SIZES = (10, 20, 50)
DEFAULT_BANK_PAGE_SIZE = 10


def migrate(c):
    from . import exam_video
    exam_video.migrate(c)
    c.execute('''create table if not exists student_learning_preferences(
        student_id text primary key references users(id),types_json text not null default '[]',
        levels_json text not null default '[]',wrong_filters_json text not null default '{}',
        updated_at text not null)''')
    pref_cols = {r['name'] for r in c.execute('pragma table_info(student_learning_preferences)')}
    if 'wrong_filters_json' not in pref_cols:
        c.execute("alter table student_learning_preferences add column wrong_filters_json text not null default '{}'")
    c.execute('''create table if not exists student_bank_trials(
        id text primary key,school_id text not null,student_id text not null references users(id),
        question_id text not null references questions(id),question_version integer not null,
        revision_id text,child_key text not null default '',document_json text not null,
        rule_json text not null,tags_json text not null,question_type text not null,
        answer text not null default '',outcome text,viewed_at text,submitted_at text,
        request_key text not null,unique(student_id,request_key))''')
    c.execute('''create table if not exists student_personal_wrongs(
        id text primary key,student_id text not null references users(id),
        trial_id text not null unique references student_bank_trials(id),created_at text not null)''')
    c.execute('''create table if not exists student_personal_redos(
        id text primary key,student_id text not null references users(id),
        wrong_id text not null references student_personal_wrongs(id),answer text not null,
        outcome text not null,self_reported integer not null default 0,submitted_at text not null,
        request_key text not null,unique(student_id,request_key))''')
    c.execute('''create table if not exists student_mastered_wrongs(
        student_id text not null references users(id),wrong_id text not null,
        mastered_at text not null,primary key(student_id,wrong_id))''')
    c.execute('''create table if not exists student_deleted_wrongs(
        student_id text not null references users(id),wrong_id text not null,
        deleted_at text not null,primary key(student_id,wrong_id))''')
    personal_cols = {r['name'] for r in c.execute('pragma table_info(student_personal_redos)')}
    if 'purpose' not in personal_cols:
        c.execute("alter table student_personal_redos add column purpose text not null default 'verify'")
    cols = {r['name'] for r in c.execute('pragma table_info(redo_attempts)')}
    if 'self_reported' not in cols:
        c.execute('alter table redo_attempts add column self_reported integer not null default 0')
    from .daily import migrate as migrate_daily
    migrate_daily(c)
    c.execute('create index if not exists idx_question_tags_lookup on question_tags(tag_type,tag_id,enabled,question_id)')
    if 'is_active' in {r['name'] for r in c.execute('pragma table_info(wrong_questions)')}:
        c.execute('create index if not exists idx_wrong_questions_student_active on wrong_questions(student_id,is_active,created_at desc)')
    if c.execute("select 1 from sqlite_master where type='table' and name='response_evidence'").fetchone():
        c.execute('create index if not exists idx_response_evidence_response on response_evidence(response_id)')
    if c.execute("select 1 from sqlite_master where type='table' and name='snapshot_content_bindings'").fetchone():
        c.execute('create index if not exists idx_snapshot_bindings_revision on snapshot_content_bindings(revision_id)')
    c.commit()
    from .db import migrate_integration_v1
    if learning.enabled(c):
        migrate_integration_v1(c)
        from .challenge import migrate as migrate_challenge
        migrate_challenge(c)


def require_student(user):
    if user['role'] != 'student' or user.get('status', 'active') != 'active':
        raise PermissionDenied('需要有效的学生身份')


def owned_trial(c, user, tid):
    require_student(user)
    row = c.execute('select * from student_bank_trials where id=? and student_id=? and school_id=?',
                    (tid, user['id'], user['school_id'])).fetchone()
    if not row:
        raise ResourceNotFound('试做记录不存在')
    from .self_practice import NEW,blocked,trial
    if "source" in row.keys() and row["source"] in NEW:
        from .integration_identity import class_allowed
        from .integration_protocol import Error
        if not class_allowed(c, user):
            raise PermissionDenied("暂无练习权限")
        try:
            return trial(c,user,tid)
        except Error:
            raise ResourceNotFound("试做记录不存在") from None
    if blocked(c,row["question_id"],user["school_id"],row["revision_id"],row["question_version"],frozen=dict(row)):
        raise ResourceNotFound("试做记录不存在")
    return dict(row)


def own_question(repo, user, qid):
    require_student(user)
    q = repo.get_question(qid)
    if not q or q['school_id'] != user['school_id']:
        raise ResourceNotFound('题目不存在')
    from .self_practice import blocked
    if blocked(repo.conn,qid,user["school_id"]):
        raise ResourceNotFound("题目不存在")
    return q


def preferences(c, uid):
    r = c.execute('select * from student_learning_preferences where student_id=?', (uid,)).fetchone()
    return (loads(r['types_json'], []), loads(r['levels_json'], [])) if r else ([], [])


def load_wrong_filters(c, uid):
    try:
        row = c.execute('select wrong_filters_json from student_learning_preferences where student_id=?', (uid,)).fetchone()
    except sqlite3.OperationalError:
        return {}
    raw = loads(row['wrong_filters_json'], {}) if row and row['wrong_filters_json'] else {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for field in WRONG_FILTER_FIELDS:
        val = str(raw.get(field) or '').strip()
        if val:
            out[field] = val
    view = str(raw.get('view') or '').strip()
    if view in ('unmastered', 'mastered', 'all'):
        out['view'] = view
    try:
        ps = int(raw.get('page_size') or 0)
        if ps in WRONG_PAGE_SIZES and ps != WRONG_PAGE_SIZE:
            out['page_size'] = str(ps)
    except (TypeError, ValueError):
        pass
    return out


def save_wrong_filters(c, uid, params):
    value = lambda k: str((params.get(k) or [''])[0] or '').strip()
    payload = {}
    for field in WRONG_FILTER_FIELDS:
        val = value(field)
        if val:
            payload[field] = val
    view = value('view')
    if view in ('mastered', 'all'):
        payload['view'] = view
    try:
        ps = int(value('page_size') or WRONG_PAGE_SIZE)
        if ps in WRONG_PAGE_SIZES and ps != WRONG_PAGE_SIZE:
            payload['page_size'] = str(ps)
    except ValueError:
        pass
    c.execute(
        '''insert into student_learning_preferences(student_id, types_json, levels_json, wrong_filters_json, updated_at)
           values(?, '[]', '[]', ?, ?)
           on conflict(student_id) do update set
               wrong_filters_json=excluded.wrong_filters_json,
               updated_at=excluded.updated_at''',
        (uid, dumps(payload), learning.now()),
    )


def frozen_question(repo, user, qid):
    q = own_question(repo, user, qid)
    content = question_bank.content(repo.conn, qid, user['school_id'])
    document = content['document'] if content else dict(number=q.get('original_question_number') or '',
        kind=q['question_type'], stem_md=q['stem'], options=[dict(key=k, markdown=v) for k,v in q['options'].items()],
        children=[], answer_md=str(q['answer'].get('answer', '') if isinstance(q['answer'], dict) else q['answer']),
        analysis_md=q['analysis'])
    child_key = content['child_key'] if content else ''
    unit = next((child for child in document.get('children', []) if child['key'] == child_key), document)
    if content:
        rule = {**(unit.get('grading_rule') or {}), 'type': unit.get('kind', q['question_type'])}
        rule['verified'] = unit.get('answer_state') == 'verified'
    else:
        rule = {**(q['answer'] if isinstance(q['answer'], dict) else {'answer': q['answer']}), 'type': q['question_type']}
    return dict(question_id=qid, question_version=q['version'], revision_id=content['current_revision_id'] if content else None,
                child_key=child_key, document_json=dumps(document), rule_json=dumps(rule),
                tags_json=dumps(repo.tags_for_question(qid)), question_type=unit.get('kind', q['question_type']))


def _trial_report_buttons(c, user, trial, document, source, whole_group):
    child = trial['child_key'] or ''
    revision = trial['revision_id'] or ''
    children = {part['key']: part.get('label', part['key']) for part in document.get('children', [])}
    units = {child: (trial['question_id'], trial['question_version'])}
    if whole_group and children and revision:
        for row in question_reports.revision_units(c, user['school_id'], revision):
            if row['child_key'] in children and row['child_key'] != child:
                units[row['child_key']] = (row['question_id'], None)
    return {
        key: question_reports.button(
            c, user, source, qid, version, revision=revision, child=key,
            label=children.get(key, ''), context=trial['id'],
        )
        for key, (qid, version) in units.items()
    }


def trial_render(trial, base_path='', solution=False, options=True, whole_group=False, *, report_view=None):
    url = lambda aid: base_path + '/api/student-question-assets/' + quote(aid) + '?trial_id=' + quote(trial['id'])
    document = loads(trial['document_json'], {})
    if trial.get("source") in ("self","studyagent","edusimu"):
        whole_group=False
        if solution and (trial.get("skipped_at_ms") is not None or not (trial.get("viewed_at") or trial.get("submitted_at"))):
            raise PermissionDenied("请先完成试做")
    if solution and not trial['revision_id'] and document.get('answer_md') and 'answer_state' not in document:
        rule = loads(trial['rule_json'], {})
        document['answer_state'] = 'verified' if rule.get('verified', True) else 'needs_review'
    reports = {}
    if report_view:
        c, user, source = report_view
        reports = _trial_report_buttons(c, user, trial, document, source, whole_group)
    return render_question(document, asset_url=url, include_solution=solution,
                           child_key=None if whole_group else trial['child_key'] or None,
                           include_options=options, compact_layout=True, report_buttons=reports)


def trial_solution_payload(trial, base_path=''):
    rendered = trial_render(trial, base_path, solution=True)
    marker = '<section class="question-solution">'
    has_sol = marker in rendered
    solution = marker + rendered.split(marker, 1)[1].split('</section>', 1)[0] + '</section>' if has_sol else '<p>答案与解析尚未导入，暂不能自评。</p>'
    return {'solution_html': solution, 'can_self_report': has_sol, 'solution_available': has_sol}


def _attach_trial_choice_feedback(repo, trial, res, answer, base_path=''):
    kind = trial['question_type']
    if kind not in CHOICE:
        return
    rule = loads(trial['rule_json'], {})
    res['choice_feedback'] = learning.choice_feedback_for_rule(
        kind, rule, answer, res['outcome'], verified=rule.get('verified', True)
    )
    tags = learning.knowledge_tags_summary(loads(trial.get('tags_json'), []))
    if not tags:
        tags = learning.knowledge_tags_summary(repo.tags_for_question(trial['question_id']))
    res['knowledge_tags'] = tags
    if res['outcome'] in ('wrong', 'blank'):
        res['auto_show_solution'] = True
        res['solution'] = trial_solution_payload(trial, base_path)
    else:
        res['auto_show_solution'] = False


def _wrong_solution_fragment(repo, user, w, base_path=''):
    if w['personal']:
        t = owned_trial(repo.conn, user, w['trial_id'])
        result = trial_solution_payload(t, base_path)
    else:
        result = learning.snapshot_solution_payload(repo, w, w['snapshot'], user['school_id'], base_path)
    content = result.get('solution_html') or render_markdown('参考答案：' + str(result.get('answer') or '尚未导入')) + render_markdown(result.get('analysis') or '')
    return '<section><h4>%s</h4>%s</section>' % (esc(w['part_label']), content)


def _wrong_choice_feedback(c, user, w, answer, outcome):
    if w['kind'] not in CHOICE:
        return None
    if w['personal']:
        t = owned_trial(c, user, w['trial_id'])
        rule = loads(t['rule_json'], {})
        return learning.choice_feedback_for_rule(w['kind'], rule, answer, outcome, verified=rule.get('verified', True))
    s = w['snapshot']
    content = snapshot_content(c, s['id'], user['school_id'])
    verified = content is None or content['answer_state'] == 'verified'
    return learning.choice_feedback_for_rule(w['kind'], loads(s['grading_rule_json'], {}), answer, outcome, verified=verified)


def trial_outcome(t, answer):
    from .outcomes import decide
    rule=loads(t['rule_json'], {})
    document=loads(t['document_json'], {})
    unit=next((child for child in document.get('children', []) if child['key']==t['child_key']), document)
    return decide(rule, answer, {o['key']:o['markdown'] for o in unit.get('options',[])},
                  verified=rule.get('verified',True))['outcome']


def self_outcome(kind, payload, viewed):
    if kind in CHOICE:
        if payload.get('self_outcome'):
            raise InvalidRequest('选择题由系统核对选项')
        return None
    result = payload.get('self_outcome')
    paper_checked = str(payload.get('paper_checked') or '').strip().lower() in ('1', 'true', 'yes', 'on')
    if result not in ('correct', 'wrong') or (not viewed and not paper_checked):
        raise InvalidRequest('请先查看答案（或确认已对照纸质答案），再标注做对了或做错了')
    return result


def _related_wrong_ids(c, uid, g):
    # Only the effective representatives for this frozen group are affected.
    return {i for w in g["members"] for i in w.get("_related", [w["id"]])}


def api(repo, user, action, p, base_path=''):
    require_student(user)
    repo.conn.execute('begin immediate')
    try:
        result = _api(repo,user,action,p,base_path)
        repo.conn.commit()
        return result
    except Exception:
        repo.conn.rollback()
        raise


def _api(repo, user, action, p, base_path='', *, similar=False):
    require_student(user)
    c, uid = repo.conn, user['id']
    if action in ('daily-similar', 'daily-more'):
        from .daily import api as daily_api
        groups = group_wrongs(repo, user, include_mastered=True, include_deleted=False)
        return daily_api(repo, user, action, p, groups, due_groups(c, uid, groups, apply_preferences=False))
    if action == 'wrong-causes':
        from .wrong_causes import save
        return save(repo, user, p)
    if action == 'weak-knowledge':
        from .weak_knowledge import save
        return save(repo, user, p)
    if action == 'wrong-mastered':
        if p.get('confirmed') is not True:
            raise InvalidRequest('请先确认已掌握并移出错题本')
        wid = str(p.get('wrong_id', ''))
        if c.execute('select 1 from student_mastered_wrongs where student_id=? and wrong_id=?', (uid, wid)).fetchone():
            return {'message': '已移出错题本，不再提示复习（可在「已掌握」中查看或恢复）', 'url': 'app?module=wrong&mastered=1'}
        g = group_for(repo, user, wid, include_mastered=True, include_deleted=True)
        ids = _related_wrong_ids(c, uid, g)
        c.executemany('delete from student_deleted_wrongs where student_id=? and wrong_id=?', [(uid, item) for item in ids])
        c.executemany('insert or ignore into student_mastered_wrongs values(?,?,?)', [(uid, item, learning.now()) for item in ids])
        return {'message': '已移出错题本，不再提示复习（可在「已掌握」中查看或恢复）', 'url': 'app?module=wrong&mastered=1'}
    if action == 'wrong-unmaster':
        wid = str(p.get('wrong_id', ''))
        g = group_for(repo, user, wid, include_mastered=True, include_deleted=False)
        ids = _related_wrong_ids(c, uid, g)
        c.executemany('delete from student_mastered_wrongs where student_id=? and wrong_id=?', [(uid, item) for item in ids])
        return {'message': '已恢复为待掌握错题，将重新纳入复习计划', 'url': 'app?module=wrong&unmastered=1'}
    if action == 'wrong-delete':
        if p.get('confirmed') is not True:
            raise InvalidRequest('请先确认删除这道错题')
        wid = str(p.get('wrong_id', ''))
        if c.execute('select 1 from student_deleted_wrongs where student_id=? and wrong_id=?', (uid, wid)).fetchone():
            return {'message': '已删除本题，不再出现在错题本与复习计划中', 'url': 'app?module=wrong&deleted=1'}
        g = group_for(repo, user, wid, include_mastered=True, include_deleted=True)
        ids = _related_wrong_ids(c, uid, g)
        c.executemany('delete from student_mastered_wrongs where student_id=? and wrong_id=?', [(uid, item) for item in ids])
        c.executemany('insert or ignore into student_deleted_wrongs values(?,?,?)', [(uid, item, learning.now()) for item in ids])
        return {'message': '已删除本题，不再出现在错题本与复习计划中', 'url': 'app?module=wrong&deleted=1'}
    if action == 'wrong-restore':
        wid = str(p.get('wrong_id', ''))
        g = group_for(repo, user, wid, include_mastered=True, include_deleted=True)
        ids = _related_wrong_ids(c, uid, g)
        c.executemany('delete from student_deleted_wrongs where student_id=? and wrong_id=?', [(uid, item) for item in ids])
        return {'message': '已恢复到错题本', 'url': 'app?module=wrong&restored=1'}
    if action in ('group-solution','group-submit'):
        g=group_for(repo,user,p.get('wrong_id',''), include_mastered=True, include_deleted=True)
        if g.get('is_deleted'):
            raise StateConflict('该错题已删除，如需重做请先在已删除列表中恢复')
        members=practice_members(g)
        if action=='group-solution':
            solution_members = members or g['members']
            fragments=[];available=True
            for w in solution_members:
                result=_api(repo,user,'personal-solution',dict(wrong_id=w['id']),base_path) if w['personal'] else learning.api(repo,user,'solution',dict(wrong_id=w['id']),base_path)
                content=result.get('solution_html') or render_markdown('参考答案：'+str(result.get('answer') or '尚未导入'))+render_markdown(result.get('analysis') or '')
                fragments.append('<section><h4>%s</h4>%s</section>'%(esc(w['part_label']),content))
                available=available and bool(result.get('can_self_report',result.get('solution_available',result.get('answer') or result.get('solution_html'))))
            return {'solution_html':''.join(fragments),'can_self_report':available}
        key=str(p.get('request_key',''))
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,60}',key):raise InvalidRequest('缺少有效提交标识')
        prefix='group:'+key+':'
        previous=[dict(r) for r in c.execute("select id,wrong_question_id wrong_id,answer,outcome,purpose from redo_attempts where student_id=? and substr(request_key,1,?)=? union all select id,wrong_id,answer,outcome,purpose from student_personal_redos where student_id=? and substr(request_key,1,?)=?",(uid,len(prefix),prefix,uid,len(prefix),prefix))]
        if previous:
            old={r['wrong_id']:r for r in previous}
            if not set(old).issubset({w['id'] for w in g['members']}):raise StateConflict('重复请求内容不一致')
            policy = learning.student_policy(c, uid)
            saved=[w for w in g['members'] if w['id'] in old];results=[]
            for i,w in enumerate(saved):
                answer=p.get('answer_%s'%i,'');answer=','.join(sorted(set(answer))) if isinstance(answer,list) else str(answer)
                if old[w['id']]['answer']!=answer or (w['kind'] not in CHOICE and p.get('result_%s'%i)!=old[w['id']]['outcome']):raise StateConflict('重复请求内容不一致')
                if w['personal']:
                    is_m = bool(c.execute('select 1 from student_mastered_wrongs where student_id=? and wrong_id=?', (uid, w['id'])).fetchone())
                    p_after = personal_progress(c, w, is_mastered=is_m, policy=policy)
                else:
                    p_after = learning.progress(c, w, policy=policy)
                msg = learning.progress_feedback_message(
                    p_after,
                    p_after,
                    old[w['id']]['outcome'],
                    old[w['id']].get('purpose') or 'verify',
                    reset_on_wrong=policy['reset_on_wrong'],
                    replay=True,
                )
                kind = 'personal_redo' if w['personal'] else 'exam_redo'
                part_res = dict(label=w['part_label'],outcome=old[w['id']]['outcome'],progress_message=msg,
                                correction={'kind':kind,'id':old[w['id']]['id']})
                cf = _wrong_choice_feedback(c, user, w, old[w['id']]['answer'], old[w['id']]['outcome'])
                if cf is not None:
                    part_res['choice_feedback'] = cf
                    part_res['field_index'] = i
                results.append(part_res)
            return _group_submit_response(repo, user, saved, results, base_path)
        if not members:raise StateConflict('当前没有可提交的小问')
        if loads(p.get('member_ids','[]'),[])!=[w['id'] for w in members]:raise StateConflict('需要复习的小问已变化，请刷新页面')
        # Validate every result before saving any member.
        payloads=[]
        for i,w in enumerate(members):
            item=dict(wrong_id=w['id'],unified='1',request_key='group:'+key+':'+hashlib.sha256(w['id'].encode()).hexdigest()[:12],_group_transaction=True)
            if p.get('paper_checked'):
                item['paper_checked']=p.get('paper_checked')
            if w['kind'] in CHOICE:
                item['answer']=p.get('answer_%s'%i,'')
                if not item['answer']:raise InvalidRequest('请完成%s的选项'%w['part_label'])
            else:
                item['self_outcome']=p.get('result_%s'%i)
                if item['self_outcome'] not in ('correct','wrong'):raise InvalidRequest('请标注%s的对错'%w['part_label'])
            payloads.append((i,w,item))
        results=[]
        for i,w,item in payloads:
            result=_api(repo,user,'personal-submit',item,base_path) if w['personal'] else learning.submit(repo,uid,item,_transaction=False,base_path=base_path)
            part_res = dict(label=w['part_label'],outcome=result['outcome'],progress_message=result.get('progress_message',''),
                            correction=result['correction'])
            if result.get('choice_feedback') is not None:
                part_res['choice_feedback'] = result['choice_feedback']
                part_res['field_index'] = i
            results.append(part_res)
        return _group_submit_response(repo, user, members, results, base_path)
    if action == 'student-preferences':
        def selected(key, allowed):
            value = p.get(key, [])
            value = [value] if isinstance(value, str) else value
            if not isinstance(value, list) or any(v not in allowed for v in value):
                raise InvalidRequest('关注设置无效')
            return sorted(set(value))
        types, levels = selected('types', TYPES), selected('levels', LEVELS)
        c.execute('''insert into student_learning_preferences(student_id, types_json, levels_json, updated_at)
                     values(?,?,?,?) on conflict(student_id)
                     do update set types_json=excluded.types_json,levels_json=excluded.levels_json,updated_at=excluded.updated_at''',
                  (uid, dumps(types), dumps(levels), learning.now()))
        c.commit()
        return {'message': '关注设置已保存', 'url': 'app'}
    if action == 'bank-start':
        key = str(p.get('request_key', ''))
        if not key or len(key) > 100 or key.startswith('practice-') or (key.startswith('similar-') and not similar):
            raise InvalidRequest('缺少提交标识')
        old = c.execute('select * from student_bank_trials where student_id=? and request_key=?', (uid, key)).fetchone()
        if old:
            if similar or old['question_id'] != p.get('question_id'):
                raise StateConflict('重复请求内容不一致')
            return {'url': 'app?trial=' + quote(old['id'])}
        frozen = frozen_question(repo, user, p.get('question_id', ''))
        tid = 'trial-' + uuid.uuid4().hex
        row=dict(id=tid,school_id=user['school_id'],student_id=uid,request_key=key,**frozen)
        if learning.enabled(c):row['source']='similar' if similar else 'bank'
        c.execute("insert into student_bank_trials("+",".join(row)+") values("+",".join("?" for _ in row)+")",tuple(row.values()))
        return {'url': 'app?trial=' + quote(tid)}
    if action in ('bank-solution', 'bank-submit', 'bank-add-wrong'):
        t = owned_trial(c, user, p.get('trial_id', ''))
        if t.get('source','legacy') not in ('legacy','bank','similar'):
            raise StateConflict('请在单题练习中完成本题')
        if action == 'bank-solution':
            c.execute('update student_bank_trials set viewed_at=coalesce(viewed_at,?) where id=? and outcome is null',
                      (learning.now(), t['id']))
            c.commit()
            return trial_solution_payload(t, base_path)
        if action == 'bank-add-wrong':
            if t['outcome'] not in ('wrong', 'blank'):
                raise InvalidRequest('只有做错的试做题可以加入错题本')
            from .daily import REPORT_TRIAL
            legacy = ""
            if learning.enabled(c):
                if not c.execute(f"select 1 from student_bank_trials t where t.id=? and {REPORT_TRIAL}",
                                 (t['id'],)).fetchone():
                    raise StateConflict('无法确认相似题的原错题')
                legacy = " and " + REPORT_TRIAL
            existing = c.execute('''select w.id from student_personal_wrongs w join student_bank_trials t on t.id=w.trial_id
                 where w.student_id=? and t.question_id=? and t.question_version=?''' + legacy, (uid, t['question_id'], t['question_version'])).fetchone()
            if not existing:
                c.execute('insert into student_personal_wrongs values(?,?,?,?)', ('personal-' + uuid.uuid4().hex, uid, t['id'], learning.now()))
            c.commit()
            return {'message': '已加入错题本', 'url': 'app?module=wrong'}
        answer = p.get('answer', '')
        answer = ','.join(sorted(set(answer))) if isinstance(answer, list) else str(answer)
        result = self_outcome(t['question_type'], p, t['viewed_at'])
        if t['outcome']:
            if t['answer'] != answer or (result and t['outcome'] != result):
                raise StateConflict('本次试做已经提交')
            res = {'outcome': t['outcome'], 'trial_id': t['id']}
            _attach_trial_choice_feedback(repo, t, res, t['answer'], base_path)
            return res
        if t['question_type'] in CHOICE and not answer.strip():
            raise InvalidRequest('请先选择选项')
        result = result or trial_outcome(t, answer)
        c.execute('update student_bank_trials set answer=?,outcome=?,submitted_at=? where id=?',
                  (answer, result, learning.now(), t['id']))
        from .integration_receipts import record
        if learning.enabled(c):record(c, "trial", t["id"], "learn" if t["viewed_at"] else "verify")
        res = {'outcome': result, 'trial_id': t['id']}
        _attach_trial_choice_feedback(repo, t, res, answer, base_path)
        return res
    if action in ('personal-solution', 'personal-submit'):
        w = c.execute('select * from student_personal_wrongs where id=? and student_id=?', (p.get('wrong_id'), uid)).fetchone()
        if not w:
            raise ResourceNotFound('错题不存在')
        t = owned_trial(c, user, w['trial_id'])
        if action == 'personal-solution':
            result = trial_solution_payload(t,base_path)
            c.execute('insert into learning_views values(?,?,?) on conflict(student_id,question_id) do update set viewed_at=excluded.viewed_at', (uid,t['question_id'],learning.now()))
            c.commit()
            return result
        if c.execute('select 1 from student_deleted_wrongs where student_id=? and wrong_id=?', (uid, w['id'])).fetchone():
            raise StateConflict('该错题已删除，如需重做请先在已删除列表中恢复')
        viewed = c.execute('select viewed_at from learning_views where student_id=? and question_id=?', (uid,t['question_id'])).fetchone()
        answer = p.get('answer', '')
        answer = ','.join(sorted(set(answer))) if isinstance(answer,list) else str(answer)
        result = self_outcome(t['question_type'],p,viewed)
        key = str(p.get('request_key',''))
        if not key or len(key)>100: raise InvalidRequest('缺少提交标识')
        policy = learning.student_policy(c, uid)
        pw_row = dict(id=w['id'], student_id=uid, submitted_at=t['submitted_at'] or w['created_at'], created_at=w['created_at'])
        is_mast = bool(c.execute('select 1 from student_mastered_wrongs where student_id=? and wrong_id=?', (uid, w['id'])).fetchone())
        old = c.execute('select * from student_personal_redos where student_id=? and request_key=?',(uid,key)).fetchone()
        if old:
            if old['wrong_id']!=w['id'] or old['answer']!=answer or (result and old['outcome']!=result):
                raise StateConflict('重复请求内容不一致')
            p_after = personal_progress(c, pw_row, is_mastered=is_mast, policy=policy)
            res = dict(old, correction={'kind':'personal_redo','id':old['id']})
            res['progress'] = p_after
            res['progress_message'] = learning.progress_feedback_message(
                p_after, p_after, res['outcome'], res['purpose'], reset_on_wrong=policy['reset_on_wrong'], replay=True
            )
            _attach_trial_choice_feedback(repo, t, res, old['answer'], base_path)
            return res
        if t['question_type'] in CHOICE and not answer.strip(): raise InvalidRequest('请先选择选项')
        result = result or trial_outcome(t, answer)
        rid='personal-redo-'+uuid.uuid4().hex
        from .diagnosis import assisted_today
        viewed_choice_today = t['question_type'] in CHOICE and viewed and learning.day(viewed[0]) == datetime.now(learning.TZ).date()
        purpose = 'learn' if viewed_choice_today or assisted_today(c,uid,t['question_id']) else 'verify'
        p_before = personal_progress(c, pw_row, is_mastered=is_mast, policy=policy)
        c.execute('insert into student_personal_redos(id,student_id,wrong_id,answer,outcome,self_reported,submitted_at,request_key,purpose) values(?,?,?,?,?,?,?,?,?)',
                  (rid,uid,w['id'],answer,result,int(t['question_type'] not in CHOICE),learning.now(),key,purpose))
        from .integration_receipts import record
        purpose = record(c, "personal_redo",rid,purpose)
        p_after = personal_progress(c, pw_row, is_mastered=is_mast, policy=policy)
        res = {
            'outcome': result,
            'correction': {'kind':'personal_redo','id':rid},
            'progress': p_after,
            'progress_message': learning.progress_feedback_message(
                p_before, p_after, result, purpose, reset_on_wrong=policy['reset_on_wrong']
            ),
        }
        _attach_trial_choice_feedback(repo, t, res, answer, base_path)
        if res.get('auto_show_solution'):
            c.execute('insert into learning_views values(?,?,?) on conflict(student_id,question_id) do update set viewed_at=excluded.viewed_at', (uid,t['question_id'],learning.now()))
        if not p.get('_group_transaction'):c.commit()
        return res
    raise InvalidRequest('未知学生操作')


def _group_submit_response(repo, user, members, results, base_path=''):
    res = group_result(results)
    choice_members = [w for w, r in zip(members, results) if r.get('choice_feedback') is not None]
    if not choice_members:
        return res
    all_tags = []
    for w in choice_members:
        member_tags = learning.knowledge_tags_summary(w.get('tag_list', []))
        if not member_tags:
            member_tags = learning.knowledge_tags_summary(repo.tags_for_question(w['question_id']))
        all_tags.extend(member_tags)
    res['knowledge_tags'] = list({t['id']: t for t in all_tags}.values())
    wrong_choice = [w for w, r in zip(members, results) if r.get('choice_feedback') is not None and r['outcome'] in ('wrong', 'blank')]
    if wrong_choice:
        fragments = [_wrong_solution_fragment(repo, user, w, base_path) for w in wrong_choice]
        res['auto_show_solution'] = True
        res['solution'] = {'solution_html': ''.join(fragments), 'solution_available': True}
    else:
        res['auto_show_solution'] = False
    return res


def group_result(results):
    outcome='pending' if any(r['outcome']=='pending' for r in results) else 'wrong' if any(r['outcome'] in ('wrong','blank') for r in results) else 'correct'
    msgs = [('%s：%s' % (r['label'], r['progress_message'])) for r in results if r.get('progress_message')]
    return {'outcome':outcome,'parts':results,'progress_message':'；'.join(msgs)}


def personal_progress(c, w, *, redo_rows=None, is_mastered=False, is_deleted=False, policy=None, today=None):
    today = today or datetime.now(learning.TZ).date()
    policy = policy or learning.student_policy(c, w['student_id'])
    rows = redo_rows if redo_rows is not None else c.execute(
        'select * from student_personal_redos where wrong_id=? order by submitted_at,id',
        (w['id'],),
    ).fetchall()
    from .daily import similar_events
    originals = [w.get('submitted_at') or w.get('created_at')]
    attempts = [(a['submitted_at'], a['outcome'], a['purpose'], True) for a in rows]
    return learning._evaluate_progress(
        originals,
        attempts,
        similar_events(c,w['student_id'],w['id']),
        is_mastered,
        today,
        is_deleted=is_deleted,
        intervals=policy['intervals'],
        reset_on_wrong=policy['reset_on_wrong'],
    )


def wrongs(repo, user, *, include_difficulty=True, include_mastered=False, include_deleted=False, include_sealed=False):
    c=repo.conn
    rows=c.execute('''select w.*,
            s.id as _snap_id, s.assessment_id as _snap_assessment_id, s.question_id as _snap_question_id,
            s.question_version as _snap_question_version, s.position as _snap_position, s.stem as _snap_stem,
            s.options_json as _snap_options_json, s.answer_json as _snap_answer_json,
            s.grading_rule_json as _snap_grading_rule_json, s.points as _snap_points,
            s.ontology_version_id as _snap_ontology_version_id,
            s.tag_snapshot_json as _snap_tag_snapshot_json
        from wrong_questions w
        join assessment_sessions a on a.id=w.assessment_id
        join student_responses r on r.id=w.response_id
        join question_version_snapshots s on s.id=r.snapshot_id
        join assessment_participants p on p.assessment_id=a.id and p.student_id=w.student_id
        where w.student_id=? and w.is_active=1 and a.grading_status='published' and p.status='present'
        and r.student_id=w.student_id and r.assessment_id=a.id and s.assessment_id=a.id and a.school_id=?
        order by w.created_at desc,w.id''',(user['id'],user['school_id'])).fetchall()
    mastered={r[0] for r in c.execute('select wrong_id from student_mastered_wrongs where student_id=?', (user['id'],))}
    try:
        deleted={r[0] for r in c.execute('select wrong_id from student_deleted_wrongs where student_id=?', (user['id'],))}
    except sqlite3.OperationalError:
        deleted=set()
    policy = learning.student_policy(c, user['id'])
    unique={}
    exam_items=[]
    from .question_seal import StudentSeal
    seal = StudentSeal(c, user['school_id'])
    for row in rows:
        raw=dict(row)
        s={
            'id': raw.pop('_snap_id'),
            'assessment_id': raw.pop('_snap_assessment_id'),
            'question_id': raw.pop('_snap_question_id'),
            'question_version': raw.pop('_snap_question_version'),
            'position': raw.pop('_snap_position'),
            'stem': raw.pop('_snap_stem'),
            'options_json': raw.pop('_snap_options_json'),
            'answer_json': raw.pop('_snap_answer_json'),
            'grading_rule_json': raw.pop('_snap_grading_rule_json'),
            'points': raw.pop('_snap_points'),
            'ontology_version_id': raw.pop('_snap_ontology_version_id'),
            'tag_snapshot_json': raw.pop('_snap_tag_snapshot_json'),
        }
        if seal.blocks(s['question_id'], snapshot=s):
            if not include_sealed:
                continue
            raw['sealed'] = True
        s['question_type']=loads(s['grading_rule_json'],{}).get('type','fill')
        is_del = raw['id'] in deleted
        is_mast = raw['id'] in mastered
        if is_del and not include_deleted:
            continue
        if is_mast and not is_del and not include_mastered:
            continue
        raw.update(snapshot=s,kind=s['question_type'],tag_list=loads(s['tag_snapshot_json'],[]),stem=s['stem'],personal=False)
        unique[raw['id']]=raw
        exam_items.append((raw, s))
    if exam_items:
        progress_map=learning.progress_bulk(
            c, user['id'], exam_items, mastered_ids=mastered, deleted_ids=deleted, policy=policy
        )
        for raw, _ in exam_items:
            raw['progress']=progress_map[raw['id']]
    personal_rows=c.execute('''select w.id,w.trial_id,w.created_at,t.* from student_personal_wrongs w
        join student_bank_trials t on t.id=w.trial_id where w.student_id=? and t.student_id=w.student_id and t.school_id=? order by w.created_at desc''',(user['id'],user['school_id'])).fetchall()
    personal_redos=defaultdict(list)
    if personal_rows:
        for redo in c.execute('select * from student_personal_redos where student_id=? order by submitted_at,id',(user['id'],)):
            personal_redos[redo['wrong_id']].append(redo)
    from .self_practice import NEW, private_versions
    hidden=private_versions(c,user,seal=seal) if personal_rows else None
    for r in personal_rows:
        sealed = hidden(r)
        if sealed:
            if not include_sealed or not seal.blocks(r['question_id'], revision=r['revision_id'], frozen=dict(r)):
                continue
            if r['source'] in NEW:
                from .integration_identity import class_allowed
                if not class_allowed(c, user):
                    continue
        w=dict(r);w['id']=r[0];w['trial_id']=r[1]
        if sealed:
            w['sealed'] = True
        is_del = w['id'] in deleted
        is_mast = w['id'] in mastered
        if is_del and not include_deleted:
            continue
        if is_mast and not is_del and not include_mastered:
            continue
        w.update(personal=True,kind=w['question_type'],tag_list=loads(w['tags_json'],[]),stem=loads(w['document_json'],{})['stem_md'])
        w['progress']=personal_progress(
            c, w, redo_rows=personal_redos.get(w['id'], ()), is_mastered=is_mast, is_deleted=is_del, policy=policy
        )
        unique[w['id']]=w
    contents=snapshot_contents_bulk(c,[s['id'] for _,s in exam_items],user['school_id'])
    def rank(w):
        p=w['progress']
        return (not p['is_deleted'] and not p['is_mastered'],not w['personal'],w['created_at'],w['id'])
    winners={}
    for w in sorted(unique.values(),key=rank,reverse=True):
        info=w if w['personal'] else contents.get(w['snapshot']['id'],{})
        v=info.get('revision_id') or ('q:'+str((w if w['personal'] else w['snapshot'])['question_version']))
        w['_version']=v
        key=(w['question_id'],v,info.get('child_key',''))
        winner=winners.setdefault(key,w)
        if rank(winner)[0]==rank(w)[0] and (winner is w or rank(w)[0]):
            winner.setdefault('_related',[]).append(w['id'])
    unique=winners
    stats = statistics(c, [w['question_id'] for w in unique.values()]) if include_difficulty else {}
    # Only bank_type is needed here; get_question would repeat the already
    # batched difficulty calculation once per wrong question.
    bank_kinds={}
    ids=list({w['question_id'] for w in unique.values()})
    for start in range(0,len(ids),400):
        batch=ids[start:start+400]
        bank_kinds.update(c.execute('select id,bank_type from questions where id in (%s)' %
            ','.join('?' for _ in batch),batch).fetchall())
    for w in unique.values():
        if include_difficulty:
            w['level'] = stats[w['question_id']]['label']
            w['_difficulty_stats'] = stats[w['question_id']]
        bank_kind=bank_kinds.get(w['question_id'],'unknown')
        w['filter_kind']='structured' if bank_kind=='solution' else bank_kind if bank_kind!='unknown' else w['kind']
    return list(unique.values())


def group_wrongs(repo, user, *, include_difficulty=True, include_mastered=False, include_deleted=False, include_sealed=False):
    """Merge display/review by the frozen parent revision, never by a paper number."""
    wrong_list = wrongs(
        repo,
        user,
        include_difficulty=include_difficulty,
        include_mastered=include_mastered,
        include_deleted=include_deleted,
        include_sealed=include_sealed,
    )
    snapshot_ids = [w['snapshot']['id'] for w in wrong_list if not w['personal']]
    contents = snapshot_contents_bulk(repo.conn, snapshot_ids, user['school_id'])
    groups={}
    for w in wrong_list:
        content=None if w['personal'] else contents.get(w['snapshot']['id'])
        w['_content']=content
        revision=w.get('revision_id') if w['personal'] else (content or {}).get('revision_id')
        document=loads(w['document_json'],{}) if w['personal'] else (content or {}).get('document',{})
        child=w.get('child_key','') if w['personal'] else (content or {}).get('child_key','')
        key=('revision:'+revision) if revision and document.get('children') else 'question:'+w['question_id']+':'+w['_version']
        g=groups.setdefault(key,dict(id=w['id'],key=key,members=[],document=document,revision_id=revision))
        w['child_key']=child
        labels={part['key']:part.get('label',part['key']) for part in document.get('children',[])}
        w['part_label']=labels.get(child,'本题')
        g['members'].append(w)
        if w.get('sealed'):
            g['sealed'] = True
    from .daily import group_category
    for g in groups.values():
        order={part['key']:i for i,part in enumerate(g['document'].get('children',[]))}
        active=[m for m in g['members'] if not m['progress']['is_deleted'] and not m['progress']['manually_mastered']]
        if active:
            g['members']=active
            if g['id'] not in {m['id'] for m in active}:g['id']=active[0]['id']
        g['members'].sort(key=lambda w:order.get(w['child_key'],0))
        g['anchor']=g['members'][0]
        g['number']=g['document'].get('number') or ''
        g['is_deleted'] = any(m['progress'].get('is_deleted') for m in g['members'])
        g['manually_mastered'] = (not g['is_deleted']) and any(m['progress'].get('manually_mastered') for m in g['members'])
        g['auto_mastered'] = (not g['is_deleted']) and all(m['progress'].get('auto_mastered') for m in g['members'])
        g['is_mastered'] = (not g['is_deleted']) and (
            g['manually_mastered'] or all(m['progress'].get('is_mastered') for m in g['members'])
        )
        g['category'] = group_category(g)
    return list(groups.values())


def review_members(g):
    return [
        w for w in g['members']
        if not w['progress'].get('is_mastered') and not w['progress'].get('is_deleted') and not w['progress']['pending']
    ]


def practice_members(g):
    if g['auto_mastered'] and not g['manually_mastered']:
        return [w for w in g['members'] if not w['progress']['pending']]
    return review_members(g)


def group_for(repo,user,wid,*,include_mastered=True,include_deleted=False):
    g=next((g for g in group_wrongs(repo,user,include_mastered=include_mastered,include_deleted=include_deleted) if any(w['id']==wid for w in g['members'])),None)
    if not g:raise PermissionDenied('错题不存在或尚未发布')
    return g


def group_first_record(c,g,user):
    if not g['document'].get('children'):
        return first_record(c,g['anchor'])
    needed={w['question_id'] for w in review_members(g)}
    by_question={w['question_id']:w for w in g['members']}
    records=[]
    anchor=g['anchor']
    labels={part['key']:part.get('label',part['key']) for part in g['document']['children']}
    if not anchor['personal']:
        rows=c.execute("""select s.id snapshot_id,s.question_id,
            coalesce(correction.child_key,b.child_key,'') child_key,r.id response_id
            from question_version_snapshots s
            left join snapshot_content_bindings b on b.snapshot_id=s.id
            left join historical_content_corrections correction on correction.snapshot_id=s.id and correction.state='active'
            left join student_responses r on r.snapshot_id=s.id and r.student_id=?
            where s.assessment_id=? and coalesce(correction.revision_id,b.revision_id)=? order by s.position""",
            (user['id'],anchor['assessment_id'],g['revision_id'])).fetchall()
        for r in rows:
            e=c.execute('select imported_score,imported_max_score from response_evidence where response_id=? and imported_score is not null order by rowid limit 1',((by_question.get(r['question_id']) or {}).get('response_id',r['response_id']),)).fetchone()
            score=('%s%s'%(e[0],(' / '+str(e[1])) if e[1] is not None else '')) if e else '未导入得分'
            records.append((r['question_id'],labels.get(r['child_key'],'本题'),score))
    if not records:
        records=[(w['question_id'],w['part_label'],'题库试做 · '+learning.LABELS[w['outcome']] if w['personal'] else '未导入得分') for w in g['members']]
    return '<section class="first-score"><h4>首次作答得分情况</h4><table><thead><tr><th>小问</th><th>首次得分</th><th>复习提示</th></tr></thead><tbody>'+''.join(
        '<tr><td>%s</td><td>%s</td><td>%s</td></tr>'%(esc(label),esc(score),'需要复习' if qid in needed else '等待教师确认' if (by_question.get(qid) or {}).get('progress',{}).get('pending') else '无需复习') for qid,label,score in records)+'</tbody></table></section>'


def group_attempt_count(c,user,g):
    ids=[w['id'] for w in g['members']];placeholders=','.join('?' for _ in ids)
    rows=c.execute('select id,request_key from redo_attempts where student_id=? and wrong_question_id in ('+placeholders+')',(user['id'],*ids)).fetchall()
    rows+=c.execute('select id,request_key from student_personal_redos where student_id=? and wrong_id in ('+placeholders+')',(user['id'],*ids)).fetchall()
    return len({r['request_key'].split(':')[1] if (r['request_key'] or '').startswith('group:') else r['id'] for r in rows})


def group_practice(repo,user,g,base_path,next_url,catalog_items=None):
    from .learning_views import hidden,form
    c=repo.conn;members=practice_members(g)
    # Preserve the ordinary choice workflow for a stand-alone question.
    if not g['document'].get('children'):
        return practice(repo,user,g['anchor'],base_path,next_url,group=g,catalog_items=catalog_items)
    from .diagnosis import panel
    from .weak_knowledge import panel as weak_panel
    weak_html=weak_panel(repo,user,g,catalog_items=catalog_items,variant='diagnosis')
    body=wrong_render(c,g['anchor'],user,base_path)+group_first_record(c,g,user)+panel(g['id'],g['members'],extra_html=weak_html)
    fields=[]
    for i,w in enumerate(members):
        label=esc(w['part_label'])
        if w['kind'] in CHOICE:
            from .question_content import render_snapshot_options
            options=render_snapshot_options(c,w['snapshot']['id'],user['school_id'],base_path) if not w['personal'] else None
            if options is None:
                unit=next(part for part in g['document']['children'] if part['key']==w['child_key'])
                options=[dict(key=o['key'],html=render_markdown(o['markdown'])) for o in unit.get('options',[])]
            fields.append('<section class="group-choice"><h4>%s</h4>%s</section>'%(label,controls(options,w['kind']).replace('name="answer"','name="answer_%s"'%i)))
        else:
            fields.append(
                '<div class="group-self-row">'
                '<span class="group-self-title">%s</span>'
                '<div class="group-self-toggle" role="radiogroup" aria-label="%s 本次结果">'
                '<label class="group-self-option is-correct"><input type="radio" name="result_%s" value="correct" required><span>✓ 我做对了</span></label>'
                '<label class="group-self-option is-wrong"><input type="radio" name="result_%s" value="wrong" required><span>✗ 我做错了</span></label>'
                '</div></div>' % (label, label, i, i)
            )
    form_html=''
    has_subjective = any(w['kind'] not in CHOICE for w in members)
    controls_hidden = ' hidden' if all(w['kind'] not in CHOICE for w in members) else ''
    if members:
        paper_btn = '<button type="button" class="secondary" data-paper-checked>我已对照纸质答案/讲评，直接记录结果</button>' if has_subjective else ''
        form_html='<form class="student-practice-form" data-action="group-submit" data-next="%s">%s<input type="hidden" name="paper_checked" value=""><fieldset data-group-controls%s><legend>提交此次练习的小问</legend>%s<button type="submit">提交本题复习结果</button></fieldset><div role="status"></div></form>'%(esc(next_url),hidden('wrong_id',g['id'])+hidden('member_ids',dumps([w['id'] for w in members])),controls_hidden,''.join(fields))
        action_bar = '<div class="student-practice-solution-actions"><button type="button" class="secondary" data-student-solution="group-solution" data-id="%s">查看答案与解析</button>%s</div>' % (esc(g['id']), paper_btn)
    else:
        action_bar = '<button type="button" class="secondary" data-student-solution="group-solution" data-id="%s">查看答案与解析</button>' % esc(g['id'])
        if g.get('manually_mastered'):
            body+='<p>本题已由你标记为「已掌握」。如需重新按间隔复习各小问，可恢复为待掌握。</p>' + form('wrong-unmaster', hidden('wrong_id', g['id']) + '<button type="submit" class="secondary">恢复为待掌握</button>')
        elif g.get('auto_mastered'):
            body+='<p>本题需要复习的小问已全部累计巩固达标，标记为「已掌握」。</p>'
        else:
            body+='<p>当前没有可提交的小问，待确认的小问需等待教师处理。</p>'
    # Load all active-exercise figures, including options, without a viewport gate.
    tags_html = tag_links([t for m in g['members'] for t in m.get('tag_list', [])])
    return ('<article class="student-practice" id="practice"><h2>第 %s 次重做</h2>%s%s%s%s<div class="solution-output" role="status"></div><a class="practice-next" href="%s" hidden>下一题</a></article>'%(group_attempt_count(c,user,g)+1,tags_html,body,form_html,action_bar,esc(next_url))).replace('loading="lazy"', 'loading="eager"')


def library_layout(sidebar,body):
    return '<div class="student-library-layout"><button type="button" class="student-filter-backdrop" aria-label="关闭筛选条件" hidden></button>%s<div class="student-library-content">%s</div></div>'%(sidebar,body)


def tag_filters(repo,user,params):
    if not any((params.get(kind) or [''])[0] for kind in KINDS):
        return {}
    catalog=question_bank.taxonomy(repo,user);result={}
    for kind in KINDS:
        selected=(params.get(kind) or [''])[0]
        if not selected: continue
        ids={selected}
        while True:
            children={t['id'] for t in catalog[kind] if t.get('parent_id') in ids}
            if children.issubset(ids):break
            ids.update(children)
        result[kind]=ids
    return result


def match(w,params,tag_sets=None):
    value=lambda key:(params.get(key) or [''])[0]
    return ((not value('type') or w.get('filter_kind',w['kind'])==value('type')) and
            (not value('level') or w['level']==value('level')) and
            (not value('search') or value('search').lower() in w['stem'].lower()) and
            all(not value(k) or any(t['tag_type']==k and t['tag_id'] in ((tag_sets or {}).get(k) or {value(k)}) for t in w['tag_list']) for k in KINDS))


def knowledge_picker(items,selected):
    """Native disclosure controls keep large taxonomies navigable without JS."""
    by_id={t['id']:t for t in items};children=defaultdict(list)
    for t in items:children[t.get('parent_id') if t.get('parent_id') in by_id else None].append(t)
    ancestors=set();current=selected
    while current in by_id and current not in ancestors:
        ancestors.add(current);current=by_id[current].get('parent_id')
    def choice(value,label):
        return '<label class="student-knowledge-choice"><input type="radio" name="knowledge" value="%s"%s><span>%s</span></label>'%(esc(value),' checked' if value==selected else '',esc(label))
    def branch(t,seen):
        if t['id'] in seen:return ''
        subs=children[t['id']]
        if not subs:return choice(t['id'],t['name'])
        return '<details class="student-knowledge-branch"%s><summary>%s</summary><div>%s%s</div></details>'%(' open' if t['id'] in ancestors else '',esc(t['name']),choice(t['id'],'全部：'+t['name']),''.join(branch(child,seen|{t['id']}) for child in subs))
    return '<fieldset class="student-knowledge-tree"><legend>知识点</legend>'+choice('','全部知识点')+''.join(branch(t,set()) for t in children[None])+'</fieldset>'


def filters(repo,user,module,params,bank=False,*,deleted_total=0):
    from .learning_views import hidden
    from .wrong_causes import CAUSES
    from .weak_knowledge import marked_tags_for_student
    catalog=question_bank.taxonomy(repo,user)
    selected=lambda key:(params.get(key) or [''])[0]
    def picker(key,label,items):
        return '<label>%s<select name="%s"><option value="">全部</option>%s</select></label>'%(label,key,''.join(
            '<option value="%s"%s>%s</option>'%(esc(k),' selected' if selected(key)==k else '',esc(v)) for k,v in items))
    remember = ' data-remember-wrong-filters="%s"' % esc(user['id']) if module == 'wrong' else ''
    reset_url = 'app?module='+module+('&filters=1&reset=1' if remember else '')
    reset_attr = ' data-wrong-reset' if module == 'wrong' else ''
    current_view = selected('view') if selected('view') in WRONG_VIEWS else 'unmastered'
    page_size_picker = ''
    if bank:
        current_size = selected('page_size') or str(DEFAULT_BANK_PAGE_SIZE)
        page_size_picker = '<label>每页题数<select name="page_size">' + ''.join(
            '<option value="%s"%s>%s</option>' % (str(sz), ' selected' if current_size == str(sz) else '', '%s 道题' % sz)
            for sz in BANK_PAGE_SIZES
        ) + '</select></label>'
    trash_entry = (
        '<div class="student-wrong-trash-entry">'
        '<a href="app?module=wrong&amp;filters=1&amp;view=deleted" data-wrong-view="deleted" class="student-wrong-trash-link%s">'
        '查看已删除错题（<span data-wrong-deleted-count>%s</span> 题，可恢复）'
        '</a></div>' % (' is-active' if current_view == 'deleted' else '', deleted_total)
        if module == 'wrong' else ''
    )
    return '<aside class="student-filter-sidebar"><details class="student-filter-drawer" data-filter-scope="'+module+'" open><summary aria-label="展开或收起筛选条件" title="筛选条件"><svg class="student-filter-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="M4 5h16l-6 7v6l-4 2v-8Z"/></svg><span class="student-filter-title">筛选条件</span></summary><form method="get" class="student-filters"'+remember+'>'+hidden('module',module)+(hidden('filters','1')+hidden('view',current_view) if remember else '')+'<label>搜索题目<input type="search" name="search" value="'+esc(selected('search'))+'"></label>'+knowledge_picker(catalog['knowledge'],selected('knowledge'))+''.join(
        picker(k,label,[(t['id'],t['path_text']) for t in catalog[k]]) for k,label in KINDS.items() if k!='knowledge')+(picker('cause','我标记的错因',[('unmarked','尚未标记')]+list(CAUSES.items()))+picker('weak_knowledge','我标记的薄弱知识点',[('marked','已主动标记薄弱'),('unmarked','尚未标记薄弱')]+marked_tags_for_student(repo.conn,user)) if module=='wrong' else '')+picker('type','题型',list(TYPES.items()))+picker('level','难度',[(l,l) for l in LEVELS])+(
        picker('batch','导入批次',[(r['id'],r['source_file_name']) for r in repo.conn.execute('select id,source_file_name from question_import_batches where school_id=? order by created_at desc',(user['school_id'],))])+
        picker('paper','试卷',[(r['id'],r['title']) for r in question_bank.list_papers(repo,user)]) + page_size_picker if bank else '')+'<div class="student-filter-actions"><button>筛选</button><a href="'+esc(reset_url)+'"'+reset_attr+'>重置筛选</a></div></form>'+trash_entry+'</details></aside>'


def first_record(c,w):
    if w['personal']:
        source='<p>来源：题库试做 · %s</p>'%learning.LABELS[w['outcome']]
        if w['kind'] in CHOICE:
            source+='<details class="first-answer"><summary>首次作答记录</summary><p>%s</p></details>'%esc(w['answer'] or '空白')
        return source
    r=c.execute('select initial_answer from student_responses where id=?',(w['response_id'],)).fetchone()
    if w['kind'] in CHOICE:
        return '<details class="first-answer"><summary>首次作答记录</summary><p>%s</p></details>'%esc(r[0] or '空白')
    evidence=c.execute('''select imported_score,imported_max_score from response_evidence
        where response_id=? and imported_score is not null order by rowid limit 1''',(w['response_id'],)).fetchone()
    score = ('%s%s'% (evidence[0],(' / '+str(evidence[1])) if evidence[1] is not None else '')) if evidence else '未导入得分'
    return '<p class="first-score">首次作答得分：%s</p>'%esc(score)


def wrong_render(c,w,user,base_path,*,difficulty_stats=None):
    from .learning_views import question_fragment
    if w['personal']:
        t=dict(w,id=w['trial_id'])
        return trial_render(t,base_path,whole_group=True,report_view=(c,user,'personal_wrong'))
    return question_fragment(c,w['snapshot'],user,base_path,whole_group=True,difficulty_stats=difficulty_stats,content=w.get('_content'),report_source='exam_wrong',report_context=w['id'])


def tag_links(tags, *, active=None):
    order = {'knowledge': 0, 'ability': 1, 'literacy': 2}
    seen = set()
    items = []
    for t in sorted(tags or (), key=lambda item: order.get(item.get('tag_type'), 9)):
        kind = t.get('tag_type')
        tid = t.get('tag_id')
        name = t.get('name')
        if kind not in KINDS or not tid or not name or (kind, tid) in seen:
            continue
        seen.add((kind, tid))
        is_active = bool(active and active.get(kind) == tid)
        cls = 'pill tag-link tag-link-%s%s' % (esc(kind), ' is-active' if is_active else '')
        aria = ' aria-current="true"' if is_active else ''
        items.append(
            '<a class="%s" href="app?module=bank&amp;%s=%s" title="前往题库查看该%s相关题目"%s>%s：%s</a>'
            % (cls, esc(kind), quote(tid), esc(KINDS[kind]), aria, esc(KINDS[kind]), esc(name))
        )
    return '<div class="student-tag-links" aria-label="相关标签">%s</div>' % ''.join(items) if items else ''


def controls(rows,kind):
    control='checkbox' if kind=='multiple_choice' else 'radio'
    return '<fieldset class="student-options"><legend>选择你的答案%s</legend>%s</fieldset>'%('（可多选）' if control=='checkbox' else '', ''.join(
        '<label class="student-option"><input type="%s" name="answer" value="%s"><span class="option-key">%s.</span><span class="option-body">%s</span></label>'%(control,esc(r['key']),esc(r['key']),r['html']) for r in rows))


def practice(repo,user,w,base_path,next_url,group=None,catalog_items=None):
    from .learning_views import hidden,form,question_fragment,question_part_context
    from .question_content import render_snapshot_options
    c=repo.conn;personal=w.get('personal',False);trial='snapshot' not in w and 'trial_id' not in w and 'document_json' in w and not personal
    if trial:
        kind=w['question_type']; unit=loads(w['document_json'],{})
        if w['child_key']: unit=next(child for child in unit['children'] if child['key']==w['child_key'])
        url=lambda aid:base_path+'/api/student-question-assets/'+quote(aid)+'?trial_id='+quote(w['id'])
        options=[dict(key=o['key'],html=render_markdown(o['markdown'],url)) for o in unit.get('options',[])]
        stem=trial_render(w,base_path,options=kind not in CHOICE,report_view=(c,user,'trial'))
        action='bank-submit';identifier=hidden('trial_id',w['id']);solution='bank-solution';sid=w['id'];number='题库试做'
    else:
        kind=w['kind'];action='personal-submit' if personal else 'submit';identifier=hidden('wrong_id',w['id'])+hidden('unified','1')
        solution='personal-solution' if personal else 'solution';sid=w['id']
        count=c.execute('select count(*) from '+('student_personal_redos where wrong_id=?' if personal else 'redo_attempts a join wrong_questions w on w.id=a.wrong_question_id where a.student_id=? and w.question_id=?'),(w['id'],) if personal else (user['id'],w['question_id'])).fetchone()[0]
        number='第 %s 次重做'%(count+1)
        if personal:
            t=dict(w,id=w['trial_id']);stem=trial_render(t,base_path,options=kind not in CHOICE,report_view=(c,user,'personal_wrong'))
            document=loads(w['document_json'],{});unit=next((part for part in document.get('children',[]) if part['key']==w['child_key']),document)
            url=lambda aid:base_path+'/api/student-question-assets/'+quote(aid)+'?trial_id='+quote(w['trial_id'])
            options=[dict(key=o['key'],html=render_markdown(o['markdown'],url)) for o in unit.get('options',[])]
        else:
            s=w['snapshot'];stem=question_part_context(c,s,user['school_id'])+question_fragment(c,s,user,base_path,include_options=kind not in CHOICE,whole_group=True,report_source='exam_wrong',report_context=w['id'])
            options=render_snapshot_options(c,s['id'],user['school_id'],base_path)
            if options is None:
                raw=loads(s['options_json'],{})
                if isinstance(raw,list):raw={chr(65+i):v for i,v in enumerate(raw)}
                options=[dict(key=k,html=render_markdown(v)) for k,v in raw.items()]
    if not trial:
        from .diagnosis import panel
        from .weak_knowledge import panel as weak_panel
        g=group or dict(id=w['id'],key='question:'+w['question_id'],members=[w])
        stem+=panel(w['id'],[w],extra_html=weak_panel(repo,user,g,catalog_items=catalog_items,variant='diagnosis'))
    choice=kind in CHOICE
    answer=controls(options,kind)+'<button type="submit">提交作答</button>' if choice else '<p>在纸上完成这道题，查看答案（或对照纸质讲评）后标注本次结果。</p><input type="hidden" name="paper_checked" value=""><div data-self-controls hidden><button type="submit" name="self_outcome" value="correct">我做对了</button><button type="submit" name="self_outcome" value="wrong">我做错了</button></div>'
    f=form(action,identifier+answer)
    f=f.replace('class="learning-form"','class="student-practice-form" data-next="'+esc(next_url)+'"')
    result=''
    if trial and w.get('outcome'):
        result='<p>本次结果：%s</p>'%learning.LABELS[w['outcome']]
        if w['outcome'] in ('wrong','blank'):
            result+=form('bank-add-wrong',hidden('trial_id',w['id'])+'<p>是否将这道题加入错题本？</p><button>加入错题本</button><a href="app?module=bank">暂不加入</a>')
        f=''
    # Load all active-exercise figures, including options, without a viewport gate.
    practice_tags = loads(w.get('tags_json'), []) if trial else [t for m in (group['members'] if group else [w]) for t in m.get('tag_list', [])]
    tags_html = tag_links(practice_tags)
    paper_btn = '' if (choice or (trial and w.get('outcome'))) else '<button type="button" class="secondary" data-paper-checked>我已对照纸质答案/讲评，直接记录结果</button>'
    sol_actions = '<div class="student-practice-solution-actions"><button type="button" class="secondary" data-student-solution="%s" data-id="%s">查看答案与解析</button>%s</div>' % (solution, esc(sid), paper_btn)
    return ('<article class="student-practice" id="practice"><h2>%s</h2>%s%s%s%s%s<div class="solution-output" role="status"></div><a class="practice-next" href="%s" hidden>下一题</a></article>'%(number,tags_html,stem,f,result,sol_actions,esc(next_url))).replace('loading="lazy"', 'loading="eager"')


def graph(repo,user):
    c=repo.conn;uid=user['id'];groups=defaultdict(lambda:dict(total=0,wrong=0,questions=set()))
    rows=[dict(r) for r in c.execute('''select r.question_id,r.outcome,s.tag_snapshot_json tags_json from student_responses r
        join question_version_snapshots s on s.id=r.snapshot_id join assessment_sessions a on a.id=r.assessment_id
        join assessment_participants p on p.assessment_id=a.id and p.student_id=r.student_id
        where r.student_id=? and p.status='present' and a.grading_status='published'
        union all select w.question_id,a.outcome,s.tag_snapshot_json from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id
        join student_responses r on r.id=w.response_id join question_version_snapshots s on s.id=r.snapshot_id
        where a.student_id=? and w.is_active=1''',(uid,uid))]
    rows += [dict(r) for r in c.execute('select question_id,outcome,tags_json from student_bank_trials where student_id=? and outcome is not null',(uid,))]
    rows += [dict(r) for r in c.execute('''select t.question_id,r.outcome,t.tags_json from student_personal_redos r
        join student_personal_wrongs w on w.id=r.wrong_id join student_bank_trials t on t.id=w.trial_id where r.student_id=?''',(uid,))]
    for r in rows:
        if r['outcome'] not in ('correct','wrong','blank'):continue
        seen=set()
        for t in loads(r['tags_json'],[]):
            key=(t['tag_type'],t['tag_id'])
            if key in seen or key[0] not in KINDS:continue
            seen.add(key);g=groups[key];g['name']=t['name'];g['total']+=1;g['wrong']+=r['outcome']!='correct';g['questions'].add(r['question_id'])
    out=['<p>错误率＝错误及空白次数 / 已确认作答次数，包含考试、重做与试做；非选择题含学生自评，待确认记录不计入。</p>']
    for kind,title in KINDS.items():
        out.append('<section class="student-tag-chart"><h3>%s</h3><ol>'%title)
        entries=sorted([(key,g) for key,g in groups.items() if key[0]==kind],key=lambda pair:(-pair[1]['wrong']/pair[1]['total'],-pair[1]['total'],pair[1]['name']))
        for key,g in entries:
            rate=100*g['wrong']/g['total']
            out.append('<li><a href="app?module=bank&%s=%s"><span>%s</span><meter min="0" max="100" value="%.2f">%.1f%%</meter><strong>%.1f%%</strong><small>%s / %s 次 · %s 道题</small></a></li>'%(kind,quote(key[1]),esc(g['name']),rate,rate,rate,g['wrong'],g['total'],len(g['questions'])))
        if not entries:out.append('<li>暂无已确认的%s作答记录。</li>'%title)
        out.append('</ol></section>')
    return ''.join(out)


def original_link(kind, record_id, back, label='查看原题', extra=''):
    url = 'app?' + urlencode(dict(original=kind, id=record_id, back=back)) + extra
    return '<a class="daily-go" href="%s">%s</a>' % (esc(url), esc(label))


def _list_url(params, default):
    module = (params.get('back') or [default])[0]
    fields = {
        'today': (), 'history': (), 'starmap': ('window', 'node'),
        'wrong': (*WRONG_FILTER_FIELDS, 'filters', 'view', 'page', 'page_size'),
        'bank': (*WRONG_FILTER_FIELDS, 'paper', 'page', 'page_size'),
    }
    if module not in fields:
        module = default
    query = {'module': module}
    for key in fields[module]:
        if params.get(key):
            query[key] = params[key][0]
    return 'app?' + urlencode(query)


def _practice_navigation(params, kind, key, default):
    url = _list_url(params, default)
    back, _, rest = url.split('module=', 1)[1].partition('&')
    return ('<nav class="original-links"><a href="%s">← 返回列表</a>%s</nav>' %
            (esc(url), original_link(kind, key, back, extra=('&' + rest if rest else ''))))


def _similar_origin(c, user, tid, back):
    row = c.execute("""select l.wrong_id from daily_similar_links l
        join wrong_questions w on w.id=l.wrong_id and w.student_id=l.student_id and w.question_id=l.question_id
        join assessment_sessions a on a.id=w.assessment_id
        where l.trial_id=? and l.student_id=? and a.school_id=? and a.grading_status='published'""",
        (tid, user['id'], user['school_id'])).fetchone()
    return original_link('wrong', row[0], back, '查看对应原错题') if row else ''


def _original_page(c, user, params, base_path):
    """Review submitted work using the frozen question and its authorized solution."""
    from .fill_rules import reference_answer
    from .learning_views import question_fragment, question_part_context
    kind = params['original'][0]
    key = (params.get('id') or [''])[0]
    uid, school = user['id'], user['school_id']
    back = _list_url(params, 'history')
    attempt = None
    if kind in ('redo', 'personal'):
        if kind == 'redo':
            attempt = c.execute("""select wrong_question_id, submitted_at, outcome, answer, self_reported
                from redo_attempts where id=? and student_id=? and school_id=?""", (key, uid, school)).fetchone()
        else:
            attempt = c.execute("""select wrong_id, submitted_at, outcome, answer, self_reported
                from student_personal_redos where id=? and student_id=?""", (key, uid)).fetchone()
        if not attempt:
            raise ResourceNotFound('练习记录不存在')
        key = attempt[0]
    if kind in ('wrong', 'personal', 'redo'):
        personal = c.execute('select trial_id from student_personal_wrongs where id=? and student_id=?',
                             (key, uid)).fetchone() if kind != 'redo' else None
        if personal:
            kind, key = 'trial', personal[0]
        elif kind != 'personal':
            row = c.execute('select response_id from wrong_questions where id=? and student_id=? and school_id=?',
                            (key, uid, school)).fetchone()
            if row:
                kind, key = 'response', row[0]

    related = ''
    solution = None
    solution_document, solution_child = {}, ''
    if kind == 'trial':
        t = owned_trial(c, user, key)
        title = '题库试做'
        document = loads(t['document_json'], {})
        if document.get('number'):
            title += ' · 第 %s 题' % document['number']
        for part in document.get('children', []):
            if part['key'] == t['child_key']:
                title += ' · ' + part['label']
        body = trial_render(t, base_path, whole_group=True)
        if t['outcome'] and t['submitted_at']:
            payload = trial_solution_payload(t, base_path)
            solution = payload['solution_html'] if payload['solution_available'] else ''
            solution_document, solution_child = document, t['child_key']
            if not attempt:
                attempt = dict(t, self_reported=t['question_type'] not in CHOICE)
        related = _similar_origin(c, user, key, (params.get('back') or ['history'])[0])
    elif kind == 'response':
        snapshot = c.execute("""select s.*, a.title, r.outcome as response_outcome from student_responses r
            join question_version_snapshots s on s.id=r.snapshot_id and s.assessment_id=r.assessment_id and s.question_id=r.question_id
            join assessment_sessions a on a.id=s.assessment_id and a.school_id=r.school_id
            join assessment_participants p on p.assessment_id=a.id and p.student_id=r.student_id
            where r.id=? and r.student_id=? and r.school_id=? and p.status='present' and a.grading_status='published'""",
            (key, uid, school)).fetchone()
        from .question_seal import StudentSeal
        if not snapshot or StudentSeal(c, school).blocks(snapshot['question_id'], snapshot=dict(snapshot)):
            raise ResourceNotFound('原题不存在或尚未发布')
        title = '%s · 作答序号 %s' % (snapshot['title'], snapshot['position'])
        body = question_part_context(c, snapshot, school) + question_fragment(c, snapshot, user, base_path, whole_group=True)
        if snapshot['response_outcome'] in ('correct', 'wrong', 'blank'):
            binding = snapshot_content(c, snapshot['id'], school)
            if binding:
                solution_document, solution_child = binding['document'], binding['child_key']
                solution = render_snapshot_solution(c, snapshot['id'], school, base_path) or ''
            else:
                answer = reference_answer(loads(snapshot['grading_rule_json'], {}))
                solution = render_markdown('参考答案：' + str(answer)) if answer is not None and answer != '' else ''
        if params.get('back') == ['exam']:
            back = 'exams?id=%s#exam-question-%s' % (quote(snapshot['assessment_id']), snapshot['position'])
    else:
        raise ResourceNotFound('原题不存在')
    if kind=='trial' and t.get('skipped_at_ms') is None:
        related+=integration_buttons('trial',t['question_id'],t['id'])
    if kind=='response':
        wrong=c.execute("select id from wrong_questions where response_id=? and student_id=? and is_active=1",(key,uid)).fetchone()
        if wrong:related+=integration_buttons('wrong',snapshot['question_id'],wrong['id'])
    result = ''
    if attempt:
        answer = '学生自评' if attempt['self_reported'] else '我的作答：' + (attempt['answer'] or '空白')
        result = '<p>%s · %s · %s</p>' % (
            learning.instant(attempt['submitted_at']).astimezone(learning.TZ).strftime('%m月%d日 %H:%M'),
            esc(answer), esc(learning.LABELS[attempt['outcome']]))
    if solution is not None:
        part = next((p for p in solution_document.get('children', []) if p['key'] == solution_child), {})
        if not solution:
            solution = '<p>此版本未收录参考答案。</p>'
        if not (solution_document.get('analysis_md', '').strip() or part.get('analysis_md', '').strip()):
            solution += '<p>此版本未收录解析。</p>'
        body += '<details><summary>查看参考答案与解析</summary>%s</details>' % solution
    return ('<section class="panel learning student-workspace"><article class="student-practice">'
            '<a class="daily-go" href="%s">← 返回列表</a><h2>%s</h2><p>原题回看 · 只读</p>%s%s%s'
            '</article></section><link rel="stylesheet" href="assets/student-learning.css?v=challenge-v2">'
            '<script src="assets/student-learning.js?v=challenge-v3" defer></script>'
            % (esc(back), esc(title), result, body, related))


def history(repo,user):
    c=repo.conn;uid=user['id']
    out=['<h3>历史考试</h3><ul class="student-exam-list">']
    rows=c.execute('''select a.id,a.title,a.created_at from assessment_sessions a join assessment_participants p on p.assessment_id=a.id
        where p.student_id=? and p.status='present' and a.grading_status='published' and a.school_id=? order by a.created_at desc,a.id''',(uid,user['school_id'])).fetchall()
    from . import exam_video
    from .question_seal import StudentSeal
    seal = StudentSeal(c, user['school_id'])
    for r in rows:
        video = (' <a href="videos?exam=%s">▶ 整卷讲解</a>' % quote(r['id'])
                 if exam_video.links(repo, user, r['id'], seal=seal) else '')
        out.append('<li><a href="exams?id=%s">%s</a>%s<time>%s</time></li>' %
                   (quote(r['id']),esc(r['title']),video,esc(r['created_at'][:10])))
    if not rows:out.append('<li>暂无已发布的考试记录。</li>')
    out.append('</ul><h3>最近练习结果</h3><p>考试首次作答与后续练习分别保存；自评结果会明确标注。</p><ul class="student-history-list">')
    attempts=[dict(r) for r in c.execute('''select a.id,a.submitted_at,a.answer,a.outcome,a.self_reported,s.stem,s.question_id,
              s.options_json,s.id snapshot_id
       from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id join student_responses r on r.id=w.response_id
       join question_version_snapshots s on s.id=r.snapshot_id and s.assessment_id=r.assessment_id
       join assessment_sessions e on e.id=s.assessment_id and e.school_id=a.school_id
       join assessment_participants p on p.assessment_id=e.id and p.student_id=a.student_id
       where a.student_id=? and w.student_id=a.student_id and r.student_id=a.student_id
       and e.grading_status='published' and p.status='present' and e.school_id=? ''',(uid,user['school_id']))]
    from .question_seal import StudentSeal
    from .self_practice import private_versions
    seal = StudentSeal(c, user['school_id'])
    attempts = [a for a in attempts if not seal.blocks(a['question_id'], snapshot=dict(a, id=a['snapshot_id']))]
    for a in attempts:a['url']='app?original=redo&id='+quote(a['id'])+'&back=history';a['source']='重做'
    hidden=private_versions(c,user,seal=seal)
    for r in c.execute('select * from student_bank_trials where student_id=? and school_id=? and outcome is not null',(uid,user['school_id'])):
        if hidden(r):continue
        a=dict(r);a.update(stem=loads(a['document_json'],{})['stem_md'],self_reported=a['question_type'] not in CHOICE,url=('app?trial='+quote(a['id']) if a['source'] in ('self','studyagent','edusimu') else 'app?original=trial&id='+quote(a['id'])+'&back=history'),source='题库试做');attempts.append(a)
    for r in c.execute('''select r.*,t.document_json,t.question_id,t.question_version,t.revision_id,t.child_key,t.source from student_personal_redos r join student_personal_wrongs w on w.id=r.wrong_id
                         join student_bank_trials t on t.id=w.trial_id where r.student_id=? and w.student_id=r.student_id and t.student_id=r.student_id and t.school_id=?''',(uid,user['school_id'])):
        if hidden(r):continue
        a=dict(r);a.update(stem=loads(a['document_json'],{})['stem_md'],url='app?original=personal&id='+quote(a['id'])+'&back=history',source='重做');attempts.append(a)
    for a in sorted(attempts,key=lambda a:a['submitted_at'],reverse=True)[:50]:
        out.append('<li><a href="%s">%s</a><p>%s · %s%s · %s</p></li>'%(esc(a['url']),esc(a['stem'][:90] or '查看原题'),learning.instant(a['submitted_at']).astimezone(learning.TZ).strftime('%Y-%m-%d %H:%M'),a['source'],' · 学生自评' if a['self_reported'] else (' · 选择：'+esc(a['answer']) if a['answer'] else ''),learning.LABELS[a['outcome']]))
    if not attempts:out.append('<li>暂无练习记录。</li>')
    out.append('</ul>');return ''.join(out)


def _bank_page_numbers(current, total):
    if total <= 7:
        return list(range(1, total + 1))
    pages = [1]
    left = max(2, current - 1)
    right = min(total - 1, current + 1)
    if left > 2:
        pages.append(None)
    pages.extend(range(left, right + 1))
    if right < total - 1:
        pages.append(None)
    pages.append(total)
    return pages


DRILL_TRIAL_NOTICE = (
    '<p class="trial-notice trial-notice-drill" data-trial-notice="drill">'
    '<span class="trial-badge">试行版</span>'
    '<span class="trial-notice-sep">：</span>'
    '<span class="trial-notice-text">新功能刚上线，可能还不稳定，如遇异常欢迎反馈。</span>'
    '</p>'
)


def integration_buttons(kind,qid,record='',label=''):
    return '<div class="campus-actions" data-ref="%s" data-question="%s" data-record="%s" data-label="%s"></div>'%(
        kind,esc(qid),esc(record),esc(label))


def bank_page_data(repo, user, params, base_path=''):
    require_student(user)
    value = lambda k: (params.get(k) or [''])[0]
    try:
        page = max(1, int(value('page') or '1'))
    except ValueError:
        raise InvalidRequest('页码无效')
    try:
        page_size = int(value('page_size') or DEFAULT_BANK_PAGE_SIZE)
    except ValueError:
        raise InvalidRequest('每页数量无效')
    if page_size not in BANK_PAGE_SIZES:
        raise InvalidRequest('每页数量无效')

    c = repo.conn
    school_id = user['school_id']
    video_cache = {}
    batch = value('batch')
    paper = value('paper')
    scoped_ids = None
    if batch:
        if not c.execute('select 1 from question_import_batches where id=? and school_id=?', (batch, school_id)).fetchone():
            raise ResourceNotFound('导入批次不存在')
        scoped_ids = question_bank.batch_question_ids(c, batch, school_id)
    if paper:
        if not c.execute('select 1 from papers where id=? and school_id=?', (paper, school_id)).fetchone():
            raise ResourceNotFound('试卷不存在')
        scoped_ids = [r[0] for r in c.execute('select question_id from paper_questions where paper_id=? order by position', (paper,))]
    if scoped_ids is not None and not scoped_ids:
        return {
            'items_html': '',
            'page': page,
            'page_size': page_size,
            'total_groups': 0,
            'total_units': 0,
            'total_pages': 1,
            'shown_groups': 0,
            'start_index': 0,
            'end_index': 0,
            'has_prev': False,
            'has_next': False,
        }

    from .question_seal import StudentSeal
    where = ['q.school_id=?']
    args = [school_id]
    kind_filter = value('type')
    if kind_filter:
        where.append("(case when q.bank_type='solution' then 'structured' when q.bank_type!='unknown' then q.bank_type else q.question_type end)=?")
        args.append(kind_filter)
    tag_sets = tag_filters(repo, user, params)
    for kind, ids_set in tag_sets.items():
        ordered_ids = sorted(ids_set)
        where.append(
            'exists (select 1 from question_tags qt where qt.question_id=q.id and qt.enabled=1 and qt.tag_type=? and qt.tag_id in (%s))'
            % ','.join('?' for _ in ordered_ids)
        )
        args.extend([kind, *ordered_ids])
    if scoped_ids is not None and len(scoped_ids) <= 400:
        where.append('q.id in (%s)' % ','.join('?' for _ in scoped_ids))
        args.extend(scoped_ids)

    sql = '''select q.id,q.stem,q.question_type,q.bank_type,q.original_question_number,
        b.group_id,b.child_key
        from questions q left join question_content_bindings b on b.question_id=q.id
        where ''' + ' and '.join(where) + '''
        order by q.created_at desc,cast(q.original_question_number as integer),q.original_question_number,b.rowid,q.id'''
    rows = [dict(r) for r in c.execute(sql, args)]
    if scoped_ids is not None:
        by_id = {r['id']: r for r in rows}
        rows = [by_id[qid] for qid in scoped_ids if qid in by_id]

    needle = value('search').strip().lower()
    if needle:
        rows = [
            r for r in rows
            if needle in (r['stem'] or '').lower() or needle in (r['original_question_number'] or '').lower()
        ]

    seal = StudentSeal(c, school_id)
    rows = [row for row in rows if not seal.blocks(row['id'], listing=row)]
    level = value('level')
    stats = None
    if level:
        stats = statistics(c, [r['id'] for r in rows])
        rows = [r for r in rows if stats[r['id']]['label'] == level]

    groups = {}
    for r in rows:
        key = r['group_id'] or r['id']
        g = groups.setdefault(key, {'key': key, 'group_id': r['group_id'], 'rows': []})
        g['rows'].append(r)
    group_list = list(groups.values())
    total_groups = len(group_list)
    total_units = len(rows)
    total_pages = max(1, (total_groups + page_size - 1) // page_size)
    offset = (page - 1) * page_size
    visible_groups = group_list[offset:offset + page_size]

    visible_qids = [r['id'] for g in visible_groups for r in g['rows']]
    if stats is None:
        stats = statistics(c, visible_qids)
    docs_by_group = question_bank.contents_by_group(
        c, [g['group_id'] for g in visible_groups if g['group_id']], school_id
    )
    report_units = defaultdict(list)
    if docs_by_group:
        for start in range(0, len(docs_by_group), 400):
            batch = list(docs_by_group)[start:start + 400]
            visible_units = c.execute("""select q.id,q.version,b.group_id,b.child_key
                from question_content_bindings b join questions q on q.id=b.question_id
                where q.school_id=? and b.group_id in (%s)""" % ','.join('?' for _ in batch),
                [school_id, *batch])
            for row in visible_units:
                report_units[row['group_id']].append(row)
    tags_by_qid = question_bank.tags_by_question(c, visible_qids)
    missing_qids = [
        g['rows'][0]['id'] for g in visible_groups
        if not (g['group_id'] and g['group_id'] in docs_by_group)
    ]
    legacy_by_id = {}
    for start in range(0, len(missing_qids), 400):
        chunk = missing_qids[start:start + 400]
        for r in c.execute(
            'select id,stem,question_type,options_json,answer_json,analysis,original_question_number,version from questions where id in (%s)'
            % ','.join('?' for _ in chunk), chunk
        ):
            legacy_by_id[r['id']] = dict(r)

    from .learning_views import form, hidden
    items = []
    for g in visible_groups:
        first = g['rows'][0]
        qid = first['id']
        binding = docs_by_group.get(g['group_id']) if g['group_id'] else None
        url = lambda aid, _qid=qid: base_path + '/api/student-question-assets/' + quote(aid) + '?question_id=' + quote(_qid)
        if binding:
            labels = {part['key']: part.get('label', part['key']) for part in binding['document'].get('children', [])}
            reports = {
                (r['child_key'] or ''): question_reports.button(
                    c, user, 'bank', r['id'], r['version'], revision=binding['current_revision_id'],
                    child=r['child_key'], label=labels.get(r['child_key'], ''),
                ) for r in report_units[g['group_id']]
            }
            content = render_question(binding['document'], asset_url=url, compact_layout=True, report_buttons=reports)
        else:
            lq = legacy_by_id[qid]
            raw_opts = loads(lq['options_json'], {})
            if isinstance(raw_opts, list):
                raw_opts = {chr(65 + i): v for i, v in enumerate(raw_opts)}
            raw_ans = loads(lq['answer_json'], '')
            doc = dict(
                number=lq.get('original_question_number') or '',
                kind=lq['question_type'],
                stem_md=lq['stem'],
                options=[dict(key=k, markdown=v) for k, v in raw_opts.items()],
                children=[],
                answer_md=str(raw_ans.get('answer', '') if isinstance(raw_ans, dict) else raw_ans),
                analysis_md=lq['analysis'],
            )
            report = question_reports.button(c, user, 'bank', qid, lq['version'])
            content = render_question(doc, compact_layout=True, report_buttons={'': report})
            labels = {}
        parts = ['<article class="student-bank-question">', content]
        from . import exam_video
        link = c.execute('select series,number from bank_video_link where question_id=?', (qid,)).fetchone()
        if link:
            try:
                series = link['series']
                if series not in video_cache:
                    video_cache[series] = exam_video.library_groups(c, user, series, seal=seal)[1]
                if str(link['number']) in video_cache[series]:
                    parts.append(exam_video.badge(series, str(link['number'])))
            except PermissionDenied:
                pass
        active_tags = {k: value(k) for k in KINDS if value(k)}
        for r in g['rows']:
            mid = r['id']
            label = '小问 ' + labels.get(r['child_key'], r['child_key']) if binding and r['child_key'] else '本题'
            from .integration_identity import practice_enabled
            from .self_practice import eligible_question
            eligible=eligible_question(repo,school_id,mid,stat=stats[mid],seal=seal)
            direct=eligible and practice_enabled(c,user)
            parts.append(
                badge(stats[mid], label)
                + tag_links(tags_by_qid.get(mid, []), active=active_tags)
                + ('<a class="drill-start" href="app?start_question='+quote(mid)+'">试做'+esc(label)+'</a>' if direct
                   else form('bank-start', hidden('question_id', mid) + '<button>试做%s</button>' % esc(label)))
                + (integration_buttons('bank',mid,label=label) if eligible else '')
            )
        parts.append('</article>')
        items.append(''.join(parts))

    shown_groups = len(visible_groups)
    start_index = offset + 1 if shown_groups else 0
    end_index = offset + shown_groups
    return {
        'items_html': ''.join(items),
        'page': page,
        'page_size': page_size,
        'total_groups': total_groups,
        'total_units': total_units,
        'total_pages': total_pages,
        'shown_groups': shown_groups,
        'start_index': start_index,
        'end_index': end_index,
        'has_prev': page > 1,
        'has_next': page < total_pages,
    }


def bank(repo,user,params,base_path):
    data = bank_page_data(repo, user, params, base_path)
    sidebar = filters(repo, user, 'bank', params, bank=True)
    page = data['page']
    total_pages = data['total_pages']
    if data['shown_groups']:
        summary = '匹配 %s 道题（%s 个作答单元）· 当前第 %s / %s 页（第 %s–%s 题）' % (
            data['total_groups'], data['total_units'], page, total_pages, data['start_index'], data['end_index']
        )
    else:
        summary = '匹配 %s 道题（%s 个作答单元）' % (data['total_groups'], data['total_units'])
    value = lambda k: (params.get(k) or [''])[0]
    active_banner = ''
    if any(value(k) for k in KINDS):
        catalog = question_bank.taxonomy(repo, user)
        labels = []
        for kind, title in KINDS.items():
            selected = value(kind)
            if not selected:
                continue
            item = next((t for t in catalog[kind] if t['id'] == selected), None)
            labels.append('%s：%s' % (title, item.get('path_text') or item['name'] if item else selected))
        if labels:
            active_banner = (
                '<div class="student-active-filter"><span>当前筛选：<strong>%s</strong></span>'
                '<a href="app?module=bank">查看全部题目</a></div>' % esc(' · '.join(labels))
            )
    out = [
        '<div class="student-bank-toolbar"><a href="videos">▶ 视频讲解</a><p data-bank-summary role="status" aria-live="polite">%s</p>%s</div>' % (esc(summary), active_banner),
        '<div class="student-bank-list" data-student-bank-list data-page="%s" data-page-size="%s" data-total-groups="%s" data-total-units="%s" data-total-pages="%s" data-loaded-end="%s">' % (
            page, data['page_size'], data['total_groups'], data['total_units'], total_pages, page
        ),
        data['items_html'] if data['items_html'] else '<p class="student-bank-empty">没有匹配的题目，请调整筛选条件。</p>',
        '</div>',
        '<div class="student-bank-batch-actions"><button type="button" class="secondary student-bank-load-more" data-bank-load-more%s>加载下一批（第 %s / %s 页）</button><p class="student-bank-load-status" data-bank-load-status role="status" aria-live="polite"></p></div>' % (
            '' if data['has_next'] else ' hidden', min(page + 1, total_pages), total_pages
        ),
    ]
    base_query = {k: v[0] for k, v in params.items()}
    base_query['module'] = 'bank'
    base_query['page_size'] = str(data['page_size'])
    def page_href(p):
        q = dict(base_query)
        q['page'] = str(p)
        return 'app?' + urlencode(q)
    nav_parts = ['<nav class="student-pagination" aria-label="题库翻页" data-student-bank-pagination>']
    if data['has_prev']:
        nav_parts.append('<a href="%s" data-bank-page="%s">上一页</a>' % (esc(page_href(page - 1)), page - 1))
    if data['total_groups'] > 0:
        for num in _bank_page_numbers(page, total_pages):
            if num is None:
                nav_parts.append('<span class="student-pagination-ellipsis" aria-hidden="true">…</span>')
            elif num == page:
                nav_parts.append('<a href="%s" data-bank-page="%s" aria-current="page">%s</a>' % (esc(page_href(num)), num, num))
            else:
                nav_parts.append('<a href="%s" data-bank-page="%s">%s</a>' % (esc(page_href(num)), num, num))
    if data['has_next']:
        nav_parts.append('<a href="%s" data-bank-page="%s">下一页</a>' % (esc(page_href(page + 1)), page + 1))
    nav_parts.append('<span class="student-pagination-info" data-bank-page-info>第 %s / %s 页</span></nav>' % (page, total_pages))
    out.append(''.join(nav_parts))
    return library_layout(sidebar, ''.join(out))


def due_groups(c, uid, all_wrongs, *, apply_preferences=True):
    types, levels = preferences(c, uid) if apply_preferences else ([], [])
    return [
        g for g in all_wrongs
        if not g.get('is_deleted') and any(
            w['progress']['available']
            and (not types or w.get('filter_kind', w['kind']) in types)
            and (not levels or w.get('level') in levels)
            for w in g['members']
        )
    ]


def _wrong_page_window(page, total_pages):
    return _bank_page_numbers(page, total_pages)


def _wrong_query_url(params, page, page_size, view=None):
    query = {'module': 'wrong', 'filters': '1'}
    for field in WRONG_FILTER_FIELDS:
        val = (params.get(field) or [''])[0]
        if val:
            query[field] = val
    v = view if view is not None else ((params.get('view') or [''])[0] or 'unmastered')
    if v and v != 'unmastered':
        query['view'] = v
    if page > 1:
        query['page'] = str(page)
    if page_size != WRONG_PAGE_SIZE:
        query['page_size'] = str(page_size)
    return 'app?' + urlencode(query)


def _wrong_active_filter_summary(repo, user, params):
    from .wrong_causes import CAUSES
    value = lambda k: (params.get(k) or [''])[0]
    labels = []
    if value('search'):
        labels.append('搜索：%s' % value('search'))
    if any(value(k) for k in KINDS):
        catalog = question_bank.taxonomy(repo, user)
        for kind, title in KINDS.items():
            selected = value(kind)
            if not selected:
                continue
            item = next((t for t in catalog[kind] if t['id'] == selected), None)
            labels.append('%s：%s' % (title, item['name'] if item else selected))
    if value('cause'):
        c_val = value('cause')
        labels.append('错因：%s' % ('尚未标记' if c_val == 'unmarked' else CAUSES.get(c_val, c_val)))
    if value('weak_knowledge'):
        wk_val = value('weak_knowledge')
        if wk_val == 'marked':
            labels.append('薄弱知识点：已主动标记薄弱')
        elif wk_val == 'unmarked':
            labels.append('薄弱知识点：尚未标记薄弱')
        else:
            from .weak_knowledge import _school_nodes
            node = _school_nodes(repo.conn, user['school_id']).get(wk_val)
            labels.append('薄弱知识点：%s' % (node['name'] if node else wk_val))
    if value('type'):
        t_val = value('type')
        labels.append('题型：%s' % TYPES.get(t_val, t_val))
    if value('level'):
        labels.append('难度：%s' % value('level'))
    return labels


def _visible_difficulty_stats(c, visible_groups):
    needed = set()
    existing = {}
    pairs = set()
    for g in visible_groups:
        for w in g['members']:
            needed.add(w['question_id'])
            if '_difficulty_stats' in w:
                existing[w['question_id']] = w['_difficulty_stats']
        anchor = g['anchor']
        if not anchor['personal'] and g.get('revision_id') and g['document'].get('children'):
            pairs.add((anchor['assessment_id'], g['revision_id']))
    for aid, rev_id in pairs:
        for row in c.execute(
            """select s.question_id
               from question_version_snapshots s
               left join snapshot_content_bindings b on b.snapshot_id=s.id
               left join historical_content_corrections correction on correction.snapshot_id=s.id and correction.state='active'
               where s.assessment_id=? and coalesce(correction.revision_id,b.revision_id)=?""",
            (aid, rev_id),
        ):
            needed.add(row['question_id'])
    missing = [qid for qid in needed if qid not in existing]
    if missing:
        existing.update(statistics(c, missing))
    return existing


def _today_badge_info(c, user, all_wrongs, due_all):
    from . import daily
    pol = daily.policy(c, user)
    comp = daily.today_completions(c, user['id'], all_wrongs)
    c_lim, m_lim = pol['daily_choice_limit'], pol['daily_major_limit']
    done_c, done_m = comp['done_choice'], comp['done_major']
    avail_c = len(
        {g['id'] for g in due_all if daily.group_category(g) == 'choice'}
        | {g['id'] for g in all_wrongs if not g.get('is_deleted') and g['id'] in comp['done_ids'] and daily.group_category(g) == 'choice'}
    )
    avail_m = len(
        {g['id'] for g in due_all if daily.group_category(g) == 'major'}
        | {g['id'] for g in all_wrongs if not g.get('is_deleted') and g['id'] in comp['done_ids'] and daily.group_category(g) == 'major'}
    )
    status = daily.daily_status(done_c, done_m, avail_c, avail_m, pol)
    if status == 'met':
        inner = '今日复习已达标 ✓'
    elif status == 'no_due':
        inner = '今日无到期错题'
    else:
        inner = '今日复习 <strong>%s/%s</strong> 选 · <strong>%s/%s</strong> 大题' % (done_c, c_lim, done_m, m_lim)
    return status, '<a class="student-review-count is-%s" href="app?module=today">%s</a>' % (esc(status), inner)


def _wrong_card_status_badge(g):
    target = max((m['progress'].get('target', 5) for m in g['members']), default=5)
    min_count = min((m['progress'].get('count', 0) for m in g['members']), default=0)
    if g.get('is_deleted'):
        return 'is-deleted', '已删除'
    if g.get('auto_mastered'):
        return 'is-mastered', '已掌握 · 累计做对 %s/%s 次' % (min_count, target)
    if g.get('manually_mastered'):
        return 'is-mastered', '已掌握 · 手动标记'
    if any(m['progress'].get('retry_priority') for m in g['members']):
        return 'is-retry', '待掌握 · 昨日错题重练（%s/%s 次）' % (min_count, target)
    if any(m['progress'].get('pending') for m in g['members']):
        return 'is-pending', '待掌握 · 待教师确认'
    return 'is-unmastered', '待掌握 · 已做对 %s/%s 次' % (min_count, target)


def wrong_book_page_data(repo, user, params, base_path='', *, all_wrongs=None, due_count=None, catalog_items=None):
    require_student(user)
    c = repo.conn
    uid = user['id']
    value = lambda k: (params.get(k) or [''])[0]
    try:
        page = max(1, int(value('page') or '1'))
    except ValueError:
        raise InvalidRequest('页码无效')
    try:
        page_size = int(value('page_size') or WRONG_PAGE_SIZE)
    except ValueError:
        raise InvalidRequest('每页数量无效')
    if page_size not in WRONG_PAGE_SIZES:
        raise InvalidRequest('每页数量无效')
    view = value('view') or 'unmastered'
    if view not in WRONG_VIEWS:
        raise InvalidRequest('错题视图无效')

    if value('reset') == '1':
        was_in_tx = c.in_transaction
        save_wrong_filters(c, uid, {})
        if not was_in_tx:
            c.commit()
        params = {'module': ['wrong'], 'filters': ['1'], 'view': [view]}
    elif value('save') == '1' or value('filters') == '1':
        was_in_tx = c.in_transaction
        save_wrong_filters(c, uid, params)
        if not was_in_tx:
            c.commit()

    if all_wrongs is None:
        _, levels = preferences(c, uid)
        all_wrongs = group_wrongs(
            repo, user, include_difficulty=bool(levels or value('level')),
            include_mastered=True, include_deleted=True, include_sealed=True,
        )
    usable = [g for g in all_wrongs if not g.get('sealed')]
    due_all = due_groups(c, uid, usable, apply_preferences=False)
    if due_count is None:
        due_count = len(due_all)

    tag_sets = tag_filters(repo, user, params)
    cause_filter = value('cause')
    weak_filter = value('weak_knowledge')
    from .wrong_causes import matches as cause_matches, panel as cause_panel, states_for_groups
    from .weak_knowledge import catalog as weak_catalog, matches as weak_matches, panel as weak_panel
    from .learning_views import form, hidden

    if catalog_items is None:
        catalog_items = weak_catalog(repo, user)

    active_groups = [g for g in all_wrongs if not g.get('is_deleted')]
    deleted_groups = [g for g in all_wrongs if g.get('is_deleted')]
    deleted_total = len(deleted_groups)

    cause_states = states_for_groups(c, user, usable) if cause_filter else None
    def _matches_group(g):
        if g.get('sealed'):
            return not any(value(field) for field in WRONG_FILTER_FIELDS)
        if not any(match(w, params, tag_sets) for w in g['members']):
            return False
        if cause_filter and not cause_matches(c, user, g, cause_filter, states=cause_states):
            return False
        if weak_filter and not weak_matches(c, user, g, weak_filter):
            return False
        return True

    filtered_active = [g for g in active_groups if _matches_group(g)]
    filtered_deleted = [g for g in deleted_groups if _matches_group(g)] if view == 'deleted' else []

    filtered_total = len(filtered_active)
    filtered_mastered = sum(1 for g in filtered_active if g.get('is_mastered'))
    filtered_auto_mastered = sum(1 for g in filtered_active if g.get('auto_mastered'))
    filtered_manual_mastered = filtered_mastered - filtered_auto_mastered
    filtered_unmastered = filtered_total - filtered_mastered

    if view == 'mastered':
        matched = [g for g in filtered_active if g.get('is_mastered')]
    elif view == 'all':
        matched = filtered_active
    elif view == 'deleted':
        matched = filtered_deleted
    else:
        matched = [g for g in filtered_active if not g.get('is_mastered')]

    total = len(matched)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, total_pages)
    offset = (page - 1) * page_size
    visible = matched[offset:offset + page_size]
    start = offset + 1 if total else 0
    end = min(offset + page_size, total)

    parts = []
    if value('mastered'):
        parts.append('<p class="student-wrong-status" role="status">已移出错题本，不再提示复习（可在「已掌握」中查看或恢复）。</p>')
    if value('unmastered'):
        parts.append('<p class="student-wrong-status" role="status">已恢复为待掌握错题，将重新纳入复习计划。</p>')
    if value('deleted'):
        parts.append('<p class="student-wrong-status" role="status">已删除本题，不再出现在错题本与复习计划中。</p>')
    if value('restored'):
        parts.append('<p class="student-wrong-status" role="status">已恢复到错题本。</p>')

    view_tabs = [
        ('unmastered', '待掌握 (%s)' % filtered_unmastered),
        ('mastered', '已掌握 (%s)' % filtered_mastered),
        ('all', '全部 (%s)' % filtered_total),
    ]
    if view == 'deleted':
        view_tabs.append(('deleted', '已删除 (%s)' % len(filtered_deleted)))
    tabs_html = ''.join(
        '<a href="%s" data-wrong-view="%s" role="tab" aria-selected="%s">%s</a>'
        % (esc(_wrong_query_url(params, 1, page_size, view=v_key)), esc(v_key), 'true' if view == v_key else 'false', esc(v_label))
        for v_key, v_label in view_tabs
    )
    view_name = {'unmastered': '待掌握', 'mastered': '已掌握', 'all': '全部未删除', 'deleted': '已删除'}[view]
    summary_text = '%s %s 题' % (view_name, total)
    compact = total_pages == 1 and (not filtered_mastered or view == 'deleted')
    if total_pages > 1:
        summary_text += ' · 第 %s/%s 页（%s–%s）' % (page, total_pages, start, end)
    if filtered_mastered and view != 'deleted':
        summary_text += ' · 已掌握中自动巩固 %s · 手动标记 %s' % (filtered_auto_mastered, filtered_manual_mastered)
    size_options = ''.join(
        '<option value="%s"%s>%s 题/页</option>' % (sz, ' selected' if sz == page_size else '', sz)
        for sz in WRONG_PAGE_SIZES
    )
    active_labels = _wrong_active_filter_summary(repo, user, params)
    active_html = ''
    if active_labels:
        active_html = '<div class="student-wrong-active-filters">' + ''.join(
            '<span class="pill">%s</span>' % esc(lbl) for lbl in active_labels
        ) + '<a href="app?module=wrong&amp;filters=1&amp;reset=1" data-wrong-reset>重置筛选</a></div>'
    parts.append(
        '<div class="student-wrong-toolbar">'
        '<div class="student-wrong-summary-row">'
        '<div class="student-wrong-view-tabs" role="tablist" aria-label="错题状态筛选">%s</div>'
        '<label class="student-page-size"><select data-wrong-page-size aria-label="每页显示题数">%s</select></label>'
        '</div><p class="student-wrong-summary%s" role="status" aria-live="polite">%s</p>%s</div>'
        % (tabs_html, size_options, ' compact' if compact else '', esc(summary_text), active_html)
    )

    if visible:
        available = [g for g in visible if not g.get('sealed')]
        diff_stats = _visible_difficulty_stats(c, available)
        if cause_states is None:
            cause_states = states_for_groups(c, user, available)
        extra = _wrong_query_url(params, page, page_size, view).split('module=wrong', 1)[1]
        from . import exam_video
        from .question_seal import StudentSeal
        video_seal = StudentSeal(repo.conn, user['school_id'])
        video_links = {}
        for aid in {g['anchor'].get('assessment_id') for g in available} - {None, ''}:
            video_links.update(exam_video.links(repo, user, aid, seal=video_seal))
        for idx, g in enumerate(visible, start):
            w = g['anchor']
            title = ('第 %s 题' % g['number']) if g['number'] else ('错题 %s' % idx)
            badge_cls, badge_text = _wrong_card_status_badge(g)
            if g.get('sealed'):
                parts.append('<article class="student-wrong" data-wrong-sealed><div class="student-wrong-head">'
                             '<h3>%s</h3><span class="wrong-status-badge %s">%s</span></div>'
                             '<p>题目暂不可查看或重做。</p></article>' % (esc(title), esc(badge_cls), esc(badge_text)))
                continue
            wrong_tags = tag_links([t for m in g['members'] for t in m.get('tag_list', [])])
            wrong_id = hidden('wrong_id', g['id'])
            if g.get('is_deleted'):
                actions_html = form('wrong-restore', wrong_id + '<button>恢复到错题本</button>')
            else:
                if g.get('manually_mastered'):
                    actions_html = form('wrong-unmaster', wrong_id + '<button class="secondary">恢复为待掌握</button>')
                else:
                    label = '再次重做' if g.get('is_mastered') else '查看、诊断与重做'
                    actions_html = '<a class="button-link" href="app?practice=%s&amp;back=wrong%s">%s</a>' % (quote(g['id']), esc(extra), label)
                if not g.get('is_mastered'):
                    actions_html += form('wrong-mastered', wrong_id + '<button class="secondary wrong-action-mastered" title="本题我已掌握，不需要再复习">标为已掌握</button>')
                actions_html += form('wrong-delete', wrong_id + '<button class="wrong-action-delete" title="本题对我没有帮助，我要删除">删除</button>')
            actions_html += original_link('wrong', w['id'], 'wrong', extra=extra)
            actions_html += video_links.get((w.get('snapshot') or {}).get('id'), '')
            if not g['is_deleted']:
                actions_html += ''.join(integration_buttons('wrong',m['question_id'],m['id'],m['part_label']) for m in g['members'])
            parts.append(
                '<article class="student-wrong"><div class="student-wrong-head"><h3>%s</h3><span class="wrong-status-badge %s">%s</span></div>%s%s'
                '<div class="student-wrong-actions">%s</div>%s'
                '<details class="wrong-notes"><summary>标记错因与薄弱知识点</summary>%s%s</details></article>'
                % (
                    esc(title),
                    esc(badge_cls),
                    esc(badge_text),
                    wrong_tags,
                    wrong_render(c, w, user, base_path, difficulty_stats=diff_stats),
                    actions_html,
                    group_first_record(c, g, user),
                    cause_panel(c, user, g, states=cause_states),
                    weak_panel(repo, user, g, catalog_items=catalog_items, variant='wrong'),
                )
            )
    else:
        empty_msg = {
            'unmastered': '当前筛选下没有待掌握错题，可切换「已掌握」或调整筛选条件。',
            'mastered': '当前筛选下还没有已掌握错题。',
            'all': '当前筛选下没有匹配的错题，请调整筛选条件。',
            'deleted': '已删除列表中没有匹配的错题。',
        }[view]
        parts.append('<p class="student-wrong-empty">%s</p>' % empty_msg)

    if total_pages > 1:
        nav = ['<nav class="student-pagination" aria-label="错题本翻页" data-wrong-pagination>']
        if page > 1:
            nav.append('<a href="%s" data-wrong-page="%s">上一页</a>' % (esc(_wrong_query_url(params, page - 1, page_size, view=view)), page - 1))
        for num in _wrong_page_window(page, total_pages):
            if num is None:
                nav.append('<span class="student-pagination-ellipsis" aria-hidden="true">…</span>')
            elif num == page:
                nav.append('<a href="%s" data-wrong-page="%s" aria-current="page">%s</a>' % (esc(_wrong_query_url(params, num, page_size, view=view)), num, num))
            else:
                nav.append('<a href="%s" data-wrong-page="%s">%s</a>' % (esc(_wrong_query_url(params, num, page_size, view=view)), num, num))
        if page < total_pages:
            nav.append('<a href="%s" data-wrong-page="%s">下一页</a>' % (esc(_wrong_query_url(params, page + 1, page_size, view=view)), page + 1))
        nav.append('<span class="student-pagination-info">第 %s / %s 页</span></nav>' % (page, total_pages))
        parts.append(''.join(nav))

    _, today_badge_html = _today_badge_info(c, user, usable, due_all)
    return {
        'html': ''.join(parts),
        'total': total,
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'start': start,
        'end': end,
        'due_count': due_count,
        'view': view,
        'filtered_total': filtered_total,
        'filtered_mastered': filtered_mastered,
        'filtered_unmastered': filtered_unmastered,
        'filtered_auto_mastered': filtered_auto_mastered,
        'filtered_manual_mastered': filtered_manual_mastered,
        'deleted_total': deleted_total,
        'today_badge_html': today_badge_html,
    }


def page(repo,user,params,base_path=''):
    require_student(user);c=repo.conn;uid=user['id']
    from .integration_identity import practice_enabled
    allow_drill=practice_enabled(c,user)
    if (params.get('student_id') or [uid])[0] != uid:
        raise PermissionDenied('只能查看自己的学习证据')
    value=lambda k:(params.get(k) or [''])[0]
    if 'original' in params:
        return _original_page(c, user, params, base_path)
    module=value('module') or 'today'
    effective_params = dict(params)
    if module == 'wrong' and not any(value(k) for k in (*WRONG_FILTER_FIELDS, 'filters', 'view', 'page_size', 'reset')):
        saved = load_wrong_filters(c, uid)
        for k, v in saved.items():
            effective_params[k] = [v]
    eff_value = lambda k: (effective_params.get(k) or [''])[0]
    types,levels=preferences(c,uid)
    # The queue only uses live difficulty when a student filters by level.
    wrong_book = group_wrongs(
        repo,
        user,
        include_difficulty=bool(levels or (module == 'wrong' and eff_value('level'))),
        include_mastered=True,
        include_deleted=True,
        include_sealed=module == 'wrong' and not any(value(k) for k in ('practice','review','trial')),
    )
    all_wrongs = [g for g in wrong_book if not g.get('sealed')]
    due_all=due_groups(c,uid,all_wrongs,apply_preferences=False)
    due=due_groups(c,uid,all_wrongs,apply_preferences=True)
    wid=value('practice')
    if value('review') and not wid and due:wid=due[0]['id']
    map_home = module in ('starmap', 'graph') and not wid and not value('trial')
    heading = {'wrong': '错题本', 'bank': '题库'}.get(module, '我的学习')
    out=['<section class="panel learning student-workspace%s"><header class="student-workspace-heading"><h1>%s</h1><details class="student-settings"><summary>关注设置</summary>' % (' student-map-workspace' if map_home else '', heading)]
    from .learning_views import form,hidden
    settings='<fieldset><legend>关注题型</legend>'+''.join('<label><input type="checkbox" name="types" value="%s"%s>%s</label>'%(k,' checked' if k in types else '',v) for k,v in TYPES.items())+'</fieldset>'
    settings+='<fieldset><legend>关注难度</legend>'+''.join('<label><input type="checkbox" name="levels" value="%s"%s>%s</label>'%(l,' checked' if l in levels else '',l) for l in LEVELS)+'</fieldset><p>未选择表示关注全部；仅用于“待复习”自选练习筛选，每日必做任务与错题本仍完整保留。</p><button>保存设置</button>'
    out.append(form('student-preferences',settings)+'</details>')
    _, review_link = _today_badge_info(c, user, all_wrongs, due_all)
    out.append((review_link if module != 'today' else '') + '</header>')
    modules=(('today','今日任务'),('wrong','错题本'),('starmap','知识星图'),('history','历史测试'),('bank','题库'))
    if allow_drill:modules=modules+(('drill','自主练习'),)
    nav_module = 'starmap' if module == 'graph' else module
    back_today = value('back') == 'today'
    if not back_today:
        if value('trial'):
            nav_module = 'bank'
        elif wid and not value('review'):
            nav_module = 'wrong'
    out.append('<nav class="student-module-nav" aria-label="学习模块">'+''.join('<a href="app?module=%s"%s>%s</a>'%(k,' aria-current="page"' if k==nav_module else '',v) for k,v in modules)+'</nav>')
    if allow_drill and not wid and not value('trial') and module in ('home','wrong','today'):
        next_dates=[w['progress']['due'] for g in all_wrongs if not g['is_deleted'] and not g['is_mastered']
                    for w in g['members'] if w['progress']['due'] and not w['progress']['is_mastered']]
        if not any(not g['is_deleted'] for g in all_wrongs):
            guidance='还没有错题。选一个知识点，先练一道。做错的选择题会自动收好，其他题由你自己决定。'
        elif not due_all and next_dates:
            guidance='下一次复习日期为 '+esc(min(next_dates))+'。'
        else:
            guidance='还想多练一道？' if module=='home' else ''
        if guidance:
            out.append('<aside class="drill drill-guide"><p>'+guidance+'</p><a href="/app?module=drill">按知识点和难度练习</a>'+DRILL_TRIAL_NOTICE+'</aside>')
    wk_catalog = None
    if wid or module == 'wrong':
        from .weak_knowledge import catalog as weak_catalog, catalog_script as weak_catalog_script
        wk_catalog = weak_catalog(repo, user)
    if value('trial'):
        t = owned_trial(c, user, value('trial'))
        back = 'today' if back_today else 'bank'
        out.append(_practice_navigation(params, 'trial', t['id'], back) + _similar_origin(c, user, t['id'], back))
        if t['source'] in ('self','studyagent','edusimu'):
            out.append('<section class="drill" data-drill="'+esc(t['id'])+'">'+DRILL_TRIAL_NOTICE+'<p role="status">正在打开练习…</p></section>')
        else:
            out.append(practice(repo,user,t,base_path,'app?module=today' if back_today else 'app?module=bank'))
            out.append(integration_buttons('trial',t['question_id'],t['id']))
    elif wid:
        w=next((g for g in all_wrongs if any(member['id']==wid for member in g['members'])),None)
        if not w or w.get('is_deleted') or w.get('manually_mastered'):raise PermissionDenied('错题不存在、已标记已掌握、已删除或尚未发布')
        # Carry the remaining queue through sequential requests; after saving only the next question appears.
        queue_source = due_all if back_today else due
        remaining=(params.get('queue') or [''])[0].split(',') if value('queue') or back_today else [item['id'] for item in queue_source]
        remaining=[rid for rid in remaining if rid and rid!=w['id'] and any(item['id']==rid for item in queue_source)]
        suffix='&back=today' if back_today else ''
        done_url='app?module=today&completed=1' if back_today else 'app?module=history&completed=1'
        next_url='app?practice='+quote(remaining[0])+'&queue='+quote(','.join(remaining[1:]))+suffix if remaining else done_url
        out.append(_practice_navigation(params, 'wrong', wid, 'today' if back_today else 'wrong'))
        out.append(group_practice(repo,user,w,base_path,next_url,catalog_items=wk_catalog))
        out.extend(integration_buttons('wrong',m['question_id'],m['id'],m['part_label']) for m in w['members'])
    elif module=='drill' and allow_drill:
        out.append('<section class="drill" data-drill=""><h2>按知识点和难度练习</h2>'+DRILL_TRIAL_NOTICE+'<p role="status">正在读取知识点…</p></section>')
    elif module=='today':
        from .daily import render as daily_render
        out.append(daily_render(repo,user,all_wrongs,due_all,params))
    elif module=='wrong':
        wrong_data = wrong_book_page_data(repo, user, effective_params, base_path, all_wrongs=wrong_book, due_count=len(due_all), catalog_items=wk_catalog)
        results_html = '<div class="student-wrong-results" data-wrong-results data-page="%s" data-page-size="%s" data-total-pages="%s" data-view="%s">%s</div>' % (
            wrong_data['page'], wrong_data['page_size'], wrong_data['total_pages'], esc(wrong_data['view']), wrong_data['html']
        )
        out.append(library_layout(filters(repo,user,'wrong',effective_params,deleted_total=wrong_data['deleted_total']), results_html))
    elif module=='history':
        out.append('<h2>历史测试</h2>'+('<p role="status">本轮复习已完成。</p>' if value('completed') else '')+history(repo,user))
    elif module in ('starmap', 'graph'):
        from .starmap import page as starmap_page
        out.append(starmap_page(repo, user, params))
    elif module=='bank':out.append(bank(repo,user,params,base_path))
    elif module!='home':raise InvalidRequest('学习模块不存在')
    if value('review') and not wid:out.append('<p>当前关注范围内暂无待复习题目，可进入题库试做。</p>')
    if wk_catalog is not None:
        out.append(weak_catalog_script(wk_catalog))
    out.append('<link rel="stylesheet" href="assets/diagnosis.css?v=20261210-feedback-v1"><script src="assets/diagnosis.js?v=20261215-question-reports-v2" defer></script>')
    out.append('</section><link rel="stylesheet" href="assets/student-learning.css?v=challenge-v2"><script src="assets/student-learning.js?v=challenge-v3" defer></script>')
    from .learning_views import footer
    return ''.join(out)+footer()
