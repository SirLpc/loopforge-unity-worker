"""Staged feature actions for the standalone LoopForge Runner client."""

import argparse
import hashlib
import json
import os
import re
import signal
import sys
from pathlib import Path
from uuid import UUID, uuid4

if "SOP_ARGS" in globals():
    api = sys.modules[__name__]
elif __package__:
    from . import worker_client as api
else:
    import worker_client as api


OUTPUTS = {
    "prepare": ("unity-baseline", "baseline"), "design": ("unity-planning", "design"),
    "implement": ("unity-implementation", "implementation"), "review": ("unity-review", "review"),
    "merge": ("unity-delivery", "merge-report"),
}
SCOPE = ("workflow_project_id", "workflow_id", "workflow_run_id")
ASSIGNMENT = ("task_id", "pool_id", "slot_id", "base_commit")
MERGE_RETRYABLE = {"git_failed", "timeout", "workspace_in_use", "license_failed", "package_failed", "startup_failed",
                   "test_execution_failed", "push_failed", "recovered", "report_io_failed"}


def require(condition, message):
    if not condition:
        raise api.ClientError(message)


def baseline_warnings(test_report):
    return [{"mode": mode, "scope": run["scope"], "baseline_commit": run["baseline_commit"],
             "known_baseline_failures": run["known_baseline_failures"]}
            for mode, report in test_report.items() for run in report.get("runs", ())
            if run.get("known_baseline_failures")]


def may_retry_merge(task, job):
    journal = task.get("merge_journal") or {}
    if journal.get("status") == "abandoned":
        return False
    if journal.get("status") == "confirmed":
        return True
    # The Worker enforces the same admission rules. Keep blocked verification on its original job and reports.
    prior_check = journal.get("verification_failure")
    if prior_check and prior_check["kind"] not in MERGE_RETRYABLE | {"recovery_required", "cancelled"}:
        return False
    failure = job.get("failure_kind")
    return (failure in MERGE_RETRYABLE or job["status"] == "recovery_required"
            or failure == "worker_error" and journal.get("status") == "in_flight")


def review_feedback(review):
    findings = [f"{issue['file']}:{issue['line']} — {issue['description']} {issue['suggestion']}"
                for issue in review["issues"]]
    return "\n".join([review["summary"], *findings])[:4000]


def mounted_evidence(ref):
    require(re.fullmatch(r"unity-[a-z]+", ref["name"]), "Invalid upstream artifact name")
    for path in Path(".agentflow/inputs").glob("**/" + ref["name"] + ".json"):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() == ref["sha256"]:
            value = json.loads(raw)
            require(isinstance(value, dict), "Invalid mounted feature evidence")
            return value
    raise api.ClientError("No mounted artifact matches the current platform digest")


def save_bytes(path, data):
    tmp = path.with_name("." + path.name + "." + uuid4().hex)
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write_report(node, sections, *, filename=None):
    title = {"prepare": "准备分支与 Unity 基线", "design": "方案设计", "implement": "开发实现", "review": "独立评审",
             "test": "测试验证", "merge": "合入主线"}[node]
    lines = ["# " + title, ""]
    for label, value in sections.items():
        lines.extend(["## " + label, ""])
        if isinstance(value, str):
            lines.append(value)
        else:
            lines.extend(["```json", json.dumps(value, ensure_ascii=False, indent=2), "```"])
        lines.append("")
    path = Path(filename or OUTPUTS[node][1] + ".md")
    save_bytes(path, "\n".join(lines).encode("utf-8"))


