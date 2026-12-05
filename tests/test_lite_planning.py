import json
import shutil
import unittest
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import planning
from codex_executor import CodexExecutor, toml_string
from git_workspace import GitWorkspace
from process_runner import ProcessRunner, StageError
from support import test_directory
from test_workspace import git, repository


ALLOWED = {"editmode": ("EditorTests",), "playmode": ("GameTests",)}
PLAYMODE = {"assembly": "GameTests", "fixtures": ["Game.PlaybackTests"]}
BASELINE = {"compile": {"status": "passed"}}
REQUIRED_TEST = {"mode": "playmode", "assembly": "GameTests", "fixture": "Game.PlaybackTests"}


def response(excerpt="old"):
    return {
        "requirement_summary": "Change the greeting",
        "spec": "# Greeting design\n\nPreserve the existing greeting location.",
        "plan": "# Greeting plan\n\n- [ ] Verify the new greeting on playback.",
        "acceptance_criteria": ["Playback shows the new greeting."],
        "source_evidence": [{"path": "hello.txt", "line": 1, "excerpt": excerpt}],
        "test_selection": {"editmode": [], "playmode": [PLAYMODE]},
        "manual_validation": "",
        "manual_reason": "",
        "questions": [],
    }


BUG_SCOPE = {"workflow_project_id": "garden", "workflow_id": "garden-issue-fix-lite"}
BUG_REPRODUCTION = {"method": "test", "expected": "Current greeting is played", "actual": "Old greeting is played",
                    "steps": ["Open the greeting scene and play it."], "hypothesis": "Playback reads stale data.",
                    "evidence": "The recorded playback displays the initial greeting."}


class LitePlanningTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(test_directory())
        _, self.project, logs = repository(root)
        self.agent = SimpleNamespace(design_lite=Mock(return_value=response()))
        self.base = git(self.project, "rev-parse", "HEAD")
        git(self.project, "switch", "-c", "ai/task-greeting")
        cfg = SimpleNamespace(project=self.project, git_exe=shutil.which("git"), git_timeout=10,
                              secrets=(), test_assemblies=ALLOWED, test_modes=("editmode", "playmode"))
        runner = ProcessRunner()

        def run(argv, label, cwd, **options):
            return runner.run(argv, cwd, logs / f"{label}-{uuid4().hex}", **options)

        self.ctx = SimpleNamespace(
            workspace=SimpleNamespace(git=GitWorkspace(cfg), agent=self.agent),
            task={"requirement": "Change the greeting", "task_branch": "ai/task-greeting",
                  "base_commit": self.base, "baseline": BASELINE},
            settings=cfg, run=run, directory=logs,
        )

    def test_citations_use_the_clean_prepared_commit_and_pass_the_baseline_to_design(self):
        asset = self.project / "hello.txt"
        asset.write_text("restored greeting\n", encoding="utf-8")
        git(self.project, "commit", "-am", "Repair baseline")
        head = git(self.project, "rev-parse", "HEAD")
        self.ctx.task["working_commit"] = head
        self.agent.design_lite.return_value = response("restored greeting")
        result = planning.investigate_lite(self.ctx)
        brief = self.agent.design_lite.call_args.args[1]
        self.assertEqual((brief["base_commit"], brief["working_commit"]), (self.base, head))
        self.assertEqual(brief["baseline"], BASELINE)
        self.assertEqual(result["baseline"], BASELINE)
        self.assertEqual(result["source_evidence"], [
            {"path": "hello.txt", "line": 1, "excerpt": "restored greeting"}])
        self.assertEqual(result["test_selection"], {"playmode": [PLAYMODE]})
        self.assertEqual(result["spec"], "# Greeting design\n\nPreserve the existing greeting location.")
        self.assertEqual(result["plan"], "# Greeting plan\n\n- [ ] Verify the new greeting on playback.")
        self.assertEqual(git(self.project, "rev-parse", "HEAD"), head)

    def test_required_tests_qualify_short_methods_and_preserve_nunit_fullnames(self):
        names = ["ShowsGreeting", 'Game.PlaybackTests(2).ShowsGreeting("a.b")']
        self.agent.design_lite.return_value = {
            **response(), "required_tests": [{**REQUIRED_TEST, "name": name} for name in names],
        }
        result = planning.investigate_lite(self.ctx)
        self.assertEqual(result["required_tests"], [
            {**REQUIRED_TEST, "name": "Game.PlaybackTests.ShowsGreeting"},
            {**REQUIRED_TEST, "name": names[1]},
        ])

    def test_invalid_required_tests_identify_the_field_and_expected_value(self):
        cases = (
            ([{**REQUIRED_TEST, "name": "Game.OtherTests.ShowsGreeting"}],
             "required_tests[0].name", "Game.OtherTests.ShowsGreeting", "Game.PlaybackTests"),
            ([{**REQUIRED_TEST, "mode": "editmode", "name": "ShowsGreeting"}],
             "required_tests[0].mode", "editmode", "test_selection"),
            ([{**REQUIRED_TEST, "assembly": "EditorTests", "name": "ShowsGreeting"}],
             "required_tests[0].assembly", "EditorTests", "test_selection"),
            ([{**REQUIRED_TEST, "fixture": "Game.OtherTests", "name": "ShowsGreeting"}],
             "required_tests[0].fixture", "Game.OtherTests", "test_selection"),
            ([{**REQUIRED_TEST, "name": "ShowsGreeting"},
              {**REQUIRED_TEST, "name": "Game.PlaybackTests.ShowsGreeting"}],
             "required_tests[1].name", "Game.PlaybackTests.ShowsGreeting", "duplicate"),
        )
        for required_tests, field, actual, expected in cases:
            with self.subTest(field=field, actual=actual):
                self.agent.design_lite.return_value = {**response(), "required_tests": required_tests}
                with self.assertRaises(StageError) as caught:
                    planning.investigate_lite(self.ctx)
                self.assertEqual(caught.exception.kind, "plan_evidence_invalid")
                for detail in (field, actual, expected):
                    self.assertIn(detail, str(caught.exception))

    def test_bug_lite_plan_requires_red_for_automated_reproduction(self):
        self.ctx.task.update(BUG_SCOPE)
        for changes in ({}, {"reproduction": BUG_REPRODUCTION},
                        {"reproduction": {**BUG_REPRODUCTION, "method": "manual"}}):
            self.agent.design_lite.return_value = {**response(), **changes}
            with self.subTest(changes=changes):
                with self.assertRaises(StageError) as caught:
                    planning.investigate_lite(self.ctx)
                self.assertEqual(caught.exception.kind, "plan_evidence_invalid")

        manual = {**BUG_REPRODUCTION, "method": "manual"}
        self.agent.design_lite.return_value = {
            **response(), "reproduction": manual, "manual_validation": "Replay the scene; inspect the first frame.",
            "manual_reason": "Observing the device output requires the target hardware.",
        }
        result = planning.investigate_lite(self.ctx)
        self.assertEqual(result["reproduction"], manual)
        self.assertFalse(result["test_before_implementation"])
        self.agent.design_lite.return_value = {
            **response(), "reproduction": None, "questions": ["Which playback device was used?"],
        }
        with self.assertRaises(StageError) as caught:
            planning.investigate_lite(self.ctx)
        self.assertEqual(caught.exception.kind, "planning_input_required")

    def test_plan_rejects_a_citation_that_does_not_match_source(self):
        self.agent.design_lite.return_value = response("made-up evidence")
        with self.assertRaises(StageError) as caught:
            planning.investigate_lite(self.ctx)
        self.assertEqual(caught.exception.kind, "plan_evidence_invalid")

    def test_plan_rejects_a_change_made_during_design(self):
        def edit_checkout(ctx, briefing):
            (self.project / "hello.txt").write_text("concurrent edit\n", encoding="utf-8")
            return response()

        self.agent.design_lite.side_effect = edit_checkout
        with self.assertRaises(StageError) as caught:
            planning.investigate_lite(self.ctx)
        self.assertEqual(caught.exception.kind, "dirty_workspace")

    def test_missing_critical_inputs_can_be_resupplied_as_planning_feedback(self):
        question = "Which scene should show the greeting?"
        self.agent.design_lite.return_value = {
            "requirement_summary": "", "spec": "", "plan": "", "acceptance_criteria": [],
            "source_evidence": [], "test_selection": {"editmode": [], "playmode": []},
            "manual_validation": "", "manual_reason": "", "questions": [question],
        }
        with self.assertRaises(StageError) as caught:
            planning.investigate_lite(self.ctx)
        self.assertEqual(caught.exception.kind, "planning_input_required")
        self.assertEqual(caught.exception.result["questions"], [question])

        self.ctx.task["planning_feedback"] = "Use the Welcome scene."
        self.agent.design_lite.return_value = response()
        self.assertEqual(planning.investigate_lite(self.ctx)["test_selection"], {"playmode": [PLAYMODE]})
        self.assertEqual(self.agent.design_lite.call_args.args[1]["feedback"], "Use the Welcome scene.")

    def test_docs_without_concrete_acceptance_criteria_are_invalid(self):
        self.agent.design_lite.return_value = {**response(), "acceptance_criteria": []}
        with self.assertRaises(StageError) as caught:
            planning.investigate_lite(self.ctx)
        self.assertEqual(caught.exception.kind, "plan_evidence_invalid")

    def test_playmode_scope_can_be_frozen_by_itself(self):
        planning.validate_lite_test_selection({"playmode": [PLAYMODE]}, ALLOWED, "")
        planning.validate_lite_test_selection(
            {"editmode": [{"assembly": "EditorTests", "fixtures": ["Game.EditorTests"]}]}, ALLOWED, "")

    def test_test_first_plan_rejects_an_empty_or_disabled_scope(self):
        design = {**response(), "test_before_implementation": True}
        for scopes, modes in (({"editmode": [], "playmode": []}, ("editmode", "playmode")),
                              (design["test_selection"], ("editmode",))):
            with self.subTest(scopes=scopes, modes=modes):
                self.ctx.settings.test_modes = modes
                self.agent.design_lite.return_value = {
                    **design, "test_selection": scopes, "manual_reason": "Visual observation",
                    "manual_validation": "Open the welcome scene and read the greeting.",
                }
                with self.assertRaisesRegex(StageError, "before implementation") as caught:
                    planning.investigate_lite(self.ctx)
                self.assertEqual(caught.exception.kind, "plan_evidence_invalid")

    def test_test_first_plan_requires_an_existing_approved_assembly(self):
        self.agent.design_lite.return_value = {**response(), "test_before_implementation": True}
        with self.assertRaisesRegex(StageError, "test assembly directories") as caught:
            planning.investigate_lite(self.ctx)
        self.assertEqual(caught.exception.kind, "plan_evidence_invalid")

    def test_scope_rejects_wrong_mode_assembly_and_nonliteral_fixtures(self):
        cases = [
            {"playmode": [{"assembly": "EditorTests", "fixtures": ["Game.PlaybackTests"]}]},
            {"playmode": [{"assembly": "GameTests", "fixtures": ["Game.*"]}]},
            {"playmode": [PLAYMODE, PLAYMODE]},
            {"playmode": []},
            {"other": [PLAYMODE]},
        ]
        for scopes in cases:
            with self.subTest(scopes=scopes), self.assertRaises(ValueError):
                planning.validate_lite_test_selection(scopes, ALLOWED, "")

    def test_compile_only_scope_needs_explicit_manual_validation(self):
        reason = "Unity imports the asset. In the Welcome scene, verify the icon visually."
        self.agent.design_lite.return_value = {
            **response(), "test_selection": {"editmode": [], "playmode": []}, "manual_validation": reason,
        }
        with self.assertRaises(StageError) as caught:
            planning.investigate_lite(self.ctx)
        self.assertEqual(caught.exception.kind, "plan_evidence_invalid")
        self.agent.design_lite.return_value["manual_reason"] = "The fixture needs a visual judgment about the icon."
        result = planning.investigate_lite(self.ctx)
        self.assertEqual(result["test_selection"], {})
        self.assertEqual(result["manual_validation"], reason)
        with self.assertRaises(ValueError):
            planning.validate_lite_test_selection({}, ALLOWED, "  ")
        with self.assertRaises(ValueError):
            planning.validate_lite_test_selection({}, ALLOWED, "TBD")


class LiteCodexSkillsTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(test_directory())
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.skills = self.root / "pinned" / "skills"
        self.ponytail = self.root / "SKILL.md"
        self.ponytail.write_text("Ponytail instructions", encoding="utf-8")
        self.agent = CodexExecutor(SimpleNamespace(
            project=self.checkout, codex_exe=str(self.root / "codex.exe"), codex_home=self.root / "codex-home",
            codex_sandbox="mxc", codex_timeout=30, superpowers_skills=self.skills, ponytail_skill=self.ponytail,
        ))
        self.enterContext(patch.object(self.agent, "capabilities", return_value="--skip-git-repo-check --output-schema"))
        self.verify = self.enterContext(patch.object(self.agent, "verify_sandbox"))
        self.ctx = SimpleNamespace(prefix=lambda name: self.root / name, run=Mock(),
                                   task={"workflow_id": "unity-ai-development-feature-lite"})

    def write_skill(self, name):
        path = self.skills / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"Installed instructions for {name}", encoding="utf-8")
        return path

    def codex_result(self, argv, label, **options):
        path = Path(argv[argv.index("--output-last-message") + 1])
        path.write_text(json.dumps(self.output), encoding="utf-8")
        return SimpleNamespace(exit_code=0)

    def test_design_runs_read_only_with_a_strict_schema_and_records_trusted_skill_evidence(self):
        files = [self.write_skill(name) for name in ("brainstorming/SKILL.md", "writing-plans/SKILL.md")]
        self.output = response()
        self.ctx.run.side_effect = self.codex_result
        result = self.agent.design_lite(self.ctx, {"requirement": "Change the greeting"})
        argv, label = self.ctx.run.call_args.args
        options = self.ctx.run.call_args.kwargs
        perms = " ".join(argv)
        self.assertEqual(label, "codex-design-lite")
        self.assertEqual(options["cwd"], self.checkout)
        self.assertIn(f'{toml_string(self.checkout)}="read"', perms)
        self.assertIn(f'{toml_string(self.checkout / ".git")}="deny"', perms)
        self.assertIn("permissions.unity_worker.network.enabled=false", perms)
        self.assertTrue(self.verify.call_args.args[-1])
        self.assertIn("Change the greeting", options["data"].decode())
        schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_bytes())
        self.assertIn("fullname", schema["$defs"]["RequiredTest"]["properties"]["name"]["description"])
        self.assertIn("Game.Tests.SettingsTests.LoadsDefaults", options["data"].decode())
        for item in (schema, *schema["$defs"].values()):
            self.assertFalse(item["additionalProperties"])
            self.assertEqual(set(item["required"]), set(item["properties"]))
        self.assertEqual(result["superpowers"], {"source": "pinned", "files": {
            path.relative_to(self.skills).as_posix(): sha256(path.read_bytes()).hexdigest() for path in files}})
        for path in files:
            self.assertIn(path.read_text(encoding="utf-8"), options["data"].decode())

    def test_design_schema_reports_invalid_required_test_values(self):
        for name in ("brainstorming/SKILL.md", "writing-plans/SKILL.md"):
            self.write_skill(name)
        self.ctx.run.side_effect = self.codex_result
        cases = (("name", 42, "42"), ("mode", "editor", "editor"), ("name", "LongName" * 80, "512"))
        for field, malformed, expected in cases:
            with self.subTest(field=field):
                self.output = {**response(), "required_tests": [
                    {**REQUIRED_TEST, "name": "ShowsGreeting", field: malformed},
                ]}
                with self.assertRaises(StageError) as caught:
                    self.agent.design_lite(self.ctx, {"requirement": "Change the greeting"})
                self.assertEqual(caught.exception.kind, "plan_evidence_invalid")
                self.assertEqual(caught.exception.result["field"], f"required_tests[0].{field}")
                self.assertIn(expected, str(caught.exception))

    def test_bug_lite_plan_loads_debugging_and_requires_a_reproduction_method(self):
        for name in ("brainstorming/SKILL.md", "writing-plans/SKILL.md"):
            self.write_skill(name)
        debugging = self.write_skill("systematic-debugging/SKILL.md")
        self.ctx.task.update(BUG_SCOPE)
        self.output = {**response(), "reproduction": BUG_REPRODUCTION, "test_before_implementation": True}
        self.ctx.run.side_effect = self.codex_result

        result = self.agent.design_lite(self.ctx, {"requirement": "Fix the old greeting"})
        self.assertEqual(result["reproduction"], BUG_REPRODUCTION)
        argv, _ = self.ctx.run.call_args.args
        schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertNotIn("default", schema["properties"]["reproduction"])
        self.assertEqual(result["superpowers"]["files"]["systematic-debugging/SKILL.md"],
                         sha256(debugging.read_bytes()).hexdigest())

    def test_name_lite_task_uses_only_the_requirement_in_a_read_only_session(self):
        self.output = {"git_title": "修复菜单焦点", "git_slug": "fix-menu-focus"}
        self.ctx.run.side_effect = self.codex_result
        name = getattr(self.agent, "name_lite_task", None)
        self.assertTrue(callable(name), "a text-only naming session is available")
        self.assertEqual(name(self.ctx, "修复菜单焦点"), self.output)

        argv, label = self.ctx.run.call_args.args
        options = self.ctx.run.call_args.kwargs
        self.assertEqual(label, "codex-name-lite-task")
        self.assertNotEqual(options["cwd"], self.checkout)
        self.assertEqual(list(options["cwd"].iterdir()), [])
        self.assertIn(f'{toml_string(options["cwd"])}="read"', " ".join(argv))
        self.assertIn("permissions.unity_worker.network.enabled=false", " ".join(argv))
        self.assertGreater(options["timeout"], 0)
        self.assertLessEqual(options["timeout"], 30)
        self.assertIn("修复菜单焦点", options["data"].decode())
        schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_bytes())
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["required"]), {"git_title", "git_slug"})

    def test_name_lite_task_skips_unstructured_cli(self):
        self.agent.capabilities.return_value = "--skip-git-repo-check"
        self.output = {"git_title": "修复菜单焦点", "git_slug": "fix-menu-focus"}
        self.ctx.run.side_effect = self.codex_result
        with self.assertRaises(StageError) as error:
            self.agent.name_lite_task(self.ctx, "修复菜单焦点")
        self.assertEqual(error.exception.kind, "unsupported")
        self.ctx.run.assert_not_called()

    def test_naming_time_budget_includes_cold_capability_detection(self):
        clock = [0.0]
        calls = []

        def run(argv, label, **options):
            calls.append((label, options["timeout"]))
            clock[0] += 12.0
            if label != "codex-capabilities":
                return self.codex_result(argv, label, **options)
            stdout = self.root / f"capabilities-{len(calls)}.txt"
            stdout.write_text("--strict-config --ignore-user-config --ignore-rules --output-last-message "
                              "--permission-profile --include-managed-config --skip-git-repo-check --output-schema",
                              encoding="utf-8")
            return SimpleNamespace(exit_code=0, stdout=stdout)

        self.output = {"git_title": "修复菜单焦点", "git_slug": "fix-menu-focus"}
        self.ctx.run.side_effect = run
        capabilities = CodexExecutor.capabilities.__get__(self.agent)
        with patch.object(self.agent, "capabilities", side_effect=capabilities), patch("time.monotonic", lambda: clock[0]):
            with self.assertRaises(StageError) as error:
                self.agent.name_lite_task(self.ctx, "修复菜单焦点")
        self.assertEqual(error.exception.kind, "timeout")
        self.assertEqual(calls, [("codex-capabilities", 30), ("codex-capabilities", 18), ("codex-capabilities", 6)])

    def test_design_requires_the_installed_skills_before_launch(self):
        self.write_skill("brainstorming/SKILL.md")
        with self.assertRaises(StageError) as caught:
            self.agent.design_lite(self.ctx, {"requirement": "Change the greeting"})
        self.assertEqual(caught.exception.kind, "skills_unavailable")
        self.ctx.run.assert_not_called()

    def test_named_lite_implementation_accepts_optional_git_subject(self):
        from codex_executor import FLEXIBLE_DEVELOPMENT_SKILL_FILES

        for name in FLEXIBLE_DEVELOPMENT_SKILL_FILES:
            self.write_skill(name)
        self.ctx.task.update(git_naming_version=2, flexible_development=True)
        self.ctx.run.side_effect = self.codex_result
        result = {"success": True, "summary": "Implemented", "changed_files": [],
                  "implementation_notes": [], "known_issues": [], "test_selection": None}
        for output, expected in ((result, None), ({**result, "git_subject": 42}, None),
                                 ({**result, "git_subject": "修复导航焦点"}, "修复导航焦点")):
            with self.subTest(output=output):
                self.output = output
                received = self.agent.execute(self.ctx, "Approved plan", superpowers=True)
                self.assertIn("git_subject", received)
                self.assertEqual(received["git_subject"], expected)
                argv = self.ctx.run.call_args.args[0]
                schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_bytes())
                self.assertIn("git_subject", schema["required"])

    def test_lite_development_adds_execution_and_debugging_to_the_existing_skills(self):
        files = [self.write_skill(name) for name in (
            "executing-plans/SKILL.md", "systematic-debugging/SKILL.md",
            "test-driven-development/SKILL.md", "test-driven-development/writing-good-tests.md",
            "verification-before-completion/SKILL.md",
        )]
        self.output = {"success": True, "summary": "Implemented", "changed_files": [],
                       "implementation_notes": [], "known_issues": []}
        self.ctx.run.side_effect = self.codex_result
        result = self.agent.execute(self.ctx, "Approved plan", superpowers=True)
        for path in [*files, self.ponytail]:
            self.assertIn(path.read_text(encoding="utf-8"), self.ctx.run.call_args.kwargs["data"].decode())
        self.assertEqual(set(result["superpowers"]["files"]), {
            path.relative_to(self.skills).as_posix() for path in files})
        self.assertEqual(result["ponytail"]["sha256"], sha256(self.ponytail.read_bytes()).hexdigest())

        files[0].unlink()
        with self.assertRaises(StageError) as caught:
            self.agent.execute(self.ctx, "Approved plan", superpowers=True)
        self.assertEqual(caught.exception.kind, "skills_unavailable")
        self.assertEqual(self.ctx.run.call_count, 1)
