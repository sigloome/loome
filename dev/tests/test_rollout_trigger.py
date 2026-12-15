"""Tests for Step 10: rollout to standard@1, default agent-cron trigger in init & skill,
and PS-1 silence when all pipeline stages are off.

Uses fake HOME / CODEX_HOME / CLAUDE_CONFIG_DIR and temporary repos only.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase, sh  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "install"))
from loome_install.init import _reconcile_trigger_note  # noqa: E402

DELIVERY_DIR = REPO / "core" / "delivery-workflow"
DELIVERY_CLI = DELIVERY_DIR / "delivery.py"

IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


class RolloutAndTriggerTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.env = dict(self.env, **IDENTITY)
        self.code = self.home / "code"
        self.code.mkdir(parents=True, exist_ok=True)

    def _make_project(self, name: str, project_json: dict | None = None) -> Path:
        repo = self.git_init(self.code / name)
        if project_json is not None:
            cfg = repo / ".loome" / "config" / "project.json"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(json.dumps(project_json, indent=2) + "\n", encoding="utf-8")
            sh(repo, "git", "add", "-A", env=self.env)
            sh(repo, "git", "commit", "-qm", "init project config", env=self.env)
        return repo

    def test_loome_project_json_resolves_standard_v1_cleanly(self):
        # Verify via CLI against fake HOME (no real user env leaking in).
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "--config", str(REPO / "dev" / "loome-project.json"),
             "pipeline", "status"],
            cwd=REPO,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        envelope = json.loads(proc.stdout)
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["warnings"], [])
        data = envelope["data"]
        self.assertEqual(data["errors"], [])
        self.assertEqual(data["preset"]["id"], "standard@1")
        self.assertEqual(data["preset"]["source"], "project")
        self.assertEqual(
            {stage: info["mode"] for stage, info in data["stages"].items()},
            {
                "signals": "observe",
                "grouping": "observe",
                "intake": "observe",
                "decisions": "observe",
                "checks": "suggest",
                "review_selection": "suggest",
                "merge_check": "observe",
                "regression": "observe",
                "report": "suggest",
            },
        )

    def test_init_minimal_and_all_off_override_are_silent_ps1(self):
        proj = self._make_project(
            "minimal-proj",
            {"delivery": {"project": "minimal-proj", "pipeline": {"preset": "minimal@1"}}},
        )
        p = self.loome("init", "--to", str(proj), "--yes")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("reconcile trigger", p.stdout)
        self.assertNotIn("reconciling-feedback", p.stdout)
        ans_path = proj / ".git" / "loome" / "init-answers.json"
        if ans_path.is_file():
            self.assertNotIn("reconcile_trigger", json.loads(ans_path.read_text(encoding="utf-8")))
        self.ok(self.loome("doctor", "--user"))

        # Non-minimal preset with every stage explicitly overridden to "off" must also stay silent (PS-1).
        all_off_stages = {
            stage: {"mode": "off"}
            for stage in (
                "signals", "grouping", "intake", "decisions", "checks",
                "review_selection", "merge_check", "regression", "report",
            )
        }
        proj_off = self._make_project(
            "all-off-proj",
            {"delivery": {"project": "all-off-proj", "pipeline": {
                "preset": "standard@1",
                "stages": all_off_stages,
            }}},
        )
        p_off = self.loome("init", "--to", str(proj_off), "--yes")
        self.assertEqual(p_off.returncode, 0, p_off.stdout + p_off.stderr)
        self.assertNotIn("reconcile trigger", p_off.stdout)
        self.assertNotIn("reconciling-feedback", p_off.stdout)
        self.ok(self.loome("doctor", "--user"))

    def test_init_active_pipeline_defaults_to_agent_cron_and_respects_ps1_on_downgrade(self):
        proj = self._make_project(
            "active-proj",
            {"delivery": {"project": "demo-app", "pipeline": {"preset": "standard@1"}}},
        )
        p1 = self.loome("init", "--to", str(proj), "--yes")
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        self.assertIn("reconcile trigger (agent-cron, default)", p1.stdout)
        self.assertIn('Run the reconciling-feedback skill for demo-app.', p1.stdout)
        ans_path = proj / ".git" / "loome" / "init-answers.json"
        self.assertTrue(ans_path.is_file())
        saved = json.loads(ans_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["reconcile_trigger"], "agent-cron")
        # Never creates OS launchd plist automatically.
        self.assertFalse((self.home / "Library" / "LaunchAgents").exists())
        self.ok(self.loome("doctor", "--user"))

        # Plain rerun stays idempotent and keeps the same summary line.
        p2 = self.loome("init", "--to", str(proj), "--yes")
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertIn("reconcile trigger (agent-cron, default)", p2.stdout)

        # Downgrading back to minimal@1 silences trigger output (PS-1).
        cfg = proj / ".loome" / "config" / "project.json"
        cfg.write_text(json.dumps({"delivery": {"project": "demo-app", "pipeline": {"preset": "minimal@1"}}}) + "\n",
                       encoding="utf-8")
        sh(proj, "git", "add", "-A", env=self.env)
        sh(proj, "git", "commit", "-qm", "downgrade to minimal", env=self.env)
        p3 = self.loome("init", "--to", str(proj), "--yes")
        self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
        self.assertNotIn("reconcile trigger", p3.stdout)
        self.ok(self.loome("doctor", "--user"))

    def test_cron_print_only_escapes_percent_and_refuses_multiline_paths(self):
        """[IT-5c37d79f] A literal percent or newline must not start a second command."""
        line = _reconcile_trigger_note("cron", "safe-name", self.code / "team 80%")
        self.assertIn(r"team 80\%", line)
        self.assertIn("0 9 * * * cd ", line)
        for name in ("team\nother", "team\rother"):
            with self.subTest(name=name):
                note = _reconcile_trigger_note("cron", "safe-name", self.code / name)
                self.assertIn("Cannot print a crontab entry", note)
                self.assertNotIn("0 9 * * * cd ", note)

    def test_init_reconcile_trigger_modes_override_and_answers_file(self):
        proj = self._make_project("flag-proj", {"delivery": {"project": "flag-proj"}})

        # Explicit agent-cron on minimal project prints prompt and saves choice.
        p_agent = self.loome("init", "--to", str(proj), "--yes", "--reconcile-trigger", "agent-cron")
        self.assertEqual(p_agent.returncode, 0, p_agent.stdout + p_agent.stderr)
        self.assertIn("reconcile trigger (agent-cron, default)", p_agent.stdout)
        self.assertIn("Run the reconciling-feedback skill for flag-proj.", p_agent.stdout)
        ans_path = proj / ".git" / "loome" / "init-answers.json"
        self.assertEqual(json.loads(ans_path.read_text(encoding="utf-8"))["reconcile_trigger"], "agent-cron")

        # Switching to launchd prints command/plist hint and NEVER installs LaunchAgents.
        p_launchd = self.loome("init", "--to", str(proj), "--yes", "--reconcile-trigger", "launchd")
        self.assertEqual(p_launchd.returncode, 0, p_launchd.stdout + p_launchd.stderr)
        self.assertIn("reconcile trigger (launchd, print only", p_launchd.stdout)
        self.assertIn("launchctl load -w ~/Library/LaunchAgents/com.loome.reconcile.plist", p_launchd.stdout)
        self.assertIn("feedback reconcile", p_launchd.stdout)
        self.assertIn(f"WorkingDirectory {proj.resolve()}", p_launchd.stdout)
        # IT-5c37d79f: fixed local checks stay outside the model-task scheduler.
        self.assertNotIn("run start", p_launchd.stdout)
        self.assertFalse((self.home / "Library" / "LaunchAgents").exists())
        self.assertEqual(json.loads(ans_path.read_text(encoding="utf-8"))["reconcile_trigger"], "launchd")

        # Passing via --answers file works for cron.
        answers_file = self.tmp / "answers.json"
        answers_file.write_text(json.dumps({"reconcile_trigger": "cron"}), encoding="utf-8")
        p_cron = self.loome("init", "--to", str(proj), "--yes", "--answers", str(answers_file))
        self.assertEqual(p_cron.returncode, 0, p_cron.stdout + p_cron.stderr)
        self.assertIn("reconcile trigger (cron, print only", p_cron.stdout)
        self.assertIn("crontab -e", p_cron.stdout)
        self.assertIn("0 9 * * * cd ", p_cron.stdout)
        self.assertIn("feedback reconcile", p_cron.stdout)
        self.assertNotIn("run start", p_cron.stdout)
        self.assertEqual(json.loads(ans_path.read_text(encoding="utf-8"))["reconcile_trigger"], "cron")

        # Invalid reconcile_trigger in --answers JSON exits 2 via _validate_answers.
        bad_answers = self.tmp / "bad-trigger-answers.json"
        bad_answers.write_text(json.dumps({"reconcile_trigger": "bogus"}), encoding="utf-8")
        p_bad_ans = self.loome("init", "--to", str(proj), "--yes", "--answers", str(bad_answers))
        self.assertEqual(p_bad_ans.returncode, 2, p_bad_ans.stdout + p_bad_ans.stderr)
        self.assertIn("reconcile_trigger", p_bad_ans.stderr)

        # Switching to manual works cleanly.
        p_manual = self.loome("init", "--to", str(proj), "--yes", "--reconcile-trigger", "manual")
        self.assertEqual(p_manual.returncode, 0, p_manual.stdout + p_manual.stderr)
        self.assertIn("reconcile trigger (manual)", p_manual.stdout)
        self.assertIn("on demand", p_manual.stdout)
        self.assertEqual(json.loads(ans_path.read_text(encoding="utf-8"))["reconcile_trigger"], "manual")

        # Invalid trigger value is rejected with exit 2.
        p_bad = self.loome("init", "--to", str(proj), "--yes", "--reconcile-trigger", "bogus")
        self.assertEqual(p_bad.returncode, 2, p_bad.stdout + p_bad.stderr)

        self.ok(self.loome("doctor", "--user"))

    def test_reconciling_feedback_skill_has_agent_cron_default_and_draft_send(self):
        skill_path = REPO / "core" / "skills" / "reconciling-feedback" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        self.assertIn("feedback draft <fp>", text)
        self.assertIn("feedback send <fp> --confirm", text)
        self.assertIn("Agent cronjob / host scheduled task (Default, recommended)", text)
        self.assertIn("Run the reconciling-feedback skill for <project>.", text)
        self.assertIn("--reconcile-trigger", text)
        # Agent cronjob must appear before launchd and cron in the Trigger setup list.
        trigger_sec = text.split("## Trigger setup", 1)[1]
        self.assertLess(trigger_sec.index("1. **Agent cronjob"), trigger_sec.index("2. **macOS `launchd`"))
        self.assertLess(trigger_sec.index("2. **macOS `launchd`"), trigger_sec.index("3. **`cron`"))
        for cid in ("RT-1", "RT-2", "RT-3", "CD-1", "RC-5"):
            self.assertIn(f"| {cid} |", text)
        # Core layer names no specific host tool (AGENTS.md).
        for host_name in ("Claude", "Codex", "Antigravity"):
            self.assertNotIn(host_name, text)

    def _scheduled_tests_cfg(self, full_suite: str = "scheduled") -> dict:
        cfg = {
            "files": ["tests/test_*.py"],
            "commands": {"files": "python3 -m unittest {files}", "full": "sh dev/check.sh --full"},
            "full_suite": full_suite,
        }
        if full_suite == "scheduled":
            cfg["schedule"] = "daily"
        return cfg

    def test_init_test_trigger_silent_without_scheduled_repo_or_flag(self):
        proj = self._make_project(
            "onmerge-tests-proj",
            {"delivery": {
                "project": "onmerge-tests-proj",
                "pipeline": {"preset": "minimal@1"},
                "tests": {"app": self._scheduled_tests_cfg("on_merge")},
            }},
        )
        p = self.loome("init", "--to", str(proj), "--yes")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("test trigger", p.stdout)
        ans_path = proj / ".git" / "loome" / "init-answers.json"
        if ans_path.is_file():
            self.assertNotIn("test_trigger", json.loads(ans_path.read_text(encoding="utf-8")))
        self.assertFalse((self.home / "Library" / "LaunchAgents").exists())
        self.ok(self.loome("doctor", "--user"))

    def test_init_test_trigger_activates_persists_coexists_and_silences_on_change(self):
        proj = self._make_project(
            "sched-tests-proj",
            {"delivery": {
                "project": "sched-tests-proj",
                "pipeline": {"preset": "standard@1"},
                "tests": {"app": self._scheduled_tests_cfg("scheduled")},
            }},
        )
        p1 = self.loome("init", "--to", str(proj), "--yes")
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        self.assertIn("reconcile trigger (agent-cron, default)", p1.stdout)
        self.assertIn("test trigger [app] (agent-cron, default)", p1.stdout)
        self.assertIn("sh dev/check.sh --full", p1.stdout)
        self.assertIn("delivery.py test trigger --repo app --mode agent-cron", p1.stdout)
        ans_path = proj / ".git" / "loome" / "init-answers.json"
        saved = json.loads(ans_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["reconcile_trigger"], "agent-cron")
        self.assertEqual(saved["test_trigger"], "agent-cron")
        self.assertFalse((self.home / "Library" / "LaunchAgents").exists())

        # Override to launchd, verify persistence on a plain rerun, and verify no plist installed.
        p2 = self.loome("init", "--to", str(proj), "--yes", "--test-trigger", "launchd")
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertIn("test trigger [app] (launchd, print only", p2.stdout)
        self.assertIn("com.loome.test.app.plist", p2.stdout)
        self.assertIn("delivery.py test trigger --repo app --mode launchd", p2.stdout)
        self.assertFalse((self.home / "Library" / "LaunchAgents").exists())
        saved2 = json.loads(ans_path.read_text(encoding="utf-8"))
        self.assertEqual(saved2["reconcile_trigger"], "agent-cron")
        self.assertEqual(saved2["test_trigger"], "launchd")

        # Plain rerun keeps saved launchd choice.
        p3 = self.loome("init", "--to", str(proj), "--yes")
        self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
        self.assertIn("test trigger [app] (launchd, print only", p3.stdout)

        # Reverse coexistence: overriding --reconcile-trigger preserves existing saved test_trigger.
        p3b = self.loome("init", "--to", str(proj), "--yes", "--reconcile-trigger", "cron")
        self.assertEqual(p3b.returncode, 0, p3b.stdout + p3b.stderr)
        self.assertIn("reconcile trigger (cron, print only", p3b.stdout)
        self.assertIn("test trigger [app] (launchd, print only", p3b.stdout)
        saved3b = json.loads(ans_path.read_text(encoding="utf-8"))
        self.assertEqual(saved3b["reconcile_trigger"], "cron")
        self.assertEqual(saved3b["test_trigger"], "launchd")

        # Switching full_suite away from scheduled silences test trigger note.
        cfg = proj / ".loome" / "config" / "project.json"
        cfg.write_text(json.dumps({"delivery": {
            "project": "sched-tests-proj",
            "pipeline": {"preset": "minimal@1"},
            "tests": {"app": self._scheduled_tests_cfg("manual")},
        }}) + "\n", encoding="utf-8")
        sh(proj, "git", "add", "-A", env=self.env)
        sh(proj, "git", "commit", "-qm", "switch tests to manual", env=self.env)
        p4 = self.loome("init", "--to", str(proj), "--yes")
        self.assertEqual(p4.returncode, 0, p4.stdout + p4.stderr)
        self.assertNotIn("test trigger", p4.stdout)
        self.ok(self.loome("doctor", "--user"))

    def test_init_test_trigger_explicit_modes_answers_and_validation(self):
        proj = self._make_project("explicit-test-trigger", {"delivery": {"project": "explicit-test-trigger"}})
        ans_path = proj / ".git" / "loome" / "init-answers.json"

        # Explicit cron via CLI flag when no repo is scheduled yet prints generic print-only note.
        p_cron = self.loome("init", "--to", str(proj), "--yes", "--test-trigger", "cron")
        self.assertEqual(p_cron.returncode, 0, p_cron.stdout + p_cron.stderr)
        self.assertIn("test trigger (cron, print only", p_cron.stdout)
        self.assertIn("delivery.py test trigger --repo <repo> --mode cron", p_cron.stdout)
        self.assertEqual(json.loads(ans_path.read_text(encoding="utf-8"))["test_trigger"], "cron")

        # Manual via --answers JSON file.
        answers_file = self.tmp / "test-trigger-answers.json"
        answers_file.write_text(json.dumps({"test_trigger": "manual"}), encoding="utf-8")
        p_man = self.loome("init", "--to", str(proj), "--yes", "--answers", str(answers_file))
        self.assertEqual(p_man.returncode, 0, p_man.stdout + p_man.stderr)
        self.assertIn("test trigger (manual)", p_man.stdout)
        self.assertEqual(json.loads(ans_path.read_text(encoding="utf-8"))["test_trigger"], "manual")

        # Invalid test_trigger in --answers JSON exits 2.
        bad_answers = self.tmp / "bad-test-trigger-answers.json"
        bad_answers.write_text(json.dumps({"test_trigger": "bogus"}), encoding="utf-8")
        p_bad_ans = self.loome("init", "--to", str(proj), "--yes", "--answers", str(bad_answers))
        self.assertEqual(p_bad_ans.returncode, 2, p_bad_ans.stdout + p_bad_ans.stderr)
        self.assertIn("test_trigger", p_bad_ans.stderr)

        # Invalid CLI flag exits 2.
        p_bad = self.loome("init", "--to", str(proj), "--yes", "--test-trigger", "bogus")
        self.assertEqual(p_bad.returncode, 2, p_bad.stdout + p_bad.stderr)
        self.assertFalse((self.home / "Library" / "LaunchAgents").exists())
        self.ok(self.loome("doctor", "--user"))

    def test_scheduled_test_trigger_docs(self):
        tests_doc = (REPO / "core" / "delivery-workflow" / "docs" / "tests.md").read_text(encoding="utf-8")
        for cid in ("TT-1", "TT-2", "TT-3"):
            self.assertIn(f"| {cid} |", tests_doc)
        self.assertIn("delivery.py test trigger", tests_doc)
        for host_name in ("Claude", "Codex", "Antigravity"):
            self.assertNotIn(host_name, tests_doc)


if __name__ == "__main__":
    unittest.main()
