import os
import subprocess
import sys
import unittest
from pathlib import Path
from uuid import uuid4


class WorkerRequestTests(unittest.TestCase):
    def test_reconnects_during_worker_restart_with_the_same_operation(self):
        import json
        from http.client import IncompleteRead, RemoteDisconnected
        from io import BytesIO
        from unittest.mock import patch
        from urllib.error import HTTPError, URLError
        from integrations.loopforge import worker_client

        url = "http://worker.example"
        path = f"/api/v1/tasks/{uuid4()}/prepare?after_job={uuid4()}"
        payload = {"request_id": str(uuid4()), "queue_wait_seconds": 60}
        receipt = {"job_id": str(uuid4()), "action": "prepare", "status": "queued"}
        results = iter([
            RemoteDisconnected(), URLError(ConnectionRefusedError()), IncompleteRead(b"{"),
            HTTPError(url + path, 409, "Conflict", {}, BytesIO(b'{"detail":"Worker is shutting down"}')),
            BytesIO(json.dumps(receipt).encode()),
        ])
        requests = []
        clock = [0]

        def open_request(request, timeout):
            requests.append((request.full_url, request.get_method(), json.loads(request.data)))
            result = next(results)
            if isinstance(result, Exception):
                raise result
            return result

        client = worker_client.Client(url, "test-token", reconnect_seconds=20)
        with (patch.object(client.opener, "open", open_request),
              patch.object(worker_client.time, "monotonic", lambda: clock[0]),
              patch.object(worker_client.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))):
            self.assertEqual(client.request(path, payload), receipt)
        self.assertEqual(requests, [(url + path, "POST", payload)] * 5)

    def test_reconnect_window_bounds_read_retries_and_socket_timeout(self):
        from io import BytesIO
        from unittest.mock import patch
        from urllib.error import HTTPError
        from integrations.loopforge import worker_client

        clock = [0]
        attempts = []

        def unavailable(request, timeout):
            attempts.append((clock[0], timeout))
            raise HTTPError(request.full_url, 503, "Service Unavailable", {}, BytesIO())

        client = worker_client.Client("http://worker.example", "test-token", reconnect_seconds=5)
        with (patch.object(client.opener, "open", unavailable),
              patch.object(worker_client.time, "monotonic", lambda: clock[0]),
              patch.object(worker_client.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)),
              self.assertRaisesRegex(worker_client.ClientError, "HTTP 503")):
            client.request(f"/api/v1/jobs/{uuid4()}")
        self.assertEqual(attempts, [(0, 5), (1, 4), (3, 2)])
        self.assertEqual(clock[0], 5)

    def test_reconnect_does_not_retry_credentials_or_operation_conflicts(self):
        import json
        from io import BytesIO
        from unittest.mock import patch
        from urllib.error import HTTPError
        from integrations.loopforge import worker_client

        url = "http://worker.example"
        path = f"/api/v1/tasks/{uuid4()}/prepare"
        client = worker_client.Client(url, "test-token", reconnect_seconds=20)
        for code, detail in ((401, "Unauthorized"), (403, "Invalid or expired workflow approval"),
                             (409, "The task already has an active job"), (409, "Worker is shutting down?")):
            response = HTTPError(url + path, code, detail, {}, BytesIO(json.dumps({"detail": detail}).encode()))
            with (self.subTest(code=code, detail=detail), patch.object(client.opener, "open", side_effect=response) as send,
                  self.assertRaisesRegex(worker_client.ClientError, f"HTTP {code}")):
                client.request(path, {"request_id": str(uuid4())})
            send.assert_called_once()

    def test_opt_in_reconnect_does_not_replay_an_unbound_post(self):
        from unittest.mock import patch
        from urllib.error import URLError
        from integrations.loopforge import worker_client

        client = worker_client.Client("http://worker.example", "test-token", reconnect_seconds=20)
        for path, payload in (("/api/v1/planning-tasks", {}), ("/api/v1/planning-tasks", {"request_id": "not-a-uuid"}),
                              ("/api/v1/storage/slots/main/clean", {"request_id": str(uuid4())})):
            with (self.subTest(path=path, payload=payload),
                  patch.object(client.opener, "open", side_effect=URLError(ConnectionRefusedError())) as send,
                  self.assertRaises(worker_client.ClientError)):
                client.request(path, payload)
            send.assert_called_once()

    def test_default_client_keeps_three_connection_attempts(self):
        from unittest.mock import patch
        from urllib.error import URLError
        from integrations.loopforge import worker_client

        client = worker_client.Client("http://worker.example", "test-token")
        with (patch.object(client.opener, "open", side_effect=URLError(ConnectionRefusedError())) as send,
              patch.object(worker_client.time, "sleep"), self.assertRaises(worker_client.ClientError)):
            client.request("/health")
        self.assertEqual(send.call_count, 3)

    def test_legacy_unbound_post_is_not_replayed_after_a_truncated_receipt(self):
        from http.client import IncompleteRead
        from unittest.mock import patch
        from integrations.loopforge import worker_client

        client = worker_client.Client("http://worker.example", "test-token")
        with (patch.object(client.opener, "open", side_effect=IncompleteRead(b"{")) as send,
              patch.object(worker_client.time, "sleep"), self.assertRaises(worker_client.ClientError)):
            client.request("/api/v1/storage/slots/main/clean", {"confirmed": True, "cache": "Temp"})
        send.assert_called_once()


