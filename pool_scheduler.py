"""Assign resident Unity checkouts without holding locks around tool execution."""

import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

from process_runner import StageError
from task_store import is_lite_task, now


class RequestConflict(Exception):
    pass


class PoolScheduler:
    def __init__(self, worker, unavailable):
        self.worker = worker
        self.store = worker.store
        self.config = worker.cfg
        self.unavailable = unavailable
        self.inspect_restored_queue = True
        self.wake = threading.Event()
        self.editors = threading.Condition()
        self.thread = threading.Thread(target=self._serve, name="unity-workspace-scheduler", daemon=True)

    def start(self):
        self.thread.start()
        self.wake.set()

    def close(self):
        self.wake.set()
        if self.thread.ident is not None:
            self.thread.join()

    def _serve(self):
        while not self.worker.stopping:
            self.wake.wait(0.5)
            self.wake.clear()
            try:
                self.dispatch()
            except Exception:
                logging.getLogger(__name__).exception("Unity workspace dispatch failed")

    def slot_blocked(self, slot_id):
        return slot_id in self.unavailable or slot_id in self.worker.maintenance or (
            slot_id == self.config.legacy_slot and self.worker.marker.exists())

    def _available(self, db, pool):
        return [slot.id for slot in pool.slots if slot.enabled and not self.slot_blocked(slot.id)
                and self.store.slot_lease(db, slot.id) is None]

    @staticmethod
    def _assign(task, job, slot_id):
        timestamp = now()
        job.update(status="running", started_at=timestamp)
        if task["status"] == "queued":
            task.update(status="pending", failure_kind=None, error_message=None)
        task.update(slot_id=slot_id, job_id=job["job_id"], lease=True, cancel_requested=False,
                    started_at=task["started_at"] or timestamp, finished_at=None)

    def admit(self, db, task, job, queue_wait_seconds):
        pool = self.config.pools.get(task["pool_id"])
        if pool is None:
            raise RequestConflict("The task's workspace pool is no longer configured")
        available = self._available(db, pool)
        if available and not self.store.has_queued(db, pool.id):
            self._assign(task, job, available[0])
            return True
        if queue_wait_seconds is None:
            raise RequestConflict("Worker busy or requires recovery")
        queued_at = now()
        deadline = datetime.fromisoformat(queued_at) + timedelta(seconds=queue_wait_seconds)
        job.update(status="queued", queued_at=queued_at, queue_deadline_at=deadline.isoformat(timespec="milliseconds"),
                   started_at=None)
        task.update(status="queued", job_id=job["job_id"], finished_at=None, cancel_requested=False,
                    failure_kind=None, error_message=None)
        return False

    def dispatch(self):
        with self.worker.guard:
            if self.worker.stopping:
                return
            timestamp = now()
            with self.store.connect() as db:
                if not self.store.has_queued(db):
                    return
                if not self.inspect_restored_queue and not self.store.has_expired_queue_jobs(db, timestamp):
                    if not any(self.store.has_queued(db, pool.id) and self._available(db, pool)
                               for pool in self.config.pools.values()):
                        return

            launches = []
            with self.store.connect(write=True) as db:
                available = {}
                for job in self.store.queued_jobs(db):
                    task = self.store.task(db, job["task_id"])
                    state = None
                    if not is_lite_task(task):
                        state = dict(status="cancelled", failure_kind="workflow_retired",
                                     error_message="This workflow has retired", finished_at=timestamp)
                    elif job["queue_deadline_at"] <= timestamp:
                        state = dict(status="failed", failure_kind="queue_timeout",
                                     error_message="The job expired while waiting for a Unity workspace", finished_at=timestamp)
                    else:
                        pool = self.config.pools.get(task["pool_id"])
                        if pool is None:
                            continue
                        if pool.id not in available:
                            available[pool.id] = iter(self._available(db, pool))
                        slot = next(available[pool.id], None)
                        if slot is None:
                            continue
                        self._assign(task, job, slot)
                        launches.append(job)
                    if state is not None:
                        task.update(state)
                        job.update(state)
                    self.store.save_task(db, task)
                    self.store.save_job(db, job)
            self.inspect_restored_queue = False
            for job in launches:
                self.worker.spawn(job, {})

    @contextmanager
    def unity_permit(self, ctx):
        job_id = ctx.job["job_id"]
        with self.editors:
            while True:
                ctx.check_cancelled()
                with self.store.connect(write=True) as db:
                    limit = self.config.max_parallel_unity - int(self.worker.marker.exists())
                    if limit > 0 and self.store.take_unity_permit(db, job_id, limit):
                        break
                self.editors.wait(0.25)
        unverified = False
        try:
            yield
        except StageError as error:
            unverified = error.kind == "recovery_required"
            raise
        except Exception as error:
            unverified = True
            raise StageError("recovery_required", "Could not verify Unity process exit") from error
        finally:
            if not unverified:
                try:
                    with self.store.connect(write=True) as db:
                        self.store.give_back_unity_permit(db, job_id)
                except Exception as error:
                    raise StageError("recovery_required", "Could not record release of the Unity permit") from error
                self.wake_editors()

    def wake_editors(self):
        with self.editors:
            self.editors.notify_all()

    def pool_status(self, db, pool):
        slots = []
        for slot in pool.slots:
            task = self.store.slot_lease(db, slot.id)
            if (task and task["status"] == "recovery_required") or (
                    slot.id == self.config.legacy_slot and self.worker.marker.exists()):
                status = "recovery_required"
            elif slot.id in self.unavailable or slot.id in self.worker.maintenance:
                status = "unavailable"
            elif task:
                status = "leased"
            elif not slot.enabled:
                status = "draining"
            else:
                status = "idle"
            slots.append({"id": slot.id, "status": status, "enabled": slot.enabled,
                          "task_id": task["task_id"] if task else None,
                          "current_stage": task["current_stage"] if task else None})
        return {"id": pool.id, "direct_merge": pool.direct_merge, "base_branch": pool.policy.base_branch,
                "remote_identity": pool.remote_identity, "queued_count": self.store.queued_count(db, pool.id), "slots": slots}
