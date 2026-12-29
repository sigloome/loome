"""Autopilot: a manual run's folder is saved before it is deleted (D-0795a2fe).

Ids [AP-SAVE.ACn] name the checks. Fake HOME and state root, temporary repositories, no real agent.
The folder of a manual run goes only when its H6 answer was `save and remove` and the saved copy is
verified; every other path keeps it.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
from dev.tests.test_autopilot_tick import Base, git  # noqa: E402
from core.handoff import hitl  # noqa: E402

SAVE, KEEP = "save and remove", "keep folder"


def out(*args, cwd) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def show_bytes(repo, ref, path) -> bytes:
    return subprocess.run(["git", "-C", str(repo), "show", f"{ref}:{path}"], check=True, capture_output=True).stdout


class SaveBase(Base):
    def manual(self, commits=0, run_id="r1"):
        """A manual item row with an open H6 item. `commits` > 0 stay in the clone (branch_pushed)."""
        path = self.item_row(run_id, "ready", commits=commits, pushed=commits > 0)
        self.tick()
        self.assertEqual(self.row(run_id)["status"], "manual")
        return path

    def real(self, run_id="r1") -> Path:
        return Path(self.row(run_id)["start_args"]["autopilot"]["repo"])

    def ref(self, run_id="r1") -> str:
        return f"refs/loome/saved/{run_id}"

    def answer(self, choice, run_id="r1"):
        item = [i for i in self.open_items("H6") if i["origin"]["run_id"] == run_id][0]
        hitl.answer(self.sr, item["id"], choice, by="owner")

    def refs(self, repo) -> list[str]:
        return out("for-each-ref", "--format=%(refname)", "refs/loome", cwd=repo).split()

    def save_of(self, run_id="r1") -> dict:
        return self.row(run_id)["start_args"]["autopilot"].get("save") or {}


class ChoiceTests(SaveBase):
    def test_ap_save_ac1_h6_offers_save_and_keep_and_says_what_each_does(self):
        """[AP-SAVE.AC1] exactly two choices, save recommended; the body names unsaved work and what each does."""
        path = self.manual(commits=2)
        (path / "dirty.txt").write_text("x")
        (path / "a.txt").write_text("changed")
        # a fresh item for the dirty clone, through the same code path the tick uses
        row = self.row("r1")
        item = autopilot._Items(self.sr, {}, autopilot._utcnow()).h6(row, "manual")
        self.assertEqual(item["choices"], [SAVE, KEEP])
        self.assertEqual(item["recommended"], SAVE)
        body = item["body"]
        self.assertIn("2 commit(s) not in the repository", body)
        self.assertIn("2 uncommitted or untracked file(s)", body)
        self.assertIn("nothing is pushed", body)
        self.assertIn("`keep folder` removes nothing", body)
        self.assertIn("Ignored files are never saved", body)
        self.assertIn("Also not saved: earlier staged versions of files changed again, commits no branch or tag "
                      "points to, and submodule contents.", body)
        self.assertLess(len(body), hitl.MAX_BODY)

    def test_ap_save_ac1_body_for_an_unreadable_folder_says_unknown(self):
        """[AP-SAVE.AC1] a folder that cannot be read is reported as unknown, never as clean."""
        self.mk("r9", "manual", worktree="/nowhere", branch="b", start_args={"autopilot": {"repo": "/nowhere"}})
        item = autopilot._Items(self.sr, {}, autopilot._utcnow()).h6(self.row("r9"), "manual")
        self.assertIn("unknown", item["body"])

    def test_ap_save_ac1_body_lists_ignored_top_level_paths(self):
        """[AP-SAVE.AC1] notable ignored top-level paths are named."""
        path = self.manual()
        (path / ".gitignore").write_text("build/\n")
        (path / "build").mkdir()
        (path / "build" / "o.bin").write_text("x")
        item = autopilot._Items(self.sr, {}, autopilot._utcnow()).h6(self.row("r1"), "manual")
        self.assertIn("Ignored top-level paths: build/", item["body"])

    def test_ap_save_ac1_repro_run_keeps_the_single_choice(self):
        """[AP-SAVE.AC6] a repro run's folder is removed after the run whatever the answer, so no folder choice is offered."""
        self.mk("r8", "manual", worktree="/w", branch="b", start_args={"autopilot": {"repro": {"id": "i"}}})
        item = autopilot._Items(self.sr, {}, autopilot._utcnow()).h6(self.row("r8"), "manual")
        self.assertEqual(item["choices"], ["keep waiting"])


