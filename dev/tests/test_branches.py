"""End-to-end tests for `delivery.py branches overview|plan|clean|restore` and its workbench block.

The real CLI runs as a subprocess with a fake HOME and temporary repositories. `ps` and
`lsof` are stand-ins on PATH, since a sandboxed test cannot see other processes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core/delivery-workflow/delivery.py"
PS = """print(os.getppid(), 1, os.getuid(), "S", "python3 delivery.py")
for r in rows:
    print(r["pid"], 1, os.getuid(), "S", r["args"])
"""
LSOF = """print(f"p{os.getppid()}")
for r in rows:
    if not r.get("hidden"):
        print(f"p{r['pid']}", *("n" + f for f in r["files"]), sep="\\n")
"""
OLD = "2026-01-02T03:04:05+00:00"


class BranchesCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-branches-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home, self.state = self.tmp / "home", self.tmp / "state"
        self.code, self.proj = self.tmp / "code", self.tmp / "proj"
        for d in (self.home, self.state, self.code, self.proj / ".loome/config"):
            d.mkdir(parents=True)
        self.procs = self.tmp / "procs.json"
        self.procs.write_text("[]")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool, body in (("ps", PS), ("lsof", LSOF)):
            (self.bin / tool).write_text(f"#!{sys.executable}\nimport json, os\nrows = json.load(open({str(self.procs)!r}))\n{body}")
            (self.bin / tool).chmod(0o755)
        self.adapters = self.tmp / "adapters"
        self.adapters.mkdir()
        self.conf: dict = {"project": "demo", "branches": {"roots": [str(self.code)]}}
        self.save_conf()
        # Old dates: a branch touched in the last days is never offered.
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "LOOME_", "CLAUDE", "CODEX"))},
                    "HOME": str(self.home), "LOOME_STATE_ROOT": str(self.state), "LOOME_DATA_DB": str(self.state / "data/loome.db"),
                    "LOOME_ADAPTERS_ROOT": str(self.adapters),
                    "LOOME_PROJECT_CONFIG": str(self.proj / ".loome/config/project.json"),
                    "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
                    "GIT_AUTHOR_DATE": OLD, "GIT_COMMITTER_DATE": OLD}
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Alice\n\temail = alice@example.com\n[init]\n\tdefaultBranch = master\n"
            "[protocol \"file\"]\n\tallow = always\n[advice]\n\tdetachedHead = false\n")
        self.cli("data", "init")
        self.repo = self.new_repo("app")

    def save_conf(self):
        (self.proj / ".loome/config/project.json").write_text(json.dumps({"delivery": self.conf}))

    def git(self, cwd, *args, ok=True, env=None):
        p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=env or self.env)
        if ok:
            self.assertEqual(p.returncode, 0, f"git {args}: {p.stderr}")
        return p.stdout.strip()

    def new_repo(self, name):
        remote, work = self.tmp / f"{name}.git", self.code / name
        self.git(self.tmp, "init", "-q", "--bare", str(remote))
        self.git(self.tmp, "clone", "-q", str(remote), str(work))
        (work / ".gitignore").write_text("node_modules/\n.env\nout-notes/\ndist/\n")
        self.git(work, "add", "-A")
        self.commit(work, "base.txt", "base")
        self.git(work, "push", "-q", "-u", "origin", "master")
        self.git(work, "remote", "set-head", "origin", "master")
        return work

    def commit(self, cwd, name, text, msg=None):
        (Path(cwd) / name).write_text(text)
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-q", "-m", msg or f"add {name}")
        return self.git(cwd, "rev-parse", "HEAD")

    def worktree(self, branch, base="origin/master", repo=None):
        path = self.tmp / "wt" / branch.replace("/", "-")
        self.git(repo or self.repo, "worktree", "add", "-q", "--no-track", "-b", branch, str(path), base)
        return path

    def cli(self, *args, rc=0):
        p = subprocess.run([sys.executable, "-B", str(DELIVERY), *args], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=self.env, cwd=str(self.proj))
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def plan(self, *args):
        out = self.tmp / "out"
        data = self.cli("branches", "plan", "--out", str(out), *args)["data"]
        full = json.loads((out / "plan.json").read_text())
        self.items = {i["branch"] or i["worktree"]: i for r in full["repos"] for i in r["items"]}
        return data

    def verdict(self, name):
        return self.items[name]["verdict"]

    def reasons(self, name):
        return {r["code"] for r in self.items[name]["reasons"]}

    def apply(self, rc, *extra):
        pid = json.loads((self.tmp / "out/plan.json").read_text())["id"]
        return self.cli("branches", "clean", "--plan", str(self.tmp / "out/plan.json"), "--apply", pid, *extra, rc=rc)

    def confirm(self, answer="清理"):
        """The first apply only asks; the owner answers."""
        asked = self.apply(1)["error"]
        self.assertEqual(asked["code"], "unconfirmed")
        self.cli("hitl", "answer", asked["hitl"], answer, "--by", "owner")
        return asked

    def clean(self, rc=0, *extra):
        self.confirm()
        return self.apply(rc, *extra)

    def refs(self):
        return self.git(self.repo, "for-each-ref", "--format=%(refname) %(objectname)")

    def heads(self, repo=None):
        return set(self.git(repo or self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


class PlanTests(BranchesCase):
    def test_contained_in_upstream_main_is_cleanable_and_unique_work_is_kept(self):
        self.worktree("done")
        self.commit(self.worktree("mine"), "x.txt", "x")
        self.plan()
        self.assertEqual(self.verdict("done"), "cleanable")
        self.assertEqual(self.items["done"]["kept_by"]["ref"], "refs/remotes/origin/master")
        self.assertEqual((self.verdict("mine"), self.reasons("mine")), ("keep", {"unique_commits"}))

    def test_branches_on_the_same_commit_never_all_go(self):
        tip = self.commit(self.worktree("a1"), "x.txt", "x")
        self.git(self.repo, "branch", "a2", tip)
        self.git(self.repo, "branch", "a3", tip)
        self.plan()
        kept = [b for b in ("a1", "a2", "a3") if self.verdict(b) != "cleanable"]
        self.assertEqual(len(kept), 1)
        for b in {"a1", "a2", "a3"} - set(kept):
            self.assertEqual(self.items[b]["kept_by"]["ref"], f"refs/heads/{kept[0]}")
        self.clean()
        self.assertEqual(self.heads() & {"a1", "a2", "a3"}, set(kept))

    def test_a_chain_is_kept_by_the_branch_that_stays(self):
        wt = self.worktree("c3")
        one = self.commit(wt, "1.txt", "1")
        two = self.commit(wt, "2.txt", "2")
        self.commit(wt, "3.txt", "3")
        self.git(self.repo, "branch", "c1", one)
        self.git(self.repo, "branch", "c2", two)
        self.plan()
        self.assertEqual([self.items[b].get("kept_by", {}).get("ref") for b in ("c1", "c2")], ["refs/heads/c3"] * 2)
        self.assertEqual(self.verdict("c3"), "keep")

    def test_dirty_untracked_and_ignored_files_are_only_listed(self):
        (self.worktree("dirty") / "base.txt").write_text("changed")
        (self.worktree("untracked") / "new.txt").write_text("n")
        (self.worktree("env") / ".env").write_text("A=1")
        notes = self.worktree("notes")
        (notes / "out-notes").mkdir()
        (notes / "out-notes/a.md").write_text("n")
        deps = self.worktree("deps")
        (deps / "node_modules/p").mkdir(parents=True)
        (deps / "node_modules/p/.env").write_text("from a package")
        nested = self.worktree("nested")
        (nested / "dist/x").mkdir(parents=True)
        (nested / "dist/x/.env.local").write_text("A=1")
        hidden = self.worktree("hidden")
        self.git(hidden, "update-index", "--assume-unchanged", "base.txt")
        (hidden / "base.txt").write_text("hidden change")
        self.plan()
        for name, code in (("dirty", "dirty"), ("untracked", "dirty"), ("env", "ignored_files"),
                           ("notes", "ignored_files"), ("nested", "ignored_files"), ("hidden", "hidden_changes")):
            self.assertEqual((name, self.verdict(name), self.reasons(name)), (name, "review", {code}))
        self.assertEqual(self.verdict("deps"), "cleanable")

    def test_registered_rebuilt_files_and_empty_ignored_folders_do_not_block(self):
        (self.repo / ".gitignore").write_text("gen/\n.tool/\nnode_modules/\n")
        self.git(self.repo, "commit", "-qam", "ignore")
        self.git(self.repo, "push", "-q", "origin", "master")
        for name, files in (("made", ["gen/_/a.sh", ".tool/w/x"]), ("mixed", ["gen/_/a.sh", ".tool/settings.json"])):
            wt = self.worktree(name)
            for f in files:
                (wt / f).parent.mkdir(parents=True, exist_ok=True)
                (wt / f).write_text("x")
            (wt / ".tool/empty").mkdir()
        self.conf["branches"]["rebuilt"] = ["gen/_", ".tool/w"]
        self.save_conf()
        self.plan()
        self.assertEqual(self.verdict("made"), "cleanable", self.items["made"])
        self.assertEqual(self.reasons("mixed"), {"ignored_files"})
        self.assertEqual(self.items["mixed"]["reasons"][0]["detail"], ".tool/settings.json")

    def test_a_package_linked_from_another_worktree_is_in_use(self):
        lib, app = self.worktree("lib"), self.worktree("app2")
        (app / "node_modules/@s").mkdir(parents=True)
        (app / "node_modules/@s/lib").symlink_to(lib)
        (self.code / "lib2").mkdir()  # an unrelated root: the link is still seen
        self.plan("--root", str(self.repo))
        self.assertEqual(self.reasons("lib"), {"linked_from"})
        self.assertEqual(self.verdict("app2"), "cleanable")

    def test_submodules_dirty_or_checked_out_need_a_person(self):
        sub = self.new_repo("sub")
        wt = self.worktree("withsub")
        self.git(wt, "submodule", "--quiet", "add", str(sub), "sub")
        self.git(wt, "commit", "-q", "-m", "sub")
        self.git(wt, "push", "-q", "origin", "withsub:master")
        self.git(self.repo, "fetch", "-q")
        dirty = self.worktree("subdirty")
        self.git(dirty, "submodule", "--quiet", "update", "--init")
        (dirty / "sub/base.txt").write_text("changed inside")
        self.worktree("subempty")
        self.plan()
        self.assertEqual((self.verdict("subdirty"), self.reasons("subdirty")), ("review", {"dirty"}))
        self.assertEqual((self.verdict("withsub"), self.reasons("withsub")), ("review", {"submodule"}))
        self.assertEqual(self.verdict("subempty"), "cleanable")

    def test_anything_in_use_is_kept(self):
        wts = {n: self.worktree(n) for n in ("proc", "argv", "slot", "leased", "session", "linked", "recent", "free")}
        self.worktree("autopilot/IN-0a1b2c3d")
        self.procs.write_text(json.dumps([
            {"pid": 1, "args": "vim", "files": [str(wts["proc"] / "base.txt")]},
            {"pid": 2, "args": f"java -cp {wts['argv']}/target x", "files": []}]))
        (self.proj / "slots").mkdir()
        (self.proj / "slots/manifest.json").write_text(json.dumps({"worktree": str(wts["slot"])}))
        self.conf["branches"]["in_use_files"] = ["slots/*.json"]
        self.save_conf()
        leases = self.state / "runtime/leases"
        leases.mkdir(parents=True)
        (leases / "slot-2.json").write_text(json.dumps({"holder": "s", "task": str(wts["leased"])}))
        port = self.adapters / "fake/stops"
        port.mkdir(parents=True)
        (port / "sessions.py").write_text(
            f"def lineage(listed, env):\n    return []\n\n\ndef session_roots(env):\n    return []\n\n\ndef sessions(env, *, since_days=3):\n    return since_days > 99 and [{{'listed': 'local_1', 'session': 's1', "
            f"'cwd': {str(wts['session'])!r}, 'branch': None}}]\n")
        (wts["proc"] / "node_modules").mkdir()
        (wts["linked"] / "node_modules").mkdir()
        (wts["free"] / "node_modules").symlink_to(wts["linked"] / "node_modules")
        (wts["free"] / ".gitignore").write_text("node_modules\n")  # a link is not a directory to `node_modules/`
        self.git(wts["free"], "commit", "-qam", "ignore")
        now = {**self.env}
        now.pop("GIT_COMMITTER_DATE")
        self.git(wts["recent"], "commit", "-q", "--allow-empty", "-m", "now", env=now)
        self.git(wts["recent"], "push", "-q", "origin", "recent:master", env=now)
        self.git(self.repo, "fetch", "-q")
        (self.state / "stops").mkdir()
        (self.state / "stops/index.json").write_text(json.dumps({"at": OLD, "issues": [
            {"ref": "IN-0a1b2c3d", "keys": ["IN-0a1b2c3d"], "status": "accepted", "workdir": None}]}))
        self.plan()
        for name, code in (("proc", "process"), ("argv", "process"), ("slot", "service"), ("leased", "lease"),
                           ("session", "session"), ("linked", "linked_from"), ("recent", "recent"),
                           ("autopilot/IN-0a1b2c3d", "task")):
            self.assertEqual((name, self.verdict(name)), (name, "keep"))
            self.assertIn(code, self.reasons(name), self.items[name]["reasons"])

    def test_unknown_usage_means_in_use(self):
        self.worktree("done")
        self.procs.write_text("not json")
        data = self.plan()
        self.assertEqual((self.verdict("done"), self.reasons("done")), ("keep", {"usage_unknown"}))
        self.assertEqual(data["totals"]["cleanable"], 0)
        self.procs.write_text(json.dumps([{"pid": 7, "args": "x", "files": [], "hidden": True}]))
        self.plan()
        self.assertEqual(self.reasons("done"), {"usage_unknown"})

    def test_main_integration_current_and_excluded_branches_are_protected(self):
        self.conf["branches"].update(requirements={"1.1.2": ["feature/int"]}, protect=["proto/*"])
        self.save_conf()
        for b in ("feature/int", "proto/x", "skip", "loome/alice/master"):
            self.git(self.repo, "branch", b, "origin/master")
        wt = self.worktree("byp")
        self.git(self.repo, "switch", "-q", "-c", "current")
        self.plan("--exclude-branch", "app:sk*", "--exclude-path", str(wt.parent))
        for b in ("master", "feature/int", "proto/x", "loome/alice/master", "current"):
            self.assertEqual((b, self.verdict(b), self.reasons(b)), (b, "keep", {"protected"}))
        for b in ("skip", "byp"):
            self.assertEqual((b, self.reasons(b)), (b, {"excluded"}))

    def test_an_upstream_that_git_would_refuse_goes_to_review(self):
        wt = self.worktree("keeper")
        tip = self.commit(wt, "x.txt", "x")
        self.git(self.repo, "branch", "tracked", tip)
        self.git(self.repo, "branch", "-q", "--set-upstream-to=origin/master", "tracked")
        self.git(wt, "commit", "-q", "--allow-empty", "-m", "more")
        self.plan()
        self.assertEqual((self.verdict("tracked"), self.reasons("tracked")), ("review", {"git_refuses"}))

    def test_detached_missing_and_locked_worktrees(self):
        for n in ("det", "gone", "locked", "lost"):
            self.worktree(n)
        base = self.tmp / "wt"
        self.git(base / "det", "switch", "-q", "--detach")
        self.git(base / "lost", "switch", "-q", "--detach")
        self.git(base / "lost", "commit", "-q", "--allow-empty", "-m", "only here")
        shutil.rmtree(base / "gone")
        self.git(self.repo, "worktree", "lock", str(base / "locked"))
        self.plan()
        self.assertEqual(self.verdict(str(base / "det")), "cleanable")
        self.assertEqual(self.reasons(str(base / "lost")), {"unique_commits"})
        self.assertEqual(self.reasons("gone"), {"missing_folder"})
        self.assertEqual(self.reasons("locked"), {"locked"})

    def test_plan_changes_nothing_in_the_repository_and_count_only_repos_are_counted(self):
        self.worktree("done")
        old = self.new_repo("old-1")
        before = self.refs(), self.git(self.repo, "worktree", "list")
        data = self.plan("--count-only", "old-*")
        self.assertEqual(before, (self.refs(), self.git(self.repo, "worktree", "list")))
        row = next(r for r in data["repos"] if r["repo"] == "old-1")
        self.assertEqual((row["count_only"], row["branches"], row["cleanable"]), (True, 1, 0))
        text = (self.tmp / "out/清单.md").read_text()
        self.assertIn("可清理", text)
        self.assertIn("done", text)
        self.assertTrue(old.is_dir())


class CleanTests(BranchesCase):
    def test_clean_needs_the_plan_id_and_previews_without_it(self):
        self.worktree("done")
        self.plan()
        plan = str(self.tmp / "out/plan.json")
        before = self.refs()
        out = self.cli("branches", "clean", "--plan", plan)["data"]
        self.assertEqual((out["applied"], [i["branch"] for i in out["would_remove"]]), (False, ["done"]))
        self.cli("branches", "clean", "--plan", plan, "--apply", "wrong", rc=2)
        self.assertEqual(before, self.refs())

    def test_clean_saves_removes_and_restore_brings_it_back(self):
        wt = self.worktree("done")
        self.git(self.repo, "branch", "-q", "--set-upstream-to=origin/master", "done")
        sha = self.git(wt, "rev-parse", "HEAD")
        self.plan()
        out = self.clean()["data"]
        self.assertEqual([r["result"] for r in out["results"]], ["removed"])
        self.assertFalse(wt.exists())
        self.assertNotIn("done", self.heads())
        saved = out["results"][0]["saved_ref"]
        self.assertTrue(saved.startswith("refs/loome/saved/"))
        self.assertEqual(self.git(self.repo, "rev-parse", saved), sha)
        self.assertTrue(Path(out["record"]).is_file())
        back = self.cli("branches", "restore", out["record_id"])["data"]
        self.assertEqual([r["result"] for r in back["results"]], ["restored"])
        self.assertEqual(self.git(wt, "rev-parse", "--abbrev-ref", "HEAD"), "done")
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), sha)
        self.assertEqual(self.git(self.repo, "rev-parse", "--abbrev-ref", "done@{u}"), "origin/master")
        again = self.cli("branches", "restore", out["record_id"])["data"]
        self.assertEqual([r["result"] for r in again["results"]], ["already_there"])

    def test_every_item_is_checked_again_before_it_goes(self):
        wts = {n: self.worktree(n) for n in ("dirtied", "moved", "busy", "fine")}
        self.plan()
        (wts["dirtied"] / "new.txt").write_text("n")
        self.commit(wts["moved"], "x.txt", "x")
        self.procs.write_text(json.dumps([{"pid": 1, "args": "", "files": [str(wts["busy"])]}]))
        out = self.clean(rc=0)["data"]
        got = {r["branch"]: r["result"] for r in out["results"]}
        self.assertEqual(got, {"dirtied": "skipped", "moved": "skipped", "busy": "skipped", "fine": "removed"})
        self.assertTrue(all(wts[n].is_dir() for n in ("dirtied", "moved", "busy")))

    def test_a_keeper_that_is_gone_stops_the_removal(self):
        tip = self.commit(self.worktree("big"), "x.txt", "x")
        self.git(self.repo, "branch", "small", tip)
        self.git(self.tmp / "wt/big", "commit", "-q", "--allow-empty", "-m", "more")
        self.plan()
        self.assertEqual(self.verdict("small"), "cleanable")
        self.git(self.repo, "worktree", "remove", str(self.tmp / "wt/big"))
        self.git(self.repo, "branch", "-D", "big")
        out = self.clean()["data"]
        self.assertEqual([r["result"] for r in out["results"]], ["skipped"])
        self.assertIn("small", self.heads())

    def test_detached_worktree_restores_detached(self):
        wt = self.worktree("det")
        self.git(wt, "switch", "-q", "--detach")
        self.plan()
        out = self.clean()["data"]
        self.assertFalse(wt.exists())
        self.cli("branches", "restore", out["record_id"])
        self.assertEqual(self.git(wt, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")


class ReviewFindingTests(BranchesCase):
    """Ways to lose work or to remove something that is still in use."""

    def reviewed(self, name, code):
        self.assertNotEqual(self.verdict(name), "cleanable", name)
        self.assertIn(code, self.reasons(name), self.items[name]["reasons"])

    def test_repositories_and_worktrees_inside_ignored_folders_block(self):
        for name, at in (("r1", "dist/inner"), ("r2", "node_modules/lib")):
            wt = self.worktree(name)
            (wt / at).mkdir(parents=True)
            self.git(wt / at, "init", "-q")
            self.commit(wt / at, "a.txt", "only here")
        outer = self.worktree("r3")
        (outer / "dist").mkdir()
        self.git(self.repo, "worktree", "add", "-q", "--no-track", "-b", "inner", str(outer / "dist/iw"), "origin/master")
        self.plan()
        for name in ("r1", "r2", "r3"):
            self.reviewed(name, "nested_repo")

    def test_files_in_an_empty_submodule_folder_block(self):
        sub = self.new_repo("sub")
        wt = self.worktree("withsub")
        self.git(wt, "submodule", "--quiet", "add", str(sub), "sub")
        self.git(wt, "commit", "-q", "-m", "sub")
        self.git(wt, "push", "-q", "origin", "withsub:master")
        self.git(self.repo, "fetch", "-q")
        other = self.worktree("other")
        (other / "sub/mine.txt").write_text("mine")
        self.plan()
        self.reviewed("other", "submodule")

    def test_a_path_spelled_another_way_is_still_in_use(self):
        self.worktree("moved")
        self.worktree("cased")
        real = self.tmp / "elsewhere"
        (self.tmp / "wt").rename(real)
        (self.tmp / "wt").symlink_to(real)
        self.procs.write_text(json.dumps([{"pid": 1, "args": "", "files": [str(real / "moved")]},
                                          {"pid": 2, "args": "", "files": [str(real / "CASED/base.txt")]}]))
        self.plan()
        self.reviewed("moved", "process")
        self.reviewed("cased", "process")

    def test_leases_are_read_as_data_and_waiters_count(self):
        for b in ("feat/课程", "feat/ref", "feat/waits", "feat/句中"):
            self.git(self.repo, "branch", b, "origin/master")
        wt = self.worktree("路径")
        leases = self.state / "runtime/leases"
        leases.mkdir(parents=True)
        for n, task in enumerate(("feat/课程", "refs/heads/feat/ref", str(wt), "在分支feat/句中上测试")):
            (leases / f"slot-{n}.json").write_text(json.dumps({"holder": "s", "task": task}))
        (leases / "slot-9.queue.jsonl").write_text(json.dumps({"holder": "q", "task": "feat/waits"}) + "\n")
        self.plan()
        for b in ("feat/课程", "feat/ref", "feat/waits", "feat/句中", "路径"):
            self.reviewed(b, "lease")

    def test_everything_is_read_again_for_each_item(self):
        sys.path.insert(0, str(DELIVERY.parent))
        import branches as mod
        for n in ("r1", "r2"):
            self.worktree(n)
        self.plan()
        leases = self.state / "runtime/leases"
        leases.mkdir(parents=True)
        self.confirm()
        real, env = mod._delete_branch, dict(os.environ)

        def late(common, branch, keeper):  # somebody takes r2 while r1 goes
            (leases / "slot-1.json").write_text(json.dumps({"holder": "s", "task": "r2"}))
            return real(common, branch, keeper)

        import config as cfg
        import data as data_mod
        os.environ.clear()
        os.environ.update(self.env)
        mod._delete_branch = late
        try:
            path = self.tmp / "out/plan.json"
            out, _ = mod.clean(cfg.load(), self.state, data_mod.Data(None), leases, plan_path=path,
                               apply=json.loads(path.read_text())["id"])
        finally:
            mod._delete_branch = real
            os.environ.clear()
            os.environ.update(env)
        self.assertEqual({r["branch"]: r["result"] for r in out["results"]}, {"r1": "removed", "r2": "skipped"})

    def test_a_branch_with_child_branches_is_an_integration_branch(self):
        tip = self.commit(self.worktree("feat/pay--api"), "x.txt", "x")
        self.git(self.repo, "branch", "feat/pay", tip)
        self.git(self.tmp / "wt/feat-pay--api", "commit", "-q", "--allow-empty", "-m", "more")
        self.plan()
        self.reviewed("feat/pay", "protected")

    def test_evidence_and_secrets_in_output_folders_block(self):
        files = {"e1": "dist/acceptance-report.md", "e2": "dist/验收截图.png", "e3": "dist/a/b/c/reports/x.md",
                 "e4": "dist/secrets.json", "e5": "dist/.env-prod"}
        for name, f in {**files, "fine": "dist/report/ReportService.class", "js": "dist/report.js"}.items():
            p = self.worktree(name) / f
            p.parent.mkdir(parents=True)
            p.write_text("x")
        self.plan()
        for name in files:
            self.reviewed(name, "ignored_files")
        self.assertEqual((self.verdict("fine"), self.verdict("js")), ("cleanable", "cleanable"))

    def test_a_symbolic_branch_never_keeps_or_goes(self):
        tip = self.commit(self.worktree("zfeature"), "x.txt", "x")
        self.git(self.repo, "symbolic-ref", "refs/heads/al", "refs/heads/zfeature")
        self.git(self.repo, "branch", "b1", tip)
        self.plan()
        self.reviewed("al", "protected")
        self.reviewed("zfeature", "protected")
        self.assertEqual(self.items["b1"]["kept_by"]["ref"], "refs/heads/zfeature")

    def test_a_worktree_git_reads_elsewhere_is_unreadable(self):
        wt = self.worktree("else")
        other = self.tmp / "otherdir"
        shutil.copytree(wt, other, ignore=shutil.ignore_patterns(".git"))
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        self.git(wt, "config", "--worktree", "core.worktree", str(other))
        (wt / "new.txt").write_text("n")
        self.plan()
        self.reviewed("else", "unreadable")

    def test_reflog_only_commits_and_branch_settings_survive(self):
        wt = self.worktree("done")
        self.git(wt, "switch", "-q", "--detach")
        lost = self.commit(wt, "x.txt", "x")
        self.git(wt, "switch", "-q", "done")
        self.git(self.repo, "config", "branch.done.description", "why\nlines")
        self.plan()
        out = self.clean()["data"]
        self.assertEqual(out["results"][0]["result"], "removed")
        self.assertIn(lost, self.refs())
        self.cli("branches", "restore", out["record_id"])
        self.assertEqual(self.git(self.repo, "config", "branch.done.description"), "why\nlines")

    def test_changed_options_need_a_new_confirmation(self):
        self.worktree("done")
        self.plan("--exclude-branch", "other")
        path = self.tmp / "out/plan.json"
        full = json.loads(path.read_text())
        full["options"]["exclude_branch"] = []
        path.write_text(json.dumps(full))
        self.apply(2)
        self.assertIn("done", self.heads())

    def test_home_paths_and_links_with_spaces_in_a_lease_count(self):
        for n in ("h1", "h2", "h3"):
            self.worktree(n)
        home = Path(self.env["HOME"])
        home.mkdir(parents=True, exist_ok=True)
        (home / "my trees").symlink_to(self.tmp / "wt")
        leases = self.state / "runtime/leases"
        leases.mkdir(parents=True)
        for n, task in enumerate(("testing in ~/my trees/h1 now", "$HOME/my trees/h2", f"see {home}/my trees/h3 now")):
            (leases / f"slot-{n}.json").write_text(json.dumps({"holder": "s", "task": task}))
        for b in ("h1", "h2", "h3"):  # only the path may be what matches
            self.git(self.tmp / "wt" / b, "branch", "-m", "other-" + b)
        self.plan()
        for b in ("h1", "h2", "h3"):
            self.reviewed("other-" + b, "lease")

    def test_a_linked_path_is_found_whatever_stands_next_to_it(self):
        sys.path.insert(0, str(DELIVERY.parent))
        import branches as mod
        home = self.tmp / "home2"
        til = self.tmp / "wt/til"
        til.mkdir(parents=True)
        home.mkdir()
        (home / "wt").symlink_to(self.tmp / "wt")
        (self.tmp / "lnk").symlink_to(self.tmp / "wt")
        (self.tmp / "li nk").symlink_to(self.tmp / "wt")
        (self.tmp / "one").symlink_to(til)
        t, old = self.tmp, os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            for text in (f"在{t}/lnk/til上测试", f"路径：{t}/lnk/til", f"`{t}/lnk/til`", f"in <{t}/lnk/til>", f"see {t}/one.",
                         f"{t}/one, then x", f"cc -I{t}/lnk/til/inc", "在~/wt/til上测试", f"{t}/one上测试", f"{t}/li nk/til now",
                         f"a={t}/x:{t}/LNK/Til", f"{t}/home2/../wt/til", f"{t}//lnk//til"):
                self.assertTrue(mod._names_path(mod._readable(text), mod._spellings(str(til))), text)
            for text in (f"{t}/lnk/tiles", f"{t}/lnk/other", f"{t}/wt"):
                self.assertFalse(mod._names_path(mod._readable(text), mod._spellings(str(til))), text)
        finally:
            os.environ["HOME"] = old

    def test_paths_in_a_folder_that_cannot_be_listed_are_still_followed(self):
        """macOS refuses to list other apps' folders; a command line naming one must not stop everything."""
        sys.path.insert(0, str(DELIVERY.parent))
        import branches as mod
        til, shut = self.tmp / "wt/til", self.tmp / "shut"
        til.mkdir(parents=True)
        shut.mkdir()
        (shut / "one").symlink_to(til)
        for mode in (0o300, 0o000):  # names can be tried, or nothing can
            shut.chmod(mode)
            try:
                found = mod._names_path(mod._readable(f"在{shut}/one上测试"), mod._spellings(str(til)))
            finally:
                shut.chmod(0o700)
            self.assertEqual(found, mode == 0o300)

    def test_an_untouched_worktree_is_not_called_partly_removed(self):
        wt = self.worktree("done")
        self.plan()
        sys.path.insert(0, str(DELIVERY.parent))
        import branches as mod
        tree = next(x for x in mod._worktrees(self.repo / ".git") if x["branch"] == "done")
        (wt / "new.txt").write_text("new work")  # appears after the last check
        self.assertTrue(mod._left_behind(self.repo / ".git", tree["path"], "s").startswith("工作树没有删除"))

    def test_a_released_lease_no_longer_blocks(self):
        self.worktree("old-job")
        leases = self.state / "runtime/leases"
        leases.mkdir(parents=True)
        (leases / "history.jsonl").write_text(json.dumps({"holder": "h", "task": "old-job"}) + "\nbroken\n")
        self.plan()
        self.assertEqual(self.verdict("old-job"), "cleanable")

    def test_personal_files_in_output_folders_block(self):
        files = {"p1": "dist/id_rsa", "p2": "dist/credentials", "p3": "dist/会议纪要.docx", "p4": "dist/recording.mp4",
                 "p5": "dist/data.db", "p6": "dist/notes.md"}
        for name, f in files.items():
            p = self.worktree(name) / f
            p.parent.mkdir(parents=True)
            p.write_text("x")
        self.plan()
        for name in files:
            self.reviewed(name, "ignored_files")

    def test_only_known_build_files_in_output_folders_go(self):
        """Names are free text, so the kind of file decides: what no build tool is known to write is shown to a person."""
        odd = {"o1": "dist/invoice.png", "o2": "dist/backup.tar.gz", "o3": "dist/data", "o4": "dist/target/hand.xml"}
        fine = {"f1": "dist/a/app.js.map", "f2": "dist/target/classes/ReportMapper.xml", "f3": "dist/.cache/x/report.json"}
        for name, f in {**odd, **fine}.items():
            p = self.worktree(name) / f
            p.parent.mkdir(parents=True)
            p.write_text("x")
        self.plan()
        for name in odd:
            self.reviewed(name, "ignored_files")
        for name in fine:
            self.assertEqual(self.verdict(name), "cleanable", self.items[name]["reasons"])

    def test_an_unreadable_reflog_or_folder_is_never_free(self):
        self.worktree("done")
        log = self.repo / ".git/logs/refs/heads/done"
        log.chmod(0)
        try:
            self.plan()
        finally:
            log.chmod(0o600)
        self.reviewed("done", "recent")

    def test_a_folder_that_cannot_be_listed_leaves_nothing_cleanable(self):
        """Links into a worktree may be in it, so nothing is known to be free, in the plan and at the cleanup."""
        self.worktree("done")
        closed = self.worktree("linking") / "node_modules"
        closed.mkdir()
        (closed / "dep").symlink_to(self.tmp / "wt/done")
        closed.chmod(0)
        try:
            self.plan()
            self.reviewed("done", "usage_unknown")
            closed.chmod(0o700)
            (closed / "dep").unlink()
            self.plan()
            self.assertEqual(self.verdict("done"), "cleanable")
            self.confirm()
            closed.chmod(0)
            out = self.apply(0)["data"]
        finally:
            closed.chmod(0o700)
        self.assertEqual({x["result"] for x in out["results"]}, {"skipped"})
        self.assertIn("done", self.heads())

    def test_a_link_into_a_worktree_nested_in_the_checkout_counts(self):
        inner = self.repo / ".claude/worktrees/inner"
        (self.repo / ".git/info/exclude").write_text(".claude/\nnode_modules/\n")
        self.git(self.repo, "worktree", "add", "-q", "--no-track", "-b", "inner", str(inner), "origin/master")
        (self.repo / "node_modules/@s").mkdir(parents=True)
        (self.repo / "node_modules/@s/pkg").symlink_to(inner)
        self.plan()
        self.reviewed("inner", "linked_from")

    def test_a_source_that_cannot_be_read_leaves_nothing_cleanable(self):
        """Each place that tells what is in use: unreadable means unknown, missing means nobody."""
        self.worktree("done")
        shutil.copytree(REPO / "adapters/claude-code/stops", self.adapters / "claude-code/stops")
        for host in ("claude-code", "codex", "antigravity"):
            shutil.copytree(REPO / f"adapters/{host}/transcripts", self.adapters / f"{host}/transcripts")
        desk = self.tmp / "desk"
        self.env["CLAUDE_DESKTOP_SESSIONS_DIR"] = str(desk)
        self.conf["branches"]["in_use_files"] = [str(self.tmp / "slots/*/manifest.json")]
        self.save_conf()
        self.plan()
        self.assertEqual(self.verdict("done"), "cleanable", self.items["done"]["reasons"])
        folders = [desk / "a/b", self.home / ".claude/projects/p", self.home / ".codex/sessions/2026",
                   self.home / ".gemini/antigravity/brain/c", self.state / "runtime/leases", self.tmp / "slots/one"]
        for folder in folders:
            folder.mkdir(parents=True, exist_ok=True)
        self.plan()
        self.assertEqual(self.verdict("done"), "cleanable", self.items["done"]["reasons"])
        for folder in folders:
            with self.subTest(folder=folder.name):
                folder.chmod(0)
                try:
                    self.plan()
                finally:
                    folder.chmod(0o700)
                self.reviewed("done", "usage_unknown")
        for made, text in ((desk / "a/b/local_1.json", "{broken"), (self.state / "stops/index.json", "{broken")):
            with self.subTest(file=made.name):
                made.parent.mkdir(parents=True, exist_ok=True)
                made.write_text(text)
                self.plan()
                made.unlink()
                self.reviewed("done", "usage_unknown")
        (self.tmp / "elsewhere").mkdir()
        shutil.rmtree(self.home / ".claude/projects")
        (self.home / ".claude/projects").symlink_to(self.tmp / "elsewhere")  # the reader skips a linked store
        self.plan()
        self.reviewed("done", "usage_unknown")

    def test_release_branches_are_never_offered(self):
        for b in ("release/1.2", "hotfix/1.2.1"):
            self.git(self.repo, "branch", b, "origin/master")
        self.plan()
        for b in ("release/1.2", "hotfix/1.2.1"):
            self.reviewed(b, "protected")

    def test_a_restore_overwrites_nothing(self):
        wt = self.worktree("done")
        self.plan()
        out = self.clean()["data"]
        tip = self.commit(self.worktree("other"), "x.txt", "x")
        self.git(self.repo, "branch", "done", tip)
        why = self.cli("branches", "restore", out["record_id"], rc=3)["error"]["results"][0]["why"]
        self.assertIn("已有同名分支", why)
        self.assertEqual(self.git(self.repo, "rev-parse", "done"), tip)
        self.git(self.repo, "branch", "-D", "done")
        wt.mkdir()
        (wt / "mine.txt").write_text("mine")
        why = self.cli("branches", "restore", out["record_id"], rc=3)["error"]["results"][0]["why"]
        self.assertIn("目录已被占用", why)
        self.assertEqual((wt / "mine.txt").read_text(), "mine")
        shutil.rmtree(wt)
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "origin/master")
        self.assertIn("工作树", self.cli("branches", "restore", out["record_id"], rc=3)["error"]["results"][0]["why"])

    def test_an_error_midway_keeps_the_record_of_what_went(self):
        sys.path.insert(0, str(DELIVERY.parent))
        import branches as mod
        for n in ("r1", "r2"):
            self.worktree(n)
        self.plan()
        self.confirm()
        real, env = mod._remove, dict(os.environ)

        def second_breaks(repo, item, *rest):
            if item["branch"] == "r2":
                raise OSError("disk")
            return real(repo, item, *rest)

        import config as cfg
        import data as data_mod
        os.environ.clear()
        os.environ.update(self.env)
        mod._remove = second_breaks
        try:
            path = self.tmp / "out/plan.json"
            with self.assertRaises(mod.BranchesError) as caught:
                mod.clean(cfg.load(), self.state, data_mod.Data(None), None, plan_path=path,
                          apply=json.loads(path.read_text())["id"])
        finally:
            mod._remove = real
            os.environ.clear()
            os.environ.update(env)
        out = caught.exception.extra
        self.assertEqual({x["branch"]: x["result"] for x in out["results"]}, {"r1": "removed", "r2": "failed"})
        self.cli("branches", "restore", out["record_id"])
        self.assertIn("r1", self.heads())

    def test_the_question_names_a_worktree_without_a_branch(self):
        wt = self.tmp / "wt/loose"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(wt), "origin/master")
        self.plan("--idle-days", "0")
        hid = self.apply(1)["error"]["hitl"]
        shown = json.dumps(self.cli("hitl", "show", hid), ensure_ascii=False)
        self.assertIn("wt/loose", shown)
        self.assertIn("0 天", shown)

    def test_a_broken_record_line_does_not_stop_a_restore(self):
        self.worktree("done")
        self.plan()
        out = self.clean()["data"]
        with open(out["record"], "a", encoding="utf-8") as fh:
            fh.write('{"repo": "ap')
        back = self.cli("branches", "restore", out["record_id"])
        self.assertEqual(back["data"]["results"][0]["result"], "restored")
        self.assertIn("1", " ".join(back["warnings"]))

    def test_a_folder_git_left_behind_is_reported_as_such(self):
        stuck = self.worktree("done") / "node_modules/pkg"
        stuck.mkdir(parents=True)
        (stuck / "f").write_text("x")
        self.plan()
        stuck.chmod(0o500)
        try:
            out = self.clean(rc=3)
        finally:
            stuck.chmod(0o700)
        self.assertIn("只删了一部分", json.dumps(out, ensure_ascii=False))


