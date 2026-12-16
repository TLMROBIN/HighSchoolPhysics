import copy
import io
import json
import sqlite3
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from highschoolphysics import document_ingestion, document_worker, ingestion_pipeline as workflow
from highschoolphysics.db import connect
from tests import test_ingestion_pipeline as fixtures
from highschoolphysics import verified_paper


def twenty_questions(*args, **kwargs):
    converted = fixtures.converter(*args, **kwargs)
    if 'answers' in args[1]:
        texts = []
        for n in range(1, 21):
            texts.append(f'{n}题解 A')
            if n <= 18:
                texts.append('根据牛顿第二定律，故选A。')
    else:
        texts = [f'{n}. 根据牛顿第二定律，小车所受合力增大，则加速度如何变化？\nA. 增大\nB. 不变\nC. 减小\nD. 无法判断'
                 for n in range(1, 21)]
    template = converted['document']['blocks'][0]
    blocks = [dict(template, id=f'b{n}', order=n, markdown=value) for n, value in enumerate(texts)]
    if 'answers' not in args[1]:
        png = io.BytesIO()
        Image.new('RGB', (12, 12), (90, 130, 170)).save(png, format='PNG')
        asset = args[2].store_asset(args[3], png.getvalue(), {'page': 1})
        converted['assets'] = [asset]
        converted['document']['assets'] = [{k: asset[k] for k in ('id', 'sha256', 'mime_type', 'byte_size',
                                                                   'width_px', 'height_px')}]
        blocks[0]['asset_ids'] = [asset['id']]
        blocks[0]['markdown'] = blocks[0]['markdown'].replace('\nA.', f"\n![题图](asset:{asset['id']})\nA.")
    converted['document']['blocks'] = blocks
    converted['markdown'] = '\n\n'.join(block['markdown'] for block in blocks)
    return converted


