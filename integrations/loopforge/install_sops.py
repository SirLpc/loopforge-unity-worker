"""Install the project-local Unity Lite SOPs through the LoopForge API."""
import argparse
import ast
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, HTTPRedirectHandler, Request, build_opener

from integrations.loopforge.planning_context import DIRECT_MERGE_CONSENT, feature_order
from integrations.loopforge.worker_client import BUG_LITE_SUFFIX, save_json
from worker_config import FEATURE_TOTAL_REWORK_LIMIT

TAG = "unity-worker-formal"
BUG_LITE_TAG = "unity-worker-issue-fix-lite"


@dataclass(frozen=True)
class Target:
    project_id: str
    sandbox_profile: str
    worker_url: str


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def call_factory(token, base):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json", "Origin": base}

    def call(method, path, value=None, *, missing=False):
        body = None if value is None else json.dumps(value, ensure_ascii=False).encode()
        try:
            with opener.open(Request(base + path, body, headers, method=method), timeout=45) as response:
                return json.load(response)
        except HTTPError as error:
            if missing and error.code == 404:
                return None
            raise RuntimeError(f"{method} {path}: HTTP {error.code}") from None

    return call


def artifact(name, path, media="text/markdown"):
    return {"name": name, "path": path, "mediaType": media, "required": True}


def script_node(node_id, title, body):
    return {"id": node_id, "name": title, "type": "script", "scriptLanguage": "shell",
            "script": "exec /usr/bin/python3 -I -c " + shlex.quote(body), "maxAttempts": 1}


def render(*args):
    return subprocess.check_output([sys.executable, str(Path(__file__).with_name("worker_client.py")), "render", *args], encoding="utf-8")


def feature_lite_workflow(target, worker_credential, context_credential, pool_id):
    if not pool_id:
        raise ValueError("Feature lite requires a named pool")
    stages = [
        ("prepare", "准备分支与 Unity 基线", "baseline", "unity-baseline", "clarification"),
        ("design", "SuperPowers 设计与计划", "design", "unity-planning", "clarification"),
        ("implement", "开发与验证", "implementation", "unity-implementation", "development"),
        ("review", "OCR Delegate 独立审查", "review", "unity-review", "development"),
        ("merge", "合并主线", "merge-report", "unity-delivery", "none"),
    ]
    nodes = []
    for node_id, label, report, evidence, metric_stage in stages:
        args = ("--queue-wait-seconds", "5400") if node_id == "prepare" else ()
        node = script_node(node_id, label, render("feature-" + node_id, "--pool", pool_id, "--follow", *args))
        node.update(artifactOutputs=[artifact(report, report + ".md"),
                                     artifact(evidence, evidence + ".json", "application/json")],
                    metricStage=metric_stage, maxAttempts=2, maxReworks=0)
        if node_id == "design":
            node["artifactOutputs"].extend([artifact("spec", "spec.md"), artifact("plan", "plan.md")])
        if node_id == "review":
            node.update(onFailure="fail", maxAttempts=1, maxReworks=FEATURE_TOTAL_REWORK_LIMIT)
            node["artifactOutputs"].append(artifact("test-report", "test-report.md"))
        nodes.append(node)
    nodes.insert(4, {"id": "accept", "name": "人工审批", "type": "approval", "taskPrompt": DIRECT_MERGE_CONSENT,
                     "maxAttempts": 1, "rejectTo": "implement", "maxReworks": FEATURE_TOTAL_REWORK_LIMIT})
    for index, node in enumerate(nodes):
        node["position"] = {"x": 80 + index * 240, "y": 160}
    return {"id": target.project_id + "-feature-lite", "projectId": target.project_id,
            "name": "Unity 功能开发简化版", "sopLane": "backend", "status": "draft",
            "sandboxProfileId": target.sandbox_profile, "tags": [TAG],
            "projectCredentialIds": [worker_credential, context_credential],
            "nodes": nodes, "edges": [
                {"id": f"e{index}", "source": a["id"], "target": b["id"], "when": "success"}
                for index, (a, b) in enumerate(zip(nodes, nodes[1:]))
            ]}


