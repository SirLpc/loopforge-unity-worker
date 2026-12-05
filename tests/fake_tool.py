"""Subprocess stand-in for CLI tests. Reads only fixture inputs."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path


root = Path(sys.argv[1])
args = sys.argv[2:]


def argument(name):
    return args[args.index(name) + 1]


if "-batchmode" in args:
    assert "UNITY_WORKER_TOKEN" not in os.environ
    assert "UNITY_WORKER_APPROVAL_TOKEN" not in os.environ
    log = Path(argument("-logFile"))
    with log.open("w", encoding="utf-8") as file:
        file.write("Initialize engine version: 2022.3.62f3 (sandbox fixture)\n")
        file.write("Asset Pipeline Refresh\n")
        if (root / "license_fail").exists():
            file.write("No valid Unity Editor license found\n")
        if (root / "broken_compile").exists():
            file.write("Assets/MyClass.cs(3,1): error CS1002: ; expected\n")
        if "-quit" in args:
            file.write("Exiting batchmode successfully now!\n")
    if "-runTests" in args:
        assert "-quit" not in args
        target = Path(argument("-projectPath")) / "Assets/TddTests/GreetingTest.cs"
        expected_base = root / "expected-merge-test-head"
        if expected_base.exists() and not target.is_file():
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=target.parents[2], text=True).strip()
            assert head == expected_base.read_text().strip()
        failed = (root / "broken_tests").exists()
        if target.is_file():
            greeting = (Path(argument("-projectPath")) / "hello.txt").read_text().strip()
            failed = failed or greeting != target.read_text().strip()
        failure = "<failure><message>Expected updated greeting</message></failure>" if failed else ""
        outcome = "Failed" if failed else "Passed"
        case = f'<test-case result="{outcome}" />'
        extra_passes = 0
        extra_failures = 0
        if "-assemblyNames" in args:
            case_name = "OtherTest" if (root / "omitted_test").exists() else "Runs"
            extra = ""
            if "Game\\.CandidateCoverage" in argument("-testFilter"):
                assert target.with_name("CandidateCoverage.cs").is_file()
                extra = ('<test-case result="Passed" fullname="Game.CandidateCoverage.Runs" '
                         'classname="Game.CandidateCoverage" />')
                extra_passes = 1
            baseline_case = Path(argument("-projectPath")) / "keyboard-regression.txt"
            if baseline_case.is_file() and any(re.fullmatch(pattern, "Game.UnitTests.Keyboard")
                                                for pattern in argument("-testFilter").split(";")):
                from xml.sax.saxutils import escape
                extra += ('<test-case result="Failed" fullname="Game.UnitTests.Keyboard" classname="Game.UnitTests">'
                          f'<failure><message>{escape(baseline_case.read_text().strip())}</message></failure></test-case>')
                extra_failures = 1
            case = (f'<test-suite type="Assembly" name="{argument("-assemblyNames")}.dll">'
                    f'<test-case result="{outcome}" fullname="Game.UnitTests.{case_name}" classname="Game.UnitTests">{failure}</test-case>'
                    f'{extra}</test-suite>')
        Path(argument("-testResults")).write_text(
            f'<test-run result="{"Failed" if extra_failures else outcome}" total="{1 + extra_passes + extra_failures}" '
            f'passed="{int(not failed) + extra_passes}" failed="{int(failed) + extra_failures}">'
            f'{case}</test-run>', encoding="utf-8",
        )
        if extra_failures:
            sys.exit(2)
elif args == ["--version"]:
    print("codex-cli 0.172.0 (fixture)")
elif args == ["exec", "--help"]:
    print("--strict-config --ignore-user-config --ignore-rules --output-last-message --output-schema --json --skip-git-repo-check")
elif args == ["sandbox", "--help"]:
    print("--include-managed-config --permission-profile")
elif "sandbox" in args:
    print("UNITY_SANDBOX_OK")
else:
    prompt = sys.stdin.read()
    assert "UNITY_WORKER_TOKEN" not in os.environ
    is_review = "--skip-git-repo-check" in args
    if is_review:
        assert Path.cwd() != root / "project"
        assert '":minimal"="read"' in " ".join(args)
        verdict = "pass"
        if (root / "review_once").exists():
            verdict = "request_changes"
            (root / "review_once").unlink()
        output = {"verdict": verdict, "summary": "Fixture review", "issues": []}
    else:
        assert Path.cwd() == root / "project"
        if (root / "slow_codex").exists():
            time.sleep(30)
        if (root / "codex_fail").exists():
            sys.exit(7)
        assert "greeting" in prompt
        (Path.cwd() / "hello.txt").write_text("updated\n")
        output = {"success": True, "summary": "Greeting changed", "changed_files": ["hello.txt"],
                  "implementation_notes": [], "known_issues": []}
    print(json.dumps({"type": "thread.started", "thread_id": "review-id" if is_review else "impl-id"}))
    Path(argument("--output-last-message")).write_text(json.dumps(output), encoding="utf-8")
