import hashlib
import json
import os
import secrets
import sys
import time
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from development import DevelopmentWorker
from git_workspace import GitWorkspace
from process_runner import StageError
from support import test_directory
from test_mvp import TOKEN
from test_workflow import APPROVER, FixtureRunner
from test_workflow_approval import claims_for
from test_workspace import git, repository
from worker import create_app
from worker_config import PoolSettings, ServiceSettings, Settings, SlotSettings
from workflow_approval import sign_approval


WORKFLOW = "game-feature-lite"
BUG_LITE = {"workflow_id": "game-issue-fix-lite", "planning_profile": "issue-fix"}


class VisualAgent:
    def __init__(self):
        self.diagnostics = []
        self.naming_inputs = []
        self.naming_response = {"git_title": "连续创作时保留 WorkWindow 创作面板",
                                "git_slug": "keep-workwindow-creation-panel"}

    def name_lite_task(self, ctx, requirement):
        self.naming_inputs.append(requirement)
        return self.naming_response

    def design_lite(self, ctx, briefing):
        return {
            "requirement_summary": "Update the greeting artwork notes",
            "spec": "# Greeting artwork\n\nUse the new greeting on the artwork.\n",
            "plan": "# Artwork notes\n\nUpdate the source notes and inspect the written text.\n",
            "acceptance_criteria": ["The artwork notes use the new greeting"],
            "source_evidence": [{"path": "hello.txt", "line": 1, "excerpt": "old"}],
            "test_selection": {"editmode": [], "playmode": []},
            "manual_validation": "Inspect the greeting artwork visually.",
            "manual_reason": "The change concerns the appearance of the greeting artwork.",
            "questions": [],
        }

    def execute(self, ctx, prompt, *, review=False, ocr=False, superpowers=False):
        attempt = ctx.task["implementation_attempt"]
        if review:
            if attempt == 0:
                issues = [{"file": "hello.txt", "line": 1, "severity": "medium",
                           "description": f"Item {item} requires visual wording revision. " + "Details " * 50,
                           "suggestion": f"Update the wording associated with item {item}."}
                          for item in range(15)]
                return {"verdict": "request_changes", "summary": "Adjust the artwork notes", "issues": issues,
                        "reviewed_files": [], "session_id": "review-lite-first"}
            return {"verdict": "pass", "summary": "Artwork notes verified", "issues": [],
                    "reviewed_files": [], "session_id": "review-lite"}
        if attempt:
            self.diagnostics.append(json.loads(prompt.rsplit("\n\n", 1)[1])["previous_failure"])
        greeting = "new artwork greeting" if not attempt else f"revised artwork greeting {attempt}"
        (ctx.settings.project / "hello.txt").write_text(greeting + "\n", encoding="utf-8")
        subjects = {
            0: "更新美术说明中的问候语",
            1: "补充美术说明的修订措辞",
            2: "采用最终版美术问候语",
        }
        return {"success": True, "summary": "Updated notes", "changed_files": ["hello.txt"],
                "implementation_notes": [], "known_issues": [], "session_id": "implementation-lite",
                "git_subject": subjects.get(attempt)}


class LiteWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(test_directory())
        self.remote, self.project, self.logs = repository(self.root)
        fetch = git(self.project, "remote", "get-url", "origin")
        push = git(self.project, "remote", "get-url", "--push", "origin")
        identity = hashlib.sha256((fetch + "\0" + push).encode()).hexdigest()
        self.key = secrets.token_hex(32)
        env = {"UNITY_EXE": sys.executable, "UNITY_PROJECT": str(self.project),
               "UNITY_WORKER_LOGS": str(self.logs), "UNITY_WORKER_TOKEN": TOKEN}
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch("unity_executor.unity_product_version", return_value="2022.3.62f3"))
        settings = replace(Settings.load(), expected_remote_identity=identity, workflow_approval_key=self.key,
                           ocr_exe=sys.executable, approval_token=APPROVER, test_assemblies={"playmode": ("PlayTests",)})
        slot = SlotSettings("slot", "game", True, settings)
        pool = PoolSettings("game", identity, (slot,), direct_merge=True)
        self.agent = VisualAgent()
        app = create_app(ServiceSettings("game", "slot", {"game": pool}), runner=FixtureRunner(self.root),
                         agent=self.agent)
        self.connections = self.enterContext(ExitStack())
        self.app = app
        self.restart_worker()
        self.enterContext(patch("development.collect_ocr_evidence", return_value={
            "mode": "delegation", "rules": [], "reviewable_files": [], "excluded_files": []}))

    def restart_worker(self):
        self.connections.close()
        self.client = self.connections.enter_context(TestClient(self.app, headers={"Authorization": f"Bearer {TOKEN}"}))

    def request_body(self, **extra):
        return {"request_id": str(uuid4()), "workflow_run_id": "run-lite",
                "workflow_project_id": "game", "workflow_mode": "staged-feature",
                "workflow_id": WORKFLOW, "planning_profile": "feature", "pool_id": "game",
                "publish_checkpoints": True, "delivery_mode": "direct-merge",
                "requirement": "Update the greeting artwork notes", **extra}

    def create(self, **extra):
        return self.client.post("/api/v1/planning-tasks", json=self.request_body(**extra))

    def action(self, action, *, after_job=None, operator=False, **payload):
        path = f"/api/v1/tasks/{self.task_id}/{action}"
        if after_job:
            path += f"?after_job={after_job}"
        headers = {"Authorization": f"Bearer {APPROVER}"} if operator else None
        return self.client.post(path, headers=headers, json={"request_id": str(uuid4()), **payload})

    def stage(self, action, *, expected="succeeded", wait_seconds=90, **payload):
        response = self.action(action, **payload)
        self.assertEqual(response.status_code, 202, response.text)
        job_id = response.json()["job_id"]
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/v1/jobs/{job_id}").json()
            if job["status"] not in {"queued", "running"}:
                self.assertEqual(job["status"], expected, job)
                return job
            time.sleep(0.04)
        self.fail(f"Job {job_id} did not finish: {job}")

    def task(self):
        return self.client.get(f"/api/v1/tasks/{self.task_id}").json()

    def assert_commit_subject(self, repo, commit, subject, *, round_number=None):
        message = git(repo, "show", "-s", "--format=%s%n%b", commit).splitlines()
        expected = [subject, f"Unity-Task: {self.task_id}"]
        if round_number is not None:
            expected.append(f"Implementation-Round: {round_number}")
        self.assertEqual(message, expected)

    def test_lite_can_reproduce_a_playmode_failure_and_keep_the_verified_case_during_rework(self):
        tests = self.project / "Assets/TddTests"
        tests.mkdir(parents=True)
        (tests / "PlayTests.asmdef").write_text('{"name":"PlayTests","optionalUnityReferences":["TestAssemblies"]}')
        (tests / "PlayTests.asmdef.meta").write_text("guid: " + "a" * 32 + "\n")
        tests.with_suffix(".meta").write_text("guid: " + "b" * 32 + "\n")
        git(self.project, "add", "Assets")
        git(self.project, "commit", "-m", "Declare the PlayMode test assembly")
        git(self.project, "push", "origin", "main")
        scope = {"assembly": "PlayTests", "fixtures": ["Game.UnitTests"]}
        case = "Game.UnitTests.Runs"
        selection = {"playmode": [scope]}
        design = {**self.agent.design_lite(None, None), "test_before_implementation": True,
                  "test_selection": {"editmode": [], **selection}}

        def write_reproduction(ctx, prompt):
            self.assertEqual((self.project / "hello.txt").read_text().strip(), "old")
            (tests / "GreetingTest.cs").write_text("new artwork greeting\n")
            (tests / "GreetingTest.cs.meta").write_text("guid: " + "c" * 32 + "\n")
            return {"success": True, "cases": [{"mode": "playmode", "assembly": "PlayTests",
                    "fixture": "Game.UnitTests", "name": case, "expected_message": "Expected updated greeting"}]}

        implement = self.agent.execute

        def implement_after_red(ctx, prompt, **options):
            self.assertEqual((self.project / "hello.txt").read_text().strip(), "old")
            evidence = json.loads(prompt.rsplit("\n\n", 1)[1])["verified_red"]["runs"][0]
            self.assertEqual(evidence["expected_failures"], [case])
            self.assertEqual(evidence["failed_tests"][0]["message"], "Expected updated greeting")
            return implement(ctx, prompt, **options)

        self.task_id = self.create().json()["task_id"]
        self.stage("prepare")
        with patch.object(self.agent, "design_lite", return_value=design):
            self.stage("plan", feedback="")
        planned = self.task()
        self.assertTrue(planned["planning"]["test_before_implementation"])
        self.stage("accept-plan", slot_id=planned["slot_id"], base_commit=planned["base_commit"],
                   plan_digest=planned["planning"]["plan_digest"])

        with patch.object(self.agent, "prepare_tdd_tests", create=True, side_effect=write_reproduction) as prepare, \
             patch.object(self.agent, "execute", side_effect=implement_after_red):
            job = self.stage("run")
        prepare.assert_called_once()
        checked = self.task()
        self.assertEqual(checked["test_selection"], selection)
        red = checked["tdd_red"]["runs"][0]
        green = checked["test_report"]["playmode"]["runs"][0]
        self.assertEqual((red["failed"], green["passed"]), (1, 1))
        self.assertEqual(red["scope"], green["scope"])
        self.assertEqual(checked["verification"]["test_job_id"], job["job_id"])

        def rework_implementation(ctx, prompt, **options):
            (self.project / "follow-up.txt").write_text("Address the review without changing the behavior.\n")
            return {"success": True, "summary": "Addressed feedback"}

        review = self.stage("review", expected="failed")
        with patch.object(self.agent, "execute", side_effect=rework_implementation):
            self.stage("rework", after_job=review["job_id"], workflow_run_id="run-lite", implementation_attempt=1,
                       feedback="Address the review without changing the behavior")
        self.stage("run")
        reworked = self.task()
        self.assertEqual(reworked["tdd_red"], checked["tdd_red"])
        self.assertEqual(reworked["test_report"]["playmode"]["runs"][0]["passed"], 1)

    def prepare_fixture_correction(self, corrected="corrected greeting", *, bug=False, plan_status="succeeded",
                                   fixture="Game.UnitTests"):
        tests = self.project / "Assets/TddTests"
        tests.mkdir(parents=True)
        (tests / "PlayTests.asmdef").write_text('{"name":"PlayTests","optionalUnityReferences":["TestAssemblies"]}')
        (tests / "PlayTests.asmdef.meta").write_text("guid: " + "a" * 32 + "\n")
        tests.with_suffix(".meta").write_text("guid: " + "b" * 32 + "\n")
        git(self.project, "add", "Assets")
        git(self.project, "commit", "-m", "Declare the PlayMode test assembly")
        git(self.project, "push", "origin", "main")
        scope = {"assembly": "PlayTests", "fixtures": [fixture]}
        case = "Game.UnitTests.Runs"
        selection = {"playmode": [scope]}
        design = {**self.agent.design_lite(None, None), "test_before_implementation": True,
                  "test_selection": {"editmode": [], **selection}}

        def write_reproduction(ctx, prompt):
            self.assertEqual((self.project / "hello.txt").read_text().strip(), "old")
            (tests / "GreetingTest.cs").write_text("new artwork greeting\n")
            (tests / "GreetingTest.cs.meta").write_text("guid: " + "c" * 32 + "\n")
            return {"success": True, "cases": [{"mode": "playmode", "assembly": "PlayTests",
                    "fixture": "Game.UnitTests", "name": case, "expected_message": "Expected updated greeting"}]}

        def implement_then_correct_fixture(ctx, prompt, **options):
            repair = "previous_failure" in json.loads(prompt.rsplit("\n\n", 1)[1])
            (self.project / "hello.txt").write_text("corrected greeting\n")
            if repair:
                (tests / "GreetingTest.cs").write_text(corrected + "\n")
            return {"success": True, "summary": "Update greeting"}

        request = BUG_LITE if bug else {}
        if bug:
            design["reproduction"] = {
                "method": "test", "expected": "A new greeting plays", "actual": "The old greeting plays",
                "steps": ["Play the greeting scene"], "hypothesis": "Playback selects the old string",
                "evidence": "Current playback uses the original string",
            }
        admission = self.create(**request)
        self.assertEqual(admission.status_code, 202, admission.text)
        self.task_id = admission.json()["task_id"]
        self.stage("prepare")
        with patch.object(self.agent, "design_lite", return_value=design):
            plan_job = self.stage("plan", feedback="", expected=plan_status)
        if plan_status != "succeeded":
            return plan_job
        planned = self.task()
        self.stage("accept-plan", slot_id=planned["slot_id"], base_commit=planned["base_commit"],
                   plan_digest=planned["planning"]["plan_digest"])
        self.enterContext(patch.object(self.agent, "prepare_tdd_tests", create=True, side_effect=write_reproduction))
        self.enterContext(patch.object(self.agent, "execute", side_effect=implement_then_correct_fixture))
        return case

    def test_lite_delivers_with_a_baseline_failure_rechecked_on_new_target(self):
        unrelated = self.project / "keyboard-regression.txt"
        unrelated.write_text("Expected MoveInput, was Completed\n")
        git(self.project, "add", unrelated.name)
        git(self.project, "commit", "-m", "Reproduce existing keyboard failure")
        git(self.project, "push", "origin", "main")
        target = self.prepare_fixture_correction()
        self.stage("run")
        task = self.task()
        planned = task["planning"]["test_baseline"]
        self.assertEqual(planned["commit"], task["prepared_commit"])
        self.assertEqual(task["tdd_red"]["runs"][0]["expected_failures"], [target])
        green = task["test_report"]["playmode"]
        self.assertEqual(green["status"], "passed_with_baseline_failures")
        self.assertEqual(green["runs"][0]["known_baseline_failures"][0]["name"], "Game.UnitTests.Keyboard")
        with patch.object(self.agent, "execute", return_value={"verdict": "pass", "summary": "Independent keyboard test",
                                                               "issues": [], "reviewed_files": [], "session_id": "review"}):
            self.stage("review")

        other = self.root / "concurrent"
        git(self.root, "clone", str(self.remote), str(other))
        git(other, "config", "user.name", "Concurrent change")
        git(other, "config", "user.email", "concurrent@example.test")
        (other / "target-only.txt").write_text("Target advanced\n")
        git(other, "add", "target-only.txt")
        git(other, "commit", "-m", "Advance target")
        git(other, "push", "origin", "main")
        new_target = git(other, "rev-parse", "HEAD")
        (self.root / "expected-merge-test-head").write_text(new_target)
        proof = sign_approval({**claims_for(self.task()), "workflow_id": WORKFLOW, "delivery_mode": "direct-merge"},
                              self.key, time.time())
        self.stage("workflow-deliver", approval=proof)
        delivery = self.task()["delivery"]
        self.assertEqual(delivery["base_sha"], new_target)
        self.assertEqual(delivery["verification"]["runs"][0]["baseline_commit"], new_target)
        self.assertEqual(delivery["verification"]["runs"][0]["known_baseline_failures"][0]["name"], "Game.UnitTests.Keyboard")
        self.assertEqual(git(self.remote, "show", "main:hello.txt"), "corrected greeting")

    def test_bug_lite_plan_rejects_an_unrunnable_fixture(self):
        job = self.prepare_fixture_correction(bug=True, plan_status="failed", fixture="Game.MissingFixture")
        self.assertEqual(job["failure_kind"], "plan_evidence_invalid")
        self.assertTrue(self.task()["lease"])

    def test_bug_lite_revalidates_the_same_cases_after_fixture_correction(self):
        case = self.prepare_fixture_correction(bug=True)
        self.stage("run")
        checked = self.task()
        red = checked["tdd_red"]
        self.assertEqual(red["runs"][0]["expected_failures"], [case])
        self.assertEqual(red["previous_runs"][0]["expected_failures"], [case])
        self.assertEqual(checked["test_report"]["playmode"]["runs"][0]["passed"], 1)

    def test_bug_lite_stops_after_three_verified_failed_repairs(self):
        self.prepare_fixture_correction(bug=True)
        attempts = []

        def implement_wrong_greeting(ctx, prompt, **options):
            attempts.append(len(attempts) + 1)
            (self.project / "hello.txt").write_text(f"Wrong greeting {attempts[-1]}\n")
            return {"success": True, "summary": "Attempted greeting repair"}

        with patch.object(self.agent, "execute", side_effect=implement_wrong_greeting):
            failure = self.stage("run", expected="failed")
        self.assertEqual(failure["failure_kind"], "bug_investigation_required")
        self.assertEqual(attempts, [1, 2, 3])
        self.assertEqual(len(set(self.task()["bug_failed_candidates"])), 3)
        self.assertEqual(self.action("run").status_code, 409)

    def corrected_red(self, unity, options):
        test = unity.settings.project / "Assets/TddTests/GreetingTest.cs"
        return options.get("expected_failures") and test.read_text().strip() == "corrected greeting"

    def test_lite_revalidates_fixture_edits_in_the_first_implementation(self):
        case = self.prepare_fixture_correction()
        source = self.project / "Assets/TddTests/GreetingTest.cs"

        def migrate_fixture(ctx, prompt, **options):
            self.assertNotIn("previous_failure", json.loads(prompt.rsplit("\n\n", 1)[1]))
            (self.project / "hello.txt").write_text("corrected greeting\n")
            source.write_text("corrected greeting\n")
            return {"success": True, "summary": "Migrate behavior and fixture together"}

        with patch.object(self.agent, "execute", side_effect=migrate_fixture) as agent:
            job = self.stage("run")
        self.assertEqual(agent.call_count, 1)
        task = self.task()
        self.assertEqual(task["tdd_red"]["runs"][0]["expected_failures"], [case])
        self.assertEqual(task["test_report"]["playmode"]["runs"][0]["passed"], 1)
        self.assertEqual(task["verification"]["test_job_id"], job["job_id"])

    def test_lite_repairs_a_candidate_fixture_that_cannot_compile_on_the_baseline(self):
        from unity_executor import UnityExecutor

        case = self.prepare_fixture_correction()
        source = self.project / "Assets/TddTests/GreetingTest.cs"
        extra = self.project / "Assets/TddTests/CandidateCoverage.cs"
        run = UnityExecutor.run
        probes = []

        def migrate_fixture(ctx, prompt, **options):
            failure = json.loads(prompt.rsplit("\n\n", 1)[1]).get("previous_failure")
            candidate = self.project / "hello.txt"
            if failure:
                self.assertEqual(failure["kind"], "tdd_red_revalidation_failed")
                self.assertEqual(candidate.read_text(), "corrected greeting\n")
                self.assertIn("Missing candidate API", failure["message"])
            candidate.write_text("corrected greeting\n")
            source.write_text("corrected greeting\n" if failure else "new API only\n")
            extra.write_text("coverage that requires the new API\n")
            extra.with_suffix(".cs.meta").write_text("guid: " + "e" * 32 + "\n")
            return {"success": True, "summary": "Migrate behavior and fixture together", "test_selection": {
                "playmode": [{"assembly": "PlayTests", "fixtures": ["Game.UnitTests", "Game.CandidateCoverage"]}],
            }}

        def run_unity(unity, ctx, mode, **options):
            if options.get("expected_failures"):
                self.assertFalse(extra.exists())
                probes.append(source.read_text().strip())
                if probes[-1] == "new API only":
                    raise StageError("compile_failed", "Missing candidate API")
            if options.get("required_passes"):
                self.assertTrue(extra.exists())
            return run(unity, ctx, mode, **options)

        with (patch.object(self.agent, "execute", side_effect=migrate_fixture),
              patch.object(UnityExecutor, "run", run_unity)):
            job = self.stage("run")
        task = self.task()
        self.assertEqual(probes, ["new artwork greeting", "new API only", "corrected greeting"])
        self.assertEqual(task["retry_count"], 1)
        self.assertEqual(task["tdd_red"]["runs"][0]["expected_failures"], [case])
        green = task["test_report"]["playmode"]["runs"][0]
        self.assertEqual(green["scope"]["fixtures"], ["Game.UnitTests", "Game.CandidateCoverage"])
        self.assertEqual(green["passed"], 2)
        self.assertEqual(task["verification"]["test_job_id"], job["job_id"])
        self.assertTrue(extra.is_file())

    def test_lite_retries_an_initial_implementation_rejected_by_an_old_worker(self):
        from unity_tdd import RED_SCOPE_CHANGED

        self.prepare_fixture_correction()
        source = self.project / "Assets/TddTests/GreetingTest.cs"

        def migrate_fixture(ctx, prompt, **options):
            (self.project / "hello.txt").write_text("corrected greeting\n")
            source.write_text("corrected greeting\n")
            return {"success": True, "summary": "Migrate behavior and fixture together"}

        with (patch.object(self.agent, "execute", side_effect=migrate_fixture),
              patch.object(DevelopmentWorker, "revalidate_lite_red",
                           side_effect=StageError("tdd_scope_invalid", RED_SCOPE_CHANGED))):
            failed = self.stage("run", expected="failed")
        self.assertEqual(failed["failure_kind"], "tdd_scope_invalid")
        self.assertEqual(self.task()["current_stage"], "implement")
        with patch.object(self.agent, "execute", side_effect=migrate_fixture):
            retry = self.stage("run", after_job=failed["job_id"])
        self.assertEqual(self.task()["verification"]["test_job_id"], retry["job_id"])

    def test_lite_reverifies_a_corrected_fixture_in_the_resident_project(self):
        from unity_executor import UnityExecutor

        asset = Path("Assets/Derived.anim")
        (self.project / asset.parent).mkdir()
        (self.project / asset).write_text("frozen animation\n")
        meta = asset.with_suffix(".anim.meta")
        (self.project / meta).write_text("guid: " + "d" * 32 + "\n")
        git(self.project, "add", "--", str(asset), str(meta))
        git(self.project, "commit", "-m", "Add checked-in animation")
        git(self.project, "push", "origin", "main")
        case = self.prepare_fixture_correction()
        run = UnityExecutor.run
        red_results = []
        red_projects = []
        worktree_counts = []

        def simulate_first_import(unity, ctx, mode, **options):
            result = run(unity, ctx, mode, **options)
            if self.corrected_red(unity, options):
                project = unity.settings.project
                imported = project / asset
                self.assertEqual(imported.read_text(), "frozen animation\n")
                self.assertEqual((project / "hello.txt").read_text().strip(), "old")
                if not red_results:
                    imported.write_text("reimported animation\n")
                red_projects.append(project)
                worktree_counts.append(len(git(self.project, "worktree", "list").splitlines()))
                red_results.append(result["test_results"])
            return result

        with patch.object(UnityExecutor, "run", simulate_first_import):
            job = self.stage("run")
        self.assertEqual(red_projects, [self.project, self.project])
        self.assertEqual(worktree_counts, [1, 1])
        self.assertEqual((self.project / "Library/cache").read_text(), "keep")
        self.assertEqual((self.project / asset).read_text(), "frozen animation\n")
        checked = self.task()
        red = checked["tdd_red"]
        self.assertEqual(red["runs"][0]["expected_failures"], [case])
        self.assertEqual(red["runs"][0]["import_warmup"]["test_results"], red_results[0])
        self.assertEqual(red["runs"][0]["test_results"], red_results[1])
        self.assertEqual(git(self.project, "show", f"{red['test_tree']}:hello.txt"), "old")
        self.assertEqual(git(self.project, "show", f"{red['test_tree']}:Assets/TddTests/GreetingTest.cs"),
                         "corrected greeting")
        self.assertEqual(checked["verification"]["test_job_id"], job["job_id"])
        self.assertEqual(checked["test_report"]["playmode"]["runs"][0]["passed"], 1)
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_lite_resumes_an_existing_failed_red_scope_job(self):
        case = self.prepare_fixture_correction()
        from unity_tdd import RED_SCOPE_CHANGED

        with patch.object(DevelopmentWorker, "revalidate_lite_red",
                          side_effect=StageError("tdd_scope_invalid", RED_SCOPE_CHANGED)):
            failed = self.stage("run", expected="failed")
        self.assertEqual(failed["failure_kind"], "tdd_scope_invalid")
        self.assertEqual(self.task()["current_stage"], "fix")
        shortcut = self.action("fix", after_job=failed["job_id"])
        self.assertEqual(shortcut.status_code, 409, shortcut.text)
        with patch.object(self.agent, "execute", side_effect=AssertionError("Candidate is already implemented")):
            retry = self.stage("run", after_job=failed["job_id"])
        checked = self.task()
        self.assertEqual(checked["retry_count"], 1)
        self.assertEqual(checked["verification"]["test_job_id"], retry["job_id"])
        self.assertEqual(checked["tdd_red"]["runs"][0]["expected_failures"], [case])
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_lite_resumes_a_review_rework_that_corrected_an_approved_fixture(self):
        from unity_tdd import RED_SCOPE_CHANGED

        review_agent = self.agent.execute
        case = self.prepare_fixture_correction()
        self.stage("run")
        prior = self.task()
        with patch.object(self.agent, "execute", side_effect=review_agent):
            review = self.stage("review", expected="failed")

        def address_review(ctx, prompt, **options):
            (self.project / "hello.txt").write_text("reviewed greeting\n")
            (self.project / "Assets/TddTests/GreetingTest.cs").write_text("reviewed greeting\n")
            return {"success": True, "summary": "Address review and improve the fixture"}

        rework = {"workflow_run_id": "run-lite", "implementation_attempt": 1, "feedback": "Correct the fixture"}
        with (patch.object(self.agent, "execute", side_effect=address_review),
              patch.object(DevelopmentWorker, "revalidate_lite_red",
                           side_effect=StageError("tdd_scope_invalid", RED_SCOPE_CHANGED))):
            failed = self.stage("rework", after_job=review["job_id"], expected="failed", **rework)
        self.assertEqual(failed["failure_kind"], "tdd_scope_invalid")
        with patch.object(self.agent, "execute", side_effect=AssertionError("Review edits are already present")):
            resumed = self.stage("rework", after_job=failed["job_id"], **rework)
            green = self.stage("run", after_job=resumed["job_id"])
        recovered = self.task()
        self.assertEqual(recovered["implementation_attempt"], 1)
        self.assertEqual(recovered["tdd_red"]["previous_test_tree"], prior["tdd_red"]["test_tree"])
        self.assertEqual(recovered["tdd_red"]["runs"][0]["expected_failures"], [case])
        self.assertEqual(recovered["verification"]["test_job_id"], green["job_id"])
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_red_cancellation_restores_the_uncommitted_candidate(self):
        from unity_executor import UnityExecutor

        retired = self.project / "retired.txt"
        retired.write_text("retired\n")
        (self.project / ".gitattributes").write_text("hello.txt text eol=lf\n")
        git(self.project, "add", "retired.txt", ".gitattributes")
        git(self.project, "commit", "-m", "Track the original file and its line ending policy")
        git(self.project, "push", "origin", "main")
        self.prepare_fixture_correction()
        run = UnityExecutor.run
        candidate = self.project / "hello.txt"
        added = self.project / "added.txt"
        raw_candidate = b"corrected greeting\r\n"
        execute = self.agent.execute.side_effect

        def keep_candidate_line_endings(ctx, prompt, **options):
            result = execute(ctx, prompt, **options)
            if "previous_failure" in json.loads(prompt.rsplit("\n\n", 1)[1]):
                candidate.write_bytes(raw_candidate)
                added.write_text("candidate-only\n")
                retired.unlink()
            return result

        def stop_red(unity, ctx, mode, **options):
            if self.corrected_red(unity, options):
                self.assertEqual(unity.settings.project, self.project)
                self.assertTrue(retired.is_file())
                self.assertFalse(added.exists())
                ctx.cancel.set()
                raise StageError("cancelled", "Cancellation requested")
            return run(unity, ctx, mode, **options)

        with (patch.object(UnityExecutor, "run", stop_red),
              patch.object(self.agent, "execute", side_effect=keep_candidate_line_endings)):
            self.stage("run", expected="cancelled")
        self.assertEqual(candidate.read_bytes(), raw_candidate)
        self.assertEqual(added.read_text(), "candidate-only\n")
        self.assertFalse(retired.exists())
        self.assertEqual((self.project / "Library/cache").read_text(), "keep")
        self.assertFalse(self.task().get("red_candidate_restore"))
        self.assertFalse(self.task().get("verification"))

    def test_red_candidate_is_restored_after_process_recovery(self):
        from unity_executor import UnityExecutor

        self.prepare_fixture_correction()
        run = UnityExecutor.run

        def unknown_process_exit(unity, ctx, mode, **options):
            if self.corrected_red(unity, options):
                raise StageError("recovery_required", "Could not verify that the process tree stopped")
            return run(unity, ctx, mode, **options)

        with patch.object(UnityExecutor, "run", unknown_process_exit):
            job = self.stage("run", expected="recovery_required")
        self.assertEqual(job["failure_kind"], "recovery_required")
        checked = self.task()
        self.assertTrue(checked["lease"])
        self.assertTrue(checked.get("red_candidate_restore"))
        self.assertIsNone(checked["verification"])
        self.assertEqual((self.project / "hello.txt").read_text().strip(), "old")

        self.restart_worker()
        restored = self.task()
        for key in ("task_id", "task_branch", "slot_id", "lease", "tdd_red", "red_candidate_restore"):
            self.assertEqual(restored[key], checked[key])
        self.stage("recover", operator=True, confirmed_stopped=True, note="Editor stopped")
        self.assertEqual((self.project / "hello.txt").read_text().strip(), "corrected greeting")
        self.assertFalse(self.task().get("red_candidate_restore"))
        self.assertEqual((self.project / "Library/cache").read_text(), "keep")
        self.stage("run")

    def test_lite_keeps_the_original_proof_if_the_revised_fixture_does_not_fail_on_base(self):
        self.prepare_fixture_correction(corrected="old")
        job = self.stage("run", expected="failed")
        self.assertEqual(job["failure_kind"], "tdd_red_revalidation_failed")
        checked = self.task()
        self.assertIsNone(checked["verification"])
        self.assertEqual(git(self.project, "show", f"{checked['tdd_red']['test_tree']}:Assets/TddTests/GreetingTest.cs"),
                         "new artwork greeting")
        self.assertEqual((self.project / "Assets/TddTests/GreetingTest.cs").read_text(), "old\n")
        self.assertEqual(len(git(self.project, "worktree", "list").splitlines()), 1)

    def test_development_and_rework_can_change_test_assemblies_and_verify_the_final_scope(self):
        (self.project / "retired.txt").write_text("Original source notes\n")
        git(self.project, "add", "retired.txt")
        git(self.project, "commit", "-m", "Track the note to move")
        git(self.project, "push", "origin", "main")
        self.task_id = self.create().json()["task_id"]
        self.stage("prepare")
        self.stage("plan", feedback="")
        planned = self.task()
        self.stage("accept-plan", slot_id=planned["slot_id"], base_commit=planned["base_commit"],
                   plan_digest=planned["planning"]["plan_digest"])
        execute = self.agent.execute

        def edit_project(ctx, prompt, **options):
            result = execute(ctx, prompt, **options)
            if options.get("review"):
                briefing = json.loads(prompt.rsplit("\n\n", 1)[1])
                changes = {row["path"]: row["status"] for row in briefing["changed_files"]}
                self.assertEqual({"retired.txt": changes["retired.txt"], "replacement.txt": changes["replacement.txt"]},
                                 {"retired.txt": "D", "replacement.txt": "A"})
                self.assertIn("-Original source notes", briefing["diff"])
                self.assertIn("+Original source notes", briefing["diff"])
                self.assertIn("Adding, deleting, moving", prompt)
                return result
            project = ctx.settings.project
            tests = project / "Assets/FeatureTests"
            tests.mkdir(parents=True, exist_ok=True)
            attempt = ctx.task["implementation_attempt"]
            if not attempt:
                (project / "retired.txt").rename(project / "replacement.txt")
            assembly = f"Feature.Tests{attempt}"
            (project / "Assets/FeatureTests.meta").write_text("guid: " + "a" * 32 + "\n")
            (tests / "Tests.asmdef").write_text(json.dumps({
                "name": assembly, "references": ["Unity.Animation.Rigging"],
            }))
            (tests / "Tests.asmdef.meta").write_text("guid: " + "b" * 32 + "\n")
            (tests / "Example.cs").write_text(f"// Fixture version {attempt}\n")
            (tests / "Example.cs.meta").write_text("guid: " + "c" * 32 + "\n")
            return {**result, "test_selection": {
                "editmode": [], "playmode": [{"assembly": assembly, "fixtures": ["Game.UnitTests"]}],
            }}

        adopt = GitWorkspace.adopt_checkpoint

        def interrupt_adoption(workspace, ctx, task, commit):
            adopt(workspace, ctx, task, commit)
            raise StageError("git_failed", "Interrupted after moving local HEAD")

        with patch.object(self.agent, "execute", side_effect=edit_project):
            with patch.object(GitWorkspace, "adopt_checkpoint", autospec=True, side_effect=interrupt_adoption):
                interrupted = self.stage("run", expected="failed")
            self.assertEqual(interrupted["failure_kind"], "git_failed")
            published = self.task()["compile_checkpoint"]["commit_sha"]
            self.assertEqual(git(self.project, "rev-parse", "HEAD"), published)
            self.stage("run")
            checked = self.task()
            self.assertIsNone(checked.get("tdd_red"))
            self.assertEqual(checked["test_report"]["playmode"]["runs"][0]["scope"]["assembly"], "Feature.Tests0")
            self.assertEqual(checked["verification"]["revision"], checked["revision"])
            first = checked["verification"]["checkout"]["commit_sha"]
            self.assertEqual(first, published)
            self.assert_commit_subject(self.remote, first, "实现：更新美术说明中的问候语", round_number=1)
            self.assertEqual(git(self.project, "rev-parse", "HEAD"), first)
            self.assertEqual(git(self.project, "status", "--porcelain=v1"), "")
            review = self.stage("review", expected="failed")
            self.stage("rework", after_job=review["job_id"], workflow_run_id="run-lite",
                       implementation_attempt=1, feedback="Update the test as well as the implementation")
            self.stage("run")
            self.stage("review")

        checked = self.task()
        self.assertEqual(checked["test_report"]["playmode"]["runs"][0]["scope"]["assembly"], "Feature.Tests1")
        checkout = checked["verification"]["checkout"]
        self.assertEqual(checked["working_commit"], checkout["commit_sha"])
        self.assertEqual(git(self.project, "rev-parse", "HEAD"), checkout["commit_sha"])
        self.assertEqual(git(self.remote, "rev-parse", checkout["branch"]), checkout["commit_sha"])
        self.assertEqual(git(self.project, "rev-parse", "HEAD^"), first)
        self.assertEqual(git(self.project, "status", "--porcelain=v1"), "")
        author = self.root / "author"
        git(self.root, "clone", str(self.remote), str(author))
        (author / "concurrent.txt").write_text("Unrelated target change\n")
        git(author, "add", "concurrent.txt")
        git(author, "commit", "-m", "Advance main concurrently")
        git(author, "push", "origin", "main")
        claims = {**claims_for(checked), "delivery_mode": "direct-merge", "workflow_id": WORKFLOW}
        self.stage("workflow-deliver", wait_seconds=180, approval=sign_approval(claims, self.key, time.time()))
        self.assertEqual(self.task()["delivery"]["verification"]["runs"][0]["scope"]["assembly"], "Feature.Tests1")

    def test_lite_prepare_freezes_readable_branch_before_checkout(self):
        requirement = "连续创作时保留 WorkWindow 创作面板"
        self.task_id = self.create(requirement=requirement).json()["task_id"]

        job = self.stage("prepare")

        branch = "ai/task-keep-workwindow-creation-panel-" + self.task_id.replace("-", "")
        self.assertEqual(job["stage_result"]["task_branch"], branch)
        self.assertEqual(self.task()["task_branch"], branch)
        self.assertEqual(git(self.project, "branch", "--show-current"), branch)
        self.assertEqual(self.agent.naming_inputs, [requirement])

    def test_prepare_returns_a_clean_slot_after_unity_reserializes_splash_setting(self):
        settings = self.project / "ProjectSettings/ProjectSettings.asset"
        baseline = b"%YAML 1.1\nPlayerSettings:\n  m_ShowUnitySplashScreen: 0\n  m_ShowUnitySplashLogo: 1\n"
        settings.write_bytes(baseline)
        git(self.project, "add", "ProjectSettings")
        git(self.project, "commit", "-m", "Track Unity player settings")
        git(self.project, "push", "origin", "main")
        self.task_id = self.create().json()["task_id"]

        run_fixture_tool = FixtureRunner.run

        def run_with_splash_rewrite(runner, argv, cwd, prefix, **kwargs):
            result = run_fixture_tool(runner, argv, cwd, prefix, **kwargs)
            if argv[0] == sys.executable and "-batchmode" in argv:
                settings.write_bytes(settings.read_bytes().replace(b"m_ShowUnitySplashScreen: 0",
                                                                   b"m_ShowUnitySplashScreen: 1"))
            return result

        with patch.object(FixtureRunner, "run", run_with_splash_rewrite):
            self.stage("prepare")

        self.assertEqual(settings.read_bytes(), baseline)
        self.stage("cancel")
        release = self.stage("release", after_job=self.task()["job_id"])
        self.assertTrue(release["stage_result"]["released"])
        self.assertFalse(self.task()["lease"])

    def add_art_without_meta(self, *, merged_with_code=False):
        if merged_with_code:
            established = self.project / "Assets/Existing.png"
            established.parent.mkdir(parents=True, exist_ok=True)
            established.write_bytes(b"existing art")
            established.with_suffix(".png.meta").write_text("guid: " + "c" * 32 + "\n", encoding="utf-8")
            git(self.project, "add", "Assets")
            git(self.project, "commit", "-m", "Track an existing texture")
            git(self.project, "switch", "-c", "art-topic")
            established.write_bytes(b"updated art")
        image = self.project / "Assets/Icons/New.png"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"fixture image")
        git(self.project, "add", "Assets")
        git(self.project, "commit", "-m", "Add an icon without metadata")
        if merged_with_code:
            (self.project / "feature.cs").write_text("// Unrelated code in the same merge\n", encoding="utf-8")
            git(self.project, "add", "feature.cs")
            git(self.project, "commit", "-m", "Add unrelated code")
            git(self.project, "switch", "main")
            git(self.project, "merge", "--no-ff", "--no-edit", "art-topic")
        git(self.project, "push", "origin", "main")
        self.task_id = self.create().json()["task_id"]
        return {"Assets/Icons.meta": "a" * 32, "Assets/Icons/New.png.meta": "b" * 32}

    def test_prepare_imports_new_art_metadata_and_compiles_the_captured_tree(self):
        expected = self.add_art_without_meta(merged_with_code=True)
        base = git(self.remote, "rev-parse", "main")
        compiled = []
        run_tool = FixtureRunner.run

        def import_art(runner, argv, cwd, prefix, **kwargs):
            result = run_tool(runner, argv, cwd, prefix, **kwargs)
            if "-batchmode" in argv:
                compiled.append({name for name in expected if (self.project / name).exists()})
                for name, guid in expected.items():
                    path = self.project / name
                    if not path.exists():
                        path.write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")
            return result

        with patch.object(FixtureRunner, "run", import_art):
            self.stage("prepare")

        task = self.task()
        self.assertEqual(compiled, [set(), set(expected)])
        self.assertEqual(task["baseline"]["generated_meta_paths"], sorted(expected))
        self.assertEqual(task["baseline"]["repaired_paths"], sorted(expected))
        self.assertEqual(git(self.project, "diff", "--name-only", base, task["prepared_commit"]).splitlines(), sorted(expected))
        self.assertEqual(git(self.remote, "rev-parse", "main"), base)

    def test_prepare_does_not_commit_unexpected_unity_changes_alongside_generated_metadata(self):
        expected = self.add_art_without_meta()
        base = git(self.remote, "rev-parse", "main")
        run_tool = FixtureRunner.run

        def import_with_extra_edit(runner, argv, cwd, prefix, **kwargs):
            result = run_tool(runner, argv, cwd, prefix, **kwargs)
            if "-batchmode" in argv:
                for name, guid in expected.items():
                    (self.project / name).write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")
                (self.project / "hello.txt").write_text("Unrelated change\n", encoding="utf-8")
            return result

        with patch.object(FixtureRunner, "run", import_with_extra_edit):
            failure = self.stage("prepare", expected="failed")

        self.assertEqual(failure["failure_kind"], "unity_changed")
        self.assertEqual(failure["stage_result"]["unexpected_paths"], ["hello.txt"])
        self.assertEqual((self.project / "hello.txt").read_text(), "Unrelated change\n")
        self.assertEqual(git(self.project, "rev-parse", "HEAD"), base)

    def test_prepare_reuses_metadata_after_unity_stops_during_the_first_import(self):
        expected = self.add_art_without_meta()
        run_tool = FixtureRunner.run
        batches = []
        first_meta = self.project / "Assets/Icons.meta"

        def interrupt_first_import(runner, argv, cwd, prefix, **kwargs):
            result = run_tool(runner, argv, cwd, prefix, **kwargs)
            if "-batchmode" in argv:
                batches.append(argv)
                for name, guid in expected.items():
                    path = self.project / name
                    if not path.exists() and (len(batches) != 1 or path == first_meta):
                        path.write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")
                if len(batches) == 1:
                    raise StageError("timeout", "Unity stopped after creating metadata")
            return result

        with patch.object(FixtureRunner, "run", interrupt_first_import):
            self.assertEqual(self.stage("prepare", expected="failed")["failure_kind"], "timeout")
            observed = first_meta.read_bytes()
            first_meta.write_text("guid: " + "c" * 32 + "\n", encoding="utf-8")
            self.assertEqual(self.stage("prepare", expected="failed")["failure_kind"], "dirty_workspace")
            first_meta.write_bytes(observed)
            self.stage("prepare")

        self.assertEqual(len(batches), 3)
        self.assertEqual(self.task()["baseline"]["generated_meta_paths"], sorted(expected))

    def test_lite_prepare_uses_readable_ascii_heading_without_model_call(self):
        self.task_id = self.create(requirement="Fix menu focus").json()["task_id"]
        self.stage("prepare")

        self.assertEqual(self.task()["task_branch"], "ai/task-fix-menu-focus-" + self.task_id.replace("-", ""))
        self.assertEqual(self.agent.naming_inputs, [])

    def test_lite_prepare_preserves_legacy_task_branch(self):
        self.task_id = self.create(requirement="修复暂停菜单").json()["task_id"]
        store = self.client.app.state.worker.store
        with store.connect(write=True) as db:
            previous = store.task(db, self.task_id)
            previous.pop("flexible_development")
            previous["git_naming_version"] = 1
            store.save_task(db, previous)
        self.restart_worker()
        self.stage("prepare")
        self.assertEqual(self.task()["task_branch"], "ai/task-" + self.task_id.replace("-", ""))
        self.assertEqual(self.agent.naming_inputs, [])
        self.stage("cancel")
        self.stage("release")
        self.assertFalse(self.task()["lease"])

    def test_lite_prepare_falls_back_when_the_model_is_unavailable(self):
        self.task_id = self.create(requirement="修复暂停菜单").json()["task_id"]
        with patch.object(self.agent, "name_lite_task", side_effect=StageError("agent_failed", "Unavailable")):
            self.stage("prepare")
        self.assertEqual(self.task()["task_branch"], "ai/task-xiu-fu-zan-ting-cai-dan-" + self.task_id.replace("-", ""))

    def test_lite_prepare_redacts_recognized_credentials_and_uses_the_requirement_fallback(self):
        token = "ghp_" + "Q" * 36
        key_body = "synthetic-key-payload"
        requirement = ("修复暂停菜单\n备注 " + token + "\n-----BEGIN PRIVATE KEY-----\n"
                       + key_body + "\n-----END PRIVATE KEY-----")
        self.agent.naming_response = {"git_title": token, "git_slug": token}
        self.task_id = self.create(requirement=requirement).json()["task_id"]
        self.stage("prepare")

        prompt, = self.agent.naming_inputs
        self.assertTrue(token not in prompt)
        self.assertTrue(key_body not in prompt)
        task = self.task()
        self.assertEqual(task["git_naming"]["git_title"], "修复暂停菜单")
        self.assertEqual(task["task_branch"], "ai/task-xiu-fu-zan-ting-cai-dan-" + self.task_id.replace("-", ""))

    def test_lite_git_metadata_redacts_credentials_after_normalization(self):
        self.agent.naming_response = {"git_title": "修复菜单 " + TOKEN[:12] + "\u202e" + TOKEN[12:],
                                      "git_slug": TOKEN.upper()}
        self.task_id = self.create(requirement="修复暂停菜单").json()["task_id"]
        self.stage("prepare")
        task = self.task()
        branch = git(self.project, "branch", "--show-current")
        self.assertEqual(branch, task["git_naming"]["git_branch"])
        self.assertEqual(branch, task["task_branch"])
        self.assertNotIn(TOKEN.lower(), branch.lower())
        self.assertNotIn(TOKEN, task["git_naming"]["git_title"])

    def test_lite_prepare_does_not_create_a_branch_if_naming_is_cancelled(self):
        self.task_id = self.create(requirement="修复暂停菜单").json()["task_id"]
        with patch.object(self.agent, "name_lite_task", side_effect=StageError("cancelled", "Cancelled")):
            job = self.stage("prepare", expected="cancelled")
        self.assertEqual(job["failure_kind"], "cancelled")
        self.assertIsNone(self.task()["task_branch"])
        self.assertEqual(git(self.project, "branch", "--show-current"), "main")

    def test_prepare_retry_keeps_selected_base_after_hydration_failure(self):
        requirement = "连续创作时保留 WorkWindow 创作面板"
        created = self.create(requirement=requirement)
        self.task_id = created.json()["task_id"]
        base = git(self.remote, "rev-parse", "main")
        with patch.object(GitWorkspace, "hydrate_checkout", side_effect=StageError("git_failed", "interrupted")):
            self.assertEqual(self.stage("prepare", expected="failed")["failure_kind"], "git_failed")

        author = self.root / "author"
        git(self.root, "clone", str(self.remote), str(author))
        git(author, "commit", "--allow-empty", "-m", "Advance remote main")
        git(author, "push", "origin", "main")
        self.assertNotEqual(base, git(self.remote, "rev-parse", "main"))
        self.stage("prepare")
        self.assertEqual(self.task()["prepared_commit"], base)
        self.assertEqual(git(self.project, "rev-parse", "HEAD"), base)
        branch = "ai/task-keep-workwindow-creation-panel-" + self.task_id.replace("-", "")
        self.assertEqual(self.task()["task_branch"], branch)
        self.assertEqual(self.task()["prepare_assignment"]["task_branch"], branch)
        self.assertEqual(self.agent.naming_inputs, [requirement])

    def test_design_retry_after_interrupted_worktree_document_write(self):
        self.task_id = self.create().json()["task_id"]
        self.stage("prepare")
        write_bytes = Path.write_bytes

        def interrupt(path, data):
            if data.startswith(b"# Artwork notes"):
                write_bytes(path, data[:10])
                raise OSError("document write interrupted")
            return write_bytes(path, data)

        with patch.object(Path, "write_bytes", interrupt):
            self.stage("plan", feedback="", expected="failed")
        self.stage("plan", feedback="")
        plan = self.task()["planning"]
        for key in ("spec", "plan"):
            self.assertEqual((self.project / plan["documents"][key]["path"]).read_bytes(), plan[key].encode())

    def test_prepare_plan_candidate_and_approved_merge(self):
        asset = self.project / "Assets/Icon.png"
        asset.parent.mkdir()
        asset.write_bytes(b"same fixture image")
        meta = asset.with_suffix(".png.meta")
        meta_contents = b"fileFormatVersion: 2\nguid: " + b"a" * 32 + b"\n"
        meta.write_bytes(meta_contents)
        git(self.project, "add", "Assets")
        git(self.project, "commit", "-m", "Track asset identity")
        git(self.project, "rm", "Assets/Icon.png.meta")
        git(self.project, "commit", "-m", "Baseline metadata regression")
        git(self.project, "push", "origin", "main")
        base = git(self.remote, "rev-parse", "main")

        self.agent.naming_response = {"git_title": "更新问候语美术说明", "git_slug": "update-artwork-greeting-notes"}
        created = self.create(requirement="更新问候语美术说明")
        self.assertEqual(created.status_code, 202, created.text)
        self.task_id = created.json()["task_id"]
        self.assertEqual(self.action("plan", feedback="").status_code, 409)

        self.stage("prepare")
        prepared = self.task()
        self.assertEqual(prepared["base_commit"], base)
        self.assertGreater(len(prepared["baseline"]["repaired_paths"]), 0)
        self.assertEqual(git(self.project, "rev-parse", prepared["prepared_commit"] + "^"), base)
        self.assertEqual(meta.read_bytes(), meta_contents)
        self.assert_commit_subject(self.project, prepared["prepared_commit"], "基线：恢复 1 个 Unity .meta 文件")
        self.assertEqual(git(self.remote, "rev-parse", "main"), base)

        self.stage("plan", feedback="")
        plan = self.task()["planning"]
        documents = plan["documents"]
        plan_commit = documents["commit_sha"]
        self.assert_commit_subject(self.project, plan_commit, "设计：更新问候语美术说明")
        self.assertEqual(git(self.project, "rev-parse", plan_commit + "^"), prepared["prepared_commit"])
        for name in ("spec", "plan"):
            record = documents[name]
            self.assertEqual(hashlib.sha256(plan[name].encode()).hexdigest(), record["sha256"])
            self.assertEqual(git(self.project, "show", f"{plan_commit}:{record['path']}"), plan[name].strip())
        self.stage("accept-plan", slot_id=prepared["slot_id"], base_commit=base, plan_digest=plan["plan_digest"])
        self.stage("run")
        verified = self.task()
        source = verified["verification"]["checkout"]["commit_sha"]
        self.assertEqual(git(self.remote, "rev-parse", source + "^"), plan_commit)
        self.assert_commit_subject(self.remote, source, "实现：更新美术说明中的问候语", round_number=1)
        self.assertEqual(git(self.remote, "show", f"{source}:hello.txt"), "new artwork greeting")
        review = self.stage("review", expected="failed")
        self.assertEqual(review["failure_kind"], "review_changes")
        rework = {"workflow_run_id": "run-lite", "implementation_attempt": 1,
                  "feedback": "Review summary sent by the relay"}
        with patch.object(DevelopmentWorker, "report", side_effect=OSError("report interrupted")):
            interrupted = self.stage("rework", after_job=review["job_id"], expected="failed", **rework)
        self.assertEqual(interrupted["failure_kind"], "report_io_failed")
        self.stage("rework", after_job=interrupted["job_id"], **rework)
        self.assertEqual(len(self.agent.diagnostics), 1)
        self.assertIn("Item 14", self.agent.diagnostics[0]["review"]["issues"][-1]["description"])
        self.stage("run")
        self.stage("review")
        first_rework = self.task()["verification"]["checkout"]["commit_sha"]
        self.assertEqual(git(self.remote, "rev-parse", first_rework + "^"), source)
        self.assertEqual(git(self.remote, "show", first_rework + ":hello.txt"), "revised artwork greeting 1")
        self.assert_commit_subject(self.remote, first_rework, "返工：补充美术说明的修订措辞", round_number=2)
        self.stage("rework", workflow_run_id="run-lite", implementation_attempt=2,
                   feedback="Human approval: use the final artwork greeting.")
        self.assertEqual(self.agent.diagnostics[1]["feedback"], "Human approval: use the final artwork greeting.")
        self.assertNotIn("review", self.agent.diagnostics[1])
        self.stage("run")
        self.stage("review")
        self.assertEqual(self.task()["task_branch"], prepared["task_branch"])
        last_rework = self.task()["verification"]["checkout"]["commit_sha"]
        self.assertEqual(git(self.remote, "rev-parse", prepared["task_branch"]), last_rework)
        self.assertEqual(git(self.remote, "rev-parse", last_rework + "^"), first_rework)
        self.assert_commit_subject(self.remote, last_rework, "返工：采用最终版美术问候语", round_number=3)

        claims = {**claims_for(self.task()), "workflow_id": "game-feature", "delivery_mode": "direct-merge"}
        self.assertEqual(self.action("workflow-deliver", approval=sign_approval(
            claims, self.key, time.time())).status_code, 409)
        proof = sign_approval({**claims, "workflow_id": WORKFLOW}, self.key, time.time())
        self.stage("workflow-deliver", approval=proof)
        self.stage("release")
        self.assertFalse(self.task()["lease"])
        self.assertEqual(git(self.remote, "show", "main:hello.txt"), "revised artwork greeting 2")
        self.assertEqual(git(self.remote, "rev-parse", "main^2"), last_rework)
        self.assert_commit_subject(self.remote, "main", "合入：更新问候语美术说明")

    def prepare_manual_bug(self):
        admission = self.create(**BUG_LITE)
        self.assertEqual(admission.status_code, 202, admission.text)
        self.task_id = admission.json()["task_id"]
        self.stage("prepare")
        design = {**self.agent.design_lite(None, None), "reproduction": {
            "method": "manual", "expected": "The new greeting is visible", "actual": "The old greeting is visible",
            "steps": ["Inspect the greeting on the target display"], "hypothesis": "Display reads old data",
            "evidence": "On the approved display, the current greeting was old",
        }}
        with patch.object(self.agent, "design_lite", return_value=design):
            self.stage("plan", feedback="")
        planned = self.task()
        self.stage("accept-plan", slot_id=planned["slot_id"], base_commit=planned["base_commit"],
                   plan_digest=planned["planning"]["plan_digest"])
        self.stage("run")
        with patch.object(self.agent, "execute", return_value={
            "verdict": "pass", "summary": "Visual candidate reviewed", "issues": [],
            "reviewed_files": [], "session_id": "manual-bug-review",
        }):
            self.stage("review")

    def test_manual_bug_stops_after_three_reviewed_candidates_reproduce_the_defect(self):
        self.prepare_manual_bug()
        for attempt in (1, 2, 3):
            outcome = "failed" if attempt == 3 else "succeeded"
            job = self.stage("rework", expected=outcome, workflow_run_id="run-lite",
                             implementation_attempt=attempt, feedback="复测场景：旧设备显示问候语\n复测结果：仍复现")
            if attempt != 3:
                self.stage("run")
                self.stage("review")
        self.assertEqual(job["failure_kind"], "bug_investigation_required")
        self.assertEqual(len(set(self.task()["bug_failed_candidates"])), 3)
        self.assertTrue(self.task()["lease"])

    def test_manual_bug_changed_merge_tree_never_reaches_push(self):
        self.prepare_manual_bug()
        author = self.root / "author"
        git(self.root, "clone", "--branch", "main", str(self.remote), str(author))
        (author / "concurrent.txt").write_text("A newer main tree\n")
        git(author, "add", "concurrent.txt")
        git(author, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", "Advance main")
        git(author, "push", "origin", "main")
        target_before_merge = git(self.remote, "rev-parse", "refs/heads/main")
        claims = {**claims_for(self.task()), "workflow_id": BUG_LITE["workflow_id"], "delivery_mode": "direct-merge"}
        proof = sign_approval(claims, self.key, time.time())
        result = self.stage("workflow-deliver", approval=proof, expected="failed")
        self.assertEqual(result["failure_kind"], "manual_retest_required")
        self.assertEqual(git(self.remote, "rev-parse", "refs/heads/main"), target_before_merge)
        self.assertTrue(self.task()["lease"])

    def test_retired_creation_paths_reject_without_creating_tasks(self):
        old_request = {"request_id": str(uuid4()), "requirement": "Update greeting",
                       "plan": "Edit greeting", "acceptance_criteria": ["Updated"]}
        self.assertEqual(self.client.post("/jobs", json={"job_id": str(uuid4())}).status_code, 404)
        self.assertEqual(self.client.post("/api/v1/tasks", json=old_request).status_code, 404)
        for key in ("workflow_project_id", "workflow_id", "planning_profile", "workflow_mode",
                    "publish_checkpoints", "delivery_mode"):
            with self.subTest(missing=key):
                body = self.request_body()
                del body[key]
                self.assertEqual(self.client.post("/api/v1/planning-tasks", json=body).status_code, 422)
        for changes in ({"workflow_id": "other-feature-lite"}, {"planning_profile": "issue-fix"},
                        {"publish_checkpoints": False}, {"delivery_mode": "branch"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.create(**changes).status_code, 422)
        created = self.create()
        self.assertEqual(created.status_code, 202)
        task_id = created.json()["task_id"]
        self.assertEqual(self.client.post("/jobs", json={"job_id": task_id}).status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/tasks/{task_id}").json()["task_type"], "development")
        with self.client.app.state.worker.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)

    def test_retired_prepare_receipt_is_readable_without_accepting_stage_replay(self):
        worker = self.client.app.state.worker
        self.task_id, request_id = str(uuid4()), str(uuid4())
        task = worker.new_task(self.task_id, {"workflow_mode": "staged-feature"}, "development")
        job = worker.new_job(self.task_id, request_id, "prepare", {})
        job.update(status="succeeded")
        task.update(job_id=job["job_id"], current_stage="prepared")
        with worker.store.connect(write=True) as db:
            worker.store.save_task(db, task)
            worker.store.save_job(db, job)
        lookup = self.client.get(f"/api/v1/tasks/{self.task_id}/operations/{request_id}")
        self.assertEqual(lookup.json()["job"]["job_id"], job["job_id"])
        replay = self.client.post(f"/api/v1/tasks/{self.task_id}/prepare", json={"request_id": request_id})
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(self.task()["job_id"], job["job_id"])

    def test_history_exposes_redacted_smoke_log_through_versioned_api(self):
        worker = self.client.app.state.worker
        task_id = str(uuid4())
        with worker.store.connect(write=True) as db:
            task = worker.new_task(task_id, {}, "startup_smoke")
            job = worker.new_job(task_id, task_id, "smoke", {}, job_id=task_id)
            job.update(status="succeeded", exit_code=0)
            task.update(job_id=task_id, status="completed", log_path=f"{task_id}.log")
            worker.store.save_task(db, task)
            worker.store.save_job(db, job)
        (self.logs / f"{task_id}.log").write_text("Smoke evidence " + TOKEN)
        self.assertEqual(self.client.get(f"/jobs/{task_id}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/jobs/{task_id}").json()["status"], "succeeded")
        log = self.client.get(f"/api/v1/tasks/{task_id}/logs").json()
        self.assertIn("Smoke evidence", log["text"])
        self.assertNotIn(TOKEN, log["text"])

    def test_bug_lite_worker_admission_binds_profile_to_workflow(self):
        valid = {"workflow_id": "game-issue-fix-lite", "planning_profile": "issue-fix"}
        for invalid in (
            {"planning_profile": "feature"}, {"workflow_id": WORKFLOW},
            {"workflow_id": "other-issue-fix-lite"}, {"workflow_id": "game-issue-fix-lite-extra"},
            {"publish_checkpoints": None}, {"delivery_mode": None},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.create(**{**valid, **invalid}).status_code, 422)
        response = self.create(**valid)
        self.assertEqual(response.status_code, 202, response.text)
        task = self.client.get("/api/v1/tasks/" + response.json()["task_id"]).json()
        self.assertEqual((task["workflow_id"], task["planning_profile"]),
                         ("game-issue-fix-lite", "issue-fix"))
        self.assertTrue(task["flexible_development"])

    def test_workflow_id_cannot_target_a_different_project(self):
        self.assertEqual(self.create(workflow_id="other-feature-lite").status_code, 422)
