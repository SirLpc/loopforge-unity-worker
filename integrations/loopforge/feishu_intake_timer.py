"""Start a published Feishu intake LOOP and wait for its result."""

import argparse
import json
import os
import sys
import time
import tomllib
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


ACTIVE = {"queued", "pending", "running", "waiting", "paused"}
RUNNING = {"queued", "pending", "running"}
COUNTERS = ("发现", "收取回复批次", "分析", "新提问", "建单", "错误", "待回复", "待澄清结果")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def platform_api(base_url, token):
    parts = urlsplit(base_url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or not token):
        raise ValueError("Configure a LoopForge HTTP(S) base URL and a nonempty API token file")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}

    def call(path, payload=None):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = Request(base_url.rstrip("/") + path, body, headers)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with opener.open(request, timeout=20) as response:
                return json.load(response)
        except HTTPError as error:
            raise RuntimeError(f"{request.get_method()} {path}: HTTP {error.code}") from None
        except (OSError, ValueError):
            raise RuntimeError(f"{request.get_method()} {path}: request or response failed") from None

    return call


def run_once(call, project_id, workflow_id, *, sleep=time.sleep):
    deadline = time.monotonic() + 18 * 60
    runs = call("/api/runs?" + urlencode({"projectId": project_id}))
    if not isinstance(runs, list):
        raise RuntimeError("LoopForge returned an invalid run list")
    for run in runs:
        if run["workflowId"] == workflow_id and (run["status"] in ACTIVE or run.get("pauseRequested")):
            print(f"Skipping this tick: collector run {run['id']} is active.")
            return 0

    workflow = call("/api/workflows/" + quote(workflow_id, safe=""))
    if (workflow.get("id") != workflow_id or workflow.get("projectId") != project_id
            or workflow.get("status") != "published"):
        raise RuntimeError("Select a published workflow in the configured project")

    started = call("/api/runs", {"projectId": project_id, "workflowId": workflow_id,
                                 "repositoryId": "", "input": "定时推进一批已配置的飞书需求记录"})
    run_id = started.get("id")
    if not isinstance(run_id, str) or not run_id or started.get("workflowId") != workflow_id:
        raise RuntimeError("Collector start did not return the expected run ID")
    print(f"Started collector run {run_id}.", flush=True)
    path = "/api/runs/" + quote(run_id, safe="")
    while time.monotonic() < deadline:
        run = call(path)
        status = run.get("status")
        if status == "succeeded":
            print(f"Collector run {run_id} succeeded.")
            report_counts(run)
            return 0
        if status not in RUNNING:
            raise RuntimeError(f"Collector run {run_id} reached status {status}")
        sleep(3)
    raise RuntimeError(f"Timed out waiting for collector run {run_id}")


def report_counts(run):
    output = run.get("nodes", {}).get("intake", {}).get("output")
    if not isinstance(output, str):
        return
    try:
        counts = json.loads(output)
    except ValueError:
        return
    if isinstance(counts, dict):
        counters = {key: counts[key] for key in COUNTERS if type(counts.get(key)) is int}
        if counters:
            print(json.dumps(counters, ensure_ascii=False))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--token-file", type=Path, help="Override the systemd loopforge-token credential file")
    args = parser.parse_args(argv)
    try:
        config = tomllib.loads(args.config.read_text(encoding="utf-8"))
        values = [config.get(key) for key in ("platform_url", "project_id", "workflow_id")]
        if not all(isinstance(value, str) and value.strip() for value in values):
            raise ValueError("Configure platform_url, project_id and workflow_id")
        base_url, project_id, workflow_id = (value.strip() for value in values)
        token_file = args.token_file
        if token_file is None:
            directory = os.environ.get("CREDENTIALS_DIRECTORY")
            if not directory:
                raise ValueError("Provide a systemd credential or --token-file")
            token_file = Path(directory) / "loopforge-token"
        token = token_file.read_text(encoding="utf-8").strip()
        return run_once(platform_api(base_url, token), project_id, workflow_id)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Feishu intake timer: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