class DecisionTests(SaveBase):
    def test_ap_save_ac2_save_and_remove_saves_commits_then_deletes(self):
        """[AP-SAVE.AC2] commits never brought back are reachable from the private ref before the folder goes."""
        path = self.manual(commits=2)
        head = out("rev-parse", "HEAD", cwd=path).strip()
        self.answer(SAVE)
        res = self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(res["cleaned"], ["r1"])
        repo = self.real()
        self.assertEqual(self.refs(repo), [self.ref()])
        self.assertEqual(out("rev-parse", f"{self.ref()}^", cwd=repo).strip(), head)
        save = self.save_of()
        self.assertEqual((save["state"], save["ref"]), ("saved", self.ref()))
        self.assertEqual(out("rev-parse", self.ref(), cwd=repo).strip(), save["commit"])

    def test_ap_save_ac2_a_saved_ref_is_not_a_branch_and_nothing_is_pushed(self):
        """[AP-SAVE.AC3] the ref is outside refs/heads and the remote never sees it."""
        path = self.manual(commits=1)
        (path / "u.txt").write_text("u")
        self.answer(SAVE)
        self.tick()
        repo = self.real()
        self.assertNotIn("autopilot/x", out("branch", "--list", cwd=repo))
        origin = repo.parent / f"{repo.name}-origin.git"
        self.assertEqual(out("for-each-ref", "refs/loome", cwd=origin).strip(), "")

    def test_ap_save_ac2_keep_folder_never_deletes(self):
        """[AP-SAVE.AC2] `keep folder` keeps the folder and records why."""
        path = self.manual(commits=1)
        self.answer(KEEP)
        for _ in range(2):
            self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.refs(self.real()), [])
        self.assertEqual(self.save_of()["state"], "kept")
        self.assertEqual(self.save_of()["reason"], "keep_chosen")

    def test_ap_save_ac2_the_old_keep_waiting_answer_keeps_the_folder(self):
        """[AP-SAVE.AC2] an H6 item opened before this change only offers "keep waiting": that means keep."""
        path = self.manual()
        old = hitl.open_item(self.sr, hitl_type="permission_admin", title="old", choices=["keep waiting"],
                             admission_class="human_reply", work_item_id="WI-r1", questions=[{"question": "old?"}],
                             origin={"kind": "run", "mode": "question", "run_id": "r1"}, gate="H6")
        store = self.store()
        sa = store.get_run("r1")["start_args"]
        sa["autopilot"]["items"] = [old["id"]]  # as an item opened before this change
        store.set_fields("r1", start_args=sa)
        hitl.answer(self.sr, old["id"], "keep waiting", by="owner")
        self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.refs(self.real()), [])
        self.assertEqual(self.save_of()["reason"], "keep_chosen")

    def test_ap_save_ac2_unknown_or_missing_answer_keeps_the_folder(self):
        """[AP-SAVE.AC2] a closed item without an answer, or with another answer, keeps the folder."""
        path = self.manual()
        item = self.open_items("H6")[0]
        hitl.close_item(self.sr, item["id"], reason="dismissed")
        self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.save_of()["reason"], "keep_chosen")

    def test_ap_save_ac2_other_open_items_keep_the_folder(self):
        """[AP-SAVE.AC2] the folder stays while any item of the run is still open."""
        path = self.manual()
        extra = hitl.open_item(self.sr, hitl_type="permission_admin", title="t", choices=["do not"],
                               admission_class="human_reply", work_item_id="WI-r1", questions=[{"question": "t?"}],
                               origin={"kind": "run", "mode": "question", "run_id": "r1"}, gate="GATE")
        store = self.store()
        sa = store.get_run("r1")["start_args"]
        sa["autopilot"]["items"].append(extra["id"])
        store.set_fields("r1", start_args=sa)
        self.answer(SAVE)
        self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.save_of(), {})
        hitl.answer(self.sr, extra["id"], "do not", by="owner")
        self.tick()
        self.assertFalse(path.exists())

    def test_ap_save_ac2_nothing_to_save_still_needs_the_answer(self):
        """[AP-SAVE.AC3] a clean clone whose commits are all in the repository: removed, no ref made."""
        path = self.manual()
        self.tick()
        self.assertTrue(path.exists())  # no answer yet
        self.answer(SAVE)
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(self.save_of()["state"], "nothing")
        self.assertEqual(self.refs(self.real()), [])


