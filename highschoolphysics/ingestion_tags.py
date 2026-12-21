"""Pending tag batch transitions and compensating a journaled ingestion adoption."""

import hashlib
import json
import os
import re
import stat
import tempfile
import time

from . import document_ingestion as ingestion, question_bank, verified_paper
from .batch_files import Halt, check_lock, stop_checkpoint, sync_directory
from .document_models import canonical_sha256

PENDING_KEYS = ('agent_tag_proposal_receipts', 'tag_proposals')
ADOPTION = 'ingestion_tag_adoption'
COMPENSATION = 'ingestion_tag_compensation'
AUDIT_PAGES = 'audit-pages'


def read_batch(path, expected=None):
    raw = path.read_bytes()
    fingerprint = hashlib.sha256(raw).hexdigest()
    if expected is not None and fingerprint != expected:
        raise Halt('tag_receipt_file_changed')
    receipts = json.loads(raw)
    if not isinstance(receipts, list) or not 1 <= len(receipts) <= 500:
        raise Halt('invalid_agent_receipt_batch')
    return receipts, fingerprint


def pending(state):
    return {key: state[key] for key in PENDING_KEYS if key in state}


def pending_digest(state):
    # Include the transition number so a delayed request cannot replay after an undo.
    return canonical_sha256([len(state.get('pending_tag_history', [])), pending(state)])


def check_pending_stage(p):
    p.check_stop()
    p.require_active_actor()
    if (p.state['stage'] not in ('generate_tags', 'watchdog_tags')
            or p.state.get('inflight') or 'adopt_tags' in p.state.get('actions', {})
            or p.state.get('report') or (p.directory/'report.json').exists()):
        raise Halt('tag_pending_transition_unavailable')
    if verified_paper.effective_stage(p.conn, p.state) == verified_paper.TERMINAL_STAGE:
        raise Halt('rolled_back_run_is_final')


def require_editable_pending(p):
    history = p.state.get('tag_source_history', [])
    if history and history[-1]['operation'] == 'apply':
        raise Halt('tag_source_transition_unavailable')


def validate_batch(p, receipts, items, previews, *, complete=True):
    if set(previews) != {'paper', 'answers'}:
        raise Halt('tag_batch_requires_both_sources')
    by_id = {i['id']: i for i in items}
    receipt_map, proposals = {}, {}
    for receipt in receipts:
        if not isinstance(receipt, dict) or not isinstance(receipt.get('binding'), dict):
            raise Halt('invalid_agent_receipt')
        item_id = receipt['binding'].get('item_id')
        if not isinstance(item_id, str) or item_id in receipt_map or item_id not in by_id:
            raise Halt('tag_receipt_item_coverage_changed')
        additions = p.tag_proposals_from_receipt(receipt, by_id[item_id], previews)
        if additions.keys() & proposals.keys():
            raise Halt('tag_receipt_question_coverage_changed')
        receipt_map[item_id] = receipt
        proposals.update(additions)
    if complete and (receipt_map.keys() != by_id.keys() or not proposals):
        raise Halt('tag_receipt_item_coverage_changed')
    return {'agent_tag_proposal_receipts': receipt_map, 'tag_proposals': proposals}


def validate_existing(p, items, previews):
    current = pending(p.state)
    if any(current.values()):
        old = current.get('agent_tag_proposal_receipts', {})
        if validate_batch(p, list(old.values()), items, previews, complete=False) != current:
            raise Halt('stored_tag_receipts_do_not_match_proposals')


def first_submissions(p, receipts):
    """Allow incremental submissions from older callers, with one write per invocation."""
    c, state = p.conn, p.state
    c.execute('begin immediate')
    try:
        check_pending_stage(p)
        require_editable_pending(p)
        if state['stage'] != 'generate_tags':
            raise Halt('agent_tag_proposal_wrong_stage')
        additions = validate_batch(p, receipts, p.validate_inventory(), p.preview_bindings(), complete=False)
        after = {}
        for key, incoming in additions.items():
            stored = state.get(key, {})
            if any(stored[k] != incoming[k] for k in stored.keys() & incoming.keys()):
                raise Halt('agent_tag_proposal_already_received')
            after[key] = {**stored, **incoming}
        if after != pending(state):
            state.update(after)
            state.pop('waiting_agent', None)
            p.check_stop()
            p.save(stop_guard=True)
        accepted = [{'index': index, 'item_id': item_id, 'question_ids': [e['question_id'] for e in receipt['questions']]}
                    for index, (item_id, receipt) in enumerate(additions['agent_tag_proposal_receipts'].items())]
        return {'accepted': accepted, 'rejected': []}
    finally:
        c.rollback()


