# Unity Feature Lite Git Naming Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans or superpowers:subagent-driven-development to run the approved plan. Record progress in the checkboxes.

**Goal** Make new Feature Lite branches and all Worker-created commits readable in Git, including distinct subjects for each rework.

**Architecture** Persist task naming before the first Lite checkout. Reuse the development agent response for round-specific subjects, bind the subject to the candidate, and fall back to paths from the verified Git diff. Use the existing checkpoint, branch, and approval checks.

**Tech Stack** Python 3.11+, Pydantic, unittest, Git, Windows Unity Worker.

**Spec** `docs/superpowers/specs/2026-12-01-feature-lite-readable-git-design.md`

## Global Constraints

- Branches use `ai/task-<英文摘要>-<完整任务 UUID 去除连字符>`. The slug is lowercase ASCII letters, digits and single hyphens, at most 48 characters. The task title is a single line, at most 60 characters.
- Mark only new Lite tasks with naming version 2. Existing Lite tasks and seven-stage tasks keep resolving their recorded refs and evidence.
- Prepare can make one short naming call if the requirement needs an English summary. Each development or rework candidate uses the existing agent call. Use the current Codex permission helpers and pypinyin fallback.
- Keep the six-node graph, request shape, Git ref identity checks, and SHA-based approval binding. Tests use a disposable bare Git remote. Run Windows Unity EditMode or PlayMode outside the sandbox if exercising the Editor.

## Review Focus

- Prepare interrupted after assignment checkout must reuse the persisted name and fetched base. Add the interrupted hydration test in Task 1.
- A different task, or a different slug with the same UUID, must fail exact branch binding. Add the branch matching and relay checks in Task 1.
- Missing or invalid naming output must fall back after redaction. Stop on cancellation and uncertain process exit. Add the failure classification cases in Task 1.
- A subject saved for a different parent, tree, or round must fall back to paths from the current round. Add the stale and missing output cases in Task 2.
- A checkpoint published before adoption or report persistence must retain its commit SHA and subject on retry. Extend the interrupted adoption test in Task 2.

## Files

- `git_naming.py` owns name cleaning, task metadata lookup, branch binding, and task commit formatting.
- `codex_executor.py` owns task naming and implementation output contracts.
- `development.py` owns the prepare, design, and verified checkpoint transitions. `direct_merge.py` already formats merges through `task_commit_message`.
- `tests/test_git_naming.py`, `tests/test_lite_planning.py`, `tests/test_lite_workflow.py`, and `tests/test_planning_context.py` cover contracts and the real local Git history.

## Task 1 — Freeze a readable branch at prepare

**Interfaces**

- In `git_naming.py`, add `LITE_GIT_NAMING_VERSION = 2` and `task_git_metadata(task: dict) -> dict`. Version 2 reads `git_naming` with `git_title` and `git_branch`. Existing tasks read `clarification`.
- In `codex_executor.py`, add `AgentExecutor.name_lite_task(ctx, requirement: str) -> dict` and the matching Codex method. Output has two string fields `git_title` and `git_slug`.
- In `development.py`, add `DevelopmentWorker.lite_task_branch(self, ctx) -> str`, called before `GitWorkspace.prepare`. The method resolves the legacy branch or persists and returns the version 2 branch.

- [ ] Add a failing test `test_lite_prepare_freezes_readable_branch_before_checkout` using `LiteWorkflowTests`. Give the fake agent a naming method and use the requirement `连续创作时保留 WorkWindow 创作面板`. Assert the naming call count is 1, `git branch --show-current` and the prepare artifact both equal `ai/task-keep-workwindow-creation-panel-<32 hex digits>`, and the branch suffix is this task's UUID. In `test_prepare_retry_keeps_selected_base_after_hydration_failure`, assert the persisted name and assignment survive the interruption, then assert retry reused both despite the remote base advancing.
- [ ] Add `test_lite_prepare_names_legacy_and_unavailable_model_tasks` with a persisted version 1 task, a short ASCII requirement, and a Chinese requirement with missing, invalid, or unavailable model output. Assert the first keeps the UUID-only ref, the second derives its slug without a model, and the third has a sanitized pinyin ref. Include a cancellation case that leaves no new branch. Add exact branch-matching tests for the same UUID with the wrong slug and a different UUID, plus a Lite relay case that accepts the matching readable prepare ref and rejects a different implementation ref.
- [ ] Run `PYTHONPATH=tests python -m unittest -v test_git_naming test_lite_workflow test_planning_context`. Confirm new assertions fail on the UUID-only path or missing new interface.
- [ ] Implement `task_git_metadata` and use it in `matches_task_branch` and `task_commit_message`. For version 2, require the recorded valid ref for this task. The legacy lookup keeps its existing fallback. Preserve the UUID-derived internal direct-merge pin.
- [ ] Implement `name_lite_task` with the strict Codex schema. Reuse the read-only session machinery in a job-local empty directory. Pass only a redacted requirement limited to 2,000 characters and a short prompt. Cap the naming session at 30 seconds or the configured Codex timeout, whichever is smaller. In `test_lite_planning.py`, exercise the empty working directory, read-only permissions, strict two-field schema, and input.
- [ ] Implement `lite_task_branch`. Use version 2 in `new_task` only when `workflow_id` selects Lite. Use the existing `task_git_names` helper with sanitized inputs. Apply a deterministic slug to a single trimmed ASCII heading of at most 48 characters with letters, digits, spaces and hyphens. Otherwise attempt naming once and handle unavailable schema, invalid output, and known terminated failures as fallback. Propagate cancellation and recovery-required errors. Recheck the persisted ref before use and verify that the first `prepare_assignment` records the same value. Keep the original prepare response fields. Validate the Git ref and preserve existing remote lease checks.
- [ ] Rerun the focused suites, including `test_lite_planning` and `test_planning`. Commit the branch naming and compatibility tests as `feat: name Unity Feature Lite task branches from requirements`.