class ScriptTests(unittest.TestCase):
    def test_signed_local_context_rejects_stale_or_foreign_container_records(self):
        import hashlib
        import hmac
        import json
        from unittest.mock import patch
        from support import test_directory
        from integrations.loopforge import worker_client

        key = "test-signing-key" * 3
        sandbox = "012345abcdef"
        stage = {"operation": "plan", "workflow_run_id": "run-123"}
        payload = {"issued_at": 101.5, "expires_at": 111.5, "sandboxes": {sandbox: stage}}
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        signature = hmac.new(key.encode(), canonical, hashlib.sha256).hexdigest()
        with test_directory() as root, patch.object(worker_client.time, "time", return_value=103):
            file = root / ".unity-worker-context.json"
            worker_client.save_json(file, {"payload": payload, "signature": signature})
            self.assertEqual(worker_client.read_planning_context(file, "plan", key, sandbox, 101), stage)
            for operation, secret, container, start in (("approve", key, sandbox, 101), ("plan", key, sandbox, 102),
                                                         ("plan", "another-secret", sandbox, 101)):
                with self.assertRaises(worker_client.ClientError):
                    worker_client.read_planning_context(file, operation, secret, container, start)
            with self.assertRaises(KeyError):
                worker_client.read_planning_context(file, "plan", key, "012345accdef", 101)
        with test_directory() as root, patch.object(worker_client.time, "time", return_value=113):
            file = root / ".unity-worker-context.json"
            worker_client.save_json(file, {"payload": payload, "signature": signature})
            with self.assertRaises(worker_client.ClientError):
                worker_client.read_planning_context(file, "plan", key, sandbox, 101)

    def test_planning_artifact_binds_persistent_worker_assignment_and_digest(self):
        from integrations.loopforge.worker_client import ClientError, planning_artifact, check_planning_assignment

        task = {"task_id": str(uuid4()), "pool_id": "project-pool", "slot_id": "slot-many",
                "workflow_run_id": "run-12345", "base_commit": "a" * 40,
                "planning": {"plan_digest": "b" * 64, "plan": "Document the baseline",
                             "requirement_summary": "Write a guide", "acceptance_criteria": ["Guide exists"],
                             "test_selection": {"editmode": []}, "source_evidence": [], "baseline": []}}
        plan = planning_artifact(task)
        self.assertEqual(plan["request_id"], planning_artifact(task)["request_id"])
        self.assertEqual(plan["slot_id"], "slot-many")
        self.assertEqual(plan["plan_digest"], "b" * 64)
        self.assertEqual(plan["workflow_run_id"], "run-12345")
        check_planning_assignment(task, plan)
        for key in ("task_id", "pool_id", "slot_id", "base_commit", "workflow_run_id", "plan_digest", "plan"):
            with self.subTest(key=key), self.assertRaises(ClientError):
                check_planning_assignment(task, {**plan, key: "wrong"})

    def test_accept_planning_requires_the_exact_approved_artifact(self):
        import hashlib
        from types import SimpleNamespace
        from unittest.mock import patch, Mock
        from support import test_directory
        from integrations.loopforge import worker_client

        task_id = str(uuid4())
        task = {"task_id": task_id, "pool_id": "arbitrary-pool", "slot_id": "available-sandbox",
                "workflow_run_id": "run-890", "base_commit": "a" * 40,
                "planning": {"plan_digest": "b" * 64, "plan": "Use repository evidence",
                             "requirement_summary": "Plan a task", "acceptance_criteria": ["Done"],
                             "test_selection": {"playmode": []}, "source_evidence": [], "baseline": []}}
        plan = worker_client.planning_artifact(task)
        with test_directory() as root:
            args = SimpleNamespace(input=root / "plan.json", output=root / "accepted.json")
            worker_client.save_json(args.input, plan)
            approved = {"workflow_run_id": "run-890", "plan_sha256": hashlib.sha256(args.input.read_bytes()).hexdigest()}
            with patch.object(worker_client, "planning_context", return_value=approved):
                client = Mock()
                client.request.side_effect = [task, {"status": "succeeded"}]
                self.assertEqual(worker_client.accept_planning(client, args), 0)
                self.assertEqual(worker_client.read_json(args.output), plan)
                call = client.request.call_args.args
                self.assertEqual(call[0], f"/api/v1/tasks/{task_id}/accept-plan")
                self.assertEqual(call[1]["slot_id"], task["slot_id"])
                self.assertEqual(call[1]["base_commit"], task["base_commit"])
                self.assertEqual(call[1]["plan_digest"], "b" * 64)
                client.reset_mock()
                worker_client.save_json(args.input, {**plan, "plan": "Replaced after approval"})
                with self.assertRaises(worker_client.ClientError):
                    worker_client.accept_planning(client, args)
                client.request.assert_not_called()

    def test_handoff_selects_the_artifact_for_the_approved_plan(self):
        from unittest.mock import patch
        from support import test_directory
        from integrations.loopforge.worker_client import input_json, save_json

        with test_directory() as root, patch.object(Path, "cwd", return_value=root):
            first = {"plan_request_id": "plan-1", "task_id": "task-1", "stage_result": {"revision": "r1"}}
            other = {"plan_request_id": "plan-2", "task_id": "task-2", "stage_result": {"revision": "r2"}}
            save_json(root / "first.json", first)
            save_json(root / "other.json", other)
            self.assertEqual(input_json("*.json", plan_request_id="plan-1"), first)

    def test_request_ids_are_stable_with_explicit_retry(self):
        from integrations.loopforge.worker_client import operation_id

        task = str(uuid4())
        self.assertEqual(operation_id(task, "run", 0), operation_id(task, "run", 0))
        self.assertNotEqual(operation_id(task, "run", 0), operation_id(task, "run", 1))
        self.assertNotEqual(operation_id(task, "run", 0), operation_id(task, "release", 0))

    def test_delivery_requires_the_same_approved_revision(self):
        from integrations.loopforge.worker_client import ClientError, check_delivery

        task = {"status": "awaiting_approval", "current_stage": "reviewed", "revision": "r1", "approved_revision": None}
        for approved, reference in ((None, "r1"), ("r1", "r2")):
            task["approved_revision"] = approved
            with self.subTest(approved=approved, reference=reference), self.assertRaises(ClientError):
                check_delivery(task, {"stage_result": {"revision": reference}})
        task["approved_revision"] = "r1"
        check_delivery(task, {"stage_result": {"revision": "r1"}})

    def test_rendered_inline_script_starts_without_file_globals(self):
        script = Path("integrations/loopforge/worker_client.py").resolve()
        environment = {**os.environ, "PYTHONIOENCODING": "cp936"}
        rendered = subprocess.check_output([sys.executable, str(script), "render", "develop", "--help"], env=environment)
        result = subprocess.run([sys.executable, "-"], input=rendered, capture_output=True, check=True)
        self.assertIn(b"--input", result.stdout)

    def test_export_uses_references_and_not_raw_artifacts(self):
        from integrations.loopforge.worker_client import handoff

        task = {
            "task_id": str(uuid4()), "job_id": str(uuid4()), "revision": "r1", "status": "awaiting_approval",
            "current_stage": "reviewed", "changed_files": [{"path": "a", "status": "M"}],
            "review_result": {"verdict": "pass"}, "plan": "private source",
            "artifacts": [{"name": "report.json", "kind": "report"}],
        }
        result = handoff(task, {})
        self.assertNotIn("plan", result)
        self.assertTrue(result["artifact_reference"][0].endswith("/report.json"))
        self.assertEqual(result["stage_result"]["revision"], "r1")

    def test_polls_queued_to_running_with_separate_deadlines(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from integrations.loopforge import worker_client

        task = {"task_id": "task", "current_stage": "created", "artifacts": []}
        job = "job"
        clock = [0]

        def request(path, payload=None):
            self.assertIsNone(payload)
            if path.endswith("/" + job):
                status = "queued" if clock[0] < 6 else "running" if clock[0] < 9 else "succeeded"
                return {"job_id": job, "status": status}
            return task

        def sleep(seconds):
            clock[0] += seconds

        with patch.object(worker_client.time, "monotonic", lambda: clock[0]), patch.object(worker_client.time, "sleep", sleep):
            actual_task, actual_job = worker_client.wait_job(SimpleNamespace(request=request), "/tasks/task", job, 4, False,
                                                            queue_wait_seconds=12)
        self.assertEqual(actual_task, task)
        self.assertEqual(actual_job["status"], "succeeded")
        self.assertEqual(clock[0], 9)

    def test_polling_continues_when_followed_log_pages_are_unavailable(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import patch
        from integrations.loopforge import worker_client

        task = {"task_id": "task", "current_stage": "prepare",
                "artifacts": [{"kind": "log", "job_id": "job", "name": "unity.log"}]}
        logs = iter([worker_client.ClientError("Worker logs returned HTTP 404"), {"text": "line one\n", "next_offset": 9},
                     worker_client.ClientError("Worker connection failed"), {"detail": "Gateway initializing"},
                     {"text": "line two\n", "next_offset": 18}])
        statuses = iter(["running", "running", "running", "running", "failed"])
        log_requests = []

        def request(path):
            if path == "/api/v1/jobs/job":
                return {"job_id": "job", "status": next(statuses), "failure_kind": "baseline_failed"}
            if path == "/tasks/task":
                return task
            log_requests.append(path)
            page = next(logs)
            if isinstance(page, Exception):
                raise page
            return page

        output = StringIO()
        with patch.object(worker_client.time, "sleep"), redirect_stdout(output):
            actual_task, job = worker_client.wait_job(SimpleNamespace(request=request), "/tasks/task", "job", 30, True)
        self.assertEqual(actual_task, task)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["failure_kind"], "baseline_failed")
        self.assertTrue(output.getvalue().endswith("line one\nline two\n"))
        self.assertEqual(log_requests, [f"/tasks/task/logs?name=unity.log&offset={offset}" for offset in (0, 0, 9, 9, 9)])

    def test_signal_while_following_logs_still_interrupts_job_wait(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from integrations.loopforge import worker_client

        def request(path):
            if path == "/api/v1/jobs/job":
                return {"job_id": "job", "status": "running"}
            if path == "/tasks/task":
                return {"task_id": "task", "current_stage": "prepare",
                        "artifacts": [{"kind": "log", "job_id": "job", "name": "unity.log"}]}
            raise worker_client.Interrupted("Runner signal")

        with redirect_stdout(StringIO()), self.assertRaises(worker_client.Interrupted):
            worker_client.wait_job(SimpleNamespace(request=request), "/tasks/task", "job", 30, True)

    def test_poll_timeout_can_detach_without_raising_an_interruption(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import patch
        from integrations.loopforge import worker_client

        task = {"task_id": "task", "current_stage": "prepare", "artifacts": []}
        clock = [0]

        def request(path):
            if path == "/api/v1/jobs/job":
                return {"job_id": "job", "status": "running"}
            self.assertEqual(path, "/tasks/task")
            return task

        with (patch.object(worker_client.time, "monotonic", lambda: clock[0]),
              patch.object(worker_client.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)),
              redirect_stdout(StringIO())):
            with self.assertRaisesRegex(worker_client.Interrupted, "job"):
                worker_client.wait_job(SimpleNamespace(request=request), "/tasks/task", "job", 4, False)
            self.assertEqual(clock[0], 4)
            with self.assertRaisesRegex(worker_client.ClientError, "job") as caught:
                worker_client.wait_job(SimpleNamespace(request=request), "/tasks/task", "job", 4, False,
                                       detach_on_timeout=True)
            self.assertNotIsInstance(caught.exception, worker_client.Interrupted)
            self.assertEqual(clock[0], 8)

    def test_delivery_rejects_mismatched_pool_or_slot(self):
        from integrations.loopforge.worker_client import ClientError, check_delivery

        task = {"pool_id": "game", "slot_id": "worker-02", "revision": "r1", "approved_revision": "r1"}
        for other in ({"pool_id": "tools"}, {"slot_id": "worker-01"}):
            with self.subTest(other=other), self.assertRaises(ClientError):
                check_delivery(task, {**other, "stage_result": {"revision": "r1"}})
        check_delivery(task, {"stage_result": {"revision": "r1"}})

    def run_existing_plan(self, status, failure_kind=None):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from support import test_directory
        from integrations.loopforge import worker_client

        with test_directory() as root:
            task_id = str(uuid4())
            job_id = str(uuid4())
            plan_path = root / "plan.json"
            request_id = str(uuid4())
            plan_path.write_text(json.dumps({"request_id": request_id, "requirement": "r", "plan": "p",
                                            "acceptance_criteria": ["x"], "pool_id": "untrusted"}), encoding="utf-8")
            stage = "reviewed" if status == "succeeded" else "created"
            task = {"task_id": task_id, "job_id": job_id, "current_stage": stage,
                    "pool_id": "game", "slot_id": "worker-02", "base_commit": "aa", "artifacts": []}
            job = {"job_id": job_id, "action": "run", "status": status, "failure_kind": failure_kind}
            received = []

            def request(path, payload=None):
                received.append((path, payload))
                if path == "/api/v1/tasks":
                    return {"task_id": task_id}
                if path in (f"/api/v1/tasks/{task_id}/run",):
                    self.fail("Existing worker job was submitted again")
                return job if "/jobs/" in path else task

            output = root / "task.json"
            with patch.object(worker_client, "Client", return_value=SimpleNamespace(request=request)):
                code = worker_client.main(["develop", "--input", str(plan_path), "--output", str(output),
                                           "--pool", "game", "--queue-wait-seconds", "5400"])
            artifact = json.loads(output.read_bytes())
            return code, received, artifact, task_id, job_id

    def test_reconnects_to_preupgrade_job_without_posting_again(self):
        code, calls, artifact, task_id, job_id = self.run_existing_plan("succeeded")
        self.assertEqual(code, 0)
        self.assertEqual(calls[0][1]["pool_id"], "game")
        self.assertEqual((artifact["task_id"], artifact["job_id"]), (task_id, job_id))
        self.assertEqual((artifact["slot_id"], artifact["base_commit"]), ("worker-02", "aa"))

    def test_queue_timeout_requires_new_attempt(self):
        code, _calls, artifact, _task_id, job_id = self.run_existing_plan("failed", "queue_timeout")
        self.assertEqual(code, 1)
        self.assertEqual(artifact["job_id"], job_id)

class FeatureScriptTests(unittest.TestCase):
    def test_direct_merge_receipt_is_required_before_release(self):
        self.check_merge_and_release(lite=False)

    def test_lite_merge_reconnects_after_release_with_separate_receipts(self):
        self.check_merge_and_release(lite=True)

    def test_bug_lite_script_uses_lite_resume_and_profile(self):
        self.check_merge_and_release(lite=True, bug=True)

    def check_merge_and_release(self, lite, *, bug=False):
        import hashlib
        import json
        from contextlib import chdir, redirect_stderr
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import patch
        from support import test_directory
        from integrations.loopforge import worker_client

        task_id, test_id, merge_id, release_id = (str(uuid4()) for _ in range(4))
        scope = {"workflow_project_id": "garden", "workflow_run_id": "run-123", "workflow_id": "garden-feature"}
        binding = {"task_id": task_id, "pool_id": "pool", "slot_id": "one", "base_commit": "a" * 40,
                   "implementation_attempt": 0, "plan_digest": "b" * 64, "revision": "c" * 40}
        checkout = {"branch": "ai/task-" + task_id.replace("-", ""), "commit_sha": "d" * 40}
        original = {"revision": binding["revision"], "checkout": checkout, "test_job_id": test_id, "implementation_attempt": 0}
        selected = {"assembly": "Game.Tests", "fixtures": ["Game.Trees"]}
        report = {"editmode": {"status": "passed", "revision": binding["revision"]}}
        source = {**scope, **binding, "node_id": "test", "node_attempt": 1, "job_id": test_id,
                  "verification": original, "test_report": report, "parent_artifact_id": "review-1"}
        task = {**scope, **binding, "job_id": test_id, "workflow_mode": "staged-feature", "planning_profile": "feature",
                "delivery_mode": "direct-merge", "publish_checkpoints": True, "lease": True, "current_stage": "tested",
                "base_branch": "main", "task_branch": checkout["branch"], "approved_plan_digest": binding["plan_digest"],
                "verification": original, "test_selection": {"editmode": [selected]}, "test_report": report,
                "artifacts": [{"name": "candidate.json", "kind": "report"}]}
        ctx = {**scope, "node_id": "merge", "node_attempt": 1, "rework": 0, "delivery_mode": "direct-merge"}
        claims = {"project_id": "garden", "workflow_run_id": "run-123", "workflow_id": "garden-feature", **binding,
                  "test_job_id": test_id, "accept_attempt": 1, "approval_artifact_id": "accept-1",
                  "approval_digest": "e" * 64, "test_artifact_id": "test-1", "delivery_mode": "direct-merge",
                  "commit_sha": checkout["commit_sha"]}
        receipt = {"mode": "direct-merge", "status": "merged", "source_sha": checkout["commit_sha"],
                   "base_sha": "1" * 40, "merge_sha": "2" * 40, "target_sha": "3" * 40, "target_branch": "main",
                   "task_branch": checkout["branch"], "conflict_paths": ["Assets/Tree.cs"],
                   "verification": {"mode": "retested", "merge_sha": "2" * 40, "revision": "4" * 40,
                                    "compile": {"mode": "compile", "exit_code": 0},
                                    "runs": [{"mode": "editmode", "scope": selected, "exit_code": 0,
                                              "passed": 3, "failed": 0, "inconclusive": 0}],
                                    "review": {"verdict": "pass", "summary": "Both changes preserved"}}}
        merge = {"task_id": task_id, "job_id": merge_id, "action": "merge", "status": "failed",
                 "failure_kind": "compile_failed", "error_message": "Assets/Tree.cs failed in Unity",
                 "stage_result": {"step": "compile"}}
        release = {"task_id": task_id, "job_id": release_id, "action": "release", "status": "succeeded",
                   "stage_result": {"released": True}}
        if lite:
            for bound in (source, task, ctx, claims):
                bound["workflow_id"] = "garden-issue-fix-lite" if bug else "garden-feature-lite"
            task["planning_profile"] = "issue-fix" if bug else "feature"
            task.update(test_selection={}, planning={"manual_validation": "Inspect the preview in the editor.", "test_selection": {}})
            receipt["verification"]["runs"] = []
        ids, posts = {}, []

        def request(path, payload=None):
            if payload is None:
                if "/operations/" in path:
                    return {"job": ids.get(path.rsplit("/", 1)[-1]), "recovered_by": None}
                if "/jobs/" in path:
                    return {merge_id: merge, release_id: release}[path.rsplit("/", 1)[-1]]
                self.assertEqual(path, f"/api/v1/tasks/{task_id}")
                return task.copy()
            action, after = path.rsplit("/", 1)[-1].split("?after_job=")
            self.assertEqual(after, task["job_id"])
            posts.append(action)
            if action == "workflow-deliver":
                self.assertEqual(payload["approval"]["claims"], claims)
                job = merge
                task.update(status="failed", current_stage="merge", approval={"claims": dict(claims)})
            else:
                self.assertEqual(action, "release")
                job = release
                task.update(lease=False)
            ids[payload["request_id"]] = job
            task.update(job_id=job["job_id"])
            if lite and action == "release":
                raise worker_client.ClientError("Lost release response")
            return job

        with (test_directory() as root, chdir(root), patch.object(worker_client, "planning_context", return_value=ctx),
              patch.object(worker_client, "Client", return_value=SimpleNamespace(request=request)) as client,
              patch.object(worker_client, "wait_job", wraps=worker_client.wait_job) as waiter):
            inputs = Path(".agentflow/inputs")
            inputs.mkdir(parents=True)
            def mount(name, identifier, record):
                raw = json.dumps(record).encode()
                (inputs / (name + ".json")).write_bytes(raw)
                return {"name": name, "id": identifier, "sha256": hashlib.sha256(raw).hexdigest()}
            ctx["upstream"] = mount("unity-verification", "test-1", source)
            claims["test_digest"] = ctx["upstream"]["sha256"]
            ctx["approval"] = {"claims": claims}
            merge_args = ["feature-merge", "--pool", "pool"]
            for attempt in (1, 2):
                ctx["node_attempt"] = attempt
                error = StringIO()
                with redirect_stderr(error):
                    self.assertEqual(worker_client.main(merge_args), 1)
                for detail in (merge_id, "compile_failed", "Assets/Tree.cs", "candidate.json"):
                    self.assertIn(detail, error.getvalue())
                    self.assertIn(detail, Path("merge-report.md").read_text(encoding="utf-8"))
            self.assertEqual(posts, ["workflow-deliver"])
            self.assertFalse(Path("unity-delivery.json").exists())
            merge.update(status="succeeded", stage_result=receipt)
            task.update(status="completed", current_stage="delivered", delivery=receipt, pushed=True,
                        commit_sha=receipt["source_sha"], merge_journal={"status": "confirmed", "receipt": receipt,
                        "tree_sha": "4" * 40, "merge_sha": receipt["merge_sha"], "approval": dict(claims),
                        "source_sha": receipt["source_sha"], "base_sha": receipt["base_sha"],
                        "target_sha": receipt["target_sha"], "task_branch": checkout["branch"], "target_branch": "main",
                        "verification": receipt["verification"], "conflict_paths": ["Assets/Tree.cs"]})
            if lite:
                with patch.dict(task["planning"], manual_validation=""):
                    self.assertEqual(worker_client.main(merge_args), 1)
                with patch.dict(task["planning"], test_selection={"editmode": [selected]}):
                    self.assertEqual(worker_client.main(merge_args), 1)
                self.assertEqual(posts, ["workflow-deliver"])
                self.assertEqual(worker_client.main(merge_args), 1)  # Release succeeded before a transport failure.
                for attempt in (2, 3):
                    ctx["node_attempt"] = attempt
                    self.assertEqual(worker_client.main(merge_args), 0)
                record = json.loads(Path("unity-delivery.json").read_bytes())
                self.assertEqual((record["merge_job_id"], record["release_job_id"]), (merge_id, release_id))
                self.assertEqual((record["delivery"], record["release"]["released"]), (receipt, True))
                self.assertEqual(posts, ["workflow-deliver", "release"])
                self.assertEqual(client.call_args.kwargs["reconnect_seconds"], 90)
                self.assertTrue(waiter.call_args.kwargs["detach_on_timeout"])
                return
            for where, change in [(merge, {"action": "pr"}), (merge, {"stage_result": {}}),
                                  (receipt, {"target_branch": "foreign"}), (receipt, {"source_sha": "9" * 40}),
                                  (receipt, {"base_sha": "a" * 40}), (receipt, {"target_sha": "e" * 40}),
                                  (receipt, {"verification": {"mode": "reused", **original}}),
                                  (receipt["verification"], {"merge_sha": "8" * 40}),
                                  (receipt["verification"], {"revision": "6" * 40}),
                                  (receipt["verification"], {"review": {"verdict": "request_changes"}}),
                                  (task["merge_journal"], {"verification": {}}), (task["merge_journal"], {"conflict_paths": []}),
                                  (receipt["verification"], {"runs": []}), (receipt["verification"], {"compile": {}})]:
                with self.subTest(change=change), patch.dict(where, change):
                    self.assertEqual(worker_client.main(merge_args), 1)
            with patch.dict(receipt, conflict_paths=[], verification={"mode": "reused", **original}):
                self.assertEqual(worker_client.main(merge_args), 1)  # Candidate tree differs from the approved tree.
                with patch.dict(task["merge_journal"], tree_sha=binding["revision"], conflict_paths=[],
                                verification=receipt["verification"]):
                    self.assertEqual(worker_client.main(merge_args), 0)
                with patch.dict(receipt, merge_sha=receipt["source_sha"]):
                    self.assertEqual(worker_client.main(merge_args), 0)  # Source already in remote history.
            with (patch.dict(receipt, conflict_paths=["Assets/Tree.CS"]),
                  patch.dict(task["merge_journal"], conflict_paths=["Assets/Tree.CS"])):
                self.assertEqual(worker_client.main(merge_args), 0)
            self.assertEqual(worker_client.main(merge_args), 0)
            record = json.loads(Path("unity-delivery.json").read_bytes())
            self.assertEqual(record["delivery"], receipt)
            self.assertEqual(record["test_report"], report)
            ctx.update(node_id="deliver", upstream=mount("unity-delivery", "merge-1", record),
                       approved_claims=dict(claims))
            ctx.pop("approval")
            deliver_args = ["feature-delivery", "--pool", "pool"]
            for where, change in [(merge, {"status": "failed"}), (merge, {"stage_result": {}}),
                                  (ctx["approved_claims"], {"test_digest": "3" * 64}),
                                  (task, {"delivery": {**receipt, "target_sha": "8" * 40}})]:
                with self.subTest(change=change), patch.dict(where, change):
                    self.assertEqual(worker_client.main(deliver_args), 1)
                    self.assertEqual(posts, ["workflow-deliver"])
            for _ in range(2):
                self.assertEqual(worker_client.main(deliver_args), 0)
            self.assertEqual(posts, ["workflow-deliver", "release"])
            self.assertIn(receipt["target_sha"], Path("delivery.md").read_text(encoding="utf-8"))

    def test_lite_design_failure_prints_critical_questions_and_current_run_retry(self):
        from contextlib import chdir, redirect_stderr
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import patch
        from support import test_directory
        from integrations.loopforge import feature_client, worker_client

        task_id, job_id = str(uuid4()), str(uuid4())
        context = {"workflow_project_id": "garden", "workflow_id": "garden-feature-lite",
                   "workflow_run_id": "run-123", "node_id": "design", "node_attempt": 1, "rework": 0,
                   "delivery_mode": "direct-merge", "upstream": {"id": "baseline-artifact"}, "feedback": ""}
        task = {**context, "task_id": task_id, "pool_id": "pool", "slot_id": "slot", "base_commit": "a" * 40,
                "prepared_commit": "a" * 40, "baseline": {"compile": "passed"}, "task_branch": "ai/task-design",
                "job_id": job_id, "lease": True, "workflow_mode": "staged-feature", "planning_profile": "feature",
                "publish_checkpoints": True, "artifacts": [], "status": "failed", "current_stage": "plan"}
        questions = ["Which scene is the target?", "Which greeting is expected?"]
        job = {"task_id": task_id, "job_id": job_id, "action": "plan", "status": "failed",
               "failure_kind": "planning_input_required", "error_message": "Acceptance needs more information",
               "stage_result": {"questions": questions}}

        def request(path, payload=None):
            if "/operations/" in path:
                return {"job": job}
            return job if "/jobs/" in path else task

        stderr = StringIO()
        with test_directory() as root, chdir(root), redirect_stderr(stderr), patch.object(
                feature_client, "mounted_evidence", return_value=task), patch.object(
                worker_client, "planning_context", return_value=context), patch.object(
                worker_client, "Client", return_value=SimpleNamespace(request=request)):
            self.assertEqual(worker_client.main(["feature-design", "--pool", "pool"]), 1)
        error = stderr.getvalue()
        for question in questions:
            self.assertIn(question, error)
        self.assertIn("POST /api/runs/run-123/retry", error)
        self.assertRegex(error, r'"nodeId"\s*:\s*"design"')
        self.assertRegex(error, r'"reason"\s*:')
        self.assertNotIn('"context"', error)

    def test_staged_review_reuses_rejected_job_without_resubmission(self):
        import json
        from contextlib import chdir
        from types import SimpleNamespace
        from unittest.mock import patch
        from support import test_directory
        from integrations.loopforge import feature_client, worker_client

        task_id, review_id, compile_id = (str(uuid4()) for _ in range(3))
        context = {"workflow_project_id": "garden", "workflow_id": "garden-feature",
                   "workflow_run_id": "run-123", "node_id": "review", "node_attempt": 2, "rework": 0,
                   "upstream": {"id": "compile-artifact"}}
        revision = "b" * 40
        evidence = {**{key: context[key] for key in feature_client.SCOPE},
                    "task_id": task_id, "pool_id": "pool", "slot_id": "slot", "base_commit": "a" * 40,
                    "implementation_attempt": 0, "plan_digest": "c" * 64, "revision": revision,
                    "compile_report": {"revision": revision}, "job_id": compile_id,
                    "verification": {"revision": revision, "test_job_id": compile_id, "implementation_attempt": 0},
                    "test_report": {"editmode": {"status": "passed"}}, "tdd_red": {"runs": ["red.xml"]}}
        task = {**evidence, "workflow_mode": "staged-feature", "planning_profile": "feature",
                "status": "failed", "current_stage": "review", "job_id": review_id,
                "failure_kind": "review_changes", "approved_plan_digest": evidence["plan_digest"], "artifacts": []}
        job = {"task_id": task_id, "job_id": review_id, "action": "review", "status": "failed",
               "failure_kind": "review_changes", "error_message": "Review did not pass",
               "stage_result": {"verdict": "request_changes", "summary": "Address a concrete defect."}}
        scope = f"{task_id}:review:compile-artifact:0"
        original = worker_client.operation_id(scope, "review:", 1)

        def request(path, payload=None):
            if payload is not None:
                self.fail(f"Rejected review was resubmitted: {path}")
            if "/operations/" in path:
                return {"job": job if path.endswith("/" + original) else None, "recovered_by": None}
            if path == f"/api/v1/jobs/{review_id}":
                return job
            self.assertEqual(path, f"/api/v1/tasks/{task_id}")
            return task

        args = SimpleNamespace(action="feature-review", pool="pool", wait_seconds=3, queue_wait_seconds=None,
                               follow=False)
        with test_directory() as root, chdir(root), patch.object(feature_client, "mounted_evidence", return_value=evidence):
            with self.assertRaisesRegex(worker_client.ClientError, "review_changes"):
                feature_client.FeatureStage(SimpleNamespace(request=request), args, context).review()
            report = Path("review.md").read_text(encoding="utf-8")
            result = json.loads(report.split("```json\n", 1)[1].split("\n```", 1)[0])
            self.assertEqual(result["job_id"], review_id)
            self.assertEqual(result["stage_result"], job["stage_result"])
            self.assertFalse(Path("unity-review.json").exists())

    def test_feature_node_reconnect_uses_existing_job(self):
        import json
        from contextlib import chdir
        from types import SimpleNamespace
        from unittest.mock import patch
        from support import test_directory
        from integrations.loopforge import worker_client

        task_id, test_id = str(uuid4()), str(uuid4())
        base = {"workflow_project_id": "garden", "workflow_run_id": "run-123", "workflow_id": "garden-feature",
                "task_id": task_id, "slot_id": "one", "pool_id": "pool", "base_commit": "a" * 40,
                "plan_digest": "c" * 64, "revision": "b" * 40, "implementation_attempt": 0}
        verification = {"revision": base["revision"], "test_job_id": test_id, "implementation_attempt": 0}
        report = {"editmode": {"status": "passed", "runs": [{"passed": 8}]},
                  "playmode": {"status": "not_run", "reason": "No approved scope for this mode"}}
        task = {**base, "workflow_mode": "staged-feature", "planning_profile": "feature", "status": "awaiting_approval",
                "current_stage": "tested", "approved_plan_digest": base["plan_digest"], "lease": True,
                "verification": verification, "test_report": report, "artifacts": [], "job_id": test_id}
        claims = {"project_id": "garden", **{k: base[k] for k in base if k != "workflow_project_id"},
                  "test_job_id": test_id, "accept_attempt": 1, "approval_artifact_id": "accept-1",
                  "approval_digest": "a" * 64, "test_artifact_id": "test-1"}
        requests, jobs, side_effects = {}, {}, []
        recovered = {}
        deny_new_operation = [False]
        finishing = []
        finishing_task = {}
        receipt = {"pushed": True, "mr_status": "failed", "commit_sha": "f" * 40, "task_branch": "task-1",
                   "base_branch": "main", "remote": "origin"}
        def request(path, payload=None):
            if payload is None:
                if "/operations/" in path:
                    admitted = requests.get(path.rsplit("/", 1)[-1])
                    return {"job": jobs.get(admitted), "recovered_by": recovered.get(admitted)}
                if "/jobs/" in path:
                    result = jobs[path.rsplit("/", 1)[-1]]
                    if finishing and result["job_id"] == finishing[-1]:
                        finishing.pop()
                        task.update(finishing_task)
                        finishing_task.clear()
                        return {**result, "status": "running"}
                    return result
                return dict(task)
            path, _, check = path.partition("?after_job=")
            action = path.rsplit("/", 1)[-1]
            if action != "planning-tasks":
                self.assertEqual(check, task["job_id"])
            if payload["request_id"] in requests:
                return jobs[requests[payload["request_id"]]]
            self.assertFalse(deny_new_operation[0], "A completed operation was admitted again after reconnect")
            if action == "workflow-deliver":
                self.assertEqual(set(payload), {"request_id", "approval"})
                self.assertEqual(payload["approval"]["claims"], claims)
                action = "pr" if task.get("delivery", {}).get("pushed") else "commit"
            else:
                self.assertEqual(action, "release")
            side_effects.append(action)
            job_id = str(uuid4())
            if action == "commit":
                task.update(delivery=dict(receipt), status="failed", current_stage="commit", failure_kind="pr_failed",
                            pushed=True, approved_revision=base["revision"], approval={"claims": claims})
            if action == "pr":
                receipt.update(mr_status="created", pull_request={"url": "https://example.invalid/mr/3"})
                task.update(delivery=dict(receipt), status="completed", current_stage="delivered", failure_kind=None)
            if action == "release":
                task.update(lease=False, released_at="2026-11-26", status="completed", failure_kind=None)
            task["job_id"] = job_id
            jobs[job_id] = {"task_id": task_id, "job_id": job_id, "action": action,
                            "status": "failed" if action == "commit" else "succeeded",
                            "failure_kind": "pr_failed" if action == "commit" else None,
                            "stage_result": {"released": True} if action == "release" else dict(receipt)}
            requests[payload["request_id"]] = job_id
            return jobs[job_id]

        with test_directory() as root, chdir(root):
            import hashlib
            mounted = Path(".agentflow/inputs/test")
            mounted.mkdir(parents=True)
            src = mounted / "unity-verification.json"
            record = {**base, "node_id": "test", "node_attempt": 1, "job_id": test_id, "verification": verification,
                      "test_report": report, "parent_artifact_id": "review-1"}
            src.write_text(json.dumps(record))
            claims["test_digest"] = hashlib.sha256(src.read_bytes()).hexdigest()
            ctx = {**{k: base[k] for k in ("workflow_project_id", "workflow_id", "workflow_run_id")},
                   "node_id": "mr", "node_attempt": 1, "rework": 0, "feedback": "",
                   "upstream": {"id": "test-1", "name": "unity-verification", "sha256": claims["test_digest"]},
                   "approval": {"claims": claims, "issued_at": 1000, "signature": "s" * 64}}
            with (patch.object(worker_client, "planning_context", return_value=ctx),
                  patch.object(worker_client, "Client", return_value=SimpleNamespace(request=request)),
                  patch.object(worker_client.time, "sleep")):
                args = ["feature-mr", "--pool", "pool"]
                self.assertEqual(worker_client.main(args), 1)
                self.assertEqual(worker_client.main(args), 1)
                interrupted_job = task["job_id"]
                jobs[interrupted_job].update(status="recovery_required", failure_kind="recovery_required")
                task.update(status="recovery_required", failure_kind="recovery_required")
                ctx["node_attempt"] = 2
                self.assertEqual(worker_client.main(args), 1)
                self.assertEqual(side_effects, ["commit"])
                recovery = str(uuid4())
                recovered[interrupted_job] = recovery
                jobs[recovery] = {"job_id": recovery, "task_id": task_id, "action": "recover", "status": "succeeded",
                                  "stage_result": {"recovered": True}}
                task.update(job_id=recovery, status="failed", failure_kind="recovered")
                ctx["node_attempt"] = 3
                self.assertEqual(worker_client.main(args), 0)
                self.assertEqual(worker_client.main(args), 0)
                for checkpoint in Path(".").glob(".unity-feature-*.json"):
                    checkpoint.unlink()
                deny_new_operation[0] = True
                finishing.append(task["job_id"])
                finishing_task.update(status="completed", current_stage="delivered")
                task.update(status="failed", current_stage="commit")
                ctx["node_attempt"] = 4
                self.assertEqual(worker_client.main(args), 0)
                deny_new_operation[0] = False
                self.assertEqual(side_effects, ["commit", "pr"])
                src = Path("unity-delivery.json")
                final = json.loads(src.read_bytes())
                self.assertEqual(final["delivery"]["commit_sha"], "f" * 40)
                (mounted / src.name).write_bytes(src.read_bytes())
                ctx.update(node_id="deliver", node_attempt=1, upstream={"id": "mr-2", "name": "unity-delivery",
                           "sha256": hashlib.sha256(src.read_bytes()).hexdigest()})
                ctx.pop("approval")
                for _ in range(2):
                    self.assertEqual(worker_client.main(["feature-delivery", "--pool", "pool"]), 0)
                for checkpoint in Path(".").glob(".unity-feature-*.json"):
                    checkpoint.unlink()
                deny_new_operation[0] = True
                finishing.append(task["job_id"])
                finishing_task.update(lease=False)
                task["lease"] = True
                ctx["node_attempt"] = 2
                self.assertEqual(worker_client.main(["feature-delivery", "--pool", "pool"]), 0)
                self.assertEqual(side_effects, ["commit", "pr", "release"])
                release = task["job_id"]
                jobs[release].update(status="recovery_required", failure_kind="recovery_required", stage_result={})
                task.update(lease=True, status="recovery_required", failure_kind="recovery_required")
                ctx["node_attempt"] = 3
                self.assertEqual(worker_client.main(["feature-delivery", "--pool", "pool"]), 1)
                recovery = str(uuid4())
                recovered[release] = recovery
                jobs[recovery] = {"job_id": recovery, "task_id": task_id, "action": "recover", "status": "succeeded",
                                  "stage_result": {"recovered": True}}
                task.update(job_id=recovery, status="failed", failure_kind="recovered")
                ctx["upstream"]["id"] = "foreign-mr"
                self.assertEqual(worker_client.main(["feature-delivery", "--pool", "pool"]), 1)
                ctx["upstream"]["id"] = "mr-2"
                deny_new_operation[0] = False
                self.assertEqual(worker_client.main(["feature-delivery", "--pool", "pool"]), 0)
                self.assertEqual(side_effects, ["commit", "pr", "release", "release"])
                self.assertFalse(task["lease"])
                self.assertEqual(task["status"], "completed")
                self.assertIn("8", Path("delivery.md").read_text(encoding="utf-8"))
                self.assertIn("not_run", Path("delivery.md").read_text(encoding="utf-8"))

    def test_feature_rendered_client_starts_standalone(self):
        import tempfile
        script = Path("integrations/loopforge/worker_client.py").resolve()
        rendered = subprocess.check_output([sys.executable, str(script), "render", "feature-review", "--help"])
        with tempfile.TemporaryDirectory() as other:
            result = subprocess.run([sys.executable, "-I", "-"], input=rendered, capture_output=True, cwd=other)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"feature-review", result.stdout)


    def test_feature_stages_verify_before_review_and_preserve_rework_receipts(self):
        for direct in (False, True):
            with self.subTest(direct=direct):
                self.check_feature_stages(direct)

    def test_lite_prepares_archives_document_bytes_and_reworks_the_same_task(self):
        self.check_feature_stages(True, lite=True)

    def check_feature_stages(self, direct, lite=False):
        import hashlib
        import json
        from contextlib import chdir
        from types import SimpleNamespace
        from unittest.mock import patch
        from support import test_directory
        from integrations.loopforge import worker_client

        task_id = str(uuid4())
        checkout = {"branch": "ai/task-" + task_id.replace("-", ""), "commit_sha": "e" * 40}
        scope = {"goal": "Grow", "scope": "Garden", "acceptance_criteria": ["Trees grow"]}
        planning = {"plan_digest": "a" * 64, "plan": "Use Garden.cs", "requirement_summary": "Grow",
                    "acceptance_criteria": ["Trees grow"], "test_selection": {"editmode": ["Trees"]},
                    "source_evidence": [], "baseline": []}
        task = {"task_id": task_id, "current_stage": "created", "status": "pending", "lease": False,
                "implementation_attempt": 0, "artifacts": [], "revision": None, "approved_plan_digest": None}
        ctx = {"workflow_run_id": "run-90", "workflow_project_id": "garden", "workflow_id": "garden-feature",
               "node_id": "clarify", "node_attempt": 1, "rework": 0, "feedback": "", "requirement": "Grow"}
        if direct:
            ctx["delivery_mode"] = "direct-merge"
        initial = "prepare" if lite else "clarify"
        if lite:
            ctx.update(workflow_id="garden-feature-lite", feedback="Clarified visual acceptance")
            planning.update(plan="# Plan\n步骤\n", spec="# Spec\r\n目标\r\n", test_selection={},
                            manual_validation="Inspect the garden in the Game view.",
                            manual_reason="The garden composition requires a visual judgment.")
            documents = {"commit_sha": "f" * 40}
            for key, folder in (("plan", "plans"), ("spec", "specs")):
                documents[key] = {"path": f"docs/superpowers/{folder}/{task_id}.md",
                                  "sha256": hashlib.sha256(planning[key].encode()).hexdigest()}
            planning["documents"] = documents
        jobs, ids, operations, recovered = {}, {}, [], {}
        pre_admission_drop = [True]
        def request(path, payload=None):
            if payload is None:
                if "/operations/" in path:
                    admitted = ids.get(path.rsplit("/", 1)[-1])
                    return {"job": jobs.get(admitted), "recovered_by": recovered.get(admitted)}
                if "/jobs/" in path:
                    job = jobs[path.rsplit("/", 1)[-1]]
                    if job["action"] == "accept-plan":
                        task.update(approved_plan_digest=planning["plan_digest"], current_stage="plan_accepted")
                        job["status"] = "succeeded"
                    return job
                return dict(task)
            path, _, check = path.partition("?after_job=")
            action = path.rsplit("/", 1)[-1]
            if action != "planning-tasks":
                self.assertEqual(check, task["job_id"])
            if payload["request_id"] in ids:
                return jobs[ids[payload["request_id"]]]
            if action == "plan" and pre_admission_drop:
                pre_admission_drop.pop()
                raise worker_client.ClientError("Lost transport before Worker admission")
            operations.append(action)
            job = {"task_id": task_id, "action": action, "job_id": str(uuid4()), "status": "succeeded"}
            if action == "planning-tasks":
                self.assertEqual({k: payload[k] for k in ("workflow_mode", "workflow_project_id", "workflow_run_id",
                                                         "planning_profile", "pool_id", "requirement")},
                                 {"workflow_mode": "staged-feature", "workflow_project_id": "garden",
                                  "workflow_run_id": "run-90", "planning_profile": "feature", "pool_id": "pool",
                                  "requirement": "Grow"})
                self.assertEqual(payload.get("workflow_id"), "garden-feature-lite" if lite else None)
                self.assertIs(payload["publish_checkpoints"], True)
                if direct:
                    self.assertEqual(payload["delivery_mode"], "direct-merge")
                else:
                    self.assertNotIn("delivery_mode", payload)
                task.update(payload)
            elif action == "prepare" and lite:
                task.update(task_branch=checkout["branch"], prepared_commit="b"*40, baseline={"compile": "passed"},
                            slot_id="s1", lease=True, base_commit="a"*40, current_stage="prepared")
            elif action == "clarify":
                task.update(clarification=scope, slot_id="s1", lease=True, base_commit="a" * 40, current_stage="clarified")
            elif action == "plan":
                if lite:
                    self.assertEqual(payload["feedback"], "Clarified visual acceptance")
                task.update(planning=planning, current_stage="plan_ready", status="awaiting_plan_approval")
            elif action == "accept-plan":
                job["status"] = "running"
            elif action == "run":
                self.assertIn(task["current_stage"], ("plan_accepted", "implemented", "test"))
                revision = ("b" if task["implementation_attempt"] == 0 else "c") * 40
                task.update(current_stage="tested", revision=revision, status="testing",
                            compile_report={"revision": revision, "checkout": checkout},
                            tdd_red={"runs": ["red.xml"]}, test_report={"editmode": {"status": "passed"}},
                            verification={"revision": revision, "implementation_attempt": task["implementation_attempt"],
                                          "test_job_id": job["job_id"], "checkout": checkout})
                if lite:
                    task.pop("tdd_red", None)
            elif action == "review":
                self.assertEqual(task["current_stage"], "tested")
                task.update(current_stage="reviewed", status="awaiting_approval",
                            review_result={"verdict": "pass", "revision": task["revision"], "checkout": checkout})
            elif action == "rework":
                self.assertIn(task["current_stage"], ("fix", "reviewed", "review"))
                self.assertEqual(payload["feedback"], "Use two trees")
                task.update(implementation_attempt=1, rework_feedback=payload["feedback"], verification=None)
                if operations.count("rework") == 1:
                    job.update(status="failed", failure_kind="timeout")
                    task.update(status="failed", current_stage="fix", failure_kind="timeout")
                else:
                    task.update(status="fixing", current_stage="implemented", failure_kind=None)
            else:
                self.fail("Unexpected operation " + action)
            jobs[job["job_id"]] = job
            ids[payload["request_id"]] = job["job_id"]
            task["job_id"] = job["job_id"]
            return dict(job)

        with test_directory() as root, chdir(root), patch.object(worker_client, "planning_context", return_value=ctx), patch.object(
                worker_client, "Client", return_value=SimpleNamespace(request=request)):
            mounted = Path(".agentflow/inputs")
            mounted.mkdir(parents=True)
            upstream = {}
            for node, output in ((initial, "baseline" if lite else "scope"), ("design", "planning"), ("implement", "implementation"),
                                 ("review", "review")):
                ctx["node_id"] = node
                if node == "design":
                    if lite:
                        with patch.dict(task, workflow_id="garden-feature"):
                            self.assertEqual(worker_client.main(["feature-design", "--pool", "pool"]), 1)
                    self.assertEqual(worker_client.main(["feature-design", "--pool", "pool"]), 1)
                args = ["feature-" + node, "--pool", "pool"]
                self.assertEqual(worker_client.main(args), 0)
                before = list(operations)
                self.assertEqual(worker_client.main(args), 0)
                self.assertEqual(operations, before)
                source = Path("unity-" + output + ".json")
                (mounted / source.name).write_bytes(source.read_bytes())
                upstream[node] = {"id": "artifact-" + node, "name": source.stem,
                                  "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
                if lite and node == "design":
                    for key in ("spec", "plan"):
                        self.assertEqual(Path(key + ".md").read_bytes(), planning[key].encode())
                    self.assertEqual(json.loads(source.read_bytes())["documents"], documents)
                    with patch.dict(documents["spec"], sha256="e" * 64):
                        self.assertEqual(worker_client.main(args), 1)
                ctx["upstream"] = upstream[node]
            self.assertEqual(json.loads(source.read_bytes())["verification"], task["verification"])
            test_report = Path("test-report.md").read_text(encoding="utf-8")
            self.assertIn(checkout["commit_sha"], test_report)
            if lite:
                self.assertIn(planning["manual_validation"], test_report)
                self.assertIn(planning["manual_reason"], test_report)
            self.assertEqual(operations, ["planning-tasks", initial, "plan", "accept-plan", "run", "review"])

            ctx.update(node_id="implement", node_attempt=3, rework=1, feedback="Use two trees", upstream=upstream["design"])
            self.assertEqual(worker_client.main(["feature-implement", "--pool", "pool"]), 1)
            interrupted = task["job_id"]
            jobs[interrupted].update(status="recovery_required", failure_kind="recovery_required")
            task.update(status="recovery_required", failure_kind="recovery_required")
            ctx["node_attempt"] = 4
            self.assertEqual(worker_client.main(["feature-implement", "--pool", "pool"]), 1)
            recovery = str(uuid4())
            recovered[interrupted] = recovery
            task.update(job_id=recovery, status="failed", failure_kind="recovered")
            self.assertEqual(worker_client.main(["feature-implement", "--pool", "pool"]), 0)
            self.assertEqual(operations[-3:], ["rework", "rework", "run"])
            data = json.loads(Path("unity-implementation.json").read_bytes())
            self.assertEqual((data["node_attempt"], data["implementation_attempt"], data["revision"]), (4, 1, "c" * 40))
            self.assertEqual(data["verification"]["test_job_id"], task["job_id"])
