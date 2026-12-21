"""Receipts and precise undo for an explicitly selected complete paper run."""

import copy
import json
import sqlite3
import re
from hashlib import sha256

from . import document_ingestion as ingestion
from .batch_files import BatchArgumentParser, Halt, emit_json, failure_code, locked, structured_cli
from .document_models import canonical_sha256
from .errors import DomainError

VERSION = 1
PREPUBLICATION = ('review_answers', 'watchdog_content', 'publish')
TERMINAL_STAGE = 'rolled_back'


def arm(pipeline):
    pipeline.check_stop()
    state = pipeline.state
    if state['stage'] not in PREPUBLICATION or state.get('publication') or state.get('actions', {}).get('publish'):
        raise Halt('verified_publication_must_be_enabled_before_first_publish')
    if state.get('deferred_items') or state.get('child_omissions') or state['paper'].get('partial'):
        raise Halt('requires_complete_paper')
    if any(item['published_revision_id'] for item in pipeline.items()):
        raise Halt('requires_first_publication_without_reuse')
    if not state.get('verified_publication'):
        state['verified_publication'] = True
        pipeline.save()
    return {'status': 'armed', 'receipt_version': VERSION}


def _verify_sources(pipeline):
    c, actor, state = pipeline.conn, pipeline.actor, pipeline.state
    paper = ingestion._task_for_actor(c, actor, state['paper_task'], allow_admin=False)
    answers = ingestion._task_for_actor(c, actor, state['answers_task'], allow_admin=False)
    if paper['original_paper_id'] != answers['original_paper_id'] or paper['id'] == answers['id']:
        raise Halt('answer_task_mismatch')
    for role, task in (('paper', paper), ('answers', answers)):
        file = c.execute('select role,sha256,storage_key from document_files where id=? and school_id=?',
                         (task['input_document_id'], actor['school_id'])).fetchone()
        if not file or (file['role'], file['sha256']) != (role, state['paper']['files'][role]['sha256']):
            raise Halt('review_source_file_mismatch: '+role)
        pipeline.store.read(file['storage_key'], file['sha256'], max_bytes=50*1024*1024)
    return pipeline.preview_bindings()


def _verify_visual(pipeline, item, previews):
    state = pipeline.state
    item_id = item['id']
    action = state.get('actions', {}).get('answers-'+item_id, {})
    saved = action.get('result', {})
    receipt = state.get('agent_visual_answer_receipts', {}).get(item_id, {})
    payload = action.get('payload', {})
    if (saved.get('id') != item_id
            or payload.get('expected_revision') != item['review_revision'] - 1
            or receipt.get('item_id') != item_id
            or receipt.get('review_revision') != payload.get('expected_revision')
            or not pipeline.accepted_agent_visual_receipt(item, previews=previews)):
        return False
    request_hash = ingestion._save_candidate_request_hash(item_id, payload)
    return ingestion._operation_result(pipeline.conn, pipeline.actor, 'save_candidate',
                                       payload.get('request_key'), request_hash) == saved


def answer_span(span):
    return span.get('source_locator', {}).get('role') == 'answers'


def restore_sources(run, *, apply=False):
    """Restore only the exact answer spans in the accepted prepublication revision."""
    from .ingestion_pipeline import Pipeline

    with locked(run, create=False):
        pipeline = Pipeline(run)
        try:
            return _restore_sources(pipeline, apply)
        finally:
            pipeline.close()


