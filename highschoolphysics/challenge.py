"""Student challenge API. All mutations belong to the three challenge tables."""
import json
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager, closing
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import challenge_selection as pool, learning, self_practice as sp, student_learning as sl
from .document_ingestion import IngestionError
from .errors import InvalidRequest, PermissionDenied
from .integration_identity import practice_enabled, require_live_session_binding
from .integration_protocol import Error as IdentityError
from .question_content import snapshot_content, visible_question_asset_ids
from .question_rendering import render_markdown
from .question_seal import StudentSeal

ROOT = '/api/learning/challenge'
TOKEN = re.compile(r'[A-Za-z0-9_-]{1,100}')
ALLOW = {'same_node', 'any', 'adjacent', 'unrated', 'shown_before'}
_WRITE_GATE = threading.Lock()
ERRORS = {
    'invalid_request': (400, '请求无效，请核对后重试。'),
    'request_too_large': (413, '提交内容太大。'),
    'unauthorized': (401, '请先登录。'),
    'forbidden': (403, '暂无练习权限。'),
    'disabled': (403, '新题挑战暂未开放。'),
    'not_found': (404, '记录不存在。'),
    'resource_withdrawn': (404, '这道题暂时不能练习，请换一道。'),
    'state_conflict': (409, '本题状态已更新，请查看最新记录。'),
    'request_conflict': (409, '重复请求内容不一致。'),
    'confirmation_required': (409, '原收录已移出，请确认重新收录。'),
    'open_attempt': (409, '还有一道题没做完，请继续或换一道。'),
    'retryable': (503, '还没确认保存成功，请重试。'),
}


class Error(Exception):
    pass


def require(condition, code='invalid_request'):
    if not condition:
        raise Error(code)


def migrate(c):
    sql = Path(__file__).with_name('migrations').joinpath('challenge_v1.sql').read_text()
    with c:
        c.execute('BEGIN IMMEDIATE')
        for statement in sql.split(';'):
            if statement.strip():
                c.execute(statement)


def valid_id(value):
    return isinstance(value, str) and TOKEN.fullmatch(value)


def integer(value, *, minimum=0):
    return type(value) is int and value >= minimum


def fields(body, keys):
    require(isinstance(body, dict) and set(body) <= set(keys) | {'request_id'})


def disclosed_state(row, now):
    if row['state'] == 'open' and learning.instant(now) - learning.instant(row['opened_at']) >= timedelta(hours=24):
        return 'expired'
    return row['state']


def exposure_for_legacy(c, user):
    if not c.execute("SELECT 1 FROM sqlite_schema WHERE name='challenge_attempts'").fetchone():
        return set()
    return {alias for row in c.execute('SELECT family FROM challenge_attempts WHERE school_id=? AND student_id=?',
                                       (user['school_id'], user['id'])) for alias in json.loads(row[0])}


