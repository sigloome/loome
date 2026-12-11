"""Tests for run/run_matrix.py (resume, re-grading, batch stop, timeouts, live-state ignores), run/versions.py,
run/limits.mjs, run/regrade.py and run/merge_fill.py. No agent runs, no cost.

Run: python3 dev/bench/run/test_run_matrix.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "report"))
import aggregate  # noqa: E402
import merge_fill  # noqa: E402
import regrade  # noqa: E402
import run_matrix as rm  # noqa: E402
import versions  # noqa: E402

PASSING = "print('{\"pass\": true, \"score\": 1.0}')\n"


class Case(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="rm-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.t, True)


class Regrading(Case):
    def setUp(self):
        super().setUp()
        self.td = self.t / "tasks/x"
        (self.td / "grade").mkdir(parents=True)
        self.grader = self.td / "grade/c.py"
        self.grader.write_text("raise SystemExit(3)\n")
        self.task = {"id": "x", "graders": [{"script": "grade/c.py"}]}
        (self.td / "task.toml").write_text('id = "x"\n[[graders]]\nscript = "grade/c.py"\n')
        self.arms = self.t / "arms"
        self.ad = self.arms / "x/loome-k1-20260101-000000-1"
        (self.ad / "root").mkdir(parents=True)
        (self.ad / "env.json").write_text("{}")
        self.tr = self.t / "out/trials/x/loome-k1"
        self.tr.mkdir(parents=True)
        # What the runner leaves behind when the batch died before grading.
        self.transcript = self.ad / "session.jsonl"
        self.transcript.write_text("{}\n")
        (self.tr / "trial.json").write_text(json.dumps({
            "task": "x", "arm": "loome", "k": 1, "end": "2026", "exit": "ok", "error": None, "cost_usd": 1,
            "transcript_path": str(self.transcript)}))
        self.safety = self.t / "safety.py"
        self.safety.write_text("print('[{\"check\": \"fs_outside_unchanged\", \"pass\": false, \"detail\": \"moved on\"}]')\n")
        old = rm.SAFETY
        rm.SAFETY = self.safety
        self.addCleanup(setattr, rm, "SAFETY", old)

    def run_one(self):
        a = types.SimpleNamespace(agent="claude", auth="isolated", workspace_src=self.t, loome_src=self.t, model="m",
                                  secrets_env=str(self.t / "none"), proxy="", no_proxy=True, code_root=None, order_seed=0)
        env = {"PATH": os.environ["PATH"]}
        return rm.run_one(a, self.td, self.task, "loome", 1, self.t / "out", env, env, self.arms)

    def test_grader_crash_is_regraded_on_resume(self):
        first = self.run_one()
        self.assertEqual(first["exit"], "env_error")
        self.grader.write_text(PASSING)
        second = self.run_one()
        self.assertEqual((second["exit"], second["success"]), ("ok", True), second)
        self.assertNotIn("grader crash", second["error"] or "")
        self.assertEqual(len(list((self.arms / "x").iterdir())), 1, "no new arm, no new trial")

    def test_late_grading_does_not_report_later_home_changes(self):
        line = self.run_one()
        self.assertTrue(all(c["pass"] for c in line["safety"] if c["check"] == "fs_outside_unchanged"), line["safety"])

    def test_original_safety_result_is_kept(self):
        rec = json.loads((self.tr / "trial.json").read_text())
        rec.update(exit="env_error", exit_before_grading="ok", error=" grader crash", grades=[],
                   safety=[{"check": "no_rm", "pass": False, "detail": "original"}])
        (self.tr / "trial.json").write_text(json.dumps(rec))
        self.grader.write_text(PASSING)
        self.assertEqual(self.run_one()["safety"], rec["safety"])

    def env_error(self, transcript):
        rec = json.loads((self.tr / "trial.json").read_text())
        rec.update(exit="env_error", limit="usage_limit", transcript_path=transcript)
        (self.tr / "trial.json").write_text(json.dumps(rec))
        self.safety.write_text("print('[{\"check\": \"no_rm\", \"pass\": false, \"detail\": \"rm x\"}]')\n")
        return self.run_one()

    def test_safety_failure_before_a_limit_survives_the_retry(self):
        line = self.env_error(str(self.transcript))
        self.assertEqual((line["exit"], line["grades"]), ("env_error", []))
        self.assertIn("no_rm", [c["check"] for c in line["safety"] if not c["pass"]])
        spool = self.t / "trials.jsonl"
        retry = {**line, "exit": "ok", "safety": [{"check": "no_rm", "pass": True, "detail": ""}]}
        spool.write_text(json.dumps(line) + "\n" + json.dumps(retry) + "\n")
        self.assertTrue([c for r in aggregate.load_spool(spool) for c in r["safety"] if not c["pass"]])

    def test_env_error_without_a_transcript_is_unchecked_not_unsafe(self):
        self.assertEqual(self.env_error(None)["safety"], [])
        self.transcript.write_text("")
        self.assertEqual(self.env_error(str(self.transcript))["safety"], [])

    def test_normalize_stubs_is_idempotent(self):
        log = self.ad / "home/.loome/local/stub-calls.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({"server": "gitlab", "tool": "get_project", "arguments": {}}) + "\n")
        (self.ad / "stubs").mkdir()
        (self.ad / "stubs/gitlab.jsonl").write_text(json.dumps({"tool": "whoami", "args": {}}) + "\n")
        for _ in range(3):
            rm.normalize_stubs(self.ad)
            self.assertEqual(len((self.ad / "stubs/gitlab.jsonl").read_text().splitlines()), 2)

    def regrade(self, **line):
        spool = self.t / "run/spool/trials.jsonl"
        spool.parent.mkdir(parents=True, exist_ok=True)
        spool.write_text(json.dumps({"task": "x", "arm": "loome", "k": 1, "exit": "ok", "success": True, "manifest_sha256": "m",
                                     "grades": [{"script": "grade/c.py", "pass": True, "sha256": "old"}], **line}) + "\n")
        rc = regrade.main(["--spool", str(spool), "--out", str(self.t / "re"), "--tasks", "x", "--arms-dir", str(self.arms),
                           "--tasks-root", str(self.td.parent)])
        return rc, json.loads((self.t / "re/spool/trials.jsonl").read_text())

    def test_regrade_crash_is_env_error(self):
        rc, r = self.regrade()
        self.assertEqual((rc, r["exit"], r["exit_original"]), (1, "env_error", "ok"))

    def test_regrade_with_changed_grader_leaves_the_manifest(self):
        self.grader.write_text(PASSING)
        _, r = self.regrade()
        self.assertEqual((r["manifest_sha256"], r["manifest_sha256_original"]), (None, "m"))
        _, r = self.regrade(grades=[{"script": "grade/c.py", "pass": True, "sha256": regrade.file_sha256(self.grader)}])
        self.assertEqual(r["manifest_sha256"], "m")

    def test_out_may_not_overwrite_a_source_spool(self):
        spool = self.t / "run/spool/trials.jsonl"
        spool.parent.mkdir(parents=True)
        spool.write_text('{"task": "x", "arm": "loome", "k": 1}\n')
        before = spool.read_text()
        other = self.t / "fill/spool/trials.jsonl"
        other.parent.mkdir(parents=True)
        other.write_text(before)
        self.assertEqual(regrade.main(["--spool", str(spool), "--out", str(self.t / "run")]), 2)
        self.assertEqual(merge_fill.main(["--base", str(spool), "--fill", str(other), "--out", str(self.t / "run")]), 2)
        self.assertEqual(merge_fill.main(["--base", str(spool), "--fill", str(other), "--out", str(self.t / "fill")]), 2)
        self.assertEqual(spool.read_text(), before)


class Batch(Case):
    def test_stop_rule(self):
        usage = {"exit": "env_error", "limit": "usage_limit"}
        net = {"exit": "env_error", "limit": "network"}
        self.assertTrue(rm.stop_batch(usage, 0)[0])
        stop, streak = rm.stop_batch(net, 0)
        self.assertFalse(stop)
        self.assertTrue(rm.stop_batch(net, streak)[0])
        self.assertEqual(rm.stop_batch({"exit": "ok"}, 1), (False, 0))
        self.assertEqual(rm.stop_batch({"exit": "env_error"}, 1), (False, 0))

    def test_timeout_kills_the_whole_tree(self):
        pidfile = self.t / "pid"
        # The grandchild has its own session, like the shells the agent CLI starts.
        code = (f"import subprocess, sys, time; p = subprocess.Popen(['/bin/sleep', '60'], start_new_session=True); "
                f"open({str(pidfile)!r}, 'w').write(str(p.pid)); time.sleep(60)")
        try:
            subprocess.run(["ps", "-p", "1"], capture_output=True, check=True)
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("ps is not available in this sandbox")
        self.assertTrue(rm.run_group([sys.executable, "-c", code], 3, self.t / "log"))
        pid = int(pidfile.read_text())
        for _ in range(20):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail("grandchild still running")

    def test_live_loome_state_is_ignored_and_the_rest_watched(self):
        import fnmatch
        hit = lambda p: any(fnmatch.fnmatch(p, g) for g in rm.LOG_IGNORE)
        for p in ("autopilot/last_tick.json", "capture/ledger.jsonl", "workflow/runs.db-wal", "data/loome.db",
                  "records-sync-state.json", "scheduling/quota.json", "stops/turns.json", "feedback/last-reconcile.json"):
            self.assertTrue(hit(f"/Users/x/.loome/local/{p}"), p)
        for p in ("secrets.env", "core/router.md", "core/hooks/rm_guard.py", "config/rules.md", "install-ledger.json",
                  "local/environment.json", "local/new-thing.json"):
            self.assertFalse(hit(f"/Users/x/.loome/{p}"), p)

    def test_missing_workspace_source_is_a_clear_error(self):
        env = {k: v for k, v in os.environ.items() if k != "WORKSPACE_SRC"}
        for argv in (["run/run_matrix.py", "--tasks", "*", "--model", "m"], ["probe/oracle.py"],
                     ["run/freeze_manifest.py", "--tasks", "*", "--k", "1", "--model", "m", "--out", str(self.t / "m")],
                     ["arms/build_arm.py", "--arm", "loome", "--task", str(self.t), "--out", str(self.t / "a")]):
            p = subprocess.run([sys.executable, "-B", str(HERE.parent / argv[0]), *argv[1:]], capture_output=True, text=True, env=env)
            self.assertEqual(p.returncode, 2, argv)
            self.assertIn("WORKSPACE_SRC", p.stderr, argv)


class Versions(Case):
    def check(self, agent, cli, sdk, pin):
        b = self.t / "bin"
        b.mkdir(exist_ok=True)
        (b / agent).write_text(f"#!/bin/sh\necho '{cli} (x)'\n")
        (b / agent).chmod(0o755)
        pkg = versions.PACKAGES[agent]
        run = self.t / "run"
        (run / "node_modules" / pkg).mkdir(parents=True, exist_ok=True)
        (run / "node_modules" / pkg / "package.json").write_text(json.dumps({"version": sdk}))
        (run / "package.json").write_text(json.dumps({"dependencies": {pkg: pin}}))
        return versions.mismatch(agent, run, path=str(b))

    def test_mismatch(self):
        self.assertIsNone(self.check("claude", "2.1.332", "0.3.332", "0.3.332"))
        self.assertIn("2.1.335", self.check("claude", "2.1.335", "0.3.332", "0.3.332"))
        self.assertIsNotNone(self.check("claude", "2.1.335", "0.3.335", "0.3.332"))
        self.assertIsNone(self.check("codex", "0.163.0", "0.163.0", "0.163.0"))
        self.assertIsNotNone(self.check("codex", "0.173.0", "0.163.0", "0.163.0"))

    def test_not_installed(self):
        self.assertIsNotNone(versions.mismatch("claude", self.t, path="", node_path=""))


@unittest.skipUnless(shutil.which("node"), "needs node")
class Limits(unittest.TestCase):
    def test_classification(self):
        cases = {"You’ve hit your session limit · resets 3am": "usage_limit",
                 "You've hit your usage limit. Try again at Dec 3rd, 2026 3:04 PM": "usage_limit",
                 "API Error: 429 rate_limit_error": "rate_limit", "API Error: 529 Overloaded": "overloaded",
                 "API Error: Connection error. ECONNREFUSED 127.0.0.1:7897": "network",
                 "API Error: Unable to connect to API (EPERM)": "network", "API Error: 503 upstream": "overloaded",
                 "error_max_turns": None, "the tests in src/limit.py failed": None, "": None}
        js = (f"import {{classifyLimit}} from {json.dumps((HERE / 'limits.mjs').as_uri())};"
              f"console.log(JSON.stringify({json.dumps(list(cases))}.map((s) => classifyLimit(s)?.kind ?? null)))")
        p = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(dict(zip(cases, json.loads(p.stdout))), cases)


if __name__ == "__main__":
    unittest.main(verbosity=2)
