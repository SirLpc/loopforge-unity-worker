import unittest

import git_naming


TASK_ID = "11111111-1111-1111-1111-111111111111"
SUFFIX = "1" * 32


class GitNamingTests(unittest.TestCase):
    def test_model_title_and_slug_are_used_with_the_full_task_id(self):
        title, branch = git_naming.task_git_names(TASK_ID, "Different text", "修复暂停菜单焦点", "Fix-Pause-Menu-Focus")
        self.assertEqual(title, "修复暂停菜单焦点")
        self.assertEqual(branch, f"ai/task-fix-pause-menu-focus-{SUFFIX}")
        _, other = git_naming.task_git_names("22222222-2222-2222-2222-222222222222", "", title, "fix-pause-menu-focus")
        self.assertEqual(other, "ai/task-fix-pause-menu-focus-" + "2" * 32)

    def test_missing_or_unusable_summary_falls_back_to_title_pinyin(self):
        title, branch = git_naming.task_git_names(TASK_ID, "## 修复暂停菜单\n附加信息", "", "../../unsafe")
        self.assertEqual(title, "修复暂停菜单")
        self.assertEqual(branch, f"ai/task-xiu-fu-zan-ting-cai-dan-{SUFFIX}")
        self.assertEqual(git_naming.task_git_names(TASK_ID, "🕹", "", "")[1], f"ai/task-unity-change-{SUFFIX}")

    def test_title_is_single_line_and_slug_and_title_are_bounded(self):
        title, branch = git_naming.task_git_names(TASK_ID, "", "```\n修复\x00\u202e\t菜单 " + "字" * 80, "s" * 100)
        self.assertEqual(title, "修复 菜单 " + "字" * 54)
        self.assertEqual(branch, f"ai/task-{'s' * 48}-{SUFFIX}")

    def test_lite_branch_requires_the_exact_persisted_ref_for_the_task(self):
        branch = f"ai/task-fix-menu-focus-{SUFFIX}"
        task = {"task_id": TASK_ID, "task_branch": branch, "git_naming_version": 2,
                "git_naming": {"git_title": "修复菜单焦点", "git_branch": branch}}
        self.assertTrue(git_naming.matches_task_branch(task))
        for wrong in (f"ai/task-update-panel-{SUFFIX}", "ai/task-fix-menu-focus-" + "2" * 32,
                      f"ai/task-{SUFFIX}"):
            with self.subTest(branch=wrong):
                self.assertFalse(git_naming.matches_task_branch({**task, "task_branch": wrong}))
        self.assertFalse(git_naming.matches_task_branch({**task, "git_naming": {},
                                                        "task_branch": f"ai/task-{SUFFIX}"}))