class FeatureStage:
    def __init__(self, client, args, context):
        self.client = client
        self.args = args
        self.ctx = context
        self.node = context["node_id"]
        self.profile = api.lite_planning_profile(context["workflow_project_id"], context["workflow_id"])
        require(self.profile is not None and context.get("delivery_mode") == "direct-merge",
                "Signed context does not belong to a Lite direct-merge workflow")
        self.attempt = context["node_attempt"]
        self.ref = context.get("upstream")
        require(self.node in OUTPUTS and "feature-" + self.node == args.action
                and (self.node == "prepare") == (self.ref is None),
                "Signed context belongs to a different stage")
        self.source = mounted_evidence(self.ref) if self.ref else {}
        if self.source:
            require(all(self.source.get(k) == context[k] for k in SCOPE) and self.source["pool_id"] == args.pool,
                    "Upstream evidence belongs to a different workflow or pool")
            task_id = self.source["task_id"]
        else:
            payload = {"workflow_mode": "staged-feature", "planning_profile": self.profile, "pool_id": args.pool,
                       "publish_checkpoints": True, "delivery_mode": "direct-merge", "workflow_id": context["workflow_id"],
                       "workflow_project_id": context["workflow_project_id"], "workflow_run_id": context["workflow_run_id"],
                       "requirement": context["requirement"],
                       "request_id": api.operation_id(context["workflow_run_id"], "feature-create", 0)}
            created = client.request("/api/v1/planning-tasks", payload)
            self.create_job = created["job_id"]
            task_id = created["task_id"]
        self.task_id = str(UUID(task_id))
        self.path = "/api/v1/tasks/" + self.task_id
        self.task = client.request(self.path)
        self.check_task()
        self.scope = ":".join((self.task_id, self.node, self.ref["id"] if self.ref else "create",
                               str(context["rework"])))
        self.last_job = None

    def check_task(self):
        t = self.task
        require(t.get("task_id") == self.task_id and t.get("workflow_mode") == "staged-feature"
                and t.get("planning_profile") == self.profile and t.get("pool_id") == self.args.pool
                and t.get("delivery_mode") == self.ctx["delivery_mode"]
                and t.get("publish_checkpoints") is True and t.get("workflow_id") == self.ctx["workflow_id"]
                and all(t.get(k) == self.ctx[k] for k in ("workflow_run_id", "workflow_project_id")),
                "Worker assignment does not match this staged feature")
        if self.source:
            require(all(t.get(k) == self.source[k] for k in ASSIGNMENT), "Worker slot or Git baseline changed")

    def operation_receipt(self, operation):
        # Admission receipts survive loss of the Runner workspace.
        for generation in range(self.attempt, 0, -1):
            request_id = api.operation_id(self.scope, operation, generation)
            receipt = self.client.request(self.path + "/operations/" + request_id)
            if receipt["job"]:
                break
        return generation, request_id, receipt

    def job(self, action, payload=None, *, version="", predecessor=None):
        """Use the Worker's admission record to join a phase or retry a failed attempt."""
        operation = action + ":" + version
        job_action = "merge" if action == "workflow-deliver" else action
        generation, request_id, receipt = self.operation_receipt(operation)
        job = receipt["job"]
        if job:
            require(job["task_id"] == self.task_id and job["action"] == job_action, "Foreign operation receipt")
        self.task = self.client.request(self.path)
        self.check_task()
        current = self.task.get("job_id")
        previous_failure = None
        if job and job["status"] in {"queued", "running"}:
            require(job["job_id"] == current, "Another Worker job is active")
        if job and generation < self.attempt:
            recovered = receipt.get("recovered_by")
            # A failed check that requires edits cannot rerun on the same implementation.
            needs_rework = action == "review" and job.get("failure_kind") == "review_changes"
            if job["action"] == "merge":
                needs_rework = not may_retry_merge(self.task, job)
            if not needs_rework and (job["status"] == "failed" and current == job["job_id"]
                                     or job["status"] == "recovery_required" and recovered and current == recovered
                                     and self.task["status"] == "failed" and self.task.get("failure_kind") == "recovered"):
                if job["status"] == "failed":
                    previous_failure = job
                job = None
                predecessor = current
        if job is None:
            require(predecessor is None or current == predecessor, "Current Worker job differs from the upstream evidence")
            request_id = api.operation_id(self.scope, operation, self.attempt)
            route = self.path + "/" + action + "?after_job=" + str(UUID(current))
            try:
                job = self.client.request(route, {**(payload or {}), "request_id": request_id})
            except api.WorkerHTTPError as error:
                if error.status != 409 or not previous_failure:
                    raise
                # A terminal Worker stage can reject retry admission. Report its recorded failure.
                job = previous_failure
            require(job["task_id"] == self.task_id and job["action"] == job_action, "Worker admitted a different operation")
        job_id = str(UUID(job["job_id"]))
        try:
            self.task, job = api.wait_job(self.client, self.path, job_id, self.args.wait_seconds, self.args.follow,
                                         queue_wait_seconds=self.args.queue_wait_seconds, detach_on_timeout=True)
        except (KeyboardInterrupt, api.Interrupted):
            current_task = self.client.request(self.path)
            running = self.client.request("/api/v1/jobs/" + job_id)
            if current_task.get("job_id") == job_id and running["status"] in {"queued", "running"}:
                self.client.request(self.path + "/cancel?after_job=" + job_id,
                                    {"request_id": api.operation_id(job_id, "cancel", 0)})
            raise api.ClientError("Node stopped while waiting for Worker job " + job_id) from None
        self.check_task()
        require(job["task_id"] == self.task_id and job["job_id"] == job_id and job["action"] == job_action,
                "Worker polling returned a different operation")
        self.last_job = job
        if job["status"] == "succeeded":
            return job

        failure = {k: job.get(k) for k in ("job_id", "action", "status", "failure_kind", "error_message", "stage_result")}
        references = api.handoff(self.task, job)["artifact_reference"]
        evidence = {"Worker 作业": failure, "Worker 产物": references}
        if self.task.get("delivery"):
            evidence["已记录的交付"] = self.task["delivery"]
        message = (f"Worker {action} job {job_id}: {job.get('failure_kind') or job['status']}. "
                   f"{job.get('error_message') or ''} {' '.join(references)}").strip()
        if action == "plan" and job.get("failure_kind") == "planning_input_required":
            questions = (job.get("stage_result") or {}).get("questions", [])
            retry = (f"POST /api/runs/{self.ctx['workflow_run_id']}/retry "
                     '{"nodeId":"design","reason":"在此填写以上问题的答案"}')
            evidence["补充设计输入后重试"] = retry
            message = "\n".join([message, *questions, retry])
        write_report(self.node, evidence)
        raise api.ClientError(message)

    def current(self, stage):
        require(self.task["job_id"] == self.last_job["job_id"] and self.task["current_stage"] == stage,
                "A different Worker job or phase is current")

    def prepare(self):
        options = {"queue_wait_seconds": self.args.queue_wait_seconds} if self.args.queue_wait_seconds else {}
        self.job("prepare", options, predecessor=self.create_job)
        self.current("prepared")
        require(self.task["lease"] and self.task["baseline"] and self.task["task_branch"]
                and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", self.task["prepared_commit"]),
                "Worker has no prepared baseline for the assigned branch")
        fields = {k: self.task[k] for k in ("baseline", "prepared_commit", "task_branch")}
        return fields, {"需求": self.ctx["requirement"], "任务分支": fields["task_branch"],
                        "远端基线": self.task["base_commit"], "准备提交": fields["prepared_commit"], "基线检查": fields["baseline"]}

    def design(self):
        keys = ("baseline", "prepared_commit", "task_branch")
        require(self.task["lease"] and all(self.task[k] == self.source[k] for k in keys),
                "Worker planning inputs differ from the current assignment")
        self.job("plan", {"feedback": self.ctx["feedback"]}, predecessor=self.source["job_id"])
        self.current("plan_ready")
        plan = api.planning_artifact(self.task)
        planning = self.task["planning"]
        documents = planning["documents"]
        require(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", documents["commit_sha"]),
                "Missing document commit")
        for name in ("spec", "plan"):
            info = documents[name]
            require(isinstance(planning[name], str) and planning[name].strip(), "Missing committed " + name)
            raw = planning[name].encode("utf-8")
            require(re.fullmatch(r"docs/superpowers/" + name + r"s/[^/\\]+\.md", info["path"])
                    and hashlib.sha256(raw).hexdigest() == info["sha256"],
                    "Committed " + name + " differs from its recorded path or digest")
            save_bytes(Path(name + ".md"), raw)
        plan.update(documents=documents, manual_validation=planning["manual_validation"],
                    prepared_commit=self.task["prepared_commit"])
        report = {"需求": plan["requirement_summary"], "方案": plan["plan"], "验收标准": plan["acceptance_criteria"],
                  "源码依据": plan["source_evidence"], "基线检查": plan["baseline"], "测试范围": plan["test_selection"]}
        if "require_all_tests_pass" in plan:
            report["验收规则"] = "要求全部用例通过" if plan["require_all_tests_pass"] else "允许与本次验收无关的已知基线断言失败"
            report["必须通过的现有用例"] = plan.get("required_tests", [])
        if "test_baseline" in plan:
            report["开发前测试基线"] = plan["test_baseline"]
        if self.profile == "issue-fix":
            require(isinstance(plan.get("reproduction"), dict), "The Bug plan has no reproduction evidence")
            report["缺陷复现"] = plan["reproduction"]
            if "reproduction_baseline" in plan:
                report["基线夹具验证"] = plan["reproduction_baseline"]
            report["源提交与准备提交"] = [plan["base_commit"], plan["prepared_commit"]]
        return plan, report

    def implement(self):
        plan = self.source
        api.check_planning_assignment(self.task, plan)
        require(self.task["prepared_commit"] == plan["prepared_commit"]
                and all(self.task["planning"][k] == plan[k] for k in ("documents", "manual_validation")),
                "The prepared commit or committed plan differs from the platform evidence")
        require(self.task["lease"], "Worker no longer holds the planning lease")
        if not self.task.get("approved_plan_digest"):
            self.job("accept-plan", {k: plan[k] for k in ("slot_id", "base_commit", "plan_digest")},
                     predecessor=plan["job_id"])
            self.current("plan_accepted")
        require(self.task["approved_plan_digest"] == plan["plan_digest"], "Worker did not freeze the matched plan")
        worker_round, target = self.task["implementation_attempt"], self.ctx["rework"]
        require(worker_round <= target <= worker_round + 1, "Stale or skipped Worker rework round")
        predecessor = self.task["job_id"] if self.task["current_stage"] == "plan_accepted" else ""
        if target:
            predecessor = self.task["job_id"]
            if worker_round == target:
                feedback = self.task["rework_feedback"]
            elif self.task["status"] == "failed" and self.task.get("failure_kind") == "review_changes":
                review = self.task.get("review_result") or {}
                require(review.get("verdict") == "request_changes" and review.get("revision") == self.task["revision"],
                        "Worker lacks a change request for the current revision")
                feedback = review_feedback(review)
            else:
                require(not self.ctx.get("feedback_error"), self.ctx.get("feedback_error"))
                feedback = self.ctx["feedback"]
            self.job("rework", {"workflow_run_id": self.ctx["workflow_run_id"], "implementation_attempt": target,
                                "feedback": feedback}, predecessor=predecessor)
            predecessor = self.last_job["job_id"]
        self.job("run", predecessor=predecessor)
        self.current("tested")
        require(self.task["implementation_attempt"] == target, "Worker edited a different round")
        revision = self.task["revision"]
        compiled = self.task["compile_report"]
        verification = self.task.get("verification") or {}
        expected = {"revision": revision, "implementation_attempt": target, "test_job_id": self.last_job["job_id"],
                    "checkout": compiled["checkout"]}
        require(revision and compiled["revision"] == revision and verification == expected and self.task.get("test_report"),
                "Worker lacks verification for the compiled candidate")
        red = self.task.get("tdd_red")
        fields = {"plan_digest": plan["plan_digest"], "revision": revision, "implementation_attempt": target,
                  "changed_files": self.task.get("changed_files", []), "compile_report": compiled,
                  "tdd_red": red, "verification": verification, "test_report": self.task["test_report"]}
        return fields, {"修改": fields["changed_files"], "实现结果": self.task.get("implementation_result"),
                        "编译结果": compiled, "TDD 红灯": fields["tdd_red"], "测试结果与范围": fields["test_report"]}

    def validated_tree(self):
        require(all(self.source.get(k) == self.task.get(k) for k in ("revision", "implementation_attempt"))
                and self.source["implementation_attempt"] == self.ctx["rework"]
                and self.task["approved_plan_digest"] == self.source["plan_digest"] and self.source["revision"],
                "Upstream evidence differs from the current Worker revision, round or frozen plan")
        return {k: self.source[k] for k in ("revision", "implementation_attempt", "plan_digest")}

    def review(self):
        fields = self.checked_tests()
        require(self.task["compile_report"] == self.source["compile_report"]
                and self.task.get("tdd_red") == self.source["tdd_red"], "Worker development evidence changed")
        self.job("review", predecessor=self.source["job_id"])
        self.current("reviewed")
        fields = self.checked_tests()
        result = self.task["review_result"]
        checkout = fields["verification"].get("checkout")
        require(result["revision"] == fields["revision"] and result["verdict"] == "pass"
                and result.get("checkout") == checkout, "Review did not pass")
        sections = {}
        if checkout:
            sections["待验收版本"] = f"- 分支 `{checkout['branch']}`\n- 提交 SHA `{checkout['commit_sha']}`"
        if self.task["planning"].get("manual_validation"):
            sections["计划中的人工验收项"] = self.task["planning"]["manual_validation"]
            if reason := self.task["planning"].get("manual_reason"):
                sections["采用人工验收的原因"] = reason
            if (self.task["planning"].get("reproduction") or {}).get("method") == "manual":
                sections["人工复测记录"] = (
                    "审批时在补充上下文中填写两行  \n"
                    "复测场景：实际验证的场景与条件  \n"
                    "复测结果：通过  \n"
                    "原缺陷仍复现时，使用同样格式退回，并将结果填写为「仍复现」。"
                )
        if warnings := baseline_warnings(fields["test_report"]):
            sections["已有基线失败"] = warnings
        write_report("test", {**sections, "验证记录": fields["verification"], "测试结果与范围": fields["test_report"],
                              "独立评审": result}, filename="test-report.md")
        return {**fields, "review_result": result}, {"独立评审": result}

    def checked_tests(self):
        fields = self.validated_tree()
        verification = self.source["verification"]
        require(self.task.get("verification") == verification and self.task["test_report"] == self.source["test_report"],
                "Worker verification or tests differ from the current platform evidence")
        return {**fields, "verification": verification, "test_report": self.source["test_report"]}

    def approved_delivery(self):
        fields = self.checked_tests()
        approval = self.ctx["approval"]
        claims = approval["claims"]
        expected = {**{k: self.source[k] for k in (*ASSIGNMENT, "workflow_id", "workflow_run_id", "plan_digest",
                                                   "revision", "implementation_attempt")},
                    "project_id": self.ctx["workflow_project_id"], "test_job_id": fields["verification"]["test_job_id"],
                    "test_artifact_id": self.ref["id"], "test_digest": self.ref["sha256"]}
        checkout = fields["verification"].get("checkout")
        if checkout is not None:
            expected["commit_sha"] = checkout["commit_sha"]
        require(claims.get("delivery_mode") == self.ctx["delivery_mode"] and checkout
                and all(claims.get(k) == v for k, v in expected.items()), "Delivery approval differs from the tested assignment")
        previous = self.task.get("approval")
        if previous:
            require(previous.get("claims") == claims, "Worker is delivering a different approval")
        self.job("workflow-deliver", {"approval": approval}, version=claims["approval_artifact_id"],
                 predecessor=self.source["job_id"])
        # A merge node may reconnect after its own release was already admitted.
        # The release operation receipt below binds the successor to this merge.
        if self.task["job_id"] == self.last_job["job_id"]:
            self.current("delivered")
            require(self.task["status"] == "completed", "Worker did not complete delivery")
        self.checked_tests()
        require(self.task["approval"]["claims"] == claims,
                "Worker did not finish this approved delivery")
        return fields, claims

    def confirmed_merge(self, job, claims):
        task = self.task
        receipt = task.get("delivery") or {}
        journal = task.get("merge_journal") or {}
        checkout = task["verification"]["checkout"]
        require(job["task_id"] == self.task_id and job["action"] == "merge" and job["status"] == "succeeded"
                and job.get("stage_result") == receipt and journal.get("status") == "confirmed"
                and journal.get("receipt") == receipt and journal.get("approval") == claims == task["approval"]["claims"]
                and all(receipt.get(k) == journal.get(k) for k in ("source_sha", "task_branch", "target_branch",
                                                                    "base_sha", "target_sha"))
                and task.get("pushed") is True and receipt.get("status") == "merged" and receipt.get("mode") == "direct-merge"
                and receipt.get("task_branch") == checkout["branch"] == task["task_branch"]
                and receipt.get("source_sha") == checkout["commit_sha"] == claims["commit_sha"] == task["commit_sha"]
                and receipt.get("target_branch") == task["base_branch"]
                and all(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", receipt.get(key) or "")
                        for key in ("base_sha", "target_sha", "merge_sha")),
                "Worker lacks a confirmed receipt for this approved merge")
        paths = receipt.get("conflict_paths")
        checks = receipt.get("verification") or {}
        approved_warnings = baseline_warnings(task["test_report"])
        require(isinstance(paths, list) and all(isinstance(path, str) and path.lower().endswith(".cs") for path in paths),
                "Invalid Worker merge conflict evidence")
        # An already-landed approved source can supersede an earlier candidate in the journal.
        if receipt["merge_sha"] != receipt["source_sha"]:
            require(checks == journal.get("verification") and paths == journal.get("conflict_paths")
                    and receipt["merge_sha"] == journal.get("merge_sha"), "Landed candidate evidence changed")
        if checks.get("mode") == "reused":
            approved_tree = (receipt["merge_sha"] == receipt["source_sha"] or
                             receipt["merge_sha"] == journal.get("merge_sha") and journal.get("tree_sha") == claims["revision"])
            original = {"mode": "reused", **task["verification"]}
            if approved_warnings:
                original["baseline_warnings"] = approved_warnings
                approved_tree = approved_tree and (receipt["merge_sha"] == receipt["source_sha"] or
                    all(warning["baseline_commit"] == receipt["base_sha"] for warning in approved_warnings))
            require(not paths and approved_tree and checks == original,
                    "Original test evidence differs from the landed tree")
        else:
            compile_report = checks.get("compile") or {}
            require(checks.get("mode") == "retested" and checks.get("merge_sha") == receipt["merge_sha"] == journal.get("merge_sha")
                    and checks.get("revision") == journal.get("tree_sha") and
                    re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", checks.get("revision") or "")
                    and compile_report.get("mode") == "compile" and compile_report.get("exit_code") == 0
                    and (not paths or (checks.get("review") or {}).get("verdict") == "pass"),
                    "Worker lacks passing compile or independent review for the landed candidate")
            runs = checks.get("runs") or []
            scopes = [(mode, scope) for mode, items in task["test_selection"].items() for scope in items]
            planning = task.get("planning") or {}
            manual = planning.get("manual_validation")
            compile_only = (task["test_selection"] == planning.get("test_selection") == {}
                            and isinstance(manual, str) and manual.strip())
            require((scopes or compile_only) and isinstance(checks.get("runs"), list) and len(runs) == len(scopes), "Worker did not retest every approved scope")
            for run in runs:
                key = (run.get("mode"), run.get("scope"))
                known = run.get("known_baseline_failures", [])
                approved = {case["name"]: case["fingerprint"] for warning in approved_warnings
                            if (warning["mode"], warning["scope"]) == key for case in warning["known_baseline_failures"]}
                conclusive = run.get("passed", 0) > 0 and run.get("inconclusive") == 0
                if known:
                    conclusive = (conclusive and run.get("skipped") == 0 and run.get("exit_code") in (0, 2)
                                  and run.get("baseline_commit") == receipt["base_sha"] and run.get("baseline_test_results")
                                  and run.get("failed") == len({case["name"] for case in known}) == len(known)
                                  and all(approved.get(case["name"]) == case["fingerprint"] for case in known))
                else:
                    conclusive = conclusive and run.get("exit_code") == 0 and run.get("failed") == 0
                require(key in scopes and conclusive, "Invalid candidate test evidence")
                scopes.remove(key)
        return receipt

    def merge(self):
        fields, claims = self.approved_delivery()
        merge = self.last_job
        delivery = self.confirmed_merge(merge, claims)
        fields.update(delivery=delivery, approval_artifact_id=claims["approval_artifact_id"])
        sections = {"主线合入回执": delivery}
        checks = delivery["verification"]
        warnings = checks.get("baseline_warnings") or [run for run in checks.get("runs", ()) if run.get("known_baseline_failures")]
        if warnings:
            sections["已有基线失败"] = warnings
        self.job("release", version=claims["approval_artifact_id"], predecessor=merge["job_id"])
        self.current("delivered")
        self.checked_tests()
        self.confirmed_merge(merge, claims)
        released = self.last_job["stage_result"]
        require(self.task["status"] == "completed" and self.task["lease"] is False
                and released.get("released") is True, "Worker did not confirm release")
        fields.update(merge_job_id=merge["job_id"], release_job_id=self.last_job["job_id"], release=released)
        sections["槽位归还"] = {"slot_id": self.task["slot_id"], **released}
        return fields, sections

    def run(self):
        fields, sections = getattr(self, self.node)()
        record = {**{k: self.ctx[k] for k in (*SCOPE, "node_id", "node_attempt")},
                  **{k: self.task[k] for k in ASSIGNMENT}, **fields, "job_id": self.last_job["job_id"],
                  "parent_artifact_id": self.ref["id"] if self.ref else None}
        references = api.handoff(self.task, self.last_job)["artifact_reference"]
        record["artifact_reference"] = references
        name = OUTPUTS[self.node][0]
        api.save_json(name + ".json", record)
        write_report(self.node, {**sections, "Worker 任务": self.task_id, "Worker 作业": record["job_id"],
                                 "Worker 产物": references})
        return 0


def feature_main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=api.FEATURE_ACTIONS)
    parser.add_argument("--pool", required=True)
    parser.add_argument("--wait-seconds", type=int, default=int(os.environ.get("UNITY_WORKER_WAIT_SECONDS", "14400")))
    parser.add_argument("--queue-wait-seconds", type=int)
    parser.add_argument("--follow", action="store_true")
    args = parser.parse_args(argv)
    if args.wait_seconds <= 0 or (args.queue_wait_seconds is not None and
                                  (args.action != "feature-prepare" or not 1 <= args.queue_wait_seconds <= 86400)):
        parser.error("Select a positive wait and a prepare queue timeout from 1 to 86400")

    def interrupt(signum, frame):
        raise api.Interrupted("Runner stopped the feature stage")

    signal.signal(signal.SIGTERM, interrupt)
    try:
        context = api.planning_context(args.action)
        client = api.Client(os.environ.get("UNITY_WORKER_URL", ""), os.environ.get("UNITY_WORKER_TOKEN", ""),
                            reconnect_seconds=90)
        return FeatureStage(client, args, context).run()
    except (OSError, KeyError, TypeError, ValueError, api.ClientError) as error:
        print("Unity Worker: " + str(error), file=sys.stderr)
        return 1