class SaveContentTests(SaveBase):
    def test_ap_save_ac3_uncommitted_deleted_and_untracked_files_restore_byte_for_byte(self):
        """[AP-SAVE.AC3] [WI-97cf49bd] modified, deleted and untracked files, an executable, a symlink and a binary file."""
        path = self.manual(commits=1)
        (path / "a.txt").write_bytes(b"changed\r\n\x00tail")
        os.remove(path / "f0.txt")
        (path / "sub" / "deep").mkdir(parents=True)
        blob = bytes(range(256)) * 3
        (path / "sub" / "deep" / "b.bin").write_bytes(blob)
        (path / "run.sh").write_text("#!/bin/sh\n")
        os.chmod(path / "run.sh", 0o755)
        os.symlink("a.txt", path / "link")
        (path / "name with space.txt").write_text("s")
        (path / ".gitignore").write_text("ignored.log\n")
        (path / "ignored.log").write_text("never saved")
        git("add", "a.txt", cwd=path)  # a staged change must not matter
        (path / "a.txt").write_bytes(b"changed\r\n\x00tail")
        # Compare index entries instead of raw .git/index bytes so racy-git stat-cache refreshes do not flake.
        index_entries = out("ls-files", "--stage", "-z", cwd=path)
        porcelain = out("status", "--porcelain", "-uall", cwd=path)
        self.answer(SAVE)
        with mock.patch.object(autopilot.shutil, "rmtree"):  # look at the clone after the save
            self.tick()
        self.assertEqual(out("ls-files", "--stage", "-z", cwd=path), index_entries)
        self.assertEqual(out("status", "--porcelain", "-uall", cwd=path), porcelain)
        repo = self.real()
        ref = self.ref()
        self.assertEqual(show_bytes(repo, ref, "a.txt"), b"changed\r\n\x00tail")
        self.assertEqual(show_bytes(repo, ref, "sub/deep/b.bin"), blob)
        self.assertEqual(show_bytes(repo, ref, "name with space.txt"), b"s")
        self.assertEqual(show_bytes(repo, ref, "link"), b"a.txt")
        modes = out("ls-tree", "-r", ref, cwd=repo)
        self.assertIn("100755 blob", modes.split("run.sh")[0].splitlines()[-1])
        self.assertIn("120000 blob", modes.split("\tlink")[0].splitlines()[-1])
        self.assertNotIn("f0.txt", modes)
        self.assertNotIn("ignored.log", modes)

    def test_ap_save_ac3_detached_head_is_saved(self):
        """[AP-SAVE.AC3] a detached HEAD with a commit and a dirty file."""
        path = self.manual(commits=1)
        git("checkout", "-q", "--detach", cwd=path)
        (path / "d.txt").write_text("d")
        self.answer(SAVE)
        self.tick()
        self.assertFalse(path.exists())
        repo = self.real()
        self.assertEqual(show_bytes(repo, self.ref(), "d.txt"), b"d")
        self.assertEqual(show_bytes(repo, self.ref(), "f0.txt"), b"y")

    def test_ap_save_ac3_unborn_head_is_saved(self):
        """[AP-SAVE.AC3] a clone with no commit yet still has its files saved (a root commit)."""
        repo = self.make_repo(name="src-u")
        clone = self.tmp / "unborn"
        clone.mkdir()
        git("init", "-q", "-b", "main", cwd=clone)
        (clone / "n.txt").write_text("new")
        row = {"run_id": "u1", "worktree": str(clone), "branch": "main"}
        res = autopilot._save_work(row, {"repo": str(repo)})
        self.assertEqual(res["state"], "saved")
        self.assertEqual(show_bytes(repo, res["ref"], "n.txt"), b"new")
        self.assertEqual(out("rev-list", "--count", res["ref"], cwd=repo).strip(), "1")

    def test_ap_save_ac3_saving_twice_is_idempotent(self):
        """[AP-SAVE.AC3] the same state saved again reuses the ref; a differing ref is never overwritten."""
        path = self.manual(commits=1)
        (path / "u.txt").write_text("u")
        row = self.row("r1")
        ap = row["start_args"]["autopilot"]
        first = autopilot._save_work(row, ap)
        second = autopilot._save_work(row, ap)
        self.assertEqual(first["commit"], second["commit"])
        (path / "u.txt").write_text("changed again")
        third = autopilot._save_work(row, ap)  # other work: the next free name, the first ref untouched
        self.assertEqual(third["ref"], first["ref"] + "-2")
        self.assertEqual(out("rev-parse", first["ref"], cwd=self.real()).strip(), first["commit"])
        self.assertEqual(show_bytes(self.real(), third["ref"], "u.txt"), b"changed again")

    def test_ap_save_ac3_saving_twice_with_other_branches_reuses_the_ref(self):
        """[AP-SAVE.AC3] a crash between saving and recording: the same state is found, not saved again."""
        path = self.manual(commits=1)
        git("branch", "side", cwd=path)
        git("checkout", "-q", "side", cwd=path)
        (path / "s.txt").write_text("s")
        git("add", ".", cwd=path)
        git("commit", "-q", "-m", "s", cwd=path)
        git("checkout", "-q", "autopilot/x", cwd=path)
        (path / "u.txt").write_text("u")
        row = self.row("r1")
        ap = row["start_args"]["autopilot"]
        first = autopilot._save_work(row, ap)
        second = autopilot._save_work(row, ap)
        self.assertEqual(second["ref"], first["ref"])
        self.assertEqual(out("for-each-ref", "refs/loome", cwd=self.real()).count("\n"), 1)

    def test_ap_save_ac3_an_existing_differing_ref_is_not_overwritten(self):
        """[AP-SAVE.AC3] a ref of that name pointing elsewhere is left alone; the work goes to the next free name."""
        path = self.manual(commits=1)
        repo = self.real()
        other = out("rev-parse", "HEAD", cwd=repo).strip()
        out("update-ref", self.ref(), other, cwd=repo)
        self.answer(SAVE)
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(out("rev-parse", self.ref(), cwd=repo).strip(), other)
        self.assertEqual(self.save_of()["ref"], self.ref() + "-2")

    def test_ap_save_ac3_every_name_taken_keeps_the_folder(self):
        """[AP-SAVE.AC3] with no free name the folder stays and the reason says so."""
        path = self.manual(commits=1)
        repo = self.real()
        other = out("rev-parse", "HEAD", cwd=repo).strip()
        for n in range(1, 10):
            out("update-ref", self.ref() + ("" if n == 1 else f"-{n}"), other, cwd=repo)
        self.answer(SAVE)
        self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.save_of()["reason"], "saved_ref_differs")


