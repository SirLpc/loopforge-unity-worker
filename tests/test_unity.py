import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from support import test_directory


def xml_result(failed=0, passed=1):
    outcome = "Failed" if failed else "Passed"
    cases = '<test-case result="Passed" />' * passed + '<test-case result="Failed" />' * failed
    return f'<test-run result="{outcome}" total="{failed + passed}" passed="{passed}" failed="{failed}" skipped="0" inconclusive="0">{cases}</test-run>'


class UnityEvidenceTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows Unity lock semantics")
    def test_batch_compile_cleans_only_its_unheld_empty_lock(self):
        from process_runner import StageError
        from unity_executor import UnityExecutor

        cases = (
            ("stale", b"", False, False),
            ("held", b"", True, True),
            ("nonempty", b"unexpected metadata", False, True),
        )
        for name, contents, held, remains in cases:
            with self.subTest(name=name), test_directory() as project, ExitStack() as handles:
                lock = project / "Temp/UnityLockfile"
                lock.parent.mkdir()
                log = project / "compile.log"
                cfg = SimpleNamespace(project=project, unity_exe="Unity.exe", unity_version="2022.3.62f3",
                                      unity_timeout=5)

                def run(argv, mode, **kwargs):
                    log.write_text("Assets/Test.cs(24,32): error CS0712: Cannot create a static class\n")
                    lock.write_bytes(contents)
                    if held:
                        handles.enter_context(lock.open("rb"))
                    return SimpleNamespace(exit_code=1)

                ctx = SimpleNamespace(artifact=lambda *args: log, run=run)
                with patch.object(UnityExecutor, "validate"), self.assertRaises(StageError) as failure:
                    UnityExecutor(cfg).run(ctx, "compile")
                self.assertEqual(failure.exception.kind, "compile_failed")
                self.assertEqual(failure.exception.result["log"], log.name)
                self.assertEqual(lock.exists(), remains)

    def test_batch_splash_rewrite_preserves_other_edits_and_unverified_exits(self):
        from git_workspace import GitWorkspace
        from process_runner import StageError
        from unity_executor import UnityExecutor

        original = b"  m_ShowUnitySplashScreen: 0\r\n  m_ShowUnitySplashLogo: 1\r\n"
        rewritten = b"  m_ShowUnitySplashScreen: 1\r\n  m_ShowUnitySplashLogo: 1\r\n"
        unrelated = b"  m_ShowUnitySplashScreen: 1\r\n  m_ShowUnitySplashLogo: 0\r\n"
        for failure, editor_output, expected in (
            (None, unrelated, unrelated),
            ("timeout", rewritten, original),
            ("recovery_required", rewritten, rewritten),
            ("cancelled", rewritten, original),
        ):
            with self.subTest(failure=failure), test_directory() as project:
                (project / ".git").mkdir()
                path = project / "ProjectSettings/ProjectSettings.asset"
                path.parent.mkdir()
                path.write_bytes(original)
                cfg = SimpleNamespace(project=project, unity_exe="Unity.exe", unity_version="2022.3.62f3",
                                      unity_timeout=5)
                executor = UnityExecutor(cfg, git_workspace=GitWorkspace(cfg))

                def run(*args, **kwargs):
                    path.write_bytes(editor_output)
                    if failure:
                        raise StageError(failure, "Simulated process outcome")
                    return SimpleNamespace(exit_code=0)

                ctx = SimpleNamespace(artifact=lambda *args: project / "compile.log", run=run)
                with (patch.object(UnityExecutor, "validate"), patch("unity_executor.inspect_log",
                      return_value=(None, cfg.unity_version, True, True)),
                      patch("unity_executor.clear_exited_batch_lock") as cleanup):
                    if failure:
                        with self.assertRaises(StageError) as error:
                            executor.run(ctx, "compile")
                        self.assertEqual(error.exception.kind, failure)
                    else:
                        executor.run(ctx, "compile")
                    if failure in (None, "timeout"):
                        cleanup.assert_called_once_with(project)
                    else:
                        cleanup.assert_not_called()
                self.assertEqual(path.read_bytes(), expected)

    def test_scoped_run_uses_literal_filters_and_checks_each_fixture(self):
        from process_runner import StageError
        from unity_executor import UnityExecutor

        with test_directory() as project:
            (project / "Packages").mkdir()
            (project / "Packages/manifest.json").write_text('{"dependencies":{"com.unity.test-framework":"1"}}')
            cfg = SimpleNamespace(project=project, unity_exe="Unity.exe", unity_version="2022.3.62f3",
                                  unity_timeout=5, test_assemblies={"editmode": ("Game.EditMode",)})
            scope = {"assembly": "Game.EditMode", "fixtures": ["Game.ComponentTests", "Game.SecondTests"]}
            result = project / "report.xml"

            def run(argv, mode, **kwargs):
                self.assertEqual(argv[argv.index("-assemblyNames") + 1], "Game.EditMode")
                self.assertTrue(argv[argv.index("-testFilter") + 1].startswith("^"))
                self.assertEqual(argv[argv.index("-testCategory") + 1], "!GameAssetValidation")
                result.write_text('<test-run result="Passed" total="1" passed="1"><test-suite type="Assembly" '
                                  'name="Game.EditMode.dll"><test-case fullname="Game.ComponentTests.Runs" '
                                  'classname="Game.ComponentTests" result="Passed" /></test-suite></test-run>')
                return SimpleNamespace(exit_code=0)

            ctx = SimpleNamespace(artifact=lambda mode, suffix, kind: project / ("report" + suffix), run=run)
            with patch.object(UnityExecutor, "validate"), patch("unity_executor.inspect_log", return_value=(None, "2022.3.62f3", True, True)):
                with self.assertRaisesRegex(StageError, "fixture"):
                    UnityExecutor(cfg).run(ctx, "editmode", scope=scope)
                scope["fixtures"].pop()
                self.assertEqual(UnityExecutor(cfg).run(ctx, "editmode", scope=scope)["passed"], 1)
                scope["fixtures"] = ["Game"]
                with self.assertRaisesRegex(StageError, "outside the approved fixture"):
                    UnityExecutor(cfg).run(ctx, "editmode", scope=scope)
    def test_compile_error_beats_zero_exit_code(self):
        from unity_executor import classify_editor_log

        self.assertEqual(classify_editor_log("Assets/Broken.cs(3,2): error CS1002: ; expected"), "compile_failed")
        self.assertEqual(classify_editor_log("Failed to resolve packages: Unable to add package"), "package_failed")
        self.assertEqual(classify_editor_log("No valid Unity Editor license found"), "license_failed")
        self.assertIsNone(classify_editor_log("[Licensing::Module] Successfully updated the license"))

    def test_xml_requires_executed_tests_and_blocks_failed_assertions(self):
        from process_runner import StageError
        from unity_executor import read_test_results

        with test_directory() as root:
            file = root / "results.xml"
            for contents, expected in [(None, "test_execution_failed"), ("<x />", "test_execution_failed"),
                                       (xml_result(0, 0), "not_run"), (xml_result(1, 0), "tests_failed")]:
                with self.subTest(expected):
                    if contents is not None:
                        file.write_text(contents, encoding="utf-8")
                    with self.assertRaises(StageError) as error:
                        read_test_results(file)
                    self.assertEqual(error.exception.kind, expected)
            file.write_text(xml_result(), encoding="utf-8")
            self.assertEqual(read_test_results(file)["passed"], 1)

    def test_tdd_red_verifies_named_assertion_without_accepting_setup_failures(self):
        from process_runner import StageError
        from unity_executor import read_test_results

        with test_directory() as root:
            report = root / "result.xml"
            case = "Game.Fixture.RequiresNewBehavior"
            xml = ('<test-run result="Failed(Child)" total="1" passed="0" failed="1">'
                   f'<test-case fullname="{case}" result="Failed">'
                   '<failure><message>Expected the new behavior</message></failure></test-case></test-run>')
            report.write_text(xml)
            self.assertEqual(read_test_results(report, expected_failures={case: "new behavior"})["failed"], 1)
            for changed in (xml.replace(case, "Game.Fixture.Unrelated"),
                            xml.replace('result="Failed">', 'result="Failed" site="SetUp">'),
                            xml.replace("Expected the new behavior", "Unhandled log message: Expected the new behavior"),
                            xml.replace("Expected the new behavior", "Unhandled exception"), xml_result()):
                report.write_text(changed)
                with self.assertRaises(StageError):
                    read_test_results(report, expected_failures={case: "new behavior"})

    def test_green_accepts_only_matching_non_required_baseline_assertions(self):
        from process_runner import StageError
        from unity_executor import read_test_results

        target = "Game.Tests.Required"
        unrelated = "Game.Tests.Keyboard"
        case = (f'<test-case fullname="{unrelated}" result="Failed">'
                '<failure><message>Expected MoveInput</message><stack-trace>at Game.Tests.Keyboard ()</stack-trace>'
                '</failure></test-case>')
        content = (f'<test-run result="Failed(Child)" total="2" passed="1" failed="1">{case}'
                   f'<test-case fullname="{target}" result="Passed" /></test-run>')
        with test_directory() as root:
            xml = root / "results.xml"
            xml.write_text(content)
            baseline = read_test_results(xml, capture_baseline=True)
            strict = {"required_passes": [target]}
            with self.assertRaises(StageError):
                read_test_results(xml, **strict)
            report = read_test_results(xml, baseline=baseline, **strict)
            self.assertEqual([failure["name"] for failure in report["known_baseline_failures"]], [unrelated])
            for changed in (content.replace("MoveInput", "Completed"),
                            content.replace("Keyboard", "AnotherCase"),
                            content.replace('result="Failed">', 'result="Failed" label="Error">'),
                            content.replace('</test-run>', '<test-suite result="Failed" site="TearDown">'
                                            '<failure><message>Teardown failed</message></failure></test-suite></test-run>'),
                            content.replace(target, "Game.Tests.Replacement")):
                with self.subTest(xml=changed):
                    xml.write_text(changed)
                    with self.assertRaises(StageError):
                        read_test_results(xml, baseline=baseline, **strict)
            xml.write_text(content)
            with self.assertRaises(StageError):
                read_test_results(xml, baseline=baseline, required_passes=[target, unrelated])

    def test_red_filters_literal_parameterized_case_names(self):
        from unity_executor import UnityExecutor
        from xml.sax.saxutils import quoteattr
        import re

        case = 'Game.Tests.Check("a;b")'
        scope = {"assembly": "Tests", "fixtures": ["Game.Tests"]}
        with test_directory() as project:
            cfg = SimpleNamespace(project=project, unity_exe="Unity.exe", unity_version="2022.3.62f3",
                                  unity_timeout=5, test_assemblies={"playmode": ("Tests",)})

            def run(argv, mode, **kwargs):
                selected = argv[argv.index("-testFilter") + 1].split(";")
                self.assertEqual(len(selected), 1)
                self.assertIsNotNone(re.fullmatch(selected[0], case))
                self.assertIsNone(re.fullmatch(selected[0], 'Game.Tests.Check("a;c")'))
                (project / "report.xml").write_text(
                    '<test-run result="Failed(Child)" total="1" passed="0" failed="1">'
                    '<test-suite type="Assembly" name="Tests.dll">'
                    f'<test-case fullname={quoteattr(case)} classname="Game.Tests" result="Failed">'
                    '<failure><message>Expected behavior</message></failure></test-case></test-suite></test-run>')
                return SimpleNamespace(exit_code=2)

            ctx = SimpleNamespace(artifact=lambda mode, suffix, kind: project / ("report" + suffix), run=run)
            with (patch.object(UnityExecutor, "validate"), patch("unity_executor.has_test_framework", return_value=True),
                  patch("unity_executor.inspect_log", return_value=(None, cfg.unity_version, True, True))):
                report = UnityExecutor(cfg).run(ctx, "playmode", scope=scope, expected_failures={case: "Expected behavior"})
                self.assertEqual(report["expected_failures"], [case])

    def test_green_accepts_renumbered_coroutines_with_saved_or_fresh_baseline(self):
        import hashlib
        import json
        from xml.sax.saxutils import escape

        from process_runner import StageError
        from unity_executor import read_test_results

        case, required = "Game.Tests.Keyboard", "Game.Tests.Required"
        message = "Expected: MoveInput\n  But was:  Completed"
        stack = "at Game.Tests+<Keyboard>d__31.MoveNext ()"
        content = (
            '<test-run result="Failed(Child)" total="2" passed="1" failed="1">'
            f'<test-case fullname="{case}" classname="Game.Tests" result="Failed">'
            f'<failure><message>{message}</message><stack-trace>{escape(stack)}</stack-trace>'
            '</failure></test-case>'
            f'<test-case fullname="{required}" result="Passed" /></test-run>'
        )
        with test_directory() as root:
            xml = root / "results.xml"
            xml.write_text(content)
            fresh = read_test_results(xml, capture_baseline=True)
            legacy_digest = hashlib.sha256(json.dumps([message, stack]).encode()).hexdigest()
            saved = {
                **fresh,
                "baseline_assertions": [{**fresh["baseline_assertions"][0], "fingerprint": legacy_digest}],
            }
            candidate = content.replace("d__31", "d__34")
            for baseline in (fresh, saved):
                xml.write_text(candidate)
                report = read_test_results(xml, baseline=baseline, required_passes=[required])
                self.assertEqual([failure["name"] for failure in report["known_baseline_failures"]], [case])
                self.assertEqual(report["known_baseline_failures"][0]["fingerprint"],
                                 baseline["baseline_assertions"][0]["fingerprint"])
                for changed in (candidate.replace("MoveInput", "Moved"),
                                candidate.replace("&lt;Keyboard&gt;", "&lt;AnotherMethod&gt;"),
                                candidate.replace(required, "Game.Tests.Replacement")):
                    xml.write_text(changed)
                    with self.assertRaises(StageError):
                        read_test_results(xml, baseline=baseline, required_passes=[required])

            xml.write_text(candidate)
            incomplete_evidence = {**saved, "failed_tests": []}
            with self.assertRaises(StageError):
                read_test_results(xml, baseline=incomplete_evidence, required_passes=[required])
            xml.write_text(content)
            self.assertEqual(read_test_results(xml, baseline=incomplete_evidence,
                                               required_passes=[required])["failed"], 1)

    def test_tdd_green_requires_that_the_red_case_passed(self):
        from process_runner import StageError
        from unity_executor import read_test_results

        with test_directory() as root:
            report = root / "result.xml"
            case = "Game.Fixture.RequiresNewBehavior"
            report.write_text(xml_result())
            with self.assertRaises(StageError):
                read_test_results(report, required_passes=[case])
            report.write_text(xml_result().replace('result="Passed" />', f'fullname="{case}" result="Passed" />'))
            self.assertEqual(read_test_results(report, required_passes=[case])["passed"], 1)

    def test_failed_staged_test_can_resume_when_saved_results_match_its_baseline(self):
        from artifacts import task_directory
        from development import DevelopmentWorker
        from unity_executor import read_test_results

        mode, version = "playmode", "2022.3.62f3"
        fixture = "Game.Tests"
        scope = {"assembly": "Tests", "fixtures": [fixture]}
        required = fixture + ".Required"
        content = (
            '<test-run result="Failed(Child)" total="2" passed="1" failed="1">'
            '<test-suite type="Assembly" name="Tests.dll">'
            f'<test-case fullname="{fixture}.Keyboard" classname="{fixture}" result="Failed">'
            '<failure><message>Expected MoveInput</message>'
            '<stack-trace>at Game.Tests+&lt;Keyboard&gt;d__31.MoveNext ()</stack-trace>'
            '</failure></test-case>'
            f'<test-case fullname="{required}" classname="{fixture}" result="Passed" />'
            '</test-suite></test-run>'
        )
        with test_directory() as root:
            worker = DevelopmentWorker.__new__(DevelopmentWorker)
            worker.cfg = SimpleNamespace(logs=root, pools={"pool": SimpleNamespace(policy=SimpleNamespace(max_fixes=3))})
            folder = task_directory(root, "task-id")
            folder.mkdir(parents=True)
            xml = folder / "result.xml"
            xml.write_text(content)
            baseline = {"mode": mode, "scope": scope, "unity_version": version,
                        **read_test_results(xml, scope, capture_baseline=True)}
            task = {
                "task_id": "task-id", "pool_id": "pool", "workflow_mode": "staged-feature",
                "flexible_development": True,
                "status": "failed", "current_stage": "test", "failure_kind": "tests_failed",
                "retry_count": 3, "lease": True, "prepared_commit": "base",
                "revision": "candidate", "compile_report": {"revision": "candidate"},
                "baseline": {"compile": {"unity_version": version}},
                "planning": {"test_baseline": {"commit": "base", "runs": [baseline]},
                             "required_tests": [{"mode": mode, "assembly": "Tests", "fixture": fixture,
                                                 "name": required}]},
                "test_report": {mode: {"status": "tests_failed", "revision": "candidate",
                                       "runs": [{"status": "tests_failed", "scope": scope,
                                                 "unity_version": version, "test_results": xml.name}]}},
            }
            xml.write_text(content.replace("d__31", "d__34"))
            self.assertEqual(worker.next_stage(task), "test")
            xml.write_text(content.replace("MoveInput", "Moved"))
            self.assertIsNone(worker.next_stage(task))
            xml.unlink()
            self.assertIsNone(worker.next_stage(task))

    def test_red_scope_respects_parameterized_fixtures_and_nested_assembly_boundaries(self):
        from unity_tdd import approved_cases, in_test_directories

        fixture = "Game.ReaderFixture"
        case = {"mode": "editmode", "assembly": "Tests", "fixture": fixture,
                "name": fixture + "(2).Reads", "expected_message": "Reader should advance"}
        selection = {"editmode": [{"assembly": "Tests", "fixtures": [fixture]}]}
        self.assertIn(case["name"], approved_cases([case], selection)[("editmode", "Tests")][1])
        named = {**case, "name": fixture + ".Gamepad double tap"}
        self.assertIn(named["name"], approved_cases([named], selection)[("editmode", "Tests")][1])
        ownership = {"test_directories": ["Assets/Tests"], "assembly_boundaries": ["Assets/Tests/Runtime"]}
        self.assertTrue(in_test_directories("Assets/Tests/Test.cs", ownership))
        self.assertFalse(in_test_directories("Assets/Tests/Runtime/Production.cs", ownership))

    def test_strict_green_plan_preserves_approved_fixtures_and_rejects_skips(self):
        from development import validate_lite_candidate_tests
        from process_runner import StageError
        from unity_executor import read_test_results
        from unity_tdd import required_cases

        scope = {"assembly": "Tests", "fixtures": ["Game.UnitTests"]}
        task = {"flexible_development": True, "planning": {"manual_validation": "", "require_all_tests_pass": True,
                                                          "test_selection": {"playmode": [scope]}}}
        ctx = SimpleNamespace(task=task, settings=SimpleNamespace(test_modes=("playmode",)))
        with self.assertRaisesRegex(ValueError, "approved fixtures"):
            validate_lite_candidate_tests(ctx, {"playmode": [{**scope, "fixtures": ["Game.OtherTests"]}]})
        self.assertEqual(required_cases(task, "playmode", scope), [])
        with test_directory() as root:
            report = root / "results.xml"
            report.write_text('<test-run result="Passed" total="2" passed="1" skipped="1">'
                              '<test-case result="Passed" /><test-case result="Skipped" /></test-run>')
            with self.assertRaises(StageError) as failure:
                read_test_results(report, required_passes=required_cases(task, "playmode", scope))
            self.assertEqual(failure.exception.kind, "tdd_green_failed")

    def test_red_compile_failure_reopens_test_authoring(self):
        from process_runner import StageError
        from unity_tdd import prepare_red

        case = {"mode": "editmode", "assembly": "Tests", "fixture": "Game.Tests", "name": "Game.Tests.Runs",
                "expected_message": "New behavior"}
        task = {"implementation_attempt": 0, "test_selection": {"editmode": [{"assembly": "Tests", "fixtures": ["Game.Tests"]}]},
                "tdd_preparation": {"implementation_attempt": 0, "test_tree": "draft", "base_tree": "baseline",
                                    "cases": [case], "test_directories": ["Assets/Tests"]}}
        git = SimpleNamespace(snapshot=lambda *_: SimpleNamespace(tree="draft"))
        ctx = SimpleNamespace(task=task, workspace=SimpleNamespace(git=git), save=lambda **fields: task.update(fields))

        def run(*args, **kwargs):
            raise StageError("compile_failed", "Fix the test source")

        with self.assertRaisesRegex(StageError, "Fix the test source"):
            prepare_red(ctx, {}, run)
        self.assertNotIn("cases", task["tdd_preparation"])
        self.assertEqual(task["tdd_preparation"]["base_tree"], "baseline")

    def test_coverage_only_rework_rejects_new_production_changes(self):
        from process_runner import StageError
        from unity_tdd import assert_test_files_unchanged

        proof = {"implementation_attempt": 1, "runs": [{"failed": 1}], "test_tree": "red-tree",
                 "test_directories": ["Assets/Tests"], "coverage_only": True}
        git = SimpleNamespace(paths_between=lambda *_: ["Assets/Feature.cs"])
        ctx = SimpleNamespace(task={"implementation_attempt": 1, "tdd_red": proof}, workspace=SimpleNamespace(git=git))
        with self.assertRaisesRegex(StageError, "Coverage-only"):
            assert_test_files_unchanged(ctx, "changed-tree")

    def test_nunit_failed_case_label_error_is_a_fixable_test_failure(self):
        from process_runner import StageError
        from unity_executor import read_test_results

        with test_directory() as root:
            report = root / "results.xml"
            report.write_text('<test-run result="Failed" total="1" passed="0" failed="1">'
                              '<test-case fullname="Game.Fixture.Test" result="Failed" label="Error">'
                              '<failure><message>test threw</message></failure></test-case></test-run>')
            with self.assertRaises(StageError) as failure:
                read_test_results(report)
            self.assertEqual(failure.exception.kind, "tests_failed")
            self.assertEqual(failure.exception.result["failed_tests"][0]["message"], "test threw")

    def test_xml_rejects_summary_without_matching_test_cases(self):
        from process_runner import StageError
        from unity_executor import read_test_results

        with test_directory() as root:
            result = root / "results.xml"
            result.write_text('<test-run result="Passed" total="1" passed="1" failed="0" />')
            with self.assertRaises(StageError):
                read_test_results(result)

    def test_missing_test_framework_is_unsupported_before_unity_start(self):
        from process_runner import StageError
        from unity_executor import UnityExecutor

        with test_directory() as project:
            unity = UnityExecutor(SimpleNamespace(project=project))
            with patch.object(unity, "validate"), self.assertRaises(StageError) as failure:
                unity.run(None, "editmode")
            self.assertEqual(failure.exception.kind, "unsupported")
