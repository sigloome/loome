"""[IT-2e6c51a1] One host's permission mode, set apart from the shared posture. Temporary homes only."""

import json
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_environment_profiles import BYPASS, ProfileTestCase  # noqa: E402


class HostPermissionModeTests(ProfileTestCase):
    def setUp(self):
        super().setUp()
        self.files = (self.codex / "config.toml", self.codex_profile("local"))
        self.claude = self.home / ".claude/settings.json"
        self.env_file = self.person / "environments/local.json"

    def configure(self, hosts=None):
        self.profile("local", {"posture": BYPASS, **({"hosts": hosts} if hosts else {})})
        return self.restore("local")

    def codex_values(self):
        out = []
        for path in self.files:
            data = tomllib.loads(path.read_text())
            out.append((data["approval_policy"], data["sandbox_mode"],
                        data["sandbox_workspace_write"]["network_access"]))
        return out

    def test_a_hand_edited_codex_approval_becomes_the_configured_one(self):
        """The owner's on-request stays, the full install stops conflicting, and Claude keeps its mode."""
        self.ok(self.configure())
        self.assertEqual([v[0] for v in self.codex_values()], ["never", "never"])
        claude, network = self.claude.read_bytes(), self.codex_values()[0][1:]
        for path in self.files:
            path.write_text(path.read_text().replace('"never"', '"on-request"'))
        self.assertEqual(self.install_user().returncode, 1)
        self.ok(self.configure({"codex": {"permission_mode": "ask"}}))
        self.assertEqual(self.codex_values(), [("on-request", *network)] * 2)
        self.ok(self.install_user())
        self.ok(self.loome("doctor", "--user"))
        self.assertEqual(self.claude.read_bytes(), claude)

    def test_capturing_this_machine_keeps_the_shared_mode_and_the_override(self):
        """sync writes the machine back to the env repo: codex's value must not become everyone's."""
        self.ok(self.configure({"codex": {"permission_mode": "ask"}}))
        for _ in range(2):
            self.ok(self.loome("migrate", "user", "--to", str(self.person)))
            data = json.loads(self.env_file.read_text())
            self.assertEqual(data["posture"], BYPASS)
            self.assertEqual(data["hosts"]["codex"], {"permission_mode": "ask"})

    def test_capture_never_turns_a_hand_edited_host_value_into_the_shared_mode(self):
        """Tighter and looser: the value the user typed matches the override and was never loome's."""
        for shared, own, typed, claude in (("bypass", "ask", "on-request", "bypassPermissions"),
                                           ("ask", "bypass", "never", "default")):
            with self.subTest(shared=shared):
                self.profile("local", {"posture": dict(BYPASS, permission_mode=shared)})
                self.ok(self.restore("local"))
                for path in self.files:
                    path.write_text("".join(f'approval_policy = "{typed}"\n' if line.startswith("approval_policy")
                                            else line for line in path.read_text().splitlines(True)))
                self.profile("local", {"posture": dict(BYPASS, permission_mode=shared),
                                       "hosts": {"codex": {"permission_mode": own}}})
                self.ok(self.restore("local"))
                for _ in range(2):
                    self.ok(self.loome("migrate", "user", "--to", str(self.person)))
                data = json.loads(self.env_file.read_text())
                self.assertEqual(data["posture"]["permission_mode"], shared)
                self.assertEqual(data["hosts"]["codex"]["permission_mode"], own)
                self.ok(self.restore("local"))
                self.assertEqual(self.settings()["permissions"]["defaultMode"], claude)
                self.assertEqual([v[0] for v in self.codex_values()], [typed] * 2)

    def test_an_override_added_later_in_the_env_repo_keeps_the_captured_shared_mode(self):
        """The shared mode was once captured from codex itself. Then its override arrives through
        the env repo and codex is edited to match: no capture, before or after the restore, may
        change or drop the shared mode. Another captured setting keeps the file in play."""
        base = self.files[0]
        plain = base.read_text() if base.is_file() else ""
        claude_plain = self.claude.read_text() if self.claude.is_file() else "{}"
        for first, shared, own, typed, claude in (
                ("never", "bypass", "ask", "on-request", "bypassPermissions"),
                ("on-request", "ask", "bypass", "never", "default")):
            for restore_first in (False, True):
                with self.subTest(shared=shared, restore_first=restore_first):
                    self.tearDown()
                    self.setUp()
                    base = self.files[0]
                    base.parent.mkdir(parents=True, exist_ok=True)
                    base.write_text(f'approval_policy = "{first}"\n' + plain)
                    settings = json.loads(claude_plain)
                    settings.setdefault("permissions", {}).setdefault("allow", []).append("Bash(mine *)")
                    self.claude.parent.mkdir(parents=True, exist_ok=True)
                    self.claude.write_text(json.dumps(settings))
                    self.profile("local", {})
                    self.ok(self.restore("local"))
                    self.ok(self.loome("migrate", "user", "--to", str(self.person)))
                    data = json.loads(self.env_file.read_text())
                    self.assertEqual(data["posture"]["permission_mode"], shared)
                    data["hosts"] = {**data.get("hosts", {}), "codex": {"permission_mode": own}}
                    self.env_file.write_text(json.dumps(data))
                    base.write_text(base.read_text().replace(f'"{first}"', f'"{typed}"'))
                    if restore_first:
                        self.ok(self.restore("local"))
                    for _ in range(2):
                        self.ok(self.loome("migrate", "user", "--to", str(self.person)))
                        data = json.loads(self.env_file.read_text())
                        self.assertEqual(data.get("posture", {}).get("permission_mode"), shared)
                        self.assertEqual(data["hosts"]["codex"]["permission_mode"], own)
                    self.ok(self.restore("local"))
                    self.assertEqual(self.settings()["permissions"]["defaultMode"], claude)

    def test_a_broken_machine_record_is_an_error_not_the_shared_mode(self):
        self.ok(self.configure({"codex": {"permission_mode": "ask"}}))
        record = self.home / ".loome/local/environment.json"
        good = json.loads(record.read_text())
        for bad in (None, "ask", {"permission_mode": "never"}):
            with self.subTest(bad=bad):
                record.write_text(json.dumps({**good, "hosts": {"codex": bad}}))
                result = self.install_user()
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual([v[0] for v in self.codex_values()], ["on-request"] * 2)

    def test_only_known_modes_hosts_and_the_local_environment(self):
        for hosts in ({"codex": {"permission_mode": "never"}}, {"codex": {"permission_mode": None}},
                      {"nope": {"permission_mode": "ask"}}):
            with self.subTest(hosts=hosts):
                result = self.configure(hosts)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("permission_mode", result.stdout + result.stderr)
        self.profile("bot", {"hosts": {"codex": {"permission_mode": "bypass"}}})
        self.assertNotEqual(self.restore("bot").returncode, 0)