def _restore_sources(pipeline, apply):
    c, actor, state = pipeline.conn, pipeline.actor, pipeline.state
    c.execute('begin immediate')
    try:
        pipeline.check_stop()
        if state['stage'] not in PREPUBLICATION:
            raise Halt('source_restore_requires_prepublication_stage')
        previews = _verify_sources(pipeline)
        groups = ingestion._answer_groups(c, actor, state['answers_task'], state['db'])
        changes = {}
        for item in pipeline.items():
            action = state.get('actions', {}).get('answers-'+item['id'], {})
            saved = action.get('result', {})
            approved = saved.get('document')
            current = item['document']
            if (item['published_revision_id'] or not isinstance(approved, dict)
                    or not _verify_visual(pipeline, {**item, 'document': approved}, previews)):
                raise Halt('accepted_answer_evidence_missing_or_stale: '+item['id'])
            source = ingestion._select_answer_candidate(groups.get(approved['number'], []), approved)
            if not source or not source['source_spans']:
                raise Halt('answer_source_unavailable: '+item['id'])
            proposed = copy.deepcopy(current)
            targets = [proposed, *proposed['children']]
            approved_targets = [approved, *approved['children']]
            if [x.get('key') for x in targets] != [x.get('key') for x in approved_targets]:
                raise Halt('answer_content_changed: '+item['id'])
            count = 0
            for target, expected in zip(targets, approved_targets):
                spans = target.get('source_spans', [])
                expected_spans = expected.get('source_spans', [])
                approved_answers = [span for span in expected_spans if answer_span(span)]
                attached_answers = [span for span in spans if answer_span(span)]
                if not approved_answers or any(span not in source['source_spans'] for span in approved_answers):
                    raise Halt('approved_answer_spans_incomplete: '+item['id'])
                if (any(span not in approved_answers for span in attached_answers)
                        or spans != [span for span in expected_spans if not answer_span(span) or span in attached_answers]):
                    raise Halt('answer_source_changed: '+item['id'])
                target['source_spans'] = expected_spans
                count += len(expected_spans) - len(spans)
            if proposed != approved:
                raise Halt('answer_content_changed: '+item['id'])
            if count:
                changes[item['id']] = count
                if apply:
                    c.execute('update parsed_question_items set document_json=? where id=?',
                              (ingestion.canonical_json(approved), item['id']))
                    ingestion._audit(c, actor, 'reviewed_answer_sources_restored', 'parsed_question_item', item['id'],
                                     {'review_revision': item['review_revision'], 'source_count': count,
                                      'document_sha256': canonical_sha256(approved), 'answer_task_id': state['answers_task']})
        pipeline.check_stop()
        if apply:
            c.commit()
        else:
            c.rollback()
        return changes
    except BaseException:
        c.rollback()
        raise


def _rows(c, table, column, values):
    if not values:
        return []
    marks = ','.join('?' for _ in values)
    return [dict(row) for row in c.execute(
        f'select rowid as _rowid,* from "{table}" where "{column}" in ({marks}) order by rowid', values)]


def _fingerprint(rows):
    return canonical_sha256([{key: sha256(value).hexdigest() if isinstance(value, bytes) else value
                              for key, value in row.items()} for row in rows])


def _scope(c, result):
    items = result['published']
    batch = [result['batch_id']]
    qids = [qid for item in items for qid in item['question_ids']]
    return {
        'parsed_question_items': _rows(c, 'parsed_question_items', 'import_batch_id', batch),
        'question_import_batches': _rows(c, 'question_import_batches', 'id', batch),
        'question_bank_imports': _rows(c, 'question_bank_imports', 'batch_id', batch),
        'paper_questions': _rows(c, 'paper_questions', 'paper_id', [result['paper_id']]),
        'papers': _rows(c, 'papers', 'id', [result['paper_id']]),
        'import_item_publications': _rows(c, 'import_item_publications', 'parsed_item_id',
                                         [item['item_id'] for item in items]),
        'question_content_bindings': _rows(c, 'question_content_bindings', 'question_id', qids),
        'exam_assets': _rows(c, 'exam_assets', 'question_id', qids),
        'content_asset_refs': _rows(c, 'content_asset_refs', 'revision_id', [item['revision_id'] for item in items]),
        'question_content_revisions': _rows(c, 'question_content_revisions', 'group_id', [item['group_id'] for item in items]),
        'question_content_groups': _rows(c, 'question_content_groups', 'source_item_id', [item['item_id'] for item in items]),
        'questions': _rows(c, 'questions', 'import_batch_id', batch),
    }


