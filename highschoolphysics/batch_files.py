"""Filesystem primitives shared by the batch and standalone maintenance commands."""

import argparse
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import tempfile
import stat
import sys
from functools import wraps
from contextvars import ContextVar
from contextlib import contextmanager, redirect_stdout, redirect_stderr


class Halt(RuntimeError):
    pass


# Output may be consumed by an external supervisor. Limit it to fixed codes,
# excluding the detailed evidence used for operator diagnosis on the host.
_FAILURE_CODES = frozenset('''
    accepted_answer_evidence_missing_or_stale active_tag_ontology_missing actor_school_changed
    agent_audit_already_received agent_audit_checks_incomplete agent_audit_item_not_pending
    agent_audit_wrong_stage agent_evidence_note_required agent_packet_wrong_stage
    agent_receipt_binding_changed agent_receipt_pages_required agent_receipts_wrong_stage
    agent_tag_proposal_already_received agent_tag_proposal_questions_changed
    agent_tag_proposal_version_changed agent_tag_proposal_wrong_stage
    agent_tag_review_note_required agent_tag_review_scope_exceeded agent_tag_review_wrong_stage
    answer_asset_cleanup_must_only_remove_nonpaper_images answer_content_changed
    answer_correction_content_stage_required answer_correction_paper_review_binding_mismatch
    answer_correction_requires_bound_paper_review answer_key_not_unambiguous
    answer_mapping_incomplete_or_ambiguous answer_review_stage_required answer_source_changed
    answer_source_not_unique answer_source_unavailable answer_task_mismatch
    approved_answer_spans_incomplete asset_change_requires_source_verified_receipt asset_missing
    blocking_conversion_issue candidate_inventory_changed
    cannot_defer_after_answer_attachment_started cannot_defer_every_item
    cannot_defer_published_item child_answer_missing
    child_omission_has_existing_answer_or_options
    child_omission_requires_multi_part_paper_review child_omission_source_child_missing
    child_omission_source_document_missing combined_visual_review_stale content_audit_stale
    content_deferral_requires_blocked_watchdog_item
    content_stage_answer_review_requires_fresh_paper_review
    content_stage_paper_correction_requires_unaudited_sample conversion_failed
    conversion_missing conversion_wait_timeout database_missing deferral_item_unavailable
    deferral_reason_changed deferral_requires_paper_review_and_reason deferral_revision_conflict
    deferred_content_watchdog_evidence_changed deferred_item_changed empty_paper
    explicit_agent_handoff_required external_paper_reference failed_tag_watchdog_evidence_missing
    figure_references_changed final_tag_readback_mismatch final_version_changed forbidden
    foreign_key_or_constraint_blocks_rollback idempotency_conflict inactive_tag_catalog
    invalid_additional_page_evidence invalid_agent_receipt invalid_agent_receipt_batch
    invalid_agent_tag_review invalid_answer_asset_cleanup
    invalid_content_stage_answer_correction_item invalid_issue_resolution invalid_manifest_index
    invalid_omitted_child_keys invalid_omitted_children_receipt invalid_options
    invalid_patch_list invalid_patch_text invalid_request invalid_review_item
    invalid_rollback_token invalid_source_span_cleanup invalid_source_verified_option_structure
    invalid_tag_selection item_already_reviewed kind_change_requires_source_verified_receipt
    knowledge_tags_required late_paper_correction_item_unavailable
    late_paper_correction_requires_bound_prior_paper_review
    late_paper_correction_requires_prepublication_review_stage
    manifest_requires_unambiguous_paper_answers_and_expected_numbers manual_tags_preserved
    not_found option_structure_changed paper_review_stage_required patch_outside_stage
    pending_tag_batch_changed pending_tag_digest_required pending_tag_replacement_missing
    preamble_asset_is_not_source_figure preamble_figure_scope_invalid
    preamble_visual_receipt_evidence_mismatch publication_has_no_precise_undo_record
    publication_missing publication_operation_changed publication_preview_files_changed
    publication_receipt_changed publication_receipt_incomplete publication_receipt_invalid
    publication_receipt_or_result_changed publication_rows_changed published_content_drift
    published_content_readback_mismatch published_tags_drift question_number_or_order_mismatch
    question_version_conflict requires_complete_paper requires_complete_paper_at_publish_stage
    requires_first_publication_without_reuse resume_reason_required review_blocked
    review_checks_incomplete review_evidence_changed review_source_file_mismatch
    reviewed_document_changed rollback_preview_changed
    rollback_requires_publication_before_tag_work rolled_back_run_is_final run_already_exists
    run_database_changed runner_already_active runner_lock_changed runner_lock_unavailable
    runner_stale source_asset_block_mismatch source_asset_not_adjacent_to_question
    source_asset_transfer_evidence_required source_blocks_missing source_file_changed
    source_page_preview_unavailable source_restore_requires_prepublication_stage
    source_span_change_not_enabled source_span_cleanup_must_remove_only_trailing_paper_spans
    source_verified_asset_refs_must_match_document source_verified_child_omission_changed
    state_conflict step_failed stop_entry_changed stop_entry_invalid stop_resume_interrupted invalid_run_state
    stored_tag_receipts_do_not_match_proposals tag_adoption_already_compensated
    tag_adoption_before_image_unavailable tag_adoption_journal_changed
    tag_adoption_journal_missing tag_adoption_request_changed tag_atomicity_or_concurrent_edit
    tag_audit_publication_changed tag_audit_page_file_changed tag_audit_pages_changed tag_batch_requires_both_sources
    tag_compensation_journal_changed tag_compensation_readback_changed
    tag_compensation_selection_changed tag_compensation_selection_invalid
    tag_compensation_unavailable tag_compensation_version_or_snapshot_changed
    tag_pending_transition_unavailable tag_preflight_wrong_stage tag_proposal_changed
    tag_proposal_missing tag_proposal_wrong_stage tag_question_item_missing
    tag_receipt_file_changed tag_receipt_item_coverage_changed
    tag_receipt_question_coverage_changed tag_revision_conflict tag_watchdog_already_passed
    tag_source_ambiguous tag_source_correction_changed tag_source_evidence_changed
    tag_source_packet_changed tag_source_required tag_source_transition_unavailable tag_source_wrong_stage
    tag_watchdog_not_complete tag_watchdog_receipt_changed
    tag_watchdog_requires_independent_reviewer tag_watchdog_sample_changed
    unassigned_source_figure unexpected_side_effect_or_foreign_key
    unexpected_source_asset_evidence unknown_patch_target unknown_stage unresolved_parser_issue
    unsupported_blocking_conversion_issue use_source_bound_agent_review_or_audit
    verified_publication_arm_required verified_publication_must_be_enabled_before_first_publish
    verified_publication_request_changed visual_conversion_issue_evidence_incomplete
    visual_evidence_note_required visual_issue_evidence_incomplete
    visual_page_image_hash_required visual_page_required visual_receipt_changed
    visual_receipt_hash_or_revision_mismatch visual_review_required watchdog_checks_incomplete
    watchdog_content_not_complete_for_tags watchdog_contract_failure watchdog_not_complete
    watchdog_quality_failure watchdog_stop workflow_version_changed
'''.split())


