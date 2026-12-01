"""Worker-owned test-first evidence for staged Unity development."""

import json
import re
from pathlib import PurePosixPath

from process_runner import StageError
from unity_executor import fixture_pattern


TEST_AUTHORING_RULES = """Prepare the RED step of the approved Unity change. Write only tests and their assets
in the approved test assembly directories. Leave production code untouched. Use the actual production
behavior in a named test and return its complete NUnit name and a distinctive assertion message.
Include the runtime observations needed for diagnosis in the assertion message. The Worker will
run it before implementation. Use a null expected_message for additional passing
regression tests. For a coverage-only rework, declare the new cases with null messages and preserve
existing test files. Leave assembly definition and reference files intact."""


def in_test_directories(path, proof):
    roots = set(proof["test_directories"]) | set(proof.get("assembly_boundaries", ()))
    owner = next((str(parent) for parent in PurePosixPath(path).parents if str(parent) in roots), None)
    return owner in proof["test_directories"]


def uses_lite_red(task):
    return bool(task.get("flexible_development") and (task.get("planning") or {}).get("test_before_implementation"))


def requires_red(task):
    if task.get("workflow_mode") != "staged-feature":
        return False
    if task.get("flexible_development"):
        return uses_lite_red(task)
    return not task.get("workflow_id") or bool(task.get("test_selection"))


def required_cases(task, mode, scope):
    if not requires_red(task):
        return None
    return [case["name"] for case in task["tdd_red"]["cases"] if case["mode"] == mode
            and case["assembly"] == scope["assembly"] and case["fixture"] in scope["fixtures"]]


RED_SCOPE_CHANGED = "Tests changed after the verified red step"


def verified_red(ctx):
    proof = ctx.task.get("tdd_red") or {}
    # Lite review rework keeps the original reproduction and verifies it on each candidate.
    proof_attempt = 0 if uses_lite_red(ctx.task) else ctx.task["implementation_attempt"]
    if proof.get("implementation_attempt") != proof_attempt or not proof.get("runs"):
        raise StageError("tdd_red_failed", "This implementation has no verified Unity red step")
    return proof


def assert_test_files_unchanged(ctx, tree):
    proof = verified_red(ctx)
    paths = ctx.workspace.git.paths_between(ctx, proof["test_tree"], tree)
    if proof.get("coverage_only") and paths:
        raise StageError("tdd_scope_invalid", "Coverage-only rework changed the workspace after adding tests")
    if any(in_test_directories(path, proof) for path in paths):
        raise StageError("tdd_scope_invalid", RED_SCOPE_CHANGED)
    return proof


def revalidate_red(ctx, candidate, validate):
    proof = verified_red(ctx)
    if not uses_lite_red(ctx.task) or proof.get("coverage_only"):
        raise StageError("tdd_scope_invalid", RED_SCOPE_CHANGED)
    git = ctx.workspace.git
    paths = [path for path in git.paths_between(ctx, proof["test_tree"], candidate)
             if in_test_directories(path, proof)]
    if not paths or any(not path.lower().endswith(".cs") for path in paths):
        raise StageError("tdd_scope_invalid", RED_SCOPE_CHANGED, result={"test_paths": paths})
    tree = git.replace_test_sources(ctx, proof["test_tree"], candidate, paths)
    if set(git.paths_between(ctx, proof["test_tree"], tree)) != set(paths):
        raise StageError("tdd_scope_invalid", "The isolated red tree differs outside the revised test sources")

    cases = [case for case in proof["cases"] if case["expected_message"] is not None]
    groups = approved_cases(cases, ctx.task["test_selection"])
    if not groups:
        raise StageError("tdd_red_failed", "Red revalidation requires approved failing cases")
    runs = []
    with git.red_test_checkout(ctx, tree) as checkout:
        for (mode, assembly), (fixtures, failures) in groups.items():
            scope = {"assembly": assembly, "fixtures": sorted(fixtures)}
            report = validate(ctx, checkout, mode, tree, scope=scope, expected_failures=failures)
            runs.append({"scope": scope, **report})
    # The resident checkout stayed leased while the isolated editor ran.
    if git.snapshot(ctx, ctx.task).tree != candidate:
        raise StageError("workspace_changed", "Candidate changed during red revalidation")
    return {**proof, "test_tree": tree, "red_tree": tree, "runs": runs,
            "previous_test_tree": proof["test_tree"], "previous_runs": proof["runs"]}


