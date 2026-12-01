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

from codex_executor import CodexExecutor, toml_string
from planning import record_baseline
from process_runner import StageError
from support import test_directory
from test_mvp import TOKEN
from test_workspace import git, repository
from test_workflow import FixtureRunner
from worker import create_app
from worker_config import Settings


class PlanningAgent:
    def __init__(self, project):
        self.project = project
        self.calls = []
        self.implementation_briefs = []

    def clarify(self, ctx, briefing):
        text = (self.project / 'hello.txt').read_text().strip()
        return {'goal': briefing['requirement'], 'audience': ['Players'],
                'scope': [f'Replace the current greeting {text!r}'],
                'acceptance_criteria': ['The greeting updates'], 'open_questions': []}

    def plan(self, ctx, briefing):
        self.calls.append((ctx.task['slot_id'], briefing))
        text = (self.project / 'hello.txt').read_text().strip()
        return {
            'requirement_summary': 'Change the current greeting', 'plan': 'Modify the greeting only.',
            'acceptance_criteria': ['The greeting updates'],
            'source_evidence': [{'path': 'hello.txt', 'line': 1, 'excerpt': text}],
            'baseline_compile': False, 'baseline_tests': {'editmode': [], 'playmode': []},
            'test_selection': {'editmode': [{'assembly': 'Tests', 'fixtures': ['Game.UnitTests']}], 'playmode': []},
        }

    def greeting(self, ctx):
        round_number = ctx.task.get("implementation_attempt", 0)
        return "new greeting" if round_number == 0 else f"new greeting {round_number}"

    def prepare_tdd_tests(self, ctx, prompt):
        path = self.project / "Assets/TddTests/GreetingTest.cs"
        path.write_text(self.greeting(ctx))
        path.with_suffix(".cs.meta").write_text("guid: 873214a40fda4ef09c0503ae6c678473\n")
        return {"success": True, "cases": [{"mode": "editmode", "assembly": "Tests",
                 "fixture": "Game.UnitTests", "name": "Game.UnitTests.Runs",
                 "expected_message": "Expected updated greeting"}]}

    def execute(self, ctx, prompt, *, review=False):
        if review:
            return {'verdict': 'pass', 'summary': 'Verified greeting', 'issues': [], 'session_id': 'review-test'}
        self.implementation_briefs.append(json.loads(prompt.split('\n\n', 1)[1]))
        (self.project / 'hello.txt').write_text(self.greeting(ctx) + '\n')
        return {'success': True, 'summary': 'Changed greeting', 'changed_files': ['hello.txt'],
                'implementation_notes': [], 'known_issues': [], 'session_id': 'implementation-test'}


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(test_directory())
        _, self.project, logs = repository(self.root)
        self.agent = PlanningAgent(self.project)
        self.runner = FixtureRunner(self.root)
        env = {'UNITY_EXE': sys.executable,
               'UNITY_PROJECT': str(self.project), 'UNITY_WORKER_LOGS': str(logs), 'UNITY_WORKER_TOKEN': TOKEN}
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch('unity_executor.unity_product_version', return_value='2022.3.62f3'))
        config = replace(Settings.load(), test_assemblies={'editmode': ('Tests',), 'playmode': ('PlayTests',)})
        self.client = self.enterContext(TestClient(create_app(config, runner=self.runner, agent=self.agent),
                                                   headers={'Authorization': f'Bearer {TOKEN}'}))

    def create_response(self, requirement='Change the greeting', request_id=None, **extra):
        response = self.client.post('/api/v1/planning-tasks', json={
            'request_id': request_id or str(uuid4()), 'workflow_run_id': 'run-123',
            'requirement': requirement, 'planning_profile': 'feature', **extra,
        })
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

    def test_clarify_blocks_missing_baseline_meta_and_releases_slot(self):
        assets = self.project / "Assets"
        assets.mkdir()
        (assets / "Icon.png").write_bytes(b"image")
        git(self.project, "add", "Assets/Icon.png")
        git(self.project, "commit", "-m", "Add icon without metadata")
        git(self.project, "push", "origin", "main")
        base = git(self.project, "rev-parse", "HEAD")

        task_id = self.create(workflow_mode="staged-feature", workflow_project_id="game")
        job = self.wait(self.action(task_id, "clarify"))
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["failure_kind"], "baseline_asset_metadata")
        self.assertEqual(job["stage_result"]["base_commit"], base)
        self.assertEqual(job["stage_result"]["missing_meta_paths"], ["Assets/Icon.png.meta"])
        blocked = self.task(task_id)
        self.assertFalse(blocked["lease"])
        self.assertIsNone(blocked.get("clarification"))
        report = self.client.get(f"/api/v1/tasks/{task_id}/artifacts/{blocked['report']}").json()
        self.assertFalse(report["lease"])
        self.assertEqual(report["operation_error"]["result"], job["stage_result"])

        (assets / "Icon.png.meta").write_text("guid: " + "a" * 32 + "\n")
        git(self.project, "add", "Assets/Icon.png.meta")
        git(self.project, "commit", "-m", "Add icon metadata")
        git(self.project, "push", "origin", "main")
        next_task = self.create(workflow_mode="staged-feature", workflow_project_id="game",
                                workflow_run_id="run-fixed")
        job = self.wait(self.action(next_task, "clarify"))
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(self.task(next_task)["base_commit"], git(self.project, "rev-parse", "HEAD"))

    def test_clarify_blocks_invalid_baseline_meta_guid_and_releases_slot(self):
        assets = self.project / "Assets"
        assets.mkdir()
        (assets / "Preview Tests.cs").write_text("class PreviewTests {}\n")
        meta = assets / "Preview Tests.cs.meta"
        meta.write_text("fileFormatVersion: 2\nguid: ee327c2166d446418fdae39cdc67b1515\n")
        git(self.project, "add", "Assets")
        git(self.project, "commit", "-m", "Add fixture with malformed metadata")
        git(self.project, "push", "origin", "main")
        base = git(self.project, "rev-parse", "HEAD")

        task_id = self.create(workflow_mode="staged-feature", workflow_project_id="game")
        job = self.wait(self.action(task_id, "clarify"))
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["failure_kind"], "baseline_asset_metadata")
        self.assertEqual(job["stage_result"]["base_commit"], base)
        self.assertEqual(job["stage_result"]["invalid_meta_paths"], ["Assets/Preview Tests.cs.meta"])
        self.assertIn("invalid GUID", job["error_message"])
        self.assertIn("Assets/Preview Tests.cs.meta", job["error_message"])
        blocked = self.task(task_id)
        self.assertFalse(blocked["lease"])
        self.assertIsNone(blocked.get("clarification"))

        meta.write_bytes(b"fileFormatVersion: 2\r\nguid: EE327C2166D446418FDAE39CDC67B151\r\n")
        git(self.project, "add", "Assets")
        git(self.project, "commit", "-m", "Repair fixture metadata")
        git(self.project, "push", "origin", "main")
        next_task = self.create(workflow_mode="staged-feature", workflow_project_id="game",
                                workflow_run_id="run-fixed")
        self.assertEqual(self.wait(self.action(next_task, "clarify"))["status"], "succeeded")

    def test_deleted_run_releases_clean_slot_and_admits_next_task(self):
        previous = self.create(workflow_mode="staged-feature", workflow_project_id="game", workflow_run_id="run-1")
        queued = self.create(workflow_mode="staged-feature", workflow_project_id="game", workflow_run_id="run-2")
        deleted = self.create(workflow_mode="staged-feature", workflow_project_id="game", workflow_run_id="run-3")
        foreign = self.create(workflow_mode="staged-feature", workflow_project_id="other", workflow_run_id="run-4")
        self.assertEqual(self.wait(self.action(previous, "clarify"))["status"], "succeeded")
        self.assertEqual(self.wait(self.action(previous, "cancel"))["status"], "succeeded")
        ghost_job = self.action(deleted, "clarify", queue_wait_seconds=30)
        pending = self.action(queued, "clarify", queue_wait_seconds=30)
        foreign_job = self.action(foreign, "clarify", queue_wait_seconds=30)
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
        self.assertEqual(self.wait(self.action(previous, "clarify"))["status"], "succeeded")
        cancelled_job = self.action(cancelled, "clarify", queue_wait_seconds=30)
        pending_job = self.action(pending, "clarify", queue_wait_seconds=30)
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

        def blocked_clarification(ctx, _):
            started.set()
            finish.wait(30)
            ctx.check_cancelled()
            self.fail("The deleted task did not receive cancellation")

        with patch.object(self.agent, "clarify", blocked_clarification):
            original = self.action(task_id, "clarify")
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
        self.assertEqual(self.wait(self.action(task_id, "clarify"))["status"], "succeeded")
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
        response = self.create_response(workflow_mode='staged-feature')
        self.assertEqual(response.status_code, 422, response.text)
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        self.assertEqual(self.task(task_id)['workflow_project_id'], 'Game_Project-1')
        self.assertEqual(self.task(task_id)['workflow_mode'], 'staged-feature')

    def test_staged_clarify_and_plan_share_the_checkout(self):
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        self.assertEqual(self.action(task_id, 'plan').status_code, 409)
        request_id = str(uuid4())
        action = self.action(task_id, 'clarify', request_id=request_id, queue_wait_seconds=10)
        clarification_job = self.wait(action)
        self.assertEqual(clarification_job['status'], 'succeeded', clarification_job)
        clarified = self.task(task_id)
        self.assertTrue(clarified['lease'])
        self.assertTrue(clarified['pool_id'])
        self.assertEqual(clarified['workflow_run_id'], 'run-123')
        self.assertEqual(clarified['current_stage'], 'clarified')
        self.assertEqual(clarified['base_commit'], git(self.project, 'rev-parse', 'HEAD'))
        self.assertEqual(clarified['task_branch'], git(self.project, 'branch', '--show-current'))
        self.assertEqual(clarified['clarification']['scope'], ["Replace the current greeting 'old'"])
        repeated = self.action(task_id, 'clarify', request_id=request_id, queue_wait_seconds=10)
        self.assertEqual(repeated.status_code, 202, repeated.text)
        self.assertEqual(repeated.json()['job_id'], clarification_job['job_id'])

        plan_job = self.wait(self.action(task_id, 'plan'))
        self.assertEqual(plan_job['status'], 'succeeded', plan_job)
        planned = self.task(task_id)
        self.assertEqual((planned['slot_id'], planned['base_commit']), (clarified['slot_id'], clarified['base_commit']))
        self.assertEqual(self.agent.calls[-1][1]['clarification'], clarified['clarification'])
        self.assertEqual(planned['planning']['source_evidence'][0], {'path': 'hello.txt', 'line': 1, 'excerpt': 'old'})
        self.assertEqual(self.action(task_id, 'implement').status_code, 409)

    def test_staged_clarification_freezes_readable_branch_before_planning(self):
        original = self.agent.clarify

        def clarify(ctx, briefing):
            return {**original(ctx, briefing), 'git_title': '修复暂停菜单焦点', 'git_slug': 'fix-pause-menu-focus'}

        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='game')
        with patch.object(self.agent, 'clarify', side_effect=clarify):
            job = self.wait(self.action(task_id, 'clarify'))
        self.assertEqual(job['status'], 'succeeded', job)
        task = self.task(task_id)
        branch = 'ai/task-fix-pause-menu-focus-' + task_id.replace('-', '')
        self.assertEqual(task['clarification']['git_branch'], branch)
        self.assertEqual(task['clarification']['git_title'], '修复暂停菜单焦点')
        self.assertEqual(task['task_branch'], branch)
        self.assertEqual(git(self.project, 'branch', '--show-current'), branch)
        self.assertEqual(task['base_commit'], git(self.project, 'rev-parse', 'HEAD'))

    def test_staged_clarification_reuses_the_same_branch_after_rename_interruption(self):
        from git_workspace import GitWorkspace

        original = GitWorkspace.git
        for after_rename in (False, True):
            with self.subTest(after_rename=after_rename):
                task_id = self.create(workflow_mode='staged-feature', workflow_project_id='game')

                def interrupt(workspace, ctx, *args, **kwargs):
                    if args[:2] == ('branch', '-m'):
                        if after_rename:
                            original(workspace, ctx, *args, **kwargs)
                        raise StageError('git_failed', 'Interrupted around branch rename')
                    return original(workspace, ctx, *args, **kwargs)

                with patch.object(GitWorkspace, 'git', interrupt):
                    failed = self.wait(self.action(task_id, 'clarify'))
                self.assertEqual(failed['failure_kind'], 'git_failed', failed)
                self.assertEqual(self.action(task_id, 'plan').status_code, 409)
                base = git(self.project, 'rev-parse', 'HEAD')
                with patch.object(self.agent, 'clarify', side_effect=AssertionError('Already clarified')):
                    job = self.wait(self.action(task_id, 'clarify'))
                self.assertEqual(job['status'], 'succeeded', job)
                branch = 'ai/task-change-the-greeting-' + task_id.replace('-', '')
                self.assertEqual(self.task(task_id)['task_branch'], branch)
                self.assertEqual(git(self.project, 'branch', '--show-current'), branch)
                self.assertEqual(git(self.project, 'rev-parse', 'HEAD'), base)
                self.assertEqual(self.action(task_id, 'cancel').status_code, 202)
                self.assertEqual(self.wait(self.action(task_id, 'release'))['status'], 'succeeded')

    def test_staged_clarification_preserves_a_conflicting_local_branch(self):
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='game')
        branch = 'ai/task-change-the-greeting-' + task_id.replace('-', '')
        git(self.project, 'branch', branch, 'HEAD')
        before = git(self.project, 'rev-parse', branch)
        job = self.wait(self.action(task_id, 'clarify'))
        self.assertEqual(job['failure_kind'], 'workspace_changed', job)
        self.assertEqual(git(self.project, 'rev-parse', branch), before)
        self.assertEqual(git(self.project, 'branch', '--show-current'), 'ai/task-' + task_id.replace('-', ''))

    def test_existing_staged_task_keeps_its_legacy_branch(self):
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='game')
        store = self.client.app.state.worker.store
        with store.connect(write=True) as db:
            task = store.task(db, task_id)
            task.pop('git_naming_version', None)
            store.save_task(db, task)
        self.assertEqual(self.wait(self.action(task_id, 'clarify'))['status'], 'succeeded')
        task = self.task(task_id)
        self.assertNotIn('git_branch', task['clarification'])
        self.assertEqual(task['task_branch'], 'ai/task-' + task_id.replace('-', ''))

    def test_worker_redacts_known_credentials_before_creating_git_names(self):
        original = self.agent.clarify

        def clarify(ctx, briefing):
            return {**original(ctx, briefing), 'git_title': '修复菜单 ' + TOKEN, 'git_slug': TOKEN}

        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='game')
        with patch.object(self.agent, 'clarify', side_effect=clarify):
            self.assertEqual(self.wait(self.action(task_id, 'clarify'))['status'], 'succeeded')
        task = self.task(task_id)
        self.assertNotIn(TOKEN, task['clarification']['git_title'])
        self.assertNotIn(TOKEN.lower(), task['task_branch'])
        self.assertTrue(task['task_branch'].startswith('ai/task-xiu-fu-cai-dan-'))

    def test_git_metadata_remains_redacted_after_normalization(self):
        original = self.agent.clarify

        def clarify(ctx, briefing):
            title = '修复菜单 ' + TOKEN[:12] + '\u202e' + TOKEN[12:]
            return {**original(ctx, briefing), 'git_title': title, 'git_slug': TOKEN.upper()}

        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='game')
        with patch.object(self.agent, 'clarify', side_effect=clarify):
            job = self.wait(self.action(task_id, 'clarify'))
        self.assertEqual(job['status'], 'succeeded', job)
        task = self.task(task_id)
        actual = git(self.project, 'branch', '--show-current')
        self.assertEqual(actual, task['clarification']['git_branch'])
        self.assertEqual(task['task_branch'], actual)
        self.assertNotIn(TOKEN, actual)
        self.assertNotIn(TOKEN, task['clarification']['git_title'])
        self.assertNotIn(TOKEN, next(self.root.rglob('*-unity-clarification.json')).read_text(encoding='utf-8'))

    def test_checkout_race_cannot_rename_an_unrelated_branch(self):
        from git_workspace import GitWorkspace

        original = GitWorkspace.git
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='game')
        main = git(self.project, 'rev-parse', 'main')

        def switch_before_rename(workspace, ctx, *args, **kwargs):
            if args[:2] == ('branch', '-m'):
                git(self.project, 'switch', 'main')
            return original(workspace, ctx, *args, **kwargs)

        with patch.object(GitWorkspace, 'git', switch_before_rename):
            job = self.wait(self.action(task_id, 'clarify'))
        self.assertEqual(job.get('failure_kind'), 'workspace_changed', job)
        self.assertEqual(git(self.project, 'branch', '--show-current'), 'main')
        self.assertEqual(git(self.project, 'rev-parse', 'main'), main)

    def test_staged_plan_freeze_rejects_stale_workspace_and_plan(self):
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        self.assertEqual(self.wait(self.action(task_id, 'clarify'))['status'], 'succeeded')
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
        self.assertEqual(self.wait(self.action(task_id, 'clarify'))['status'], 'succeeded')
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
                        git(self.project, 'reset', '--soft', planned['base_commit'])
                    else:
                        greeting.write_text('old\n')

        request_id = str(uuid4())
        accepted = self.wait(self.action(task_id, 'accept-plan', request_id=request_id, **binding))
        self.assertEqual(accepted['status'], 'succeeded', accepted)
        self.assertEqual(self.task(task_id)['current_stage'], 'plan_accepted')
        self.assertEqual(self.task(task_id)['approved_plan_digest'], binding['plan_digest'])
        repeated = self.action(task_id, 'accept-plan', request_id=request_id, **binding)
        self.assertEqual(repeated.json()['job_id'], accepted['job_id'])

    def test_staged_plan_keeps_clarified_criteria_and_scope_for_implementation(self):
        task_id = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        settled = ['The greeting updates', 'The greeting remains local']
        extra = 'The editor starts with the new greeting'

        def clarify(ctx, briefing):
            return {**PlanningAgent.clarify(self.agent, ctx, briefing), 'acceptance_criteria': settled}

        def plan(ctx, briefing):
            return {**PlanningAgent.plan(self.agent, ctx, briefing), 'acceptance_criteria': [settled[0], extra]}

        with patch.object(self.agent, 'clarify', side_effect=clarify), patch.object(self.agent, 'plan', side_effect=plan):
            self.assertEqual(self.wait(self.action(task_id, 'clarify'))['status'], 'succeeded')
            self.assertEqual(self.wait(self.action(task_id, 'plan'))['status'], 'succeeded')
        planned = self.task(task_id)
        scope = ["Replace the current greeting 'old'"]
        self.assertEqual(planned['planning']['acceptance_criteria'], [*settled, extra])
        self.assertEqual(planned['planning']['scope'], scope)
        binding = {'slot_id': planned['slot_id'], 'base_commit': planned['base_commit'],
                   'plan_digest': planned['planning']['plan_digest']}
        accepted = self.wait(self.action(task_id, 'accept-plan', **binding))
        self.assertEqual(accepted['status'], 'succeeded', accepted)
        implemented = self.wait(self.action(task_id, 'implement'))
        self.assertEqual(implemented['status'], 'succeeded', implemented)
        self.assertEqual(self.agent.implementation_briefs[-1]['acceptance_criteria'], [*settled, extra])
        self.assertEqual(self.agent.implementation_briefs[-1]['scope'], scope)

    def test_clarify_waits_for_a_slot_and_can_reconnect_to_the_queued_job(self):
        first = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        second = self.create(workflow_mode='staged-feature', workflow_project_id='Game_Project-1')
        self.assertEqual(self.wait(self.action(first, 'clarify'))['status'], 'succeeded')
        request_id = str(uuid4())
        queued = self.action(second, 'clarify', request_id=request_id, queue_wait_seconds=10)
        self.assertEqual(queued.status_code, 202, queued.text)
        self.assertEqual(queued.json()['status'], 'queued')
        self.assertFalse(self.task(second)['lease'])
        repeated = self.action(second, 'clarify', request_id=request_id, queue_wait_seconds=10)
        self.assertEqual(repeated.json()['job_id'], queued.json()['job_id'])
        self.assertEqual(self.action(first, 'cancel').status_code, 202)
        self.assertEqual(self.wait(self.action(first, 'release'))['status'], 'succeeded')
        self.assertEqual(self.wait(queued)['status'], 'succeeded')
        self.assertTrue(self.task(second)['lease'])

    def test_codex_clarification_reads_the_assigned_checkout_with_planning_permissions(self):
        from pathlib import Path

        sibling = self.root / 'unleased-checkout'
        cfg = SimpleNamespace(project=self.project, checkout=self.project, codex_exe=str(self.root / 'codex.exe'),
                              codex_home=self.root / 'codex-home', codex_sandbox='mxc', codex_timeout=10,
                              sibling_checkouts=(sibling,))
        agent = CodexExecutor(cfg)
        self.assertTrue(hasattr(agent, 'clarify'), 'CodexExecutor must have a native clarification stage')

        def run(argv, label, *, cwd, data, **options):
            permissions = ' '.join(argv)
            self.assertIn(f'{toml_string(self.project)}="read"', permissions)
            self.assertIn(f'{toml_string(self.project / ".git")}="deny"', permissions)
            self.assertIn(f'{toml_string(sibling)}="deny"', permissions)
            self.assertIn('permissions.unity_worker.network.enabled=false', permissions)
            self.assertEqual(cwd, self.project)
            self.assertIn('Change the greeting', data.decode())
            response = {'goal': 'Change the greeting', 'audience': ['Players'], 'open_questions': [],
                        'scope': [(cwd / 'hello.txt').read_text().strip()], 'acceptance_criteria': ['Greeting changes']}
            Path(argv[argv.index('--output-last-message') + 1]).write_text(json.dumps(response), encoding='utf-8')
            return SimpleNamespace(exit_code=0)

        ctx = SimpleNamespace(prefix=lambda name: self.root / name, run=run)
        with patch.object(agent, 'capabilities', return_value='--skip-git-repo-check --output-schema'), \
                patch.object(agent, 'verify_sandbox'):
            result = agent.clarify(ctx, {'requirement': 'Change the greeting'})
        self.assertEqual(result['scope'], ['old'])

    def test_plan_prepares_readable_checkout_and_blocks_stale_or_unapproved_development(self):
        task_id = self.create()
        self.assertEqual(self.action(task_id, 'run').status_code, 409)
        plan_job = self.wait(self.action(task_id, 'plan', queue_wait_seconds=10))
        self.assertEqual(plan_job['status'], 'succeeded', plan_job)
        first = self.task(task_id)
        self.assertEqual(first['status'], 'awaiting_plan_approval')
        self.assertTrue(first['lease'])
        self.assertEqual(first['base_commit'], git(self.project, 'rev-parse', 'HEAD').strip())
        self.assertEqual(first['planning']['source_evidence'][0]['path'], 'hello.txt')
        binding = {'slot_id': first['slot_id'], 'base_commit': first['base_commit'],
                   'plan_digest': first['planning']['plan_digest']}
        self.assertEqual(self.action(task_id, 'run').status_code, 409)
        self.assertEqual(self.action(task_id, 'accept-plan', **{**binding, 'plan_digest': 'a' * 64}).status_code, 409)
        self.assertEqual(self.action(task_id, 'accept-plan', **binding).status_code, 202)
        second = self.task(task_id)
        self.assertEqual(second['slot_id'], first['slot_id'])
        self.assertEqual(second['base_commit'], first['base_commit'])
        self.assertEqual(second['current_stage'], 'plan_accepted')
        self.assertEqual(second['approved_plan_digest'], binding['plan_digest'])
        self.assertEqual(len(self.agent.calls), 1)
        developed = self.wait(self.action(task_id, 'run'))
        self.assertEqual(developed['status'], 'succeeded', developed)
        final = self.task(task_id)
        self.assertEqual(final['slot_id'], first['slot_id'])
        self.assertEqual(final['base_commit'], first['base_commit'])
        self.assertEqual(final['status'], 'awaiting_approval')
        self.assertEqual(final['current_stage'], 'reviewed')
        self.assertEqual(final['test_report']['editmode']['status'], 'passed')
        self.assertNotIn('verification', final)
        self.assertFalse(final['pushed'])

    def test_existing_source_citation_must_match_git_baseline(self):
        task_id = self.create()
        def invalid(ctx, briefing):
            return {**PlanningAgent.plan(self.agent, ctx, briefing), 'source_evidence': [
                {'path': 'hello.txt', 'line': 1, 'excerpt': 'unverified claim'}]}
        with patch.object(self.agent, 'plan', side_effect=invalid):
            job = self.wait(self.action(task_id, 'plan'))
        self.assertEqual(job['failure_kind'], 'plan_evidence_invalid', job)
        self.assertTrue(self.task(task_id)['lease'])

    def test_replan_invalidates_previous_plan_and_preserves_slot(self):
        task_id = self.create()
        self.assertEqual(self.wait(self.action(task_id, 'plan'))['status'], 'succeeded')
        before = self.task(task_id)
        self.assertEqual(self.wait(self.action(task_id, 'plan', feedback='Check existing conventions'))['status'], 'succeeded')
        after = self.task(task_id)
        self.assertEqual(before['slot_id'], after['slot_id'])
        self.assertEqual(before['base_commit'], after['base_commit'])
        self.assertNotEqual(before['planning']['plan_digest'], after['planning']['plan_digest'])
        self.assertEqual(self.action(task_id, 'accept-plan', slot_id=before['slot_id'], base_commit=before['base_commit'],
                                     plan_digest=before['planning']['plan_digest']).status_code, 409)

    def test_native_compile_runs_during_planning_and_is_included_in_the_final_brief(self):
        task_id = self.create()
        def request_compile(ctx, briefing):
            normal = PlanningAgent.plan(self.agent, ctx, briefing)
            return {**normal, 'baseline_compile': 'baseline_results' not in briefing}
        with patch.object(self.agent, 'plan', side_effect=request_compile):
            result = self.wait(self.action(task_id, 'plan'))
        self.assertEqual(result['status'], 'succeeded', result)
        records = self.task(task_id)['planning']['baseline']
        self.assertEqual([(row['mode'], row['status']) for row in records], [('compile', 'passed')])
        self.assertEqual(len(self.agent.calls), 2)
        self.assertEqual(self.agent.calls[-1][1]['baseline_results'], records)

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