def invalidate_tag_audits(state):
    reviews = state.get('reviews', {})
    archived = {key: reviews.pop(key) for key in list(reviews) if key.startswith('watchdog_tags-')}
    if archived:
        state.setdefault('rejected_reviews', []).append(archived)
    return state.pop('watchdog_tags_done', [])


def transition(p, expected, receipts=None, file_sha=None, *, publication_sha=None):
    """The runner lock surrounds one state.json replacement. No tag rows are written."""
    c, state = p.conn, p.state
    c.execute('begin immediate')
    try:
        check_pending_stage(p)
        require_editable_pending(p)
        publication_pin = publication_sha
        if state.get('verified_publication') or publication_pin is not None:
            publication_sha, _ = publication_guard(p, publication_pin)
        current = pending_digest(state)
        history = state.get('pending_tag_history', [])
        prior = history[-1] if history else {}
        action = 'replace' if receipts is not None else 'restore'
        if (prior.get('action') == action and prior.get('expected') == expected
                and prior.get('file_sha256') == file_sha and prior.get('result') == current):
            return {'status': 'already_replaced' if receipts is not None else 'already_restored',
                    'pending_sha256': current}
        if current != expected:
            raise Halt('pending_tag_batch_changed')
        items, previews = p.validate_inventory(), p.preview_bindings()
        validate_existing(p, items, previews)
        before = pending(state)
        if receipts is None:
            if prior.get('action') != 'replace' or prior.get('result') != current:
                raise Halt('pending_tag_replacement_missing')
            after = prior['before']
            if any(after.values()) and validate_batch(
                    p, list(after['agent_tag_proposal_receipts'].values()), items, previews, complete=False) != after:
                raise Halt('stored_tag_receipts_do_not_match_proposals')
        else:
            after = validate_batch(p, receipts, items, previews)
            if before == after:
                return {'status': 'unchanged', 'pending_sha256': current}
        # Discard completion credit even for a reason/page-only change. The archived
        # watchdog observations are retained, and never become active on restore.
        prior_done = invalidate_tag_audits(state)
        for key in (*PENDING_KEYS, 'waiting_agent'):
            state.pop(key, None)
        state.update(after, stage='generate_tags')
        record = {'action': action, 'expected': expected, 'before': before, 'file_sha256': file_sha,
                  'invalidated_watchdog_done': prior_done, 'publication_sha256': publication_sha,
                  'actor_id': p.actor['id'], 'at': time.time()}
        state.setdefault('pending_tag_history', []).append(record)
        record['result'] = pending_digest(state)
        p.check_stop()
        p.save(stop_guard=True)
        return {'status': 'replaced' if receipts is not None else 'restored',
                'pending_sha256': record['result'], 'receipts': len(after.get(PENDING_KEYS[0], {})),
                'questions': len(after.get(PENDING_KEYS[1], {}))}
    finally:
        c.rollback()


def publication_guard(p, expected=None):
    """Apply the existing arm journal and exact publication checks without undo."""
    c, state = p.conn, p.state
    loaded = verified_paper._receipt(c, state) if state.get('verified_publication') is True else None
    if not loaded or loaded[2] or state.get('publication') != loaded[0]['result']:
        raise Halt('publication_receipt_or_result_changed')
    journal, fingerprint, _ = loaded
    # The publication journal hash is also the whole-paper undo token.
    fingerprint = canonical_sha256(['ingestion-tags-publication', fingerprint])
    if expected is not None and fingerprint != expected:
        raise Halt('publication_receipt_changed')
    previews = verified_paper._verify_sources(p)
    scope, operation_row = verified_paper._verify_scope(p, journal, previews)
    verified_paper._check_json_references(c, scope, journal['result'], operation_row, tag_only=True)
    return fingerprint, previews