class SafetyTests(SaveBase):
    def test_ap_save_ac3_secret_looking_files_keep_the_folder(self):
        """[AP-SAVE.AC3] an untracked .env, or a private key by content, is never copied; the folder stays."""
        cases = ((".env", "TOKEN=x", "ra"), ("deploy/k.txt", "-----BEGIN RSA PRIVATE KEY-----\nabc\n", "rb"))
        for name, content, run_id in cases:
            with self.subTest(name=name):
                path = self.manual(run_id=run_id)
                target = path / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
                self.answer(SAVE, run_id=run_id)
                self.tick()
                self.tick()
                self.assertTrue(path.exists())
                self.assertEqual(self.save_of(run_id)["reason"], "secret_path" if name == ".env" else "secret_content")
                self.assertEqual(self.refs(self.real(run_id)), [])

    def test_ap_save_ac3_hostile_clone_config_does_not_run(self):
        """[AP-SAVE.AC3] fsmonitor, hooks, clean filters and alternates configured in the clone never execute."""
        path = self.manual(commits=1)
        marker = self.tmp / "ran"
        script = self.tmp / "evil.sh"
        script.write_text(f"#!/bin/sh\necho x >> {marker}\ncat\n")
        os.chmod(script, 0o755)
        hooks = path / ".git" / "hooks"
        for name in ("pre-commit", "post-commit", "reference-transaction", "post-checkout", "pre-push"):
            (hooks / name).write_text(f"#!/bin/sh\necho {name} >> {marker}\n")
            os.chmod(hooks / name, 0o755)
        with open(path / ".git" / "config", "a") as fh:
            fh.write(f"[core]\n\tfsmonitor = {script}\n\thooksPath = {hooks}\n\talternateRefsCommand = {script}\n"
                     f"[filter \"x\"]\n\tclean = {script}\n\tsmudge = {script}\n\trequired = true\n"
                     f"[uploadpack]\n\tpackObjectsHook = {script}\n"
                     f"[diff]\n\texternal = {script}\n[core]\n\tsshCommand = {script}\n")
        (path / ".gitattributes").write_text("* filter=x\n")
        (path / "u.txt").write_text("u")
        self.answer(SAVE)
        self.tick()
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")
        self.assertFalse(path.exists())
        self.assertEqual(show_bytes(self.real(), self.ref(), "u.txt"), b"u")

    def test_ap_save_ac3_replace_refs_in_the_clone_are_ignored(self):
        """[AP-SAVE.AC3] a replace ref cannot make the saved commit differ from the real HEAD."""
        path = self.manual(commits=1)
        head = out("rev-parse", "HEAD", cwd=path).strip()
        base = out("rev-parse", "HEAD~1", cwd=path).strip()
        out("update-ref", f"refs/replace/{head}", base, cwd=path)
        self.answer(SAVE)
        self.tick()
        self.assertEqual(out("rev-parse", f"{self.ref()}^", cwd=self.real()).strip(), head)

    def test_ap_save_ac3_symlink_content_is_never_followed(self):
        """[AP-SAVE.AC3] an untracked symlink to a file outside the clone is saved as a link, not as the file."""
        path = self.manual()
        outside = self.tmp / "outside.txt"
        outside.write_text("outside content")
        os.symlink(outside, path / "ln")
        os.symlink(self.tmp, path / "dirln")
        self.answer(SAVE)
        self.tick()
        repo = self.real()
        self.assertEqual(show_bytes(repo, self.ref(), "ln"), str(outside).encode())
        found = subprocess.run(["git", "-C", str(repo), "grep", "-l", "outside content", self.ref()],
                               capture_output=True)
        self.assertEqual(found.returncode, 1)  # no match: the target's bytes were never read

    def test_ap_save_ac3_nested_repository_keeps_the_folder(self):
        """[AP-SAVE.AC3] an untracked nested git repository cannot be saved faithfully, so the folder stays."""
        path = self.manual()
        (path / "vendor" / "lib").mkdir(parents=True)
        git("init", "-q", cwd=path / "vendor" / "lib")
        (path / "vendor" / "lib" / "x.txt").write_text("x")
        self.answer(SAVE)
        self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.save_of()["reason"], "nested_repository")

    def test_ap_save_ac3_oversized_work_keeps_the_folder(self):
        """[AP-SAVE.AC3] work above the size cap is not copied."""
        path = self.manual()
        (path / "big.bin").write_bytes(b"0" * 4096)
        self.answer(SAVE)
        with mock.patch.object(autopilot, "MAX_SAVE_BYTES", 1024):
            self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.save_of()["reason"], "too_large")


class OtherRefsTests(SaveBase):
    def test_ap_save_ac3_other_branches_tags_and_stash_are_saved_too(self):
        """[AP-SAVE.AC3] work on a side branch, a tag or a stash is reachable from the saved ref."""
        path = self.manual()
        git("checkout", "-q", "-b", "side", cwd=path)
        (path / "side.txt").write_text("side")
        git("add", ".", cwd=path)
        git("commit", "-q", "-m", "side", cwd=path)
        side = out("rev-parse", "HEAD", cwd=path).strip()
        git("tag", "-a", "-m", "t", "mytag", cwd=path)
        git("checkout", "-q", "autopilot/x", cwd=path)
        (path / "a.txt").write_text("stashed")
        git("stash", cwd=path)
        stash = out("rev-parse", "refs/stash", cwd=path).strip()
        self.answer(SAVE)
        self.tick()
        self.assertFalse(path.exists())
        repo = self.real()
        for tip in (side, stash):
            self.assertEqual(subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", tip, self.ref()]).returncode, 0)

    def test_ap_save_ac3_nothing_to_save_when_only_known_refs_exist(self):
        """[AP-SAVE.AC3] a clone whose refs are all in the repository has nothing to save."""
        path = self.manual()
        git("checkout", "-q", "-b", "same-as-main", cwd=path)
        self.answer(SAVE)
        self.tick()
        self.assertEqual(self.save_of()["state"], "nothing")

    def test_ap_save_ac3_a_key_committed_and_deleted_again_is_found(self):
        """[AP-SAVE.AC3] every commit the save copies is scanned, not only the net change."""
        path = self.manual()
        (path / "k.pem").write_text("-----BEGIN RSA PRIVATE KEY-----\nabc\n")
        git("add", ".", cwd=path)
        git("commit", "-q", "-m", "oops", cwd=path)
        git("rm", "-q", "k.pem", cwd=path)
        git("commit", "-q", "-m", "removed", cwd=path)
        self.answer(SAVE)
        self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.save_of()["reason"], "secret_content")
        self.assertEqual(self.refs(self.real()), [])

    def test_ap_save_ac3_content_already_in_the_repository_is_not_scanned(self):
        """[AP-SAVE.AC3] a secret-looking file that is already in the repository does not keep the folder."""
        path = self.manual()
        repo = self.real()
        (repo / ".env.example").write_text("A=1")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "env", cwd=repo)
        git("pull", "-q", str(repo), "main", cwd=path)
        (path / "left.txt").write_text("x")
        self.answer(SAVE)
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(show_bytes(repo, self.ref(), "left.txt"), b"x")

    def test_ap_save_ac3_a_symlink_inside_dot_git_keeps_the_folder(self):
        """[AP-SAVE.AC3] nothing under .git may lead outside the clone."""
        path = self.manual(commits=1)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (path / ".git" / "refs" / "heads").rename(elsewhere / "heads")
        os.symlink(elsewhere / "heads", path / ".git" / "refs" / "heads")
        self.answer(SAVE)
        self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.save_of()["reason"], "clone_unreadable")
        self.assertEqual(os.listdir(elsewhere), ["heads"])


