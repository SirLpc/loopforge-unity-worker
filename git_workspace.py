"""Operate on a single resident Git checkout. Preserve unknown work and caches."""

import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import file_digest, sha256
from pathlib import Path, PurePosixPath
from shutil import copy2, copyfile, copymode, rmtree
from tempfile import TemporaryDirectory
from threading import Event
from urllib.parse import urlsplit
from uuid import uuid4

from artifacts import SECRET_PATTERN, safe_child
from git_naming import matches_task_branch
from process_runner import StageError
from unity_executor import assert_unity_closed, clear_exited_batch_lock
from worker_config import PROJECT_VERSION, system_env


CACHES = {"library", "temp", "logs", "obj", "usersettings", ".vs", ".idea", "memorycaptures"}
OUTPUTS = {"build", "builds", "artifacts", "testresults", "recordings"}
PROTECTED = {"main", "master", "develop", "development", "trunk"}
UTF8_COMMIT = ("-c", "i18n.commitEncoding=UTF-8")
GIT_CONTROLS = {".git", ".gitmodules", ".lfsconfig", ".gitattributes"}
SENSITIVE_DIRS = {".ssh", ".aws", ".gnupg", ".codex", ".azure", "secrets"}
SECRET_SUFFIXES = {".pem", ".key", ".pfx", ".p12", ".jks", ".keystore", ".kdbx"}
BUILD_SUFFIXES = {".apk", ".aab", ".ipa", ".exe", ".appx", ".msix"}
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
GUID_LINE = "^guid: [a-fA-F0-9]{32}[ \t]*\r?$"
GUID = re.compile(GUID_LINE.encode("ascii"), re.M)
GUID_FIELD = re.compile(rb"^guid[ \t]*:([^\r\n]*)", re.I | re.M)
GUID_VALUE = re.compile(rb"[a-f0-9]{32}", re.I)
ASSET_CONTAINER_SUFFIXES = {".androidlib", ".androidpack", ".bundle", ".framework", ".plugin"}
RAW_ART_SUFFIXES = {".png", ".jpg", ".jpeg", ".tga", ".bmp", ".tif", ".tiff", ".psd", ".psb", ".exr", ".hdr",
                    ".fbx", ".obj", ".wav", ".ogg", ".mp3"}


def task_checkout(task) -> str:
    return task.get("working_commit") or task["base_commit"]


def baseline_meta_error(commit, path, reason):
    return StageError("baseline_asset_metadata", f"Cannot repair Unity metadata for {path} ({reason})",
                      result={"base_commit": commit, "meta_path": path, "reason": reason})


def has_hidden_index_entries(path):
    with path.open("rb") as stream:
        pending = b""
        while data := stream.read(1024 * 1024):
            rows = (pending + data).split(b"\0")
            pending = rows.pop()
            if any(row[:1] == b"S" or row[:1].islower() for row in rows):
                return True
    return False


def outside_cache(path: Path, target: Path) -> Path:
    """Resolve existing ancestors strictly, including for stores that Git has not created yet."""
    path = Path(os.path.normpath(path))
    if not path.is_absolute():
        raise StageError("unsafe_cache", "Could not determine the Git storage location")
    for ancestor in (path, *path.parents):
        try:
            ancestor.lstat()
        except FileNotFoundError:
            continue
        existing = ancestor.resolve(strict=True)
        # Windows drive, UNC and extended-length aliases can spell the same directory differently.
        if any(parent.samefile(target) for parent in (existing, *existing.parents)) or (
                ancestor == path and any(parent.samefile(existing) for parent in target.parents)):
            raise StageError("unsafe_cache", "The cache overlaps Git or Git LFS storage")
        return existing / path.relative_to(ancestor)
    raise StageError("unsafe_cache", "Could not determine the Git storage location")


@dataclass(frozen=True)
class IndexEntry:
    path: str
    mode: str
    blob: str
    stage: int


@dataclass(frozen=True)
class Snapshot:
    tree: str
    changes: list


@dataclass(frozen=True)
class BaselineMetaRepair:
    restored: list[str]
    to_import: list[str]