# This publication was reviewed in full. Identify it by the frozen original and
# answer hashes, independent of the run directory and mutable audit checkpoints.
FULL_2023B_SOURCES = {
    'paper': '84df834ab12ad0726d5b09681d00e4cbea3528c4738d07fa9ce16fd77b2d5c51',
    'answers': '4390b99ef7dd2dfc4f7ff5f3d71722857625e35bbe425a7ac7bf8c414acd3741',
}


# Frozen per-item role/page maps for the independently verified 2023B batches.
FULL_2023B_PAGE_MAPS = {
    'a214ddd9a56dbfc8303ca12693405a19df01b5aecc30173bedd93b2311154402',
    'e4035c613cc187dfbb177845c32f7cae1aed4bc4326351c39a45b0ef6ec064ed',
}


def page_map(pages):
    if not isinstance(pages, dict) or set(pages) != {'paper', 'answers'}:
        raise Halt('tag_audit_pages_changed')
    result = {}
    for role, refs in pages.items():
        seen = {}
        if not isinstance(refs, list) or not refs:
            raise Halt('tag_audit_pages_changed')
        for ref in refs:
            if not isinstance(ref, dict):
                raise Halt('tag_audit_pages_changed')
            number, fingerprint = ref.get('page'), ref.get('page_image_sha256')
            if (type(number) is not int or number < 1 or number in seen
                    or not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9a-f]{64}', fingerprint)):
                raise Halt('tag_audit_pages_changed')
            seen[number] = fingerprint
        result[role] = sorted(seen.items())
    return result


def frozen_audit_pages(p):
    candidates = p.state.get('agent_tag_proposal_receipts', {})
    pages = {item_id: page_map(receipt['pages']) for item_id, receipt in candidates.items()}
    if source_hashes(p.state) == FULL_2023B_SOURCES and canonical_sha256(pages) not in FULL_2023B_PAGE_MAPS:
        raise Halt('tag_audit_pages_changed')
    for role in ('paper', 'answers'):
        layout, _ = p.layout(p.state[role+'_task'])
        allowed = {page['page'] for page in layout['pages']}
        if any(number not in allowed for refs in pages.values() for number, _ in refs[role]):
            raise Halt('tag_audit_pages_changed')
    return pages


def audit_page_bytes(path, fingerprint):
    limit = 25*1024*1024
    try:
        if path.resolve() != path:
            raise Halt('tag_audit_page_file_changed')
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise Halt('tag_audit_page_file_changed')
            data = file.read(limit+1)
    except OSError as exc:
        raise Halt('tag_audit_page_file_changed') from exc
    if (len(data) > limit or not data.startswith(b'\x89PNG\r\n\x1a\n')
            or hashlib.sha256(data).hexdigest() != fingerprint):
        raise Halt('tag_audit_page_file_changed')
    return data


def verify_audit_page_files(p, scope):
    root = p.directory/AUDIT_PAGES
    seen = set()
    for pages in scope:
        for role, references in pages.items():
            for number, fingerprint in references:
                key = (role, number, fingerprint)
                if key in seen:
                    continue
                audit_page_bytes(root/role/f'page-{number:02d}.png', fingerprint)
                seen.add(key)


def install_audit_page(p, role, number, image):
    """Install the exact frozen page under the existing runner lock, including for STOP repair."""
    check_lock(p.directory, required=True)
    if p.state['stage'] not in ('generate_tags', 'watchdog_tags', 'adopt_tags'):
        raise Halt('tag_pending_transition_unavailable')
    if role not in ('paper', 'answers'):
        raise Halt('tag_audit_pages_changed')
    pages = frozen_audit_pages(p)
    pins = {fingerprint for refs in pages.values() for page, fingerprint in refs[role] if page == number}
    if len(pins) != 1:
        raise Halt('tag_audit_pages_changed')
    data = audit_page_bytes(image, pins.pop())
    destination = p.directory/AUDIT_PAGES/role/f'page-{number:02d}.png'
    if destination.resolve() != destination:
        raise Halt('tag_audit_page_file_changed')
    destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.page-', delete=False) as staged:
        name = staged.name
        try:
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
            staged.close()
            if destination.resolve() != destination:
                raise Halt('tag_audit_page_file_changed')
            check_lock(p.directory, required=True)
            os.replace(name, destination)
            sync_directory(destination.parent)
        finally:
            if os.path.exists(name):
                os.unlink(name)


