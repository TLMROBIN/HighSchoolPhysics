"""Bounded offline answer matching for one already-converted paper."""

import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time

from . import document_ingestion as documents
from .batch_files import Halt, atomic_json, digest_file, locked
from .document_models import canonical_json
from .document_store import DocumentStore, DocumentStoreError
from .errors import DomainError
from .repository import PhysicsRepository


def _digest(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _compute(db, actor_id, paper_id, answer_id, document_root, receipt):
    started = time.process_time()
    counts = {"selects": 0}

    def count_select(statement):
        if statement.lstrip().lower().startswith("select"):
            counts["selects"] += 1

    with closing(sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.set_trace_callback(count_select)
        conn.execute("begin")
        actor = PhysicsRepository(conn)._actor(actor_id)
        paper, answer = documents._answer_attachment_tasks(conn, actor, paper_id, answer_id)
        items = documents._answer_attachment_items(conn, actor, paper_id)
        store = DocumentStore(document_root, create=False)
        keys = documents._answer_group_keys(conn, actor, answer_id)
        raw, source = documents._answer_group_inputs(store, keys)
        conversions = []
        for task in (paper, answer):
            row = conn.execute(
                """select f.sha256,c.id,c.generation,c.layout_key,c.output_sha256
                   from document_files f join document_conversions c on c.id=? and c.task_id=?
                   where f.id=? and f.school_id=? and c.school_id=f.school_id""",
                (task["conversion_id"], task["id"], task["input_document_id"], actor["school_id"]),
            ).fetchone()
            if row is None:
                raise Halt("conversion_unavailable")
            conversions.append(dict(row))
        paper_layout = store.read(conversions[0]["layout_key"], max_bytes=100 * 1024 * 1024)
        package = Path(__file__).parent
        fingerprint = _digest({
            "code": [(str(path.relative_to(package)), digest_file(path)) for path in sorted(package.rglob("*.py"))],
            "python": list(sys.version_info),
            "scope": [db, str(store.root), actor_id, actor["school_id"], actor["role"]],
            "tasks": [[task[key] for key in ("id", "status", "generation", "original_paper_id", "created_by")]
                      for task in (paper, answer)],
            "conversions": conversions,
            "layouts": [hashlib.sha256(layout).hexdigest() for layout in (paper_layout, raw)],
            "legacy_source": hashlib.sha256(source).hexdigest() if source is not None else None,
            "candidates": [dict(row) for row in items],
        })
        del paper_layout
        try:
            previous = json.loads(Path(receipt).read_text(encoding="utf-8"))
            if previous["fingerprint"] == fingerprint and _digest(previous["preview"]) == previous["result_sha256"]:
                return dict(previous, reused=True, metrics=dict(counts, cpu_seconds=time.process_time() - started))
        except (OSError, ValueError, TypeError, KeyError):
            pass
        groups = documents._split_answer_groups(answer_id, raw, source)
        matches, issues = documents._answer_attachment_matches(items, groups, paper_id, answer_id)
    preview = dict(preview=True, paper_task_id=paper_id, answer_task_id=answer_id, matches=matches, issues=issues)
    return dict(preview=preview, result_sha256=_digest(preview), fingerprint=fingerprint,
                reused=False, metrics=dict(counts, cpu_seconds=time.process_time() - started))


def _worker():
    timeout, *args = json.load(sys.stdin)
    signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        result = _compute(*args)
    except (DomainError, documents.IngestionError, DocumentStoreError, Halt, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": getattr(exc, "code", type(exc).__name__)}))
        return
    print(json.dumps(result, ensure_ascii=False))


def run_preview(db, actor, paper, answers, work, timeout):
    if not math.isfinite(timeout) or timeout <= 0:
        raise Halt("invalid_timeout")
    db, work = Path(db).resolve(), Path(work).resolve()
    root = Path(os.environ.get("HSP_DOCUMENT_ROOT") or db.parent / "documents").resolve()
    if not db.is_file() or not root.is_dir():
        raise Halt("local_database_or_documents_missing")
    work.mkdir(parents=True, mode=0o700, exist_ok=True)
    if work.stat().st_mode & 0o077 or work.is_relative_to(root) or work == db.parent:
        raise Halt("private_preview_directory_required")
    status, receipt = work / "status.json", work / "answer-preview.json"
    with locked(work) as lock:
        started = time.time()
        running = dict(state="running", started_at=started, timeout_seconds=timeout)
        atomic_json(status, running)
        try:
            # The worker inherits the lock and its own alarm bounds an orphan's lifetime.
            child = subprocess.run(
                [sys.executable, "-c", "from highschoolphysics.answer_preview import _worker; _worker()"],
                input=json.dumps([timeout, str(db), actor, paper, answers, str(root), str(receipt)]),
                text=True, capture_output=True, timeout=timeout, pass_fds=(lock.fileno(),),
            )
            if child.returncode == -signal.SIGALRM:
                raise subprocess.TimeoutExpired(child.args, timeout)
            if child.returncode:
                raise Halt("preview_worker_failed")
            result = json.loads(child.stdout)
            if "error" in result:
                raise Halt(result["error"])
            if not result["reused"]:
                atomic_json(receipt, result)
            summary = dict(state="complete", fingerprint=result["fingerprint"], reused=result["reused"],
                           matches=len(result["preview"]["matches"]), issues=len(result["preview"]["issues"]),
                           wall_seconds=time.time() - started, **result["metrics"])
        except subprocess.TimeoutExpired:
            summary = dict(state="timed_out", code="answer_preview_timeout")
        except KeyboardInterrupt:
            summary = dict(state="interrupted", code="answer_preview_interrupted")
        except (Halt, OSError, ValueError) as exc:
            summary = dict(state="failed", code=str(exc) if isinstance(exc, Halt) else type(exc).__name__)
        atomic_json(status, dict(running, **summary, finished_at=time.time()))
        return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--paper-task", required=True)
    parser.add_argument("--answer-task", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--timeout-seconds", type=float, default=120)
    args = parser.parse_args(argv)
    try:
        result = run_preview(args.db, args.actor, args.paper_task, args.answer_task, args.work, args.timeout_seconds)
    except (Halt, OSError) as exc:
        result = dict(state="failed", code=str(exc) if isinstance(exc, Halt) else type(exc).__name__)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["state"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