class GitWorkspace:
    def __init__(self, settings):
        self.cfg = settings
        self.project = settings.project
        self.root = getattr(settings, "git_root", None) or self.project
        self.unity_prefix = PurePosixPath(self.project.relative_to(self.root).as_posix())
        self.asset_prefix = self.unity_prefix / "Assets"
        self.allowed_tracked_outputs = getattr(settings, "allowed_tracked_outputs", ())
        self.ignored_cache_paths = tuple(PurePosixPath(path.lower())
                                         for path in getattr(settings, "ignored_cache_paths", ()))

    def git(self, ctx, *args, allowed=(0,), data=None, index=None, limit=8_000_000, read=None, reflog_action=None,
            lfs_smudge=False):
        env = {
            **system_env(), "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
            "GIT_LFS_SKIP_SMUDGE": "0" if lfs_smudge else "1", "GIT_LITERAL_PATHSPECS": "0",
        }
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        if reflog_action:
            env["GIT_REFLOG_ACTION"] = reflog_action
        # Git LFS may install hooks. Keep them outside the checkout and isolate
        # each command from hooks installed by earlier calls.
        with TemporaryDirectory(prefix="git-hooks-", dir=ctx.directory) as hooks:
            result = ctx.run(
                [self.cfg.git_exe, "-c", f"core.hooksPath={Path(hooks).as_posix()}", "-c", "core.fsmonitor=false",
                 "-c", "core.ignoreStat=false", "-c", "protocol.ext.allow=never", *args],
                "git", cwd=self.root, env=env, data=data, timeout=self.cfg.git_timeout, max_output=limit,
            )
        try:
            if result.exit_code not in allowed:
                with result.stderr.open("rb") as error:
                    tail = error.read(4096).decode("utf-8", errors="replace").strip()
                tail = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", tail, flags=re.I)
                for secret in self.cfg.secrets:
                    tail = tail.replace(secret, "[redacted]")
                raise StageError("git_failed", f"Git {args[0]} failed: {tail}", result.exit_code)
            if limit is not None and result.stdout.stat().st_size > limit:
                raise StageError("output_limit", "Git output exceeds the configured limit")
            return result.exit_code, read(result.stdout) if read else result.stdout.read_bytes()
        finally:
            result.stdout.unlink(missing_ok=True)
            result.stderr.unlink(missing_ok=True)

    def text(self, ctx, *args, **kwargs):
        return self.git(ctx, *args, **kwargs)[1].decode("utf-8", errors="strict").strip()

    def validate_checkout_identity(self, ctx):
        root = self.text(ctx, "rev-parse", "--show-toplevel")
        if type(self.root)(root).resolve() != self.root:
            raise StageError("invalid_repository", "Configured git_root must be the Git checkout root")
        git_dir = self.text(ctx, "rev-parse", "--absolute-git-dir")
        if type(self.root)(git_dir).resolve() != self.root / ".git":
            raise StageError("invalid_repository", "Use a standalone Git checkout with its own .git directory")

    def assert_disposable_cache(self, ctx, target: Path) -> None:
        self.validate(ctx)
        for parent in target.parents:
            if parent == self.root:
                break
            try:
                (parent / ".git").lstat()
            except FileNotFoundError:
                continue
            raise StageError("unsafe_cache", "A repository inside the checkout owns this cache")
        owner = self.text(ctx, "-C", str(target), "rev-parse", "--show-toplevel")
        if Path(owner).resolve(strict=True) != self.root:
            raise StageError("unsafe_cache", "The cache is outside the configured Git worktree")
        self.assert_storage_outside_cache(ctx, target)
        relative = target.relative_to(self.root).as_posix()
        cache = Path(relative)

        def contains_tracked_path(output):
            with output.open("rb") as stream:
                pending = b""
                while chunk := stream.read(1024 * 1024):
                    rows = (pending + chunk).split(b"\0")
                    pending = rows.pop()
                    for row in rows:
                        path = Path(os.fsdecode(row))
                        if path.is_relative_to(cache) or cache.is_relative_to(path):
                            return True
                if pending:
                    raise StageError("unsafe_cache", "Incomplete Git path listing")
            return False

        for command in (("ls-files", "--cached", "-z"), ("ls-tree", "-r", "--name-only", "-z", "HEAD")):
            if self.git(ctx, *command, limit=None, read=contains_tracked_path)[1]:
                raise StageError("unsafe_cache", "The Git index or HEAD tracks a path overlapping this cache")
        ignored, _ = self.git(ctx, "check-ignore", "--quiet", "--no-index", "--", relative, allowed=(0, 1))
        if ignored or self.git(ctx, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z",
                               "--", relative)[1]:
            raise StageError("unsafe_cache", "The cache contains a path that Git does not ignore")

    def assert_storage_outside_cache(self, ctx, target):
        git_dir = self.root / ".git"
        common = self.text(ctx, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if Path(common).resolve(strict=True) != git_dir:
            raise StageError("unsafe_cache", "Cache cleanup requires a standalone Git directory")
        _, raw = self.git(ctx, "config", "--null", "--get", "lfs.storage", allowed=(0, 1))
        configured = Path(os.fsdecode(raw.removesuffix(b"\0") or b"lfs"))
        if configured.anchor and not configured.is_absolute():
            raise StageError("unsafe_cache", "Could not determine the Git LFS storage location")
        lfs = outside_cache(git_dir / configured, target)
        outside_cache(lfs / "objects", target)

        pending = [git_dir / "objects"]
        seen = set()
        while pending:
            objects = outside_cache(pending.pop(), target)
            if objects in seen:
                continue
            seen.add(objects)
            alternate_file = outside_cache(objects / "info/alternates", target)
            try:
                with alternate_file.open("rb") as stream:
                    for raw_path in stream:
                        value = raw_path.removesuffix(b"\n")
                        if not value or value.startswith(b"#"):
                            continue
                        if value.startswith(b'"'):
                            raise StageError("unsafe_cache", "Could not verify a quoted Git alternate object path")
                        pending.append(objects / os.fsdecode(value))
            except FileNotFoundError:
                continue

    def validate(self, ctx, *, allow_merge=False):
        assert_unity_closed(self.project)
        self.validate_checkout_identity(ctx)
        for path in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
                     "sequencer", "BISECT_START", "index.lock", "shallow.lock", "config.lock"):
            if not (allow_merge and path == "MERGE_HEAD") and (self.root / ".git" / path).exists():
                raise StageError("dirty_workspace", f"Unfinished Git operation ({path}). Resolve it manually.")
        if self.text(ctx, "config", "--bool", "--get", "core.sparseCheckout", allowed=(0, 1)) == "true":
            raise StageError("unsupported", "Sparse checkout is not supported for a resident Unity project")
        _, hidden = self.git(ctx, "ls-files", "-v", "-z", limit=None, read=has_hidden_index_entries)
        if hidden:
            raise StageError("dirty_workspace", "Git index has assume-unchanged or skip-worktree entries. Inspect them manually.")

    def status(self, ctx):
        raw = self.git(ctx, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
                       "--ignored=matching", "--ignore-submodules=none")[1]
        rows = []
        for entry in raw.split(b"\0"):
            if not entry:
                continue
            state, path = entry[:2].decode("ascii"), entry[3:].decode("utf-8")
            if state == "!!" and self.cache(path):
                continue
            rows.append((state, path))
        return rows

    def scoped_parts(self, path):
        value = PurePosixPath(path.lower())
        yield value.parts
        prefix = PurePosixPath(self.unity_prefix.as_posix().lower())
        if prefix.parts and value.is_relative_to(prefix):
            yield value.relative_to(prefix).parts

    def cache(self, path):
        if any(PurePosixPath(path.lower()).is_relative_to(cache) for cache in self.ignored_cache_paths):
            return True
        return any(parts and (parts[0] in CACHES or
                             (len(parts) == 1 and parts[0].endswith((".sln", ".slnx", ".csproj", ".user"))))
                   for parts in self.scoped_parts(path))

    def output(self, path):
        return any(parts and parts[0] in OUTPUTS for parts in self.scoped_parts(path))

    def clean(self, ctx):
        self.validate(ctx)
        self.assert_clean(ctx)

    def archive_task_changes(self, ctx, reason):
        self.validate(ctx)
        self.assert_submodules_clean(ctx)
        rows = self.status(ctx)
        if not rows:
            return None

        task = ctx.task
        if not (task.get("task_branch") and task.get("base_commit")):
            raise StageError("workspace_changed", "No recorded task branch and baseline for archiving")
        checkout = task_checkout(task)
        self.checkout_is(ctx, task, checkout)
        for state, path in rows:
            self.check_path(path)
            if state in {"!!", "AA", "DD"} or "U" in state or (self.root / path).is_dir():
                raise StageError("dirty_workspace", "Ignored files, conflicts or nested repositories require manual archiving")

        paths = b"".join(path.encode("utf-8") + b"\0" for _, path in rows)
        _, attributes = self.git(ctx, "check-attr", "-z", "--stdin", "filter", "ident",
                                 "working-tree-encoding", data=paths)
        entries = attributes.split(b"\0")
        filtered = [path.decode("utf-8") for path, value in zip(entries[::3], entries[2::3])
                    if value not in {b"unspecified", b"unset"}]
        if filtered:
            raise StageError("dirty_workspace", "Git filters or working-tree conversions require manual archiving",
                             result={"dirty_paths": list(dict.fromkeys(filtered))[:30]})

        ref = f"refs/unity-worker/stashes/{task['task_id']}"
        if self.text(ctx, "rev-parse", "--verify", "--quiet", ref, allowed=(0, 1)):
            raise StageError("workspace_changed", "A stash is already archived for this task", result={"stash_ref": ref})

        stash_args = ("rev-parse", "--verify", "--quiet", "refs/stash")
        previous = self.text(ctx, *stash_args, allowed=(0, 1))
        message = f"Unity Worker {reason} LOOP {task['workflow_run_id']} task {task['task_id']}"
        self.git(ctx, "-c", "user.name=Unity Worker", "-c", "user.email=unity-worker@localhost",
                 "stash", "push", "--include-untracked", "--message", message)
        commit = self.text(ctx, *stash_args, allowed=(0, 1))
        if not commit or commit == previous or self.text(ctx, "rev-parse", commit + "^1") != checkout:
            raise StageError("workspace_changed", "Could not verify the stash for the LOOP")
        if not self.text(ctx, "show", "-s", "--format=%s", commit).endswith(": " + message):
            raise StageError("workspace_changed", "The Git stash changed during archiving")
        self.git(ctx, "update-ref", ref, commit, "")
        self.checkout_is(ctx, task, checkout)
        self.assert_clean(ctx)
        return {"ref": ref, "commit": commit}

    def assert_clean(self, ctx):
        rows = self.status(ctx)
        if rows:
            raise StageError("dirty_workspace",
                             "Workspace contains local changes. Save or archive them before proceeding.",
                             result={"dirty_paths": [path for _, path in rows[:30]]})
        self.assert_submodules_clean(ctx)

    def assert_submodules_clean(self, ctx, *, ignore_submodule_heads=False):
        if not (self.root / ".gitmodules").is_file():
            return
        scopes = ("submodule", "foreach", "--quiet", "--recursive")
        submodules = "all" if ignore_submodule_heads else "none"
        check_index = (
            'git diff-index --cached --quiet --ignore-submodules=none HEAD -- '
            '|| { printf "staged changes"; exit 0; }; '
        ) if ignore_submodule_heads else ""
        status = (
            'for marker in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-merge rebase-apply sequencer BISECT_START index.lock; '
            'do if test -e "$(git rev-parse --git-path "$marker")"; then printf "operation in progress"; exit 0; fi; done; '
            f"{check_index}"
            "git -c core.fsmonitor=false -c core.ignoreStat=false status --porcelain=v1 -z "
            f"--no-renames --untracked-files=all --ignored=matching --ignore-submodules={submodules}"
        )
        _, changes = self.git(ctx, *scopes, status)
        _, hidden = self.git(ctx, *scopes, "git ls-files -v -z", limit=None, read=has_hidden_index_entries)
        if changes or hidden:
            raise StageError("dirty_workspace", "An initialized submodule has local files, index flags or an unfinished operation.")

    def assert_hydration_scope(self, ctx, previous_commit, expected_modules):
        rows = self.status(ctx)
        self.assert_submodules_clean(ctx, ignore_submodule_heads=True)
        moving = self._moving_submodules(ctx, previous_commit) if (self.root / ".gitmodules").is_file() else {}
        moving_roots = set(moving.values())
        dirty = [path for state, path in rows if state != " M" or path not in moving_roots]
        if dirty:
            raise StageError("dirty_workspace", "The checkout has local changes before hydration",
                             result={"dirty_paths": dirty[:30]})
        if moving:
            actual_modules = self.module_fingerprints(ctx, moving=moving)
            relevant_modules = {name: digest for name, digest in expected_modules.items()
                                if any(PurePosixPath(name).is_relative_to(parent) for parent in moving)}
            if not set(map(str, moving)).issubset(actual_modules) or actual_modules != relevant_modules:
                raise StageError("dirty_workspace", "A moving submodule differs from its recorded worktree bytes",
                                 result={"dirty_paths": sorted(str(path) for path in moving)[:30]})

    def _moving_submodules(self, ctx, previous_commit):
        _, output = self.git(
            ctx, "submodule", "foreach", "--quiet", "--recursive",
            'actual=$(git rev-parse HEAD) && printf "%s\\000%s\\000%s\\000" "$displaypath" "$sha1" "$actual"',
        )
        paths = output.decode("utf-8").split("\0")
        checkout_links = {PurePosixPath(): self._gitlinks(ctx, self.root, previous_commit)}
        roots = {}
        moving = {}
        for raw_path, expected, actual in zip(paths[0:-1:3], paths[1::3], paths[2::3]):
            path = PurePosixPath(raw_path)
            parent = next(parent for parent in path.parents if parent in checkout_links)
            previous = checkout_links[parent].get(path.relative_to(parent).as_posix())
            roots[path] = roots.get(parent, raw_path)
            if actual != expected:
                if actual != previous:
                    raise StageError("dirty_workspace", "A submodule checkout changed outside the recorded checkout operation",
                                     result={"dirty_paths": [raw_path]})
                moving[path] = roots[path]
            checkout_links[path] = self._gitlinks(ctx, self.root / raw_path, previous) if previous else {}
        return moving

    def _gitlinks(self, ctx, checkout, revision):
        _, output = self.git(ctx, "-C", str(checkout), "ls-tree", "-r", "-z", revision, limit=None)
        links = {}
        for raw in output.split(b"\0"):
            if raw.startswith(b"160000 commit "):
                entry, path = raw.decode("utf-8").split("\t", 1)
                links[path] = entry.rsplit(" ", 1)[1]
        return links

    def index_entries(self, ctx):
        output = self.git(ctx, "ls-files", "--stage", "-z", limit=None)[1]
        return tuple(self._parse_index_entries(output))

    @staticmethod
    def _parse_index_entries(output):
        for row in output.decode("utf-8").split("\0"):
            if row:
                header, path = row.split("\t", 1)
                mode, blob, stage = header.split()
                yield IndexEntry(path, mode, blob, int(stage))

    def _submodule_indexes(self, ctx):
        if not (self.root / ".gitmodules").is_file():
            return
        _, output = self.git(
            ctx, "submodule", "foreach", "--quiet", "--recursive",
            'printf "%s\\000" "$displaypath" && git ls-files --stage -z && printf "\\000"',
            limit=None,
        )
        for module in output.split(b"\0\0"):
            if module:
                directory, _, index = module.partition(b"\0")
                yield directory.decode("utf-8"), self._parse_index_entries(index)

    def module_fingerprints(self, ctx, *, moving=None):
        hashes = {}
        for directory, entries in self._submodule_indexes(ctx):
            path = PurePosixPath(directory)
            if moving is not None and not any(path.is_relative_to(parent) for parent in moving):
                continue
            digest = sha256()
            for name, fingerprint in self._tracked_fingerprints(entries, prefix=directory + "/", error_kind="dirty_workspace"):
                digest.update(name.encode("utf-8") + b"\0" + fingerprint)
            hashes[directory] = digest.hexdigest()
        return hashes

    def worktree_fingerprints(self, ctx, entries):
        fingerprints = list(self._tracked_fingerprints(entries))
        for directory, index in self._submodule_indexes(ctx):
            fingerprints.extend(self._tracked_fingerprints(index, prefix=directory + "/"))
        return tuple(fingerprints)

    def _tracked_fingerprints(self, entries, *, prefix="", error_kind="merge_resolution_scope"):
        paths = (prefix + entry.path for entry in entries if entry.stage == 0 and entry.mode != "160000")
        checked_directories = set()
        for path in paths:
            local = self.root / path
            try:
                if local.parent not in checked_directories:
                    if local.parent.resolve(strict=True) != local.parent:
                        raise OSError("linked directory")
                    checked_directories.add(local.parent)
                mode = local.lstat().st_mode
                if stat.S_ISLNK(mode):
                    digest = b"L" + sha256(os.fsencode(os.readlink(local))).digest()
                elif stat.S_ISREG(mode):
                    with local.open("rb") as stream:
                        digest = b"F" + file_digest(stream, "sha256").digest()
                else:
                    raise OSError("unsupported tracked file type")
            except (OSError, RuntimeError) as error:
                raise StageError(error_kind, "Cannot verify a tracked checkout file",
                                 result={"dirty_paths": [path]}) from error
            yield path, digest

    def assert_safe_tree(self, ctx, revision):
        for path in getattr(self.cfg, "ignored_cache_paths", ()):
            if self.git(ctx, "--literal-pathspecs", "ls-tree", "-r", "-z", revision, "--", path)[1]:
                raise StageError("invalid_repository", "The Git tree tracks a configured dependency cache")
        for prefix in dict.fromkeys((PurePosixPath(), self.unity_prefix)):
            tree = f"{revision}:{prefix.as_posix()}" if prefix.parts else revision
            names = self.git(ctx, "ls-tree", "--name-only", "-z", tree)[1].decode("utf-8").split("\0")
            for name in names:
                path = (prefix / name).as_posix()
                if not name or not (self.cache(path) or self.output(path)):
                    continue
                tracked = self.git(ctx, "ls-tree", "-r", "-z", revision, "--", path)[1].decode("utf-8")
                for entry in tracked.rstrip("\0").split("\0"):
                    mode, _, tracked_path = entry.partition("\t")
                    if tracked_path not in self.allowed_tracked_outputs or not mode.startswith(("100644 ", "100755 ")):
                        raise StageError("invalid_repository", "The Git tree tracks a cache or build directory")

    def remote_identity(self, ctx):
        identity, _ = self.remote_binding(ctx)
        return identity

    def remote_binding(self, ctx):
        remote = self.cfg.git_remote
        urls = [self.text(ctx, "remote", "get-url", *options, "--all", "--", remote).splitlines()
                for options in ((), ("--push",))]
        if any(len(items) != 1 for items in urls):
            raise StageError("unsupported", "Configure one fetch URL and one push URL for the Worker remote")
        for (url,) in urls:
            if re.match(r"https?://", url, re.I):
                parsed = urlsplit(url)
                if parsed.username or parsed.password or parsed.query or parsed.fragment:
                    raise StageError("credentials", "Use a Git credential helper instead of credentials in the remote URL")
            if "::" in url and "://" not in url:
                raise StageError("unsupported", "Custom Git remote helpers are unsupported")
        identity = sha256("\0".join(items[0] for items in urls).encode()).hexdigest()
        return identity, urls[1][0]

    def remote_task_tip(self, ctx, task):
        identity, push_url = self.remote_binding(ctx)
        if identity != task["remote_identity"]:
            raise StageError("push_conflict", "Configured push target changed after preparation")
        ref = "refs/heads/" + task["task_branch"]
        line = self.text(ctx, "ls-remote", "--refs", "--", push_url, ref)
        if not line:
            return None
        commit, _, branch = line.partition("\t")
        if branch != ref or not SHA.fullmatch(commit):
            raise StageError("push_conflict", "Push target returned an unexpected task reference")
        return commit

    def tree_entries(self, ctx, commit, *paths, options=()):
        _, raw = self.git(ctx, "--literal-pathspecs", "ls-tree", *options, "-z", commit, "--", *paths, limit=None)
        entries = {}
        for row in raw.decode("utf-8").split("\0")[:-1]:
            entry, path = row.split("\t", 1)
            mode, _, oid = entry.split()
            entries[path] = (mode, oid)
        return entries

    def _baseline_asset_metadata(self, ctx, commit):
        asset_root = self.asset_prefix.as_posix()
        entries = self.tree_entries(ctx, commit, asset_root, options=("-r", "-t"))
        files, directories = set(), set()
        for path, (mode, _) in entries.items():
            if not path.startswith(asset_root + "/"):
                continue
            if mode in {"100644", "100755"}:
                files.add(path)
            elif mode in {"040000", "160000"}:
                directories.add(path)

        containers = {path for path in directories if PurePosixPath(path).suffix.lower() in ASSET_CONTAINER_SUFFIXES}
        missing = []
        paired = set()
        for path in sorted(files | directories):
            meta = path + ".meta"
            if path.endswith(".meta"):
                continue
            asset = PurePosixPath(path)
            relative = asset.relative_to(self.asset_prefix)
            if any(part.startswith(".") or part.endswith("~") or part.lower() == "cvs" for part in relative.parts):
                continue
            if path in files and asset.suffix.lower() == ".tmp":
                continue
            if any(parent.as_posix() in containers for parent in asset.parents):
                continue
            if meta in files:
                paired.add(meta)
            else:
                missing.append(meta)

        invalid = []
        if paired:
            # Read the fetched blobs before checkout, without opening Unity or running Git per asset.
            _, raw = self.git(ctx, "grep", "-L", "-z", "-a", "--no-textconv", "-E", GUID_LINE,
                              commit, "--", f":(glob){asset_root}/**/*.meta", allowed=(0, 1), limit=None)
            without_guid = {row.decode("utf-8").split(":", 1)[1] for row in raw.split(b"\0") if row}
            invalid = sorted(paired & without_guid)

        return entries, missing, invalid

    def assert_baseline_asset_meta(self, ctx, commit):
        _, missing, invalid = self._baseline_asset_metadata(ctx, commit)
        if missing or invalid:
            result = {"base_commit": commit}
            if missing:
                result.update(missing_meta_paths=missing[:30], missing_meta_count=len(missing))
            if invalid:
                result.update(invalid_meta_paths=invalid[:30], invalid_meta_count=len(invalid))
                message = (f"Unity Git baseline {commit} has {len(invalid)} .meta file(s) with an invalid GUID "
                           f"(expected 32 hexadecimal characters), including {invalid[0]}. "
                           "Commit the corrected metadata, then start a new task.")
            else:
                message = "Missing .meta files in the Unity Git baseline. Commit the missing files, then start a new task."
            raise StageError("baseline_asset_metadata", message, result=result)

    def _raw_art_additions(self, ctx, commit):
        parent = self.text(ctx, "rev-parse", commit + "^1", allowed=(0, 128))
        if not SHA.fullmatch(parent):
            return set()
        _, raw = self.git(ctx, "diff", "--no-ext-diff", "--no-renames", "--raw", "-z", parent, commit, "--", limit=None)
        fields = raw.decode("utf-8").split("\0")[:-1]
        additions = set()
        for header, path in zip(fields[::2], fields[1::2]):
            old_mode, mode, _, _, status = header[1:].split()
            if (status not in {"A", "M"} or mode not in {"100644", "100755"}
                    or old_mode not in {"000000", "100644", "100755"}
                    or not path.startswith(self.asset_prefix.as_posix() + "/")):
                return set()
            if path.endswith(".meta"):
                if status != "A":
                    return set()
                continue
            if PurePosixPath(path).suffix.lower() not in RAW_ART_SUFFIXES:
                return set()
            if status == "A":
                additions.add(path)
        return additions

    def _recover_asset_meta(self, ctx, commit, path, *, art_additions=None):
        asset = path.removesuffix(".meta")
        cache = {}

        def identity(entry):
            if entry is None:
                return None
            mode, oid = entry
            if mode != "040000":
                return ("file" if mode in {"100644", "100755"} else mode), oid
            if oid not in cache:
                # Child .meta losses do not make a different asset directory.
                children = self.tree_entries(ctx, oid, options=("-r",))
                cache[oid] = {name: value for name, value in children.items() if not name.endswith(".meta")}
            return mode, cache[oid]

        entries = self.tree_entries(ctx, commit, asset, path)
        current = identity(entries.get(asset))
        if not current or current[0] not in {"file", "040000", "160000"}:
            raise baseline_meta_error(commit, path, "unsupported asset type")
        history = self.text(ctx, "--literal-pathspecs", "log", "--first-parent", "--full-history", "--format=%H",
                            "--no-renames", commit, "--", asset, path, limit=None).splitlines()
        content = guid = None
        seen = set()
        known_guids = set()
        for ancestor in history:
            entries = self.tree_entries(ctx, ancestor, asset, path)
            if identity(entries.get(asset)) != current:
                # Do not recover across deletion, replacement or unknown ancestry.
                break
            mode, oid = entries.get(path, ("", ""))
            if mode not in {"100644", "100755"} or oid in seen:
                continue
            seen.add(oid)
            candidate = self.git(ctx, "cat-file", "blob", oid)[1]
            if b"\0" in candidate:
                continue
            fields = list(GUID_FIELD.finditer(candidate))
            # A malformed record can still contradict the identity of a valid record.
            for field in fields:
                known_guids.update(GUID_VALUE.findall(field[1].lower()))
            if len(known_guids) > 1:
                raise baseline_meta_error(commit, path, "multiple GUIDs in the history of this asset")
            if guid is None and len(fields) == 1 and GUID.fullmatch(fields[0].group()):
                guid, content = fields[0][1].strip(), candidate
        if guid is None:
            if art_additions is not None and len(history) == 1 and not known_guids:
                # A first-parent merge can introduce a topic's art along with unrelated code.
                # Still require the original addition and reject any earlier tracked identity on that topic.
                origins = self.text(ctx, "--literal-pathspecs", "log", "--full-history", "--no-merges", "--format=%H",
                                    "--no-renames", commit, "--", asset, path, limit=None).splitlines()
                if len(origins) == 1:
                    introduced = origins[0]
                    if introduced not in art_additions:
                        art_additions[introduced] = self._raw_art_additions(ctx, introduced)
                    additions = art_additions[introduced]
                    added = (current[0] == "file" and asset in additions
                             or current[0] == "040000" and any(p.startswith(asset + "/") for p in additions))
                    if added and identity(self.tree_entries(ctx, introduced, asset).get(asset)) == current:
                        meta_history = self.text(ctx, "--literal-pathspecs", "log", "--full-history", "-1", "--format=%H",
                                                 commit, "--", path)
                        if not meta_history:
                            return None
            raise baseline_meta_error(commit, path, "no valid metadata for the same asset in the first-parent history")
        return guid, content

    def _repair_meta_guid(self, ctx, commit, path, guid, historic):
        original = self.git(ctx, "show", f"{commit}:{path}")[1]
        fields = list(GUID_FIELD.finditer(original))
        if not fields:
            start, end = GUID.search(historic).span()
            if historic[end:end + 1] == b"\n":
                end += 1
            if original == historic[:start] + historic[end:]:
                return historic
        if b"\0" in original or len(fields) != 1:
            raise baseline_meta_error(commit, path, "cannot identify one GUID field to repair")
        field = fields[0]
        if any(value.lower() != guid.lower() for value in GUID_VALUE.findall(field[1])):
            raise baseline_meta_error(commit, path, "the malformed field contains a different GUID")
        return original[:field.start()] + b"guid: " + guid + original[field.end():]

    def _check_meta_guid_owners(self, ctx, base, tree, owners):
        if not owners:
            return
        # Inspect only the GUID field each .meta owns, including files outside Unity's import rules.
        _, raw = self.git(ctx, "grep", "-ilz", "-a", "--no-textconv", "-F", "-f", "-", tree,
                          "--", f":(glob){self.asset_prefix}/**/*.meta", allowed=(0, 1),
                          data=b"\n".join(owners) + b"\n", limit=None)
        for row in raw.decode("utf-8").split("\0")[:-1]:
            path = row.split(":", 1)[1]
            content = self.git(ctx, "show", f"{tree}:{path}")[1]
            for field in GUID_FIELD.finditer(content):
                guid = field[1].strip().lower()
                if guid in owners and owners[guid] != path:
                    raise baseline_meta_error(base, owners[guid], f"the GUID is already claimed by {path}")

    def check_imported_asset_meta(self, ctx, base, tree, paths):
        owners = {}
        for path in paths:
            content = self.git(ctx, "show", f"{tree}:{path}")[1]
            fields = list(GUID_FIELD.finditer(content))
            if b"\0" in content or len(fields) != 1 or not GUID.fullmatch(fields[0].group()):
                raise baseline_meta_error(base, path, "Unity did not generate exactly one valid GUID")
            guid = fields[0][1].strip().lower()
            if guid in owners:
                raise baseline_meta_error(base, path, f"Unity generated a GUID also claimed by {owners[guid]}")
            owners[guid] = path
        self._check_meta_guid_owners(ctx, base, tree, owners)

    def repair_baseline_asset_meta(self, ctx, commit, *, allow_import=False, pending_import=None) -> BaselineMetaRepair:
        self.validate(ctx)
        if self.text(ctx, "rev-parse", "HEAD") != commit:
            raise StageError("workspace_changed", "HEAD no longer matches the Unity baseline")
        self.assert_submodules_clean(ctx)
        entries, missing, invalid = self._baseline_asset_metadata(ctx, commit)
        missing, invalid = set(missing), set(invalid)
        proposals = {}
        owners = {}
        to_import = set()
        art_additions = ({} if allow_import and missing
                         and self.text(ctx, "rev-parse", "--is-shallow-repository") == "false" else None)

        for path in sorted(missing | invalid):
            if path in missing and path in entries:
                raise baseline_meta_error(commit, path, "the destination is occupied by a tracked non-file entry")
            try:
                self.check_path(path)
            except StageError as error:
                raise baseline_meta_error(commit, path, str(error)) from error
            recovered = self._recover_asset_meta(ctx, commit, path, art_additions=art_additions if path in missing else None)
            if recovered is None:
                to_import.add(path)
                continue
            guid, historic = recovered
            content = self._repair_meta_guid(ctx, commit, path, guid, historic) if path in invalid else historic
            owner_key = guid.lower()
            if owner_key in owners:
                raise baseline_meta_error(commit, path, f"the proposed GUID is also claimed by {owners[owner_key]}")
            owners[owner_key] = path
            proposals[path] = content

        if missing:
            paths = ("\0".join(sorted(missing)) + "\0").encode("utf-8")
            _, ignored = self.git(ctx, "check-ignore", "-z", "--stdin", "--no-index", allowed=(0, 1), data=paths)
            if ignored:
                path = ignored.split(b"\0")[0].decode()
                raise baseline_meta_error(commit, path, "the destination is ignored in Git")
        self._check_meta_guid_owners(ctx, commit, commit, owners)
        pending_import = pending_import or {}
        if pending_import and set(pending_import["paths"]) != to_import:
            raise StageError("workspace_changed", "The expected Unity metadata import paths changed")
        hashes = pending_import.get("sha256", {})

        written = set()
        for state, path in self.status(ctx):
            if (state == "??" and path in hashes and
                    sha256((self.root / path).read_bytes()).hexdigest() == hashes[path]):
                written.add(path)
                continue
            if (path not in proposals or state != ("??" if path in missing else " M")
                    or (self.root / path).read_bytes() != proposals[path]):
                raise StageError("dirty_workspace", "Workspace changed before Unity metadata repair",
                                 result={"dirty_paths": [path]})
            written.add(path)
        if missing_import := set(hashes) - written:
            raise StageError("dirty_workspace", "Previously generated Unity metadata is missing",
                             result={"dirty_paths": sorted(missing_import)[:30]})
        for path in sorted(missing - written):
            if (self.root / path).exists():
                raise baseline_meta_error(commit, path, "the destination is already present in the checkout")
        for path, content in proposals.items():
            if path not in written:
                self.write_worktree_file(path, content, preserve_mode=path in invalid)
        return BaselineMetaRepair(list(proposals), sorted(to_import))

    def write_worktree_file(self, path, content, *, preserve_mode=False):
        # Partial writes stay on the checkout volume and outside Git status.
        self.check_path(path)
        destination = self.root / path
        git_metadata = self.root / ".git"
        scratch_parent = self.root.parent if git_metadata.is_file() else git_metadata
        with TemporaryDirectory(prefix="unity-worker-write-", dir=scratch_parent) as scratch:
            temp = Path(scratch) / "content"
            temp.write_bytes(content)
            if preserve_mode:
                temp.chmod(destination.stat().st_mode)
            temp.replace(destination)

    @contextmanager
    def preserve_splash_setting(self):
        relative = (self.unity_prefix / "ProjectSettings/ProjectSettings.asset").as_posix()
        path = self.root / relative

        def read_settings():
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve(strict=True) == path:
                    return path.read_bytes()
            except OSError:
                pass
            return b""

        before = read_settings()
        fields = list(re.finditer(rb"^  m_ShowUnitySplashScreen: ([01])(?=\r?$)", before, re.M))
        if len(fields) != 1 or fields[0][1] != b"0":
            yield
            return

        # Unity can serialize this preference during batch validation. Only
        # restore the input when the entire file matches that one rewrite.
        offset = fields[0].start(1)
        expected = before[:offset] + b"1" + before[offset + 1:]
        stopped = False
        try:
            yield
            stopped = True
        except StageError as error:
            stopped = error.kind in {"cancelled", "timeout"}
            raise
        finally:
            if stopped and read_settings() == expected:
                assert_unity_closed(self.project)
                try:
                    self.write_worktree_file(relative, before, preserve_mode=True)
                except OSError as error:
                    raise StageError("unity_changed", "Could not restore the pre-validation splash setting") from error

    def uses_lfs(self, ctx, revision):
        code, _ = self.git(ctx, "grep", "-I", "-l", "-F", "filter=lfs", revision,
                           "--", ".gitattributes", ":(glob)**/.gitattributes", allowed=(0, 1))
        return code == 0

    def validate_unity_revision(self, ctx, commit):
        self.assert_safe_tree(ctx, commit)
        version = self.text(ctx, "show", f"{commit}:{self.unity_prefix / PROJECT_VERSION}", limit=32_768)
        if f"m_EditorVersion: {self.cfg.unity_version}" not in version.splitlines():
            raise StageError("unsupported", "The target branch requires a different Unity Editor version")

    def validate_lfs_filters(self, ctx, commit):
        lfs = self.uses_lfs(ctx, commit)
        if lfs:
            self.git(ctx, "lfs", "version")
            if not self.text(ctx, "config", "--get", "filter.lfs.process", allowed=(0, 1)):
                raise StageError("unsupported", "Install Git LFS filters in the dedicated checkout")
        return lfs

    def assert_submodules_current(self, ctx):
        submodules = self.git(ctx, "submodule", "status", "--recursive")[1].decode("utf-8")
        if any(line.startswith(("-", "+", "U")) for line in submodules.splitlines()):
            raise StageError("unsupported", "Submodule checkout incomplete. Initialize the configured submodules.")

    def hydrate_submodules(self, ctx):
        if (self.root / ".gitmodules").is_file():
            if self.cfg.init_submodules:
                self.git(ctx, "submodule", "sync", "--recursive")
                self.git(ctx, "submodule", "update", "--init", "--recursive", "--checkout")
            else:
                self.git(ctx, "submodule", "update", "--recursive", "--checkout")
            self.assert_submodules_current(ctx)
            self.git(ctx, "submodule", "foreach", "--quiet", "--recursive",
                     "if git grep -I -q -F filter=lfs HEAD -- .gitattributes ':(glob)**/.gitattributes'; "
                     'then test -n "$(git config --get filter.lfs.process)" && git lfs pull; '
                     'else test "$?" -eq 1; fi')

    def hydrate_checkout(self, ctx, *, lfs, lfs_remote, lfs_url=None):
        self.hydrate_submodules(ctx)
        if lfs:
            self.hydrate_lfs(ctx, lfs_remote, lfs_url=lfs_url)

    def hydrate_lfs(self, ctx, remote, *, lfs_url=None):
        if lfs_url is not None and self.text(ctx, "remote", "get-url", "--", remote) != lfs_url:
            # Git LFS's standalone file adapter requires a named remote.
            alias = "unity-worker-" + uuid4().hex
            self.git(ctx, "-c", f"remote.{alias}.url={lfs_url}", "lfs", "pull", alias)
        else:
            self.git(ctx, "lfs", "pull", remote)

    def prepare(self, ctx, branch, *, repair_baseline=False):
        self.validate(ctx)
        assignment = ctx.task.get("prepare_assignment") if repair_baseline else None
        if (assignment and self.text(ctx, "symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1)) == branch
                and self.text(ctx, "rev-parse", "HEAD") == assignment["base_commit"]):
            self.assert_hydration_scope(ctx, assignment["previous_head"], assignment.get("modules", {}))
        else:
            self.assert_clean(ctx)
        self.assert_safe_tree(ctx, "HEAD")
        cfg = self.cfg
        remote_identity = self.remote_identity(ctx)
        expected_remote = getattr(cfg, "expected_remote_identity", None)
        if expected_remote is not None and remote_identity != expected_remote:
            raise StageError("remote_mismatch", "The workspace Git remote differs from its pool")
        self.text(ctx, "check-ref-format", "--branch", cfg.base_branch)
        if assignment:
            if (assignment["base_branch"], assignment["task_branch"], assignment["remote_identity"]) != (
                    cfg.base_branch, branch, remote_identity):
                raise StageError("workspace_changed", "Configured Git assignment changed during preparation")
            commit = assignment["base_commit"]
        else:
            self.git(ctx, "fetch", "--no-tags", "--no-recurse-submodules", "--", cfg.git_remote,
                     f"refs/heads/{cfg.base_branch}")
            commit = self.text(ctx, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
        self.validate_unity_revision(ctx, commit)
        if not repair_baseline:
            self.assert_baseline_asset_meta(ctx, commit)
        lfs = self.validate_lfs_filters(ctx, commit)
        current = self.text(ctx, "symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1))
        head = self.text(ctx, "rev-parse", "HEAD")
        if current == branch and head != commit:
            raise StageError("workspace_changed", "Partially prepared task branch no longer matches the fetched base")
        if repair_baseline and not assignment:
            assignment = {"base_branch": cfg.base_branch, "task_branch": branch, "base_commit": commit,
                          "remote_identity": remote_identity, "previous_branch": current, "previous_head": head,
                          "modules": self.module_fingerprints(ctx) if head != commit else {}}
            ctx.save(prepare_assignment=assignment)
        if current != branch:
            if assignment and (current, head) != (assignment["previous_branch"], assignment["previous_head"]):
                raise StageError("workspace_changed", "Checkout changed since the task base was selected")
            self.git(ctx, "switch", "--no-overwrite-ignore", "--no-recurse-submodules", "-c", branch, commit)
        self.hydrate_checkout(ctx, lfs=lfs, lfs_remote=cfg.git_remote)
        self.assert_clean(ctx)
        return {"base_commit": commit, "task_branch": branch, "remote_identity": remote_identity, "lfs": lfs}

    def checkout_is(self, ctx, task, commit):
        self.validate(ctx)
        branch = self.text(ctx, "symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1))
        head = self.text(ctx, "rev-parse", "HEAD")
        if branch != task["task_branch"] or head != commit:
            raise StageError("workspace_changed", "The task branch or its HEAD changed outside the Worker")

    def rename_task_branch(self, ctx, source: str, destination: str, base: str) -> None:
        self.clean(ctx)
        current = self.text(ctx, "symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1))
        if current not in {source, destination} or self.text(ctx, "rev-parse", "HEAD") != base:
            raise StageError("workspace_changed", "The task branch or its HEAD changed before naming")
        other = destination if current == source else source
        if self.git(ctx, "show-ref", "--verify", "--quiet", f"refs/heads/{other}", allowed=(0, 1))[0] == 0:
            raise StageError("workspace_changed", "Both the temporary and final task branch already exist")
        if current == source:
            self.git(ctx, "branch", "-m", "--", source, destination)
            self.checkout_is(ctx, {"task_branch": destination}, base)

    def snapshot(self, ctx, task, *, check_meta=False):
        checkout = task_checkout(task)
        self.checkout_is(ctx, task, checkout)
        self.assert_submodules_clean(ctx)
        rows = self.status(ctx)
        for state, path in rows:
            if state == "!!":
                raise StageError("dirty_workspace", "Unrecognized ignored file in the task workspace")
            if state[0] not in (" ", "?"):
                raise StageError("workspace_changed", "The Git index contains staged or unmerged changes")
            self.check_path(path)
            if (self.root / path).is_dir():
                raise StageError("unsafe_change", "Changes inside submodules need manual delivery")
        index = ctx.directory / f"index-{uuid4().hex}"
        try:
            self.git(ctx, "read-tree", checkout, index=index)
            self.stage_paths(ctx, [path for _, path in rows], index=index)
            tree = self.text(ctx, "write-tree", index=index)
        finally:
            index.unlink(missing_ok=True)
            index.with_suffix(".lock").unlink(missing_ok=True)
        raw = self.git(ctx, "diff-tree", "--raw", "-r", "--no-renames", "--no-commit-id", "-z",
                       task["base_commit"], tree)[1]
        fields = raw.decode("utf-8").split("\0")
        changes = []
        for header, path in zip(fields[:-1:2], fields[1:-1:2]):
            before, after, _, _, status = header[1:].split()
            if {before, after} & {"120000", "160000"}:
                raise StageError("unsafe_change", "Symlink and submodule changes need manual delivery")
            if {before, after} - {"000000", "100644", "100755"}:
                raise StageError("unsafe_change", "Unsupported Git file mode")
            self.check_path(path)
            if status != "D":
                self.check_secrets(path)
            changes.append({"path": path, "status": status})
        if check_meta:
            self.check_meta(changes)
        return Snapshot(tree, changes)

    def check_path(self, path):
        parts = PurePosixPath(path).parts
        if (not parts or any(part in ("", ".", "..", "/") or part.rstrip(" .") != part for part in parts)
                or ":" in path or "\\" in path or path.startswith("/") or "\n" in path or "\r" in path):
            raise StageError("unsafe_change", "Unsupported path in Git changes")
        relative = PurePosixPath(path.lower())
        name, suffix = relative.name, relative.suffix
        if (set(relative.parts) & SENSITIVE_DIRS or name in {".env", ".netrc", ".npmrc", ".pypirc", "credentials.json"}
                or (name.startswith(".env.") and name not in {".env.example", ".env.sample"})
                or suffix in SECRET_SUFFIXES):
            raise StageError("unsafe_change", "Sensitive file in Git changes")
        if self.cache(path) or self.output(path) or suffix in BUILD_SUFFIXES or path in self.allowed_tracked_outputs:
            raise StageError("unsafe_change", "Cache or build output in Git changes")
        if set(relative.parts) & GIT_CONTROLS:
            raise StageError("unsafe_change", "Git transport, attribute and submodule changes need manual delivery")
        local = self.root.joinpath(*parts)
        if local.is_symlink() or local.resolve() != local:
            raise StageError("unsafe_change", "Linked files and directories need manual delivery")

    def check_secrets(self, path):
        chunks = tuple(secret.encode() for secret in self.cfg.secrets)
        # shortcut: bounded signatures for common secrets, extend with an organization secret scanner if required.
        with (self.root / path).open("rb") as file:
            previous = b""
            while data := file.read(512 * 1024):
                data = previous + data
                if any(secret in data for secret in chunks) or SECRET_PATTERN.search(data):
                    raise StageError("unsafe_change", "Possible credential in a changed file")
                previous = data[-max(256, *(len(secret) for secret in chunks), 0):]

    def check_meta(self, changes):
        for entry in changes:
            path, status = entry["path"], entry["status"]
            relative = PurePosixPath(path)
            if self.asset_prefix not in relative.parents or any(part.startswith(".") or part.endswith("~")
                                                               for part in relative.parts):
                continue
            local = self.root / path
            if path.endswith(".meta"):
                target = local.with_name(local.name[:-5])
                if ((status != "D" and (not target.exists() or not GUID.search(local.read_bytes())))
                        or (status == "D" and target.exists())):
                    raise StageError("asset_metadata", f"Invalid Unity meta pairing for {path}")
            elif status == "D":
                if local.with_name(local.name + ".meta").exists():
                    raise StageError("asset_metadata", f"Orphan Unity meta for {path}")
            else:
                meta = local.with_name(local.name + ".meta")
                if not meta.is_file() or not GUID.search(meta.read_bytes()):
                    raise StageError("asset_metadata", f"Missing or invalid Unity meta for {path}")
                for parent in local.parents:
                    if parent == self.project / "Assets":
                        break
                    folder_meta = parent.with_name(parent.name + ".meta")
                    if not folder_meta.is_file() or not GUID.search(folder_meta.read_bytes()):
                        raise StageError("asset_metadata", f"Missing or invalid folder meta for {path}")

    def paths_between(self, ctx, before, after, *, diff_filter=None):
        options = (f"--diff-filter={diff_filter}",) if diff_filter else ()
        raw = self.git(ctx, "diff-tree", "--name-only", "--no-renames", "--no-commit-id",
                       "-r", "-z", *options, before, after)[1]
        return raw.decode("utf-8").split("\0")[:-1]

    def replace_test_sources(self, ctx, original, candidate, paths):
        pathspecs = ("\0".join(paths) + "\0").encode("utf-8")
        for revision in (original, candidate):
            _, names = self.git(ctx, "--literal-pathspecs", "ls-tree", "-z", revision, "--", *paths)
            files = {line.split(b"\t", 1)[1].decode("utf-8") for line in names.split(b"\0")
                     if line.startswith(b"100644 blob ")}
            if files != set(paths):
                raise StageError("tdd_scope_invalid", "Red revalidation requires edits to existing test source files")

        index = ctx.directory / f"index-{uuid4().hex}"
        try:
            self.git(ctx, "read-tree", original, index=index)
            self.git(ctx, "--literal-pathspecs", "restore", f"--source={candidate}", "--staged",
                     "--pathspec-from-file=-", "--pathspec-file-nul", data=pathspecs, index=index)
            return self.text(ctx, "write-tree", index=index)
        finally:
            index.unlink(missing_ok=True)
            index.with_suffix(".lock").unlink(missing_ok=True)

    def restore_tree_paths(self, ctx, previous, tree, paths, *, lfs_smudge=False, originals=None):
        originals = originals or {}
        affected = set(paths) | originals.keys()
        if not affected:
            return
        for path in affected:
            self.check_path(path)
        removed = affected.intersection(self.paths_between(ctx, previous, tree, diff_filter="D"))
        checkout = sorted(affected - removed - originals.keys())

        # Materialize only the affected files on the checkout volume. A
        # process interruption leaves each project path at a known revision.
        with TemporaryDirectory(prefix="unity-worker-switch-", dir=self.root / ".git",
                                ignore_cleanup_errors=True) as scratch:
            staging = Path(scratch) / "files"
            if checkout:
                index = Path(scratch) / "index"
                self.git(ctx, "read-tree", tree, index=index)
                data = ("\0".join(checkout) + "\0").encode("utf-8")
                self.git(ctx, "-c", "core.longpaths=true", "checkout-index", "-z", "--stdin",
                         f"--prefix={staging.as_posix()}/", data=data, index=index, lfs_smudge=lfs_smudge)
            for path, original in originals.items():
                target = staging / path
                target.parent.mkdir(parents=True, exist_ok=True)
                copyfile(original, target)
                copymode(original, target)
            for path in sorted(removed):
                local = self.root / path
                local.unlink(missing_ok=True)
                for parent in local.parents:
                    if parent in (self.project, self.root):
                        break
                    try:
                        parent.rmdir()
                    except OSError:
                        break
            for path in sorted(affected - removed):
                local = self.root / path
                local.parent.mkdir(parents=True, exist_ok=True)
                (staging / path).replace(local)

    def red_import_paths(self, ctx, tree, imported, paths):
        if not paths or any(not PurePosixPath(path).is_relative_to(self.asset_prefix)
                            or PurePosixPath(path).suffix.lower() not in {".anim", ".asset", ".prefab"}
                            for path in paths):
            return []
        raw = self.git(ctx, "--literal-pathspecs", "diff-tree", "--name-only", "-r", "--diff-filter=M",
                       "--no-renames", "--no-commit-id", "-z", tree, imported, "--", *paths)[1]
        if set(raw.decode("utf-8").split("\0")[:-1]) != set(paths):
            return []
        data = ("\0".join(paths) + "\0").encode("utf-8")
        _, attributes = self.git(ctx, "check-attr", "-z", "--stdin", "filter", data=data)
        return paths if all(value in {b"unspecified", b"unset"} for value in attributes.split(b"\0")[2::3]) else []

    @contextmanager
    def red_test_checkout(self, ctx, candidate, tree):
        if ctx.task.get("red_candidate_restore"):
            raise StageError("recovery_required", "Restore the previous red test candidate first")
        if self.snapshot(ctx, ctx.task).tree != candidate:
            raise StageError("workspace_changed", "Candidate changed before red revalidation")
        self.validate_unity_revision(ctx, tree)
        if (self.root / ".gitmodules").is_file():
            self.assert_submodules_current(ctx)
        lfs = self.validate_lfs_filters(ctx, tree)
        paths = self.paths_between(ctx, candidate, tree)
        for path in paths:
            self.check_path(path)

        backup = safe_child(ctx.directory, f"red-candidate-{uuid4().hex}")
        backup.mkdir()
        originals = {}
        try:
            for number, path in enumerate(paths):
                local = self.root / path
                if local.is_file():
                    filename = str(number)
                    copy2(local, backup / filename)
                    originals[path] = filename
            ref = f"refs/unity-worker/{backup.name}"
            pins = f"update {ref}/candidate {candidate}\nupdate {ref}/red {tree}\n"
            self.git(ctx, "update-ref", "--stdin", data=pins.encode("ascii"))
        except Exception:
            rmtree(backup, ignore_errors=True)
            raise
        ctx.save(red_candidate_restore={"candidate": candidate, "red": tree, "backup": backup.name, "files": originals})

        restore = True
        testing = False
        try:
            self.restore_tree_paths(ctx, candidate, tree, paths, lfs_smudge=lfs)
            if lfs:
                _, entries = self.git(ctx, "lfs", "ls-files", "--json", "--include=", "--exclude=", tree,
                                      limit=None, read=lambda output: json.loads(output.read_bytes())["files"] or [])
                if any(not entry["checkout"] for entry in entries):
                    raise StageError("workspace_changed", "Git LFS assets are missing from the red test tree")
            if self.snapshot(ctx, ctx.task).tree != tree:
                raise StageError("workspace_changed", "Resident checkout does not match the red test tree")
            testing = True
            yield
        except StageError as error:
            restore = error.kind not in {"workspace_in_use", "recovery_required"}
            if error.kind == "workspace_in_use":
                raise StageError("recovery_required", "Confirm Unity stopped before restoring the red test candidate") from error
            raise
        finally:
            if restore:
                self.restore_red_candidate(ctx, allow_import_outputs=testing)

    def restore_red_candidate(self, ctx, *, allow_import_outputs=False):
        saved = ctx.task.get("red_candidate_restore")
        if not saved:
            return
        candidate, tree = saved["candidate"], saved["red"]
        cancel, ctx.cancel = ctx.cancel, Event()
        try:
            clear_exited_batch_lock(self.project)
            actual = self.snapshot(ctx, ctx.task).tree
            drift = set(self.paths_between(ctx, actual, candidate))
            unknown = sorted(drift.intersection(self.paths_between(ctx, actual, tree)))
            if unknown and not (allow_import_outputs and self.red_import_paths(ctx, tree, actual, unknown)):
                raise StageError("workspace_changed", "The project contains changes outside the red and candidate revisions",
                                 result={"conflicting_paths": unknown})

            backup = safe_child(ctx.directory, saved["backup"])
            # The raw backup preserves the candidate's original bytes and mode
            # even when Git applies line ending or LFS filters.
            originals = {path: safe_child(backup, filename) for path, filename in saved["files"].items()}
            self.restore_tree_paths(ctx, actual, candidate, sorted(drift), originals=originals)
            if self.snapshot(ctx, ctx.task).tree != candidate:
                raise StageError("workspace_changed", "The checkout differs from the saved candidate")
            ref = f"refs/unity-worker/{backup.name}"
            pins = f"delete {ref}/candidate\ndelete {ref}/red\n"
            self.git(ctx, "update-ref", "--stdin", data=pins.encode("ascii"))
            ctx.save(red_candidate_restore=None)
            rmtree(backup, ignore_errors=True)
        except Exception as error:
            details = error.result if isinstance(error, StageError) else {}
            raise StageError("recovery_required", "Could not restore the resident Unity candidate",
                             result={"candidate": candidate, "red_tree": tree, "backup": saved["backup"], **details}) from error
        finally:
            ctx.cancel = cancel

    def cleanup_red_test_checkout(self, ctx):
        # A job admitted by an older Worker may still own a detached checkout.
        name = ctx.task.get("red_test_scratch")
        if not name:
            return
        home = Path(ctx.task.get("red_test_home") or ctx.settings.logs)
        scratch = safe_child(home, name)
        root = scratch / "repo"
        cancel = ctx.cancel
        try:
            if not name.startswith("red-") or root.resolve() != root:
                raise StageError("unsafe_change", "Unexpected isolated red test checkout path")
            if (root / ".git").is_file():
                assert_unity_closed(root / self.unity_prefix)
                ctx.cancel = Event()
                self.git(ctx, "-c", "core.longpaths=true", "worktree", "remove", "--force", "--", str(root))
            if scratch.exists():
                scratch.rmdir()
        except (OSError, StageError) as error:
            raise StageError("recovery_required", "Inspect the isolated red test checkout before recovery",
                             result={"red_test_checkout": str(root)}) from error
        finally:
            ctx.cancel = cancel
        ctx.save(red_test_scratch=None, red_test_home=None)

    def test_directories(self, ctx, tree, assemblies):
        import json

        prefix = self.unity_prefix
        owners, boundaries = {}, set()
        raw = self.git(ctx, "grep", "-I", "-l", "-z", "-e", ".", tree, "--", "*.asmdef", "*.asmref",
                       allowed=(0, 1))[1]
        for entry in raw.decode("utf-8").split("\0")[:-1]:
            name = entry.split(":", 1)[1]
            path = PurePosixPath(name)
            if not path.is_relative_to(prefix) or len(path.relative_to(prefix).parts) < 3:
                continue
            boundaries.add(str(path.parent))
            if path.suffix != ".asmdef":
                continue
            content = self.git(ctx, "show", f"{tree}:{name}", limit=65_536)[1]
            try:
                definition = json.loads(content)
            except ValueError:
                continue
            assembly = definition.get("name") if isinstance(definition, dict) else None
            if not isinstance(assembly, str) or assembly not in assemblies:
                continue
            if assembly in owners:
                raise StageError("tdd_scope_invalid", "The approved test assembly has multiple definitions")
            owners[assembly] = str(path.parent)
        if owners.keys() != assemblies:
            raise StageError("tdd_scope_invalid", "Cannot locate the approved Unity test assembly directories")
        directories = set(owners.values())
        return sorted(directories), sorted(boundaries - directories)

    def diff(self, ctx, task, snapshot):
        return self.git(ctx, "diff", "--no-ext-diff", "--no-textconv", "--full-index", "--no-renames",
                        task["base_commit"], snapshot.tree, "--", limit=self.cfg.max_diff_bytes)[1]

    def stage_paths(self, ctx, paths, *, index=None):
        if paths:
            data = ("\0".join(paths) + "\0").encode("utf-8")
            self.git(ctx, "--literal-pathspecs", "add", "--all", "--pathspec-from-file=-", "--pathspec-file-nul",
                     data=data, index=index)

    def commit(self, ctx, task, snapshot, message):
        checkout = task_checkout(task)
        self.checkout_is(ctx, task, checkout)
        self.stage_paths(ctx, self.paths_between(ctx, checkout, snapshot.tree))
        if self.text(ctx, "write-tree") != snapshot.tree:
            raise StageError("workspace_changed", "The staged tree no longer matches the approved revision")
        self.git(ctx, *UTF8_COMMIT, "commit", "-F", "-", data=(message + "\n").encode("utf-8"))
        commit = self.text(ctx, "rev-parse", "HEAD")
        if (not SHA.fullmatch(commit) or self.text(ctx, "rev-parse", "HEAD^{tree}") != snapshot.tree
                or self.text(ctx, "rev-parse", "HEAD^") != checkout):
            raise StageError("workspace_changed", "Local commit failed verification")
        return commit

    def checkpoint_commit(self, ctx, snapshot, parent, message):
        # Build a checkpoint without changing the resident worktree.
        signing = self.text(ctx, "config", "--bool", "--get", "commit.gpgSign", allowed=(0, 1))
        options = ("-S",) if signing == "true" else ()
        commit = self.text(ctx, *UTF8_COMMIT, "commit-tree", snapshot.tree, "-p", parent, *options, "-F", "-",
                           data=(message + "\n").encode("utf-8"))
        if not SHA.fullmatch(commit):
            raise StageError("git_failed", "Git returned an invalid checkpoint commit")
        # Keep the latest checkpoint reachable even with a narrow fetch refspec.
        self.git(ctx, "update-ref", "refs/unity-worker/compile-checkpoint", commit)
        return commit

    def confirm_checkpoint(self, ctx, task, checkpoint):
        self.assert_task_push_target(ctx, task)
        commit = checkpoint["commit_sha"]
        tip = self.remote_task_tip(ctx, task)
        if tip == commit:
            return
        legacy_expected = None if checkpoint["parent"] == task["base_commit"] else checkpoint["parent"]
        expected = checkpoint.get("previous_remote", legacy_expected) or None
        if checkpoint["confirmed"] or tip != expected:
            raise StageError("push_conflict", "Remote task branch no longer matches the recorded checkpoint")
        if self.text(ctx, "rev-parse", commit + "^") != checkpoint["parent"]:
            raise StageError("push_conflict", "Checkpoint is not a child of the recorded parent")
        if expected and expected != checkpoint["parent"]:
            diverged, _ = self.git(ctx, "merge-base", "--is-ancestor", expected, checkpoint["parent"], allowed=(0, 1))
            if diverged:
                raise StageError("push_conflict", "Checkpoint does not descend from the recorded remote tip")
        self.push_task_ref(ctx, task, commit, expected=expected or "")
        if self.remote_task_tip(ctx, task) != commit:
            raise StageError("push_conflict", "Remote task branch did not confirm the compiled commit")

    def adopt_checkpoint(self, ctx, task, commit):
        revision = task["approved_revision"]
        if self.text(ctx, "rev-parse", commit + "^{tree}") != revision:
            raise StageError("workspace_changed", "Checkpoint tree no longer matches approval")
        if self.text(ctx, "rev-parse", "HEAD") != commit:
            checkout = task_checkout(task)
            self.checkout_is(ctx, task, checkout)
            index_status, _ = self.git(ctx, "diff-index", "--cached", "--quiet", revision, "--", allowed=(0, 1))
            if index_status == 0:
                # A mixed reset can stop after writing the index and before moving HEAD.
                if any(state[1] != " " for state, _ in self.status(ctx)):
                    raise StageError("workspace_changed", "Working files no longer match the approved index")
                self.assert_submodules_clean(ctx)
                self.git(ctx, "update-ref", "HEAD", commit, checkout)
            else:
                snapshot = self.snapshot(ctx, task, check_meta=True)
                if snapshot.tree != revision:
                    raise StageError("workspace_changed", "Reviewed files changed after approval. Revalidate before delivery.")
                self.git(ctx, "reset", "--mixed", "--no-refresh", commit)
        self.checkout_is(ctx, task, commit)
        self.assert_clean(ctx)

    def assert_task_push_target(self, ctx, task):
        branch = task["task_branch"]
        if (not matches_task_branch(task)
                or branch.casefold() in PROTECTED | {self.cfg.base_branch.casefold()}):
            raise StageError("unsafe_change", "Only the generated task branch can be pushed")
        if self.remote_identity(ctx) != task["remote_identity"]:
            raise StageError("workspace_changed", "Configured Git remote changed after preparation")

    def push_task_ref(self, ctx, task, commit, *, expected=None):
        remote, branch = self.cfg.git_remote, task["task_branch"]
        ref = "refs/heads/" + branch
        if task["lfs"]:
            if expected is None:
                self.git(ctx, "lfs", "push", remote, branch)
            else:
                _, push_url = self.remote_binding(ctx)
                # Send the destination ref for servers that authorize LFS per branch.
                previous = expected or "0" * len(commit)
                data = f"{ref} {commit} {ref} {previous}\n".encode("utf-8")
                self.git(ctx, "lfs", "pre-push", remote, push_url, data=data)
        update = "--no-force" if expected is None else f"--force-with-lease={ref}:{expected}"
        self.git(ctx, "push", "--porcelain", update, "--no-follow-tags", "--recurse-submodules=no",
                 "--", remote, f"{commit}:{ref}")

    def push(self, ctx, task):
        commit = task["commit_sha"]
        self.checkout_is(ctx, task, commit)
        self.assert_clean(ctx)
        if self.text(ctx, "rev-parse", "HEAD^{tree}") != task["approved_revision"]:
            raise StageError("workspace_changed", "Committed tree no longer matches approval")
        self.assert_task_push_target(ctx, task)
        if task.get("workflow_mode") == "staged-feature":
            ctx.save(push_state="in_flight")
        self.push_task_ref(ctx, task, commit)
