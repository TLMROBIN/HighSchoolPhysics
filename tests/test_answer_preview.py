import json
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from highschoolphysics import answer_preview as preview, document_ingestion as documents
from highschoolphysics.batch_files import locked, Halt
from tests import test_ingestion_pipeline


class AnswerPreviewTests(unittest.TestCase):
    def setUp(self):
        fixture = test_ingestion_pipeline.PipelineTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.advance("attach_answers")
        pipeline = test_ingestion_pipeline.workflow.Pipeline(fixture.run)
        self.addCleanup(pipeline.close)
        self.pipeline = pipeline
        self.db = fixture.db
        self.work = fixture.root / "private-preview"
        self.paper = pipeline.state["paper_task"]
        self.answers = pipeline.state["answers_task"]
        self.args = (self.db, fixture.actor, self.paper, self.answers, self.work)
        self.receipt = self.work / "answer-preview.json"

    def test_receipt_reuses_exact_match_and_invalidates_inputs_and_permissions(self):
        expected = documents.attach_answers(
            self.pipeline.conn, self.pipeline.actor, self.paper, {"answer_task_id": self.answers}, self.db)
        for match in expected["matches"]:
            self.assertTrue(match.pop("question_html"))
            self.assertTrue(match.pop("answer_html"))
        first = preview.run_preview(*self.args, 5)
        self.assertEqual("complete", first["state"])
        self.assertEqual(expected, json.loads(self.receipt.read_text())["preview"])
        self.assertTrue(preview.run_preview(*self.args, 5)["reused"])

        self.pipeline.conn.execute(
            "update parsed_question_items set review_revision=review_revision+1 where parse_task_id=?", (self.paper,))
        self.pipeline.conn.commit()
        changed = preview.run_preview(*self.args, 5)
        self.assertFalse(changed["reused"])
        self.assertNotEqual(first["fingerprint"], changed["fingerprint"])

        store = documents._store_for_db(self.db)
        key = self.pipeline.conn.execute(
            "select layout_key from document_conversions where task_id=?", (self.answers,)).fetchone()[0]
        path = store._path(key)
        path.write_bytes(path.read_bytes() + b"\n")
        changed_layout = preview.run_preview(*self.args, 5)
        self.assertFalse(changed_layout["reused"])
        self.assertNotEqual(changed["fingerprint"], changed_layout["fingerprint"])
        self.pipeline.conn.execute("update users set status='disabled' where id=?", (self.args[1],))
        self.pipeline.conn.commit()
        denied = preview.run_preview(*self.args, 5)
        self.assertEqual("failed", denied["state"])

    def test_timeout_reaps_busy_worker_and_same_work_dir_can_resume(self):
        real_run, real_popen = subprocess.run, subprocess.Popen
        spawned = []
        with patch.object(preview.subprocess, "run") as run:
            def suspend_worker(command, **kwargs):
                # Exercise the actual subprocess timeout and wait with a CPU-bound child.
                command = [sys.executable, "-c", "while True: pass"]
                def remember(*a, **k):
                    child = real_popen(*a, **k)
                    spawned.append(child)
                    return child

                with patch.object(subprocess, "Popen", side_effect=remember):
                    return real_run(command, **kwargs)

            run.side_effect = suspend_worker
            started = time.monotonic()
            self.assertEqual("timed_out", preview.run_preview(*self.args, .2)["state"])
            self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(1, len(spawned))
        self.assertIsNotNone(spawned[0].poll())
        self.assertFalse(self.receipt.exists())
        self.assertEqual("timed_out", json.loads((self.work / "status.json").read_text())["state"])
        self.assertEqual("complete", preview.run_preview(*self.args, 5)["state"])

    def test_parallel_preview_exits_at_existing_work_lock(self):
        with locked(self.work) as lock:
            # Release the parent's descriptor while a different process still holds the lock.
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"], pass_fds=(lock.fileno(),))
        try:
            with self.assertRaisesRegex(Halt, "runner_already_active"):
                preview.run_preview(*self.args, 5)
            self.assertFalse((self.work / "status.json").exists())
            self.assertFalse(self.receipt.exists())
        finally:
            child.kill()
            child.wait()
        self.assertEqual("complete", preview.run_preview(*self.args, 5)["state"])



if __name__ == "__main__":
    unittest.main()
