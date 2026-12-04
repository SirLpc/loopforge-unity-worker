import os
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from process_runner import StageError
from support import test_directory
from test_mvp import TOKEN
from test_workspace import git, repository
from worker import create_app


APPROVER = "human-approval-" + "z" * 32


def lite_request(**changes):
    project = changes.get("workflow_project_id", "game")
    return {"request_id": str(uuid4()), "workflow_project_id": project,
            "workflow_id": f"{project}-feature-lite", "workflow_run_id": "run-feature-41",
            "planning_profile": "feature", "workflow_mode": "staged-feature",
            "publish_checkpoints": True, "delivery_mode": "direct-merge",
            "requirement": "Change the greeting", **changes}


def lite_service(settings):
    from worker_config import legacy_service

    cfg = legacy_service(settings)
    pool = cfg.pools[cfg.default_pool]
    return replace(cfg, pools={pool.id: replace(pool, direct_merge=True)})


def seed_test_assemblies(project):
    if (project / "Assets/TddTests/Tests.asmdef").is_file():
        return
    for folder, assembly, guid in (
        ("TddTests", "Tests", "a"), ("TddPlayTests", "PlayTests", "b"),
    ):
        directory = project / "Assets" / folder
        directory.mkdir(parents=True)
        (directory / f"{assembly}.asmdef").write_text(
            f'{{"name":"{assembly}","optionalUnityReferences":["TestAssemblies"]}}')
        (directory / f"{assembly}.asmdef.meta").write_text(f"guid: {guid * 31}0\n")
        directory.with_suffix(".meta").write_text(f"guid: {guid * 31}1\n")
    git(project, "add", "Assets")
    git(project, "commit", "-m", "Declare test fixture assemblies")
    git(project, "push", "origin", "main")

class StagedReworkBudgetTests(unittest.TestCase):
    def test_review_rework_has_its_own_limit_and_counts_toward_the_total(self):
        import re
        from types import SimpleNamespace

        from development import DevelopmentWorker, RequestConflict
        from task_store import Store

        cases = [
            ("review", 2, 1, 0, None),
            ("review", 5, 1, 0, "review rework limit reached (5/5)"),
            ("review", 2, 1, 7, "Total workflow rework limit reached (10/10)"),
        ]
        for stage, reviews, tests, manual, expected in cases:
            with self.subTest(stage=stage, reviews=reviews, tests=tests, manual=manual), test_directory() as root:
                worker = DevelopmentWorker.__new__(DevelopmentWorker)
                worker.store = Store(root / "worker.sqlite3", "worker", root)
                worker.stopping = False
                worker.scheduler = SimpleNamespace(slot_blocked=lambda _: False)
                worker.cfg = SimpleNamespace(pools={"worker": SimpleNamespace(policy=SimpleNamespace(max_fixes=3))})
                task_id = str(uuid4())
                revision = "a" * 40
                failures = {"review": "review_changes", "test": "tests_failed"}
                cases_failed = [{"name": "Game.Tests.Drag"}]
                test_result = {"status": "tests_failed", "revision": revision,
                               "test_results": "report.xml", "failed_tests": cases_failed}
                round_number = reviews + tests + manual
                task = {"task_id": task_id, "worker_id": "worker", "lease": True, "commit_sha": None,
                        "pool_id": "worker", "slot_id": "worker-01", **lite_request(), "approved_plan_digest": "fixture",
                        "workflow_run_id": "run-existing", "status": "failed", "current_stage": stage,
                        "revision": revision, "implementation_attempt": round_number, "retry_count": round_number + 3,
                        "failure_kind": failures[stage],
                        "review_result": {"verdict": "request_changes" if stage == "review" else "pass", "revision": revision},
                        "test_report": {"playmode": {**test_result, "runs": [test_result]}}}

                def save_job(db, action, status, failure=None, result=None):
                    job = worker.new_job(task_id, str(uuid4()), action, {})
                    job.update(status=status, failure_kind=failure, stage_result=result or {})
                    worker.store.save_job(db, job)
                    return job["job_id"]

                with worker.store.connect(write=True) as db:
                    worker.store.save_task(db, task)
                    for origin in ["review"] * reviews + ["test"] * tests + ["accept"] * manual:
                        if origin == "accept":
                            save_job(db, "test", "succeeded")
                        else:
                            save_job(db, origin, "failed", failures[origin])
                        save_job(db, "rework", "failed", "timeout")
                        save_job(db, "recover", "succeeded")
                        save_job(db, "rework", "succeeded")
                    result = task["review_result"] if stage == "review" else {**test_result, "mode": "playmode"}
                    job_id = save_job(db, stage, "failed", failures[stage], result)
                    task["job_id"] = job_id
                    worker.store.save_task(db, task)
                    payload = {"workflow_run_id": task["workflow_run_id"],
                               "implementation_attempt": round_number + 1, "feedback": "Fix the current verdict"}
                    if expected:
                        with self.assertRaisesRegex(RequestConflict, re.escape(expected)):
                            worker.check_action(db, task, "rework", payload, after_job=job_id)
                    else:
                        worker.check_action(db, task, "rework", payload, after_job=job_id)
                    compile_failure = {**task, "current_stage": "compile", "failure_kind": "compile_failed"}
                    self.assertIsNone(worker.next_stage(compile_failure))
                    self.assertEqual(worker.next_stage({**compile_failure, "retry_count": round_number + 2}), "fix")