def failure_code(error, default='step_failed'):
    candidate = str(error).partition(':')[0] if isinstance(error, Halt) else getattr(error, 'code', None)
    return candidate if isinstance(candidate, str) and candidate in _FAILURE_CODES else default


_cli_output = ContextVar('batch_cli_output', default=None)


def emit_json(payload):
    output = _cli_output.get()
    print(json.dumps(payload, ensure_ascii=False), file=sys.stdout if output is None else output, flush=True)


def structured_cli(command):
    """Only explicit public records leave the CLI, including on unexpected errors."""
    @wraps(command)
    def run(*args, **kwargs):
        token = _cli_output.set(sys.stdout)
        try:
            with open(os.devnull, 'w') as sink, redirect_stdout(sink), redirect_stderr(sink):
                try:
                    return command(*args, **kwargs)
                except KeyboardInterrupt:
                    emit_json({'error': 'interrupted'})
                    return 130
                except Exception as exc:
                    emit_json({'error': failure_code(exc)})
                    return 2
        finally:
            _cli_output.reset(token)
    return run


class BatchArgumentParser(argparse.ArgumentParser):
    def _print_message(self, message, file=None):
        if message:
            emit_json({'help': message})

    def error(self, message):
        emit_json({'error': 'invalid_command_arguments'})
        self.exit(2)


