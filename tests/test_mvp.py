import os
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from worker import create_app
from support import test_directory


TOKEN = "legacy-token-" + "x" * 32


class MVPTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(test_directory())
        self.project = root / "project"
        self.logs = root / "logs"
        (self.project / "ProjectSettings").mkdir(parents=True)
        (self.project / "ProjectSettings/ProjectVersion.txt").write_text(
            "m_EditorVersion: 2022.3.62f3\n"
        )
        (self.project / "Library").mkdir()
        self.env = {
            "UNITY_WORKER_TOKEN": TOKEN,
            "UNITY_EXE": sys.executable,
            "UNITY_PROJECT": str(self.project),
            "UNITY_WORKER_LOGS": str(self.logs),
        }
        self.headers = {"Authorization": f"Bearer {TOKEN}"}

    def test_authenticated_health_and_retired_smoke(self):
        with patch.dict(os.environ, self.env), TestClient(create_app()) as app:
            self.assertEqual(app.get("/health").status_code, 401)
            self.assertEqual(app.get("/health", headers=self.headers).json(), {
                "ok": True, "busy_or_blocked": False, "library_exists": True})
            job = str(uuid4())
            self.assertEqual(app.post("/jobs", headers=self.headers, json={"job_id": job}).status_code, 404)
            self.assertEqual(app.get(f"/jobs/{job}", headers=self.headers).status_code, 404)

    def test_preupgrade_marker_blocks_legacy_submission(self):
        self.logs.mkdir()
        (self.logs / "active.lock").write_text(str(uuid4()))
        with patch.dict(os.environ, self.env), TestClient(create_app()) as app:
            self.assertTrue(app.get("/health", headers=self.headers).json()["busy_or_blocked"])
            self.assertEqual(app.post("/jobs", headers=self.headers, json={"job_id": str(uuid4())}).status_code, 404)
            self.assertTrue((self.logs / "active.lock").exists())


if __name__ == "__main__":
    unittest.main()