class ConfirmationTests(BranchesCase):
    """The plan id is printed to whoever made the plan, so it proves nothing: an answered question does."""

    def test_nothing_goes_before_the_owner_answered(self):
        wt = self.worktree("done")
        self.plan()
        first, again = self.apply(1)["error"], self.apply(1)["error"]
        self.assertEqual(first["hitl"], again["hitl"])  # asked once
        item = self.cli("hitl", "show", first["hitl"])["data"]
        item = item.get("item", item)
        self.assertEqual((item["gate"], item["hard_gate"], item["recommended"]), ("delete", True, None))
        self.assertIn("1 个分支", item["title"] + item["body"])
        self.assertIn("app：done，提交保留在 remotes/origin/master", item["body"])  # what is approved, not only how much
        self.assertTrue(wt.is_dir())
        self.assertIn("done", self.heads())
        self.assertNotIn("refs/loome/saved", self.refs())

    def test_a_refusal_holds_and_one_answer_counts_once(self):
        self.worktree("done")
        self.plan()
        self.confirm("不清理")
        self.assertEqual(self.apply(1)["error"]["code"], "declined")
        self.assertIn("done", self.heads())
        out = self.clean()["data"]  # asked again, and confirmed
        self.cli("branches", "restore", out["record_id"])
        self.assertEqual(self.apply(1)["error"]["code"], "unconfirmed")
        self.assertIn("done", self.heads())

    def test_a_confirmation_is_for_one_list_only(self):
        self.worktree("one")
        self.plan()
        self.confirm()
        self.worktree("two")
        self.plan()
        self.assertEqual(self.apply(1)["error"]["code"], "unconfirmed")
        self.assertLessEqual({"one", "two"}, self.heads())

    def test_an_item_closed_without_an_answer_confirms_nothing(self):
        self.worktree("done")
        self.plan()
        hid = self.apply(1)["error"]["hitl"]
        sys.path.insert(0, str(DELIVERY.parents[1].parent))
        from core.handoff import hitl
        hitl.close_item(self.state, hid, reason="expired", answer="清理")
        self.assertEqual(self.apply(1)["error"]["code"], "unconfirmed")
        self.assertIn("done", self.heads())


