"""Fixed, restartable paper ingestion. No LLM is allowed to choose the next step.

Run on the deployment host as the service owner; uses the same domain operations
as the HTTP UI. State/evidence live outside the application DB. A separate
watchdog process checks source integrity, stalling and publication drift.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import posixpath
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
import xml.etree.ElementTree as ET
import zipfile

from . import document_ingestion as ingestion, ingestion_tag_source, ingestion_tags, question_bank, verified_paper
from .batch_files import (
    BatchArgumentParser, Halt, RESUME_BEFORE, RESUME_RECORD, RESUME_STATE_LIMIT, RESUME_STOP, RESUME_STOP_LIMIT,
    atomic_json, check_lock, digest_file,
    emit_json, entry, failure_code, inode_id, locked, observe_lock, require_same_entry, resume_archive_sha, resume_matches, resume_record, stopped,
    structured_cli, sync_directory,
)
from .db import connect
from .document_models import canonical_sha256, validate_question_document, ASSET_URI_RE
from .repository import PhysicsRepository
from .errors import DomainError

VERSION = 1
AGENT_WAIT_STAGES = {'review_paper', 'review_answers', 'watchdog_content', 'generate_tags', 'watchdog_tags'}
STAGES = ('upload_paper', 'wait_paper', 'review_paper', 'confirm_paper',
          'upload_answers', 'wait_answers', 'attach_answers', 'review_answers',
          'watchdog_content', 'publish', 'generate_tags', 'watchdog_tags', 'adopt_tags', 'verify', 'complete')
W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
ROLE_RE = re.compile(r'[（(](原卷版|空白卷|解析版|解析卷)[）)]')


class WaitingAgent(RuntimeError):
    def __init__(self, item_ids):
        self.item_ids = item_ids


def paper_content_sha256(document):
    """Fingerprint paper-bound content, excluding child kind fixed by a source-bound answer review."""
    content = {key: document.get(key) for key in ('number', 'kind', 'stem_md', 'options', 'asset_refs')}
    # A visually verified answer receipt may correct a child's response kind (for
    # example, a mixed choice-and-fill child). The answer receipt binds that change
    # to the original paper and answers; it must not invalidate the paper's separate
    # formula-conversion receipt.
    content['children'] = [{key: child.get(key) for key in ('key', 'label', 'stem_md', 'options')}
                           for child in document.get('children', [])]
    content.pop('asset_refs', None)
    return canonical_sha256(content)


def source_numbers(path):
    """Independent raw OOXML preflight; never invent invisible auto-numbering."""
    if Path(path).suffix.lower() != '.docx':
        return []
    from .document_store import sniff_document
    sniff_document(path, Path(path).name)
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read('word/document.xml'))
    numbers = []
    for paragraph in root.iter(W+'p'):
        text = ''.join(t.text or '' for t in paragraph.iter(W+'t'))
        match = re.match(r'^\s*(\d{1,3})(?:[．、]|\.(?!\d)|\.(?=[ \t]*20\d{2}年))', text)
        if match:
            numbers.append(match[1])
    if len(numbers) != len(set(numbers)):
        return []
    return numbers


def raw_question_xml(path, number):
    """Independent source text/math structure, not the parser's rewritten Markdown.

    Exam instructions often contain numbered paragraphs (for example, "2. 考生回答选择题").
    Select the longest consecutive top-level question-number run first so those preamble numbers
    cannot shadow the actual question with the same number.
    """
    if Path(path).suffix.lower() != '.docx':
        return None
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read('word/document.xml'))
    body = root.find(W+'body')
    numbered = []
    for index, node in enumerate(body):
        text = ''.join(t.text or '' for t in node.iter(W+'t'))
        match = re.match(r'^\s*(\d{1,3})(?:[．、]|\.(?!\d)|\.(?=[ \t]*20\d{2}年))', text)
        if match:
            numbered.append((index, match[1]))
    runs = []
    current = []
    for entry in numbered:
        if current and int(entry[1]) != int(current[-1][1]) + 1:
            runs.append(current)
            current = []
        current.append(entry)
    if current:
        runs.append(current)
    question_run = max(runs, key=lambda run: (len(run), run[0][0]), default=[])
    target_index = next((i for i, (_, n) in enumerate(question_run) if n == str(number)), None)
    if target_index is None:
        return None
    start = question_run[target_index][0]
    end = question_run[target_index + 1][0] if target_index + 1 < len(question_run) else len(body)
    selected = []
    for node in list(body)[start:end]:
        text = ''.join(t.text or '' for t in node.iter(W+'t'))
        # Keep original math, text, scripts and image relation identifiers;
        # drop Word styling/positioning noise, never truncate mathematical data.
        selected.append({'text': text,
            'math_xml': [ET.tostring(n, encoding='unicode') for n in node.iter('{http://schemas.openxmlformats.org/officeDocument/2006/math}oMath')],
            'scripts': [ET.tostring(n, encoding='unicode') for n in node.iter(W+'vertAlign')],
            'embedded_objects': sum(1 for n in node.iter(W+'object'))})
    return selected or None


def inventory(roots):
    groups = {}
    ignored = []
    for root in roots:
        for path in sorted(Path(root).rglob('*')):
            if not path.is_file() or path.name.startswith('~$'):
                continue
            if path.suffix.lower() not in ('.docx', '.doc', '.pdf'):
                ignored.append(str(path)); continue
            match = ROLE_RE.search(path.stem)
            if not match:
                ignored.append(str(path)); continue
            key = str(path.parent.resolve())+'/'+ROLE_RE.sub('', path.stem)
            role = 'paper' if match[1] in ('原卷版', '空白卷') else 'answers'
            groups.setdefault(key, {}).setdefault(role, []).append(path.resolve())
    result = []
    for key, roles in sorted(groups.items()):
        entry = {'title': Path(key).name, 'files': {}, 'issues': []}
        for role in ('paper', 'answers'):
            choices = roles.get(role, [])
            if len(choices) != 1:
                entry['issues'].append(role+'_missing_or_ambiguous'); continue
            path = choices[0]
            entry['files'][role] = {'path': str(path), 'sha256': digest_file(path)}
        if 'paper' in entry['files']:
            entry['expected_numbers'] = source_numbers(entry['files']['paper']['path'])
            if not entry['expected_numbers']:
                entry['issues'].append('question_numbers_need_explicit_manifest')
        entry['partial'] = bool(re.search(r'部分|\d[-—–]\d|\d、\d', entry['title']))
        result.append(entry)
    return {'version': VERSION, 'papers': result, 'ignored': ignored}


def apply_patches(document, result, stage, allow_option_structure_change=False,
                  allow_source_verified_kind_change=False,
                  allow_source_verified_asset_change=False,
                  allow_source_verified_span_cleanup=False, omitted_child_keys=None):
    """Validate model output before touching the DB. Structure and evidence are immutable."""
    if result.get('verdict') != 'pass' or not isinstance(result.get('reason'), str) or len(result['reason'].strip()) < 8:
        raise Halt('review_blocked: '+str(result.get('reason', 'invalid review verdict')))
    checks = result.get('checks')
    required = ('number', 'stem', 'options', 'formulas', 'children') if stage == 'paper' else ('answer',)
    if not isinstance(checks, dict) or any(checks.get(key) is not True for key in required):
        raise Halt('review_checks_incomplete')
    patches = result.get('patches', [])
    if not isinstance(patches, list) or len(patches) > 40:
        raise Halt('invalid_patch_list')
    out = copy.deepcopy(document)
    omitted_child_keys = list(omitted_child_keys or [])
    if omitted_child_keys:
        if stage != 'paper' or len(out.get('children', [])) < 2:
            raise Halt('child_omission_requires_multi_part_paper_review')
        keys = [child.get('key') for child in out['children']]
        if (len(set(omitted_child_keys)) != len(omitted_child_keys)
                or any(key not in keys for key in omitted_child_keys)
                or len(omitted_child_keys) >= len(keys)):
            raise Halt('invalid_omitted_child_keys')
        out['children'] = [child for child in out['children'] if child['key'] not in omitted_child_keys]
    allowed = {'stem_md', 'options'} if stage == 'paper' else {'answer_md', 'analysis_md'}
    if allow_source_verified_kind_change:
        allowed.add('kind')
    if allow_source_verified_asset_change:
        allowed.add('asset_refs')
    if allow_source_verified_span_cleanup and stage == 'paper':
        allowed.add('source_spans')
    for patch in patches:
        if not isinstance(patch, dict) or set(patch) != {'target', 'field', 'value'} or patch['field'] not in allowed:
            raise Halt('patch_outside_stage')
        target = out if patch['target'] == 'parent' else next((c for c in out['children'] if c['key'] == patch['target']), None)
        if target is None:
            raise Halt('unknown_patch_target')
        value = patch['value']
        if patch['field'] == 'kind':
            if (not allow_source_verified_kind_change
                    or value not in {'single_choice', 'multiple_choice', 'fill', 'short_answer', 'structured', 'experiment'}):
                raise Halt('kind_change_requires_source_verified_receipt')
        elif patch['field'] == 'asset_refs':
            if (not allow_source_verified_asset_change or not isinstance(value, list)
                    or any(not isinstance(asset, str) or not re.fullmatch(r'asset_[a-f0-9]{32}', asset) for asset in value)
                    or len(set(value)) != len(value)):
                raise Halt('asset_change_requires_source_verified_receipt')
        elif patch['field'] == 'options':
            if not isinstance(value, list):
                raise Halt('invalid_options')
            if allow_option_structure_change:
                keys = [x.get('key') for x in value if isinstance(x, dict)]
                expected_keys = list('ABCDEFGH')[:len(value)]
                if (len(value) < 2 or len(keys) != len(value) or keys != expected_keys
                        or any(not isinstance(x.get('markdown'), str) or not x['markdown'].strip()
                               for x in value)):
                    raise Halt('invalid_source_verified_option_structure')
            elif ([x.get('key') for x in value if isinstance(x, dict)] !=
                  [x['key'] for x in target.get('options', [])] or
                  len(value) != len(target.get('options', []))):
                raise Halt('option_structure_changed')
        elif patch['field'] == 'source_spans':
            if not allow_source_verified_span_cleanup or not isinstance(value, list):
                raise Halt('source_span_change_not_enabled')
            old_spans = target.get('source_spans', [])
            if (any(not isinstance(span, dict) for span in value)
                    or len({span.get('block_id') for span in value}) != len(value)):
                raise Halt('invalid_source_span_cleanup')
            old_paper = [span for span in old_spans
                         if span.get('source_locator', {}).get('role') != 'answers']
            new_paper = [span for span in value
                         if span.get('source_locator', {}).get('role') != 'answers']
            old_answers = [span for span in old_spans
                           if span.get('source_locator', {}).get('role') == 'answers']
            new_answers = [span for span in value
                           if span.get('source_locator', {}).get('role') == 'answers']
            if (not new_paper or old_paper[:len(new_paper)] != new_paper
                    or old_answers != new_answers or len(new_paper) >= len(old_paper)):
                raise Halt('source_span_cleanup_must_remove_only_trailing_paper_spans')
        elif not isinstance(value, str) or len(value) > 100000:
            raise Halt('invalid_patch_text')
        target[patch['field']] = value
    # No new, moved or removed unique figure references via prose edits.
    def refs(value):
        return sorted(set(ASSET_URI_RE.findall(json.dumps(value, ensure_ascii=False))))
    changed_asset_refs = set(out.get('asset_refs', [])) ^ set(document.get('asset_refs', []))
    if refs(out) != refs(document) and not (
            allow_source_verified_asset_change and 1 <= len(changed_asset_refs) <= 4):
        raise Halt('figure_references_changed')
    if allow_source_verified_asset_change and changed_asset_refs:
        used = set(ASSET_URI_RE.findall(json.dumps(out, ensure_ascii=False)))
        if used != set(out.get('asset_refs', [])):
            raise Halt('source_verified_asset_refs_must_match_document')
    if stage == 'answers':
        units = out['children'] or [out]
        if any(not u.get('answer_md', '').strip() for u in units):
            raise Halt('child_answer_missing')
        for unit in [out]+out['children']:
            if unit.get('answer_md', '').strip():
                unit['answer_state'] = 'verified'
    if stage == 'answers':
        from .choice_answers import prepare_answers
        out = prepare_answers(out)
        if any(u.get('answer_state') != 'verified' for u in (out['children'] or [out])):
            raise Halt('answer_key_not_unambiguous')
    return validate_question_document(out)


def sample_ids(items, seed, rate=0.2):
    """Always include ends, all risk/figure/multi-part items, and a frozen hash sample."""
    if not items:
        raise Halt('empty_paper')
    chosen = {items[0]['id'], items[-1]['id']}
    for item in items:
        d = item['document']
        if d.get('issues') or d.get('asset_refs') or d.get('children') or '$' in json.dumps(d, ensure_ascii=False):
            chosen.add(item['id'])
    ranked = sorted(items, key=lambda i: hashlib.sha256((seed+i['id']).encode()).hexdigest())
    chosen.update(i['id'] for i in ranked[:max(1, math.ceil(len(items)*rate))])
    return [i['id'] for i in items if i['id'] in chosen]


class Pipeline:
    def __init__(self, directory, reviewer=None, *, read_only=False, expected_db=None):
        check_lock(directory)
        self.directory = Path(directory).resolve()
        check_lock(self.directory)
        self.path = self.directory/'state.json'
        self.state = json.loads(self.path.read_text())
        if self.state['version'] != VERSION:
            raise Halt('workflow_version_changed')
        db_path = Path(self.state['db']).resolve()
        if expected_db is not None and db_path != Path(expected_db).resolve():
            raise Halt('run_database_changed')
        if not db_path.is_file():
            raise Halt('database_missing')
        self.conn = read_only_db(db_path) if read_only else connect(db_path)
        self.repo = PhysicsRepository(self.conn)
        try:
            self.require_active_actor()
            self.reviewer = reviewer
            self.store = ingestion._store_for_db(db_path, create=not read_only)
        except BaseException:
            self.conn.close()
            raise

    def require_active_actor(self):
        actor = self.repo._require_question_bank_actor(self.state['actor_id'])
        question_bank.staff(actor)
        if actor['school_id'] != self.state['school_id']:
            raise Halt('actor_school_changed')
        self.actor = actor

    def close(self):
        self.conn.close()

    def save(self, *, stop_guard=False, final_check=None):
        self.state['updated_at'] = time.time()

        def guard():
            if final_check is not None:
                final_check()
            if stop_guard:
                self.check_stop()
            else:
                check_lock(self.directory)

        atomic_json(self.path, self.state, before_replace=guard)

    def check_stop(self):
        check_lock(self.directory)
        if stopped(self.directory):
            raise Halt('watchdog_stop')
        for info in self.state['paper']['files'].values():
            if digest_file(info['path']) != info['sha256']:
                raise Halt('source_file_changed')
        check_lock(self.directory)
        if stopped(self.directory):
            raise Halt('watchdog_stop')

    def halt(self, reason):
        check_lock(self.directory)
        if stopped(self.directory):
            return
        atomic_json(self.directory/'STOP.json', {'reason': reason, 'at': time.time(), 'stage': self.state['stage']},
                    exclusive=True, before_replace=lambda: check_lock(self.directory))

    def key(self, name):
        return ingestion_tags.run_key(self.state, name)

    def operation(self, name, payload, fn):
        """Persist exact request BEFORE mutation; replay the same request after a crash."""
        self.check_stop()
        actions = self.state.setdefault('actions', {})
        if name not in actions:
            actions[name] = {'payload': payload}
            self.save()
        action = actions[name]
        if 'result' not in action:
            self.check_stop()
            action['result'] = fn(action['payload'])
            self.save()
        return action['result']

    def call_model(self, purpose, packet, key):
        cache = self.state.setdefault('reviews', {})
        fingerprint = canonical_sha256([purpose, packet])
        if self.reviewer is None and not cache.get(key, {}).get('agent_receipt'):
            raise WaitingAgent([packet['item_id']])
        if key in cache and cache[key]['fingerprint'] != fingerprint:
            raise Halt('review_evidence_changed: '+key)
        if key not in cache:
            self.state['inflight'] = {'key': key, 'at': time.time()}
            self.save()
            result = self.reviewer(self.repo, self.actor, purpose, packet,
                                   self.state.get('vision_provider_id') if purpose == 'visual' else (self.state.get('review_provider_id') if purpose.startswith('watchdog') else None))
            self.check_stop()
            cache[key] = {'fingerprint': fingerprint, 'result': result}
            self.state.pop('inflight', None)
            self.save()
        return cache[key]['result']

    def items(self):
        return ingestion.get_task_items(self.conn, self.actor, self.state['paper_task'], limit=500)

    def layout(self, task_id):
        task = ingestion.get_task(self.conn, self.actor, task_id)
        row = self.conn.execute('select layout_key,manifest_key from document_conversions where id=?', (task['conversion_id'],)).fetchone()
        if row is None:
            raise Halt('conversion_missing')
        return json.loads(self.store.read(row['layout_key'], max_bytes=100*1024*1024)), json.loads(self.store.read(row['manifest_key'], max_bytes=100*1024*1024))

    def packet(self, item, include_answers=False):
        layout, manifest = self.layout(self.state['paper_task'])
        spans = item['document']['source_spans']
        ids = {s['block_id'] for s in spans}
        blocks = [b for b in layout['blocks'] if b['id'] in ids]
        if not blocks:
            raise Halt('source_blocks_missing')
        result = {'item_id': item['id'], 'source': blocks, 'document': item['document'],
                  'issues': [{'id': canonical_sha256(i)[:20], 'issue': i} for i in item['document']['issues']],
                  'conversion_issues': [issue for issue in manifest.get('issues', []) if issue.get('field') in ids or issue.get('field') in (None, 'source', 'document')],
                  'visual_evidence_available': False}
        omission = self.state.get('child_omissions', {}).get(item['id'])
        if omission:
            result['source_verified_child_omissions'] = omission
        result['original_ooxml'] = raw_question_xml(self.state['paper']['files']['paper']['path'], item['document']['number'])
        if include_answers:
            result['answer_original_ooxml'] = raw_question_xml(self.state['paper']['files']['answers']['path'], item['document']['number'])
            groups = ingestion._answer_groups(self.conn, self.actor, self.state['answers_task'], self.state['db'])
            group = ingestion._select_answer_candidate(groups.get(item['document']['number'], []), item['document'])
            if group is None:
                raise Halt('answer_source_not_unique')
            result['answer_source'] = group
        return result

    def upload(self, role):
        info = self.state['paper']['files'][role]
        path = Path(info['path'])
        if digest_file(path) != info['sha256']:
            raise Halt('source_file_changed')
        payload = {'name': path.name, 'size': path.stat().st_size, 'sha256': info['sha256'],
                   'title': self.state['paper']['title'], 'role': role, 'request_key': self.key('upload-'+role),
                   'import_mode': 'paper', 'tagging_policy': 'question_bank'}
        if role == 'answers':
            payload['original_paper_id'] = ingestion.get_task(self.conn, self.actor, self.state['paper_task'])['original_paper_id']
        upload = ingestion.create_upload(self.conn, self.actor, payload, self.state['db'])
        if upload['state'] == 'uploading':
            received = set(upload['received_parts'])
            with path.open('rb') as stream:
                for index in range(upload['total_parts']):
                    chunk = stream.read(upload['chunk_size'])
                    if index in received:
                        continue
                    self.check_stop()
                    ingestion.store_upload_part(self.conn, self.actor, upload['upload_id'], {
                        'index': index, 'sha256': hashlib.sha256(chunk).hexdigest(),
                        'data_base64': base64.b64encode(chunk).decode()}, self.state['db'])
        return ingestion.complete_upload(self.conn, self.actor, upload['upload_id'], self.state['db'])['task_id']

    def blank_original_preamble_asset(self, task, asset_id):
        """Only ignore a visually blank asset when its original DOCX pixels match."""
        from PIL import Image
        row = self.conn.execute("""select a.storage_key,a.sha256,r.source_locator_json from document_assets a
            join conversion_asset_refs r on r.asset_id=a.id where r.conversion_id=? and a.id=? and a.school_id=?""",
            (task['conversion_id'], asset_id, self.actor['school_id'])).fetchall()
        if len(row) != 1:
            return False
        locator = json.loads(row[0]['source_locator_json'])
        relid = locator.get('relationship_id')
        path = self.state['paper']['files']['paper']['path']
        if not relid or Path(path).suffix.lower() != '.docx':
            return False
        with zipfile.ZipFile(path) as archive:
            rels = ET.fromstring(archive.read('word/_rels/document.xml.rels'))
            matches = [x for x in rels if x.get('Id') == relid and x.get('TargetMode') != 'External']
            if len(matches) != 1 or not matches[0].get('Type', '').endswith('/image'):
                return False
            target = posixpath.normpath('word/'+matches[0].get('Target', ''))
            if not target.startswith('word/media/') or not target.lower().endswith('.png'):
                return False
            raw = archive.read(target)
        original = Image.open(io.BytesIO(raw)).convert('RGBA')
        converted = Image.open(io.BytesIO(self.store.read(row[0]['storage_key'],row[0]['sha256'],max_bytes=25*1024*1024))).convert('RGBA')
        if original.size != converted.size or original.tobytes() != converted.tobytes():
            return False
        ranges = original.getextrema()
        if any(low < 254 for low,high in ranges[:3]) or ranges[3] != (255,255):
            return False
        evidence = {'asset_id':asset_id,'asset_sha256':row[0]['sha256'],
                    'original_sha256':hashlib.sha256(raw).hexdigest(),'original_part':target,
                    'rgba_extrema':ranges,'reason':'原卷标题段落的源图与转换图像素一致且全白'}
        self.state.setdefault('blank_preamble_evidence', {})[asset_id] = evidence
        return True

    def preamble_figure_binding(self, task, block, first_block, assigned, page):
        source = self.state['paper']['files']['paper']
        locator = block.get('source_locator', {})
        if (block['id'] in assigned or not block.get('asset_ids')
                or block.get('type') != 'paragraph' or locator.get('kind') != 'word'
                or locator.get('part') != 'word/document.xml'
                or Path(source['path']).suffix.lower() != '.docx'):
            raise Halt('preamble_figure_scope_invalid')
        if block is first_block:
            if locator.get('paragraph_index') != 1 or page != 1:
                raise Halt('preamble_figure_scope_invalid')
        else:
            first_review = self.state.get('preamble_figure_reviews', {}).get(first_block['id'], {})
            first_title = ASSET_URI_RE.sub('', first_block.get('markdown', '')).strip()
            title = ASSET_URI_RE.sub('', block.get('markdown', '')).strip()
            if (page < 2 or not first_title or title != first_title
                    or not set(block['asset_ids']).issubset(first_review.get('receipt', {}).get('assets', {}))):
                raise Halt('preamble_figure_scope_invalid')
        conversion = self.conn.execute('select layout_key from document_conversions where id=?',
                                       (task['conversion_id'],)).fetchone()
        preview = self.store.read(str(Path(conversion['layout_key']).parent/'preview.pdf'),
                                  max_bytes=100*1024*1024)
        assets = {}
        for asset_id in block['asset_ids']:
            rows = self.conn.execute("""select a.storage_key, a.sha256, r.asset_role
                from document_assets a join conversion_asset_refs r on r.asset_id=a.id
                where r.conversion_id=? and a.id=? and a.school_id=?""",
                (task['conversion_id'], asset_id, self.actor['school_id'])).fetchall()
            if not rows or any(row['asset_role'] != 'figure' for row in rows):
                raise Halt('preamble_asset_is_not_source_figure')
            self.store.read(rows[0]['storage_key'], rows[0]['sha256'], max_bytes=25*1024*1024)
            assets[asset_id] = rows[0]['sha256']
        return {'paper_sha256': source['sha256'], 'preview_sha256': hashlib.sha256(preview).hexdigest(),
                'conversion_id': task['conversion_id'], 'block_id': block['id'],
                'block_sha256': canonical_sha256(block), 'assets': assets}

    def accept_agent_preamble_review(self, receipt):
        """Record a visual decision about every image in an unassigned DOCX title block."""
        self.check_stop()
        if self.state['stage'] != 'review_paper':
            raise Halt('paper_review_stage_required')
        if (not isinstance(receipt, dict) or not isinstance(receipt.get('reviewer'), str)
                or not receipt['reviewer'].strip() or not isinstance(receipt.get('note'), str)
                or len(receipt['note'].strip()) < 20):
            raise Halt('visual_evidence_note_required')
        if (not isinstance(receipt.get('page_image_sha256'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', receipt['page_image_sha256'])
                or type(receipt.get('page')) is not int):
            raise Halt('visual_page_image_hash_required')
        layout, _ = self.layout(self.state['paper_task'])
        blocks = layout['blocks']
        block = next((entry for entry in blocks if entry['id'] == receipt.get('block_id')), None)
        if block is None:
            raise Halt('preamble_figure_scope_invalid')
        assigned = {span['block_id'] for entry in self.items()
                    for span in entry['document']['source_spans']}
        assigned.update(span['block_id'] for entry in self.state.get('deferred_items', {}).values()
                        for span in entry['source_spans'])
        task = ingestion.get_task(self.conn, self.actor, self.state['paper_task'])
        expected = self.preamble_figure_binding(task, block, blocks[0], assigned, receipt['page'])
        if any(receipt.get(key) != value for key, value in expected.items()):
            raise Halt('preamble_visual_receipt_evidence_mismatch')
        reviews = self.state.setdefault('preamble_figure_reviews', {})
        prior = reviews.get(block['id'])
        if prior and prior['receipt'] != receipt:
            raise Halt('visual_receipt_changed')
        if not prior:
            self.check_stop()
            reviews[block['id']] = {'receipt': receipt, 'actor_id': self.actor['id'], 'at': time.time()}
            self.save()
        return reviews[block['id']]

    def blocked_content_reviews(self, item_id):
        review_key = 'watchdog_content-'+item_id
        reviews = [*self.state.get('rejected_reviews', []), self.state.get('reviews', {})]
        for review in reversed(reviews):
            for key, entry in review.items():
                if ((key == review_key or key.startswith(review_key+'-'))
                        and entry['result'].get('verdict') == 'blocked'):
                    yield key, entry, entry.get('agent_receipt')
        for receipt in reversed(self.state.get('blocked_agent_audits', [])):
            binding = receipt.get('binding', {})
            if (binding.get('stage') == 'watchdog_content' and binding.get('item_id') == item_id
                    and receipt.get('verdict') == 'blocked'):
                yield review_key+'-agent', receipt, receipt

    def defer_item(self, item_id, reason):
        """Keep an incomplete source item for later without publishing it."""
        initial_stage = self.state['stage']
        if initial_stage not in ('review_paper', 'attach_answers', 'watchdog_content') or len(reason.strip()) < 8:
            raise Halt('deferral_requires_paper_review_and_reason')
        if initial_stage == 'attach_answers' and 'attach_answers' in self.state.get('actions', {}):
            raise Halt('cannot_defer_after_answer_attachment_started')
        name = 'defer-'+item_id
        action = self.state.get('actions', {}).get(name)
        if action:
            payload = action['payload']
            if payload['reason'] != reason:
                raise Halt('deferral_reason_changed')
        else:
            item = next((i for i in self.items() if i['id'] == item_id), None)
            if not item or item['published_question_ids']:
                raise Halt('deferral_item_unavailable')
            if len(self.items()) < 2:
                raise Halt('cannot_defer_every_item')
            payload = {'item_id':item_id, 'expected_revision':item['review_revision'],
                       'number':item['document']['number'], 'document_sha256':canonical_sha256(item['document']),
                       'source_spans':item['document']['source_spans'], 'reason':reason,
                       'request_key':self.key(name)}
            if initial_stage == 'watchdog_content':
                if (item_id not in self.state.get('sample', [])
                        or item_id in self.state.get('watchdog_content_done', [])
                        or self.state.get('reviewed_answers', {}).get(item_id) != payload['document_sha256']):
                    raise Halt('content_deferral_requires_blocked_watchdog_item')
                binding = self.audit_binding(item, self.preview_bindings())
                blocked_review = next(((key, entry) for key, entry, receipt in self.blocked_content_reviews(item_id)
                                       if receipt is None or receipt.get('binding') == binding), None)
                if blocked_review is None:
                    raise Halt('content_deferral_requires_blocked_watchdog_item')
                payload['blocked_review_key'], blocked_entry = blocked_review
                payload['blocked_review_sha256'] = canonical_sha256(blocked_entry)
        def apply(value):
            conn=self.conn
            fingerprint=canonical_sha256(value)
            cached=ingestion._operation_result(conn,self.actor,'defer_import_item',value['request_key'],fingerprint)
            if cached is not None:
                return cached
            conn.execute('begin immediate')
            try:
                row=conn.execute("select * from parsed_question_items where id=? and parse_task_id=? and school_id=? and disposition='active'",(value['item_id'],self.state['paper_task'],self.actor['school_id'])).fetchone()
                if row is None or row['review_revision'] != value['expected_revision'] or canonical_sha256(json.loads(row['document_json'])) != value['document_sha256']:
                    raise Halt('deferral_revision_conflict')
                ingestion._task_for_actor(conn,self.actor,self.state['paper_task'],allow_admin=False)
                if conn.execute('select 1 from import_item_publications where parsed_item_id=?',(value['item_id'],)).fetchone():
                    raise Halt('cannot_defer_published_item')
                conn.execute("update parsed_question_items set disposition='deferred',updated_by=?,updated_at=? where id=?",(self.actor['id'],ingestion._now(),value['item_id']))
                conn.execute("update question_import_batches set item_count=(select count(*) from parsed_question_items where import_batch_id=question_import_batches.id and disposition='active') where id=?",(row['import_batch_id'],))
                result={'item_id':value['item_id'],'number':value['number'],'status':'deferred'}
                conn.execute("insert into content_operation_keys(school_id,actor_id,operation,request_key,request_hash,result_json) values(?,?,'defer_import_item',?,?,?)",(self.actor['school_id'],self.actor['id'],value['request_key'],fingerprint,json.dumps(result,ensure_ascii=False)))
                audit = {key: value[key] for key in ('number', 'reason', 'document_sha256',
                         'blocked_review_key', 'blocked_review_sha256') if key in value}
                ingestion._audit(conn,self.actor,'document_item_deferred','parsed_question_item',value['item_id'],audit)
                conn.commit()
                return result
            except Exception:
                conn.rollback();raise
        result=self.operation(name,payload,apply)
        self.state.setdefault('deferred_items',{})[item_id]=payload
        self.state['paper']['partial']=True
        if initial_stage == 'attach_answers':
            self.state['stage'] = 'confirm_paper'
        if initial_stage == 'watchdog_content':
            self.state['sample'] = [entry for entry in self.state.get('sample', []) if entry != item_id]
            if not self.state['sample']:
                self.state.pop('sample')
            self.state.get('reviewed_answers', {}).pop(item_id, None)
        self.state.get('reviewed_paper',{}).pop(item_id,None)
        self.save()
        return result

    def accept_agent_tag_review(self, receipt):
        """Correct pending tag selections under version locks, then rerun the tag watchdog."""
        self.check_stop()
        ingestion_tags.require_editable_pending(self)
        if self.state.get('stage') != 'watchdog_tags':
            raise Halt('agent_tag_review_wrong_stage')
        required = ('question_id', 'expected_version', 'expected_revision',
                    'expected_proposal_sha256', 'knowledge', 'ability', 'literacy',
                    'reviewer', 'note')
        if any(key not in receipt for key in required):
            raise Halt('invalid_agent_tag_review')
        qid = receipt['question_id']
        proposal = self.state.get('tag_proposals', {}).get(qid)
        if proposal is None:
            raise Halt('tag_proposal_missing')
        if len(str(receipt.get('reviewer', '')).strip()) < 2 or len(str(receipt.get('note', '')).strip()) < 12:
            raise Halt('agent_tag_review_note_required')
        if canonical_sha256(proposal) != receipt['expected_proposal_sha256']:
            raise Halt('tag_proposal_changed')
        question = self.repo.get_question(qid)
        if (question is None or question['version'] != receipt['expected_version']
                or proposal['question_version'] != receipt['expected_version']):
            raise Halt('question_version_conflict')
        actual_revision = question_bank.tag_revision(self.conn, qid)
        if (actual_revision != receipt['expected_revision']
                or proposal['expected_revision'] != receipt['expected_revision']):
            raise Halt('tag_revision_conflict')
        item = next((i for i in self.items() if qid in i.get('published_question_ids', [])), None)
        if item is None:
            raise Halt('tag_question_item_missing')
        before = copy.deepcopy(proposal)
        selected = {}
        for family in ('knowledge', 'ability', 'literacy'):
            ids = receipt[family]
            if (not isinstance(ids, list) or len(ids) > 3
                    or any(not isinstance(tag_id, str) for tag_id in ids)
                    or len(ids) != len(set(ids))):
                raise Halt('invalid_tag_selection:'+family)
            self.repo._assert_active_tags(self.actor['school_id'], family, ids)
            selected[family] = list(ids)
        if selected['literacy'] != before['literacy']:
            raise Halt('agent_tag_review_scope_exceeded')
        if not selected['knowledge']:
            raise Halt('knowledge_tags_required')
        key = 'watchdog_tags-'+item['id']
        reviews = self.state.get('reviews', {})
        prior = reviews.get(key)
        if prior and prior.get('result', {}).get('verdict') == 'pass':
            raise Halt('tag_watchdog_already_passed')
        if prior:
            archived = {key: reviews.pop(key)}
            self.state.setdefault('rejected_reviews', []).append(archived)
        else:
            rejected = self.state.get('rejected_reviews', [])
            if not any(key in batch and batch[key].get('result', {}).get('verdict') != 'pass' for batch in rejected):
                raise Halt('failed_tag_watchdog_evidence_missing')
        proposal.update(selected)
        self.state.setdefault('tag_corrections', []).append({
            'question_id': qid, 'item_id': item['id'], 'reviewer': receipt['reviewer'],
            'note': receipt['note'], 'before': before, 'after': copy.deepcopy(proposal),
            'expected_version': receipt['expected_version'],
            'expected_revision': receipt['expected_revision'], 'at': time.time(),
            'kind': 'agent_tag_review'})
        self.state['watchdog_tags_done'] = [value for value in self.state.get('watchdog_tags_done', []) if value != item['id']]
        self.save(stop_guard=True)
        return {'question_id': qid, 'item_id': item['id'], 'watchdog_required': True,
                'knowledge': selected['knowledge']}

    def validate_inventory(self, *, awaiting_paper_review=False):
        items = self.items()
        numbers = [i['document']['number'] for i in items]
        deferred = self.state.get('deferred_items', {})
        for item_id, entry in deferred.items():
            row = self.conn.execute("select disposition,document_json from parsed_question_items where id=? and parse_task_id=? and school_id=?",(item_id,self.state['paper_task'],self.actor['school_id'])).fetchone()
            if row is None or row['disposition'] != 'deferred' or canonical_sha256(json.loads(row['document_json'])) != entry['document_sha256']:
                raise Halt('deferred_item_changed')
            review_key = entry.get('blocked_review_key')
            if review_key:
                if not any(key == review_key and canonical_sha256(review) == entry['blocked_review_sha256']
                           for key, review, _ in self.blocked_content_reviews(item_id)):
                    raise Halt('deferred_content_watchdog_evidence_changed')
        omissions = self.state.get('child_omissions', {})
        by_id = {item['id']: item for item in items}
        for item_id, entry in omissions.items():
            if item_id in deferred:
                continue
            item = by_id.get(item_id)
            receipt = self.state.get('agent_visual_paper_receipts', {}).get(item_id, {})
            action = self.state.get('actions', {}).get('paper-'+item_id, {})
            action_payload = action.get('payload', {})
            original = action_payload.get('source_document')
            preview_sha = self.preview_binding('paper')['preview_sha256']
            if (not item or not isinstance(original, dict)
                    or entry.get('paper_sha256') != self.state['paper']['files']['paper']['sha256']
                    or entry.get('source_document_sha256') != canonical_sha256(original)
                    or entry.get('receipt_sha256') != canonical_sha256(receipt)
                    or receipt.get('paper_sha256') != entry.get('paper_sha256')
                    or receipt.get('preview_sha256') != preview_sha
                    or receipt.get('document_sha256') != entry.get('source_document_sha256')
                    or receipt.get('review_revision') != action_payload.get('expected_revision')
                    or entry.get('omitted_children') != [c for c in original.get('children', []) if c.get('key') in entry.get('keys', [])]
                    or [c.get('key') for c in item['document'].get('children', [])] != [c.get('key') for c in original.get('children', []) if c.get('key') not in entry.get('keys', [])]):
                raise Halt('source_verified_child_omission_changed')
        deferred_numbers = {entry['number'] for entry in deferred.values()}
        expected_numbers = [n for n in self.state['paper']['expected_numbers'] if n not in deferred_numbers]
        if not numbers or numbers != expected_numbers or len(numbers) != len(set(numbers)):
            raise Halt('question_number_or_order_mismatch: '+','.join(numbers))
        layout, manifest = self.layout(self.state['paper_task'])
        task = ingestion.get_task(self.conn, self.actor, self.state['paper_task'])
        active_blocks = {span['block_id'] for item in items for span in item['document']['source_spans']}
        deferred_blocks = {span['block_id'] for entry in deferred.values() for span in entry['source_spans']}
        conversion_receipts = self.state.get('conversion_issue_resolutions', {})
        conversion_preview = None
        if any(i.get('severity') == 'blocking' and i.get('state') != 'resolved' for i in manifest.get('issues', [])):
            conversion_preview = self.preview_binding('paper')['preview_sha256']
        for issue in manifest.get('issues', []):
            if issue.get('severity') == 'blocking' and issue.get('state') != 'resolved':
                field = issue.get('field')
                if field and field in deferred_blocks and field not in active_blocks:
                    continue
                consumers = [i for i in items if field and field in {s.get('block_id') for s in i['document']['source_spans']}]
                issue_id = canonical_sha256(issue)[:20]
                if len(consumers) == 1:
                    item = consumers[0]
                    receipt = conversion_receipts.get(item['id'], {})
                    expected_ids = receipt.get('issue_ids', [])
                    paper_action = self.state.get('actions', {}).get('paper-'+item['id'], {})
                    reviewed_document = paper_action.get('result', {}).get('document')
                    reviewed_revision = paper_action.get('result', {}).get('review_revision')
                    valid_receipt = (
                        issue_id in expected_ids
                        and receipt.get('paper_sha256') == self.state['paper']['files']['paper']['sha256']
                        and receipt.get('preview_sha256') == conversion_preview
                        and isinstance(reviewed_document, dict)
                        and receipt.get('document_sha256') == canonical_sha256(reviewed_document)
                        and receipt.get('review_revision') == reviewed_revision
                        and paper_content_sha256(reviewed_document) == paper_content_sha256(item['document'])
                    )
                    if valid_receipt or (awaiting_paper_review and issue.get('code') in
                                         ('embedded_formula_unconverted','formula_unconverted')):
                        continue
                raise Halt('blocking_conversion_issue')
        assigned = active_blocks | deferred_blocks
        preamble_reviews = self.state.get('preamble_figure_reviews', {})
        if preamble_reviews:
            by_block_id = {block['id']: block for block in layout['blocks']}
            if preamble_reviews.keys() - by_block_id.keys():
                raise Halt('preamble_visual_receipt_evidence_mismatch')
            for block_id, review in preamble_reviews.items():
                receipt = review['receipt']
                expected = self.preamble_figure_binding(task, by_block_id[block_id], layout['blocks'][0],
                                                        assigned, receipt['page'])
                if receipt.get('block_id') != block_id or any(receipt.get(key) != value for key, value in expected.items()):
                    raise Halt('preamble_visual_receipt_evidence_mismatch')
        # Source figures must not silently disappear from all candidates.
        for block in layout['blocks']:
            if block.get('asset_ids') and block['id'] not in assigned and block['id'] not in preamble_reviews:
                title_context = block.get('markdown', '') + (layout['blocks'][1].get('markdown', '') if len(layout['blocks']) > 1 else '')
                is_first_title = (block is layout['blocks'][0] and block.get('source_locator', {}).get('paragraph_index') == 1
                                  and bool(re.search(r'202[2-5].{0,30}(?:考试|物理)',title_context)))
                if not is_first_title or not all(self.blank_original_preamble_asset(task, aid) for aid in block['asset_ids']):
                    raise Halt('unassigned_source_figure: '+block['id'])
        for item in items:
            d = validate_question_document(item['document'])
            for aid in d['asset_refs']:
                row = self.conn.execute('select storage_key,sha256 from document_assets where id=? and school_id=?', (aid, self.actor['school_id'])).fetchone()
                if row is None:
                    raise Halt('asset_missing')
                self.store.read(row['storage_key'], row['sha256'], max_bytes=25*1024*1024)
        for item in items:
            for phase in ('paper', 'answers'):
                saved = self.state.get('reviewed_'+phase, {}).get(item['id'])
                if saved and saved != canonical_sha256(item['document']):
                    raise Halt('reviewed_document_changed')
            if item['published_question_ids']:
                for qid in item['published_question_ids']:
                    binding = question_bank.content(self.conn, qid, self.actor['school_id'])
                    if not binding or canonical_sha256(binding['document']) != canonical_sha256(item['document']):
                        raise Halt('published_content_readback_mismatch')
        return items

    def review_one(self, stage):
        items = self.validate_inventory(awaiting_paper_review=stage=='paper' and self.reviewer is None)
        done = self.state.setdefault('reviewed_'+stage, {})
        waiting = []
        for item in items:
            if item['id'] in done:
                if canonical_sha256(item['document']) != done[item['id']]:
                    raise Halt('reviewed_document_changed')
                continue
            name = stage+'-'+item['id']
            # Recover an already committed save without re-reading/re-prompting newer evidence.
            action = self.state.get('actions', {}).get(name)
            if self.reviewer is None and (action is None or 'result' not in action):
                # Recover only a previously accepted external receipt. Never replay a
                # legacy pending model patch through the runner.
                role = 'paper' if stage == 'paper' else 'answer'
                receipt = self.state.get('agent_visual_'+role+'_receipts', {}).get(item['id'])
                if action and receipt:
                    accept = self.accept_agent_paper_review if stage == 'paper' else self.accept_agent_answer_review
                    accept(receipt)
                else:
                    waiting.append(item['id'])
                continue
            if action is None:
                result = self.call_model(stage, self.packet(item, stage == 'answers'), name)
                document = apply_patches(item['document'], result, stage)
                unresolved = [i for i in item['document']['issues'] if i.get('severity') in ('blocking','review') and i.get('state') != 'resolved']
                resolved = result.get('resolved_issue_ids', [])
                if not isinstance(resolved, list) or any(not isinstance(x, str) for x in resolved):
                    raise Halt('invalid_issue_resolution')
                # Missing answers are expected at the paper stage, never erase them there.
                applicable = [i for i in unresolved if stage == 'answers' or 'answer' not in i.get('code', '')]
                if any(canonical_sha256(i)[:20] not in resolved for i in applicable):
                    raise Halt('unresolved_parser_issue')
                payload = {'request_key': self.key(name), 'expected_revision': item['review_revision'],
                           'document': document, 'resolved_issue_ids': resolved,
                           'resolution_note': '自动流程逐题核对：'+result['reason'][:900]}
            else:
                payload = action['payload']
            saved = self.operation(name, payload, lambda p: ingestion.save_candidate(self.conn, self.actor, item['id'], p))
            done[item['id']] = canonical_sha256(saved['document'])
            self.save()
            return False
        if waiting:
            raise WaitingAgent(waiting)
        return True

    def accept_agent_paper_review(self, receipt):
        """Record a source-bound visual review by an external authorized agent."""
        if self.state['stage'] != 'review_paper':
            raise Halt('paper_review_stage_required')
        items = self.items()
        item = next((entry for entry in items if entry['id'] == receipt.get('item_id')), None)
        if not item or item['published_question_ids']:
            raise Halt('invalid_review_item')
        if item['id'] in self.state.get('reviewed_paper', {}):
            raise Halt('item_already_reviewed')
        name = 'paper-'+item['id']
        existing = self.state.get('actions', {}).get(name)
        if existing and 'result' not in existing and item['id'] not in self.state.get('agent_visual_paper_receipts', {}):
            self.state.setdefault('superseded_model_actions', {})[name] = self.state['actions'].pop(name)
            self.save()
            existing = None
        if existing is not None:
            if self.state.get('agent_visual_paper_receipts', {}).get(item['id']) != receipt:
                raise Halt('visual_receipt_changed')
            saved = self.operation(name, existing['payload'], lambda value: ingestion.save_candidate(self.conn,self.actor,item['id'],value))
            self.state.setdefault('reviewed_paper', {})[item['id']] = canonical_sha256(saved['document'])
            self.state.pop('waiting_agent', None)
            if receipt.get('omitted_children'):
                source_document = existing['payload'].get('source_document')
                if not isinstance(source_document, dict):
                    raise Halt('child_omission_source_document_missing')
                records = []
                for omitted in receipt['omitted_children']:
                    child = next((c for c in source_document.get('children', []) if c.get('key') == omitted.get('key')), None)
                    if child is None:
                        raise Halt('child_omission_source_child_missing')
                    records.append({'key': child['key'], 'reason': omitted['reason'], 'source_child': copy.deepcopy(child)})
                self.state.setdefault('child_omissions', {})[item['id']] = {
                    'keys': [entry['key'] for entry in records],
                    'omitted_children': [entry['source_child'] for entry in records],
                    'reasons': [{'key': entry['key'], 'reason': entry['reason']} for entry in records],
                    'paper_sha256': receipt['paper_sha256'],
                    'source_document_sha256': canonical_sha256(source_document),
                    'receipt_sha256': canonical_sha256(receipt), 'at': time.time()}
                self.state['paper']['partial'] = True
                self.state['paper']['partial_reason'] = '部分小问待补：第%s题%s' % (
                    item['document']['number'], '、'.join(entry['source_child'].get('label', entry['key']) for entry in records))
            conversion_ids = receipt.get('resolved_conversion_issue_ids', [])
            if conversion_ids:
                self.state.setdefault('conversion_issue_resolutions', {})[item['id']] = {
                    'issue_ids': conversion_ids,
                    'paper_sha256': receipt['paper_sha256'],
                    'preview_sha256': receipt['preview_sha256'],
                    'document_sha256': canonical_sha256(saved['document']),
                    'review_revision': saved['review_revision'],
                }
            self.save()
            return {'item_id':item['id'], 'review_revision':saved['review_revision']}
        if not isinstance(receipt.get('reviewer'), str) or not receipt['reviewer'].strip() or len(receipt.get('note', '').strip()) < 20:
            raise Halt('visual_evidence_note_required')
        if type(receipt.get('page')) is not int or receipt['page'] < 1:
            raise Halt('visual_page_required')
        if not isinstance(receipt.get('page_image_sha256'), str) or not re.fullmatch(r'[0-9a-f]{64}', receipt['page_image_sha256']):
            raise Halt('visual_page_image_hash_required')
        additional = receipt.get('additional_pages', [])
        if not isinstance(additional, list) or any(not isinstance(v, dict) or type(v.get('page')) is not int or v['page'] < 1 or not isinstance(v.get('page_image_sha256'), str) or not re.fullmatch(r'[0-9a-f]{64}', v['page_image_sha256']) for v in additional):
            raise Halt('invalid_additional_page_evidence')
        preview_sha = self.preview_binding('paper')['preview_sha256']
        expected = {'paper_sha256': self.state['paper']['files']['paper']['sha256'],
                    'preview_sha256': preview_sha,
                    'document_sha256': canonical_sha256(item['document']),
                    'review_revision': item['review_revision']}
        if any(receipt.get(k) != v for k,v in expected.items()):
            raise Halt('visual_receipt_hash_or_revision_mismatch')
        source_blocks = {span['block_id'] for span in item['document']['source_spans']}
        layout, manifest = self.layout(self.state['paper_task'])
        conversion_issues = [i for i in manifest.get('issues', [])
            if i.get('severity') == 'blocking' and i.get('state') != 'resolved'
            and i.get('field') in source_blocks]
        conversion_ids = [canonical_sha256(i)[:20] for i in conversion_issues]
        allowed_conversion_codes = {'embedded_formula_unconverted', 'formula_unconverted'}
        if any(i.get('code') not in allowed_conversion_codes for i in conversion_issues):
            raise Halt('unsupported_blocking_conversion_issue')
        if sorted(receipt.get('resolved_conversion_issue_ids', [])) != sorted(conversion_ids):
            raise Halt('visual_conversion_issue_evidence_incomplete')
        asset_evidence = receipt.get('asset_evidence')
        changed_asset_refs = set()
        original_asset_refs = set(item['document'].get('asset_refs', []))
        for patch in receipt.get('patches', []):
            if isinstance(patch, dict) and patch.get('field') == 'asset_refs' and isinstance(patch.get('value'), list):
                changed_asset_refs = original_asset_refs ^ set(patch['value'])
        if changed_asset_refs:
            evidence_entries = ([asset_evidence] if isinstance(asset_evidence, dict)
                                else asset_evidence if isinstance(asset_evidence, list) else [])
            if (len(changed_asset_refs) > 4
                    or any(not isinstance(entry, dict) or set(entry) != {'asset_id', 'block_id'}
                           for entry in evidence_entries)
                    or {entry['asset_id'] for entry in evidence_entries} != changed_asset_refs):
                raise Halt('source_asset_transfer_evidence_required')
            layout_blocks = layout.get('blocks', []) if isinstance(layout, dict) else []
            span_ids = {span['block_id'] for span in item['document'].get('source_spans', [])}
            for evidence in evidence_entries:
                source_block = next((block for block in layout_blocks
                                     if block.get('id') == evidence.get('block_id')), None)
                if source_block:
                    if evidence['asset_id'] not in source_block.get('asset_ids', []):
                        raise Halt('source_asset_block_mismatch')
                else:
                    # Some graph figures are vector drawings that MinerU does not
                    # emit as blocks. Accept only an image registered to this same
                    # conversion with a page/bbox locator tied to the target block.
                    row = self.conn.execute(
                        'select source_locator_json from conversion_asset_refs where conversion_id=? and asset_id=?',
                        (task['conversion_id'], evidence['asset_id'])).fetchone()
                    locator = json.loads(row['source_locator_json']) if row else {}
                    bbox = locator.get('bbox')
                    target_blocks = [block for block in layout_blocks if block.get('id') in span_ids]
                    if (locator.get('kind') != 'pdf' or locator.get('block_id') != evidence['block_id']
                            or locator.get('asset_role') != 'figure' or not target_blocks
                            or locator.get('after_block_id') != target_blocks[0].get('id')
                            or int(locator.get('page', 0)) != int(target_blocks[0].get('page', -1))
                            or not isinstance(bbox, list) or len(bbox) != 4
                            or any(not isinstance(value, (int, float)) or not 0 <= value <= 1 for value in bbox)
                            or bbox[0] >= bbox[2] or bbox[1] >= bbox[3]
                            or '下图' not in item['document'].get('stem_md', '')):
                        raise Halt('source_asset_block_mismatch')
                if source_block and evidence['block_id'] not in span_ids:
                    # The circular-track figure is shared by a short run of
                    # consecutive numbered questions immediately after it.
                    target_blocks = sorted(
                        (block for block in layout_blocks if block.get('id') in span_ids),
                        key=lambda block: int(block.get('order', 0)))
                    between = sorted((block for block in layout_blocks
                                      if int(source_block.get('order', -1)) < int(block.get('order', -1))
                                      < int(target_blocks[0].get('order', -1))),
                                     key=lambda block: int(block.get('order', 0))) if target_blocks else []
                    intervening_questions = [
                        block for block in between
                        if re.match(r'^\s*\d+\s*[.．]', block.get('markdown', ''))
                        and block.get('type') == 'paragraph'
                        and int(block.get('page', -1)) == int(source_block.get('page', -2))]
                    if (not target_blocks
                            or int(source_block.get('page', 0)) != int(target_blocks[0].get('page', -1))
                            or int(source_block.get('order', -2)) >= int(target_blocks[0].get('order', -1))
                            or len(between) > 2 or len(intervening_questions) != len(between)
                            or not re.match(r'^\s*\d+\s*[.．]', target_blocks[0].get('markdown', ''))):
                        raise Halt('source_asset_not_adjacent_to_question')
        elif asset_evidence is not None:
            raise Halt('unexpected_source_asset_evidence')
        issues = [i for i in item['document']['issues'] if i.get('severity') in ('blocking','review') and i.get('state') != 'resolved' and 'answer' not in i.get('code','')]
        ids = [canonical_sha256(issue)[:20] for issue in issues]
        if sorted(receipt.get('resolved_issue_ids', [])) != sorted(ids):
            raise Halt('visual_issue_evidence_incomplete')
        paper_result = {
            'verdict': 'pass',
            'reason': receipt['note'][:1000],
            'checks': {'number': True, 'stem': True, 'options': True,
                       'formulas': True, 'children': True},
            'patches': receipt.get('patches', []),
            'resolved_issue_ids': ids,
        }
        # Only a source-bound visual receipt may repair malformed options or omit
        # a source-incomplete child with preserved evidence; it cannot reorder children.
        omitted_children = receipt.get('omitted_children', [])
        if not isinstance(omitted_children, list):
            raise Halt('invalid_omitted_children_receipt')
        omission_keys = []
        omission_records = []
        for omission in omitted_children:
            if (not isinstance(omission, dict) or set(omission) != {'key', 'reason'}
                    or not isinstance(omission.get('key'), str)
                    or not isinstance(omission.get('reason'), str) or len(omission['reason'].strip()) < 30):
                raise Halt('invalid_omitted_children_receipt')
            child = next((c for c in item['document'].get('children', []) if c.get('key') == omission['key']), None)
            if child is None or child.get('answer_md', '').strip() or child.get('options'):
                raise Halt('child_omission_has_existing_answer_or_options')
            omission_keys.append(omission['key'])
            omission_records.append({'key': omission['key'], 'reason': omission['reason'], 'source_child': copy.deepcopy(child)})
        reviewed_document = apply_patches(item['document'], paper_result, 'paper',
                                          allow_option_structure_change=True,
                                          allow_source_verified_kind_change=True,
                                          allow_source_verified_asset_change=bool(changed_asset_refs),
                                          omitted_child_keys=omission_keys)
        payload = {'request_key': self.key(name+'-agent-'+canonical_sha256(receipt)[:16]),
                   'expected_revision': item['review_revision'],
                   'source_document_sha256': canonical_sha256(item['document']),
                   'source_document': copy.deepcopy(item['document']),
                   'document': reviewed_document, 'resolved_issue_ids': ids,
                   'resolution_note': '外部视觉核验：'+receipt['note'][:900]}
        self.state.setdefault('agent_visual_paper_receipts', {})[item['id']] = receipt
        self.save()
        saved = self.operation(name, payload, lambda value: ingestion.save_candidate(self.conn,self.actor,item['id'],value))
        if omission_records:
            self.state.setdefault('child_omissions', {})[item['id']] = {
                'keys': omission_keys, 'omitted_children': [entry['source_child'] for entry in omission_records],
                'reasons': [{'key': entry['key'], 'reason': entry['reason']} for entry in omission_records],
                'paper_sha256': expected['paper_sha256'],
                'source_document_sha256': canonical_sha256(item['document']),
                'receipt_sha256': canonical_sha256(receipt), 'at': time.time()}
            self.state['paper']['partial'] = True
            self.state.setdefault('paper', {})['partial_reason'] = '部分小问待补：第%s题%s' % (
                item['document']['number'], '、'.join(entry['source_child'].get('label', entry['key']) for entry in omission_records))
        self.state.setdefault('reviewed_paper', {})[item['id']] = canonical_sha256(saved['document'])
        self.state.pop('waiting_agent', None)
        if conversion_ids:
            self.state.setdefault('conversion_issue_resolutions', {})[item['id']] = {
                'issue_ids': conversion_ids,
                'paper_sha256': expected['paper_sha256'],
                'preview_sha256': expected['preview_sha256'],
                'document_sha256': canonical_sha256(saved['document']),
                'review_revision': saved['review_revision'],
            }
        self.save()
        return {'item_id':item['id'], 'review_revision':saved['review_revision']}

    def accept_agent_answer_correction(self, receipt):
        """Apply a fresh source-bound answer correction found in the content audit."""
        if self.state.get('stage') != 'watchdog_content':
            raise Halt('answer_correction_content_stage_required')
        item = next((i for i in self.validate_inventory() if i['id'] == receipt.get('item_id')), None)
        if (not item or item['published_question_ids'] or item['id'] not in self.state.get('sample', [])
                or item['id'] in self.state.get('watchdog_content_done', [])):
            raise Halt('invalid_content_stage_answer_correction_item')
        paper_receipt = (self.state.get('agent_visual_paper_corrections', {}).get(item['id'])
                         or self.state.get('agent_visual_paper_receipts', {}).get(item['id']))
        if not paper_receipt or paper_receipt.get('paper_sha256') != self.state['paper']['files']['paper']['sha256']:
            raise Halt('answer_correction_requires_bound_paper_review')
        action_name = (self.state.get('agent_visual_paper_correction_actions', {}).get(item['id'])
                       or 'paper-'+item['id'])
        paper_action = self.state.get('actions', {}).get(action_name, {})
        paper_payload = paper_action.get('payload', {})
        source_document = paper_payload.get('source_document')
        if (not isinstance(source_document, dict)
                or paper_receipt.get('document_sha256') != canonical_sha256(source_document)
                or paper_receipt.get('review_revision') != paper_payload.get('expected_revision')
                or paper_content_sha256(paper_payload.get('document', {})) != paper_content_sha256(item['document'])):
            raise Halt('answer_correction_paper_review_binding_mismatch')
        old_action = self.state.setdefault('actions', {}).pop('answers-'+item['id'], None)
        old_receipt = self.state.setdefault('agent_visual_answer_receipts', {}).pop(item['id'], None)
        self.state.get('reviewed_answers', {}).pop(item['id'], None)
        self.state.get('visual_receipts', {}).pop(item['id'], None)
        self.state.setdefault('superseded_answer_reviews', {}).setdefault(item['id'], []).append({
            'at': time.time(), 'reason': 'source-bound answer correction during content audit',
            'action': old_action, 'receipt': old_receipt,
        })
        self.save()
        return self.accept_agent_answer_review(receipt)

    def accept_agent_answer_review(self, receipt):
        """Record source-bound, visually verified answer-only corrections."""
        stage = self.state['stage']
        if stage not in ('review_answers', 'watchdog_content'):
            raise Halt('answer_review_stage_required')
        item=next((i for i in self.validate_inventory() if i['id']==receipt.get('item_id')),None)
        if not item or item['published_question_ids']:
            raise Halt('invalid_review_item')
        if stage == 'watchdog_content' and (
                (item['id'] not in self.state.get('agent_visual_paper_corrections', {})
                 and item['id'] not in self.state.get('agent_visual_paper_receipts', {}))
                or item['id'] in self.state.get('watchdog_content_done', [])):
            raise Halt('content_stage_answer_review_requires_fresh_paper_review')
        if item['id'] in self.state.get('reviewed_answers',{}):
            raise Halt('item_already_reviewed')
        name='answers-'+item['id'];existing=self.state.get('actions',{}).get(name)
        if stage == 'watchdog_content' and existing is not None and 'result' not in existing:
            archived = self.state.setdefault('actions', {}).pop(name)
            self.state.setdefault('superseded_answer_reviews', {}).setdefault(item['id'], []).append({
                'at': time.time(), 'reason': 'retry after content-stage idempotency conflict',
                'action': archived, 'receipt': self.state.get('agent_visual_answer_receipts', {}).get(item['id']),
            })
            self.save()
            existing = None
        if existing and 'result' not in existing and item['id'] not in self.state.get('agent_visual_answer_receipts', {}):
            self.state.setdefault('superseded_model_actions', {})[name] = self.state['actions'].pop(name)
            self.save()
            existing = None
        if existing is not None:
            if self.state.get('agent_visual_answer_receipts',{}).get(item['id']) != receipt:
                raise Halt('visual_receipt_changed')
            saved=self.operation(name,existing['payload'],lambda value:ingestion.save_candidate(self.conn,self.actor,item['id'],value))
            self.state.setdefault('reviewed_answers',{})[item['id']]=canonical_sha256(saved['document'])
            self.state.pop('waiting_agent',None)
            self.save()
            return {'item_id':item['id'],'review_revision':saved['review_revision']}
        if not isinstance(receipt.get('reviewer'),str) or not receipt['reviewer'].strip() or len(receipt.get('note','').strip())<20:
            raise Halt('visual_evidence_note_required')
        if type(receipt.get('page')) is not int or receipt['page']<1 or not isinstance(receipt.get('page_image_sha256'),str) or not re.fullmatch(r'[0-9a-f]{64}',receipt['page_image_sha256']):
            raise Halt('visual_page_image_hash_required')
        additional=receipt.get('additional_pages',[])
        if not isinstance(additional,list) or any(not isinstance(v,dict) or type(v.get('page')) is not int or v['page']<1 or not isinstance(v.get('page_image_sha256'),str) or not re.fullmatch(r'[0-9a-f]{64}',v['page_image_sha256']) for v in additional):
            raise Halt('invalid_additional_page_evidence')
        preview_sha = self.preview_binding('answers')['preview_sha256']
        expected={'paper_sha256':self.state['paper']['files']['paper']['sha256'],
                  'answers_sha256':self.state['paper']['files']['answers']['sha256'],
                  'preview_sha256':preview_sha,
                  'document_sha256':canonical_sha256(item['document']), 'review_revision':item['review_revision']}
        if any(receipt.get(k)!=v for k,v in expected.items()):
            raise Halt('visual_receipt_hash_or_revision_mismatch')
        # Answer association must still be unique; a receipt cannot override an ambiguous match.
        groups=ingestion._answer_groups(self.conn,self.actor,self.state['answers_task'],self.state['db'])
        if ingestion._select_answer_candidate(groups.get(item['document']['number'],[]), item['document']) is None:
            raise Halt('answer_source_not_unique')
        issues=[i for i in item['document']['issues'] if i.get('severity') in ('blocking','review') and i.get('state')!='resolved']
        ids=[canonical_sha256(i)[:20] for i in issues]
        if sorted(receipt.get('resolved_issue_ids',[]))!=sorted(ids):
            raise Halt('visual_issue_evidence_incomplete')
        result={'verdict':'pass','reason':receipt['note'],'checks':{'answer':True},'patches':receipt.get('patches',[])}
        asset_patches = [patch for patch in result['patches']
                         if isinstance(patch, dict) and patch.get('field') == 'asset_refs']
        allow_asset_cleanup = False
        if asset_patches:
            if len(asset_patches) != 1 or asset_patches[0].get('target') != 'parent':
                raise Halt('invalid_answer_asset_cleanup')
            proposed = asset_patches[0].get('value')
            old_assets = set(item['document'].get('asset_refs', []))
            new_assets = set(proposed) if isinstance(proposed, list) else set()
            removed_assets = old_assets - new_assets
            paper_fields = {'stem_md': item['document'].get('stem_md', ''),
                            'options': item['document'].get('options', []),
                            'children': [{'stem_md': child.get('stem_md', ''),
                                          'options': child.get('options', [])}
                                         for child in item['document'].get('children', [])]}
            paper_assets = set(ASSET_URI_RE.findall(json.dumps(paper_fields, ensure_ascii=False)))
            if (new_assets - old_assets or not removed_assets or len(removed_assets) > 4
                    or removed_assets & paper_assets):
                raise Halt('answer_asset_cleanup_must_only_remove_nonpaper_images')
            allow_asset_cleanup = True
        document=apply_patches(item['document'],result,'answers',
                               allow_source_verified_kind_change=True,
                               allow_source_verified_asset_change=allow_asset_cleanup)
        request_key = (self.key(name+'-agent-'+canonical_sha256(receipt)[:16]) if stage == 'review_answers' else
                       self.key(name+'-content-correction-revision-'+str(item['review_revision'])))
        payload={'request_key':request_key,'expected_revision':item['review_revision'],'document':document,
                 'resolved_issue_ids':ids,'resolution_note':'外部视觉核验答案：'+receipt['note'][:850]}
        self.state.setdefault('agent_visual_answer_receipts',{})[item['id']]=receipt;self.save()
        saved=self.operation(name,payload,lambda value:ingestion.save_candidate(self.conn,self.actor,item['id'],value))
        self.state.setdefault('reviewed_answers',{})[item['id']]=canonical_sha256(saved['document'])
        self.state.pop('waiting_agent',None)
        self.save()
        return {'item_id':item['id'],'review_revision':saved['review_revision']}

    def accept_agent_paper_correction(self, receipt):
        """Allow a source-bound paper fix before answer review or content audit completes.

        The item must already have a paper review and remain unpublished. During
        content audit, a correction is allowed only before that item has passed the
        audit; its answer receipt is archived and must be rebound before retrying.
        Every correction is bound to the source PDF, current preview, page images,
        document hash, and optimistic revision.
        """
        stage = self.state['stage']
        if stage not in ('review_answers', 'watchdog_content'):
            raise Halt('late_paper_correction_requires_prepublication_review_stage')
        item = next((entry for entry in self.items() if entry['id'] == receipt.get('item_id')), None)
        if not item or item['published_question_ids']:
            raise Halt('late_paper_correction_item_unavailable')
        content_correction = stage == 'watchdog_content'
        if content_correction and (
                item['id'] not in self.state.get('sample', [])
                or item['id'] in self.state.get('watchdog_content_done', [])):
            raise Halt('content_stage_paper_correction_requires_unaudited_sample')
        if not content_correction and item['id'] in self.state.get('reviewed_answers', {}):
            raise Halt('late_paper_correction_item_unavailable')
        if (not isinstance(receipt.get('reviewer'), str) or not receipt['reviewer'].strip()
                or len(receipt.get('note', '').strip()) < 20):
            raise Halt('visual_evidence_note_required')
        if (type(receipt.get('page')) is not int or receipt['page'] < 1
                or not isinstance(receipt.get('page_image_sha256'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', receipt['page_image_sha256'])):
            raise Halt('visual_page_image_hash_required')
        additional = receipt.get('additional_pages', [])
        if not isinstance(additional, list) or any(
                not isinstance(value, dict) or type(value.get('page')) is not int or value['page'] < 1
                or not isinstance(value.get('page_image_sha256'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', value['page_image_sha256']) for value in additional):
            raise Halt('invalid_additional_page_evidence')
        preview_sha = self.preview_binding('paper')['preview_sha256']
        prior_correction = self.state.get('agent_visual_paper_corrections', {}).get(item['id'])
        correction_actions = self.state.get('agent_visual_paper_correction_actions', {})
        prior_action_name = (correction_actions.get(item['id']) or 'paper-correction-'+item['id']) if prior_correction else 'paper-'+item['id']
        prior_receipt = prior_correction or self.state.get('agent_visual_paper_receipts', {}).get(item['id'])
        prior_action = self.state.get('actions', {}).get(prior_action_name, {})
        prior_payload = prior_action.get('payload', {})
        prior_source = prior_payload.get('source_document')
        paper_review_bound = (
            isinstance(prior_receipt, dict) and isinstance(prior_source, dict)
            and prior_receipt.get('paper_sha256') == self.state['paper']['files']['paper']['sha256']
            and prior_receipt.get('preview_sha256') == preview_sha
            and prior_receipt.get('document_sha256') == canonical_sha256(prior_source)
            and prior_receipt.get('review_revision') == prior_payload.get('expected_revision')
            and paper_content_sha256(prior_payload.get('document', {})) == paper_content_sha256(item['document'])
        )
        if not paper_review_bound:
            raise Halt('late_paper_correction_requires_bound_prior_paper_review')
        expected = {'paper_sha256': self.state['paper']['files']['paper']['sha256'],
                    'preview_sha256': preview_sha,
                    'document_sha256': canonical_sha256(item['document']),
                    'review_revision': item['review_revision']}
        if any(receipt.get(key) != value for key, value in expected.items()):
            raise Halt('visual_receipt_hash_or_revision_mismatch')
        issues = [issue for issue in item['document']['issues']
                  if issue.get('severity') in ('blocking', 'review') and issue.get('state') != 'resolved'
                  and 'answer' not in issue.get('code', '')]
        issue_ids = [canonical_sha256(issue)[:20] for issue in issues]
        if sorted(receipt.get('resolved_issue_ids', [])) != sorted(issue_ids):
            raise Halt('visual_issue_evidence_incomplete')
        result = {'verdict': 'pass', 'reason': receipt['note'],
                  'checks': {'number': True, 'stem': True, 'options': True,
                             'formulas': True, 'children': True},
                  'patches': receipt.get('patches', [])}
        document = apply_patches(item['document'], result, 'paper',
                                 allow_option_structure_change=True,
                                 allow_source_verified_span_cleanup=True)
        name = 'paper-correction-'+item['id']+'-'+canonical_sha256(receipt)[:12]
        payload = {'request_key': self.key(name), 'expected_revision': item['review_revision'],
                   'source_document_sha256': canonical_sha256(item['document']),
                   'source_document': copy.deepcopy(item['document']), 'document': document,
                   'resolved_issue_ids': issue_ids,
                   'resolution_note': '答案复核阶段发现并按原卷更正：'+receipt['note'][:850]}
        if prior_correction:
            self.state.setdefault('superseded_paper_corrections', {}).setdefault(item['id'], []).append({
                'receipt': prior_correction, 'action_name': prior_action_name,
            })
        self.state.setdefault('agent_visual_paper_corrections', {})[item['id']] = receipt
        self.state.setdefault('agent_visual_paper_correction_actions', {})[item['id']] = name
        self.save()
        saved = self.operation(name, payload,
                               lambda value: ingestion.save_candidate(self.conn, self.actor, item['id'], value))
        self.state.get('reviewed_paper', {}).pop(item['id'], None)
        if content_correction:
            old_action = self.state.setdefault('actions', {}).pop('answers-'+item['id'], None)
            old_receipt = self.state.setdefault('agent_visual_answer_receipts', {}).pop(item['id'], None)
            self.state.get('reviewed_answers', {}).pop(item['id'], None)
            self.state.get('visual_receipts', {}).pop(item['id'], None)
            self.state.setdefault('superseded_answer_reviews', {}).setdefault(item['id'], []).append({
                'at': time.time(), 'reason': 'source-bound paper correction during content audit',
                'action': old_action, 'receipt': old_receipt,
            })
        self.save()
        return {'item_id': item['id'], 'review_revision': saved['review_revision']}

    def visual_receipt(self, item):
        if self.reviewer is not None:
            raise Halt('visual_review_required: '+item['id'])
        raise WaitingAgent([item['id']])

    def accepted_agent_visual_receipt(self, item, *, previews=None):
        """Return already-accepted source-bound human evidence for this exact candidate."""
        item_id = item['id']
        paper_correction = self.state.get('agent_visual_paper_corrections', {}).get(item_id)
        paper = paper_correction or self.state.get('agent_visual_paper_receipts', {}).get(item_id)
        answers = self.state.get('agent_visual_answer_receipts', {}).get(item_id)
        if not paper or not answers:
            return None
        if (paper.get('paper_sha256') != self.state['paper']['files']['paper']['sha256']
                or answers.get('paper_sha256') != self.state['paper']['files']['paper']['sha256']
                or answers.get('answers_sha256') != self.state['paper']['files']['answers']['sha256']):
            return None

        # The paper receipt binds the original candidate saved by the controlled review
        # operation. Answer review may subsequently change answer fields, so verify the
        # paper-only fingerprint against the current item instead of requiring the old
        # full-document hash to remain unchanged.
        paper_action_name = (
            self.state.get('agent_visual_paper_correction_actions', {}).get(item_id)
            or 'paper-correction-'+item_id
        ) if paper_correction else 'paper-'+item_id
        paper_action = self.state.get('actions', {}).get(paper_action_name, {})
        paper_payload = paper_action.get('payload', {})
        paper_document = paper_payload.get('document')
        source_document_sha256 = paper_payload.get('source_document_sha256')
        if source_document_sha256 is None and isinstance(paper_document, dict):
            receipt_patches = paper.get('patches', [])
            if receipt_patches:
                # Older controlled receipts stored the corrected candidate in the action
                # but did not separately persist the pre-review candidate fingerprint.
                # The receipt itself was hash-checked before this patch was saved; confirm
                # its exact patched values are still present before accepting that binding.
                for patch in receipt_patches:
                    if not isinstance(patch, dict):
                        return None
                    target = (paper_document if patch.get('target') == 'parent' else
                              next((child for child in paper_document.get('children', [])
                                    if child.get('key') == patch.get('target')), None))
                    if target is None or target.get(patch.get('field')) != patch.get('value'):
                        return None
                source_document_sha256 = paper.get('document_sha256')
            else:
                # Compatibility for receipts created before the controlled visual patch path.
                source_document_sha256 = canonical_sha256(paper_document)
        if (not isinstance(paper_document, dict)
                or paper.get('document_sha256') != source_document_sha256
                or paper.get('review_revision') != paper_payload.get('expected_revision')
                or paper_content_sha256(paper_document) != paper_content_sha256(item['document'])):
            return None

        # The answer receipt is accepted only through agent-answer-review. Confirm its
        # audited patches are the answer fields currently saved by that operation.
        answer_action = self.state.get('actions', {}).get('answers-'+item_id, {})
        patched_document = answer_action.get('result', {}).get('document')
        if (not isinstance(patched_document, dict)
                or answer_action.get('result', {}).get('review_revision') != item['review_revision']
                or canonical_sha256(patched_document) != canonical_sha256(item['document'])
                or self.state.get('reviewed_answers', {}).get(item_id) != canonical_sha256(item['document'])):
            return None
        patch_values = {(p.get('target'), p.get('field')): p.get('value')
                        for p in answers.get('patches', []) if isinstance(p, dict)}
        for field in ('answer_md', 'analysis_md'):
            if ('parent', field) in patch_values and patched_document.get(field) != patch_values[('parent', field)]:
                return None

        # Recheck preview fingerprints against the stored source PDFs before using the
        # saved visual review as watchdog context.
        previews = self.preview_bindings() if previews is None else previews
        for role, receipt in (('paper', paper), ('answers', answers)):
            if receipt.get('preview_sha256') != previews[role]['preview_sha256']:
                return None

        return {
            'reviewer': answers.get('reviewer') or paper.get('reviewer'),
            'note': '原卷视觉核验：'+paper.get('note', '')+'；答案视觉核验：'+answers.get('note', ''),
            'paper_sha256': self.state['paper']['files']['paper']['sha256'],
            'answers_sha256': self.state['paper']['files']['answers']['sha256'],
            'document_sha256': canonical_sha256(item['document']),
            'kind': 'accepted_agent_visual_receipts',
        }

    def source_watchdog_sample(self, items):
        selected = set(sample_ids(items, self.state['run_id']))
        for item in items:
            raw = raw_question_xml(self.state['paper']['files']['paper']['path'], item['document']['number'])
            if raw and any(b['embedded_objects'] or b['math_xml'] for b in raw):
                selected.add(item['id'])
        return [i['id'] for i in items if i['id'] in selected]

    def watchdog_items(self, tags=False):
        items = self.validate_inventory()
        cache_name = 'watchdog_tags' if tags else 'watchdog_content'
        if tags and ingestion_tags.require_bound_audits(self.state):
            sample = ingestion_tags.required_audit_ids(self, items)
        else:
            if 'sample' not in self.state:
                if tags:
                    raise Halt('tag_watchdog_sample_changed')
                self.state['sample'] = self.source_watchdog_sample(items)
                self.save()
            sample = self.state['sample']
        done = self.state.setdefault(cache_name+'_done', [])
        return [item for item in items if item['id'] in sample and item['id'] not in done]

    def watchdog_packet(self, item, tags, agent_visual=None):
        cache_name = 'watchdog_tags' if tags else 'watchdog_content'
        packet = self.packet(item, True)
        validated_visual_receipt = None if tags else self.accepted_agent_visual_receipt(item)
        paper_correction = self.state.get('agent_visual_paper_corrections', {}).get(item['id'])
        if validated_visual_receipt and paper_correction:
            packet['validated_source_bound_paper_correction'] = {
                'note': paper_correction.get('note', ''),
                'patches': paper_correction.get('patches', []),
                'document_sha256': validated_visual_receipt['document_sha256'],
            }
        answer_receipt = self.state.get('agent_visual_answer_receipts', {}).get(item['id'])
        if validated_visual_receipt and answer_receipt:
            packet['validated_source_bound_answer_correction'] = {
                'note': answer_receipt.get('note', ''),
                'patches': answer_receipt.get('patches', []),
                'document_sha256': validated_visual_receipt['document_sha256'],
            }
        raw = packet.get('original_ooxml') or []
        needs_visual = not tags and bool(item['document']['asset_refs'] or '$' in json.dumps(item['document'], ensure_ascii=False) or any(b['embedded_objects'] or b['math_xml'] for b in raw))
        if needs_visual:
            receipt = (validated_visual_receipt or agent_visual
                       or self.state.get('visual_receipts', {}).get(item['id']))
            if self.reviewer is None and not validated_visual_receipt and (
                    not receipt or receipt.get('kind') != 'agent_watchdog_visual'):
                raise WaitingAgent([item['id']])
            expected = {'paper_sha256': self.state['paper']['files']['paper']['sha256'],
                        'answers_sha256': self.state['paper']['files']['answers']['sha256'],
                        'document_sha256': canonical_sha256(item['document'])}
            if not receipt or any(receipt.get(k) != v for k,v in expected.items()):
                receipt = self.accepted_agent_visual_receipt(item) or self.visual_receipt(item)
            # This is external evidence, not an image supplied to the text model.
            # The independent text audit must still identify contradictions itself.
            packet['external_visual_evidence'] = {
                'reviewer': receipt.get('reviewer'), 'note': receipt.get('note'),
                'paper_sha256': receipt['paper_sha256'], 'answers_sha256': receipt['answers_sha256'],
                'document_sha256': receipt['document_sha256'],
                'paper_observation': self.state.get('agent_visual_paper_receipts', {}).get(item['id'], {}).get('note', ''),
                'answer_observation': self.state.get('agent_visual_answer_receipts', {}).get(item['id'], {}).get('note', '')}
        if tags and item['id'] not in self.state.get('watchdog_content_done', []):
            raise Halt('watchdog_content_not_complete_for_tags')
        packet.pop('issues', None)
        packet['response_contract'] = {'audit_only': True, 'patches': [], 'resolved_issue_ids': [],
            'instruction': ('对照源页核对题号、题干、选项、公式、插图、小问、参考答案与解析。'
                            '核对已登记的来源纠错和待补小问，保留具体抽查观察。')}
        if tags:
            packet['response_contract']['instruction'] = '核对实际标签与设问的关联，使用启用目录中的名称和路径。'
            packet.update(self.tag_watchdog_binding(item))
            packet['required_pages'] = self.state['agent_tag_proposal_receipts'][item['id']]['pages']
            packet['tag_proposals'] = {qid: self.state['tag_proposals'][qid] for qid in item['published_question_ids']}
            catalog = question_bank.taxonomy(self.repo, self.actor)
            # Only selected IDs with their authoritative names/paths. Passing the
            # whole ontology led a real watchdog to confuse Newton's law with momentum.
            packet['tag_catalog'] = {family: [{k: t[k] for k in ('id','name','path_text')} for t in values
                if any(t['id'] in proposal[family] for proposal in packet['tag_proposals'].values())]
                for family, values in catalog.items()}
        # Bind the sampled document and any source-bound correction to this audit.
        review_key = cache_name+'-'+item['id']
        if not tags and item['id'] in self.state.get('child_omissions', {}):
            # Preserve the prior blocked audit and make a new stateless request
            # scoped to the now-explicit partial-import policy/evidence.
            review_key += '-partial-'+canonical_sha256(self.state['child_omissions'][item['id']])[:12]
        if not tags and ('validated_source_bound_paper_correction' in packet
                         or 'validated_source_bound_answer_correction' in packet):
            review_key += '-source-bound-'+canonical_sha256([
                packet.get('validated_source_bound_paper_correction'),
                packet.get('validated_source_bound_answer_correction')])[:12]
        return packet, review_key

    def watchdog_one(self, tags=False):
        if tags and ingestion_tag_source.required(self):
            with ingestion_tag_source.snapshot(self):
                return self._watchdog_one(tags, self.tag_review_entries())
        return self._watchdog_one(tags, {})

    def tag_review_entries(self, items=None):
        packet = ingestion_tag_source.review_packet(self, items)
        return {entry['binding']['item_id']: entry for entry in packet['items']} if packet else {}

    def _watchdog_one(self, tags, source_entries):
        cache_name = 'watchdog_tags' if tags else 'watchdog_content'
        items = self.watchdog_items(tags)
        done = self.state.setdefault(cache_name+'_done', [])
        waiting = []
        for item in items:
            try:
                if source_entries:
                    packet = source_entries[item['id']]['packet']
                    review_key = cache_name+'-'+item['id']
                    if not self.state.get('reviews', {}).get(review_key, {}).get('agent_receipt'):
                        raise WaitingAgent([item['id']])
                else:
                    packet, review_key = self.watchdog_packet(item, tags)
                verdict = self.call_model(cache_name, packet, review_key)
            except WaitingAgent:
                waiting.append(item['id'])
                continue
            required = ['tags'] if tags else ['number','stem','options','formulas','children','answer']
            if verdict.get('verdict') != 'pass':
                raise Halt('watchdog_quality_failure: '+str(verdict.get('reason', 'missing verdict')))
            # The audit is read-only, so patches must always be empty. Some
            # providers echo issue codes for warnings that earlier stages have
            # already resolved, despite the empty-array instruction. Accept only
            # those exact no-op echoes; never let the watchdog resolve new issues.
            resolved_codes = {
                issue.get('code') for issue in item['document'].get('issues', [])
                if issue.get('state') == 'resolved' and isinstance(issue.get('code'), str)
            }
            echoed = verdict.get('resolved_issue_ids', [])
            if echoed is None:
                echoed = []
            safe_resolved_echo = (isinstance(echoed, list)
                                  and all(isinstance(code, str) and code in resolved_codes
                                          for code in echoed))
            patches = verdict.get('patches', [])
            if patches is None:
                patches = []
            if patches != [] or not safe_resolved_echo:
                raise Halt('watchdog_contract_failure: read_only_changes_or_unknown_issue_echo')
            if not isinstance(verdict.get('checks'), dict) or any(verdict['checks'].get(k) is not True for k in required):
                raise Halt('watchdog_checks_incomplete')
            done.append(item['id'])
            if source_entries:
                self.save(stop_guard=True)
            else:
                self.save()
            if self.reviewer is not None:
                return False
        if waiting:
            raise WaitingAgent(waiting)
        return True

    def preview_binding(self, role):
        from .document_store import DocumentStoreError
        task = ingestion.get_task(self.conn, self.actor, self.state[role+'_task'])
        row = self.conn.execute('select layout_key from document_conversions where id=?',
                                (task['conversion_id'],)).fetchone()
        if row is None:
            raise Halt('conversion_missing')
        key = str(Path(row['layout_key']).parent/'preview.pdf')
        source = self.state['paper']['files'][role]
        try:
            blob = self.store.read(key, max_bytes=100*1024*1024)
        except DocumentStoreError as exc:
            if exc.code != 'missing_asset' or Path(source['path']).suffix.lower() != '.pdf':
                raise Halt('source_page_preview_unavailable') from exc
            preview_sha = digest_file(source['path'])
            if preview_sha != source['sha256']:
                raise Halt('source_file_changed')
            key = None
        else:
            preview_sha = hashlib.sha256(blob).hexdigest()
        return {'preview_key':key,'preview_sha256':preview_sha,'source_sha256':source['sha256']}

    def preview_bindings(self):
        return {role:self.preview_binding(role) for role in ('paper','answers') if role+'_task' in self.state}

    def audit_binding(self, item, previews, *, stage=None):
        binding = {'run_id':self.state['run_id'],'item_id':item['id'],'stage':stage or self.state['stage'],
                'document_sha256':canonical_sha256(item['document']),'review_revision':item['review_revision'],
                'sources':{role:{key:value for key,value in info.items() if key != 'preview_key'}
                           for role,info in previews.items()}}
        if binding['stage'] == 'watchdog_tags':
            binding.update(self.tag_watchdog_binding(item))
        return binding

    def tag_watchdog_binding(self, item):
        return {'pending_batch_sha256': canonical_sha256([len(self.state.get('pending_tag_history', [])),
                                                        self.state['agent_tag_proposal_receipts']]),
                'tag_proposals_sha256': canonical_sha256(
                    {qid: self.state['tag_proposals'][qid] for qid in item['published_question_ids']})}

    def agent_packet(self):
        self.check_stop()
        stage = self.state['stage']
        if stage not in {'review_paper','review_answers','watchdog_content','generate_tags','watchdog_tags'}:
            raise Halt('agent_packet_wrong_stage')
        if stage == 'watchdog_tags' and ingestion_tag_source.required(self):
            with ingestion_tag_source.snapshot(self):
                packet = ingestion_tag_source.review_packet(self)
                done = set(self.state.get('watchdog_tags_done', []))
                packet['items'] = [entry for entry in packet['items'] if entry['binding']['item_id'] not in done]
                self.check_stop()
                return packet
        previews = self.preview_bindings()
        auditing = stage.startswith('watchdog_')
        items = self.watchdog_items(stage=='watchdog_tags') if auditing else self.validate_inventory(awaiting_paper_review=stage=='review_paper')
        entries = []
        for item in items:
            if stage.startswith('review_') and item['id'] in self.state.get('reviewed_'+stage[7:], {}):
                continue
            if stage == 'generate_tags' and all(qid in self.state.get('tag_proposals', {})
                                                for qid in item['published_question_ids']):
                continue
            packet = self.packet(item, stage != 'review_paper')
            if auditing:
                try:
                    packet,_ = self.watchdog_packet(item, stage=='watchdog_tags')
                except WaitingAgent:
                    packet['visual_receipt_required'] = True
            if stage == 'generate_tags':
                packet['questions'] = [{'question_id':qid,'question_version':self.repo.get_question(qid)['version'],
                                        'expected_revision':question_bank.tag_revision(self.conn,qid)}
                                       for qid in item['published_question_ids']]
            entries.append({'binding':self.audit_binding(item,previews),'packet':packet})
        output = {'stage':stage,'source_files':self.state['paper']['files'],'previews':previews,'items':entries}
        if stage == 'generate_tags':
            output['tag_catalog'] = question_bank.taxonomy(self.repo,self.actor)
        return output

    def require_agent_evidence(self, receipt, item, previews, *, binding=None):
        if receipt.get('binding') != (binding if binding is not None else self.audit_binding(item,previews)):
            raise Halt('agent_receipt_binding_changed')
        if (not isinstance(receipt.get('reviewer'),str) or not receipt['reviewer'].strip()
                or not isinstance(receipt.get('note'),str) or len(receipt['note'].strip()) < 20):
            raise Halt('agent_evidence_note_required')
        pages = receipt.get('pages')
        if not isinstance(pages,dict) or set(pages) != set(previews):
            raise Halt('agent_receipt_pages_required')
        for references in pages.values():
            if not isinstance(references,list) or not references or any(
                    not isinstance(page,dict) or type(page.get('page')) is not int or page['page']<1
                    or not isinstance(page.get('page_image_sha256'),str)
                    or not re.fullmatch(r'[0-9a-f]{64}',page['page_image_sha256']) for page in references):
                raise Halt('agent_receipt_pages_required')

    def accept_agent_audit(self, receipt, *, audit_pages=None, source_entries=None):
        self.check_stop()
        stage = self.state['stage']
        if stage not in ('watchdog_content','watchdog_tags'):
            raise Halt('agent_audit_wrong_stage')
        tags = stage == 'watchdog_tags'
        item_id = receipt.get('binding', {}).get('item_id')
        item = next((item for item in self.watchdog_items(tags) if item['id']==item_id),None)
        if item is None:
            raise Halt('agent_audit_item_not_pending')
        previews = self.preview_bindings()
        source_entry = source_entries[item_id] if source_entries else None
        if tags and ingestion_tag_source.required(self) and source_entry is None:
            raise Halt('tag_source_required')
        self.require_agent_evidence(receipt, item, previews, binding=source_entry['binding'] if source_entry else None)
        if tags:
            pages = ingestion_tags.frozen_audit_pages(self) if audit_pages is None else audit_pages
            self.require_tag_audit_pages(receipt, item, previews, pages)
            if audit_pages is None:
                ingestion_tags.verify_audit_page_files(self, [pages[item_id]])
        verdict=receipt.get('verdict')
        required = ('tags',) if tags else ('number','stem','options','formulas','figures','children','answer')
        checks=receipt.get('checks')
        if (verdict not in ('pass','blocked') or not isinstance(checks,dict)
                or (verdict=='pass' and any(checks.get(name) is not True for name in required))
                or receipt.get('patches') or receipt.get('resolved_issue_ids')):
            raise Halt('agent_audit_checks_incomplete')
        visual = None
        if not tags and verdict=='pass':
            # Allow the Agent to inspect both pages directly for legacy runs.
            visual = {role+'_sha256':self.state['paper']['files'][role]['sha256']
                      for role in ('paper','answers')}
            visual.update(kind='agent_watchdog_visual', reviewer=receipt['reviewer'], note=receipt['note'],
                          document_sha256=receipt['binding']['document_sha256'])
        reviews=self.state.setdefault('reviews', {})
        try:
            if source_entry:
                packet, key = source_entry['packet'], 'watchdog_tags-'+item_id
            else:
                packet,key=self.watchdog_packet(item,tags,agent_visual=visual)
        except WaitingAgent:
            if verdict != 'blocked':
                raise Halt('visual_review_required') from None
            # A negative finding can stop the run without claiming visual completion.
            self.state.setdefault('blocked_agent_audits',[]).append(receipt)
            self.save(stop_guard=True)
            self.halt('watchdog_quality_failure: agent_audit_blocked')
            return {'item_id':item_id,'verdict':verdict}
        if key in reviews:
            if reviews[key].get('agent_receipt')==receipt:
                return {'item_id':item_id,'verdict':verdict}
            if reviews[key].get('agent_receipt'):
                raise Halt('agent_audit_already_received')
            self.state.setdefault('rejected_reviews', []).append({key:reviews[key]})
        reviews[key]={'fingerprint':canonical_sha256([stage,packet]),
                      'agent_receipt':receipt,
                      'result':{'verdict':verdict,'reason':'agent_audit_blocked','checks':checks}}
        if visual:
            self.state.setdefault('visual_receipts', {})[item_id]=visual
        self.state.pop('waiting_agent', None)
        if audit_pages is None:
            self.save(stop_guard=True, final_check=(
                (lambda: ingestion_tags.verify_audit_page_files(self, [pages[item_id]])) if tags else None))
        return {'item_id': item_id, 'verdict': verdict}

    def accept_tag_audit_batch(self, receipts):
        with ingestion_tag_source.snapshot(self):
            return self._accept_tag_audit_batch(receipts, self.tag_review_entries())

    def _accept_tag_audit_batch(self, receipts, source_entries):
        ids = [r.get('binding', {}).get('item_id') for r in receipts
               if isinstance(r, dict) and isinstance(r.get('binding'), dict)]
        if (len(ids) != len(receipts) or any(not isinstance(i, str) for i in ids)
                or len(ids) != len(set(ids))):
            raise Halt('invalid_agent_receipt_batch')
        pages = ingestion_tags.frozen_audit_pages(self)
        original = self.state
        self.state = copy.deepcopy(original)
        try:
            for receipt in receipts:
                self.accept_agent_audit(receipt, audit_pages=pages, source_entries=source_entries)
            scope = [pages[item_id] for item_id in ids]

            def recheck():
                ingestion_tags.verify_audit_page_files(self, scope)
                if source_entries:
                    ingestion_tag_source.source_files(self)

            if self.state != original:
                self.save(stop_guard=True, final_check=recheck)
            else:
                recheck()
        except BaseException:
            self.state = original
            raise
        return [{'index': index} for index in range(len(receipts))]

    def accept_agent_tag_proposal(self, receipt):
        result = ingestion_tags.first_submissions(self, [receipt])
        return {key: value for key, value in result['accepted'][0].items() if key != 'index'}

    def tag_proposals_from_receipt(self, receipt, item, previews):
        binding = self.audit_binding(item, previews, stage='generate_tags')
        self.require_agent_evidence(receipt, item, previews, binding=binding)
        entries = receipt.get('questions')
        if (not item['published_question_ids'] or not isinstance(entries, list)
                or any(not isinstance(e, dict) or not isinstance(e.get('question_id'), str) for e in entries)
                or sorted(e['question_id'] for e in entries) != sorted(item['published_question_ids'])):
            raise Halt('agent_tag_proposal_questions_changed')
        additions = {}
        for entry in entries:
            qid = entry['question_id']
            question = question_bank.question(self.repo, self.actor, qid)
            revision = question_bank.tag_revision(self.conn, qid)
            if (type(entry.get('question_version')) is not int or question['version'] != entry['question_version']
                    or type(entry.get('expected_revision')) is not int or revision != entry['expected_revision']):
                raise Halt('agent_tag_proposal_version_changed')
            if revision != 0 or ingestion_tags.tag_rows(self.conn, qid):
                raise Halt('manual_tags_preserved')
            selection = {}
            for family in ('knowledge', 'ability', 'literacy'):
                ids = entry.get(family)
                if (not isinstance(ids, list) or len(ids) > 3
                        or any(not isinstance(tid, str) for tid in ids) or len(set(ids)) != len(ids)):
                    raise Halt('invalid_tag_selection:'+family)
                try:
                    self.repo._assert_active_tags(self.actor['school_id'], family, ids)
                except ValueError as exc:
                    raise Halt('inactive_tag_catalog') from exc
                selection[family] = ids
            if not selection['knowledge']:
                raise Halt('knowledge_tags_required')
            additions[qid] = {'question_id': qid, 'question_version': question['version'],
                              'expected_revision': revision, **selection, 'candidate_id': None}
        return additions

    def require_agent_audits(self, stage):
        """Recheck unfinished write stages that previously relied on model audits."""
        if self.reviewer is not None:
            return
        accepted = {entry['agent_receipt']['binding']['item_id']
                    for entry in self.state.get('reviews', {}).values()
                    if entry.get('agent_receipt', {}).get('binding', {}).get('stage') == stage
                    and entry['result'].get('verdict') == 'pass'}
        done = self.state.get(stage+'_done', [])
        pending = [item_id for item_id in done if item_id not in accepted]
        if pending:
            self.state.setdefault('legacy_watchdog_done', {})[stage] = sorted(
                set(self.state.get('legacy_watchdog_done', {}).get(stage, [])) | set(pending))
            self.state[stage+'_done'] = [item_id for item_id in done if item_id in accepted]
            self.state['stage'] = stage
            raise WaitingAgent(pending)

    def tick(self):
        try:
            return self.advance()
        except WaitingAgent as pending:
            self.state['waiting_agent']={'stage':self.state['stage'],'item_ids':pending.item_ids}
            self.state.pop('inflight',None)
            self.save()
            return self.state['stage']

    def advance(self):
        self.check_stop()
        if self.state.get('verified_publication') and verified_paper.reconcile(self):
            return verified_paper.TERMINAL_STAGE
        stage = self.state['stage']
        if stage == 'generate_tags':
            ingestion_tags.require_editable_pending(self)
        self.state['heartbeat_at'] = time.time()
        if stage != 'adopt_tags':
            self.save()
        finished = True
        if stage in ('upload_paper', 'upload_answers'):
            role = 'paper' if stage == 'upload_paper' else 'answers'
            self.state[role+'_task'] = self.upload(role)
            self.state['wait_started_at'] = time.time()
        elif stage in ('wait_paper', 'wait_answers'):
            role = 'paper' if stage == 'wait_paper' else 'answers'
            task = ingestion.get_task(self.conn, self.actor, self.state[role+'_task'])
            if task['status'] in ('failed', 'cancelled'):
                raise Halt('conversion_failed: '+task['error_code'])
            finished = task['status'] in ('parsed', 'partially_parsed')
            if not finished and time.time()-self.state['wait_started_at'] > 1800:
                raise Halt('conversion_wait_timeout')
        elif stage == 'review_paper':
            finished = self.review_one('paper')
        elif stage == 'confirm_paper':
            items = self.validate_inventory()
            refs = [{'id': i['id'], 'expected_revision': i['review_revision']} for i in items]
            operation_name = stage if not self.state.get('deferred_items') else stage+'-'+canonical_sha256(refs)[:16]
            self.operation(operation_name, {'request_key': self.key(operation_name), 'items': refs}, lambda p: ingestion.confirm_paper_review(self.conn, self.actor, self.state['paper_task'], p))
        elif stage == 'attach_answers':
            self.state.pop('reviewed_paper', None)
            action = self.state.get('actions', {}).get(stage)
            if action:
                payload = action['payload']
            else:
                preview = ingestion.attach_answers(self.conn, self.actor, self.state['paper_task'], {'answer_task_id': self.state['answers_task']}, self.state['db'], include_html=False)
                deferred_numbers = {entry['number'] for entry in self.state.get('deferred_items', {}).values()}
                unresolved = [issue for issue in preview['issues'] if not (issue.get('answer_number') in deferred_numbers and (issue.get('code') == 'duplicate_answer_number' or (issue.get('code') == 'question_match_not_unique' and issue.get('count') == 0)))]
                if unresolved or len(preview['matches']) != len(self.items()):
                    raise Halt('answer_mapping_incomplete_or_ambiguous')
                payload = {'answer_task_id': self.state['answers_task'], 'request_key': self.key(stage),
                           'mappings': [{k: m[k] for k in ('item_id','answer_number','expected_revision')} for m in preview['matches']]}
            self.operation(stage, payload, lambda p: ingestion.attach_answers(self.conn, self.actor, self.state['paper_task'], p, self.state['db']))
            # Attaching answers intentionally invalidates the earlier document hashes.
            self.state.pop('reviewed_paper', None)
        elif stage == 'review_answers':
            finished = self.review_one('answers')
        elif stage == 'watchdog_content':
            finished = self.watchdog_one()
        elif stage == 'publish':
            # Cover existing controlled runs as well as dated gaokao manifests copied to another directory.
            if (not self.state.get('verified_publication')
                    and (self.directory.name.startswith('gaokao-')
                         or re.search(r'20[0-9]{2}\s*年\s*(?:新?高考|普通高等学校招生全国统一考试)',
                                      self.state['paper']['title']))):
                raise Halt('verified_publication_arm_required')
            items = self.validate_inventory()
            if set(self.state.get('watchdog_content_done', [])) != set(self.state['sample']):
                raise Halt('watchdog_not_complete')
            if not any(item['published_question_ids'] for item in items):
                self.require_agent_audits('watchdog_content')
            # Do not use reviewed=True: it would auto-resolve every remaining warning.
            payload = {'request_key': self.key(stage), 'items': [{'id': i['id'], 'expected_revision': i['review_revision']} for i in items]}
            if self.state.get('verified_publication'):
                result = self.operation(stage, payload, lambda p: verified_paper.publish(self, p))
                verified_paper.verify_result(self, result)
            else:
                result = self.operation(stage, payload, lambda p: ingestion.confirm_candidates(self.conn, self.actor, self.state['paper_task'], p))
            self.state['publication'] = result
        elif stage == 'generate_tags':
            proposals = self.state.setdefault('tag_proposals', {})
            waiting = [item['id'] for item in self.items()
                       if any(qid not in proposals for qid in item['published_question_ids'])]
            if waiting:
                raise WaitingAgent(waiting)
        elif stage == 'watchdog_tags':
            finished = self.watchdog_one(True)
        elif stage == 'adopt_tags':
            if set(self.state.get('watchdog_tags_done', [])) != set(self.state['sample']):
                raise Halt('tag_watchdog_not_complete')
            items = self.validate_inventory()
            bound_source = ingestion_tag_source.required(self)
            audited = self.reviewer is None or bound_source
            # A committed adoption replays the journal and exact tag postimage.
            record = ingestion_tags.adoption_journal(self.conn, self.state) if audited else None
            prior = self.state.get('actions', {}).get(stage)
            seal = None
            if audited and record is None:
                seal, _ = self.require_current_tag_audits(items)
            entries = [{k: v for k,v in e.items() if k != 'candidate_id'} for e in self.state['tag_proposals'].values()]
            if self.reviewer is None and not any(self.adoption_matches(entries)):
                self.require_agent_audits('watchdog_tags')
            payload = {'entries': entries, 'journal_version': 1}
            if self.state.get('pending_tag_history'):
                payload['pending_sha256'] = ingestion_tags.pending_digest(self.state)
            if bound_source:
                if record is not None:
                    seal = record.get('source_packet_sha256')
                    if not seal and prior:
                        seal = prior['payload'].get('source_packet_sha256')
                if not seal or (prior and prior['payload'].get('source_packet_sha256') != seal):
                    raise Halt('tag_source_evidence_changed')
                payload['source_packet_sha256'] = seal
            if prior and prior['payload'].get('entries') != entries:
                raise Halt('tag_adoption_request_changed')
            if prior or not audited:
                self.operation(stage, payload, self.adopt)
            else:
                # The SQLite journal owns crash recovery. Leave state.json untouched
                # until the tags, their preimages and the audit checks commit together.
                result = self.adopt(payload, require_audits=True)
                self.state.setdefault('actions', {})[stage] = {'payload': payload, 'result': result}
        elif stage == 'verify':
            if ingestion_tags.check_adopted_tags(self.conn, self.state):
                raise Halt('tag_adoption_already_compensated')
            items = self.validate_inventory()
            if any(not i['published_question_ids'] for i in items):
                raise Halt('publication_missing')
            for qid, proposal in self.state['tag_proposals'].items():
                if self.repo.get_question(qid)['version'] != proposal['question_version'] or question_bank.tag_revision(self.conn, qid) != proposal['expected_revision']+1:
                    raise Halt('final_version_changed')
                actual = self.repo.tags_for_question(qid)
                for family in ('knowledge','ability','literacy'):
                    if sorted(t['tag_id'] for t in actual if t['tag_type'] == family) != sorted(proposal[family]):
                        raise Halt('final_tag_readback_mismatch')
            by_id = {item['id']: item for item in items}
            self.state['report'] = {'main_questions': len(items), 'answer_units': sum(len(i['published_question_ids']) for i in items),
                'sample': self.state['sample'], 'partial': self.state['paper'].get('partial', False),
                'omitted_subquestions': [{'number': by_id[item_id]['document']['number'], **entry}
                    for item_id, omission in self.state.get('child_omissions', {}).items()
                    for entry in omission.get('reasons', []) if item_id in by_id],
                'scope': 'question_bank_only', 'deferred_items': [{'number':v['number'],'reason':v['reason']} for v in self.state.get('deferred_items',{}).values()], 'visual_receipts': len(self.state.get('visual_receipts', {})),
                'watchdog_independence': 'source-bound audit receipts; historical checkpoints retained'}
            if 'preamble_figure_reviews' in self.state:
                self.state['report']['preamble_figure_reviews'] = self.state['preamble_figure_reviews']
            atomic_json(self.directory/'report.json', self.state['report'], before_replace=self.check_stop)
        elif stage == 'complete':
            return stage
        else:
            raise Halt('unknown_stage')
        self.check_stop()
        self.state.pop('waiting_agent', None)
        if finished:
            self.state['stage'] = STAGES[STAGES.index(stage)+1]
        self.save()
        return self.state['stage']

    def adoption_matches(self, entries):
        matches = []
        for entry in entries:
            qid = entry['question_id']
            actual = self.repo.tags_for_question(qid)
            same = all(sorted(t['tag_id'] for t in actual if t['tag_type'] == family) == sorted(entry[family])
                       for family in ('knowledge','ability','literacy'))
            matches.append(same and question_bank.tag_revision(self.conn, qid) == entry['expected_revision']+1
                           and self.repo.get_question(qid)['version'] == entry['question_version'])
        return matches

    def require_independent_tag_reviewer(self, receipt):
        proponents = {r['reviewer'].strip().casefold()
                      for r in self.state.get('agent_tag_proposal_receipts', {}).values()}
        proponents.update(r['reviewer'].strip().casefold() for r in self.state.get('tag_corrections', []))
        if receipt['reviewer'].strip().casefold() in proponents:
            raise Halt('tag_watchdog_requires_independent_reviewer')

    def require_tag_audit_pages(self, receipt, item, previews, pages):
        item_id = item['id']
        proposal = self.state['agent_tag_proposal_receipts'].get(item_id)
        if not proposal or item_id not in pages:
            raise Halt('tag_audit_pages_changed')
        self.require_agent_evidence(proposal, item, previews, binding=self.audit_binding(item, previews, stage='generate_tags'))
        if (sorted(entry['question_id'] for entry in proposal['questions']) != sorted(item['published_question_ids'])
                or ingestion_tags.page_map(receipt.get('pages')) != pages[item_id]):
            raise Halt('tag_audit_pages_changed')
        self.require_independent_tag_reviewer(receipt)

    def require_current_tag_audits(self, items):
        with ingestion_tag_source.snapshot(self):
            source_entries = self.tag_review_entries(items)
            scope = self._require_current_tag_audits(items, source_entries)
            seal = next(iter(source_entries.values()))['binding']['source_packet_sha256'] if source_entries else None
            return seal, scope

    def _require_current_tag_audits(self, items, source_entries):
        previews = self.preview_bindings()
        pages = ingestion_tags.frozen_audit_pages(self)
        if ingestion_tags.require_bound_audits(self.state):
            done = ingestion_tags.required_audit_ids(self, items, require_done=True)
        else:
            done = set(self.state.get('sample', []))
            if not done or not done <= {item['id'] for item in items}:
                raise Halt('tag_watchdog_sample_changed')
        for item in items:
            if item['id'] not in done:
                continue
            if source_entries:
                entry = source_entries[item['id']]
                packet, key, binding = entry['packet'], 'watchdog_tags-'+item['id'], entry['binding']
            else:
                packet, key = self.watchdog_packet(item, True)
                binding = self.audit_binding(item, previews, stage='watchdog_tags')
            saved = self.state.get('reviews', {}).get(key, {})
            receipt = saved.get('agent_receipt', {})
            if (saved.get('fingerprint') != canonical_sha256(['watchdog_tags', packet])
                    or saved.get('result', {}).get('verdict') != 'pass'
                    or receipt.get('verdict') != 'pass' or receipt.get('checks', {}).get('tags') is not True):
                raise Halt('tag_watchdog_receipt_changed')
            self.require_agent_evidence(receipt, item, previews, binding=binding)
            self.require_tag_audit_pages(receipt, item, previews, pages)
        scope = [pages[item_id] for item_id in done]
        ingestion_tags.verify_audit_page_files(self, scope)
        return scope

    def adopt(self, payload, *, require_audits=False):
        return ingestion_tags.adopt(self, payload, require_audits=require_audits)


def create_run(directory, db, actor_id, paper, review_provider_id=None, vision_provider_id=None):
    directory = Path(directory)
    # Only initial creation may introduce a lock. A retry of create against an
    # established run must not become a way to replace a lost lock.
    if entry(directory/'state.json') is not None:
        raise Halt('run_already_exists')
    if stopped(directory):
        raise Halt('watchdog_stop')
    if paper.get('issues') or not paper.get('expected_numbers') or set(paper.get('files', {})) != {'paper','answers'}:
        raise Halt('manifest_requires_unambiguous_paper_answers_and_expected_numbers')
    for info in paper['files'].values():
        if digest_file(info['path']) != info['sha256']:
            raise Halt('source_file_changed')
    if not Path(db).is_file():
        raise Halt('database_missing')
    conn = connect(db)
    try:
        actor = PhysicsRepository(conn)._require_question_bank_actor(actor_id)
        school_id = actor['school_id']
    finally:
        conn.close()
    with locked(directory, create=True):
        if entry(directory/'state.json') is not None:
            raise Halt('run_already_exists')

        def guard():
            check_lock(directory)
            if stopped(directory):
                raise Halt('watchdog_stop')

        guard()
        atomic_json(directory/'state.json', {'version': VERSION, 'run_id': os.urandom(16).hex(),
            'db': str(Path(db).resolve()), 'actor_id': actor_id, 'school_id': school_id, 'paper': paper,
            'review_provider_id': review_provider_id, 'vision_provider_id': vision_provider_id, 'stage': STAGES[0], 'created_at': time.time(), 'updated_at': time.time()},
            before_replace=guard)


def read_only_db(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute('begin')
    return conn


def public_stage(stage):
    return stage if stage in (*STAGES, verified_paper.TERMINAL_STAGE) else 'unknown_stage'


def public_waiting(state):
    waiting = state.get('waiting_agent')
    if waiting is None or waiting == {}:
        return None
    if not isinstance(waiting, dict) or not isinstance(waiting.get('item_ids'), list):
        raise Halt('invalid_run_state')
    ids = waiting['item_ids']
    if state['stage'] in AGENT_WAIT_STAGES and waiting.get('stage') == state['stage'] and ids:
        return {'stage': public_stage(state['stage']), 'items': len(ids)}
    return None


def monitor(directory, stale_seconds=600):
    """Watch while a runner holds the lock, fencing observations to its inode."""
    directory = Path(directory).resolve()
    with observe_lock(directory) as (_, verify):
        return _monitor(directory, stale_seconds, verify)


def _monitor(directory, stale_seconds, verify):
    state = json.loads((directory/'state.json').read_text())
    if stopped(directory):
        return {'stage': public_stage(state['stage']), 'stopped': True, 'reason': 'watchdog_stop'}
    reason = None
    compensated = None
    awaiting_receipts = public_waiting(state)
    if state['stage'] not in ('complete', verified_paper.TERMINAL_STAGE) and not awaiting_receipts and time.time()-state['updated_at'] > stale_seconds:
        reason = 'runner_stale'
    for role, info in state['paper']['files'].items():
        if not Path(info['path']).is_file() or digest_file(info['path']) != info['sha256']:
            reason = 'source_file_changed'
    stage = state['stage']
    if stage not in STAGES and stage != verified_paper.TERMINAL_STAGE:
        reason = 'unknown_stage'
    if stage in ('generate_tags','watchdog_tags','adopt_tags','verify','complete') or state.get('verified_publication'):
        conn = read_only_db(state['db'])
        try:
            stage = verified_paper.effective_stage(conn, state)
            published = stage in ('generate_tags','watchdog_tags','adopt_tags','verify','complete')
            if stage == verified_paper.TERMINAL_STAGE and reason == 'runner_stale':
                reason = None
            for item_id, fingerprint in (state.get('reviewed_answers', {}).items() if published else ()):
                rows = conn.execute("""select r.document_json from question_content_groups g
                    join question_content_revisions r on r.id=g.current_revision_id
                    where g.source_item_id=? and g.school_id=?""", (item_id, state['school_id'])).fetchall()
                if len(rows) != 1 or canonical_sha256(json.loads(rows[0][0])) != fingerprint:
                    reason = 'published_content_drift'
            if stage in ('verify', 'complete'):
                try:
                    compensated = ingestion_tags.check_adopted_tags(conn, state)
                except Halt as exc:
                    reason = failure_code(exc)
                else:
                    if compensated is None and stage == 'complete':
                        for qid, proposal in state.get('tag_proposals', {}).items():
                            rows = conn.execute('select tag_type,tag_id from question_tags where question_id=? and enabled=1', (qid,)).fetchall()
                            if any(sorted(t[1] for t in rows if t[0] == family) != sorted(proposal[family]) for family in ('knowledge','ability','literacy')):
                                reason = 'published_tags_drift'
        finally:
            conn.close()
    if reason:
        atomic_json(directory/'STOP.json', {'reason': reason, 'at': time.time(), 'stage': public_stage(stage)},
                    exclusive=True, before_replace=verify)
    has_stop = stopped(directory)
    result = {'stage': public_stage(stage), 'stopped': has_stop, 'reason': reason or ('watchdog_stop' if has_stop else None)}
    if compensated:
        result['compensated_questions'] = compensated
    return result


def read_stop_for_resume(path, original):
    if not stat.S_ISREG(original.st_mode):
        raise Halt('stop_entry_invalid')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, original):
            raise Halt('stop_entry_changed')
        data = stream.read(RESUME_STOP_LIMIT+1)
        if len(data) > RESUME_STOP_LIMIT:
            raise Halt('stop_entry_invalid')
        return data


def finish_resume(pipeline, record):
    directory = pipeline.directory
    before = directory/'resume.before.json'
    if not resume_matches(directory, record, before.name) or digest_file(pipeline.path) != record['after_sha256']:
        raise Halt('stop_resume_interrupted')
    check_lock(directory)
    if entry(directory/'STOP.json') is not None or entry(directory/'STOP.resume') is not None:
        raise Halt('stop_entry_changed')
    os.replace(before, directory/RESUME_BEFORE)
    sync_directory(directory)


def resume_run(pipeline, reason, agent_handoff, lock_info):
    if verified_paper.effective_stage(pipeline.conn, pipeline.state) == verified_paper.TERMINAL_STAGE:
        raise Halt('rolled_back_run_is_final')
    if len(reason.strip()) < 8:
        raise Halt('resume_reason_required')
    stop_path = pipeline.directory/'STOP.json'
    held_path = pipeline.directory/'STOP.resume'
    before_path = pipeline.directory/'resume.before.json'
    request = canonical_sha256([reason, agent_handoff])
    previous = resume_record(pipeline.directory)
    stopped_entry = entry(stop_path)
    if entry(held_path) is not None or entry(before_path) is not None:
        if (previous is None or previous.get('request_sha256') != request
                or stopped_entry is not None or entry(held_path) is not None):
            raise Halt('stop_resume_interrupted')
        finish_resume(pipeline, previous)
        return 'resumed'
    history = pipeline.state.get('resumes', [])
    if previous is not None:
        if not resume_matches(pipeline.directory, previous):
            raise Halt('stop_resume_interrupted')
        # Committed request identity belongs to the archive and history. Normal
        # runner progress may change state.json, including a new audit wait.
        if (previous['request_sha256'] == request
                or any(item.get('request_sha256') == request for item in history)):
            return 'already_resumed'
    stop_sha = None
    if stopped_entry is not None:
        original_stop = read_stop_for_resume(stop_path, stopped_entry)
        stop_sha = hashlib.sha256(original_stop).hexdigest()
        original_reason = str(json.loads(original_stop).get('reason', ''))
        legacy_auto_resume = (original_reason.startswith('LLMProviderError')
                              or original_reason == 'conversion_wait_timeout')
        if legacy_auto_resume and not agent_handoff:
            raise Halt('explicit_agent_handoff_required')
    for item_id in pipeline.state.get('agent_visual_paper_corrections', {}):
        pipeline.state.get('reviewed_paper', {}).pop(item_id, None)
    history = pipeline.state.setdefault('resumes', [])
    if previous is not None and history:
        history[-1].setdefault('request_sha256', previous['request_sha256'])
    history.append({'at': time.time(), 'reason': reason, 'request_sha256': request})
    reviews = pipeline.state.get('reviews', {})
    prefix = {'review_paper': 'paper-', 'review_answers': 'answers-',
        'watchdog_content': 'watchdog_content-', 'watchdog_tags': 'watchdog_tags-'}.get(pipeline.state['stage'])
    failed = {k: v for k,v in reviews.items() if v['result'].get('verdict') != 'pass' or (prefix and k.startswith(prefix) and not v.get('agent_receipt'))}
    if failed:
        pipeline.state.setdefault('rejected_reviews', []).append(failed)
        for key in failed:
            del reviews[key]
    pipeline.state.pop('waiting_agent',None)
    pipeline.state.pop('inflight',None)

    def check_original_stop():
        check_lock(pipeline.directory)
        if stopped_entry is not None:
            require_same_entry(stop_path, stopped_entry, 'stop_entry_changed')
        elif entry(stop_path) is not None:
            raise Halt('watchdog_stop')

    def check_held_stop():
        check_lock(pipeline.directory)
        if stopped_entry is not None:
            require_same_entry(held_path, stopped_entry, 'stop_entry_changed')
        if entry(stop_path) is not None:
            raise Halt('stop_entry_changed')

    def prepare_commit():
        check_original_stop()
        if stopped_entry is not None:
            # Keep the stop effective throughout the two-file commit. A competing
            # STOP is never unlinked. Both recovery markers are recognized as STOP.
            os.rename(stop_path, held_path)
        check_held_stop()

    check_original_stop()
    os.link(pipeline.path, before_path)
    sync_directory(pipeline.directory)
    pipeline.state['updated_at'] = time.time()
    try:
        before_inode = inode_id(before_path.stat())
        before_sha = resume_archive_sha(before_path, before_inode, RESUME_STATE_LIMIT)
        atomic_json(pipeline.path, pipeline.state, before_replace=prepare_commit)
        check_held_stop()
    except Exception:
        # If the runner lock was replaced, leave the durable before-image and
        # stop hold for an operator. The old owner must do no further writes.
        check_lock(pipeline.directory)
        if not os.path.samestat(pipeline.path.stat(), before_path.stat()):
            os.replace(before_path, pipeline.path)
        else:
            before_path.unlink()
        sync_directory(pipeline.directory)
        raise
    if stopped_entry is not None:
        check_held_stop()
        if hashlib.sha256(read_stop_for_resume(held_path, stopped_entry)).hexdigest() != stop_sha:
            raise Halt('stop_entry_changed')
        os.replace(held_path, pipeline.directory/RESUME_STOP)
        sync_directory(pipeline.directory)

    def before_finish():
        check_lock(pipeline.directory)
        if entry(stop_path) is not None or entry(held_path) is not None:
            raise Halt('stop_entry_changed')

    # The active before-image remains a stop until the final rename. The
    # durable record fences that commit to the original lock and archived
    # inode, so a replacement lock cannot inherit permission to run.
    record = {
        'version': 1, 'lock_inode': inode_id(lock_info), 'before_inode': before_inode,
        'before_sha256': before_sha, 'after_sha256': digest_file(pipeline.path),
        'stop_inode': inode_id(stopped_entry) if stopped_entry is not None else None,
        'stop_sha256': stop_sha, 'request_sha256': request,
    }
    atomic_json(pipeline.directory/RESUME_RECORD, record, before_replace=before_finish)
    finish_resume(pipeline, record)
    return 'resumed'


def resume_locked(args):
    with locked(args.run, create=False) as lock:
        pipeline = Pipeline(args.run, read_only=True)
        try:
            outcome = resume_run(pipeline, args.reason, args.agent_handoff, os.fstat(lock.fileno()))
        finally:
            pipeline.close()
    if stopped(pipeline.directory):
        raise Halt('watchdog_stop')
    emit_json({'status': outcome})



def tag_maintenance(args):
    read_only = args.command in ('tag-preflight', 'tag-q3-source', 'tag-install-audit-page') or (
        args.command == 'tag-compensate' and args.expect_compensation_sha is None)
    try:
        with locked(args.run, create=False):
            pipeline = Pipeline(args.run, read_only=read_only, expected_db=args.expect_db)
            try:
                if args.command == 'tag-preflight':
                    current, _ = ingestion_tags.read_batch(Path(args.current_receipt), args.expect_current_receipt_sha)
                    candidate, sha = ingestion_tags.read_batch(Path(args.receipt), args.expect_receipt_sha)
                    result = ingestion_tags.preflight(pipeline, current, candidate, args.expect_publication_sha)
                    result['receipt_sha256'] = sha
                elif args.command == 'tag-q3-source':
                    result = ingestion_tag_source.change(pipeline, args.operation, args.expect_publication_sha,
                                                         args.expect_packet_sha, args.expect_correction_sha)
                elif args.command == 'tag-install-audit-page':
                    image = Path(args.image)
                    ingestion_tags.install_audit_page(pipeline, args.role, args.page, image.parent.resolve()/image.name)
                    result = {'status': 'installed'}
                elif args.command == 'tag-compensate':
                    result = ingestion_tags.compensate(pipeline, args.question_id, args.expect_compensation_sha)
                elif args.command == 'tag-restore-pending':
                    result = ingestion_tags.transition(pipeline, args.expect_pending_sha,
                                                       publication_sha=args.expect_publication_sha)
                else:
                    receipts, sha = ingestion_tags.read_batch(Path(args.receipt), args.expect_receipt_sha)
                    result = ingestion_tags.transition(pipeline, args.expect_pending_sha, receipts, sha,
                                                       publication_sha=args.expect_publication_sha)
                if args.command != 'tag-install-audit-page':
                    pipeline.check_stop()
            finally:
                pipeline.close()
        emit_json(result)
        return 0
    except (Halt, DomainError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        emit_json({'status': 'blocked', 'reason': failure_code(exc)})
        return 2


def require_non_page_output(path):
    path = Path(path).absolute()
    if any(ingestion_tags.AUDIT_PAGES in value.parts for value in (path, path.resolve())):
        raise Halt('tag_audit_page_file_changed')


def export_agent_packet(args):
    require_non_page_output(args.output)
    with locked(args.run, create=False):
        pipeline = Pipeline(args.run)
        try:
            stage = pipeline.state['stage']

            def guard():
                pipeline.check_stop()
                if stage == 'watchdog_tags' and ingestion_tag_source.required(pipeline):
                    ingestion_tag_source.source_files(pipeline)
                require_non_page_output(args.output)

            with ingestion_tag_source.snapshot(pipeline):
                atomic_json(args.output, pipeline.agent_packet(), before_replace=guard)
        finally:
            pipeline.close()
    emit_json({'stage': public_stage(stage)})


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == 'daily-training':
        from .daily_training import main as daily_training
        return daily_training(argv[1:])
    return formal_main(argv)


@structured_cli
def formal_main(argv):
    parser = BatchArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('daily-training', help='默认日常训练：目录配对、按题批改和未发布作答导入')
    p = sub.add_parser('inventory'); p.add_argument('roots', nargs='+'); p.add_argument('--output', required=True)
    p = sub.add_parser('create'); p.add_argument('--manifest', required=True); p.add_argument('--index', type=int, required=True)
    p.add_argument('--db', required=True); p.add_argument('--actor', required=True); p.add_argument('--run', required=True); p.add_argument('--review-provider-id'); p.add_argument('--vision-provider-id')
    p = sub.add_parser('run'); p.add_argument('--run', required=True); p.add_argument('--steps', type=int, default=1); p.add_argument('--interval', type=float, default=2)
    p = sub.add_parser('watchdog'); p.add_argument('--run', required=True); p.add_argument('--stale-seconds', type=int, default=600)
    p = sub.add_parser('status'); p.add_argument('--run', required=True)
    p = sub.add_parser('resume'); p.add_argument('--run', required=True); p.add_argument('--reason', required=True)
    p.add_argument('--agent-handoff', action='store_true')
    p = sub.add_parser('defer-item'); p.add_argument('--run', required=True); p.add_argument('--item-id', required=True); p.add_argument('--reason', required=True)
    p = sub.add_parser('visual-receipt'); p.add_argument('--run', required=True); p.add_argument('--receipt', required=True)
    p = sub.add_parser('agent-paper-review'); p.add_argument('--run', required=True); p.add_argument('--receipt', required=True)
    p = sub.add_parser('agent-preamble-review'); p.add_argument('--run', required=True); p.add_argument('--receipt', required=True)
    p = sub.add_parser('agent-paper-correction'); p.add_argument('--run', required=True); p.add_argument('--receipt', required=True)
    p = sub.add_parser('agent-answer-review'); p.add_argument('--run', required=True); p.add_argument('--receipt', required=True)
    p = sub.add_parser('agent-answer-correction'); p.add_argument('--run', required=True); p.add_argument('--receipt', required=True)
    p = sub.add_parser('agent-tag-review'); p.add_argument('--run', required=True); p.add_argument('--receipt', required=True)
    p = sub.add_parser('agent-packet'); p.add_argument('--run', required=True); p.add_argument('--output', required=True)
    p = sub.add_parser('agent-receipts'); p.add_argument('--run', required=True); p.add_argument('--receipt', required=True)
    p.add_argument('--expect-pending-sha'); p.add_argument('--expect-receipt-sha'); p.add_argument('--expect-publication-sha'); p.add_argument('--expect-db')
    p = sub.add_parser('tag-restore-pending'); p.add_argument('--run', required=True)
    p.add_argument('--expect-pending-sha', required=True); p.add_argument('--expect-publication-sha'); p.add_argument('--expect-db')
    p = sub.add_parser('tag-preflight'); p.add_argument('--run', required=True); p.add_argument('--expect-db', required=True)
    p.add_argument('--current-receipt', required=True); p.add_argument('--expect-current-receipt-sha', required=True)
    p.add_argument('--receipt', required=True); p.add_argument('--expect-receipt-sha', required=True)
    p.add_argument('--expect-publication-sha')
    p = sub.add_parser('tag-compensate'); p.add_argument('--run', required=True)
    p.add_argument('--question-id', action='append'); p.add_argument('--expect-compensation-sha'); p.add_argument('--expect-db')
    p = sub.add_parser('tag-q3-source'); p.add_argument('--run', required=True); p.add_argument('--expect-db', required=True)
    p.add_argument('--operation', choices=('apply', 'restore'), required=True)
    p.add_argument('--expect-publication-sha', required=True); p.add_argument('--expect-packet-sha', required=True)
    p.add_argument('--expect-correction-sha')
    p = sub.add_parser('tag-install-audit-page'); p.add_argument('--run', required=True); p.add_argument('--expect-db', required=True)
    p.add_argument('--role', choices=('paper', 'answers'), required=True); p.add_argument('--page', type=int, required=True)
    p.add_argument('--image', required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'inventory':
            require_non_page_output(args.output)
            result = inventory(args.roots)
            atomic_json(args.output, result, before_replace=lambda: require_non_page_output(args.output))
            emit_json({'papers': len(result['papers']), 'ready': sum(not p['issues'] for p in result['papers'])}); return
        if args.command == 'create':
            manifest = json.loads(Path(args.manifest).read_text())
            if args.index < 0:
                raise Halt('invalid_manifest_index')
            create_run(args.run, args.db, args.actor, manifest['papers'][args.index], args.review_provider_id, args.vision_provider_id)
            emit_json({'status': 'created'}); return
        if args.command == 'watchdog':
            result = monitor(args.run, args.stale_seconds); emit_json(result); return 2 if result['stopped'] else 0
        if args.command == 'status':
            directory = Path(args.run).resolve()
            with observe_lock(directory):
                state = json.loads((directory/'state.json').read_text())
                result = {'stage': public_stage(state['stage']), 'stopped': stopped(directory),
                          'waiting_agent': public_waiting(state)}
            emit_json(result); return
        if (args.command in ('tag-preflight', 'tag-restore-pending', 'tag-compensate', 'tag-q3-source', 'tag-install-audit-page')
                or (args.command == 'agent-receipts' and args.expect_pending_sha is not None)):
            return tag_maintenance(args)
        if args.command == 'resume':
            return resume_locked(args)
        if args.command == 'agent-packet':
            return export_agent_packet(args)
        with locked(args.run, create=False):
            pipeline = Pipeline(args.run, expected_db=getattr(args, 'expect_db', None))
            try:
                if args.command == 'defer-item':
                    pipeline.defer_item(args.item_id, args.reason)
                    emit_json({'status': 'deferred'}); return
                reviews = {
                    'agent-answer-review': pipeline.accept_agent_answer_review,
                    'agent-answer-correction': pipeline.accept_agent_answer_correction,
                    'agent-tag-review': pipeline.accept_agent_tag_review,
                    'agent-paper-review': pipeline.accept_agent_paper_review,
                    'agent-preamble-review': pipeline.accept_agent_preamble_review,
                    'agent-paper-correction': pipeline.accept_agent_paper_correction,
                }
                if args.command in reviews:
                    reviews[args.command](json.loads(Path(args.receipt).read_text()))
                    emit_json({'status': 'accepted'}); return
                if args.command == 'visual-receipt':
                    raise Halt('use_source_bound_agent_review_or_audit')
                if args.command == 'agent-receipts':
                    pipeline.check_stop()
                    if args.expect_publication_sha is not None:
                        raise Halt('pending_tag_digest_required')
                    if pipeline.state['stage'] == 'generate_tags':
                        try:
                            receipts, _ = ingestion_tags.read_batch(Path(args.receipt), args.expect_receipt_sha)
                            result = ingestion_tags.first_submissions(pipeline, receipts)
                        except (Halt, DomainError, KeyError, TypeError, ValueError) as exc:
                            emit_json({'accepted': [], 'rejected': [{'reason': failure_code(exc, 'invalid_agent_receipt')}]})
                            return 2
                        emit_json({'accepted': [{'index': e['index'], 'questions': len(e['question_ids'])}
                                                for e in result['accepted']], 'rejected': []})
                        return 0
                    if args.expect_receipt_sha is not None:
                        raise Halt('tag_proposal_wrong_stage')
                    receipts=json.loads(Path(args.receipt).read_text())
                    if not isinstance(receipts,list) or not 1<=len(receipts)<=1000:
                        raise Halt('invalid_agent_receipt_batch')
                    handlers={'review_paper':pipeline.accept_agent_paper_review,
                              'review_answers':pipeline.accept_agent_answer_review,
                              'watchdog_content':pipeline.accept_agent_audit,
                              'watchdog_tags':pipeline.accept_agent_audit}
                    handler=handlers.get(pipeline.state['stage'])
                    if handler is None:
                        raise Halt('agent_receipts_wrong_stage')
                    if pipeline.state['stage'] == 'watchdog_tags':
                        try:
                            accepted = pipeline.accept_tag_audit_batch(receipts)
                        except (Halt, DomainError, KeyError, TypeError, ValueError) as exc:
                            emit_json({'accepted': [], 'rejected': [{'reason': failure_code(exc, 'invalid_agent_receipt')}]})
                            return 2
                        emit_json({'accepted': accepted, 'rejected': []})
                        return 0
                    accepted=[]; rejected=[]
                    for index,receipt in enumerate(receipts):
                        if stopped(pipeline.directory):
                            rejected.extend({'index':idx,'reason':'watchdog_stop'} for idx in range(index,len(receipts)))
                            break
                        try:
                            if not isinstance(receipt,dict):
                                raise Halt('invalid_agent_receipt')
                            item_id=receipt.get('item_id')
                            stage=pipeline.state['stage']
                            saved=pipeline.state.get('agent_visual_paper_receipts' if stage=='review_paper'
                                                     else 'agent_visual_answer_receipts',{}).get(item_id)
                            review=pipeline.state.get('reviewed_'+stage[7:],{})
                            if not (stage in ('review_paper', 'review_answers') and saved == receipt and item_id in review):
                                handler(receipt)
                            accepted.append({'index': index})
                        except (Halt,DomainError,KeyError,TypeError,ValueError) as exc:
                            pipeline.conn.rollback()
                            rejected.append({'index':index,'reason':failure_code(exc, 'invalid_agent_receipt')})
                    emit_json({'accepted': accepted, 'rejected': rejected})
                    return 2 if rejected else 0
                for _ in range(max(1, min(args.steps, 10000))):
                    stage = pipeline.tick()
                    waiting = public_waiting(pipeline.state)
                    check_lock(pipeline.directory)
                    emit_json({'stage': public_stage(stage), 'waiting_agent': waiting})
                    if stage in ('complete', verified_paper.TERMINAL_STAGE) or waiting:
                        break
                    time.sleep(max(0, min(args.interval, 30)))
            except Exception as exc:
                pipeline.conn.rollback()
                reason = failure_code(exc)
                if reason == 'tag_source_transition_unavailable':
                    emit_json({'status': 'blocked', 'reason': reason})
                    return 2
                pipeline.halt(reason)
                emit_json({'stopped': True, 'stage': public_stage(pipeline.state['stage']), 'reason': reason})
                return 2
            finally:
                pipeline.close()
    except (Halt, DomainError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError) as exc:
        emit_json({'error': failure_code(exc)}); return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
