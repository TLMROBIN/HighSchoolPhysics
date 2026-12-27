"""Versioned, optional thinking checks; never grades an original response."""
import hashlib
import errno
import socket
import sqlite3
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib import request
from .errors import InvalidRequest, PermissionDenied, StateConflict

STAGES = {'condition':'条件理解', 'model':'模型与规律', 'plan':'解题步骤', 'execution':'列式与检验'}
PROMPT_VERSION = 'wrong-diagnosis-v4'
_STAGE_ALIASES = {'knowledge':'model', 'formula':'execution', 'calculation':'execution', 'check':'execution'}

def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

def now():
    return datetime.now(timezone.utc).isoformat()

def migrate(c):
    version=c.execute("select version from app_schema_migrations where feature='first_wrong_diagnosis'").fetchone()
    if version and version[0]>17:raise RuntimeError('Diagnosis schema is newer than this application')
    c.executescript('''
    create table if not exists diagnostic_cards (
      id text primary key, school_id text not null references schools(id), question_id text not null references questions(id),
      fingerprint text not null, input_json text not null, card_json text not null, source text not null,
      created_at text not null, unique(school_id,question_id,fingerprint));
    create table if not exists diagnostic_jobs (
      id text primary key, school_id text not null references schools(id), question_id text not null references questions(id),
      fingerprint text not null, input_json text not null, status text not null,
      attempts integer not null default 0, lease_until text, lease_token text, error_code text not null default '',
      updated_at text not null, unique(school_id,question_id,fingerprint));
    create table if not exists diagnostic_sessions (
      id text primary key, school_id text not null references schools(id), student_id text not null references users(id),
      wrong_id text not null, question_id text not null references questions(id), fingerprint text not null,
      card_id text not null references diagnostic_cards(id), mode text not null, self_report text not null,
      steps_json text not null, cursor integer not null default 0, status text not null default 'active',
      assisted_at text, created_at text not null, updated_at text not null,
      unique(student_id,wrong_id,question_id,fingerprint));
    create table if not exists diagnostic_events (
      id text primary key, session_id text not null references diagnostic_sessions(id), request_key text not null,
      action text not null, step integer not null, payload_json text not null, result_json text not null, created_at text not null,
      unique(session_id,request_key));
    create index if not exists diagnostic_job_status on diagnostic_jobs(status,updated_at);
    create index if not exists diagnostic_student on diagnostic_sessions(student_id,question_id);
    insert or ignore into app_schema_migrations(feature,version) values('first_wrong_diagnosis',17);
    ''')

def compact_document(doc, child_key=''):
    # Exclude provenance and other small questions, but retain the common stem.
    keys=('stem_md','options','answer_md','analysis_md','answer_state','kind','label')
    result={k:doc.get(k) for k in keys if k in doc}
    if child_key:
        part=next((p for p in doc.get('children',[]) if p.get('key')==child_key), None)
        if not part: raise InvalidRequest('题目内容版本不完整')
        result['part']={k:part.get(k) for k in keys if k in part}
    return result

def question_input(repo, qid, snapshot=None, trial=None):
    q=repo.get_question(qid)
    if not q: raise InvalidRequest('题目不存在')
    from .question_bank import content
    from .question_content import snapshot_content
    if snapshot:
        binding=snapshot_content(repo.conn,snapshot['id'],q['school_id'])
    elif trial:
        binding={'document':json.loads(trial['document_json']), 'child_key':trial.get('child_key','')}
    else: binding=content(repo.conn,qid,q['school_id'])
    if binding:
        data={'content':compact_document(binding['document'],binding.get('child_key',''))}
    elif snapshot:
        data={k:snapshot.get(k) for k in ('stem','options_json','answer_json','analysis','grading_rule_json')}
    else:
        data={k:q.get(k) for k in ('stem','options','answer','analysis','question_type')}
    return data

def fingerprint(data):
    return hashlib.sha256(dumps(data).encode()).hexdigest()

def validate_card(card):
    if not isinstance(card,dict) or not isinstance(card.get('steps'),list) or not 3<=len(card['steps'])<=6:
        raise InvalidRequest('诊断卡必须包含 3—6 个检查点')
    clean={'title':str(card.get('title','思维检查'))[:100], 'steps':[]}
    for s in card['steps']:
        if not isinstance(s,dict) or s.get('stage') not in STAGES: raise InvalidRequest('诊断阶段无效')
        options=s.get('options')
        if not isinstance(options,list) or not 2<=len(options)<=4 or any(not isinstance(x,str) or not x.strip() or len(x)>300 for x in options):
            raise InvalidRequest('诊断选项无效')
        correct=s.get('correct')
        if isinstance(correct,bool) or not isinstance(correct,int) or not 0<=correct<len(options): raise InvalidRequest('诊断答案无效')
        for field,limit in (('prompt',500),('explanation',800)):
            if not isinstance(s.get(field),str) or not s[field].strip() or len(s[field])>limit: raise InvalidRequest('诊断文本无效')
        hints=s.get('hints')
        if not isinstance(hints,list) or not 2<=len(hints)<=3 or any(not isinstance(h,str) or not h.strip() or len(h)>500 for h in hints): raise InvalidRequest('提示必须有 2—3 级')
        clean['steps'].append({k:s[k] for k in ('stage','prompt','options','correct','explanation','hints')})
    if 'adaptive' in card:
        from .diagnosis_adaptive import validate
        clean['adaptive']=validate(card['adaptive'])
    return clean