def source_hashes(state):
    return {role: info['sha256'] for role, info in state['paper']['files'].items()}


def require_bound_audits(state):
    return (state.get('verified_publication') or state.get('pending_tag_history')
            or source_hashes(state) == FULL_2023B_SOURCES)


def required_audit_ids(p, items, *, require_done=False):
    state = p.state
    published = {item['id']: item['published_question_ids'] for item in items}
    sources = source_hashes(state)
    if state.get('verified_publication'):
        loaded = verified_paper._receipt(p.conn, state)
        if (not loaded or loaded[2] or state.get('publication') != loaded[0]['result']
                or {item['item_id']: item['question_ids'] for item in loaded[0]['result']['published']} != published):
            raise Halt('tag_audit_publication_changed')
        sources = loaded[0]['files']
    questions = [qid for ids in published.values() for qid in ids]
    proposals = state.get('tag_proposals', {})
    if (not questions or len(questions) != len(set(questions)) or any(not ids for ids in published.values())
            or proposals.keys() != set(questions) or any(row.get('question_id') != qid for qid, row in proposals.items())
            or set(state.get('agent_tag_proposal_receipts', {})) != published.keys()):
        raise Halt('tag_audit_publication_changed')
    if sources == FULL_2023B_SOURCES:
        if not state.get('verified_publication') or len(published) != 16 or len(questions) != 21:
            raise Halt('tag_audit_publication_changed')
        expected = set(published)
    else:
        expected = set(p.source_watchdog_sample(items))
    for name in ('sample', 'watchdog_content_done', 'watchdog_tags_done'):
        values = state.get(name, [])
        actual = set(values)
        complete = name != 'watchdog_tags_done' or require_done
        if not expected or len(values) != len(actual) or not actual <= expected or (complete and actual != expected):
            raise Halt('tag_watchdog_sample_changed')
    return expected


def preflight(p, old, new, expected_publication=None):
    """Read-only transaction + runner lock supplied by the CLI."""
    check_pending_stage(p)
    fingerprint, previews = publication_guard(p, expected_publication)
    items = p.validate_inventory()
    current = validate_batch(p, old, items, previews)
    candidate = validate_batch(p, new, items, previews)
    if current != pending(p.state):
        raise Halt('pending_tag_batch_changed')
    if p.repo.active_ontology_version() is None:
        raise Halt('active_tag_ontology_missing')
    sample = required_audit_ids(p, items)
    p.check_stop()
    return {'status': 'ready_for_replacement', 'pending_sha256': pending_digest(p.state),
            'publication_sha256': fingerprint, 'publication_tables': 12, 'sources': len(previews),
            'receipts': len(items), 'questions': len(candidate['tag_proposals']), 'watchdog_sample': len(sample)}


def tag_rows(conn, qid):
    return [dict(row) for row in conn.execute(
        'select * from question_tags where question_id=? order by id', (qid,))]


def snapshot_sha(conn, qid):
    snapshots = conn.execute("""select s.*, b.revision_id as bound_revision, b.child_key as bound_child,
        h.revision_id as corrected_revision, h.child_key as corrected_child
        from question_version_snapshots s
        left join snapshot_content_bindings b on s.id=b.snapshot_id
        left join historical_content_corrections h on s.id=h.snapshot_id and h.state='active'
        where s.question_id=? order by s.id""", (qid,))
    return canonical_sha256([dict(row) for row in snapshots])


def operation_row(c, state, operation, key):
    return c.execute(
        'select request_hash,result_json from content_operation_keys '
        'where school_id=? and actor_id=? and operation=? and request_key=?',
        (state['school_id'], state['actor_id'], operation, key)).fetchone()


