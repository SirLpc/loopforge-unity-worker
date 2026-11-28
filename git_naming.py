"""Unity Worker task references shared by the Worker and LoopForge relay."""

import re


TASK_BRANCH_PREFIX = "ai/task-"
MAX_BRANCH_SLUG = 48
BRANCH_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
TASK_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def legacy_task_branch(task_id: str) -> str:
    return TASK_BRANCH_PREFIX + task_id.replace("-", "")


def valid_task_branch(branch: object, task_id: object) -> bool:
    if not isinstance(task_id, str) or not TASK_UUID.fullmatch(task_id) or not isinstance(branch, str):
        return False
    if branch == legacy_task_branch(task_id):
        return True
    name, separator, suffix = branch.removeprefix(TASK_BRANCH_PREFIX).rpartition("-")
    return (branch.startswith(TASK_BRANCH_PREFIX) and separator == "-" and suffix == task_id.replace("-", "")
            and len(name) <= MAX_BRANCH_SLUG and BRANCH_SLUG.fullmatch(name) is not None)