def store_card(repo,qid,data,card,source):
    c=repo.conn;q=repo.get_question(qid);fp=fingerprint(data);card=validate_card(card)
    c.execute('insert or ignore into diagnostic_cards values(?,?,?,?,?,?,?,?)',
              ('dc-'+uuid.uuid4().hex,q['school_id'],qid,fp,dumps(data),dumps(card),source,now()))
    c.execute("update diagnostic_jobs set status='completed',error_code='',lease_token=null,lease_until=null,updated_at=? where school_id=? and question_id=? and fingerprint=?",(now(),q['school_id'],qid,fp))
    card_id=c.execute('select id from diagnostic_cards where school_id=? and question_id=? and fingerprint=?',(q['school_id'],qid,fp)).fetchone()[0]
    if source.startswith('model:'):
        from .learning_graph import prepare_candidate
        prepare_candidate(repo,card_id)
    return card_id

def store_generated_card(repo, qid, data, card, source, *, lease=None):
    """Prepare a generated publication before taking the writer lock for its card and job."""
    from . import learning_graph as graph, learning_graph_storage as storage
    c = repo.conn
    school = repo.get_question(qid)['school_id']
    content = validate_card(card)
    fp = fingerprint(data)
    new_id = 'dc-' + uuid.uuid4().hex
    for attempt in range(3):
        with storage._snapshot(c):
            old = c.execute('select * from diagnostic_cards where school_id=? and question_id=? and fingerprint=?',
                            (school, qid, fp)).fetchone()
            candidate = dict(old) if old else dict(id=new_id, school_id=school, question_id=qid,
                                                    fingerprint=fp, card_json=dumps(content))
            release, draft = graph.latest(c, school)
            catalog = graph.catalog(c, school)
            tags = repo.get_question_tags(qid)
            plan = (graph.prepare_publication(c, school, draft, source='model-candidate', expected=release)
                    if graph._add_candidate(repo, candidate, draft, nodes=catalog, tags=tags) else None)
        try:
            with storage.write_transaction(c):
                if lease and not c.execute("""select 1 from diagnostic_jobs
                    where id=? and school_id=? and question_id=? and fingerprint=?
                      and status='running' and lease_token=? and lease_until>?""",
                    (lease[0], school, qid, fp, lease[1], now())).fetchone():
                    return None
                current = c.execute('select * from diagnostic_cards where school_id=? and question_id=? and fingerprint=?',
                                    (school, qid, fp)).fetchone()
                if current != old or catalog != graph.catalog(c, school) or tags != repo.get_question_tags(qid):
                    raise graph.PublicationAdvanced('诊断卡或课程目标已变化')
                if not current:
                    c.execute('insert into diagnostic_cards values(?,?,?,?,?,?,?,?)',
                              (new_id,school,qid,fp,dumps(data),candidate['card_json'],source,now()))
                if plan:
                    graph.commit_publication(c, school, release, plan)
                c.execute("""update diagnostic_jobs set status='completed',error_code='',
                    lease_token=null,lease_until=null,updated_at=?
                    where school_id=? and question_id=? and fingerprint=?""",(now(),school,qid,fp))
        except graph.PublicationAdvanced:
            if attempt == 2:
                raise
            continue
        return candidate['id']


def enqueue(repo,qid,data):
    q=repo.get_question(qid);fp=fingerprint(data);c=repo.conn
    if c.execute('select 1 from diagnostic_cards where school_id=? and question_id=? and fingerprint=?',(q['school_id'],qid,fp)).fetchone(): return
    configured=provider(c,q['school_id'])
    c.execute("insert or ignore into diagnostic_jobs(id,school_id,question_id,fingerprint,input_json,status,updated_at,error_code) values(?,?,?,?,?,?,?,'student_requested')",
              ('dj-'+uuid.uuid4().hex,q['school_id'],qid,fp,dumps(data),'queued' if configured else 'waiting_config',now()))


def eligible_input(repo, school_id, qid, fp, wrong_id=None):
    """Reconstruct only from current, effective wrong-book evidence."""
    c = repo.conn
    from .self_practice import blocked
    if blocked(c,qid,school_id):
        return None
    for snapshot in c.execute("""select distinct s.* from wrong_questions w
            join assessment_sessions a on a.id=w.assessment_id and a.school_id=w.school_id
            join student_responses r on r.id=w.response_id and r.student_id=w.student_id
                and r.assessment_id=a.id and r.question_id=w.question_id and r.school_id=w.school_id
            join question_version_snapshots s on s.id=r.snapshot_id and s.assessment_id=a.id
                and s.question_id=w.question_id
            join users u on u.id=w.student_id and u.school_id=w.school_id and u.status='active'
            where w.school_id=? and w.question_id=? and w.is_active=1
              and a.grading_status='published' and r.outcome in ('wrong','blank')
              and coalesce(r.review_status,'')<>'pending'
              and (? is null or w.id=?)
              and not exists(select 1 from student_deleted_wrongs d where d.wrong_id=w.id and d.student_id=w.student_id)
            """, (school_id, qid, wrong_id, wrong_id)):
        data = question_input(repo, qid, snapshot=dict(snapshot))
        if fingerprint(data) == fp:
            return data
    for trial in c.execute("""select distinct t.document_json,t.child_key from student_personal_wrongs w
            join student_bank_trials t on t.id=w.trial_id and t.student_id=w.student_id
            join users u on u.id=w.student_id and u.school_id=t.school_id and u.status='active'
            where t.source in ('legacy','bank','similar') and t.school_id=? and t.question_id=? and t.outcome in ('wrong','blank')
              and t.submitted_at is not null and (? is null or w.id=?)
              and not exists(select 1 from student_deleted_wrongs d where d.wrong_id=w.id and d.student_id=w.student_id)
            """, (school_id, qid, wrong_id, wrong_id)):
        data = question_input(repo, qid, trial=dict(trial))
        if fingerprint(data) == fp:
            return data
    return None