def issue_fix_lite_workflow(target, source, pool_id):
    if (source.get("id") != target.project_id + "-feature-lite"
            or source.get("status") != "published"
            or source.get("publishedRevision", source["revision"]) != source["revision"]
            or not feature_order(source, target.project_id)):
        raise RuntimeError("The source must be the published six-node feature lite workflow")
    nodes = []
    for node in source["nodes"]:
        if node["type"] == "approval":
            nodes.append(dict(node))
            continue
        try:
            *prefix, script = shlex.split(node["script"])
            args = ast.literal_eval(script.splitlines()[0].removeprefix("SOP_ARGS = "))
            if (prefix != ["exec", "/usr/bin/python3", "-I", "-c"] or not isinstance(args, list)
                    or not all(isinstance(arg, str) for arg in args)
                    or args[0] != "feature-" + node["id"] or args.count("--pool") != 1
                    or args[args.index("--pool") + 1] != pool_id):
                raise ValueError("Unexpected script command or pool")
        except (IndexError, KeyError, SyntaxError, TypeError, ValueError) as error:
            raise RuntimeError("Incompatible source script for node " + node["id"]) from error
        refreshed = script_node(node["id"], node["name"], render(*args))
        nodes.append({**node, "script": refreshed["script"], "scriptLanguage": refreshed["scriptLanguage"]})
    return {"id": target.project_id + "-" + BUG_LITE_SUFFIX, "projectId": target.project_id,
            "name": "Unity 缺陷修复简化版", "sopLane": "repair", "status": "draft",
            "sandboxProfileId": target.sandbox_profile, "tags": [TAG, BUG_LITE_TAG],
            "projectCredentialIds": source.get("projectCredentialIds", []), "nodes": nodes, "edges": source["edges"]}


def lite_credential_ids(api, project_path, bound_ids, *, worker_credential_id, context_credential_id):
    items = api("GET", project_path + "/credentials")["credentials"]
    available = {entry["id"]: set(entry.get("variables", [])) for entry in items
                 if entry.get("kind") == "custom" and not entry.get("disabled", False)}
    if bound_ids is not None and len(bound_ids) != 2:
        raise RuntimeError("The Lite workflow must bind its existing Worker and planning context credentials")
    selected = []
    for variables, flag, requested in (
        ({"UNITY_WORKER_URL", "UNITY_WORKER_TOKEN"}, "--worker-credential-id", worker_credential_id),
        ({"UNITY_PLANNING_CONTEXT_TOKEN"}, "--context-credential-id", context_credential_id),
    ):
        matches = [credential_id for credential_id, names in available.items() if names == variables]
        if bound_ids is not None:
            matches = [credential_id for credential_id in matches if credential_id in bound_ids]
            if len(matches) != 1 or (requested is not None and matches[0] != requested):
                raise RuntimeError(f"The Lite workflow requires its valid bound credential for {flag}")
        elif requested is not None:
            if requested not in matches:
                raise RuntimeError(f"{flag} must identify an enabled custom project credential for {', '.join(sorted(variables))}")
            matches = [requested]
        elif len(matches) != 1:
            raise RuntimeError(
                f"Expected one enabled custom project credential for {', '.join(sorted(variables))}, "
                f"found {len(matches)}. Use {flag} to select an existing match.")
        selected.append(matches[0])
    return tuple(selected)


def workflow_content(workflow, *, publishing=False):
    ignored = {"revision", "publishedRevision", "updatedAt"}
    if publishing:
        ignored.update(("status", "version"))
    content = {key: value for key, value in workflow.items() if key not in ignored}
    # Some platform releases omit the zero value for script nodes.
    content["nodes"] = [{"maxReworks": 0, **node} for node in content["nodes"]]
    return content


def validate_lite_definition(workflow, target, identifier):
    if (not isinstance(workflow, dict) or workflow.get("id") != identifier or workflow.get("projectId") != target.project_id
            or workflow.get("generic") or TAG not in workflow.get("tags", [])
            or workflow.get("status") not in ("draft", "published") or type(workflow.get("revision")) is not int
            or workflow["revision"] < 1 or workflow.get("autoSelectSandbox") or not workflow.get("sandboxProfileId")):
        raise RuntimeError(f"Expected an existing draft or published project Lite workflow with a fixed sandbox: {identifier}")