def publish(pipeline, payload):
    """Use the runner's persisted request and record the precise write set before commit."""
    c, actor, state = pipeline.conn, pipeline.actor, pipeline.state
    pipeline.check_stop()
    if (state['stage'] != 'publish' or not state.get('verified_publication')
            or state.get('deferred_items') or state.get('child_omissions') or state['paper'].get('partial')):
        raise Halt('requires_complete_paper_at_publish_stage')
    request_key = pipeline.key('publish')
    if payload.get('request_key') != request_key or payload.get('reviewed'):
        raise Halt('verified_publication_request_changed')
    before = {}
    preview_fingerprints = {}

    def record(task, entries, result):
        batch = [task['import_batch_id']]
        if result is None:
            pipeline.check_stop()
            items = pipeline.validate_inventory()
            sample = state.get('sample')
            if not sample or set(state.get('watchdog_content_done', [])) != set(sample):
                raise Halt('watchdog_not_complete')
            pipeline.require_agent_audits('watchdog_content')
            if entries != [{'id': item['id'], 'expected_revision': item['review_revision'],
                            'reuse_question_ids': {}} for item in items]:
                raise Halt('candidate_inventory_changed')
            previews = _verify_sources(pipeline)
            preview_fingerprints.update({role: info['preview_sha256'] for role, info in previews.items()})
            accepted = [review['agent_receipt']['binding'] for review in state.get('reviews', {}).values()
                        if review.get('agent_receipt') and review['result'].get('verdict') == 'pass']
            for item in items:
                if item['id'] in sample and dict(pipeline.audit_binding(item, previews),
                                                 stage='watchdog_content') not in accepted:
                    raise Halt('content_audit_stale: '+item['id'])
                if not _verify_visual(pipeline, item, previews):
                    raise Halt('combined_visual_review_stale: '+item['id'])
            rows = _rows(c, 'parsed_question_items', 'import_batch_id', batch)
            bank = _rows(c, 'question_bank_imports', 'batch_id', batch)
            batch_rows = _rows(c, 'question_import_batches', 'id', batch)
            if (len(batch_rows) != 1 or batch_rows[0]['school_id'] != actor['school_id']
                    or batch_rows[0]['original_paper_id'] != task['original_paper_id']
                    or any(row['school_id'] != actor['school_id'] or row['parse_task_id'] != task['id'] for row in rows)
                    or len(bank) != 1 or bank[0]['paper_id'] is not None
                    or bank[0]['import_mode'] != 'paper' or bank[0]['tagging_policy'] != 'question_bank'
                    or any(item['published_revision_id'] for item in items)
                    or {row['id'] for row in rows} != {item['id'] for item in items}
                    or _rows(c, 'questions', 'import_batch_id', batch)
                    or any(entry['reuse_question_ids'] for entry in entries)):
                raise Halt('requires_first_publication_without_reuse')
            before.update(parsed_question_items=rows, question_bank_imports=bank,
                          question_import_batches=batch_rows)
            return
        pipeline.check_stop()
        scope = _scope(c, result)
        published_ids = [qid for item in result['published'] for qid in item['question_ids']]
        paper_order = [row['question_id'] for row in sorted(scope['paper_questions'], key=lambda row: row['position'])]
        if (len(scope['papers']) != 1 or paper_order != published_ids
                or set(published_ids) != {row['id'] for row in scope['questions']}
                or any(item['already_published'] for item in result['published'])
                or any(tag.get('reason') != 'manage_in_question_bank' for tag in result['automatic_tagging'])):
            raise Halt('publication_receipt_incomplete')
        receipt = {'version': VERSION, 'run_id': state['run_id'], 'result': result, 'before': before,
                   'files': {role: item['sha256'] for role, item in state['paper']['files'].items()},
                   'previews': preview_fingerprints,
                   'fingerprints': {table: _fingerprint(rows) for table, rows in scope.items()}}
        c.execute('''create table if not exists verified_paper_undo(
            batch_id text primary key, actor_id text not null, school_id text not null, request_key text not null,
            receipt_json text not null, receipt_sha256 text not null,
            rolled_back integer not null default 0 check(rolled_back in (0,1)),
            unique(school_id,actor_id,request_key))''')
        c.execute('insert into verified_paper_undo values(?,?,?,?,?,?,0)',
                  (result['batch_id'], actor['id'], actor['school_id'], request_key,
                   ingestion.canonical_json(receipt), canonical_sha256(receipt)))
        pipeline.check_stop()

    result = ingestion.confirm_candidates(c, actor, state['paper_task'], payload, record_publication=record)
    verify_result(pipeline, result)
    return result


def _receipt(c, state):
    if not c.execute("select 1 from sqlite_schema where name='verified_paper_undo'").fetchone():
        return None
    request_key = 'pipeline-'+canonical_sha256([state['run_id'], 'publish'])[:48]
    row = c.execute(
        'select batch_id,receipt_json,receipt_sha256,rolled_back from verified_paper_undo '
        'where request_key=? and actor_id=? and school_id=?',
        (request_key, state['actor_id'], state['school_id']),
    ).fetchone()
    if row is None:
        return None
    batch_id, content, fingerprint, rolled_back = row
    receipt = json.loads(content)
    if (receipt.get('version') != VERSION or canonical_sha256(receipt) != fingerprint
            or receipt.get('run_id') != state['run_id'] or receipt['result']['batch_id'] != batch_id
            or receipt['result']['task_id'] != state['paper_task']
            or receipt.get('files') != {role: item['sha256'] for role, item in state['paper']['files'].items()}):
        raise Halt('publication_receipt_invalid')
    operation = c.execute(
        "select result_json from content_operation_keys where school_id=? and actor_id=? "
        "and operation='confirm_candidates' and request_key=?",
        (state['school_id'], state['actor_id'], request_key),
    ).fetchone()
    expected = {**receipt['result'], 'rolled_back': True} if rolled_back else receipt['result']
    if not operation or json.loads(operation[0]) != expected:
        raise Halt('publication_operation_changed')
    return receipt, fingerprint, rolled_back


