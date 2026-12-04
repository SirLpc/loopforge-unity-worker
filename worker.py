"""HTTP entry point for Lite workflows, worker history and maintenance."""

import json
import secrets
import time
from contextlib import ExitStack, asynccontextmanager
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from artifacts import artifact_bytes, log_page, safe_child, task_directory
from development import DevelopmentWorker, RequestConflict, SlotNotFound, TaskNotFound
from integrations.loopforge.worker_client import lite_planning_profile
from process_runner import StageError, reserve_project
from worker_config import REMOTE_PATTERN, Settings, legacy_service, load_service_settings
from workflow_approval import ApprovalError, check_freshness, signature
from workspace_storage import CacheName


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000)]
Criterion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000)]
WorkflowRunId = Annotated[str, Field(pattern=r"^run-[A-Za-z0-9_-]{1,120}$")]
WorkflowProjectId = Annotated[str, Field(max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]
WorkflowId = Annotated[str, Field(max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]
Action = Literal["prepare", "implement", "compile", "test", "review", "fix", "run", "cancel", "release"]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CleanRequest(Body):
    cache: CacheName
    confirmed: Annotated[bool, Field(strict=True)]


class OperationRequest(Body):
    request_id: UUID


class StageRequest(OperationRequest):
    queue_wait_seconds: Annotated[int, Field(strict=True, ge=1, le=86400)] | None = None


class PlanningTaskRequest(OperationRequest):
    pool_id: str | None = Field(default=None, pattern=rf"^{REMOTE_PATTERN}$")
    workflow_run_id: WorkflowRunId
    workflow_mode: Literal["staged-feature"]
    workflow_project_id: WorkflowProjectId
    workflow_id: WorkflowId
    publish_checkpoints: Annotated[bool, Field(strict=True)]
    delivery_mode: Literal["direct-merge"]
    requirement: Text
    planning_profile: Literal["feature", "issue-fix"]

    @model_validator(mode="after")
    def require_lite_workflow(self):
        if (not self.publish_checkpoints or
                lite_planning_profile(self.workflow_project_id, self.workflow_id) != self.planning_profile):
            raise ValueError("Expected the project’s Lite workflow, matching profile and published checkpoints")
        return self


class PlanRequest(StageRequest):
    feedback: str = Field(default="", max_length=4000)


class AcceptPlanRequest(OperationRequest):
    slot_id: str = Field(pattern=rf"^{REMOTE_PATTERN}$")
    base_commit: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReworkRequest(OperationRequest):
    workflow_run_id: WorkflowRunId
    implementation_attempt: int = Field(strict=True, ge=1)
    feedback: str = Field(max_length=4000)


class WorkflowDeliveryRequest(OperationRequest):
    approval: dict


class ArchiveReleaseRequest(OperationRequest):
    project_id: WorkflowProjectId
    workflow_run_id: WorkflowRunId
    issued_at: int = Field(strict=True, ge=0, le=2**63 - 1)
    signature: str = Field(pattern=r"^[0-9a-f]{64}$")


class RecoveryRequest(OperationRequest):
    confirmed_stopped: Literal[True]
    note: Criterion


def create_app(settings=None, *, runner=None, agent=None):
    cfg = legacy_service(settings) if isinstance(settings, Settings) else settings or load_service_settings()

    def authorize(authorization: str = Header(default="")):
        header = authorization.encode()
        if secrets.compare_digest(header, ("Bearer " + cfg.legacy.token).encode()):
            return "worker"
        if cfg.legacy.approval_token and secrets.compare_digest(header, ("Bearer " + cfg.legacy.approval_token).encode()):
            return "operator"
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})

    def operator(role: str = Depends(authorize)):
        if role != "operator":
            raise HTTPException(403, "This operation requires the separate operator credential")

    @asynccontextmanager
    async def lifespan(app):
        with ExitStack() as locks:
            locks.enter_context(reserve_project(cfg.logs))
            unavailable = {}
            for slot in cfg.slots.values():
                try:
                    checkout = slot.settings.checkout
                    if not checkout.is_dir() or checkout.resolve(strict=True) != checkout:
                        unavailable[slot.id] = "workspace_missing"
                        continue
                    locks.enter_context(reserve_project(checkout))
                except (OSError, RuntimeError):
                    if cfg.implicit:
                        raise
                    unavailable[slot.id] = "workspace_locked"
            worker = DevelopmentWorker(cfg, runner, agent, unavailable=unavailable)
            app.state.worker = worker
            worker.start()
            try:
                yield
            finally:
                worker.close()

    app = FastAPI(title="Unity Worker", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan, dependencies=[Depends(authorize)])

    def worker():
        return app.state.worker

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc):
        return JSONResponse(status_code=422, content={"detail": "Invalid request fields or route parameters"})

    @app.exception_handler(RequestConflict)
    async def conflict(request: Request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(TaskNotFound)
    async def not_found(request: Request, exc):
        return JSONResponse(status_code=404, content={"detail": "Unknown task or job"})

    @app.exception_handler(SlotNotFound)
    async def slot_not_found(request: Request, exc):
        return JSONResponse(status_code=404, content={"detail": "Unknown slot"})

    def payload_for(body):
        payload = body.model_dump(mode="json", exclude={"request_id"})
        serialized = json.dumps(payload, ensure_ascii=False)
        if any(value in serialized for value in cfg.secrets):
            raise HTTPException(422, "Remove credentials from the request")
        return payload

    def artifact_path(task, name, kind=None):
        if not any(entry["name"] == name and (kind is None or entry["kind"] == kind)
                   for entry in task["artifacts"]):
            raise HTTPException(404, "Unknown artifact")
        try:
            return safe_child(task_directory(cfg.logs, task["task_id"]), name)
        except ValueError as error:
            raise HTTPException(404, "Unknown artifact") from error

    @app.get("/health")
    def health():
        return {"ok": True, "busy_or_blocked": worker().worker(legacy=True)["status"] != "idle",
                "library_exists": (cfg.legacy.project / "Library").is_dir()}

    @app.get("/api/v1/workers")
    def list_workers():
        return {"workers": [worker().worker()]}

    @app.get("/api/v1/pools")
    def list_pools():
        return {"pools": worker().pools()}

    @app.get("/api/v1/storage", dependencies=[Depends(operator)])
    def storage_overview():
        return worker().storage_overview()

    @app.get("/api/v1/storage/state", dependencies=[Depends(operator)])
    def storage_state():
        return worker().storage_measure()

    @app.get("/api/v1/storage/slots/{slot_id}", dependencies=[Depends(operator)])
    def storage_slot(slot_id: str, cache: CacheName | None = None):
        return worker().storage_measure(slot_id, cache)

    @app.post("/api/v1/storage/slots/{slot_id}/clean", dependencies=[Depends(operator)])
    def clean_storage(slot_id: str, body: CleanRequest, request: Request):
        if request.query_params:
            raise HTTPException(422, "Cache cleanup accepts only the confirmed request body")
        if not body.confirmed:
            raise HTTPException(422, "Confirm the cache cleanup")
        try:
            return worker().clean_storage(slot_id, body.cache)
        except StageError as error:
            return JSONResponse(status_code=409, content=worker().clean_output({"detail": str(error), **error.result}))

    @app.post("/api/v1/planning-tasks", status_code=202)
    def create_planning_task(request: PlanningTaskRequest):
        payload = payload_for(request)
        if payload["pool_id"] in (None, cfg.default_pool):
            del payload["pool_id"]
        try:
            return worker().create(str(request.request_id), payload)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/api/v1/workflow-tasks")
    def workflow_tasks(project_id: WorkflowProjectId):
        return {"tasks": worker().store.workflow_tasks(project_id)}

    @app.get("/api/v1/tasks/{task_id}")
    def get_task(task_id: UUID, include_rework: bool = False):
        task = worker().task(str(task_id), include_rework=include_rework)
        return {key: value for key, value in task.items() if key != "remote_identity"}

    @app.get("/api/v1/tasks/{task_id}/operations/{request_id}")
    def staged_operation(task_id: UUID, request_id: UUID):
        return worker().staged_operation(str(task_id), str(request_id))

    @app.get("/api/v1/jobs/{job_id}")
    def get_job(job_id: UUID):
        return worker().job(str(job_id))

    @app.get("/api/v1/tasks/{task_id}/artifacts")
    def list_artifacts(task_id: UUID):
        task = worker().task(str(task_id))
        return {"artifacts": [{**entry, "path": f"/api/v1/tasks/{task_id}/artifacts/{entry['name']}"}
                              for entry in task["artifacts"]]}

    @app.get("/api/v1/tasks/{task_id}/artifacts/{name}")
    def get_artifact(task_id: UUID, name: str):
        task = worker().task(str(task_id))
        path = artifact_path(task, name)
        entry = next(entry for entry in task["artifacts"] if entry["name"] == name)
        if worker().job(entry["job_id"])["status"] == "running":
            raise HTTPException(409, "Use the log cursor while the originating job is running")
        if not path.is_file():
            raise HTTPException(404, "The job did not create this artifact")
        return StreamingResponse(artifact_bytes(path, cfg.secrets), media_type="application/octet-stream",
                                 headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @app.get("/api/v1/tasks/{task_id}/logs")
    def get_logs(task_id: UUID, name: str | None = None, offset: int = Query(0, ge=0),
                 limit: int = Query(8192, ge=4, le=65_536)):
        task = worker().task(str(task_id))
        if task["task_type"] == "startup_smoke" and name in (None, f"{task_id}.log"):
            name = f"{task_id}.log"
            try:
                path = safe_child(cfg.logs, name)
            except ValueError as error:
                raise HTTPException(404, "Unknown log") from error
            live = worker().job(str(task_id))["status"] == "running"
            return {"name": name, **log_page(path, offset, limit, cfg.secrets, live=live)}
        if not name:
            names = [entry["name"] for entry in task["artifacts"] if entry["kind"] == "log"]
            name = next((candidate for candidate in reversed(names)
                         if artifact_path(task, candidate, "log").is_file()
                         and artifact_path(task, candidate, "log").stat().st_size), None)
            if not name:
                return {"name": None, "offset": offset, "next_offset": offset, "text": "", "eof": not task["lease"]}
        path = artifact_path(task, name, "log")
        entry = next(entry for entry in task["artifacts"] if entry["name"] == name)
        live = worker().job(entry["job_id"])["status"] == "running"
        return {"name": name, **log_page(path, offset, limit, cfg.secrets, live=live)}

    @app.post("/api/v1/tasks/{task_id}/recover", status_code=202, dependencies=[Depends(operator)])
    def recover(task_id: UUID, request: RecoveryRequest):
        return worker().action(str(task_id), "recover", str(request.request_id), payload_for(request))

    @app.post("/api/v1/tasks/{task_id}/workflow-deliver", status_code=202)
    def workflow_deliver(task_id: UUID, request: WorkflowDeliveryRequest, after_job: UUID | None = None):
        approval = payload_for(request)["approval"]
        try:
            return worker().workflow_deliver(str(task_id), str(request.request_id), approval, after_job=after_job)
        except ApprovalError as error:
            raise HTTPException(403, "Invalid or expired workflow approval") from error

    @app.post("/api/v1/tasks/{task_id}/plan", status_code=202)
    def plan(task_id: UUID, request: PlanRequest, after_job: UUID | None = None):
        return worker().action(str(task_id), "plan", str(request.request_id), payload_for(request), after_job=after_job)

    @app.post("/api/v1/tasks/{task_id}/accept-plan", status_code=202)
    def accept_plan(task_id: UUID, request: AcceptPlanRequest, after_job: UUID | None = None):
        return worker().action(str(task_id), "accept-plan", str(request.request_id), payload_for(request), after_job=after_job)

    @app.post("/api/v1/tasks/{task_id}/rework", status_code=202)
    def rework(task_id: UUID, request: ReworkRequest, after_job: UUID | None = None):
        return worker().action(str(task_id), "rework", str(request.request_id), payload_for(request), after_job=after_job)

    @app.post("/api/v1/tasks/{task_id}/release-{reason}", status_code=202)
    def archive_release(task_id: UUID, reason: Literal["deleted", "cancelled"], request: ArchiveReleaseRequest,
                        after_job: UUID):
        binding = {"project_id": request.project_id, "workflow_run_id": request.workflow_run_id}
        claims = {"action": f"release-{reason}", "task_id": str(task_id), "after_job": str(after_job),
                  "request_id": str(request.request_id), **binding}
        try:
            check_freshness({"issued_at": request.issued_at}, time.time())
            expected = signature(claims, request.issued_at, cfg.legacy.workflow_approval_key)
            if not secrets.compare_digest(request.signature, expected):
                raise ApprovalError("Invalid cleanup signature")
        except ApprovalError as error:
            raise HTTPException(403, "Invalid or expired archive release authorization") from error
        return worker().action(str(task_id), "release", str(request.request_id),
                               {f"{reason}_run": {**binding, "after_job": str(after_job)}}, after_job=after_job)

    @app.post("/api/v1/tasks/{task_id}/{action}", status_code=202)
    def operation(task_id: UUID, action: Action, request: StageRequest, after_job: UUID | None = None):
        payload = {}
        if request.queue_wait_seconds is not None:
            if action not in {"run", "prepare"}:
                raise HTTPException(422, "Queue wait is only allowed for run or prepare")
            payload["queue_wait_seconds"] = request.queue_wait_seconds
        return worker().action(str(task_id), action, str(request.request_id), payload, after_job=after_job)

    return app
