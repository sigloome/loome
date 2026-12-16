"""[IT-5088f73b.AC5] Upgrade session hooks without changing host approvals or sandboxes."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

from test_install import LoomeTestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "delivery-workflow"))
import self_apply  # noqa: E402


class HooksOnlyTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.home / ".loome"
        self.codex = self.home / "separate codex home"
        self.env["CODEX_HOME"] = str(self.codex)
        self.config = self.codex / "config.toml"
        self.hooks = self.codex / "hooks.json"

    def add_hook(self):
        package = self.source / "practices/session-test"
        package.mkdir()
        (package / "pointers.json").write_text(json.dumps({"pointers": [{
            "kind": "hook", "id": "session-test", "event": "stop",
            "command": 'python3 "{loome}/practices/session-test/check.py"',
        }]}))
        (package / "check.py").write_text("print('{}')\n")

    def upgrade(self, *extra):
        return self.install_user("--user", "--hooks-only", *extra)

    def test_self_apply_installs_past_a_foreign_setting_only(self):
        """[IT-2e6c51a1] The real installer: approval_policy stays, the rest lands, a changed managed file stops it."""
        person = self.tmp / "person"
        (person / "environments").mkdir(parents=True)
        (person / "environments/local.json").write_text(json.dumps({
            "posture": {"permission_mode": "bypass", "sandbox": True, "network": True}}))
        self.ok(self.loome("restore", "--env", "local", "--person", str(person)))
        self.config.write_text(self.config.read_text().replace('"never"', '"on-request"'))
        self.add_hook()

        def run(argv, timeout):
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=self.env, cwd=self.home)

        out = self_apply.install(self.source, self.root / "install/loome.py", run)
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(out["host_settings_kept"]), 1, out)
        self.assertIn("approval_policy", out["host_settings_kept"][0])
        self.assertEqual(tomllib.loads(self.config.read_text())["approval_policy"], "on-request")
        self.assertTrue((self.root / "practices/session-test/check.py").is_file())
        (self.root / "core/router.md").write_text("edited by hand")
        out = self_apply.install(self.source, self.root / "install/loome.py", run)
        self.assertEqual((out["ok"], out["code"]), (False, "install_failed"), out)
        self.assertEqual((self.root / "core/router.md").read_text(), "edited by hand")

    def test_upgrade_keeps_manual_settings_and_prior_skips(self):
        person = self.tmp / "person"
        (person / "environments").mkdir(parents=True)
        (person / "environments/local.json").write_text(json.dumps({
            "posture": {"permission_mode": "bypass", "sandbox": True, "network": True}}))
        self.ok(self.loome("restore", "--env", "local", "--person", str(person)))
        profile = self.codex / "local.config.toml"
        for path in (self.config, profile):
            path.write_text(path.read_text().replace('"never"', '"on-request"'))
        self.config.chmod(0o600)
        config = tomllib.loads(self.config.read_text())
        self.assertEqual(config["approval_policy"], "on-request")
        self.assertEqual(config["sandbox_mode"], "workspace-write")
        settings = self.home / ".claude/settings.json"
        claude = json.loads(settings.read_text())
        claude["sandbox"]["excludedCommands"] = ["custom-only"]
        claude["permissions"]["allow"] = ["Read"]
        settings.write_text(json.dumps(claude))
        (self.home / ".agents/skills/loome-doctor").unlink()
        skipped = self.root / "local/skipped-pointers.json"
        skipped.write_text('[ [ ["kind", "prior"] ] ]\n')
        self.add_hook()
        self.assertEqual(self.install_user("--dry-run").returncode, 1)
        before = self.snapshot(self.home)
        dry_run = self.ok(self.upgrade("--dry-run"))
        self.assertIn("dry run", dry_run.stdout)
        self.assertIn("approval_policy", dry_run.stdout)
        self.assertEqual(before, self.snapshot(self.home))
        applied = self.ok(self.upgrade())
        self.assertIn("approval_policy", applied.stdout)
        after = self.snapshot(self.home)
        changed = {f for f in before.keys() | after.keys() if before.get(f) != after.get(f)}
        self.assertEqual(changed, {
            ".loome/install-ledger.json", ".loome/practices/session-test/pointers.json",
            ".loome/practices/session-test/check.py", ".claude/settings.json",
            ".gemini/config/hooks.json", "separate codex home/config.toml",
            "separate codex home/hooks.json",
        })
        updated = tomllib.loads(self.config.read_text())
        state = updated.pop("hooks")["state"]
        self.assertTrue(state[f"{self.hooks}:stop:0:0"]["trusted_hash"].startswith("sha256:"))
        self.assertEqual(updated, config)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        new_claude = json.loads(settings.read_text())
        self.assertIn("Stop", new_claude.pop("hooks"))
        self.assertEqual(new_claude, claude)
        self.assertIn("Stop", json.loads(self.hooks.read_text())["hooks"])
        self.assertIn("Stop", json.loads((self.home / ".gemini/config/hooks.json").read_text())["loome"])
        self.assertIn("0 change(s)", self.ok(self.upgrade()).stdout)
        self.assertEqual(after, self.snapshot(self.home))
        doctor = self.loome("doctor", "--user", script=self.root / "install/loome.py")
        self.assertEqual(doctor.returncode, 1)
        self.assertIn("approval_policy", doctor.stdout + doctor.stderr)
        self.assertNotIn("session-test", doctor.stdout + doctor.stderr)
        self.assertEqual(self.install_user().returncode, 1)
        self.assertEqual(after, self.snapshot(self.home))

    def test_existing_disabled_hook_and_user_trust_follow_their_handlers(self):
        self.add_hook()
        self.ok(self.install_user())
        groups = json.loads(self.hooks.read_text())
        own = {"hooks": [{"type": "command", "command": "user-check"}]}
        groups["hooks"]["Stop"].append(own)
        self.hooks.write_text(json.dumps(groups))
        key = f"{self.hooks}:stop:"
        config = self.config.read_text().replace(
            f'[hooks.state."{key}0:0"]', f'[hooks.state."{key}0:0"]\nenabled = false')
        self.config.write_text(config + f'\n[hooks.state."{key}1:0"]\ntrusted_hash = "user-hash"\n')
        self.config.chmod(0o600)
        self.ok(self.upgrade())
        result = json.loads(self.hooks.read_text())["hooks"]["Stop"]
        self.assertEqual(result, [own, groups["hooks"]["Stop"][0]])
        trust = tomllib.loads(self.config.read_text())["hooks"]["state"]
        self.assertEqual(trust[key + "0:0"], {"trusted_hash": "user-hash"})
        self.assertFalse(trust[key + "1:0"]["enabled"])
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.ok(self.loome("doctor", "--user"))

    def test_only_an_explicit_existing_user_install_is_eligible(self):
        empty = self.snapshot(self.home)
        fresh = self.upgrade()
        self.assertEqual(fresh.returncode, 2)
        self.assertIn("existing user install", fresh.stderr)
        self.assertEqual(empty, self.snapshot(self.home))
        self.ok(self.install_user())
        self.add_hook()
        before = self.snapshot(self.home), self.snapshot(self.repo)
        for args in (("install", "--hooks-only"), ("install", "--repo", str(self.repo), "--hooks-only"),
                     ("install", "--user", "--hooks-only", "--skip-conflicts"),
                     ("uninstall", "--user", "--hooks-only")):
            with self.subTest(args=args):
                result = self.loome(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("--hooks-only", result.stderr)
                self.assertEqual(before, (self.snapshot(self.home), self.snapshot(self.repo)))

    def test_code_hooks_and_trust_conflicts_block_before_writes(self):
        self.ok(self.install_user())
        self.add_hook()
        for path, content in ((self.root / "core/README.md", "local edit\n"),
                              (self.hooks, '{"hooks":{"Stop":"invalid"}}'),
                              (self.config, '[hooks]\nstate = "reserved"\n')):
            with self.subTest(path=path):
                original = path.read_bytes() if path.exists() else None
                path.write_text(content)
                before = self.snapshot(self.home)
                result = self.upgrade()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(path.name, result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(before, self.snapshot(self.home))
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)