def approved_cases(cases, selection):
    scopes = {}
    for case in cases:
        mode, assembly, fixture = (case[key] for key in ("mode", "assembly", "fixture"))
        name, expected = case["name"], case["expected_message"]
        allowed = any(scope["assembly"] == assembly and fixture in scope["fixtures"]
                      for scope in selection.get(mode, ()))
        if not allowed or not re.fullmatch(fixture_pattern(fixture), name) or (expected is not None and not expected.strip()):
            raise StageError("tdd_scope_invalid", "Red test case is outside the approved Unity test scope")
        fixtures, failures = scopes.setdefault((mode, assembly), (set(), {}))
        if name in failures:
            raise StageError("tdd_scope_invalid", "Red test case was declared more than once")
        fixtures.add(fixture)
        failures[name] = expected
    return scopes


def prepare_red(ctx, briefing, run_unity):
    task, git = ctx.task, ctx.workspace.git
    current = git.snapshot(ctx, task).tree
    attempt = task["implementation_attempt"]
    previous = task.get("tdd_red") or {}
    if previous.get("implementation_attempt") == attempt:
        return assert_test_files_unchanged(ctx, current)
    selection = task["test_selection"]
    draft = task.get("tdd_preparation") or {}
    if draft.get("implementation_attempt") != attempt:
        if attempt and current != task.get("rework_base_tree"):
            raise StageError("workspace_changed", "Workspace differs from the candidate being reworked")
        assemblies = {scope["assembly"] for scopes in selection.values() for scope in scopes}
        directories, boundaries = git.test_directories(ctx, current, assemblies)
        draft = {"implementation_attempt": attempt, "base_tree": current, "test_directories": directories,
                 "assembly_boundaries": boundaries}
        ctx.save(tdd_preparation=draft)

    if "cases" not in draft:
        current_paths = git.paths_between(ctx, draft["base_tree"], current)
        if any(not in_test_directories(path, draft) for path in current_paths):
            raise StageError("workspace_changed", "Workspace contains changes outside the pending test authoring scope")
        result = ctx.workspace.agent.prepare_tdd_tests(ctx, TEST_AUTHORING_RULES + "\n\n" + json.dumps(
            {**briefing, "test_directories": draft["test_directories"], "previous_red_cases": previous.get("cases", [])},
            ensure_ascii=False))
        after = git.snapshot(ctx, ctx.task, check_meta=True).tree
        paths = git.paths_between(ctx, draft["base_tree"], after)
        if any(not in_test_directories(path, draft)
               or path.casefold().endswith((".asmdef", ".asmref", ".asmdef.meta", ".asmref.meta")) for path in paths):
            raise StageError("tdd_scope_invalid", "Production code or assembly ownership changed during Unity test authoring")
        cases = result["cases"]
        if not cases or not any(path.casefold().endswith(".cs") for path in paths):
            raise StageError("tdd_red_failed", "Author Unity test source and declare the cases for this change")
        approved_cases(cases, selection)
        if all(case["expected_message"] is None for case in cases):
            if not previous.get("runs"):
                raise StageError("tdd_red_failed", "New behavior needs a failing Unity test before implementation")
            if any(git.git(ctx, "cat-file", "-e", f"{draft['base_tree']}:{path}", allowed=(0, 128))[0] == 0
                   for path in paths):
                raise StageError("tdd_scope_invalid", "Coverage-only rework must preserve the existing test files")
            if {case["name"] for case in cases} & {case["name"] for case in previous["cases"]}:
                raise StageError("tdd_scope_invalid", "Coverage-only rework must declare new test cases")
            proof = {**previous, **draft, "test_tree": after, "coverage_only": True, "cases": [*previous["cases"], *cases],
                     "skills": {name: result[name] for name in ("superpowers", "ponytail") if name in result}}
            ctx.save(tdd_red=proof, tdd_preparation=None)
            return proof
        draft = {**draft, "cases": cases, "test_tree": after,
                 "skills": {name: result[name] for name in ("superpowers", "ponytail") if name in result}}
        ctx.save(tdd_preparation=draft)
    elif current != draft["test_tree"]:
        raise StageError("workspace_changed", "The pending Unity red step no longer matches the workspace")

    groups = approved_cases([case for case in draft["cases"] if case["expected_message"] is not None], selection)
    runs = list(draft.get("runs", []))
    for (mode, assembly), (fixtures, failures) in list(groups.items())[len(runs):]:
        scope = {"assembly": assembly, "fixtures": sorted(fixtures)}
        try:
            report = run_unity(ctx, mode, draft["test_tree"], scope=scope, expected_failures=failures)
        except StageError as error:
            if error.kind in {"tdd_red_failed", "compile_failed"}:
                ctx.save(tdd_preparation={key: value for key, value in draft.items()
                                          if key not in {"cases", "test_tree", "runs", "skills"}})
            raise
        runs.append({"scope": scope, **report})
        ctx.save(tdd_preparation={**draft, "runs": runs})
    proof = {**draft, "runs": runs, "red_tree": draft["test_tree"]}
    ctx.save(tdd_red=proof, tdd_preparation=None)
    return proof
