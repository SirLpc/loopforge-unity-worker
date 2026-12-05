import unittest
from unittest.mock import Mock

from integrations.loopforge.feishu_intake_timer import run_once


PROJECT = "demo-project"
WORKFLOW = "demo-feishu-intake"
LIST_PATH = "/api/runs?projectId=demo-project"
WORKFLOW_PATH = "/api/workflows/demo-feishu-intake"
PUBLISHED = {"id": WORKFLOW, "projectId": PROJECT, "status": "published"}


class FeishuIntakeTimerTest(unittest.TestCase):
    def test_waits_for_the_started_collector(self):
        api = Mock(side_effect=[
            [{"id": "other", "workflowId": "another-workflow", "status": "running"}],
            PUBLISHED, {"id": "run-new", "workflowId": WORKFLOW},
            {"status": "running"},
            {"status": "succeeded", "nodes": {"intake": {"output": '{"发现":0,"分析":0}'}}},
        ])
        self.assertEqual(run_once(api, PROJECT, WORKFLOW, sleep=lambda _: None), 0)
        self.assertEqual([entry.args[0] for entry in api.call_args_list],
                         [LIST_PATH, WORKFLOW_PATH, "/api/runs", "/api/runs/run-new", "/api/runs/run-new"])
        args = api.call_args_list[2].args[1]
        self.assertEqual((args["projectId"], args["workflowId"], args["repositoryId"]), (PROJECT, WORKFLOW, ""))

    def test_skips_an_active_collector_including_a_pause_request(self):
        for status, pause in (("running", False), ("paused", False), ("succeeded", True)):
            with self.subTest(status=status, pause=pause):
                api = Mock(return_value=[{"id": "run-active", "workflowId": WORKFLOW,
                                          "status": status, "pauseRequested": pause}])
                self.assertEqual(run_once(api, PROJECT, WORKFLOW), 0)
                api.assert_called_once_with(LIST_PATH)

    def test_does_not_start_an_unpublished_or_other_project_workflow(self):
        for workflow in ({**PUBLISHED, "status": "draft"}, {**PUBLISHED, "projectId": "other"}):
            with self.subTest(workflow=workflow):
                api = Mock(side_effect=[[], workflow])
                with self.assertRaisesRegex(RuntimeError, "published workflow"):
                    run_once(api, PROJECT, WORKFLOW)
                self.assertEqual(api.call_count, 2)

    def test_does_not_resubmit_an_ambiguous_start(self):
        api = Mock(side_effect=[[], PUBLISHED, RuntimeError("POST transport failure")])
        with self.assertRaisesRegex(RuntimeError, "transport"):
            run_once(api, PROJECT, WORKFLOW)
        self.assertEqual(api.call_count, 3)

    def test_reports_a_failed_collector(self):
        api = Mock(side_effect=[[], PUBLISHED, {"id": "run-new", "workflowId": WORKFLOW}, {"status": "failed"}])
        with self.assertRaisesRegex(RuntimeError, "run-new.*failed"):
            run_once(api, PROJECT, WORKFLOW)