def install_lite(target, api, pool_id, output_dir, *, worker_api, settings, publish=False, expected_revision=None,
                 issue_fix_lite=False, worker_credential_id=None, context_credential_id=None):
    if publish and (type(expected_revision) is not int or expected_revision < 0):
        raise ValueError("Publishing a Lite workflow requires --expected-revision from preview")
    if worker_api is None or settings is None:
        raise ValueError("Lite workflows require the Worker API and selected pool config")
    if not pool_id:
        raise ValueError("Lite workflows require a named pool")
    feature_id = target.project_id + "-feature-lite"
    identifier = target.project_id + "-" + BUG_LITE_SUFFIX if issue_fix_lite else feature_id
    project_path = "/api/projects/" + target.project_id
    project = api("GET", project_path)
    if project.get("id") != target.project_id:
        raise RuntimeError("LoopForge project does not match --project-id")
    route = "/api/workflows/" + identifier
    live = api("GET", route, missing=True)
    if live is not None:
        if issue_fix_lite and (BUG_LITE_TAG not in live.get("tags", []) or live.get("sopLane") != "repair"
                               or not feature_order(live, target.project_id)):
            raise RuntimeError("Bug lite workflow ID is already in use")
        validate_lite_definition(live, target, identifier)
    revision = live["revision"] if live is not None else 0
    if expected_revision is not None and expected_revision != revision:
        raise RuntimeError(f"Lite workflow revision changed: expected {expected_revision}, found {revision}")
    source_path = "/api/workflows/" + feature_id
    source = None
    if issue_fix_lite:
        source = api("GET", source_path)
        validate_lite_definition(source, target, feature_id)
    bindings = live if live is not None else source
    bound_ids = bindings.get("projectCredentialIds", []) if bindings is not None else None
    worker, context = lite_credential_ids(api, project_path, bound_ids, worker_credential_id=worker_credential_id,
                                         context_credential_id=context_credential_id)
    sandbox = bindings["sandboxProfileId"] if bindings is not None else target.sandbox_profile
    configured_target = Target(target.project_id, sandbox, target.worker_url)
    if issue_fix_lite:
        graph = issue_fix_lite_workflow(configured_target, source, pool_id)
        graph["projectCredentialIds"] = bound_ids
    else:
        graph = feature_lite_workflow(configured_target, worker, context, pool_id)
    if live is None:
        value = {**graph, "revision": 0, "version": 1, "description": ""}
    elif issue_fix_lite:
        value = {**live, **{key: item for key, item in graph.items() if key != "status"}}
    else:
        value = {**live, "nodes": graph["nodes"], "edges": graph["edges"]}
    preview = output_dir / f"{identifier}-staged-preview.json"
    pool = read_pool(settings, pool_id)
    common = {k: v for k, v in settings.items() if k != "pools"}
    encoded = json.dumps([common, pool], sort_keys=True, separators=(",", ":")).encode()
    candidate = {"delivery_mode": "direct-merge", "worker_url": target.worker_url,
                 "worker_id": os.environ.get("UNITY_WORKER_ID", settings.get("worker_id", "worker-01")),
                 "pool": pool_id, **direct_merge_target(settings, pool),
                 "config_sha256": hashlib.sha256(encoded).hexdigest(), "workflow": value}
    if issue_fix_lite:
        candidate["source_revision"] = source["revision"]
    if publish:
        try:
            reviewed = json.loads(preview.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise RuntimeError(f"Read a fresh staged preview in the same --output-dir before publishing: {preview}") from error
        if json.dumps(reviewed, sort_keys=True) != json.dumps(candidate, sort_keys=True):
            raise RuntimeError("The direct merge preview differs from the current workflow or selected pool config")
    health = preflight_worker(worker_api, settings, pool_id, lite=True, issue_fix_lite=issue_fix_lite)
    save_json(output_dir / "worker-preflight.json", health)
    # Keep the exact input revision for recovery, even on repeated deployments.
    backup = output_dir / f"{identifier}-before.json"
    if backup.exists():
        if json.loads(backup.read_text(encoding="utf-8")) != live:
            backup = output_dir / f"{identifier}-before-r{revision}.json"
    if not backup.exists():
        save_json(backup, live)
    report = {"id": identifier, "base_revision": revision, "pool": pool_id, "backup": str(backup)}
    if not publish:
        save_json(preview, candidate)
        return {**report, "mode": "preview", "preview": str(preview)}

    if api("GET", route, missing=True) != live or (issue_fix_lite and api("GET", source_path) != source):
        raise RuntimeError("The Lite workflow or its source changed after preview")
    if (issue_fix_lite and live and live["status"] == "published" and live.get("publishedRevision") == live["revision"]
            and workflow_content(live) == workflow_content(value)):
        return {**report, "mode": "published", "revision": live["revision"]}
    # LoopForge checks the revision in the PUT body and reports a stale write as HTTP 409.
    saved = api("PUT", "/api/workflows", value)
    if live is None and "createdAt" in saved:
        value = {**value, "createdAt": saved["createdAt"]}
    if (saved.get("revision") not in (revision, revision + 1)
            or workflow_content(saved) != workflow_content(value)):
        raise RuntimeError(f"The saved Lite workflow does not match the requested graph: {identifier}")
    if api("GET", route) != saved or (issue_fix_lite and api("GET", source_path) != source):
        raise RuntimeError(f"Lite workflow or its source changed before publishing: {identifier}")
    # Publish has no revision precondition. Detect an intervening edit through its response.
    published = api("POST", route + "/publish", {})
    if (published.get("status") != "published"
            or published.get("revision") not in (saved["revision"], saved["revision"] + 1)
            or published.get("publishedRevision", published.get("revision")) != published.get("revision")
            or workflow_content(published, publishing=True) != workflow_content(saved, publishing=True)):
        raise RuntimeError(f"The published Lite workflow does not match the saved graph: {identifier}")
    if api("GET", route) != published:
        raise RuntimeError("The current Lite workflow differs from the published response")
    return {**report, "mode": "published", "revision": published["revision"]}


def set_lite_default(project_id, api, output_dir):
    identifier = project_id + "-feature-lite"
    workflow = api("GET", "/api/workflows/" + identifier)
    if (workflow.get("id") != identifier or workflow.get("projectId") != project_id
            or workflow.get("status") != "published" or workflow.get("publishedRevision") != workflow.get("revision")
            or TAG not in workflow.get("tags", []) or not feature_order(workflow, project_id)):
        raise RuntimeError("Select a published six-step feature workflow from the target project")
    project_path = "/api/projects/" + project_id
    project = api("GET", project_path)
    if project.get("id") != project_id:
        raise RuntimeError("LoopForge project does not match --project-id")
    books = [dict(book) for book in project.get("sopPlaybooks", [])]
    # Older projects can expose their default as a single unnamed workflow chain.
    if not books:
        bindings = project.get("sopBindings") or []
        if not bindings and project.get("workflowId"):
            bindings = [{"id": "sop-default", "workflowId": project["workflowId"], "order": 1}]
        if bindings:
            books.append({"id": "default", "name": "默认流程", "bindings": bindings})
    selected = next((book for book in books if book["id"] == "feature-lite"), None)
    if selected is None:
        selected = {"id": "feature-lite", "name": workflow["name"],
                    "bindings": [{"id": "sop-" + identifier, "workflowId": identifier, "order": 1}]}
        books.append(selected)
    elif [b.get("workflowId") for b in selected.get("bindings", [])] != [identifier]:
        raise RuntimeError("The feature-lite preset is already used by another workflow chain")
    for book in books:
        book.pop("default", None)
    selected["default"] = True
    if project.get("workflowId") != identifier or project.get("sopPlaybooks") != books:
        backup = output_dir / (identifier + "-default-before.json")
        if not backup.exists():
            save_json(backup, {k: project.get(k) for k in ("id", "workflowId", "sopPlaybooks", "sopBindings")})
        if api("GET", project_path) != project:
            raise RuntimeError("Project changed before switching the default")
        api("PUT", "/api/projects", {**project, "sopPlaybooks": books, "workflowId": identifier})
    verified = api("GET", project_path)
    if verified.get("workflowId") != identifier or verified.get("sopPlaybooks") != books:
        raise RuntimeError("The effective project default or its previous presets differ from the request")
    return {"mode": "default", "project_id": project_id, "default": identifier}


def read_pool(settings, pool_id):
    if "pools" not in settings and pool_id is None:
        return None
    pool = settings.get("pools", {}).get(pool_id)
    if not pool:
        raise ValueError(f"Unknown worker pool: {pool_id!r}")
    return pool


def direct_merge_target(settings, pool):
    identity = pool.get("remote_identity")
    if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise ValueError("Direct merge requires the named pool's SHA-256 remote_identity")
    branch = pool.get("base_branch", settings.get("base_branch", "main"))
    if not isinstance(branch, str) or not branch:
        raise ValueError("Direct merge requires a configured target base_branch")
    return {"base_branch": branch, "remote_identity": identity}


def preflight_worker(api, settings, pool_id, *, lite=False, issue_fix_lite=False):
    lite = lite or issue_fix_lite
    if lite and not pool_id:
        raise ValueError("Lite workflows require a named pool")
    pool = read_pool(settings, pool_id)
    worker_id = os.environ.get("UNITY_WORKER_ID", settings.get("worker_id", "worker-01"))
    workers = api("GET", "/api/v1/workers")["workers"]
    if len(workers) != 1 or workers[0]["worker_id"] != worker_id:
        raise RuntimeError(f"Worker endpoint does not match configured worker {worker_id}")
    worker = workers[0]
    if lite:
        required = ["staged-feature-lite", "staged-feature-direct-merge", "staged-feature-checkpoints",
                    "staged-feature-tdd"]
        if issue_fix_lite:
            required.append("staged-issue-fix-lite")
        for capability in required:
            if capability not in worker.get("capabilities", []):
                raise RuntimeError(f"Worker does not advertise the {capability} capability")
    if pool is None:
        if worker["status"] != "idle":
            raise RuntimeError(f"Worker {worker_id} is not ready: {worker['status']}")
        return {"worker": worker, "pool": None}

    registered = api("GET", "/api/v1/pools")["pools"]
    ready = next((item for item in registered if item["id"] == pool_id), None)
    if ready is None:
        raise RuntimeError(f"Worker has not registered pool {pool_id}")
    if lite:
        if pool.get("direct_merge") is not True or ready.get("direct_merge") is not True:
            raise RuntimeError(f"Enable direct_merge on the configured and registered Worker pool {pool_id}")
        for key, expected in direct_merge_target(settings, pool).items():
            if ready.get(key) != expected:
                raise RuntimeError(f"Registered Worker pool {pool_id} {key} differs from the configured target")
    slots = {slot["id"]: slot for slot in ready["slots"]}
    expected = {slot["id"]: slot.get("enabled", True) for slot in pool["slots"]}
    if slots.keys() != expected.keys():
        raise RuntimeError(f"Registered slots do not match the config for pool {pool_id}")
    for slot_id, enabled in expected.items():
        slot = slots[slot_id]
        if lite and slot.get("enabled") is not enabled:
            raise RuntimeError(f"Worker slot {slot_id} enabled setting differs from the configured pool")
        if enabled and slot["status"] not in ("idle", "leased"):
            raise RuntimeError(f"Worker slot {slot_id} is not ready: {slot['status']}")
        if not enabled and slot["status"] == "idle":
            raise RuntimeError(f"Worker slot {slot_id} is enabled on the server")
    if lite:
        if not any(expected.values()):
            raise RuntimeError(f"Worker pool {pool_id} has no enabled slot")
    elif not any(slot["status"] == "idle" for slot in slots.values()):
        raise RuntimeError(f"Worker pool {pool_id} has no idle enabled slot")
    return {"worker": worker, "pool": ready}


def endpoint(value):
    value = value.rstrip("/")
    url = urlsplit(value)
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.query or url.fragment):
        raise ValueError("Use a complete HTTP(S) endpoint without credentials, query or fragment")
    return value


