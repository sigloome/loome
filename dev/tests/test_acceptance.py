"""Who accepts a finished requirement: a person or loome (`delivery.policies.review_gate`, acceptance.py).

Ids [REVIEW-GATE.ACn] name the checks. Temporary repos, a fake HOME and a stub reviewer host
(review_stub.py); no real agent is run.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import acceptance  # noqa: E402
import apply_review  # noqa: E402
import gates  # noqa: E402
import quota_runs  # noqa: E402
from dev.tests.test_autopilot_tick import Base as TickBase  # noqa: E402
from dev.tests.test_delivery import DeliveryTestCase, write_json  # noqa: E402
from review_stub import CONFIG, ReviewStub  # noqa: E402

CHECKER = REPO / "core" / "skills" / "development-workflow" / "scripts" / "check_gate.py"
POLICY = {"default": "auto", "rules": [{"when": {"iteration": ["[0-9]*.[0-9]*.[0-9]*"]}, "gate": "required"}]}


def it(*names, **data):
    return {"id": "it-1", "alias": "IT-1", "data": {"legacy": list(names), **data}}


class PolicyTests(unittest.TestCase):
    def mode(self, policies, *iterations):
        return gates.review_gate(policies, iterations)

    def test_review_gate_ac1_rules_pick_the_large_iterations_and_the_default_the_rest(self):
        """[REVIEW-GATE.AC1] a rule on the iteration wins over the default; everything else is accepted by loome."""
        p = {"review_gate": POLICY}
        self.assertEqual(self.mode(p, it("1.1.2", "1.1.2-mall")), "required")
        self.assertEqual(self.mode(p, it("IN-e02f4ad9")), "auto")
        self.assertEqual(self.mode(p, it("edu-1-2-4-review")), "auto")

    def test_review_gate_ac2_the_iterations_own_field_wins_over_the_rules(self):
        """[REVIEW-GATE.AC2] one requirement can differ from its project's rules, in both directions."""
        p = {"review_gate": POLICY}
        self.assertEqual(self.mode(p, it("1.1.2", review_gate="auto")), "auto")
        self.assertEqual(self.mode(p, it("IN-1", review_gate="required")), "required")

    def test_review_gate_ac3_any_linked_iteration_that_needs_a_person_is_enough(self):
        """[REVIEW-GATE.AC3] an item with its own iteration that also belongs to a large one keeps the person."""
        self.assertEqual(self.mode({"review_gate": POLICY}, it("IN-1"), it("1.1.2")), "required")

    def test_review_gate_ac4_nothing_configured_or_resolved_keeps_the_person(self):
        """[REVIEW-GATE.AC4] no policy, or no iteration to judge: a person, as before."""
        self.assertEqual(self.mode({}, it("IN-1")), "required")
        self.assertEqual(self.mode({"review_gate": POLICY}), "required")
        self.assertEqual(self.mode({"human_acceptance_before_merge": True}, it("IN-1")), "required")
        self.assertEqual(self.mode({"human_acceptance_before_merge": False}, it("IN-1")), "auto")
        self.assertEqual(self.mode({"human_acceptance_before_merge": True, "review_gate": POLICY}, it("IN-1")), "auto")

    def test_review_gate_ac5_a_malformed_policy_is_an_error_not_a_silent_auto(self):
        """[REVIEW-GATE.AC5] a typo never removes the person."""
        for bad in ("auto", {}, {"default": "off"}, {"default": "auto", "rules": {}},
                    {"default": "auto", "rules": [{"when": {"iteration": "1.1.2"}, "gate": "required"}]},
                    {"default": "auto", "rules": [{"when": {"iterations": ["1.1.2"]}, "gate": "required"}]},
                    {"default": "auto", "rules": [{"when": {"iteration": ["1.1.2"]}, "gate": "yes"}]},
                    {"default": "auto", "rule": []}):
            with self.subTest(bad=bad), self.assertRaises(gates.GateError):
                self.mode({"review_gate": bad}, it("IN-1"))
        with self.assertRaises(gates.GateError):
            self.mode({"review_gate": POLICY}, it("IN-1", review_gate="no"))