def record_operation(p, operation, key, fingerprint, result):
    p.conn.execute(
        'insert into content_operation_keys(school_id,actor_id,operation,request_key,request_hash,result_json) '
        'values(?,?,?,?,?,?)',
        (p.actor['school_id'], p.actor['id'], operation, key, fingerprint, ingestion.canonical_json(result)))


def run_key(state, name):
    return 'pipeline-'+canonical_sha256([state['run_id'], name])[:48]


def adoption_journal(c, state):
    row = operation_row(c, state, ADOPTION, run_key(state, 'adopt_tags'))
    if row is None:
        return None
    record = json.loads(row['result_json'])
    if (record['run_id'] != state['run_id'] or canonical_sha256(record) != row['request_hash']):
        raise Halt('tag_adoption_journal_changed')
    return record


def compensation_row(c, state, qid):
    return operation_row(c, state, COMPENSATION, run_key(state, ['adopt_tags', qid]))



def postimage_matches(c, state, qid, item, *, compensated=False):
    question = c.execute('select version from questions where id=? and school_id=?',
                         (qid, state['school_id'])).fetchone()
    return (question is not None and question['version'] == item['version']
            and question_bank.tag_revision(c, qid) == item['revision'] + compensated
            and tag_rows(c, qid) == item['before' if compensated else 'after'])


def adopt(p, payload, *, require_audits=False):
    from . import ingestion_tag_source

    c = p.conn
    c.execute('begin immediate')
    try:
        p.check_stop()
        p.require_active_actor()
        bound_source = ingestion_tag_source.required(p)
        if bound_source and p.state['stage'] != 'adopt_tags':
            raise Halt('tag_source_wrong_stage')
        record = adoption_journal(c, p.state)
        request_sha = canonical_sha256(payload)
        if record:
            if (request_sha != record['request_sha256'] or any(
                    not postimage_matches(c, p.state, qid, item) for qid, item in record['questions'].items())):
                raise Halt('tag_atomicity_or_concurrent_edit')
            return {'recovered': True, 'adoption_sha256': canonical_sha256(record)}
        matches = p.adoption_matches(payload['entries'])
        if any(matches):
            # Historical runner actions lacked a transaction journal. Preserve their
            # old read-back recovery, but never invent a compensable before-image.
            if all(matches) and p.state.get('actions', {}).get('adopt_tags', {}).get('payload') == payload and 'journal_version' not in payload:
                return {'recovered': True}
            raise Halt('tag_atomicity_or_concurrent_edit')
        if payload.get('pending_sha256'):
            if payload['pending_sha256'] != pending_digest(p.state):
                raise Halt('pending_tag_batch_changed')
            expected = p.state['pending_tag_history'][-1].get('publication_sha256')
            if expected is not None:
                publication_guard(p, expected)
        before = {}
        for entry in payload['entries']:
            qid = entry['question_id']
            question_bank.question(p.repo, p.actor, qid)
            before[qid] = {'version': entry['question_version'], 'revision': entry['expected_revision']+1,
                           'before': tag_rows(c, qid), 'snapshots_sha256': snapshot_sha(c, qid)}
            if payload.get('pending_sha256') and before[qid]['before']:
                raise Halt('manual_tags_preserved')
        if p.repo.active_ontology_version() is None:
            raise Halt('active_tag_ontology_missing')
        scope = []
        if require_audits or bound_source or (p.reviewer is None and 'adopt_tags' in p.state.get('actions', {})):
            seal, scope = p.require_current_tag_audits(p.validate_inventory())
            if bound_source and (not seal or payload.get('source_packet_sha256') != seal):
                raise Halt('tag_source_evidence_changed')
        result = question_bank._save_tags(p.repo, p.actor, payload)
        for qid, item in before.items():
            item['after'] = tag_rows(c, qid)
        record = {'run_id': p.state['run_id'], 'request_sha256': request_sha, 'questions': before}
        if bound_source:
            record['source_packet_sha256'] = seal
        fingerprint = canonical_sha256(record)
        record_operation(p, ADOPTION, p.key('adopt_tags'), fingerprint, record)
        if bound_source:
            ingestion_tag_source.source_files(p)
        checkpoint = stop_checkpoint(p.directory)
        p.check_stop()
        if scope:
            verify_audit_page_files(p, scope)
        if stop_checkpoint(p.directory) != checkpoint:
            raise Halt('watchdog_stop')
        check_lock(p.directory)
        c.commit()
        return {**result, 'adoption_sha256': fingerprint}
    finally:
        c.rollback()