def require_env(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Set {name} in the current process environment")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--publish", action="store_true", help="Publish the selected Lite SOP from a reviewed preview")
    mode.add_argument("--set-default", action="store_true", help="Select the published feature Lite SOP as project default")
    mode.add_argument("--preflight", action="store_true", help="Check Worker readiness without changing LoopForge")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--output-dir", type=Path, default=Path("state/loopforge"))
    parser.add_argument("--project-id", default=os.environ.get("LOOPFORGE_PROJECT_ID"))
    parser.add_argument("--api-url", default=os.environ.get("LOOPFORGE_API_URL", "http://127.0.0.1:8090"))
    parser.add_argument("--sandbox-profile", default="generic-docker", help="Fixed sandbox for a new feature Lite SOP")
    parser.add_argument("--worker-credential-id", help="Project Worker credential to use on a new feature Lite SOP")
    parser.add_argument("--context-credential-id", help="Project planning context credential to use on a new feature Lite SOP")
    parser.add_argument("--worker-url", default=os.environ.get("UNITY_WORKER_URL"),
                        help="Worker URL reachable by LoopForge script nodes")
    parser.add_argument("--probe-url", help="Worker URL reachable by the machine running this installer")
    parser.add_argument("--pool", help="Use a named pool instead of the default pool")
    layout = parser.add_mutually_exclusive_group()
    layout.add_argument("--feature-lite", action="store_true", help="Preview or publish the six-step feature SOP")
    layout.add_argument("--issue-fix-lite", action="store_true", help="Preview or publish the six-step Bug SOP")
    parser.add_argument("--expected-revision", type=int,
                        help="Require this previewed revision (0 for a new Lite SOP)")
    args = parser.parse_args(argv)
    if args.set_default and not args.feature_lite:
        parser.error("--set-default requires --feature-lite")
    lite = args.feature_lite or args.issue_fix_lite
    if not lite and not args.preflight:
        parser.error("select --feature-lite or --issue-fix-lite")
    if args.publish and args.expected_revision is None:
        parser.error("--publish requires --expected-revision from preview")
    if args.expected_revision is not None and (args.preflight or args.set_default or args.expected_revision < 0):
        parser.error("--expected-revision requires a Lite preview or publish and a nonnegative revision")
    if (args.worker_credential_id is not None or args.context_credential_id is not None) and (
        not args.feature_lite or args.preflight or args.set_default
    ):
        parser.error("credential selection requires a --feature-lite preview or publish")

    if not args.preflight and (not args.project_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.project_id)):
        parser.error("set --project-id to a LoopForge project ID")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.set_default:
        api = call_factory(require_env("UNITY_FORMAL_STUDIO_TOKEN"), endpoint(args.api_url))
        result = set_lite_default(args.project_id, api, args.output_dir)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return

    settings = tomllib.loads(args.config.read_text(encoding="utf-8-sig"))
    pool_id = args.pool or settings.get("default_pool")
    if not args.worker_url:
        parser.error("set --worker-url or UNITY_WORKER_URL")
    worker_url = endpoint(args.worker_url)
    worker_token = require_env("UNITY_WORKER_TOKEN")
    probe_url = endpoint(args.probe_url) if args.probe_url else worker_url
    worker_api = call_factory(worker_token, probe_url)
    if args.preflight:
        result = preflight_worker(worker_api, settings, pool_id, lite=lite, issue_fix_lite=args.issue_fix_lite)
        save_json(args.output_dir / "worker-preflight.json", result)
    else:
        target = Target(args.project_id, args.sandbox_profile, worker_url)
        api = call_factory(require_env("UNITY_FORMAL_STUDIO_TOKEN"), endpoint(args.api_url))
        result = install_lite(target, api, pool_id, args.output_dir, publish=args.publish,
                              expected_revision=args.expected_revision, worker_api=worker_api, settings=settings,
                              issue_fix_lite=args.issue_fix_lite, worker_credential_id=args.worker_credential_id,
                              context_credential_id=args.context_credential_id)
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError) as error:
        raise SystemExit(str(error)) from None