def owned_target(repo,user,p):
    from .student_learning import require_student
    require_student(user)
    from .student_learning import group_for
    g=group_for(repo,user,str(p.get('wrong_id','')))
    qid=str(p.get('question_id') or g['anchor']['question_id'])
    w=next((w for w in g['members'] if w['question_id']==qid),None)
    if not w: raise PermissionDenied('不能诊断其他学生或其他题目')
    if w.get('personal') and w.get('source') in ('self','studyagent','edusimu'):
        raise PermissionDenied('自主练习请对照参考答案复习')
    if w.get('personal'):
        data=question_input(repo,qid,trial=w)
    else: data=question_input(repo,qid,snapshot=w['snapshot'])
    return g,w,data

def state(c,s):
    if s['protocol_version']==3:
        from .diagnosis_adaptive import state as adaptive_state
        return adaptive_state(c,s)
    if s['protocol_version']==2:
        from .diagnosis_reasoning import state as reasoning_state
        return reasoning_state(c,s)
    from .learning_graph import session_card
    card=session_card(c,s)
    indices=json.loads(s['steps_json']);cursor=s['cursor'];events=c.execute('select action,step,payload_json,result_json from diagnostic_events where session_id=? order by created_at,id',(s['id'],)).fetchall()
    context=next((json.loads(e['payload_json']).get('note','') for e in events if e['action']=='context'),'')
    confirmation=next((json.loads(e['result_json']).get('confirmation','') for e in reversed(events) if e['action']=='finish'),'')
    findings=[]
    for e in events:
        if e['action']=='answer':
            r=json.loads(e['result_json']);st=card['steps'][e['step']]
            maps=json.loads(s['graph_mapping_json'] or '[]')
            target=maps[e['step']]['node_id'] if e['step']<len(maps) else ''
            findings.append({'stage':STAGES[st['stage']], 'passed':r['passed'], 'assisted':r['assisted'], 'explanation':st['explanation'], 'graph_node_id':target})
    result={'session_id':s['id'],'mode':s['mode'],'status':s['status'],'self_report':s['self_report'], 'note':context,'confirmation':confirmation, 'cursor':cursor,'total':len(indices),'findings':findings,'assisted':bool(s['assisted_at']),
            'message':'这是本题思维检查的线索，不能代表整个知识点的掌握程度。'}
    if s['status']=='active' and cursor<len(indices):
        index=indices[cursor];step=card['steps'][index]
        attempts=[e for e in events if e['step']==index and e['action']=='answer']
        hints=[e for e in events if e['step']==index and e['action']=='hint']
        result['step']={'step_index':index,'stage':STAGES[step['stage']],'prompt':step['prompt'],'options':step['options'],
                        'hint_level':len(hints),'hint':step['hints'][len(hints)-1] if hints else '',
                        'can_hint':len(hints)<len(step['hints']),'answered':bool(attempts)}
        if attempts:
            result['feedback']={**json.loads(attempts[-1]['result_json']), 'explanation':step['explanation']}
    return result

def _coerce_int_correct(item):
    if isinstance(item, dict) and isinstance(item.get('correct'), str) and item['correct'].strip().lstrip('-').isdigit():
        item['correct'] = int(item['correct'].strip())


def _parse_diagnosis_json(content):
    from .llm import _response_json, LLMProviderError
    try:
        return _response_json(content)
    except LLMProviderError as exc:
        text = ''.join(part.get('text', '') for part in content if isinstance(part, dict)) if isinstance(content, list) else content
        if not isinstance(text, str):
            raise
        text = text.strip()
        fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, flags=re.IGNORECASE | re.DOTALL)
        if fenced:
            text = fenced.group(1)
        repaired = re.sub(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})', r'\\\\', text)
        try:
            value = json.loads(repaired)
        except json.JSONDecodeError:
            raise exc
        if not isinstance(value, dict):
            raise exc
        return value


def _normalize_generated_card(raw_card):
    if not isinstance(raw_card, dict):
        return raw_card
    steps = raw_card.get('steps')
    if isinstance(steps, list):
        if len(steps) > 6:
            steps = steps[:6]
            raw_card['steps'] = steps
        for s in steps:
            if isinstance(s, dict):
                _coerce_int_correct(s)
                if s.get('stage') in _STAGE_ALIASES:
                    s['stage'] = _STAGE_ALIASES[s['stage']]
    adaptive = raw_card.get('adaptive')
    if isinstance(adaptive, dict) and isinstance(adaptive.get('actions'), list):
        if not isinstance(adaptive.get('version'), str) or not adaptive['version'].strip():
            adaptive['version'] = 'adaptive-v1'
        actions = adaptive['actions']
        if len(actions) > 6:
            actions = actions[:6]
            adaptive['actions'] = actions
        for i, a in enumerate(actions):
            if not isinstance(a, dict):
                continue
            _coerce_int_correct(a)
            for k in ('foundation', 'practice', 'verify'):
                _coerce_int_correct(a.get(k))
            if a.get('kind') == 'execution':
                a['kind'] = 'calculation'
            parents = a.get('prerequisites')
            if isinstance(parents, list):
                cleaned = []
                for p in parents:
                    if type(p) is int and 0 <= p < i and p not in cleaned:
                        cleaned.append(p)
                a['prerequisites'] = cleaned
        for k in ('foundation', 'practice', 'verify'):
            _coerce_int_correct(adaptive.get(k))
            if not isinstance(adaptive.get(k), dict):
                fallback = next((a[k] for a in actions if isinstance(a, dict) and isinstance(a.get(k), dict)), None)
                if fallback is not None:
                    adaptive[k] = dict(fallback)
        if isinstance(adaptive.get('practice'), dict) and isinstance(adaptive.get('verify'), dict):
            if adaptive['practice'].get('prompt') == adaptive['verify'].get('prompt'):
                alt = next((a['verify'] for a in actions if isinstance(a, dict) and isinstance(a.get('verify'), dict) and a['verify'].get('prompt') != adaptive['practice'].get('prompt')), None)
                if alt is not None:
                    adaptive['verify'] = dict(alt)
    return raw_card