## Task 2 — Record what each Git commit changed

**Interfaces**

- Extend `task_commit_message(task: dict, action: str, *, attempt: int | None = None, subject: str | None = None) -> str | None`. The explicit subject replaces the task title for that commit. Existing callers keep their signatures and behavior.
- In `codex_executor.py`, use the existing implementation schema plus a nullable `git_subject` string for version 2 Lite implementations. Treat missing or malformed optional subject data as unavailable.
- In `development.py`, add `DevelopmentWorker.lite_checkpoint_message(self, ctx, snapshot, parent: str) -> str`. This reads `implementation_result.git_summary` with `subject`, `parent`, `tree`, and `attempt`. The fallback uses `git.paths_between(ctx, parent, snapshot.tree)`.

- [ ] Extend `test_prepare_plan_candidate_and_approved_merge` to create the task with the Chinese requirement `更新问候语美术说明` and a matching fake naming response. Read the actual subjects on the fixture repositories and assert `基线：恢复 1 个 Unity .meta 文件`, `设计：更新问候语美术说明`, `实现：更新美术说明中的问候语`, `返工：补充美术说明的修订措辞`, `返工：采用最终版美术问候语`, and `合入：更新问候语美术说明`. Read the task and round trailers and verify the parent chain and published ref. Retain the existing approval binding, report retry and release checks, and the separate PlayMode fixture.
- [ ] Add `test_lite_checkpoint_messages_fall_back_to_current_paths` with missing, malformed, redacted, and mismatched parent, tree or attempt inputs. When this round only changes `hello.txt`, assert `返工：更新 hello.txt` even if earlier commits changed unrelated files. Extend `test_development_and_rework_can_change_test_assemblies_and_verify_the_final_scope` to assert SHA and subject survive the interrupted adoption.
- [ ] Run `PYTHONPATH=tests python -m unittest -v test_lite_workflow test_git_naming test_lite_planning`. Confirm the baseline generic subjects and missing candidate-bound metadata fail the new assertions.
- [ ] Add the version 2 implementation subject to the existing agent invocation. Request a single concise Chinese line describing the round's actual changes relative to its parent. When a compile repair runs in the same round, supply the prior same-parent result or the changed paths and ask for the whole round. Persist the cleaned subject alongside the result, parent, candidate tree and round. Keep the original result schema for earlier modes. Add a schema test checking missing subject data leaves implementation valid.
- [ ] Implement the formatter and `lite_checkpoint_message` for verifiable subjects. Fold whitespace, remove control characters, apply redaction before and after normalization, and cap the change summary at 60 characters. Reject empty or sanitized-away output. The fallback uses safe basenames from the parent-to-tree paths with an actual change count when useful. Use `实现` for the first round and `返工` for later rounds. Stamp the resolved message into the existing checkpoint operation and reuse its recorded SHA on retry.
- [ ] Format version 2 plan and baseline repair commits through `task_commit_message`. Use the task title for the plan and the verified count for a baseline repair, with the task trailer. Direct merge uses Task 1's metadata lookup. Exercise existing mainline and legacy fallbacks.
- [ ] Rerun `PYTHONPATH=tests python -m unittest -v test_lite_workflow test_lite_git test_git_naming test_lite_planning test_planning test_workflow test_workflow_approval test_direct_merge test_planning_context test_loopforge`. Confirm no failures. Commit as `feat: describe verified Unity Feature Lite commits`.

## Final verification

- [ ] Run `python -m unittest discover -s tests -v` with `requirements-dev.txt`. Record passes, skips, and environment-specific failures. Reproduce any unrelated failure on the original Worker base before attributing it.
- [ ] Inspect the real refs and commit messages from the disposable end-to-end Git fixture. Verify two genuinely distinct rework commits, matching approval and delivery SHAs, and no extra model calls in the implementation path.
- [ ] Run `git diff --check main...HEAD`. Obtain an independent branch review covering retries, ref binding, metadata sanitization and the existing seven-stage flow. Record the reviewed commit and verification outcome before selecting how to integrate the branch.
