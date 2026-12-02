"""Persist and execute the fixed Unity development stages under one worker lease."""

import hashlib
import json
import logging
import threading
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import get_args
from uuid import uuid4

from artifacts import RunContext, log_page, redact_git_text, redact_text, safe_child
from codex_executor import (
    FLEXIBLE_REVIEW_RULES, IMPLEMENT_RULES, LITE_DESIGN_SKILL_FILES, LITE_DEVELOPMENT_SKILL_FILES, REVIEW_RULES,
    STAGED_FEATURE_REVIEW_RULES, AgentExecutor, CodexExecutor,
)
from direct_merge import DirectMergeGit, can_abandon_merge, land_approved, recover_merge_checkout
from git_naming import (
    LITE_GIT_NAMING_VERSION, clean_git_subject, legacy_task_branch, matches_task_branch, short_english_slug,
    task_commit_message, task_git_metadata, task_git_names, valid_task_branch,
)
from git_workspace import GitWorkspace, task_checkout
from pool_scheduler import PoolScheduler, RequestConflict
from integrations.loopforge.worker_client import lite_planning_profile, manual_retest_result
from process_runner import ProcessRunner, StageError
from planning import assert_baseline, clarify_requirements, investigate, investigate_lite, validate_lite_test_selection
from pull_requests import HostedPullRequests
from review_ocr import OCR_REVIEW_RULES, collect_ocr_evidence, validate_ocr_coverage
from task_store import Store, now, signature
from unity_executor import UnityExecutor, assert_unity_closed
from unity_tdd import (
    RED_SCOPE_CHANGED, assert_test_files_unchanged, in_test_directories, prepare_red, required_cases, requires_red,
    revalidate_red,
    uses_lite_red,
)
from worker_config import (
    FEATURE_AUTO_REWORK_LIMITS, FEATURE_TOTAL_REWORK_LIMIT, Settings, check_slot, legacy_service, validate_test_selection,
)
from workflow_approval import authenticate_approval, check_freshness
from workspace_storage import CacheName, clean_cache, cleanup_remnants, measure_directory, volume_usage


STAGES = {
    "prepare": ("preparing", "prepared"),
    "implement": ("implementing", "implemented"),
    "compile": ("compiling", "compiled"),
    "test": ("testing", "tested"),
    "review": ("reviewing", "reviewed"),
    "fix": ("fixing", "implemented"),
    "commit": ("committing", "delivered"),
}
NEXT_STAGE = {"created": "prepare", "prepared": "implement", "implemented": "compile",
              "compiled": "test", "tested": "review"}
FIXABLE = {"compile_failed", "tests_failed", "review_changes", "asset_metadata", "tdd_green_failed", "tdd_red_failed",
           "test_scope_invalid"}
TERMINAL = {"completed", "cancelled", "failed"}
RETRYABLE = {"git_failed", "timeout", "unity_changed", "workspace_in_use", "license_failed", "package_failed",
             "startup_failed", "test_execution_failed", "not_run", "unsupported", "review_blocked", "dirty_workspace",
             "push_conflict"}
MERGE_RETRYABLE = {"git_failed", "timeout", "workspace_in_use", "license_failed", "package_failed", "startup_failed",
                   "test_execution_failed", "push_failed", "recovered", "report_io_failed"}

REWORK_RETRYABLE = {"git_failed", "timeout", "workspace_in_use", "dirty_workspace", "workspace_changed",
                    "unsupported", "recovered", "report_io_failed", "skills_unavailable", "license_failed",
                    "package_failed", "startup_failed", "test_execution_failed", "tdd_red_failed"}


class TaskNotFound(Exception):
    pass


class SlotNotFound(Exception):
    pass


def publishable(job):
    return {key: value for key, value in job.items() if key not in {"signature", "request_id", "abandonment_outcome"}}


def check_predecessor(task, after_job):
    if after_job is not None and task.get("workflow_mode") == "staged-feature" and task["job_id"] != str(after_job):
        raise RequestConflict("Worker advanced past the expected predecessor")


def plan_binding(task):
    return {"slot_id": task["slot_id"], "base_commit": task["base_commit"],
            "plan_digest": task["planning"]["plan_digest"]}


def freeze_plan(task):
    plan = task["planning"]
    task.update(status="pending", current_stage="plan_accepted", plan=plan["plan"],
                acceptance_criteria=plan["acceptance_criteria"], approved_plan_digest=plan["plan_digest"])
    if plan["test_selection"] or task.get("workflow_id"):
        task["test_selection"] = plan["test_selection"]


def validation_reset(task):
    fields = dict(approved_revision=None, approval=None, compile_report=None, test_report=None, review_result=None)
    if task.get("workflow_mode") == "staged-feature":
        fields["verification"] = None
    return fields


def validate_lite_candidate_tests(ctx, selection):
    flexible = bool(ctx.task.get("flexible_development"))
    planning = ctx.task["planning"]
    if uses_lite_red(ctx.task) and selection != planning["test_selection"]:
        raise ValueError("Keep the approved fixture scope for tests run before implementation")
    if flexible and not selection and planning.get("test_selection"):
        raise ValueError("Provide the final test scope for a task planned with automated tests")
    allowed = dict.fromkeys(ctx.settings.test_modes) if flexible else ctx.settings.test_assemblies
    validate_lite_test_selection(selection, allowed, planning["manual_validation"], allow_unlisted_assemblies=flexible)


def workflow_pr_outcome(task, error, timestamp):
    if error is None:
        return dict(status="completed", current_stage="delivered", stage_result=task["delivery"],
                    finished_at=timestamp, failure_kind=None, error_message=None, exit_code=0)
    if error.kind == "pr_failed":
        message = str(error)
        return dict(status="failed", finished_at=timestamp, failure_kind=error.kind, error_message=message,
                    exit_code=error.exit_code, pr_error=message,
                    delivery={**task["delivery"], "mr_status": "failed", "pr_error": message})
    return {}


def stage_finalizes_with_job(task, action):
    stage = task["current_stage"]
    return task.get("workflow_mode") == "staged-feature" and (
        (action == "rework" and stage == "fix") or (action in {"run", "test"} and stage == "test")
        or (action == stage and stage in {"compile", "review"})
        or (task.get("workflow_id") and action == stage == "prepare")
    )


def is_review_rework(task):
    review = task.get("rework_review") or {}
    return (task.get("rework_pending") and review.get("verdict") == "request_changes"
            and review.get("revision") == task.get("rework_base_tree"))


def needs_red_revalidation(task, *, review_rework=False):
    if not (uses_lite_red(task) and task["current_stage"] == "fix" and task["lease"]
            and task.get("approved_plan_digest") and (task.get("tdd_red") or {}).get("runs")
            and bool(task.get("rework_pending")) == review_rework and not task.get("commit_sha")):
        return False
    if review_rework and not is_review_rework(task):
        return False
    failure = task["failure_kind"]
    if task.get("red_revalidation_tree") or task.get("resume_red_revalidation"):
        return failure in RETRYABLE | {"recovered"}
    return failure == "tdd_scope_invalid" and task["error_message"] == RED_SCOPE_CHANGED


def local_fix_count(task):
    # The stored total includes one correction for each admitted workflow rework.
    workflow_reworks = task.get("implementation_attempt", 0) if task.get("workflow_mode") == "staged-feature" else 0
    return task["retry_count"] - workflow_reworks


