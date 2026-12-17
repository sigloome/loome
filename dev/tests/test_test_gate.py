"""The `tests` gate accepts only a run that loome itself executed (docs/stages.md, docs/tests.md).

[IT-66326755.AC2] A hand-written `status: passed` is not evidence: the gate wants a `testrun`
record made by `delivery.py test run` (exit code 0, at least one executed test, no failures, a clean
tree, the commit that is the evidence branch's HEAD). Each test gets a fake HOME, a temporary repo
and its own store, and drives the real CLI.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO_ROOT / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO_ROOT / "core" / "hooks"))
sys.path.insert(0, str(REPO_ROOT / "install"))

import config as cfg  # noqa: E402
import testing  # noqa: E402
from test_delivery import write_json  # noqa: E402
from test_testing import TestsTestCase  # noqa: E402

CHECKER = REPO_ROOT / "core" / "skills" / "development-workflow" / "scripts" / "check_gate.py"

EMPTY_SUITE = "import unittest\n"  # names the item but defines no test: `Ran 0 tests`


class GateRunTestCase(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "-b", "feat/r1")
        self.it = self.item()
        self.write_test("tests/test_mall.py", tag=f"[{self.it['alias']}.AC1]")
        self.commit("tests")
        self.n = 0

    def evidence(self, items, phase="verified", kind=None, branches=("feat/r1",), requirement=True):
        self.n += 1
        body = {"requirement_id": self.it["alias"], "phase": phase, "branches": list(branches),
                "evidence": {"review": self.passed(), "render": self.passed(no_ui_reason="none"), **items}}
        if not requirement:
            del body["requirement_id"]
        if not branches:
            del body["branches"]
        if kind:
            body["kind"] = kind
        path = self.repo / "local" / "requirements" / f"e{self.n}" / "gate-evidence.json"
        write_json(path, body)
        return str(path)

    @staticmethod
    def passed(**extra):
        return {"status": "passed", "evidence": "see log", **extra}

    def run_tests(self, **kw):
        return self.tcli("run", "--repo", "app", "--item", self.it["alias"])

    def forge(self, **over):
        """A record written by hand through the store, as an agent could."""
        data = {"title": "forged run", "repo": "app", "mode": "item", "command": "x", "exit_code": 0, "outcome": "passed",
                "counts": {"total": 3, "passed": 3}, "expect": "pass", "source": "run", "dirty": False,
                "commit": self.git_out("rev-parse", "HEAD"), "root": str(self.repo), "log": "/x.log",
                "verifies": [self.it["alias"]], **over}
        return self.data_cli("add", "testrun", "--data", json.dumps(data))["record"]["alias"]

    def git_out(self, *args):
        import subprocess
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def blocked(self, items, roots=(), **kw):
        extra = [a for r in roots for a in ("--root", r)]
        err = self.fails("gate", "check", "--evidence", self.evidence(items, **kw), *extra, code=1, error="gate")
        return err["message"]

    def passes(self, items, roots=(), **kw):
        extra = [a for r in roots for a in ("--root", r)]
        return self.ok("gate", "check", "--evidence", self.evidence(items, **kw), *extra)["message"]


class TestsGateTests(GateRunTestCase):
    def test_hand_written_passed_is_blocked_with_the_command_to_run(self):
        msg = self.blocked({"tests": self.passed(test_count=5, repo="app")})
        self.assertIn("hand-written", msg)
        self.assertIn("delivery.py test run --repo app", msg)
        self.assertIn(f"--for {self.it['alias']}", msg)

    def test_valid_loome_run_passes(self):
        run = self.run_tests()
        self.assertEqual(run["outcome"], "passed")
        self.assertIn("PASS verified", self.passes({"tests": self.passed(runs=[run["alias"]])}))

    def test_non_zero_exit_is_blocked(self):
        self.write_test("tests/test_mall.py", value="False", tag=f"[{self.it['alias']}.AC1]")
        self.commit("break")
        run = self.run_tests()
        self.assertEqual(run["exit_code"], 1)
        self.assertIn(run["alias"], self.blocked({"tests": self.passed(runs=[run["alias"]])}))

    def test_zero_tests_executed_is_blocked(self):
        self.write("tests/test_mall.py", f"# [{self.it['alias']}.AC1]\n" + EMPTY_SUITE)
        self.commit("empty")
        run = self.run_tests()
        self.assertNotEqual(run["outcome"], "passed")
        self.assertIn("executed", self.blocked({"tests": self.passed(runs=[run["alias"]])}))
        # Also a hand-made record that claims exit 0 and passed but counts only skipped tests.
        alias = self.forge(counts={"total": 2, "skipped": 2})
        self.assertIn("executed", self.blocked({"tests": self.passed(runs=[alias])}))

    def test_failures_in_an_exit_zero_record_are_blocked(self):
        for counts in ({"total": 3, "passed": 2, "failed": 1}, {"total": 3, "passed": 2, "errors": 1}):
            alias = self.forge(counts=counts)
            self.assertIn("failure", self.blocked({"tests": self.passed(runs=[alias])}))

    def test_a_run_of_an_older_commit_is_blocked(self):
        run = self.run_tests()
        self.write("src/more.py", "x = 1\n")
        self.commit("later")
        msg = self.blocked({"tests": self.passed(runs=[run["alias"]])})
        self.assertIn("branch feat/r1", msg)
        self.assertIn("rerun", msg.lower())
        # Strict: a later commit that touches only a document also needs a new run.
        self.run_tests()
        self.write("README.md", "docs\n")
        self.commit("docs")
        self.assertIn("branch feat/r1", self.blocked({"tests": self.passed(runs=[run["alias"]])}))

    def test_a_run_on_a_dirty_tree_is_blocked(self):
        self.write("src/wip.py", "x = 1\n")
        run = self.run_tests()
        self.assertTrue(self.data_cli("get", run["alias"])["data"]["dirty"])
        self.assertIn("uncommitted", self.blocked({"tests": self.passed(runs=[run["alias"]])}))

    def test_a_hand_recorded_run_is_not_a_loome_run(self):
        out = self.tcli("record", "--repo", "app", "--for", self.it["alias"], "--command", "ci job",
                        "--outcome", "passed", "--total", "4", "--passed", "4",
                        "--commit", self.git_out("rev-parse", "HEAD"), "--env", "ci")
        self.assertIn("not run by loome", self.blocked({"tests": self.passed(runs=[out["alias"]])}))
        alias = self.forge(source=None)  # a store record that never claims to be a run
        self.assertIn("not run by loome", self.blocked({"tests": self.passed(runs=[alias])}))

    def test_unknown_alias_and_non_list_runs_are_blocked(self):
        self.assertIn("TR-00000000", self.blocked({"tests": self.passed(runs=["TR-00000000"])}))
        self.assertIn("hand-written", self.blocked({"tests": self.passed(runs="TR-00000000")}))

    def test_the_record_holds_what_the_gate_needs_and_no_environment(self):
        run = self.run_tests()
        d = self.data_cli("get", run["alias"])["data"]
        for key in ("command", "root", "branch", "commit", "dirty", "started_at", "ended_at", "exit_code",
                    "counts", "log", "source"):
            self.assertIn(key, d)
        self.assertEqual((d["source"], d["branch"], d["dirty"], d["exit_code"]), ("run", "feat/r1", False, 0))
        self.assertTrue(Path(d["log"]).is_file())
        self.assertLessEqual(d["started_at"], d["ended_at"])
        self.assertEqual(Path(d["root"]).resolve(), self.repo.resolve())
        self.assertNotIn("env", d)

    def test_phases_without_the_tests_gate_are_unaffected(self):
        self.passes({"readiness": self.passed()}, phase="prepared")
        self.passes({"plan": self.passed(), "ui_basis": self.passed(no_ui_reason="x")}, phase="implementing")


class RegressionTestGateTests(GateRunTestCase):
    def bug_items(self, **extra):
        return {"root_cause": self.passed(), "fix_decision": self.passed(choice="a", skip_reason="obvious"),
                "regression_test": self.passed(), **extra}

    def test_hand_written_regression_test_is_blocked_and_a_run_passes(self):
        run = self.run_tests()
        base = {"tests": self.passed(runs=[run["alias"]])}
        msg = self.blocked({**base, **self.bug_items()}, kind="bug")
        self.assertIn("regression_test", msg)
        self.assertIn("hand-written", msg)
        items = {**base, **self.bug_items(regression_test=self.passed(runs=[run["alias"]]))}
        self.assertIn("PASS verified", self.passes(items, kind="bug"))


class ExceptionTests(GateRunTestCase):
    EXC = {"kind": "no_registered_command", "reason": "static site, no test command yet",
           "approved_by": "alice", "approved_at": "2026-12-16"}

    def unregister(self):
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["tests"] = {}
        write_json(path, conf)

    def test_no_registered_command_needs_a_named_visible_exception(self):
        self.unregister()
        self.assertIn("hand-written", self.blocked({"tests": self.passed(repo="docs-site")}))
        for broken in ({**self.EXC, "approved_by": ""}, {**self.EXC, "reason": ""}, {**self.EXC, "kind": "other"}):
            self.assertIn("exception", self.blocked({"tests": self.passed(repo="docs-site", exception=broken)}))
        msg = self.passes({"tests": self.passed(repo="docs-site", exception=self.EXC)})
        self.assertIn("tests exception", msg)
        self.assertIn("no_registered_command", msg)
        self.assertIn("alice", msg)

    def test_the_exception_is_refused_when_a_command_is_registered(self):
        msg = self.blocked({"tests": self.passed(repo="app", exception=self.EXC)})
        self.assertIn("registered", msg)

    def test_remote_only_takes_a_recorded_ci_run_for_the_head_commit(self):
        exc = {**self.EXC, "kind": "remote_only", "reason": "needs the device farm"}
        self.assertIn("recorded", self.blocked({"tests": self.passed(repo="app", exception=exc)}))
        head = self.git_out("rev-parse", "HEAD")
        out = self.tcli("record", "--repo", "app", "--for", self.it["alias"], "--command", "ci job 7",
                        "--outcome", "passed", "--total", "4", "--passed", "4", "--commit", head, "--env", "ci")
        item = self.passed(repo="app", exception=exc, runs=[out["alias"]])
        self.assertIn("remote_only", self.passes({"tests": item}))
        stale = self.tcli("record", "--repo", "app", "--for", self.it["alias"], "--command", "ci job 6",
                          "--outcome", "passed", "--total", "4", "--passed", "4", "--commit", "0" * 40,
                          "--env", "ci")
        self.assertIn("branch feat/r1", self.blocked({"tests": {**item, "runs": [stale["alias"]]}}))
        failing = self.tcli("record", "--repo", "app", "--for", self.it["alias"], "--command", "ci job 8",
                            "--outcome", "failed", "--total", "4", "--passed", "3", "--failed", "1",
                            "--commit", head, "--env", "ci")
        self.assertIn(failing["alias"], self.blocked({"tests": {**item, "runs": [failing["alias"]]}}))


class CommitTimeTests(GateRunTestCase):
    """TG1: committing stays possible after a valid run; claiming a phase stays strict."""

    def setUp(self):
        super().setUp()
        import commit_gate
        self.hook = commit_gate
        self.state = self.tmp / "state"
        (self.state / "requirements" / "R1").mkdir(parents=True)
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home), "LOOME_STATE_ROOT": str(self.state),
                                             "LOOME_DATA_DB": self.env["LOOME_DATA_DB"],
                                             "LOOME_DATA_CLI": self.env["LOOME_DATA_CLI"]})
        patch.start()
        self.addCleanup(patch.stop)

    def put_evidence(self, run_alias):
        body = {"requirement_id": self.it["alias"], "phase": "verified", "branches": ["feat/r1"],
                "evidence": {"tests": self.passed(runs=[run_alias]), "review": self.passed(),
                             "render": self.passed(no_ui_reason="none")}}
        path = self.state / "requirements" / "R1" / "gate-evidence.json"
        write_json(path, body)
        return str(path)

    def hook_says(self):
        return self.hook.decide(f"git -C {self.repo} commit -m next", str(self.tmp))

    def test_two_successive_commits_pass_the_hook_on_one_valid_run(self):
        run = self.run_tests()
        evidence = self.put_evidence(run["alias"])
        for n in (1, 2, 3):
            self.write(f"src/f{n}.py", f"x = {n}\n")
            self.git("add", "-A")
            code, msg = self.hook_says()
            self.assertEqual(code, 0, f"commit {n}: {msg}")
            self.commit(f"fix {n}")
        # Claiming or advancing the phase is still strict about the same stale run.
        err = self.fails("gate", "check", "--evidence", evidence, code=1, error="gate")
        self.assertIn("rerun", err["message"])

    def test_the_hook_still_blocks_a_run_that_is_not_on_the_branch_history(self):
        self.git("checkout", "-q", "-b", "side")
        self.write("src/side.py", "y = 1\n")
        self.commit("side")
        side_run = self.run_tests()
        self.git("checkout", "-q", "feat/r1")
        self.put_evidence(side_run["alias"])
        code, msg = self.hook_says()
        self.assertEqual(code, 2, msg)
        self.assertIn("history", msg)

    def test_only_the_hook_asks_for_the_relaxed_mode(self):
        """TG4: the checker is strict by default; `--commit-time` appears only in it and in the hook."""
        callers = sorted(p.name for p in (REPO_ROOT / "core").rglob("*.py")
                         if "--commit-time" in p.read_text(encoding="utf-8"))
        self.assertEqual(callers, ["check_gate.py", "commit_gate.py"])
        for name in ("pre_push_check.py", "checks.py", "self_apply.py"):
            text = next((REPO_ROOT / "core").rglob(name)).read_text(encoding="utf-8")
            self.assertNotIn("gates.check", text)
            self.assertNotIn("check_gate", text)

    def checker(self, *flags):
        proc = subprocess.run([sys.executable, "-B", str(CHECKER), "--evidence", self.evidence_path, *flags],
                              cwd=self.repo, env=self.env, capture_output=True, text=True)
        return proc.returncode, proc.stdout

    def test_the_checker_is_strict_by_default_and_relaxed_only_on_request(self):
        run = self.run_tests()
        self.evidence_path = self.put_evidence(run["alias"])
        self.write("src/after.py", "x = 1\n")
        self.commit("after the run")
        code, out = self.checker()
        self.assertEqual(code, 1, out)
        self.assertIn("rerun", out)
        self.assertEqual(self.checker("--commit-time")[0], 0)

    def old_checker(self, verdict):
        path = self.tmp / "old_check_gate.py"
        path.write_text("import argparse, sys\n"
                        "p = argparse.ArgumentParser(); p.add_argument('--evidence', required=True); p.add_argument('--phase')\n"
                        "p.parse_args()\n"
                        f"print({verdict!r}); sys.exit({0 if verdict.startswith('PASS') else 1})\n")
        return path

    def spy(self, name, first, second=None, log=None):
        """A checker that records its arguments and exits as told on the first call (and the second)."""
        path = self.tmp / name
        log = log or self.tmp / f"{name}.log"
        path.write_text("import os, sys\n"
                        f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + ' @' + os.getcwd() + '\\n')\n"
                        f"calls = len(open({str(log)!r}).read().splitlines())\n"
                        f"code, out, err = ({first!r} if calls == 1 else {(second or first)!r})\n"
                        "print(out); sys.stderr.write(err); sys.exit(code)\n")
        return path, log

    def test_old_checkers_are_rerun_without_the_new_arguments(self):
        """TG14: after any exit that is not a verdict (exit 1 with a BLOCK line, or 0), run it as on main."""
        self.put_evidence("TR-00000000")
        cases = {
            "usage": ((2, "", "usage: x\nerror: unrecognized arguments: --commit-time --root"), (0, "PASS verified: x", ""), 0),
            "other wording": ((2, "", "bad option"), (1, "BLOCK verified: older says no", ""), 2),
            "exit 1 on unknown arguments": ((1, "", "no such option"), (0, "PASS verified: x", ""), 0),
            "a verdict is not rerun": ((1, "BLOCK verified: no", ""), (0, "PASS verified: x", ""), 2),
            "a crash stays allowed": ((5, "", "boom"), (5, "", "boom"), 0),
        }
        for name, (first, second, expected) in cases.items():
            checker, log = self.spy(name.replace(" ", "_") + ".py", first, second)
            with mock.patch.object(self.hook, "gate_checker", return_value=checker):
                code, msg = self.hook_says()
            calls = log.read_text().splitlines()
            self.assertEqual(code, expected, f"{name}: {msg}")
            self.assertIn("--commit-time", calls[0], name)
            self.assertIn(f"--root {self.repo}", calls[0], name)
            if name == "a verdict is not rerun":
                self.assertEqual(len(calls), 1)
            else:
                self.assertEqual(len(calls), 2, name)
                self.assertNotIn("--commit-time", calls[1], name)
                self.assertNotIn("--root", calls[1], name)

    def test_the_checker_keeps_the_working_directory_and_gets_the_repository_as_an_argument(self):
        self.put_evidence("TR-00000000")
        checker, log = self.spy("cwd.py", (0, "PASS verified: x", ""))
        with mock.patch.object(self.hook, "gate_checker", return_value=checker):
            self.assertEqual(self.hook_says()[0], 0)
        line = log.read_text().splitlines()[0]
        self.assertNotIn(f"@{self.repo}", line)
        self.assertIn(f"--root {self.repo}", line)

    def test_a_commit_from_outside_uses_the_exception_and_a_removed_worktree(self):
        """TG12 still holds: `git -C <repo> commit` from elsewhere, judged by the target repository."""
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["tests"] = {}
        write_json(path, conf)
        body = {"requirement_id": self.it["alias"], "phase": "verified", "branches": ["feat/r1"],
                "evidence": {"tests": self.passed(repo="docs-site", exception=ExceptionTests.EXC),
                             "review": self.passed(), "render": self.passed(no_ui_reason="none")}}
        write_json(self.state / "requirements" / "R1" / "gate-evidence.json", body)
        self.assertEqual(self.hook_says()[0], 0)
        tree = self.tmp / "wt"
        self.git("worktree", "add", "-q", "--detach", str(tree))
        alias = self.forge(root=str(tree))
        self.git("worktree", "remove", "--force", str(tree))
        self.put_evidence(alias)
        code, msg = self.hook_says()
        self.assertEqual(code, 0, msg)

    def test_a_clone_ahead_of_another_checkout_still_commits_after_its_tip_was_tested(self):
        """TG16: the next commit in a clone tested at its tip is judged in the clone, not in another checkout."""
        conf = self.repo / ".loome" / "config" / "project.json"
        data = json.loads(conf.read_text(encoding="utf-8"))
        data["delivery"]["tests"]["app"]["checkout"] = str(self.repo)  # a key that must have no effect
        write_json(conf, data)
        self.commit("a checkout key")
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone)], env=self.env, check=True,
                       capture_output=True)
        (clone / "ahead.py").write_text("x = 1\n")
        for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                                    "-m", "ahead"]):
            subprocess.run(["git", "-C", str(clone), *args], env=self.env, check=True, capture_output=True)
        tip = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], env=self.env, check=True,
                             capture_output=True, text=True).stdout.strip()
        self.put_evidence(self.forge(root=str(clone), commit=tip))
        code, msg = self.hook.decide(f"git -C {clone} commit -m next", str(self.tmp))
        self.assertEqual(code, 0, msg)

    def test_the_hooks_message_for_a_run_of_another_checkout_names_the_route_that_works(self):
        clone = self.tmp / "fork"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone)], env=self.env, check=True,
                       capture_output=True)
        (clone / "fork.py").write_text("x = 1\n")
        for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                                    "-m", "fork"]):
            subprocess.run(["git", "-C", str(clone), *args], env=self.env, check=True, capture_output=True)
        tip = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], env=self.env, check=True,
                             capture_output=True, text=True).stdout.strip()
        self.put_evidence(self.forge(root=str(clone), commit=tip))
        code, msg = self.hook_says()
        self.assertEqual(code, 2, msg)
        self.assertIn("delivery.py test run --repo app", msg)  # rerun here: the hook cannot be given another root

    def test_the_second_follow_up_commit_at_merged_names_the_implementing_route(self):
        run = self.run_tests()
        self.git("branch", "main", self.git_out("rev-list", "--max-parents=0", "HEAD"))
        self.git("branch", "-f", "main", "feat/r1")  # a fast-forward merge: main now holds the tested tip
        merged = self.git_out("rev-parse", "HEAD")
        body = {"requirement_id": self.it["alias"], "phase": "merged", "branches": ["feat/r1"],
                "evidence": {"tests": self.passed(runs=[run["alias"]]), "merge": self.passed(commit=merged),
                             "review": self.passed(), "render": self.passed(no_ui_reason="none"),
                             "specs": self.passed(), "design_check": self.passed(no_ui_reason="x"),
                             "proposals": self.passed(no_ui_reason="x"), "test_deploy": self.passed(),
                             "human_acceptance": {**self.passed(), "person": "alice", "confirmed_at": "2026-12-16"}}}
        write_json(self.state / "requirements" / "R1" / "gate-evidence.json", body)
        self.write("src/follow1.py", "x = 1\n")
        self.git("add", "-A")
        code, msg = self.hook_says()
        self.assertEqual(code, 0, msg)
        self.commit("follow-up 1")
        self.write("src/follow2.py", "x = 2\n")
        self.git("add", "-A")
        code, msg = self.hook_says()
        self.assertEqual(code, 2, msg)
        self.assertIn("implementing", msg)

    def test_commits_without_evidence_and_other_commands_behave_as_before(self):
        (self.state / "requirements" / "R1" / "gate-evidence.json").unlink(missing_ok=True)
        code, msg = self.hook_says()
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json", msg)
        self.assertEqual(self.hook.decide("git status", str(self.repo)), (0, ""))

    def test_a_run_lost_by_an_amend_names_the_way_out(self):
        run = self.run_tests()
        self.put_evidence(run["alias"])
        self.git("commit", "-q", "--amend", "--allow-empty", "-m", "amended")
        code, msg = self.hook_says()
        self.assertEqual(code, 2)
        self.assertIn("implementing", msg)
        self.assertIn("rerun", msg)


class FailClosedAndMultiRepoTests(GateRunTestCase):
    EXC = ExceptionTests.EXC

    def test_unreadable_config_does_not_accept_no_registered_command(self):
        import gates

        class Unreadable:
            def get(self, alias):
                return None

            def registered(self, repo):
                return None
        for runs in (None, Unreadable()):
            ctx = gates.RunCtx("tests", {"repo": "docs-site", "exception": self.EXC}, runs, ["feat/r1"], "r1",
                               None, "strict", False, ["main"], None)
            with self.assertRaises(gates.GateError) as caught:
                gates.check_test_runs(ctx)
            self.assertIn("cannot be accepted", str(caught.exception))

    def repos(self, *ids, **item):
        return self.passed(fingerprints={i: "f" * 8 for i in ids}, **item)

    def test_each_repo_the_evidence_covers_needs_its_own_run_or_exception(self):
        app = self.forge(repo="app")
        msg = self.blocked({"tests": self.repos("app", "web", runs=[app])})
        self.assertIn("web", msg)
        self.assertIn("fingerprints", msg)
        exc = {**self.EXC, "repo": "web"}
        self.assertIn("PASS", self.passes({"tests": self.repos("app", "web", runs=[app], exception=exc)},
                                          roots=(f"app={self.repo}",)))
        web = self.forge(repo="web")
        roots = (f"app={self.repo}", f"web={self.repo}")
        self.assertIn("PASS", self.passes({"tests": self.repos("app", "web", runs=[app, web])}, roots=roots))
        # An exception for a repo that has a registered command is refused (app is registered).
        bad = {**self.EXC, "repo": "app"}
        self.assertIn("registered", self.blocked({"tests": self.repos("app", "web", runs=[web], exception=bad)}))

    def test_single_repo_evidence_needs_no_new_field(self):
        self.assertIn("PASS", self.passes({"tests": self.repos("app", runs=[self.forge()])}))
        self.assertIn("PASS", self.passes({"tests": self.passed(runs=[self.forge()])}))


class ChangedDuringRunTests(GateRunTestCase):
    def test_a_tree_or_head_that_moves_while_the_tests_run_is_not_a_pass(self):
        cmd = f"{sys.executable} -B -m unittest {{files}}"
        for tail in ("echo more >> tests/test_mall.py",
                     "git -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m moved"):
            self.write_config(commands={"files": f"{cmd} && {tail}", "full": cmd})
            run = self.run_tests()
            self.assertEqual(run["outcome"], "error", tail)
            self.assertTrue(self.data_cli("get", run["alias"])["data"]["changed_during_run"])
            self.assertIn("while the tests ran", self.blocked({"tests": self.passed(runs=[run["alias"]])}))
            self.git("checkout", "-q", "--", ".")


# -- review round 2 (TG2, TG4..TG10 and the small ones). Each test failed before its fix.

def lookup(conf_path, data):
    return testing.RunLookup(None, cfg.Config(conf_path, data, Path(".")))


GOOD_ENTRY = {"files": ["tests/*.py"], "commands": {"files": "x {files}", "full": "x"}}


class RegisteredTests(unittest.TestCase):
    """TG2: False only when a project config was loaded and shows no entry for the repo."""

    def test_only_a_loaded_config_without_the_repo_says_no_command(self):
        here = Path("/x/project.json")
        for data in ({}, {"delivery": {}}, {"delivery": {"tests": {}}}, {"delivery": {"tests": {"web": GOOD_ENTRY}}}):
            self.assertIs(lookup(here, data).registered("app"), False, data)
        self.assertIs(lookup(here, {"delivery": {"tests": {"app": GOOD_ENTRY}}}).registered("app"), True)

    def test_everything_else_is_unknown(self):
        here = Path("/x/project.json")
        typo = {"files": ["t"], "commmands": {"files": "x", "full": "x"}}
        for conf, data in ((None, {"delivery": {"tests": {}}}),
                           (here, {"delivery": {"tests": []}}),
                           (here, {"delivery": {"tests": "app"}}),
                           (here, {"delivery": {"tests": {"app": typo}}}),
                           (here, {"delivery": {"tests": {"app": {"files": ["t"]}}}}),
                           (here, {"delivery": {"tests": {"app": "make"}}})):
            rl = testing.RunLookup(None, cfg.Config(conf, data, Path(".")) if conf else cfg.Config(None, data, Path(".")))
            self.assertIsNone(rl.registered("app"), data)
        self.assertIsNone(testing.RunLookup(None, None).registered("app"))


class ExceptionFailsClosedTests(GateRunTestCase):
    EXC = ExceptionTests.EXC

    def test_run_from_another_directory_does_not_accept_the_exception(self):
        self.unregister_all()
        path = self.evidence({"tests": self.passed(repo="docs-site", exception=self.EXC)})
        self.assertIn("PASS", self.ok("gate", "check", "--evidence", path)["message"])
        rc, env = self.run_cli("gate", "check", "--evidence", path, cwd=self.tmp)
        self.assertEqual(rc, 1, env)
        self.assertIn("cannot be accepted", env["error"]["message"])

    def unregister_all(self):
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["tests"] = {}
        write_json(path, conf)

    def test_a_malformed_tests_entry_does_not_accept_the_exception(self):
        path = self.repo / ".loome" / "config" / "project.json"
        for broken in ([], {"docs-site": {"files": ["t"]}}):
            conf = json.loads(path.read_text(encoding="utf-8"))
            conf["delivery"]["tests"] = broken
            write_json(path, conf)
            msg = self.blocked({"tests": self.passed(repo="docs-site", exception=self.EXC)})
            self.assertIn("cannot be accepted", msg)


DOCS = {"core/skills/following-development-process/SKILL.md": "check_gate.py",
        "core/skills/following-development-process/references/development-process.md": "check_gate.py"}


class DocsTests(unittest.TestCase):
    def test_docs_describe_the_modes_and_drop_the_old_claims(self):
        hooks = (REPO_ROOT / "core/hooks/README.md").read_text(encoding="utf-8")
        self.assertIn("--commit-time", hooks)
        stages = (REPO_ROOT / "core/delivery-workflow/docs/stages.md").read_text(encoding="utf-8")
        for old in ("is never blocked", "missing or unusable", "--strict", "any run in the history"):
            self.assertNotIn(old, stages)
        for needed in ("merge.commit", "--commit-time", "--root", "cannot be told apart"):
            self.assertIn(needed, stages)


class EvidenceShapeTests(GateRunTestCase):
    def test_branches_are_required_from_verified_on(self):
        alias = self.forge()
        path = self.evidence({"tests": self.passed(runs=[alias])}, branches=())
        self.assertIn("branches", self.fails("gate", "check", "--evidence", path, code=1)["message"])

    def test_a_missing_requirement_id_blocks(self):
        alias = self.forge()
        path = self.evidence({"tests": self.passed(runs=[alias])}, requirement=False)
        self.assertIn("requirement_id", self.fails("gate", "check", "--evidence", path, code=1)["message"])


class VerifiesTests(GateRunTestCase):
    def test_a_run_of_another_item_does_not_count(self):
        other = self.item(title="Other")
        alias = self.forge(verifies=[other["alias"]])
        self.assertIn("not this requirement", self.blocked({"tests": self.passed(runs=[alias])}))

    def test_a_run_of_a_task_under_the_requirement_counts(self):
        task = self.item("task", "Cart", parent=self.it["id"])
        alias = self.forge(verifies=[task["alias"]])
        self.assertIn("PASS", self.passes({"tests": self.passed(runs=[alias])}))


class RepoAndBranchTests(GateRunTestCase):
    def test_a_run_of_another_repo_is_refused_when_the_evidence_names_one(self):
        web = self.forge(repo="web")
        self.assertIn("not 'app'", self.blocked({"tests": self.passed(repo="app", runs=[web])}))
        one = {"fingerprints": {"app": "f" * 8}}
        self.assertIn("not 'app'", self.blocked({"tests": self.passed(runs=[web], **one)}))

    def test_every_listed_branch_needs_its_own_valid_run(self):
        first = self.forge()
        self.git("checkout", "-q", "-b", "feat/r2")
        self.write("src/two.py", "x = 2\n")
        self.commit("two")
        msg = self.blocked({"tests": self.passed(runs=[first])}, branches=("feat/r1", "feat/r2"))
        self.assertIn("feat/r2", msg)
        second = self.forge()
        self.assertIn("PASS", self.passes({"tests": self.passed(runs=[first, second])},
                                          branches=("feat/r1", "feat/r2")))


class OtherCheckoutTests(GateRunTestCase):
    """TG7: a run in a separate clone is judged against this repository's branch tip too."""

    def setUp(self):
        super().setUp()
        self.clone = self.tmp / "clone2"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(self.clone)], env=self.env, check=True,
                       capture_output=True)
        self.alias = self.forge(root=str(self.clone))

    def test_new_commits_in_the_main_checkout_make_a_clone_run_stale(self):
        path = self.evidence({"tests": self.passed(runs=[self.alias])})
        self.ok("gate", "check", "--evidence", path)
        self.write("src/more.py", "x = 1\n")
        self.commit("more")
        err = self.fails("gate", "check", "--evidence", path, code=1, error="gate")
        self.assertIn("another checkout", err["message"])

    def test_an_unrelated_directory_with_root_and_a_worktree_still_work(self):
        path = self.evidence({"tests": self.passed(runs=[self.alias])})
        rc, env = self.run_cli("gate", "check", "--evidence", path, "--root", str(self.repo), cwd=self.tmp)
        self.assertEqual(rc, 0, env)
        tree = self.tmp / "wt"
        self.git("worktree", "add", "-q", "--detach", str(tree))
        rc, env = self.run_cli("gate", "check", "--evidence", path, cwd=tree)
        self.assertEqual(rc, 0, env)

    def test_a_shallow_clone_is_still_compared(self):
        shallow = self.tmp / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.repo}", str(shallow)], env=self.env,
                       check=True, capture_output=True)
        alias = self.forge(root=str(shallow))
        path = self.evidence({"tests": self.passed(runs=[alias])})
        self.ok("gate", "check", "--evidence", path)
        self.write("src/more.py", "x = 1\n")
        self.commit("more")
        self.assertIn("another checkout", self.fails("gate", "check", "--evidence", path, code=1)["message"])

    def test_a_clone_with_a_second_merged_root_is_still_compared(self):
        self.git("-C", str(self.clone), "checkout", "-q", "--orphan", "other") if False else None
        c = lambda *a: subprocess.run(["git", "-C", str(self.clone), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a],
                                      env=self.env, check=True, capture_output=True)
        c("checkout", "-q", "--orphan", "other")
        c("commit", "-q", "--allow-empty", "-m", "second root")
        c("checkout", "-q", "feat/r1")
        c("merge", "-q", "--allow-unrelated-histories", "-m", "join", "other")
        tip = subprocess.run(["git", "-C", str(self.clone), "rev-parse", "HEAD"], capture_output=True, text=True,
                             env=self.env).stdout.strip()
        alias = self.forge(root=str(self.clone), commit=tip)
        path = self.evidence({"tests": self.passed(runs=[alias])})
        self.assertIn("another checkout", self.fails("gate", "check", "--evidence", path, code=1)["message"])

    def test_a_run_compared_with_nothing_blocks_in_every_strict_check(self):
        path = self.evidence({"tests": self.passed(runs=[self.alias])})
        rc, env = self.run_cli("gate", "check", "--evidence", path, cwd=self.tmp)
        self.assertEqual(rc, 1, env)
        self.assertIn("--root", env["error"]["message"])
        self.assertEqual(self.run_cli("gate", "check", "--evidence", path, "--root", str(self.repo), cwd=self.tmp)[0], 0)
        self.data_cli("update", self.it["alias"], "--data", json.dumps({"phase": "implementing"}))
        advance = ("gate", "advance", self.it["alias"], "--phase", "verified", "--evidence", path, "--by", "agent")
        self.assertEqual(self.run_cli(*advance, cwd=self.tmp)[0], 1)
        self.assertEqual(self.run_cli(*advance, "--root", str(self.repo), cwd=self.tmp)[0], 0)

    def test_check_gate_py_takes_the_same_root_option(self):
        path = self.evidence({"tests": self.passed(runs=[self.alias])})
        run = lambda *a: subprocess.run([sys.executable, "-B", str(CHECKER), "--evidence", path, *a], cwd=self.tmp,
                                        env=self.env, capture_output=True, text=True)
        out = run()
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("--root", out.stdout)
        self.assertEqual(run("--root", str(self.repo)).returncode, 0)
        self.assertEqual(run("--commit-time").returncode, 0)  # the hook's mode compares nothing it cannot reach

    def test_several_repos_each_need_a_checkout_given(self):
        other = self.tmp / "other"
        other.mkdir()
        for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                                      "--allow-empty", "-m", "x"]):
            subprocess.run(["git", "-C", str(other), *args], env=self.env, check=True, capture_output=True)
        app, web = self.forge(repo="app", root=str(self.repo)), self.forge(repo="web", root=str(self.repo))
        path = self.evidence({"tests": self.passed(fingerprints={"app": "f" * 8, "web": "f" * 8}, runs=[app, web])})
        rc, env = self.run_cli("gate", "check", "--evidence", path, cwd=other)
        self.assertEqual(rc, 1, env)
        self.assertIn("--root app=<checkout>", env["error"]["message"])
        self.assertIn("--root web=<checkout>", env["error"]["message"])
        both = ("--root", f"app={self.repo}", "--root", f"web={self.repo}")
        self.assertEqual(self.run_cli("gate", "check", "--evidence", path, *both, cwd=other)[0], 0)

    def test_a_deleted_checkout_is_judged_against_the_current_one_or_named(self):
        gone = self.tmp / "gone"
        alias = self.forge(root=str(gone))
        path = self.evidence({"tests": self.passed(runs=[alias])})
        rc, env = self.run_cli("gate", "check", "--evidence", path, cwd=self.tmp)
        self.assertEqual(rc, 1)
        self.assertIn("is gone", env["error"]["message"])
        self.assertEqual(self.run_cli("gate", "check", "--evidence", path, cwd=self.repo)[0], 0)


