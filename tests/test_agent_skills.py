from hashlib import sha256
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from codex_executor import CodexExecutor, managed_unity_skills_available
from process_runner import StageError


class DevelopmentSkillsTests(unittest.TestCase):
    def test_managed_unity_guidance_is_injected_for_both_workflows(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            superpowers = root / "superpowers" / "7.0.1" / "skills"
            unity = root / "unity" / "0.1.10-beta" / "skills"
            workbench = root / "unity-workbench" / "0.1.3" / "skills"
            ponytail = root / "ponytail" / "5.3.3" / "skills" / "ponytail" / "SKILL.md"
            for name in ("brainstorming", "writing-plans", "systematic-debugging", "executing-plans",
                         "test-driven-development", "verification-before-completion"):
                path = superpowers / name / "SKILL.md"
                path.parent.mkdir(parents=True)
                path.write_text(name, encoding="utf-8")
            (superpowers / "test-driven-development" / "writing-good-tests.md").write_text("TDD", encoding="utf-8")
            files = {
                unity / "using-unity" / "SKILL.md": "Official Unity index",
                workbench / "unity-feature-implementation" / "SKILL.md": "Feature implementation guide",
                workbench / "unity-bug-investigation" / "SKILL.md": "Bug investigation guide",
                workbench / "unity-build-validation" / "SKILL.md": "Unity verification guide",
                ponytail: "Ponytail guide",
            }
            for file, content in files.items():
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(content, encoding="utf-8")
            worker = CodexExecutor(SimpleNamespace(superpowers_skills=superpowers, ponytail_skill=ponytail,
                                                   unity_skills=unity, unity_workbench_skills=workbench))
            for suffix, guide in (("feature-lite", "Feature implementation guide"),
                                  ("issue-fix-lite", "Bug investigation guide")):
                with self.subTest(workflow=suffix), patch.object(worker, "_execute") as execute:
                    ctx = SimpleNamespace(task={"workflow_project_id": "game", "workflow_id": f"game-{suffix}"})
                    worker.design_lite(ctx, {})
                    prompt = execute.call_args.args[1]
                    self.assertIn("Official Unity index", prompt)
                    self.assertIn(guide, prompt)
                    self.assertIn(unity.as_posix(), prompt)
                    self.assertNotIn("Unity verification guide", prompt)
                    worker.prepare_tdd_tests(ctx, "Write the fixture")
                    prompt = execute.call_args.args[1]
                    for content in (guide, "Unity verification guide", "Ponytail guide", "Write the fixture"):
                        self.assertIn(content, prompt)
                    evidence = execute.call_args.kwargs["skills"]["unity"]
                    self.assertEqual(evidence["unity"]["source"], "0.1.10-beta")
                    self.assertEqual(evidence["unity-workbench"]["files"]["unity-build-validation/SKILL.md"],
                                     sha256((workbench / "unity-build-validation" / "SKILL.md").read_bytes()).hexdigest())
            self.assertTrue(managed_unity_skills_available(worker.cfg))
            (unity / "using-unity" / "SKILL.md").unlink()
            self.assertFalse(managed_unity_skills_available(worker.cfg))
            with patch.object(worker, "_execute") as execute, self.assertRaisesRegex(StageError, "using-unity"):
                worker.design_lite(SimpleNamespace(task={}), {})
            execute.assert_not_called()

    def test_flexible_codex_schema_requires_selection_but_accepts_null(self):
        from codex_executor import FlexibleImplementationResult

        schema = FlexibleImplementationResult.model_json_schema()
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertNotIn("default", schema["properties"]["test_selection"])
        result = FlexibleImplementationResult.model_validate({
            "success": True, "summary": "Implemented", "changed_files": [],
            "implementation_notes": [], "known_issues": [], "test_selection": None,
        })
        self.assertIsNone(result.test_selection)

    def test_flexible_implementation_can_retry_after_codex_exits(self):
        from development import DevelopmentWorker

        worker = object.__new__(DevelopmentWorker)
        task = {"workflow_mode": "staged-feature", "status": "failed",
                "current_stage": "implement", "failure_kind": "agent_failed",
                "flexible_development": True}
        self.assertEqual(worker.next_stage(task), "implement")

    def test_restored_skill_files_allow_the_same_implementation_to_retry(self):
        from development import DevelopmentWorker, REWORK_RETRYABLE

        worker = object.__new__(DevelopmentWorker)
        task = {"workflow_mode": "staged-feature", "status": "failed",
                "current_stage": "implement", "failure_kind": "skills_unavailable"}
        self.assertEqual(worker.next_stage(task), "implement")
        self.assertIn("skills_unavailable", REWORK_RETRYABLE)

    def test_configured_superpowers_instructions_reach_codex_stdin(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            skills = root / "pinned" / "skills"
            files = {
                "test-driven-development/SKILL.md": "TDD fixture instructions",
                "test-driven-development/writing-good-tests.md": "Testing reference fixture",
                "verification-before-completion/SKILL.md": "Verification fixture instructions",
            }
            for name, content in files.items():
                path = skills / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            ponytail = root / "SKILL.md"
            ponytail.write_text("Ponytail fixture instructions", encoding="utf-8")
            worker = CodexExecutor(SimpleNamespace(
                codex_exe=str(root / "codex.exe"), codex_home=root / "codex-home",
                codex_sandbox="mxc", project=root / "checkout", codex_timeout=30,
                superpowers_skills=skills, ponytail_skill=ponytail,
            ))
            stdout = root / "stdout"
            stdout.write_text('{"type":"thread.started","thread_id":"development-1"}\n', encoding="utf-8")
            ctx = SimpleNamespace(prefix=lambda label: root / label, run=Mock())

            def run(argv, label, **kwargs):
                output = Path(argv[argv.index("--output-last-message") + 1])
                output.write_text(
                    '{"success":true,"summary":"implemented","changed_files":[],"implementation_notes":[],"known_issues":[]}',
                    encoding="utf-8",
                )
                return SimpleNamespace(exit_code=0, stdout=stdout)

            ctx.run.side_effect = run
            with patch.object(worker, "capabilities", return_value="--json"), patch.object(worker, "verify_sandbox"):
                result = worker.execute(ctx, "approved plan", superpowers=True)
                for content in (*files.values(), "Ponytail fixture instructions", "approved plan"):
                    self.assertIn(content, ctx.run.call_args.kwargs["data"].decode())
                self.assertEqual(result["superpowers"]["source"], "pinned")
                self.assertEqual(len(result["superpowers"]["files"]), 3)
                self.assertEqual(result["ponytail"], {"name": "ponytail", "sha256": sha256(ponytail.read_bytes()).hexdigest()})
                (skills / "verification-before-completion" / "SKILL.md").unlink()
                ctx.run.reset_mock()
                with self.assertRaisesRegex(StageError, "Superpowers"):
                    worker.execute(ctx, "approved plan", superpowers=True)
                ctx.run.assert_not_called()
                with patch.object(worker.cfg, "ponytail_skill", None):
                    with self.assertRaisesRegex(StageError, "Ponytail"):
                        worker.prepare_tdd_tests(ctx, "write a failing fixture")
                plain = worker.execute(ctx, "delivery conflict")
                self.assertNotIn("superpowers", plain)
                self.assertNotIn("ponytail", plain)
                self.assertEqual(ctx.run.call_args.kwargs["data"], b"delivery conflict")


class OCRTests(unittest.TestCase):
    def test_delegate_uses_the_frozen_revision_and_records_exclusions(self):
        from review_ocr import collect_ocr_evidence, validate_ocr_coverage

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            base, commit, tree = "a" * 40, "b" * 40, "c" * 40
            paths = [{"path": "A.cs", "status": "A"}, {"path": "A.cs.meta", "status": "A"},
                     {"path": "Removed.cs", "status": "D"}, {"path": "Old.cs", "status": "D"},
                     {"path": "New.cs", "status": "A"}]
            preview = {
                "schema_version": 1, "mode": "range", "from": base, "to": commit, "merge_base": base,
                "reviewable_files": [{"path": "A.cs", "status": "added"}, {"path": "New.cs", "status": "renamed"}],
                "excluded_files": [{"path": "A.cs.meta", "status": "added", "reason": "rules"},
                                   {"path": "Removed.cs", "status": "deleted"}],
            }
            git = Mock(root=root / "repo")
            git.text.side_effect = [tree, base, "", "100644 blob " + "d" * 40, "100644 blob " + "e" * 40]
            git.git.side_effect = [(0, b'{"rules":[{"path":"**/*.cs","rule":"docs/review.md"}]}'),
                                   (0, b"Check the baseline fixture rule.")]
            ctx = SimpleNamespace(task={"base_commit": base}, workspace=SimpleNamespace(git=git),
                                  settings=SimpleNamespace(ocr_exe=str(root / "opencodereview.exe"), git_timeout=30),
                                  directory=root, run=Mock())
            responses = iter(["open-code-review v1.13.12", json.dumps(preview),
                              json.dumps({"schema_version": 1, "groups": []})])

            def run(argv, label, **kwargs):
                self.assertNotEqual(kwargs["cwd"], git.root)
                self.assertEqual(kwargs["env"]["GIT_DIR"], str(git.root / ".git"))
                self.assertEqual(kwargs["env"]["GIT_WORK_TREE"], str(kwargs["cwd"]))
                self.assertEqual((kwargs["cwd"] / "docs/review.md").read_bytes(), b"Check the baseline fixture rule.")
                stdout = root / label
                stdout.write_text(next(responses), encoding="utf-8")
                return SimpleNamespace(exit_code=0, stdout=stdout)

            ctx.run.side_effect = run
            evidence = collect_ocr_evidence(ctx, SimpleNamespace(tree=tree, changes=paths), commit)
            self.assertEqual(git.text.call_args_list[0].args, (ctx, "rev-parse", "--verify", commit + "^{tree}"))
            rule = ctx.run.call_args.args[0]
            self.assertEqual(rule[-3:], ["--", "A.cs", "New.cs"])
            self.assertEqual(rule[rule.index("--from") + 1], base)
            self.assertEqual(rule[rule.index("--to") + 1], commit)
            self.assertEqual(evidence["excluded_files"], preview["excluded_files"])
            self.assertEqual(evidence["unity_only_files"], ["Old.cs"])
            self.assertEqual(evidence["revision"], tree)
            with self.assertRaisesRegex(StageError, "coverage"):
                validate_ocr_coverage(evidence, [], verdict="pass")
            self.assertEqual(validate_ocr_coverage(evidence, ["New.cs", "A.cs"], verdict="pass"), ["A.cs", "New.cs"])
