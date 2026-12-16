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
        "core/rules/delegation.md": "check_gate.py",
        "core/skills/following-development-process/references/development-process.md": "check_gate.py"}


class DocsTests(unittest.TestCase):
    def test_docs_that_mean_claiming_a_phase_point_to_the_strict_check(self):
        """TG4: `check_gate.py` without --strict is the commit hook's relaxed entry."""
        for rel, word in DOCS.items():
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for m in re.finditer(re.escape(word), text):
                self.assertIn("--strict", text[m.start():m.start() + 80], f"{rel} sends agents to the relaxed entry")
        hooks = (REPO_ROOT / "core/hooks/README.md").read_text(encoding="utf-8")
        self.assertIn("gate check", hooks)
        stages = (REPO_ROOT / "core/delivery-workflow/docs/stages.md").read_text(encoding="utf-8")
        self.assertNotIn("is never blocked", stages)
        self.assertNotIn("missing or unusable", stages)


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

    def test_an_unrelated_directory_and_a_worktree_still_work(self):
        path = self.evidence({"tests": self.passed(runs=[self.alias])})
        rc, env = self.run_cli("gate", "check", "--evidence", path, cwd=self.tmp)
        self.assertEqual(rc, 0, env)
        tree = self.tmp / "wt"
        self.git("worktree", "add", "-q", "--detach", str(tree))
        rc, env = self.run_cli("gate", "check", "--evidence", path, cwd=tree)
        self.assertEqual(rc, 0, env)

    def test_a_deleted_checkout_is_judged_against_the_current_one_or_named(self):
        gone = self.tmp / "gone"
        alias = self.forge(root=str(gone))
        path = self.evidence({"tests": self.passed(runs=[alias])})
        rc, env = self.run_cli("gate", "check", "--evidence", path, cwd=self.tmp)
        self.assertEqual(rc, 1)
        self.assertIn("is gone", env["error"]["message"])
        self.assertEqual(self.run_cli("gate", "check", "--evidence", path, cwd=self.repo)[0], 0)


class LatePhaseTests(GateRunTestCase):
    """TG8: after the merge the feature branch is gone; the run must be in the merge target's history."""

    def setUp(self):
        super().setUp()
        self.write(".gitignore", "local/\n")  # run logs land there; they must not make the tree dirty
        self.commit("ignore state")

    def items(self):
        ok = self.passed()
        return {"review": ok, "specs": ok, "render": self.passed(no_ui_reason="x"),
                "design_check": self.passed(no_ui_reason="x"), "proposals": self.passed(no_ui_reason="x"),
                "test_deploy": ok, "human_acceptance": {**ok, "person": "alice", "confirmed_at": "2026-12-16"},
                "merge": ok}

    def merged(self, run, squash=False):
        if squash:  # the work lands as a new commit that does not descend from the branch's
            self.git("checkout", "-q", "--orphan", "main")
            self.commit("squash")
        else:
            self.git("branch", "main")
            self.git("checkout", "-q", "main")
        self.git("branch", "-D", "feat/r1")
        return self.evidence({**self.items(), "tests": self.passed(runs=[run])}, phase="merged")

    def test_a_fast_forward_merge_keeps_the_run_valid(self):
        path = self.merged(self.forge())
        self.assertIn("PASS merged", self.ok("gate", "check", "--evidence", path)["message"])

    def test_a_squash_merge_needs_a_clean_rerun_on_the_target(self):
        path = self.merged(self.forge(), squash=True)
        self.fails("gate", "check", "--evidence", path, code=1, error="gate")
        run = self.run_tests()
        self.assertEqual(run["outcome"], "passed")
        path = self.evidence({**self.items(), "tests": self.passed(runs=[run["alias"]])}, phase="merged")
        self.assertIn("PASS merged", self.ok("gate", "check", "--evidence", path)["message"])

    def test_before_the_merge_a_deleted_branch_still_blocks(self):
        run = self.forge()
        self.git("branch", "main")
        self.git("checkout", "-q", "main")
        self.git("branch", "-D", "feat/r1")
        self.assertIn("feat/r1", self.blocked({"tests": self.passed(runs=[run])}))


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
        # Merge into main and delete the branch; the same run stays valid through its history.
        self.git("branch", "main")
        self.git("checkout", "-q", "main")
        self.git("branch", "-D", "feat/r1")
        later["merge"] = ok
        self.assertEqual(self.adv("merged", later)[0], 0)
        later["production"] = ok
        rc, env = self.adv("released", later)
        self.assertEqual(rc, 0, env)


if __name__ == "__main__":
    unittest.main()
