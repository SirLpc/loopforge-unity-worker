import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from integrations.loopforge import install_sops


class InstallSopsTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "worker_id": "worker-host",
            "default_pool": "other",
            "pools": {"game": {"slots": [{"id": "primary"}, {"id": "reserve", "enabled": False}]}},
        }
        self.responses = {
            "/api/v1/workers": {"workers": [{"worker_id": "worker-host", "status": "leased"}]},
            "/api/v1/pools": {"pools": [{"id": "game", "queued_count": 0, "slots": [
                {"id": "primary", "status": "idle", "enabled": True},
                {"id": "reserve", "status": "draining", "enabled": False},
            ]}]},
        }

    def probe(self, method, path):
        self.assertEqual(method, "GET")
        return self.responses[path]

    def add_feature_lite_fixture(self):
        lite_path = "/api/workflows/garden-feature-lite"
        retired_path = "/api/workflows/garden-feature"
        credentials = [
            {"id": "worker", "kind": "custom", "variables": ["UNITY_WORKER_TOKEN", "UNITY_WORKER_URL"]},
            {"id": "context", "kind": "custom", "variables": ["UNITY_PLANNING_CONTEXT_TOKEN"]},
        ]
        live = {
            "/api/projects/garden": {"id": "garden"},
            "/api/projects/garden/credentials": {"credentials": credentials},
            retired_path: None,
            lite_path: None,
            "/api/workflows/garden-issue-fix-lite": None,
        }
        reads, writes = [], []

        def api(method, path, value=None, *, missing=False):
            if method == "GET":
                reads.append(path)
                if live[path] is None and not missing:
                    raise RuntimeError(f"GET {path}: HTTP 404")
                return deepcopy(live[path])
            writes.append((method, path))
            if method == "PUT" and path == "/api/workflows":
                route = "/api/workflows/" + value["id"]
                revision = live[route]["revision"] if live[route] else 0
                self.assertEqual(value["revision"], revision)
                live[route] = {**value, "createdAt": "now", "revision": revision + 1}
                return deepcopy(live[route])
            if method == "POST" and path.endswith("/publish"):
                stored = live[path.removesuffix("/publish")]
                revision = stored["revision"] + 1
                stored.update(status="published", revision=revision, publishedRevision=revision)
                return deepcopy(stored)
            self.fail((method, path))

        self.responses["/api/v1/workers"]["workers"][0]["capabilities"] = [
            "staged-feature-checkpoints", "staged-feature-tdd", "staged-feature-direct-merge",
            "staged-feature-lite", "staged-issue-fix-lite",
        ]
        identity = "a" * 64
        self.responses["/api/v1/pools"]["pools"][0].update(
            direct_merge=True, base_branch="main", remote_identity=identity)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / "worker.toml"
        config.write_text(
            'worker_id = "worker-host"\ndefault_pool = "game"\n[pools.game]\ndirect_merge = true\n'
            f'remote_identity = "{identity}"\n[[pools.game.slots]]\nid = "primary"\n'
            '[[pools.game.slots]]\nid = "reserve"\nenabled = false\n', encoding="utf-8")
        args = ["--config", str(config), "--output-dir", str(root), "--project-id", "garden",
                "--worker-url", "https://worker.example.test", "--sandbox-profile", "project-sandbox"]
        self.enterContext(patch.dict(os.environ, {"UNITY_FORMAL_STUDIO_TOKEN": "sample-studio-token",
                                                 "UNITY_WORKER_TOKEN": "sample-worker-token"}, clear=True))
        self.enterContext(patch.object(install_sops, "call_factory",
                                      side_effect=lambda token, url: self.probe if token == "sample-worker-token" else api))

        def install(*flags, bug=False):
            with redirect_stdout(StringIO()) as out:
                install_sops.main([*args, "--issue-fix-lite" if bug else "--feature-lite", *flags])
            return json.loads(out.getvalue())

        return install, live, credentials, reads, writes

    def test_feature_lite_first_install_does_not_fetch_retired_workflow(self):
        install, live, credentials, reads, writes = self.add_feature_lite_fixture()
        credentials.append({**credentials[0], "id": "disabled-worker", "disabled": True})
        try:
            preview = install()
        except RuntimeError as error:
            self.fail(f"Fresh project preview failed: {error}")
        self.assertEqual(preview["base_revision"], 0)
        self.assertEqual(writes, [])
        self.assertEqual(install("--publish", "--expected-revision", "0")["revision"], 2)
        self.assertEqual(install(bug=True)["base_revision"], 0)
        self.assertEqual(install("--publish", "--expected-revision", "0", bug=True)["revision"], 2)
        self.assertNotIn("/api/workflows/garden-feature", reads)
        for suffix in ("feature-lite", "issue-fix-lite"):
            workflow = live["/api/workflows/garden-" + suffix]
            self.assertEqual(workflow["sandboxProfileId"], "project-sandbox")
            self.assertEqual(workflow["projectCredentialIds"], ["worker", "context"])

    def test_first_install_requires_explicit_ambiguous_credential(self):
        install, live, credentials, _, writes = self.add_feature_lite_fixture()
        # A retired definition, when present, must not choose between two valid credentials.
        live["/api/workflows/garden-feature"] = {
            "id": "garden-feature", "projectId": "garden", "status": "published", "revision": 13,
            "sandboxProfileId": "retired-sandbox", "tags": [install_sops.TAG],
            "projectCredentialIds": ["worker", "context"],
        }
        credentials.extend([{**credentials[0], "id": "other-worker"},
                            {**credentials[0], "id": "disabled-worker", "disabled": True}])
        for flags in ((), ("--publish", "--expected-revision", "0")):
            with self.assertRaisesRegex(RuntimeError, "--worker-credential-id"):
                install(*flags)
        for credential_id in ("disabled-worker", "context", "absent"):
            with self.subTest(credential_id=credential_id), self.assertRaisesRegex(RuntimeError, "--worker-credential-id"):
                install("--worker-credential-id", credential_id)
        result = install("--worker-credential-id", "other-worker", "--context-credential-id", "context")
        workflow = json.loads(Path(result["preview"]).read_text(encoding="utf-8"))["workflow"]
        self.assertEqual(workflow["projectCredentialIds"], ["other-worker", "context"])
        self.assertEqual(writes, [])

    def test_explicit_pool_probes_that_pool_even_when_default_pool_is_busy(self):
        for slot in self.responses["/api/v1/pools"]["pools"][0]["slots"]:
            del slot["enabled"]  # Legacy Workers only expose slot status.
        result = install_sops.preflight_worker(self.probe, self.settings, "game")
        self.assertEqual(result["pool"]["id"], "game")
        self.assertEqual(result["worker"]["worker_id"], "worker-host")

    def test_preflight_rejects_wrong_worker_and_unavailable_enabled_slot(self):
        with self.assertRaisesRegex(RuntimeError, "slot.*primary"):
            self.responses["/api/v1/pools"]["pools"][0]["slots"][0]["status"] = "unavailable"
            install_sops.preflight_worker(self.probe, self.settings, "game")
        self.responses["/api/v1/workers"]["workers"][0]["worker_id"] = "wrong-host"
        with self.assertRaisesRegex(RuntimeError, "worker-host"):
            install_sops.preflight_worker(self.probe, self.settings, "game")

    def test_preflight_cli_uses_explicit_probe_url_without_loopforge_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "worker.toml"
            config.write_text('worker_id = "worker-host"\ndefault_pool = "game"\n'
                              '[[pools.game.slots]]\nid = "primary"\n'
                              '[[pools.game.slots]]\nid = "reserve"\nenabled = false\n', encoding="utf-8")
            result_path = root / "reports" / "worker-preflight.json"
            with patch.dict(os.environ, {"UNITY_WORKER_TOKEN": "sample-token"}, clear=True), \
                 patch.object(install_sops, "call_factory", return_value=self.probe) as factory:
                install_sops.main(["--preflight", "--config", str(config), "--output-dir", str(result_path.parent),
                                   "--worker-url", "https://worker.example.test/", "--probe-url", "http://127.0.0.1:8765"])
                factory.assert_called_once_with("sample-token", "http://127.0.0.1:8765")
            self.assertEqual(json.loads(result_path.read_text(encoding="utf-8"))["pool"]["id"], "game")

    def test_cli_rejects_retired_installation_modes_before_api_access(self):
        with patch.object(install_sops, "call_factory", side_effect=AssertionError("unexpected API access")):
            for flags in ((), ("--publish", "--expected-revision", "0"), ("--staged-feature",),
                          ("--windows-planning",), ("--feature-lite", "--direct-merge")):
                with self.subTest(flags=flags), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as raised:
                    install_sops.main(list(flags))
                self.assertEqual(raised.exception.code, 2)

    def test_lite_preview_publish_and_select_default_preserve_project_and_other_workflows(self):
        original = {"id": "garden-feature-lite", "projectId": "garden", "name": "Unity 功能开发简化版",
                    "status": "published", "revision": 20, "publishedRevision": 20, "version": 1,
                    "sandboxProfileId": "existing-sandbox", "tags": [install_sops.TAG],
                    "projectCredentialIds": ["worker", "context"], "description": "", "createdAt": "now",
                    "nodes": [], "edges": []}
        books = [{"id": key, "name": key, "bindings": [{"id": "step-" + key, "workflowId": "garden-" + key,
                                                        "order": 1, "assigneeUserId": 27}]}
                 for key in ("feature", "ui", "product", "custom")]
        books[0]["default"] = True
        project = {"id": "garden", "workflowId": "garden-feature", "sopPlaybooks": deepcopy(books)}
        lite_path = "/api/workflows/garden-feature-lite"
        credentials = [{"id": "worker", "kind": "custom", "variables": ["UNITY_WORKER_URL", "UNITY_WORKER_TOKEN"]},
                       {"id": "context", "kind": "custom", "variables": ["UNITY_PLANNING_CONTEXT_TOKEN"]}]
        credentials.append({**credentials[0], "id": "other-worker"})
        live = {lite_path: original, "/api/projects/garden": project,
                "/api/projects/garden/credentials": {"credentials": credentials}}
        writes = []
        def api(method, path, value=None, *, missing=False):
            if method == "GET":
                return deepcopy(live[path])
            writes.append((method, path))
            if (method, path) == ("PUT", "/api/workflows"):
                self.assertEqual(value["id"], "garden-feature-lite")
                self.assertEqual(value["revision"], 20)
                live[lite_path] = {**value, "revision": 21}
                return deepcopy(live[lite_path])
            if (method, path) == ("POST", lite_path + "/publish"):
                live[lite_path].update(status="published", revision=22, publishedRevision=22)
                return deepcopy(live[lite_path])
            if (method, path) == ("PUT", "/api/projects"):
                live["/api/projects/garden"] = deepcopy(value)
                return deepcopy(value)
            self.fail((method, path))
        capabilities = ["staged-feature-checkpoints", "staged-feature-tdd", "staged-feature-direct-merge"]
        self.responses["/api/v1/workers"]["workers"][0]["capabilities"] = capabilities
        self.responses["/api/v1/pools"]["pools"][0].update(direct_merge=True, base_branch="main", remote_identity="a" * 64)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "worker.toml"
            config.write_text('worker_id = "worker-host"\ndefault_pool = "game"\n[pools.game]\ndirect_merge = true\n'
                              'remote_identity = "' + "a" * 64 + '"\n[[pools.game.slots]]\nid = "primary"\n'
                              '[[pools.game.slots]]\nid = "reserve"\nenabled = false\n')
            args = ["--feature-lite", "--config", str(config), "--output-dir", directory, "--project-id", "garden",
                    "--worker-url", "https://worker.example.test"]
            env = {"UNITY_FORMAL_STUDIO_TOKEN": "studio-token", "UNITY_WORKER_TOKEN": "worker-token"}
            factory = lambda token, url: self.probe if token == "worker-token" else api
            with patch.dict(os.environ, env, clear=True), patch.object(install_sops, "call_factory", side_effect=factory):
                with self.assertRaisesRegex(RuntimeError, "capability"):
                    install_sops.main(args)
                capabilities.append("staged-feature-lite")
                install_sops.main(args)
                self.assertEqual(writes, [])
                with self.assertRaisesRegex(RuntimeError, "revision"):
                    install_sops.main(args + ["--publish", "--expected-revision", "1"])
                install_sops.main(args + ["--publish", "--expected-revision", "20"])
                self.assertEqual(writes, [("PUT", "/api/workflows"), ("POST", lite_path + "/publish")])
                workflow = live[lite_path]
                self.assertEqual(workflow["sandboxProfileId"], original["sandboxProfileId"])
                self.assertEqual(workflow["projectCredentialIds"], original["projectCredentialIds"])
                order = ["prepare", "design", "implement", "review", "accept", "merge"]
                self.assertEqual([n["id"] for n in workflow["nodes"]], order)
                self.assertEqual([(e["source"], e["target"]) for e in workflow["edges"]], list(zip(order, order[1:])))
                self.assertEqual([(n["id"], n["rejectTo"], n["taskPrompt"]) for n in workflow["nodes"] if n["type"] == "approval"],
                                 [("accept", "implement", install_sops.DIRECT_MERGE_CONSENT)])
                self.assertTrue({"spec.md", "plan.md", "unity-planning.json"}.issubset(
                    {artifact["path"] for artifact in workflow["nodes"][1]["artifactOutputs"]}))
                self.assertEqual(project["sopPlaybooks"], books)
                with patch.dict(os.environ, {"UNITY_FORMAL_STUDIO_TOKEN": "studio-token"}, clear=True):
                    for _ in range(2):
                        install_sops.main(["--feature-lite", "--set-default", "--project-id", "garden",
                                           "--output-dir", directory])
                self.assertEqual(writes.count(("PUT", "/api/projects")), 1)
                updated = live["/api/projects/garden"]
                self.assertEqual(updated["workflowId"], "garden-feature-lite")
                preserved = deepcopy(books)
                preserved[0].pop("default")
                self.assertEqual(updated["sopPlaybooks"][:-1], preserved)
                selected = [book for book in updated["sopPlaybooks"] if book.get("default")]
                self.assertEqual([(book["id"], book["bindings"][0]["workflowId"]) for book in selected],
                                 [("feature-lite", "garden-feature-lite")])

    def add_issue_fix_lite_fixture(self):
        target = install_sops.Target("garden", "custom-sandbox", "https://worker.example.test")
        source = install_sops.feature_lite_workflow(target, "worker", "context", "game")
        source.update(status="published", revision=6, publishedRevision=6)
        source["nodes"][0].update(name="准备与基线检查", maxAttempts=5)
        live = {
            "/api/projects/garden": {"id": "garden", "workflowId": "garden-feature-lite"},
            "/api/workflows/garden-feature-lite": source,
            "/api/workflows/garden-issue-fix-lite": None,
            "/api/projects/garden/credentials": {"credentials": [
                {"id": "worker", "kind": "custom", "variables": ["UNITY_WORKER_URL", "UNITY_WORKER_TOKEN"]},
                {"id": "context", "kind": "custom", "variables": ["UNITY_PLANNING_CONTEXT_TOKEN"]},
            ]},
        }
        writes = []

        def api(method, path, value=None, *, missing=False):
            if method == "GET":
                return deepcopy(live[path])
            writes.append((method, path))
            if method == "PUT" and path == "/api/workflows":
                self.assertEqual(value["id"], "garden-issue-fix-lite")
                live["/api/workflows/garden-issue-fix-lite"] = {
                    **value, "createdAt": "now", "revision": value["revision"] + 1,
                }
                return deepcopy(live["/api/workflows/garden-issue-fix-lite"])
            if method == "POST" and path == "/api/workflows/garden-issue-fix-lite/publish":
                stored = live["/api/workflows/garden-issue-fix-lite"]
                stored.update(status="published", revision=stored["revision"] + 1,
                              publishedRevision=stored["revision"] + 1)
                return deepcopy(stored)
            self.fail((method, path))

        pool = self.settings["pools"]["game"]
        pool.update(direct_merge=True, remote_identity="a" * 64)
        self.responses["/api/v1/pools"]["pools"][0].update(direct_merge=True, base_branch="main",
                                                         remote_identity="a" * 64)
        self.responses["/api/v1/workers"]["workers"][0]["capabilities"] = [
            "staged-feature-tdd", "staged-feature-checkpoints", "staged-feature-direct-merge", "staged-feature-lite",
            "staged-issue-fix-lite",
        ]
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        options = {"worker_api": self.probe, "settings": self.settings, "issue_fix_lite": True}

        def install(**flags):
            return install_sops.install_lite(target, api, "game", root, **options, **flags)

        return install, live, writes, source

    def test_issue_fix_lite_preview_and_publish_use_current_feature_lite_as_source(self):
        install, live, writes, source = self.add_issue_fix_lite_fixture()
        preview = install()
        self.assertEqual(writes, [])
        candidate = json.loads(Path(preview["preview"]).read_text())
        self.assertEqual(candidate["source_revision"], 6)
        published = install(publish=True, expected_revision=0)
        self.assertEqual(published["revision"], 2)
        bug = live["/api/workflows/garden-issue-fix-lite"]
        self.assertEqual((bug["name"], bug["sopLane"]), ("Unity 缺陷修复简化版", "repair"))
        self.assertEqual([n["id"] for n in bug["nodes"]], [n["id"] for n in source["nodes"]])
        self.assertEqual([n["name"] for n in bug["nodes"]], [n["name"] for n in source["nodes"]])
        self.assertEqual(bug["edges"], source["edges"])
        self.assertEqual(bug["nodes"][0]["maxAttempts"], 5)
        self.assertEqual(bug["nodes"][4], source["nodes"][4])
        self.assertEqual(bug["projectCredentialIds"], source["projectCredentialIds"])
        self.assertEqual(live["/api/projects/garden"]["workflowId"], "garden-feature-lite")
        install()
        self.assertEqual(install(publish=True, expected_revision=2)["revision"], 2)
        self.assertEqual(len(writes), 2)

    def test_issue_fix_lite_completes_a_pending_publication(self):
        install, live, writes, _ = self.add_issue_fix_lite_fixture()
        install()
        install(publish=True, expected_revision=0)
        existing = live["/api/workflows/garden-issue-fix-lite"]
        existing.update(revision=2, publishedRevision=1)
        install()
        result = install(publish=True, expected_revision=2)
        self.assertGreater(result["revision"], existing["revision"])
        self.assertEqual(live["/api/workflows/garden-issue-fix-lite"]["publishedRevision"], result["revision"])
        self.assertEqual(sum(method == "POST" for method, _ in writes), 2)

    def test_issue_fix_lite_updates_use_its_existing_sandbox_and_credentials(self):
        install, live, _, _ = self.add_issue_fix_lite_fixture()
        install()
        install(publish=True, expected_revision=0)
        credentials = live["/api/projects/garden/credentials"]["credentials"]
        credentials.append({**credentials[0], "id": "bug-worker"})
        route = "/api/workflows/garden-issue-fix-lite"
        live[route].update(sandboxProfileId="bug-sandbox", projectCredentialIds=["context", "bug-worker"])
        install()
        install(publish=True, expected_revision=2)
        self.assertEqual(live[route]["sandboxProfileId"], "bug-sandbox")
        self.assertEqual(live[route]["projectCredentialIds"], ["context", "bug-worker"])

    def test_issue_fix_lite_rejects_stale_source_or_incompatible_worker(self):
        install, live, writes, source = self.add_issue_fix_lite_fixture()
        caps = self.responses["/api/v1/workers"]["workers"][0]["capabilities"]
        caps.remove("staged-issue-fix-lite")
        with self.assertRaisesRegex(RuntimeError, "staged-issue-fix-lite"):
            install()
        caps.append("staged-issue-fix-lite")
        install()
        source.update(revision=7, publishedRevision=7)
        with self.assertRaisesRegex(RuntimeError, "preview"):
            install(publish=True, expected_revision=0)
        live["/api/workflows/garden-issue-fix-lite"] = {**source, "id": "garden-issue-fix-lite"}
        with self.assertRaisesRegex(RuntimeError, "already in use"):
            install()
        self.assertEqual(writes, [])

    def test_lite_default_preserves_the_legacy_implicit_binding_id(self):
        target = install_sops.Target("garden", "sandbox", "https://worker.example.test")
        workflow = install_sops.feature_lite_workflow(target, "worker", "context", "garden")
        workflow.update(status="published", revision=2, publishedRevision=2)
        project = {"id": "garden", "workflowId": "garden-feature"}

        def api(method, path, value=None):
            if method == "PUT":
                self.assertEqual(path, "/api/projects")
                project.update(value)
            if path == "/api/workflows/garden-feature-lite":
                return workflow
            return project

        with tempfile.TemporaryDirectory() as directory:
            install_sops.set_lite_default("garden", api, Path(directory))
        original = next(book for book in project["sopPlaybooks"] if book["id"] == "default")
        self.assertEqual(original["bindings"], [{"id": "sop-default", "workflowId": "garden-feature", "order": 1}])

    def test_direct_merge_preflight_requires_worker_capability_and_selected_pool(self):
        worker = self.responses["/api/v1/workers"]["workers"][0]
        pool = self.responses["/api/v1/pools"]["pools"][0]
        worker["capabilities"] = ["staged-feature-lite", "staged-feature-checkpoints", "staged-feature-tdd"]
        settings = self.settings["pools"]["game"]
        settings["remote_identity"] = "a" * 64
        pool.update(base_branch="main", remote_identity="a" * 64)
        for local, remote, cap, expected in [(True, True, False, "capability"), (True, False, True, "game"),
                                              (False, True, True, "game"), (True, True, True, None)]:
            settings["direct_merge"], pool["direct_merge"] = local, remote
            if cap and "staged-feature-direct-merge" not in worker["capabilities"]:
                worker["capabilities"].append("staged-feature-direct-merge")
            with self.subTest(local=local, remote=remote, cap=cap):
                if expected:
                    with self.assertRaisesRegex(RuntimeError, expected):
                        install_sops.preflight_worker(self.probe, self.settings, "game", lite=True)
                else:
                    self.assertEqual(install_sops.preflight_worker(self.probe, self.settings, "game",
                                     lite=True)["pool"]["id"], "game")

    def test_direct_merge_publish_requires_preview_revision(self):
        target = install_sops.Target("garden", "old", "https://worker.example.test")
        with self.assertRaisesRegex(ValueError, "expected-revision"):
            install_sops.install_lite(target, self.fail, "game", Path("."), worker_api=self.fail,
                                      settings=self.settings, publish=True)

    def test_direct_publish_checks_worker_and_reviewed_preview_at_write_boundary(self):
        target = install_sops.Target("garden", "sandbox", "https://worker.example.test")
        live = {"id": "garden-feature-lite", "name": "feature", "projectId": "garden", "revision": 20, "status": "published",
                "sandboxProfileId": "sandbox", "tags": [install_sops.TAG], "projectCredentialIds": ["worker", "context"],
                "nodes": [], "edges": []}
        credentials = [{"id": "worker", "kind": "custom", "variables": ["UNITY_WORKER_URL", "UNITY_WORKER_TOKEN"]},
                       {"id": "context", "kind": "custom", "variables": ["UNITY_PLANNING_CONTEXT_TOKEN"]}]
        events = []
        def studio(method, path, value=None, *, missing=False):
            events.append((method, path))
            if method == "GET":
                return {"/api/projects/garden": {"id": "garden"},
                        "/api/projects/garden/credentials": {"credentials": credentials},
                        "/api/workflows/garden-feature-lite": live}[path]
            self.fail("Unexpected Studio mutation " + path)
        def worker(method, path):
            events.append((method, path))
            return self.probe(method, path)

        self.settings["pools"]["game"].update(direct_merge=True, base_branch="main", remote_identity="a" * 64)
        self.settings["pools"]["other"] = deepcopy(self.settings["pools"]["game"])
        remote = self.responses["/api/v1/pools"]["pools"][0]
        remote.update(direct_merge=True, base_branch="main", remote_identity="a" * 64)
        self.responses["/api/v1/pools"]["pools"].append({**remote, "id": "other"})
        host = self.responses["/api/v1/workers"]["workers"][0]
        host["capabilities"] = ["staged-feature-checkpoints", "staged-feature-direct-merge", "staged-feature-tdd", "staged-feature-lite"]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaisesRegex((RuntimeError, ValueError), "Worker"):
                install_sops.install_lite(target, studio, "game", root, publish=True,
                                          expected_revision=20, worker_api=None, settings=self.settings)
            def install(publish=False, pool="game", **options):
                kwargs = {"settings": self.settings, "worker_api": worker, **options}
                return install_sops.install_lite(target, studio, pool, root, publish=publish,
                                                          expected_revision=20, **kwargs)
            with self.assertRaisesRegex((RuntimeError, ValueError), "preview"):
                install(True)
            self.assertEqual(list(root.iterdir()), [])
            result = install()
            preview = Path(result["preview"])
            original = preview.read_bytes()
            altered = json.loads(original)
            with self.subTest(descriptor="target"):
                self.assertEqual((altered.get("base_branch"), altered.get("remote_identity")), ("main", "a" * 64))
            altered["workflow"]["nodes"][5]["maxAttempts"] = True
            preview.write_text(json.dumps(altered), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "preview"):
                install(True)
            preview.write_bytes(original)
            for options, problem in [({"worker_api": None}, "Worker"), ({"settings": None}, "config"),
                                     ({"pool": "other"}, "preview")]:
                with self.subTest(options=options), self.assertRaisesRegex((RuntimeError, ValueError), problem):
                    install(True, **options)
            for changed, fields, problem in [(host, {"capabilities": ["staged-feature-checkpoints"]}, "capability"),
                                              (remote, {"direct_merge": False}, "game"),
                                              (remote, {"base_branch": "release/next"}, "base_branch"),
                                              (remote, {"remote_identity": "b" * 64}, "remote_identity"),
                                              (remote, {"remote_identity": None}, "remote_identity"),
                                              (remote["slots"][0], {"status": "unavailable"}, "primary"),
                                              (remote["slots"][0], {"status": "leased", "enabled": False}, "primary"),
                                              (remote["slots"][1], {"status": "leased", "enabled": True}, "reserve"),
                                              (self.responses["/api/v1/pools"], {"pools": []}, "game"),
                                              (self.settings["pools"]["game"], {"base_branch": "release"}, "preview")]:
                with self.subTest(fields=fields), patch.dict(changed, fields), self.assertRaisesRegex((RuntimeError, ValueError), problem):
                    install(True)
            for fingerprint in (None, "", "https://example.test/git", "ab" * 31):
                with (self.subTest(fingerprint=fingerprint),
                      patch.dict(self.settings["pools"]["game"], remote_identity=fingerprint),
                      patch.dict(remote, remote_identity=fingerprint), self.assertRaisesRegex(ValueError, "remote_identity")):
                    install()
            with patch.object(install_sops, "render", return_value="updated script"), self.assertRaisesRegex(RuntimeError, "preview"):
                install(True)
            modified = original.replace(b"feature-merge", b"feature-other")
            self.assertNotEqual(original, modified)
            preview.write_bytes(modified)
            with self.assertRaisesRegex((RuntimeError, ValueError), "preview"):
                install(True)
            self.assertFalse(any(method != "GET" for method, path in events))

    def test_lite_publish_preserves_write_boundary_checks(self):
        for outcome, message, expected in (
            ("changed-before-save", "changed after preview", []),
            ("put-conflict", "HTTP 409", ["PUT"]),
            ("changed-before-publish", "changed before publishing", ["PUT"]),
            ("changed-on-publish", "does not match the saved graph", ["PUT", "POST"]),
            ("changed-after-publish", "differs from the published response", ["PUT", "POST"]),
            ("published-draft", None, ["PUT", "POST"]),
        ):
            with self.subTest(outcome=outcome):
                self.check_lite_publish(outcome, message, expected)

    def check_lite_publish(self, outcome, message, expected):
        target = install_sops.Target("garden", "sandbox", "https://worker.example.test")
        graph = install_sops.feature_lite_workflow(target, "worker", "context", "game")
        live = {**graph, "version": 1, "revision": 1, "description": ""}
        project = {"id": "garden", "workflowId": "garden-custom"}
        credentials = [{"id": "worker", "kind": "custom", "variables": ["UNITY_WORKER_URL", "UNITY_WORKER_TOKEN"]},
                       {"id": "context", "kind": "custom", "variables": ["UNITY_PLANNING_CONTEXT_TOKEN"]}]
        route = "/api/workflows/garden-feature-lite"
        writes = []
        workflow_reads = 0

        def api(method, path, value=None, *, missing=False):
            nonlocal live, workflow_reads
            if method == "GET":
                if path == route:
                    workflow_reads += 1
                    if outcome == "changed-before-save" and workflow_reads == 3:
                        live = {**live, "revision": 2}
                    return deepcopy(live)
                return deepcopy({"/api/projects/garden": project,
                                 "/api/projects/garden/credentials": {"credentials": credentials}}[path])
            writes.append(method)
            if (method, path) == ("PUT", "/api/workflows"):
                if outcome == "put-conflict":
                    raise RuntimeError("PUT /api/workflows: HTTP 409")
                nodes = [{k: v for k, v in node.items() if k != "maxReworks" or v} for node in value["nodes"]]
                saved = {**value, "revision": 2, "nodes": nodes}
                live = {**saved, "revision": 3} if outcome == "changed-before-publish" else saved
                return deepcopy(saved)
            if (method, path) == ("POST", route + "/publish"):
                published = {**live, "revision": 3, "publishedRevision": 3, "status": "published"}
                if outcome == "changed-on-publish":
                    published["name"] = "Another editor's changes"
                live = {**published, "revision": 4} if outcome == "changed-after-publish" else published
                return deepcopy(published)
            self.fail((method, path))

        self.settings["pools"]["game"].update(direct_merge=True, remote_identity="a" * 64)
        self.responses["/api/v1/pools"]["pools"][0].update(direct_merge=True, base_branch="main", remote_identity="a" * 64)
        self.responses["/api/v1/workers"]["workers"][0]["capabilities"] = [
            "staged-feature-lite", "staged-feature-checkpoints", "staged-feature-tdd", "staged-feature-direct-merge",
        ]
        with tempfile.TemporaryDirectory() as directory:
            options = {"worker_api": self.probe, "settings": self.settings}
            root = Path(directory)
            install_sops.install_lite(target, api, "game", root, **options)
            if message is None:
                published = install_sops.install_lite(target, api, "game", root, publish=True, expected_revision=1,
                                                      **options)
                self.assertEqual(live["publishedRevision"], published["revision"])
            else:
                with self.assertRaisesRegex(RuntimeError, message):
                    install_sops.install_lite(target, api, "game", root, publish=True, expected_revision=1, **options)
        self.assertEqual(writes, expected)
