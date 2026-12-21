import copy
import io
import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from highschoolphysics import document_ingestion, document_worker, ingestion_pipeline as workflow
from highschoolphysics.db import connect
from tests import test_ingestion_pipeline as fixtures
from highschoolphysics import student_learning, verified_paper
from highschoolphysics.repository import PhysicsRepository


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

    def tag_cli(self, command, *args):
        with redirect_stdout(io.StringIO()) as output:
            code = workflow.main([command, '--run', str(self.run), *map(str, args)])
        return code, [json.loads(line) for line in output.getvalue().splitlines()]

    def pending_fixture(self):
        self.advance()
        with workflow.locked(self.run):
            p = workflow.Pipeline(self.run)
            try:
                receipts = [fixtures.PipelineTests.tag_proposal_receipt(self, entry)
                            for entry in p.agent_packet()['items']]
            finally:
                p.close()
        old = self.root/'old.json'
        new = self.root/'new.json'
        workflow.atomic_json(old, receipts)
        revised = copy.deepcopy(receipts)
        revised[0]['note'] += ' 说明修订后仍选择同样的标签。'
        workflow.atomic_json(new, revised)
        return old, new

    def replacement_plan(self, old, new):
        return self.tag_cli('tag-preflight', '--expect-db', self.db, '--current-receipt', old, '--expect-current-receipt-sha',
                            workflow.digest_file(old), '--receipt', new, '--expect-receipt-sha',
                            workflow.digest_file(new))

    def test_pending_batch_cas_fault_restore_and_formal_watchdog(self):
        old, new = self.pending_fixture()
        state_path = self.run/'state.json'
        before = state_path.read_bytes()
        db_before = connect(self.db)
        self.addCleanup(db_before.close)
        undo = verified_paper.rollback(self.run)['token']
        student_learning.migrate(db_before)
        student = dict(db_before.execute("select * from users where role='student' and status='active' limit 1").fetchone())
        repo = PhysicsRepository(db_before)
        qid = json.loads(old.read_bytes())[0]['questions'][0]['question_id']
        trial = student_learning.api(repo, student, 'bank-start',
                                     {'question_id': qid, 'request_key': 'synthetic published question trial'})
        trial_id = trial['url'].split('=', 1)[1]
        submitted = student_learning.api(repo, student, 'bank-submit', {'trial_id': trial_id, 'answer': 'B'})
        self.assertEqual(submitted['outcome'], 'wrong')
        student_learning.api(repo, student, 'bank-add-wrong', {'trial_id': trial_id})
        history = student_learning.owned_trial(db_before, student, trial_id)
        self.assertEqual((history['question_id'], history['question_version']), (qid, 1))
        self.assertTrue(history['revision_id'])
        self.assertEqual(db_before.execute('pragma foreign_keys').fetchone()[0], 1)
        db_dump = tuple(db_before.iterdump())
        tag_writes = ('INSERT INTO "question_tags"', 'INSERT INTO "question_tag_revisions"',
                      'INSERT INTO "audit_events"', 'INSERT INTO "content_operation_keys"')

        def check_untouched_tables(reference_dump):
            self.assertEqual([line for line in db_before.iterdump() if not line.startswith(tag_writes)],
                             [line for line in reference_dump if not line.startswith(tag_writes)])
            self.assertEqual(student_learning.owned_trial(db_before, student, trial_id), history)
            self.assertEqual(db_before.execute('pragma foreign_key_check').fetchall(), [])

        for token in (None, undo):
            with self.assertRaisesRegex(workflow.Halt, r'external_paper_reference: student_bank_trials\.question_id'):
                verified_paper.rollback(self.run, token=token)
        self.assertEqual(state_path.read_bytes(), before)
        self.assertEqual(tuple(db_before.iterdump()), db_dump)

        bad = self.root/'bad.json'
        payload = json.loads(old.read_text())
        payload[-1]['binding']['sources'].pop('answers')
        workflow.atomic_json(bad, payload)
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', bad)[0], 2)
        self.assertEqual(state_path.read_bytes(), before)
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        self.assertEqual(self.tag_cli('run')[1][0]['stage'], 'watchdog_tags')
        self.assertEqual(self.tag_cli('run')[1][0]['waiting_agent']['stage'], 'watchdog_tags')
        before = state_path.read_bytes()
        with workflow.locked(self.run):
            self.assertEqual(self.replacement_plan(old, new),
                             (2, [{'status': 'blocked', 'reason': 'runner_already_active'}]))
        code, (plan,) = self.replacement_plan(old, new)
        self.assertEqual(code, 0, plan)
        self.assertEqual((plan['receipts'], plan['questions'], plan['publication_tables']), (20, 20, 12))
        self.assertEqual(state_path.read_bytes(), before)
        replace = ('--expect-db', self.db, '--receipt', new, '--expect-pending-sha', plan['pending_sha256'],
                   '--expect-publication-sha', plan['publication_sha256'],
                   '--expect-receipt-sha', workflow.digest_file(new))

        with patch.object(workflow, 'atomic_json', side_effect=OSError('cut before rename')):
            self.assertEqual(self.tag_cli('agent-receipts', *replace)[0], 2)
        self.assertEqual(state_path.read_bytes(), before)
        code, (replaced,) = self.tag_cli('agent-receipts', *replace)
        self.assertEqual((code, replaced['status']), (0, 'replaced'))
        pending_bytes = state_path.read_bytes()
        self.assertEqual(self.tag_cli('agent-receipts', *replace)[1][0]['status'], 'already_replaced')
        self.assertEqual(state_path.read_bytes(), pending_bytes)
        after = json.loads(pending_bytes)
        self.assertEqual(after['tag_proposals'], json.loads(before)['tag_proposals'])
        self.assertEqual(list(after['agent_tag_proposal_receipts'].values()), json.loads(new.read_text()))
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 2)

        self.assertEqual(self.tag_cli('run')[1][0]['stage'], 'watchdog_tags')
        packet_path = self.root/'watchdog.json'
        self.assertIsNone(self.tag_cli('agent-packet', '--output', packet_path)[0])
        entry = json.loads(packet_path.read_text())['items'][0]
        audit_file = self.root/'watchdog-receipts.json'
        receipt = self.audit_receipt(entry)
        workflow.atomic_json(audit_file, [receipt])
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', audit_file)[0], 2)
        receipt['reviewer'] = 'independent fixture reviewer'
        workflow.atomic_json(audit_file, [receipt])
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', audit_file)[0], 0)
        restore = ('--expect-db', self.db, '--expect-pending-sha', replaced['pending_sha256'],
                   '--expect-publication-sha', plan['publication_sha256'])
        code, (restored,) = self.tag_cli('tag-restore-pending', *restore)
        self.assertEqual((code, restored['status']), (0, 'restored'))
        snapshot = json.loads(state_path.read_bytes())
        self.assertEqual(snapshot['agent_tag_proposal_receipts'], json.loads(before)['agent_tag_proposal_receipts'])
        self.assertEqual(snapshot['tag_proposals'], json.loads(before)['tag_proposals'])
        self.assertTrue(snapshot['verified_publication'])
        self.assertTrue(snapshot['rejected_reviews'])
        self.assertNotIn('watchdog_tags_done', snapshot)
        self.assertEqual(self.tag_cli('tag-restore-pending', *restore)[1][0]['status'], 'already_restored')
        self.assertEqual(self.tag_cli('agent-receipts', *replace)[0], 2)  # Delayed CAS, even after undo.
        self.assertEqual(tuple(db_before.iterdump()), db_dump)

        self.assertEqual(self.tag_cli('run')[1][0]['stage'], 'watchdog_tags')
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', audit_file)[0], 2)
        self.tag_cli('agent-packet', '--output', packet_path)
        reviews = [dict(self.audit_receipt(i), reviewer='independent fixture reviewer')
                   for i in json.loads(packet_path.read_text())['items']]
        workflow.atomic_json(audit_file, reviews)
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', audit_file)[0], 0)
        self.assertEqual(self.tag_cli('run')[1][0]['stage'], 'adopt_tags')
        before_adoption = state_path.read_bytes()
        save = workflow.Pipeline.save
        committed_action = {}

        def interrupted_adoption(pipeline):
            action = pipeline.state.get('actions', {}).get('adopt_tags', {})
            if 'result' in action:
                committed_action['payload'] = action['payload']
                raise SystemExit('cut after SQLite commit')
            save(pipeline)

        with patch.object(workflow.Pipeline, 'save', interrupted_adoption):
            with self.assertRaisesRegex(SystemExit, 'cut after SQLite commit'):
                self.tag_cli('run')
        self.assertEqual(state_path.read_bytes(), before_adoption)
        # Also recover old runs that already persisted a pre-write request.
        checkpoint = json.loads(before_adoption)
        checkpoint['actions']['adopt_tags'] = committed_action
        workflow.atomic_json(state_path, checkpoint)
        self.assertEqual(self.tag_cli('run', '--steps', 2, '--interval', 0)[1][-1]['stage'], 'complete')
        self.assertFalse(self.tag_cli('watchdog')[1][0]['stopped'])
        check_untouched_tables(db_dump)
        later = student_learning.api(repo, student, 'bank-start',
                                     {'question_id': qid, 'request_key': 'synthetic trial after tag adoption'})
        later_id = later['url'].split('=', 1)[1]
        student_learning.api(repo, student, 'bank-submit', {'trial_id': later_id, 'answer': 'B'})
        later_history = student_learning.owned_trial(db_before, student, later_id)
        self.assertNotEqual(later_history['tags_json'], history['tags_json'])
        before_compensation = tuple(db_before.iterdump())
        selected = ('--expect-db', self.db, '--question-id', qid)
        code, (preview,) = self.tag_cli('tag-compensate', *selected)
        self.assertEqual((code, preview['pending']), (0, 1))
        compensate = (*selected, '--expect-compensation-sha', preview['compensation_sha256'])
        self.assertEqual(self.tag_cli('tag-compensate', *compensate)[1][0]['restored'], 1)
        self.assertEqual(self.tag_cli('tag-compensate', *compensate)[1][0]['status'], 'already_compensated')
        code, (preview,) = self.tag_cli('tag-compensate')
        self.assertEqual((code, preview['pending']), (0, 19))
        code, (restored,) = self.tag_cli('tag-compensate', '--expect-compensation-sha', preview['compensation_sha256'])
        self.assertEqual((code, restored['restored']), (0, 19))
        self.assertEqual(self.tag_cli('watchdog')[1][0]['compensated_questions'], 20)
        check_untouched_tables(before_compensation)
        self.assertEqual(student_learning.owned_trial(db_before, student, later_id), later_history)

    def test_stop_directory_entries_and_lock_replacement_fail_closed(self):
        from highschoolphysics import ingestion_tags

        old, new = self.pending_fixture()
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        state_path = self.run/'state.json'
        before = state_path.read_bytes()
        stop = self.run/'STOP.json'
        private = self.root/'private-evidence'
        for target in (private, self.root/'never-created'):
            if target == private:
                target.write_text('{"reason":"private_identifier:/private/evidence"}')
            stop.symlink_to(target)
            self.assertEqual(self.replacement_plan(old, new)[1][0]['reason'], 'watchdog_stop')
            self.assertEqual(self.tag_cli('watchdog')[1][0]['reason'], 'watchdog_stop')
            self.assertTrue(self.tag_cli('status')[1][0]['stopped'])
            self.assertEqual(self.tag_cli('resume', '--reason', 'fixture explicit resume')[0], 2)
            self.assertTrue(stop.is_symlink())
            stop.unlink()
        self.assertIn('private_identifier', private.read_text())
        stop.mkdir()
        self.assertEqual(self.tag_cli('run')[0], 2)
        self.assertEqual(self.tag_cli('watchdog')[1][0]['reason'], 'watchdog_stop')
        stop.rmdir()
        workflow.atomic_json(stop, {'reason': 'private_identifier:/private/evidence'})
        self.assertEqual(self.tag_cli('watchdog')[1][0]['reason'], 'watchdog_stop')
        self.assertNotIn('private_identifier', str(self.tag_cli('status')))
        stop.unlink()

        lock = self.run/'runner.lock'
        real_preflight = ingestion_tags.preflight

        def insert_stop(*args, **kwargs):
            result = real_preflight(*args, **kwargs)
            stop.symlink_to(self.root/'late-missing-target')
            return result

        with patch.object(ingestion_tags, 'preflight', side_effect=insert_stop):
            self.assertEqual(self.replacement_plan(old, new),
                             (2, [{'status': 'blocked', 'reason': 'watchdog_stop'}]))
        stop.unlink()

        def replace_lock(*args, **kwargs):
            result = real_preflight(*args, **kwargs)
            lock.rename(lock.with_suffix('.original'))
            lock.touch()
            return result
        with patch.object(ingestion_tags, 'preflight', side_effect=replace_lock):
            self.assertEqual(self.replacement_plan(old, new),
                             (2, [{'status': 'blocked', 'reason': 'runner_lock_changed'}]))
        self.assertEqual(state_path.read_bytes(), before)
        code, (plan,) = self.replacement_plan(old, new)
        self.assertEqual(code, 0)
        real_write = workflow.atomic_json
        def replace_before_write(*args, **kwargs):
            lock.rename(lock.with_suffix('.second'))
            lock.touch()
            return real_write(*args, **kwargs)
        with patch.object(workflow, 'atomic_json', side_effect=replace_before_write):
            self.assertEqual(self.tag_cli('agent-receipts', '--receipt', new, '--expect-pending-sha',
                                          plan['pending_sha256']),
                             (2, [{'status': 'blocked', 'reason': 'runner_lock_changed'}]))
        self.assertEqual(state_path.read_bytes(), before)

    def test_audit_set_cannot_be_reduced_or_duplicated(self):
        old, new = self.pending_fixture()
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        state_path = self.run/'state.json'
        clean = json.loads(state_path.read_bytes())
        self.assertGreater(len(clean['sample']), 1)
        for sample in (clean['sample'][:1], clean['sample'] + clean['sample'][:1]):
            changed = dict(clean, sample=sample, watchdog_content_done=sample)
            workflow.atomic_json(state_path, changed)
            self.assertEqual(self.replacement_plan(old, new)[1][0]['reason'], 'tag_watchdog_sample_changed')
            changed.update(stage='adopt_tags', watchdog_tags_done=sample)
            workflow.atomic_json(state_path, changed)
            self.assertEqual(self.tag_cli('run')[1][0]['reason'], 'tag_watchdog_sample_changed')
            (self.run/'STOP.json').unlink()
        workflow.atomic_json(state_path, dict(clean, stage='adopt_tags', watchdog_tags_done=clean['sample']))
        self.assertEqual(self.tag_cli('run')[1][0]['reason'], 'tag_watchdog_receipt_changed')
        c = connect(self.db)
        self.addCleanup(c.close)
        self.assertIsNone(c.execute("select 1 from content_operation_keys where operation='ingestion_tag_adoption'").fetchone())

    def test_missing_existing_lock_and_changed_resume_marker_leave_state_unchanged(self):
        old, new = self.pending_fixture()
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        code, (plan,) = self.replacement_plan(old, new)
        self.assertEqual(code, 0)
        path = self.run/'state.json'
        before = path.read_bytes()
        lock = self.run/'runner.lock'
        lock.rename(lock.with_suffix('.original'))
        for command, args in (
            ('agent-receipts', ('--receipt', new, '--expect-pending-sha', plan['pending_sha256'])),
            ('tag-restore-pending', ('--expect-pending-sha', plan['pending_sha256'])),
            ('tag-compensate', ('--expect-compensation-sha', '1'*64)),
            ('run', ()),
            ('resume', ('--reason', 'synthetic explicit resume')),
        ):
            self.assertEqual(self.tag_cli(command, *args)[0], 2)
            self.assertFalse(lock.exists())
            self.assertEqual(path.read_bytes(), before)
        with self.assertRaisesRegex(workflow.Halt, 'run_already_exists'):
            workflow.create_run(self.run, self.db, self.actor, self.paper)
        self.assertFalse(lock.exists())
        lock.with_suffix('.original').rename(lock)
        stop = self.run/'STOP.json'
        workflow.atomic_json(stop, {'reason': 'previous stop'})
        actual_write = workflow.atomic_json

        def swap_before_write(file, value, **kwargs):
            if Path(file).resolve() == path.resolve():
                actual_write(stop, {'reason': 'replacement stop'})
            return actual_write(file, value, **kwargs)

        with patch.object(workflow, 'atomic_json', side_effect=swap_before_write):
            self.assertEqual(self.tag_cli('resume', '--reason', 'synthetic explicit resume')[0], 2)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(json.loads(stop.read_bytes())['reason'], 'replacement stop')
        self.assertFalse((self.run/'resume.before.json').exists())

        actual_replace = workflow.os.replace
        inserted = False

        def stop_after_commit_fence(src, dest):
            nonlocal inserted
            if Path(dest).resolve() == path.resolve() and not inserted:
                inserted = True
                self.assertTrue((self.run/'STOP.resume').is_file())
                actual_write(stop, {'reason': 'late independent stop'})
            return actual_replace(src, dest)

        with patch.object(workflow.os, 'replace', side_effect=stop_after_commit_fence):
            self.assertEqual(self.tag_cli('resume', '--reason', 'synthetic explicit resume')[0], 2)
        self.assertTrue(inserted)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(json.loads(stop.read_bytes())['reason'], 'late independent stop')
        self.assertEqual(json.loads((self.run/'STOP.resume').read_bytes())['reason'], 'replacement stop')

    def test_resume_final_archive_keeps_evidence_on_new_stop_or_lock(self):
        original = (self.run/'state.json').read_bytes()
        replace = workflow.os.replace
        for change in ('stop', 'lock'):
            with self.subTest(change=change):
                self.run = self.root/('resume-'+change)
                self.run.mkdir()
                (self.run/'state.json').write_bytes(original)
                (self.run/'runner.lock').touch()
                stop = self.run/'STOP.json'
                workflow.atomic_json(stop, {'reason': 'original stop'})

                def interrupt_rename(src, dest):
                    if Path(dest).name == workflow.RESUME_BEFORE:
                        if change == 'stop':
                            workflow.atomic_json(stop, {'reason': 'new stop'})
                        else:
                            lock = self.run/'runner.lock'
                            lock.rename(self.run/'retired.lock')
                            lock.touch()
                    replace(src, dest)

                with patch.object(workflow.os, 'replace', side_effect=interrupt_rename):
                    code, output = self.tag_cli('resume', '--reason', 'synthetic explicit resume')
                self.assertEqual(code, 2)
                self.assertEqual(output, [{'error': 'watchdog_stop' if change == 'stop' else 'runner_lock_changed'}])
                self.assertEqual((self.run/workflow.RESUME_BEFORE).read_bytes(), original)
                self.assertEqual(json.loads((self.run/workflow.RESUME_STOP).read_text())['reason'], 'original stop')
                record = json.loads((self.run/workflow.RESUME_RECORD).read_text())
                self.assertEqual(record['before_sha256'], workflow.digest_file(self.run/workflow.RESUME_BEFORE))
                self.assertEqual(record['after_sha256'], workflow.digest_file(self.run/'state.json'))
                self.assertEqual(record['stop_sha256'], workflow.digest_file(self.run/workflow.RESUME_STOP))
                self.assertTrue(self.tag_cli('status')[1][0]['stopped'])
                if change == 'stop':
                    self.assertEqual(json.loads(stop.read_text())['reason'], 'new stop')
                else:
                    self.assertEqual(self.tag_cli('run')[0], 2)
                    self.assertEqual(self.tag_cli('resume', '--reason', 'synthetic explicit resume'),
                                     (2, [{'error': 'stop_resume_interrupted'}]))

    def test_resume_cutover_reopens_only_from_replayable_checkpoint(self):
        original = (self.run/'state.json').read_bytes()
        replace = workflow.os.replace
        args = ('--reason', 'synthetic explicit resume')
        for moment in ('before_state', 'after_state', 'after_archive_stop', 'before_final', 'after_final'):
            with self.subTest(moment=moment):
                self.run = self.root/moment
                self.run.mkdir()
                path = self.run/'state.json'
                path.write_bytes(original)
                (self.run/'runner.lock').touch()
                workflow.atomic_json(self.run/'STOP.json', {'reason': 'synthetic stop'})

                def cut_at_rename(src, dest):
                    name = Path(dest).name
                    if ((moment == 'before_state' and name == 'state.json')
                            or (moment == 'before_final' and name == workflow.RESUME_BEFORE)):
                        raise SystemExit('fixture interruption')
                    replace(src, dest)
                    if ((moment == 'after_state' and name == 'state.json')
                            or (moment == 'after_archive_stop' and name == workflow.RESUME_STOP)
                            or (moment == 'after_final' and name == workflow.RESUME_BEFORE)):
                        raise SystemExit('fixture interruption')

                with patch.object(workflow.os, 'replace', side_effect=cut_at_rename):
                    with self.assertRaisesRegex(SystemExit, 'fixture interruption'):
                        self.tag_cli('resume', *args)
                self.assertEqual(self.tag_cli('status')[1][0]['stopped'], moment != 'after_final')
                before = self.run/(workflow.RESUME_BEFORE if moment == 'after_final' else 'resume.before.json')
                self.assertEqual(before.read_bytes(), original)
                interrupted_state = path.read_bytes()
                if moment in ('before_final', 'after_final'):
                    status = 'resumed' if moment == 'before_final' else 'already_resumed'
                    self.assertEqual(self.tag_cli('resume', *args), (None, [{'status': status}]))
                    self.assertEqual((self.run/workflow.RESUME_BEFORE).read_bytes(), original)
                    self.assertEqual(len(json.loads(path.read_bytes())['resumes']), 1)
                    self.assertEqual(self.tag_cli('resume', *args), (None, [{'status': 'already_resumed'}]))
                else:
                    self.assertEqual(self.tag_cli('resume', *args),
                                     (2, [{'error': 'stop_resume_interrupted'}]))
                    self.assertTrue(self.tag_cli('status')[1][0]['stopped'])
                self.assertEqual(path.read_bytes(), interrupted_state)

    def test_committed_resume_retry_preserves_later_runner_wait_and_new_stop(self):
        old, _ = self.pending_fixture()
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        state_path = self.run/'state.json'
        stop = self.run/'STOP.json'
        first = ('--reason', 'first synthetic recovery')
        second = ('--reason', 'second synthetic recovery')
        workflow.atomic_json(stop, {'reason': 'first fixture stop'})

        # Commit in a child process that exits before its final response can
        # reach the caller. A separate runner then writes its legitimate wait.
        import subprocess
        import sys

        script = """
import os
import sys
from highschoolphysics import ingestion_pipeline as workflow

emit = workflow.emit_json
def lose_response(payload):
    if payload == {'status': 'resumed'}:
        os._exit(93)
    emit(payload)
workflow.emit_json = lose_response
raise SystemExit(workflow.main(sys.argv[1:]))
"""
        invoke = [sys.executable, '-m', 'highschoolphysics.ingestion_pipeline']
        lost = subprocess.run([sys.executable, '-c', script, 'resume', '--run', str(self.run), *first],
                              capture_output=True, text=True)
        self.assertEqual((lost.returncode, lost.stdout, lost.stderr), (93, '', ''))
        runner = subprocess.run([*invoke, 'run', '--run', str(self.run), '--steps', '2', '--interval', '0'],
                                capture_output=True, text=True)
        self.assertEqual(runner.returncode, 0, runner.stdout)
        self.assertEqual(json.loads(runner.stdout.splitlines()[-1])['waiting_agent']['stage'], 'watchdog_tags')
        waiting = state_path.read_bytes()
        archived = {name: (self.run/name).read_bytes() for name in
                    (workflow.RESUME_RECORD, workflow.RESUME_BEFORE, workflow.RESUME_STOP)}
        with patch.object(workflow, 'connect', side_effect=AssertionError('unexpected writable database')):
            self.assertEqual(self.tag_cli('resume', *first), (None, [{'status': 'already_resumed'}]))
        self.assertEqual(state_path.read_bytes(), waiting)
        self.assertEqual({name: (self.run/name).read_bytes() for name in archived}, archived)
        self.assertEqual(len(json.loads(waiting)['resumes']), 1)

        workflow.atomic_json(stop, {'reason': 'later independent fixture stop'})
        stop_bytes = stop.read_bytes()
        self.assertEqual(self.tag_cli('resume', *first), (2, [{'error': 'watchdog_stop'}]))
        self.assertEqual(stop.read_bytes(), stop_bytes)
        self.assertEqual(state_path.read_bytes(), waiting)

        # The previous candidate's latest record predates request hashes in the
        # action history. A distinct authorized resume can retain that identity.
        older = json.loads(waiting)
        older['resumes'][0].pop('request_sha256')
        workflow.atomic_json(state_path, older)
        self.assertEqual(self.tag_cli('resume', *second), (None, [{'status': 'resumed'}]))
        self.assertEqual(self.tag_cli('run')[1][-1]['waiting_agent']['stage'], 'watchdog_tags')
        later_wait = state_path.read_bytes()
        self.assertEqual(self.tag_cli('resume', *first), (None, [{'status': 'already_resumed'}]))
        self.assertEqual(state_path.read_bytes(), later_wait)
        self.assertEqual(len(json.loads(later_wait)['resumes']), 2)

    def test_resume_archive_same_inode_byte_drift_blocks_all_run_entries(self):
        old, new = self.pending_fixture()
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        code, (plan,) = self.replacement_plan(old, new)
        self.assertEqual(code, 0)
        code, (replaced,) = self.tag_cli('agent-receipts', '--receipt', new, '--expect-pending-sha', plan['pending_sha256'])
        self.assertEqual(code, 0)
        stop = self.run/'STOP.json'
        workflow.atomic_json(stop, {'reason': 'synthetic original stop'})
        resume = ('--reason', 'synthetic authorized recovery')
        self.assertEqual(self.tag_cli('resume', *resume), (None, [{'status': 'resumed'}]))
        state_path = self.run/'state.json'
        before = state_path.read_bytes()
        restore = ('--expect-pending-sha', replaced['pending_sha256'])
        for name in (workflow.RESUME_BEFORE, workflow.RESUME_STOP):
            with self.subTest(file=name):
                path = self.run/name
                original = path.read_bytes()
                inode = path.stat().st_ino
                damaged = bytes([original[0] ^ 1]) + original[1:]
                path.write_bytes(damaged)
                self.assertEqual(path.stat().st_ino, inode)
                self.assertTrue(self.tag_cli('status')[1][0]['stopped'])
                self.assertEqual(self.tag_cli('watchdog')[1][0]['reason'], 'watchdog_stop')
                self.assertEqual(self.tag_cli('run')[1][0]['reason'], 'watchdog_stop')
                self.assertEqual(self.tag_cli('tag-restore-pending', *restore),
                                 (2, [{'status': 'blocked', 'reason': 'watchdog_stop'}]))
                self.assertEqual(self.tag_cli('tag-compensate'),
                                 (2, [{'status': 'blocked', 'reason': 'watchdog_stop'}]))
                self.assertEqual(self.tag_cli('resume', *resume), (2, [{'error': 'stop_resume_interrupted'}]))
                self.assertEqual(state_path.read_bytes(), before)
                self.assertEqual(path.read_bytes(), damaged)
                path.write_bytes(original)
                self.assertFalse(self.tag_cli('status')[1][0]['stopped'])
        record = self.run/workflow.RESUME_RECORD
        saved = self.run/'checkpoint.fixture'
        record.rename(saved)
        self.assertTrue(self.tag_cli('status')[1][0]['stopped'])
        self.assertEqual(self.tag_cli('resume', *resume), (2, [{'error': 'stop_resume_interrupted'}]))
        self.assertEqual(state_path.read_bytes(), before)
        saved.rename(record)
        self.assertEqual(self.tag_cli('tag-restore-pending', *restore)[0], 0)

    def test_tag_page_batch_and_final_adoption_fail_closed(self):
        old, new = self.pending_fixture()
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        code, (plan,) = self.replacement_plan(old, new)
        self.assertEqual(code, 0)
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', new, '--expect-pending-sha',
                                      plan['pending_sha256'])[0], 0)
        self.assertEqual(self.tag_cli('run')[1][0]['stage'], 'watchdog_tags')
        packet = self.root/'audit-packet.json'
        self.tag_cli('agent-packet', '--output', packet)
        audits = [dict(self.audit_receipt(item), reviewer='independent fixture reviewer')
                  for item in json.loads(packet.read_bytes())['items']]
        bad = copy.deepcopy(audits)
        bad[-1]['pages']['answers'][0] = {'page': 999, 'page_image_sha256': '7'*64}
        receipt = self.root/'audit-receipts.json'
        path = self.run/'state.json'
        before = path.read_bytes()
        workflow.atomic_json(receipt, bad)
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', receipt),
                         (2, [{'accepted': [], 'rejected': [{'reason': 'tag_audit_pages_changed'}]}]))
        self.assertEqual(path.read_bytes(), before)

        workflow.atomic_json(receipt, audits)
        code, (public,) = self.tag_cli('agent-receipts', '--receipt', receipt)
        self.assertEqual(code, 0)
        self.assertEqual(public['accepted'], [{'index': i} for i in range(len(audits))])
        self.assertEqual(self.tag_cli('run')[1][0]['stage'], 'adopt_tags')
        image = self.run/'audit-pages'/'answers'/'page-01.png'
        image.write_bytes(b'changed after the audit')
        before_adoption = path.read_bytes()
        self.assertEqual(self.tag_cli('run')[1][0]['reason'], 'tag_audit_page_file_changed')
        self.assertEqual(path.read_bytes(), before_adoption)
        c = connect(self.db)
        self.addCleanup(c.close)
        self.assertIsNone(c.execute("select 1 from content_operation_keys where operation='ingestion_tag_adoption'").fetchone())

    def test_install_frozen_audit_page_uses_existing_runner_lock(self):
        old, _ = self.pending_fixture()
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        state_path = self.run/'state.json'
        current = state_path.read_bytes()
        page = self.run/'audit-pages'/'paper'/'page-01.png'
        frozen = self.root/'frozen.png'
        original = page.read_bytes()
        page.rename(frozen)
        args = ('--expect-db', self.db, '--role', 'paper', '--page', '1', '--image', frozen)
        with workflow.locked(self.run, create=False):
            child = subprocess.run([sys.executable, '-m', 'highschoolphysics.ingestion_pipeline',
                                    'tag-install-audit-page', '--run', str(self.run), *map(str, args)],
                                   capture_output=True, text=True, timeout=10)
            self.assertEqual((child.returncode, child.stderr, json.loads(child.stdout)),
                             (2, '', {'status': 'blocked', 'reason': 'runner_already_active'}))
            self.assertFalse(page.exists())
        wrong = self.root/'wrong.png'
        wrong.write_bytes(original + b'changed')
        self.assertEqual(self.tag_cli('tag-install-audit-page', *args[:-1], wrong),
                         (2, [{'status': 'blocked', 'reason': 'tag_audit_page_file_changed'}]))
        self.assertFalse(page.exists())
        lock = self.run/'runner.lock'
        moved = lock.with_suffix('.original')
        lock.rename(moved)
        try:
            self.assertEqual(self.tag_cli('tag-install-audit-page', *args),
                             (2, [{'status': 'blocked', 'reason': 'runner_lock_unavailable'}]))
            self.assertFalse(lock.exists())
        finally:
            moved.rename(lock)
        stop = self.run/'STOP.json'
        stop.write_bytes(b'{}')
        self.assertEqual(self.tag_cli('tag-install-audit-page', *args), (0, [{'status': 'installed'}]))
        self.assertEqual(page.read_bytes(), original)
        self.assertEqual(stop.read_bytes(), b'{}')
        self.assertEqual(state_path.read_bytes(), current)
        alias = self.root/'page-directory-alias'
        alias.symlink_to(page.parent, target_is_directory=True)
        for target in (page, alias/page.name):
            self.assertEqual(self.tag_cli('agent-packet', '--output', target),
                             (2, [{'error': 'tag_audit_page_file_changed'}]))
        self.assertEqual(page.read_bytes(), original)

    def test_q3_source_cli_rebinds_full_audit_and_preserves_publication(self):
        from highschoolphysics import ingestion_tag_source as source, ingestion_tags

        old, revised = self.pending_fixture()
        page_one = self.run/'audit-pages'/'answers'/'page-01.png'
        page_two = page_one.with_name('page-02.png')
        page_two.write_bytes(page_one.read_bytes())
        page = (2, workflow.digest_file(page_two))
        for file in (old, revised):
            receipts = json.loads(file.read_text())
            receipt = receipts[2]
            receipt['pages']['answers'] = [{'page': 2, 'page_image_sha256': page[1]}]
            workflow.atomic_json(file, receipts)
        c = connect(self.db)
        self.addCleanup(c.close)
        state_path = self.run/'state.json'
        with workflow.locked(self.run, create=False):
            p = workflow.Pipeline(self.run)
            self.addCleanup(p.close)
            items = p.validate_inventory()
            self.assertEqual(items[2]['document']['number'], '3')
            ids = [item['id'] for item in items[:16]]
            p.state['sample'] = p.state['watchdog_content_done'] = ids
            p.save()
            # Patch only the frozen layout supplied by the isolated converter.
            layout, manifest = p.layout(p.state['answers_task'])
            fixture = copy.deepcopy(layout)
            fixture['pages'].append({'page': 2})
            for index, line in enumerate(('3. 2022 年伽马射线题（合成）', '【解析】',
                                          '用质能方程。', '故选 C。', '4. 另一题')):
                fixture['blocks'].append({'id': f'p2-b{16+index:04}', 'page': 2, 'markdown': line,
                                          'source_locator': {'page': 2, 'pdf_page': 2}})
            journal = verified_paper._receipt(p.conn, p.state)[0]
        layout_impl = workflow.Pipeline.layout

        def with_fixture(pipeline, task):
            if task == pipeline.state['answers_task']:
                return fixture, manifest
            return layout_impl(pipeline, task)

        patches = (
            patch.object(workflow.Pipeline, 'layout', with_fixture),
            patch.object(workflow.Pipeline, 'source_watchdog_sample', return_value=ids),
            patch.object(source, 'PAGE', page),
            patch.object(source, 'LAYOUT_SHA', workflow.canonical_sha256(fixture)),
            patch.object(source, 'ANSWER', 'A'),
        )
        for mock in patches:
            mock.start()
            self.addCleanup(mock.stop)
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        code, (plan,) = self.replacement_plan(old, revised)
        self.assertEqual(code, 0, plan)
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', revised,
                                     '--expect-pending-sha', plan['pending_sha256'],
                                     '--expect-publication-sha', plan['publication_sha256'])[0], 0)
        self.assertEqual(self.tag_cli('run')[1][0]['stage'], 'watchdog_tags')
        raw_path = self.root/'raw.json'
        packet_path = self.root/'bound.json'
        self.assertIsNone(self.tag_cli('agent-packet', '--output', raw_path)[0])
        raw_packet = json.loads(raw_path.read_text())
        self.assertEqual(len(raw_packet['items']), 16)
        raw_digest = workflow.digest_file(raw_path)
        raw_audits = [dict(self.audit_receipt(entry), reviewer='independent synthetic reviewer')
                      for entry in raw_packet['items']]
        receipt_path = self.root/'tag-audit.json'
        workflow.atomic_json(receipt_path, raw_audits)
        # No test patches the real CLI, publication guard, review, lock or transaction logic.
        mock = patch.object(source, 'required', return_value=True)
        mock.start()
        self.addCleanup(mock.stop)
        cli = ('--expect-db', self.db, '--expect-publication-sha', plan['publication_sha256'],
               '--expect-packet-sha', raw_digest)

        def prepare(operation):
            code, (result,) = self.tag_cli('tag-q3-source', *cli, '--operation', operation)
            self.assertEqual(code, 0, result)
            return (*cli, '--operation', operation, '--expect-correction-sha', result['correction_sha256'])

        def apply(args, status):
            code, (result,) = self.tag_cli('tag-q3-source', *args)
            self.assertEqual((code, result['status']), (0, status))

        def reject(command, args, reason):
            code, (output,) = self.tag_cli(command, *args)
            self.assertEqual(code, 2, output)
            self.assertEqual(output.get('reason') or output.get('error')
                             or output['rejected'][0]['reason'], reason)

        previous_state = state_path.read_bytes()
        database = tuple(c.iterdump())
        reject('agent-packet', ('--output', packet_path), 'tag_source_required')
        reject('agent-receipts', ('--receipt', receipt_path), 'tag_source_required')
        self.assertFalse(packet_path.exists())
        apply_args = prepare('apply')
        reject('tag-q3-source', (*apply_args[:-1], '0'*64), 'tag_source_correction_changed')
        reject('tag-q3-source', (*apply_args, '--expect-packet-sha', '0'*64), 'tag_source_packet_changed')
        reject('tag-q3-source', (*apply_args, '--expect-publication-sha', '0'*64), 'publication_receipt_changed')
        with workflow.locked(self.run, create=False):
            reject('tag-q3-source', apply_args, 'runner_already_active')
        stop = self.run/'STOP.json'
        stop.write_text('{}')
        reject('tag-q3-source', apply_args, 'watchdog_stop')
        reject('agent-packet', ('--output', packet_path), 'watchdog_stop')
        self.assertFalse(packet_path.exists())
        stop.unlink()

        with patch.object(workflow, 'atomic_json', side_effect=KeyboardInterrupt):
            self.assertEqual(self.tag_cli('tag-q3-source', *apply_args)[0], 130)
        self.assertEqual(state_path.read_bytes(), previous_state)
        dupe = dict(fixture['blocks'][-5], id='extra_q3_anchor')
        fixture['blocks'].append(dupe)
        reject('tag-q3-source', apply_args, 'tag_source_ambiguous')
        fixture['blocks'].pop()
        qid = items[2]['published_question_ids'][0]
        c.execute('update questions set version=version+1 where id=?', (qid,))
        c.commit()
        reject('tag-q3-source', apply_args, 'publication_rows_changed')
        c.execute('update questions set version=version-1 where id=?', (qid,))
        c.commit()
        lock = self.run/'runner.lock'
        real_atomic = workflow.atomic_json

        def lost_lock(path, value, **kwargs):
            lock.rename(lock.with_suffix('.original'))
            lock.touch()
            return real_atomic(path, value, **kwargs)

        with patch.object(workflow, 'atomic_json', side_effect=lost_lock):
            reject('tag-q3-source', apply_args, 'runner_lock_changed')
        lock.with_suffix('.original').replace(lock)
        self.assertEqual(state_path.read_bytes(), previous_state)
        self.assertEqual(tuple(c.iterdump()), database)

        def lost_reply(path, value, **kwargs):
            real_atomic(path, value, **kwargs)
            raise SystemExit('cut after source state commit')

        with patch.object(workflow, 'atomic_json', side_effect=lost_reply):
            with self.assertRaises(SystemExit):
                self.tag_cli('tag-q3-source', *apply_args)
        original_applied = state_path.read_bytes()
        apply(apply_args, 'already_applied')
        self.assertEqual(state_path.read_bytes(), original_applied)
        self.assertIsNone(self.tag_cli('agent-packet', '--output', packet_path)[0])
        issued = json.loads(packet_path.read_text())
        self.assertEqual(len({entry['binding']['source_packet_sha256'] for entry in issued['items']}), 1)
        for previous, entry in zip(raw_packet['items'], issued['items'], strict=True):
            actual = entry['packet'].copy()
            actual.pop('source_packet_sha256')
            if actual['document']['number']=='3':
                self.assertEqual([span['block_id'] for span in actual['answer_source']['source_spans']], list(source.BLOCK_IDS))
                actual['answer_source'] = previous['packet']['answer_source']
            self.assertEqual(actual, previous['packet'])
        for audit in raw_audits:
            workflow.atomic_json(receipt_path, [audit])
            reject('agent-receipts', ('--receipt', receipt_path), 'agent_receipt_binding_changed')
        self.assertEqual(state_path.read_bytes(), original_applied)
        first_audits = [dict(self.audit_receipt(entry), reviewer='independent synthetic reviewer')
                        for entry in issued['items']]
        stop.touch()
        reject('agent-packet', ('--output', self.root/'stopped.json'), 'watchdog_stop')
        self.assertFalse((self.root/'stopped.json').exists())
        stop.unlink()
        blocked_audit = dict(first_audits[0], verdict='blocked', checks={})
        workflow.atomic_json(receipt_path, [blocked_audit])
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', receipt_path)[0], 0)
        before_pending_edit = state_path.read_bytes()
        pending_state = json.loads(before_pending_edit)
        proposal = next(iter(issued['items'][0]['packet']['tag_proposals'].values()))
        correction = self.root/'tag-correction.json'
        workflow.atomic_json(correction, {
            'question_id': proposal['question_id'], 'expected_version': proposal['question_version'],
            'expected_revision': proposal['expected_revision'],
            'expected_proposal_sha256': workflow.canonical_sha256(proposal),
            'knowledge': proposal['knowledge'], 'ability': [], 'literacy': proposal['literacy'],
            'reviewer': 'independent fixture correction author', 'note': 'Synthetic pending tag correction.'})
        pending_args = ('--expect-pending-sha', ingestion_tags.pending_digest(pending_state))
        for command, args in (
            ('agent-tag-review', ('--receipt', correction)),
            ('agent-receipts', ('--receipt', old, *pending_args)),
            ('tag-restore-pending', pending_args),
        ):
            with self.subTest(pending_writer=command):
                reject(command, args, 'tag_source_transition_unavailable')
                self.assertEqual(state_path.read_bytes(), before_pending_edit)
                self.assertFalse(stop.exists())
        with workflow.locked(self.run, create=False):
            p = workflow.Pipeline(self.run)
            try:
                # This phase cannot be reached from an active packet by the runner.
                # Cover its proposal writers given an inconsistent in-memory phase.
                p.state['stage'] = 'generate_tags'
                with self.assertRaisesRegex(workflow.Halt, '^tag_source_transition_unavailable$'):
                    ingestion_tags.first_submissions(p, json.loads(old.read_bytes()))
                with self.assertRaisesRegex(workflow.Halt, '^tag_source_transition_unavailable$'):
                    p.advance()
            finally:
                p.close()
        self.assertEqual(state_path.read_bytes(), before_pending_edit)
        self.assertEqual(tuple(c.iterdump()), database)
        restore = prepare('restore')
        apply(restore, 'restored')
        restored = state_path.read_bytes()
        apply(restore, 'already_restored')
        self.assertEqual(state_path.read_bytes(), restored)
        self.assertIn('rejected_reviews', json.loads(restored))
        reject('agent-packet', ('--output', self.root/'withdrawn.json'), 'tag_source_required')
        reject('tag-q3-source', apply_args, 'tag_source_correction_changed')
        self.assertEqual(tuple(c.iterdump()), database)

        apply(prepare('apply'), 'applied')
        self.assertIsNone(self.tag_cli('agent-packet', '--output', packet_path)[0])
        workflow.atomic_json(receipt_path, first_audits)
        reject('agent-receipts', ('--receipt', receipt_path), 'agent_receipt_binding_changed')
        new_audits = [dict(self.audit_receipt(entry), reviewer='independent synthetic reviewer')
                      for entry in json.loads(packet_path.read_text())['items']]
        workflow.atomic_json(receipt_path, new_audits)
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', receipt_path)[0], 0)
        self.assertEqual(self.tag_cli('run')[1][0]['stage'], 'adopt_tags')
        before_adopt = state_path.read_bytes()
        image = page_two.read_bytes()
        page_two.write_bytes(b'wrong page')
        reject('run', (), 'tag_audit_page_file_changed')
        self.assertEqual(state_path.read_bytes(), before_adopt)
        self.assertEqual(tuple(c.iterdump()), database)
        page_two.write_bytes(image)
        stop.unlink()
        paper_page = self.run/'audit-pages'/'paper'/'page-01.png'
        original_page = paper_page.read_bytes()
        check_stop = workflow.Pipeline.check_stop
        for failure, change in (('bytes', lambda: paper_page.write_bytes(original_page + b'drift')),
                                ('missing', lambda: subprocess.run(
                                    [sys.executable, '-c', 'from pathlib import Path; import sys; Path(sys.argv[1]).unlink()',
                                     str(paper_page)], check=True, timeout=10))):
            with self.subTest(late_page_failure=failure):
                post_journal_checks = 0

                def drift_in_last_full_check(pipeline):
                    nonlocal post_journal_checks
                    if pipeline.conn.in_transaction and ingestion_tags.adoption_journal(pipeline.conn, pipeline.state):
                        post_journal_checks += 1
                        if post_journal_checks == 2:
                            self.assertGreater(pipeline.conn.execute('select count(*) from question_tags').fetchone()[0], 0)
                            change()
                    return check_stop(pipeline)

                with patch.object(workflow.Pipeline, 'check_stop', drift_in_last_full_check):
                    reject('run', (), 'tag_audit_page_file_changed')
                self.assertEqual(post_journal_checks, 2)
                self.assertEqual(state_path.read_bytes(), before_adopt)
                self.assertEqual(tuple(c.iterdump()), database)
                paper_page.write_bytes(original_page)
                stop.unlink()
        verify_pages = ingestion_tags.verify_audit_page_files

        def stop_after_pages(pipeline, scope):
            verify_pages(pipeline, scope)
            if len(scope) == 16 and pipeline.conn.in_transaction and ingestion_tags.adoption_journal(pipeline.conn, pipeline.state):
                stop.write_bytes(b'{}')

        with patch.object(ingestion_tags, 'verify_audit_page_files', stop_after_pages):
            reject('run', (), 'watchdog_stop')
        self.assertEqual(state_path.read_bytes(), before_adopt)
        self.assertEqual(tuple(c.iterdump()), database)
        self.assertEqual(stop.read_bytes(), b'{}')
        stop.unlink()
        save = workflow.Pipeline.save

        def interrupt_after_commit(pipeline, **kwargs):
            if 'result' in pipeline.state.get('actions', {}).get('adopt_tags', {}):
                raise SystemExit('cut after tag commit')
            return save(pipeline, **kwargs)

        with patch.object(workflow.Pipeline, 'save', interrupt_after_commit):
            with self.assertRaises(SystemExit):
                self.tag_cli('run')
        self.assertEqual(self.tag_cli('run', '--steps', 2, '--interval', 0)[1][-1]['stage'], 'complete')
        self.assertEqual(journal['fingerprints'], {
            table: verified_paper._fingerprint(rows)
            for table, rows in verified_paper._scope(c, journal['result']).items()
        })
        self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])

    def test_cli_malformed_state_has_structured_private_failure(self):
        path = self.run/'state.json'
        state = json.loads(path.read_bytes())
        state['waiting_agent'] = 'private synthetic path /private/fixture'
        workflow.atomic_json(path, state)
        from contextlib import redirect_stderr

        for command in ('status', 'watchdog'):
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(self.tag_cli(command), (2, [{'error': 'invalid_run_state'}]))
            self.assertEqual(err.getvalue(), '')

    def test_partial_legacy_pending_batch_restores_without_leaving_new_rows(self):
        from highschoolphysics import ingestion_tags

        old, new = self.pending_fixture()
        partial = self.root/'partial.json'
        workflow.atomic_json(partial, json.loads(old.read_text())[:1])
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', partial)[0], 0)
        state_path = self.run/'state.json'
        before = json.loads(state_path.read_bytes())
        expected = ingestion_tags.pending_digest(before)
        code, (result,) = self.tag_cli('agent-receipts', '--receipt', new, '--expect-pending-sha', expected)
        self.assertEqual((code, result['receipts']), (0, 20))
        code, (restored,) = self.tag_cli('tag-restore-pending', '--expect-pending-sha', result['pending_sha256'])
        self.assertEqual((code, restored['receipts']), (0, 1))
        self.assertEqual(ingestion_tags.pending(json.loads(state_path.read_bytes())), ingestion_tags.pending(before))
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)

    def test_preflight_fails_closed_for_stop_references_and_arm_drift(self):
        old, new = self.pending_fixture()
        self.assertEqual(self.tag_cli('agent-receipts', '--receipt', old)[0], 0)
        state_path = self.run/'state.json'
        before = state_path.read_bytes()
        self.assertEqual(self.tag_cli('tag-preflight', '--expect-db', self.root/'wrong.sqlite3',
                                      '--current-receipt', old, '--expect-current-receipt-sha', workflow.digest_file(old),
                                      '--receipt', new, '--expect-receipt-sha', workflow.digest_file(new)),
                         (2, [{'status': 'blocked', 'reason': 'run_database_changed'}]))
        bad_actor = json.loads(before)
        c = connect(self.db)
        self.addCleanup(c.close)
        bad_actor['actor_id'] = c.execute("select id from users where role='student' limit 1").fetchone()[0]
        workflow.atomic_json(state_path, bad_actor)
        self.assertEqual(self.replacement_plan(old, new)[1][0]['reason'], 'forbidden')
        in_flight = json.loads(before)
        in_flight['inflight'] = {'key': 'synthetic-inflight'}
        workflow.atomic_json(state_path, in_flight)
        self.assertEqual(self.replacement_plan(old, new)[1][0]['reason'], 'tag_pending_transition_unavailable')
        state_path.write_bytes(before)
        stop_path = self.run/'STOP.json'
        workflow.atomic_json(stop_path, {'reason': 'first reason'})
        self.assertEqual(self.replacement_plan(old, new)[1][0]['reason'], 'watchdog_stop')
        self.assertEqual(json.loads(stop_path.read_bytes())['reason'], 'first reason')
        stop_path.unlink()
        p = workflow.Pipeline(self.run)
        self.addCleanup(p.close)
        p.conn.execute('create table synthetic_external(question_id text)')
        qid = next(iter(p.state['tag_proposals']))
        p.conn.execute('insert into synthetic_external values(?)', (qid,))
        p.conn.commit()
        self.assertEqual(self.replacement_plan(old, new)[1][0]['reason'], 'external_paper_reference')
        p.conn.execute('drop table synthetic_external')
        p.conn.execute("update knowledge_nodes set deleted_at='2026-01-01' where id=?", (self.knowledge,))
        p.conn.commit()
        self.assertEqual(self.replacement_plan(old, new)[1][0]['reason'], 'inactive_tag_catalog')
        p.conn.execute('update knowledge_nodes set deleted_at=null where id=?', (self.knowledge,))
        p.conn.execute('update questions set version=version+1 where id=?', (qid,))
        p.conn.commit()
        self.assertEqual(self.replacement_plan(old, new)[1][0]['reason'], 'publication_rows_changed')
        self.assertEqual(state_path.read_bytes(), before)

    def test_compensate_exact_nonempty_before_images_and_stop_on_later_edits(self):
        from highschoolphysics import ingestion_tags, question_bank

        self.advance()
        p = workflow.Pipeline(self.run)
        self.addCleanup(p.close)
        qids = [item['published_question_ids'][0] for item in p.items()][:4]
        entries = [dict(question_id=qid, question_version=1, expected_revision=0,
                        knowledge=[self.knowledge], ability=[], literacy=[]) for qid in qids]
        question_bank.save_tags(p.repo, p.actor, {'entries': entries})
        p.conn.execute("update question_tags set rationale='fixture teacher metadata', confidence=.45, "
                       "version=4, enabled=0 where question_id=?", (qids[0],))
        p.conn.commit()
        before = {qid: ingestion_tags.tag_rows(p.conn, qid) for qid in qids}
        entries = [dict(entry, expected_revision=1) for entry in entries]
        p.state['stage'] = 'adopt_tags'
        p.save()
        payload = {'entries': entries, 'journal_version': 1}
        # Fail after the domain write but before journal insertion. Neither may commit.
        db_before = tuple(p.conn.iterdump())
        with patch.object(ingestion_tags, 'record_operation', side_effect=RuntimeError('cut')):
            with self.assertRaisesRegex(RuntimeError, 'cut'):
                p.adopt(payload)
        self.assertEqual(tuple(p.conn.iterdump()), db_before)
        p.adopt(payload)
        fresh = workflow.Pipeline(self.run)
        self.addCleanup(fresh.close)
        self.assertTrue(fresh.adopt(payload)['recovered'])  # SQLite committed, state file has no result.
        q1, q2, q3, q4 = qids
        preview = self.tag_cli('tag-compensate')
        self.assertEqual(preview[1][0]['pending'], 4)
        one = self.tag_cli('tag-compensate', '--question-id', q1)[1][0]['compensation_sha256']
        scope = ('--question-id', q1, '--question-id', q3)
        token = self.tag_cli('tag-compensate', *scope)[1][0]['compensation_sha256']
        q4_token = self.tag_cli('tag-compensate', '--question-id', q4)[1][0]['compensation_sha256']
        wider = self.tag_cli('tag-compensate', '--expect-compensation-sha', one)
        self.assertEqual(wider, (2, [{'status': 'blocked', 'reason': 'tag_compensation_selection_changed'}]))
        question_bank.save_tags(p.repo, p.actor, {'entries': [dict(entries[1], expected_revision=2, knowledge=[])]})
        self.assertEqual(self.tag_cli('tag-compensate', '--expect-compensation-sha',
                                      preview[1][0]['compensation_sha256'])[0], 2)
        self.assertEqual(question_bank.tag_revision(p.conn, q1), 2)
        p.conn.execute("""create trigger fixture_abort before delete on question_tags
                          when old.question_id = '%s' begin select raise(abort,'fixture'); end""" % q3)
        p.conn.commit()
        apply = (*scope, '--expect-compensation-sha', token)
        self.assertEqual(self.tag_cli('tag-compensate', *apply)[0], 2)
        self.assertEqual(question_bank.tag_revision(p.conn, q1), 2)
        p.conn.execute('drop trigger fixture_abort')
        p.conn.commit()
        self.assertEqual(self.tag_cli('tag-compensate', *apply)[1][0]['restored'], 2)
        self.assertEqual(self.tag_cli('tag-compensate', *apply)[1][0]['status'], 'already_compensated')
        for qid in (q1, q3):
            self.assertEqual(ingestion_tags.tag_rows(p.conn, qid), before[qid])
            self.assertEqual(question_bank.tag_revision(p.conn, qid), 3)
        self.assertFalse(ingestion_tags.tag_rows(p.conn, q2))
        paper = p.repo.assemble_paper(p.actor['id'], 'Snapshot fixture', 'test',
                                      [{'question_id': q4, 'points': 1}])
        p.repo.create_assessment_from_paper(p.actor['id'], paper['paper']['id'], 'class-physics-1',
                                            'Snapshot fixture', '', '高二', '2026-01-01')
        snapshot = ingestion_tags.snapshot_sha(p.conn, q4)
        self.assertEqual(self.tag_cli('tag-compensate', '--question-id', q4, '--expect-compensation-sha', q4_token),
                         (2, [{'status': 'blocked', 'reason': 'tag_compensation_version_or_snapshot_changed'}]))
        self.assertEqual(ingestion_tags.snapshot_sha(p.conn, q4), snapshot)
        question_bank.save_tags(p.repo, p.actor, {'entries': [dict(entries[0], expected_revision=3, knowledge=[])]})
        self.assertEqual(self.tag_cli('tag-compensate', *apply),
                         (2, [{'status': 'blocked', 'reason': 'tag_compensation_version_or_snapshot_changed'}]))
        self.assertEqual(question_bank.tag_revision(p.conn, q1), 4)
        self.assertEqual(p.conn.execute("select count(*) from audit_events where "
                                        "action='ingestion_question_tags_compensated'").fetchone()[0], 2)
        self.assertFalse(p.conn.execute('pragma foreign_key_check').fetchall())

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

        self.assertEqual(invoke(workflow.main, 'resume', '--reason', 'Arm before publishing'), (None, '{"status": "resumed"}\n'))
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