class ApiBaseline(unittest.TestCase):
    def test_workers_route_keeps_mvp_health(self):
        with test_directory() as root:
            project = root / "project"
            (project / "ProjectSettings").mkdir(parents=True)
            (project / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.62f3\n")
            env = {"UNITY_EXE": sys.executable, "UNITY_PROJECT": str(project),
                   "UNITY_WORKER_LOGS": str(root / "logs"), "UNITY_WORKER_TOKEN": TOKEN}
            with patch.dict(os.environ, env), TestClient(create_app()) as client:
                headers = {"Authorization": f"Bearer {TOKEN}"}
                self.assertEqual(client.get("/health", headers=headers).status_code, 200)
                self.assertEqual(client.get("/api/v1/workers", headers=headers).json()["workers"][0]["status"], "idle")

    def test_interrupted_job_cannot_bypass_recovery_from_a_stable_checkpoint(self):
        from development import DevelopmentWorker
        from worker_config import Settings

        for stage, status, action in (("compiled", "compiling", "test"), ("approved", "awaiting_approval", "commit")):
            with self.subTest(stage=stage), test_directory() as root:
                project = root / "project"
                (project / "ProjectSettings").mkdir(parents=True)
                (project / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.62f3\n")
                env = {"UNITY_EXE": sys.executable, "UNITY_PROJECT": str(project),
                       "UNITY_WORKER_LOGS": str(root / "logs"), "UNITY_WORKER_TOKEN": TOKEN}
                with patch.dict(os.environ, env):
                    cfg = Settings.load()
                    prior = DevelopmentWorker(cfg)
                    task_id = str(uuid4())
                    task = prior.new_task(task_id, {}, "development")
                    job = prior.new_job(task_id, str(uuid4()), action, {})
                    task.update(lease=True, slot_id=prior.cfg.legacy_slot, status=status, current_stage=stage, job_id=job["job_id"],
                                approved_revision="a" * 40 if action == "commit" else None)
                    with prior.store.connect(write=True) as db:
                        prior.store.save_task(db, task)
                        prior.store.save_job(db, job)
                    with TestClient(create_app(cfg), headers={"Authorization": f"Bearer {TOKEN}"}) as client:
                        self.assertEqual(client.get(f"/api/v1/tasks/{task_id}").json()["status"], "recovery_required")
                        payload = {"request_id": str(uuid4())}
                        if action == "commit":
                            payload["revision"] = "a" * 40
                        self.assertEqual(client.post(f"/api/v1/tasks/{task_id}/{action}",
                                                     json=payload).status_code, 422 if action == "commit" else 409)
                        self.assertEqual(client.post(f"/api/v1/tasks/{task_id}/release",
                                                     json={"request_id": str(uuid4())}).status_code, 409)

    def test_retired_commit_preserves_historical_approval(self):
        from development import DevelopmentWorker
        from worker_config import Settings

        with test_directory() as root:
            project = root / "project"
            (project / "ProjectSettings").mkdir(parents=True)
            (project / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.62f3\n")
            env = {"UNITY_EXE": sys.executable, "UNITY_PROJECT": str(project),
                   "UNITY_WORKER_LOGS": str(root / "logs"), "UNITY_WORKER_TOKEN": TOKEN}
            with patch.dict(os.environ, env):
                cfg = Settings.load()
                worker = DevelopmentWorker(cfg)
                task_id = str(uuid4())
                task = worker.new_task(task_id, {}, "development")
                task.update(lease=True, slot_id=worker.cfg.legacy_slot, status="awaiting_approval", current_stage="approved", approved_revision="a" * 40)
                with worker.store.connect(write=True) as db:
                    worker.store.save_task(db, task)
                with TestClient(create_app(cfg), headers={"Authorization": f"Bearer {TOKEN}"}) as client:
                    response = client.post(f"/api/v1/tasks/{task_id}/commit",
                                           json={"request_id": str(uuid4()), "revision": "b" * 40})
                    self.assertEqual(response.status_code, 422)
                    self.assertEqual(client.get(f"/api/v1/tasks/{task_id}").json()["current_stage"], "approved")


class FixtureRunner:
    def __init__(self, root):
        from process_runner import ProcessRunner

        self.root = root
        self.real = ProcessRunner()
        self.started = threading.Event()

    def run(self, argv, cwd, prefix, **kwargs):
        if Path(argv[0]).resolve() == Path(sys.executable).resolve():
            if "exec" in argv and "--help" not in argv:
                self.started.set()
            argv = [sys.executable, str(Path(__file__).with_name("fake_tool.py")), str(self.root), *argv[1:]]
        return self.real.run(argv, cwd, prefix, **kwargs)


class WorkflowFixture(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(test_directory())
        self.remote, self.project, self.logs = repository(self.root)
        codex_home = self.root / "codex-home"
        codex_home.mkdir()
        env = {"UNITY_EXE": sys.executable, "UNITY_PROJECT": str(self.project), "UNITY_WORKER_LOGS": str(self.logs),
               "UNITY_WORKER_TOKEN": TOKEN, "UNITY_WORKER_APPROVAL_TOKEN": APPROVER,
               "UNITY_CODEX_EXE": sys.executable, "UNITY_CODEX_HOME": str(codex_home), "UNITY_MAX_FIXES": "1"}
        self.enterContext(patch.dict(os.environ, env))
        self.runner = FixtureRunner(self.root)
        self.enterContext(patch("development.collect_ocr_evidence", return_value={
            "mode": "delegation", "rules": [], "reviewable_files": [], "excluded_files": []}))
        self.enterContext(patch("unity_executor.unity_product_version", return_value="2022.3.62f3"))

    def start(self, client, task, action, request_id=None, **body):
        if action == "commit" and "revision" not in body:
            body["revision"] = self.task(client, task)["revision"]
        response = client.post(f"/api/v1/tasks/{task}/{action}", json={"request_id": request_id or str(uuid4()), **body})
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["job_id"]

    def wait(self, client, job):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            response = client.get(f"/api/v1/jobs/{job}")
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            if result["status"] != "running":
                return result
            time.sleep(0.06)
        self.fail("Job still running")

    def task(self, client, task):
        return client.get(f"/api/v1/tasks/{task}").json()

    def stage(self, client, task, action, **kwargs):
        return self.wait(client, self.start(client, task, action, **kwargs))

    def staged_client(self):
        from test_planning import PlanningAgent
        from worker_config import Settings

        unity_project = Path(os.environ["UNITY_PROJECT"])
        seed_test_assemblies(unity_project)
        self.agent = PlanningAgent(unity_project)
        cfg = replace(Settings.load(), ocr_exe=sys.executable, test_assemblies={"editmode": ("Tests",), "playmode": ("PlayTests",)})
        return TestClient(create_app(lite_service(cfg), runner=self.runner, agent=self.agent),
                          headers={"Authorization": f"Bearer {TOKEN}"})

    def accepted_staged_plan(self, client, **options):
        response = client.post("/api/v1/planning-tasks", json=lite_request(workflow_project_id="Game-1", **options))
        self.assertEqual(response.status_code, 202, response.text)
        task = response.json()["task_id"]
        for action in ("prepare", "plan"):
            job = self.stage(client, task, action)
            self.assertEqual(job["status"], "succeeded", job)
        planned = self.task(client, task)
        job = self.stage(client, task, "accept-plan", slot_id=planned["slot_id"], base_commit=planned["base_commit"],
                         plan_digest=planned["planning"]["plan_digest"])
        self.assertEqual(job["status"], "succeeded", job)
        return task

    def recover(self, client, task):
        response = client.post(f"/api/v1/tasks/{task}/recover", headers={"Authorization": f"Bearer {APPROVER}"},
                               json={"request_id": str(uuid4()), "confirmed_stopped": True, "note": "Process exited"})
        self.assertEqual(response.status_code, 202, response.text)
        job = self.wait(client, response.json()["job_id"])
        self.assertEqual(job["status"], "succeeded", job)


class WorkflowTests(WorkflowFixture):
    def test_deleted_loop_release_archives_a_failed_task_and_restores_local_work(self):
        self.check_loop_release_archives_local_work("deleted")

    def test_cancelled_loop_release_archives_local_work(self):
        self.check_loop_release_archives_local_work("cancelled")

    def check_loop_release_archives_local_work(self, reason):
        from workflow_approval import signature

        key = "cleanup-test-signing-key-" * 2
        with patch.dict(os.environ, UNITY_WORKER_WORKFLOW_APPROVAL_KEY=key), self.staged_client() as client:
            task_id = self.accepted_staged_plan(client)
            if reason == "deleted":
                store = client.app.state.worker.store
                with store.connect(write=True) as db:
                    task = store.task(db, task_id)
                    task.update(status="failed", current_stage="fix", failure_kind="agent_failed")
                    store.save_task(db, task)

            greeting = self.project / "hello.txt"
            greeting.write_text("staged change\n")
            git(self.project, "add", "hello.txt")
            greeting.write_text("unstaged change\n")
            extra = self.project / "extra.txt"
            extra.write_text("untracked work\n")
            if reason == "cancelled":
                self.assertEqual(self.stage(client, task_id, "cancel")["status"], "succeeded")
                self.assertEqual(self.task(client, task_id)["status"], "cancelled")
            ordinary_release = self.stage(client, task_id, "release")
            self.assertEqual(ordinary_release["failure_kind"], "dirty_workspace")
            self.assertTrue(self.task(client, task_id)["lease"])
            [listed] = client.get("/api/v1/workflow-tasks", params={"project_id": "Game-1"}).json()["tasks"]
            self.assertEqual(listed["job_failure_kind"], "dirty_workspace")
            self.assertEqual(listed["can_archive_on_delete"], reason == "deleted")
            self.assertFalse(listed["job_archives_deleted_run"])

            predecessor = ordinary_release["job_id"]
            body = {"request_id": str(uuid4()), "project_id": "Game-1", "workflow_run_id": "run-feature-41"}
            issued = int(time.time())
            claims = {"action": f"release-{reason}", "task_id": task_id, "after_job": predecessor, **body}
            path = f"/api/v1/tasks/{task_id}/release-{reason}?after_job={predecessor}"
            invalid = client.post(path, json={**body, "issued_at": issued, "signature": "a" * 64})
            self.assertEqual(invalid.status_code, 403)
            self.assertTrue(listed["can_archive_on_cancel"])
            self.assertFalse(listed["job_archives_cancelled_run"])
            self.assertEqual(greeting.read_text(), "unstaged change\n")

            payload = {**body, "issued_at": issued, "signature": signature(claims, issued, key)}
            admitted = client.post(path, json=payload)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            job = self.wait(client, admitted.json()["job_id"])
            self.assertEqual(job["status"], "succeeded", job)
            self.assertFalse(self.task(client, task_id)["lease"])
            self.assertEqual(client.get("/api/v1/pools").json()["pools"][0]["slots"][0]["status"], "idle")
            self.assertEqual(git(self.project, "status", "--porcelain"), "")
            self.assertEqual(client.post(path, json=payload).json()["job_id"], job["job_id"])
            archive = job["stage_result"]["stash"]
            self.assertEqual(git(self.project, "rev-parse", archive["ref"]), archive["commit"])
            git(self.project, "stash", "apply", "--index", archive["ref"])
            self.assertEqual(git(self.project, "show", ":hello.txt"), "staged change")
            self.assertEqual(greeting.read_text(), "unstaged change\n")
            self.assertEqual(extra.read_text(), "untracked work\n")

    def test_staged_implement_retries_transient_failure_only_on_the_frozen_clean_checkout(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            workspace = client.app.state.worker.workspaces[self.task(client, task)["slot_id"]]
            for kind in ("git_failed", "timeout"):
                with patch.object(workspace.git, "clean", side_effect=StageError(kind, "Transient Git failure")):
                    failed = self.stage(client, task, "implement")
                self.assertEqual(failed["failure_kind"], kind, failed)
            self.assertEqual(self.stage(client, task, "implement")["status"], "succeeded")

    def test_persisted_strict_lite_implement_retry_preserves_changes_left_after_timeout(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            store = client.app.state.worker.store
            with store.connect(write=True) as db:
                historical = store.task(db, task)
                historical.pop("flexible_development")
                store.save_task(db, historical)
            with patch.object(self.agent, "execute", side_effect=StageError("timeout", "Stopped before completion")):
                self.assertEqual(self.stage(client, task, "implement")["failure_kind"], "timeout")
            greeting = self.project / "hello.txt"
            greeting.write_text("unconfirmed work")
            with patch.object(self.agent, "execute", side_effect=AssertionError("Must preserve the workspace")):
                blocked = self.stage(client, task, "implement")
            self.assertEqual(blocked["failure_kind"], "dirty_workspace", blocked)
            self.assertEqual(greeting.read_text(), "unconfirmed work")

    def test_staged_run_proves_a_failing_test_before_editing_production_then_runs_green(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            implementation = self.agent.execute

            def verify_red_before_edit(ctx, prompt, **options):
                self.assertEqual((self.project / "hello.txt").read_text().strip(), "old")
                self.assertEqual(ctx.task["tdd_red"]["runs"][0]["expected_failures"], ["Game.UnitTests.Runs"])
                return implementation(ctx, prompt, **options)

            with patch.object(self.agent, "execute", side_effect=verify_red_before_edit):
                development = self.stage(client, task, "run")
            self.assertEqual(development["status"], "succeeded", development)
            current = self.task(client, task)
            self.assertEqual(current["current_stage"], "tested")
            self.assertEqual(current["verification"]["test_job_id"], development["job_id"])
            self.assertEqual(current["test_report"]["editmode"]["status"], "passed")
            self.assertIsNone(current["review_result"])

    def test_red_rejects_production_edits_in_the_test_authoring_phase(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            prepare = self.agent.prepare_tdd_tests

            def edit_production_early(ctx, prompt):
                (self.project / "hello.txt").write_text("changed before red")
                return prepare(ctx, prompt)

            with patch.object(self.agent, "prepare_tdd_tests", side_effect=edit_production_early):
                development = self.stage(client, task, "run")
            self.assertEqual(development["failure_kind"], "tdd_scope_invalid", development)
            self.assertIsNone(self.task(client, task)["verification"])

    def test_rework_rejects_workspace_changes_since_the_reviewed_candidate(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            for action in ("run", "review"):
                self.assertEqual(self.stage(client, task, action)["status"], "succeeded")
            greeting = self.project / "hello.txt"
            greeting.write_text("out-of-band change")
            job = self.stage(client, task, "rework", workflow_run_id="run-feature-41",
                             implementation_attempt=1, feedback="Add coverage")
            self.assertEqual(job["failure_kind"], "workspace_changed", job)
            self.assertEqual(greeting.read_text(), "out-of-band change")

    def test_staged_review_uses_actual_test_results_and_rejects_early_review(self):
        import json

        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            for stage in ("implement", "compile"):
                self.assertEqual(self.stage(client, task, stage)["status"], "succeeded")
            response = client.post(f"/api/v1/tasks/{task}/review", json={"request_id": str(uuid4())})
            self.assertEqual(response.status_code, 409, response.text)
            tested = self.stage(client, task, "test")
            self.assertEqual(tested["status"], "succeeded", tested)
            with patch.object(self.agent, "execute", wraps=self.agent.execute) as agent:
                self.assertEqual(self.stage(client, task, "review")["status"], "succeeded")
            evidence = json.loads(agent.call_args.args[1].rsplit("\n\n", 1)[1])
            current = self.task(client, task)
            self.assertEqual(current["status"], "awaiting_approval")
            self.assertEqual(evidence["test_report"], current["test_report"])
            self.assertEqual(current["verification"]["test_job_id"], tested["job_id"])
            self.assertEqual(evidence["test_selection"], current["test_selection"])

    def test_staged_standalone_compile_review_retry_report_io_and_interruption(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            self.assertEqual(self.stage(client, task, "implement")["status"], "succeeded")
        for stage, checkpoint in (("compile", "compiled"), ("test", "tested"), ("review", "reviewed")):
            with self.staged_client() as client:
                failed = self.stage_with_report_write_failure(client, task, stage)
                self.assertEqual(failed["failure_kind"], "report_io_failed", failed)
                self.assertEqual(self.task(client, task)["current_stage"], stage)
                reached_finish = threading.Event()
                with patch.object(client.app.state.worker, "finish", side_effect=lambda *_: reached_finish.set()):
                    interrupted = self.start(client, task, stage)
                    self.assertTrue(reached_finish.wait(45))
                self.assertEqual(self.task(client, task)["current_stage"], stage)
            with self.staged_client() as client:
                self.assertEqual(client.get(f"/api/v1/jobs/{interrupted}").json()["status"], "recovery_required")
                self.recover(client, task)
                completed = self.stage(client, task, stage)
                self.assertEqual(completed["status"], "succeeded", completed)
                self.assertEqual(self.task(client, task)["current_stage"], checkpoint)

    def test_staged_recovery_resumes_reserved_rework_without_spending_another_correction(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            self.assertEqual(self.stage(client, task, "run")["status"], "succeeded")
            self.assertEqual(self.stage(client, task, "review")["status"], "succeeded")
            rework = {"workflow_run_id": "run-feature-41", "implementation_attempt": 1,
                      "feedback": " Keep the welcome message. "}
            request_id = str(uuid4())
            with patch.object(self.agent, "execute", side_effect=StageError("timeout", "Codex timed out")):
                first = self.stage(client, task, "rework", request_id=request_id, **rework)
            self.assertEqual(first["failure_kind"], "timeout", first)
            self.assertEqual(self.start(client, task, "rework", request_id=request_id, **rework), first["job_id"])
            for change in ({"feedback": "Replace the feedback"}, {"implementation_attempt": 2}, {"workflow_run_id": "run-other"}):
                response = client.post(f"/api/v1/tasks/{task}/rework",
                                       json={"request_id": str(uuid4()), **rework, **change})
                self.assertEqual(response.status_code, 409, response.text)

            with patch.object(self.agent, "execute", side_effect=StageError("recovery_required", "Unknown process exit")):
                interrupted = self.stage(client, task, "rework", **rework)
            self.assertEqual(interrupted["status"], "recovery_required", interrupted)
            self.assertNotEqual(interrupted["job_id"], first["job_id"])
            response = client.post(f"/api/v1/tasks/{task}/rework", json={"request_id": str(uuid4()), **rework})
            self.assertEqual(response.status_code, 409, response.text)
            self.recover(client, task)

            resumed = self.stage(client, task, "rework", **rework)
            self.assertEqual(resumed["status"], "succeeded", resumed)
            self.assertNotEqual(resumed["job_id"], interrupted["job_id"])
            current = self.task(client, task)
            self.assertEqual(current["current_stage"], "implemented")
            self.assertEqual(current["implementation_attempt"], 1)
            self.assertEqual(current["retry_count"], 1)
            self.assertIsNone(current["verification"])
            self.assertEqual(self.agent.implementation_briefs[-1]["previous_failure"]["feedback"], rework["feedback"])

    def test_staged_recovery_retries_test_interrupted_before_finalization(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            for stage in ("implement", "compile"):
                job = self.stage(client, task, stage)
                self.assertEqual(job["status"], "succeeded", job)
            finalizing = threading.Event()
            worker = client.app.state.worker
            with patch.object(worker, "finish", side_effect=lambda *_: finalizing.set()):
                interrupted = self.start(client, task, "test")
                self.assertTrue(finalizing.wait(45), "Test did not reach finalization")
                self.assertIsNone(self.task(client, task)["verification"])

        with self.staged_client() as client:
            abandoned = client.get(f"/api/v1/jobs/{interrupted}").json()
            self.assertEqual(abandoned["status"], "recovery_required", abandoned)
            self.recover(client, task)
            retried = self.stage(client, task, "test")
            self.assertEqual(retried["status"], "succeeded", retried)
            self.assertEqual(self.task(client, task)["verification"]["test_job_id"], retried["job_id"])

    def assert_cancelled_staged_report(self, client, task, action, **payload):
        reporting, allow_report = threading.Event(), threading.Event()
        worker = client.app.state.worker
        report = worker.report

        def pause_report(ctx, error):
            reporting.set()
            if not allow_report.wait(15):
                raise AssertionError("Report test did not release the Worker")
            return report(ctx, error)

        with patch.object(worker, "report", side_effect=pause_report):
            try:
                job_id = self.start(client, task, action, **payload)
                self.assertTrue(reporting.wait(55), "Job did not reach report creation")
                self.assertEqual(self.stage(client, task, "cancel")["status"], "succeeded")
            finally:
                allow_report.set()
            finished = self.wait(client, job_id)
        self.assertEqual(finished["status"], "cancelled", finished)
        current = self.task(client, task)
        self.assertEqual(current["status"], "cancelled")
        self.assertIsNone(current["verification"])
        return current

    def test_staged_cancel_during_test_report_does_not_publish_verification(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            current = self.assert_cancelled_staged_report(client, task, "run")
            self.assertEqual(current["current_stage"], "test")

    def test_staged_cancel_during_rework_report_does_not_advance_checkpoint(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            self.assertEqual(self.stage(client, task, "run")["status"], "succeeded")
            self.assertEqual(self.stage(client, task, "review")["status"], "succeeded")
            current = self.assert_cancelled_staged_report(client, task, "rework", workflow_run_id="run-feature-41",
                                                          implementation_attempt=1, feedback="Keep it brief")
            self.assertEqual(current["current_stage"], "fix")

    def stage_with_report_write_failure(self, client, task, action, *, error_type=OSError, **payload):
        write_text = Path.write_text

        def write_file(path, *args, **kwargs):
            if path.name.endswith("-development-report.json"):
                raise error_type("Simulated report write failure")
            return write_text(path, *args, **kwargs)

        with patch.object(Path, "write_text", new=write_file):
            return self.stage(client, task, action, **payload)

    def test_staged_report_io_failure_can_retry_test(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            for stage in ("implement", "compile"):
                job = self.stage(client, task, stage)
                self.assertEqual(job["status"], "succeeded", job)
            reviewed = self.task(client, task)
            failed = self.stage_with_report_write_failure(client, task, "test")
            self.assertEqual(failed["status"], "failed", failed)
            incomplete = self.task(client, task)
            self.assertEqual(incomplete["current_stage"], "test")
            self.assertIsNone(incomplete["verification"])

            completed = self.stage(client, task, "test")
            self.assertEqual(completed["status"], "succeeded", completed)
            self.assertEqual(failed["failure_kind"], "report_io_failed", failed)
            self.assertNotEqual(completed["job_id"], failed["job_id"])
            current = self.task(client, task)
            self.assertEqual(current["review_result"], reviewed["review_result"])
            self.assertEqual(current["verification"], {"revision": reviewed["revision"], "test_job_id": completed["job_id"],
                                                       "implementation_attempt": 0, "checkout": current["compile_report"]["checkout"]})
            self.assertEqual(current["retry_count"], 0)

            self.assertEqual(self.stage(client, task, "review")["status"], "succeeded")
            payload = {"workflow_run_id": "run-feature-41", "implementation_attempt": 1, "feedback": "Keep the greeting"}
            unexpected = self.stage_with_report_write_failure(client, task, "rework", error_type=RuntimeError, **payload)
            self.assertEqual(unexpected["failure_kind"], "worker_error", unexpected)
            response = client.post(f"/api/v1/tasks/{task}/rework", json={"request_id": str(uuid4()), **payload})
            self.assertEqual(response.status_code, 409, response.text)

    def test_staged_report_io_failure_can_resume_rework(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            for stage in ("implement", "compile", "test", "review"):
                job = self.stage(client, task, stage)
                self.assertEqual(job["status"], "succeeded", job)
            payload = {"workflow_run_id": "run-feature-41", "implementation_attempt": 1,
                       "feedback": "  Keep the welcome.  "}
            request_id = str(uuid4())
            failed = self.stage_with_report_write_failure(client, task, "rework", request_id=request_id, **payload)
            self.assertEqual(failed["status"], "failed", failed)
            incomplete = self.task(client, task)
            self.assertEqual(incomplete["current_stage"], "fix")
            self.assertIsNone(incomplete["verification"])
            self.assertEqual(self.start(client, task, "rework", request_id=request_id, **payload), failed["job_id"])

            resumed = self.stage(client, task, "rework", **payload)
            self.assertEqual(resumed["status"], "succeeded", resumed)
            self.assertEqual(failed["failure_kind"], "report_io_failed", failed)
            self.assertNotEqual(resumed["job_id"], failed["job_id"])
            current = self.task(client, task)
            self.assertEqual(current["current_stage"], "implemented")
            self.assertEqual(current["implementation_attempt"], 1)
            self.assertEqual(current["retry_count"], 1)
            self.assertEqual(self.agent.implementation_briefs[-1]["previous_failure"]["feedback"], payload["feedback"])
            self.assertIsNone(current["verification"])

    def test_rework_accepts_current_review_changes_after_tests(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            for action in ("implement", "compile", "test"):
                self.assertEqual(self.stage(client, task, action)["status"], "succeeded")
            result = {"verdict": "request_changes", "summary": "Dispose the test wrapper.", "issues": [], "reviewed_files": []}
            with patch.object(self.agent, "execute", return_value=result):
                reviewed = self.stage(client, task, "review")
            self.assertEqual(reviewed["failure_kind"], "review_changes")
            self.assertIsNotNone(self.task(client, task)["verification"])

            payload = {"request_id": str(uuid4()), "workflow_run_id": "run-feature-41",
                       "implementation_attempt": 1, "feedback": result["summary"]}
            path = f"/api/v1/tasks/{task}/rework"
            self.assertEqual(client.post(path, json=payload).status_code, 409)
            self.assertEqual(client.post(path, params={"after_job": str(uuid4())}, json=payload).status_code, 409)
            worker = client.app.state.worker
            # A failed release leaves the review verdict intact but changes the current job.
            release = {**reviewed, "job_id": str(uuid4()), "action": "release",
                       "failure_kind": "workspace_in_use", "request_id": str(uuid4()), "signature": "test"}
            with worker.store.connect(write=True) as db:
                current = worker.store.task(db, task)
                worker.store.save_job(db, release)
                worker.store.save_task(db, {**current, "job_id": release["job_id"]})
            self.assertEqual(client.post(path, params={"after_job": release["job_id"]}, json=payload).status_code, 409)
            with worker.store.connect(write=True) as db:
                worker.store.save_task(db, current)
            response = client.post(path, params={"after_job": reviewed["job_id"]}, json=payload)
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(self.wait(client, response.json()["job_id"])["status"], "succeeded")
            self.assertEqual(self.task(client, task)["implementation_attempt"], 1)
            self.assertEqual(self.agent.implementation_briefs[-1]["previous_failure"]["feedback"], result["summary"])
            for action in ("compile", "test", "review"):
                self.assertEqual(self.stage(client, task, action)["status"], "succeeded")

    def test_staged_tests_precede_review_and_rework_invalidates_evidence(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)

            def action(name, request_id=None, **payload):
                return client.post(f"/api/v1/tasks/{task}/{name}", json={
                    "request_id": request_id or str(uuid4()), **payload})

            rework = {"workflow_run_id": "run-feature-41", "implementation_attempt": 1,
                      "feedback": "  Keep the friendly greeting.\nMention the welcome screen.  "}
            for stage in ("implement", "compile"):
                job = self.stage(client, task, stage)
                self.assertEqual(job["status"], "succeeded", job)
            compiled = self.task(client, task)
            self.assertEqual(action("review").status_code, 409)
            self.assertEqual(action("rework", **rework).status_code, 409)
            tested_job = self.stage(client, task, "test")
            self.assertEqual(tested_job["status"], "succeeded", tested_job)
            self.assertEqual(action("rework", **rework).status_code, 409)
            reviewed_job = self.stage(client, task, "review")
            self.assertEqual(reviewed_job["status"], "succeeded", reviewed_job)
            tested = self.task(client, task)
            self.assertEqual(tested["review_result"]["revision"], compiled["compile_report"]["revision"])
            self.assertEqual(tested["verification"], {"revision": tested["revision"], "test_job_id": tested_job["job_id"],
                                                      "implementation_attempt": 0, "checkout": tested["compile_report"]["checkout"]})
            self.assertEqual(tested["test_report"]["editmode"]["revision"], tested["review_result"]["revision"])
            self.assertIsNone(tested["approved_revision"])
            for wrong in ({"workflow_run_id": "run-other-41"}, {"implementation_attempt": 2}):
                self.assertEqual(action("rework", **{**rework, **wrong}).status_code, 409)

            started, allow_fix = threading.Event(), threading.Event()
            execute = self.agent.execute

            def pause_fix(ctx, prompt, *, review=False, **options):
                started.set()
                if not allow_fix.wait(10):
                    raise AssertionError("Rework test did not release the agent")
                return execute(ctx, prompt, review=review, **options)

            request_id = str(uuid4())
            with patch.object(self.agent, "execute", side_effect=pause_fix):
                try:
                    response = action("rework", request_id=request_id, **rework)
                    self.assertEqual(response.status_code, 202, response.text)
                    job_id = response.json()["job_id"]
                    self.assertTrue(started.wait(10), "Rework did not reach the implementation agent")
                    reworked = self.task(client, task)
                    for key in ("verification", "test_report", "review_result", "approved_revision", "approval"):
                        self.assertIsNone(reworked[key], key)
                    for key in ("slot_id", "base_commit", "task_branch", "approved_plan_digest", "plan"):
                        self.assertEqual(reworked[key], tested[key], key)
                    self.assertEqual(reworked["implementation_attempt"], 1)
                    self.assertEqual(action("test").status_code, 409)
                    self.assertEqual(action("rework", **{**rework, "implementation_attempt": 2}).status_code, 409)
                    repeated = action("rework", request_id=request_id, **rework)
                    self.assertEqual(repeated.json()["job_id"], job_id)
                    self.assertEqual(action("rework", request_id=request_id, **{**rework, "feedback": "Other"}).status_code, 409)
                finally:
                    allow_fix.set()
                finished = self.wait(client, job_id)
            self.assertEqual(finished["status"], "succeeded", finished)
            self.assertEqual(self.agent.implementation_briefs[-1]["previous_failure"]["feedback"], rework["feedback"])
            self.assertEqual(action("rework", **rework).status_code, 409)
            run_job = self.stage(client, task, "run")
            self.assertEqual(run_job["status"], "succeeded", run_job)
            current = self.task(client, task)
            self.assertEqual(current["verification"], {"revision": current["revision"], "test_job_id": run_job["job_id"],
                                                       "implementation_attempt": 1, "checkout": current["compile_report"]["checkout"]})
            self.assertEqual(current["retry_count"], 1)
            self.assertEqual(self.stage(client, task, "review")["status"], "succeeded")
            next_rework = action("rework", **{**rework, "implementation_attempt": 2})
            self.assertEqual(next_rework.status_code, 202, next_rework.text)
            self.assertEqual(self.wait(client, next_rework.json()["job_id"])["status"], "succeeded")
            self.assertEqual(self.task(client, task)["implementation_attempt"], 2)

    def test_staged_compile_failure_preserves_bounded_implementation_corrections(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            self.assertEqual(self.stage(client, task, "implement")["status"], "succeeded")
            (self.root / "broken_compile").touch()
            failed = self.stage(client, task, "run")
            self.assertEqual(failed["failure_kind"], "compile_failed", failed)
            current = self.task(client, task)
            self.assertEqual(current["retry_count"], 1)
            self.assertEqual(current.get("implementation_attempt"), 0)
            self.assertIsNone(current["verification"])
            self.assertIsNone(current["review_result"])

    def test_staged_compile_keeps_compiler_evidence_when_git_check_hits_a_lock(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            self.assertEqual(self.stage(client, task, "implement")["status"], "succeeded")
            (self.root / "broken_compile").touch()
            lock = self.project / "Temp/UnityLockfile"
            lock.parent.mkdir(exist_ok=True)
            run = self.runner.run

            def block_revision_check(argv, cwd, prefix, **kwargs):
                result = run(argv, cwd, prefix, **kwargs)
                if "-batchmode" in argv:
                    lock.write_bytes(b"not a disposable batch lock")
                return result

            with patch.object(self.runner, "run", side_effect=block_revision_check):
                blocked = self.stage(client, task, "compile")
            self.assertEqual(blocked["failure_kind"], "workspace_in_use", blocked)
            self.assertEqual(lock.read_bytes(), b"not a disposable batch lock")
            evidence = blocked["stage_result"]["unity_failure"]
            self.assertEqual(evidence["failure_kind"], "compile_failed")
            self.assertTrue(evidence["result"]["log"].endswith("-compile.log"))
            self.assertIsNone(self.task(client, task)["compile_report"])

    def test_staged_unity_retries_need_review_again_when_the_tree_changes(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            for stage in ("implement", "compile"):
                job = self.stage(client, task, stage)
                self.assertEqual(job["status"], "succeeded", job)
            reviewed = self.task(client, task)

            (self.root / "license_fail").touch()
            failed = self.stage(client, task, "test")
            self.assertEqual(failed["failure_kind"], "license_failed", failed)
            blocked = self.task(client, task)
            self.assertEqual(blocked["retry_count"], 0)
            self.assertEqual(blocked["review_result"], reviewed["review_result"])
            self.assertIsNone(blocked["verification"])

            run = self.runner.run

            def update_during_unity(argv, cwd, prefix, **kwargs):
                result = run(argv, cwd, prefix, **kwargs)
                if "-runTests" in argv:
                    (self.project / "hello.txt").write_text("Unity rewrote the greeting\n")
                return result

            with patch.object(self.runner, "run", side_effect=update_during_unity):
                changed = self.stage(client, task, "test")
            self.assertEqual(changed["failure_kind"], "unity_changed", changed)
            self.assertIsNone(self.task(client, task)["verification"])
            (self.root / "license_fail").unlink()

            self.assertEqual(client.post(f"/api/v1/tasks/{task}/review", json={"request_id": str(uuid4())}).status_code, 409)
            (self.project / "hello.txt").write_text("new greeting\n")
            self.assertEqual(self.stage(client, task, "compile")["status"], "succeeded")
            tested = self.stage(client, task, "test")
            self.assertEqual(tested["status"], "succeeded", tested)
            self.assertEqual(self.stage(client, task, "review")["status"], "succeeded")
            current = self.task(client, task)
            self.assertEqual(current["verification"]["revision"], current["review_result"]["revision"])
            self.assertEqual(current["retry_count"], 0)

    def test_lease_duplicate_requests_and_stages(self):
        with self.staged_client() as client:
            def create(request_id):
                response = client.post("/api/v1/planning-tasks", json=lite_request(request_id=request_id))
                self.assertEqual(response.status_code, 202, response.text)
                return response.json()["task_id"]

            req = str(uuid4())
            task = create(req)
            self.assertEqual(create(req), task)
            other = create(str(uuid4()))
            prepare = str(uuid4())
            job = self.start(client, task, "prepare", request_id=prepare)
            self.assertEqual(self.start(client, task, "prepare", request_id=prepare), job)
            self.assertEqual(client.post(f"/api/v1/tasks/{other}/prepare", json={"request_id": str(uuid4())}).status_code, 409)
            self.assertEqual(self.wait(client, job)["status"], "succeeded")
            self.assertEqual(self.task(client, task)["current_stage"], "prepared")
            self.assertEqual(client.post(f"/api/v1/tasks/{task}/test", json={"request_id": str(uuid4())}).status_code, 409)
            self.assertEqual(client.post(f"/api/v1/tasks/{task}/implement", json={"request_id": str(uuid4())}).status_code, 409)
            self.assertEqual(client.post(f"/api/v1/tasks/{task}/review", json={"request_id": str(uuid4())}).status_code, 409)
            self.assertEqual((self.project / "Library/cache").read_text(), "keep")

    def test_failed_tests_and_licensing_preserve_the_current_revision(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            self.assertEqual(self.stage(client, task, "implement")["status"], "succeeded")
            self.assertEqual(self.stage(client, task, "compile")["status"], "succeeded")
            for flag, kind in (("license_fail", "license_failed"), ("broken_tests", "tests_failed")):
                with self.subTest(flag=flag):
                    path = self.root / flag
                    path.touch()
                    try:
                        job = self.stage(client, task, "test")
                        self.assertEqual(job["failure_kind"], kind)
                        info = self.task(client, task)
                        self.assertEqual(info["retry_count"], 0)
                        self.assertIsNone(info["verification"])
                        self.assertTrue(info["lease"])
                    finally:
                        path.unlink()

    def use_fixture_cli(self, client, task):
        from codex_executor import CodexExecutor, LITE_DEVELOPMENT_SKILL_FILES

        skills = self.root / "skills"
        for name in LITE_DEVELOPMENT_SKILL_FILES:
            path = skills / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Fixture development instructions")
        ponytail = self.root / "ponytail.md"
        ponytail.write_text("Fixture implementation instructions")
        workspace = client.app.state.worker.workspaces[self.task(client, task)["slot_id"]]
        config = replace(workspace.settings, superpowers_skills=skills, ponytail_skill=ponytail)
        executor = CodexExecutor(config)
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "", "CODEX_API_KEY": ""}))
        if os.name != "nt":
            # The process stand-in reads fixture inputs. The sandbox probe itself requires Windows.
            self.enterContext(patch.object(executor, "verify_sandbox", return_value=None))
        self.enterContext(patch.object(self.agent, "execute", side_effect=executor.execute))

    def test_cancelled_worker_keeps_lease_and_path_or_shell_inputs_are_rejected(self):
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            self.use_fixture_cli(client, task)
            (self.root / "slow_codex").touch()
            self.runner.started.clear()
            job = self.start(client, task, "implement")
            self.assertTrue(self.runner.started.wait(10))
            self.stage(client, task, "cancel")
            self.assertEqual(self.wait(client, job)["status"], "cancelled")
            self.assertTrue(client.get("/health").json()["busy_or_blocked"])
            self.assertEqual(client.post(f"/api/v1/tasks/{task}/release",
                                         json={"request_id": str(uuid4()), "command": "git push --force main"}).status_code, 422)
            self.assertEqual(client.get(f"/api/v1/tasks/{task}/artifacts/..%5Cworker.sqlite3").status_code, 404)
            # Archive the generated regression test before returning the cancelled checkout.
            test_file = self.project / "Assets/TddTests/GreetingTest.cs"
            for path in (test_file, test_file.with_suffix(".cs.meta")):
                if path.exists():
                    path.rename(self.root / path.name)
            self.assertEqual(self.stage(client, task, "release")["status"], "succeeded")

    def test_codex_failure_is_persisted_and_has_no_validation_success(self):
        (self.root / "codex_fail").touch()
        with self.staged_client() as client:
            task = self.accepted_staged_plan(client)
            self.use_fixture_cli(client, task)
            result = self.stage(client, task, "implement")
            self.assertEqual((result["status"], result["exit_code"]), ("failed", 7), result)
            info = self.task(client, task)
            self.assertEqual(info["failure_kind"], "agent_failed")
            self.assertIsNone(info["compile_report"])
            self.assertTrue(info["lease"])
            failure_report = client.get(f"/api/v1/tasks/{task}/artifacts/{info['report']}").json()
            self.assertEqual(failure_report["status"], "failed")