def compensate(p, qids, expected):
    c = p.conn
    if expected is not None:
        c.execute('begin immediate')
    elif not c.in_transaction:
        c.execute('begin')
    try:
        p.check_stop()
        p.require_active_actor()
        if p.state['stage'] not in ('adopt_tags', 'verify', 'complete') or p.state.get('inflight'):
            raise Halt('tag_compensation_unavailable')
        record = adoption_journal(c, p.state)
        if not record:
            raise Halt('tag_adoption_before_image_unavailable')
        if verified_paper.effective_stage(c, p.state) == verified_paper.TERMINAL_STAGE:
            raise Halt('rolled_back_run_is_final')
        items = record['questions']
        token = canonical_sha256(record)
        selected = sorted(qids or items)
        if len(set(selected)) != len(selected) or not set(selected) <= items.keys():
            raise Halt('tag_compensation_selection_invalid')
        approval = canonical_sha256(['tag-compensation-v1', token, selected])
        if expected is not None and expected != approval:
            raise Halt('tag_compensation_selection_changed')
        pending_ids = []
        for qid in selected:
            question_bank.question(p.repo, p.actor, qid)
            item = items[qid]
            previous = compensation_row(c, p.state, qid)
            if previous:
                if previous['request_hash'] != token:
                    raise Halt('tag_compensation_journal_changed')
            if (not postimage_matches(c, p.state, qid, item, compensated=previous is not None)
                    or snapshot_sha(c, qid) != item['snapshots_sha256']):
                raise Halt('tag_compensation_version_or_snapshot_changed')
            if previous is None:
                pending_ids.append(qid)
        p.check_stop()
        if expected is None:
            return {'status': 'preview', 'selected': len(selected), 'pending': len(pending_ids), 'compensation_sha256': approval}
        for qid in pending_ids:
            item = items[qid]
            c.execute('delete from question_tags where question_id=?', (qid,))
            for row in item['before']:
                columns = ','.join('"'+key.replace('"', '""')+'"' for key in row)
                placeholders = ','.join('?' for _ in row)
                c.execute(f'insert into question_tags({columns}) values({placeholders})', tuple(row.values()))
            c.execute('update question_tag_revisions set revision=revision+1 where question_id=?', (qid,))
            if (not postimage_matches(c, p.state, qid, item, compensated=True)
                    or snapshot_sha(c, qid) != item['snapshots_sha256']):
                raise Halt('tag_compensation_readback_changed')
            outcome = {'question_id': qid, 'revision': item['revision']+1}
            p.repo.audit(p.actor['id'], 'ingestion_question_tags_compensated', 'question', qid,
                         {**outcome, 'adoption_sha256': token})
            record_operation(p, COMPENSATION, p.key(['adopt_tags', qid]), token, outcome)
        p.check_stop()
        c.commit()
        return {'status': 'compensated' if pending_ids else 'already_compensated',
                'selected': len(selected), 'restored': len(pending_ids), 'compensation_sha256': approval}
    finally:
        c.rollback()


def check_adopted_tags(c, state):
    """The service watchdog verifies the effective per-question tag state."""
    record = adoption_journal(c, state)
    if record is None:
        if state.get('actions', {}).get('adopt_tags', {}).get('payload', {}).get('journal_version'):
            raise Halt('tag_adoption_journal_missing')
        return None
    token = canonical_sha256(record)
    restored = 0
    for qid, item in record['questions'].items():
        previous = compensation_row(c, state, qid)
        if previous is not None and previous['request_hash'] != token:
            raise Halt('tag_compensation_journal_changed')
        if not postimage_matches(c, state, qid, item, compensated=previous is not None):
            raise Halt('published_tags_drift:'+qid)
        restored += previous is not None
    return restored
