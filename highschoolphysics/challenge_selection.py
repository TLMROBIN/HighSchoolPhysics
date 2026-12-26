"""Private question permissions, identity and exposure for the challenge pool."""
import json
import os
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from . import learning, question_bank, question_difficulty, self_practice as sp
from .question_seal import digest, dump, embargo, family, figure_map, normalized

BANDS = ('easy', 'basic', 'consolidate', 'advanced', 'challenge')
LABELS = {**sp.LABELS, 'unrated': '未分级'}
RATING = {label: band for band, label in LABELS.items()}
CHOICE = ('single_choice', 'multiple_choice')


def mode():
    value = os.getenv('HSP_CHALLENGE_MODE', '')
    return value if value in ('pilot', 'on', 'read_only') else 'off'


def configuration():
    path = os.getenv('HSP_CHALLENGE_GRANTS_FILE')
    if not path:
        return {}
    path = Path(path)
    try:
        signature = _signature(path.stat())
    except FileNotFoundError:
        return {}
    return _load_config(path, signature)


def _signature(stat):
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


@lru_cache(maxsize=4)
def _load_config(path, signature):
    with path.open('rb') as source:
        if _signature(os.fstat(source.fileno())) != signature:
            raise OSError('challenge configuration changed')
        raw = source.read(2_000_001)
        if _signature(os.fstat(source.fileno())) != signature:
            raise OSError('challenge configuration changed')
    if len(raw) > 2_000_000:
        raise ValueError('challenge configuration limit')
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('schools'), dict):
        raise ValueError('invalid challenge configuration')
    for scope in data['schools'].values():
        if not isinstance(scope, dict) or not isinstance(scope.get('items'), dict):
            raise ValueError('invalid challenge school scope')
        for field in ('students','pilot_students','nodes','batches'):
            values = scope.get(field, [] if field == 'pilot_students' else None)
            if not isinstance(values, list) or not all(isinstance(value, str) and value for value in values):
                raise ValueError('invalid challenge scope list')
        for spec in scope['items'].values():
            if not isinstance(spec, dict) or not isinstance(spec.get('nodes'), list):
                raise ValueError('invalid challenge item')
    return data['schools']


def permit(c, user):
    scope = configuration().get(user['school_id'])
    if not scope or user['id'] not in scope['students']:
        return None
    if not all(scope[field] for field in ('nodes', 'batches', 'items')):
        return None
    if mode() in ('pilot', 'read_only') and user['id'] not in scope.get('pilot_students', []):
        return None
    return scope


def allowed_nodes(c, school, scope):
    return {code: node for code, node in sp.nodes(c, school).items()
            if code in scope['nodes'] and node['level'] == 3}


def tags_for(c, school, nodes, permitted):
    allowed = {n['id']: code for code, n in nodes.items()}
    tags = {}
    for qid, nid in c.execute("""SELECT t.question_id,k.id FROM json_each(?) p
        CROSS JOIN question_tags t
            ON t.question_id=p.value AND t.tag_type='knowledge' AND t.enabled=1
        JOIN knowledge_nodes k ON k.id=t.tag_id AND k.school_id=t.school_id
          AND k.ontology_version_id=t.ontology_version_id
        WHERE t.school_id=? AND trim(t.confirmed_by)!=''""", (dump(permitted), school)):
        if nid in allowed:
            tags.setdefault(qid, set()).add(allowed[nid])
    return tags


def key(t):
    return dump([t['question_id'], t['question_version'], t.get('revision_id') or '', t.get('child_key') or ''])


def native_stem_key(stem, options_json):
    options = json.loads(options_json)
    return 's:' + digest([normalized(stem), '', sorted(normalized(value) for value in
                          (options.values() if isinstance(options, dict) else options))])


def content_stamp(c, school, t):
    doc, _ = sp.fields(t)
    return digest([key(t), doc, json.loads(t['rule_json']),
                   figure_map(c, school, t['question_id'], doc, t['child_key'], True)])


