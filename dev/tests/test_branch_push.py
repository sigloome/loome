"""End-to-end tests for `delivery.py branches push`: the CLI with a fake HOME, a local bare remote and real test runs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_testing import TestsTestCase, write_json  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core/hooks"))


class BranchPushTests(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.env["LOOME_STATE_ROOT"] = str(self.tmp / "state")
        (self.tmp / "state").mkdir()
        self.write(".gitignore", "local/\n.loome/\n")
        self.write("src/app.py", "def run(): return 1\n")
        self.write_test("tests/test_app.py", name="app", value="True")
        self.git("checkout", "-q", "-B", "main")
        self.commit("initial")
        self.bare = self.tmp / "remote.git"
        self.git("init", "--bare", "-q", "-b", "main", str(self.bare))
        self.git("remote", "add", "origin", str(self.bare))
        self.git("push", "-q", "origin", "main", "main:test-web", "main:feature/shared", "main:ci-web-prod", "main:trunk")
        self.git("checkout", "-q", "-b", "work")
        self.listed(["test-web", "main", "ci-web-prod", "gone"])
        self.work_item = self.item()["alias"]

    def out(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True).stdout

    def listed(self, names, url=None):
        home = Path(self.env["HOME"]) / ".loome/config"
        home.mkdir(parents=True, exist_ok=True)
        write_json(home / "loome.json", {"schema": 1, "push_branches": {url or str(self.bare): names}})

    def change(self, value="2"):
        self.write("src/app.py", f"def run(): return {value}\n")
        self.commit(f"return {value}")
        return self.head()

    def head(self):
        return self.out("rev-parse", "HEAD").strip()

    def tip(self, branch="test-web"):
        return self.out("ls-remote", str(self.bare), f"refs/heads/{branch}").split()[0]

    def a_run(self):
        return self.ok("test", "run", "--repo", "app", "--full", "--for", self.work_item)["alias"]

    def push(self, *args, branch="test-web"):
        code, out = self.run_cli("branches", "push", "--repo", str(self.repo), "--branch", branch, *args)
        return code, out.get("data") if out["ok"] else out["error"]

    def refused(self, code, *args, branch="test-web", says=""):
        before = self.out("ls-remote", str(self.bare))
        rc, err = self.push(*args, branch=branch)
        self.assertNotEqual(rc, 0)
        self.assertEqual(err["code"], code, err)
        self.assertIn(says, json.dumps(err, ensure_ascii=False))
        self.assertEqual(self.out("ls-remote", str(self.bare)), before)
        return err

    def test_a_tested_commit_is_pushed_and_logged(self):
        old, new = self.tip(), self.change()
        run = self.a_run()
        rc, out = self.push("--run", run, "--dry-run")
        self.assertEqual((rc, out["verdict"], self.tip()), (0, "would_push", old))
        rc, out = self.push("--run", run)
        self.assertEqual((rc, out["verdict"], self.tip()), (0, "pushed", new), out)
        logs = list(self.tmp.rglob("branch-pushes.jsonl"))
        row = json.loads(logs[0].read_text().splitlines()[-1])
        self.assertEqual((row["branch"], row["old"], row["new"], row["runs"]), ("test-web", old, new, [run]))
        self.assertEqual(self.push()[1]["verdict"], "up_to_date")

    def test_main_release_default_and_unlisted_branches_are_refused(self):
        self.change()
        run = self.a_run()
        for branch in ("main", "master", "ci-web-prod", "release/1.2", "hotfix/x", "team/Production"):
            self.refused("refused", "--run", run, branch=branch, says="never pushed this way")
        self.refused("refused", "--run", run, branch="feature/shared", says="has not listed")
        self.refused("refused", "--run", run, branch="gone", says="does not exist")
        self.listed(["trunk"])
        self.git("--git-dir", str(self.bare), "symbolic-ref", "HEAD", "refs/heads/trunk")
        self.refused("refused", "--run", run, branch="trunk", says="default branch")
        self.refused("usage", "--run", run, branch="+test-web")
        self.listed(["*", "test-*"])
        self.refused("refused", "--run", run, says="has not listed")
        self.listed(["test-web"], url="https://other.example/app.git")
        self.refused("refused", "--run", run, says="has not listed")
        (Path(self.env["HOME"]) / ".loome/config/loome.json").unlink()
        self.refused("refused", "--run", run, says="has not listed")

    def test_a_moved_remote_and_rewritten_history_are_refused_until_merged(self):
        other = self.tmp / "other"
        self.git("clone", "-q", "-b", "test-web", str(self.bare), str(other))
        (other / "theirs.txt").write_text("x\n")
        self.git("-C", str(other), "add", ".")
        self.git("-C", str(other), "commit", "-qm", "theirs")
        self.git("-C", str(other), "push", "-q", "origin", "test-web")
        self.change()
        err = self.refused("behind", "--run", self.a_run())
        self.assertIn("merge origin/test-web", err["next_command"])
        self.git("merge", "-q", "--no-edit", "origin/test-web")
        self.refused("untested", says="name the passing test run")
        rc, out = self.push("--run", self.a_run())
        self.assertEqual((rc, self.tip()), (0, self.head()), out)
        self.git("commit", "-q", "--amend", "-m", "rewritten")
        self.refused("behind", "--run", self.a_run())

    def test_only_a_passing_run_on_this_very_commit_counts(self):
        self.change()
        run = self.a_run()
        self.change("3")
        self.refused("untested", "--run", run, says="the run is on")
        self.refused("untested", "--run", "TR-00000000", says="no such testrun")
        self.write("src/app.py", "def run(): return 4\n")
        self.refused("untested", "--run", self.a_run(), says="clean")

    def test_a_failed_run_on_the_commit_blocks_until_a_run_of_its_scope_passes(self):
        self.write_test("tests/test_mine.py", name="mine", tag=f"[{self.work_item}]")
        self.write_test("tests/test_env.py", name="env", value="__import__('os').path.exists('/nonexistent-loome') or "
                        "__import__('os').environ.get('ENV_OK') == '1'")
        self.change()
        _, out = self.run_cli("test", "run", "--repo", "app", "--full", "--for", self.work_item)
        self.assertEqual(out["data"]["outcome"], "failed", out)
        partial = self.ok("test", "run", "--repo", "app", "--item", self.work_item)["alias"]
        self.refused("untested", "--run", partial, says="failed on this commit")
        self.env["ENV_OK"] = "1"
        run = self.a_run()
        del self.env["ENV_OK"]
        self.write("src/app.py", "next = 'change'\n")  # a failure on uncommitted changes is not about this commit
        self.run_cli("test", "run", "--repo", "app", "--full", "--for", self.work_item)
        self.git("checkout", "src/app.py")
        rc, out = self.push("--run", run)
        self.assertEqual((rc, out.get("verdict")), (0, "pushed"), out)

    def test_a_log_that_cannot_be_written_is_a_warning_and_a_rejecting_hook_stops_the_push(self):
        new = self.change()
        hook = self.repo / ".git/hooks/pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        run = self.a_run()
        self.refused("state", "--run", run, says="rejected")
        hook.unlink()
        (self.tmp / "state/branch-pushes.jsonl").mkdir()
        rc, env = self.run_cli("branches", "push", "--repo", str(self.repo), "--branch", "test-web", "--run", run)
        self.assertEqual((rc, self.tip()), (0, new), env)
        self.assertIn("log could not be written", env["warnings"][0])

    def test_option_like_settings_cannot_widen_the_push(self):
        self.change()
        run = self.a_run()
        self.git("tag", "-a", "v1", "-m", "v1")
        self.git("config", "push.followTags", "true")
        self.git("config", "push.pushOption", "merge_request.create")  # the bare remote would reject any option
        self.assertEqual(self.push("--run", run)[0], 0)
        self.assertNotIn("v1", self.out("ls-remote", str(self.bare)))
        self.change("5")
        self.git("remote", "set-url", "--push", "origin", str(self.tmp / "elsewhere.git"))
        self.refused("refused", "--run", self.a_run(), says="one URL")


class PushInChainTests(unittest.TestCase):
    def test_only_a_push_chained_with_other_steps_is_sent_back(self):
        import commit_gate
        chained = ["S=/tmp/s; R=/tmp/r\ncd $R; git diff > $S/p\ncat > $S/m <<'M'\ntest: x\nM\n"
                   "git commit -qa -F $S/m || { echo no; exit 1; }\n"
                   "git merge-base --is-ancestor origin/t HEAD && git push origin HEAD:t 2>&1 | tail -2",
                   "git fetch -q && git push", "{ git add -A; git push; }", "git -C /r commit -F /m; git -C /r push origin x"]
        alone = ["git push origin HEAD:t", "git -C /r push origin HEAD:t 2>&1 | tail -3", "cd /r && git push",
                 "git fetch; git push --dry-run", "git commit -m 'fix; git push'", "git stash push -m x; ls",
                 "git push origin ${BRANCH}", "git push origin HEAD@{0}:refs/heads/x", "git push origin HEAD |& tail -3",
                 "cat > /tmp/n.md <<\\EOF\na\ngit push origin x\nEOF\nls",
                 "cat > /tmp/n.md <<'END-DOC'\na\ngit push origin x\nEND-DOC\nls", "<<abc " * 8000 + "; git push",
                 "cat > /tmp/x.md <<'E'\nthen\ngit push origin x\nE\nls", "echo \"unclosed; git push"]
        for command in chained:
            self.assertEqual(commit_gate.decide(command, "/tmp")[0], 2, command)
        for command in alone:
            self.assertFalse(commit_gate.push_in_chain(command), command)

    def test_a_push_hidden_in_a_temporary_script_is_sent_back(self):
        import tempfile

        import commit_gate
        with tempfile.TemporaryDirectory() as tmp:
            pushes, harmless = Path(tmp) / "a.sh", Path(tmp) / "b.sh"
            pushes.write_text("set -e\nb=$2\n[ \"$3\" = go ] && { git -C /r push origin HEAD:refs/heads/$b 2>&1 | tail -5; }\n")
            harmless.write_text("git -C /r fetch\n# git push later\necho 'git push'\n")
            for command in (f"sh {pushes}", f"S={tmp}; bash -e $S/a.sh app test-web go", f"cd {tmp} && sh a.sh",
                            f"cat > {tmp}/new.sh <<'E'\ngit push origin x\nE\nsh {tmp}/new.sh"):
                self.assertEqual(commit_gate.decide(command, "/")[0], 2, command)
            for command in (f"sh {harmless}", f"cat {pushes}", "sh /usr/share/none/push.sh", f"sh {tmp}/missing.sh"):
                self.assertFalse(commit_gate.push_in_temp_script(command, "/"), command)
            # Text about a push is not a push, and the script this command writes counts, not the older file.
            writes_doc, message = Path(tmp) / "c.sh", Path(tmp) / "d.sh"
            writes_doc.write_text("cat > /tmp/n.md <<'E'\ngit push origin main\nE\n")
            message.write_text('git commit -m "a\ngit push later\nb"\n')
            os.mkfifo(Path(tmp) / "fifo.sh")
            for command in (f"sh {writes_doc}", f"sh {message}", f"sh -n {pushes}", f"bash {tmp}/fifo.sh",
                            f"cat > {pushes} <<'E'\necho ok\nE\nsh {pushes}", "cd ~nosuchuser && sh a.sh",
                            f"cat > {tmp}/n.md <<'E'\ngit push x\nE\ncat > {tmp}/r.sh <<'E'\necho\nE\nsh {tmp}/r.sh"):
                self.assertFalse(commit_gate.push_in_temp_script(command, "/"), command)
            (Path(tmp) / "e.sh").write_text("if true; then git push origin x; fi\n")
            self.assertTrue(commit_gate.push_in_temp_script(f"sh {tmp}/e.sh", "/"))
            subprocess.run(["git", "init", "-q", tmp], check=True)
            subprocess.run(["git", "-C", tmp, "add", "e.sh"], check=True)
            self.assertFalse(commit_gate.push_in_temp_script(f"sh {tmp}/e.sh", "/"), "a repository's own script")
            slow = "cat <<" + "a" * 100_000 + "\n" + "<<a " * 90 + "x" * 90_000 + f"\nsh {tmp}/none.sh"
            start = time.monotonic()
            commit_gate.push_in_temp_script(slow, "/")
            self.assertLess(time.monotonic() - start, 5)


if __name__ == "__main__":
    unittest.main()
