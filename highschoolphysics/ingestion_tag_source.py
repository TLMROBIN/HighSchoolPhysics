"""One source-only correction for the verified 2023B Q3 tag audit."""

from contextlib import contextmanager
import hashlib
import json
import re
import time

from . import ingestion_tags
from .batch_files import Halt
from .document_models import canonical_sha256

LAYOUT_SHA = 'd1a6df5694fb2de3712f80672257ff8b61645387dc9238d0a3b5cae9b99b6622'
PAGE = (2, '74948f12f391d6e18ff7e79ee4922690823271370189ed80b66bdcccd8a45575')
BLOCK_IDS = ('p2-b0016', 'p2-b0017', 'p2-b0018', 'p2-b0019')
HISTORY = 'tag_source_history'
ANSWER = 'C'


def required(pipeline):
    return bool(pipeline.state.get(HISTORY)) or (
        ingestion_tags.source_hashes(pipeline.state) == ingestion_tags.FULL_2023B_SOURCES)


@contextmanager
def snapshot(pipeline):
    """Reuse the adoption transaction, or hold one read snapshot for the caller."""
    conn = pipeline.conn
    owned = not conn.in_transaction
    if owned:
        conn.execute('begin')
    try:
        yield
    finally:
        if owned:
            conn.rollback()


def q3_source(layout):
    blocks = layout['blocks']
    starts = [i for i, block in enumerate(blocks) if block['page'] == PAGE[0]
              and re.match(r'^\s*3\s*[.．、]\s*2022', block['markdown'])]
    if len(starts) != 1:
        raise Halt('tag_source_ambiguous')
    start = starts[0]
    excerpt = blocks[start:start+len(BLOCK_IDS)]
    following = blocks[start+len(BLOCK_IDS):start+len(BLOCK_IDS)+1]
    if (tuple(block['id'] for block in excerpt) != BLOCK_IDS
            or any(sum(block['id'] == bid for block in blocks) != 1 for bid in BLOCK_IDS)
            or any(block['page'] != PAGE[0] or block['source_locator']['pdf_page'] != PAGE[0]
                   for block in excerpt)
            or not following or following[0]['page'] != PAGE[0]
            or not re.match(r'^\s*4\s*[.．、]', following[0]['markdown'])):
        raise Halt('tag_source_evidence_changed')
    markdown = '\n\n'.join(block['markdown'] for block in excerpt)
    if ('伽马射线' not in markdown or '质能方程' not in markdown or '故选 C' not in markdown
            or any(block.get('asset_ids') for block in excerpt)):
        raise Halt('tag_source_evidence_changed')
    return {'markdown': markdown, 'source_spans': [
        {'block_id': block['id'], 'start': 0, 'end': len(block['markdown']),
         'source_locator': {**block['source_locator'], 'role': 'answers'}}
        for block in excerpt], 'asset_refs': []}


def source_files(pipeline):
    # The PDF/preview pair is separately verified by publication_guard.
    layout, _ = pipeline.layout(pipeline.state['answers_task'])
    source = q3_source(layout)
    if (layout['source_sha256'] != ingestion_tags.source_hashes(pipeline.state)['answers']
            or canonical_sha256(layout) != LAYOUT_SHA):
        raise Halt('tag_source_evidence_changed')
    ingestion_tags.verify_audit_page_files(pipeline, [{'answers': [PAGE]}])
    pipeline.check_stop()
    return source