def atomic_json(path, value, exclusive=False, *, before_replace=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.pipeline-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace()
        if exclusive:
            try:
                os.link(name, path)
            except FileExistsError:
                pass
        else:
            os.replace(name, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def digest_file(path, *, check=None):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            if check is not None:
                check()
            h.update(chunk)
    return h.hexdigest()


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def entry(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


RESUME_RECORD = 'resume.last.json'
RESUME_BEFORE = 'resume.last.before.json'
RESUME_STOP = 'resume.last.stop.json'
RESUME_STOP_LIMIT = 1024*1024
RESUME_STATE_LIMIT = 128*1024*1024
STOP_ENTRIES = ('STOP.json', 'STOP.resume', 'resume.before.json')


def inode_id(info):
    return [info.st_dev, info.st_ino]


def resume_record(directory):
    path = directory/RESUME_RECORD
    if entry(path) is None:
        if entry(directory/RESUME_BEFORE) is not None or entry(directory/RESUME_STOP) is not None:
            raise Halt('stop_resume_interrupted')
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            data = stream.read(8193)
            if len(data) > 8192:
                raise ValueError
            record = json.loads(data)
        if not isinstance(record, dict) or record.get('version') != 1:
            raise ValueError
        hashes = [record.get(name) for name in ('before_sha256', 'after_sha256', 'request_sha256')]
        stop_hash = record.get('stop_sha256')
        if (record.get('stop_inode') is None) != (stop_hash is None):
            raise ValueError
        if stop_hash is not None:
            hashes.append(stop_hash)
        if any(not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{64}', value) is None for value in hashes):
            raise ValueError
    except (OSError, ValueError) as exc:
        raise Halt('stop_resume_interrupted') from exc
    return record


def resume_archive_sha(path, expected_inode, limit):
    """Hash only the pinned regular file, capping reads even if it grows."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        original = os.fstat(stream.fileno())
        if (not stat.S_ISREG(original.st_mode) or inode_id(original) != expected_inode
                or original.st_size > limit):
            raise Halt('stop_resume_interrupted')
        digest = hashlib.sha256()
        remaining = limit
        while chunk := stream.read(min(1024*1024, remaining+1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise Halt('stop_resume_interrupted')
            digest.update(chunk)
        current = entry(path)
        if current is None or inode_id(current) != expected_inode or (
                current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (
                    original.st_size, original.st_mtime_ns, original.st_ctime_ns):
            raise Halt('stop_resume_interrupted')
        return digest.hexdigest()


def resume_matches(directory, record, before=RESUME_BEFORE):
    try:
        lock = entry(directory/'runner.lock')
        if lock is None or not stat.S_ISREG(lock.st_mode) or inode_id(lock) != record['lock_inode']:
            return False
        if resume_archive_sha(directory/before, record['before_inode'], RESUME_STATE_LIMIT) != record['before_sha256']:
            return False
        stop_inode = record.get('stop_inode')
        if stop_inode is not None and resume_archive_sha(
                directory/RESUME_STOP, stop_inode, RESUME_STOP_LIMIT) != record['stop_sha256']:
            return False
        require_same_entry(directory/'runner.lock', lock, 'stop_resume_interrupted')
    except (Halt, OSError, KeyError):
        return False
    return True


def stopped(directory):
    if any(entry(directory/name) is not None for name in STOP_ENTRIES):
        return True
    try:
        record = resume_record(directory)
    except Halt:
        return True
    return record is not None and not resume_matches(directory, record)


def stop_checkpoint(directory):
    """Check STOP and capture resume metadata around a full stop verification."""
    check_lock(directory)
    if any(entry(directory/name) is not None for name in STOP_ENTRIES):
        raise Halt('watchdog_stop')
    entries = [entry(directory/name) for name in (RESUME_RECORD, RESUME_BEFORE, RESUME_STOP)]
    return tuple(None if info is None else
                 (*inode_id(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns) for info in entries)


def require_same_entry(path, original, code):
    current = entry(path)
    if current is None or not stat.S_ISREG(current.st_mode) or not os.path.samestat(current, original):
        raise Halt(code)


@contextmanager
def observe_lock(directory, *, create=False):
    """Pin the lock inode, even for an observer that must run during a stalled worker."""
    directory = Path(directory).resolve()
    if create:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory/'runner.lock'
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT | os.O_RDWR
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise Halt('runner_lock_unavailable') from exc
    original = os.fstat(fd)
    if not stat.S_ISREG(original.st_mode):
        os.close(fd)
        raise Halt('runner_lock_unavailable')
    with os.fdopen(fd, 'rb') as stream:

        def verify():
            require_same_entry(path, original, 'runner_lock_changed')

        verify()
        yield stream, verify
        verify()


_held_locks = ContextVar('batch_runner_locks', default={})


def check_lock(directory, *, required=False):
    verifier = _held_locks.get().get(Path(os.path.abspath(directory)))
    if verifier is not None:
        verifier()
    elif required:
        raise Halt('runner_lock_unavailable')


@contextmanager
def locked(directory, *, create=True):
    requested = Path(os.path.abspath(directory))
    directory = requested.resolve()
    with observe_lock(directory, create=create) as (stream, verify):
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Halt('runner_already_active') from exc
        verify()
        token = _held_locks.set({**_held_locks.get(), requested: verify, directory: verify})
        try:
            yield stream
        finally:
            _held_locks.reset(token)
