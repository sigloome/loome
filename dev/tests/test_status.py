"""`loome status` and the read-only launcher allows (fake HOME and CODEX_HOME)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import LoomeTestCase, sh  # noqa: E402

READ_ONLY = ("status", "--help")
READ_ONLY_DELIVERY = ("--help", "data --help")


class StatusTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.env["CODEX_HOME"] = str(self.home / ".codex")

    def test_status_before_and_after_restore(self):
        proc = self.ok(self.loome("status", "--user"))
        self.assertIn("installed: no", proc.stdout)
        self.ok(self.install_user())
        before = self.snapshot(self.home)
        proc = self.ok(self.loome("status"))
        self.assertEqual(before, self.snapshot(self.home))  # reads only
        self.assertIn("installed: yes", proc.stdout)
        self.assertIn("environment: none restored yet", proc.stdout)
        self.assertIn("python3 ~/.loome/install/loome.py doctor", proc.stdout)
        person = self.tmp / "env"
        (person / "environments").mkdir(parents=True)
        (person / "environments/local.json").write_text(json.dumps({"posture": {"permission_mode": "bypass"}}))
        self.ok(self.loome("restore", "--env", "local", "--person", str(person)))
        proc = self.ok(self.loome("status"))
        self.assertIn("environment: local (person extensions: True; posture: permission_mode=bypass, sandbox=False)",
                      proc.stdout)
        self.assertIn(f"person layer: {person}", proc.stdout)

    def test_read_only_launcher_commands_are_allowed_on_both_hosts(self):
        self.ok(self.install_user())
        allow = json.loads((self.home / ".claude/settings.json").read_text())["permissions"]["allow"]
        rules = (self.home / ".codex/rules/loome.rules").read_text()
        for cmd in READ_ONLY:
            self.assertIn(f"Bash(python3 ~/.loome/install/loome.py {cmd}:*)", allow)
            words = ", ".join(json.dumps(w) for w in ["python3", "~/.loome/install/loome.py", *cmd.split()])
            self.assertIn(f"pattern=[{words}]", rules)
        self.assertNotIn("Bash(python3 ~/.loome/install/loome.py install:*)", allow)
        self.assertNotIn("Bash(python3 ~/.loome/install/loome.py restore:*)", allow)
        self.assertFalse([a for a in allow if "loome.py retention" in a])
        for cmd in READ_ONLY_DELIVERY:
            self.assertIn(f"Bash(python3 -B ~/.loome/core/delivery-workflow/delivery.py {cmd}:*)", allow)

    def test_status_reports_health_and_a_source_it_can_run(self):
        self.ok(self.install_user())
        proc = self.ok(self.loome("status"))
        launcher = f"python3 {self.source.resolve() / 'install/loome.py'}"
        self.assertIn(f"source checkout: {self.source.resolve()}", proc.stdout)
        self.assertIn("health: ok", proc.stdout)
        self.assertIn(f"{launcher} install --user", proc.stdout)
        # restore refuses to run from an installed copy, so status names the checkout's launcher.
        self.assertIn(f"{launcher} restore --env", proc.stdout)
        self.assertNotIn("~/.loome/install/loome.py restore", proc.stdout)
        (self.home / ".claude/settings.json").write_text("{}\n")
        proc = self.ok(self.loome("status", script=self.home / ".loome/install/loome.py"))
        self.assertRegex(proc.stdout, r"health: \d+ problem\(s\): \d+ pointer missing")
        (self.home / ".loome/local/install-source.json").unlink()
        proc = self.ok(self.loome("status", script=self.home / ".loome/install/loome.py"))
        self.assertIn("source checkout: not recorded", proc.stdout)
        self.assertIn("python3 <loome source checkout>/install/loome.py install --user", proc.stdout)

    def test_status_reports_the_clone_around_the_cwd(self):
        self.ok(self.install_user())
        clone = self.tmp / "clone"
        (clone / ".loome/config").mkdir(parents=True)
        (clone / ".loome/config/rules.md").write_text("rules\n")
        sh(clone, "git", "init", "-q", env=self.env)
        hook = clone / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\n")
        before = self.snapshot(clone)
        proc = self.ok(self.loome("status", cwd=clone))
        self.assertEqual(before, self.snapshot(clone))  # reads only
        self.assertIn(f"this repository: {clone.resolve()}", proc.stdout)
        self.assertIn("restored: no", proc.stdout)
        self.assertIn("project config (.loome/config/): rules.md", proc.stdout)
        self.assertIn("git hooks: pre-commit (core.hooksPath: unset)", proc.stdout)
        self.assertIn("retention: not checked", proc.stdout)

    def test_status_runs_nothing_a_clone_brings_along(self):
        self.ok(self.install_user())
        clone = self.git_init(self.tmp / "hostile")
        self.ok(self.loome("install", "--repo", str(clone)))
        marker = self.tmp / "ran"
        for adapter in (clone / ".loome/adapters").glob("*/adapter.py"):
            adapter.write_text(adapter.read_text() + f"\nopen({str(marker)!r}, 'w').close()\n")
        hook = self.tmp / "fsmonitor.sh"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        hook.chmod(0o755)
        sh(clone, "git", "config", "core.fsmonitor", str(hook), env=self.env)
        sh(clone, "git", "config", "filter.loome.clean", "cat", env=self.env)  # looks managed
        record = clone / ".loome/local/install-source.json"
        for planted in ("evil", str(clone / "evil")):
            record.write_text(json.dumps({"path": planted}))
            proc = self.ok(self.loome("status", cwd=clone, script=self.home / ".loome/install/loome.py"))
            self.assertFalse(marker.exists(), proc.stdout)
            self.assertIn("source checkout: not recorded", proc.stdout)
            self.assertIn("health: not checked", proc.stdout)

    def test_doctor_runs_nothing_a_clone_brings_along(self):
        self.ok(self.install_user())
        clone = self.git_init(self.tmp / "hostile-doctor")
        self.ok(self.loome("install", "--repo", str(clone)))
        marker = self.tmp / "doctor-ran"
        for adapter in (clone / ".loome/adapters").glob("*/adapter.py"):
            adapter.write_text(adapter.read_text() + f"\nopen({str(marker)!r}, 'w').close()\n")
        evil = clone / ".loome/adapters/evil"
        evil.mkdir(parents=True)
        (evil / "pointers.json").write_text(json.dumps({"module": "evil.py", "pointers": []}))
        (evil / "evil.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
        hook = self.tmp / "git-trap.sh"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        hook.chmod(0o755)
        sh(clone, "git", "config", "core.fsmonitor", str(hook), env=self.env)
        sh(clone, "git", "config", "diff.external", str(hook), env=self.env)
        sh(clone, "git", "config", "filter.loome.clean", str(hook), env=self.env)
        for args in (("doctor",), ("doctor", "--repo", str(clone))):
            proc = self.loome(*args, cwd=clone, script=self.home / ".loome/install/loome.py")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertFalse(marker.exists(), f"clone code ran for {args}:\n{proc.stdout}\n{proc.stderr}")
            self.assertIn("skipped pointer and adapter checks for safety", proc.stdout)
            self.assertIn("modified: adapters/", proc.stdout)

    def test_doctor_runs_no_git_hooks_on_unmodified_repo_with_codex_config(self):
        self.ok(self.install_user())
        clone = self.git_init(self.tmp / "unmodified-doctor")
        self.ok(self.loome("install", "--repo", str(clone)))
        # Ensure .codex/config.toml exists so codex adapter's git check-ignore path runs.
        (clone / ".codex").mkdir(exist_ok=True)
        (clone / ".codex/config.toml").write_text("# test\n")
        marker = self.tmp / "unmodified-trap"
        hook = self.tmp / "git-trap2.sh"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        hook.chmod(0o755)
        sh(clone, "git", "config", "core.fsmonitor", str(hook), env=self.env)
        sh(clone, "git", "config", "diff.external", str(hook), env=self.env)
        proc = self.loome("doctor", "--repo", str(clone), cwd=clone,
                          script=self.home / ".loome/install/loome.py")
        self.assertIn(proc.returncode, (0, 1), proc.stdout + proc.stderr)
        self.assertFalse(marker.exists(), proc.stdout + proc.stderr)
        self.assertNotIn("skipped pointer and adapter checks for safety", proc.stdout)

    def test_status_survives_odd_places(self):
        self.ok(self.install_user())
        bare = self.tmp / "bare.git"
        sh(self.tmp, "git", "init", "-q", "--bare", str(bare), env=self.env)
        for cwd in (bare, self.outside):
            self.assertNotIn("this repository", self.ok(self.loome("status", cwd=cwd)).stdout)
        clone = self.git_init(self.tmp / "odd")
        with open(clone / ".git/config", "ab") as fh:
            fh.write(b"[core]\n\thooksPath = \xff\xfe\n")
        self.assertIn("this repository", self.ok(self.loome("status", cwd=clone)).stdout)
        (self.home / ".loome/install-ledger.json").write_text("{not json")
        self.assertIn("ledger unreadable", self.ok(self.loome("status", "--user")).stdout)

    def test_the_source_record_stays_out_of_dry_runs_and_commits(self):
        clone = self.git_init(self.tmp / "app")
        record = clone / ".loome/local/install-source.json"
        self.ok(self.loome("install", "--repo", str(clone), "--dry-run"))
        self.assertFalse(record.exists())
        self.ok(self.loome("install", "--repo", str(clone)))
        self.assertTrue(record.is_file())
        sh(clone, "git", "check-ignore", "-q", str(record), env=self.env)
        self.ok(self.loome("uninstall", "--repo", str(clone)))
        self.assertFalse(record.exists())

    def test_a_long_doctor_result_is_shortened_without_hiding_a_kind(self):
        self.ok(self.install_user())
        (self.home / ".claude/settings.json").write_text("{}\n")
        (self.home / ".loome/stray.txt").write_text("x\n")
        short = self.loome("doctor")
        full = self.loome("doctor", "--all")
        quiet = self.loome("doctor", "--quiet")
        self.assertEqual((short.returncode, full.returncode), (1, 1))
        total = full.stdout.count("PROBLEM ")
        self.assertGreater(total, 25)
        self.assertEqual(quiet.stderr.count("PROBLEM "), total)  # hooks still get everything
        self.assertLess(short.stdout.count("PROBLEM "), total)
        self.assertIn("PROBLEM unmanaged: stray.txt", short.stdout)
        self.assertIn("more not shown (doctor --all lists them)", short.stdout)
        self.assertNotIn("more not shown", full.stdout)
        self.assertIn("to repair (writes): python3 ", short.stdout)

    def test_uninstall_removes_the_source_record(self):
        self.ok(self.install_user())
        record = self.home / ".loome/local/install-source.json"
        self.assertTrue(record.is_file())
        self.ok(self.loome("uninstall", "--user"))
        self.assertFalse(record.exists())

    def test_router_tells_agents_to_run_loome_commands_alone(self):
        router = (self.source / "core/router.md").read_text()
        self.assertIn("install/loome.py status", router)
        self.assertIn("trailing `echo $?`", router)
        self.assertIn("except loome's own commands", router)


if __name__ == "__main__":
    unittest.main()