class LatePhaseTests(GateRunTestCase):
    """TG11: from `merged` on, `merge.commit` says what landed; only a run on it (or tied to it) counts."""

    def setUp(self):
        super().setUp()
        self.write(".gitignore", "local/\n")  # run logs land there; they must not make the tree dirty
        self.commit("ignore state")
        self.base = self.git_out("rev-parse", "HEAD")
        self.git("branch", "main")
        self.write("src/work.py", "x = 1\n")
        self.commit("work")
        self.work = self.git_out("rev-parse", "HEAD")
        self.run_work = self.forge()

    def sha(self, rev="HEAD"):
        return self.git_out("rev-parse", rev)

    def gate(self, run, merge_commit, **merge):
        ok = self.passed()
        items = {"review": ok, "specs": ok, "render": self.passed(no_ui_reason="x"),
                 "design_check": self.passed(no_ui_reason="x"), "proposals": self.passed(no_ui_reason="x"),
                 "test_deploy": ok, "human_acceptance": {**ok, "person": "alice", "confirmed_at": "2026-12-16"},
                 "merge": self.passed(**({"commit": merge_commit} if merge_commit else {}), **merge),
                 "tests": self.passed(runs=[run])}
        return self.run_cli("gate", "check", "--evidence", self.evidence(items, phase="merged"))

    def ok_(self, run, mc):
        rc, env = self.gate(run, mc)
        self.assertEqual(rc, 0, env)

    def no_(self, run, mc, word=None):
        rc, env = self.gate(run, mc)
        self.assertEqual(rc, 1, env)
        if word:
            self.assertIn(word, env["error"]["message"])

    def ff(self):
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feat/r1")
        self.git("branch", "-D", "feat/r1")

    def test_fast_forward_needs_the_run_on_the_merged_tip(self):
        self.ff()
        self.ok_(self.run_work, self.work)

    def test_work_committed_after_the_run_does_not_pass_untested(self):
        self.write("src/late.py", "y = 1\n")
        self.commit("after the run")
        late = self.sha()
        self.ff()
        self.no_(self.run_work, late, "merge")
        self.ok_(self.forge(commit=late), late)

    def test_a_run_on_the_base_commit_does_not_pass(self):
        self.ff()
        self.no_(self.forge(commit=self.base), self.work)

    def test_merge_commit_is_required_and_must_be_in_the_target(self):
        self.ff()
        self.no_(self.run_work, None, "merge.commit")
        self.no_(self.run_work, "f" * 40, "merge.commit")

    def test_a_true_merge_accepts_the_merged_in_parent_not_the_first_parent(self):
        self.git("checkout", "-q", "main")
        self.write("src/main_only.py", "z = 1\n")
        self.commit("on main")
        first = self.sha()
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "merge", "-q", "--no-ff", "-m", "m", "feat/r1")
        merge = self.sha()
        self.git("branch", "-D", "feat/r1")
        self.ok_(self.run_work, merge)
        self.no_(self.forge(commit=first), merge)
        self.ok_(self.forge(commit=merge), merge)

    def test_squash_and_rebase_need_a_run_on_the_landed_commit(self):
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--squash", "feat/r1")
        self.commit("squashed")
        squash = self.sha()
        self.git("branch", "-D", "feat/r1")
        self.no_(self.run_work, squash)
        self.ok_(self.forge(commit=squash), squash)
        self.write("src/next.py", "n = 1\n")  # a later commit of the target contains the merge commit
        self.commit("later")
        self.ok_(self.forge(commit=self.sha()), squash)

    def test_rebase_lands_a_new_commit(self):
        self.git("checkout", "-q", "-b", "rebased", self.base)
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "cherry-pick", "-x", self.work)
        landed = self.sha()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "rebased")
        self.git("branch", "-D", "feat/r1")
        self.no_(self.run_work, landed)
        self.ok_(self.forge(commit=landed), landed)

    def test_a_follow_up_commit_names_the_implementing_route(self):
        self.write("src/late.py", "y = 1\n")
        self.commit("after the run")
        late = self.sha()
        self.ff()
        rc, env = self.gate(self.run_work, late)
        self.assertIn("implementing", env["error"]["message"])

    def follow_the_message(self, landed, in_worktree=False):
        """The branch is left behind: the block must hold no forced delete, say first that the branch has
        commits outside the target, and then offer the recoverable rename; doing it lets the check go on."""
        rc, env = self.gate(self.forge(commit=landed), landed)
        self.assertEqual(rc, 1, env)
        msg = env["error"]["message"]
        self.assertNotIn("branch -D", msg)
        self.assertNotIn("not complete", msg)
        self.assertIn("git log main..feat/r1", msg)  # a real branch name, not "main, master"
        rename = "git branch -m feat/r1 merged/feat/r1"
        self.assertIn(rename, msg)
        self.assertLess(msg.index("git log main..feat/r1"), msg.index(rename))
        self.assertLess(msg.index("not in main"), msg.index(rename))
        if in_worktree:
            self.git("worktree", "add", "-q", str(self.tmp / "wt-feat"), "feat/r1")
        self.git(*rename.split()[1:])
        self.ok_(self.forge(commit=landed), landed)

    def test_a_leftover_branch_after_a_squash_names_the_conditions_then_a_rename(self):
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--squash", "feat/r1")
        self.commit("squashed")
        self.follow_the_message(self.sha())

    def test_a_leftover_branch_after_a_rebase_merge_and_in_a_worktree(self):
        self.git("checkout", "-q", "-b", "rebased", self.base)
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "cherry-pick", "-x", self.work)
        landed = self.sha()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "rebased")
        self.follow_the_message(landed, in_worktree=True)

    def test_a_feature_branch_that_still_exists_must_be_in_the_target(self):
        self.no_(self.forge(commit=self.base), self.base, "feat/r1")

    def test_before_the_merge_a_deleted_branch_still_blocks(self):
        self.git("checkout", "-q", "main")
        self.git("branch", "-D", "feat/r1")
        rc, env = self.run_cli("gate", "check", "--evidence",
                               self.evidence({"tests": self.passed(runs=[self.run_work])}))
        self.assertEqual(rc, 1)
        self.assertIn("feat/r1", env["error"]["message"])


