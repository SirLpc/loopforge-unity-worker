import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import json

from integrations.loopforge.planning_context import (
    ContextError, DIRECT_MERGE_CONSENT, sandbox_identity, signed_context, write_context,
)
from integrations.loopforge.worker_client import read_planning_context

PROJECT = "garden-worker"


LITE_ORDER = ("prepare", "design", "implement", "review", "accept", "merge")


def lite_workflow():
    nodes = [{"id": n, "type": "script"} for n in LITE_ORDER]
    nodes[4].update(type="approval", taskPrompt=DIRECT_MERGE_CONSENT, rejectTo="implement")
    return {"id": PROJECT + "-feature-lite", "projectId": PROJECT, "nodes": nodes,
            "edges": [{"source": a, "target": b, "when": "success"} for a, b in zip(LITE_ORDER, LITE_ORDER[1:])]}


class PlanningContextTests(unittest.TestCase):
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
            record = signed_context("s" * 32, {"012345abcdef": {"operation": "feature-prepare"}}, 100)
            write_context(root, "run-890", record)
            self.assertFalse(target.is_symlink())
            self.assertEqual(json.loads(target.read_text()), record)
            with patch("integrations.loopforge.worker_client.time.time", return_value=101):
                self.assertEqual(read_planning_context(target, "feature-prepare", "s" * 32, "012345abcdef", 100)["operation"],
                                 "feature-prepare")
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
            workflow = lite_workflow()
            nodes = {node: {"status": "pending", "attempt": 1} for node in LITE_ORDER}
            nodes["prepare"]["status"] = "running"
            return {"id": run_id, "workflowId": workflow["id"], "status": "running", "input": "Exact input",
                    "executionContext": {"projectId": PROJECT, "workspaceRunId": owners[run_id]},
                    "workflowSnapshot": workflow, "nodes": nodes}

        def capture(_workspace_root, owner, envelope):
            writes.append((owner, clock[0], envelope))

        with (patch.object(relay.time, "time", side_effect=lambda: clock[0]),
              patch.object(relay, "list_sandboxes", return_value=list(bindings)),
              patch.object(relay, "sandbox_identity", side_effect=identify),
              patch.object(relay, "write_context", side_effect=capture)):
            relay.publish_workspace_contexts(Path("/local"), "s" * 32, read, PROJECT, "test-key-" * 4, **options)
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
                    ctx = read_planning_context(path, "feature-prepare", "s" * 32, sandbox, 101)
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
                self.assertEqual(read_planning_context(path, "feature-prepare", "s" * 32, second, 100)["workflow_run_id"], "run-891")
                with self.assertRaises(ClientError):
                    read_planning_context(path, "feature-prepare", "s" * 32, second, 102)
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
        workflow = lite_workflow()
        self.run = {
            "id": self.run_id, "workflowId": workflow["id"], "status": "running", "input": "Add a garden",
            "executionContext": {"projectId": PROJECT}, "workflowSnapshot": workflow,
            "nodes": {n: {"nodeId": n, "attempt": 3, "status": "succeeded", "reworkCount": int(n == "implement")}
                      for n in LITE_ORDER}, "artifacts": []}
        self.run["nodes"]["merge"]["status"] = "running"
        self.bodies = {}
        parent = None
        for node, name in zip(LITE_ORDER, ("unity-baseline", "unity-planning", "unity-implementation", "unity-review", "decision")):
            identifier = "artifact-94-" + node
            record = dict(node_id=node, node_attempt=3, workflow_project_id=PROJECT, workflow_id=workflow["id"],
                          workflow_run_id=self.run_id, task_id=self.task_id, pool_id="garden", slot_id="slot-2",
                          base_commit="b" * 40, parent_artifact_id=parent, job_id=str(uuid4()))
            if node != "prepare":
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

        branch = "ai/task-" + self.task_id.replace("-", "")
        self.set_feature_evidence("prepare", task_branch=branch, prepared_commit="b" * 40)
        self.set_feature_checkout(branch)
        documents = {"commit_sha": "c" * 40}
        for name in ("spec", "plan"):
            raw = ("# " + name + "\n").encode()
            meta = dict(id="doc-" + name, runId=self.run_id, nodeId="design", attempt=3,
                        name=name, sha256=hashlib.sha256(raw).hexdigest())
            self.run["artifacts"].append(meta)
            self.bodies[meta["id"]] = raw
            documents[name] = {"path": "docs/superpowers/" + name + "s/task.md", "sha256": meta["sha256"]}
        self.set_feature_evidence("design", documents=documents)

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

    def use_bug_snapshot(self):
        workflow_id = PROJECT + "-issue-fix-lite"
        self.run["workflowSnapshot"]["id"] = self.run["workflowId"] = workflow_id
        for node in ("prepare", "design", "implement", "review"):
            self.set_feature_evidence(node, workflow_id=workflow_id)
        self.set_feature_evidence("design", reproduction={"method": "test"})

    def test_relay_only_signs_lite_in_shared_workspace(self):
        from copy import deepcopy
        from hashlib import sha256
        from workflow_approval import verify_approval

        def retired_snapshot(run_id, workflow_id, order, gate):
            nodes = [{"id": node, "type": "approval" if node == gate else "script"} for node in order]
            workflow = {"id": workflow_id, "projectId": PROJECT, "nodes": nodes,
                        "edges": [{"source": a, "target": b, "when": "success"} for a, b in zip(order, order[1:])]}
            return {"id": run_id, "workflowId": workflow_id, "status": "running", "input": "Retired requirements",
                    "executionContext": {"projectId": PROJECT, "workspaceRunId": self.run_id},
                    "workflowSnapshot": workflow,
                    "nodes": {node: {"status": "running" if node == order[0] else "pending",
                                     "attempt": 1, "reworkCount": 0} for node in order}}

        run_states = {
            "run-891": retired_snapshot("run-891", PROJECT + "-feature",
                                         ("clarify", "design", "implement", "review", "accept", "mr", "deliver"), "accept"),
            "run-892": retired_snapshot("run-892", PROJECT + "-ui",
                                         ("worker-plan", "plan-approval", "handoff", "deliver"), "plan-approval"),
            self.run_id: self.run,
        }
        bindings = {"abcdef012345": "run-891", "fedcba543210": "run-892", "012345abcdef": self.run_id}
        snapshot = deepcopy(run_states)

        def read(path):
            _, _, _, run_id, *artifact = path.split("/")
            if artifact:
                self.assertEqual(run_id, self.run_id)
                return self.bodies[artifact[-1]]
            return run_states[run_id]

        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "runs" / self.run_id / "workspace"
            workspace.mkdir(parents=True)
            with (patch.object(self.relay, "list_sandboxes", return_value=list(bindings)),
                  patch.object(self.relay, "sandbox_identity", side_effect=lambda name, _: (bindings[name], self.run_id)),
                  patch.object(self.relay.time, "time", return_value=1000)):
                self.relay.publish_workspace_contexts(root, "s" * 32, read, PROJECT, self.key)
            sandboxes = json.loads((workspace / ".unity-worker-context.json").read_text())["payload"]["sandboxes"]
        self.assertEqual(set(sandboxes), {"012345abcdef"})
        claims = verify_approval(sandboxes["012345abcdef"]["approval"], self.key, 1001)
        self.assertEqual(claims["test_digest"], sha256(self.bodies["artifact-94-review"]).hexdigest())
        self.assertEqual(claims["approval_digest"], sha256(self.bodies["artifact-94-accept"]).hexdigest())
        self.assertEqual(run_states, snapshot)

    def test_bug_lite_context_accepts_only_its_project_and_frozen_graph(self):
        from workflow_approval import verify_approval

        self.use_bug_snapshot()
        self.assertEqual(self.relay.feature_order(self.run["workflowSnapshot"], PROJECT), LITE_ORDER)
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

        self.use_bug_snapshot()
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
        nodes = self.run["nodes"]
        nodes["merge"]["status"] = "pending"
        nodes["design"].update(status="running", startedAt="2026-11-26T13:10:00Z")
        self.run["telemetrySequence"] = 30
        event = {"runId": self.run_id, "nodeId": "design", "name": "node.retry_requested", "sequence": 25,
                 "category": "verification", "phase": "finish", "timestamp": "2026-11-26T13:05:00Z"}
        page = {"runId": self.run_id, "sequence": 30, "events": [event], "hasMore": False}
        note = "需要验证角色碰撞" * 100
        prefixed = "从指定节点重跑\n\n人工补充上下文：\n" + note
        for message, full in (("从指定节点重跑：" + note, note), (prefixed, prefixed)):
            with self.subTest(form=message[:20]):
                event["message"] = message
                nodes["design"]["feedback"] = self.relay.public_feedback(full)
                ctx = self.relay.feature_context(self.run, self.run_id, PROJECT, self.bodies.__getitem__, self.key, 1000,
                                                 telemetry_reader=lambda _: page)
                self.assertEqual(ctx["feedback"], full)

    def test_invalid_prepared_branch_cannot_fall_back_to_a_legacy_checkout(self):
        suffix = self.task_id.replace("-", "")
        self.set_feature_checkout("ai/task-" + suffix)
        for branch in (None, "ai/task-other-" + "f" * 32, "ai/task-../../" + suffix,
                       "ai/task-修复-" + suffix, "ai/task-" + "a" * 49 + "-" + suffix):
            with self.subTest(branch=branch):
                self.set_feature_evidence("prepare", task_branch=branch)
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
        with patch.dict(self.run["nodes"]["merge"], status="pending"), self.assertRaises(ContextError):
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

    def test_direct_merge_signing_requires_a_verified_checkpoint(self):
        for node, fields in (
            ("implement", {"compile_report": {}}),
            ("review", {"review_result": {"verdict": "pass", "revision": "f" * 40}}),
        ):
            self.set_feature_evidence(node, verification={"revision": "f" * 40, "test_job_id": self.test_job_id,
                                                          "implementation_attempt": 1}, **fields)
        with self.assertRaisesRegex(ContextError, "Direct merge requires the approved checkpoint"):
            self.context()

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

    def test_lite_automatic_retry_preserves_verified_human_rejection(self):
        from hashlib import sha256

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

    def test_lite_human_rejection_forwards_full_feedback(self):
        import hashlib
        nodes = self.run["nodes"]
        nodes["merge"]["status"] = "pending"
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
        with self.subTest(form="context already included in web rejection"):
            web_reason = "恢复原有设置读取\n\n人工补充上下文：\n" + note
            with (patch.dict(reject, message="打回到 implement：" + web_reason),
                  patch.dict(nodes["implement"], feedback=web_reason)):
                self.assertEqual(published()["feedback"], web_reason)
                with patch.dict(self.bodies, {"extra-context": b"changed"}):
                    self.assertTrue(published()["feedback_error"])
        for label in ("从指定节点重跑", "从中断处继续"):
            labelled_context = label + "\n\n人工补充上下文：\n重试"
            for message, feedback in ((label, label), (label + "：Retry transport", "Retry transport"),
                                      (labelled_context, labelled_context)):
                with self.subTest(retry=message):
                    with (patch.dict(records, implement=[{**retry, "message": message}]),
                          patch.dict(nodes["implement"], feedback=feedback)):
                        self.assertEqual(published()["feedback"], full)
        for message, feedback in (("另一个操作", "另一个操作"), ("从指定节点重跑", "其他轮次的反馈")):
            with (self.subTest(invalid_retry=message),
                  patch.dict(records, implement=[{**retry, "message": message}]),
                  patch.dict(nodes["implement"], feedback=feedback)):
                self.assertTrue(published()["feedback_error"])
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

    def test_deleted_run_retries_a_legacy_dirty_release_only_once(self):
        from io import BytesIO
        from urllib.error import HTTPError

        from workflow_approval import signature

        task = {"task_id": self.task_id, "run_id": self.run_id, "status": "failed", "lease": True,
                "job_action": "release", "job_status": "failed", "job_id": self.test_job_id,
                "job_failure_kind": "dirty_workspace", "job_archives_deleted_run": False,
                "can_archive_on_delete": True}
        requests = []

        terminal_status = "cancelled"

        def platform(path):
            if path == "/api/tasks":
                return [{"runId": self.run_id, "status": terminal_status}]
            self.assertEqual(path, f"/api/runs/{self.run_id}/wait?timeoutSec=0")
            raise HTTPError(path, 404, "Not Found", {}, BytesIO(b'{"error":"run not found"}'))

        def worker(path, body=None):
            if body is None:
                return {"tasks": [task]}
            requests.append((path, body))

        self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
        self.assertEqual(requests, [])
        terminal_status = "failed"
        self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
        [(path, body)] = requests
        self.assertEqual(path, f"/api/v1/tasks/{self.task_id}/release-deleted?after_job={self.test_job_id}")
        self.assertEqual(body["workflow_run_id"], self.run_id)
        self.assertEqual(body["project_id"], PROJECT)
        claims = {"action": "release-deleted", "task_id": self.task_id, "after_job": self.test_job_id,
                  **{key: body[key] for key in ("request_id", "project_id", "workflow_run_id")}}
        self.assertEqual(body["signature"], signature(claims, body["issued_at"], self.key))
        with patch.dict(task, job_archives_deleted_run=True):
            self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
        with patch.dict(task, job_failure_kind="workspace_in_use"):
            self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
        self.assertEqual(len(requests), 1)

    def test_cancelled_run_uses_regular_release_with_an_older_worker(self):
        task = {"task_id": self.task_id, "run_id": self.run_id, "status": "failed", "lease": True,
                "job_action": "run", "job_status": "failed", "job_id": self.test_job_id,
                "can_archive_on_delete": True}
        requests = []

        def platform(path):
            return {"runId": self.run_id, "projectId": PROJECT, "terminal": True, "status": "cancelled"}

        def worker(path, body=None):
            if body is None:
                return {"tasks": [task]}
            requests.append((path, body))

        self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
        [(path, body)] = requests
        self.assertEqual(path, f"/api/v1/tasks/{self.task_id}/release?after_job={self.test_job_id}")
        self.assertEqual(set(body), {"request_id"})

    def test_cancelled_run_stops_active_work_before_archiving(self):
        task = {"task_id": self.task_id, "run_id": self.run_id, "status": "implementing", "lease": True,
                "job_action": "run", "job_status": "running", "job_id": self.test_job_id,
                "can_archive_on_cancel": False, "cancel_requested": False}
        requests = []
        terminal = False

        def platform(path):
            self.assertEqual(path, f"/api/runs/{self.run_id}/wait?timeoutSec=0")
            return {"runId": self.run_id, "projectId": PROJECT, "terminal": terminal, "status": "cancelled"}

        def worker(path, body=None):
            if body is None:
                return {"tasks": [task]}
            requests.append(path)

        self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
        self.assertEqual(requests, [])
        terminal = True
        self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
        self.assertEqual(requests, [f"/api/v1/tasks/{self.task_id}/cancel?after_job={self.test_job_id}"])
        task["cancel_requested"] = True
        self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
        self.assertEqual(len(requests), 1)
        task.update(status="cancelled", job_status="cancelled", can_archive_on_cancel=True)
        self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
        self.assertEqual(requests[1:], [f"/api/v1/tasks/{self.task_id}/release-cancelled?after_job={self.test_job_id}"])

    def test_cancelled_run_retries_an_earlier_dirty_release_with_a_signed_archive(self):
        from io import BytesIO
        from urllib.error import HTTPError

        from workflow_approval import signature

        task = {"task_id": self.task_id, "run_id": self.run_id, "status": "cancelled", "lease": True,
                "job_action": "release", "job_status": "failed", "job_id": self.test_job_id,
                "job_failure_kind": "dirty_workspace", "can_archive_on_cancel": True}
        requests = []
        deleted = False

        def platform(path):
            if path == "/api/tasks":
                return [{"runId": self.run_id, "status": "cancelled"}]
            if deleted:
                raise HTTPError(path, 404, "Not Found", {}, BytesIO(b'{"error":"run not found"}'))
            return {"runId": self.run_id, "projectId": PROJECT, "terminal": True, "status": "cancelled"}

        def worker(path, body=None):
            if body is None:
                return {"tasks": [task]}
            requests.append((path, body))

        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                requests.clear()
                self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
                self.assertEqual(len(requests), 1)
                [(path, body)] = requests
                self.assertEqual(path, f"/api/v1/tasks/{self.task_id}/release-cancelled?after_job={self.test_job_id}")
                self.assertEqual(body["workflow_run_id"], self.run_id)
                self.assertEqual(body["project_id"], PROJECT)
                claims = {"action": "release-cancelled", "task_id": self.task_id, "after_job": self.test_job_id,
                          **{key: body[key] for key in ("request_id", "project_id", "workflow_run_id")}}
                self.assertEqual(body["signature"], signature(claims, body["issued_at"], self.key))
                with patch.dict(task, job_archives_cancelled_run=True):
                    self.relay.reconcile_worker_tasks(platform, worker, PROJECT, approval_key=self.key)
                self.assertEqual(len(requests), 1)

    def test_auto_rework_uses_the_frozen_acceptance_target_for_current_review_only(self):
        self.check_auto_rework("Dispose SerializedObject.")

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
        definitions[stage].update(maxReworks=10, onFailure="fail")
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