class Challenge:
    def __init__(self, repo, user, base=''):
        self.repo, self.c, self.user, self.base = repo, repo.conn, user, base
        self.school, self.uid = user['school_id'], user['id']
        self.owner = (self.school, self.uid)
        self.now = learning.now()
        try:
            self.scope = pool.permit(self.c, user)
        except (OSError,ValueError,TypeError,KeyError) as exc:
            raise Error('retryable') from exc
        require(self.scope, 'forbidden')
        self.nodes = pool.allowed_nodes(self.c, self.school, self.scope)
        self.seal = StudentSeal(self.c, self.school)
        self.sealed = self.seal.keys

    def owned(self, aid):
        require(valid_id(aid), 'not_found')
        row = self.c.execute('SELECT * FROM challenge_attempts WHERE school_id=? AND student_id=? AND id=?',
                             (*self.owner, aid)).fetchone()
        require(row, 'not_found')
        return dict(row)

    def frozen(self, row):
        require(pool.mode() != 'read_only' or disclosed_state(row, self.now) != 'open', 'resource_withdrawn')
        t = json.loads(row['frozen'])
        ctx = json.loads(row['context'])
        current = sp.eligible_question(self.repo, self.school, row['question_id'], strict=True, seal=self.seal)
        require(current and not current['child_key'] and current['question_type'] in pool.CHOICE
                and pool.key(current) == row['version_key']
                and pool.content_stamp(self.c, self.school, current) == pool.content_stamp(self.c, self.school, t)
                and pool.grant(self.c, self.school, self.scope, current, ctx['node_code'], node=self.nodes.get(ctx['node_code']))
                and not self.seal.blocks(row['question_id'], frozen=t)
                and not self.sealed & set(json.loads(row['family'])),
                'resource_withdrawn')
        return t

    def correction(self, source):
        require(isinstance(source, dict) and set(source) == {'kind', 'id'} and valid_id(source['id']))
        kind = source['kind']
        if kind == 'challenge_replay':
            row = self.owned(source['id'])
            require(row['replay_of'] and row['state'] == 'submitted', 'not_found')
            return self.frozen(row)
        if kind == 'exam_redo':
            row = self.c.execute("""SELECT s.*,r.outcome FROM redo_attempts r
                JOIN wrong_questions w ON w.id=r.wrong_question_id AND w.student_id=r.student_id
                JOIN student_responses sr ON sr.id=w.response_id AND sr.student_id=r.student_id
                JOIN question_version_snapshots s ON s.id=sr.snapshot_id AND s.assessment_id=w.assessment_id
                JOIN assessment_sessions a ON a.id=s.assessment_id AND a.school_id=r.school_id
                JOIN assessment_participants p ON p.assessment_id=a.id AND p.student_id=r.student_id
                WHERE r.school_id=? AND r.student_id=? AND r.id=? AND w.is_active=1
                  AND a.grading_status='published' AND p.status='present'""", (*self.owner, source['id'])).fetchone()
            require(row and row['outcome'] in ('correct','wrong'), 'not_found')
            snap = dict(row)
            bound = snapshot_content(self.c, row['id'], self.school) or {}
            return {**snap, 'snapshot': snap, 'revision_id': bound.get('revision_id'),
                    'child_key': bound.get('child_key') or '', 'tags_json': row['tag_snapshot_json']}
        require(kind == 'personal_redo')
        row = self.c.execute("""SELECT t.* FROM student_personal_redos r JOIN student_personal_wrongs w
            ON w.id=r.wrong_id AND w.student_id=r.student_id JOIN student_bank_trials t
            ON t.id=w.trial_id AND t.student_id=r.student_id WHERE t.school_id=? AND r.student_id=? AND r.id=?
            AND r.outcome IN ('correct','wrong')""", (*self.owner, source['id'])).fetchone()
        require(row, 'not_found')
        return dict(sl.owned_trial(self.c, self.user, row['id']))

    def source_nodes(self, source):
        ids = {tag['tag_id'] for tag in json.loads(source['tags_json']) if tag.get('tag_type') == 'knowledge'}
        return {code for code, node in self.nodes.items() if node['id'] in ids}

    def open_attempt(self):
        row = self.c.execute("SELECT * FROM challenge_attempts WHERE school_id=? AND student_id=? AND state='open'",
                             self.owner).fetchone()
        return dict(row) if row else None

    def options(self, query):
        nodes = self.nodes
        src_kind = query.get('kind') or query.get('from_kind')
        src_id = query.get('id') or query.get('from_id')
        if src_kind or src_id:
            source = self.correction({'kind': src_kind, 'id': src_id})
            codes = self.source_nodes(source)
            nodes = {code: details for code, details in nodes.items() if code in codes}
        row = self.open_attempt()
        current = None
        if row and disclosed_state(row, self.now) == 'open':
            try:
                self.frozen(row)
                current = row['id']
            except Error as exc:
                if str(exc) != 'resource_withdrawn':
                    raise
        return dict(enabled=True, read_only=pool.mode() == 'read_only',
                    nodes=[{'code': code, 'name': node['name']} for code, node in nodes.items()],
                    question_types=list(pool.CHOICE), difficulties=['any', 'same', *pool.BANDS, 'unrated'],
                    current_attempt_id=current)

    def render(self, row, text):
        prefix = self.base + ROOT + '/attempts/' + row['id'] + '/assets/'
        return render_markdown(text or '', lambda asset: prefix + quote(asset, safe=''))

    def old_book(self):
        by_version = {}
        for wrong in sl.wrongs(self.repo, self.user, include_difficulty=False, include_mastered=True, include_deleted=True):
            if wrong['personal']:
                t = wrong
            else:
                snap = wrong['snapshot']
                binding = snapshot_content(self.c, snap['id'], self.school) or {}
                t = {**snap, 'revision_id': binding.get('revision_id'), 'child_key': binding.get('child_key') or ''}
            progress = wrong['progress']
            version = pool.key(t)
            active = not (progress['is_mastered'] or progress['is_deleted'])
            if version not in by_version or (active and not by_version[version][1]):
                by_version[version] = (wrong['id'], active)
        return by_version

    def book_state(self, row, old=None):
        entry = self.c.execute("""SELECT * FROM challenge_book_entries WHERE school_id=? AND student_id=?
            AND version_key=? AND removed_at IS NULL""", (*self.owner, row['version_key'])).fetchone()
        legacy = (self.old_book() if old is None else old).get(row['version_key'])
        legacy_id = legacy[0] if legacy and legacy[1] else None
        return dict(book_decision=row['book_decision'], book_revision=row['book_revision'],
                    in_book=bool(legacy_id or entry), existing_wrong_id=legacy_id,
                    entry_id=entry['id'] if entry else None, can_remove=bool(entry and entry['attempt_id'] == row['id']))

    def view(self, row, *, t=None, old=None):
        t = t if t is not None else self.frozen(row)
        ctx = json.loads(row['context'])
        stage = disclosed_state(row, self.now)
        out = dict(attempt_id=row['id'], state=stage, revision=row['revision'], node=ctx['node'],
                   node_code=ctx['node_code'], match=ctx['match'], novelty=ctx['novelty'],
                   opened_at=row['opened_at'], submitted_at=row['submitted_at'],
                   question_type=t['question_type'], difficulty=pool.LABELS[ctx['band']],
                   difficulty_band=ctx['band'], source=ctx.get('from'), source_difficulty_unrated=ctx.get('source_unrated', False),
                   actions=[])
        if stage not in ('open', 'submitted'):
            return out
        doc, unit = sp.fields(t)
        out['stem_html'] = self.render(row, doc['stem_md'])
        if t['child_key']:
            out['stem_html'] += self.render(row, unit['stem_md'])
        out['options'] = [{'key': o['key'], 'html': self.render(row, o['markdown'])} for o in unit['options']]
        if stage == 'open':
            if pool.mode() != 'read_only':
                out['actions'] = ['submit', 'skip', 'seen']
            return out
        visibility = pool.integration_visibility(self.c,self.user,t,row['submitted_at'])
        evidence = 'assisted' if 'assisted' in (visibility,row['evidence']) else visibility or row['evidence']
        out.update(outcome=row['outcome'], evidence=evidence, grading='machine',
                   confidence=row['confidence'], confidence_revision=row['confidence_revision'],
                   selected_options=json.loads(row['answer']), **self.book_state(row, old))
        if pool.mode() != 'read_only':
            out['actions'] = ['confidence']
            if not row['revealed_at']:
                out['actions'].append('reveal')
            if not row['replay_of']:
                out['actions'] += ['again', 'add', 'decline'] + (['remove'] if out['can_remove'] else [])
        if row['revealed_at']:
            out['answer'] = json.loads(t['rule_json'])['answer']
            out['answer_html'] = self.render(row, unit['answer_md'])
            out['analysis_html'] = self.render(row, unit.get('analysis_md'))
        return out

    def safe_view(self, row, old):
        try:
            return self.view(row, old=old)
        except Error as exc:
            if str(exc) != 'resource_withdrawn':
                raise
            return dict(attempt_id=row['id'], state='withdrawn', revision=row['revision'],
                        outcome=row['outcome'], actions=[], **self.book_state(row, old))

    def asset(self, aid, asset_id):
        row = self.owned(aid)
        t = self.frozen(row)
        stage = disclosed_state(row, self.now)
        reveal = bool(stage == 'submitted' and row['revealed_at'])
        visible = visible_question_asset_ids(sp.public_doc(t, strict=True), t['child_key'], include_solution=reveal)
        require(stage in ('open', 'submitted') and valid_id(asset_id) and asset_id in visible,
                'not_found')
        for key, mime, content in sp.assets(self.c, self.school, t, include_solution=reveal,strict=True):
            if key == asset_id:
                require(mime in ('image/png','image/jpeg','image/webp','image/gif'), 'not_found')
                return (mime, content)
        raise Error('not_found')

    def list_page(self, query, book=False):
        if not book:
            return self.history_page(query)
        return self.book_page(query)

    def history_page(self, query):
        cursor = query.get('cursor')
        require(cursor is None or valid_id(cursor))
        where = ["school_id=?","student_id=?","state='submitted'"]
        params = list(self.owner)
        for key, column in (('node_code',"json_extract(context,'$.node_code')"),('outcome','outcome')):
            if query.get(key):
                where.append(column+'=?')
                params.append(query[key])
        predicate = ' AND '.join(where)
        total = self.c.execute('SELECT COUNT(*) FROM challenge_attempts WHERE '+predicate,params).fetchone()[0]
        if cursor:
            last = self.c.execute('SELECT opened_at,id FROM challenge_attempts WHERE '+predicate+' AND id=?',
                                  (*params,cursor)).fetchone()
            require(last,'state_conflict')
            predicate += ' AND (opened_at,id)<(?,?)'
            params.extend(last)
        rows = [dict(r) for r in self.c.execute('SELECT * FROM challenge_attempts WHERE '+predicate+
                                               ' ORDER BY opened_at DESC,id DESC LIMIT 21',params)]
        old = self.old_book()
        return dict(items=[self.safe_view(r,old) for r in rows[:20]],total=total,
                    next_cursor=rows[19]['id'] if len(rows)>20 else None)

    def book_page(self, query):
        cursor = query.get('cursor')
        require(cursor is None or valid_id(cursor))
        sql = '''SELECT a.*,e.added_at sort_at,e.id sort_id FROM challenge_book_entries e
            JOIN challenge_attempts a ON a.id=e.attempt_id AND a.school_id=e.school_id AND a.student_id=e.student_id
            WHERE e.school_id=? AND e.student_id=? AND e.removed_at IS NULL
            ORDER BY e.added_at DESC,e.id DESC'''
        old = self.old_book()
        rows = [dict(r) for r in self.c.execute(sql,self.owner)
                if not old.get(r['version_key'], (None,False))[1]]
        for field in ('node_code','question_type','difficulty','outcome'):
            if query.get(field):
                rows = [r for r in rows if (r['outcome'] if field == 'outcome' else
                        json.loads(r['context']).get('band' if field == 'difficulty' else field)
                        if field != 'question_type' else json.loads(r['frozen'])['question_type']) == query[field]]
        total = len(rows)
        if cursor:
            index = next((i for i, row in enumerate(rows) if row['sort_id'] == cursor), None)
            require(index is not None, 'state_conflict')
            rows = rows[index + 1:]
        items = [dict(self.safe_view(r, old), added_at=r['sort_at']) for r in rows[:20]]
        return dict(items=items, total=total, next_cursor=rows[19]['sort_id'] if len(rows) > 20 else None)

    def candidates(self, ctx, source):
        node = ctx['node_code']
        permitted = [qid for qid, spec in self.scope['items'].items()
                     if spec.get('practice') is True and spec.get('reveal') is True and node in spec['nodes']]
        tags = pool.tags_for(self.c,self.school,self.nodes,permitted)
        hard, _ = pool.student_exposure(self.c, self.school, self.uid)
        if source:
            hard.update(pool.family(self.c, self.school, source['question_id'],
                                    frozen=source if 'document_json' in source else None, snapshot=source.get('snapshot')))
        past = set()
        for row in self.c.execute('''SELECT family,context,state,revealed_at,submitted_at,opened_at
                                     FROM challenge_attempts WHERE school_id=? AND student_id=?''', self.owner):
            aliases = json.loads(row['family'])
            if (row['state'] in ('expired','skipped') and not row['revealed_at'] and not row['submitted_at']
                    and json.loads(row['context'])['round'] != ctx['round']
                    and learning.instant(self.now) - learning.instant(row['opened_at']) >= timedelta(days=7)):
                past.update(aliases)
            else:
                hard.update(aliases)
        hard.update(self.sealed)
        ids = [qid for qid in permitted if node in tags.get(qid, ()) and 'q:' + qid not in hard]
        rows = self.c.execute("""SELECT q.id,q.version,b.group_id,b.child_key,g.current_revision_id,
                q.original_paper_id,q.original_question_number,q.stem,q.options_json,
                exists(select 1 from exam_assets a where a.question_id=q.id and a.school_id=q.school_id
                    and a.student_id is null and a.assessment_id is null)
            FROM json_each(?) p JOIN questions q ON q.id=p.value
            LEFT JOIN question_content_bindings b ON b.question_id=q.id
            LEFT JOIN question_content_groups g ON g.id=b.group_id
            WHERE q.school_id=? AND q.review_status='confirmed'
              AND q.question_type IN ('single_choice','multiple_choice')""", (pool.dump(ids),self.school))
        versions = {}
        version_keys = {}
        for qid, version, group, child, revision, paper, number, stem, options, images in rows:
            if child:
                continue
            if group and 'g:'+group in hard:
                continue
            if not group and paper and number and 'p:'+pool.dump([paper,number.strip()]) in hard:
                continue
            version_key = pool.dump([qid,version,revision or '',child or ''])
            if self.scope['items'][qid].get('version_key') != version_key:
                continue
            if not group and not images and pool.native_stem_key(stem,options) in hard:
                continue
            versions[qid] = version
            version_keys[qid] = version_key
        stats = pool.question_difficulty.statistics(self.c, versions, versions=versions)
        source_spec = None
        if source:
            current = sp.eligible_question(self.repo, self.school, source['question_id'], strict=True, seal=self.seal)
            if (current and pool.key(source) == pool.key(current) and
                    ('document_json' not in source or
                     pool.content_stamp(self.c, self.school, source) == pool.content_stamp(self.c, self.school, current))):
                if 'document_json' in source:
                    source_spec = pool.grant(self.c, self.school, self.scope, current, node, node=self.nodes[node])
                else:
                    snap = source.get('snapshot', {})
                    binding = snapshot_content(self.c, snap.get('id'), self.school)
                    native = self.c.execute('SELECT stem,options_json,answer_json FROM questions WHERE id=? AND school_id=?',
                                            (current['question_id'], self.school)).fetchone()
                    native_matches = not current['revision_id'] and native and native['stem'] == snap.get('stem') and all(
                        json.loads(native[k]) == json.loads(snap[k]) for k in ('options_json','answer_json'))
                    bound_matches = binding and binding['review_state'] == 'verified' and binding['answer_state'] == 'verified'
                    if native_matches or bound_matches:
                        source_spec = pool.grant(self.c, self.school, self.scope, current, node, node=self.nodes[node])

        ranked = [(qid, pool.match(self.scope['items'][qid], source_spec or ({} if source else None), node),
                   pool.RATING[stats[qid]['label']])
                  for qid in versions]
        target = ctx['target'] if ctx['target'] in pool.BANDS else 'consolidate'

        def sort_key(candidate):
            qid, match, band = candidate
            distance = abs(pool.BANDS.index(band)-pool.BANDS.index(target)) if band in pool.BANDS else 10
            return (match, distance, len(tags[qid]),
                    pool.digest([self.uid,node,str(learning.day(self.now)),version_keys[qid]]))

        ranked.sort(key=sort_key)
        verified = {}

        def check(qid):
            t = sp.eligible_question(self.repo, self.school, qid, stat=stats[qid], strict=True, verify_assets=False, seal=self.seal)
            if not t or t['child_key'] or t['question_type'] not in pool.CHOICE:
                return None
            aliases = pool.family(self.c,self.school,qid,frozen=t) | self.seal.current_keys(qid)
            if aliases & hard or pool.integration_visibility(self.c,self.user,t,self.now):
                return None
            if not pool.grant(self.c,self.school,self.scope,t,node,tags):
                return None
            try:
                list(sp.assets(self.c,self.school,t,include_solution=True,strict=True))
            except sp.Error:
                return None
            return t, aliases, 'shown_before' if aliases & past else 'fresh'

        def available(permissions):
            old = None
            for qid, match, band in ranked:
                if ((ctx['entry'] == 'correction' and match == 'C' and 'same_node' not in permissions)
                        or not pool.can_use_difficulty(band, ctx['target'], permissions)):
                    continue
                if qid not in verified:
                    verified[qid] = check(qid)
                if not verified[qid]:
                    continue
                t, aliases, novelty = verified[qid]
                if novelty == 'fresh':
                    return t, aliases, match, band, novelty
                if old is None and 'shown_before' in permissions:
                    old = t, aliases, match, band, novelty
            return old

        return available

    def begin(self, t, aliases, ctx, prev=None, replay=None):
        aid = 'c-' + uuid.uuid4().hex
        self.c.execute("""INSERT INTO challenge_attempts
            (id,school_id,student_id,question_id,version_key,frozen,family,context,predecessor,replay_of,opened_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                       (aid, *self.owner, t['question_id'], pool.key(t), pool.dump(t), pool.dump(sorted(aliases)),
                        pool.dump(ctx), prev, replay, self.now))
        return dict(aid=aid)

    def close(self, prev, state):
        self.c.execute('UPDATE challenge_attempts SET state=?,closed_at=?,revision=revision+1 WHERE id=?',
                       (state, self.now, prev['id']))
        return self.owned(prev['id'])

    def available_open(self):
        row = self.open_attempt()
        if row:
            stage = disclosed_state(row, self.now)
            if stage != 'open':
                self.close(row, stage)
                return None
            try:
                self.frozen(row)
            except Error as exc:
                if str(exc) != 'resource_withdrawn':
                    raise
                self.close(row, 'withdrawn')
                return None
        return row

    def next(self, body):
        action = body.get('action')
        require(action in ('start','again','skip','seen','relax'))
        if action == 'start':
            fields(body, {'action','entry','from','node_code','difficulty','allow'})
            node, entry = body.get('node_code'), body.get('entry')
            require(isinstance(node, str) and node in self.nodes and entry in ('node','correction'))
            require((entry == 'correction') == ('from' in body))
            source = self.correction(body['from']) if entry == 'correction' else None
            require(not source or node in self.source_nodes(source), 'forbidden')
            target = body.get('difficulty', 'same' if source else 'any')
            require(target in ('any','same','unrated',*pool.BANDS) and (target != 'same' or source))
            source_unrated = False
            if target == 'same':
                target = pool.difficulty(self.c, source['question_id'], source['question_version'])
                source_unrated = target == 'unrated'
                if source_unrated:
                    target = 'any'
            ctx = dict(node_code=node, node=self.nodes[node]['name'], entry=entry, target=target,
                       source_unrated=source_unrated, round=uuid.uuid4().hex, allow=[], **{'from':body.get('from')})
            prev = None
        else:
            fields(body, {'action','previous_id','revision','allow'})
            require(integer(body.get('revision'), minimum=1))
            prev = self.owned(body.get('previous_id'))
            require(prev['revision'] == body['revision'], 'state_conflict')
            ctx = json.loads(prev['context'])
            require(ctx['node_code'] in self.nodes, 'forbidden')
            source = self.correction(ctx['from']) if ctx.get('from') else None
            require(not self.c.execute('SELECT 1 FROM challenge_attempts WHERE predecessor=?', (prev['id'],)).fetchone(),
                    'state_conflict')
            require(not body.get('allow') or action == 'relax')
            if action in ('skip','seen'):
                require(prev['state'] == 'open', 'state_conflict')
                prev = self.close(prev, 'seen' if action == 'seen' else
                                  'expired' if disclosed_state(prev,self.now) == 'expired' else 'skipped')
            elif action == 'again':
                require(prev['state'] in ('submitted','withdrawn'), 'state_conflict')
            else:
                require(prev['state'] != 'open', 'state_conflict')
        active = self.available_open()
        require(not active, 'open_attempt')
        values = body.get('allow', [])
        require(isinstance(values, list) and all(isinstance(v,str) and v in ALLOW for v in values))
        ctx['allow'] = sorted(set(ctx['allow']) | set(values))
        allow = set(ctx['allow'])
        available = self.candidates(ctx, source)
        selected = available(allow)
        if selected:
            t, aliases, match, band, novelty = selected
            return self.begin(t, aliases, {**ctx,'match':match,'band':band,'novelty':novelty}, prev['id'] if prev else None)
        choices = [item for item in ('adjacent','any','unrated','same_node','shown_before')
                   if item not in allow and available(allow | {item})]
        # An eligible C question can require separate consent for its difficulty.
        if (ctx['entry'] == 'correction' and 'same_node' not in allow and 'same_node' not in choices
                and available(allow | {'same_node','any','unrated'})):
            choices.append('same_node')
        out = dict(state='exhausted', attempt=None, choices=choices + ['change_node','return'],
                   message=('只有同知识点的题，考法可能不同，继续吗？' if 'same_node' in choices else
                            '这个范围暂时没有合适的新题。可以换个知识点，或回到原题。'))
        if prev:
            out.update(previous_id=prev['id'], previous_state=prev['state'], revision=prev['revision'])
        return dict(exhausted=out)

    def attempt_command(self, aid, action, body):
        row = self.owned(aid)
        t = self.frozen(row)
        stage = disclosed_state(row, self.now)
        if action in ('submit','reveal'):
            fields(body, {'revision','options','used_help'} if action == 'submit' else {'revision'})
            require(integer(body.get('revision'), minimum=1))
            require(row['revision'] == body['revision'], 'state_conflict')
        if action == 'submit':
            require(stage == 'open', 'state_conflict')
            chosen = body.get('options')
            valid = {o['key'] for o in sp.fields(t)[1]['options']}
            require(isinstance(chosen, list) and chosen and all(isinstance(x,str) and x in valid for x in chosen)
                    and len(chosen) == len(set(chosen)) and (t['question_type'] != 'single_choice' or len(chosen) == 1)
                    and type(body.get('used_help', False)) is bool)
            chosen = sorted(chosen)
            outcome = sl.trial_outcome(t, ','.join(chosen))
            require(outcome in ('correct','wrong'))
            seen, help_keys = pool.student_exposure(self.c, self.school, self.uid)
            aliases = set(json.loads(row['family']))
            visibility = pool.integration_visibility(self.c,self.user,t,self.now)
            evidence = ('assisted' if body.get('used_help') or help_keys & aliases or visibility == 'assisted' else
                        'unknown' if row['replay_of'] or seen & aliases or visibility else 'independent')
            self.c.execute("""UPDATE challenge_attempts SET state='submitted',revision=revision+1,closed_at=?,
                submitted_at=?,answer=?,outcome=?,evidence=? WHERE id=?""",
                (self.now,self.now,pool.dump(chosen),outcome,evidence,aid))
        else:
            require(stage == 'submitted', 'state_conflict')
            if action == 'reveal':
                if not row['revealed_at']:
                    self.c.execute('UPDATE challenge_attempts SET revealed_at=?,revision=revision+1 WHERE id=?', (self.now,aid))
            elif action == 'confidence':
                fields(body, {'value','confidence_revision'})
                require(body.get('value') in ('sure','unsure','unset') and integer(body.get('confidence_revision')))
                require(row['confidence_revision'] == body['confidence_revision'], 'state_conflict')
                self.c.execute('UPDATE challenge_attempts SET confidence=?,confidence_revision=confidence_revision+1 WHERE id=?',
                               (body['value'],aid))
            else:
                return self.book_command(row, body)
        return dict(aid=aid)

    def book_command(self, row, body):
        fields(body, {'action','entry_id','book_revision','confirm'})
        action = body.get('action')
        require(action in ('add','decline','remove') and integer(body.get('book_revision')) and
                type(body.get('confirm',False)) is bool and ('entry_id' in body) == (action == 'remove'))
        require(not row['replay_of'] and row['book_revision'] == body['book_revision'], 'state_conflict')
        old = self.old_book()
        state = self.book_state(row, old)
        created = None
        if action == 'remove':
            require(valid_id(body.get('entry_id')) and state['can_remove'] and state['entry_id'] == body['entry_id'],
                    'state_conflict')
            self.c.execute('UPDATE challenge_book_entries SET removed_at=? WHERE id=?', (self.now,body['entry_id']))
            decision = 'removed'
        elif action == 'decline':
            decision = 'declined'
        elif state['in_book']:
            decision = 'already_present'
        else:
            removed = self.c.execute("""SELECT 1 FROM challenge_book_entries
                WHERE school_id=? AND student_id=? AND version_key=? AND removed_at IS NOT NULL""",
                (*self.owner,row['version_key'])).fetchone()
            require(body.get('confirm') or not (removed or row['version_key'] in old), 'confirmation_required')
            created = 'e-' + uuid.uuid4().hex
            self.c.execute("""INSERT INTO challenge_book_entries
                (id,school_id,student_id,version_key,attempt_id,added_at) VALUES (?,?,?,?,?,?)""",
                (created,*self.owner,row['version_key'],row['id'],self.now))
            decision = 'added'
        self.c.execute('UPDATE challenge_attempts SET book_decision=?,book_revision=book_revision+1 WHERE id=?',
                       (decision,row['id']))
        return dict(aid=row['id'], created=created, book=True)

    def replay(self, eid, body):
        fields(body, set())
        require(valid_id(eid), 'not_found')
        entry = self.c.execute("""SELECT attempt_id FROM challenge_book_entries
            WHERE school_id=? AND student_id=? AND id=? AND removed_at IS NULL""", (*self.owner,eid)).fetchone()
        require(entry, 'not_found')
        require(not self.available_open(), 'open_attempt')
        original = self.owned(entry['attempt_id'])
        t = self.frozen(original)
        ctx = {**json.loads(original['context']), 'round':uuid.uuid4().hex, 'novelty':'replay'}
        return self.begin(t,set(json.loads(original['family'])),ctx,replay=eid)

    def receipt(self, receipt):
        if 'exhausted' in receipt:
            prev = receipt['exhausted'].get('previous_id')
            if prev:
                self.owned(prev)
            return receipt['exhausted']
        result = self.view(self.owned(receipt['aid']))
        if receipt.get('book'):
            result['created'] = bool(receipt['created'] and result.get('entry_id') == receipt['created'])
        return result

    def post(self, path, body):
        require(isinstance(body,dict) and valid_id(body.get('request_id')))
        request_id = body['request_id']
        normalized = dict(body)
        for key in ('allow','options'):
            if isinstance(body.get(key),list) and all(isinstance(item,str) for item in body[key]):
                normalized[key] = sorted(body[key])
        signature = pool.digest([path, normalized])
        row = self.c.execute('SELECT * FROM challenge_requests WHERE school_id=? AND student_id=? AND request_id=?',
                             (*self.owner,request_id)).fetchone()
        if row:
            require(row['signature'] == signature,'request_conflict')
            return self.receipt(json.loads(row['receipt']))
        if path == ['next']:
            receipt = self.next(body)
        elif len(path) == 3 and path[0] == 'attempts' and path[2] in ('submit','reveal','confidence','book'):
            receipt = self.attempt_command(path[1],path[2],body)
        elif len(path) == 3 and path[0] == 'entries' and path[2] == 'replay':
            receipt = self.replay(path[1],body)
        else:
            raise Error('not_found')
        self.c.execute('INSERT INTO challenge_requests VALUES (?,?,?,?,?)',
                       (*self.owner,request_id,signature,pool.dump(receipt)))
        return self.receipt(receipt)

    def get(self, path, query):
        if path == ['options']:
            return self.options(query)
        if path in (['history'],['book']):
            return self.list_page(query,book=path == ['book'])
        if len(path) == 2 and path[0] == 'attempts':
            return self.view(self.owned(path[1]))
        if len(path) == 4 and path[0] == 'attempts' and path[2] == 'assets':
            return self.asset(path[1],path[3])
        raise Error('not_found')


@contextmanager
def write_transaction(c):
    # Queue this process's writers before acquiring SQLite's cross-process lock.
    require(_WRITE_GATE.acquire(timeout=0.75), 'retryable')
    try:
        c.execute('BEGIN IMMEDIATE')
        with c:
            yield
    finally:
        _WRITE_GATE.release()


def path_for(url, base):
    path = urlsplit(url).path
    if base and path.startswith(base + ROOT):
        path = path[len(base):]
    if path == ROOT or path.startswith(ROOT + '/'):
        return path[len(ROOT)+1:].split('/')
    return None


def authorize(repo, user, base, write):
    require(user, 'unauthorized')
    current = repo.conn.execute('SELECT * FROM users WHERE id=?', (user['id'],)).fetchone()
    require(current and current['school_id'] == user['school_id'], 'forbidden')
    current = dict(current)
    require(pool.mode() != 'off' and learning.enabled(repo.conn) and not (write and pool.mode()=='read_only'),'disabled')
    if user.get('session_source') in ('sso', 'campus_sso'):
        try:
            require_live_session_binding(repo.conn, user)
        except IdentityError:
            raise Error('forbidden') from None
        current['must_change_password'] = user['must_change_password']
    require(practice_enabled(repo.conn, current), 'forbidden')
    return Challenge(repo,current,base)


def send_error(handler, code):
    status, message = ERRORS[code]
    handler._send_json(dict(ok=False,error=dict(code=code,message=message,retryable=status==503)),
                       status=status,no_store=True)


def handle(handler, path):
    from .db import connect
    from .repository import PhysicsRepository

    write = handler.command == 'POST'
    try:
        if write:
            handler._require_same_origin()
            require(handler.headers.get('Content-Type','').split(';',1)[0].lower() == 'application/json')
            body = handler._read_payload(max_bytes=16384)
        else:
            raw = parse_qs(urlsplit(handler.path).query, keep_blank_values=True, max_num_fields=16)
            require(all(len(v)==1 for v in raw.values()))
        with closing(connect(handler.db_path,busy_timeout_ms=750)) as c:
            repo = PhysicsRepository(c)
            if write:
                with write_transaction(c):
                    service = authorize(repo,handler._current_user(c),handler._base_path(),True)
                    result = service.post(path,body)
            else:
                c.execute('BEGIN')
                with c:
                    service = authorize(repo,handler._current_user(c),handler._base_path(),False)
                    result = service.get(path,{k:v[0] for k,v in raw.items()})
        if isinstance(result,tuple):
            mime, data = result
            handler._send_document_bytes(data,mime,path[-1],inline=True)
        else:
            handler._send_json(dict(ok=True,result=result),no_store=True)
    except Error as error:
        send_error(handler,str(error))
    except PermissionDenied:
        send_error(handler,'forbidden')
    except IngestionError:
        send_error(handler,'request_too_large')
    except (InvalidRequest,ValueError):
        send_error(handler,'invalid_request')
    except sp.Error:
        send_error(handler,'resource_withdrawn')
    except (sqlite3.Error,OSError,KeyError,TypeError):
        send_error(handler,'retryable')


def book_overlay(repo, user, params, base):
    if pool.mode() == 'off':
        return {}
    if (params.get('view') or [''])[0] not in ('all','collected'):
        return {}
    try:
        service = authorize(repo,user,base,False)
        query = {key: values[0] for key, values in params.items() if values}
        query['cursor'] = query.get('challenge_cursor')
        result = service.list_page(query,book=True)
    except Error:
        return {}
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
        return {}
    return dict(challenge_items=result['items'],challenge_total=result['total'],
                challenge_next_cursor=result['next_cursor'])