def grant(c, school, scope, t, node_code, tags=None, *, node=None):
    spec = scope['items'].get(t['question_id'])
    if not isinstance(spec, dict) or not spec.get('source') or spec.get('practice') is not True or spec.get('reveal') is not True:
        return None
    qid = t['question_id']
    if (spec.get('version_key') != key(t) or spec.get('tag_revision') != question_bank.tag_revision(c, qid)
            or node_code not in spec.get('nodes', [])):
        return None
    if tags is None:
        if not node or not c.execute("""SELECT 1 FROM question_tags WHERE question_id=? AND school_id=?
            AND tag_id=? AND ontology_version_id=? AND tag_type='knowledge' AND enabled=1
            AND trim(confirmed_by)!=''""", (qid,school,node['id'],node['ontology_version_id'])).fetchone():
            return None
    elif node_code not in tags.get(qid, ()):
        return None
    if spec.get('expires_at') and learning.instant(spec['expires_at']) <= learning.instant(learning.now()):
        return None
    row = c.execute("""SELECT q.original_paper_id,q.original_question_number,q.import_batch_id
        FROM questions q JOIN question_import_batches b ON b.id=q.import_batch_id
          AND b.school_id=q.school_id AND b.original_paper_id=q.original_paper_id
        JOIN original_papers p ON p.id=q.original_paper_id AND p.school_id=q.school_id
        WHERE q.school_id=? AND q.id=? AND b.saved_count>0 AND p.status='active'""", (school, qid)).fetchone()
    if (not row or not row['original_question_number'] or row['import_batch_id'] != spec.get('batch')
            or row['import_batch_id'] not in scope['batches']):
        return None
    reviewer = c.execute("""SELECT 1 FROM users WHERE school_id=? AND id=? AND role IN ('teacher','admin')
        AND status='active'""", (school, spec.get('reviewer'))).fetchone()
    if not reviewer or spec.get('digest') != content_stamp(c, school, t):
        return None
    return spec


def student_exposure(c, school, uid):
    hard, help_keys = set(), set()
    for row in c.execute("""SELECT DISTINCT s.* FROM question_version_snapshots s
        JOIN assessment_sessions a ON a.id=s.assessment_id
        LEFT JOIN assessment_participants p ON p.assessment_id=a.id AND p.student_id=?
        WHERE a.school_id=? AND (p.status!='absent' OR EXISTS (
            SELECT 1 FROM student_responses r WHERE r.snapshot_id=s.id AND r.student_id=?))""", (uid, school, uid)):
        hard.update(family(c, school, row['question_id'], snapshot=dict(row)))
    for row in c.execute('SELECT * FROM student_bank_trials WHERE school_id=? AND student_id=?', (school, uid)):
        keys = family(c, school, row['question_id'], frozen=dict(row))
        hard.update(keys)
        if row['viewed_at']:
            help_keys.update(keys)
    for row in c.execute("""SELECT question_id FROM learning_views WHERE student_id=?
        UNION SELECT question_id FROM diagnostic_sessions WHERE student_id=? AND school_id=? AND assisted_at IS NOT NULL""",
                         (uid, uid, school)):
        keys = family(c, school, row[0])
        hard.update(keys)
        help_keys.update(keys)
    from .integration_identity import user_key

    for row in c.execute('''SELECT DISTINCT question_id FROM integration_shown WHERE user_key=?
        AND json_extract(receipt_json,'$.latest_ms') IS NOT NULL''', (user_key({'school_id':school,'id':uid}),)):
        keys = family(c,school,row[0])
        hard.update(keys)
        help_keys.update(keys)
    return hard, help_keys


def difficulty(c, qid, version):
    return RATING[question_difficulty.statistics(c, [qid], versions={qid: version})[qid]['label']]


def integration_visibility(c, user, t, before):
    from .integration_identity import user_key

    stamp = (learning.instant(before) - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() * 1000
    possibly_shown = c.execute(
        '''SELECT json_extract(receipt_json,'$.earliest_ms'),json_extract(receipt_json,'$.latest_ms')
           FROM integration_shown WHERE user_key=? AND question_id=? AND version=? AND child_key=?''',
        (user_key(user), t['question_id'], sp.version(t), t['child_key']),
    )
    verdict = None
    for earliest, latest in possibly_shown:
        if latest is not None and latest < stamp:
            return 'assisted'
        if earliest is None or earliest <= stamp:
            verdict = 'unknown'
    return verdict


def match(spec, source, code):
    if spec.get('core_node') != code:
        return 'C'
    if source is None:
        return 'B'
    if source.get('core_node') != code:
        return 'C'
    a, b = spec.get('judgment'), source.get('judgment')
    if a and b and a != b:
        return 'C'
    left, right = spec.get('context'), source.get('context')
    return 'A' if a and a == b and left and right and left != right else 'B'


def can_use_difficulty(band, target, allow):
    if target == 'any' or target == band:
        return True
    if band == 'unrated':
        return 'unrated' in allow
    if 'any' in allow:
        return True
    return 'adjacent' in allow and target in BANDS and abs(BANDS.index(band) - BANDS.index(target)) <= 1
