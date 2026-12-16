"""The `tests` gate accepts only a run that loome itself executed (docs/stages.md, docs/tests.md).

[IT-66326755.AC2] A hand-written `status: passed` is not evidence: the gate wants a `testrun`
record made by `delivery.py test run` (exit code 0, at least one executed test, no failures, a clean
tree, the commit that is the evidence branch's HEAD). Each test gets a fake HOME, a temporary repo
and its own store, and drives the real CLI.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO_ROOT / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO_ROOT / "core" / "hooks"))
sys.path.insert(0, str(REPO_ROOT / "install"))

from test_delivery import write_json  # noqa: E402
from test_testing import TestsTestCase  # noqa: E402

EMPTY_SUITE = "import unittest\n"  # names the item but defines no test: `Ran 0 tests`


class GateRunTestCase(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "-b", "feat/r1")
        self.it = self.item()
        self.write_test("tests/test_mall.py", tag=f"[{self.it['alias']}.AC1]")
        self.commit("tests")
        self.n = 0

    def evidence(self, items, phase="verified", kind=None, branches=("feat/r1",)):
        self.n += 1
        body = {"requirement_id": self.it["alias"], "phase": phase, "branches": list(branches),
                "evidence": {"review": self.passed(), "render": self.passed(no_ui_reason="none"), **items}}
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

    def blocked(self, items, **kw):
        err = self.fails("gate", "check", "--evidence", self.evidence(items, **kw), code=1, error="gate")
        return err["message"]

    def passes(self, items, **kw):
        return self.ok("gate", "check", "--evidence", self.evidence(items, **kw))["message"]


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

    def test_only_the_commit_entry_point_relaxes_freshness(self):
        """Claiming a phase (delivery.py gate) and the merge or push checks never pass `fresh`."""
        callers = [p for p in (REPO_ROOT / "core").rglob("*.py") if "gates.check(" in p.read_text(encoding="utf-8")
                   or "check_gate.py" in p.read_text(encoding="utf-8")]
        relaxed = sorted(p.name for p in callers if "fresh=" in p.read_text(encoding="utf-8")
                         and p.name != "gates.py")
        self.assertEqual(relaxed, ["check_gate.py"])
        for name in ("pre_push_check.py", "checks.py", "self_apply.py"):
            text = next((REPO_ROOT / "core").rglob(name)).read_text(encoding="utf-8")
            self.assertNotIn("gates.check", text)
            self.assertNotIn("check_gate", text)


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
            with self.assertRaises(gates.GateError) as ctx:
                gates.check_test_runs("tests", {"repo": "docs-site", "exception": self.EXC}, runs, ["feat/r1"], "r1")
            self.assertIn("cannot be read", str(ctx.exception))

    def repos(self, *ids, **item):
        return self.passed(fingerprints={i: "f" * 8 for i in ids}, **item)

    def test_each_repo_the_evidence_covers_needs_its_own_run_or_exception(self):
        app = self.forge(repo="app")
        msg = self.blocked({"tests": self.repos("app", "web", runs=[app])})
        self.assertIn("web", msg)
        self.assertIn("fingerprints", msg)
        exc = {**self.EXC, "repo": "web"}
        self.assertIn("PASS", self.passes({"tests": self.repos("app", "web", runs=[app], exception=exc)}))
        web = self.forge(repo="web")
        self.assertIn("PASS", self.passes({"tests": self.repos("app", "web", runs=[app, web])}))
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


if __name__ == "__main__":
    unittest.main()
