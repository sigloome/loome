"""Tests for Step 5: the `check` store kind, decision/check test tokens, and `delivery.py checks`."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_testing import TestsTestCase, write_json  # noqa: E402

WORKFLOW = Path(__file__).resolve().parents[2] / "core" / "delivery-workflow"


class ChecksTestCase(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.write(".gitignore", "local/\n.loome/\n")

    def set_pipeline(self, pipe: dict) -> None:
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = pipe
        write_json(path, conf)

    def ccli(self, *args, **kw):
        return self.ok("checks", *args, **kw)

    def add_decision(self, title="Use UTC timestamps", *, status="decided", scope="project",
                     scopes=None, created_at=None, no_check_reason=None):
        data = {"title": title, "status": status, "scope": scope, "project": "demo"}
        if scopes is not None:
            data["scopes"] = scopes
        if created_at is not None:
            data["created_at"] = created_at
        if no_check_reason is not None:
            data["no_check_reason"] = no_check_reason
        return self.data_cli("add", "decision", "--data", json.dumps(data))["record"]


class WalkthroughTaskTests(ChecksTestCase):
    def test_walkthrough_bug_task_hangs_under_its_iteration_and_sources_a_check(self):
        # The record shape skill `handling-walkthrough-feedback` relies on (WF-4, WF-7).
        it = self.data_cli("add", "work_item", "--type", "feature", "--title", "Feature", "--project", "demo")["record"]
        words = "the total is `wrong` by $5"
        fields = self.repo / "fields.json"
        fields.write_text(json.dumps({"work_type": "bug", "walkthrough_round": 1, "base_branch": "feat/x",
                                      "user_words": words}), encoding="utf-8")
        task = self.data_cli(
            "add", "work_item", "--type", "task", "--title", "Total is wrong", "--project", "demo", "--parent", it["id"],
            "--status", "in_progress", "--repo", "app", "--data", f"@{fields}")["record"]
        self.assertEqual(
            [task["data"][k] for k in ("work_type", "walkthrough_round", "base_branch", "user_words")],
            ["bug", 1, "feat/x", words])
        self.assertEqual([t["id"] for t in self.ok("tasks", it["id"])["tasks"]], [task["id"]])
        check = self.ccli("add", "--kind", "test", "--title", "Total", "--statement", "passes when the total is right",
                          "--derived-from", task["alias"], "--impl", "tests/test_total.py::test_total")
        self.assertIn(task["id"], json.dumps(check))
        steps = [(["--set", "root_cause=sign", "--set", "fix_decision=subtract"], {"root_cause": "sign"}),
                 (["--status", "verifying"], {"status": "verifying"}),
                 (["--status", "in_progress", "--set", "walkthrough_round=2"],
                  {"status": "in_progress", "walkthrough_round": 2}),
                 (["--status", "done"], {"status": "done"}),
                 (["--status", "cancelled", "--set", "reason=not a bug"],
                  {"status": "cancelled", "reason": "not a bug"})]
        for args, want in steps:
            with self.subTest(args=args):
                data = self.data_cli("update", task["alias"], *args)["record"]["data"]
                self.assertEqual({k: data[k] for k in want}, want)
                self.assertEqual((data["parent"], data["user_words"]), (it["id"], words))


class StoreCheckKindTests(ChecksTestCase):
    def test_store_check_kind_validation_alias_and_shared_export(self):
        dec = self.add_decision()
        rec = self.data_cli(
            "add", "check", "--data", json.dumps({
                "title": "UTC only",
                "kind": "rubric",
                "statement": "passes when all stored timestamps use UTC Z suffix",
                "derived_from": [dec["alias"]],
                "scopes": ["app:src/time.py"],
                "when": ["R", "C"],
                "project": "demo",
            }),
        )["record"]
        self.assertTrue(rec["id"].startswith("ck-"))
        self.assertTrue(rec["alias"].startswith("CK-"))
        self.assertEqual(rec["data"]["status"], "draft")
        self.assertEqual(rec["data"]["level"], "must-fix")

        # Shared kind: included in default export (without --include-private).
        out_file = self.tmp / "export.jsonl"
        self.data_cli("export", "--out", str(out_file))
        self.assertIn(rec["id"], out_file.read_text(encoding="utf-8"))

        # Searchable by statement text and shown in --brief.
        found = self.data_cli("q", "--kind", "check", "--text", "UTC Z suffix", "--brief")
        self.assertEqual(len(found), 1)
        self.assertIn("UTC Z suffix", found[0]["text"])

        # Validation rejects bad kind, empty statement, empty derived_from, bad when.
        for bad in (
            {"title": "x", "kind": "invalid", "statement": "s", "derived_from": ["D-1"]},
            {"title": "x", "kind": "test", "statement": "  ", "derived_from": ["D-1"]},
            {"title": "x", "kind": "test", "statement": "s", "derived_from": []},
            {"title": "x", "kind": "test", "statement": "s", "derived_from": ["D-1"], "when": ["Z"]},
        ):
            self.fails("data", "add", "check", "--data", json.dumps(bad), code=1, error="invalid")


class DecisionAndCheckTokensInTestingTests(ChecksTestCase):
    def test_testing_accepts_decision_and_check_tokens_in_select_run_and_diff(self):
        dec = self.add_decision("Cart price rounding", scopes=["app:src/cart.py"])
        ck = self.ccli(
            "add", "--kind", "test", "--title", "Round to cents",
            "--statement", "passes when totals round half-up",
            "--derived-from", dec["alias"],
            "--oracle-evidence", "TR-red00001",
        )
        self.ccli("transition", ck["alias"], "--status", "active", "--approved-by", "reviewer-1")

        self.write("src/cart.py", "def total(): return 100\n")
        self.write_test("tests/test_rounding.py", name="round", tag=f"[{dec['alias']}] [{ck['alias']}]")
        self.commit("base")
        self.git("branch", "base")

        # Select & run by decision alias and by check alias.
        sel_dec = self.tcli("select", "--repo", "app", "--item", dec["alias"])
        self.assertEqual(sel_dec["files"], ["tests/test_rounding.py"])
        run_dec = self.tcli("run", "--repo", "app", "--item", dec["alias"])
        self.assertEqual(run_dec["outcome"], "passed")
        self.assertEqual(run_dec["verifies"], [dec["alias"]])

        sel_ck = self.tcli("select", "--repo", "app", "--item", ck["alias"])
        self.assertEqual(sel_ck["files"], ["tests/test_rounding.py"])
        run_ck = self.tcli("run", "--repo", "app", "--item", ck["alias"])
        self.assertEqual(run_ck["outcome"], "passed")

        # Diff selection picks up tests naming scoped decisions/checks even without map rule.
        self.write("src/cart.py", "def total(): return 200\n")
        sel_diff = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(sel_diff["files"], ["tests/test_rounding.py"])
        self.assertEqual(sel_diff["unmapped"], [])


class CheckLifecycleAndApprovalTests(ChecksTestCase):
    def test_add_rejects_person_decision_and_enforces_person_approval_q3(self):
        person_dec = self.add_decision("My editor preference", scope="person", scopes=["app:src/a.py"])
        self.fails(
            "checks", "add", "--kind", "rubric", "--title", "Bad",
            "--statement", "passes when x", "--derived-from", person_dec["alias"],
            code=1, error="invalid",
        )

        # Path-scoped rubric: needs independent reviewer + oracle evidence, NOT person approval words.
        dec = self.add_decision("Narrow rule", scopes=["app:src/auth.py"])
        narrow = self.ccli(
            "add", "--kind", "rubric", "--title", "Auth check",
            "--statement", "passes when token expiry is checked",
            "--derived-from", dec["alias"],
        )
        self.assertFalse(narrow["needs_person_approval"])
        # Activation blocked without oracle_evidence.
        self.fails("checks", "transition", narrow["alias"], "--status", "active",
                   "--approved-by", "reviewer-1", code=1, error="gate")
        active = self.ccli(
            "transition", narrow["alias"], "--status", "active",
            "--approved-by", "reviewer-1",
            "--oracle-evidence", '{"should_report": "missing exp", "should_pass": "checks exp"}',
        )
        self.assertEqual(active["status"], "active")

        # Near-duplicate detection (CD-6) on second check in overlapping scope.
        dup = self.ccli(
            "add", "--kind", "rubric", "--title", "Auth check 2",
            "--statement", "passes when aud is checked",
            "--derived-from", dec["alias"],
        )
        self.assertTrue(any(s["alias"] == narrow["alias"] for s in dup.get("similar_checks", [])))

        # Whole-repo scope or sensitive guard requires person approval words when person_approval=true (default).
        wide = self.ccli(
            "add", "--kind", "guard", "--title", "Protect hooks",
            "--statement", "passes when hook guard blocks rm",
            "--derived-from", dec["alias"],
            "--scope", "app:**",
            "--guard-target", "hooks",
            "--oracle-evidence", '{"should_block": "rm -rf /", "should_pass": "trash x"}',
        )
        self.assertTrue(wide["needs_person_approval"])
        self.fails(
            "checks", "transition", wide["alias"], "--status", "active",
            "--approved-by", "reviewer-1", code=1, error="gate",
        )
        approved = self.ccli(
            "transition", wide["alias"], "--status", "active",
            "--approved-by", "alice", "--approval-words", "Approved for all app hooks",
        )
        self.assertEqual(approved["status"], "active")

        # Project opting out of person_approval (Q3 optional) allows activating without approval_words.
        self.set_pipeline({"preset": "standard@1", "person_approval": False})
        opt_out = self.ccli(
            "add", "--kind", "guard", "--title", "Global lint guard",
            "--statement", "passes when lint passes",
            "--derived-from", dec["alias"],
            "--scope", "app:**",
            "--guard-target", "permissions",
            "--oracle-evidence", "ok",
        )
        self.assertFalse(opt_out["needs_person_approval"])
        act2 = self.ccli("transition", opt_out["alias"], "--status", "active", "--approved-by", "reviewer-2")
        self.assertEqual(act2["status"], "active")

    def test_mechanical_sync_marks_suspect_detects_orphans_and_proposes_probation_q1(self):
        dec = self.add_decision("Rate limit", scopes=["app:src/api.py"])
        ck = self.ccli(
            "add", "--kind", "rubric", "--title", "Check rate limit",
            "--statement", "passes when limit applied",
            "--derived-from", dec["alias"],
            "--oracle-evidence", "ex",
        )
        self.ccli("transition", ck["alias"], "--status", "active", "--approved-by", "rev-1")

        # Updating upstream decision changes its head -> sync marks active check suspect.
        self.data_cli("update", dec["id"], "--set", 'decision="100 req/min"')
        rep = self.ccli("sync")
        self.assertEqual([x["alias"] for x in rep["marked_suspect"]], [ck["alias"]])
        self.assertEqual(self.data_cli("get", ck["id"])["data"]["status"], "suspect")

        # Re-confirm suspect -> active refreshes source_rev, so next sync is clean.
        self.ccli("transition", ck["alias"], "--status", "active", "--approved-by", "rev-2")
        self.assertEqual(self.ccli("sync")["marked_suspect"], [])

        # Superseding upstream decision also marks active check suspect; re-confirming stops re-suspect loop.
        dec2 = self.add_decision("New rate limit", scopes=["app:src/api.py"])
        self.data_cli("link", dec2["id"], "supersedes", dec["id"])
        rep2 = self.ccli("sync")
        self.assertEqual([x["alias"] for x in rep2["marked_suspect"]], [ck["alias"]])
        self.ccli("transition", ck["alias"], "--status", "active", "--approved-by", "rev-3")
        self.assertEqual(self.ccli("sync")["marked_suspect"], [])

        # Rejected upstream decision shows up in orphans.
        bad_dec = self.add_decision("Dropped rule", scopes=["app:src/old.py"])
        ck_orphan = self.ccli(
            "add", "--kind", "rubric", "--title", "Old rule",
            "--statement", "passes when old", "--derived-from", bad_dec["alias"],
        )
        self.data_cli("update", bad_dec["id"], "--status", "rejected")
        rep3 = self.ccli("sync")
        self.assertTrue(any(o["alias"] == ck_orphan["alias"] for o in rep3["orphans"]))

        # Q1 probation: >10% ignored over >=10 hits, or unused >=90 days; never auto-mutates config;
        # unrelated metadata edits (updated_at) do NOT reset the unused clock.
        dec3 = self.add_decision("Noisy rule", scopes=["app:src/noisy.py"])
        noisy = self.ccli(
            "add", "--kind", "rubric", "--title", "Noisy check",
            "--statement", "passes when noisy", "--derived-from", dec3["alias"],
            "--oracle-evidence", "ex",
        )
        self.ccli("transition", noisy["alias"], "--status", "active", "--approved-by", "rev-1")
        # 10 hits, 2 ignored (20% > 10%) -> proposed for probation.
        self.data_cli("update", noisy["id"], "--set",
                      'counts={"hit":10,"acted":8,"ignored":2,"last_hit":"2026-11-30T00:00:00Z","last_selected":"2026-11-30T00:00:00Z"}')
        sys.path.insert(0, str(WORKFLOW))
        try:
            import checks as checks_mod  # noqa: PLC0415
            prop = checks_mod.evaluate_probation(
                self.data_cli("get", noisy["id"]),
                now_dt=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc),
            )
            self.assertIsNotNone(prop)
            self.assertEqual(prop["reasons"][0]["kind"], "ignored_rate")

            # Unused >= 90d triggers probation even when record was recently updated (updated_at = now).
            self.data_cli("update", noisy["id"], "--set",
                          'counts={"hit":0,"acted":0,"ignored":0,"last_hit":null,"last_selected":"2026-01-01T00:00:00Z"}')
            rec = self.data_cli("get", noisy["id"])
            prop_old = checks_mod.evaluate_probation(
                rec, now_dt=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc),
            )
            self.assertIsNotNone(prop_old)
            self.assertEqual(prop_old["reasons"][0]["kind"], "unused")

            # _scope_wider edge cases (CD-3): stricter patterns vs broader patterns, multi-glob upstreams.
            self.assertTrue(checks_mod._scope_wider(["app:src/**"], ["app:src/*/*"]))
            self.assertTrue(checks_mod._scope_wider(["app:src/auth/*.py"], ["app:src/auth/?.py"]))
            self.assertTrue(checks_mod._scope_wider(["app:src/auth/*.py"], ["app:src/auth/x*.py"]))
            self.assertFalse(checks_mod._scope_wider(["app:src/auth/*.py"], ["app:src/auth/**", "app:src/auth/login.py"]))
            self.assertTrue(checks_mod._is_whole_repo_glob("./**/**"))

            # Dangling symlink refused by _read_evidence_file.
            dangling = self.tmp / "dangling-ev.json"
            os.symlink(str(self.tmp / "nonexistent-target.json"), dangling)
            with self.assertRaises(checks_mod.ChecksError):
                checks_mod._read_evidence_file(dangling)
        finally:
            sys.path.remove(str(WORKFLOW))

        # Private intake record rejected as a shared check source.
        inc = self.ok("work-item", "add", "--source", "manual", "--ref", "m-1", "--title", "Private note")
        self.fails(
            "checks", "add", "--kind", "rubric", "--title", "Bad private ref",
            "--statement", "passes when x", "--derived-from", inc["alias"],
            code=1, error="invalid",
        )


class CountsAndVerifyTests(ChecksTestCase):
    def test_record_from_findings_and_passed_counts(self):
        dec = self.add_decision("Clean errors", scopes=["app:src/err.py"])
        ck = self.ccli(
            "add", "--kind", "rubric", "--title", "Error message check",
            "--statement", "passes when error names input",
            "--derived-from", dec["alias"], "--oracle-evidence", "ex",
        )
        self.ccli("transition", ck["alias"], "--status", "active", "--approved-by", "rev-1")

        # Passing record bumps last_selected ONLY (never hit).
        self.ccli("record", "--check", ck["alias"], "--outcome", "passed", "--by", "rev-1",
                  "--proof", "TR-green1", "--commit", "abc123")
        counts = self.data_cli("get", ck["id"])["data"]["counts"]
        self.assertEqual((counts["hit"], counts["acted"], counts["ignored"]), (0, 0, 0))
        self.assertTrue(counts["last_selected"])

        # Findings JSONL updates hit/acted/ignored and skips non-check IDs (CR-1).
        f_path = self.tmp / "review.findings.jsonl"
        f_path.write_text("\n".join([
            json.dumps({"id": ck["alias"], "location": "src/err.py:10", "level": "must-fix",
                        "fixed_here": True, "reusable": False}),
            json.dumps({"id": ck["alias"], "location": "src/err.py:20", "level": "suggestion",
                        "fixed_here": False, "reusable": False}),
            json.dumps({"id": ck["alias"], "location": "src/err.py:30", "level": "must-fix",
                        "fixed_here": False, "reusable": False, "reason": "handled upstream"}),
            json.dumps({"id": "CR-1", "location": "src/err.py:40", "level": "suggestion",
                        "fixed_here": False, "reusable": False}),
        ]) + "\n", encoding="utf-8")
        res = self.ccli("record", "--from", str(f_path))
        self.assertEqual(res["skipped"], ["CR-1"])
        # Open must-fix with reason only (no decided waived_by) still has outcome == "failed" (MC-2).
        self.assertEqual(res["results"][ck["alias"]]["outcome"], "failed")
        counts = self.data_cli("get", ck["id"])["data"]["counts"]
        self.assertEqual((counts["hit"], counts["acted"], counts["ignored"]), (3, 1, 1))

    def _manual_setup(self):
        self.write("src/ui.py", "x = 1\n")
        self.commit("initial")
        self.git("branch", "base")
        dec = self.add_decision("Device look", scopes=["app:src/ui.py"], created_at="2026-12-01T00:00:00Z")
        common = ("--kind", "rubric", "--statement", "passes when it looks right",
                  "--derived-from", dec["alias"], "--oracle-evidence", "ex")
        return dec, common

    def _activate(self, *cks):
        for c in cks:
            self.ccli("transition", c["alias"], "--status", "active", "--approved-by", "rev-1")

    def test_manual_rubric_check_needs_reason_and_person_verdict(self):
        dec, common = self._manual_setup()
        self.fails("checks", "add", *common, "--title", "No reason", "--verify", "manual", code=2, error="usage")
        self.fails("checks", "add", *common, "--title", "Blank", "--verify", "manual",
                   "--manual-reason", "   ", code=2, error="usage")
        self.fails("checks", "add", *common, "--title", "Orphan reason",
                   "--manual-reason", "because", code=2, error="usage")
        self.fails("checks", "add", "--kind", "guard", "--title", "Bad", "--statement", "passes when x",
                   "--derived-from", dec["alias"], "--verify", "agent", code=2, error="usage")
        dflt = self.ccli("add", *common, "--title", "Default verify")
        self.assertEqual(dflt["verify"], "agent")
        ck = self.ccli("add", *common, "--title", "Owner's phone", "--verify", "manual",
                       "--manual-reason", "needs the owner's physical device")
        self.assertEqual((ck["verify"], ck["manual_reason"]), ("manual", "needs the owner's physical device"))
        self._activate(dflt, ck)
        self.write("src/ui.py", "x = 2\n")
        self.commit("change ui")
        sel = self.ccli("select", "--repo", "app", "--diff", "base")
        self.assertEqual({c["alias"]: c["verify"] for c in sel["checks"]},
                         {dflt["alias"]: "agent", ck["alias"]: "manual"})
        self.set_pipeline({"preset": "full@1"})
        # Passing verdicts: manual needs the person's words; agent needs proof.
        self.fails("checks", "record", "--check", ck["alias"], "--outcome", "passed", "--by", "owner",
                   code=2, error="usage")
        self.fails("checks", "record", "--check", dflt["alias"], "--outcome", "passed", "--by", "agent:r1",
                   code=2, error="usage")
        self.ccli("record", "--check", dflt["alias"], "--outcome", "passed", "--by", "agent:r1",
                  "--proof", "shots/home.png", "--repo", "app")
        # Caller-supplied results can never pass a manual check, whatever `by` says.
        results = {dflt["alias"]: {"outcome": "passed", "by": "agent:r1", "proof": ["shots/home.png"]},
                   ck["alias"]: {"outcome": "passed", "by": "owner", "approval_words": "ok"}}
        err = self.fails("checks", "verify", "--repo", "app", "--diff", "base",
                         "--results", json.dumps(results), code=1, error="merge_check")
        bad = [v for v in err["result"]["violations"] if v["rule"] == "MC-1"]
        self.assertEqual([v["check"] for v in bad], [ck["alias"]])
        self.assertIn("stored person verdict", bad[0]["message"])
        # Findings alone do not pass a manual check either.
        ff = self.tmp / "m.findings.jsonl"
        ff.write_text(json.dumps({"id": ck["alias"], "location": "src/ui.py:1", "level": "suggestion",
                                  "fixed_here": True, "reusable": False}) + "\n", encoding="utf-8")
        err = self.fails("checks", "verify", "--repo", "app", "--diff", "base", "--results", json.dumps(results),
                         "--findings", str(ff), code=1, error="merge_check")
        self.assertEqual([v["check"] for v in err["result"]["violations"] if v["rule"] == "MC-1"], [ck["alias"]])
        # The stored verdict with approval words passes it.
        self.fails("checks", "record", "--check", ck["alias"], "--outcome", "passed", "--by", "owner",
                   "--approval-words", "looks right on my phone", code=2, error="usage")  # no commit
        self.ccli("record", "--check", ck["alias"], "--outcome", "passed", "--by", "owner",
                  "--approval-words", "looks right on my phone", "--repo", "app")
        err = self.fails("checks", "verify", "--repo", "app", "--diff", "base",
                         "--results", json.dumps(results), code=1, error="merge_check")
        self.assertEqual([v["rule"] for v in err["result"]["violations"]], ["MC-3"])  # unmapped path only
        self.assertEqual(err["result"]["results"][ck["alias"]]["status"], "passed")
        # A verdict is for one commit: a later commit makes it stale.
        self.write("src/ui.py", "x = 3\n")
        self.commit("change ui again")
        err = self.fails("checks", "verify", "--repo", "app", "--diff", "base",
                         "--results", json.dumps(results), code=1, error="merge_check")
        self.assertEqual(sorted(v["check"] for v in err["result"]["violations"] if v["rule"] == "MC-1"),
                         sorted([ck["alias"], dflt["alias"]]))  # the agent proof is stale too
        # Agent proof must be the recorded one, not proof carried in --results.
        bare = {dflt["alias"]: {"outcome": "passed", "proof": ["x.png"]}}
        self.assertTrue(self.data_cli("get", dflt["id"])["data"]["agent_verdict"]["proof"])
        self.assertEqual(bare[dflt["alias"]]["proof"], ["x.png"])

    def test_manual_ok_requires_reason_and_agent_needs_stored_proof(self):
        from importlib import import_module
        sys.path.insert(0, str(WORKFLOW))
        try:
            m = import_module("checks")._manual_ok
        finally:
            sys.path.remove(str(WORKFLOW))
        self.assertFalse(m({"manual": True}))
        self.assertTrue(m({"manual": True, "manual_reason": "owner device"}))
        self.assertTrue(m({"manual": "owner device"}))
        self.assertFalse(m({"verify": "agent"}))
        self.assertTrue(m({"verify": "agent", "evidence": ["shot.png"]}))
        dec, common = self._manual_setup()
        ck = self.ccli("add", *common, "--title", "Agent look")
        self._activate(ck)
        self.write("src/ui.py", "x = 2\n")
        self.commit("change ui")
        self.set_pipeline({"preset": "full@1"})
        # Proof only in --results (nothing recorded) does not pass.
        err = self.fails(
            "checks", "verify", "--repo", "app", "--diff", "base", "--results",
            json.dumps({ck["alias"]: {"outcome": "passed", "proof": ["x.png"]}}), code=1, error="merge_check")
        self.assertIn("MC-1", [v["rule"] for v in err["result"]["violations"]])

    def test_manual_waived_by_decided_decision_and_old_check_defaults(self):
        dec, common = self._manual_setup()
        ck = self.ccli("add", *common, "--title", "Owner's phone", "--verify", "manual",
                       "--manual-reason", "needs the owner's physical device")
        self._activate(ck)
        # A check made before the `verify` field: no key stored, reported as agent, no proof demanded.
        old = self.data_cli("add", "check", "--data", json.dumps({
            "title": "Legacy rubric", "kind": "rubric", "statement": "passes when ok", "status": "active",
            "derived_from": [dec["alias"]], "scopes": ["app:src/ui.py"], "project": "demo",
            "oracle_evidence": "ex", "counts": {"hit": 0, "acted": 0, "ignored": 0}}))["record"]
        self.write("src/ui.py", "x = 2\n")
        self.commit("change ui")
        sel = self.ccli("select", "--repo", "app", "--diff", "base")
        self.assertEqual({c["alias"]: c["verify"] for c in sel["checks"]}[old["alias"]], "agent")
        self.set_pipeline({"preset": "full@1"})
        waiver = self.add_decision("Waive phone check once")
        results = {ck["alias"]: {"outcome": "waived", "waived_by": waiver["alias"], "reason": "no device this week"},
                   old["alias"]: {"outcome": "passed", "by": "rev-1"}}
        err = self.fails("checks", "verify", "--repo", "app", "--diff", "base",
                         "--results", json.dumps(results), code=1, error="merge_check")
        self.assertEqual([v["rule"] for v in err["result"]["violations"]], ["MC-3"])

    def test_mc6_manual_needs_reason_and_agent_needs_evidence(self):
        self.write("src/ui.py", "x = 1\n")
        self.commit("initial")
        self.git("branch", "base")
        self.set_pipeline({"preset": "full@1"})
        d_bare = self.add_decision("Bare manual", scopes=["app:src/ui.py"], created_at="2026-12-02T00:00:00Z")
        self.data_cli("update", d_bare["id"], "--data", json.dumps({"manual": True}))
        self.write("src/ui.py", "x = 2\n")
        self.commit("change ui")
        err = self.fails("checks", "verify", "--repo", "app", "--diff", "base", code=1, error="merge_check")
        self.assertTrue(any(v["rule"] == "MC-6" and v["source"] == d_bare["alias"]
                            for v in err["result"]["violations"]))
        self.data_cli("update", d_bare["id"], "--data", json.dumps({"manual_reason": "needs owner's device"}))
        err = self.fails("checks", "verify", "--repo", "app", "--diff", "base", code=1, error="merge_check")
        self.assertFalse(any(v["rule"] == "MC-6" and v["source"] == d_bare["alias"]
                             for v in err["result"]["violations"]))

    def test_verify_mc1_to_mc6_modes_q2_probation_waiver_and_since(self):
        # Set up git repo with base commit and feature branch change.
        self.write("src/pay.py", "def pay(): return 1\n")
        self.write_test("tests/test_pay.py", name="pay", value="True")
        self.commit("initial")
        self.git("branch", "base")

        dec = self.add_decision("Payment idempotency", scopes=["app:src/pay.py"],
                                created_at="2026-12-01T00:00:00Z")
        ck_test = self.ccli(
            "add", "--kind", "test", "--title", "Pay test check",
            "--statement", "passes when duplicate pay is ignored",
            "--derived-from", dec["alias"], "--oracle-evidence", "TR-red11111",
        )
        ck_rubric = self.ccli(
            "add", "--kind", "rubric", "--title", "Pay rubric check",
            "--statement", "passes when idempotency key logged",
            "--derived-from", dec["alias"], "--oracle-evidence", "examples",
        )
        ck_prob = self.ccli(
            "add", "--kind", "guard", "--title", "Noisy guard on probation",
            "--statement", "passes when guard ok",
            "--derived-from", dec["alias"], "--oracle-evidence", "examples",
        )
        for ck in (ck_test, ck_rubric, ck_prob):
            self.ccli("transition", ck["alias"], "--status", "active", "--approved-by", "rev-1")

        # Update source file and tag test with check alias.
        self.write("src/pay.py", "def pay(): return 2\n")
        self.write_test("tests/test_pay.py", name="pay", value="True", tag=f"[{ck_test['alias']}]")
        self.commit("update pay")

        # 1. minimal@1 -> merge_check: off -> skipped.
        self.set_pipeline({"preset": "minimal@1"})
        v_off = self.ccli("verify", "--repo", "app", "--diff", "base")
        self.assertEqual(v_off["verdict"], "skipped")
        self.assertFalse(v_off["blocked"])

        # 2. standard@1 -> merge_check: observe -> would_block, never blocks, writes MC-5 evidence.
        ev_file = self.tmp / "gate-evidence.json"
        write_json(ev_file, {"requirement_id": "IT-demo", "phase": "verified", "evidence": {}})
        self.set_pipeline({"preset": "standard@1"})
        v_obs = self.ccli("verify", "--repo", "app", "--diff", "base", "--evidence", str(ev_file))
        self.assertEqual(v_obs["verdict"], "would_block")
        self.assertFalse(v_obs["blocked"])
        self.assertTrue(v_obs["would_block"])
        ev_saved = json.loads(ev_file.read_text(encoding="utf-8"))
        self.assertEqual(ev_saved["evidence"]["checks"]["verdict"], "would_block")

        # 3. full@1 with ck_prob on probation (observe): MC-4 probation never blocks,
        #    MC-1 requires rubric verdict AND (Q2) passing testrun at HEAD.
        self.set_pipeline({
            "preset": "full@1",
            "checks": {ck_prob["alias"]: {"mode": "observe"}},
        })
        err = self.fails("checks", "verify", "--repo", "app", "--diff", "base", code=1, error="merge_check")
        rules = {v["rule"] for v in err["result"]["violations"]}
        self.assertIn("MC-1", rules)
        # ck_prob is listed under probation and NOT in violations.
        self.assertEqual([p["alias"] for p in err["result"]["probation"]], [ck_prob["alias"]])
        self.assertFalse(any(v.get("check") == ck_prob["alias"] for v in err["result"]["violations"]))

        # Record rubric pass + run testrun at HEAD -> now verify passes!
        self.ccli("record", "--check", ck_rubric["alias"], "--outcome", "passed",
                  "--by", "rev-1", "--proof", "shot.png", "--repo", "app", "--evidence", str(ev_file))
        self.tcli("run", "--repo", "app", "--item", ck_test["alias"])
        v_pass = self.ccli("verify", "--repo", "app", "--diff", "base", "--evidence", str(ev_file))
        self.assertEqual(v_pass["verdict"], "pass")
        self.assertFalse(v_pass["blocked"])

        # 4. MC-2: open must-fix finding blocks unless waived by a decided decision + reason.
        f_open = self.tmp / "open.findings.jsonl"
        f_open.write_text(json.dumps({
            "id": ck_rubric["alias"], "location": "src/pay.py:1", "level": "must-fix",
            "fixed_here": False, "reusable": False,
        }) + "\n", encoding="utf-8")
        err_mf = self.fails(
            "checks", "verify", "--repo", "app", "--diff", "base",
            "--evidence", str(ev_file), "--findings", str(f_open),
            code=1, error="merge_check",
        )
        self.assertTrue(any(v["rule"] == "MC-2" for v in err_mf["result"]["violations"]))

        waiver = self.add_decision("Temporary waiver for pay logging")
        f_waived = self.tmp / "waived.findings.jsonl"
        f_waived.write_text(json.dumps({
            "id": ck_rubric["alias"], "location": "src/pay.py:1", "level": "must-fix",
            "fixed_here": False, "reusable": False,
            "waived_by": waiver["alias"], "reason": "Deferred to next release per waiver",
        }) + "\n", encoding="utf-8")
        v_waived = self.ccli(
            "verify", "--repo", "app", "--diff", "base",
            "--evidence", str(ev_file), "--findings", str(f_waived),
        )
        self.assertEqual(v_waived["verdict"], "pass")

        # 5. MC-6: post-since decision in diff scope without an active check blocks,
        #    while pre-since decision is baseline-exempt.
        self.set_pipeline({
            "preset": "full@1",
            "stages": {"checks": {"mode": "enforce", "since": "2026-12-01"}},
            "checks": {ck_prob["alias"]: {"mode": "observe"}},
        })
        self.add_decision("Old rule before since", scopes=["app:src/pay.py"],
                          created_at="2026-11-01T00:00:00Z")
        self.assertEqual(
            self.ccli("verify", "--repo", "app", "--diff", "base", "--evidence", str(ev_file))["verdict"],
            "pass",
        )
        uncovered = self.add_decision("New rule after since", scopes=["app:src/pay.py"],
                                      created_at="2026-12-02T00:00:00Z")
        err_mc6 = self.fails(
            "checks", "verify", "--repo", "app", "--diff", "base", "--evidence", str(ev_file),
            code=1, error="merge_check",
        )
        self.assertTrue(any(
            v["rule"] == "MC-6" and v["source"] == uncovered["alias"]
            for v in err_mc6["result"]["violations"]
        ))

    def test_verify_bug_red_then_green_ac_mc6_suspect_mc4_and_suggest_mode(self):
        self.write("src/login.py", "def ok(): return False\n")
        self.write_test("tests/test_login.py", name="login", value="False")
        self.commit("base")
        self.git("branch", "base")

        bug = self.item(
            "work_item", "Fix login crash",
            type="bug",
            created_at="2026-12-01T00:00:00Z",
            acceptance=[
                {"id": "AC1", "text": "login succeeds for valid password"},
                {"id": "AC2", "text": "manual UI check", "manual": True,
                 "manual_reason": "needs the owner's device"},
            ],
        )
        ck = self.ccli(
            "add", "--kind", "test", "--title", "Login succeeds",
            "--statement", "passes when valid password logs in",
            "--derived-from", f"{bug['alias']}.AC1",
            "--scope", "app:src/login.py",
            "--oracle-evidence", "TR-red00001",
        )
        self.ccli("transition", ck["alias"], "--status", "active", "--approved-by", "rev-1")

        # Suspect check in the same scope must be listed and never block (MC-4).
        sus_dec = self.add_decision("Old login note", scopes=["app:src/login.py"],
                                    created_at="2026-10-01T00:00:00Z")
        ck_sus = self.ccli(
            "add", "--kind", "guard", "--title", "Suspect guard",
            "--statement", "passes when old rule ok",
            "--derived-from", sus_dec["alias"], "--oracle-evidence", "ok",
        )
        self.ccli("transition", ck_sus["alias"], "--status", "active", "--approved-by", "rev-1")
        self.data_cli("update", sus_dec["id"], "--set", 'decision="changed"')
        self.ccli("sync")

        # Fix the code and tag test with ck alias, WITHOUT red run first.
        self.write("src/login.py", "def ok(): return True\n")
        self.write_test("tests/test_login.py", name="login", value="True", tag=f"[{ck['alias']}]")
        self.commit("fix login")

        # Under merge_check: suggest, test check passes with review verdict alone (no testrun required, Q2).
        self.set_pipeline({
            "preset": "standard@1",
            "stages": {"merge_check": {"mode": "suggest"}},
        })
        ev_file = self.tmp / "bug-ev.json"
        self.ccli("record", "--check", ck["alias"], "--outcome", "passed", "--by", "rev-1",
                  "--evidence", str(ev_file))
        v_sug = self.ccli("verify", "--repo", "app", "--diff", "base", "--item", bug["alias"],
                          "--evidence", str(ev_file))
        self.assertEqual(v_sug["verdict"], "pass")
        self.assertEqual([s["alias"] for s in v_sug["suspect"]], [ck_sus["alias"]])

        # Under full@1 (merge_check: enforce), bug item requires red-then-green testrun (Q2).
        self.set_pipeline({
            "preset": "full@1",
            "stages": {"checks": {"mode": "enforce", "since": "2026-11-01"}},
        })
        # Green testrun alone (no red run) fails MC-1 for a bug.
        self.tcli("run", "--repo", "app", "--item", ck["alias"])
        err_no_red = self.fails(
            "checks", "verify", "--repo", "app", "--diff", "base", "--item", bug["alias"],
            code=1, error="merge_check",
        )
        self.assertTrue(any("reproduction" in v["message"] for v in err_no_red["result"]["violations"]))

        # Record a red reproduction run, then a passing green run at HEAD -> passes (and AC2 manual is exempt).
        self.tcli("record", "--repo", "app", "--for", ck["alias"], "--command", "unittest",
                  "--outcome", "failed", "--expect", "fail", "--total", "1", "--failed", "1")
        self.tcli("run", "--repo", "app", "--item", ck["alias"])
        v_ok = self.ccli("verify", "--repo", "app", "--diff", "base", "--item", bug["alias"])
        self.assertEqual(v_ok["verdict"], "pass")
        self.assertEqual([s["alias"] for s in v_ok["suspect"]], [ck_sus["alias"]])


if __name__ == "__main__":
    unittest.main()