class TwoReposTestCase(GateRunTestCase):
    """Repo `app` is self.repo; repo `web` is another repository with its own branch of the same name."""

    def setUp(self):
        super().setUp()
        self.write(".gitignore", "local/\n")
        self.commit("ignore state")
        self.git("branch", "main")
        self.write("src/work.py", "x = 1\n")
        self.commit("work")
        self.app_work = self.git_out("rev-parse", "HEAD")
        self.web = self.tmp / "web"
        self.web.mkdir()
        self.wg("init", "-q", "-b", "main")
        self.wg("commit", "-q", "--allow-empty", "-m", "base")
        self.wg("checkout", "-q", "-b", "feat/r1")
        (self.web / "w.py").write_text("w = 1\n")
        self.wg("add", "-A")
        self.wg("commit", "-q", "-m", "web work")
        self.web_work = self.wg("rev-parse", "HEAD").stdout.strip()

    def wg(self, *args, repo=None):
        return subprocess.run(["git", "-C", str(repo or self.web), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               *args], env=self.env, check=True, capture_output=True, text=True)

    def tests(self, *runs):
        return self.passed(fingerprints={"app": "f" * 8, "web": "f" * 8}, runs=list(runs))


class MultiRepoLateTests(TwoReposTestCase):
    """TG13: with several repos `merge.repos.<repo>` carries each repo's landed commit (and target)."""

    def setUp(self):
        super().setUp()
        self.run_app = self.forge(repo="app", commit=self.app_work)
        self.run_web = self.forge(repo="web", root=str(self.web), commit=self.web_work)
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feat/r1")
        self.git("branch", "-D", "feat/r1")

    def land_web(self, target="main"):
        if target != "main":
            self.wg("checkout", "-q", "-b", target, "main")
        else:
            self.wg("checkout", "-q", "main")
        self.wg("merge", "-q", "--ff-only", "feat/r1")
        self.wg("branch", "-D", "feat/r1")

    def gate(self, merge):
        ok = self.passed()
        items = {"review": ok, "specs": ok, "render": self.passed(no_ui_reason="x"),
                 "design_check": self.passed(no_ui_reason="x"), "proposals": self.passed(no_ui_reason="x"),
                 "test_deploy": ok, "human_acceptance": {**ok, "person": "alice", "confirmed_at": "2026-12-16"},
                 "merge": self.passed(**merge), "tests": self.tests(self.run_app, self.run_web)}
        return self.run_cli("gate", "check", "--evidence", self.evidence(items, phase="merged"))

    def test_the_per_repo_form_passes_and_judges_each_run_by_its_own_entry(self):
        self.land_web()
        rc, env = self.gate({"repos": {"app": {"commit": self.app_work}, "web": {"commit": self.web_work}}})
        self.assertEqual(rc, 0, env)
        rc, env = self.gate({"repos": {"app": {"commit": self.web_work}, "web": {"commit": self.web_work}}})
        self.assertEqual(rc, 1, env)  # app's entry names a commit that is not in app

    def test_the_message_prints_the_missing_shape(self):
        self.land_web()
        rc, env = self.gate({"commit": self.app_work})
        self.assertEqual(rc, 1, env)
        self.assertIn("merge.repos.<repo>.commit", env["error"]["message"])
        rc, env = self.gate({"repos": {"app": {"commit": self.app_work}}})
        self.assertEqual(rc, 1, env)
        self.assertIn("web", env["error"]["message"])
        self.assertIn("merge.repos.web", env["error"]["message"])

    def test_a_repo_that_merged_into_another_target_names_it(self):
        self.land_web("release")
        both = {"app": {"commit": self.app_work}, "web": {"commit": self.web_work}}
        self.assertEqual(self.gate({"repos": both})[0], 1)
        both["web"]["target"] = "release"
        rc, env = self.gate({"repos": both})
        self.assertEqual(rc, 0, env)