class GateCliTests(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.cfg_path = self.repo / ".loome" / "config" / "project.json"
        self.policies(review_gate=POLICY)
        self.data_cli("init")
        for key in ("1.1.2", "IN-1"):
            self.data_cli("add", "work_item", "--title", key, "--data", json.dumps(
                {"legacy": [key], "project": "demo", "phase": "test_deployed", "status": "verifying"}))

    def policies(self, **policies):
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["delivery"]["policies"] = policies
        write_json(self.cfg_path, cfg)

    def evidence(self, rid, **extra):
        ok = {"status": "passed", "evidence": "x"}
        items = {"tests": {**ok, "runs": [self.green_run(requirement=rid)]}, "review": ok, "specs": ok, "test_deploy": ok,
                 "render": {**ok, "no_ui_reason": "backend"}, "design_check": {**ok, "no_ui_reason": "backend"},
                 "proposals": {**ok, "no_ui_reason": "backend"}, **{k: {**ok, **v} for k, v in extra.items()}}
        path = self.repo / "local" / "requirements" / rid / "gate-evidence.json"
        write_json(path, {"requirement_id": rid, "phase": "accepted", "branches": ["feat/r1"], "evidence": items})
        return str(path)

    PERSON = {"person": "alice", "confirmed_at": "2026-12-10"}
    AGENT = {"verifier": "review agent s-1", "confirmed_at": "2026-12-10"}

    def test_review_gate_ac6_auto_work_is_accepted_on_the_agents_evidence(self):
        """[REVIEW-GATE.AC6] `accepted` passes without a person, but never without the agent's verdict."""
        f = self.evidence("IN-1")
        self.assertIn("agent_acceptance", self.fails("gate", "check", "--evidence", f, error="gate")["message"])
        f = self.evidence("IN-1", agent_acceptance={})
        self.assertIn("verifier", self.fails("gate", "check", "--evidence", f, error="gate")["message"])
        f = self.evidence("IN-1", agent_acceptance=self.AGENT)
        self.ok("gate", "check", "--evidence", f)
        self.ok("gate", "check", "--evidence", self.evidence("IN-1", human_acceptance=self.PERSON))
        self.ok("gate", "advance", "IN-1", "--phase", "accepted", "--evidence",
                self.evidence("IN-1", agent_acceptance=self.AGENT), "--by", "agent")

    def test_review_gate_ac7_a_large_iteration_still_needs_a_person(self):
        """[REVIEW-GATE.AC7] the agent's verdict does not replace the person where the gate is `required`."""
        f = self.evidence("1.1.2", agent_acceptance=self.AGENT)
        self.assertIn("human_acceptance", self.fails("gate", "check", "--evidence", f, error="gate")["message"])
        self.fails("gate", "advance", "1.1.2", "--phase", "accepted", "--evidence", f, "--by", "agent", error="gate")
        self.ok("gate", "advance", "1.1.2", "--phase", "accepted", "--evidence",
                self.evidence("1.1.2", human_acceptance=self.PERSON), "--by", "agent")

    def test_review_gate_ac4_an_unknown_requirement_keeps_the_person(self):
        """[REVIEW-GATE.AC4] a requirement id the store does not know is not assumed to be small."""
        self.data_cli("add", "decision", "--title", "elsewhere", "--data",
                      json.dumps({"legacy": ["1199999001000012345"]}))  # known, not a work_item
        f = self.evidence("1199999001000012345", agent_acceptance=self.AGENT)
        self.assertIn("human_acceptance", self.fails("gate", "check", "--evidence", f, error="gate")["message"])

    def test_review_gate_ac3_the_stage_gate_also_looks_at_the_item_behind_the_iteration(self):
        """[REVIEW-GATE.AC3] an item of 1.1.2 started as its own iteration needs a person at `accepted` too."""
        item = self.add("m1", "shelf switch", "chat", "--type", "feature", "--repo", "svc")
        self.ok("work-item", "decide", item["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("work-item", "start", item["alias"], "--key", "IN-9", "--by", "alice")
        self.data_cli("update", "IN-9", "--data", json.dumps({"phase": "test_deployed"}))
        self.data_cli("link", item["alias"], "derived_from", "1.1.2")
        f = self.evidence("IN-9", agent_acceptance=self.AGENT)
        self.assertIn("human_acceptance", self.fails("gate", "check", "--evidence", f, error="gate")["message"])
        self.fails("gate", "advance", "IN-9", "--phase", "accepted", "--evidence", f, "--by", "agent", error="gate")
        self.data_cli("update", "IN-9", "--set", "review_gate=auto")  # this requirement alone is exempted
        self.ok("gate", "check", "--evidence", f)
        other = self.add("m2", "another", "chat", "--type", "feature", "--repo", "svc")
        self.data_cli("update", "IN-9", "--data", json.dumps({"sources": [item["id"], other["id"]]}))
        self.fails("gate", "check", "--evidence", f, error="gate")  # shared by two items: the field is not one item's own
        self.data_cli("update", "IN-9", "--data", json.dumps({"sources": [item["id"]]}))
        self.ok("gate", "advance", "IN-9", "--phase", "accepted", "--evidence", f, "--by", "agent")

    def test_review_gate_ac8_the_commit_gate_script_uses_the_same_rule(self):
        """[REVIEW-GATE.AC8] check_gate.py (the hook's entry) agrees with `gate check`; a bad config keeps the person."""
        def check(rid):
            return subprocess.run([sys.executable, "-B", str(CHECKER), "--evidence",
                                   self.evidence(rid, agent_acceptance=self.AGENT)],
                                  cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(check("IN-1").returncode, 0, check("IN-1").stdout)
        self.assertIn("human_acceptance", check("1.1.2").stdout)
        self.policies(review_gate={"default": "off"})
        self.assertEqual(check("IN-1").returncode, 1)
        for broken in ("auto", ["auto"]):
            cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
            cfg["delivery"]["policies"] = broken
            write_json(self.cfg_path, cfg)
            out = check("IN-1")
            self.assertEqual((out.returncode, out.stdout[:5]), (1, "BLOCK"), out.stderr)


class TickTests(TickBase):
    def test_review_gate_ac9_an_accepted_branch_opens_no_question(self):
        """[REVIEW-GATE.AC9] a ready branch loome accepted is recorded on its run and shown in the status; no H4."""
        self.item_row("r1", "ready")
        calls = []

        def accept(*args):
            calls.append(args)
            return {"ok": True, "review": "autopilot/reviews/x.json"}
        out = self.tick(accept=accept)
        self.tick(accept=accept)
        ap = self.row("r1")["start_args"]["autopilot"]
        self.assertEqual(calls, [("i1", ap["repo"], "autopilot/x", ap["base"])])
        self.assertEqual(out["accepted"], [{"run_id": "r1", "review": "autopilot/reviews/x.json"}])
        self.assertEqual((ap["accepted"], ap["review"]), ("agent", "autopilot/reviews/x.json"))
        self.assertEqual(self.open_items(), [])
        self.assertEqual(self.row("r1")["status"], "ready")
        import autopilot
        status = autopilot.status(self.sr, reader=self.reader)
        self.assertEqual(status["runs"]["ready"][0]["accepted"], "agent")
        self.assertIn("accepted by loome on review, not run or merged", status["text"])
        self.store().transition("r1", ["ready"], "queued")  # a message or a retry resumes it: new work, no verdict
        self.assertNotIn("accepted by loome", autopilot.status(self.sr, reader=self.reader)["text"])

    def test_review_gate_ac10_the_owner_is_asked_when_required_refused_or_broken(self):
        """[REVIEW-GATE.AC10] None (a person accepts), a failed verdict and a crash all open H4; the last two say why."""
        def boom(*_a):
            raise RuntimeError("store down")
        cases = {"r1": (lambda *_a: None, "It has commits"),
                 "r2": (lambda *_a: {"ok": False, "code": "review_must_fix", "detail": "1 must-fix: a.txt:1: wrong"},
                        "review_must_fix (1 must-fix: a.txt:1: wrong)"),
                 "r3": (boom, "accept_error (RuntimeError: store down)")}
        for run, (hook, words) in cases.items():
            with self.subTest(run=run):
                self.item_row(run, "ready", branch=f"autopilot/{run}")
                out = self.tick(accept=hook)
                self.assertEqual(out["accepted"], [])
                item = next(i for i in self.open_items("H4") if i["origin"]["run_id"] == run)
                self.assertIn(words, item["body"])
                self.assertNotIn("accepted", self.row(run)["start_args"]["autopilot"])

    def test_review_gate_ac11_a_loome_branch_is_self_applied_never_only_accepted(self):
        """[REVIEW-GATE.AC11] loome's own repository keeps its path (D-4ba728c7, D-2d0de44c), also when it fails."""
        self.item_row("r1", "ready")
        self.tick(self_apply=lambda *_a: {"ok": False, "code": "check_failed", "detail": "x"},
                  accept=lambda *_a: self.fail("accept must not run"))
        self.assertEqual(len(self.open_items("H4")), 1)


class HookTests(DeliveryTestCase):
    def test_review_gate_ac12_the_cli_tick_judges_every_iteration_the_item_is_linked_to(self):
        """[REVIEW-GATE.AC12] an item of a large iteration keeps the person although autopilot gave it its own."""
        import delivery
        write_json(self.repo / ".loome" / "config" / "project.json", {
            "delivery": {"project": "demo", "policies": {"review_gate": POLICY}}})
        self.data_cli("init")
        self.data_cli("add", "work_item", "--title", "mall", "--data", json.dumps({"legacy": ["1.1.2"], "project": "demo"}))
        small, mall = (self.add(r, t, "chat", "--type", "feature", "--repo", "svc", "--summary", "do " + t)
                       for r, t in (("m1", "small"), ("m2", "shelf switch")))
        for n, a in enumerate((small, mall)):
            self.ok("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
            self.ok("work-item", "start", a["alias"], "--key", f"IN-{n}", "--by", "alice")
        self.data_cli("link", mall["alias"], "relates", "1.1.2")
        # Seen on real data: a small item related to another small but long iteration.
        self.data_cli("add", "work_item", "--title", "other", "--data", json.dumps(
            {"legacy": ["desk"], "project": "demo", "acceptance": [{"id": "KC-01", "text": "courses can be sold"}]}))
        self.data_cli("link", small["alias"], "relates", "desk")
        self.data_cli("update", "IN-0", "--data", json.dumps({"acceptance": ["the file is ignored"]}))
        old = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, old)
        seen = []
        with mock.patch.dict(os.environ, self.env), mock.patch.object(
                acceptance, "review_branch", lambda *a: seen.append(a) or {"ok": True, "review": "v"}):
            hook = delivery.autopilot_hooks(SimpleNamespace(config=None, db=None))["accept"]
            self.assertIsNone(hook(mall["id"], "/r", "autopilot/b", "c0"))
            self.assertEqual(seen, [])
            self.assertEqual(hook(small["id"], "/r", "autopilot/a", "c0"), {"ok": True, "review": "v"})
            self.data_cli("update", "IN-1", "--set", "review_gate=auto")
            self.assertIsNotNone(hook(mall["id"], "/r", "autopilot/b", "c0"))
            seen.pop()
        (repo, branch, base, task), = seen
        self.assertEqual((repo, branch, base), ("/r", "autopilot/a", "c0"))
        self.assertIn("small", task)
        self.assertIn("do small", task)
        self.assertIn("- the file is ignored", task)
        self.assertNotIn("courses can be sold", task)  # a related iteration's criteria are not this item's


class ReviewTests(unittest.TestCase):
    """The acceptance review of another repository's branch, through the real registry with a stub host."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "home").mkdir()
        env = {"HOME": str(self.tmp / "home"), "TMPDIR": str(self.tmp), "LOOME_STATE_ROOT": str(self.tmp / "state"),
               **{f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.test"))}}
        self.stub = ReviewStub(self.tmp)
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(tempfile, "tempdir", None),
                  mock.patch.object(apply_review, "ADAPTERS", self.stub.adapters),
                  mock.patch.object(quota_runs, "load_config", lambda *a, **k: copy.deepcopy(CONFIG))):
            p.start()
            self.addCleanup(p.stop)
        self.repo = self.tmp / "svc"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit("a.txt")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "autopilot/x")
        self.commit("b.txt")
        self.git("checkout", "-q", "main")
        self.head = self.git("rev-parse", "autopilot/x")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, name):
        (self.repo / name).write_text("x\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", name)

    def accept(self, task="Item: IN-1\nTitle: export CSV\n"):
        return acceptance.review_branch(str(self.repo), "autopilot/x", self.base, task)

    def test_review_gate_ac13_a_clean_verdict_accepts_and_changes_no_branch(self):
        """[REVIEW-GATE.AC13] the verdict names the branch's commits and is kept; nothing is merged or pushed."""
        refs = self.git("for-each-ref")
        out = self.accept()
        self.assertTrue(out["ok"], out)
        rec = json.loads((self.tmp / "state" / out["review"]).read_text(encoding="utf-8"))
        self.assertEqual((rec["base"], rec["head"], rec["code"]), (self.base, self.head, "clean"))
        self.assertEqual(self.git("for-each-ref"), refs)

    def test_review_gate_ac14_the_reviewer_gets_the_item_and_loomes_rules_read_only(self):
        """[REVIEW-GATE.AC14] it judges the item text as data, with the installed review rules, and cannot write."""
        self.stub.behave('''import os
seen = {"item": Path("item.md").read_text(), "rules": Path("rules/reviewing-changes/SKILL.md").is_file(),
        "dirs": sorted(os.listdir("."))}
Path(__file__).with_name("seen.json").write_text(json.dumps(seen))
say(verdict())''')
        self.assertTrue(self.accept()["ok"])
        seen = json.loads((self.stub.dir / "seen.json").read_text(encoding="utf-8"))
        self.assertIn("export CSV", seen["item"])
        self.assertTrue(seen["rules"])
        self.assertEqual(seen["dirs"], ["branch", "change.diff", "commits.txt", "item.md", "main", "rules"])
        launch, = self.stub.launches()
        self.assertEqual((launch["write_access"], launch["restricted"], launch["tools"]), (False, True, ["Look"]))
        self.assertNotIn("export CSV", launch["prompt"])

    def test_review_gate_ac15_anything_but_a_clean_verdict_is_refused(self):
        """[REVIEW-GATE.AC15] must-fix, incomplete, other commits, no JSON and a missing branch never accept."""
        for code, behave in (("review_must_fix", 'say(verdict(must_fix=[{"location": "b.txt:1", "issue": "not asked for"}]))'),
                             ("review_incomplete", "say(verdict(complete=False))"),
                             ("review_mismatch", "say(verdict(head=base))"), ("review_malformed", 'say("looks good")')):
            with self.subTest(code=code):
                self.stub.behave(behave)
                out = self.accept()
                self.assertEqual((out["ok"], out["code"]), (False, code), out)
        out = acceptance.review_branch(str(self.repo), "autopilot/none", self.base, "x")
        self.assertEqual((out["ok"], out["code"]), (False, "branch_missing"))

    def test_acceptance_allows_supports_read_only_runner_with_empty_tools(self):
        ro_empty = ReviewStub(self.tmp / "ro_empty", read_only=False)
        init = ro_empty.dir / "__init__.py"
        init.write_text(
            init.read_text(encoding="utf-8").replace("    \n", "    supports_read_only = True\n    read_only_tools = ()\n"),
            encoding="utf-8",
        )
        with mock.patch.object(apply_review, "ADAPTERS", ro_empty.adapters):
            out = self.accept()
        self.assertTrue(out["ok"], out)
        launch, = ro_empty.launches()
        self.assertEqual((launch["tools"], launch["write_access"], launch["restricted"]), ([], False, True))


if __name__ == "__main__":
    unittest.main()
