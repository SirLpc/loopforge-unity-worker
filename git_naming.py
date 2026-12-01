"""Unity Worker task references shared by the Worker and LoopForge relay."""

import re
from collections.abc import Callable
from unicodedata import category, normalize


LITE_GIT_NAMING_VERSION = 2
TASK_BRANCH_PREFIX = "ai/task-"
MAX_BRANCH_SLUG = 48
MAX_TASK_TITLE = 60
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


def task_git_metadata(task: dict) -> dict:
    if task.get("git_naming_version") == LITE_GIT_NAMING_VERSION:
        metadata = task.get("git_naming")
        return metadata if isinstance(metadata, dict) else {}
    return task.get("clarification") or {}


def matches_task_branch(task: dict) -> bool:
    task_id, branch = task.get("task_id"), task.get("task_branch")
    if not valid_task_branch(branch, task_id):
        return False
    legacy = legacy_task_branch(task_id)
    metadata = task_git_metadata(task)
    if task.get("git_naming_version") == LITE_GIT_NAMING_VERSION:
        return branch != legacy and branch == metadata.get("git_branch")
    return branch == metadata.get("git_branch", legacy)


def short_english_slug(requirement: str) -> str:
    heading = requirement.strip()
    if len(heading) <= MAX_BRANCH_SLUG and re.fullmatch(r"[a-zA-Z0-9]+(?:[ -]+[a-zA-Z0-9]+)*", heading):
        return re.sub(r"[ -]+", "-", heading.lower())
    return ""


def _clean_title(value: str, *, redact: Callable[[str], str] | None = None) -> str:
    if redact is not None and (redact(value) != value or "[redacted]" in value):
        return ""
    visible = "".join(char for char in value if char.isspace() or not category(char).startswith("C"))
    title = " ".join(visible.split()).strip(" #`*_~>-\u3000")
    if redact is not None and redact(title) != title:
        return ""
    title = title[:MAX_TASK_TITLE].rstrip()
    return title if any(char.isalnum() for char in title) else ""


def clean_git_subject(value: object, *, redact: Callable[[str], str]) -> str:
    return _clean_title(value, redact=redact) if isinstance(value, str) else ""


def task_git_names(task_id: str, requirement: str, title: str, slug: str,
                   *, redact: Callable[[str], str] = str) -> tuple[str, str]:
    title = _clean_title(title) or next(filter(None, map(_clean_title, requirement.splitlines())), "")
    title = _clean_title(redact(title))
    slug = slug.strip().lower()
    if not BRANCH_SLUG.fullmatch(slug) or redact(slug) != slug:
        from pypinyin import lazy_pinyin

        words = "-".join(lazy_pinyin(normalize("NFKD", title))).lower()
        slug = re.sub(r"[^a-z0-9]+", "-", words).strip("-")
    slug = slug[:MAX_BRANCH_SLUG].rstrip("-")
    if not slug or redact(slug) != slug:
        slug = "unity-change"
    return title or "Unity 任务", f"{TASK_BRANCH_PREFIX}{slug}-{task_id.replace('-', '')}"


def task_commit_message(task: dict, action: str, *, attempt: int | None = None,
                        subject: str | None = None) -> str | None:
    title = subject if subject is not None else task_git_metadata(task).get("git_title")
    if not title:
        return None
    message = f"{action}：{title}\n\nUnity-Task: {task['task_id']}"
    if attempt is not None:
        message += f"\nImplementation-Round: {attempt + 1}"
    return message