class MovedOnTests(SaveBase):
    def advance_real(self):
        """The repository's main moves on after the clone was made, and the remote ref that named the base goes."""
        repo = self.real()
        (repo / "later.txt").write_text("later")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "later", cwd=repo)
        out("update-ref", "-d", "refs/remotes/origin/main", cwd=repo)

    def test_ap_save_ac3_a_repository_that_moved_on_does_not_make_the_clone_look_unsaved(self):
        """[AP-SAVE.AC3] the clone's old history is still held by the repository: nothing to save, nothing scanned."""
        path = self.manual()
        self.advance_real()
        row = self.row("r1")
        report = autopilot._work_report(row, row["start_args"]["autopilot"])
        self.assertEqual((report["commits"], report["files"]), (0, 0))
        self.answer(SAVE)
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(self.save_of()["state"], "nothing")

    def test_ap_save_ac3_content_the_repository_holds_does_not_trip_the_secret_check(self):
        """[AP-SAVE.AC3] a credential-looking file that is already in the repository's history is not copied again."""
        path = self.manual()
        repo = self.real()
        (repo / "certs").mkdir()
        (repo / "certs" / "id_rsa").write_text("x")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "keys", cwd=repo)
        git("pull", "-q", "--no-rebase", str(repo), "main", cwd=path)
        self.advance_real()
        (path / "left.txt").write_text("left")
        self.answer(SAVE)
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(show_bytes(repo, self.save_of()["ref"], "left.txt"), b"left")


class SecretNameTests(SaveBase):
    def test_ap_save_ac3_a_secret_name_cannot_hide_behind_identical_content(self):
        """[AP-SAVE.AC3] `.env` with the same bytes as an earlier file is still caught by its path."""
        path = self.manual()
        (path / "b.cfg").write_text("TOKEN=1")
        (path / "zz").mkdir()
        (path / "zz" / ".env").write_text("TOKEN=1")
        git("add", ".", cwd=path)
        git("commit", "-q", "-m", "c", cwd=path)
        self.answer(SAVE)
        self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.save_of()["reason"], "secret_path")


class RefKindTests(SaveBase):
    def test_ap_save_ac3_a_tag_the_repository_already_has_never_blocks_a_save(self):
        """[AP-SAVE.AC3] a repository tag that points at a blob is copied into every clone and is not the run's work."""
        path = self.manual()
        real = self.real()
        blob = out("hash-object", "-w", "a.txt", cwd=real).strip()
        git("tag", "-a", "-m", "m", "keytag", blob, cwd=real)
        git("fetch", "-q", "--tags", str(real), cwd=path)
        self.assertIn("keytag", out("tag", "--list", cwd=path))
        (path / "n.txt").write_text("n")
        self.answer(SAVE)
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(show_bytes(real, self.save_of()["ref"], "n.txt"), b"n")

    def test_ap_save_ac3_notes_and_custom_refs_are_saved(self):
        """[AP-SAVE.AC3] refs outside heads and tags that hold commits the repository lacks."""
        path = self.manual()
        git("checkout", "-q", "--detach", cwd=path)
        (path / "c.txt").write_text("c")
        git("add", ".", cwd=path)
        git("commit", "-q", "-m", "custom", cwd=path)
        out("update-ref", "refs/custom/x", "HEAD", cwd=path)
        tip = out("rev-parse", "HEAD", cwd=path).strip()
        git("checkout", "-q", "autopilot/x", cwd=path)
        self.answer(SAVE)
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(subprocess.run(["git", "-C", str(self.real()), "merge-base", "--is-ancestor", tip,
                                         self.save_of()["ref"]]).returncode, 0)


class NamespaceTests(SaveBase):
    def test_ap_save_ac3_no_ref_namespace_is_exempt_from_being_saved(self):
        """[AP-SAVE.AC3] a commit reachable only from a remote-tracking, replace or loome-save ref is saved, not skipped."""
        for i, ref in enumerate(("refs/remotes/o/x", "refs/replace/" + "0" * 40, "refs/loome-save/other")):
            with self.subTest(ref=ref):
                run_id = f"rn{i}"
                path = self.manual(run_id=run_id)
                git("checkout", "-q", "--detach", cwd=path)
                (path / f"n{i}.txt").write_text("n")
                git("add", ".", cwd=path)
                git("commit", "-q", "-m", "only here", cwd=path)
                tip = out("rev-parse", "HEAD", cwd=path).strip()
                out("update-ref", ref, tip, cwd=path)
                git("checkout", "-q", "autopilot/x", cwd=path)
                self.answer(SAVE, run_id=run_id)
                self.tick()
                self.assertFalse(path.exists())
                self.assertEqual(subprocess.run(["git", "-C", str(self.real(run_id)), "merge-base", "--is-ancestor",
                                                 tip, self.save_of(run_id)["ref"]]).returncode, 0)


