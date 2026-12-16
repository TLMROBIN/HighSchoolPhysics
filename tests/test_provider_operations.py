import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from highschoolphysics import diagnosis, learning, provider_operations as ops, student_learning
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.errors import InvalidRequest, PermissionDenied, StateConflict
from highschoolphysics.exam_review import AI_FIELDS
from highschoolphysics.providers import model_provider
from highschoolphysics.repository import PhysicsRepository
from tests.test_diagnosis import card
from tests.test_diagnosis_adaptive import sample


class ProviderOpsTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        initialize_database(self.conn)
        seed_demo_data(self.conn)
        self.repo = PhysicsRepository(self.conn)
        self.admin = self.repo._actor("user-admin")
        self.school = self.admin["school_id"]
        self.calls = []
        patcher = patch.dict("os.environ", {"HSP_PROVIDER_TEST_LOOPBACK": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        calls = self.calls

        class MockProvider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, value):
                if not isinstance(value, bytes):
                    value = json.dumps(value, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(value)))
                self.end_headers()
                self.wfile.write(value)

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(("POST", self.path))
                host = f"http://127.0.0.1:{self.server.server_port}"
                if self.path == "/api/v4/file-urls/batch":
                    self.send({"code": 0, "data": {"batch_id": "fixture", "file_urls": [host + "/upload"]}})
                    return
                if payload["max_tokens"] == 32:
                    response = "OK"
                elif payload["model"] == "tag":
                    response = {"knowledge_tags": [{"id": "fixture-force", "rationale": "合力与质量决定加速度"}],
                                "ability_tags": [], "literacy_tags": []}
                elif payload["model"] == "review":
                    response = dict.fromkeys(AI_FIELDS, "用合力除以质量")
                else:
                    response = {**card(), "adaptive": sample()}
                content = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
                self.send({"choices": [{"message": {"content": content}}],
                           "usage": {"prompt_tokens": 30, "completion_tokens": 7}})

            def do_PUT(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                calls.append(("PUT", self.path, data.startswith(b"%PDF-1.4")))
                self.send(b"")

            def do_GET(self):
                calls.append(("GET", self.path))
                if self.path == "/archive":
                    archive = io.BytesIO()
                    with ZipFile(archive, "w") as zf:
                        zf.writestr("full.md", "1. Calculate acceleration.")
                        zf.writestr("middle.json", '{"pdf_info":[{}]}')
                        zf.writestr("content_list.json", '[{"type":"text"}]')
                    self.send(archive.getvalue())
                else:
                    host = f"http://127.0.0.1:{self.server.server_port}"
                    self.send({"code": 0, "data": {"extract_result": [
                        {"state": "done", "full_zip_url": host + "/archive"},
                    ]}})

        mock = ThreadingHTTPServer(("127.0.0.1", 0), MockProvider)
        self.addCleanup(mock.server_close)
        self.addCleanup(mock.shutdown)
        Thread(target=mock.serve_forever, daemon=True).start()
        self.endpoint = f"http://127.0.0.1:{mock.server_port}"

    def config(self, kind, model, **kwargs):
        return ops.save(self.repo, self.admin, dict({
            "provider_kind": kind, "provider_name": model, "model_name": model,
            "secret": "synthetic-key-4761", "replace_key": "1", "api_endpoint": self.endpoint,
            "enabled": "1", "daily_call_limit": 2,
        }, **kwargs))["config"]

    def select(self, purpose, config):
        ops.select(self.repo, self.admin, {"purpose": purpose, "selection": config})

    def request(self, purpose, mode="structure"):
        row = model_provider(self.conn, self.school, purpose)
        return {"purpose": purpose, "mode": mode, "provider_config_id": row["id"],
                "config_token": ops.config_token(row), "request_id": uuid4().hex, "confirm_cost": "1"}

    def test_edit_by_id_preserves_key_until_explicit_rotation_and_does_not_switch_routing(self):
        old = self.config("llm", "tag")
        second = self.config("llm", "review")
        self.select("shared", old["id"])
        self.select("exam_review", second["id"])
        self.select("diagnosis", "follow")
        edited = self.config("llm", "tag-v2", provider_config_id=old["id"], replace_key="0", secret="")
        self.assertEqual(old["id"], edited["id"])
        self.assertEqual(old["key_version"], edited["key_version"])
        self.assertEqual("••••", edited["secret_masked"])
        self.assertNotIn("4761", json.dumps(edited))
        self.assertEqual(old["id"], model_provider(self.conn, self.school, "diagnosis")["id"])
        self.assertEqual(second["id"], model_provider(self.conn, self.school, "exam_review")["id"])
        before = edited["updated_at"]
        checked = self.repo.test_provider_connection(self.admin["id"], edited["id"])
        self.assertEqual(before, checked["updated_at"])
        self.assertEqual("ready", checked["last_test_status"])
        self.assertEqual([], self.calls)
        changed = self.config("llm", "tag-v2", provider_config_id=old["id"], secret="new-synthetic-key")
        self.assertNotEqual(old["key_version"], changed["key_version"])
        self.select("diagnosis", "paused")
        self.assertIsNone(model_provider(self.conn, self.school, "diagnosis"))
        self.assertEqual(old["id"], model_provider(self.conn, self.school, "question_tagging")["id"])

    def test_structure_probes_validate_all_four_purposes_use_mock_and_keep_product_records(self):
        for purpose, kind, model in (("question_tagging", "llm", "tag"), ("exam_review", "llm", "review"),
                                     ("diagnosis", "diagnosis", "diag"), ("mineru_api", "mineru_api", "vlm")):
            with self.subTest(purpose=purpose):
                config = self.config(kind, model)
                self.select(purpose, config["id"])
                request = self.request(purpose)
                before = [self.conn.execute(f"select count(*) from {table}").fetchone()[0]
                          for table in ("diagnostic_cards", "questions", "document_parse_tasks")]
                self.assertTrue(ops.smoke(self.repo, self.admin, request)["test_passed"])
                with self.assertRaises(StateConflict):
                    ops.smoke(self.repo, self.admin, request)
                self.assertEqual(before, [self.conn.execute(f"select count(*) from {table}").fetchone()[0]
                                          for table in ("diagnostic_cards", "questions", "document_parse_tasks")])
                outcome = self.conn.execute("select outcome,key_version from provider_usage_events where provider_config_id=?",
                                            (config["id"],)).fetchone()
                self.assertEqual(("success", config["key_version"]), tuple(outcome))
        self.assertIn(("PUT", "/upload", True), self.calls)
        self.assertIn(("GET", "/archive"), self.calls)

    def test_permission_address_budget_and_confirmation_gate_outbound_request(self):
        config = self.config("llm", "tag", daily_call_limit=1)
        self.select("question_tagging", config["id"])
        request = self.request("question_tagging", "connection")
        with self.assertRaises(PermissionDenied):
            ops.smoke(self.repo, self.repo._actor("user-teacher-li"), request)
        with self.assertRaises(InvalidRequest):
            ops.smoke(self.repo, self.admin, {**request, "confirm_cost": ""})
        with self.assertRaises(InvalidRequest):
            self.config("llm", "unsafe", api_endpoint="https://169.254.169.254/")
        self.assertEqual([], self.calls)
        self.assertTrue(ops.smoke(self.repo, self.admin, request)["test_passed"])
        self.conn.execute("update provider_smoke_attempts set created_at=datetime('now','-90 seconds')")
        self.conn.commit()
        with self.assertRaisesRegex(InvalidRequest, "预算"):
            ops.smoke(self.repo, self.admin, self.request("question_tagging", "connection"))
        self.assertEqual([("POST", "/v1/chat/completions")], self.calls)

    def test_worker_keeps_paused_jobs_and_generates_after_switch_to_shared(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "worker.sqlite3"
            conn = connect(path)
            self.addCleanup(conn.close)
            initialize_database(conn)
            seed_demo_data(conn)
            repo = PhysicsRepository(conn)
            admin = repo._actor("user-admin")
            repo.resolve_review_item("user-teacher-li", "resp-1001-q2", "C", "合成复核")
            repo.grade_assessment("user-teacher-li", "assess-week-1", publish=True)
            learning.migrate(conn)
            wrong = student_learning.wrongs(repo, repo._actor("stu-1001"))[0]
            eligible = diagnosis.question_input(repo, wrong["question_id"], snapshot=wrong["snapshot"])
            diagnosis.enqueue(repo, wrong["question_id"], eligible)
            conn.commit()
            shared = repo.save_provider_config(
                admin["id"], "llm", "Shared", "fixture-shared", "synthetic-worker-key",
                self.endpoint, True,
            )
            ops.select(repo, admin, {"purpose": "diagnosis", "selection": "paused"})
            self.assertIsNone(diagnosis.run_once(path))
            self.assertEqual(0, conn.execute("select attempts from diagnostic_jobs").fetchone()[0])
            self.assertEqual([], self.calls)
            ops.select(repo, admin, {"purpose": "diagnosis", "selection": "follow"})
            self.assertIsNotNone(diagnosis.run_once(path))
            self.assertEqual("model:fixture-shared", conn.execute("select source from diagnostic_cards").fetchone()[0])
            self.assertEqual(("success", shared["key_version"]), tuple(conn.execute(
                "select outcome,key_version from provider_usage_events where request_type='diagnosis'"
            ).fetchone()))
            self.assertEqual([("POST", "/v1/chat/completions")], self.calls)

    def test_smoke_returns_fresh_status_ledger_and_rotated_request_id_for_success_and_failure(self):
        cfg = self.config("llm", "tag", daily_call_limit=5)
        self.select("question_tagging", cfg["id"])
        req = self.request("question_tagging", "structure")
        res = ops.smoke(self.repo, self.admin, req)
        self.assertTrue(res["test_passed"])
        self.assertNotEqual(req["request_id"], res["new_request_id"])
        self.assertEqual(32, len(res["new_request_id"]))
        self.assertEqual("question_tagging", res["purpose"])
        self.assertEqual(cfg["id"], res["provider_config_id"])
        self.assertIn("tag", res["recent_test_text"])
        self.assertIn("通过", res["recent_test_text"])
        self.assertIn(cfg["key_version"][:10], res["recent_test_text"])
        self.assertEqual(1, res["daily_calls"])
        self.assertEqual(1, len(res["ledger_rows"]))
        self.assertEqual("success", res["ledger_rows"][-1]["outcome"])
        self.assertEqual("question_tagging_structure_check", res["ledger_rows"][-1]["request_type"])

        with self.assertRaises(StateConflict):
            ops.smoke(self.repo, self.admin, {**req, "request_id": res["new_request_id"]})
        self.assertEqual(1, len(self.calls))

        # A structure mismatch still consumes the confirmed request and is shown in the ledger.
        bad = self.config("llm", "review", daily_call_limit=5)
        self.select("question_tagging", bad["id"])
        bad_req = self.request("question_tagging", "structure")
        bad_res = ops.smoke(self.repo, self.admin, bad_req)
        self.assertFalse(bad_res["test_passed"])
        self.assertNotEqual(bad_req["request_id"], bad_res["new_request_id"])
        self.assertEqual(1, bad_res["daily_calls"])
        self.assertIn("review", bad_res["recent_test_text"])
        self.assertEqual("failed", bad_res["ledger_rows"][-1]["outcome"])
        self.assertEqual(
            self.repo.admin_dashboard_section(self.admin["id"], "operations")["provider_usage_events"],
            bad_res["ledger_rows"],
        )
        self.assertEqual(2, len(self.calls))
        self.assertNotIn("synthetic-key-4761", json.dumps(bad_res))
