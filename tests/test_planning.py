import io
import json
import os
import sys
import threading
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

from fastapi.testclient import TestClient

from planning import record_baseline
from process_runner import StageError
from support import test_directory
from test_mvp import TOKEN
from test_workspace import git, repository
from test_workflow import FixtureRunner, lite_request, lite_service, seed_test_assemblies
from worker import create_app
from worker_config import Settings


class PlanningAgent:
    def __init__(self, project):
        self.project = project
        self.calls = []
        self.implementation_briefs = []

    def design_lite(self, ctx, briefing):
        self.calls.append((ctx.task['slot_id'], briefing))
        text = (self.project / 'hello.txt').read_text().strip()
        return {
            'requirement_summary': 'Change the current greeting', 'plan': 'Modify the greeting only.',
            'acceptance_criteria': ['The greeting updates'],
            'source_evidence': [{'path': (self.project / 'hello.txt').relative_to(ctx.settings.checkout).as_posix(),
                                 'line': 1, 'excerpt': text}],
            'manual_validation': '', 'manual_reason': '', 'questions': [], 'spec': 'Change the greeting.',
            'test_before_implementation': True,
            'test_selection': {'editmode': [{'assembly': 'Tests', 'fixtures': ['Game.UnitTests']}], 'playmode': []},
        }

    def greeting(self, ctx):
        return "new greeting"

    def prepare_tdd_tests(self, ctx, prompt):
        path = self.project / "Assets/TddTests/GreetingTest.cs"
        path.write_text(self.greeting(ctx))
        path.with_suffix(".cs.meta").write_text("guid: 873214a40fda4ef09c0503ae6c678473\n")
        return {"success": True, "cases": [{"mode": "editmode", "assembly": "Tests",
                 "fixture": "Game.UnitTests", "name": "Game.UnitTests.Runs",
                 "expected_message": "Expected updated greeting"}]}

    def execute(self, ctx, prompt, *, review=False, **options):
        if review:
            return {'verdict': 'pass', 'summary': 'Verified greeting', 'issues': [], 'reviewed_files': [], 'session_id': 'review-test'}
        self.implementation_briefs.append(json.loads(prompt.rsplit('\n\n', 1)[1]))
        (self.project / 'hello.txt').write_text(self.greeting(ctx) + '\n')
        if attempt := ctx.task.get("implementation_attempt"):
            (self.project / "greeting-notes.txt").write_text(f"Revised wording, round {attempt}\n")
        return {'success': True, 'summary': 'Changed greeting', 'changed_files': ['hello.txt'],
                'implementation_notes': [], 'known_issues': [], 'session_id': 'implementation-test'}


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(test_directory())
        _, self.project, logs = repository(self.root)
        self.agent = PlanningAgent(self.project)
        self.runner = FixtureRunner(self.root)
        seed_test_assemblies(self.project)
        env = {'UNITY_EXE': sys.executable,
               'UNITY_PROJECT': str(self.project), 'UNITY_WORKER_LOGS': str(logs), 'UNITY_WORKER_TOKEN': TOKEN}
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch('unity_executor.unity_product_version', return_value='2022.3.62f3'))
        config = replace(Settings.load(), test_assemblies={'editmode': ('Tests',), 'playmode': ('PlayTests',)})
        self.client = self.enterContext(TestClient(create_app(lite_service(config), runner=self.runner, agent=self.agent),
                                                   headers={'Authorization': f'Bearer {TOKEN}'}))

    def create_response(self, requirement='Change the greeting', request_id=None, **extra):
        response = self.client.post('/api/v1/planning-tasks', json=lite_request(
            workflow_run_id=extra.pop('workflow_run_id', 'run-123'), requirement=requirement,
            request_id=request_id or str(uuid4()), **extra))
        return response

    def create(self, **extra):
        response = self.create_response(**extra)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()['task_id']

    def action(self, task, operation, request_id=None, **payload):
        return self.client.post(f'/api/v1/tasks/{task}/{operation}',
                                json={'request_id': request_id or str(uuid4()), **payload})

    def wait(self, action):
        self.assertEqual(action.status_code, 202, action.text)
        return self.wait_job(action.json()['job_id'])

    def wait_job(self, job):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            response = self.client.get(f'/api/v1/jobs/{job}').json()
            if response['status'] not in {'queued', 'running'}:
                return response
            time.sleep(0.04)
        self.fail(f'Job {job} stayed active')

    def task(self, task):
        return self.client.get(f'/api/v1/tasks/{task}').json()

    def reconcile(self, platform_call):
        def worker_call(path, payload=None):
            response = self.client.get(path) if payload is None else self.client.post(path, json=payload)
            self.assertIn(response.status_code, (200, 202), response.text)
            return response.json()

        from integrations.loopforge.planning_context import reconcile_worker_tasks

        reconcile_worker_tasks(platform_call, worker_call, "game")

    @staticmethod
    def run_missing(path, body=b'{"error":"run not found"}'):
        raise HTTPError(path, 404, "Not Found", {}, io.BytesIO(body))

    def test_deleted_run_releases_clean_slot_and_admits_next_task(self):
        previous = self.create(workflow_mode="staged-feature", workflow_project_id="game", workflow_run_id="run-1")
        queued = self.create(workflow_mode="staged-feature", workflow_project_id="game", workflow_run_id="run-2")
        deleted = self.create(workflow_mode="staged-feature", workflow_project_id="game", workflow_run_id="run-3")
        foreign = self.create(workflow_mode="staged-feature", workflow_project_id="other", workflow_run_id="run-4")
        self.assertEqual(self.wait(self.action(previous, "prepare"))["status"], "succeeded")
        self.assertEqual(self.wait(self.action(previous, "cancel"))["status"], "succeeded")
        ghost_job = self.action(deleted, "prepare", queue_wait_seconds=30)
        pending = self.action(queued, "prepare", queue_wait_seconds=30)
        foreign_job = self.action(foreign, "prepare", queue_wait_seconds=30)
        for response in (ghost_job, pending, foreign_job):
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(response.json()["status"], "queued")
        self.assertEqual(self.task(previous)["status"], "cancelled")
        self.assertTrue(self.task(previous)["lease"])
        candidates = self.client.get("/api/v1/workflow-tasks", params={"project_id": "game"})
        self.assertEqual(candidates.status_code, 200, candidates.text)

        def platform_call(path):
            if path in {"/api/runs/run-1/wait?timeoutSec=0", "/api/runs/run-3/wait?timeoutSec=0"}:
                self.run_missing(path)
            self.assertEqual(path, "/api/runs/run-2/wait?timeoutSec=0")
            return {"runId": "run-2", "projectId": "game", "status": "running", "terminal": False, "timedOut": True}

        self.reconcile(platform_call)
        self.assertEqual(self.wait(ghost_job)["status"], "cancelled")
        self.assertIsNone(self.task(deleted)["slot_id"])
        self.assertEqual(self.wait(pending)["status"], "succeeded")
        self.assertEqual(self.task(foreign)["status"], "queued")
        old_task, next_task = self.task(previous), self.task(queued)
        self.assertFalse(old_task["lease"])
        self.assertTrue(next_task["lease"])
        self.assertEqual(next_task["slot_id"], old_task["slot_id"])

    def test_cancelled_runs_release_their_slot_and_leave_the_queue(self):
        previous = self.create(workflow_mode="staged-feature", workflow_project_id="game", workflow_run_id="run-1")
        cancelled = self.create(workflow_mode="staged-feature", workflow_project_id="game", workflow_run_id="run-2")
        pending = self.create(workflow_mode="staged-feature", workflow_project_id="game", workflow_run_id="run-3")
        self.assertEqual(self.wait(self.action(previous, "prepare"))["status"], "succeeded")
        cancelled_job = self.action(cancelled, "prepare", queue_wait_seconds=30)
        pending_job = self.action(pending, "prepare", queue_wait_seconds=30)
        self.assertEqual(cancelled_job.json()["status"], "queued")
        self.assertEqual(pending_job.json()["status"], "queued")

        def platform_call(path):
            run_id = path.split("/")[3]
            status = {"run-1": "cancelled", "run-2": "cancelled", "run-3": "running"}[run_id]
            self.assertEqual(path, f"/api/runs/{run_id}/wait?timeoutSec=0")
            return {"runId": run_id, "projectId": "game", "status": status, "terminal": status == "cancelled"}

        self.reconcile(platform_call)
        self.assertEqual(self.task(previous)["status"], "cancelled")
        self.assertTrue(self.task(previous)["lease"])
        self.assertEqual(self.wait(cancelled_job)["status"], "cancelled")
        self.assertIsNone(self.task(cancelled)["slot_id"])

        self.reconcile(platform_call)
        self.assertEqual(self.wait(pending_job)["status"], "succeeded")
        self.assertFalse(self.task(previous)["lease"])
        self.assertTrue(self.task(pending)["lease"])
        self.assertEqual(self.task(pending)["slot_id"], self.task(previous)["slot_id"])

    def test_deleted_run_waits_for_its_running_job_to_stop_before_release(self):
        task_id = self.create(workflow_mode="staged-feature", workflow_project_id="game")
        started = threading.Event()
        finish = threading.Event()
        self.addCleanup(finish.set)

        def blocked_prepare(_worker, ctx):
            started.set()
            finish.wait(30)
            ctx.check_cancelled()
            self.fail("The deleted task did not receive cancellation")

        with patch("development.DevelopmentWorker.stage_prepare", blocked_prepare):
            original = self.action(task_id, "prepare")
            self.assertTrue(started.wait(30))
            try:
                self.reconcile(self.run_missing)
                task = self.task(task_id)
                self.assertTrue(task["cancel_requested"])
                self.assertTrue(task["lease"])
                self.assertEqual(task["job_id"], original.json()["job_id"])
            finally:
                finish.set()
            self.assertEqual(self.wait(original)["status"], "cancelled")
            self.reconcile(self.run_missing)
            released = self.task(task_id)
            self.assertEqual(self.wait_job(released["job_id"])["status"], "succeeded")
            self.assertFalse(self.task(task_id)["lease"])

    def test_uncertain_run_lookup_and_dirty_workspace_keep_the_lease(self):
        task_id = self.create(workflow_mode="staged-feature", workflow_project_id="game")
        self.assertEqual(self.wait(self.action(task_id, "prepare"))["status"], "succeeded")
        current = self.task(task_id)["job_id"]
        for lookup in (
            lambda path: self.run_missing(path, b"404 page not found"),
            lambda path: {"runId": "run-123", "projectId": "game", "status": "waiting", "terminal": False, "timedOut": False},
            lambda path: {"runId": "run-123", "projectId": "game", "status": "failed", "terminal": True},
            lambda path: {"runId": "run-123", "projectId": "game", "status": "running", "terminal": False,
                          "cancelRequested": True},
            lambda path: {"runId": "run-123", "projectId": "game", "status": "cancelled", "terminal": False},
            lambda path: {"runId": "run-123", "projectId": "other", "status": "cancelled", "terminal": True},
            lambda path: {"runId": "run-other", "projectId": "game", "status": "cancelled", "terminal": True},
        ):
            self.reconcile(lookup)
            self.assertEqual(self.task(task_id)["job_id"], current)
        changed = self.project / "hello.txt"
        changed.write_text("preserve this edit\n")
        self.reconcile(self.run_missing)
        self.assertEqual(self.task(task_id)["status"], "cancelled")
        self.reconcile(self.run_missing)
        job_id = self.task(task_id)["job_id"]
        job = self.wait_job(job_id)
        self.assertEqual(job["failure_kind"], "dirty_workspace")
        self.assertTrue(self.task(task_id)["lease"])
        self.assertEqual(changed.read_text(), "preserve this edit\n")
        self.reconcile(self.run_missing)
        self.assertEqual(self.task(task_id)["job_id"], job_id)

    def test_staged_planning_task_requires_a_valid_project_id(self):
        for project_id in (None, '', '-game', 'a/b', 'a b', 'a' * 65):
            with self.subTest(project_id=project_id):
                response = self.create_response(workflow_mode='staged-feature', workflow_project_id=project_id)
                self.assertEqual(response.status_code, 422, response.text)
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        self.assertEqual(self.task(task_id)['workflow_project_id'], 'Game_Project-1')
        self.assertEqual(self.task(task_id)['workflow_mode'], 'staged-feature')

    def test_staged_plan_freeze_rejects_stale_workspace_and_plan(self):
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        self.assertEqual(self.wait(self.action(task_id, 'prepare'))['status'], 'succeeded')
        self.assertEqual(self.wait(self.action(task_id, 'plan'))['status'], 'succeeded')
        first = self.task(task_id)
        binding = {'slot_id': first['slot_id'], 'base_commit': first['base_commit'],
                   'plan_digest': first['planning']['plan_digest']}
        for wrong in ({'slot_id': 'other-slot'}, {'base_commit': 'a' * 40}):
            self.assertEqual(self.action(task_id, 'accept-plan', **{**binding, **wrong}).status_code, 409)
        self.assertEqual(self.wait(self.action(task_id, 'plan', feedback='Keep the text short'))['status'], 'succeeded')
        self.assertEqual(self.action(task_id, 'accept-plan', **binding).status_code, 409)
        latest = self.task(task_id)['planning']['plan_digest']
        accepted = self.wait(self.action(task_id, 'accept-plan', **{**binding, 'plan_digest': latest}))
        self.assertEqual(accepted['status'], 'succeeded', accepted)

    def test_staged_plan_freeze_revalidates_the_live_checkout(self):
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        self.assertEqual(self.wait(self.action(task_id, 'prepare'))['status'], 'succeeded')
        self.assertEqual(self.wait(self.action(task_id, 'plan'))['status'], 'succeeded')
        planned = self.task(task_id)
        binding = {'slot_id': planned['slot_id'], 'base_commit': planned['base_commit'],
                   'plan_digest': planned['planning']['plan_digest']}
        greeting = self.project / 'hello.txt'

        for mismatch in ('branch', 'HEAD', 'dirty'):
            with self.subTest(mismatch=mismatch):
                if mismatch == 'branch':
                    git(self.project, 'switch', 'main')
                elif mismatch == 'HEAD':
                    git(self.project, 'commit', '--allow-empty', '-m', 'Change HEAD without changing the tree')
                else:
                    greeting.write_text('outside change\n')
                try:
                    job = self.wait(self.action(task_id, 'accept-plan', **binding))
                    self.assertEqual(job['status'], 'failed', job)
                    self.assertEqual(job['failure_kind'], 'dirty_workspace' if mismatch == 'dirty' else 'workspace_changed')
                    current = self.task(task_id)
                    self.assertTrue(current['lease'])
                    self.assertEqual(current['planning']['plan_digest'], binding['plan_digest'])
                    self.assertFalse(current.get('approved_plan_digest'))
                    self.assertEqual(self.action(task_id, 'implement').status_code, 409)
                finally:
                    if mismatch == 'branch':
                        git(self.project, 'switch', planned['task_branch'])
                    elif mismatch == 'HEAD':
                        git(self.project, 'reset', '--soft', planned['working_commit'])
                    else:
                        greeting.write_text('old\n')

        request_id = str(uuid4())
        accepted = self.wait(self.action(task_id, 'accept-plan', request_id=request_id, **binding))
        self.assertEqual(accepted['status'], 'succeeded', accepted)
        self.assertEqual(self.task(task_id)['current_stage'], 'plan_accepted')
        self.assertEqual(self.task(task_id)['approved_plan_digest'], binding['plan_digest'])
        repeated = self.action(task_id, 'accept-plan', request_id=request_id, **binding)
        self.assertEqual(repeated.json()['job_id'], accepted['job_id'])

    def test_prepare_waits_for_a_slot_and_can_reconnect_to_the_queued_job(self):
        first = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        second = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        self.assertEqual(self.wait(self.action(first, 'prepare'))['status'], 'succeeded')
        request_id = str(uuid4())
        queued = self.action(second, 'prepare', request_id=request_id, queue_wait_seconds=10)
        self.assertEqual(queued.status_code, 202, queued.text)
        self.assertEqual(queued.json()['status'], 'queued')
        self.assertFalse(self.task(second)['lease'])
        repeated = self.action(second, 'prepare', request_id=request_id, queue_wait_seconds=10)
        self.assertEqual(repeated.json()['job_id'], queued.json()['job_id'])
        self.assertEqual(self.action(first, 'cancel').status_code, 202)
        self.assertEqual(self.wait(self.action(first, 'release'))['status'], 'succeeded')
        self.assertEqual(self.wait(queued)['status'], 'succeeded')
        self.assertTrue(self.task(second)['lease'])

    def test_existing_source_citation_must_match_git_baseline(self):
        task_id = self.create()
        def invalid(ctx, briefing):
            return {**PlanningAgent.design_lite(self.agent, ctx, briefing), 'source_evidence': [
                {'path': 'hello.txt', 'line': 1, 'excerpt': 'unverified claim'}]}
        self.wait(self.action(task_id, 'prepare'))
        with patch.object(self.agent, 'design_lite', side_effect=invalid):
            job = self.wait(self.action(task_id, 'plan'))
        self.assertEqual(job['failure_kind'], 'plan_evidence_invalid', job)
        self.assertTrue(self.task(task_id)['lease'])

    def test_design_retry_carries_worker_validation_error_and_sop_feedback(self):
        task_id = self.create()
        self.wait(self.action(task_id, 'prepare'))
        case = {'mode': 'editmode', 'assembly': 'Tests', 'fixture': 'Game.UnitTests'}

        def design(ctx, briefing):
            plan = PlanningAgent.design_lite(self.agent, ctx, briefing)
            name = 'Runs' if briefing.get('previous_plan_error') else 'Wrong.UnitTests.Runs'
            return {**plan, 'required_tests': [{**case, 'name': name}]}

        with patch.object(self.agent, 'design_lite', side_effect=design):
            failed = self.wait(self.action(task_id, 'plan'))
            retried = self.wait(self.action(task_id, 'plan', feedback='Run: exit status 1'))

        self.assertEqual(failed['failure_kind'], 'plan_evidence_invalid')
        self.assertIn('required_tests[0].name', failed['error_message'])
        briefing = self.agent.calls[-1][1]
        self.assertEqual(briefing['feedback'], 'Run: exit status 1')
        self.assertEqual(briefing['previous_plan_error'], failed['error_message'])
        self.assertEqual(retried['status'], 'succeeded', retried)
        self.assertEqual(self.task(task_id)['planning']['required_tests'], [{**case, 'name': 'Game.UnitTests.Runs'}])

    def test_replan_invalidates_previous_plan_and_preserves_slot(self):
        task_id = self.create()
        self.wait(self.action(task_id, 'prepare'))
        self.assertEqual(self.wait(self.action(task_id, 'plan'))['status'], 'succeeded')
        before = self.task(task_id)
        self.assertEqual(self.wait(self.action(task_id, 'plan', feedback='Check existing conventions'))['status'], 'succeeded')
        after = self.task(task_id)
        self.assertEqual(before['slot_id'], after['slot_id'])
        self.assertEqual(before['base_commit'], after['base_commit'])
        self.assertNotEqual(before['planning']['plan_digest'], after['planning']['plan_digest'])
        self.assertEqual(self.action(task_id, 'accept-plan', slot_id=before['slot_id'], base_commit=before['base_commit'],
                                     plan_digest=before['planning']['plan_digest']).status_code, 409)

    def test_baseline_keeps_scoped_assertion_failure_as_evidence(self):
        scope = {'assembly': 'Tests', 'fixtures': ['Example.ExistingTests']}
        result = {'failed': 1, 'test_results': 'baseline.xml', 'failed_tests': [{'name': 'Example.ExistingTests.Case'}]}
        workspace = SimpleNamespace(unity=SimpleNamespace(), git=SimpleNamespace(
            checkout_is=lambda *_: None, assert_clean=lambda *_: None))
        ctx = SimpleNamespace(workspace=workspace, task={'base_commit': 'a' * 40})
        with patch.object(workspace.unity, 'run', create=True, side_effect=StageError('tests_failed', 'Assertion', result=result)) as run:
            evidence = record_baseline(ctx, False, {'playmode': [scope]})
        run.assert_called_once_with(ctx, 'playmode', scope=scope)
        self.assertEqual(evidence, [{'mode': 'playmode', 'scope': scope, 'status': 'tests_failed', **result}])