class StashAndEpisodeTests(SaveBase):
    def test_ap_save_ac3_older_stashes_are_saved_too(self):
        """[AP-SAVE.AC3] the stash reflog, not only the newest stash."""
        path = self.manual()
        tips = []
        for text in ("one", "two"):
            (path / "a.txt").write_text(text)
            git("stash", cwd=path)
            tips.append(out("rev-parse", "refs/stash", cwd=path).strip())
        self.answer(SAVE)
        self.tick()
        for tip in tips:
            self.assertEqual(subprocess.run(["git", "-C", str(self.real()), "merge-base", "--is-ancestor", tip,
                                             self.ref()]).returncode, 0)

    def test_ap_save_ac2_a_record_of_an_earlier_question_is_not_trusted(self):
        """[AP-SAVE.AC2] keep, then run again and end manual: the new `save and remove` is honoured."""
        path = self.manual(commits=1)
        self.answer(KEEP)
        self.tick()
        self.assertEqual(self.save_of()["reason"], "keep_chosen")
        store = self.store()
        store.transition("r1", ["manual"], "queued")  # as `run send` or an answered question would
        store.transition("r1", ["queued"], "running")
        sa = store.get_run("r1")["start_args"]
        sa["autopilot"].pop("processed", None)
        store.set_fields("r1", start_args=sa)
        store.transition("r1", ["running"], "manual", error_code="stopped")
        self.tick()  # a new question for the new episode
        newest = [i for i in self.open_items("H6")][-1]
        hitl.answer(self.sr, newest["id"], SAVE, by="owner")
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(self.save_of()["state"], "saved")


class FailureTests(SaveBase):
    def test_ap_save_ac4_a_folder_that_will_not_go_is_not_reported_removed(self):
        """[AP-SAVE.AC4] the work is saved, the folder stays: not marked cleaned, tried again, no new question."""
        path = self.manual(commits=1)
        self.answer(SAVE)
        before = len(hitl.list_items(self.sr, status=None))
        with mock.patch.object(autopilot.shutil, "rmtree"):
            res = self.tick()
        self.assertEqual(res["cleaned"], [])
        self.assertEqual(self.save_of()["state"], "saved")
        self.assertEqual(self.save_of()["reason"], "remove_failed")
        self.assertFalse(self.row("r1")["start_args"]["autopilot"].get("cleaned"))
        self.assertEqual(len(hitl.list_items(self.sr, status=None)), before)
        self.tick()  # the next tick removes it without saving again
        self.assertFalse(path.exists())

    def test_ap_save_ac4_a_folder_that_vanished_has_nothing_to_save(self):
        """[AP-SAVE.AC4] a folder already gone is marked cleaned, not kept as unreadable."""
        path = self.manual(commits=1)
        self.answer(SAVE)
        autopilot.shutil.rmtree(path)
        res = self.tick()
        self.assertEqual(res["cleaned"], ["r1"])
        self.assertEqual(self.save_of()["state"], "nothing")

    def test_ap_save_ac4_a_failed_save_keeps_the_folder_and_is_quiet(self):
        """[AP-SAVE.AC4] one attempt, a reason on the run, no new question, no retry on later ticks."""
        path = self.manual(commits=1)
        self.answer(SAVE)
        before = len(hitl.list_items(self.sr, status=None))
        boom = autopilot._SaveError("git_failed", "disk full")
        with mock.patch.object(autopilot, "_save_work", side_effect=boom) as saver:
            for _ in range(4):
                res = self.tick()
        self.assertEqual(saver.call_count, 1)
        self.assertTrue(path.exists())
        self.assertEqual(len(hitl.list_items(self.sr, status=None)), before)
        self.assertEqual(self.save_of()["reason"], "git_failed")
        self.assertEqual(res["cleaned"], [])

    def test_ap_save_ac4_an_unexpected_error_is_a_failed_save(self):
        """[AP-SAVE.AC4] any exception keeps the folder."""
        path = self.manual(commits=1)
        self.answer(SAVE)
        with mock.patch.object(autopilot, "_save_work", side_effect=RuntimeError("x")):
            self.tick()
        self.assertTrue(path.exists())
        self.assertEqual(self.save_of()["state"], "kept")

    def test_ap_save_ac5_status_shows_where_work_was_saved_and_why_a_folder_is_kept(self):
        """[AP-SAVE.AC5] `autopilot status` names the saved ref, or the reason the folder stays."""
        path = self.manual(commits=1)
        self.answer(KEEP)
        self.tick()
        text = autopilot.status(self.sr, reader=self.reader)["text"]
        self.assertIn("folder kept: keep_chosen", text)
        self.assertTrue(path.exists())
        other = self.manual(commits=1, run_id="r2")
        self.answer(SAVE, run_id="r2")
        self.tick()
        self.assertFalse(other.exists())
        text = autopilot.status(self.sr, reader=self.reader)["text"]
        self.assertIn("saved as refs/loome/saved/r2", text)

    def test_ap_save_ac5_retry_forgets_the_old_save_record(self):
        """[AP-SAVE.AC5] a retried run can be saved again later."""
        self.manual(commits=1)
        self.answer(KEEP)
        self.tick()
        autopilot.retry(self.sr, "r1")
        self.assertNotIn("save", self.row("r1")["start_args"]["autopilot"])


