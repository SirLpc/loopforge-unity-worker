import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from development import DevelopmentWorker
from git_naming import legacy_task_branch
from process_runner import StageError
from support import test_directory
import test_workspace
from test_workspace import git


ORIGINAL_GUID = "a" * 32
OTHER_GUID = "b" * 32
THIRD_GUID = "c" * 32


def metadata(guid):
    return f"fileFormatVersion: 2\nguid: {guid}\nDefaultImporter: {{}}\n".encode()


class LiteGitTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(test_directory())
        self.workspace, self.ctx, self.remote, self.project = test_workspace.WorkspaceTests.workspace(self, self.root)
        self.task_id = "00000000-0000-0000-0000-000000000001"
        self.branch = legacy_task_branch(self.task_id)
        self.ctx.task = {}
        self.ctx.save = self.ctx.task.update

    def write(self, name, content):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def commit_main(self, message="Change assets"):
        git(self.project, "add", "--all")
        git(self.project, "commit", "-m", message)
        git(self.project, "push", "origin", "main")
        return git(self.project, "rev-parse", "HEAD")

    def seed_asset(self, path="Assets/Icon.png", guid=ORIGINAL_GUID, blob=b"original contents"):
        self.write(path, blob)
        self.write(path + ".meta", metadata(guid))

    def remove(self, path):
        (self.project / path).unlink()

    def prepare(self, **options):
        return {"task_id": self.task_id, **self.workspace.prepare(self.ctx, self.branch, **options)}

    def repair(self, commit):
        return self.workspace.repair_baseline_asset_meta(self.ctx, commit).restored

    def start_compile_only_rework(self):
        task = self.prepare(repair_baseline=True)
        self.write("hello.txt", b"approved visual change\n")
        task.update(workflow_id="game-feature-lite", workflow_mode="staged-feature",
                    implementation_attempt=1, rework_feedback="Adjust the greeting",
                    rework_base_tree=self.workspace.snapshot(self.ctx, task).tree, project_rules="",
                    requirement="Change the greeting", plan="Update the notes", acceptance_criteria=["Review visually"],
                    planning={"manual_validation": "Inspect the greeting", "manual_reason": "Visual only", "spec": ""})
        self.ctx.task, self.ctx.save = task, task.update
        self.ctx.job = {"action": "rework"}
        self.ctx.settings = self.workspace.cfg
        self.ctx.workspace = SimpleNamespace(git=self.workspace, agent=Mock())
        self.ctx.workspace.agent.execute.return_value = {"success": True, "summary": "No edits"}
        return DevelopmentWorker.__new__(DevelopmentWorker)

    def test_lite_checkpoint_messages_fall_back_to_current_paths(self):
        task = self.prepare(repair_baseline=True)
        self.write("earlier.txt", b"previous round")
        git(self.project, "add", "earlier.txt")
        git(self.project, "commit", "-m", "Previous round")
        parent = git(self.project, "rev-parse", "HEAD")
        task.update(working_commit=parent, git_naming_version=2, implementation_attempt=1,
                    git_naming={"git_title": "更新问候语", "git_branch": self.branch})
        self.write("hello.txt", b"current round")
        snapshot = self.workspace.snapshot(self.ctx, task)
        self.ctx.task = task
        self.ctx.workspace = SimpleNamespace(git=self.workspace)
        worker = DevelopmentWorker.__new__(DevelopmentWorker)
        worker.cfg = SimpleNamespace(secrets=("fixture-token",))
        message = getattr(worker, "lite_checkpoint_message", None)
        self.assertTrue(callable(message), "verified commits support round-specific subjects")

        bound = {"subject": "更换问候语", "parent": parent, "tree": snapshot.tree, "attempt": 1}
        cases = ({}, {**bound, "subject": 42}, {**bound, "subject": "使用 fixture-token"},
                 {**bound, "subject": "使用 fixture-\u202etoken"}, {**bound, "subject": "ghp_" + "Q" * 36},
                 {**bound, "parent": task["base_commit"]},
                 {**bound, "tree": "0" * 40}, {**bound, "attempt": 0})
        for summary in cases:
            with self.subTest(summary=summary):
                task["implementation_result"] = {"git_summary": summary}
                self.assertEqual(message(self.ctx, snapshot, parent).splitlines()[0], "返工：更新 hello.txt")

        task["implementation_result"] = {"git_summary": {**bound, "subject": " 修正\n问候语\u202e条件 "}}
        self.assertEqual(message(self.ctx, snapshot, parent).splitlines()[0], "返工：修正 问候语条件")

    def test_compile_repair_gets_round_paths_when_the_agent_omitted_its_summary(self):
        import json

        worker = self.start_compile_only_rework()
        worker.cfg = SimpleNamespace(secrets=())
        self.ctx.task.update(git_naming_version=2, flexible_development=True, implementation_attempt=0)

        def implement(ctx, prompt, **kwargs):
            self.write("hello.txt", b"changed round greeting")
            return {"success": True, "summary": "", "git_subject": None}

        agent = self.ctx.workspace.agent
        agent.execute.side_effect = implement
        worker.agent_implementation(self.ctx)
        worker.agent_implementation(self.ctx, {"kind": "compile_failed"})
        prompt = agent.execute.call_args.args[1]
        briefing = json.loads(prompt.rsplit("\n\n", 1)[1])
        self.assertEqual(briefing["previous_implementation_paths"], ["hello.txt"])

    def test_compile_only_rework_rejects_an_unassociated_edit_before_the_agent(self):
        worker = self.start_compile_only_rework()
        self.write("elsewhere.txt", b"unassociated change")
        with self.assertRaises(StageError) as error:
            worker.stage_fix(self.ctx)
        self.assertEqual(error.exception.kind, "workspace_changed")
        self.ctx.workspace.agent.execute.assert_not_called()

    def test_compile_only_rework_requires_changes_since_the_reviewed_candidate(self):
        worker = self.start_compile_only_rework()
        with self.assertRaises(StageError) as error:
            worker.stage_fix(self.ctx)
        self.assertEqual(error.exception.kind, "no_changes")
        self.assertIsNone(self.ctx.task.get("revision"))

    def test_prepare_for_repair_checks_out_the_fetched_base(self):
        self.write("Assets/New.png", b"new contents")
        commit = self.commit_main()

        task = self.prepare(repair_baseline=True)

        self.assertEqual(task["base_commit"], commit)
        self.assertEqual(git(self.project, "branch", "--show-current"), self.branch)
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_prepare_retry_hydrates_only_the_recorded_submodule_head(self):
        module = self.root / "dependency"
        git(self.root, "init", "--initial-branch=main", str(module))
        (module / "asset.txt").write_text("old\n")
        git(module, "add", "asset.txt")
        git(module, "commit", "-m", "Original dependency")
        git(self.project, "-c", "protocol.file.allow=always", "submodule", "add", str(module), "Packages/Fixture")
        self.commit_main("Track dependency")
        checkout = self.project / "Packages/Fixture"
        original = git(checkout, "rev-parse", "HEAD")
        (module / "asset.txt").write_text("new\n")
        git(module, "commit", "-am", "Upgrade dependency")
        target = git(module, "rev-parse", "HEAD")
        git(checkout, "fetch", "origin")
        author = self.root / "author"
        git(self.root, "clone", str(self.remote), str(author))
        git(author, "update-index", "--cacheinfo", f"160000,{target},Packages/Fixture")
        git(author, "commit", "-m", "Update dependency")
        git(author, "push", "origin", "main")
        selected = git(author, "rev-parse", "HEAD")
        with patch.object(self.workspace, "hydrate_checkout", side_effect=StageError("git_failed", "interrupted")):
            with self.assertRaisesRegex(StageError, "interrupted"):
                self.prepare(repair_baseline=True)
        self.assertEqual(git(self.project, "rev-parse", "HEAD"), selected)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), original)

        (checkout / "asset.txt").write_text("operator edit\n")
        with self.assertRaises(StageError):
            self.prepare(repair_baseline=True)
        git(checkout, "add", "asset.txt")
        with self.assertRaises(StageError):
            self.prepare(repair_baseline=True)
        self.assertEqual((checkout / "asset.txt").read_text(), "operator edit\n")
        git(checkout, "commit", "-m", "Operator commit")
        foreign = git(checkout, "rev-parse", "HEAD")
        with self.assertRaises(StageError):
            self.prepare(repair_baseline=True)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), foreign)

        git(checkout, "switch", "--detach", original)
        git(self.project, "add", "--", "Packages/Fixture")
        with self.assertRaises(StageError):
            self.prepare(repair_baseline=True)
        git(self.project, "restore", "--staged", "--", "Packages/Fixture")
        self.assertEqual(self.prepare(repair_baseline=True)["base_commit"], selected)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), target)
        self.assertEqual((checkout / "asset.txt").read_text(), "new\n")
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_recovers_exact_asset_and_folder_meta_from_history(self):
        self.seed_asset("Assets/Art/Icon.png")
        self.write("Assets/Art.meta", metadata(OTHER_GUID))
        self.commit_main("Import art")
        self.remove("Assets/Art/Icon.png.meta")
        self.remove("Assets/Art.meta")
        self.write("Assets/.hidden/scratch.txt", b"outside scope")
        commit = self.commit_main("Remove metadata")

        task = self.prepare(repair_baseline=True)
        paths = self.repair(commit)

        self.assertEqual(paths, ["Assets/Art.meta", "Assets/Art/Icon.png.meta"])
        self.assertEqual((self.project / paths[0]).read_bytes(), metadata(OTHER_GUID))
        self.assertEqual((self.project / paths[1]).read_bytes(), metadata(ORIGINAL_GUID))
        snapshot = self.workspace.snapshot(self.ctx, task, check_meta=True)
        repair = self.workspace.commit(self.ctx, task, snapshot, "Restore art metadata")
        self.workspace.assert_baseline_asset_meta(self.ctx, repair)
        self.assertEqual(git(self.remote, "rev-parse", "main"), commit)

    def test_bad_guid_format_keeps_other_import_settings(self):
        git(self.project, "config", "core.autocrlf", "false")
        self.seed_asset()
        self.commit_main("Import asset")
        corrupt = (f"fileFormatVersion: 2\r\nguid:  {ORIGINAL_GUID}\r\n"
                   "TextureImporter:\r\n  isReadable: 1\r\n").encode()
        self.write("Assets/Icon.png.meta", corrupt)
        commit = self.commit_main("Change import settings and corrupt GUID spacing")
        self.prepare(repair_baseline=True)

        self.assertEqual(self.repair(commit), ["Assets/Icon.png.meta"])
        self.assertEqual((self.project / "Assets/Icon.png.meta").read_bytes(),
                         corrupt.replace(b"guid:  ", b"guid: "))

    def test_recovers_a_missing_guid_line_when_other_fields_match_history(self):
        self.seed_asset()
        self.commit_main("Import asset")
        original = metadata(ORIGINAL_GUID)
        self.write("Assets/Icon.png.meta", original.replace(f"guid: {ORIGINAL_GUID}\n".encode(), b""))
        commit = self.commit_main("Remove GUID line")
        self.prepare(repair_baseline=True)

        self.assertEqual(self.repair(commit), ["Assets/Icon.png.meta"])
        self.assertEqual((self.project / "Assets/Icon.png.meta").read_bytes(), original)

    def test_resumes_a_partially_written_repair(self):
        self.seed_asset("Assets/First.png", THIRD_GUID)
        self.seed_asset("Assets/Icon.png")
        self.commit_main("Import assets")
        self.remove("Assets/First.png.meta")
        self.remove("Assets/Icon.png.meta")
        commit = self.commit_main("Remove metadata")
        self.prepare(repair_baseline=True)
        self.write("Assets/First.png.meta", metadata(THIRD_GUID))

        self.assertEqual(self.repair(commit), ["Assets/First.png.meta", "Assets/Icon.png.meta"])
        self.assertEqual((self.project / "Assets/Icon.png.meta").read_bytes(), metadata(ORIGINAL_GUID))

    def test_blocks_repair_if_meta_destination_has_a_tracked_directory(self):
        self.seed_asset("Assets/First.png", THIRD_GUID)
        self.seed_asset("Assets/Icon.png")
        self.commit_main("Import assets")
        self.remove("Assets/First.png.meta")
        self.remove("Assets/Icon.png.meta")
        self.write("Assets/Icon.png.meta/record.txt", b"obstructed")
        self.write("Assets/Icon.png.meta/record.txt.meta", metadata(OTHER_GUID))
        commit = self.commit_main("Obstruct a metadata destination")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.repair(commit)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertIn("Assets/Icon.png.meta", str(error.exception))
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_format_repair_rejects_a_different_well_formed_guid_in_the_broken_line(self):
        self.seed_asset()
        self.commit_main("Import asset")
        malformed = f"fileFormatVersion: 2\nguid:  {OTHER_GUID}\n".encode()
        self.write("Assets/Icon.png.meta", malformed)
        commit = self.commit_main("Different GUID has bad spacing")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.repair(commit)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertEqual((self.project / "Assets/Icon.png.meta").read_bytes(), malformed)

    def test_blocks_restoration_for_a_new_asset_with_old_path_and_content(self):
        self.seed_asset()
        self.commit_main("Import asset")
        self.remove("Assets/Icon.png")
        self.remove("Assets/Icon.png.meta")
        self.commit_main("Remove the original asset")
        self.write("Assets/Icon.png", b"original contents")
        commit = self.commit_main("Import new asset with the same bytes")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.repair(commit)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertIn("Assets/Icon.png.meta", str(error.exception))
        self.assertFalse((self.project / "Assets/Icon.png.meta").exists())

    def test_blocks_restoration_after_the_asset_was_replaced_when_meta_was_lost(self):
        self.seed_asset()
        self.commit_main("Import asset")
        self.remove("Assets/Icon.png.meta")
        self.write("Assets/Icon.png", b"new contents")
        commit = self.commit_main("Replace the asset with different content")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.repair(commit)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertFalse((self.project / "Assets/Icon.png.meta").exists())

    def test_does_not_generate_a_guid_for_new_art_in_a_mixed_commit(self):
        self.write("Assets/New.png", b"new art")
        self.seed_asset("Assets/Scene.prefab", blob=b"guid: " + ORIGINAL_GUID.encode())
        commit = self.commit_main("Add an icon along with a serialized prefab")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.workspace.repair_baseline_asset_meta(self.ctx, commit, allow_import=True)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertFalse((self.project / "Assets/New.png.meta").exists())

    def test_does_not_generate_a_guid_if_a_merged_branch_had_metadata(self):
        git(self.project, "switch", "-c", "art-topic")
        self.seed_asset()
        git(self.project, "add", "Assets")
        git(self.project, "commit", "-m", "Import art with its original metadata")
        git(self.project, "rm", "Assets/Icon.png.meta")
        git(self.project, "commit", "-m", "Remove metadata from the topic")
        git(self.project, "switch", "main")
        git(self.project, "merge", "--no-ff", "--no-edit", "art-topic")
        git(self.project, "push", "origin", "main")
        base = git(self.project, "rev-parse", "HEAD")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.workspace.repair_baseline_asset_meta(self.ctx, base, allow_import=True)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")

    def test_does_not_accept_a_generated_guid_already_owned_by_another_asset(self):
        self.seed_asset()
        self.commit_main("Import original art")
        self.write("Assets/New.png", b"new art")
        base = self.commit_main("Add an icon without metadata")
        task = self.prepare(repair_baseline=True)
        self.write("Assets/New.png.meta", metadata(ORIGINAL_GUID))
        snapshot = self.workspace.snapshot(self.ctx, task)

        with self.assertRaises(StageError) as error:
            self.workspace.check_imported_asset_meta(self.ctx, base, snapshot.tree, ["Assets/New.png.meta"])

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertIn("Assets/Icon.png.meta", str(error.exception))

    def test_blocks_multiple_history_guids_for_the_same_asset(self):
        self.seed_asset()
        self.commit_main("Import asset")
        self.write("Assets/Icon.png.meta", metadata(OTHER_GUID))
        self.commit_main("Assign a second GUID")
        self.remove("Assets/Icon.png.meta")
        commit = self.commit_main("Remove the identifying metadata")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.repair(commit)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertIn("Assets/Icon.png.meta", str(error.exception))
        self.assertFalse((self.project / "Assets/Icon.png.meta").exists())

    def test_malformed_history_still_provides_evidence_of_a_competing_guid(self):
        self.seed_asset()
        self.commit_main("Import asset")
        self.write("Assets/Icon.png.meta", metadata(OTHER_GUID).replace(b"guid: ", b"guid:  "))
        self.commit_main("Assign a second GUID with bad formatting")
        self.remove("Assets/Icon.png.meta")
        commit = self.commit_main("Remove the conflicting metadata")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.repair(commit)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertIn("multiple GUIDs", str(error.exception))
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_interrupted_write_keeps_the_baseline_metadata_available_for_retry(self):
        self.seed_asset()
        self.commit_main("Import asset")
        malformed = metadata(ORIGINAL_GUID).replace(b"guid: ", b"guid:  ")
        self.write("Assets/Icon.png.meta", malformed)
        commit = self.commit_main("Corrupt GUID spacing")
        self.prepare(repair_baseline=True)
        destination = self.project / "Assets/Icon.png.meta"
        write_bytes = Path.write_bytes

        def interrupt_write(path, content):
            write_bytes(path, content[:10])
            raise OSError("simulated interruption during metadata write")

        with patch.object(Path, "write_bytes", interrupt_write):
            with self.assertRaisesRegex(OSError, "simulated interruption"):
                self.repair(commit)

        self.assertEqual(destination.read_bytes(), malformed)
        self.assertEqual(git(self.project, "status", "--porcelain"), "")
        self.assertEqual(self.repair(commit), ["Assets/Icon.png.meta"])
        self.assertEqual(destination.read_bytes(), metadata(ORIGINAL_GUID))

    def test_blocks_reused_guid_without_writing_other_valid_repairs(self):
        self.seed_asset("Assets/First.png", THIRD_GUID)
        self.seed_asset("Assets/Icon.png")
        self.commit_main("Import two assets")
        self.remove("Assets/First.png.meta")
        self.remove("Assets/Icon.png.meta")
        self.seed_asset("Assets/Other.png", ORIGINAL_GUID.upper())
        commit = self.commit_main("Move a GUID to another asset")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.repair(commit)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertIn("Assets/Other.png.meta", str(error.exception))
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_blocks_guid_collision_between_two_proposed_restorations(self):
        self.seed_asset("Assets/First.png")
        self.seed_asset("Assets/Icon.png")
        self.commit_main("Import two assets with a duplicate GUID")
        self.remove("Assets/First.png.meta")
        self.remove("Assets/Icon.png.meta")
        commit = self.commit_main("Remove both metadata files")
        self.prepare(repair_baseline=True)

        with self.assertRaises(StageError) as error:
            self.repair(commit)

        self.assertEqual(error.exception.kind, "baseline_asset_metadata")
        self.assertIn("Assets/Icon.png.meta", str(error.exception))
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def local_checkpoint(self, task):
        self.write("design.md", b"design evidence\n")
        snapshot = self.workspace.snapshot(self.ctx, task)
        return self.workspace.commit(self.ctx, task, snapshot, "Record design")

    def test_snapshot_displays_cumulative_changes_from_base_with_working_checkout(self):
        task = self.prepare()
        task["working_commit"] = self.local_checkpoint(task)
        self.write("hello.txt", b"new\n")

        snapshot = self.workspace.snapshot(self.ctx, task)

        self.assertEqual(snapshot.changes, [{"path": "design.md", "status": "A"},
                                            {"path": "hello.txt", "status": "M"}])
        diff = self.workspace.diff(self.ctx, task, snapshot)
        self.assertIn(b"+design evidence", diff)
        self.assertIn(b"+new", diff)
        commit = self.workspace.commit(self.ctx, task, snapshot, "Implement feature")
        self.assertEqual(git(self.project, "rev-parse", commit + "^"), task["working_commit"])

    def test_snapshot_keeps_deletions_from_prior_local_commits(self):
        task = self.prepare()
        self.remove("hello.txt")
        snapshot = self.workspace.snapshot(self.ctx, task)
        task["working_commit"] = self.workspace.commit(self.ctx, task, snapshot, "Remove old content")
        self.write("design.md", b"design evidence\n")

        snapshot = self.workspace.snapshot(self.ctx, task)
        commit = self.workspace.commit(self.ctx, task, snapshot, "Record design")

        self.assertEqual(snapshot.changes, [{"path": "design.md", "status": "A"},
                                            {"path": "hello.txt", "status": "D"}])
        self.assertEqual(git(self.project, "diff", "--name-status", commit + "^", commit), "A\tdesign.md")

    def test_adopts_checkpoint_from_working_checkout(self):
        task = self.prepare()
        task["working_commit"] = self.local_checkpoint(task)
        self.write("hello.txt", b"new\n")
        git(self.project, "add", "hello.txt")
        tree = git(self.project, "write-tree")
        git(self.project, "reset", "--mixed", "HEAD")
        commit = git(self.project, "commit-tree", tree, "-p", task["working_commit"], "-m", "Implement feature")

        self.workspace.adopt_checkpoint(self.ctx, {**task, "approved_revision": tree}, commit)

        self.assertEqual(git(self.project, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_first_publish_uses_an_explicit_empty_remote_lease_at_a_local_parent(self):
        task = self.prepare()
        parent = self.local_checkpoint(task)
        tree = git(self.project, "rev-parse", "HEAD^{tree}")
        commit = git(self.project, "commit-tree", tree, "-p", parent, "-m", "Publish candidate")
        receipt = {"commit_sha": commit, "parent": parent, "confirmed": False, "previous_remote": ""}

        self.workspace.confirm_checkpoint(self.ctx, task, receipt)

        self.assertEqual(git(self.remote, "rev-parse", self.branch), commit)

    def test_next_publish_can_expect_a_remote_tip_older_than_its_local_parent(self):
        task = self.prepare()
        previous = self.local_checkpoint(task)
        git(self.project, "push", "origin", self.branch)
        self.write("hello.txt", b"intermediate\n")
        git(self.project, "commit", "-am", "Local checkpoint")
        parent = git(self.project, "rev-parse", "HEAD")
        tree = git(self.project, "rev-parse", "HEAD^{tree}")
        commit = git(self.project, "commit-tree", tree, "-p", parent, "-m", "Publish candidate")
        receipt = {"commit_sha": commit, "parent": parent, "confirmed": False, "previous_remote": previous}

        self.workspace.confirm_checkpoint(self.ctx, task, receipt)

        self.assertEqual(git(self.remote, "rev-parse", self.branch), commit)

    def test_publish_rejects_rewriting_the_recorded_remote_tip(self):
        task = self.prepare()
        published = self.local_checkpoint(task)
        git(self.project, "push", "origin", self.branch)
        git(self.project, "reset", "--hard", task["base_commit"])
        self.write("different.md", b"other design\n")
        git(self.project, "add", "different.md")
        git(self.project, "commit", "-m", "Record a different design")
        parent = git(self.project, "rev-parse", "HEAD")
        tree = git(self.project, "rev-parse", "HEAD^{tree}")
        commit = git(self.project, "commit-tree", tree, "-p", parent, "-m", "Publish candidate")
        receipt = {"commit_sha": commit, "parent": parent, "confirmed": False, "previous_remote": published}

        with self.assertRaises(StageError) as error:
            self.workspace.confirm_checkpoint(self.ctx, task, receipt)

        self.assertEqual(error.exception.kind, "push_conflict")
        self.assertEqual(git(self.remote, "rev-parse", self.branch), published)