def verify_result(pipeline, result):
    loaded = _receipt(pipeline.conn, pipeline.state)
    if loaded is None:
        raise Halt('publication_has_no_precise_undo_record')
    receipt, _, rolled_back = loaded
    if rolled_back or receipt['result'] != result:
        raise Halt('publication_receipt_or_result_changed')


def _summary(receipt):
    result = receipt['result']
    return {'batch_id': result['batch_id'], 'paper_id': result['paper_id'],
            'question_count': sum(len(item['question_ids']) for item in result['published']),
            'candidate_count': len(result['published']), 'receipt_version': VERSION}


def effective_stage(c, state):
    if state.get('verified_publication'):
        loaded = _receipt(c, state)
        if loaded is not None and loaded[2]:
            return TERMINAL_STAGE
    return state['stage']


def reconcile(pipeline):
    """SQLite is authoritative if the process died before replacing state.json."""
    if effective_stage(pipeline.conn, pipeline.state) != TERMINAL_STAGE:
        return False
    if pipeline.state['stage'] != TERMINAL_STAGE:
        receipt, _, _ = _receipt(pipeline.conn, pipeline.state)
        pipeline.state['publication_rollback'] = _summary(receipt)
        for key in ('publication', 'waiting_agent', 'inflight'):
            pipeline.state.pop(key, None)
        pipeline.state['stage'] = TERMINAL_STAGE
        pipeline.save()
    return True


def _check_json_references(c, scope, result, operation_row, *, tag_only=False):
    """Some durable references are serialized and have no SQLite foreign key."""
    identifiers = {result['paper_id']}
    for table in ('questions', 'papers', 'question_content_groups', 'question_content_revisions', 'exam_assets'):
        identifiers.update(row['id'] for row in scope[table])
    ids = json.dumps(sorted(identifiers))
    for (table,) in c.execute("select name from sqlite_schema where type='table' and name not like 'sqlite_%'"):
        if table in ('audit_events', 'verified_paper_undo'):
            continue
        excluded_rows = [row['_rowid'] for row in scope.get(table, [])]
        if table == 'content_operation_keys':
            excluded_rows.append(operation_row)
        name = '"' + table.replace('"', '""') + '"'
        for column in c.execute(f'pragma table_info({name})').fetchall():
            field_name = column['name']
            # Tag maintenance leaves the question, content revision and frozen
            # student trial intact. Whole-paper undo still scans both references.
            if tag_only and table == 'student_bank_trials' and field_name in ('question_id', 'revision_id'):
                continue
            if not field_name.endswith(('_json', '_id')):
                continue
            field = 't."' + field_name.replace('"', '""') + '"'
            if field_name.endswith('_json'):
                other = (f"exists(select 1 from json_tree(case when json_valid({field}) then {field} end) "
                         "where atom in (select value from json_each(?)))")
            else:
                other = f'{field} in (select value from json_each(?))'
            if c.execute(f"select 1 from {name} t where t.rowid not in (select value from json_each(?)) "
                         f"and {other} limit 1", (json.dumps(excluded_rows), ids)).fetchone():
                raise Halt(f'external_paper_reference: {table}.{field_name}')


def rollback(run, *, token=None):
    """Preview and optionally apply the exact inverse of one journaled publication."""
    from .ingestion_pipeline import Pipeline

    with locked(run, create=False):
        pipeline = Pipeline(run)
        try:
            return _rollback(pipeline, token)
        finally:
            pipeline.close()


def _verify_scope(pipeline, journal, previews):
    c = pipeline.conn
    result = journal['result']
    if {role: info['preview_sha256'] for role, info in previews.items()} != journal['previews']:
        raise Halt('publication_preview_files_changed')
    scope = _scope(c, result)
    if {table: _fingerprint(rows) for table, rows in scope.items()} != journal['fingerprints']:
        raise Halt('publication_rows_changed')
    receipt = c.execute(
        "select rowid,result_json from content_operation_keys where school_id=? and actor_id=? "
        "and operation='confirm_candidates' and request_key=?",
        (pipeline.actor['school_id'], pipeline.actor['id'], pipeline.key('publish')),
    ).fetchone()
    if not receipt or json.loads(receipt['result_json']) != result:
        raise Halt('publication_operation_changed')
    return scope, receipt['rowid']


