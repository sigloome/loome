"""End-to-end tests for the delivery workflow CLI (core/delivery-workflow/delivery.py).

Each test gets a fake HOME, a throwaway git repo with a project delivery config,
and its own data store, and drives the real CLI through subprocess.

The data store is this tree's `loome data` (core/store/). Set LOOME_TEST_DATA_CLI
to another `loome_data.py` to run the same tests against it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
DATA_CLI = os.environ.get("LOOME_TEST_DATA_CLI") or str(REPO / "core" / "store" / "loome_data.py")

RULES = {
    "schema_version": 1, "owner": "alice", "default_priority": "P2",
    "rules": [
        {"id": "owner-bug", "when": {"requester": ["$owner"], "kind": ["bug"]},
         "then": {"priority": "P1", "auto_start": True}},
        {"id": "tapd-assigned-to-owner", "when": {"source": ["tapd"], "assignee": ["$owner"]},
         "then": {"auto_start": False}},
    ],
}


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class DeliveryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-delivery-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("LOOME_", "GIT_"))
                    and k not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")}
        self.env.update(HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1", LOOME_DATA_DB=str(self.tmp / "data.db"),
                        LOOME_DATA_CLI=DATA_CLI)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.env, check=True)
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", RULES)
        write_json(self.repo / ".loome" / "config" / "project.json", {
            "paths": {"intake_rules": "project/delivery/intake-rules.json",
                      "intake_guide": "project/delivery/intake.md", "requirements": "local/requirements"},
            "delivery": {"project": "demo",
                         "entrypoints": {"requirements": {"skill": "requirements-management", "provider": "local"},
                                         "development": {"skill": "development-workflow", "method": "plain"}}},
        })

    # -- helpers
    def run_cli(self, *args, cwd=None, stdin=None, script=DELIVERY):
        proc = subprocess.run([sys.executable, "-B", str(script), *args], cwd=cwd or self.repo,
                              env=self.env, capture_output=True, text=True, input=stdin)
        try:
            env = json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            self.fail(f"no envelope from {args}: {proc.stdout!r} {proc.stderr!r}")
        return proc.returncode, env

    def ok(self, *args, **kw):
        code, env = self.run_cli(*args, **kw)
        self.assertEqual(code, 0, env)
        self.assertTrue(env["ok"], env)
        return env["data"]

    def fails(self, *args, code=None, error=None):
        rc, env = self.run_cli(*args)
        self.assertNotEqual(rc, 0, env)
        self.assertFalse(env["ok"], env)
        if code is not None:
            self.assertEqual(rc, code, env)
        if error is not None:
            self.assertEqual(env["error"]["code"], error, env)
        return env["error"]

    def data_cli(self, *args, stdin=None):
        return self.ok(*args, stdin=stdin, script=Path(DATA_CLI))

    def green_run(self, branch="feat/r1", requirement="r1"):
        """The alias of a passing `test run` record for the tip of `branch` in self.repo (docs/stages.md).

        Written through the store: the tests that use it are about the gate, not the runner
        (dev/tests/test_test_gate.py drives the real `test run`).
        """
        def git(*args, check=True):
            return subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=check,
                                  capture_output=True, text=True)
        if git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode != 0:
            git("checkout", "-q", "-b", branch)
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "c")
        commit = git("rev-parse", branch).stdout.strip()
        self.data_cli("init")  # idempotent: an existing store is left as it is
        code, env = self.run_cli("get", requirement, script=Path(DATA_CLI))
        alias = env["data"]["alias"] if code == 0 else self.data_cli(
            "add", "work_item", "--title", requirement, "--data", json.dumps({"legacy": [requirement]}))["record"]["alias"]
        data = {"verifies": [alias], "title": "green run", "repo": "app", "mode": "full", "command": "make test", "exit_code": 0,
                "outcome": "passed", "counts": {"total": 3, "passed": 3}, "expect": "pass", "source": "run",
                "dirty": False, "commit": commit, "root": str(self.repo), "log": "/tmp/x.log"}
        return self.data_cli("add", "testrun", "--data", json.dumps(data))["record"]["alias"]

    def add(self, ref, title, source="chat", *extra):
        return self.ok("work-item", "add", "--source", source, "--ref", ref, "--title", title, *extra)


class IntakeTests(DeliveryTestCase):
    def test_add_dedups_by_source_and_ref(self):
        first = self.add("m1", "export fails", "chat", "--summary", "first")
        again = self.add("m1", "export fails", "chat", "--summary", "again")
        self.assertEqual(first["id"], again["id"])
        self.assertTrue(again["duplicate_ref"])
        item = self.ok("work-item", "show", first["alias"])
        self.assertEqual(item["seen"][0]["note"], "again")
        self.assertEqual(item["project"], "demo")
        other = self.add("m1", "export fails", "manual")
        self.assertNotEqual(other["id"], first["id"])

    def test_concurrent_adds_make_one_item(self):
        results = []

        def worker():
            results.append(self.run_cli("work-item", "add", "--source", "chat", "--ref", "race",
                                        "--title", "same request"))
        self.ok("config")
        self.data_cli("init")
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ids = {env["data"]["id"] for code, env in results if code == 0}
        self.assertEqual(len(ids), 1, results)
        self.assertEqual(len(self.ok("work-item", "list")), 1)

    def test_sources_come_from_core_and_adapters(self):
        self.assertIn("tapd", self.ok("config")["sources"])
        err = self.fails("work-item", "add", "--source", "pigeon", "--ref", "x", "--title", "t", error="usage")
        self.assertIn("unknown source", err["message"])

    def test_rule_accepts_platform_item_and_list_order(self):
        tapd = self.add("story:1", "assigned story", "tapd", "--assignee", "alice", "--priority", "P1",
                        "--received-at", "2026-11-20T10:00:00+08:00")
        self.assertEqual(tapd["status"], "ready")
        self.assertEqual(tapd["rule"], "tapd-assigned-to-owner")
        self.add("m2", "later due", "chat", "--priority", "P2", "--due", "2026-12-20",
                 "--received-at", "2026-11-01")
        self.add("m3", "earlier due", "chat", "--priority", "P2", "--due", "2026-12-10",
                 "--received-at", "2026-11-02")
        self.add("m4", "no priority", "chat", "--assignee", "bob")
        titles = [i["title"] for i in self.ok("work-item", "list")]
        self.assertEqual(titles, ["assigned story", "earlier due", "later due", "no priority"])
        self.assertEqual([i["title"] for i in self.ok("work-item", "list", "--assignee", "bob")], ["no priority"])
        item = [i for i in self.ok("work-item", "list") if i["title"] == "earlier due"][0]
        self.assertTrue(item["due"].startswith("2026-12-10T23:59:59"))

    def test_bug_needs_reproduction_before_accept(self):
        bug = self.add("m5", "login broken", "chat", "--requester", "alice", "--type", "bug")
        self.assertEqual(bug["status"], "intake")
        self.assertEqual(bug["rule_match"]["rule"], "owner-bug")
        err = self.fails("work-item", "decide", bug["alias"], "--decision", "accept", "--priority", "P1",
                         "--by", "alice", error="gate")
        self.assertIn("reproduction", err["message"])
        out = self.ok("work-item", "repro", bug["alias"], "--evidence", "tests/test_login.py fails on main", "--by", "agent")
        self.assertEqual(out["status"], "ready")
        item = self.ok("work-item", "show", bug["alias"])
        self.assertEqual((item["priority"], item["auto_start"]), ("P1", True))
        self.assertNotIn("rule_match", item)
        other = self.add("m6", "crash", "chat", "--type", "bug")
        self.ok("work-item", "decide", other["alias"], "--decision", "accept", "--priority", "P2",
                "--repro", "script.sh", "--by", "alice")
        self.assertEqual(self.ok("work-item", "show", other["alias"])["repro"]["evidence"], "script.sh")

    def test_queue_repro_on_owner_accept(self):
        # 1. Colleague-submitted un-reproduced bug confirmed with --queue-repro
        bug = self.add("qr1", "export hangs", "chat", "--requester", "bob", "--type", "bug")
        self.assertNotIn("rule_match", bug)
        # Without --queue-repro, accept still fails with gate/needs_repro
        err = self.fails("work-item", "decide", bug["alias"], "--decision", "accept", "--priority", "P1",
                         "--by", "alice", error="gate")
        self.assertEqual(err["blocked"], "needs_repro")
        # --queue-repro with non-accept decision fails with usage
        self.fails("work-item", "decide", bug["alias"], "--decision", "defer", "--reason", "later",
                   "--by", "alice", "--queue-repro", error="usage")

        queued = self.ok("work-item", "decide", bug["alias"], "--decision", "accept", "--by", "alice",
                         "--priority", "P1", "--auto-start", "--queue-repro", "--reason", "confirmed")
        self.assertTrue(queued["queued_for_repro"])
        self.assertEqual(queued["status"], "intake")
        self.assertEqual(queued["rule_match"], {
            "rule": "owner-confirmed", "by": "alice", "priority": "P1",
            "auto_start": True, "reason": "confirmed",
        })

        # apply-rules does NOT wipe an owner-confirmed rule_match
        self.assertEqual(self.ok("work-item", "apply-rules"), [])
        shown = self.ok("work-item", "show", bug["alias"])
        self.assertEqual(shown["status"], "intake")
        self.assertEqual(shown["rule_match"]["by"], "alice")

        # work-item repro with rules loaded (owner-bug does NOT match bob) auto-accepts via owner-confirmed rule_match
        rep = self.ok("work-item", "repro", bug["alias"], "--evidence", "tests/test_export.py fails", "--by", "agent")
        self.assertEqual(rep["status"], "ready")
        item = self.ok("work-item", "show", bug["alias"])
        self.assertEqual((item["priority"], item["auto_start"]), ("P1", True))
        self.assertNotIn("rule_match", item)
        accepted_entry = [h for h in item["history"] if h.get("state") == "ready"][-1]
        self.assertEqual(accepted_entry["by"], "alice")
        self.assertEqual(accepted_entry["reason"], "confirmed")

        # --queue-repro on a closed/declined un-reproduced bug fails with state
        declined = self.add("qr-declined", "old bug", "chat", "--requester", "bob", "--type", "bug")
        self.ok("work-item", "decide", declined["alias"], "--decision", "decline", "--reason", "wontfix", "--by", "alice")
        self.fails("work-item", "decide", declined["alias"], "--decision", "accept", "--priority", "P0",
                   "--by", "alice", "--queue-repro", error="state")

        # --queue-repro on a non-bug or already-reproduced bug immediately accepts as normal
        feat = self.add("qr2", "dark mode", "chat", "--requester", "bob", "--type", "feature")
        feat_out = self.ok("work-item", "decide", feat["alias"], "--decision", "accept", "--priority", "P2",
                           "--by", "alice", "--queue-repro")
        self.assertEqual(feat_out["status"], "ready")
        self.assertNotIn("queued_for_repro", feat_out)

        reproed = self.add("qr3", "crash on save", "chat", "--requester", "bob", "--type", "bug")
        self.ok("work-item", "repro", reproed["alias"], "--evidence", "repro.sh", "--by", "agent")
        rep_out = self.ok("work-item", "decide", reproed["alias"], "--decision", "accept", "--priority", "P1",
                          "--by", "alice", "--queue-repro")
        self.assertEqual(rep_out["status"], "ready")
        self.assertNotIn("queued_for_repro", rep_out)

        # needs_info / deferred un-reproduced bug with --queue-repro reopens to new and clears waiting fields & decided_at
        ni = self.add("qr4", "slow query", "chat", "--requester", "bob", "--type", "bug")
        self.ok("work-item", "decide", ni["alias"], "--decision", "needs_info", "--waiting-on", "bob",
                "--revisit-at", "2026-12-30", "--by", "alice")
        ni_q = self.ok("work-item", "decide", ni["alias"], "--decision", "accept", "--priority", "P1",
                       "--auto-start", "--by", "alice", "--queue-repro")
        self.assertTrue(ni_q["queued_for_repro"])
        self.assertEqual(ni_q["status"], "intake")
        ni_item = self.ok("work-item", "show", ni["alias"])
        self.assertNotIn("waiting_on", ni_item)
        self.assertNotIn("revisit_at", ni_item)
        self.assertNotIn("decided_at", ni_item)

        # deferred preserves trigger without --clear-trigger, and clears it with --clear-trigger
        df = self.add("qr5", "flaky job", "chat", "--requester", "bob", "--type", "bug")
        self.ok("work-item", "decide", df["alias"], "--decision", "defer", "--reason", "later",
                "--trigger", "after release", "--revisit-at", "2026-12-30", "--by", "alice")
        df_q = self.ok("work-item", "decide", df["alias"], "--decision", "accept", "--priority", "P2",
                       "--by", "alice", "--queue-repro")
        self.assertTrue(df_q["queued_for_repro"])
        self.assertEqual(df_q["status"], "intake")
        df_item = self.ok("work-item", "show", df["alias"])
        self.assertEqual(df_item["trigger"], "after release")
        self.assertNotIn("revisit_at", df_item)
        self.assertNotIn("decided_at", df_item)

        df2 = self.add("qr5b", "flaky job 2", "chat", "--requester", "bob", "--type", "bug")
        self.ok("work-item", "decide", df2["alias"], "--decision", "defer", "--reason", "later",
                "--trigger", "after release", "--by", "alice")
        self.ok("work-item", "decide", df2["alias"], "--decision", "accept", "--priority", "P2",
                "--by", "alice", "--queue-repro", "--clear-trigger")
        df2_item = self.ok("work-item", "show", df2["alias"])
        self.assertNotIn("trigger", df2_item)
        self.assertTrue(df2_item["history"][-1]["cleared_trigger"])

        # telemetry bucket bug confirmed with --queue-repro is promoted to work
        tel = self.add("qr-tel", "telemetry crash", "telemetry", "--type", "bug")
        self.assertEqual(tel["bucket"], "telemetry")
        self.ok("work-item", "decide", tel["alias"], "--decision", "accept", "--priority", "P1",
                "--by", "alice", "--queue-repro")
        self.assertEqual(self.ok("work-item", "show", tel["alias"])["bucket"], "work")

        # owner-submitted bug where owner-bug matches: explicit --queue-repro override is preserved by apply-rules
        own = self.add("qr-own", "owner override", "chat", "--requester", "alice", "--type", "bug")
        self.assertEqual(own["rule_match"]["rule"], "owner-bug")
        self.ok("work-item", "decide", own["alias"], "--decision", "accept", "--priority", "P0",
                "--by", "alice", "--queue-repro")
        self.assertEqual(self.ok("work-item", "apply-rules"), [])
        own_item = self.ok("work-item", "show", own["alias"])
        self.assertEqual((own_item["rule_match"]["priority"], own_item["rule_match"]["auto_start"]), ("P0", False))

        # _reproduced without --reason does not inject a synthetic reason, and works with rules=None
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        if str(DELIVERY.parent) not in sys.path:
            sys.path.insert(0, str(DELIVERY.parent))
        from core.workflow import wake as wake_mod
        import work_items as intake_mod
        from data import Data
        state_root = self.tmp / "state-wake"
        self.env["LOOME_STATE_ROOT"] = str(state_root)
        try:
            wk = self.add("qr-wake", "wake bug", "chat", "--requester", "bob", "--type", "bug")
            self.ok("work-item", "decide", wk["alias"], "--decision", "accept", "--priority", "P1",
                    "--by", "alice", "--queue-repro")
            wakes = list(wake_mod.wake_dir(state_root).iterdir())
            self.assertTrue(any(wk["id"] in p.name for p in wakes), wakes)
        finally:
            self.env.pop("LOOME_STATE_ROOT", None)

        from types import SimpleNamespace
        q_no_rules = intake_mod.WorkItems(Data(self.tmp / "data.db"), project="demo", rules=None)
        q_no_rules.repro(SimpleNamespace(id=wk["alias"], evidence="repro.sh", by="agent"))
        wk_item = self.ok("work-item", "show", wk["alias"])
        self.assertEqual(wk_item["status"], "ready")
        wk_acc = [h for h in wk_item["history"] if h.get("state") == "ready"][-1]
        self.assertNotIn("reason", wk_acc)

    def test_queue_repro_invariants_and_open_questions(self):
        if str(DELIVERY.parent) not in sys.path:
            sys.path.insert(0, str(DELIVERY.parent))
        import work_items as intake_mod
        from data import Data

        # 1. --queue-repro BEFORE prep-record (with questions and no digest.decision): open_questions stays non-empty after repro
        b1 = self.add("qr-oq1", "hangs on load", "chat", "--requester", "bob", "--type", "bug")
        self.ok("work-item", "decide", b1["alias"], "--decision", "accept", "--priority", "P1",
                "--auto-start", "--by", "alice", "--queue-repro")
        self.prep(b1["alias"], {"type": "bug", "summary": "needs env", "confidence": "medium",
                                "questions": ["which env?"]})
        self.ok("work-item", "repro", b1["alias"], "--evidence", "repro.sh", "--by", "agent")
        b1_item = self.ok("work-item", "show", b1["alias"])
        self.assertEqual(b1_item["status"], "ready")
        self.assertEqual(intake_mod.open_questions(b1_item), ["which env?"])
        self.assertNotIn("from_queue_repro", b1_item)

        # 2. --queue-repro AFTER prep-record (with questions and no digest.decision): open_questions is empty after repro
        b2 = self.add("qr-oq2", "hangs on save", "chat", "--requester", "bob", "--type", "bug")
        self.prep(b2["alias"], {"type": "bug", "summary": "needs env", "confidence": "medium",
                                "questions": ["which env?"]})
        self.ok("work-item", "decide", b2["alias"], "--decision", "accept", "--priority", "P1",
                "--auto-start", "--by", "alice", "--queue-repro", "--reason", "prod env")
        self.ok("work-item", "repro", b2["alias"], "--evidence", "repro.sh", "--by", "agent")
        b2_item = self.ok("work-item", "show", b2["alias"])
        self.assertEqual(b2_item["status"], "ready")
        self.assertEqual(intake_mod.open_questions(b2_item), [])

        # 3. feature with fresh_digest.kind == "bug" confirmed with --queue-repro accepts immediately
        feat = self.add("qr-feat-bug", "looks like bug", "chat", "--requester", "bob", "--type", "feature")
        self.prep(feat["alias"], {"type": "bug", "summary": "actually bug", "confidence": "medium",
                                  "digest": {"kind": "bug"}})
        feat_out = self.ok("work-item", "decide", feat["alias"], "--decision", "accept", "--priority", "P2",
                           "--by", "alice", "--queue-repro")
        self.assertEqual(feat_out["status"], "ready")
        self.assertNotIn("queued_for_repro", feat_out)

        # 4. --queue-repro combined with --repro accepts immediately
        b3 = self.add("qr-with-repro", "immediate repro", "chat", "--requester", "bob", "--type", "bug")
        b3_out = self.ok("work-item", "decide", b3["alias"], "--decision", "accept", "--priority", "P1",
                         "--by", "alice", "--repro", "manual.sh", "--queue-repro")
        self.assertEqual(b3_out["status"], "ready")
        self.assertNotIn("queued_for_repro", b3_out)

        # 5. --queue-repro with --due and --fixed-in (including blank --fixed-in raising usage)
        b4 = self.add("qr-fields", "due and fixed-in", "chat", "--requester", "bob", "--type", "bug")
        self.fails("work-item", "decide", b4["alias"], "--decision", "accept", "--priority", "P1",
                   "--by", "alice", "--queue-repro", "--fixed-in", "   ", error="usage")
        self.ok("work-item", "decide", b4["alias"], "--decision", "accept", "--priority", "P1",
                "--by", "alice", "--queue-repro", "--due", "2026-12-31", "--fixed-in", "v2.1.0")
        b4_item = self.ok("work-item", "show", b4["alias"])
        self.assertTrue(b4_item["due"].startswith("2026-12-31"))
        self.assertEqual(b4_item["fixed_in"], "v2.1.0")

        # 6. --queue-repro on an already-accepted bug (without repro) is rejected with state
        b_acc = self.add("qr-already-acc", "already accepted", "chat", "--requester", "bob", "--type", "bug")
        q = intake_mod.WorkItems(Data(self.tmp / "data.db"), project="demo", rules=None)
        q.mutate(b_acc["id"], lambda it: (it.update({"status": "ready", "priority": "P1"}), {})[1])
        self.fails("work-item", "decide", b_acc["alias"], "--decision", "accept", "--priority", "P0",
                   "--by", "alice", "--queue-repro", error="state")

        # 7. repeated --queue-repro calls update priority and auto_start
        b5 = self.add("qr-repeat", "repeated queue", "chat", "--requester", "bob", "--type", "bug")
        self.ok("work-item", "decide", b5["alias"], "--decision", "accept", "--priority", "P2",
                "--by", "alice", "--queue-repro")
        self.ok("work-item", "decide", b5["alias"], "--decision", "accept", "--priority", "P0",
                "--auto-start", "--by", "alice", "--queue-repro")
        b5_item = self.ok("work-item", "show", b5["alias"])
        self.assertEqual((b5_item["rule_match"]["priority"], b5_item["rule_match"]["auto_start"]), ("P0", True))

        # 8. prior repro_attempt is preserved (not cleared/released) on --queue-repro
        b6 = self.add("qr-keep-attempt", "keep attempt", "chat", "--requester", "bob", "--type", "bug")
        q.repro_result(b6["id"], {"outcome": "blocked", "run_id": "run-old", "needs": "logs"}, by="autopilot")
        self.ok("work-item", "decide", b6["alias"], "--decision", "accept", "--priority", "P1",
                "--by", "alice", "--queue-repro")
        b6_item = self.ok("work-item", "show", b6["alias"])
        self.assertEqual(b6_item["repro_attempt"]["run_id"], "run-old")
        self.assertNotIn("repro_released", b6_item)

    def test_decide_rules(self):
        a = self.add("d1", "one")
        self.fails("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P2", "--by", "", error="usage")
        self.fails("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P2", "--by", "   ", error="usage")
        self.fails("work-item", "decide", a["alias"], "--decision", "accept", "--by", "alice", error="usage")
        self.fails("work-item", "decide", a["alias"], "--decision", "defer", "--by", "alice", error="usage")
        self.fails("work-item", "decide", a["alias"], "--decision", "decline", "--by", "alice", error="usage")
        self.fails("work-item", "decide", a["alias"], "--decision", "duplicate", "--reason", "same",
                   "--by", "alice", error="usage")
        self.fails("work-item", "decide", a["alias"], "--decision", "needs_info", "--by", "alice", error="usage")
        self.fails("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P2",
                   "--revisit-at", "2026-12-01", "--by", "alice", error="usage")
        self.fails("work-item", "decide", a["alias"], "--decision", "duplicate", "--duplicate-of", a["alias"],
                   "--reason", "x", "--by", "alice", error="usage")
        out = self.ok("work-item", "decide", a["alias"], "--decision", "needs_info", "--waiting-on", "bob",
                      "--revisit-at", "2020-01-01", "--by", "alice")
        self.assertEqual(out["status"], "needs_info")
        listed = [i for i in self.ok("work-item", "list") if i["id"] == a["id"]][0]
        self.assertEqual(listed["waiting_on"], "bob")
        self.assertTrue(listed["overdue"])
        self.ok("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        item = self.ok("work-item", "show", a["alias"])
        self.assertNotIn("waiting_on", item)
        self.assertNotIn("revisit_at", item)
        # Accepted items may be re-accepted or deferred, but not declined directly.
        self.fails("work-item", "decide", a["alias"], "--decision", "decline", "--reason", "no",
                   "--by", "alice", error="state")
        self.ok("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P0", "--auto-start", "--by", "alice")
        self.ok("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        item = self.ok("work-item", "show", a["alias"])
        self.assertEqual((item["priority"], item["auto_start"]), ("P1", True))
        states = [h["state"] for h in item["history"]]
        self.assertEqual(states, ["intake", "needs_info", "ready", "ready", "ready"])

    def test_revisit_survives_moves_between_waiting_states(self):
        a = self.add("w1", "wait")
        self.ok("work-item", "decide", a["alias"], "--decision", "needs_info", "--waiting-on", "bob", "--by", "alice")
        self.ok("work-item", "decide", a["alias"], "--decision", "defer", "--reason", "later",
                "--revisit-at", "2026-12-10", "--by", "alice")
        item = self.ok("work-item", "show", a["alias"])
        self.assertTrue(item["revisit_at"].startswith("2026-12-10"))
        self.assertNotIn("waiting_on", item)
        self.ok("work-item", "decide", a["alias"], "--decision", "needs_info", "--waiting-on", "carol",
                "--revisit-at", "2026-12-20", "--by", "alice")
        item = self.ok("work-item", "show", a["alias"])
        self.assertTrue(item["revisit_at"].startswith("2026-12-20"))
        self.assertEqual(item["waiting_on"], "carol")

    def test_duplicate_moves_source_to_kept_item(self):
        kept = self.add("k1", "kept", "chat", "--link", "https://chat.example/k1")
        dup = self.add("k2", "dup", "manual", "--link", "https://chat.example/k2")
        self.ok("work-item", "decide", dup["alias"], "--decision", "duplicate", "--duplicate-of", kept["alias"],
                "--reason", "same request", "--by", "alice")
        k = self.ok("work-item", "show", kept["alias"])
        self.assertEqual(k["merged"][0]["work_item"], dup["id"])
        self.assertIn("https://chat.example/k2", k["links"])
        d = self.ok("work-item", "show", dup["alias"])
        self.assertEqual((d["status"], d["duplicate_of"]), ("duplicate", kept["id"]))
        links = self.data_cli("get", dup["id"])["links"]["out"]
        self.assertIn({"rel": "duplicate_of", "dst": kept["id"]}, links)

    def test_edit_and_review(self):
        a = self.add("e1", "old title", "chat", "--repo", "app")
        self.ok("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P2", "--auto-start", "--by", "alice")
        self.fails("work-item", "edit", a["alias"], "--by", "bot", error="usage")
        out = self.ok("work-item", "edit", a["alias"], "--by", "bot", "--title", "old title")
        self.assertEqual(out["edited"], [])
        out = self.ok("work-item", "edit", a["alias"], "--by", "bot", "--title", "new title", "--note", "more detail",
                      "--source-ref", "run:7", "--repo", "web", "--review")
        self.assertEqual(out["status"], "intake")
        self.assertEqual(sorted(out["edited"]), ["repos", "summary", "title"])
        item = self.ok("work-item", "show", a["alias"])
        self.assertFalse(item["auto_start"])
        self.assertEqual(item["repos"], ["web"])
        self.assertIn("run:7): more detail", item["summary"])
        self.assertEqual(item["history"][-1]["from"], "ready")
        self.assertEqual(item["priority"], "P2")
        self.ok("work-item", "decide", a["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
        self.fails("work-item", "edit", a["alias"], "--by", "bot", "--title", "x", error="state")

    def test_edit_branch_and_linked_metadata_only(self):
        a = self.add("el1", "linked item", "chat", "--repo", "app")
        # Unsafe branch names are rejected.
        for bad in ("", "bad branch", "../escape", "a..b", "refs//bad"):
            self.fails("work-item", "edit", a["alias"], "--by", "alice", "--branch", bad, error="usage")
        self.ok("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("work-item", "start", a["alias"], "--key", "iter-el1", "--by", "alice")

        # On in-progress items, metadata-only corrections (--repo, --branch, --note, --fixed-in) succeed.
        out = self.ok("work-item", "edit", a["alias"], "--by", "alice",
                      "--repo", "DemoWebApp", "--branch", "feature/demo-shop",
                      "--note", "point to actual repo and branch")
        self.assertEqual(out["status"], "in_progress")
        self.assertEqual(sorted(out["edited"]), ["branch", "repos", "summary"])
        shown = self.ok("work-item", "show", a["alias"])
        self.assertEqual(shown["repos"], ["DemoWebApp"])
        self.assertEqual(shown["branch"], "feature/demo-shop")

        # State-mutating / non-metadata flags are rejected on in-progress items.
        for bad_flags in (
            ("--review", "--note", "reopen"),
            ("--trigger", "after release"),
            ("--clear-trigger",),
            ("--due", "2026-12-31"),
            ("--title", "new title"),
            ("--type", "bug"),
            ("--assignee", "bob"),
        ):
            self.fails("work-item", "edit", a["alias"], "--by", "alice", *bad_flags, error="state")

    def test_apply_rules_after_rule_change(self):
        a = self.add("r1", "export to excel", "chat", "--requester", "carol")
        self.assertEqual(a["status"], "intake")
        rules = dict(RULES)
        rules["rules"] = RULES["rules"] + [{"id": "excel", "when": {"text_any": ["EXCEL"]}, "then": {"priority": "P3"}}]
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", rules)
        changed = self.ok("work-item", "apply-rules")
        self.assertEqual([(c["alias"], c["priority"]) for c in changed], [(a["alias"], "P3")])
        self.assertEqual(self.ok("work-item", "apply-rules"), [])

    def test_start_creates_and_links_iterations(self):
        a = self.add("s1", "new report page", "chat", "--requester", "bob", "--repo", "web")
        self.fails("work-item", "start", a["alias"], "--key", "report", "--by", "alice", error="state")
        self.ok("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P1", "--reason", "needed",
                "--by", "alice")
        out = self.ok("work-item", "start", a["alias"], "--key", "report-page", "--by", "alice",
                      "--external-ref", "tapd:1:story:99")
        wi = out["work_item"]
        self.assertTrue(Path(wi["workdir"]).is_dir())
        self.assertEqual(Path(wi["workdir"]), self.repo / "local" / "requirements" / "report-page")
        self.assertEqual(wi["id"], a["id"])
        rec = self.data_cli("get", "report-page")
        d = rec["data"]
        self.assertEqual((rec["kind"], d["status"], d["phase"], d["type"], d["visibility"]),
                         ("work_item", "in_progress", "selected", "feature", "shared"))
        # Shared work_item holds zero PRIVATE_ONLY_WORK_ITEM_FIELDS.
        for pkey in ("channel_origin", "reports", "prep", "callbacks", "rule_match", "repro_attempt"):
            self.assertNotIn(pkey, d)
        self.assertEqual(d["workdir"], "local/requirements/report-page")
        self.assertEqual(d["external_refs"], ["tapd:1:story:99"])
        item = self.ok("work-item", "show", a["alias"])
        self.assertEqual((item["status"], item["visibility"]), ("in_progress", "shared"))
        # Starting another ready item under `--parent` sets its parent link cleanly.
        b = self.add("s2", "same page, other ask", "manual")
        self.ok("work-item", "decide", b["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        child_out = self.ok("work-item", "start", b["alias"], "--parent", "report-page", "--by", "alice")
        self.assertEqual(child_out["parent"], a["id"])
        self.assertEqual(child_out["visibility"], "shared")
        self.assertEqual(self.data_cli("get", b["alias"])["data"]["parent"], a["id"])
        self.assertEqual(self.ok("work-item", "list"), [])
        self.assertEqual(len(self.ok("work-item", "list", "--status", "in_progress")), 2)

    def test_imported_workspace_items_read_as_loome_items(self):
        self.data_cli("init")
        raw = {"title": "old item", "project": "demo", "source": "chat", "ref": "m9", "status": "in_progress",
               "priority": "P2", "legacy": ["IN-20261127-001"], "requirement": "1199999001000012345",
               "intake_history": [{"at": "2026-11-27T10:00:00+08:00", "by": "agent", "state": "intake"}]}
        self.data_cli("add", "work_item", "--data", "-", stdin=json.dumps(raw))
        new = {**raw, "ref": "m10", "status": "intake", "legacy": ["IN-20261127-002"]}
        self.data_cli("add", "work_item", "--data", "-", stdin=json.dumps(new))
        self.assertEqual([i["title"] for i in self.ok("work-item", "list", "--status", "in_progress")], ["old item"])
        out = self.ok("work-item", "decide", "IN-20261127-002", "--decision", "defer", "--reason", "later",
                      "--by", "alice")
        self.assertEqual(out["status"], "deferred")
        item = self.ok("work-item", "show", "IN-20261127-002")
        # Every output names an imported item by the user's number, ahead of the alias.
        self.assertEqual(list(item)[:2], ["number", "alias"])
        self.assertEqual(item["number"], "IN-20261127-002")
        self.assertEqual((list(out)[0], out["number"]), ("number", "IN-20261127-002"))
        listed = self.ok("work-item", "list", "--status", "deferred")
        self.assertEqual([list(i)[0] for i in listed], ["number"])
        self.assertNotIn("state", item)
        self.assertNotIn("intake_history", item)
        self.assertEqual([h["state"] for h in item["history"]], ["intake", "deferred"])
        dup = self.add("m10", "old item again", "chat")
        self.assertTrue(dup["duplicate_ref"])

    def test_complete_small_chore_directly(self):
        chore = self.add("ch1", "retire temp skill", "manual", "--type", "chore", "--repo", "workspace")
        self.fails("work-item", "complete", chore["alias"], "--by", "alice", "--result", "removed", error="state")
        self.ok("work-item", "decide", chore["alias"], "--decision", "accept", "--priority", "P3", "--by", "alice")
        self.fails("work-item", "complete", chore["alias"], "--by", "alice", "--result", "   ", error="usage")
        done = self.ok("work-item", "complete", chore["alias"], "--by", "alice", "--result", "deleted skill commit abc123")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["result"], "deleted skill commit abc123")
        self.assertTrue(done["done_at"])
        self.assertEqual(self.ok("work-item", "list"), [])
        listed = self.ok("work-item", "list", "--status", "done")
        self.assertEqual([i["alias"] for i in listed], [chore["alias"]])
        self.assertEqual(listed[0]["result"], "deleted skill commit abc123")
        self.fails("work-item", "edit", chore["alias"], "--by", "alice", "--title", "x", error="state")
        self.fails("work-item", "decide", chore["alias"], "--decision", "defer", "--reason", "x",
                   "--by", "alice", error="state")
        self.fails("work-item", "start", chore["alias"], "--key", "late-iter", "--by", "alice", error="state")
        # Bugs follow bug-workflow and cannot complete directly without an iteration.
        bug = self.add("bg1", "crash on save", "chat", "--type", "bug")
        self.ok("work-item", "decide", bug["alias"], "--decision", "accept", "--priority", "P1",
                "--repro", "test_save.py fails", "--by", "alice")
        self.fails("work-item", "complete", bug["alias"], "--by", "alice", "--result", "fixed", error="gate")

    def test_relationships_and_private_export_boundary(self):
        self.data_cli("init")
        it = self.data_cli("add", "work_item", "--title", "1.1.2", "--status", "in_progress", "--project", "demo")["record"]
        dec = self.data_cli("add", "decision", "--title", "D-136 check", "--status", "decided", "--project", "demo")["record"]
        parent = self.add("p1", "bot improvements", "manual", "--type", "improvement")
        # Invalid target kind for depends_on (decision is not allowed) fails before creating the record.
        self.fails("work-item", "add", "--source", "manual", "--ref", "bad1", "--title", "bad",
                   "--depends-on", dec["alias"], error="usage")
        self.assertEqual(len(self.ok("work-item", "list")), 1)
        # Duplicate target refs on add are deduplicated in output.
        child = self.add("p2", "add message_id", "manual", "--type", "chore",
                         "--derived-from", parent["alias"], "--derived-from", parent["id"],
                         "--derived-from", it["alias"], "--derived-from", dec["alias"],
                         "--depends-on", it["alias"])
        self.assertEqual(len(child["derived_from"]), 3)
        self.assertEqual(child["depends_on"][0]["id"], it["id"])
        # Self-link, wrong kind, 2-node and 3-node transitive depends_on cycle rejection.
        self.fails("work-item", "link", child["alias"], "derived_from", child["alias"], error="usage")
        self.fails("work-item", "link", child["alias"], "depends_on", dec["alias"], error="usage")
        self.ok("work-item", "link", child["alias"], "depends_on", parent["alias"])
        self.fails("work-item", "link", parent["alias"], "depends_on", child["alias"], error="invalid")
        grand = self.add("p3", "grandchild", "manual", "--type", "chore")
        self.ok("work-item", "link", grand["alias"], "depends_on", child["alias"])
        self.fails("work-item", "link", parent["alias"], "depends_on", grand["alias"], error="invalid")
        # `relates` link/show/unlink lifecycle.
        self.ok("work-item", "link", child["alias"], "relates", dec["alias"])
        shown_child = self.ok("work-item", "show", child["alias"])
        self.assertEqual([r["id"] for r in shown_child["relates"]], [dec["id"]])
        self.assertEqual({r["id"] for r in shown_child["derived_from"]}, {parent["id"], it["id"], dec["id"]})
        self.assertEqual({r["id"] for r in shown_child["depends_on"]}, {it["id"], parent["id"]})
        self.assertEqual({r["id"] for r in shown_child["blocked_by"]}, {it["id"], parent["id"]})
        shown_parent = self.ok("work-item", "show", parent["alias"])
        self.assertEqual([r["id"] for r in shown_parent["derived"]], [child["id"]])
        self.assertEqual([r["id"] for r in shown_parent["dependents"]], [child["id"]])
        # Unlink removes edges cleanly.
        self.assertTrue(self.ok("work-item", "unlink", child["alias"], "relates", dec["alias"])["changed"])
        self.assertNotIn("relates", self.ok("work-item", "show", child["alias"]))
        unlinked = self.ok("work-item", "unlink", child["alias"], "depends_on", parent["alias"])
        self.assertTrue(unlinked["changed"])
        self.assertEqual([r["id"] for r in self.ok("work-item", "show", child["alias"])["depends_on"]], [it["id"]])
        # Privacy boundary: project export never leaks private intake records or their links.
        proj_export = self.tmp / "project.jsonl"
        user_export = self.tmp / "user.jsonl"
        self.data_cli("export", "--project", "demo", "--out", str(proj_export))
        self.data_cli("export", "--user", "--out", str(user_export))
        proj_text = proj_export.read_text(encoding="utf-8")
        user_text = user_export.read_text(encoding="utf-8")
        self.assertNotIn(child["id"], proj_text)
        self.assertNotIn("derived_from", proj_text)
        self.assertNotIn("depends_on", proj_text)
        self.assertIn(child["id"], user_text)
        self.assertIn("derived_from", user_text)
        self.assertIn("depends_on", user_text)

    # -- intake processor: prep view, fingerprint, prep-record
    def prep(self, ref, data=None, by="agent:processor"):
        path = self.tmp / "prep-input.json"
        write_json(path, data or {"type": "feature", "summary": "looks small", "confidence": "medium"})
        return self.ok("work-item", "prep-record", ref, "--data", f"@{path}", "--by", by)

    def prep_titles(self):
        return sorted(i["title"] for i in self.ok("work-item", "list", "--view", "prep"))

    def test_prep_view_selects_owner_related_open_items(self):
        self.add("p1", "by owner", "chat", "--requester", "alice")
        self.add("p2", "assigned to owner", "chat", "--requester", "bob", "--assignee", "alice")
        self.add("p3", "old personal todo", "manual")
        self.add("p4", "someone else", "chat", "--requester", "bob")
        self.add("p5", "manual by other", "manual", "--requester", "bob")
        self.add("p6", "rule accepted", "tapd", "--assignee", "alice")
        needs = self.add("p7", "needs info", "chat", "--requester", "alice")
        self.ok("work-item", "decide", needs["alias"], "--decision", "needs_info", "--waiting-on", "bob", "--by", "alice")
        declined = self.add("p8", "declined", "chat", "--requester", "alice")
        self.ok("work-item", "decide", declined["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
        linked = self.add("p9", "linked", "chat", "--requester", "alice")
        self.ok("work-item", "decide", linked["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        self.ok("work-item", "start", linked["alias"], "--key", "p9-key", "--by", "alice")
        self.add("p10", "waits for a trigger", "chat", "--requester", "alice", "--trigger", "after release")
        dep = self.add("p11", "dependency", "chat", "--requester", "bob")
        self.add("p12", "has open dependency", "chat", "--requester", "alice", "--depends-on", dep["alias"])
        self.add("p13", "chore", "chat", "--requester", "alice", "--type", "chore")
        rows = self.ok("work-item", "list", "--view", "prep")
        self.assertEqual(sorted(r["title"] for r in rows),
                         ["assigned to owner", "by owner", "chore", "needs info", "old personal todo", "rule accepted"])
        by_title = {r["title"]: r for r in rows}
        self.assertEqual(by_title["rule accepted"]["status"], "ready")
        self.assertEqual(by_title["chore"]["prep_kind"], "digest_only")
        self.assertEqual(by_title["by owner"]["prep_kind"], "feature")
        self.assertTrue(all(r["prep_state"] == "none" for r in rows))
        bug = self.add("p14", "a bug", "chat", "--requester", "alice", "--type", "bug")
        self.assertEqual(self.ok("work-item", "show", bug["alias"])["prep_state"], "none")
        self.assertIn("bug", {r["prep_kind"] for r in self.ok("work-item", "list", "--view", "prep")})

    def test_prep_view_without_owner_is_empty_with_warning(self):
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", {"schema_version": 1, "rules": []})
        self.add("q1", "anything", "manual")
        code, env = self.run_cli("work-item", "list", "--view", "prep")
        self.assertEqual((code, env["data"]), (0, []))
        self.assertTrue(any("owner" in w for w in env["warnings"]), env)

    def test_prep_fingerprint_follows_content_not_status(self):
        item = self.add("f1", "fingerprinted", "chat", "--requester", "alice", "--summary", "first")
        ref = item["alias"]
        self.prep(ref)
        self.assertEqual(self.prep_titles(), [])
        # A status change is not a content change.
        self.ok("work-item", "decide", ref, "--decision", "accept", "--priority", "P2", "--by", "alice")
        self.assertEqual(self.prep_titles(), [])
        self.assertEqual(self.ok("work-item", "show", ref)["prep_state"], "fresh")
        for label_, change in (
            ("edit --note", lambda: self.ok("work-item", "edit", ref, "--by", "alice", "--note", "more detail")),
            ("attach-report", lambda: self.ok("work-item", "attach-report", ref, "--source", "chat", "--ref", "r1",
                                              "--by", "alice")),
            ("repeated add", lambda: self.add("f1", "fingerprinted", "chat", "--summary", "seen again")),
        ):
            change()
            self.assertEqual(self.prep_titles(), ["fingerprinted"], label_)
            self.assertEqual(self.ok("work-item", "show", ref)["prep_state"], "stale", label_)
            self.prep(ref)
            self.assertEqual(self.prep_titles(), [], label_)

    def test_prep_record_validation_and_server_fields(self):
        item = self.add("v1", "validate me", "chat", "--requester", "alice")
        other = self.add("v2", "other item", "chat", "--requester", "bob")
        ref = item["alias"]
        base = {"type": "feature", "summary": "ok"}

        def attempt(data, error="usage"):
            path = self.tmp / "bad.json"
            write_json(path, data)
            return self.fails("work-item", "prep-record", ref, "--data", f"@{path}", "--by", "agent", error=error)

        attempt({**base, "surprise": 1})
        attempt({**base, "type": "epic"})
        attempt({**base, "summary": "x" * 301})
        attempt({**base, "confidence": "certain"})
        attempt({**base, "commits": {"web": 1}})
        attempt({**base, "digest": {"mystery": 1}})
        attempt({**base, "digest": {"priority": "P9"}})
        attempt({**base, "digest": {"decision": "approve"}})
        attempt({**base, "digest": {"relates": "not-a-list"}})
        self.fails("work-item", "prep-record", ref, "--data", f"@{self.tmp / 'bad.json'}x", "--by", "agent", error="usage")
        # An unknown reference is refused.
        path = self.tmp / "ref.json"
        write_json(path, {**base, "digest": {"duplicate_of": "no-such-item"}})
        code, env = self.run_cli("work-item", "prep-record", ref, "--data", f"@{path}", "--by", "agent")
        self.assertNotEqual(code, 0, env)
        attempt({**base, "digest": {"depends_on": [item["alias"]]}})
        before = self.ok("work-item", "show", ref)
        self.assertNotIn("prep", before)
        # A valid record: server-set fields override the input; state and other fields stay.
        digest = {"group": "exports", "duplicate_of": other["alias"], "relates": [other["alias"]],
                  "priority": "P2", "decision": "duplicate", "reason": "same ask"}
        out = self.prep(ref, {**base, "confidence": "high", "path": "research/work-items/v1/prep.md", "commits": {"web": "abc123"},
                              "digest": digest, "at": "1999-01-01T00:00:00Z", "by": "mallory",
                              "host": "elsewhere", "basis": "forged"})
        self.assertEqual(out["prep_state"], "fresh")
        shown = self.ok("work-item", "show", ref)
        prep = shown["prep"]
        self.assertEqual(prep["by"], "agent:processor")
        self.assertNotEqual((prep["at"], prep["host"], prep["basis"]), ("1999-01-01T00:00:00Z", "elsewhere", "forged"))
        self.assertEqual(prep["digest"]["decision"], "duplicate")
        self.assertEqual(shown["status"], "intake")
        self.assertEqual(shown["history"][-1]["event"], "prep_recorded")
        self.assertEqual(len(shown["history"]), len(before["history"]) + 1)
        for key in ("title", "summary", "kind", "priority", "rev"):
            if key != "rev":
                self.assertEqual(shown.get(key), before.get(key), key)
        # An accepted item is already decided: no decision or priority in the digest.
        accepted = self.add("v3", "rule accepted", "tapd", "--assignee", "alice")
        self.assertEqual(accepted["status"], "ready")
        for bad in ({"decision": "accept"}, {"priority": "P1"}):
            path = self.tmp / "acc.json"
            write_json(path, {**base, "digest": bad})
            self.fails("work-item", "prep-record", accepted["alias"], "--data", f"@{path}", "--by", "agent",
                       error="usage")
        self.prep(accepted["alias"], {**base, "digest": {"group": "g", "decision": None, "priority": None}})
        # Stdin works; declined items refuse.
        out = self.ok("work-item", "prep-record", ref, "--data", "-", "--by", "agent", stdin=json.dumps(base))
        self.assertEqual(out["prep_state"], "fresh")
        self.ok("work-item", "decide", other["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
        path = self.tmp / "dec.json"
        write_json(path, base)
        self.fails("work-item", "prep-record", other["alias"], "--data", f"@{path}", "--by", "agent", error="state")

    def test_prep_view_reselects_after_edit_note(self):
        item = self.add("r1", "cycle", "chat", "--requester", "alice")
        self.assertEqual(self.prep_titles(), ["cycle"])
        self.prep(item["alias"])
        self.assertEqual(self.prep_titles(), [])
        self.ok("work-item", "edit", item["alias"], "--by", "alice", "--note", "new facts")
        rows = self.ok("work-item", "list", "--view", "prep")
        self.assertEqual([(r["title"], r["prep_state"]) for r in rows], [("cycle", "stale")])

    def test_prep_path_must_be_relative_under_research_intake(self):
        item = self.add("pp", "path rules", "chat", "--requester", "alice")
        for bad in ("/abs/prep.md", "prep.md", "research/other/prep.md", "research/work-items/../../x", "~/prep.md"):
            path = self.tmp / "bad-path.json"
            write_json(path, {"type": "feature", "summary": "s", "path": bad})
            self.fails("work-item", "prep-record", item["alias"], "--data", f"@{path}", "--by", "agent", error="usage")

    def test_start_reports_prep_path_where_the_file_exists(self):
        state = self.tmp / "state"
        self.env["LOOME_STATE_ROOT"] = str(state)
        item = self.add("s1", "start with prep", "tapd", "--assignee", "alice")
        rel = "research/work-items/s1/prep.md"
        details = state / rel
        details.parent.mkdir(parents=True)
        details.write_text("details\n", encoding="utf-8")
        self.prep(item["alias"], {"type": "feature", "summary": "s", "path": rel})
        out = self.ok("work-item", "start", item["alias"], "--key", "with-prep", "--by", "alice")
        self.assertEqual((out["prep_state"], out["prep_path"]), ("fresh", str(details.resolve())))
        self.assertNotIn("prep_note", out)
        it = self.data_cli("get", "with-prep")["data"]
        self.assertNotIn("prep", it)
        self.assertNotIn("prep", it)
        # The file is missing here: no path, a note naming the host.
        gone = self.add("s2", "details elsewhere", "tapd", "--assignee", "alice")
        self.prep(gone["alias"], {"type": "bug", "summary": "s", "path": "research/work-items/s2/prep.md"})
        out = self.ok("work-item", "start", gone["alias"], "--key", "no-details", "--by", "alice")
        self.assertIsNone(out["prep_path"])
        self.assertIn("not on this host", out["prep_note"])
        plain = self.add("s3", "no prep", "tapd", "--assignee", "alice")
        out = self.ok("work-item", "start", plain["alias"], "--key", "no-prep", "--by", "alice")
        self.assertEqual((out["prep_state"], out["prep_path"]), ("none", None))

    def test_prep_record_and_repro_result_backfill_empty_repos_and_branch(self):
        if str(DELIVERY.parent) not in sys.path:
            sys.path.insert(0, str(DELIVERY.parent))
        import work_items as intake_mod
        from data import Data

        # 1. prep_record validates repos/branch and backfills only when empty (preserving existing values).
        item_empty = self.add("bf1", "missing repo and branch", "chat", "--requester", "alice")
        for bad in ({"repos": "not-a-list"}, {"repos": [""]}, {"branch": ""}, {"branch": "bad branch"},
                    {"branch": "feature/../bad"}, {"branch": "-flag"}, {"branch": "foo.lock"}):
            p = self.tmp / "bad-prep-rf.json"
            write_json(p, {"type": "feature", "summary": "ok", **bad})
            self.fails("work-item", "prep-record", item_empty["alias"], "--data", f"@{p}", "--by", "agent", error="usage")

        out = self.prep(item_empty["alias"], {
            "type": "feature", "summary": "found repo",
            "repos": ["web", "api", "web"], "branch": "feature/demo-shop",
        })
        self.assertEqual(out["prep_state"], "fresh")
        shown = self.ok("work-item", "show", item_empty["alias"])
        self.assertEqual(shown["repos"], ["web", "api"])
        self.assertEqual(shown["branch"], "feature/demo-shop")
        self.assertEqual(shown["prep_state"], "fresh")
        self.assertEqual(shown["history"][-1]["repos"], ["web", "api"])
        self.assertEqual(shown["history"][-1]["branch"], "feature/demo-shop")

        # Existing non-empty repos and branch are never overwritten by prep_record.
        item_set = self.add("bf2", "has repo", "chat", "--requester", "alice", "--repo", "existing-repo")
        q = intake_mod.WorkItems(Data(self.tmp / "data.db"), project="demo", rules=None)
        q.mutate(item_set["id"], lambda it: it.__setitem__("branch", "fix/keep-me") or {})
        self.prep(item_set["alias"], {
            "type": "feature", "summary": "new guess",
            "repos": ["other-repo"], "branch": "feature/overwrite-attempt",
        })
        shown2 = self.ok("work-item", "show", item_set["alias"])
        self.assertEqual(shown2["repos"], ["existing-repo"])
        self.assertEqual(shown2["branch"], "fix/keep-me")

        # 2. repro_result backfills empty repos/branch on both `reproduced` and `blocked` outcomes.
        bug_repro = self.add("bf3", "bug reproduced", "chat", "--requester", "alice", "--type", "bug")
        q.repro_result(
            bug_repro["id"],
            {"outcome": "reproduced", "run_id": "run-bf3", "evidence": "pytest failed"},
            by="autopilot", repos=["backend", "backend"], branch="fix/login",
        )
        shown3 = self.ok("work-item", "show", bug_repro["alias"])
        self.assertEqual(shown3["repos"], ["backend"])
        self.assertEqual(shown3["branch"], "fix/login")
        self.assertIn("repro", shown3)

        bug_blocked = self.add("bf4", "bug blocked", "chat", "--requester", "alice", "--type", "bug")
        q.repro_result(
            bug_blocked["id"],
            {"outcome": "blocked", "run_id": "run-bf4", "needs": "db access",
             "repos": ["billing"], "branch": "feature/v2"},
            by="autopilot",
        )
        shown4 = self.ok("work-item", "show", bug_blocked["alias"])
        self.assertEqual(shown4["repos"], ["billing"])
        self.assertEqual(shown4["branch"], "feature/v2")
        self.assertEqual(shown4["repro_attempt"]["outcome"], "blocked")

        # Existing non-empty repos/branch are never overwritten by repro_result.
        bug_keep = self.add("bf5", "bug preset", "chat", "--requester", "alice", "--type", "bug", "--repo", "core")
        q.repro_result(
            bug_keep["id"],
            {"outcome": "blocked", "run_id": "run-bf5", "needs": "vpn"},
            by="autopilot", repos=["wrong"], branch="feat/new",
        )
        shown5 = self.ok("work-item", "show", bug_keep["alias"])
        self.assertEqual(shown5["repos"], ["core"])
        self.assertEqual(shown5["branch"], "feat/new")

        # not_reproduced and failed outcomes MUST NOT backfill repos or branch.
        bug_nr = self.add("bf6", "bug not repro", "chat", "--requester", "alice", "--type", "bug")
        q.repro_result(
            bug_nr["id"],
            {"outcome": "not_reproduced", "run_id": "run-bf6", "evidence": "passed"},
            by="autopilot", repos=["backend"], branch="feat/should-not-backfill",
        )
        shown6 = self.ok("work-item", "show", bug_nr["alias"])
        self.assertEqual(shown6["repos"], [])
        self.assertNotIn("branch", shown6)

        bug_fail = self.add("bf7", "bug failed", "chat", "--requester", "alice", "--type", "bug")
        q.repro_result(
            bug_fail["id"],
            {"outcome": "failed", "run_id": "run-bf7", "code": "runner"},
            by="autopilot", repos=["backend"], branch="feat/should-not-backfill",
        )
        shown7 = self.ok("work-item", "show", bug_fail["alias"])
        self.assertEqual(shown7["repos"], [])
        self.assertNotIn("branch", shown7)

    def test_readiness_depends_on_triggers_and_next(self):
        self.assertIsNone(self.ok("work-item", "next"))
        self.data_cli("init")
        it = self.data_cli("add", "work_item", "--title", "release-1", "--status", "in_progress", "--project", "demo")["record"]
        cancelled_it = self.data_cli("add", "work_item", "--title", "drop-1", "--status", "cancelled", "--project", "demo")["record"]
        task = self.data_cli("add", "work_item", "--type", "task", "--title", "t1", "--status", "in_progress",
                             "--parent", it["id"], "--project", "demo")["record"]
        dep_chore = self.add("dc1", "prereq chore", "manual", "--type", "chore", "--repo", "app")
        dep_linked = self.add("dl1", "prereq feature", "manual", "--type", "feature", "--repo", "app")
        self.ok("work-item", "decide", dep_chore["alias"], "--decision", "accept", "--priority", "P3", "--by", "alice")
        self.ok("work-item", "decide", dep_linked["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        linked_out = self.ok("work-item", "start", dep_linked["alias"], "--key", "feat-prereq-1", "--by", "alice")
        linked_wi = linked_out["work_item"]["id"]
        self.assertEqual(linked_wi, dep_linked["id"])

        # Whitespace-only --trigger is rejected everywhere.
        self.fails("work-item", "add", "--source", "manual", "--ref", "ws1", "--title", "ws",
                   "--trigger", "   ", error="usage")

        # Item blocked by parent work_item, child task, chore, started work_item, and trigger.
        main_item = self.add("n1", "follow-up cleanup", "manual", "--type", "chore", "--repo", "app",
                             "--derived-from", it["alias"], "--depends-on", it["alias"],
                             "--depends-on", task["alias"], "--depends-on", dep_chore["alias"],
                             "--depends-on", dep_linked["alias"], "--trigger", "after release signoff")
        self.fails("work-item", "decide", main_item["alias"], "--decision", "accept", "--priority", "P3",
                   "--trigger", "bad", "--by", "alice", error="usage")
        self.fails("work-item", "decide", main_item["alias"], "--decision", "defer", "--reason", "r",
                   "--clear-trigger", "--by", "alice", error="usage")
        # Accepting without --clear-trigger preserves the open trigger.
        self.ok("work-item", "decide", main_item["alias"], "--decision", "accept", "--priority", "P3",
                "--auto-start", "--by", "alice")
        self.assertEqual(self.ok("work-item", "show", main_item["alias"])["trigger"], "after release signoff")
        self.assertFalse(self.ok("work-item", "show", main_item["alias"])["ready"])
        self.assertEqual([i["alias"] for i in self.ok("work-item", "list", "--ready")], [dep_chore["alias"]])
        self.assertEqual(self.ok("work-item", "list", "--ready", "--auto-start"), [])
        self.assertIsNone(self.ok("work-item", "next"))

        # Resolve dependencies; in_progress work_item keeps blocking until released/done.
        self.data_cli("update", it["id"], "--status", "released")
        self.data_cli("update", task["id"], "--status", "done")
        self.ok("work-item", "complete", dep_chore["alias"], "--by", "alice", "--result", "done")
        self.assertEqual([b["id"] for b in self.ok("work-item", "show", main_item["alias"])["blocked_by"]], [dep_linked["id"]])
        self.data_cli("update", linked_wi, "--status", "released")
        shown = self.ok("work-item", "show", main_item["alias"])
        self.assertNotIn("blocked_by", shown)
        self.assertFalse(shown["ready"])  # trigger still open

        # Clear trigger via edit; now it is ready and returned by next as when_idle.
        self.fails("work-item", "edit", main_item["alias"], "--by", "alice",
                   "--trigger", "x", "--clear-trigger", error="usage")
        self.fails("work-item", "edit", main_item["alias"], "--by", "alice", "--trigger", "   ", error="usage")
        self.ok("work-item", "edit", main_item["alias"], "--by", "alice", "--clear-trigger")
        nxt = self.ok("work-item", "next", "--repo", "app")
        self.assertEqual((nxt["alias"], nxt["mode"]), (main_item["alias"], "when_idle"))
        self.assertEqual([d["id"] for d in nxt["derived_from"]], [it["id"]])
        self.assertIsNone(self.ok("work-item", "next", "--repo", "other"))
        self.assertEqual([i["alias"] for i in self.ok("work-item", "list", "--repo", "app")], [main_item["alias"]])

        # Higher-priority item with auto_start=False does not preempt next.
        manual_p0 = self.add("nm0", "manual p0", "manual", "--type", "chore", "--repo", "app")
        self.ok("work-item", "decide", manual_p0["alias"], "--decision", "accept", "--priority", "P0", "--by", "alice")
        self.assertEqual(self.ok("work-item", "next")["alias"], main_item["alias"])

        # An accepted item edited to kind=bug without repro is excluded from ready/next.
        bug_norepro = self.add("nb1", "turned bug", "manual", "--type", "chore")
        self.ok("work-item", "decide", bug_norepro["alias"], "--decision", "accept", "--priority", "P0",
                "--auto-start", "--by", "alice")
        self.ok("work-item", "edit", bug_norepro["alias"], "--by", "alice", "--type", "bug")
        self.assertFalse(self.ok("work-item", "show", bug_norepro["alias"])["ready"])
        self.assertEqual(self.ok("work-item", "next")["alias"], main_item["alias"])

        # A cancelled dependency never auto-unblocks.
        blocked_cancel = self.add("nc1", "depends on cancelled", "manual", "--type", "chore",
                                  "--depends-on", cancelled_it["alias"])
        self.ok("work-item", "decide", blocked_cancel["alias"], "--decision", "accept", "--priority", "P1",
                "--auto-start", "--by", "alice")
        self.assertFalse(self.ok("work-item", "show", blocked_cancel["alias"])["ready"])
        self.assertEqual(self.ok("work-item", "next")["alias"], main_item["alias"])

        # Higher-priority P1 auto-start item wins with mode=immediate; --clear-trigger logs in history.
        urgent = self.add("nu1", "urgent chore", "manual", "--type", "chore", "--repo", "web",
                          "--assignee", "bob")
        self.ok("work-item", "decide", urgent["alias"], "--decision", "defer", "--reason", "wait",
                "--trigger", "window opens", "--by", "alice")
        self.ok("work-item", "decide", urgent["alias"], "--decision", "accept", "--priority", "P1",
                "--auto-start", "--clear-trigger", "--by", "alice")
        self.assertTrue(self.ok("work-item", "show", urgent["alias"])["history"][-1].get("cleared_trigger"))
        top = self.ok("work-item", "next")
        self.assertEqual((top["alias"], top["mode"]), (urgent["alias"], "immediate"))
        self.assertEqual([i["alias"] for i in self.ok("work-item", "list", "--ready", "--auto-start")],
                         [urgent["alias"], main_item["alias"]])
        self.assertEqual(self.ok("work-item", "next", "--assignee", "bob")["alias"], urgent["alias"])
        # After completing urgent, next advances to main_item.
        self.ok("work-item", "complete", urgent["alias"], "--by", "bob", "--result", "done")
        self.assertEqual(self.ok("work-item", "next")["alias"], main_item["alias"])


class GateTests(DeliveryTestCase):
    def evidence(self, phase, items, kind=None, name="gate-evidence.json"):
        body = {"requirement_id": "r1", "phase": phase, "branches": ["feat/r1"], "evidence": items}
        if kind:
            body["kind"] = kind
        path = self.repo / "local" / "requirements" / "r1" / name
        write_json(path, body)
        return path

    @staticmethod
    def passed(**extra):
        return {"status": "passed", "evidence": "see log", **extra}

    def test_check_pass_and_block(self):
        f = self.evidence("prepared", {"readiness": self.passed()})
        self.assertTrue(self.ok("gate", "check", "--evidence", str(f))["pass"])
        err = self.fails("gate", "check", "--evidence", str(f), "--phase", "verified", code=1, error="gate")
        self.assertIn("BLOCK verified: Missing evidence: tests", err["message"])
        f = self.evidence("verified", {"tests": self.passed(test_count=5), "review": self.passed(),
                                       "render": self.passed(no_ui_reason="no UI")})
        self.assertIn("hand-written", self.fails("gate", "check", "--evidence", str(f))["message"])

    def test_ui_task_cards_and_proposals(self):
        card = {"task": "F1", "frontend": True, "ui_section": "design.md#ui", "design_ref": "PRD SC-02",
                "acceptance": "checks the drawer tabs"}
        ui = self.passed(pages={"config": "PRD SC-02"}, task_cards=[card])
        f = self.evidence("planned", {"plan": self.passed(), "ui_basis": ui})
        self.assertIn("compare against", self.fails("gate", "check", "--evidence", str(f))["message"])
        card["acceptance"] = "guards against regressions"
        f = self.evidence("planned", {"plan": self.passed(), "ui_basis": ui})
        self.assertIn("compare against", self.fails("gate", "check", "--evidence", str(f))["message"])
        for words in ("Compare against the UI chapter", "对照 t14 界面章"):
            card["acceptance"] = words
            f = self.evidence("planned", {"plan": self.passed(), "ui_basis": ui})
            self.ok("gate", "check", "--evidence", str(f))
        items = {"tests": self.passed(runs=[self.green_run()]), "review": self.passed(), "specs": self.passed(),
                 "render": self.passed(case_count=2), "ui_basis": ui, "test_deploy": self.passed(),
                 "design_check": self.passed(complete=True, unresolved_omissions=0),
                 "proposals": self.passed(path="proposals.md")}
        f = self.evidence("test_deployed", items)
        self.assertIn("Proposal table not found", self.fails("gate", "check", "--evidence", str(f))["message"])
        (f.parent / "proposals.md").write_text("| UP-1 |\n")
        self.ok("gate", "check", "--evidence", str(f))
        items["render"] = self.passed(no_ui_reason="none")
        f = self.evidence("test_deployed", items)
        self.assertIn("cannot claim no UI", self.fails("gate", "check", "--evidence", str(f))["message"])

    def test_commit_gate_hook_uses_this_checker(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("commit_gate", REPO / "core" / "hooks" / "commit_gate.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        checker = hook.gate_checker()
        self.assertEqual(checker, REPO / "core" / "skills" / "development-workflow" / "scripts" / "check_gate.py")
        good = self.evidence("prepared", {"readiness": self.passed()})
        self.assertEqual(hook.run_checker(checker, good)[0], True)
        bad = self.evidence("verified", {"readiness": self.passed()}, name="bad.json")
        ok, message = hook.run_checker(checker, bad)[:2]
        self.assertIs(ok, False)
        self.assertIn("BLOCK verified", message)

    def test_bug_gates(self):
        plan = {"plan": self.passed(), "ui_basis": self.passed(no_ui_reason="backend only")}
        f = self.evidence("planned", plan, kind="bug")
        self.assertIn("root_cause", self.fails("gate", "check", "--evidence", str(f))["message"])
        plan.update(root_cause=self.passed(), fix_decision=self.passed(choice="A", candidates=["A"]))
        f = self.evidence("planned", plan, kind="bug")
        self.assertIn("two or more candidates", self.fails("gate", "check", "--evidence", str(f))["message"])
        # Two names alone are not a comparison: each candidate carries its benchmark result.
        plan["fix_decision"] = self.passed(choice="A", candidates=["A", "B"])
        f = self.evidence("planned", plan, kind="bug")
        self.assertIn("benchmark result", self.fails("gate", "check", "--evidence", str(f))["message"])
        plan["fix_decision"] = self.passed(choice="A", candidates=[
            {"name": "A", "result": "repro green in TR-1a2b3c4d, 2 ms"}, {"name": "B"}])
        f = self.evidence("planned", plan, kind="bug")
        self.assertIn("benchmark result", self.fails("gate", "check", "--evidence", str(f))["message"])
        for empty in ([], {}, False, ""):
            plan["fix_decision"] = self.passed(choice="A", candidates=[
                {"name": "A", "result": "repro green"}, {"name": "B", "result": empty}])
            f = self.evidence("planned", plan, kind="bug")
            self.assertIn("benchmark result", self.fails("gate", "check", "--evidence", str(f))["message"])
        plan["fix_decision"] = self.passed(choice="A", candidates=[
            {"name": "A", "result": "repro green in TR-1a2b3c4d, 2 ms"},
            {"name": "B", "result": 0}])
        f = self.evidence("planned", plan, kind="bug")
        self.ok("gate", "check", "--evidence", str(f))
        plan["fix_decision"] = self.passed(choice="A", skip_reason="one obvious fix: off-by-one")
        f = self.evidence("planned", plan, kind="bug")
        self.ok("gate", "check", "--evidence", str(f))
        # The same file is fine for a feature without the bug keys.
        f = self.evidence("planned", {"plan": self.passed(), "ui_basis": self.passed(no_ui_reason="x")})
        self.ok("gate", "check", "--evidence", str(f))
        v = {**plan, "tests": self.passed(runs=[self.green_run()]), "review": self.passed(), "render": self.passed(no_ui_reason="x")}
        f = self.evidence("verified", v, kind="bug")
        self.assertIn("regression_test", self.fails("gate", "check", "--evidence", str(f))["message"])

    def test_prototype_handoff_needs_settled_product_decisions(self):
        """docs/prototype-flow.md: prototype -> selected is the engineering handoff."""
        self.data_cli("init")
        it = self.data_cli("add", "work_item", "--title", "Course price prototype", "--status", "ready",
                           "--set", "phase=prototype", "--set", 'legacy=["r1"]')["record"]
        handoff = {"prototype_branch": "proto/course-price", "acceptance_cases": 2,
                   "open_product_decisions": 0}
        f = self.evidence("selected", {"handoff": self.passed(**handoff)})
        self.assertIn("no acceptance criteria", self.fails("gate", "advance", "r1", "--phase", "selected",
                                                           "--evidence", str(f), "--by", "pm", error="gate")["message"])
        self.data_cli("update", it["alias"], "--set",
                      'acceptance=["Given a course, the list shows its price per lesson", "Sold-out courses show no price"]')
        prod = self.data_cli("add", "decision", "--title", "Price shows per lesson",
                             "--set", "type=product")["record"]
        tech = self.data_cli("add", "decision", "--title", "Cache prices client side",
                             "--set", "type=technical")["record"]
        for dec in (prod, tech):
            self.data_cli("link", dec["alias"], "applies_to", it["alias"])
        self.ok("gate", "check", "--evidence", str(f))
        # The store still has an open product decision: the evidence alone does not pass.
        err = self.fails("gate", "advance", "r1", "--phase", "selected", "--evidence", str(f), "--by", "pm",
                         error="gate")
        self.assertIn(prod["alias"], err["message"])
        self.assertNotIn(tech["alias"], err["message"])  # technical ones stay provisional
        self.data_cli("update", prod["alias"], "--status", "decided")
        for bad, word in (({"prototype_branch": "feature/course-price"}, "proto/"),
                          ({"acceptance_cases": 0}, "acceptance_cases"),
                          ({"open_product_decisions": 1}, "open_product_decisions")):
            g = self.evidence("selected", {"handoff": self.passed(**{**handoff, **bad})}, name="bad.json")
            self.assertIn(word, self.fails("gate", "check", "--evidence", str(g), code=1, error="gate")["message"])
        out = self.ok("gate", "advance", "r1", "--phase", "selected", "--evidence", str(f), "--by", "pm")
        self.assertEqual((out["phase"], out["status"]), ("selected", "ready"))
        # Engineering settles the provisional technical decision before the plan.
        prep = self.evidence("prepared", {"readiness": self.passed()}, name="prep.json")
        self.ok("gate", "advance", "r1", "--phase", "prepared", "--evidence", str(prep), "--by", "dev")
        plan = self.evidence("planned", {"plan": self.passed(), "ui_basis": self.passed(no_ui_reason="x")},
                             name="plan.json")
        err = self.fails("gate", "advance", "r1", "--phase", "planned", "--evidence", str(plan), "--by", "dev",
                         error="gate")
        self.assertIn(tech["alias"], err["message"])
        new = self.data_cli("add", "decision", "--title", "Prices come from the server", "--status", "decided",
                            "--set", "type=technical", "--set", "reason=prices change during a sale")["record"]
        self.data_cli("link", new["alias"], "applies_to", it["alias"])
        self.data_cli("link", new["alias"], "supersedes", tech["alias"])  # replaced whole: drops out
        self.ok("gate", "advance", "r1", "--phase", "planned", "--evidence", str(plan), "--by", "dev")
        # The engineering lifecycle then runs as usual, and there is no way back to prototype.
        self.assertIn("one at a time", self.fails("gate", "advance", "r1", "--phase", "prototype",
                                                  "--evidence", str(f), "--by", "pm", error="state")["message"])

    def test_prototype_autonomous_technical_choice_stays_provisional_and_switchable(self):
        """PM prototyping never surfaces technical decisions to the PM; agent surveys, picks a
        switchable provisional solution with candidate comparisons, and engineering settles it."""
        self.data_cli("init")
        it = self.data_cli(
            "add", "work_item", "--title", "Prototype with technical choice", "--status", "ready",
            "--set", "phase=prototype", "--set", 'legacy=["r1"]',
            "--set", 'acceptance=["Given a page, filters update the list"]',
        )["record"]
        handoff = {"prototype_branch": "proto/filter-demo", "acceptance_cases": 1,
                   "open_product_decisions": 0}
        f_sel = self.evidence("selected", {"handoff": self.passed(**handoff)}, name="sel.json")

        # 1. A prototype technical decision marked `decided` before handoff is blocked (no
        #    technical decisions should be finalized with the PM during prototyping).
        bad_decided = self.data_cli(
            "add", "decision", "--title", "Premature technical decision",
            "--status", "decided", "--stage", "prototype", "--set", "type=technical",
        )["record"]
        self.data_cli("link", bad_decided["alias"], "applies_to", it["alias"])
        err = self.fails("gate", "advance", "r1", "--phase", "selected",
                         "--evidence", str(f_sel), "--by", "pm", error="gate")
        self.assertIn("marked decided during prototype", err["message"])
        self.data_cli("update", bad_decided["alias"], "--status", "rejected")

        # 2. An autonomous technical choice (`chosen`) without >=2 candidates (or skip_reason)
        #    is blocked at handoff so engineering always sees alternatives and comparisons.
        missing_cands = self.data_cli(
            "add", "decision", "--title", "Cache strategy without alternatives",
            "--stage", "prototype", "--set", "type=technical", "--set", "chosen=memory-lru",
        )["record"]
        self.data_cli("link", missing_cands["alias"], "applies_to", it["alias"])
        err = self.fails("gate", "advance", "r1", "--phase", "selected",
                         "--evidence", str(f_sel), "--by", "pm", error="gate")
        self.assertIn("at least two compared candidates", err["message"])

        # 3. Adding candidates + comparisons lets handoff pass while staying `proposed`
        #    (technical decisions never block PM handoff).
        self.data_cli(
            "update", missing_cands["alias"], "--data",
            json.dumps({
                "candidates": [
                    {"name": "memory-lru", "comparison": "fast in-process, zero deps; isolated behind CachePort"},
                    {"name": "indexeddb", "comparison": "persists across reloads, async API; drop-in via CachePort"},
                ],
                "switchable": "all callers talk to CachePort interface only",
            }),
        )
        out = self.ok("gate", "advance", "r1", "--phase", "selected",
                      "--evidence", str(f_sel), "--by", "pm")
        self.assertEqual((out["phase"], out["status"]), ("selected", "ready"))

        # 4. Engineering reaches prepared -> planned: blocked while technical decision is still open,
        #    then passes once engineering promotes it to a decided `stage: dev` record via `promotes`.
        f_prep = self.evidence("prepared", {"readiness": self.passed()}, name="prep.json")
        self.ok("gate", "advance", "r1", "--phase", "prepared", "--evidence", str(f_prep), "--by", "dev")
        f_plan = self.evidence("planned", {"plan": self.passed(), "ui_basis": self.passed(no_ui_reason="x")},
                               name="plan.json")
        err = self.fails("gate", "advance", "r1", "--phase", "planned",
                         "--evidence", str(f_plan), "--by", "dev", error="gate")
        self.assertIn(missing_cands["alias"], err["message"])

        dev_adopt = self.data_cli(
            "add", "decision", "--title", "Adopt memory-lru behind CachePort",
            "--status", "decided", "--stage", "dev", "--set", "type=technical",
            "--set", 'repos=["web-app:feature/filter-demo"]',
        )["record"]
        self.data_cli("link", dev_adopt["alias"], "applies_to", it["alias"])
        self.data_cli("link", dev_adopt["alias"], "promotes", missing_cands["alias"])
        self.ok("gate", "advance", "r1", "--phase", "planned",
                "--evidence", str(f_plan), "--by", "dev")
        # Original prototype technical decision stayed untouched at stage=prototype, status=proposed.
        orig = self.data_cli("get", missing_cands["alias"])
        self.assertEqual(orig["data"]["stage"], "prototype")
        self.assertEqual(orig["data"]["status"], "proposed")

    def test_advance_records_phase_and_status(self):
        a = self.add("g1", "page", "chat", "--type", "bug")
        self.ok("work-item", "decide", a["alias"], "--decision", "accept", "--priority", "P1", "--repro", "t.py",
                "--by", "alice")
        self.ok("work-item", "start", a["alias"], "--key", "r1", "--by", "alice")
        f = self.evidence("prepared", {"readiness": self.passed()})
        out = self.ok("gate", "advance", "r1", "--phase", "prepared", "--evidence", str(f), "--by", "agent")
        self.assertEqual((out["phase"], out["status"]), ("prepared", "in_progress"))
        self.assertEqual(self.data_cli("get", "r1")["data"]["phase_history"][0]["evidence"],
                         "local/requirements/r1/gate-evidence.json")
        other = self.evidence("planned", {"plan": self.passed(), "ui_basis": self.passed(no_ui_reason="x")})
        body = json.loads(other.read_text())
        body["requirement_id"] = "someone-else"
        write_json(other, body)
        self.assertIn("not r1 (", self.fails("gate", "advance", "r1", "--phase", "planned", "--evidence",
                                            str(other), "--by", "agent", error="invalid")["message"])
        f2 = self.evidence("verified", {"readiness": self.passed()})
        self.assertIn("one at a time", self.fails("gate", "advance", "r1", "--phase", "verified", "--evidence",
                                                  str(f2), "--by", "agent", error="state")["message"])
        # The iteration's work_type makes the bug gates apply even if the file has no kind.
        plan = {"plan": self.passed(), "ui_basis": self.passed(no_ui_reason="x")}
        f = self.evidence("planned", plan)
        self.fails("gate", "advance", "r1", "--phase", "planned", "--evidence", str(f), "--by", "agent", error="gate")
        plan.update(root_cause=self.passed(), fix_decision=self.passed(choice="A", candidates=[
            {"name": "A", "result": "repro green"}, {"name": "B", "result": "repro still red"}]))
        f = self.evidence("planned", plan)
        # Outside the prototype flow a proposed technical decision does not block the plan.
        self.data_cli("init")
        tech = self.data_cli("add", "decision", "--title", "Index the table", "--set", "type=technical")["record"]
        self.data_cli("link", tech["alias"], "applies_to", "r1")
        self.ok("gate", "advance", "r1", "--phase", "planned", "--evidence", str(f), "--by", "agent")
        self.ok("gate", "advance", "r1", "--phase", "implementing", "--evidence", str(f), "--by", "agent")
        run = self.green_run()
        v = {**plan, "tests": self.passed(runs=[run]), "review": self.passed(),
             "render": self.passed(no_ui_reason="x"), "regression_test": self.passed(runs=[run])}
        f = self.evidence("verified", v)
        out = self.ok("gate", "advance", "r1", "--phase", "verified", "--evidence", str(f), "--by", "agent")
        self.assertEqual((out["status"], out["verifying_stage"]), ("verifying", "testing"))
        self.fails("gate", "advance", "r1", "--phase", "implementing", "--by", "agent", error="usage")
        out = self.ok("gate", "advance", "r1", "--phase", "implementing", "--rework-reason", "review found a bug",
                      "--by", "agent")
        self.assertEqual(out["status"], "in_progress")
        d = self.data_cli("get", "r1")["data"]
        self.assertEqual([h["phase"] for h in d["phase_history"]],
                         ["prepared", "planned", "implementing", "verified", "implementing"])
        self.assertEqual(d["phase_history"][-1]["rework_reason"], "review found a bug")


class DataTests(DeliveryTestCase):
    def test_data_passthrough_and_tasks(self):
        self.ok("data", "init")
        it = self.ok("data", "add", "work_item", "--title", "req", "--set", "legacy=[\"REQ-1\"]")["record"]
        self.ok("data", "add", "work_item", "--type", "task", "--title", "api", "--parent", it["id"], "--status", "ready")
        self.ok("data", "add", "work_item", "--type", "task", "--title", "ui", "--parent", it["id"])
        other = self.ok("data", "add", "work_item", "--title", "other")["record"]
        self.ok("data", "add", "work_item", "--type", "task", "--title", "elsewhere", "--parent", other["id"])
        out = self.ok("tasks", "REQ-1")
        self.assertEqual(out["work_item"]["id"], it["id"])
        self.assertEqual(sorted(t["data"]["title"] for t in out["tasks"]), ["api", "ui"])
        self.assertEqual(self.ok("--db", self.env["LOOME_DATA_DB"], "data", "get", "REQ-1")["id"], it["id"])
        # The passthrough keeps the data CLI's exit codes.
        rc, env = self.run_cli("data", "update", "REQ-1", "--expect-rev", "9", "--set", "x=1")
        self.assertEqual((rc, env["error"]["code"]), (3, "conflict"))
        self.ok("data", "update", "REQ-1", "--expect-rev", "1", "--set", "x=1")
        self.assertEqual([v["rev"] for v in self.ok("data", "history", "REQ-1")], [1, 2])
        dec = self.ok("data", "add", "decision", "--title", "use cache",
                      "--set", "scopes=[\"web:src/cache/*\"]")["record"]
        self.ok("data", "link", dec["id"], "applies_to", "REQ-1")
        self.assertEqual([d["id"] for d in self.ok("data", "q", "--kind", "decision", "--path", "web:src/cache/a.py")],
                         [dec["id"]])
        self.assertEqual([d["id"] for d in self.ok("data", "q", "--kind", "decision", "--linked", "REQ-1")], [dec["id"]])


class DecisionRecheckTests(DeliveryTestCase):
    """`delivery.py decisions`: the mechanical half of review check DV-11."""

    def decision(self, title, *extra):
        return self.ok("data", "add", "decision", "--title", title, *extra)["record"]

    def test_flags_replaced_revised_undecided_and_conflicting(self):
        self.ok("data", "init")
        self.ok("data", "add", "work_item", "--title", "req", "--set", "legacy=[\"REQ-9\"]")
        q = "question=who sees unassigned leads"
        old = self.decision("old rule", "--status", "decided", "--set", q, "--set", "decision=every campus")
        new = self.decision("new rule", "--status", "decided", "--set", q, "--set", "decision=head office only")
        narrowed = self.decision("teachers claim", "--status", "decided")
        reviser = self.decision("no claiming in app", "--status", "decided")
        open_q = self.decision("open question")
        same_q = self.decision("other answer", "--status", "decided", "--set", q, "--set", "decision=nobody")
        a = self.decision("cache on", "--status", "decided", "--set", "scopes=[\"web:src/cache/*\"]")
        b = self.decision("cache off", "--status", "decided")
        self.ok("data", "link", new["id"], "supersedes", old["id"])
        self.ok("data", "link", reviser["id"], "revises", narrowed["id"])
        self.ok("data", "link", a["id"], "conflicts_with", b["id"])
        self.ok("data", "link", b["id"], "conflicts_with", a["id"])  # both ways: still one conflict
        blank = self.decision("no answer text", "--status", "decided", "--set", q)
        for d in (old, new, narrowed, open_q, same_q, b, blank):
            self.ok("data", "link", d["id"], "applies_to", "REQ-9")

        out = self.ok("decisions", "REQ-9", "--path", "web:src/cache/a.py")
        kinds = {(f["kind"], f["decision"]) for f in out["findings"]}
        self.assertEqual(kinds, {("superseded", old["alias"]), ("revised", narrowed["alias"]),
                                 ("not_decided", open_q["alias"])})
        conflicts = sorted((c["kind"], sorted(c["decisions"])) for c in out["conflicts"])
        self.assertEqual(conflicts, [("linked", sorted([a["alias"], b["alias"]])),
                                     ("same_question", sorted([new["alias"], same_q["alias"]]))])
        via = {d["alias"]: d["via"] for d in out["decisions"]}
        self.assertEqual(via[a["alias"]], ["path web:src/cache/a.py"])
        self.assertNotIn(reviser["alias"], via)  # not linked and no scope: not pulled in
        self.assertFalse(out["clean"])

    def test_clean_when_nothing_to_flag(self):
        self.ok("data", "init")
        it = self.ok("data", "add", "work_item", "--title", "req")["record"]
        d = self.decision("one rule", "--status", "decided")
        self.ok("data", "link", d["id"], "applies_to", it["id"])
        out = self.ok("decisions", it["alias"])
        self.assertTrue(out["clean"])
        self.assertEqual([x["alias"] for x in out["decisions"]], [d["alias"]])
        self.fails("decisions", d["alias"], error="usage")
        self.fails("decisions", it["alias"], "--path", "no-colon", error="usage")

    def test_review_documents_carry_the_check(self):
        review = REPO / "core" / "skills" / "reviewing-changes" / "references"
        dim = (review / "dimensions" / "verification.md").read_text(encoding="utf-8")
        self.assertIn("| DV-11 |", dim)
        self.assertIn("delivery.py decisions <iteration> --path <repo>:<path>", dim)
        self.assertIn("recorded decisions", (review / "review-process.md").read_text(encoding="utf-8"))
        stages = (REPO / "core" / "delivery-workflow" / "docs" / "stages.md").read_text(encoding="utf-8")
        self.assertIn("delivery.py decisions", stages)


class UserNumberTests(DeliveryTestCase):
    def test_iterations_tasks_and_the_decision_recheck_use_the_users_numbers(self):
        self.ok("data", "init")
        it = self.ok("data", "add", "work_item", "--title", "req", "--set", 'legacy=["9.9.9","9.9.9-name"]')["record"]
        self.ok("data", "add", "work_item", "--type", "task", "--title", "t", "--parent", it["id"], "--set", 'legacy=["9.9.9/T-01"]')
        dec = self.ok("data", "add", "decision", "--title", "d", "--set", 'legacy=["9.9.9/D-7"]')["record"]
        self.ok("data", "link", dec["id"], "applies_to", it["id"])
        out = self.ok("tasks", "9.9.9")
        self.assertEqual((list(out["work_item"])[0], out["work_item"]["number"]), ("number", "9.9.9"))
        self.assertEqual(list(out["tasks"][0])[:3], ["number", "full_number", "alias"])
        check = self.ok("decisions", "9.9.9")
        self.assertEqual(list(check["decisions"][0])[:3], ["number", "full_number", "alias"])
        self.assertEqual([f["decision"] for f in check["findings"]], ["9.9.9/D-7"])  # still proposed
        status = self.ok("test", "status", "9.9.9")
        self.assertEqual([n.get("number") for n in status["item_names"]], ["9.9.9", "T-01"])
        self.assertEqual(list(status["item_names"][0])[:2], ["number", "alias"])

    def test_test_outputs_map_every_alias_to_the_users_number(self):
        self.ok("data", "init")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True, capture_output=True)
        it = self.ok("data", "add", "work_item", "--title", "req", "--set", 'legacy=["9.9.9"]')["record"]
        task = self.ok("data", "add", "work_item", "--type", "task", "--title", "t", "--parent", it["id"],
                       "--set", 'legacy=["9.9.9/T-01"]')["record"]
        config = self.tmp / "tests-config.json"
        write_json(config, {"project": "demo", "delivery": {"tests": {"app": {
            "files": ["tests/test_*.py"], "commands": {"full": "true", "files": "true {files}"}}}}})
        run = lambda *args: self.run_cli("--config", str(config), "test", *args)
        wanted = [("9.9.9", it["alias"]), ("T-01", task["alias"])]
        names = lambda rows: [(r["number"], r["alias"]) for r in rows]
        code, env = run("select", "--repo", "app", "--root", str(self.repo), "--item", "9.9.9")
        self.assertEqual((code != 0, env["error"]["code"]), (True, "empty_selection"), env)
        self.assertEqual(names(env["error"]["item_names"]), wanted)
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_a.py").write_text(f"# [{task['alias']}]\n")
        code, env = run("run", "--repo", "app", "--root", str(self.repo), "--item", "9.9.9")
        self.assertEqual(code, 0, env)
        self.assertEqual(names(env["data"]["selection"]["item_names"]), wanted)
        self.assertEqual(names(env["data"]["item_names"]), wanted[:1])  # the verified item
        code, env = run("record", "--repo", "app", "--for", "9.9.9/T-01", "--command", "ci",
                        "--outcome", "passed", "--total", "1")
        self.assertEqual(code, 0, env)
        self.assertEqual(names(env["data"]["item_names"]), wanted[1:])
        self.assertEqual(env["data"]["verifies"], [task["alias"]])  # stored tokens unchanged

    def test_errors_name_records_by_the_users_number(self):
        self.ok("data", "init")
        raw = {"title": "old", "project": "demo", "source": "chat", "ref": "m1", "status": "declined",
               "legacy": ["IN-20261128-001"]}
        self.data_cli("add", "work_item", "--data", "-", stdin=json.dumps(raw))
        self.ok("data", "add", "work_item", "--title", "req", "--set", 'legacy=["9.9.9"]', "--set", "status=cancelled")
        for args, start in ((("work-item", "start", "IN-20261128-001", "--by", "a", "--key", "K"), "IN-20261128-001 is "),
                            (("gate", "advance", "9.9.9", "--phase", "implementing", "--by", "a"), "9.9.9 is cancelled")):
            code, env = self.run_cli(*args)
            self.assertNotEqual(code, 0)
            self.assertTrue(env["error"]["message"].startswith(start), env["error"]["message"])


class PureAndConfigTests(DeliveryTestCase):
    def test_pure_helper_through_cli(self):
        out = self.ok("allocate", stdin=json.dumps({"daily_budget": "1", "requirement_weights": {"a": "3", "b": "1"}}))
        self.assertEqual(out["allocations"], {"a": "0.75", "b": "0.25"})
        self.fails("allocate", "--payload", "{}", error="invalid")

    def test_config_resolution(self):
        conf = self.ok("config")
        self.assertEqual(conf["project"], "demo")
        self.assertEqual(Path(conf["paths"]["intake_rules"]), self.repo / "project" / "delivery" / "intake-rules.json")
        sub = self.repo / "deep" / "dir"
        sub.mkdir(parents=True)
        self.assertEqual(self.ok("config", cwd=sub)["project"], "demo")
        other = self.tmp / "other.json"
        write_json(other, {"delivery": {"project": "elsewhere"}})
        self.env["LOOME_PROJECT_CONFIG"] = str(other)
        self.assertEqual(self.ok("config")["project"], "elsewhere")
        write_json(other, {"delivery": []})
        self.fails("config", error="invalid")

    def test_installed_copy_runs_and_skills_link(self):
        proc = subprocess.run([sys.executable, "-B", str(REPO / "install" / "loome.py"), "install", "--repo",
                               str(self.repo)], env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for skill in ("triaging-intake", "requirements-management", "development-workflow"):
            link = self.repo / ".claude" / "skills" / skill
            self.assertTrue(link.is_symlink(), skill)
            self.assertTrue((link / "SKILL.md").is_file(), skill)
            self.assertIn("loome-kind: loome", (link / "SKILL.md").read_text())
        installed = self.repo / ".loome" / "core" / "delivery-workflow" / "delivery.py"
        self.env.pop("LOOME_DATA_CLI")  # the installed copy must find its own store
        conf = self.ok("config", script=installed)
        self.assertEqual(conf["project"], "demo")
        self.assertEqual(Path(conf["data_cli"]), self.repo / ".loome" / "core" / "store" / "loome_data.py")
        self.ok("work-item", "add", "--source", "tapd", "--ref", "bug:1", "--title", "via install", script=installed)


class PreReleaseGatesTests(DeliveryTestCase):
    """[IN-4ad0a35f] Pre-release hard (`blocks_release`) and soft (`warns_release`) intake gates."""

    def run_cli_full(self, *args, cwd=None):
        proc = subprocess.run([sys.executable, "-B", str(DELIVERY), *args], cwd=cwd or self.repo,
                              env=self.env, capture_output=True, text=True)
        env = json.loads(proc.stdout.strip().splitlines()[-1])
        return proc.returncode, env, proc.stderr

    def make_iteration(self, key="1.1.2", title="Release 1.1.2", phase="selected", status="ready"):
        self.data_cli("init")
        return self.data_cli(
            "add", "work_item", "--title", title, "--status", status,
            "--set", f"phase={phase}", "--set", f"legacy={json.dumps([key])}", "--set", "project=demo",
        )["record"]

    def make_merged_evidence(self, key, phase, *, merge_commit, run_alias, name="gate-evidence.json"):
        passed = lambda **kw: {"status": "passed", "evidence": "verified", **kw}
        items = {
            "tests": passed(runs=[run_alias]),
            "review": passed(),
            "specs": passed(),
            "render": passed(no_ui_reason="backend only"),
            "design_check": passed(no_ui_reason="backend only"),
            "proposals": passed(no_ui_reason="backend only"),
            "test_deploy": passed(),
            "human_acceptance": passed(person="alice", confirmed_at="2026-12-20T10:00:00Z"),
            "merge": passed(commit=merge_commit, target="main"),
            "production": passed(),
            "documents_delivered": passed(),
            "requirements_synced": passed(),
        }
        body = {"requirement_id": key, "phase": phase, "branches": ["main"], "evidence": items}
        path = self.repo / "local" / "requirements" / key / name
        write_json(path, body)
        return path

    def test_add_explicit_hard_and_soft_and_validation(self):
        """[IN-4ad0a35f] Explicit --blocks-release, --warns-release, --pre-release-mode hard/soft, validation & privacy."""
        it = self.make_iteration("1.1.2")
        dec = self.data_cli("add", "decision", "--title", "D-1", "--status", "decided", "--project", "demo")["record"]

        # Validation failures do not create intake records.
        self.fails("work-item", "add", "--source", "manual", "--ref", "bad-target", "--title", "bad",
                   "--blocks-release", dec["alias"], error="usage")
        self.fails("work-item", "add", "--source", "manual", "--ref", "bad-both", "--title", "bad",
                   "--blocks-release", "1.1.2", "--warns-release", "1.1.2", error="usage")
        self.fails("work-item", "add", "--source", "manual", "--ref", "bad-mode", "--title", "bad",
                   "--pre-release-mode", "hard", error="usage")
        self.assertEqual([i["id"] for i in self.ok("work-item", "list")], [it["id"]])

        # Explicit hard & soft flags confirm immediately with zero confirmation warnings.
        rc, env, _ = self.run_cli_full(
            "work-item", "add", "--source", "manual", "--ref", "h1", "--title", "Run DDL migration",
            "--priority", "P1", "--blocks-release", "1.1.2",
        )
        self.assertEqual(rc, 0, env)
        self.assertEqual(env["warnings"], [])
        self.assertEqual([r["id"] for r in env["data"]["blocks_release"]], [it["id"]])
        self.assertNotIn("pre_release_confirm", env["data"])
        shown_h = self.ok("work-item", "show", env["data"]["alias"])
        self.assertEqual(shown_h["pre_release_mode_source"], "explicit")
        self.assertIs(shown_h["pre_release_mode_confirmed"], True)
        self.assertEqual([r["id"] for r in shown_h["blocks_release"]], [it["id"]])

        rc, env_s, _ = self.run_cli_full(
            "work-item", "add", "--source", "manual", "--ref", "s1", "--title", "Build CLS dashboard",
            "--priority", "P2", "--warns-release", "1.1.2",
        )
        self.assertEqual(rc, 0, env_s)
        self.assertEqual(env_s["warnings"], [])
        self.assertEqual([r["id"] for r in env_s["data"]["warns_release"]], [it["id"]])

        # --pre-release with explicit hard/soft mode confirms immediately.
        ex_h = self.add("h2", "Check submodule gitignore", "manual", "--pre-release", "1.1.2",
                        "--pre-release-mode", "hard")
        ex_s = self.add("s2", "Update release notes", "manual", "--pre-release", "1.1.2",
                        "--pre-release-mode", "soft")
        self.assertEqual([r["id"] for r in ex_h["blocks_release"]], [it["id"]])
        self.assertEqual([r["id"] for r in ex_s["warns_release"]], [it["id"]])
        self.assertNotIn("pre_release_confirm", ex_h)
        self.assertNotIn("pre_release_confirm", ex_s)

        # Privacy boundary: project export never leaks blocks_release/warns_release links.
        proj_export = self.tmp / "proj.jsonl"
        user_export = self.tmp / "user.jsonl"
        self.data_cli("export", "--project", "demo", "--out", str(proj_export))
        self.data_cli("export", "--user", "--out", str(user_export))
        proj_text = proj_export.read_text(encoding="utf-8")
        user_text = user_export.read_text(encoding="utf-8")
        self.assertNotIn("blocks_release", proj_text)
        self.assertNotIn("warns_release", proj_text)
        self.assertIn("blocks_release", user_text)
        self.assertIn("warns_release", user_text)

    def test_conditional_and_pure_pre_release_isolation_across_cli_views(self):
        """[D-ca425b67 / D-ef6c5ebd / WI-be931d7d] Isolate trigger/triggers/revisit_at/blocked_by and pure pre_release
        (without text trigger) from default list, --view triage, --view decide, --view prep, and --ready."""
        it = self.make_iteration("1.1.2")
        plain = self.add("iso-plain", "Plain actionable triage item", "manual")
        # Pure hard & soft pre-release items WITHOUT any text --trigger
        pure_hard = self.add("iso-hard", "Pure hard pre-release gate", "manual",
                             "--priority", "P1", "--blocks-release", "1.1.2")
        pure_soft = self.add("iso-soft", "Pure soft pre-release gate", "manual",
                             "--priority", "P2", "--warns-release", "1.1.2")
        # Text trigger on intake
        triggered = self.add("iso-trig", "Triggered item", "manual", "--trigger", "after deploy")
        # Dependency blocked item
        blocked = self.add("iso-blk", "Blocked by open epic", "manual", "--depends-on", it["alias"])
        # Deferred (future) vs overdue deferred
        deferred = self.add("iso-def", "Deferred future", "manual")
        self.ok("work-item", "decide", deferred["alias"], "--decision", "defer", "--by", "alice",
                "--reason", "later", "--revisit-at", "2099-01-01")
        overdue = self.add("iso-due", "Overdue deferred", "manual")
        self.ok("work-item", "decide", overdue["alias"], "--decision", "defer", "--by", "alice",
                "--reason", "revisit now", "--revisit-at", "2020-01-01")

        # 1. Default `work-item list` excludes all gated/deferred items; keeps plain, it (ready), and overdue.
        default_ids = {r["id"] for r in self.ok("work-item", "list")}
        self.assertTrue({plain["id"], it["id"], overdue["id"]}.issubset(default_ids))
        for hidden in (pure_hard, pure_soft, triggered, blocked, deferred):
            self.assertNotIn(hidden["id"], default_ids, f"default list leaked {hidden['alias']}")

        # 2. `--include-future` returns all open items and marks gated ones with gated + gating_reasons.
        all_open = {r["id"]: r for r in self.ok("work-item", "list", "--include-future")}
        for item in (plain, pure_hard, pure_soft, triggered, blocked, deferred, overdue):
            self.assertIn(item["id"], all_open)
        self.assertTrue(all_open[pure_hard["id"]].get("gated"))
        self.assertIn("pre_release", all_open[pure_hard["id"]].get("gating_reasons", []))
        self.assertTrue(all_open[pure_soft["id"]].get("gated"))
        self.assertIn("pre_release", all_open[pure_soft["id"]].get("gating_reasons", []))
        self.assertIs(all_open[plain["id"]].get("gated"), False)

        # `--bucket work` keeps default isolation identical to omitted `--bucket`.
        bucket_work_ids = {r["id"] for r in self.ok("work-item", "list", "--bucket", "work")}
        self.assertEqual(bucket_work_ids, default_ids)

        # 3. `--view triage` includes ONLY plain + overdue; excludes pure pre_release, triggered, blocked, deferred.
        triage_ids = {r["id"] for r in self.ok("work-item", "list", "--view", "triage")}
        self.assertEqual(triage_ids, {plain["id"], overdue["id"]})

        # 4. `--view future` and `--view snoozed` capture pure pre_release + triggered + blocked + deferred.
        future_ids = {r["id"] for r in self.ok("work-item", "list", "--view", "future")}
        snoozed_ids = {r["id"] for r in self.ok("work-item", "list", "--view", "snoozed")}
        for gated_item in (pure_hard, pure_soft, triggered, blocked, deferred):
            self.assertIn(gated_item["id"], future_ids)
            self.assertIn(gated_item["id"], snoozed_ids)
        self.assertNotIn(plain["id"], future_ids)
        self.assertNotIn(overdue["id"], future_ids)

        # 5. `--view prep` excludes pure pre_release, triggered, blocked; keeps plain.
        prep_ids = {r["id"] for r in self.ok("work-item", "list", "--view", "prep")}
        self.assertIn(plain["id"], prep_ids)
        for hidden in (pure_hard, pure_soft, triggered, blocked):
            self.assertNotIn(hidden["id"], prep_ids)

        # 6. `--view decide` excludes items that later receive a pure pre_release link even if freshly prepped.
        prep_file = self.tmp / "prep_plain.json"
        write_json(prep_file, {"type": "digest_only", "summary": "ready for decision",
                               "digest": {"decision": "accept", "priority": "P2"}})
        self.ok("work-item", "prep-record", plain["alias"], "--data", f"@{prep_file}", "--by", "agent")
        self.assertIn(plain["id"], {r["id"] for r in self.ok("work-item", "list", "--view", "decide")})
        self.ok("work-item", "link", plain["alias"], "warns_release", "1.1.2")
        self.assertNotIn(plain["id"], {r["id"] for r in self.ok("work-item", "list", "--view", "decide")})
        self.assertIn(plain["id"], {r["id"] for r in self.ok("work-item", "list", "--view", "future")})

        # 7. `--source manual` still isolates gated/deferred items; `--ready`, `next`, and `show` exclude link-only pre_release.
        src_ids = {r["id"] for r in self.ok("work-item", "list", "--source", "manual")}
        for hidden in (pure_hard, pure_soft, triggered, blocked, deferred, plain):
            self.assertNotIn(hidden["id"], src_ids)
        self.assertIn(overdue["id"], src_ids)

        ready_pre = self.add("iso-rpre", "Ready auto-start with pure pre_release", "manual")
        self.ok("work-item", "decide", ready_pre["alias"], "--decision", "accept",
                "--priority", "P0", "--auto-start", "--by", "alice")
        self.data_cli("link", ready_pre["id"], "warns_release", it["id"])  # link-only, no pre_release_modes
        self.assertNotIn(ready_pre["id"], {r["id"] for r in self.ok("work-item", "list", "--ready")})
        self.assertIsNone(self.ok("work-item", "next"))
        shown_rp = self.ok("work-item", "show", ready_pre["alias"])
        self.assertIs(shown_rp["ready"], False)
        self.assertIs(shown_rp["gated"], True)
        self.assertIn("pre_release", shown_rp["gating_reasons"])

        # 8. Closing the pre-release target (`done`) automatically clears the pre_release gate on leftover reminders!
        self.ok("work-item", "complete", it["alias"], "--by", "alice", "--result", "released 1.1.2")
        shown_after = self.ok("work-item", "show", ready_pre["alias"])
        self.assertIs(shown_after["ready"], True)
        self.assertIs(shown_after["gated"], False)
        self.assertEqual(self.ok("work-item", "next")["id"], ready_pre["id"])
        self.assertIn(plain["id"], {r["id"] for r in self.ok("work-item", "list", "--view", "triage")})
        # landscape snapshot / brief() must emit explicit gated=False even when pre_release_mode_source remains.
        all_after = {r["id"]: r for r in self.ok("work-item", "list", "--include-future")}
        self.assertIs(all_after[pure_hard["id"]].get("gated"), False)
        self.assertEqual(all_after[pure_hard["id"]].get("pre_release_mode_source"), "explicit")
        self.env["LOOME_STATE_ROOT"] = str(self.tmp / "state")
        land = self.ok("status", "--full")
        land_by_id = {r["id"]: r for r in land["work_items"]["open"]}
        self.assertIs(land_by_id[pure_hard["id"]].get("gated"), False)
        self.assertEqual(land_by_id[pure_hard["id"]].get("pre_release_mode_source"), "explicit")

    def test_status_queue_counts_split_actionable_vs_waiting_conditions(self):
        """[D-ca425b67 / WI-1d7e71ca] delivery.py status reports queue_counts separating actionable_intake,
        waiting_conditions (trigger/depends_on/pre_release), and deferred."""
        it = self.make_iteration("1.2.0")
        self.add("qc-plain", "Actionable intake item", "manual")
        self.add("qc-trig", "Waiting on trigger", "manual", "--trigger", "after deploy")
        self.add("qc-dep", "Blocked on open item", "manual", "--depends-on", it["alias"])
        self.add("qc-pre", "Pre-release gate", "manual", "--blocks-release", "1.2.0")
        deferred = self.add("qc-def", "Deferred future", "manual")
        self.ok("work-item", "decide", deferred["alias"], "--decision", "defer", "--by", "alice",
                "--reason", "later", "--revisit-at", "2099-01-01")
        deferred_plain = self.add("qc-def-plain", "Deferred without revisit date", "manual")
        self.ok("work-item", "decide", deferred_plain["alias"], "--decision", "defer", "--by", "alice",
                "--reason", "parked")
        overdue = self.add("qc-due", "Overdue deferred", "manual")
        self.ok("work-item", "decide", overdue["alias"], "--decision", "defer", "--by", "alice",
                "--reason", "revisit now", "--revisit-at", "2020-01-01")
        # Non-OPEN_STATES (in_progress) with gating & non-default bucket (suggestion) must NOT be counted.
        active_gated = self.add("qc-active-gated", "Active gated item", "manual", "--blocks-release", "1.2.0")
        self.ok("work-item", "decide", active_gated["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        self.data_cli("update", active_gated["alias"], "--set", "status=in_progress")
        self.ok("work-item", "add", "--source", "manual", "--ref", "qc-sug", "--title", "Suggestion item",
                "--bucket", "suggestion")
        self.env["LOOME_STATE_ROOT"] = str(self.tmp / "state")
        land = self.ok("status", "--full")
        qc = land["work_items"]["queue_counts"]
        self.assertEqual(qc["actionable_intake"], 2)  # qc-plain + qc-due
        self.assertEqual(qc["waiting_conditions"], 4)  # qc-trig + qc-dep + qc-pre + qc-def (future revisit_at)
        self.assertEqual(qc["deferred"], 1)  # qc-def-plain

    def test_triage_and_status_exclude_agent_auto_handled_bugs_but_surface_failures_and_questions(self):
        """[WI-4ebe1669 / D-be0a6300] rule_match.auto_start bugs awaiting agent prep/repro stay out of
        --view triage and actionable_intake, remain visible in work-item list, and re-surface whenever
        repro fails/blocks, autopilot is off/unresolvable, prep has owner questions, or failure is escalated."""
        import datetime as dt
        from types import SimpleNamespace
        rules_path = self.repo / "project" / "delivery" / "intake-rules.json"
        rules_path.write_text(json.dumps({
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "trusted_requesters": ["carol"],
            "rules": [
                {"id": "trusted-requesters-any", "when": {"requester": ["$trusted_requesters"]},
                 "then": {"decision": "accept", "priority": "P2", "auto_start": True}},
            ],
        }), encoding="utf-8")
        sr = self.tmp / "state"
        (sr / "config").mkdir(parents=True, exist_ok=True)
        (sr / "autopilot").mkdir(parents=True, exist_ok=True)
        (sr / "config" / "autopilot.json").write_text(json.dumps({"enabled": True, "slots": {"background": 2}}), encoding="utf-8")
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (sr / "autopilot" / "last_tick.json").write_text(json.dumps({"at": now_iso, "enabled": True}), encoding="utf-8")
        self.env["LOOME_STATE_ROOT"] = str(sr)

        plain = self.add("tri-plain", "Untrusted requester feature", "gitlab", "--requester", "stranger")
        auto_bug = self.add("tri-auto-bug", "Trusted requester 0-repo bug", "gitlab",
                            "--requester", "carol", "--type", "bug")
        gated_auto_bug = self.add("tri-gated-auto", "Gated auto-start bug", "gitlab",
                                  "--requester", "carol", "--type", "bug", "--trigger", "after deploy")
        # 1. Auto-handled bug is NOT in --view triage or actionable_intake, IS in auto_processing & default list.
        #    Gated auto-start bug is gated (waiting_conditions), NOT agent_auto_handled.
        triage_ids = {r["id"] for r in self.ok("work-item", "list", "--view", "triage")}
        self.assertIn(plain["id"], triage_ids)
        self.assertNotIn(auto_bug["id"], triage_ids)
        self.assertNotIn(gated_auto_bug["id"], triage_ids)
        all_ids = {r["id"] for r in self.ok("work-item", "list")}
        self.assertIn(auto_bug["id"], all_ids)
        shown = self.ok("work-item", "show", auto_bug["alias"])
        self.assertIs(shown.get("agent_auto_handled"), True)
        shown_gated = self.ok("work-item", "show", gated_auto_bug["alias"])
        self.assertIs(shown_gated.get("gated"), True)
        self.assertIs(shown_gated.get("agent_auto_handled"), False)
        land = self.ok("status", "--full")
        self.assertEqual(land["work_items"]["queue_counts"]["actionable_intake"], 1)
        self.assertEqual(land["work_items"]["queue_counts"]["auto_processing"], 1)
        self.assertEqual(land["work_items"]["queue_counts"]["waiting_conditions"], 1)
        land_by_id = {r["id"]: r for r in land["work_items"]["open"]}
        self.assertIs(land_by_id[auto_bug["id"]].get("agent_auto_handled"), True)
        self.assertIs(land_by_id[gated_auto_bug["id"]].get("agent_auto_handled"), False)

        # 2. If fresh prep produces open owner questions -> surfaces back into triage & actionable_intake;
        #    owner running `--queue-repro` clears the open questions and returns it to agent_auto_handled=True!
        q_bug = self.add("tri-q-bug", "Auto bug with owner question", "gitlab",
                         "--requester", "carol", "--type", "bug")
        prep_json = json.dumps({
            "type": "bug",
            "summary": "Needs clarification on expected label copy",
            "questions": ["Should both views use the same date label?"],
        })
        self.ok("work-item", "prep-record", q_bug["alias"], "--data", prep_json, "--by", "autopilot:prep")
        triage_q = {r["id"] for r in self.ok("work-item", "list", "--view", "triage")}
        self.assertIn(q_bug["id"], triage_q)
        self.assertIs(self.ok("work-item", "show", q_bug["alias"]).get("agent_auto_handled"), False)
        self.ok("work-item", "decide", q_bug["alias"], "--decision", "accept", "--priority", "P2",
                "--queue-repro", "--auto-start", "--reason", "Use unified label", "--by", "alice")
        self.assertNotIn(q_bug["id"], {r["id"] for r in self.ok("work-item", "list", "--view", "triage")})
        self.assertIs(self.ok("work-item", "show", q_bug["alias"]).get("agent_auto_handled"), True)

        # 3. If repro fails/blocks (repro_attempt recorded) -> surfaces back into triage!
        blk_bug = self.add("tri-blk-bug", "Auto bug blocked in repro", "gitlab",
                           "--requester", "carol", "--type", "bug")
        if str(DELIVERY.parent) not in sys.path:
            sys.path.insert(0, str(DELIVERY.parent))
        import delivery
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.repo / ".loome" / "config" / "project.json"),
                                                         db=self.env["LOOME_DATA_DB"]))
        hooks["intake_repro"](blk_bug["id"], {
            "outcome": "blocked", "run_id": "run-blk-1", "needs": "staging login credentials",
            "evidence": "cannot log into staging",
        })
        triage_blk = {r["id"] for r in self.ok("work-item", "list", "--view", "triage")}
        self.assertIn(blk_bug["id"], triage_blk)
        self.assertIs(self.ok("work-item", "show", blk_bug["alias"]).get("agent_auto_handled"), False)

        # 4. If repo is unresolvable -> surfaces back into triage & default list emits agent_auto_handled=False!
        bad_repo_bug = self.add("tri-bad-repo", "Auto bug with missing repo", "gitlab",
                                "--requester", "carol", "--type", "bug", "--repo", "no-such-repo-xyz")
        triage_bad = {r["id"] for r in self.ok("work-item", "list", "--view", "triage")}
        self.assertIn(bad_repo_bug["id"], triage_bad)
        self.assertIs(self.ok("work-item", "show", bad_repo_bug["alias"]).get("agent_auto_handled"), False)
        list_bad = {r["id"]: r for r in self.ok("work-item", "list")}
        self.assertIs(list_bad[bad_repo_bug["id"]].get("agent_auto_handled"), False)
        self.assertIs(list_bad[auto_bug["id"]].get("agent_auto_handled"), True)

        # 5. If failure_triage escalates a prep failure for auto_bug -> surfaces back into triage!
        from core.workflow import failure_triage
        rec = failure_triage.upsert_failure(
            sr, source="prep_failed", primary_id=auto_bug["id"], episode="ep1", code="timeout",
            work_item=auto_bug["id"], run_id="run-prep-1", error_code="timeout", error_detail="timed out",
        )
        failure_triage.update_failure(sr, rec["failure_key"], state="escalated_hitl")
        triage_esc = {r["id"] for r in self.ok("work-item", "list", "--view", "triage")}
        self.assertIn(auto_bug["id"], triage_esc)
        list_esc = {r["id"]: r for r in self.ok("work-item", "list")}
        self.assertIs(list_esc[auto_bug["id"]].get("agent_auto_handled"), False)
        failure_triage.update_failure(sr, rec["failure_key"], state="resolved")
        self.assertNotIn(auto_bug["id"], {r["id"] for r in self.ok("work-item", "list", "--view", "triage")})

        # 6. If autopilot is turned off (autopilot_off) -> auto_bug surfaces back into triage, default list,
        #    and standalone `status` (even without project config)!
        (sr / "config" / "autopilot.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
        triage_off = {r["id"] for r in self.ok("work-item", "list", "--view", "triage")}
        self.assertIn(auto_bug["id"], triage_off)
        self.assertIs(self.ok("work-item", "show", auto_bug["alias"]).get("agent_auto_handled"), False)
        list_off = {r["id"]: r for r in self.ok("work-item", "list")}
        self.assertIs(list_off[auto_bug["id"]].get("agent_auto_handled"), False)
        standalone_dir = self.tmp / "standalone-no-config"
        standalone_dir.mkdir()
        standalone_land = self.ok("status", "--full", cwd=standalone_dir)
        standalone_by_id = {r["id"]: r for r in standalone_land["work_items"]["open"]}
        self.assertIs(standalone_by_id[auto_bug["id"]].get("agent_auto_handled"), False)
        self.assertEqual(standalone_land["work_items"]["queue_counts"]["auto_processing"], 0)

        # Verify prep_pending() emits auto_start and due for ready items so _is_blocking_prep works against real store data.
        r0 = self.add("tri-r0", "0-repo ready auto_start", "manual")
        self.ok("work-item", "decide", r0["alias"], "--decision", "accept", "--priority", "P1",
                "--auto-start", "--due", "2026-12-30", "--by", "alice")
        prep_by_id = {p["id"]: p for p in hooks["intake_prep_pending"]()}
        self.assertIs(prep_by_id[r0["id"]].get("auto_start"), True)
        self.assertTrue(prep_by_id[r0["id"]].get("due"))

    def test_add_auto_mode_classification_and_confirmation(self):
        """[IN-4ad0a35f] --pre-release auto classifies structurally, emits pre_release_confirm + warning, and confirms via link."""
        it = self.make_iteration("1.1.2")

        # P1 -> hard (blocks_release), unconfirmed.
        rc, env_p1, _ = self.run_cli_full(
            "work-item", "add", "--source", "manual", "--ref", "auto-p1", "--title", "Verify prod secret",
            "--priority", "P1", "--pre-release", "1.1.2",
        )
        self.assertEqual(rc, 0, env_p1)
        conf_p1 = env_p1["data"]["pre_release_confirm"]
        self.assertEqual((conf_p1["mode"], conf_p1["rel"], conf_p1["needs_confirmation"]),
                         ("hard", "blocks_release", True))
        self.assertIn("warns_release", conf_p1["how_to_switch"])
        self.assertIn("blocks_release", conf_p1["how_to_confirm"])
        self.assertTrue(any("confirm" in w and "blocks_release" in w for w in env_p1["warnings"]), env_p1["warnings"])
        shown = self.ok("work-item", "show", env_p1["data"]["alias"])
        self.assertEqual(shown["pre_release_mode_source"], "auto")
        self.assertIs(shown["pre_release_mode_confirmed"], False)

        # P2 -> soft (warns_release), unconfirmed.
        rc, env_p2, _ = self.run_cli_full(
            "work-item", "add", "--source", "manual", "--ref", "auto-p2", "--title", "Add monitoring panel",
            "--priority", "P2", "--pre-release", "1.1.2", "--pre-release-mode", "auto",
        )
        self.assertEqual(rc, 0, env_p2)
        conf_p2 = env_p2["data"]["pre_release_confirm"]
        self.assertEqual((conf_p2["mode"], conf_p2["rel"], conf_p2["needs_confirmation"]),
                         ("soft", "warns_release", True))
        self.assertTrue(any("warns_release" in w for w in env_p2["warnings"]))

        # Unprioritized bug -> hard; unprioritized chore -> soft.
        auto_bug = self.add("auto-bug", "Race on release", "manual", "--type", "bug", "--pre-release", "1.1.2")
        auto_chore = self.add("auto-chore", "Clean temp notes", "manual", "--type", "chore", "--pre-release", "1.1.2")
        self.assertEqual(auto_bug["pre_release_confirm"]["mode"], "hard")
        self.assertEqual(auto_chore["pre_release_confirm"]["mode"], "soft")

        # Confirming the same relation via `intake link` flips confirmed -> True without changing edges.
        confirmed = self.ok("work-item", "link", env_p1["data"]["alias"], "blocks_release", it["alias"])
        self.assertIs(confirmed["confirmed"], True)
        self.assertEqual(confirmed["mode"], "hard")
        self.assertNotIn("replaced_rel", confirmed)
        shown_after = self.ok("work-item", "show", env_p1["data"]["alias"])
        self.assertIs(shown_after["pre_release_mode_confirmed"], True)
        self.assertEqual(shown_after["pre_release_mode_source"], "explicit")

    def test_add_trigger_without_pre_release_emits_hint(self):
        """[IN-4ad0a35f] --trigger without a pre-release link emits non-breaking pre_release_hint and warning."""
        self.make_iteration("1.1.2")
        rc, env, _ = self.run_cli_full(
            "work-item", "add", "--source", "manual", "--ref", "tr1", "--title", "Check .gitignore submodule",
            "--priority", "P1", "--trigger", "1.1.2 发版前",
        )
        self.assertEqual(rc, 0, env)
        hint = env["data"]["pre_release_hint"]
        self.assertEqual((hint["suggested_mode"], hint["suggested_rel"]), ("hard", "blocks_release"))
        self.assertEqual(hint["trigger"], "1.1.2 发版前")
        self.assertIn("work-item link", hint["how_to_link"])
        self.assertTrue(any("pre-release" in w for w in env["warnings"]), env["warnings"])

        # With an explicit pre-release link, no hint is emitted.
        rc2, env2, _ = self.run_cli_full(
            "work-item", "add", "--source", "manual", "--ref", "tr2", "--title", "Linked check",
            "--priority", "P1", "--trigger", "1.1.2 发版前", "--blocks-release", "1.1.2",
        )
        self.assertEqual(rc2, 0, env2)
        self.assertNotIn("pre_release_hint", env2["data"])
        self.assertEqual(env2["warnings"], [])

    def test_link_swaps_blocks_and_warns_cleanly_and_prep_apply(self):
        """[IN-4ad0a35f] work-item link swaps blocks_release <-> warns_release cleanly without duplicate edges."""
        it = self.make_iteration("1.1.2")
        item = self.add("sw1", "Confirm privacy notice", "manual", "--priority", "P2", "--pre-release", "1.1.2")
        self.assertEqual([r["id"] for r in item["warns_release"]], [it["id"]])

        # Switch soft -> hard: automatically unlinks warns_release and reports replaced_rel.
        sw = self.ok("work-item", "link", item["alias"], "blocks_release", "1.1.2")
        self.assertEqual((sw["rel"], sw["mode"], sw["replaced_rel"], sw["confirmed"]),
                         ("blocks_release", "hard", "warns_release", True))
        shown = self.ok("work-item", "show", item["alias"])
        self.assertEqual([r["id"] for r in shown["blocks_release"]], [it["id"]])
        self.assertNotIn("warns_release", shown)

        # Switch hard -> soft.
        sw2 = self.ok("work-item", "link", item["alias"], "warns_release", "1.1.2")
        self.assertEqual((sw2["rel"], sw2["mode"], sw2["replaced_rel"], sw2["confirmed"]),
                         ("warns_release", "soft", "blocks_release", True))
        shown2 = self.ok("work-item", "show", item["alias"])
        self.assertEqual([r["id"] for r in shown2["warns_release"]], [it["id"]])
        self.assertNotIn("blocks_release", shown2)

        # Unlink removes the pre-release relation.
        self.assertTrue(self.ok("work-item", "unlink", item["alias"], "warns_release", "1.1.2")["changed"])
        shown3 = self.ok("work-item", "show", item["alias"])
        self.assertNotIn("warns_release", shown3)

        # prep-record / prep-apply supports blocks_release/warns_release and rejects conflicting same target.
        bad_prep = {"type": "digest_only", "summary": "both", "digest": {"blocks_release": ["1.1.2"],
                                                                          "warns_release": ["1.1.2"]}}
        bad_file = self.tmp / "bad-prep.json"
        write_json(bad_file, bad_prep)
        self.fails("work-item", "prep-record", item["alias"], "--data", f"@{bad_file}", "--by", "agent", error="usage")

        good_prep = {"type": "digest_only", "summary": "hard gate", "digest": {"blocks_release": ["1.1.2"]}}
        good_file = self.tmp / "good-prep.json"
        write_json(good_file, good_prep)
        self.ok("work-item", "prep-record", item["alias"], "--data", f"@{good_file}", "--by", "agent")
        applied = self.ok("work-item", "prep-apply", item["alias"], "--by", "alice")
        self.assertIn("link blocks_release 1.1.2", applied["applied"])
        self.assertEqual([r["id"] for r in self.ok("work-item", "show", item["alias"])["blocks_release"]], [it["id"]])

    def test_list_pre_release_and_gate_pre_release(self):
        """[IN-4ad0a35f] intake list --pre-release and gate pre-release inspect hard/soft/open/closed items."""
        self.make_iteration("1.1.2")
        open_hard = self.add("lp-h1", "Open hard migration", "manual", "--priority", "P1", "--blocks-release", "1.1.2")
        done_hard = self.add("lp-h2", "Done hard check", "manual", "--type", "chore", "--blocks-release", "1.1.2")
        self.ok("work-item", "decide", done_hard["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("work-item", "complete", done_hard["alias"], "--by", "alice", "--result", "migrated")
        open_soft = self.add("lp-s1", "Open soft dashboard", "manual", "--priority", "P2", "--pre-release", "1.1.2")
        self.add("lp-other", "Unrelated item", "manual")

        listed = self.ok("work-item", "list", "--pre-release", "1.1.2")
        self.assertEqual([i["alias"] for i in listed], [open_hard["alias"], open_soft["alias"], done_hard["alias"]])
        by_alias = {i["alias"]: i for i in listed}
        self.assertEqual((by_alias[open_hard["alias"]]["mode"], by_alias[open_hard["alias"]]["open"],
                          by_alias[open_hard["alias"]]["confirmed"]), ("hard", True, True))
        self.assertEqual((by_alias[open_soft["alias"]]["mode"], by_alias[open_soft["alias"]]["open"],
                          by_alias[open_soft["alias"]]["confirmed"]), ("soft", True, False))
        self.assertEqual((by_alias[done_hard["alias"]]["mode"], by_alias[done_hard["alias"]]["open"]),
                         ("hard", False))

        inspect = self.ok("gate", "pre-release", "1.1.2")
        self.assertEqual(inspect["summary"], {
            "hard_total": 2, "hard_open": 1, "soft_total": 1, "soft_open": 1,
            "unconfirmed": 1, "release_blocked": True,
            "completion_total": 0, "completion_open": 0, "completion_blocked": False,
        })
        self.assertEqual([i["alias"] for i in inspect["open_hard"]], [open_hard["alias"]])
        self.assertEqual([i["alias"] for i in inspect["open_soft"]], [open_soft["alias"]])
        self.assertEqual([i["alias"] for i in inspect["unconfirmed"]], [open_soft["alias"]])

    def test_gate_check_and_advance_merged_and_released_lifecycle(self):
        """[IN-4ad0a35f] merged warns both hard+soft; released/completed block on open hard & warn on open soft."""
        self.make_iteration("1.1.2", phase="accepted", status="verifying")
        run_alias = self.green_run(branch="main", requirement="1.1.2")
        merge_commit = subprocess.run(
            ["git", "rev-parse", "main"], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True,
        ).stdout.strip()

        hard1 = self.add("gr-h1", "Apply INSTANT DDL migration", "manual", "--priority", "P1",
                         "--trigger", "1.1.2 上线前", "--blocks-release", "1.1.2")
        hard2 = self.add("gr-h2", "Check .gitignore submodule", "manual", "--type", "chore", "--priority", "P1",
                         "--blocks-release", "1.1.2")
        soft1 = self.add("gr-s1", "Configure CLS dashboard", "manual", "--priority", "P2",
                         "--pre-release", "1.1.2")

        ev_merged = self.make_merged_evidence("1.1.2", "merged", merge_commit=merge_commit,
                                              run_alias=run_alias, name="merged.json")
        ev_released = self.make_merged_evidence("1.1.2", "released", merge_commit=merge_commit,
                                                run_alias=run_alias, name="released.json")
        ev_completed = self.make_merged_evidence("1.1.2", "completed", merge_commit=merge_commit,
                                                 run_alias=run_alias, name="completed.json")

        # 1. `merged` does NOT block, but warns loudly about BOTH open hard and open soft + unconfirmed.
        rc, env_mc, stderr_mc = self.run_cli_full("gate", "check", "--evidence", str(ev_merged))
        self.assertEqual(rc, 0, env_mc)
        self.assertIn("PASS merged:", stderr_mc)
        self.assertIn(hard1["alias"], stderr_mc)
        self.assertIn(soft1["alias"], stderr_mc)
        self.assertTrue(any("blocks_release" in w and hard1["alias"] in w for w in env_mc["warnings"]))
        self.assertTrue(any("warns_release" in w and soft1["alias"] in w for w in env_mc["warnings"]))
        self.assertTrue(any("unconfirmed" in w and soft1["alias"] in w for w in env_mc["warnings"]))
        self.assertEqual(len(env_mc["data"]["pre_release"]["open_hard"]), 2)

        rc, env_ma, stderr_ma = self.run_cli_full(
            "gate", "advance", "1.1.2", "--phase", "merged", "--evidence", str(ev_merged), "--by", "agent",
        )
        self.assertEqual(rc, 0, env_ma)
        self.assertEqual(env_ma["data"]["phase"], "merged")
        self.assertIn(hard1["alias"], stderr_ma)
        self.assertTrue(env_ma["warnings"])
        self.assertTrue(env_ma["data"]["notes"])

        # 2. `released` HARD BLOCKS on open blocks_release items (both gate check and gate advance).
        rc, env_rc, stderr_rc = self.run_cli_full("gate", "check", "--evidence", str(ev_released))
        self.assertEqual(rc, 1, env_rc)
        self.assertEqual(env_rc["error"]["code"], "gate")
        self.assertIn("BLOCK released", stderr_rc)
        self.assertNotIn("PASS released", stderr_rc)
        self.assertIn(hard1["alias"], env_rc["error"]["message"])
        self.assertIn("1.1.2 上线前", env_rc["error"]["message"])
        self.assertEqual(len(env_rc["error"]["pre_release"]["open_hard"]), 2)

        rc, env_ra, stderr_ra = self.run_cli_full(
            "gate", "advance", "1.1.2", "--phase", "released", "--evidence", str(ev_released), "--by", "agent",
        )
        self.assertEqual(rc, 1, env_ra)
        self.assertEqual(env_ra["error"]["code"], "gate")
        self.assertIn("BLOCK released", stderr_ra)
        self.assertEqual(self.data_cli("get", "1.1.2")["data"]["phase"], "merged")

        # 3. Complete hard2 -> done, and link hard1 to a work item that is still in_progress -> STILL BLOCKS!
        self.ok("work-item", "decide", hard2["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("work-item", "complete", hard2["alias"], "--by", "alice", "--result", "checked .gitignore")
        self.ok("work-item", "decide", hard1["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        started = self.ok("work-item", "start", hard1["alias"], "--key", "ddl-sub", "--by", "alice")
        self.data_cli("update", started["work_item"]["alias"], "--status", "in_progress")

        rc, env_still, _ = self.run_cli_full("gate", "check", "--evidence", str(ev_released))
        self.assertEqual(rc, 1, env_still)
        self.assertEqual([i["alias"] for i in env_still["error"]["pre_release"]["open_hard"]], [hard1["alias"]])

        # 4. Once hard1's linked work item reaches `released`, `released` gate PASSES while open soft item still WARNS.
        self.data_cli("update", started["work_item"]["alias"], "--status", "released")
        rc, env_pass, stderr_pass = self.run_cli_full(
            "gate", "advance", "1.1.2", "--phase", "released", "--evidence", str(ev_released), "--by", "agent",
        )
        self.assertEqual(rc, 0, env_pass)
        self.assertEqual((env_pass["data"]["phase"], env_pass["data"]["status"]), ("released", "released"))
        self.assertIn(soft1["alias"], stderr_pass)
        self.assertTrue(any("warns_release" in w and soft1["alias"] in w for w in env_pass["warnings"]))
        self.assertEqual(env_pass["data"]["pre_release"]["open_hard"], [])
        self.assertEqual([i["alias"] for i in env_pass["data"]["pre_release"]["open_soft"]], [soft1["alias"]])

        # 5. Adding a new open hard blocker blocks `completed`; declining it unblocks `completed`.
        late_hard = self.add("gr-h3", "Verify prod alert", "manual", "--blocks-release", "1.1.2")
        rc, env_cb, _ = self.run_cli_full(
            "gate", "advance", "1.1.2", "--phase", "completed", "--evidence", str(ev_completed), "--by", "agent",
        )
        self.assertEqual(rc, 1, env_cb)
        self.assertIn(late_hard["alias"], env_cb["error"]["message"])
        self.ok("work-item", "decide", late_hard["alias"], "--decision", "decline", "--reason", "not needed",
                "--by", "alice")
        rc, env_cd, _ = self.run_cli_full(
            "gate", "advance", "1.1.2", "--phase", "completed", "--evidence", str(ev_completed), "--by", "agent",
        )
        self.assertEqual(rc, 0, env_cd)
        self.assertEqual((env_cd["data"]["phase"], env_cd["data"]["status"]), ("completed", "done"))

    def test_multi_iteration_confirmation_isolation_and_mixed_flags(self):
        """[IN-4ad0a35f] Per-iteration confirmation isolates confirming/switching it1 from it2, including mixed flags."""
        it1 = self.make_iteration("1.1.2", title="Release 1.1.2", phase="accepted", status="verifying")
        it2 = self.make_iteration("1.1.3", title="Release 1.1.3", phase="accepted", status="verifying")

        # 1. --pre-release it1 --pre-release it2 marks BOTH unconfirmed.
        both = self.add("mi-1", "Rotate prod signing key", "manual", "--priority", "P1",
                        "--pre-release", "1.1.2", "--pre-release", "1.1.3")
        pre1 = self.ok("gate", "pre-release", "1.1.2")
        pre2 = self.ok("gate", "pre-release", "1.1.3")
        self.assertEqual([i["alias"] for i in pre1["unconfirmed"]], [both["alias"]])
        self.assertEqual([i["alias"] for i in pre2["unconfirmed"]], [both["alias"]])

        # Confirming/switching ONLY it1 leaves it2 unconfirmed (and keeps summary confirmed=False).
        sw = self.ok("work-item", "link", both["alias"], "warns_release", "1.1.2")
        self.assertEqual((sw["mode"], sw["replaced_rel"], sw["confirmed"]), ("soft", "blocks_release", True))

        pre1_after = self.ok("gate", "pre-release", "1.1.2")
        pre2_after = self.ok("gate", "pre-release", "1.1.3")
        self.assertEqual(pre1_after["unconfirmed"], [])
        self.assertEqual(pre1_after["open_soft"][0]["confirmed"], True)
        self.assertEqual([i["alias"] for i in pre2_after["unconfirmed"]], [both["alias"]])
        self.assertEqual(pre2_after["open_hard"][0]["confirmed"], False)

        shown = self.ok("work-item", "show", both["alias"])
        self.assertIs(shown["pre_release_mode_confirmed"], False)
        self.assertTrue(shown["pre_release_modes"][it1["id"]]["confirmed"])
        self.assertFalse(shown["pre_release_modes"][it2["id"]]["confirmed"])

        # Gate check on it2 still emits the unconfirmed warning with exact copyable `intake link` command.
        run2 = self.green_run(branch="main", requirement="1.1.3")
        merge_commit = subprocess.run(
            ["git", "rev-parse", "main"], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True,
        ).stdout.strip()
        ev2 = self.make_merged_evidence("1.1.3", "merged", merge_commit=merge_commit, run_alias=run2, name="m2.json")
        rc, env2, _ = self.run_cli_full("gate", "check", "--evidence", str(ev2))
        self.assertEqual(rc, 0, env2)
        it2_ref = it2.get("full_number") or it2.get("number") or it2["alias"]
        expected_cmd = f"delivery.py work-item link {both['alias']} blocks_release|warns_release {it2_ref}"
        self.assertTrue(any("unconfirmed" in w and expected_cmd in w for w in env2["warnings"]), env2["warnings"])

        # Confirming it2 flips summary pre_release_mode_confirmed -> True.
        self.ok("work-item", "link", both["alias"], "blocks_release", "1.1.3")
        shown_all = self.ok("work-item", "show", both["alias"])
        self.assertIs(shown_all["pre_release_mode_confirmed"], True)
        self.assertEqual(shown_all["pre_release_mode_source"], "explicit")
        self.assertEqual(self.ok("gate", "pre-release", "1.1.3")["unconfirmed"], [])

        # 2. Mixed --blocks-release it1 --pre-release it2 marks it1 explicit/confirmed and ONLY it2 auto/unconfirmed.
        mixed = self.add("mi-2", "Mixed explicit and auto", "manual", "--priority", "P1",
                         "--blocks-release", "1.1.2", "--pre-release", "1.1.3")
        self.assertEqual([t["id"] for t in mixed["pre_release_confirm"]["targets"]], [it2["id"]])
        shown_m = self.ok("work-item", "show", mixed["alias"])
        self.assertIs(shown_m["pre_release_mode_confirmed"], False)
        self.assertEqual(shown_m["pre_release_modes"][it1["id"]], {"source": "explicit", "confirmed": True})
        self.assertEqual(shown_m["pre_release_modes"][it2["id"]]["source"], "auto")
        self.assertIs(shown_m["pre_release_modes"][it2["id"]]["confirmed"], False)
        self.assertEqual(self.ok("gate", "pre-release", "1.1.2")["unconfirmed"], [])
        self.assertEqual([i["alias"] for i in self.ok("gate", "pre-release", "1.1.3")["unconfirmed"]],
                         [mixed["alias"]])

    def test_self_deadlock_rejection_on_start_and_link(self):
        """[IN-4ad0a35f] A work item cannot blocks_release itself; warnings on a parent/self are clean."""
        it = self.make_iteration("1.1.2")

        # Self blocks_release is rejected.
        blocker = self.add("dl-1", "Blocker item", "manual", "--priority", "P1", "--blocks-release", "1.1.2")
        self.fails("work-item", "link", blocker["alias"], "blocks_release", blocker["alias"], code=2, error="usage")

        # Linking blocks_release / warns_release to a parent/epic work_item succeeds cleanly.
        worker = self.add("dl-2", "Worker item", "manual", "--priority", "P1")
        self.ok("work-item", "decide", worker["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("work-item", "start", worker["alias"], "--parent", "1.1.2", "--by", "alice")
        res = self.ok("work-item", "link", worker["alias"], "warns_release", "1.1.2")
        self.assertEqual(res["mode"], "soft")
        self.assertEqual(self.ok("work-item", "show", worker["alias"])["parent"], it["id"])

    def test_pre_release_is_open_boundary_states(self):
        """[IN-4ad0a35f] pre_release_is_open handles duplicate, archived, in_progress, cancelled, and done cleanly."""
        self.make_iteration("1.1.2")
        kept = self.add("kept-1", "Kept item", "manual")

        dup = self.add("st-dup", "Duplicate blocker", "manual", "--blocks-release", "1.1.2")
        self.ok("work-item", "decide", dup["alias"], "--decision", "duplicate",
                "--duplicate-of", kept["alias"], "--reason", "same", "--by", "alice")

        arch = self.add("st-arch", "Archived blocker", "manual", "--blocks-release", "1.1.2")
        self.ok("work-item", "archive", arch["alias"], "--by", "alice", "--reason", "obsolete")

        in_prog = self.add("st-prog", "In-progress blocker", "manual", "--blocks-release", "1.1.2")
        self.data_cli("update", in_prog["alias"], "--status", "in_progress")

        cancelled_item = self.add("st-cancel", "Cancelled blocker", "manual", "--blocks-release", "1.1.2")
        self.data_cli("update", cancelled_item["alias"], "--status", "cancelled")

        done_item = self.add("st-done", "Done blocker", "manual", "--blocks-release", "1.1.2")
        self.data_cli("update", done_item["alias"], "--status", "done")

        inspect = self.ok("gate", "pre-release", "1.1.2")
        by_alias = {i["alias"]: i for i in inspect["hard"]}
        self.assertFalse(by_alias[dup["alias"]]["open"])
        self.assertFalse(by_alias[arch["alias"]]["open"])
        self.assertTrue(by_alias[in_prog["alias"]]["open"])
        self.assertFalse(by_alias[cancelled_item["alias"]]["open"])
        self.assertFalse(by_alias[done_item["alias"]]["open"])
        self.assertTrue(inspect["summary"]["release_blocked"])
        self.assertEqual({i["alias"] for i in inspect["open_hard"]}, {in_prog["alias"]})

    def test_idempotent_relink_unlink_cleanup_and_add_validation_edge_cases(self):
        """[IN-4ad0a35f] Re-linking confirmed edge is idempotent; unlink clears stale metadata; add validates cleanly."""
        self.make_iteration("1.1.2")
        dec = self.data_cli("add", "decision", "--title", "D-1", "--status", "decided", "--project", "demo")["record"]

        # Should-fix: --pre-release <non-iter> --pre-release-mode soft mentions warns_release (not blocks_release),
        # and auto mode mentions pre_release.
        err_soft = self.fails("work-item", "add", "--source", "manual", "--ref", "val-soft", "--title", "bad",
                              "--pre-release", dec["alias"], "--pre-release-mode", "soft", code=2, error="usage")
        self.assertIn("warns_release", err_soft["message"])
        self.assertNotIn("blocks_release", err_soft["message"])
        err_auto = self.fails("work-item", "add", "--source", "manual", "--ref", "val-auto", "--title", "bad",
                              "--pre-release", dec["alias"], code=2, error="usage")
        self.assertIn("pre_release", err_auto["message"])
        self.assertNotIn("blocks_release", err_auto["message"])

        # Add confirmed item; re-linking same edge must be completely idempotent (no rev bump, no extra history).
        item = self.add("idem-1", "Confirmed blocker", "manual", "--priority", "P1", "--blocks-release", "1.1.2")
        before = self.ok("work-item", "show", item["alias"])
        relink = self.ok("work-item", "link", item["alias"], "blocks_release", "1.1.2")
        self.assertIs(relink["changed"], False)
        self.assertIs(relink["confirmed"], True)
        after = self.ok("work-item", "show", item["alias"])
        self.assertEqual(after["rev"], before["rev"])
        self.assertEqual(len(after["history"]), len(before["history"]))

        # Should-fix: conflicting flags on an existing (source, ref) still exit 2 (usage) before _seen early return.
        self.fails("work-item", "add", "--source", "manual", "--ref", "idem-1", "--title", "dup conflict",
                   "--blocks-release", "1.1.2", "--pre-release", "1.1.2", "--pre-release-mode", "soft",
                   code=2, error="usage")
        self.fails("work-item", "add", "--source", "manual", "--ref", "idem-1", "--title", "dup auto conflict",
                   "--priority", "P2", "--blocks-release", "1.1.2", "--pre-release", "1.1.2",
                   code=2, error="usage")

        # Unlink removes ALL pre_release_mode* metadata once no pre-release links remain (both show & list).
        self.assertTrue(self.ok("work-item", "unlink", item["alias"], "blocks_release", "1.1.2")["changed"])
        cleaned = self.ok("work-item", "show", item["alias"])
        for key in ("blocks_release", "warns_release", "pre_release_modes",
                    "pre_release_mode_source", "pre_release_mode_confirmed", "pre_release_mode_reason"):
            self.assertNotIn(key, cleaned)
        listed = [r for r in self.ok("work-item", "list") if r["alias"] == item["alias"]][0]
        for key in ("pre_release_modes", "pre_release_mode_source",
                    "pre_release_mode_confirmed", "pre_release_mode_reason"):
            self.assertNotIn(key, listed)

    def test_gate_pre_release_exit_codes_and_gate_check_iteration_ambiguity_and_guards(self):
        """[IN-4ad0a35f] gate pre-release exit codes; gate check --iteration, ambiguous/malformed rid, and check_gate.py."""
        it1 = self.make_iteration("dup-key", title="Iter A", phase="accepted", status="verifying")
        it2 = self.make_iteration("dup-key", title="Iter B", phase="accepted", status="verifying")
        dec = self.data_cli("add", "decision", "--title", "D-x", "--status", "decided", "--project", "demo")["record"]

        # 1. `gate pre-release` exit codes: non-iteration -> exit 2 (usage), unknown -> exit 1 (not_found).
        self.fails("gate", "pre-release", dec["alias"], code=2, error="usage")
        self.fails("gate", "pre-release", "no-such-iteration-999", code=1, error="not_found")

        # Attach a hard blocker to it1.
        blocker = self.add("amb-h1", "Hard blocker on Iter A", "manual", "--priority", "P1",
                           "--blocks-release", it1["alias"])

        # Evidence with no_registered_command exception lets us test requirement_id edge cases cleanly.
        def make_exc_evidence(rid, phase, name):
            passed = lambda **kw: {"status": "passed", "evidence": "ok", **kw}
            body = {
                "requirement_id": rid,
                "phase": phase,
                "branches": ["main"],
                "evidence": {
                    "tests": passed(repo="demo-repo", exception={
                        "kind": "no_registered_command", "reason": "no runner",
                        "approved_by": "alice", "approved_at": "2026-12-20T10:00:00Z",
                    }),
                    "review": passed(),
                    "specs": passed(),
                    "render": passed(no_ui_reason="none"),
                    "design_check": passed(no_ui_reason="none"),
                    "proposals": passed(no_ui_reason="none"),
                    "test_deploy": passed(),
                    "human_acceptance": passed(person="alice", confirmed_at="2026-12-20T10:00:00Z"),
                    "merge": passed(commit="abc1234", target="main"),
                    "production": passed(),
                },
            }
            path = self.repo / "local" / "requirements" / "edge" / name
            write_json(path, body)
            return path

        # 2. Ambiguous requirement_id MUST NOT silently pass released!
        ev_amb_rel = make_exc_evidence("dup-key", "released", "amb-rel.json")
        ev_amb_mrg = make_exc_evidence("dup-key", "merged", "amb-mrg.json")
        err_amb = self.fails("gate", "check", "--evidence", str(ev_amb_rel), code=1, error="ambiguous")
        self.assertIn("--work-item", err_amb["message"])

        rc_mrg, env_mrg, _ = self.run_cli_full("gate", "check", "--evidence", str(ev_amb_mrg))
        self.assertEqual(rc_mrg, 0, env_mrg)
        self.assertTrue(any("ambiguous" in w and "--work-item" in w for w in env_mrg["warnings"]),
                        env_mrg["warnings"])

        # Disambiguating with --iteration enforces it1's hard blocker and passes it2 (no blockers).
        err_it1 = self.fails("gate", "check", "--evidence", str(ev_amb_rel), "--work-item", it1["alias"],
                             code=1, error="gate")
        self.assertIn(blocker["alias"], err_it1["message"])
        ok_it2 = self.ok("gate", "check", "--evidence", str(ev_amb_rel), "--work-item", it2["alias"])
        self.assertTrue(ok_it2["pass"])
        # Invalid --iteration flags fail cleanly with usage (exit 2).
        self.fails("gate", "check", "--evidence", str(ev_amb_rel), "--work-item", dec["alias"], code=2, error="usage")
        self.fails("gate", "check", "--evidence", str(ev_amb_rel), "--iteration=-bad", code=2, error="usage")

        # 3. Non-string and leading-dash requirement_id never crash with TypeError or DataError("usage").
        for idx, bad_rid in enumerate((123, ["list-id"], "--help")):
            ev_bad_rel = make_exc_evidence(bad_rid, "released", f"bad-rel-{idx}.json")
            self.fails("gate", "check", "--evidence", str(ev_bad_rel), code=1, error="invalid")
            ev_bad_mrg = make_exc_evidence(bad_rid, "merged", f"bad-mrg-{idx}.json")
            rc_bm, env_bm, _ = self.run_cli_full("gate", "check", "--evidence", str(ev_bad_mrg))
            self.assertEqual(rc_bm, 0, env_bm)
            self.assertTrue(any("invalid" in w and "--work-item" in w for w in env_bm["warnings"]),
                            env_bm["warnings"])

        # 4. check_gate.py enforces the same pre-release gate and never bypasses blocks_release.
        checker = REPO / "core" / "skills" / "development-workflow" / "scripts" / "check_gate.py"
        ev_it1_rel = make_exc_evidence(it1["alias"], "released", "it1-rel.json")
        proc_blk = subprocess.run(
            [sys.executable, "-B", str(checker), "--evidence", str(ev_it1_rel)],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(proc_blk.returncode, 1, proc_blk.stdout + proc_blk.stderr)
        self.assertIn("BLOCK released", proc_blk.stdout)
        self.assertIn(blocker["alias"], proc_blk.stdout)

        proc_pass = subprocess.run(
            [sys.executable, "-B", str(checker), "--evidence", str(ev_amb_rel), "--work-item", it2["alias"]],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(proc_pass.returncode, 0, proc_pass.stdout + proc_pass.stderr)
        self.assertIn("PASS released", proc_pass.stdout)

    def test_auto_mode_classification_with_rule_assigned_priority(self):
        """[IN-4ad0a35f] auto mode classifies using priority assigned by an intake rule on add."""
        it = self.make_iteration("1.1.2")
        rules_file = self.tmp / "pre-release-rules.json"
        write_json(rules_file, {
            "schema_version": 1, "owner": "alice", "default_priority": "P2",
            "rules": [
                {"id": "urgent-chore", "when": {"requester": ["$owner"], "kind": ["chore"]},
                 "then": {"priority": "P1", "auto_start": False}},
                {"id": "low-feature", "when": {"requester": ["$owner"], "kind": ["feature"]},
                 "then": {"priority": "P3", "auto_start": False}},
            ],
        })

        # Unprioritized chore normally defaults to soft, but rule assigns P1 -> auto classifies as hard!
        res_hard = self.ok(
            "work-item", "--rules", str(rules_file), "add",
            "--source", "manual", "--ref", "rule-p1", "--title", "Pre-release chore promoted to P1",
            "--requester", "alice", "--type", "chore", "--pre-release", "1.1.2",
        )
        self.assertEqual(res_hard["rule"], "urgent-chore")
        self.assertEqual(res_hard["status"], "ready")
        self.assertEqual(res_hard["pre_release_confirm"]["mode"], "hard")
        self.assertEqual(res_hard["pre_release_confirm"]["rel"], "blocks_release")
        self.assertEqual([r["id"] for r in res_hard["blocks_release"]], [it["id"]])

        # Unprioritized feature with rule assigning P3 -> auto classifies as soft!
        res_soft = self.ok(
            "work-item", "--rules", str(rules_file), "add",
            "--source", "manual", "--ref", "rule-p3", "--title", "Low priority reminder",
            "--requester", "alice", "--type", "feature", "--pre-release", "1.1.2",
        )
        self.assertEqual(res_soft["rule"], "low-feature")
        self.assertEqual(res_soft["pre_release_confirm"]["mode"], "soft")
        self.assertEqual(res_soft["pre_release_confirm"]["rel"], "warns_release")
        self.assertEqual([r["id"] for r in res_soft["warns_release"]], [it["id"]])

    def test_check_gate_commit_time_stdout_verdict_and_stderr_warnings(self):
        """[IN-4ad0a35f] check_gate.py emits warnings on stderr so stdout stays a single verdict line."""
        it = self.make_iteration("1.1.2")
        hard = self.ok(
            "work-item", "add", "--source", "manual", "--ref", "cg-hard",
            "--title", "Unconfirmed hard blocker", "--priority", "P1", "--pre-release", "1.1.2",
        )
        soft = self.ok(
            "work-item", "add", "--source", "manual", "--ref", "cg-soft",
            "--title", "Soft reminder", "--warns-release", "1.1.2",
        )
        passed = lambda **kw: {"status": "passed", "evidence": "ok", **kw}
        base_ev = {
            "tests": passed(repo="demo-repo", exception={
                "kind": "no_registered_command", "reason": "no runner",
                "approved_by": "alice", "approved_at": "2026-12-20T10:00:00Z",
            }),
            "review": passed(),
            "specs": passed(),
            "render": passed(no_ui_reason="none"),
            "design_check": passed(no_ui_reason="none"),
            "proposals": passed(no_ui_reason="none"),
            "test_deploy": passed(),
            "human_acceptance": passed(person="alice", confirmed_at="2026-12-20T10:00:00Z"),
            "merge": passed(commit="abc1234", target="main"),
            "production": passed(),
        }
        checker = REPO / "core" / "skills" / "development-workflow" / "scripts" / "check_gate.py"

        ev_rel = self.repo / "local" / "requirements" / "cg" / "rel.json"
        write_json(ev_rel, {"requirement_id": it["alias"], "phase": "released", "branches": ["main"], "evidence": base_ev})
        proc_rel = subprocess.run(
            [sys.executable, "-B", str(checker), "--evidence", str(ev_rel), "--commit-time"],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(proc_rel.returncode, 1, proc_rel.stdout + proc_rel.stderr)
        out_lines = proc_rel.stdout.strip().splitlines()
        self.assertEqual(len(out_lines), 1, proc_rel.stdout)
        self.assertTrue(out_lines[-1].startswith("BLOCK released"), out_lines[-1])
        self.assertIn(hard["alias"], out_lines[-1])
        self.assertIn("WARN pre-release", proc_rel.stderr)
        self.assertIn(soft["alias"], proc_rel.stderr)
        self.assertNotIn("Traceback", proc_rel.stderr)

        ev_mrg = self.repo / "local" / "requirements" / "cg" / "mrg.json"
        write_json(ev_mrg, {"requirement_id": it["alias"], "phase": "merged", "branches": ["main"], "evidence": base_ev})
        proc_mrg = subprocess.run(
            [sys.executable, "-B", str(checker), "--evidence", str(ev_mrg), "--commit-time"],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(proc_mrg.returncode, 0, proc_mrg.stdout + proc_mrg.stderr)
        mrg_lines = proc_mrg.stdout.strip().splitlines()
        self.assertEqual(len(mrg_lines), 1, proc_mrg.stdout)
        self.assertTrue(mrg_lines[-1].startswith("PASS merged"), mrg_lines[-1])
        self.assertIn("WARN pre-release", proc_mrg.stderr)

    def test_check_gate_without_loome_install_or_db(self):
        """[IN-4ad0a35f] Missing loome install / LOOME_DATA_DB does not crash implicit check_gate.py."""
        isolated = self.tmp / "no-install"
        empty_home = isolated / "home"
        bare_repo = isolated / "repo"
        empty_home.mkdir(parents=True)
        bare_repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=bare_repo, env={"HOME": str(empty_home), "PATH": os.environ["PATH"]}, check=True)
        write_json(bare_repo / ".loome" / "config" / "project.json", {
            "delivery": {"project": "bare"},
        })
        passed = lambda **kw: {"status": "passed", "evidence": "ok", **kw}
        ev = bare_repo / "ev.json"
        write_json(ev, {
            "requirement_id": "1.1.2",
            "phase": "released",
            "branches": ["main"],
            "evidence": {
                "tests": passed(repo="demo-repo", exception={
                    "kind": "no_registered_command", "reason": "no runner",
                    "approved_by": "alice", "approved_at": "2026-12-20T10:00:00Z",
                }),
                "review": passed(),
                "specs": passed(),
                "render": passed(no_ui_reason="none"),
                "design_check": passed(no_ui_reason="none"),
                "proposals": passed(no_ui_reason="none"),
                "test_deploy": passed(),
                "human_acceptance": passed(person="alice", confirmed_at="2026-12-20T10:00:00Z"),
                "merge": passed(commit="abc1234", target="main"),
                "production": passed(),
            },
        })
        env_no_db = {k: v for k, v in os.environ.items() if not k.startswith("LOOME_")}
        env_no_db["HOME"] = str(empty_home)
        checker = REPO / "core" / "skills" / "development-workflow" / "scripts" / "check_gate.py"

        proc_implicit = subprocess.run(
            [sys.executable, "-B", str(checker), "--evidence", str(ev)],
            cwd=bare_repo, env=env_no_db, capture_output=True, text=True,
        )
        self.assertEqual(proc_implicit.returncode, 0, proc_implicit.stdout + proc_implicit.stderr)
        self.assertTrue(proc_implicit.stdout.strip().startswith("PASS released"), proc_implicit.stdout)

        proc_explicit = subprocess.run(
            [sys.executable, "-B", str(checker), "--evidence", str(ev), "--work-item", "1.1.2"],
            cwd=bare_repo, env=env_no_db, capture_output=True, text=True,
        )
        self.assertEqual(proc_explicit.returncode, 1, proc_explicit.stdout + proc_explicit.stderr)
        self.assertTrue(proc_explicit.stdout.strip().startswith("BLOCK released: data store is not available"),
                        proc_explicit.stdout)
        self.assertNotIn("the gate could not be judged", proc_explicit.stdout)


class IntakeTrustedWhitelistTests(DeliveryTestCase):
    @staticmethod
    def _intake_mod():
        if str(DELIVERY.parent) not in sys.path:
            sys.path.insert(0, str(DELIVERY.parent))
        import work_items as intake_mod  # noqa: PLC0415
        return intake_mod

    def test_load_rules_trusted_requesters_inline_file_merge_and_errors(self):
        intake_mod = self._intake_mod()
        rules_dir = self.repo / "project" / "delivery"

        # Inline only (including $owner) and empty list [].
        p_inline = rules_dir / "inline.json"
        write_json(p_inline, {
            "schema_version": 1, "owner": "alice",
            "trusted_requesters": ["bob", "$owner", "bob"],
            "rules": [],
        })
        loaded = intake_mod.load_rules(p_inline)
        self.assertEqual(loaded["trusted_requesters"], ["bob", "$owner"])

        p_empty = rules_dir / "empty.json"
        write_json(p_empty, {"schema_version": 1, "owner": "alice", "trusted_requesters": [], "rules": []})
        self.assertEqual(intake_mod.load_rules(p_empty)["trusted_requesters"], [])

        # Relative external file (also empty [] allowed).
        rel_wl = rules_dir / "trusted-rel.json"
        write_json(rel_wl, {"schema_version": 1, "requesters": ["carol", "bob", "dave"]})
        p_rel = rules_dir / "rel.json"
        write_json(p_rel, {
            "schema_version": 1, "owner": "alice",
            "trusted_requesters": ["bob", "$owner"],
            "trusted_requesters_file": "trusted-rel.json",
            "rules": [],
        })
        self.assertEqual(
            intake_mod.load_rules(p_rel)["trusted_requesters"],
            ["bob", "$owner", "carol", "dave"],
        )

        # Absolute external file and ~ expansion.
        abs_wl = self.tmp / "abs-trusted.json"
        write_json(abs_wl, {"schema_version": 1, "requesters": []})
        p_abs = rules_dir / "abs.json"
        write_json(p_abs, {
            "schema_version": 1, "owner": "alice",
            "trusted_requesters_file": str(abs_wl),
            "rules": [],
        })
        self.assertEqual(intake_mod.load_rules(p_abs)["trusted_requesters"], [])

        home_wl = self.home / "home-trusted.json"
        write_json(home_wl, {"schema_version": 1, "requesters": ["erin"]})
        p_home = rules_dir / "home.json"
        write_json(p_home, {
            "schema_version": 1, "owner": "alice",
            "trusted_requesters_file": "~/home-trusted.json",
            "rules": [],
        })
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        try:
            self.assertEqual(intake_mod.load_rules(p_home)["trusted_requesters"], ["erin"])
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home

        # Invalid inline trusted_requesters.
        for bad_inline in ("bob", [123], [""], ["   "], None):
            write_json(p_inline, {"schema_version": 1, "trusted_requesters": bad_inline, "rules": []})
            with self.assertRaises(intake_mod.WorkItemError):
                intake_mod.load_rules(p_inline)

        # Invalid trusted_requesters_file cases: missing, bad JSON, non-object, symlink, schema_version, requesters.
        p_bad = rules_dir / "bad.json"
        for bad_ref in ("missing.json", "", "   ", 123, None):
            write_json(p_bad, {"schema_version": 1, "trusted_requesters_file": bad_ref, "rules": []})
            with self.assertRaises(intake_mod.WorkItemError):
                intake_mod.load_rules(p_bad)

        bad_wl = rules_dir / "bad-wl.json"
        write_json(p_bad, {"schema_version": 1, "trusted_requesters_file": "bad-wl.json", "rules": []})
        bad_wl.write_text("{broken json", encoding="utf-8")
        with self.assertRaises(intake_mod.WorkItemError):
            intake_mod.load_rules(p_bad)

        for payload in (["alice"], None, {"schema_version": 2, "requesters": []},
                        {"schema_version": True, "requesters": []},
                        {"schema_version": 1.0, "requesters": []},
                        {"requesters": ["alice"]},
                        {"schema_version": 1},
                        {"schema_version": 1, "requesters": "alice"},
                        {"schema_version": 1, "requesters": [123]},
                        {"schema_version": 1, "requesters": [""]},
                        {"schema_version": 1, "requesters": ["   "]}):
            write_json(bad_wl, payload)
            with self.assertRaises(intake_mod.WorkItemError):
                intake_mod.load_rules(p_bad)

        # Reject float schema_version 1.0 on intake-rules.json as well.
        write_json(p_bad, {"schema_version": 1.0, "rules": []})
        with self.assertRaises(intake_mod.WorkItemError):
            intake_mod.load_rules(p_bad)

        # Direct symlink target, symlinked intermediate dir, and non-regular directory target.
        sym_wl = rules_dir / "sym-wl.json"
        sym_wl.symlink_to(rel_wl)
        write_json(p_bad, {"schema_version": 1, "trusted_requesters_file": "sym-wl.json", "rules": []})
        with self.assertRaises(intake_mod.WorkItemError):
            intake_mod.load_rules(p_bad)

        real_dir = rules_dir / "real-dir"
        real_dir.mkdir()
        write_json(real_dir / "wl.json", {"schema_version": 1, "requesters": ["bob"]})
        sym_dir = rules_dir / "sym-dir"
        sym_dir.symlink_to(real_dir)
        write_json(p_bad, {"schema_version": 1, "trusted_requesters_file": "sym-dir/wl.json", "rules": []})
        with self.assertRaises(intake_mod.WorkItemError):
            intake_mod.load_rules(p_bad)

        write_json(p_bad, {"schema_version": 1, "trusted_requesters_file": "real-dir", "rules": []})
        with self.assertRaises(intake_mod.WorkItemError) as ctx:
            intake_mod.load_rules(p_bad)
        self.assertIn("regular file", str(ctx.exception))

    def test_rule_matches_and_apply_rules_with_trusted_requesters(self):
        intake_mod = self._intake_mod()
        rule_req = {"id": "trusted", "when": {"requester": ["$trusted_requesters"]},
                    "then": {"priority": "P1", "auto_start": True}}

        # 3-arg backwards compatibility and guard against bare string trusted_requesters.
        self.assertFalse(intake_mod.rule_matches(rule_req, {"requester": "bob"}, "alice"))
        self.assertFalse(intake_mod.rule_matches(rule_req, {"requester": "b"}, "alice", "bob"))
        self.assertTrue(intake_mod.rule_matches(
            {"id": "o", "when": {"requester": ["$owner"]}}, {"requester": "alice"}, "alice"))

        # Expanding $owner inside trusted_requesters and empty whitelist -> False.
        self.assertTrue(intake_mod.rule_matches(rule_req, {"requester": "alice"}, "alice", ["$owner", "bob"]))
        self.assertTrue(intake_mod.rule_matches(rule_req, {"requester": "bob"}, "alice", ["$owner", "bob"]))
        self.assertFalse(intake_mod.rule_matches(rule_req, {"requester": "alice"}, None, ["$owner"]))
        self.assertFalse(intake_mod.rule_matches(rule_req, {"requester": "bob"}, "alice", []))

        # text_any does NOT expand $trusted_requesters.
        text_rule = {"id": "t", "when": {"text_any": ["$trusted_requesters"]}}
        self.assertFalse(intake_mod.rule_matches(
            text_rule, {"title": "bob reported", "summary": ""}, "alice", ["bob"]))

        # apply_rules with in-memory rules dict (without load_rules): non-bug accepted, bug gets rule_match, other untouched.
        rules_mem = {
            "schema_version": 1, "owner": "alice", "default_priority": "P2",
            "trusted_requesters": ["$owner", "bob", "bob"],
            "rules": [
                {"id": "trusted-bug", "when": {"requester": ["$trusted_requesters"], "kind": ["bug"]},
                 "then": {"priority": "P1", "auto_start": True}},
                {"id": "trusted-any", "when": {"requester": ["$trusted_requesters"]},
                 "then": {"auto_start": True}},
            ],
        }
        feat = {"status": "intake", "type": "feature", "requester": "bob", "history": []}
        self.assertEqual(intake_mod.apply_rules(feat, rules_mem, at="2026-12-23T00:00:00Z"), "trusted-any")
        self.assertEqual((feat["status"], feat["priority"], feat["auto_start"]), ("ready", "P2", True))

        bug = {"status": "intake", "type": "bug", "requester": "alice", "history": []}
        self.assertIsNone(intake_mod.apply_rules(bug, rules_mem, at="2026-12-23T00:00:00Z"))
        self.assertEqual(bug["status"], "intake")
        self.assertEqual(bug["rule_match"], {"rule": "trusted-bug", "priority": "P1", "auto_start": True})

        stranger = {"status": "intake", "type": "feature", "requester": "eve", "history": []}
        self.assertIsNone(intake_mod.apply_rules(stranger, rules_mem, at="2026-12-23T00:00:00Z"))
        self.assertEqual(stranger["status"], "intake")
        self.assertNotIn("rule_match", stranger)

        empty_rules = {**rules_mem, "trusted_requesters": []}
        nobody = {"status": "intake", "type": "feature", "requester": "bob", "history": []}
        self.assertIsNone(intake_mod.apply_rules(nobody, empty_rules, at="2026-12-23T00:00:00Z"))
        self.assertEqual(nobody["status"], "intake")

    def test_apply_rules_cli_persists_bug_rule_match_and_accepts_across_sources(self):
        # Start without bob/carol in whitelist: items stay new without rule_match.
        base_rules = {
            "schema_version": 1, "owner": "alice", "default_priority": "P2",
            "trusted_requesters": ["$owner"],
            "rules": [
                {"id": "trusted-bug", "when": {"requester": ["$trusted_requesters"], "kind": ["bug"]},
                 "then": {"priority": "P1", "auto_start": True}},
                {"id": "trusted-any", "when": {"requester": ["$trusted_requesters"]},
                 "then": {"auto_start": True}},
            ],
        }
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", base_rules)

        b_bug = self.add("w1", "bot bug", "bot", "--requester", "bob", "--type", "bug")
        g_feat = self.add("w2", "gitlab feat", "gitlab", "--requester", "bob", "--type", "feature")
        c_imp = self.add("w3", "chat imp", "chat", "--requester", "carol", "--type", "improvement")
        t_chore = self.add("w4", "tapd chore", "tapd", "--requester", "carol", "--type", "chore")
        other = self.add("w5", "stranger feat", "chat", "--requester", "mallory", "--type", "feature")
        for x in (b_bug, g_feat, c_imp, t_chore, other):
            self.assertEqual(x["status"], "intake")
            self.assertNotIn("rule_match", x)

        # Update whitelist via external file + inline and run `intake apply-rules`.
        wl_path = self.repo / "project" / "delivery" / "trusted-requesters.json"
        write_json(wl_path, {"schema_version": 1, "requesters": ["carol"]})
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", {
            **base_rules,
            "trusted_requesters": ["$owner", "bob"],
            "trusted_requesters_file": "trusted-requesters.json",
        })

        changed = self.ok("work-item", "apply-rules")
        by_id = {c["id"]: c for c in changed}
        self.assertEqual(set(by_id), {b_bug["id"], g_feat["id"], c_imp["id"], t_chore["id"]})
        self.assertEqual(by_id[b_bug["id"]]["status"], "intake")
        self.assertIsNone(by_id[b_bug["id"]]["rule"])
        self.assertEqual(by_id[b_bug["id"]]["rule_match"],
                         {"rule": "trusted-bug", "priority": "P1", "auto_start": True})
        for fid in (g_feat["id"], c_imp["id"], t_chore["id"]):
            self.assertEqual((by_id[fid]["status"], by_id[fid]["rule"]), ("ready", "trusted-any"))
            self.assertTrue(self.ok("work-item", "show", fid)["auto_start"])

        # Verify rule_match was actually persisted on the new bug and second apply-rules is a no-op.
        persisted_bug = self.ok("work-item", "show", b_bug["alias"])
        self.assertEqual(persisted_bug["status"], "intake")
        self.assertEqual(persisted_bug["rule_match"],
                         {"rule": "trusted-bug", "priority": "P1", "auto_start": True})
        self.assertEqual(self.ok("work-item", "show", other["alias"])["status"], "intake")
        self.assertEqual(self.ok("work-item", "apply-rules"), [])

        # Updating rules to match a different rule/priority updates and persists rule_match on the existing new bug.
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", {
            "schema_version": 1, "owner": "alice", "default_priority": "P2",
            "trusted_requesters": ["$owner", "bob"],
            "trusted_requesters_file": "trusted-requesters.json",
            "rules": [
                {"id": "trusted-bug-p0", "when": {"requester": ["$trusted_requesters"], "kind": ["bug"]},
                 "then": {"priority": "P0", "auto_start": False}},
            ],
        })
        updated = self.ok("work-item", "apply-rules")
        self.assertEqual([(u["id"], u["rule_match"]) for u in updated],
                         [(b_bug["id"], {"rule": "trusted-bug-p0", "priority": "P0", "auto_start": False})])
        self.assertEqual(self.ok("work-item", "show", b_bug["alias"])["rule_match"],
                         {"rule": "trusted-bug-p0", "priority": "P0", "auto_start": False})

        # Repro later auto-accepts the bug using the updated persisted match.
        reproed = self.ok("work-item", "repro", b_bug["alias"], "--evidence", "repro.sh", "--by", "agent")
        self.assertEqual(reproed["status"], "ready")
        self.assertEqual(reproed["rule"], "trusted-bug-p0")

    def test_manual_owner_by_without_requester_matches_owner_rules_and_apply_rules(self):
        """[WI-1070114b] Manual items recorded --by <owner> without --requester match $owner rules; agent/other do not."""
        owner_rules = {
            "schema_version": 1, "owner": "alice", "default_priority": "P2",
            "rules": [
                {"id": "owner-bug", "when": {"requester": ["$owner"], "kind": ["bug"]},
                 "then": {"priority": "P1", "auto_start": True}},
                {"id": "owner-any", "when": {"requester": ["$owner"]},
                 "then": {"auto_start": True}},
            ],
        }
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", owner_rules)

        # 1. New manual item with --by alice and no --requester defaults requester=alice and auto-accepts.
        feat = self.add("m-owner-feat", "Owner manual feature", "manual", "--by", "alice", "--type", "feature")
        self.assertEqual(feat["status"], "ready")
        self.assertEqual(feat["rule"], "owner-any")
        shown_feat = self.ok("work-item", "show", feat["alias"])
        self.assertEqual(shown_feat["requester"], "alice")
        self.assertTrue(shown_feat["auto_start"])

        # 2. New manual bug with --by alice and no --requester gets requester=alice and rule_match (waiting for repro).
        bug = self.add("m-owner-bug", "Owner manual bug", "manual", "--by", "alice", "--type", "bug")
        self.assertEqual(bug["status"], "intake")
        self.assertEqual(bug["rule_match"], {"rule": "owner-bug", "priority": "P1", "auto_start": True})
        shown_bug = self.ok("work-item", "show", bug["alias"])
        self.assertEqual(shown_bug["requester"], "alice")

        # 3. Negative cases: --by agent, explicit --requester bob, and non-manual --by alice must NOT match owner-any.
        agent_item = self.add("m-agent", "Agent follow-up", "manual", "--by", "agent", "--type", "chore")
        self.assertEqual(agent_item["status"], "intake")
        self.assertIsNone(agent_item["rule"])
        self.assertNotIn("requester", self.ok("work-item", "show", agent_item["alias"]))

        other_req = self.add("m-other-req", "Manual for bob", "manual", "--by", "alice", "--requester", "bob")
        self.assertEqual(other_req["status"], "intake")
        self.assertEqual(self.ok("work-item", "show", other_req["alias"])["requester"], "bob")

        chat_item = self.add("c-owner-by", "Chat imported by owner", "chat", "--by", "alice")
        self.assertEqual(chat_item["status"], "intake")
        self.assertNotIn("requester", self.ok("work-item", "show", chat_item["alias"]))

        # External channel_origin (e.g. promoted from an external chat input without actor_slug)
        # must NEVER default requester=owner or match $owner rules even with source=manual --by owner.
        ext_origin = json.dumps({"adapter": "chat_ext", "actor_id": "u-ext-1", "display_name": "External User"})
        ext_promoted = self.add("m-ext-origin", "Promoted external input", "manual",
                                "--by", "alice", "--channel-origin", ext_origin)
        self.assertEqual(ext_promoted["status"], "intake")
        self.assertIsNone(ext_promoted["rule"])
        self.assertNotIn("requester", self.ok("work-item", "show", ext_promoted["alias"]))

        # 4. Existing legacy manual item stored without `requester` (history[0].by == alice) matches on apply-rules.
        raw_legacy = {
            "title": "Legacy owner manual item", "summary": "", "project": "demo", "source": "manual",
            "bucket": "work", "ref": "m-legacy-owner", "type": "improvement", "repos": ["loome"],
            "links": [], "received_at": "2026-12-24T07:30:00Z", "created_at": "2026-12-24T07:30:00Z",
            "updated_at": "2026-12-24T07:30:00Z", "status": "intake", "visibility": "private",
            "auto_start": False,
            "history": [{"at": "2026-12-24T07:30:00Z", "by": "alice", "state": "intake"}],
        }
        legacy_rec = self.data_cli("add", "work_item", "--data", "-", stdin=json.dumps(raw_legacy))["record"]
        changed = self.ok("work-item", "apply-rules")
        matched_ids = {c["id"]: c for c in changed}
        self.assertIn(legacy_rec["id"], matched_ids)
        self.assertEqual(matched_ids[legacy_rec["id"]]["status"], "ready")
        self.assertEqual(matched_ids[legacy_rec["id"]]["rule"], "owner-any")
        self.assertNotIn(agent_item["id"], matched_ids)
        self.assertNotIn(other_req["id"], matched_ids)
        self.assertNotIn(chat_item["id"], matched_ids)
        self.assertNotIn(ext_promoted["id"], matched_ids)
        shown_legacy = self.ok("work-item", "show", legacy_rec["alias"])
        self.assertTrue(shown_legacy["auto_start"])

    def test_auto_dedup_structural_loads_all_once_and_skips_unrelated_db_queries(self):
        """[WI-1070114b] auto_dedup_structural loads items once, skips unrelated DB queries, and handles chains."""
        wi_mod = self._intake_mod()
        data_mod = sys.modules["data"]
        for idx in range(3):
            ip = self.add(f"ip-{idx}", f"In progress {idx}", "gitlab",
                          "--link", f"https://code.example.com/app/proj/-/issues/{100 + idx}")
            self.ok("work-item", "decide", ip["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
            self.ok("work-item", "start", ip["alias"], "--key", f"ip-key-{idx}", "--by", "alice")
        for idx in range(3):
            self.add(f"new-{idx}", f"Fresh intake {idx}", "gitlab",
                     "--link", f"https://code.example.com/app/proj/-/issues/{200 + idx}")

        db = data_mod.Data(self.env["LOOME_DATA_DB"])
        q = wi_mod.WorkItems(db, "demo", RULES)
        all_calls = 0
        active_calls = 0
        orig_all = q.all
        orig_active = q._is_active_linked

        def counted_all():
            nonlocal all_calls
            all_calls += 1
            return orig_all()

        def counted_active(item):
            nonlocal active_calls
            active_calls += 1
            return orig_active(item)

        q.all = counted_all
        q._is_active_linked = counted_active
        res = q.auto_dedup_structural()
        self.assertEqual(res, [])
        self.assertEqual(all_calls, 1)
        self.assertEqual(active_calls, 0)

        # Transitive 3-item chain (A:[U1], B:[U1,U2], C:[U2]) resolves in a single structural scan onto A.
        a = self.add("chain-a", "Chain A", "gitlab", "--received-at", "2026-12-24T08:00:00Z",
                     "--link", "https://code.example.com/app/proj/-/issues/901")
        b = self.add("chain-b", "Chain B", "gitlab", "--received-at", "2026-12-24T08:01:00Z",
                     "--link", "https://code.example.com/app/proj/-/issues/901",
                     "--link", "https://code.example.com/app/proj/-/issues/902")
        c = self.add("chain-c", "Chain C", "gitlab", "--received-at", "2026-12-24T08:02:00Z",
                     "--link", "https://code.example.com/app/proj/-/issues/902")
        all_calls = 0
        res2 = q.auto_dedup_structural()
        self.assertEqual(all_calls, 1)
        self.assertEqual({r["id"]: r["target"] for r in res2}, {b["id"]: a["id"], c["id"]: a["id"]})

    def test_apply_rules_and_add_drop_wake_for_bug_rule_match_and_ready(self):
        """[WI-1070114b] work-item add and apply-rules drop wake files for ready items and auto_start rule_match bugs."""
        sr = self.tmp / "state"
        sr.mkdir()
        self.env["LOOME_STATE_ROOT"] = str(sr)
        wake_dir = sr / "autopilot" / "wake"

        bug = self.add("wake-bug", "Trusted bug later", "gitlab", "--requester", "bob", "--type", "bug")
        feat = self.add("wake-feat", "Trusted feat later", "gitlab", "--requester", "bob", "--type", "feature")
        self.assertEqual(bug["status"], "intake")
        self.assertEqual(feat["status"], "intake")
        if wake_dir.exists():
            for p in wake_dir.iterdir():
                p.unlink()

        updated_rules = {
            "schema_version": 1, "owner": "alice", "default_priority": "P2",
            "trusted_requesters": ["$owner", "bob"],
            "rules": [
                {"id": "trusted-any", "when": {"requester": ["$trusted_requesters"]},
                 "then": {"auto_start": True}},
            ],
        }
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", updated_rules)
        changed = self.ok("work-item", "apply-rules")
        self.assertEqual({c["id"] for c in changed}, {bug["id"], feat["id"]})
        wakes = {p.name for p in wake_dir.iterdir()} if wake_dir.exists() else set()
        self.assertIn(f"intake-{feat['id']}", wakes)
        self.assertIn(f"intake-{bug['id']}", wakes)

        for p in wake_dir.iterdir():
            p.unlink()
        bug2 = self.add("wake-bug-2", "Direct trusted bug", "gitlab", "--requester", "bob", "--type", "bug")
        wakes2 = {p.name for p in wake_dir.iterdir()} if wake_dir.exists() else set()
        self.assertIn(f"intake-{bug2['id']}", wakes2)


class CanonicalTrackerUrlAndStructuralDedupTests(unittest.TestCase):
    @staticmethod
    def _work_items_mod():
        if str(DELIVERY.parent) not in sys.path:
            sys.path.insert(0, str(DELIVERY.parent))
        import work_items as work_items_mod  # noqa: PLC0415
        return work_items_mod

    def test_canonical_tracker_url_host_agnostic_shapes_and_negatives(self):
        wi_mod = self._work_items_mod()
        canon = wi_mod.canonical_tracker_url

        positive_cases = [
            (
                "https://tracker.example.com/12345/prong/stories/view/67890/",
                "https://tracker.example.com/12345/prong/stories/view/67890",
            ),
            (
                "https://tracker.example.com/12345/prong/tasks/view/11223#comment",
                "https://tracker.example.com/12345/prong/tasks/view/11223",
            ),
            (
                "https://tracker.example.com/12345/bugtrace/bugs/view/500",
                "https://tracker.example.com/12345/bugtrace/bugs/view/500",
            ),
            (
                "https://tracker.example.com/12345/bugtrace/bugs/view?bug_id=500&from=share",
                "https://tracker.example.com/12345/bugtrace/bugs/view/500",
            ),
            (
                "https://tracker.example.com/proj/bug_detail?foo=1&bug_id=9876#top",
                "https://tracker.example.com/proj/bug_detail?bug_id=9876",
            ),
            (
                "https://tracker.example.com/proj/bug_detail/index?id=4321&tab=history",
                "https://tracker.example.com/proj/bug_detail/index?id=4321",
            ),
            (
                "https://tracker.example.com/issues/777/",
                "https://tracker.example.com/issues/777",
            ),
            (
                "https://tracker.example.com/organizations/acme/issues/888?query=all",
                "https://tracker.example.com/organizations/acme/issues/888",
            ),
            (
                "https://code.example.com/org/repo/issues/42/",
                "https://code.example.com/org/repo/issues/42",
            ),
            (
                "https://code.example.com/org/repo/pull/42#discussion",
                "https://code.example.com/org/repo/pull/42",
            ),
            (
                "https://code.example.com/group/sub/-/issues/19/",
                "https://code.example.com/group/sub/-/issues/19",
            ),
            (
                "https://code.example.com/group/sub/-/work_items/20",
                "https://code.example.com/group/sub/-/work_items/20",
            ),
            (
                "https://code.example.com/group/sub/-/merge_requests/21",
                "https://code.example.com/group/sub/-/merge_requests/21",
            ),
        ]
        for raw, expected in positive_cases:
            with self.subTest(raw=raw):
                self.assertEqual(canon(raw), expected)

        negative_cases = [
            None,
            "",
            "ftp://tracker.example.com/issues/1",
            "https://tracker.example.com/12345/bugtrace/bugs/view",
            "https://tracker.example.com/12345/bugtrace/bugs/view?bug_id=abc",
            "https://tracker.example.com/proj/bug_detail",
            "https://tracker.example.com/proj/bug_detail?bug_id=not-a-num",
            "https://tracker.example.com/proj/bug_detail?id=abc",
            "https://code.example.com/org/-/pull/42",
            "https://docs.example.com/guide/issues/123",
            "https://code.example.com/org/repo/-/blob/main/README.md",
            "https://code.example.com/org/repo/issues",
            "https://www.figma.com/design/abc123/Mall-UI",
        ]
        for raw in negative_cases:
            with self.subTest(raw=raw):
                self.assertIsNone(canon(raw))

    def test_find_structural_duplicate_generic_hosts(self):
        wi_mod = self._work_items_mod()
        find_dup = wi_mod.find_structural_duplicate

        canon_item = {
            "_id": "id-1",
            "_alias": "WI-001",
            "status": "ready",
            "bucket": "work",
            "received_at": "2026-12-01T09:00:00Z",
            "links": ["https://tracker.example.com/12345/bugtrace/bugs/view/500"],
            "ref": "ref-1",
        }
        incoming_qs = {
            "_id": "id-2",
            "_alias": "WI-002",
            "status": "intake",
            "bucket": "work",
            "received_at": "2026-12-01T10:00:00Z",
            "summary": "Duplicate of https://tracker.example.com/12345/bugtrace/bugs/view?bug_id=500.",
        }
        hit = find_dup(incoming_qs, [canon_item])
        self.assertIsNotNone(hit)
        self.assertEqual(hit["target"]["_id"], "id-1")
        self.assertEqual(hit["matched"], "https://tracker.example.com/12345/bugtrace/bugs/view/500")

        non_entity_a = {
            "_id": "id-3",
            "_alias": "WI-003",
            "status": "ready",
            "bucket": "work",
            "received_at": "2026-12-01T09:00:00Z",
            "links": [
                "https://docs.example.com/guide/issues/123",
                "https://code.example.com/org/-/pull/42",
                "https://tracker.example.com/proj/bug_detail?bug_id=abc",
            ],
        }
        non_entity_b = {
            "_id": "id-4",
            "_alias": "WI-004",
            "status": "intake",
            "bucket": "work",
            "received_at": "2026-12-01T10:00:00Z",
            "links": [
                "https://docs.example.com/guide/issues/123",
                "https://code.example.com/org/-/pull/42",
                "https://tracker.example.com/proj/bug_detail?bug_id=abc",
            ],
        }
        self.assertIsNone(find_dup(non_entity_b, [non_entity_a]))

    def test_find_structural_duplicate_checks_urls_before_active_linked(self):
        """[WI-1070114b] find_structural_duplicate must not call active_linked on non-matching in_progress items."""
        wi_mod = self._work_items_mod()
        checked_ids: list[str] = []

        def spy_active_linked(candidate: dict) -> bool:
            checked_ids.append(candidate["_id"])
            return True

        unrelated = [
            {
                "_id": f"wi-inprog-{idx}", "_alias": f"WI-IP{idx}",
                "status": "in_progress", "bucket": "work",
                "received_at": "2026-12-01T08:00:00Z",
                "links": [f"https://code.example.com/group/repo/-/issues/{idx}"],
                "ref": f"group/repo#{idx}",
            }
            for idx in range(1, 6)
        ]
        matching = {
            "_id": "wi-inprog-match", "_alias": "WI-MATCH",
            "status": "in_progress", "bucket": "work",
            "received_at": "2026-12-01T08:00:00Z",
            "links": ["https://code.example.com/group/repo/-/issues/264"],
            "ref": "group/repo#264",
        }
        incoming = {
            "_id": "wi-intake-264", "_alias": "WI-IN264",
            "status": "intake", "bucket": "work",
            "received_at": "2026-12-24T08:31:47Z",
            "links": ["https://code.example.com/group/repo/-/issues/264"],
            "ref": "group/repo#264",
        }
        self.assertIsNone(wi_mod.find_structural_duplicate(incoming, unrelated, active_linked=spy_active_linked))
        self.assertEqual(checked_ids, [])

        hit = wi_mod.find_structural_duplicate(incoming, [*unrelated, matching], active_linked=spy_active_linked)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["target"]["_id"], "wi-inprog-match")
        self.assertEqual(checked_ids, ["wi-inprog-match"])


if __name__ == "__main__":
    unittest.main()