def api(repo,user,action,p,*,include_report_buttons=False):
    if not isinstance(p,dict): raise InvalidRequest('请求格式无效')
    if action=='diagnosis-start' and p.get('note'):raise InvalidRequest('诊断只需点选，不接收手写说明')
    c=repo.conn;g,w,data=owned_target(repo,user,p);fp=fingerprint(data)
    result = _api(repo, user, action, p, g, w, data, fp)
    if include_report_buttons and result.get('state'):
        _attach_report_buttons(c, user, w, result['state'])
    return result


def _attach_report_buttons(conn, user, wrong, state):
    from .question_reports import button

    snapshot = wrong.get('snapshot') or {}
    binding = wrong.get('_content') or {}
    version = wrong.get('question_version') if wrong['personal'] else snapshot['question_version']
    revision = wrong.get('revision_id') if wrong['personal'] else binding.get('revision_id')
    prompts = [(state.get('step'), '检查', 'step'), (state.get('exercise'), '针对性小练习', 'practice'),
               (state.get('verification'), '独立再检查', 'verify'), (state.get('last_feedback'), '检查', 'step')]
    prompts.extend((item, '检查', 'step') for item in state.get('reviews', ()))
    for item, label, kind in prompts:
        if not item or 'prompt' not in item:
            continue
        key = item.get('node') or kind
        if 'step_index' in item:
            key += ':' + str(item['step_index'])
        item['report_button'] = button(
            conn, user, 'diagnosis', wrong['question_id'], version, revision=revision,
            context=state['session_id'], snapshot=snapshot.get('id', ''),
            assessment=snapshot.get('assessment_id', ''),
            child=key, label=item.get('stage') or label,
            diagnostic_display={'prompt': item['prompt'], 'options': item['options'],
                                'trial_id': wrong.get('trial_id', '')},
        )