class NoCheckoutKeyTests(GateRunTestCase):
    """TG16: no config key picks the checkout to compare: `--root <repo>=<checkout>`, else `--root`, else the
    current directory (each only when it is a checkout of that repository)."""

    def setUp(self):
        super().setUp()
        conf = self.repo / ".loome" / "config" / "project.json"
        data = json.loads(conf.read_text(encoding="utf-8"))
        data["delivery"]["tests"]["app"]["checkout"] = str(self.repo)  # a key that must have no effect
        write_json(conf, data)
        self.commit("a checkout key")
        self.clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(self.clone)], env=self.env, check=True,
                       capture_output=True)

    def clone_commit(self, name):
        (self.clone / name).write_text("x = 1\n")
        for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                                    "-m", name]):
            subprocess.run(["git", "-C", str(self.clone), *args], env=self.env, check=True, capture_output=True)
        return subprocess.run(["git", "-C", str(self.clone), "rev-parse", "HEAD"], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_untested_work_in_a_clone_is_not_judged_against_another_checkout(self):
        alias = self.forge()  # tested in self.repo
        path = self.evidence({"tests": self.passed(runs=[alias])})
        self.clone_commit("untested.py")
        rc, env = self.run_cli("gate", "check", "--evidence", path, cwd=self.clone)
        self.assertEqual(rc, 1, env)
        self.assertIn("another checkout", env["error"]["message"])
        rc, env = self.run_cli("gate", "check", "--evidence", path, "--root", f"app={self.repo}", cwd=self.clone)
        self.assertEqual(rc, 0, env)  # naming the checkout the run is of is the caller's choice


class PerRepoCheckoutTests(TwoReposTestCase):
    """TG7: every repo is compared with its own checkout (`--root <repo>=<checkout>`), never guessed."""

    def setUp(self):
        super().setUp()
        self.clone = self.tmp / "webclone"
        subprocess.run(["git", "clone", "-q", str(self.web), str(self.clone)], env=self.env, check=True,
                       capture_output=True)
        self.run_app = self.forge(repo="app", commit=self.app_work)
        self.run_web = self.forge(repo="web", root=str(self.clone), commit=self.web_work)
        self.roots = (f"app={self.repo}", f"web={self.web}")

    def test_a_run_stale_against_its_repos_own_checkout_blocks(self):
        items = {"tests": self.tests(self.run_app, self.run_web)}
        self.assertIn("PASS", self.passes(items, roots=self.roots))
        (self.web / "w2.py").write_text("w = 2\n")
        self.wg("add", "-A")
        self.wg("commit", "-q", "-m", "more web work")
        self.assertIn("another checkout", self.blocked(items, roots=self.roots))

    def test_forks_sharing_a_root_and_a_branch_name_do_not_block_each_other(self):
        fork = self.tmp / "webfork"
        subprocess.run(["git", "clone", "-q", str(self.web), str(fork)], env=self.env, check=True, capture_output=True)
        (fork / "f.py").write_text("f = 1\n")
        self.wg("add", "-A", repo=fork)
        self.wg("commit", "-q", "-m", "fork work", repo=fork)
        fork_tip = self.wg("rev-parse", "HEAD", repo=fork).stdout.strip()
        app2 = self.forge(repo="app", root=str(fork), commit=fork_tip)  # the fork is "app" here, web is the other
        items = {"tests": self.tests(app2, self.run_web)}
        roots = (f"app={fork}", f"web={self.web}")
        self.assertIn("PASS", self.passes(items, roots=roots))


class NotApplicableTests(GateRunTestCase):
    def test_a_repo_marked_not_applicable_with_a_reason_is_skipped_and_shown(self):
        app = self.forge(repo="app")
        base = {"specs": self.passed(reports={"web": {"status": "passed", "not_applicable": "runtime repo, read only"}}),
                "tests": self.passed(fingerprints={"app": "f" * 8, "web": "f" * 8}, runs=[app])}
        msg = self.passes(base, phase="mr_ready")
        self.assertIn("web", msg)
        self.assertIn("runtime repo, read only", msg)
        base["specs"] = self.passed(reports={"web": {"status": "passed", "not_applicable": " "}})
        self.assertIn("web", self.blocked(base, phase="mr_ready"))


class SmallFixesTests(GateRunTestCase):
    def test_no_counts_names_the_count_setting(self):
        alias = self.forge(counts={}, outcome="no_tests")
        self.assertIn("delivery.tests.app.count", self.blocked({"tests": self.passed(runs=[alias])}))

    def test_record_resolves_a_short_commit(self):
        head = self.git_out("rev-parse", "HEAD")
        out = self.tcli("record", "--repo", "app", "--for", self.it["alias"], "--command", "ci",
                        "--outcome", "passed", "--total", "2", "--passed", "2", "--commit", head[:8], "--env", "ci")
        self.assertEqual(self.data_cli("get", out["alias"])["data"]["commit"], head)


class WalkTests(GateRunTestCase):
    """One ordinary single-repo requirement, implementing to released, with the commands the messages print."""

    def setUp(self):
        super().setUp()
        self.write(".gitignore", "local/\n")
        self.commit("ignore state")
        self.ev = self.tmp / "ev"

    def adv(self, phase, items):
        write_json(self.ev / "gate-evidence.json", {
            "requirement_id": self.it["alias"], "phase": phase, "branches": ["feat/r1"],
            "evidence": {k: (v if isinstance(v, dict) else self.passed()) for k, v in items.items()}})
        return self.run_cli("gate", "advance", self.it["alias"], "--phase", phase,
                            "--evidence", str(self.ev / "gate-evidence.json"), "--by", "agent")

    def test_walk(self):
        self.walk(breaks=False)

    def test_walk_with_a_failing_commit_after_the_run(self):
        self.walk(breaks=True)

    def walk(self, breaks):
        ok = self.passed()
        base = {"review": ok, "render": self.passed(no_ui_reason="x")}
        for phase, items in (("prepared", {"readiness": ok}),
                             ("planned", {"plan": ok, "ui_basis": self.passed(no_ui_reason="x")}),
                             ("implementing", {"plan": ok})):
            self.assertEqual(self.adv(phase, items)[0], 0, phase)
        # verified: the typed claim is refused, and the message prints the command that fixes it.
        rc, env = self.adv("verified", {"tests": ok, **base})
        self.assertEqual(rc, 1)
        command = re.search(r"Run `([^`]+)`", env["error"]["message"]).group(1)
        proc = subprocess.run(shlex.split(command), cwd=self.repo, env=self.env, capture_output=True, text=True)
        run = json.loads(proc.stdout.strip().splitlines()[-1])["data"]
        self.assertEqual(run["outcome"], "passed", proc.stdout)
        tests = self.passed(runs=[run["alias"]])
        later = {"tests": tests, **base, "specs": ok, "design_check": self.passed(no_ui_reason="x"),
                 "proposals": self.passed(no_ui_reason="x"), "test_deploy": ok}
        for phase in ("verified", "mr_ready", "test_deployed"):
            self.assertEqual(self.adv(phase, later)[0], 0, phase)
        later["human_acceptance"] = {**ok, "person": "alice", "confirmed_at": "2026-12-16"}
        self.assertEqual(self.adv("accepted", later)[0], 0)
        if breaks:
            # A failing commit lands after the run; merging it and deleting the branch must not get through.
            self.write("tests/test_mall.py", f"# [{self.it['alias']}.AC1]\nimport unittest\n\nclass T(unittest.TestCase):\n"
                       "    def test_x(self):\n        self.assertTrue(False)\n")
            self.commit("breaks the tests after the run")
        self.git("branch", "main")
        self.git("checkout", "-q", "main")
        self.git("branch", "-D", "feat/r1")
        later["merge"] = self.passed(commit=self.git_out("rev-parse", "HEAD"))
        if breaks:
            rc, env = self.adv("merged", later)
            self.assertEqual(rc, 1, env)
            self.assertIn("merge", env["error"]["message"])
            self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "revert", "--no-edit", "HEAD")
            later["merge"] = self.passed(commit=self.git_out("rev-parse", "HEAD"))
            command = re.search(r"Run `([^`]+)`", env["error"]["message"]).group(1)
            proc = subprocess.run(shlex.split(command), cwd=self.repo, env=self.env, capture_output=True, text=True)
            rerun = json.loads(proc.stdout.strip().splitlines()[-1])["data"]
            self.assertEqual(rerun["outcome"], "passed", proc.stdout)
            later["tests"] = self.passed(runs=[rerun["alias"]])
        self.assertEqual(self.adv("merged", later)[0], 0)
        later["production"] = ok
        rc, env = self.adv("released", later)
        self.assertEqual(rc, 0, env)