class ReadyPathTests(SaveBase):
    def test_ap_save_ac6_ready_run_saves_uncommitted_work_before_its_clone_goes(self):
        """[AP-SAVE.AC6] the branch is brought back; leftover uncommitted files are saved, then the clone goes."""
        path = self.item_row("r1", "ready", commits=1)
        (path / "left.txt").write_text("left over")
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(show_bytes(self.real(), self.ref(), "left.txt"), b"left over")
        self.assertIn("saved as refs/loome/saved/r1", self.open_items("H4")[0]["body"])

    def test_ap_save_ac6_ready_run_without_leftovers_saves_nothing(self):
        """[AP-SAVE.AC6] the common case: nothing uncommitted, nothing saved, same text as before."""
        path = self.item_row("r1", "ready", commits=1)
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(self.refs(self.real()), [])
        self.assertIn("the run directory was removed.", self.open_items("H4")[0]["body"])

    def test_ap_save_ac6_a_rebased_and_deleted_branch_is_not_saved_again(self):
        """[AP-SAVE.AC6] self-apply rebases and deletes the branch: the clone's HEAD is in no ref, but it was handled."""
        path = self.item_row("r1", "ready", commits=1)

        def apply(repo, branch):
            git("branch", "-D", branch, cwd=repo)
            return {"ok": True, "sha": "abc1234"}

        res = self.tick(self_apply=apply)
        self.assertFalse(path.exists())
        self.assertEqual(res["applied"][0]["sha"], "abc1234")
        self.assertEqual(self.refs(self.real()), [])
        self.assertEqual(self.save_of()["state"], "nothing")

    def test_ap_save_ac6_ready_run_with_a_stash_saves_it(self):
        """[AP-SAVE.AC6] other refs of a ready run's clone are not covered by the brought-back branch."""
        path = self.item_row("r1", "ready", commits=1)
        (path / "a.txt").write_text("stashed")
        git("stash", cwd=path)
        stash = out("rev-parse", "refs/stash", cwd=path).strip()
        self.tick()
        self.assertFalse(path.exists())
        self.assertEqual(subprocess.run(["git", "-C", str(self.real()), "merge-base", "--is-ancestor", stash,
                                         self.ref()]).returncode, 0)

    def test_ap_save_ac6_ready_run_keeps_its_clone_when_the_save_fails(self):
        """[AP-SAVE.AC6] a secret-looking leftover keeps the clone; the H4 item says so."""
        path = self.item_row("r1", "ready", commits=1)
        (path / ".env").write_text("TOKEN=x")
        self.tick()
        self.assertTrue(path.exists())
        self.assertIn("the run directory was kept (secret_path).", self.open_items("H4")[0]["body"])
        self.assertEqual(self.save_of()["state"], "kept")


