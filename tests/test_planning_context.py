import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import json

from integrations.loopforge.install_sops import Target, staged_feature_workflow
from integrations.loopforge.planning_context import (
    ContextError, run_context, sandbox_identity, signed_context, write_context,
)
from integrations.loopforge.worker_client import read_planning_context

PROJECT = "garden-worker"


class PlanningContextTests(unittest.TestCase):
    def run_state(self):
        return {"id": "run-890", "workflowId": PROJECT + "-ui", "status": "running", "input": "Exact input\n",
                "executionContext": {"projectId": PROJECT},
                "workflowSnapshot": {"projectId": PROJECT, "nodes": [
                    {"id": "worker-plan", "type": "script"}, {"id": "plan-approval", "type": "approval"},
                    {"id": "handoff", "type": "script"},
                ]}, "nodes": {"worker-plan": {"status": "running", "attempt": 2, "reworkCount": 1,
                                             "feedback": "Use a stronger check"}}}

    def test_context_contains_the_real_run_input_and_rework(self):
        state = self.run_state()
        result = run_context(state, "run-890", "plan", PROJECT)
        self.assertEqual(result, {"workflow_run_id": "run-890", "planning_profile": "ui", "requirement": "Exact input",
                                  "feedback": "Use a stronger check", "rework": 1, "attempt": 2})
        for changes in ({"workflowId": PROJECT + "-product"}, {"pauseRequested": True}, {"cancelRequested": True},
                        {"executionContext": {"projectId": "alternate-project"}}, {"id": "run-891"}):
            with self.subTest(changes=changes), self.assertRaises(ContextError):
                run_context({**state, **changes}, "run-890", "plan", PROJECT)

    def test_handoff_requires_current_approval_and_plan_hash(self):
        state = self.run_state()
        state["nodes"]["worker-plan"]["status"] = "succeeded"
        state["nodes"]["plan-approval"] = {"status": "succeeded", "attempt": 3}
        state["nodes"]["handoff"] = {"status": "running"}
        state["artifacts"] = [
            {"nodeId": "worker-plan", "attempt": 1, "name": "unity-planning", "sha256": "a" * 64},
            {"nodeId": "worker-plan", "attempt": 2, "name": "unity-planning", "sha256": "b" * 64},
            {"nodeId": "plan-approval", "attempt": 2, "name": "decision"},
        ]
        with self.assertRaises(ContextError):
            run_context(state, "run-890", "approve", PROJECT)
        state["artifacts"].append({"nodeId": "plan-approval", "attempt": 3, "name": "decision"})
        self.assertEqual(run_context(state, "run-890", "approve", PROJECT)["plan_sha256"], "b" * 64)

    def test_container_identity_requires_its_actual_project_runner_mount(self):
        hostname = "012345abcdef"
        workspace = Path("/operator/runner/workspaces")
        metadata = {"Id": hostname + "c" * 52, "Name": "/agentflow-rt-run-run-890-" + "a" * 12,
                    "Config": {"Hostname": hostname}, "State": {"Running": True}, "Mounts": [
                        {"Type": "bind", "Source": str(workspace / "runs" / "run-890" / "workspace"),
                         "Destination": "/workspace"}]}
        with patch("integrations.loopforge.planning_context.subprocess.run", return_value=SimpleNamespace(stdout=json.dumps([metadata]))):
            self.assertEqual(sandbox_identity(hostname, workspace), ("run-890", "run-890"))
            for name, root in (("--invalid-arg", workspace), (hostname, workspace / "alternate")):
                with self.subTest(name=name, root=root), self.assertRaises(ContextError):
                    sandbox_identity(name, root)

    @unittest.skipUnless(sys.platform == "linux", "The Runner context relay requires Linux")
    def test_local_context_writes_atomically_to_the_real_workspace(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "runs" / "run-890" / "workspace"
            workspace.mkdir(parents=True)
            unrelated = root / "unrelated"
            unrelated.write_text("unchanged", encoding="utf-8")
            target = workspace / ".unity-worker-context.json"
            target.symlink_to(unrelated)
            record = signed_context("s" * 32, {"012345abcdef": {"operation": "plan"}}, 100)
            write_context(root, "run-890", record)
            self.assertFalse(target.is_symlink())
            self.assertEqual(json.loads(target.read_text()), record)
            with patch("integrations.loopforge.worker_client.time.time", return_value=101):
                self.assertEqual(read_planning_context(target, "plan", "s" * 32, "012345abcdef", 100)["operation"],
                                 "plan")
            self.assertEqual(unrelated.read_text(), "unchanged")
            workspace = root / "runs" / "run-891" / "workspace"
            workspace.parent.mkdir()
            workspace.symlink_to(target.parent, target_is_directory=True)
            with self.assertRaises(OSError):
                write_context(root, "run-891", {"replaced": True})
            self.assertEqual(json.loads(target.read_text()), record)

    def publish_contexts(self, bindings, clock, *, inspect_delay=0, read_delay=1, **options):
        from integrations.loopforge import planning_context as relay

        owners = dict(bindings.values())
        writes = []

        def identify(sandbox, _workspace_root):
            clock[0] += inspect_delay
            return bindings[sandbox]

        def read(path):
            clock[0] += read_delay
            run_id = path.rsplit("/", 1)[1]
            state = self.run_state()
            state.update(id=run_id, executionContext={"projectId": PROJECT, "workspaceRunId": owners[run_id]})
            return state

        def capture(_workspace_root, owner, envelope):
            writes.append((owner, clock[0], envelope))

        with (patch.object(relay.time, "time", side_effect=lambda: clock[0]),
              patch.object(relay, "list_sandboxes", return_value=list(bindings)),
              patch.object(relay, "sandbox_identity", side_effect=identify),
              patch.object(relay, "write_context", side_effect=capture)):
            relay.publish_workspace_contexts(Path("/local"), "s" * 32, read, PROJECT, **options)
        return writes

    def test_contexts_publish_while_each_workspace_observation_is_fresh(self):
        bindings = {"012345abcdef": ("run-890", "run-890"), "abcdef012345": ("run-891", "run-891")}
        writes = self.publish_contexts(bindings, [100], inspect_delay=3, read_delay=3)
        self.assertEqual([(owner, written) for owner, written, _ in writes], [("run-890", 106), ("run-891", 112)])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "context.json"
            for sandbox, (owner, written, envelope), expected_issue in zip(bindings, writes, (103, 109)):
                self.assertEqual(envelope["payload"]["issued_at"], expected_issue)
                path.write_text(json.dumps(envelope), encoding="utf-8")
                with patch("integrations.loopforge.worker_client.time.time", return_value=written):
                    ctx = read_planning_context(path, "plan", "s" * 32, sandbox, 101)
                self.assertEqual(ctx["workflow_run_id"], owner)

    def test_shared_workspace_preserves_fresh_contexts_with_their_original_age(self):
        from integrations.loopforge.worker_client import ClientError

        first, second = "012345abcdef", "abcdef012345"
        bindings = {first: ("run-890", "run-890"), second: ("run-891", "run-890")}
        recent_contexts = {}
        self.publish_contexts(bindings, [100], recent_contexts=recent_contexts)
        _, written, envelope = self.publish_contexts(bindings, [104], recent_contexts=recent_contexts)[0]
        self.assertEqual(set(envelope["payload"]["sandboxes"]), {first, second})
        self.assertEqual(envelope["payload"]["issued_at"], 101)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "context.json"
            path.write_text(json.dumps(envelope), encoding="utf-8")
            with patch("integrations.loopforge.worker_client.time.time", return_value=written):
                self.assertEqual(read_planning_context(path, "plan", "s" * 32, second, 100)["workflow_run_id"], "run-891")
                with self.assertRaises(ClientError):
                    read_planning_context(path, "plan", "s" * 32, second, 102)
        _, _, envelope = self.publish_contexts(bindings, [116], recent_contexts=recent_contexts)[0]
        self.assertEqual(set(envelope["payload"]["sandboxes"]), {first})


class FeatureContextTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        from uuid import uuid4
        from integrations.loopforge import planning_context

        self.relay = planning_context
        self.key = "relay-test-key-" * 3
        self.run_id = "run-890"
        self.task_id, self.test_job_id = str(uuid4()), str(uuid4())
        order = ("clarify", "design", "implement", "review", "accept", "mr", "deliver")
        self.run = {
            "id": self.run_id, "workflowId": PROJECT + "-feature", "status": "running", "input": "Add a garden",
            "executionContext": {"projectId": PROJECT}, "workflowSnapshot": {
                "id": PROJECT + "-feature", "projectId": PROJECT,
                "nodes": [{"id": n, "type": "approval" if n == "accept" else "script"} for n in order],
                "edges": [{"source": a, "target": b, "when": "success"} for a, b in zip(order, order[1:])]},
            "nodes": {n: {"nodeId": n, "attempt": 3, "status": "succeeded", "reworkCount": int(n == "implement")}
                      for n in order}, "artifacts": []}
        self.run["nodes"]["mr"]["status"] = "running"
        self.run["nodes"]["deliver"]["status"] = "pending"
        self.bodies = {}
        parent = None
        for node, name in zip(order, ("unity-scope", "unity-planning", "unity-implementation", "unity-review", "decision")):
            identifier = "artifact-94-" + node
            record = dict(node_id=node, node_attempt=3, workflow_project_id=PROJECT, workflow_id=PROJECT + "-feature",
                          workflow_run_id=self.run_id, task_id=self.task_id, pool_id="garden", slot_id="slot-2",
                          base_commit="b" * 40, parent_artifact_id=parent, job_id=str(uuid4()))
            if node != "clarify":
                record["plan_digest"] = "e" * 64
            if node in {"implement", "review"}:
                record.update(revision="f" * 40, implementation_attempt=1)
            if node == "review":
                record["review_result"] = {"verdict": "pass", "revision": record["revision"]}
            if node in {"implement", "review"}:
                record["verification"] = {"revision": record["revision"], "test_job_id": self.test_job_id,
                                          "implementation_attempt": 1}
                record["test_report"] = {"editmode": {"status": "passed"}}
            if node == "implement":
                record["job_id"] = self.test_job_id
            body = (b"# Approval\n\nApproved by a human gate.\n\nReviewed tests\n" if node == "accept"
                    else json.dumps(record).encode())
            self.run["artifacts"].append(dict(id=identifier, runId=self.run_id, nodeId=node, attempt=3,
                                              name=name, sha256=hashlib.sha256(body).hexdigest()))
            self.bodies[identifier] = body
            parent = identifier

    def context(self):
        return self.relay.feature_context(self.run, self.run_id, PROJECT, self.bodies.__getitem__, self.key, 1000)

    def set_feature_evidence(self, node, **fields):
        from hashlib import sha256

        meta = next(artifact for artifact in self.run["artifacts"] if artifact["nodeId"] == node)
        record = json.loads(self.bodies[meta["id"]])
        record.update(fields)
        body = json.dumps(record).encode()
        self.bodies[meta["id"]] = body
        meta["sha256"] = sha256(body).hexdigest()

    def set_feature_checkout(self, branch):
        checkout = {"branch": branch, "commit_sha": "d" * 40}
        self.set_feature_evidence("implement", compile_report={"checkout": checkout})
        self.set_feature_evidence("review", review_result={"verdict": "pass", "revision": "f" * 40,
                                                            "checkout": checkout})
        for node in ("implement", "review"):
            self.set_feature_evidence(node, verification={"revision": "f" * 40, "test_job_id": self.test_job_id,
                                                          "implementation_attempt": 1, "checkout": checkout})

    def use_lite_snapshot(self, suffix="feature-lite"):
        import hashlib
        wf, nodes = self.run["workflowSnapshot"], self.run["nodes"]
        wf["id"] = self.run["workflowId"] = PROJECT + "-" + suffix
        order = ("prepare", "design", "implement", "review", "accept", "merge")
        wf["nodes"] = [{"id": n, "type": "script"} for n in order]
        wf["nodes"][4].update(type="approval", taskPrompt=self.relay.DIRECT_MERGE_CONSENT, rejectTo="implement")
        wf["edges"] = [{"source": a, "target": b, "when": "success"} for a, b in zip(order, order[1:])]
        nodes["prepare"], nodes["merge"] = nodes.pop("clarify"), nodes.pop("mr")
        del nodes["deliver"]
        branch = "ai/task-" + self.task_id.replace("-", "")
        self.set_feature_checkout(branch)
        for meta in self.run["artifacts"]:
            if meta["nodeId"] == "accept":
                continue
            changes = {"workflow_id": wf["id"]}
            if meta["nodeId"] == "clarify":
                meta.update(nodeId="prepare", name="unity-baseline")
                changes.update(node_id="prepare", task_branch=branch, prepared_commit="b" * 40)
            self.set_feature_evidence(meta["nodeId"], **changes)
        documents = {"commit_sha": "c" * 40}
        for name in ("spec", "plan"):
            raw = ("# " + name + "\n").encode()
            meta = dict(id="doc-" + name, runId=self.run_id, nodeId="design", attempt=3,
                        name=name, sha256=hashlib.sha256(raw).hexdigest())
            self.run["artifacts"].append(meta)
            self.bodies[meta["id"]] = raw
            documents[name] = {"path": "docs/superpowers/" + name + "s/task.md", "sha256": meta["sha256"]}
        self.set_feature_evidence("design", documents=documents)
        if suffix == "issue-fix-lite":
            self.set_feature_evidence("design", reproduction={"method": "test"})

    def test_bug_lite_context_accepts_only_its_project_and_frozen_graph(self):
        from workflow_approval import verify_approval

        self.use_lite_snapshot("issue-fix-lite")
        claims = verify_approval(self.context()["approval"], self.key, 1001)
        self.assertEqual(claims["workflow_id"], PROJECT + "-issue-fix-lite")
        workflow = self.run["workflowSnapshot"]
        with patch.dict(workflow["nodes"][4], rejectTo="prepare"), self.assertRaises(ContextError):
            self.context()
        with patch.dict(workflow, projectId="another-project"), self.assertRaises(ContextError):
            self.context()
        self.set_feature_evidence("implement", workflow_id=PROJECT + "-feature-lite")
        with self.assertRaises(ContextError):
            self.context()

    def test_manual_bug_approval_requires_a_current_retest_note(self):
        from hashlib import sha256

        self.use_lite_snapshot("issue-fix-lite")
        self.set_feature_evidence("design", reproduction={"method": "manual"})
        with self.assertRaisesRegex(ContextError, "manual retest"):
            self.context()
        approval = next(meta for meta in self.run["artifacts"] if meta["nodeId"] == "accept")
        def record(text):
            note = ("\n人工批准继续\n\n人工补充上下文：\n" + text + "\n").encode()
            self.bodies[approval["id"]] = self.relay.HUMAN_APPROVAL + note
            approval["sha256"] = sha256(self.bodies[approval["id"]]).hexdigest()

        for text in ("稍后再测", "复测结果：通过", "复测场景：重生\n复测结果：仍复现"):
            record(text)
            with self.subTest(text=text), self.assertRaisesRegex(ContextError, "manual retest"):
                self.context()
        record("复测场景：重生后检查 HUD\n复测结果：通过")
        self.assertEqual(self.context()["approval"]["claims"]["approval_digest"], approval["sha256"])
        approval["attempt"] -= 1
        with self.assertRaises(ContextError):
            self.context()

    def test_lite_approval_requires_the_matching_six_node_graph_and_archived_documents(self):
        from workflow_approval import verify_approval
        self.use_lite_snapshot()
        claims = verify_approval(self.context()["approval"], self.key, 1001)
        self.assertEqual((claims["workflow_id"], claims["delivery_mode"], claims["commit_sha"]),
                         (PROJECT + "-feature-lite", "direct-merge", "d" * 40))
        wf = self.run["workflowSnapshot"]
        for target, change in ((wf, {"id": PROJECT + "-feature"}), (self.run, {"workflowId": PROJECT + "-feature"}),
                               (wf, {"edges": wf["edges"][:-1]}), (wf["nodes"][4], {"taskPrompt": "Ship this"})):
            with patch.dict(target, change), self.assertRaises(ContextError):
                self.context()
        with patch.dict(self.bodies, {"doc-plan": b"different"}), self.assertRaises(ContextError):
            self.context()

    def test_lite_readable_branch_is_bound_to_prepare_evidence(self):
        from workflow_approval import verify_approval

        self.use_lite_snapshot()
        suffix = self.task_id.replace("-", "")
        branch = f"ai/task-keep-workwindow-panel-{suffix}"
        self.set_feature_evidence("prepare", task_branch=branch)
        self.set_feature_checkout(branch)
        claims = verify_approval(self.context()["approval"], self.key, 1001)
        self.assertEqual(claims["commit_sha"], "d" * 40)

        self.set_feature_checkout(f"ai/task-update-other-panel-{suffix}")
        with self.assertRaises(ContextError):
            self.context()

    def test_lite_design_receives_full_retry_reason(self):
        self.use_lite_snapshot()
        nodes = self.run["nodes"]
        nodes["merge"]["status"] = "pending"
        full = "需要验证角色碰撞" * 100
        nodes["design"].update(status="running", feedback=self.relay.public_feedback(full),
                               startedAt="2026-11-26T13:10:00Z")
        self.run["telemetrySequence"] = 30
        event = {"runId": self.run_id, "nodeId": "design", "name": "node.retry_requested", "sequence": 25,
                 "category": "verification", "phase": "finish", "timestamp": "2026-11-26T13:05:00Z",
                 "message": "从指定节点重跑：" + full}
        page = {"runId": self.run_id, "sequence": 30, "events": [event], "hasMore": False}
        ctx = self.relay.feature_context(self.run, self.run_id, PROJECT, self.bodies.__getitem__, self.key, 1000,
                                         telemetry_reader=lambda _: page)
        self.assertEqual(ctx["feedback"], full)

    def test_semantic_branch_is_bound_to_clarification_and_test_evidence(self):
        from workflow_approval import verify_approval

        suffix = self.task_id.replace("-", "")
        branch = "ai/task-fix-pause-menu-focus-" + suffix
        self.set_feature_evidence("clarify", clarification={"git_branch": branch})
        self.set_feature_checkout(branch)
        claims = verify_approval(self.context()["approval"], self.key, 1001)
        self.assertEqual(claims["commit_sha"], "d" * 40)

        self.set_feature_checkout("ai/task-unrelated-change-" + suffix)
        with self.assertRaises(ContextError):
            self.context()

    def test_invalid_clarification_branch_cannot_fall_back_to_a_legacy_checkout(self):
        suffix = self.task_id.replace("-", "")
        self.set_feature_checkout("ai/task-" + suffix)
        for branch in (None, "ai/task-other-" + "f" * 32, "ai/task-../../" + suffix,
                       "ai/task-修复-" + suffix, "ai/task-" + "a" * 49 + "-" + suffix):
            with self.subTest(branch=branch):
                self.set_feature_evidence("clarify", clarification={"git_branch": branch})
                with self.assertRaises(ContextError):
                    self.context()

    def test_feature_signs_only_current_approval_and_test_artifact(self):
        from workflow_approval import verify_approval
        claims = verify_approval(self.context()["approval"], self.key, 1001)
        self.assertEqual((claims["accept_attempt"], claims["implementation_attempt"]), (3, 1))
        self.assertEqual((claims["test_job_id"], claims["test_artifact_id"], claims["approval_artifact_id"]),
                         (self.test_job_id, "artifact-94-review", "artifact-94-accept"))
        for field, replacement in (("attempt", 2), ("runId", "run-891"), ("sha256", "a" * 64)):
            with self.subTest(field=field), patch.dict(self.run["artifacts"][3], {field: replacement}):
                with self.assertRaises(ContextError):
                    self.context()
        with patch.dict(self.run["nodes"]["mr"], status="pending"), self.assertRaises(ContextError):
            self.context()

    def test_feature_approval_binds_the_checkout_in_the_current_test_artifact(self):
        import hashlib
        from workflow_approval import verify_approval

        checkout = {"branch": "ai/task-" + self.task_id.replace("-", ""), "commit_sha": "d" * 40}
        for node, key in (("implement", "compile_report"), ("review", "review_result"), ("implement", "verification"), ("review", "verification")):
            meta = next(a for a in self.run["artifacts"] if a["nodeId"] == node)
            record = json.loads(self.bodies[meta["id"]])
            record.setdefault(key, {})["checkout"] = checkout
            body = json.dumps(record).encode()
            self.bodies[meta["id"]] = body
            meta["sha256"] = hashlib.sha256(body).hexdigest()
        claims = verify_approval(self.context()["approval"], self.key, 1001)
        self.assertEqual(claims["test_digest"], meta["sha256"])
        self.assertEqual(claims["commit_sha"], checkout["commit_sha"])

        record["verification"]["checkout"] = {**checkout, "commit_sha": "c" * 40}
        body = json.dumps(record).encode()
        self.bodies[meta["id"]] = body
        meta["sha256"] = hashlib.sha256(body).hexdigest()
        with self.assertRaisesRegex(ContextError, "does not match the tested candidate"):
            self.context()

    def test_direct_merge_signing_is_bound_to_the_frozen_graph(self):
        import hashlib
        from workflow_approval import verify_approval
        from integrations.loopforge import install_sops

        wf = self.run["workflowSnapshot"]
        self.assertNotIn("delivery_mode", self.context()["approval"]["claims"])
        self.run["nodes"]["merge"] = self.run["nodes"].pop("mr")
        wf["nodes"][-2]["id"] = "merge"
        wf["edges"][-2]["target"] = "merge"
        with self.assertRaises(ContextError):
            self.context()
        wf["edges"][-1]["source"] = "merge"
        with self.assertRaises(ContextError):
            self.context()  # Old evidence has no tested commit.
        checkout = {"branch": "ai/task-" + self.task_id.replace("-", ""), "commit_sha": "a" * 40}
        for node, key in (("implement", "compile_report"), ("review", "review_result"), ("implement", "verification"), ("review", "verification")):
            meta = next(a for a in self.run["artifacts"] if a["nodeId"] == node)
            record = json.loads(self.bodies[meta["id"]])
            record.setdefault(key, {})["checkout"] = checkout
            self.bodies[meta["id"]] = json.dumps(record).encode()
            meta["sha256"] = hashlib.sha256(self.bodies[meta["id"]]).hexdigest()
        gate = next(n for n in wf["nodes"] if n["id"] == "accept")
        target = install_sops.Target(PROJECT, "sandbox", "https://worker.example.test")
        new_graph = install_sops.staged_feature_workflow(target, "worker", "context", "garden", direct_merge=True)
        consent = next(n["taskPrompt"] for n in new_graph["nodes"] if n["id"] == "accept")
        for prompt in ("", "批准后发起 MR；需要修改时打回。", "批准后仅发起 MR。" + consent):
            with self.subTest(prompt=prompt), patch.dict(gate, taskPrompt=prompt), self.assertRaises(ContextError):
                self.context()
        gate["taskPrompt"] = consent
        ctx = self.context()
        self.assertEqual(ctx["operation"], "feature-merge")
        claims = verify_approval(ctx["approval"], self.key, 1001)
        self.assertEqual((claims["delivery_mode"], claims["commit_sha"], claims["test_digest"]),
                         ("direct-merge", checkout["commit_sha"], meta["sha256"]))
        self.assertEqual((claims["accept_attempt"], claims["test_job_id"]), (3, self.test_job_id))
        with patch.dict(wf["nodes"][-2], type="approval"), self.assertRaises(ContextError):
            self.context()
        decision = self.run["artifacts"][-1]
        manual = b"# Manual pass\n"
        with (patch.dict(self.bodies, {decision["id"]: manual}),
              patch.dict(decision, sha256=hashlib.sha256(manual).hexdigest()), self.assertRaises(ContextError)):
            self.context()
        with patch.dict(self.run["nodes"]["merge"], status="pending"), patch.dict(self.run["nodes"]["clarify"], status="running"):
            self.assertEqual(self.context()["delivery_mode"], "direct-merge")
        merged = {**record, "node_id": "merge", "job_id": "worker-merge", "parent_artifact_id": meta["id"],
                  "approval_artifact_id": decision["id"]}
        merge_body = json.dumps(merged).encode()
        self.bodies["merged"] = merge_body
        self.run["artifacts"].append({"id": "merged", "nodeId": "merge", "runId": self.run_id, "attempt": 3,
                                      "name": "unity-delivery", "sha256": hashlib.sha256(merge_body).hexdigest()})
        with patch.dict(self.run["nodes"]["merge"], status="succeeded"), patch.dict(self.run["nodes"]["deliver"], status="running"):
            summary = self.context()
            self.assertEqual((summary["upstream"]["id"], summary["approved_claims"]), ("merged", claims))
            self.assertNotIn("approval", summary)

    def test_feature_rejects_manual_pass_and_cross_assignment_or_old_round(self):
        import hashlib
        for node, values in (("accept", None), ("review", {"task_id": "ee"}), ("implement", {"node_attempt": 2}),
                             ("review", {"implementation_attempt": 0}), ("design", {"parent_artifact_id": "old"})):
            meta = next(a for a in self.run["artifacts"] if a["nodeId"] == node)
            original = self.bodies[meta["id"]]
            body = (json.dumps({**json.loads(original), **values}).encode() if values else
                    b"# Manual pass\n\n# Approval\n\nApproved by a human gate.\n")
            with (self.subTest(node=node, values=values), patch.dict(self.bodies, {meta["id"]: body}),
                  patch.dict(meta, sha256=hashlib.sha256(body).hexdigest()), self.assertRaises(ContextError)):
                self.context()

    def test_reconstruct_clipped_rejection_from_scoped_telemetry_and_current_gate_context(self):
        self.check_human_rework("mr")

    def test_lite_human_rejection_forwards_full_feedback(self):
        self.use_lite_snapshot()
        self.check_human_rework("merge")

    def test_lite_automatic_retry_preserves_verified_human_rejection(self):
        from hashlib import sha256

        self.use_lite_snapshot()
        nodes = self.run["nodes"]
        for node in ("review", "accept", "merge"):
            nodes[node]["status"] = "pending"
        nodes["review"]["startedAt"] = "2026-11-26T12:55:00Z"
        nodes["accept"]["startedAt"] = "2026-11-26T13:00:00Z"
        rejection = "Keep backward compatibility for old model assets."
        note = "Verify playback in the existing garden scene."
        raw = ("# 人工补充上下文\n\n" + note + "\n").encode()
        self.bodies["accept-context"] = raw
        self.run["artifacts"].append({"id": "accept-context", "runId": self.run_id, "nodeId": "accept", "attempt": 3,
                                      "name": "human-context", "sha256": sha256(raw).hexdigest()})
        error = "工作区: exit status 1"
        nodes["implement"].update(status="running", attempt=5, feedback=error, error=error,
                                  startedAt="2026-11-26T13:10:00Z", finishedAt="2026-11-26T13:09:00Z")
        self.run["telemetrySequence"] = 150
        decision = {"runId": self.run_id, "nodeId": "accept", "name": "gate.rejected", "sequence": 65,
                    "category": "verification", "phase": "finish", "source": {},
                    "timestamp": "2026-11-26T13:05:00Z", "message": "打回到 implement：" + rejection}

        def context():
            def telemetry(path):
                events = [decision] if "nodeId=accept" in path else []
                return {"runId": self.run_id, "sequence": 150, "events": events, "hasMore": False}

            return self.relay.feature_context(self.run, self.run_id, PROJECT, self.bodies.__getitem__, self.key, 1000,
                                              telemetry_reader=telemetry)

        result = context()
        self.assertEqual(result["feedback"], rejection + "\n\n人工补充上下文：\n" + note)
        self.assertEqual(result["upstream"]["id"], "artifact-94-design")
        with patch.dict(self.bodies, {"accept-context": b"changed"}):
            self.assertTrue(context()["feedback_error"])
        with patch.dict(nodes["review"], startedAt="2026-11-26T13:07:00Z"):
            self.assertTrue(context().get("feedback_error"))
        for invalid in ({"error": "different failure"}, {"finishedAt": "2026-11-26T13:04:00Z"},
                        {"finishedAt": "2026-11-26T13:11:00Z"}):
            with self.subTest(invalid=invalid), patch.dict(nodes["implement"], invalid):
                self.assertTrue(context()["feedback_error"])

    def check_human_rework(self, delivery_node):
        import hashlib
        nodes = self.run["nodes"]
        nodes[delivery_node]["status"] = "pending"
        nodes["implement"]["status"] = "running"
        nodes["accept"]["status"] = "pending"
        reason = "修改树木" * 100
        note = "结尾需要再次核对。"
        full = reason + "\n\n人工补充上下文：\n" + note
        # Go JSON encoding replaces each byte of the trailing incomplete rune.
        clipped = "修改树木" * 66 + "修改" + "\ufffd\ufffd…"
        nodes["implement"]["feedback"] = clipped
        from urllib.parse import parse_qs, urlsplit
        nodes["accept"]["startedAt"] = "2026-11-26T13:00:00Z"
        nodes["implement"]["startedAt"] = "2026-11-26T13:10:00Z"
        self.run["telemetrySequence"] = 150
        self.run["events"] = []
        reject = {"runId": self.run_id, "nodeId": "accept", "name": "gate.rejected", "sequence": 65,
                  "category": "verification", "phase": "finish", "level": "info", "source": {}, "context": {},
                  "timestamp": "2026-11-26T13:05:00Z", "message": "打回到 implement：" + reason}
        retry = {**reject, "nodeId": "implement", "name": "node.retry_requested", "sequence": 68,
                 "timestamp": "2026-11-26T13:06:00Z", "message": "从指定节点重跑：Retry transport"}
        records = {"accept": [reject] + [{**reject, "name": "runner.log", "sequence": i} for i in range(80, 130)],
                   "implement": [{**retry, "sequence": 60}]}

        def read(path):
            url = urlsplit(path)
            if "/artifacts/" in url.path:
                return self.bodies[url.path.rsplit("/", 1)[1]]
            if url.path == "/api/runs/" + self.run_id:
                return self.run
            self.assertEqual(url.path, "/api/runs/" + self.run_id + "/telemetry")
            query = parse_qs(url.query)
            self.assertEqual(query["expanded"], ["true"])
            node, = query["nodeId"]
            before = int(query.get("before", ["151"])[0])
            limit = int(query["limit"][0])
            events = [e for e in records[node] if e["sequence"] < before]
            page = events[-limit:]
            return {"runId": self.run_id, "sequence": 150, "events": page, "hasMore": len(events) > limit,
                    "nextBefore": page[0]["sequence"] if page else 0, "nextAfter": page[-1]["sequence"] if page else 0}

        def published():
            with (patch.object(self.relay, "list_sandboxes", return_value=["012345abcdef"]),
                  patch.object(self.relay, "sandbox_identity", return_value=(self.run_id, self.run_id)),
                  patch.object(self.relay, "write_context") as write):
                self.relay.publish_workspace_contexts(Path("/local"), "s" * 32, read, PROJECT, self.key)
            return write.call_args.args[2]["payload"]["sandboxes"]["012345abcdef"]
        raw = ("# 人工补充上下文\n\n" + note + "\n").encode()
        self.bodies["extra-context"] = raw
        self.run["artifacts"].append({"id": "extra-context", "runId": self.run_id, "nodeId": "accept", "attempt": 3,
                                      "name": "human-context", "sha256": hashlib.sha256(raw).hexdigest()})
        self.assertEqual(published()["feedback"], full)
        records["implement"].append(retry)
        nodes["implement"]["feedback"] = "Retry transport"
        self.assertEqual(published()["feedback"], full)
        records["implement"].pop()
        nodes["implement"]["feedback"] = clipped
        with patch.dict(reject, timestamp="2026-11-26T12:55:00Z"):
            self.assertTrue(published()["feedback_error"])
        reject["message"] = "打回到 implement：different"
        result = published()
        self.assertTrue(result["feedback_error"])
        self.assertFalse(result["feedback"])

    def test_malformed_review_blocks_only_its_run(self):
        import hashlib
        meta = self.run["artifacts"][3]
        body = json.loads(self.bodies[meta["id"]])
        for invalid in ("pass", ["pass"]):
            raw = json.dumps({**body, "review_result": invalid}).encode()
            with (self.subTest(invalid=invalid), patch.dict(self.bodies, {meta["id"]: raw}),
                  patch.dict(meta, sha256=hashlib.sha256(raw).hexdigest()), self.assertRaises(ContextError)):
                self.context()

    def test_auto_rework_uses_the_frozen_acceptance_target_for_current_review_only(self):
        self.check_auto_rework("Dispose SerializedObject.")

    def test_lite_auto_rework_checks_worker_workflow_and_review_outcome(self):
        self.use_lite_snapshot()
        self.check_auto_rework("Use SerializedObject.")

    def test_review_can_send_back_work_after_multiple_reworks(self):
        self.check_auto_rework("Cover visible drag.", completed_reworks=3)

    def check_auto_rework(self, summary, *, completed_reworks=1):
        import hashlib
        from uuid import uuid4

        stage, failure, target = "review", "review_changes", "implement"
        result = {"verdict": "request_changes", "summary": summary}
        workflow = self.run["workflowSnapshot"]
        definitions = {node["id"]: node for node in workflow["nodes"]}
        definitions["accept"]["rejectTo"] = "implement"
        installed = staged_feature_workflow(Target(PROJECT, "sandbox", "https://worker.example.test"),
                                            "worker-key", "context-key", "garden")
        installed_check = next(node for node in installed["nodes"] if node["id"] == stage)
        definitions[stage].update(maxReworks=installed_check["maxReworks"], onFailure=installed_check["onFailure"])
        nodes = self.run["nodes"]
        nodes[target]["reworkCount"] = completed_reworks
        nodes[stage]["status"] = "failed"
        self.run["status"] = "failed"
        artifact = self.run["artifacts"][2]
        evidence = json.loads(self.bodies[artifact["id"]])
        evidence.update(node_id=target, implementation_attempt=completed_reworks)
        raw = json.dumps(evidence).encode()
        self.bodies[artifact["id"]] = raw
        artifact.update(nodeId=target, sha256=hashlib.sha256(raw).hexdigest())

        job_id = str(uuid4())
        worker_task = {**evidence, "job_id": job_id, "rework_job_id": job_id, "workflow_mode": "staged-feature", "lease": True,
                       "status": "failed", "current_stage": stage, "failure_kind": failure}
        if workflow["id"].endswith("-feature-lite"):
            result["checkout"] = evidence["verification"]["checkout"]
            worker_task["review_result"] = result
        result["revision"] = evidence["revision"]
        job = {"task_id": self.task_id, "job_id": job_id, "action": stage, "status": "failed",
               "failure_kind": failure, "stage_result": result}
        task = {"run_id": self.run_id, "task_id": self.task_id, "job_id": job_id, "status": "failed",
                "job_status": "failed", "job_action": stage, "lease": True, "cancel_requested": False}
        path = "/api/runs/" + self.run_id
        writes = []

        def platform_call(request, payload=None):
            if request == path + "/reject":
                writes.append(payload)
                return {}
            return {path: self.run, path + "/wait?timeoutSec=0": {},
                    path + "/artifacts/" + artifact["id"]: raw}[request]

        def worker_call(request):
            return {"/api/v1/workflow-tasks?project_id=" + PROJECT: {"tasks": [task]},
                    "/api/v1/tasks/" + self.task_id + "?include_rework=true": worker_task,
                    "/api/v1/jobs/" + job_id: job}[request]

        self.relay.reconcile_worker_tasks(platform_call, worker_call, PROJECT)
        self.assertEqual(writes, [{"nodeId": stage, "targetId": target, "reason": "独立评审要求修改：" + summary,
                                  "expected": {"status": "failed", "attempt": 3, "reworkCount": 0}}])
        if workflow["id"].endswith("-feature-lite"):
            with patch.dict(result, checkout={"branch": "different", "commit_sha": "c" * 40}):
                self.relay.reconcile_worker_tasks(platform_call, worker_call, PROJECT)
                self.assertEqual(len(writes), 1)
            with patch.dict(worker_task, workflow_id=PROJECT + "-feature"):
                self.relay.reconcile_worker_tasks(platform_call, worker_call, PROJECT)
                self.assertEqual(len(writes), 1)
        earlier_graph = {"nodes": [*workflow["nodes"], {"id": "test", "type": "script"}],
                         "edges": [{**e, "target": "test"} if e["source"] == "review" else e for e in workflow["edges"]]
                                  + [{"source": "test", "target": "accept", "when": "success"}]}
        for config, changes in (
            (job, {"failure_kind": "timeout"}),
            (job, {"failure_kind": "test_execution_failed"}),
            (result, {"revision": "d" * 40}),
            (worker_task, {"job_id": str(uuid4())}),
            (worker_task, {"rework_job_id": None}),
            (definitions[stage], {"maxReworks": 0}),
            (definitions[stage], {"maxReworks": completed_reworks}),
            (definitions["accept"], {"rejectTo": "design"}),
            (self.run, {"status": "running"}),
            (workflow, earlier_graph),
        ):
            with self.subTest(changes=changes), patch.dict(config, changes):
                self.relay.reconcile_worker_tasks(platform_call, worker_call, PROJECT)
                self.assertEqual(len(writes), 1)