def _api(repo, user, action, p, g, w, data, fp):
    c = repo.conn
    card=c.execute('select * from diagnostic_cards where school_id=? and question_id=? and fingerprint=?',(user['school_id'],w['question_id'],fp)).fetchone()
    if not card:
        if eligible_input(repo,user['school_id'],w['question_id'],fp,w['id']) is None:
            return {'available':False,'job_status':'waiting_wrong','message':'当前作答尚无可生成诊断的有效错题记录。可以先查看原解析。'}
        enqueue(repo,w['question_id'],data)
        cfg=provider(c,user['school_id'])
        c.execute("""update diagnostic_jobs set status=?,error_code='student_requested',updated_at=?
            where school_id=? and question_id=? and fingerprint=? and status in ('waiting_wrong','waiting_config')""",
            ('queued' if cfg else 'waiting_config',now(),user['school_id'],w['question_id'],fp))
        c.commit()
        job=c.execute('select status from diagnostic_jobs where school_id=? and question_id=? and fingerprint=?',(user['school_id'],w['question_id'],fp)).fetchone()
        job_status=job['status'] if job else 'queued'
        if job_status=='waiting_config':
            return {'available':False,'job_status':'waiting_config','message':'学校尚未配置错题诊断模型，当前暂不可用；可以先正常重做或查看解析。'}
        if job_status=='failed':
            return {'available':False,'job_status':'failed','message':'本题的诊断卡暂时未能生成，已记录待后台排查；可以先正常重做或查看解析。'}
        return {'available':False,'job_status':job_status,'message':'本题诊断正在准备，页面会自动刷新。你也可以先重做或查看解析。'}
    s=c.execute('select * from diagnostic_sessions where student_id=? and wrong_id=? and question_id=? and fingerprint=?',(user['id'],g['id'],w['question_id'],fp)).fetchone()
    from .diagnosis_adaptive import content_for, api as adaptive_api
    from .learning_graph import _effective
    from .learning_graph_storage import diagnostic_view
    requested = p.get('protocol_version', 3)
    if s and s['protocol_version'] == 3:
        return adaptive_api(repo,user,action,p,g,w,data,card,s)
    upgrade = (s and requested == 3 and
               (action == 'diagnosis-start' or action == 'diagnosis-event' and p.get('event') == 'select-mode') and
               s['status'] == 'active' and s['cursor'] == 0 and not s['assisted_at'] and
               not c.execute('select 1 from diagnostic_events where session_id=?', (s['id'],)).fetchone())
    effective = None
    if upgrade or (not s and (requested == 3 or action == 'diagnosis-start')):
        snapshot = diagnostic_view(c, card['school_id'], card['id'])
        effective = _effective(card, *snapshot)
        adaptive = content_for(c, card, reviewed=effective[0]) if requested == 3 else None
        if adaptive:
            return adaptive_api(repo,user,action,p,g,w,data,card,s,content=adaptive,snapshot=snapshot)
    if (s and s['protocol_version']==2) or (not s and p.get('protocol_version',2) in (2,3)):
        from .diagnosis_reasoning import api as reasoning_api
        return reasoning_api(repo,user,action,p,g,w,data,card,s,effective=effective)
    if action=='diagnosis-state': return {'available':True,'state':state(c,s) if s else None}
    if action=='diagnosis-start':
        mode=p.get('mode');report=p.get('self_report','unsure')
        if mode not in ('quick','deep') or report not in (*STAGES,'unsure'): raise InvalidRequest('请选择诊断方式与卡点')
        if s: return {'available':True,'state':state(c,s)}
        note=p.get('note','')
        if not isinstance(note,str) or len(note)>300:raise InvalidRequest('思路记录请控制在 300 字内')
        effective_card,mappings,release_id=effective
        mappings=[m for m in mappings if m.get('status')!='draft']
        steps=effective_card['steps'];indices=list(range(len(steps)))
        if mode=='quick':
            start=next((i for i,x in enumerate(steps) if x['stage']==report),0)
            indices=indices[start:start+2] or [start]
        try:
            c.execute('insert or ignore into diagnostic_sessions(id,school_id,student_id,wrong_id,question_id,fingerprint,card_id,mode,self_report,steps_json,created_at,updated_at,effective_card_json,graph_mapping_json,graph_release_id) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                ('ds-'+uuid.uuid4().hex,user['school_id'],user['id'],g['id'],w['question_id'],fp,card['id'],mode,report,dumps(indices),now(),now(),dumps(effective_card),dumps(mappings),release_id))
            c.commit()
        except Exception:
            c.rollback();raise
        s=c.execute('select * from diagnostic_sessions where student_id=? and wrong_id=? and question_id=? and fingerprint=?',(user['id'],g['id'],w['question_id'],fp)).fetchone()
        if note:
            c.execute('insert or ignore into diagnostic_events values(?,?,?,?,?,?,?,?)',('de-'+uuid.uuid4().hex,s['id'],'context','context',-1,dumps({'note':note}),dumps({}),now()));c.commit()
        return {'available':True,'state':state(c,s)}
    if not s or s['id']!=p.get('session_id'): raise PermissionDenied('诊断记录不属于当前学生与题目')
    key=str(p.get('request_key',''))
    if not key or len(key)>100: raise InvalidRequest('缺少提交标识')
    event=str(p.get('event',''));allowed=('answer','hint','next','finish','deepen')
    if action!='diagnosis-event' or event not in allowed: raise InvalidRequest('诊断操作无效')
    value={'event':event,'cursor':p.get('cursor'),'answer':p.get('answer'),'confirmation':p.get('confirmation')}
    c.execute('begin immediate')
    try:
        s=c.execute('select * from diagnostic_sessions where id=?',(s['id'],)).fetchone()
        old=c.execute('select * from diagnostic_events where session_id=? and request_key=?',(s['id'],key)).fetchone()
        if old:
            if old['payload_json']!=dumps(value): raise StateConflict('重复请求内容不一致')
            c.rollback();return {'available':True,'state':state(c,s)}
        if s['cursor']!=p.get('cursor'): raise StateConflict('检查步骤已更新，请刷新诊断')
        from .learning_graph import session_card
        steps=session_card(c,s)['steps'];indices=json.loads(s['steps_json']);index=indices[min(s['cursor'],len(indices)-1)]
        result={}
        answered=c.execute("select 1 from diagnostic_events where session_id=? and step=? and action='answer'",(s['id'],index)).fetchone()
        if event=='deepen':
            if s['mode']!='quick': raise InvalidRequest('已是深入诊断')
            # Keep completed quick checks and append only the untested checks.
            used=[e[0] for e in c.execute("select step from diagnostic_events where session_id=? and action='answer'",(s['id'],))]
            remaining=[i for i in range(len(steps)) if i not in used]
            indices=used+remaining
            c.execute("update diagnostic_sessions set mode='deep',steps_json=?,cursor=?,status=? where id=?",(dumps(indices),len(used),'active' if remaining else 'completed',s['id']))
        elif event=='finish':
            confirmation=p.get('confirmation','')
            if confirmation not in ('agree','different','unsure',''):raise InvalidRequest('确认选项无效')
            result={'confirmation':confirmation}
            c.execute("update diagnostic_sessions set status=? where id=?",('completed' if s['cursor']>=len(indices)-1 and answered else 'ended',s['id']))
        else:
            if s['status']!='active': raise StateConflict('诊断已结束')
            if event=='hint':
                if answered: raise InvalidRequest('已完成当前检查')
                count=c.execute("select count(*) from diagnostic_events where session_id=? and step=? and action='hint'",(s['id'],index)).fetchone()[0]
                if count>=len(steps[index]['hints']): raise InvalidRequest('提示已全部展开')
                result={'level':count+1}
                c.execute('update diagnostic_sessions set assisted_at=? where id=?',(now(),s['id']))
            elif event=='answer':
                answer=p.get('answer')
                if answered:raise StateConflict('当前检查已提交')
                if isinstance(answer,bool) or not isinstance(answer,int) or not 0<=answer<len(steps[index]['options']): raise InvalidRequest('请选择一个检查选项')
                hinted=c.execute("select 1 from diagnostic_events where session_id=? and step=? and action='hint'",(s['id'],index)).fetchone()
                result={'passed':answer==steps[index]['correct'],'assisted':bool(hinted)}
                # Check feedback itself supplies assistance to the subsequent redo.
                c.execute('update diagnostic_sessions set assisted_at=? where id=?',(now(),s['id']))
            elif event=='next':
                if not answered:raise InvalidRequest('请先完成当前检查，或结束诊断')
                cursor=s['cursor']+1
                c.execute('update diagnostic_sessions set cursor=?,status=? where id=?',(cursor,'completed' if cursor>=len(indices) else 'active',s['id']))
        c.execute('insert into diagnostic_events values(?,?,?,?,?,?,?,?)',('de-'+uuid.uuid4().hex,s['id'],key,event,index,dumps(value),dumps(result),now()))
        c.execute('update diagnostic_sessions set updated_at=? where id=?',(now(),s['id']));c.commit()
    except Exception:
        c.rollback();raise
    return {'available':True,'state':state(c,c.execute('select * from diagnostic_sessions where id=?',(s['id'],)).fetchone())}


def assisted_today(c,student,qid):
    from .learning import day,TZ
    rows=c.execute('select assisted_at from diagnostic_sessions where student_id=? and question_id=? and assisted_at is not null',(student,qid))
    return any(day(r[0])==datetime.now(TZ).date() for r in rows)

def panel(wrong_id,members,extra_html=''):
    members=[w for w in members if w.get("source") not in ("self","studyagent","edusimu")]
    if not members:
        return extra_html
    options=''.join('<option value="%s">%s</option>'%(escape(w['question_id'],quote=True),escape(w.get('part_label') or '本题')) for w in members)
    return '<details class="diagnosis-panel" data-diagnosis-wrong="%s"><summary>选择进行错题诊断（可选）</summary><p>粗略诊断：少量检查，先找线索。精细诊断：在受阻处追问前置理解与应用。全程点选，随时可以收起。</p><label>诊断范围<select data-diagnosis-target>%s</select></label><div data-diagnosis-body aria-live="polite"></div>%s</details>'%(escape(wrong_id,quote=True),options,extra_html)

def provider(c,school):
    from .providers import model_provider
    return model_provider(c, school, 'diagnosis')

def save_config(repo,user,p):
    repo._require_admin_actor(user['id'])
    from .llm import _chat_completions_endpoint
    endpoint=str(p.get('baseurl','')).strip();model=str(p.get('model','')).strip();secret=str(p.get('apikey','')).strip()
    _chat_completions_endpoint(endpoint)
    from urllib.parse import urlsplit
    parts=urlsplit(endpoint)
    if parts.username or parts.password or parts.query or parts.fragment or len(endpoint)>500 or not model or len(model)>200: raise InvalidRequest('请填写有效的 Base URL 和模型名称')
    old=provider(repo.conn,user['school_id'])
    dedicated = old if old and old['provider_kind'] == 'diagnosis' else None
    if not secret and not (dedicated and dedicated['secret_ciphertext']):
        raise InvalidRequest('首次配置需要填写 API Key')
    repo.save_provider_config(user['id'], 'diagnosis', dedicated['provider_name'] if dedicated else '错题诊断',
                              model, secret, endpoint, True, edit_id=dedicated['id'] if dedicated else '')
    return {'message':'诊断模型已保存。有效错题可按需生成诊断卡。'}


def admin_panel(repo,user):
    counts = dict(repo.conn.execute(
        'select status,count(*) from diagnostic_jobs where school_id=? group by status', (user['school_id'],),
    ).fetchall())
    total = repo.conn.execute(
        'select count(distinct question_id) from diagnostic_cards where school_id=?', (user['school_id'],),
    ).fetchone()[0]
    return (
        f'<p>已有诊断卡覆盖 {total} 个小问。待配置 {counts.get("waiting_config", 0)}，'
        f'排队或运行 {counts.get("queued", 0) + counts.get("running", 0)}，'
        f'历史失败 {counts.get("failed", 0)}。</p>'
    )


def generation_request(cfg, data):
    prompt=(
        '你是高中物理教师，为错题初次自我诊断生成 JSON 诊断卡。只输出一个严格合法的 JSON 对象，必须同时包含 "title"、"steps" 和 "adaptive" 三个顶层字段，结构如下：'
        '{"title":"主题","steps":[{"stage":"condition|model|plan|execution之一","prompt":"可用选择完成的思维动作检查","options":["选项"],"correct":0,"explanation":"科学依据","hints":["弱提示","强提示"]}],'
        '"adaptive":{"version":"adaptive-v1","title":"主题","actions":[{"kind":"knowledge|condition|model|plan|formula|calculation|check之一","name":"真实动作名称","prompt":"检查","options":["选项"],"correct":0,"explanation":"科学依据","cue":"只提醒相关条件或方法，不给公式答案","prerequisites":[],"foundation":{"prompt":"直接检查该动作必要基础概念的含义","options":["选项"],"correct":0,"explanation":"依据"},"practice":{"prompt":"针对该动作主要困难的应用小题","options":["选项"],"correct":0,"explanation":"依据"},"verify":{"prompt":"与practice不同参数或情境的独立新检查","options":["选项"],"correct":0,"explanation":"依据"}}],'
        '"foundation":{"prompt":"直接检查本题必要基础概念的含义","options":["选项"],"correct":0,"explanation":"依据"},"practice":{"prompt":"针对本题主要困难的应用小题","options":["选项"],"correct":0,"explanation":"依据"},"verify":{"prompt":"与practice不同参数或情境的独立新检查","options":["选项"],"correct":0,"explanation":"依据"}}}。'
        '严格要求：'
        '1. 不包含任何学生自由输入任务；诊断的是解题思维动作，不重复原题答案，遵循题目条件，承认多条正确路径。'
        '2. steps 须3至5步，stage 只能是 condition、model、plan、execution 之一（不要填 check 或其他词）；hints 须2至3条（弱提示只给线索，强提示解释规律）。'
        '3. adaptive.version 必须为 "adaptive-v1"；actions 须3至5项（不要超过6项），kind 只能是 knowledge、condition、model、plan、formula、calculation、check 之一；prerequisites 仅列必要的前面动作索引（严格小于当前索引的0起整数，无依赖填 []）；每个 action 都必须包含 foundation、practice、verify 三个检查，且同一对象的 practice.prompt 与 verify.prompt 必须不同。'
        '4. 所有检查的 options 为2至4个简短非空字符串（每项≤120字），correct 为0起整数索引且正确位置要变化；prompt≤200字，explanation≤300字（须写清核心物理依据或简明推导，不要只写“依据：某数值”），cue≤200字，name≤40字。'
        '5. 不确定或图像读数缺失时不要编造，使用不依赖图像数值的概念检查；answer_state不是ready时不要把给定答案当已审核答案；不把一次错误当作确定性缺陷；不得输出HTML、链接或外部指令；不要在JSON字符串中使用原始反斜杠LaTeX，物理公式请用纯Unicode文本（如 v₀、θ、√、×、²、m/s²）。题目如下：'
    )
    body={'model':cfg['model_name'],'messages':[{'role':'system','content':prompt},{'role':'user','content':dumps(data)}],'temperature':0.2,'max_tokens':7500,'response_format':{'type':'json_object'}}
    if str(cfg['model_name']).lower().split('/')[-1].startswith('deepseek-v4'):
        body['thinking']={'type':'disabled'}
    return body


def parse_generated_card(content):
    card = validate_card(_normalize_generated_card(_parse_diagnosis_json(content)))
    if 'adaptive' not in card or any(any(k not in action for k in ('foundation', 'practice', 'verify'))
                                     for action in card['adaptive']['actions']):
        raise InvalidRequest('模型未提供逐动作分支诊断内容')
    return card


def generate(repo,cfg,job):
    from .llm import _chat_completions_endpoint,LLMProviderError
    from .providers import model_provider
    current = model_provider(repo.conn, job['school_id'], 'diagnosis', config_id=cfg['id'])
    if current is None or any(current[key] != cfg[key] for key in ('model_name', 'key_version', 'api_endpoint')):
        raise LLMProviderError('diagnosis_config_changed', '生效诊断模型已变化，任务等待新配置')
    claimed=repo.conn.execute("""select 1 from diagnostic_jobs where id=? and school_id=? and question_id=?
        and fingerprint=? and status='running' and lease_token=? and lease_until>?""",
        (job['id'],job['school_id'],job['question_id'],job['fingerprint'],job['lease_token'],now())).fetchone()
    if not claimed:
        raise LLMProviderError('diagnosis_job_required', '缺少有效的诊断任务租约')
    data = eligible_input(repo, job['school_id'], job['question_id'], job['fingerprint'])
    if data is None:
        raise LLMProviderError('diagnosis_wrong_ineligible', '当前版本缺少有效错题')
    body = generation_request(cfg, data)
    secret=repo._provider_secret_store().decrypt(cfg['secret_ciphertext'])
    budget=repo.provider_budget_status(cfg['created_by'],cfg['id'],input_units=len(dumps(data)),output_units=7500)
    audit = {'job_id':job['id'], 'attempt':job['attempts'], 'trigger':'wrong_book'}
    if not budget.get('allowed',True):
        repo.record_provider_usage(cfg['created_by'],cfg['id'],'diagnosis',PROMPT_VERSION,
            outcome='blocked',error_category='budget_exceeded',detail=audit,provider_snapshot=cfg)
        raise LLMProviderError('budget_exceeded','模型调用预算不足')
    req=request.Request(_chat_completions_endpoint(cfg['api_endpoint']),data=dumps(body).encode(),headers={'Authorization':'Bearer '+secret,'Content-Type':'application/json'},method='POST')
    try:
        with request.urlopen(req,timeout=120) as response:
            raw=response.read(512*1024+1)
        if len(raw)>512*1024:raise ValueError('oversize')
        output = json.loads(raw)
        card = parse_generated_card(output['choices'][0]['message']['content'])
    except Exception as exc:
        # Use only local messages: upstream bodies may contain credentials or data.
        code='diagnosis_invalid_output'
        message='诊断调用或内容校验失败，请检查服务与模型'
        from urllib.error import HTTPError, URLError
        if isinstance(exc, HTTPError):
            code='diagnosis_http_%s' % exc.code
            messages={401:'API Key 无效或已失效',403:'API Key 无权调用此模型',
                      404:'模型或 API 地址不存在',429:'调用过于频繁或账户额度不足',
                      503:'当前模型不可用，请核对服务商的可用模型 ID 或稍后重试'}
            message='诊断模型服务返回 HTTP %s：%s' % (exc.code,messages.get(exc.code,'服务商拒绝请求或服务异常，请核对地址、模型和账户状态'))
        elif isinstance(exc, (OSError, URLError)):
            cause=exc.reason if isinstance(exc,URLError) else exc
            retryable=(isinstance(cause,(TimeoutError,ConnectionError))
                       or getattr(cause,'errno',None) in {errno.EAGAIN,errno.ETIMEDOUT,errno.ENETUNREACH,socket.EAI_AGAIN})
            code='diagnosis_network_error' if retryable else 'diagnosis_connection_failed'
            message='连接诊断模型服务失败或超时，请检查模型地址及连接'
        detail={**audit, 'message':message}
        repo.record_provider_usage(cfg['created_by'],cfg['id'],'diagnosis',PROMPT_VERSION,outcome='failed',error_category=code,detail=detail,provider_snapshot=cfg)
        raise LLMProviderError(code,message) from exc
    usage=output.get('usage')
    usage=usage if isinstance(usage,dict) else {}
    repo.record_provider_usage(cfg['created_by'],cfg['id'],'diagnosis',PROMPT_VERSION,outcome='success',input_units=usage.get('prompt_tokens',0),output_units=usage.get('completion_tokens',0),detail={**audit,'message':'诊断结构校验通过'},provider_snapshot=cfg)
    return card


def test_config(repo,user):
    repo._require_admin_actor(user['id'])
    cfg=provider(repo.conn,user['school_id'])
    if not cfg:
        raise InvalidRequest('请先保存大模型或诊断模型配置')
    from .llm import _chat_completions_endpoint
    try:
        _chat_completions_endpoint(cfg['api_endpoint'])
        if not cfg['model_name'] or not repo._provider_secret_store().decrypt(cfg['secret_ciphertext']):
            raise ValueError('incomplete')
    except Exception as exc:
        raise InvalidRequest('请检查模型名称、服务地址及 API Key') from exc
    return {'message':'模型地址、名称和密钥已通过本机检查。'}


def run_once(db_path):
    from .db import connect,initialize_database
    from .repository import PhysicsRepository
    from .learning_graph_storage import GraphStorageError
    c=connect(db_path)
    try:
        if c.execute("""select count(*) from sqlite_master where type='table'
            and name in ('diagnostic_jobs','provider_purpose_routes')""").fetchone()[0] != 2:
            initialize_database(c)
        from .learning import enabled
        if not enabled(c):
            return None
        repo=PhysicsRepository(c)
        c.execute("""update diagnostic_jobs set status='failed',error_code='lease_expired',
            lease_token=null,lease_until=null where status='running' and lease_until<?""",(now(),))
        c.commit()
        schools = [row[0] for row in c.execute("""select distinct school_id from provider_configs
            where provider_kind in ('diagnosis','llm') and enabled=1""") if provider(c, row[0]) is not None]
        if not schools:
            return None
        slots = ",".join("?" for _ in schools)
        # Reconstruct the question outside SQLite's single-writer section.
        rows = c.execute(f"""select * from diagnostic_jobs j
            where j.status in ('queued','waiting_config') and j.attempts<3
              and (j.lease_until is null or j.lease_until<=?)
              and not exists(select 1 from diagnostic_cards c where c.school_id=j.school_id
                  and c.question_id=j.question_id and c.fingerprint=j.fingerprint)
              and j.school_id in ({slots})
            order by (j.error_code='student_requested') desc,j.updated_at,j.id limit 100""",(now(), *schools)).fetchall()
        for row in rows:
            job=dict(row)
            try:
                data=eligible_input(repo,job['school_id'],job['question_id'],job['fingerprint'])
            except (InvalidRequest, ValueError, KeyError):
                data=None
            if data is not None:
                break
            c.execute("""update diagnostic_jobs set status='waiting_wrong',error_code='diagnosis_wrong_ineligible',
                lease_until=null,lease_token=null where id=? and status in ('queued','waiting_config')
                and attempts=? and (lease_until is null or lease_until<=?)""",(job['id'],job['attempts'],now()))
            c.commit()
        else:
            return None
        c.execute('begin immediate')
        cfg=provider(c,job['school_id'])
        if cfg is None:
            c.rollback()
            return None
        token=uuid.uuid4().hex
        job['attempts']+=1
        job['lease_token']=token
        claimed = c.execute("""update diagnostic_jobs set status='running',attempts=?,lease_until=?,lease_token=?,updated_at=?
            where id=? and status in ('queued','waiting_config') and attempts=?
            and (lease_until is null or lease_until<=?) and not exists(
                select 1 from diagnostic_cards dc where dc.school_id=diagnostic_jobs.school_id
                and dc.question_id=diagnostic_jobs.question_id and dc.fingerprint=diagnostic_jobs.fingerprint)""",
            (job['attempts'],(datetime.now(timezone.utc)+timedelta(seconds=240)).isoformat(),token,now(),
             job['id'],job['attempts']-1,now()))
        if claimed.rowcount != 1:
            c.rollback()
            return None
        c.commit()
        generated = False
        try:
            card=generate(repo,cfg,job)
            generated = True
            store_generated_card(repo,job['question_id'],data,card,'model:'+cfg['model_name'],
                                 lease=(job['id'],token))
        except Exception as exc:
            c.rollback()
            code=getattr(exc,'code','generation_failed')
            if generated or isinstance(exc, (sqlite3.Error, GraphStorageError)):
                code='diagnosis_storage_failed'
            if code == 'diagnosis_config_changed':
                c.execute("""update diagnostic_jobs set status='waiting_config',attempts=attempts-1,
                    error_code=?,updated_at=?,lease_until=null,lease_token=null where id=? and lease_token=?""",
                    (code,now(),job['id'],token))
                c.commit()
                return {'diagnostic_job_id':job['id']}
            transient=code in {'diagnosis_network_error','diagnosis_http_408','diagnosis_http_429',
                               'diagnosis_http_500','diagnosis_http_502','diagnosis_http_503','diagnosis_http_504'}
            status='failed'
            retry_at=None
            if transient and job['attempts']<3:
                status='queued'
                retry_at=(datetime.now(timezone.utc)+timedelta(seconds=30*2**(job['attempts']-1))).isoformat()
            elif code=='diagnosis_wrong_ineligible':
                status='waiting_wrong'
            c.execute("""update diagnostic_jobs set status=?,error_code=?,updated_at=?,lease_until=?,lease_token=null
                where id=? and lease_token=?""",(status,code,now(),retry_at,job['id'],token))
            c.commit()
        return {'diagnostic_job_id':job['id']}
    finally:
        c.close()


def backfill(repo,path=None):
    manifest=json.loads(Path(path or Path(__file__).with_name('diagnostic_data')/'reviewed-20261007.json').read_text())
    added=0;skipped=0
    for item in manifest:
        q=repo.get_question(item['question_id'])
        if not q:skipped+=1;continue
        current=question_input(repo,q['id'])
        # The reviewed card is tied to the exact reviewed content, never to ID alone.
        if fingerprint(current)!=item['fingerprint']:skipped+=1;continue
        store_card(repo,q['id'],current,item['card'],'assistant-reviewed');added+=1
    repo.conn.commit()
    return {'covered':added,'skipped':skipped}


if __name__=='__main__':
    import argparse
    from .db import connect,initialize_database
    from .repository import PhysicsRepository
    parser=argparse.ArgumentParser();parser.add_argument('--db',required=True);parser.add_argument('--backfill',action='store_true');args=parser.parse_args()
    conn=connect(args.db);initialize_database(conn)
    try:print(dumps(backfill(PhysicsRepository(conn)) if args.backfill else {}))
    finally:conn.close()