class TwoRepoWalkTests(TwoReposTestCase):
    """A two-repo requirement from verified to released, using what the messages print."""

    def test_walk(self):
        conf = self.repo / ".loome" / "config" / "project.json"
        data = json.loads(conf.read_text(encoding="utf-8"))
        data["delivery"]["tests"]["web"] = data["delivery"]["tests"]["app"]
        write_json(conf, data)
        self.commit("register web")
        self.env["LOOME_PROJECT_CONFIG"] = str(conf)
        (self.web / "tests").mkdir()
        (self.web / "tests" / "test_w.py").write_text(
            "import unittest\n\nclass T(unittest.TestCase):\n    def test_w(self):\n        self.assertTrue(True)\n")
        self.wg("add", "-A")
        self.wg("commit", "-q", "-m", "web tests")
        self.data_cli("update", self.it["alias"], "--data", json.dumps({"phase": "implementing"}))
        ev = self.tmp / "ev" / "gate-evidence.json"
        ok = self.passed()

        def adv(phase, items):
            write_json(ev, {"requirement_id": self.it["alias"], "phase": phase, "branches": ["feat/r1"],
                            "evidence": {k: (v if isinstance(v, dict) else ok) for k, v in items.items()}})
            return self.run_cli("gate", "advance", self.it["alias"], "--phase", phase, "--evidence", str(ev),
                                "--by", "agent", "--root", f"app={self.repo}", "--root", f"web={self.web}")
        base = {"review": ok, "render": self.passed(no_ui_reason="x")}
        fp = {"app": "f" * 8, "web": "f" * 8}
        rc, env = adv("verified", {"tests": self.passed(fingerprints=fp), **base})
        self.assertEqual(rc, 1)
        aliases = []
        for command in re.findall(r"Run `([^`]+)`", env["error"]["message"]):
            found = re.search(r"--repo (\w+)", command)
            if not found:
                continue  # the branch line: the per-repo commands already cover it
            repo = found.group(1)
            cwd = self.repo if repo == "app" else self.web
            proc = subprocess.run(shlex.split(command), cwd=cwd, env=self.env, capture_output=True, text=True)
            run = json.loads(proc.stdout.strip().splitlines()[-1])["data"]
            self.assertEqual(run["outcome"], "passed", proc.stdout)
            aliases.append(run["alias"])
        self.assertEqual(len(aliases), 2)
        later = {"tests": self.passed(fingerprints=fp, runs=aliases), **base, "specs": ok,
                 "design_check": self.passed(no_ui_reason="x"), "proposals": self.passed(no_ui_reason="x"),
                 "test_deploy": ok}
        for phase in ("verified", "mr_ready", "test_deployed"):
            rc, env = adv(phase, later)
            self.assertEqual(rc, 0, (phase, env))
        later["human_acceptance"] = {**ok, "person": "alice", "confirmed_at": "2026-12-16"}
        self.assertEqual(adv("accepted", later)[0], 0)
        app_tip, web_tip = self.git_out("rev-parse", "HEAD"), self.wg("rev-parse", "HEAD").stdout.strip()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feat/r1")
        self.git("branch", "-D", "feat/r1")
        self.wg("checkout", "-q", "main")
        self.wg("merge", "-q", "--ff-only", "feat/r1")
        self.wg("branch", "-D", "feat/r1")
        later["merge"] = self.passed()
        rc, env = adv("merged", later)
        self.assertEqual(rc, 1)
        self.assertIn("merge.repos.<repo>.commit", env["error"]["message"])
        later["merge"] = self.passed(repos={"app": {"commit": app_tip}, "web": {"commit": web_tip}})
        self.assertEqual(adv("merged", later)[0], 0)
        later["production"] = ok
        rc, env = adv("released", later)
        self.assertEqual(rc, 0, env)


if __name__ == "__main__":
    unittest.main()