def evidence(pipeline, publication_sha, items=None):
    """Rebuild the full legacy packet, including already reviewed entries."""
    pipeline.check_stop()
    state = pipeline.state
    publication_sha, previews = ingestion_tags.publication_guard(pipeline, publication_sha)
    items = pipeline.validate_inventory() if items is None else items
    ids = ingestion_tags.required_audit_ids(pipeline, items)
    pages = ingestion_tags.frozen_audit_pages(pipeline)
    entries = []
    subjects = []
    for item in items:
        if item['id'] not in ids:
            continue
        packet, _ = pipeline.watchdog_packet(item, True)
        entry = {'binding': pipeline.audit_binding(item, previews, stage='watchdog_tags'), 'packet': packet}
        entries.append(entry)
        if item['document']['number'] == '3':
            subjects.append(entry)
    if len(subjects) != 1:
        raise Halt('tag_source_ambiguous')
    subject = subjects[0]
    if (subject['packet']['document']['answer_md'] != ANSWER
            or PAGE not in pages[subject['binding']['item_id']]['answers']):
        raise Halt('tag_source_evidence_changed')
    source = source_files(pipeline)
    original = {'stage': 'watchdog_tags', 'source_files': state['paper']['files'],
                'previews': previews, 'items': entries}
    packet_sha = hashlib.sha256(json.dumps(
        original, ensure_ascii=False, indent=2, allow_nan=False).encode()).hexdigest()
    subject['packet']['answer_source'] = source
    anchor = canonical_sha256(['2023b-q3-source-v1', publication_sha, packet_sha,
                              ingestion_tags.pending_digest(state), LAYOUT_SHA, PAGE, source])
    return original, packet_sha, anchor


def transition_token(operation, anchor, history):
    return canonical_sha256([operation, anchor, len(history), history[-1] if history else {}])


def review_packet(pipeline, items=None):
    if not required(pipeline):
        return None
    pipeline.check_stop()
    if pipeline.state['stage'] not in ('watchdog_tags', 'adopt_tags'):
        raise Halt('tag_source_wrong_stage')
    history = pipeline.state.get(HISTORY, [])
    last = history[-1] if history else {}
    if last.get('operation') != 'apply':
        raise Halt('tag_source_required')
    if not last.get('publication_sha256'):
        raise Halt('tag_source_evidence_changed')
    packet, _, anchor = evidence(pipeline, last['publication_sha256'], items)
    if (anchor != last['anchor'] or last.get('request') != transition_token('apply', anchor, history[:-1])):
        raise Halt('tag_source_evidence_changed')
    seal = canonical_sha256([anchor, len(history), packet])
    for entry in packet['items']:
        entry['binding']['source_packet_sha256'] = seal
        entry['packet']['source_packet_sha256'] = seal
    return packet


def change(pipeline, operation, publication_sha, packet_sha, expected):
    pipeline.check_stop()
    ingestion_tags.check_pending_stage(pipeline)
    state = pipeline.state
    if not required(pipeline) or state['stage'] != 'watchdog_tags':
        raise Halt('tag_source_wrong_stage')
    packet, actual, anchor = evidence(pipeline, publication_sha)
    if packet_sha != actual:
        raise Halt('tag_source_packet_changed')
    ingestion_tags.validate_existing(pipeline, pipeline.validate_inventory(), packet['previews'])
    history = state.get(HISTORY, [])
    last = history[-1] if history else {}
    active = last.get('operation') == 'apply'
    if (last and last.get('request') != transition_token(last['operation'], last['anchor'], history[:-1])
            or active and last['anchor'] != anchor):
        raise Halt('tag_source_evidence_changed')
    if (expected is not None and last.get('operation') == operation
            and last.get('request') == expected and last.get('anchor') == anchor):
        return {'status': 'already_applied' if active else 'already_restored', 'generation': len(history)}
    if active == (operation == 'apply'):
        raise Halt('tag_source_transition_unavailable')
    token = transition_token(operation, anchor, history)
    if expected is None:
        return {'status': 'preview', 'correction_sha256': token, 'generation': len(history),
                'packet_sha256': actual, 'reviews': len(packet['items'])}
    if expected != token:
        raise Halt('tag_source_correction_changed')
    prior_done = ingestion_tags.invalidate_tag_audits(state)
    state[HISTORY] = [*history, {'operation': operation, 'request': token, 'anchor': anchor,
                                'publication_sha256': publication_sha, 'actor_id': pipeline.actor['id'],
                                'at': time.time(), 'invalidated_watchdog_done': prior_done}]
    state['waiting_agent'] = {'stage': 'watchdog_tags',
                              'item_ids': [entry['binding']['item_id'] for entry in packet['items']]}
    pipeline.save(stop_guard=True, final_check=lambda: source_files(pipeline))
    return {'status': 'applied' if operation == 'apply' else 'restored', 'generation': len(history)+1}