class VerifiedPaperTests(unittest.TestCase):
    source_receipt = fixtures.PipelineTests.source_receipt
    audit_receipt = fixtures.PipelineTests.audit_receipt

    def setUp(self):
        fixtures.PipelineTests.setUp(self)
        self.addCleanup(patch.stopall)
        patch('socket.socket.connect', side_effect=AssertionError('unexpected network call')).start()
        self.run = self.root / 'twenty'
        self.paper['expected_numbers'] = [str(n) for n in range(1, 21)]
        workflow.create_run(self.run, self.db, self.actor, self.paper)
        for _ in range(24):
            p = workflow.Pipeline(self.run)
            try:
                stage = p.tick()
                if stage == 'publish':
                    verified_paper.arm(p)
                    return
                if stage in ('wait_paper', 'wait_answers'):
                    document_worker.run_once(self.db, converter=twenty_questions)
                if not p.state.get('waiting_agent'):
                    continue
                for entry in p.agent_packet()['items']:
                    if stage == 'review_paper':
                        p.accept_agent_paper_review(self.source_receipt(stage, entry))
                    elif stage == 'review_answers':
                        p.accept_agent_answer_review(self.source_receipt(stage, entry))
                    elif stage == 'watchdog_content':
                        p.accept_agent_audit(self.audit_receipt(entry))
            finally:
                p.close()
        self.fail('could not reach the formal publication stage')

    def advance(self):
        p = workflow.Pipeline(self.run)
        try:
            p.tick()
            return p.state.get('publication')
        finally:
            p.close()

    def test_gaokao_runner_requires_arm_at_publication(self):
        p = workflow.Pipeline(self.run)
        self.addCleanup(p.close)
        # Recreate the checkpoint immediately before the final content advancement.
        p.state['paper']['title'] = '2023年高考物理试卷（合成）'
        p.state['stage'] = 'watchdog_content'
        del p.state['verified_publication']
        p.save()
        before = tuple(p.conn.iterdump())
        before_question_count = p.conn.execute('select count(*) from questions').fetchone()[0]
        run_args = ['--run', str(self.run)]

        def invoke(entry, *args):
            with redirect_stdout(io.StringIO()) as output:
                status = entry(list(args) + run_args)
            return status, output.getvalue()

        status, output = invoke(workflow.main, 'run', '--steps', '2', '--interval', '0')
        after = json.loads(p.path.read_text())
        self.assertEqual((status, after['stage'], 'publish' in after['actions'],
                          p.conn.execute('select count(*) from questions').fetchone()[0]),
                         (2, 'publish', False, before_question_count), output)
        self.assertEqual(json.loads((self.run / 'STOP.json').read_text())['reason'],
                         'verified_publication_arm_required')
        self.assertEqual(tuple(p.conn.iterdump()), before)

        self.assertEqual(invoke(workflow.main, 'resume', '--reason', 'Arm before publishing'), (None, 'resumed\n'))
        status, output = invoke(verified_paper.main, 'arm')
        self.assertEqual((status, json.loads(output)['status']), (0, 'armed'))
        self.assertEqual(tuple(p.conn.iterdump()), before)
        self.assertEqual(invoke(workflow.main, 'run', '--steps', '1', '--interval', '0')[0], 0)
        after = json.loads(p.path.read_text())
        self.assertEqual(after['stage'], 'generate_tags')
        self.assertEqual(len(after['publication']['published']), 20)
        self.assertEqual(p.conn.execute('select count(*) from verified_paper_undo').fetchone()[0], 1)

    def test_gaokao_run_directory_requires_arm_with_generic_title(self):
        controlled = self.run.with_name('gaokao-synthetic')
        self.run.rename(controlled)
        p = workflow.Pipeline(controlled)
        self.addCleanup(p.close)
        del p.state['verified_publication']
        before = tuple(p.conn.iterdump())
        with self.assertRaisesRegex(workflow.Halt, 'verified_publication_arm_required'):
            p.tick()
        self.assertNotIn('publish', p.state['actions'])
        self.assertEqual(tuple(p.conn.iterdump()), before)

    def test_exact_source_restore_and_single_batch_rollback(self):
        p = workflow.Pipeline(self.run)
        self.addCleanup(p.close)
        c = p.conn
        items = p.items()
        self.assertEqual(len(items), 20)
        # Reproduce metadata loss without changing any answer, analysis or review revision.
        original = {item['id']: copy.deepcopy(item['document']) for item in items}
        damaged = {}
        for item in items:
            doc = item['document']
            doc['source_spans'] = [span for span in doc['source_spans'] if not verified_paper.answer_span(span)]
            damaged[item['id']] = doc
            c.execute('update parsed_question_items set document_json=? where id=?', (json.dumps(doc), item['id']))
        c.commit()
        item_id = items[0]['id']
        accepted = p.state['agent_visual_answer_receipts'].pop(item_id)
        p.save()
        with self.assertRaisesRegex(workflow.Halt, 'accepted_answer_evidence_missing_or_stale'):
            verified_paper.restore_sources(self.run, apply=True)
        self.assertEqual({i['id']: i['document'] for i in p.items()}, damaged)
        p.state['agent_visual_answer_receipts'][item_id] = accepted
        p.save()
        edited = copy.deepcopy(damaged[items[-1]['id']])
        edited['analysis_md'] += '教师补充'
        edited_id = items[-1]['id']
        c.execute('update parsed_question_items set document_json=? where id=?', (json.dumps(edited), edited_id))
        c.commit()
        with self.assertRaisesRegex(workflow.Halt, 'answer_content_changed'):
            verified_paper.restore_sources(self.run, apply=True)
        self.assertEqual(p.items()[0]['document'], damaged[item_id])
        c.execute('update parsed_question_items set document_json=? where id=?', (json.dumps(damaged[edited_id]), edited_id))
        c.commit()
        (self.run / 'STOP.json').write_text('{"reason":"test hold"}')
        for action in (verified_paper.restore_sources, lambda run: self.advance(), verified_paper.rollback):
            with self.assertRaisesRegex(workflow.Halt, 'watchdog_stop'):
                action(self.run)
        self.assertEqual((self.run / 'STOP.json').read_text(), '{"reason":"test hold"}')
        (self.run / 'STOP.json').unlink()
        preview = verified_paper.restore_sources(self.run)
        self.assertEqual((len(preview), sum(preview.values())), (20, 38))
        self.assertEqual({i['id']: i['document'] for i in p.items()}, damaged)
        self.assertEqual(verified_paper.restore_sources(self.run, apply=True), preview)
        self.assertEqual(verified_paper.restore_sources(self.run, apply=True), {})
        self.assertEqual({i['id']: i['document'] for i in p.items()}, original)
        self.assertEqual([i['review_revision'] for i in p.items()], [i['review_revision'] for i in items])

        tables = ('questions', 'question_content_groups', 'question_content_revisions', 'question_content_bindings',
                  'import_item_publications', 'papers', 'paper_questions', 'question_bank_imports',
                  'parsed_question_items', 'question_import_batches', 'content_asset_refs', 'exam_assets',
                  'document_assets', 'conversion_asset_refs', 'document_files', 'document_conversions')
        def table_rows():
            return {table: [tuple(row) for row in c.execute(f'select * from {table} order by rowid')]
                    for table in tables}
        before = table_rows()
        pristine = tuple(c.iterdump())
        with patch.object(verified_paper, '_fingerprint', side_effect=RuntimeError('journal failure')):
            with self.assertRaisesRegex(RuntimeError, 'journal failure'):
                self.advance()
        self.assertEqual(tuple(c.iterdump()), pristine)
        result = self.advance()
        state = json.loads((self.run / 'state.json').read_text())
        self.assertEqual(state['stage'], 'generate_tags')
        self.assertEqual(state['actions']['publish']['result'], result)
        self.assertEqual(self.advance(), result)
        after = table_rows()
        for table in ('questions', 'question_content_groups', 'question_content_revisions', 'question_content_bindings',
                      'import_item_publications', 'paper_questions'):
            self.assertEqual(len(after[table]) - len(before[table]), 20, table)
        for table in ('papers', 'content_asset_refs', 'exam_assets'):
            self.assertEqual(len(after[table]) - len(before[table]), 1, table)
        self.assertEqual(c.execute('select paper_id from question_bank_imports where batch_id=?',
                                   (result['batch_id'],)).fetchone()[0], result['paper_id'])
        journaled = tuple(c.iterdump())
        plan = verified_paper.rollback(self.run)
        self.assertEqual(plan['question_count'], 20)
        self.assertEqual(tuple(c.iterdump()), journaled)
        with self.assertRaisesRegex(workflow.Halt, 'preview_changed'):
            verified_paper.rollback(self.run, token='bad')

        other = connect(self.db, busy_timeout_ms=20)
        self.addCleanup(other.close)
        other.execute('begin immediate')
        c.execute('pragma busy_timeout=20')
        with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
            verified_paper._rollback(p, plan['token'])
        other.rollback()
        other.execute("insert into schools(id,name,org_scope) values('second','另一所学校','single-school')")
        other.execute("insert into papers(id,school_id,title,source) values('other-paper','second','保留','合成')")
        first_id = result['published'][0]['question_ids'][0]
        other.execute("insert into paper_questions(paper_id,question_id,position,points) values('other-paper',?,1,0)",
                      (first_id,))
        other.commit()
        with self.assertRaisesRegex(workflow.Halt, 'external_paper_reference|foreign_key'):
            verified_paper.rollback(self.run, token=plan['token'])
        other.execute("delete from paper_questions where paper_id='other-paper'")
        other.execute('create table synthetic_external_links(id text primary key, payload_json text)')
        other.execute('insert into synthetic_external_links values(?,?)',
                      ('external', json.dumps({'nested': {'paper': result['paper_id']}})))
        other.commit()
        with self.assertRaisesRegex(workflow.Halt, 'external_paper_reference: synthetic_external_links'):
            verified_paper.rollback(self.run, token=plan['token'])
        other.execute('drop table synthetic_external_links')
        other.execute("update questions set version=version+1 where id=?", (first_id,))
        other.commit()
        with self.assertRaisesRegex(workflow.Halt, 'publication_rows_changed'):
            verified_paper.rollback(self.run, token=plan['token'])
        other.execute("update questions set version=version-1 where id=?", (first_id,))
        other.execute("insert into audit_events(id,school_id,action,resource_type,resource_id) "
                      "values('other-audit','second','test','paper','other-paper')")
        other.commit()
        audit_before = [tuple(row) for row in c.execute('select * from audit_events order by rowid')]
        self.assertEqual(verified_paper.rollback(self.run, token=plan['token'])['status'], 'rolled_back')
        self.assertEqual(verified_paper.rollback(self.run, token=plan['token'])['status'], 'already_rolled_back')
        self.assertIsNone(self.advance())
        state = json.loads((self.run / 'state.json').read_text())
        self.assertEqual(state['stage'], 'rolled_back')
        self.assertEqual(state['actions']['publish']['result'], result)
        for payload in (state['actions']['publish']['payload'],
                        {**state['actions']['publish']['payload'], 'request_key': 'different-key'}):
            with self.assertRaisesRegex(document_ingestion.IngestionError, '已撤销'):
                document_ingestion.confirm_candidates(c, p.actor, state['paper_task'], payload)
        outcome = table_rows()
        self.assertEqual([row[0] for row in outcome['papers'] if row[1] == 'second'], ['other-paper'])
        outcome['papers'] = [row for row in outcome['papers'] if row[1] != 'second']
        self.assertEqual(outcome, before)
        audit_after = [tuple(row) for row in c.execute('select * from audit_events order by rowid')]
        self.assertEqual(audit_after[:-1], audit_before)
        self.assertEqual(audit_after[-1][3], 'verified_paper_rolled_back')
        self.assertEqual(c.execute('pragma integrity_check').fetchone()[0], 'ok')
        self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])

    def test_interrupted_commits_recover_through_normal_runner(self):
        class Interrupted(BaseException):
            pass

        save = workflow.Pipeline.save

        def interrupt_after_publication(p):
            if 'result' in p.state.get('actions', {}).get('publish', {}):
                raise Interrupted
            return save(p)

        with patch.object(workflow.Pipeline, 'save', interrupt_after_publication):
            with self.assertRaises(Interrupted):
                self.advance()
        p = workflow.Pipeline(self.run)
        self.addCleanup(p.close)
        c = p.conn
        self.assertEqual(p.state['stage'], 'publish')
        self.assertNotIn('result', p.state['actions']['publish'])
        self.assertEqual(c.execute('select count(*) from verified_paper_undo').fetchone()[0], 1)
        committed = tuple(c.iterdump())
        result = self.advance()
        self.assertEqual(committed, tuple(c.iterdump()))
        self.assertEqual(len(result['published']), 20)
        document_store = p.store.root
        files = {path: workflow.digest_file(path) for path in document_store.rglob('*') if path.is_file()}

        receipt = c.execute('select * from verified_paper_undo').fetchone()
        for change in ({'version': 2}, {'files': {}}, {'before': {}}):
            content = {**json.loads(receipt['receipt_json']), **change}
            c.execute('update verified_paper_undo set receipt_json=?', (json.dumps(content),))
            c.commit()
            with self.assertRaisesRegex(workflow.Halt, 'publication_receipt_invalid'):
                verified_paper.rollback(self.run)
        c.execute('update verified_paper_undo set receipt_json=?', (receipt['receipt_json'],))
        c.commit()

        with workflow.locked(self.run):
            with self.assertRaisesRegex(workflow.Halt, 'runner_already_active'):
                verified_paper.rollback(self.run)
        first_original = Path(self.paper['files']['paper']['path'])
        original = first_original.read_bytes()
        first_original.write_bytes(original + b'changed')
        try:
            with self.assertRaisesRegex(workflow.Halt, 'source_file_changed'):
                verified_paper.rollback(self.run)
        finally:
            first_original.write_bytes(original)
        plan = verified_paper.rollback(self.run)

        def interrupt_after_rollback(pipeline):
            if pipeline.state['stage'] == 'rolled_back':
                raise Interrupted
            return save(pipeline)

        with patch.object(workflow.Pipeline, 'save', interrupt_after_rollback):
            with self.assertRaises(Interrupted):
                verified_paper.rollback(self.run, token=plan['token'])
        self.assertEqual(json.loads((self.run / 'state.json').read_text())['stage'], 'generate_tags')
        self.assertEqual(workflow.monitor(self.run, stale_seconds=0),
                         {'stage': 'rolled_back', 'stopped': False, 'reason': None})
        undone = tuple(c.iterdump())
        self.assertIsNone(self.advance())
        self.assertEqual(undone, tuple(c.iterdump()))
        self.assertEqual(verified_paper.rollback(self.run, token=plan['token'])['status'], 'already_rolled_back')
        self.assertEqual({path: workflow.digest_file(path) for path in document_store.rglob('*') if path.is_file()}, files)
        self.assertEqual(json.loads((self.run / 'state.json').read_text())['stage'], 'rolled_back')

    def test_saving_same_text_with_a_new_key_invalidates_visual_and_content_receipts(self):
        p = workflow.Pipeline(self.run)
        self.addCleanup(p.close)
        items = p.items()
        for item in items:
            request = {'request_key': 'resave-test-'+item['id'], 'expected_revision': item['review_revision'],
                       'document': item['document']}
            saved = document_ingestion.save_candidate(p.conn, p.actor, item['id'], request)
            self.assertEqual(saved['review_revision'], item['review_revision']+1)
            self.assertEqual(saved['document'], item['document'])
            self.assertEqual(document_ingestion.save_candidate(p.conn, p.actor, item['id'], request), saved)
        newer = {item['id']:item for item in p.items()}
        self.assertTrue(all(not p.accepted_agent_visual_receipt(i) for i in newer.values()))
        old_audits = [entry['agent_receipt'] for entry in p.state['reviews'].values() if entry.get('agent_receipt')]
        self.assertGreaterEqual(len(old_audits), 5)
        p.state['stage'] = 'watchdog_content'
        for receipt in old_audits:
            with self.assertRaisesRegex(workflow.Halt, 'agent_receipt_binding_changed'):
                p.require_agent_evidence(receipt, newer[receipt['binding']['item_id']], p.preview_bindings())
        with self.assertRaisesRegex(workflow.Halt, 'content_audit_stale|combined_visual_review_stale'):
            self.advance()
        with self.assertRaisesRegex(workflow.Halt, 'accepted_answer_evidence_missing_or_stale'):
            verified_paper.restore_sources(self.run, apply=True)
        self.assertFalse(p.conn.execute("select 1 from sqlite_schema where name='verified_paper_undo'").fetchone())