class OverviewTests(BranchesCase):
    def seed(self):
        self.conf["branches"]["requirements"] = {"1.1.2": ["feature/int"]}
        self.save_conf()
        wt = self.worktree("feature/int")
        self.commit(wt, "a.txt", "a")
        self.git(self.repo, "branch", "feature/int--part", "feature/int")
        self.commit(self.worktree("codex/kw"), "b.txt", "b", "fix\n\n--story=1022999@tapd-1 --user=x")
        self.commit(self.worktree("codex/unknown"), "c.txt", "c")
        work = {"id": "it-1", "parent": "1.1.2", "title": "收尾", "stage": "working", "pending": {}, "role": "owner",
                "project": "demo", "owner": "s-owner", "gate": "acceptance"}
        d = self.state / "data/stops"
        d.mkdir(parents=True)
        (d / "issues.json").write_text(json.dumps({"schema": 1, "issues": {"IT-1": {
            "ref": "IT-1", "status": "ready", "criteria": [], "paused": False, "updated_at": OLD,
            "sessions": [{"ids": ["s-owner"], "cwd": None}], "work": work}}}))

    def test_one_row_per_requirement_and_no_guessing(self):
        self.seed()
        before = self.refs()
        data = self.cli("branches", "overview")["data"]
        rows = {r["requirement"]: r for r in data["requirements"]}
        row = rows["1.1.2"]
        self.assertEqual((row["repos"][0]["ahead"], row["repos"][0]["behind"], row["repos"][0]["pushed"]), (1, 0, False))
        self.assertEqual(row["branches"], 2)
        self.assertEqual(row["sessions"], [{"session": "s-owner", "task": "收尾"}])
        self.assertIn("你", row["waiting_on"])
        self.assertEqual(rows["TAPD 1022999"]["branches"], 1)
        self.assertEqual(data["unregistered"]["branches"], 1)
        self.assertIn("remote_at", row["repos"][0])
        self.assertEqual(before, self.refs())

    def test_records_are_named_by_number_or_alias_and_tasks_count_for_their_requirement(self):
        made = self.cli("data", "add", "work_item", "--data", json.dumps({"title": "商城", "type": "feature", "status": "ready", "visibility": "shared", "project": "demo"}))
        it = made["data"]["record"]
        task = self.cli("data", "add", "work_item", "--data", json.dumps(
            {"title": "t", "type": "task", "status": "ready", "visibility": "shared", "parent": it["id"], "project": "demo"}))["data"]["record"]
        self.git(self.repo, "branch", f"fix/{task['alias']}", "origin/master")
        self.conf["branches"]["count_only"] = ["old-*"]
        self.save_conf()
        self.new_repo("old-1")
        data = self.cli("branches", "overview")["data"]
        self.assertEqual([(r["requirement"], r["title"], r["branches"]) for r in data["requirements"]],
                         [(it.get("number") or it["alias"], "商城", 1)])
        self.assertTrue(data["requirements"][0]["repos"][0]["remote_at"])
        self.assertEqual(data["unregistered"]["branches"], 0)

    def test_workbench_has_the_block_without_branch_names(self):
        self.seed()
        self.env["LOOME_WORKBENCH_RENDERER"] = str(REPO / "adapters/mermaid/workbench/renderer.py")
        page = Path(self.cli("workbench", "render")["data"]["path"]).read_text()
        block = page.split("## 需求进度", 1)[1].split("\n## ", 1)[0]
        self.assertIn("1.1.2", block)
        self.assertIn("未登记", block)
        self.assertNotIn("feature/int", block)
        self.assertNotIn("codex/", block)


if __name__ == "__main__":
    unittest.main()
