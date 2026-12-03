import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from development import DevelopmentWorker
from pool_scheduler import RequestConflict
from support import test_directory
from test_workflow import lite_request, lite_service
from worker_config import Settings


class RestartTests(unittest.TestCase):
    def test_restart_waits_for_active_job_and_refuses_new_work(self):
        with test_directory() as root:
            project = root / "project"
            project.mkdir()
            logs = root / "logs"
            logs.mkdir()
            finish = threading.Event()

            def prepare(_ctx):
                if not finish.wait(5):
                    raise RuntimeError("Test did not release the running job")
                return {}

            settings = Settings(project, logs, "unity", "2022.3.62f3", "test-token")
            worker = DevelopmentWorker(lite_service(settings))
            try:
                tasks = []
                for _ in range(2):
                    body = lite_request()
                    request_id = body.pop("request_id")
                    tasks.append(worker.create(request_id, body)["task_id"])
                with patch.object(worker, "stage_prepare", side_effect=prepare):
                    job = worker.action(tasks[0], "prepare", str(uuid4()), {})
                    thread, cancelled = worker.active[tasks[0]]
                    self.assertFalse(worker.shutdown_when_idle())
                    self.assertFalse(cancelled.is_set())
                    with self.assertRaises(RequestConflict):
                        worker.action(tasks[1], "prepare", str(uuid4()), {})
                    finish.set()
                    thread.join(5)
                self.assertTrue(worker.shutdown_when_idle())
                self.assertEqual(worker.job(job["job_id"])["status"], "succeeded")
            finally:
                finish.set()
                worker.close()
