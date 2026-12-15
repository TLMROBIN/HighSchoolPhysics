#!/usr/bin/env python3
"""Private sidecar history for agent-generated personal wrong-question books.

No application database writes. Exclusion is opt-in and scoped to each student.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from datetime import datetime, timezone

DEFAULT_HISTORY = Path(__file__).resolve().parents[1] / 'data' / 'wrong-book-export-history'


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def file_digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def question_ref(group):
    units = group.get('units', [])
    return {
        'assessment_id': str(group.get('assessment_id') or group.get('exam_id') or ''),
        'original_number': str(group.get('original_number') or group.get('number') or ''),
        'question_ids': sorted(set(group.get('question_ids', [])) |
                               {u['question_id'] for u in units}),
        'snapshot_ids': sorted(set(group.get('snapshot_ids', [])) |
                               {u['snapshot_id'] for u in units}),
    }


def record(manifest_path, catalog_path, history_dir, batch_id, label, export_date):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', batch_id):
        raise ValueError('Invalid batch ID')
    # Fail on invalid or ambiguous dates before writing history.
    datetime.strptime(export_date, '%Y-%m-%d')
    manifest, groups = read_json(manifest_path), read_json(catalog_path)
    catalog = {g['key']: g for g in groups}
    if len(catalog) != len(groups):
        raise ValueError('Duplicate catalog keys')
    students, seen = [], set()
    for row in manifest:
        sid, keys = row['student_id'], row['keys']
        if sid in seen or len(keys) != len(set(keys)) or row['total'] != len(keys):
            raise ValueError('Duplicate student/question or inconsistent question count')
        seen.add(sid)
        if not keys:
            continue
        pdf = Path(row['path'])
        with pdf.open('rb') as f:
            if f.read(5) != b'%PDF-':
                raise ValueError('Not a PDF artifact: %s' % pdf)
        questions = []
        for order, key in enumerate(keys, 1):
            group = catalog[key]
            ref = question_ref(group)
            if not ref['assessment_id'] or not ref['original_number'] or not ref['snapshot_ids'] or not ref['question_ids']:
                raise ValueError('Question has insufficient stable source identifiers')
            questions.append(dict(ref, local_number=order, source_key=key,
                                  assessment_title=group['title'], kind=group['kind'],
                                  score_rate_at_export=group['rate'],
                                  revision_ids=sorted({u['revision_id'] for u in group['units'] if u.get('revision_id')})))
        students.append(dict(student_id=sid, name=row['name'], class_name=row['class_name'],
                             artifact=dict(path=str(pdf.resolve()), sha256=file_digest(pdf),
                                           pages=row['pages'], mtime_ns=pdf.stat().st_mtime_ns),
                             questions=questions))
    if not students:
        raise ValueError('No exported questions to record')
    body = dict(schema_version=1, batch_id=batch_id, label=label, export_date=export_date,
                semantics='exported_only_not_completed_or_mastered',
                sources=dict(manifest_sha256=file_digest(manifest_path),
                             catalog_sha256=file_digest(catalog_path)), students=students)
    fingerprint = digest(body)
    root = Path(history_dir)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = root / (batch_id + '.json')
    if target.exists():
        prior = load_batch(target)
        if prior['content_sha256'] != fingerprint:
            raise ValueError('Batch already exists with different contents; choose a new batch ID')
        return prior, False
    payload = dict(body, content_sha256=fingerprint,
                   recorded_at=datetime.now(timezone.utc).isoformat())
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=root,
                                         prefix='.pending-', delete=False) as f:
            temporary = Path(f.name)
            json.dump(payload, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        # Publish atomically, refusing to overwrite an existing historical batch.
        os.link(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return payload, True


def load_batch(path):
    value = read_json(path)
    body = {k: v for k, v in value.items() if k not in ('recorded_at', 'content_sha256')}
    if body.get('schema_version') != 1 or digest(body) != value.get('content_sha256'):
        raise ValueError('Invalid or modified export history: %s' % path)
    return value


def load_history(history_dir=DEFAULT_HISTORY, batch_ids=None):
    root = Path(history_dir)
    paths = sorted(root.glob('*.json')) if root.exists() else []
    batches = [load_batch(path) for path in paths]
    if batch_ids is not None:
        selected = set(batch_ids)
        missing = selected - {b['batch_id'] for b in batches}
        if missing:
            raise ValueError('Unknown export batch: %s' % ', '.join(sorted(missing)))
        batches = [b for b in batches if b['batch_id'] in selected]
    return batches


def build_index(batches):
    index = {}
    for batch in batches:
        for student in batch['students']:
            ids = index.setdefault(student['student_id'], dict(question_ids=set(), snapshot_ids=set(), exam_numbers=set()))
            for q in student['questions']:
                ref = question_ref(q)
                ids['question_ids'].update(ref['question_ids'])
                ids['snapshot_ids'].update(ref['snapshot_ids'])
                if ref['assessment_id'] and ref['original_number']:
                    ids['exam_numbers'].add((ref['assessment_id'], ref['original_number']))
    return index


def already_exported(student_id, question, index):
    ids = index.get(student_id)
    if not ids:
        return False
    ref = question_ref(question)
    return bool(set(ref['question_ids']) & ids['question_ids'] or
                set(ref['snapshot_ids']) & ids['snapshot_ids'] or
                (ref['assessment_id'] and ref['original_number'] and
                 (ref['assessment_id'], ref['original_number']) in ids['exam_numbers']))


def filter_candidates(value, history_dir=DEFAULT_HISTORY, exclude_exported=False, batch_ids=None):
    batches = load_history(history_dir, batch_ids) if exclude_exported else []
    index = build_index(batches)
    students, removed = [], 0
    for student in value['students']:
        questions = student['questions']
        kept = [q for q in questions if not already_exported(student['student_id'], q, index)]
        removed += len(questions) - len(kept)
        # Never change the input data or the candidate ordering.
        updated = dict(student, questions=kept)
        if 'total' in updated:
            updated['total'] = len(kept)
        students.append(updated)
    return dict(value, students=students,
                history_filter=dict(exclude_exported=exclude_exported, removed_count=removed,
                                    batch_ids=[b['batch_id'] for b in batches]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--history-dir', type=Path, default=DEFAULT_HISTORY)
    sub = parser.add_subparsers(dest='command', required=True)
    register = sub.add_parser('record')
    for arg in ('manifest', 'catalog', 'batch-id', 'label', 'export-date'):
        register.add_argument('--' + arg, required=True)
    query = sub.add_parser('filter')
    query.add_argument('--input', required=True, type=Path)
    query.add_argument('--output', required=True, type=Path)
    query.add_argument('--exclude-exported', action='store_true')
    query.add_argument('--batch', action='append')
    sub.add_parser('summary')
    args = parser.parse_args()
    if args.command == 'record':
        batch, created = record(args.manifest, args.catalog, args.history_dir,
                                args.batch_id, args.label, args.export_date)
        result = dict(status='recorded' if created else 'already_recorded', batch_id=batch['batch_id'],
                      students=len(batch['students']),
                      question_placements=sum(len(s['questions']) for s in batch['students']),
                      path=str(args.history_dir / (batch['batch_id'] + '.json')))
    elif args.command == 'filter':
        if args.input.resolve() == args.output.resolve():
            raise ValueError('Output must not overwrite the input candidates')
        value = filter_candidates(read_json(args.input), args.history_dir, args.exclude_exported, args.batch)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        args.output.chmod(0o600)
        result = value['history_filter']
    else:
        batches = load_history(args.history_dir)
        result = dict(batches=len(batches), students=len({s['student_id'] for b in batches for s in b['students']}),
                      question_placements=sum(len(s['questions']) for b in batches for s in b['students']))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