class DevelopmentWorker:
    def __init__(self, settings, runner=None, agent: AgentExecutor | None = None, pr_adapter=None, *, unavailable=None):
        self.cfg = legacy_service(settings) if isinstance(settings, Settings) else settings
        self.runner = runner or ProcessRunner()
        self.adapters = {pool.id: HostedPullRequests.from_pool_config(pool.pr) if pool.pr else
                         pr_adapter if pool.id == self.cfg.default_pool else None
                         for pool in self.cfg.pools.values()}
        delivery = {pool_id: [adapter.provider, adapter.api, adapter.repository]
                    for pool_id, adapter in self.adapters.items() if isinstance(adapter, HostedPullRequests)}
        self.store = Store.open_service(self.cfg, delivery=delivery)
        self.marker = safe_child(self.cfg.logs, "active.lock")
        self.guard = threading.RLock()
        self.active = {}
        self.maintenance = set()
        self.cleanup_remnants = {}
        self.stopping = False
        self.store.recover_interrupted()
        self.workspaces = {}
        rejected = dict(unavailable or {})
        self.scheduler = PoolScheduler(self, rejected)
        slots = self.cfg.slots
        for slot in slots.values():
            cfg = replace(slot.settings, sibling_checkouts=tuple(peer.settings.checkout for peer in slots.values()
                                                                  if peer.id != slot.id))
            git = GitWorkspace(cfg)
            unity = UnityExecutor(cfg, permit=self.scheduler.unity_permit, git_workspace=git)
            self.workspaces[slot.id] = SimpleNamespace(git=git, unity=unity,
                                                        agent=agent or CodexExecutor(cfg), settings=cfg)
            if slot.id not in rejected:
                self.check_cleanup_remnants(slot.id, cfg.project)
            if not self.cfg.implicit and slot.id not in rejected:
                with self.store.connect() as db:
                    leased = self.store.slot_lease(db, slot.id) is not None
                if error := check_slot(slot, leased=leased):
                    rejected[slot.id] = error

    def start(self):
        self.scheduler.start()

    def check_cleanup_remnants(self, slot_id, project):
        try:
            remnants = cleanup_remnants(project)
            if not remnants:
                return
            reason = "cleanup_remnant"
        except (OSError, StageError):
            remnants = ()
            reason = "workspace_unavailable"
        with self.guard:
            self.scheduler.unavailable[slot_id] = reason
            if remnants:
                self.cleanup_remnants[slot_id] = [str(path) for path in remnants]

    def shutdown_when_idle(self):
        with self.guard:
            self.stopping = True
            return not self.active and not self.maintenance

    def close(self):
        with self.guard:
            self.stopping = True
            active = list(self.active.values())
            for _, cancel in active:
                cancel.set()
        self.scheduler.close()
        self.scheduler.wake_editors()
        deadline = time.monotonic() + 8
        for thread, _ in active:
            thread.join(max(0, deadline - time.monotonic()))

    def clean_output(self, value):
        if isinstance(value, str):
            return redact_text(value, self.cfg.secrets)
        if isinstance(value, list):
            return [self.clean_output(item) for item in value]
        if isinstance(value, dict):
            return {key: self.clean_output(item) for key, item in value.items()}
        return value

    def redact_git_metadata(self, value: str) -> str:
        return redact_git_text(value, self.cfg.secrets)

    def task(self, task_id, *, include_rework=False):
        with self.store.connect() as db:
            if include_rework:
                db.execute("BEGIN")
            task = self.require_task(db, task_id)
            if include_rework and task.get("workflow_mode") == "staged-feature":
                if task["status"] == "failed" and task.get("failure_kind") == "review_changes":
                    request = {"workflow_run_id": task["workflow_run_id"],
                               "implementation_attempt": task["implementation_attempt"] + 1, "feedback": ""}
                    try:
                        self.check_action(db, task, "rework", request, after_job=task["job_id"])
                    except RequestConflict:
                        pass
                    else:
                        task["rework_job_id"] = task["job_id"]
            return task

    def recovered_delivery_release(self, db, task):
        if (task.get("workflow_mode") != "staged-feature" or task["current_stage"] != "delivered"
                or task["status"] != "failed" or task.get("failure_kind") != "recovered"):
            return False
        confirmed = False
        for job_id, action, status, _ in self.store.staged_job_history(db, task["task_id"]):
            if action == "release":
                if status == "recovery_required" and self.store.recovery_after(db, task["task_id"], job_id):
                    confirmed = True
            elif action != "recover":
                return confirmed and action in {"commit", "pr", "merge"} and status == "succeeded"
        return False

    def job(self, job_id):
        with self.store.connect() as db:
            if job := self.store.job(db, job_id):
                return publishable(job)
        raise TaskNotFound

    def staged_operation(self, task_id, request_id):
        with self.store.connect() as db:
            task = self.require_task(db, task_id)
            if task.get("workflow_mode") != "staged-feature":
                raise TaskNotFound
            job = self.store.request(db, request_id)
            if not job or job["task_id"] != task_id:
                return {"job": None, "recovered_by": None}
            recovered = None
            if job["status"] == "recovery_required":
                recovered = self.store.recovery_after(db, task_id, job["job_id"])
            return {"job": publishable(job), "recovered_by": recovered}

    def pools(self):
        with self.store.connect() as db:
            return [self.scheduler.pool_status(db, pool) for pool in self.cfg.pools.values()]

    def storage_overview(self) -> dict:
        with self.guard:
            pools = self.pools()
            maintenance = self.maintenance.copy()
            remnants = self.cleanup_remnants.copy()
        slots = self.cfg.slots
        for pool in pools:
            for slot in pool["slots"]:
                if slot["id"] in maintenance:
                    slot["status"] = "maintenance"
                if slot["id"] in remnants:
                    slot["cleanup_remnants"] = remnants[slot["id"]]
                path = slots[slot["id"]].settings.checkout
                slot.update(path=str(path), volume=volume_usage(path))
        state = {"path": str(self.cfg.logs), "volume": volume_usage(self.cfg.logs)}
        return self.clean_output({"pools": pools, "state": state})

    def storage_measure(self, slot_id: str | None = None, cache: CacheName | None = None) -> dict:
        if slot_id is None:
            root, groups = self.cfg.logs, {}
        else:
            slot = self.cfg.slots.get(slot_id)
            if slot is None:
                raise SlotNotFound
            if cache is None:
                root = slot.settings.checkout
                groups = {name: slot.settings.project / name for name in get_args(CacheName)}
                groups[".git"] = root / ".git"
            else:
                root = slot.settings.project / cache
                groups = {cache: root}
        return self.clean_output({**measure_directory(root, groups), "volume": volume_usage(root)})

    def clean_storage(self, slot_id: str, cache: CacheName) -> dict:
        logger = logging.getLogger("uvicorn.error")
        with self.guard:
            workspace = self.workspaces.get(slot_id)
            if workspace is None:
                raise SlotNotFound
            label = self.clean_output(f"{slot_id}/{cache}")
            logger.info("Cache cleanup requested for %s", label)
            with self.store.connect() as db:
                if self.stopping or self.scheduler.slot_blocked(slot_id) or self.store.slot_lease(db, slot_id):
                    logger.info("Cache cleanup blocked for %s", label)
                    raise RequestConflict("Worker busy or blocked")
            self.maintenance.add(slot_id)
        try:
            with TemporaryDirectory(prefix="cache-probe-", dir=self.cfg.logs) as temporary:
                directory = Path(temporary)
                def run(argv, label, **kwargs):
                    return self.runner.run(argv, prefix=directory / label, **kwargs)
                result = clean_cache(workspace.git, SimpleNamespace(directory=directory, run=run), cache)
            logger.info("Cache cleanup %s for %s", result["status"], label)
            return self.clean_output(result)
        except StageError as error:
            logger.info("Cache cleanup failed for %s (%s)", label, error.kind)
            raise
        except OSError as error:
            logger.info("Cache cleanup failed for %s (filesystem error)", label)
            raise StageError("cleanup_failed", "Could not complete cache maintenance") from error
        finally:
            self.check_cleanup_remnants(slot_id, workspace.settings.project)
            with self.guard:
                self.maintenance.remove(slot_id)
                self.scheduler.wake.set()

    def worker(self, *, legacy=False):
        with self.store.connect() as db:
            pool = self.scheduler.pool_status(db, self.cfg.pools[self.cfg.default_pool])
        slots = pool["slots"]
        if legacy:
            slots = [slot for slot in slots if slot["id"] == self.cfg.legacy_slot]
        states = {slot["status"] for slot in slots}
        status = "idle" if "idle" in states else "leased" if "leased" in states else "recovery_required"
        leased = [slot for slot in slots if slot["task_id"]]
        current = leased[0] if len(leased) == 1 else {}
        capabilities = []
        if self.cfg.legacy.workflow_approval_key and not legacy:
            capabilities = ["staged-feature", "staged-feature-checkpoints", "staged-feature-direct-merge"]
            if self.cfg.legacy.superpowers_skills and self.cfg.legacy.ponytail_skill:
                capabilities.append("staged-feature-tdd")
                configured = self.cfg.legacy
                if (configured.ocr_exe and configured.ponytail_skill.is_file()
                        and all((configured.superpowers_skills / name).is_file()
                                for name in (*LITE_DESIGN_SKILL_FILES, *LITE_DEVELOPMENT_SKILL_FILES))):
                    capabilities.append("staged-feature-lite")
                    capabilities.append("staged-issue-fix-lite")
        return {"worker_id": self.cfg.worker_id, "status": status, "task_id": current.get("task_id"),
                "current_stage": current.get("current_stage"), **({"capabilities": capabilities} if capabilities else {})}

    def require_task(self, db, task_id):
        if task := self.store.task(db, task_id):
            return task
        raise TaskNotFound

    def previous(self, db, action, task_id, request_id, payload):
        job = self.store.request(db, request_id)
        if job and (job["action"] != action or (task_id and job["task_id"] != task_id)
                    or job["signature"] != signature(payload)):
            raise RequestConflict("Request ID is already bound to a different operation")
        return job

    def new_task(self, task_id, payload, task_type):
        pool_id = payload.get("pool_id", self.cfg.default_pool)
        policy = self.cfg.pools[pool_id].policy
        task = {
            "task_id": task_id, "job_id": None, "worker_id": self.cfg.worker_id, "task_type": task_type,
            "pool_id": pool_id, "slot_id": None,
            "workflow_run_id": None, "requirement": "", "plan": "", "acceptance_criteria": [], "project_rules": "",
            **payload, "base_branch": policy.base_branch if task_type == "development" else None,
            "base_commit": None, "task_branch": None, "status": "pending", "current_stage": "created",
            "retry_count": 0, "created_at": now(), "started_at": None, "finished_at": None, "exit_code": None,
            "error_message": None, "failure_kind": None, "log_path": f"tasks/{task_id}", "artifacts": [],
            "agent_session_id": None, "lease": False, "revision": None, "approved_revision": None,
            "approval": None, "changed_files": [], "review_result": None, "stage_result": {},
            "commit_sha": None, "pushed": False, "cancel_requested": False,
        }
        if task.get("workflow_mode") == "staged-feature":
            task.update(implementation_attempt=0, verification=None, git_naming_version=1)
            if task.get("workflow_id"):
                task.update(flexible_development=True, git_naming_version=LITE_GIT_NAMING_VERSION)
        return task

    @staticmethod
    def new_job(task_id, request_id, action, payload, *, job_id=None):
        timestamp = now()
        return {
            "job_id": job_id or str(uuid4()), "task_id": task_id, "request_id": request_id,
            "signature": signature(payload), "action": action, "status": "running", "created_at": timestamp,
            "started_at": timestamp, "finished_at": None, "exit_code": None, "error_message": None,
            "stage_result": {},
        }

    def create(self, request_id, payload):
        with self.store.connect(write=True) as db:
            if previous := self.previous(db, "create", None, request_id, payload):
                return publishable(previous)
            pool = self.cfg.pools.get(payload.get("pool_id", self.cfg.default_pool))
            if pool is None:
                raise ValueError("Unknown Unity workspace pool")
            if payload.get("delivery_mode") and not pool.direct_merge:
                raise RequestConflict("Direct merge is disabled for this workspace pool")
            if not payload.get("planning_profile"):
                validate_test_selection(payload.get("test_selection"), pool.policy.test_assemblies)
            task_id = str(uuid4())
            task = self.new_task(task_id, payload, "development")
            job = self.new_job(task_id, request_id, "create", payload)
            job.update(status="succeeded", finished_at=now(), stage_result={"status": "pending"})
            task["job_id"] = job["job_id"]
            self.store.save_task(db, task)
            self.store.save_job(db, job)
            return publishable(job)

    def smoke(self, job_id):
        with self.guard:
            with self.store.connect(write=True) as db:
                if previous := self.previous(db, "smoke", job_id, job_id, {}):
                    return publishable(previous)
                if (self.store.slot_lease(db, self.cfg.legacy_slot) or self.scheduler.slot_blocked(self.cfg.legacy_slot)
                        or self.store.has_queued(db, self.cfg.default_pool)
                        or not self.cfg.slots[self.cfg.legacy_slot].enabled or self.stopping):
                    raise RequestConflict("Worker busy or blocked")
                if self.store.task(db, job_id) or self.store.job(db, job_id):
                    raise RequestConflict("Job ID is already assigned")
                if safe_child(self.cfg.logs, f"{job_id}.log").exists():
                    raise RequestConflict("Job ID already has a log; inspect it instead of resubmitting")
                task = self.new_task(job_id, {}, "startup_smoke")
                job = self.new_job(job_id, job_id, "smoke", {}, job_id=job_id)
                task.update(job_id=job_id, slot_id=self.cfg.legacy_slot, lease=True, status="preparing", current_stage="startup_smoke",
                            started_at=now(), log_path=f"{job_id}.log")
                self.store.save_task(db, task)
                self.store.save_job(db, job)
            return self.spawn(job, {})

    def next_stage(self, task):
        stage, failure = task["current_stage"], task["failure_kind"]
        staged_feature = task.get("workflow_mode") == "staged-feature"
        if task.get("planning_profile") and not task.get("approved_plan_digest"):
            return None
        if stage == "plan_accepted":
            return "implement"
        if task["status"] == "failed":
            if failure == "queue_timeout" and stage == "created":
                return "prepare"
            if needs_red_revalidation(task):
                return "fix"
            if stage == "implemented" and failure == "recovered" and task.get("red_revalidation_tree"):
                return "compile"
            if stage == "fix" and task.get("rework_pending"):
                return None
            if stage in {"implement", "fix"} and failure == "skills_unavailable":
                return stage
            if staged_feature and stage == "implement" and failure in RETRYABLE | {"tdd_red_failed", "recovered"}:
                return "implement"
            if task.get("flexible_development") and stage == "implement" and failure == "agent_failed":
                return "implement"
            if staged_feature and stage in {"compile", "review", "test"} and failure == "report_io_failed":
                return stage
            if staged_feature and failure == "recovered" and stage == "tested" and not task.get("verification"):
                return "test"
            if staged_feature and stage == "review" and failure == "review_changes":
                return None
            if failure in FIXABLE and local_fix_count(task) < self.cfg.pools[task["pool_id"]].policy.max_fixes:
                return "fix"
            if failure == "unity_changed" and stage in {"compile", "test"}:
                return "compile"
            if stage in {"prepare", "compile", "test", "review"}:
                if failure in RETRYABLE or (staged_feature and failure == "recovered"):
                    return stage
            if stage in {"compile", "test", "review", "commit"} and failure == "workspace_changed" and not task["commit_sha"]:
                return "compile"
            return None
        return NEXT_STAGE.get(stage)

    def check_workflow_rework_budget(self, db, task, stage):
        rounds = task["implementation_attempt"]
        if rounds >= FEATURE_TOTAL_REWORK_LIMIT:
            raise RequestConflict(f"Total workflow rework limit reached ({rounds}/{FEATURE_TOTAL_REWORK_LIMIT})")
        limit = FEATURE_AUTO_REWORK_LIMITS.get(stage)
        if limit is None:
            return
        # A failed review or test must be the predecessor of a new automatic rework.
        # Recovery/release jobs do not spend a round, and resuming a rework keeps its round.
        predecessor = (stage, "failed", task["failure_kind"])
        previous = None
        used = 0
        for _, action, status, failure in reversed(list(self.store.staged_job_history(db, task["task_id"]))):
            if action in {"recover", "release"}:
                continue
            if action == "rework" and previous == predecessor:
                used += 1
            previous = (action, status, failure)
        if used >= limit:
            raise RequestConflict(f"{stage} rework limit reached ({used}/{limit})")

    def check_action(self, db, task, action, payload, *, after_job=None):
        status, stage = task["status"], task["current_stage"]
        staged_feature = task.get("workflow_mode") == "staged-feature"
        lite = bool(task.get("workflow_id"))
        if self.stopping:
            raise RequestConflict("Worker is shutting down")
        active_job = self.store.active_job(db, task["task_id"])
        if task["slot_id"] and self.scheduler.slot_blocked(task["slot_id"]) and action != "cancel":
            raise RequestConflict("The assigned workspace is unavailable")
        if status == "recovery_required":
            if action == "recover" and task["lease"] and not active_job:
                return
            raise RequestConflict("Verify the previous process tree and recover the task first")
        if action == "cancel":
            if active_job or status not in TERMINAL:
                return
        elif active_job:
            raise RequestConflict("The task already has an active job")
        elif task.get("delivery_mode") == "direct-merge" and task.get("approval"):
            if action == "release" and task["lease"] and not self.store.has_task_permit(db, task["task_id"]):
                if can_abandon_merge(task) or (task.get("delivery") and stage == "delivered"
                        and (status == "completed" or self.recovered_delivery_release(db, task))):
                    return
            raise RequestConflict("Resolve the direct delivery and restore the task checkout before release")
        elif lite and action == "prepare":
            if status in {"pending", "failed"} and stage in {"created", "prepare"}:
                if task["lease"] or task["slot_id"] is None:
                    return
        elif action == "clarify" and staged_feature and not lite:
            if (status in {"pending", "failed"} and stage in {"created", "clarify"}
                    and (task["lease"] or task["slot_id"] is None)):
                return
        elif action == "plan" and task.get("planning_profile") and not task.get("approved_plan_digest"):
            if lite and (not task["lease"] or not task.get("baseline") or stage not in {"prepared", "plan", "plan_ready"}):
                raise RequestConflict("Pass the Unity baseline in the assigned task branch before planning")
            if staged_feature and not lite and not (task["lease"] and task.get("clarification")):
                raise RequestConflict("Clarify the requirement in the assigned workspace before planning")
            if (status in {"pending", "failed", "awaiting_plan_approval"}
                    and (task["lease"] or task["slot_id"] is None)):
                return
        elif action == "accept-plan" and status == "awaiting_plan_approval" and task["lease"]:
            expected = plan_binding(task)
            if expected != payload:
                raise RequestConflict("The plan, leased workspace or Git baseline has changed")
            return
        elif action == "release" and status in TERMINAL and task["lease"]:
            if self.store.has_task_permit(db, task["task_id"]):
                raise RequestConflict("Confirm the previous Unity process stopped before releasing the workspace")
            return
        elif action == "rework" and staged_feature and task["lease"] and not task["commit_sha"]:
            if payload["workflow_run_id"] != task["workflow_run_id"]:
                raise RequestConflict("Rework does not match the current workflow run")
            attempt = task.get("implementation_attempt", 0)
            if (status == "failed" and stage == "fix" and task.get("rework_pending")
                    and (task["failure_kind"] in REWORK_RETRYABLE or needs_red_revalidation(task, review_rework=True) or
                         lite and (task.get("flexible_development") or not task.get("test_selection"))
                         and task["failure_kind"] == "no_changes")):
                if (payload["implementation_attempt"] != attempt or payload["feedback"] != task["rework_feedback"]):
                    raise RequestConflict("Use the same implementation attempt and feedback to resume rework")
                return
            review = task.get("review_result") or {}
            review_changes = (status == "failed" and stage == "review" and task.get("failure_kind") == "review_changes"
                              and review.get("verdict") == "request_changes" and task.get("revision")
                              and review.get("revision") == task["revision"])
            accepted = status == "awaiting_approval" and stage in {"reviewed", "approved"} and task.get("verification")
            if review_changes or accepted:
                if review_changes:
                    job = self.store.job(db, str(after_job)) if after_job is not None else None
                    if (not job or job["task_id"] != task["task_id"] or job["action"] != "review"
                            or job["status"] != "failed" or job.get("failure_kind") != "review_changes"
                            or job.get("stage_result") != review):
                        raise RequestConflict("Rework requires the current failed review for the candidate")
                if payload["implementation_attempt"] != attempt + 1:
                    raise RequestConflict("Rework does not match the next implementation attempt")
                self.check_workflow_rework_budget(db, task, stage if review_changes else None)
                return
        elif action == "approve" and not staged_feature:
            if status == "awaiting_approval" and stage == "reviewed" and task["lease"]:
                if task["revision"] != payload["revision"]:
                    raise RequestConflict("Approval revision does not match the reviewed revision")
                if payload["create_pr"] and self.adapters.get(task["pool_id"]) is None:
                    raise RequestConflict("This worker has no PR/MR adapter configured")
                return
        elif action == "commit" and task["lease"] and task["approved_revision"]:
            if payload["revision"] != task["approved_revision"]:
                raise RequestConflict("Delivery revision does not match the current approval")
            if stage == "approved" or (stage == "commit" and status == "failed" and task["commit_sha"]
                                       and task["failure_kind"] in {"git_failed", "timeout", "recovered", "push_failed"}):
                return
        elif action == "pr" and status == "completed" and task["pushed"] and task["approval"]["create_pr"]:
            if task["lease"] and self.adapters.get(task["pool_id"]) is not None and not task.get("pull_request"):
                return
        elif action in STAGES or action == "run":
            if task["pool_id"] not in self.cfg.pools:
                raise RequestConflict("The task's workspace pool is no longer configured")
            first = self.next_stage(task)
            if action == "fix" and needs_red_revalidation(task):
                raise RequestConflict("Use run to revalidate the corrected Unity tests")
            if (task["task_type"] == "development" and first
                    and (action == first or (action == "run" and not (staged_feature and first == "review")))):
                if task["lease"] or (first == "prepare" and task["slot_id"] is None):
                    return
        raise RequestConflict(f"Operation is unavailable at {status}/{stage}")

    def workflow_delivery_action(self, db, task, claims):
        workflow_id = task.get("workflow_id")
        profile = lite_planning_profile(task.get("workflow_project_id"), workflow_id) if workflow_id else "feature"
        if task.get("workflow_mode") != "staged-feature" or not profile or task.get("planning_profile") != profile:
            raise RequestConflict("Delivery requires a matching staged workflow and planning profile")
        verification = task.get("verification") or {}
        expected = {
            "project_id": task["workflow_project_id"],
            "workflow_id": task.get("workflow_id") or task["workflow_project_id"] + "-feature",
            "workflow_run_id": task["workflow_run_id"], "task_id": task["task_id"], "pool_id": task["pool_id"],
            "slot_id": task["slot_id"], "base_commit": task["base_commit"], "plan_digest": task.get("approved_plan_digest"),
            "revision": task["revision"], "implementation_attempt": task["implementation_attempt"],
            "test_job_id": verification.get("test_job_id"), "delivery_mode": task.get("delivery_mode"),
            "commit_sha": (verification.get("checkout") or {}).get("commit_sha"),
        }
        direct = task.get("delivery_mode") == "direct-merge"
        pool = self.cfg.pools.get(task["pool_id"])
        if direct and (not pool or not pool.direct_merge):
            raise RequestConflict("Direct merge is disabled for this workspace pool")
        if ((task.get("publish_checkpoints") and not expected["commit_sha"])
                or any(claims.get(key) != value for key, value in expected.items())
                or any(verification.get(key) != claims[key] for key in ("revision", "implementation_attempt"))
                or (task.get("planning") or {}).get("plan_digest") != claims["plan_digest"]):
            raise RequestConflict("Approval does not match the verified task, plan and assignment")
        tested = self.store.job(db, claims["test_job_id"])
        if (not tested or tested["task_id"] != task["task_id"] or tested["action"] not in {"run", "test"}
                or tested["status"] != "succeeded"):
            raise RequestConflict("Approval requires the current successful test job")
        slot = self.cfg.slots.get(task["slot_id"])
        lease = self.store.slot_lease(db, task["slot_id"])
        if (self.stopping or not slot or slot.pool_id != task["pool_id"] or not lease or lease["task_id"] != task["task_id"]
                or self.scheduler.slot_blocked(slot.id) or self.store.active_job(db, task["task_id"])):
            raise RequestConflict("The assigned workspace is unavailable or busy")
        stage, status = task["current_stage"], task["status"]
        if (stage, status) == ("reviewed", "awaiting_approval") and not task["commit_sha"]:
            review = task.get("review_result") or {}
            reviewed = self.store.job(db, task["job_id"])
            if (review.get("verdict") != "pass" or review.get("revision") != task["revision"]
                    or not reviewed or reviewed["action"] != "review" or reviewed["status"] != "succeeded"
                    or reviewed["task_id"] != task["task_id"] or reviewed["stage_result"] != review):
                raise RequestConflict("Delivery requires the current successful review")
            return "merge" if direct else "commit"
        approval = task.get("approval") or {}
        if (approval.get("claims") != claims or task["approved_revision"] != claims["revision"]
                or status != "failed"):
            raise RequestConflict("Delivery is unavailable for this approval")
        failure = task.get("failure_kind")
        if direct:
            journal = task.get("merge_journal") or {}
            if journal.get("status") == "abandoned":
                raise RequestConflict("The operator recovered the source checkout and abandoned this merge")
            if stage == "merge" and journal.get("status") == "confirmed":
                # land_approved rechecks remote history and resumes only local restoration and receipt storage.
                return "merge"
            prior_check = journal.get("verification_failure") or {}
            if prior_check and prior_check["kind"] not in MERGE_RETRYABLE | {"recovery_required", "cancelled"}:
                raise RequestConflict("The recorded candidate verification requires operator inspection")
            reconcile = failure == "worker_error" and journal.get("status") == "in_flight"
            if stage == "merge" and (failure in MERGE_RETRYABLE or reconcile):
                return "merge"
            raise RequestConflict("The merge requires operator inspection or a new approved revision")
        if task["pushed"] and task["commit_sha"] and failure in {"pr_failed", "recovered", "report_io_failed", "worker_error"}:
            return "pr" if approval["create_pr"] else "commit"
        if not task["pushed"] and stage in {"approved", "commit"}:
            if (failure in {"git_failed", "push_failed", "recovered", "push_ambiguous", "push_conflict"}
                    or (task["commit_sha"] and task.get("push_state") != "ready")):
                return "commit"
        raise RequestConflict("Delivery is unavailable at the current stage")

    def workflow_deliver(self, task_id, request_id, envelope, *, after_job=None):
        claims = authenticate_approval(envelope, self.cfg.legacy.workflow_approval_key)
        payload = {"workflow_approval": claims}
        with self.guard:
            with self.store.connect(write=True) as db:
                previous = self.store.request(db, request_id)
                if previous:
                    if (previous["action"] not in {"commit", "pr", "merge"} or previous["task_id"] != task_id
                            or previous["signature"] != signature(payload)):
                        raise RequestConflict("Request ID is already bound to a different operation")
                    return publishable(previous)
                check_freshness(envelope, time.time())
                task = self.require_task(db, task_id)
                check_predecessor(task, after_job)
                action = self.workflow_delivery_action(db, task, claims)
                job = self.new_job(task_id, request_id, action, payload)
                if not task.get("approval"):
                    task.update(current_stage="approved", approved_revision=claims["revision"],
                                approval={"claims": claims, "approved_at": now(), "commit_message": "",
                                          "create_pr": action != "merge" and self.adapters.get(task["pool_id"]) is not None})
                if action == "merge":
                    task.update(current_stage="merge", status="merging")
                task.update(job_id=job["job_id"], cancel_requested=False, finished_at=None)
                self.store.save_task(db, task)
                self.store.save_job(db, job)
            return self.spawn(job, {})

    def action(self, task_id, action, request_id, payload, *, after_job=None):
        with self.guard:
            with self.store.connect(write=True) as db:
                task = self.store.task(db, task_id)
                if task and task.get("workflow_mode") == "staged-feature" and action in {"approve", "commit", "pr", "merge"}:
                    raise RequestConflict("Staged features require LoopForge workflow delivery approval")
                if previous := self.previous(db, action, task_id, request_id, payload):
                    return publishable(previous)
                if task is None:
                    raise TaskNotFound
                check_predecessor(task, after_job)
                self.check_action(db, task, action, payload, after_job=after_job)
                job = self.new_job(task_id, request_id, action, payload)
                if task.get("delivery_mode") == "direct-merge" and task.get("approval"):
                    if action == "release" and can_abandon_merge(task):
                        # Recovery overwrites failure details. Capture them in the same transaction as release admission.
                        fields = ("status", "failure_kind", "error_message", "finished_at", "stage_result", "exit_code")
                        job["abandonment_outcome"] = {key: task[key] for key in fields}
                    elif action == "recover":
                        predecessor = self.store.job(db, task["job_id"])
                        if predecessor and predecessor.get("abandonment_outcome"):
                            job["abandonment_outcome"] = predecessor["abandonment_outcome"]
                inline_accept = action == "accept-plan" and task.get("workflow_mode") != "staged-feature"
                if inline_accept or action in {"approve", "cancel"}:
                    active = self.store.active_job(db, task_id)
                    running = active and active["status"] == "running"
                    if inline_accept:
                        freeze_plan(task)
                    elif action == "approve":
                        task.update(current_stage="approved", approved_revision=payload["revision"],
                                    approval={**payload, "approved_at": now()})
                    elif running:
                        task["cancel_requested"] = True
                    else:
                        if active:
                            active.update(status="cancelled", finished_at=now(), failure_kind="cancelled",
                                          error_message="Cancellation requested")
                            self.store.save_job(db, active)
                        task.update(status="cancelled", current_stage="cancelled", finished_at=now(),
                                    failure_kind="cancelled", error_message="Cancellation requested")
                    if not running:
                        task["job_id"] = job["job_id"]
                    job.update(status="succeeded", finished_at=now(), stage_result={"status": task["status"],
                                                                                      "cancel_requested": bool(running)})
                elif not task["lease"]:
                    self.scheduler.admit(db, task, job, payload.get("queue_wait_seconds"))
                else:
                    task.update(job_id=job["job_id"], cancel_requested=False)
                    task["started_at"] = task["started_at"] or now()
                    if action not in {"release", "recover", "pr"}:
                        task["finished_at"] = None
                if action == "plan":
                    task.update(planning_feedback=payload["feedback"], planning=None,
                                plan_version=task.get("plan_version", 0) + 1)
                if action == "rework":
                    pending = task.get("rework_pending")
                    if pending and needs_red_revalidation(task, review_rework=True):
                        task["resume_red_revalidation"] = True
                    if not pending:
                        if task.get("workflow_id"):
                            if task["failure_kind"] == "review_changes":
                                task["rework_review"] = task["review_result"]
                            else:
                                task.pop("rework_review", None)
                        task.update(rework_pending=True, rework_base_tree=task["revision"],
                                    implementation_attempt=payload["implementation_attempt"],
                                    rework_feedback=payload["feedback"], retry_count=task["retry_count"] + 1)
                    # A completed edit can resume after its report was interrupted.
                    if not (pending and task.get("workflow_id")
                            and (task.get("flexible_development") or not task.get("test_selection"))):
                        task.update(revision=None, changed_files=[], implementation_result=None, agent_session_id=None)
                    task.update(**validation_reset(task), status="fixing", current_stage="fix", stage_result={}, failure_kind=None,
                                error_message=None, exit_code=None)
                self.store.save_task(db, task)
                self.store.save_job(db, job)
            if action == "cancel" and task_id in self.active:
                self.active[task_id][1].set()
                self.scheduler.wake_editors()
            elif job["status"] == "running":
                return self.spawn(job, payload)
            self.scheduler.wake.set()
            return publishable(job)

    def spawn(self, job, payload):
        task_id = job["task_id"]
        cancel = threading.Event()
        thread = threading.Thread(target=self.execute, args=(job, payload, cancel), daemon=True, name=f"unity-{job['action']}")
        self.active[task_id] = thread, cancel
        try:
            thread.start()
        except RuntimeError:
            self.active.pop(task_id, None)
            self.store.recover_interrupted(job["job_id"])
            return self.job(job["job_id"])
        return publishable(job)

    def save(self, job, **change):
        change = self.clean_output(change)
        with self.store.connect(write=True) as db:
            task = self.require_task(db, job["task_id"])
            if self.store.job(db, job["job_id"])["status"] != "running":
                raise StageError("recovery_required", "Task state changed during execution")
            task.update(change)
            self.store.save_task(db, task)
            return task

    def execute(self, job, payload, cancel):
        ctx = None
        error = None
        result = {}
        started = time.monotonic()
        action = job["action"]
        try:
            task = self.task(job["task_id"])

            def save(**change):
                ctx.task.update(self.save(job, **change))

            workspace = self.workspaces[task["slot_id"]]
            ctx = RunContext(workspace.settings, self.runner, task, job, cancel, save)
            ctx.workspace = workspace
            if action == "run":
                result = self.run(ctx)
            elif action == "rework":
                result = self.run_stage(ctx, "fix")
            elif action == "clarify":
                result = self.build_clarification(ctx)
            elif action == "plan":
                result = self.build_plan(ctx)
            elif action == "accept-plan":
                assert_baseline(ctx)
                result = {"status": "pending", **plan_binding(task)}
            elif action == "smoke":
                result = ctx.workspace.unity.run(ctx, "startup_smoke", safe_child(self.cfg.logs, f"{task['task_id']}.log"))
            elif action == "merge":
                result = self.stage_direct_merge(ctx)
            elif action in {"release", "recover"}:
                workspace.git.restore_red_candidate(ctx)
                assert_unity_closed(ctx.settings.project)
                workspace.git.cleanup_red_test_checkout(ctx)
                if task.get("delivery_mode") == "direct-merge" and task.get("approval"):
                    outcome = job.get("abandonment_outcome")
                    recover_merge_checkout(ctx, released=action == "release" or outcome is not None,
                                           abandonment_status=outcome["status"] if outcome else None)
                elif task["task_type"] == "development":
                    if action == "release":
                        ctx.workspace.git.clean(ctx)
                    else:
                        ctx.workspace.git.validate(ctx)
                result = {"released": True} if action == "release" else {"recovered": True, "operator_note": payload["note"]}
            elif action == "pr":
                result = self.publish_pr(ctx)
            else:
                result = self.run_stage(ctx, action)
        except StageError as exc:
            error = exc
        except Exception as exc:
            logging.getLogger(__name__).error("Worker job %s raised %s", job["job_id"], type(exc).__name__)
            error = StageError("worker_error", f"Worker exception ({type(exc).__name__}); inspect local logs")
        if error and (action in {"commit", "merge"} and error.kind in {"timeout", "cancelled"}
                      or action == "smoke" and error.kind == "workspace_in_use"):
            error.kind = "recovery_required"
        if ctx and action not in {"smoke", "release", "accept-plan"}:
            try:
                self.report(ctx, error)
            except Exception as exc:
                logging.getLogger(__name__).error("Cannot save job report %s (%s)", job["job_id"], type(exc).__name__)
                if error is None:
                    staged_delivery = ctx.task.get("workflow_mode") == "staged-feature" and action in {"commit", "pr", "merge"}
                    retry_report = staged_delivery or stage_finalizes_with_job(ctx.task, action)
                    kind = "report_io_failed" if isinstance(exc, OSError) and retry_report else "worker_error"
                    error = StageError(kind, "Cannot save the development report")
        with self.guard:
            try:
                cancellable = action == "accept-plan" or (ctx and stage_finalizes_with_job(ctx.task, action))
                if cancellable and cancel.is_set() and (error is None or error.kind != "recovery_required"):
                    error = StageError("cancelled", "Cancellation requested")
                self.finish(job, self.clean_output(result), error, time.monotonic() - started)
            finally:
                self.active.pop(job["task_id"], None)
                self.scheduler.wake.set()
                self.scheduler.wake_editors()

    def finish(self, job, result, error, duration):
        with self.store.connect(write=True) as db:
            if self.store.job(db, job["job_id"])["status"] != "running":
                return
            task = self.require_task(db, job["task_id"])
            action, timestamp = job["action"], now()
            job.update(finished_at=timestamp, duration_seconds=round(duration, 2), status="succeeded",
                       exit_code=0, stage_result=result)
            if error:
                kind = error.kind
                state = kind if kind in {"cancelled", "recovery_required"} else "failed"
                message = self.clean_output(str(error))
                job.update(status=state, exit_code=error.exit_code, error_message=message, failure_kind=kind,
                           stage_result=self.clean_output(error.result))
                preserve_task = (action in {"release", "recover", "pr"}
                                 or (action == "accept-plan" and kind != "cancelled"))
                if not preserve_task or kind == "recovery_required":
                    task.update(status=state, finished_at=timestamp, failure_kind=kind, error_message=message,
                                stage_result=job["stage_result"], exit_code=error.exit_code)
                if kind == "baseline_asset_metadata" and not task.get("workflow_id"):
                    # The preflight runs before creating a task branch.
                    task.update(lease=False, released_at=timestamp)
                if action == "commit" and kind in {"workspace_changed", "dirty_workspace", "unsafe_change", "asset_metadata"}:
                    task.update(approved_revision=None, approval=None)
                if (task.get("workflow_mode") == "staged-feature" and kind in {"workspace_changed", "unity_changed"}
                        and task["current_stage"] in {"compile", "review", "test", "commit"}):
                    task.update(validation_reset(task))
            if action == "smoke" and task["status"] != "recovery_required":
                task.update(lease=False, status="failed" if error else "completed", finished_at=timestamp,
                            exit_code=error.exit_code if error else 0)
            if action == "release" and not error:
                if self.recovered_delivery_release(db, task):
                    task.update(status="completed", finished_at=timestamp, failure_kind=None, error_message=None,
                                stage_result=task["delivery"], exit_code=0)
                task.update(lease=False, released_at=timestamp)
            if action == "clarify" and not error:
                task.pop("pending_git_clarification", None)
                task.update(status="pending", current_stage="clarified", clarification=result,
                            failure_kind=None, error_message=None, exit_code=0)
            if action == "plan" and not error:
                task.update(status="awaiting_plan_approval", current_stage="plan_ready", planning=result,
                            failure_kind=None, error_message=None, exit_code=0)
            if action == "accept-plan" and not error:
                freeze_plan(task)
            if not error and stage_finalizes_with_job(task, action):
                running, finished = STAGES[task["current_stage"]]
                status = {"reviewed": "awaiting_approval", "prepared": "pending"}.get(finished, running)
                task.update(status=status, current_stage=finished, stage_result=result,
                            failure_kind=None, error_message=None, exit_code=0)
                if finished == "tested":
                    task.pop("red_revalidation_tree", None)
                    task["verification"] = {"revision": task["revision"], "test_job_id": job["job_id"],
                                            "implementation_attempt": task.get("implementation_attempt", 0)}
                    if task.get("publish_checkpoints"):
                        task["verification"]["checkout"] = task["compile_report"]["checkout"]
                elif action == "rework":
                    task.pop("rework_pending", None)
                    task.pop("resume_red_revalidation", None)
            if action == "merge" and not error:
                task.update(status="completed", current_stage="delivered", finished_at=timestamp, stage_result=result,
                            error_message=None, failure_kind=None, exit_code=0)
            if action == "pr" and task.get("workflow_mode") == "staged-feature":
                task.update(self.clean_output(workflow_pr_outcome(task, error, timestamp)))
                if error and error.kind == "report_io_failed":
                    task.update(status="failed", failure_kind=error.kind, error_message=message,
                                finished_at=timestamp, exit_code=error.exit_code)
            if action == "recover" and not error:
                self.store.clear_recovered_permits(db, task["task_id"])
                task["recovery"] = result
                if "abandonment_outcome" in job:
                    task.update(job["abandonment_outcome"])
                else:
                    task.update(status="failed", failure_kind="recovered", finished_at=timestamp)
            self.store.save_task(db, task)
            self.store.save_job(db, job)

    def run(self, ctx):
        action = self.next_stage(ctx.task)
        last_stage = "test" if ctx.task.get("workflow_mode") == "staged-feature" else "review"
        while action:
            try:
                result = self.run_stage(ctx, action)
            except StageError as error:
                missing_tests = ctx.task.get("flexible_development") and action == "test" and error.kind == "not_run"
                if (error.kind not in FIXABLE and not missing_tests) or local_fix_count(ctx.task) >= ctx.settings.max_fixes:
                    raise
                ctx.save(status="failed", failure_kind=error.kind, error_message=str(error), stage_result=error.result)
                action = "fix"
                continue
            if action == last_stage:
                return result
            action = self.next_stage(ctx.task)
        raise StageError("worker_error", "No valid next stage")

    def run_stage(self, ctx, stage):
        ctx.check_cancelled()
        running, finished = STAGES[stage]
        ctx.save(status=running, current_stage=stage, finished_at=None)
        result = getattr(self, f"stage_{stage}")(ctx)
        if stage_finalizes_with_job(ctx.task, ctx.job["action"]):
            return result
        status = "awaiting_approval" if stage == "review" else "completed" if stage == "commit" else running
        ctx.save(status=status, current_stage=finished, stage_result=result, failure_kind=None, error_message=None,
                 exit_code=0, finished_at=now() if stage == "commit" else None)
        return result

    def stage_prepare(self, ctx):
        if ctx.task.get("workflow_id"):
            return self.prepare_lite(ctx)
        ctx.workspace.unity.validate()
        task = ctx.task
        branch = legacy_task_branch(task["task_id"])
        prepared = ctx.workspace.git.prepare(ctx, branch)
        ctx.save(**prepared)
        return {"base_commit": prepared["base_commit"], "task_branch": branch}

    def adopt_phase_commit(self, ctx, key, snapshot=None, message=None, **evidence):
        git, task = ctx.workspace.git, ctx.task
        receipt = task.get(key)
        if receipt is None:
            commit = git.checkpoint_commit(ctx, snapshot, task_checkout(task), message)
            receipt = {"commit_sha": commit, "tree": snapshot.tree, **evidence}
            ctx.save(**{key: receipt})
        git.adopt_checkpoint(ctx, {**ctx.task, "approved_revision": receipt["tree"]}, receipt["commit_sha"])
        return receipt

    def lite_task_branch(self, ctx) -> str:
        task = ctx.task
        if task.get("git_naming_version") != LITE_GIT_NAMING_VERSION:
            return legacy_task_branch(task["task_id"])
        assignment = task.get("prepare_assignment")
        if "git_naming" not in task and not assignment:
            requirement = self.redact_git_metadata(task["requirement"])
            slug = short_english_slug(requirement)
            title = requirement.strip() if slug else ""
            if not slug and (name_task := getattr(ctx.workspace.agent, "name_lite_task", None)):
                try:
                    result = name_task(ctx, requirement[:2000])
                except StageError as error:
                    if error.kind not in {"agent_failed", "unsupported", "timeout", "output_limit"}:
                        raise
                    result = None
                except OSError:
                    result = None
                if isinstance(result, dict):
                    title = clean_git_subject(result.get("git_title"), redact=self.redact_git_metadata)
                    if isinstance(result.get("git_slug"), str):
                        slug = self.redact_git_metadata(result["git_slug"])
            if not title:
                for line in requirement.splitlines():
                    title = clean_git_subject(line.replace("[redacted]", ""), redact=self.redact_git_metadata)
                    if title:
                        break
            ctx.check_cancelled()
            title, branch = task_git_names(task["task_id"], "", title, slug, redact=self.redact_git_metadata)
            ctx.save(git_naming={"git_title": title, "git_branch": branch})
        branch = task_git_metadata(task).get("git_branch")
        if not matches_task_branch({**task, "task_branch": branch}) or (
                assignment and assignment.get("task_branch") != branch):
            raise StageError("workspace_changed", "Recorded task branch does not match its prepare assignment")
        return branch

    def prepare_lite(self, ctx):
        task, git = ctx.task, ctx.workspace.git
        if not task["base_commit"]:
            branch = self.lite_task_branch(ctx)
            ctx.save(**git.prepare(ctx, branch, repair_baseline=True))
        if task.get("baseline"):
            assert_baseline(ctx)
            return task["baseline"]
        base = task["base_commit"]
        receipt = task.get("baseline_checkpoint")
        if receipt is None:
            pending = task.get("baseline_meta_import") or {}
            if pending and pending["base_commit"] != base:
                raise StageError("workspace_changed", "Unity metadata import belongs to a different baseline")
            repair = git.repair_baseline_asset_meta(ctx, base, allow_import=True, pending_import=pending)
            snapshot = self.import_baseline_metadata(ctx, base, repair.to_import) if repair.to_import else (
                git.snapshot(ctx, task, check_meta=True))
            repaired = sorted(repair.restored + repair.to_import)
            changed = {entry["path"] for entry in snapshot.changes}
            if changed != set(repaired):
                raise StageError("workspace_changed", "Baseline checkpoint does not contain exactly the planned metadata",
                                 result={"changed_paths": sorted(changed ^ set(repaired))[:30]})
            compiled = self.run_unity_for_revision(ctx, "compile", snapshot.tree)
            if repaired:
                message = "fix: complete Unity baseline metadata" if repair.to_import else "fix: restore Unity baseline metadata"
                if task.get("git_naming_version") == LITE_GIT_NAMING_VERSION:
                    verb = "补齐" if repair.to_import else "恢复"
                    message = task_commit_message(task, "基线", subject=f"{verb} {len(repaired)} 个 Unity .meta 文件")
                generated = {"generated_meta_paths": repair.to_import} if repair.to_import else {}
                receipt = self.adopt_phase_commit(ctx, "baseline_checkpoint", snapshot, message,
                                                 repaired_paths=repaired, compile=compiled, **generated)
        else:
            receipt = self.adopt_phase_commit(ctx, "baseline_checkpoint")
        prepared = receipt["commit_sha"] if receipt else base
        git.assert_baseline_asset_meta(ctx, prepared)
        result = {"base_commit": base, "prepared_commit": prepared, "task_branch": task["task_branch"],
                  "repair_commit": prepared if receipt else None,
                  "repaired_paths": receipt["repaired_paths"] if receipt else [],
                  "compile": receipt["compile"] if receipt else compiled}
        if receipt and receipt.get("generated_meta_paths"):
            result["generated_meta_paths"] = receipt["generated_meta_paths"]
        ctx.save(prepared_commit=prepared, working_commit=prepared, baseline=result, baseline_meta_import=None)
        return result

    def import_baseline_metadata(self, ctx, base, paths):
        git = ctx.workspace.git
        before = git.snapshot(ctx, ctx.task, check_meta=True)
        missing = {path for path in paths if not (git.root / path).exists()}
        if missing:
            pending = ctx.task.get("baseline_meta_import") or {"base_commit": base, "paths": paths}
            ctx.save(baseline_meta_import=pending)
            failure = None
            try:
                ctx.workspace.unity.run(ctx, "compile")
            except StageError as error:
                if error.kind in {"cancelled", "recovery_required", "workspace_in_use"}:
                    raise
                failure = error
            after = git.snapshot(ctx, ctx.task)
            changes = set(git.paths_between(ctx, before.tree, after.tree))
            if changes - missing:
                raise StageError("unity_changed", "Unity changed files outside the planned baseline metadata import",
                                 result={"unexpected_paths": sorted(changes - missing)[:30]})
            observed = sorted(set(paths) - (missing - changes))
            git.check_imported_asset_meta(ctx, base, after.tree, observed)
            hashes = {path: hashlib.sha256((git.root / path).read_bytes()).hexdigest() for path in observed}
            ctx.save(baseline_meta_import={**pending, "sha256": hashes})
            if failure:
                raise failure
            if missing - changes:
                raise StageError("baseline_asset_metadata", "Unity did not generate all planned baseline metadata",
                                 result={"missing_meta_paths": sorted(missing - changes)[:30]})
            return after
        git.check_imported_asset_meta(ctx, base, before.tree, paths)
        return before

    def build_clarification(self, ctx):
        ctx.save(status="clarifying", current_stage="clarify", finished_at=None)
        if not ctx.task["base_commit"]:
            self.stage_prepare(ctx)
        task_id = ctx.task["task_id"]
        named = ctx.task.get("git_naming_version") == 1
        clarification = ctx.task.get("pending_git_clarification")
        if clarification is None:
            clarification = self.clean_output(clarify_requirements(ctx))
            title, slug = clarification.pop("git_title"), clarification.pop("git_slug")
            if named:
                requirement = self.clean_output(ctx.task["requirement"])
                title, branch = task_git_names(task_id, requirement, title, slug, redact=self.clean_output)
                clarification.update(git_title=title, git_branch=branch)
                ctx.save(pending_git_clarification=clarification)
                clarification = ctx.task["pending_git_clarification"]
        if named:
            branch = clarification["git_branch"]
            if not valid_task_branch(branch, task_id):
                raise StageError("workspace_changed", "Recorded task branch does not match its task")
            ctx.workspace.git.rename_task_branch(ctx, legacy_task_branch(task_id), branch, ctx.task["base_commit"])
            ctx.save(task_branch=branch)
        path = ctx.artifact("unity-clarification", ".json", "clarification")
        path.write_text(json.dumps(clarification, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return clarification

    def build_plan(self, ctx):
        ctx.save(status="planning", current_stage="plan", finished_at=None)
        if not ctx.task["base_commit"]:
            self.stage_prepare(ctx)
        plan = self.build_lite_documents(ctx) if ctx.task.get("workflow_id") else self.clean_output(investigate(ctx))
        plan["plan_digest"] = signature({**plan, "task_id": ctx.task["task_id"],
                                         "slot_id": ctx.task["slot_id"], "base_commit": ctx.task["base_commit"],
                                         "plan_version": ctx.task["plan_version"]})
        path = ctx.artifact("unity-plan", ".json", "planning")
        path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return plan

    def build_lite_documents(self, ctx):
        task, git = ctx.task, ctx.workspace.git
        plan = task.get("lite_plan_draft")
        if plan is None:
            plan = self.clean_output(investigate_lite(ctx))
            ctx.save(lite_plan_draft=plan)
        stem = f"{task['created_at'][:10]}-unity-{task['task_id']}"
        paths = {"spec": f"docs/superpowers/specs/{stem}-design.md", "plan": f"docs/superpowers/plans/{stem}.md"}
        if task.get("plan_checkpoint") is None:
            git.checkout_is(ctx, task, task_checkout(task))
            for name, path in paths.items():
                git.check_path(path)
                destination = git.root / path
                content = (plan[name].strip() + "\n").encode("utf-8")
                if destination.exists() and destination.read_bytes() != content:
                    raise StageError("dirty_workspace", "An existing design document differs from this task")
                if not destination.exists():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    git.write_worktree_file(path, content)
            snapshot = git.snapshot(ctx, task)
            if set(git.paths_between(ctx, task_checkout(task), snapshot.tree)) != set(paths.values()):
                raise StageError("dirty_workspace", "The design commit must contain only this task's two documents")
            message = "docs: plan Unity feature"
            if task.get("git_naming_version") == LITE_GIT_NAMING_VERSION:
                message = task_commit_message(task, "设计") or message
            receipt = self.adopt_phase_commit(ctx, "plan_checkpoint", snapshot, message)
        else:
            receipt = self.adopt_phase_commit(ctx, "plan_checkpoint")
        commit = receipt["commit_sha"]
        documents = {"commit_sha": commit}
        plan = dict(plan)
        for name, path in paths.items():
            raw = git.git(ctx, "show", f"{commit}:{path}", limit=100_000)[1]
            plan[name] = raw.decode("utf-8")
            documents[name] = {"path": path, "sha256": hashlib.sha256(raw).hexdigest()}
        ctx.save(working_commit=commit)
        return {**plan, "documents": documents}

    @staticmethod
    def brief(task):
        briefing = {key: task[key] for key in ("requirement", "plan", "acceptance_criteria", "project_rules")}
        if scope := (task.get("planning") or {}).get("scope"):
            briefing["scope"] = scope
        if task.get("workflow_id"):
            briefing["manual_validation"] = task["planning"]["manual_validation"]
            briefing["manual_reason"] = task["planning"]["manual_reason"]
            briefing["spec"] = task["planning"]["spec"]
            if reproduction := task["planning"].get("reproduction"):
                briefing["reproduction"] = reproduction
                if baseline_tests := task["planning"].get("reproduction_baseline"):
                    briefing["reproduction_baseline"] = baseline_tests
        return briefing

    def agent_implementation(self, ctx, diagnostics=None):
        git, task = ctx.workspace.git, ctx.task
        flexible = task.get("flexible_development")
        lite_red = uses_lite_red(task)
        named = task.get("git_naming_version") == LITE_GIT_NAMING_VERSION
        parent = task_checkout(task)
        git.checkout_is(ctx, task, parent)
        ctx.save(**validation_reset(ctx.task), revision=None, agent_session_id=None, red_revalidation_tree=None)
        info = self.brief(ctx.task)
        if ctx.task.get("test_selection"):
            info["test_selection"] = ctx.task["test_selection"]
        if diagnostics:
            info["previous_failure"] = diagnostics
        if named:
            info["git_parent"] = parent
            previous = task.get("implementation_result") or {}
            summary = previous.get("git_summary") or {}
            if diagnostics and (summary.get("parent"), summary.get("attempt")) == (
                    parent, task["implementation_attempt"]):
                previous_summary = summary.get("subject") or previous.get("summary", "").strip()
                if previous_summary:
                    info["previous_implementation_summary"] = self.redact_git_metadata(previous_summary)[:500]
                else:
                    info["previous_implementation_paths"] = summary.get("paths", [])
        require_red = requires_red(task)
        red = None
        if lite_red and task["implementation_attempt"]:
            red = assert_test_files_unchanged(ctx, git.snapshot(ctx, task).tree)
        elif require_red:
            red = prepare_red(ctx, info, self.run_unity_for_revision)
        if red:
            info["verified_red"] = self.clean_output(red)
        refreshable_tests = lite_red and diagnostics and (
            diagnostics.get("kind") in {"tests_failed", "tdd_green_failed"}
            or diagnostics.get("kind") == "rework_requested" and is_review_rework(task))
        try:
            options = {"superpowers": True} if (
                task.get("workflow_id") or getattr(ctx.settings, "superpowers_skills", None)
                or getattr(ctx.settings, "ponytail_skill", None)
            ) else {}
            if red and red.get("coverage_only"):
                result = {"success": True, "summary": "Added regression coverage to the verified behavior", **red["skills"]}
            else:
                rules = IMPLEMENT_RULES
                if info.get("reproduction"):
                    rules += ("\nUse systematic-debugging evidence to confirm the cause before changing production code. "
                              "After a failed repair, compare the new diagnostics with the original reproduction and "
                              "test one revised hypothesis before attempting the next minimal repair.")
                if named:
                    rules += (
                        "\nReturn git_subject as one concise Chinese line of up to 60 characters. "
                        "Describe the actual changes for this entire round relative to git_parent, "
                        "including any changes carried forward during a compile or test repair. "
                        "Name the behavior or code affected. Omit stage prefixes, IDs and credentials. "
                        "Return null if the change cannot be summarized."
                    )
                if red:
                    rules += "\nUse the verified assertion and runtime data as evidence."
                    if refreshable_tests:
                        rules += (" Keep the approved cases and their expected failure assertions. "
                                  "Existing approved test sources can be corrected. The Worker will run "
                                  "the revised tests against the original baseline before verifying the candidate.")
                    else:
                        rules += " Preserve the tests prepared for the red step."
                    if flexible:
                        rules += " Return null for test_selection to keep the approved fixture scope."
                result = ctx.workspace.agent.execute(
                    ctx, rules + "\n\n" + json.dumps(info, ensure_ascii=False), **options)
        except StageError as error:
            ctx.save(agent_session_id=error.result.get("session_id"))
            raise
        ctx.save(agent_session_id=result.get("session_id"))
        snapshot = git.snapshot(ctx, ctx.task)
        if red:
            try:
                assert_test_files_unchanged(ctx, snapshot.tree)
            except StageError as error:
                if not (refreshable_tests and error.kind == "tdd_scope_invalid" and str(error) == RED_SCOPE_CHANGED):
                    raise
                red = self.revalidate_lite_red(ctx, snapshot.tree)
        selection = result.get("test_selection")
        if flexible and selection is not None:
            selection = {mode: scopes for mode, scopes in selection.items() if scopes}
            try:
                validate_lite_candidate_tests(ctx, selection)
            except ValueError as error:
                raise StageError("test_scope_invalid", str(error), result={"test_selection": selection}) from error
        if task.get("workflow_id"):
            paths = git.paths_between(ctx, task_checkout(task), snapshot.tree)
            if not flexible and not require_red and any(path.lower().endswith((".cs", ".asmdef", ".asmref")) for path in paths):
                raise StageError("plan_evidence_invalid", "Script or assembly changes require a Unity test scope")
        else:
            paths = snapshot.changes
        if (not paths or (lite_red and snapshot.tree == red["test_tree"])
                or (task.get("workflow_id") and not require_red and snapshot.tree == task.get("rework_base_tree"))):
            raise StageError("no_changes", "Codex finished without a deliverable Git change", result=result)
        selection_update = {"test_selection": selection} if flexible and selection is not None else {}
        implementation = {**result, "changed_files": [entry["path"] for entry in snapshot.changes]}
        if named:
            subject = clean_git_subject(implementation.pop("git_subject", None), redact=self.redact_git_metadata)
            implementation["git_summary"] = {
                "subject": subject, "parent": parent, "tree": snapshot.tree, "attempt": task["implementation_attempt"],
                "paths": [self.redact_git_metadata(path) for path in paths[:12]],
            }
        if red:
            selection_update["tdd_red"] = red
        ctx.save(revision=snapshot.tree, changed_files=snapshot.changes, implementation_result=implementation,
                 **selection_update)
        return ctx.task["implementation_result"]

    def stage_implement(self, ctx):
        if ctx.task.get("flexible_development"):
            if uses_lite_red(ctx.task) and not (ctx.task.get("tdd_preparation") or ctx.task.get("tdd_red")):
                ctx.workspace.git.clean(ctx)
            return self.agent_implementation(ctx)
        red = ctx.task.get("tdd_red")
        if red and ctx.workspace.git.snapshot(ctx, ctx.task).tree != red["test_tree"]:
            raise StageError("dirty_workspace", "Inspect the edits left by the interrupted implementation")
        if ctx.task.get("planning_profile") and not (ctx.task.get("tdd_preparation") or red):
            ctx.workspace.git.clean(ctx)
        return self.agent_implementation(ctx)

    def revalidate_lite_red(self, ctx, candidate):
        pending = ctx.task.get("red_revalidation_tree")
        if pending:
            if pending != candidate:
                raise StageError("workspace_changed", "Candidate differs from the pending red revalidation")
            if ctx.task.get("revision") == candidate:
                return assert_test_files_unchanged(ctx, candidate)
        else:
            ctx.save(red_revalidation_tree=candidate)
        try:
            return revalidate_red(ctx, candidate, self.validate_resident_red)
        except StageError as error:
            if error.kind not in {"tdd_red_failed", "compile_failed", "not_run", "tests_failed"}:
                raise
            raise StageError("tdd_red_revalidation_failed", f"Revised tests did not reproduce the approved failure: {error}",
                             error.exit_code, error.result) from error

    def validate_resident_red(self, ctx, mode, tree, **kwargs):
        git = ctx.workspace.git
        warmup = None
        for attempt in range(2):
            report = ctx.workspace.unity.run(ctx, mode, **kwargs)
            actual = git.snapshot(ctx, ctx.task).tree
            if actual == tree:
                if warmup:
                    report["import_warmup"] = warmup
                return report
            paths = git.paths_between(ctx, tree, actual)
            if attempt or not git.red_import_paths(ctx, tree, actual, paths):
                raise StageError("unity_changed", "The resident red test checkout changed during validation")
            git.restore_tree_paths(ctx, actual, tree, paths)
            self.assert_same_revision(ctx, tree)
            warmup = {key: report[key] for key in ("log", "test_results")}

    def stage_fix(self, ctx):
        resume_review = ctx.job["action"] == "rework" and ctx.task.get("resume_red_revalidation")
        if resume_review or (ctx.job["action"] == "run" and needs_red_revalidation(ctx.task)):
            snapshot = ctx.workspace.git.snapshot(ctx, ctx.task, check_meta=True)
            if not resume_review and not ctx.task.get("red_revalidation_tree"):
                previous = ((ctx.task.get("implementation_result") or {}).get("git_summary") or {}).get("tree")
                proof = ctx.task["tdd_red"]
                if (not previous or any(not in_test_directories(path, proof) for path in
                                        ctx.workspace.git.paths_between(ctx, previous, snapshot.tree))):
                    raise StageError("workspace_changed", "Candidate differs from the failed Unity validation outside tests")
            proof = self.revalidate_lite_red(ctx, snapshot.tree)
            implementation = {"success": True, "summary": "Revalidated the corrected Unity reproduction",
                              "changed_files": [entry["path"] for entry in snapshot.changes]}
            ctx.save(**validation_reset(ctx.task), revision=snapshot.tree, tdd_red=proof,
                     implementation_result=implementation)
            return implementation
        if ctx.job["action"] == "rework":
            task = ctx.task
            if (not is_review_rework(task)
                    and (task["planning"].get("reproduction") or {}).get("method") == "manual"
                    and manual_retest_result(task["rework_feedback"]) == "仍复现"):
                self.record_failed_bug_candidate(ctx, task["rework_base_tree"], {"manual_feedback": task["rework_feedback"]})
            if task.get("workflow_id") and (task.get("flexible_development") or not task.get("test_selection")):
                current = ctx.workspace.git.snapshot(ctx, task).tree
                if task.get("implementation_result"):
                    if current != task["revision"]:
                        raise StageError("workspace_changed", "Workspace differs from the completed rework")
                    return task["implementation_result"]
                if current != task["rework_base_tree"]:
                    raise StageError("workspace_changed", "Workspace differs from the candidate being reworked")
            diagnostics = {"kind": "rework_requested", "feedback": ctx.task["rework_feedback"]}
            if review := ctx.task.get("rework_review"):
                diagnostics["review"] = review
            return self.agent_implementation(ctx, diagnostics)
        result = ctx.task["stage_result"]
        diagnostics = {"kind": ctx.task["failure_kind"], "message": ctx.task["error_message"], "result": result}
        if log := result.get("log"):
            path = safe_child(ctx.directory, log)
            diagnostics["log_tail"] = log_page(path, 0, 16_384, self.cfg.secrets, tail=True)["text"]
        ctx.save(retry_count=ctx.task["retry_count"] + 1)
        return self.agent_implementation(ctx, diagnostics)

    def stage_compile(self, ctx):
        publish = bool(ctx.task.get("publish_checkpoints"))
        before = ctx.workspace.git.snapshot(ctx, ctx.task)
        revalidated = ctx.task.get("red_revalidation_tree")
        if revalidated and revalidated != before.tree:
            raise StageError("workspace_changed", "Candidate changed after the red tests were revalidated")
        if not before.changes:
            raise StageError("no_changes", "No Git differences to validate")
        ctx.save(**validation_reset(ctx.task), revision=before.tree, changed_files=before.changes)
        result = self.run_unity_for_revision(ctx, "compile", before.tree)
        result["revision"] = before.tree
        ctx.save(compile_report=result)
        if publish and not ctx.task.get("workflow_id"):
            ctx.workspace.git.check_meta(before.changes)
            result["checkout"] = self.publish_compile_checkpoint(ctx, before)
            ctx.save(compile_report=result)
        return result

    def lite_checkpoint_message(self, ctx, snapshot, parent: str) -> str:
        task, git = ctx.task, ctx.workspace.git
        attempt = task["implementation_attempt"]
        implementation = task.get("implementation_result") or {}
        summary = implementation.get("git_summary") or {}
        subject = ""
        if (summary.get("parent"), summary.get("tree"), summary.get("attempt")) == (parent, snapshot.tree, attempt):
            subject = clean_git_subject(summary.get("subject"), redact=self.redact_git_metadata)
        if not subject:
            paths = git.paths_between(ctx, parent, snapshot.tree)
            names = []
            for path in paths:
                name = clean_git_subject(PurePosixPath(path).name, redact=self.redact_git_metadata)
                if name and name not in names:
                    names.append(name)
                if len(names) == 2:
                    break
            if names and len(paths) <= 2:
                subject = clean_git_subject("更新 " + " 和 ".join(names), redact=self.redact_git_metadata)
            elif names:
                subject = clean_git_subject(f"更新 {names[0]} 等 {len(paths)} 个文件", redact=self.redact_git_metadata)
            if not subject:
                subject = f"更新 {len(paths)} 个文件"
        return task_commit_message(task, "返工" if attempt else "实现", attempt=attempt, subject=subject)

    def publish_compile_checkpoint(self, ctx, snapshot):
        task, git = ctx.task, ctx.workspace.git
        checkpoint = task.get("compile_checkpoint")
        attempt = task["implementation_attempt"]
        if not checkpoint or (snapshot.tree, attempt) != (checkpoint["revision"], checkpoint["implementation_attempt"]):
            if checkpoint and not checkpoint["confirmed"]:
                git.confirm_checkpoint(ctx, task, checkpoint)
                ctx.save(compile_checkpoint={**checkpoint, "confirmed": True})
            parent = checkpoint["commit_sha"] if checkpoint else task_checkout(task)
            if task.get("git_naming_version") == LITE_GIT_NAMING_VERSION:
                message = self.lite_checkpoint_message(ctx, snapshot, parent)
            else:
                message = (task_commit_message(task, "实现", attempt=attempt)
                           or f"Unity task {task['task_id']} implementation round {attempt + 1}")
            commit = git.checkpoint_commit(ctx, snapshot, parent, message)
            checkpoint = {"commit_sha": commit, "revision": snapshot.tree, "parent": parent,
                          "implementation_attempt": attempt, "confirmed": False}
            if task.get("workflow_id"):
                checkpoint["previous_remote"] = parent if task.get("compile_checkpoint") else ""
            ctx.save(compile_checkpoint=checkpoint)
        git.confirm_checkpoint(ctx, task, checkpoint)
        ctx.save(compile_checkpoint={**checkpoint, "confirmed": True})
        return {"branch": task["task_branch"], "commit_sha": checkpoint["commit_sha"]}

    def verified_checkout(self, ctx, checkout):
        task = ctx.task
        checkpoint = task.get("compile_checkpoint") or {}
        if (not checkpoint.get("confirmed") or checkpoint["revision"] != task["revision"]
                or checkpoint["implementation_attempt"] != task["implementation_attempt"]
                or checkout != {"branch": task["task_branch"], "commit_sha": checkpoint["commit_sha"]}):
            raise StageError("workspace_changed", "The compiled checkpoint no longer matches the verified revision")
        if ctx.workspace.git.remote_task_tip(ctx, task) != checkout["commit_sha"]:
            raise StageError("push_conflict", "Remote task branch does not point to the compiled commit")
        return checkout["commit_sha"]

    def adopt_test_checkpoint(self, ctx, checkout):
        commit = self.verified_checkout(ctx, checkout)
        task = ctx.task
        ctx.workspace.git.adopt_checkpoint(ctx, {**task, "approved_revision": task["revision"]}, commit)
        if task_checkout(task) != commit:
            ctx.save(working_commit=commit)

    def assert_same_revision(self, ctx, revision, *, unity=False):
        if ctx.workspace.git.snapshot(ctx, ctx.task).tree != revision:
            kind = "unity_changed" if unity else "workspace_changed"
            raise StageError(kind, "Workspace changed during or after validation. Inspect the changes and recompile.")

    def run_unity_for_revision(self, ctx, mode, revision, **kwargs):
        try:
            result = ctx.workspace.unity.run(ctx, mode, **kwargs)
        except StageError as error:
            if (ctx.task.get("workflow_mode") == "staged-feature"
                    and error.kind not in {"cancelled", "recovery_required", "workspace_in_use"}):
                try:
                    self.assert_same_revision(ctx, revision, unity=True)
                except StageError as blocker:
                    blocker.result["unity_failure"] = {
                        "failure_kind": error.kind, "error_message": str(error),
                        "exit_code": error.exit_code, "result": error.result,
                    }
                    raise blocker from error
            raise
        self.assert_same_revision(ctx, revision, unity=True)
        return result

    def record_bug_reproduction_failure(self, ctx, revision, error):
        planning = ctx.task.get("planning") or {}
        if error.kind != "tests_failed" or (planning.get("reproduction") or {}).get("method") != "test":
            return
        proof = ctx.task["tdd_red"]
        expected = {case["name"]: case["expected_message"] for case in proof["cases"] if case["expected_message"]}
        if not any(name in expected and expected[name] in failed["message"]
                   for failed in error.result.get("failed_required_tests", ()) if (name := failed["name"])):
            return
        if any(not in_test_directories(path, proof) for path in
               ctx.workspace.git.paths_between(ctx, proof["test_tree"], revision)):
            self.record_failed_bug_candidate(ctx, revision, error.result)

    def record_failed_bug_candidate(self, ctx, revision, evidence):
        candidates = ctx.task.get("bug_failed_candidates", [])
        if revision not in candidates:
            candidates = [*candidates, revision]
            ctx.save(bug_failed_candidates=candidates)
        if len(candidates) >= 3:
            raise StageError("bug_investigation_required", "Three verified repairs still reproduce the defect. "
                             "Review the original cause and the failed candidates before continuing.",
                             result={"candidate_trees": candidates, **evidence})

    def stage_test(self, ctx):
        compile_report = ctx.task["compile_report"]
        revision = compile_report["revision"]
        staged_feature = ctx.task.get("workflow_mode") == "staged-feature"
        lite = bool(ctx.task.get("workflow_id"))
        if lite and (checkout := compile_report.get("checkout")):
            # Test results and the remote receipt may survive an interrupted local adoption.
            self.adopt_test_checkpoint(ctx, checkout)
            return ctx.task["test_report"]
        self.assert_same_revision(ctx, revision)
        selection = ctx.task.get("test_selection")
        if staged_feature and not lite and not selection:
            raise StageError("unsupported", "Staged features require an approved EditMode test scope")
        try:
            if lite:
                validate_lite_candidate_tests(ctx, selection)
            else:
                validate_test_selection(selection, ctx.settings.test_assemblies)
        except ValueError as error:
            raise StageError("unsupported", str(error)) from error
        if staged_feature and set(selection) - set(ctx.settings.test_modes):
            raise StageError("unsupported", "An approved Unity test mode is disabled")
        if requires_red(ctx.task):
            assert_test_files_unchanged(ctx, revision)
        selected_modes = tuple(mode for mode in ctx.settings.test_modes
                               if (not lite and not selection) or mode in (selection or {}))
        skipped_reason = (ctx.task["planning"]["manual_validation"] if lite and not selection
                          else "No approved scope for this mode" if selection else "Disabled in Worker configuration")
        reports = {mode: {"status": "not_run", "reason": skipped_reason}
                   for mode in ("editmode", "playmode") if mode not in selected_modes}
        ctx.save(test_report=reports)
        for mode in selected_modes:
            if selection:
                reports[mode] = report = {"status": "running", "revision": revision, "runs": []}
                for scope in selection[mode]:
                    try:
                        options = {"required_passes": required_cases(ctx.task, mode, scope)} if staged_feature else {}
                        result = self.run_unity_for_revision(ctx, mode, revision, scope=scope, **options)
                    except StageError as error:
                        report["runs"].append({"status": error.kind, "scope": scope, **error.result})
                        report["status"] = error.kind
                        ctx.save(test_report=reports)
                        self.record_bug_reproduction_failure(ctx, revision, error)
                        raise
                    report["runs"].append({"status": "passed", "scope": scope, **result})
                    ctx.save(test_report=reports)

                report["status"] = "passed"
                ctx.save(test_report=reports)
                continue
            try:
                reports[mode] = {"status": "passed", **self.run_unity_for_revision(ctx, mode, revision)}
            except StageError as error:
                reports[mode] = {"status": error.kind, **error.result}
                ctx.save(test_report=reports)
                raise
            ctx.save(test_report=reports)

        if ctx.task.get("publish_checkpoints"):
            if lite:
                snapshot = ctx.workspace.git.snapshot(ctx, ctx.task, check_meta=True)
                if snapshot.tree != revision:
                    raise StageError("workspace_changed", "The verified implementation changed before publication")
                checkout = self.publish_compile_checkpoint(ctx, snapshot)
                ctx.save(compile_report={**compile_report, "checkout": checkout})
                self.adopt_test_checkpoint(ctx, checkout)
            else:
                self.verified_checkout(ctx, compile_report["checkout"])
        return reports

    def stage_review(self, ctx):
        task = ctx.task
        staged_feature = task.get("workflow_mode") == "staged-feature"
        snapshot = ctx.workspace.git.snapshot(ctx, task, check_meta=True)
        compiled_revision = (task.get("compile_report") or {}).get("revision")
        if snapshot.tree != task["revision"] or (staged_feature and snapshot.tree != compiled_revision):
            raise StageError("workspace_changed", "Workspace changed after validation. Recompile before review.")
        if staged_feature:
            verification = task.get("verification") or {}
            if (verification.get("revision") != snapshot.tree
                    or verification.get("implementation_attempt") != task["implementation_attempt"]
                    or not task.get("test_report")):
                raise StageError("review_blocked", "Review requires the current passing Unity tests")
        diff = self.clean_output(ctx.workspace.git.diff(ctx, task, snapshot).decode("utf-8", errors="replace"))
        patch_file = ctx.artifact("change", ".diff", "diff")
        patch_file.write_text(diff, encoding="utf-8", newline="\n")
        inputs = {
            **self.brief(task), "revision": snapshot.tree, "changed_files": snapshot.changes, "diff": diff,
            "compile_report": task["compile_report"], "test_report": task["test_report"],
        }
        rules = REVIEW_RULES
        if staged_feature:
            rules += "\n\n" + STAGED_FEATURE_REVIEW_RULES
            inputs.update(test_selection=task.get("test_selection"), tdd_red=task.get("tdd_red"))
        if task.get("flexible_development"):
            rules += "\n\n" + FLEXIBLE_REVIEW_RULES
        try:
            options = {"review": True}
            if task.get("workflow_id") and not getattr(ctx.settings, "ocr_exe", None):
                raise StageError("review_blocked", "Configure Open Code Review Delegate for this workflow")
            if getattr(ctx.settings, "ocr_exe", None):
                checkout = task["compile_report"].get("checkout") or {}
                evidence = collect_ocr_evidence(ctx, snapshot, checkout.get("commit_sha"))
                inputs["ocr"] = evidence
                rules += "\n\n" + OCR_REVIEW_RULES
                options["ocr"] = True
            review_input = ctx.artifact("review-input", ".json", "review_input")
            review_input.write_text(json.dumps(inputs, ensure_ascii=False, indent=2), encoding="utf-8")
            review = ctx.workspace.agent.execute(ctx, rules + "\n\n" + json.dumps(inputs, ensure_ascii=False), **options)
            if options.get("ocr"):
                reviewed = validate_ocr_coverage(evidence, review.pop("reviewed_files"), verdict=review["verdict"])
                review["ocr"] = {key: value for key, value in evidence.items() if key != "rules"}
                review["ocr"]["reviewed_files"] = reviewed
                review["ocr"]["missing_files"] = sorted(
                    {entry["path"] for entry in evidence["reviewable_files"]} - set(reviewed))
        except StageError as error:
            ctx.save(review_result={"verdict": "blocked", "summary": str(error), "issues": [], **error.result})
            raise
        if review.get("session_id") and review["session_id"] == task["agent_session_id"]:
            raise StageError("review_blocked", "Review reused the implementation session")
        self.assert_same_revision(ctx, snapshot.tree)
        if staged_feature:
            review["revision"] = snapshot.tree
            if checkout := task["compile_report"].get("checkout"):
                review["checkout"] = checkout
        ctx.save(review_result=review)
        if review["verdict"] != "pass":
            kind = "review_changes" if review["verdict"] == "request_changes" else "review_blocked"
            raise StageError(kind, "Review did not pass", result=review)
        return review

    def stage_direct_merge(self, ctx):
        task = ctx.task
        if not task.get("merge_journal"):
            source = self.verified_checkout(ctx, task["verification"]["checkout"])
            if source != task["approval"]["claims"]["commit_sha"] or DirectMergeGit(ctx.workspace.git).pin(ctx, task):
                raise StageError("workspace_changed", "The signed checkpoint or its merge pin changed")
            ctx.workspace.git.adopt_checkpoint(ctx, task, source)
        receipt = land_approved(ctx, solve=self.solve_merge, verify=self.verify_merge)
        ctx.save(delivery=receipt, pushed=True, commit_sha=receipt["source_sha"])
        return receipt

    def solve_merge(self, ctx, candidate):
        inputs = {**self.brief(ctx.task), "source_sha": candidate.source_sha, "base_sha": candidate.base_sha,
                  "conflict_paths": list(candidate.conflict_paths)}
        prompt = ("Resolve the listed C# content conflicts in the working files. Preserve both the approved "
                  "feature and concurrent target changes. Edit only these paths. Leave staging, Git operations "
                  "and Unity execution to the Worker. Report the changes using the implementation schema.")
        result = ctx.workspace.agent.execute(ctx, prompt + "\n\n" + json.dumps(inputs, ensure_ascii=False))
        ctx.save(merge_solver={"resolution_id": ctx.task["merge_journal"]["resolution_id"],
                               "session_id": result.get("session_id")})

    def review_merge(self, ctx, candidate, checks):
        workspace = ctx.workspace.git
        ancestor = workspace.text(ctx, "merge-base", candidate.base_sha, candidate.source_sha)
        inputs = {**self.brief(ctx.task), "conflict_paths": list(candidate.conflict_paths),
                  "source_sha": candidate.source_sha, "base_sha": candidate.base_sha, "merge_sha": candidate.commit_sha,
                  "verification": checks}
        for label, start, end in (("target_changes", ancestor, candidate.base_sha),
                                  ("approved_changes", ancestor, candidate.source_sha),
                                  ("resolution_against_target", candidate.base_sha, candidate.commit_sha),
                                  ("resolution_against_source", candidate.source_sha, candidate.commit_sha)):
            diff = workspace.git(ctx, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                                 start, end, "--", *candidate.conflict_paths, limit=ctx.settings.max_diff_bytes)[1]
            inputs[label] = self.clean_output(diff.decode("utf-8", errors="replace"))
        prompt = REVIEW_RULES + "\nDecide whether the conflict resolution preserves both sides' intended behavior."
        review = ctx.workspace.agent.execute(ctx, prompt + "\n\n" + json.dumps(inputs, ensure_ascii=False), review=True)
        session = review.get("session_id")
        if session and session in {ctx.task.get("agent_session_id"), (ctx.task.get("merge_solver") or {}).get("session_id"),
                                   (ctx.task.get("review_result") or {}).get("session_id")}:
            raise StageError("review_blocked", "Merge review reused a previous session", result=review)
        if review.get("verdict") != "pass":
            raise StageError("review_changes" if review.get("verdict") == "request_changes" else "review_blocked",
                             "Independent conflict review did not pass", result=review)
        return review

    def verify_merge(self, ctx, candidate):
        approved_tree = ctx.task["approved_revision"]
        if (candidate.tree_sha != approved_tree
                and (ctx.task["planning"].get("reproduction") or {}).get("method") == "manual"):
            raise StageError("manual_retest_required", "The merge candidate differs from the manually retested tree.",
                             result={"approved_tree": approved_tree, "candidate_tree": candidate.tree_sha,
                                     "candidate_commit": candidate.commit_sha})
        git = DirectMergeGit(ctx.workspace.git)
        selection = ctx.task.get("test_selection")
        lite = bool(ctx.task.get("workflow_id"))
        if ctx.task.get("flexible_development"):
            checked_scopes = {
                mode: [run["scope"] for run in report["runs"]]
                for mode, report in ctx.task["test_report"].items() if report["status"] == "passed"
            }
        else:
            checked_scopes = ctx.task["planning"].get("test_selection")
        if (not lite and not selection) or selection != checked_scopes:
            raise StageError("verification_failed", "The approved test selection changed")
        try:
            if lite:
                validate_lite_candidate_tests(ctx, selection)
            else:
                validate_test_selection(selection, ctx.settings.test_assemblies)
        except ValueError as error:
            raise StageError("verification_failed", str(error)) from error
        if set(selection) - set(ctx.settings.test_modes):
            raise StageError("verification_failed", "An approved test mode is disabled")

        checks = {"mode": "retested", "revision": candidate.tree_sha, "merge_sha": candidate.commit_sha, "runs": []}

        def checked(step, execute, **details):
            git.assert_clean_candidate(ctx, candidate)
            try:
                result = execute()
            except StageError as error:
                if error.kind not in {"cancelled", "recovery_required", "workspace_in_use"}:
                    try:
                        git.assert_clean_candidate(ctx, candidate)
                    except StageError as drift:
                        drift.result.update(step=step, candidate_checks=checks, **details, original_failure={
                            "kind": error.kind, "message": str(error), "result": error.result})
                        raise drift from error
                error.result.update(step=step, candidate_checks=checks, **details)
                raise
            try:
                git.assert_clean_candidate(ctx, candidate)
            except StageError as error:
                error.result.update(step=step, candidate_checks=checks, step_result=result, **details)
                raise
            return result

        checks["compile"] = checked("compile", lambda: ctx.workspace.unity.run(ctx, "compile"))
        for mode in ctx.settings.test_modes:
            for scope in selection.get(mode, ()):
                required = required_cases(ctx.task, mode, scope)
                result = checked(mode, lambda: ctx.workspace.unity.run(
                    ctx, mode, scope=scope, required_passes=required), scope=scope)
                checks["runs"].append({"mode": mode, "scope": scope, **result})
        if candidate.conflict_paths:
            checks["review"] = checked("review", lambda: self.review_merge(ctx, candidate, checks))
        return checks

    def stage_commit(self, ctx):
        task = ctx.task
        staged = task.get("workflow_mode") == "staged-feature"
        if staged and task["pushed"]:
            return task["delivery"]
        if task.get("publish_checkpoints"):
            checkout = task["verification"].get("checkout")
            commit = self.verified_checkout(ctx, checkout)
            ctx.workspace.git.adopt_checkpoint(ctx, task, commit)
            ctx.save(commit_sha=commit, push_state="confirmed")
        else:
            self.push_approved_changes(ctx, staged)
        delivery = {
            "task_branch": task["task_branch"], "base_branch": task["base_branch"], "commit_sha": task["commit_sha"],
            "remote": ctx.settings.git_remote, "pushed": True,
        }
        if staged:
            delivery["mr_status"] = "pending"
        ctx.save(pushed=True, delivery=delivery, **({"push_state": "confirmed"} if staged else {}))
        if task["approval"]["create_pr"]:
            try:
                delivery["pull_request"] = self.publish_pr(ctx)
                if staged:
                    delivery["mr_status"] = "created"
            except StageError as error:
                delivery["pr_error"] = self.clean_output(str(error))
                if staged:
                    delivery["mr_status"] = "failed"
                    ctx.save(pr_error=delivery["pr_error"], delivery=delivery)
                    raise
                ctx.save(pr_error=delivery["pr_error"])
        ctx.save(delivery=delivery)
        return delivery

    def push_approved_changes(self, ctx, staged):
        task = ctx.task
        if not task["commit_sha"]:
            snapshot = ctx.workspace.git.snapshot(ctx, task, check_meta=True)
            if snapshot.tree != task["approved_revision"]:
                raise StageError("workspace_changed", "Reviewed files changed after approval. Revalidate and obtain a new approval.")
            message = (task["approval"]["commit_message"] or task_commit_message(
                task, "实现", attempt=task.get("implementation_attempt")) or f"AI task {task['task_id']}")
            commit = ctx.workspace.git.commit(ctx, task, snapshot, message)
            ctx.save(commit_sha=commit, **({"push_state": "ready"} if staged else {}))
        if staged and task.get("push_state") != "ready":
            # A pre-journal staged task with a saved SHA has the same uncertainty as an interrupted push.
            tip = ctx.workspace.git.remote_task_tip(ctx, task)
            if tip is None:
                raise StageError("push_ambiguous", "A previous push may have completed. The task branch is absent. "
                                 "An operator must reconcile it against the recorded commit.")
            if tip != task["commit_sha"]:
                raise StageError("push_conflict", "The remote task branch references a different commit")
        else:
            ctx.workspace.git.push(ctx, task)

    def publish_pr(self, ctx):
        ctx.check_cancelled()
        task = ctx.task
        staged = task.get("workflow_mode") == "staged-feature"
        if staged and task.get("pull_request"):
            return task["pull_request"]
        adapter = self.adapters[task["pool_id"]]
        if adapter is None:
            raise StageError("pr_failed", "The approved PR/MR adapter is unavailable")
        if staged:
            try:
                tip = ctx.workspace.git.remote_task_tip(ctx, task)
            except StageError as error:
                if error.kind not in {"timeout", "git_failed", "push_conflict"}:
                    raise
                raise StageError("pr_failed", "Could not verify the pushed task branch") from error
            if tip != task["commit_sha"]:
                raise StageError("pr_failed", "Task branch no longer references the approved pushed commit")
        result = adapter.create(ctx.task)
        fields = {"pull_request": result, "pr_error": None}
        if staged:
            delivery = dict(ctx.task["delivery"], pull_request=result, mr_status="created")
            delivery.pop("pr_error", None)
            fields["delivery"] = delivery
        ctx.save(**fields)
        return result

    def report(self, ctx, error):
        task = ctx.task
        data = {key: value for key, value in task.items() if key not in {"remote_identity", "artifacts"}}
        if ctx.job["action"] == "pr" and task.get("workflow_mode") == "staged-feature":
            data.update(workflow_pr_outcome(task, error, now()))
        if ctx.job["action"] == "merge" and not error:
            data.update(status="completed", current_stage="delivered", finished_at=now(), stage_result=task["delivery"],
                        failure_kind=None, error_message=None, exit_code=0)
        if error:
            data["operation_error"] = {"kind": error.kind, "message": str(error), "result": error.result}
            if ctx.job["action"] not in {"recover", "pr"}:
                data.update(status=error.kind if error.kind in {"cancelled", "recovery_required"} else "failed",
                            failure_kind=error.kind, error_message=str(error), finished_at=now(), exit_code=error.exit_code)
                if error.kind == "baseline_asset_metadata":
                    data.update(lease=False, released_at=data["finished_at"])
        path = ctx.artifact("development-report", ".json", "report")
        path.write_text(json.dumps(self.clean_output(data), ensure_ascii=False, indent=2), encoding="utf-8")
        ctx.save(report=path.name)