def _rollback(pipeline, token):
    c, actor, state = pipeline.conn, pipeline.actor, pipeline.state
    c.execute('begin immediate')
    try:
        pipeline.check_stop()
        if not state.get('verified_publication'):
            raise Halt('publication_has_no_precise_undo_record')
        loaded = _receipt(c, state)
        if loaded is None:
            raise Halt('publication_has_no_precise_undo_record')
        journal, expected, rolled_back = loaded
        if token is not None and token != expected:
            raise Halt('rollback_preview_changed')
        result = journal['result']
        summary = _summary(journal)
        if rolled_back:
            c.rollback()
            reconcile(pipeline)
            return {**summary, 'status': 'already_rolled_back'}
        if (state['stage'] not in ('publish', 'generate_tags')
                or any(state.get(key) for key in ('tag_proposals', 'inflight', 'report'))
                or (pipeline.directory/'report.json').exists()):
            raise Halt('rollback_requires_publication_before_tag_work')
        pipeline.validate_inventory()
        previews = _verify_sources(pipeline)
        scope, operation_row = _verify_scope(pipeline, journal, previews)
        _check_json_references(c, scope, result, operation_row)

        # Count each expected row explicitly so unexpected cascades or trigger writes abort the whole inverse.
        started = c.total_changes
        affected = 0
        before = journal['before']
        for table in ('parsed_question_items', 'question_bank_imports', 'question_import_batches'):
            after = {row['_rowid']: row for row in scope[table]}
            for row in before[table]:
                rowid = row['_rowid']
                changed = {key: value for key, value in row.items() if after[rowid][key] != value}
                if changed:
                    assign = ','.join(f'"{key}"=?' for key in changed)
                    c.execute(f'update "{table}" set {assign} where rowid=?', (*changed.values(), rowid))
                    affected += 1
        groups = scope['question_content_groups']
        c.executemany('update question_content_groups set current_revision_id=null where rowid=?',
                      [(row['_rowid'],) for row in groups])
        affected += len(groups)
        for table in ('paper_questions', 'papers', 'import_item_publications', 'question_content_bindings',
                      'exam_assets', 'content_asset_refs', 'question_content_revisions',
                      'question_content_groups', 'questions'):
            rows = scope[table]
            c.executemany(f'delete from "{table}" where rowid=?', [(row['_rowid'],) for row in rows])
            affected += len(rows)
        if c.total_changes - started != affected or c.execute('pragma foreign_key_check').fetchone():
            raise Halt('unexpected_side_effect_or_foreign_key')
        pipeline.check_stop()
        if token is None:
            c.rollback()
            return {**summary, 'status': 'preview', 'token': expected}
        c.execute('update content_operation_keys set result_json=? where rowid=?',
                  (json.dumps({**result, 'rolled_back': True}), operation_row))
        c.execute('update verified_paper_undo set rolled_back=1 where batch_id=?', (result['batch_id'],))
        ingestion._audit(c, actor, 'verified_paper_rolled_back', 'document_parse_task', state['paper_task'], summary)
        pipeline.check_stop()
        c.commit()
        reconcile(pipeline)
        return {**summary, 'status': 'rolled_back'}
    except sqlite3.IntegrityError as exc:
        c.rollback()
        raise Halt('foreign_key_or_constraint_blocks_rollback') from exc
    except BaseException:
        c.rollback()
        raise


@structured_cli
def main(argv=None):
    parser = BatchArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('arm', 'restore-sources', 'rollback'):
        action = sub.add_parser(command)
        action.add_argument('--run', required=True)
        if command == 'restore-sources':
            action.add_argument('--apply', action='store_true')
        elif command == 'rollback':
            action.add_argument('--token')
    args = parser.parse_args(argv)
    try:
        if args.command == 'restore-sources':
            changes = restore_sources(args.run, apply=args.apply)
            result = {'status': 'applied' if args.apply else 'preview',
                      'candidate_count': len(changes), 'source_count': sum(changes.values())}
        elif args.command == 'rollback':
            if args.token is not None and not re.fullmatch(r'[0-9a-f]{64}', args.token):
                raise Halt('invalid_rollback_token')
            result = rollback(args.run, token=args.token)
        else:
            from .ingestion_pipeline import Pipeline

            with locked(args.run, create=False):
                pipeline = Pipeline(args.run)
                try:
                    result = arm(pipeline)
                finally:
                    pipeline.close()
        emit_json({key: value for key, value in result.items()
                   if key in {'status', 'candidate_count', 'source_count', 'question_count', 'receipt_version', 'token'}})
        return 0
    except (Halt, DomainError, OSError, sqlite3.Error, ValueError, KeyError) as exc:
        emit_json({'error': failure_code(exc)})
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