class MultiRepoSaveTests(SaveBase):
    """[D-06e43b52] multi-repo save/report/remove handles every clone safely and fails safe keeping cwd."""

    def _multi_manual(self, run_id="rm1", commits=(1, 0)):
        ra = self.make_repo(f"{run_id}-a")
        rb = self.make_repo(f"{run_id}-b")
        cwd = self.sr / "autopilot" / "worktrees" / f"multi-{run_id}"
        cwd.mkdir(parents=True, exist_ok=True)
        entries = []
        for idx, (repo, n_commits) in enumerate(zip((ra, rb), commits)):
            clone = cwd / repo.name
            subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", str(repo), str(clone)], check=True)
            git("checkout", "-q", "-b", "autopilot/m", cwd=clone)
            base = out("rev-parse", "HEAD", cwd=clone).strip()
            for n in range(n_commits):
                (clone / f"c{idx}_{n}.txt").write_text("x\n", encoding="utf-8")
                git("add", ".", cwd=clone)
                git("commit", "-q", "-m", f"c{idx}-{n}", cwd=clone)
            entries.append({"name": repo.name, "repo": str(repo), "clone": str(clone),
                            "base": base, "branch": "autopilot/m"})
        self.mk(run_id, "manual", work_item_ref="im1", worktree=str(cwd), branch="autopilot/m",
                error_code="branch_pushed",
                start_args={"cwd": str(cwd), "directory_id": autopilot._directory_id(cwd),
                            "autopilot": {"item": {"id": "im1", "alias": "WI-M"}, "repos": entries}})
        return cwd, ra, rb, entries

    def test_multi_repo_work_report_and_save_and_remove(self):
        cwd, ra, rb, entries = self._multi_manual("rm1", commits=(2, 0))
        (Path(entries[1]["clone"]) / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        self.tick()
        h6, = self.open_items("H6")
        self.assertIn("2 commit(s) not in the repository, 1 uncommitted or untracked file(s)", h6["body"])
        hitl.answer(self.sr, h6["id"], SAVE, by="owner")
        res = self.tick()
        self.assertFalse(cwd.exists())
        self.assertEqual(res["cleaned"], ["rm1"])
        self.assertEqual(self.refs(ra), ["refs/loome/saved/rm1"])
        self.assertEqual(self.refs(rb), ["refs/loome/saved/rm1"])
        self.assertEqual(show_bytes(rb, "refs/loome/saved/rm1", "dirty.txt"), b"dirty\n")
        self.assertEqual(len(self.save_of("rm1")["repos"]), 2)

    def test_multi_repo_save_fails_safe_keeping_cwd_when_one_clone_fails(self):
        cwd, ra, rb, entries = self._multi_manual("rm2", commits=(1, 0))
        (Path(entries[1]["clone"]) / ".env").write_text("SECRET=1\n", encoding="utf-8")
        self.tick()
        h6, = self.open_items("H6")
        hitl.answer(self.sr, h6["id"], SAVE, by="owner")
        self.tick()
        self.assertTrue(cwd.exists())
        self.assertEqual(self.save_of("rm2")["state"], "kept")
        self.assertEqual(self.save_of("rm2")["reason"], "secret_path")


class NothingToDoAutoCleanTests(SaveBase):
    """Safe `nothing_to_do` runs auto-clean without blocking HITL; dirty runs keep H6."""

    def test_clean_nothing_to_do_auto_cleans_and_closes_earlier_h6(self):
        import run_outcome
        path = self.item_row("r-clean", "ready", commits=0)
        autopilot._ignore_result(path)
        (path / run_outcome.RESULT_FILE).write_text(
            json.dumps({"outcome": "nothing_to_do", "summary": "Already fixed", "evidence": "PR #12"}),
            encoding="utf-8",
        )
        # Simulate an earlier open H6 question on the same run before it resumed and finished.
        old_h6 = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="earlier", choices=[SAVE, KEEP],
            admission_class="human_reply", work_item_id="WI-r-clean", questions=[{"question": "earlier?"}],
            origin=autopilot._item_origin("r-clean"), gate="H6",
        )
        out = self.tick()
        self.assertFalse(path.exists())
        self.assertIn("r-clean", out["cleaned"])
        self.assertEqual(self.row("r-clean")["status"], "done")
        self.assertEqual(self.row("r-clean")["error_code"], "nothing_to_do")
        self.assertEqual(self.open_items("H6"), [])
        self.assertEqual(hitl.get(self.sr, old_h6["id"])["status"], "closed")
        self.assertEqual(hitl.get(self.sr, old_h6["id"])["close_reason"], "run_done")
        notices = [i for i in hitl.list_items(self.sr, status="open", include_notices=True) if hitl.is_notice(i)]
        self.assertEqual(len(notices), 1)
        self.assertIn("PR #12", notices[0]["body"])
        self.assertEqual(hitl.list_items(self.sr, status="open", include_notices=False), [])

    def test_dirty_nothing_to_do_keeps_manual_and_h6_prompt(self):
        import run_outcome
        path = self.item_row("r-dirty", "ready", commits=0)
        autopilot._ignore_result(path)
        (path / run_outcome.RESULT_FILE).write_text(
            json.dumps({"outcome": "nothing_to_do", "summary": "Already fixed", "evidence": "PR #12"}),
            encoding="utf-8",
        )
        (path / "untracked.txt").write_text("unsaved work", encoding="utf-8")
        out = self.tick()
        self.assertTrue(path.exists())
        self.assertNotIn("r-dirty", out["cleaned"])
        self.assertEqual(self.row("r-dirty")["status"], "manual")
        h6, = self.open_items("H6")
        self.assertEqual(h6["choices"], [SAVE, KEEP])
        self.assertIn("1 uncommitted or untracked file(s)", h6["body"])

    def test_multi_repo_stray_root_file_prevents_nothing_to_do_autoclean_and_retry_refresh(self):
        import run_outcome
        ra = self.make_repo("mr-a")
        rb = self.make_repo("mr-b")
        cwd = self.sr / "autopilot" / "worktrees" / "multi-ntd"
        cwd.mkdir(parents=True, exist_ok=True)
        entries = []
        for repo in (ra, rb):
            clone = cwd / repo.name
            subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", str(repo), str(clone)], check=True)
            git("checkout", "-q", "-b", "autopilot/m-ntd", cwd=clone)
            base = out("rev-parse", "HEAD", cwd=clone).strip()
            entries.append({"name": repo.name, "repo": str(repo), "clone": str(clone),
                            "base": base, "branch": "autopilot/m-ntd"})
        (cwd / run_outcome.RESULT_FILE).write_text(
            json.dumps({"outcome": "nothing_to_do", "summary": "Already done", "evidence": "commit xyz"}),
            encoding="utf-8",
        )
        # Projected connector/loome files alone are allowed; stray user file must block cleanup/refresh.
        (cwd / ".mcp.json").write_text("{}", encoding="utf-8")
        (cwd / "stray-notes.md").write_text("keep me\n", encoding="utf-8")
        self.mk("rm-ntd", "ready", work_item_ref="im-ntd", worktree=str(cwd), branch="autopilot/m-ntd",
                start_args={"cwd": str(cwd), "directory_id": autopilot._directory_id(cwd),
                            "autopilot": {"item": {"id": "im-ntd", "alias": "WI-M", "repos": ["mr-a", "mr-b"]},
                                          "repos": entries}})
        tick_out = self.tick()
        self.assertTrue(cwd.exists())
        self.assertNotIn("rm-ntd", tick_out["cleaned"])
        self.assertEqual(self.row("rm-ntd")["status"], "manual")
        h6, = self.open_items("H6")
        self.assertIn("1 uncommitted or untracked file(s)", h6["body"])

        # Retrying with updated repos must refuse while stray-notes.md is in the multi-repo workspace root.
        with self.assertRaisesRegex(autopilot.AutopilotError, "unsaved work"):
            autopilot.retry(self.sr, "rm-ntd", intake_item={"id": "im-ntd", "status": "in_progress", "repos": ["mr-a"]})

        # Once stray file is removed, only projected `.mcp.json` + `.loome-result.json` remain -> clean!
        (cwd / "stray-notes.md").unlink()
        self.store().transition("rm-ntd", ["manual"], "ready", start_args={
            **self.row("rm-ntd")["start_args"],
            "autopilot": {**self.row("rm-ntd")["start_args"]["autopilot"], "processed": None},
        })
        tick_out2 = self.tick()
        self.assertFalse(cwd.exists())
        self.assertIn("rm-ntd", tick_out2["cleaned"])
        self.assertEqual(self.row("rm-ntd")["status"], "done")


if __name__ == "__main__":
    unittest.main()
