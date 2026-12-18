"""Tests for the Antigravity adapter (App & agy CLI), hook bridge, MCP, CLI settings, and migration.

Every test gets a fresh fake HOME and throwaway git repositories under a
temporary directory. Nothing touches the real home directory or ~/.gemini/config/config.json.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase, sh  # noqa: E402
from test_restore import RestoreTestCase  # noqa: E402


class AntigravityTestCase(LoomeTestCase):
    WITH_CORE_HOOKS = True

    def setUp(self):
        super().setUp()
        self.root = self.home / ".loome"
        self.gemini_cfg = self.home / ".gemini" / "config"
        self.cli_settings = self.home / ".gemini" / "antigravity-cli" / "settings.json"

    def write_json(self, path: Path, data) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n")
        return path

    def doctor(self, *args, cwd=None, env=None):
        return self.loome("doctor", *args, cwd=cwd, script=self.root / "install/loome.py", env=env)

    def run_hook(self, command: str, payload: dict, cwd: Path | None = None):
        # Antigravity starts hooks in the directory containing hooks.json, not the session cwd.
        return subprocess.run(
            ["sh", "-c", command],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=cwd or self.gemini_cfg,
            env=self.env,
        )


class PointerAndHookTests(AntigravityTestCase):
    def test_user_install_writes_skills_hooks_and_cli_permissions(self):
        self.ok(self.install_user())
        # Global skills linked into ~/.gemini/config/skills/ as well as ~/.agents/skills/.
        link = self.gemini_cfg / "skills" / "loome-doctor"
        self.assertEqual(os.readlink(link), "../../../.loome/core/skills/loome-doctor")
        self.assertTrue((link / "SKILL.md").is_file())
        self.assertTrue((self.home / ".agents/skills/loome-doctor/SKILL.md").is_file())
        # Never writes Desktop App's protected config.json.
        self.assertFalse((self.gemini_cfg / "config.json").exists())

        # Hooks live under top-level "loome" with flat SessionStart/PreInvocation/Stop and grouped PreToolUse/PostToolUse.
        hooks = json.loads((self.gemini_cfg / "hooks.json").read_text())["loome"]
        self.assertEqual(sorted(hooks), ["PostToolUse", "PreInvocation", "PreToolUse", "SessionStart", "Stop"])
        self.assertEqual(len(hooks["SessionStart"]), 2)  # [IT-5088f73b.AC1] rules and issue binding
        self.assertIn("command", hooks["SessionStart"][0])
        self.assertNotIn("hooks", hooks["SessionStart"][0])  # flat handler
        self.assertEqual(
            [g["matcher"] for g in hooks["PreToolUse"]],
            [
                "run_command",
                "run_command",
                "view_file|read_file|replace_file_content|edit_file|write_to_file|write_file|"
                "multi_replace_file_content|NotebookEdit|Grep|Glob|run_command",
            ],
        )
        # signal-post-tool runs on PostToolUse while doc-size stays skipped on Antigravity.
        post_cmds = [g["hooks"][0]["command"] for g in hooks["PostToolUse"]]
        self.assertTrue(any("signal_hook.py" in c for c in post_cmds))
        self.assertFalse(any("doc_size.py" in c for c in post_cmds))

        # CLI settings.json is created private (0600) with allow/ask/deny plus root read & secrets deny.
        self.assertEqual(self.cli_settings.stat().st_mode & 0o777, 0o600)
        settings = json.loads(self.cli_settings.read_text())
        perms = settings["permissions"]
        self.assertIn("command(python3 ~/.loome/install/loome.py doctor)", perms["allow"])
        self.assertIn(f"read_file({self.root})", perms["allow"])
        self.assertIn("command(git push)", perms["ask"])
        self.assertIn("command(git push --force)", perms["deny"])
        self.assertIn(f"read_file({self.root}/secrets.env)", perms["deny"])

        # Reinstall is byte-identical, doctor is clean, and uninstall removes everything cleanly.
        before = self.snapshot(self.home)
        self.assertIn("0 change(s)", self.ok(self.install_user()).stdout)
        self.assertEqual(self.snapshot(self.home), before)
        self.ok(self.doctor())
        self.ok(self.loome("uninstall"))
        self.assertFalse((self.home / ".gemini").exists())

    def test_user_hooks_and_settings_preserved_on_install_and_uninstall(self):
        self.write_json(self.gemini_cfg / "hooks.json", {
            "my-hook": {"SessionStart": [{"type": "command", "command": "echo hi"}]}
        })
        self.write_json(self.cli_settings, {
            "model": "Gemini 4",
            "permissions": {"allow": ["command(git status)", "command(make custom)"]},
        })
        self.cli_settings.chmod(0o600)
        self.ok(self.install_user())
        # 0600 file mode is preserved on CLI settings.json.
        self.assertEqual(self.cli_settings.stat().st_mode & 0o777, 0o600)
        hooks = json.loads((self.gemini_cfg / "hooks.json").read_text())
        self.assertIn("my-hook", hooks)
        self.assertIn("loome", hooks)
        perms = json.loads(self.cli_settings.read_text())["permissions"]
        # User's identical rule is not duplicated.
        self.assertEqual(perms["allow"].count("command(git status)"), 1)
        self.ok(self.loome("uninstall"))
        self.assertEqual(self.cli_settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.gemini_cfg / "hooks.json").read_text()),
                         {"my-hook": {"SessionStart": [{"type": "command", "command": "echo hi"}]}})
        self.assertEqual(json.loads(self.cli_settings.read_text()), {
            "model": "Gemini 4",
            "permissions": {"allow": ["command(git status)", "command(make custom)"]},
        })

    def test_session_start_bridge_injects_always_on_and_project_and_mapped_repo_rules(self):
        self.ok(self.install_user())
        cmd = json.loads((self.gemini_cfg / "hooks.json").read_text())["loome"]["SessionStart"][0]["command"]
        # Project repo with team rules in .loome/config/rules.md.
        proj = self.git_init(self.tmp / "proj")
        (proj / ".loome/config").mkdir(parents=True)
        (proj / ".loome/config/rules.md").write_text("- Always use canary-rule-42.\n")
        # Mapped business repo registered in ~/.loome/local/repos.json.
        biz = self.git_init(self.tmp / "biz")
        self.write_json(self.root / "local/repos.json", {"projects": {str(proj): [str(biz)]}})

        for workspace in (proj, biz):
            # Hook process starts in ~/.gemini/config (not workspace), payload gives workspacePaths.
            r = self.run_hook(cmd, {"hookEventName": "SessionStart",
                                    "workspacePaths": [str(workspace)]}, cwd=self.gemini_cfg)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("trash <path>", text)
            self.assertIn("canary-rule-42", text)

        # Removing the install leaves the hook inert (returns {} and exits 0).
        (self.root / "adapters/antigravity/hook_bridge.py").unlink()
        r = self.run_hook(cmd, {"hookEventName": "SessionStart", "workspacePaths": [str(proj)]})
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {}))

    def test_pre_tool_use_bridge_runs_rm_guard_and_commit_gate(self):
        self.ok(self.install_user())
        pre = json.loads((self.gemini_cfg / "hooks.json").read_text())["loome"]["PreToolUse"]
        cmds = [g["hooks"][0]["command"] for g in pre]
        gate_cmd = next(c for c in cmds if "commit_gate.py" in c)
        rm_cmd = next(c for c in cmds if "rm_guard.py" in c)

        # rm-guard blocks rm outside temp dirs with decision: "deny".
        r = self.run_hook(rm_cmd, {
            "hookEventName": "PreToolUse",
            "cwd": str(self.repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /Users/nobody/src"}},
        })
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual(res["decision"], "deny")
        self.assertIn("rm-guard:", res["reason"])

        # rm-guard allows trash and /tmp deletions.
        for safe in ("trash src", "rm -rf /tmp/scratch-file"):
            r = self.run_hook(rm_cmd, {
                "hookEventName": "PreToolUse",
                "cwd": str(self.repo),
                "toolCall": {"name": "run_command", "args": {"CommandLine": safe}},
            })
            self.assertEqual(json.loads(r.stdout)["decision"], "allow", safe)

        # commit-gate allows with hint when no gate-evidence.json exists, and blocks on doc-size BLOCK.
        r = self.run_hook(gate_cmd, {
            "hookEventName": "PreToolUse",
            "cwd": str(self.repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m test"}},
        })
        res = json.loads(r.stdout)
        self.assertEqual(res["decision"], "allow")
        self.assertIn("no gate-evidence.json", res.get("reason", ""))

        (self.repo / ".loome/config").mkdir(parents=True)
        (self.repo / ".loome/config/doc-budget.conf").write_text("block 2 0 0 big.md\n")
        (self.repo / "big.md").write_text("1\n2\n3\n")
        self.git("add", "big.md")
        r = self.run_hook(gate_cmd, {
            "hookEventName": "PreToolUse",
            "cwd": str(self.outside),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m big",
                                                         "Cwd": str(self.repo)}},
        })
        res = json.loads(r.stdout)
        self.assertEqual(res["decision"], "deny")
        self.assertIn("BLOCK big.md", res["reason"])

        # Removing the bridge leaves PreToolUse inert (decision: "allow").
        (self.root / "adapters/antigravity/hook_bridge.py").unlink()
        r = self.run_hook(rm_cmd, {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /Users/nobody/src"}},
        })
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"decision": "allow"}))

    def test_repo_install_hooks_and_optional_agents_md(self):
        self.ok(self.install_repo())
        hooks = json.loads((self.repo / ".agents/hooks.json").read_text())["loome"]
        self.assertEqual(sorted(hooks), ["PostToolUse", "PreInvocation", "PreToolUse", "SessionStart", "Stop"])
        self.assertIn("$(git rev-parse --show-toplevel)/.loome/adapters/antigravity/hook_bridge.py",
                      hooks["SessionStart"][0]["command"])
        # Repo-install rm-guard must still fire even when toolCall.args.Cwd is outside the repo
        # or relative to the workspace root (Antigravity runs hooks in <repo>/.agents/).
        rm_cmd = [g["hooks"][0]["command"] for g in hooks["PreToolUse"]
                  if "rm_guard.py" in g["hooks"][0]["command"]][0]
        r = self.run_hook(rm_cmd, {
            "hookEventName": "PreToolUse",
            "cwd": str(self.repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /Users/nobody/src",
                                                         "Cwd": str(self.outside)}},
        }, cwd=self.repo / ".agents")
        self.assertEqual(json.loads(r.stdout)["decision"], "deny")
        sub = self.repo / "sub"
        sub.mkdir()
        (self.repo / ".loome/config/doc-budget.conf").write_text("block 2 0 0 big.md\n")
        (self.repo / "big.md").write_text("1\n2\n3\n")
        self.git("add", "big.md")
        gate_cmd = [g["hooks"][0]["command"] for g in hooks["PreToolUse"]
                    if "commit_gate.py" in g["hooks"][0]["command"]][0]
        r = self.run_hook(gate_cmd, {
            "hookEventName": "PreToolUse",
            "cwd": str(self.repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m big",
                                                         "Cwd": "sub"}},
        }, cwd=self.repo / ".agents")
        self.assertEqual(json.loads(r.stdout)["decision"], "deny")
        # Repo install with connectors warns until .agents/mcp_config.json is git-ignored.
        self.write_json(self.repo / ".loome/config/connectors.json", {
            "servers": {"probe": {"command": "echo", "args": ["ok"]}}
        })
        self.ok(self.install_repo())
        d = self.ok(self.loome("doctor", "--repo", str(self.repo),
                               script=self.repo / ".loome/install/loome.py"))
        self.assertIn(".agents/mcp_config.json is generated per clone", d.stdout)
        (self.repo / ".gitignore").write_text((self.repo / ".gitignore").read_text()
                                              + "/.agents/mcp_config.json\n")
        d = self.ok(self.loome("doctor", "--repo", str(self.repo),
                               script=self.repo / ".loome/install/loome.py"))
        self.assertNotIn(".agents/mcp_config.json is generated per clone", d.stdout)
        # Repo install writes no ~/.gemini files.
        self.assertFalse((self.home / ".gemini").exists())
        # Optional agents_md block at user scope goes to ~/.gemini/AGENTS.md.
        self.ok(self.install_user())
        self.assertIn("<!-- loome -->", (self.home / ".gemini/AGENTS.md").read_text())
        cfg = self.root / "config/loome.json"
        data = json.loads(cfg.read_text())
        data["agents_md"] = False
        cfg.write_text(json.dumps(data) + "\n")
        self.ok(self.install_user())
        self.assertFalse((self.home / ".gemini/AGENTS.md").exists())
        data["agents_md"] = True
        cfg.write_text(json.dumps(data) + "\n")
        self.ok(self.install_user())
        self.assertIn("<!-- loome -->", (self.home / ".gemini/AGENTS.md").read_text())
        self.ok(self.loome("uninstall"))
        self.assertFalse((self.home / ".gemini/AGENTS.md").exists())

    def test_hook_bridge_stop_file_tools_and_fallback(self):
        bridge = self.source / "adapters/antigravity/hook_bridge.py"
        sys.path.insert(0, str(bridge.parent))
        try:
            import hook_bridge  # noqa: PLC0415
            # File tools translate to loome's standard names and resolve relative Cwd.
            inner, cwd = hook_bridge.to_loome_input("pre_tool_use", {
                "workspacePaths": [str(self.repo)],
                "toolCall": {"name": "replace_file_content",
                             "args": {"TargetFile": "a.py", "Cwd": "nested"}},
            })
            self.assertEqual(inner["tool_name"], "Edit")
            self.assertEqual(inner["tool_input"]["file_path"], "a.py")
            self.assertEqual(cwd, str(self.repo / "nested"))
            # Exit-0 PreToolUse deny/ask and Stop block/stop outputs.
            self.assertEqual(
                hook_bridge.to_antigravity_output("pre_tool_use", 0, json.dumps({
                    "hookSpecificOutput": {"permissionDecision": "ask",
                                           "permissionDecisionReason": "confirm"}
                }), ""),
                {"decision": "ask", "reason": "confirm"},
            )
            self.assertEqual(
                hook_bridge.to_antigravity_output("stop", 0, json.dumps({
                    "decision": "block", "reason": "keep going"
                }), ""),
                {"decision": "continue", "reason": "keep going"},
            )
            self.assertEqual(hook_bridge.to_antigravity_output("stop", 0, "", ""),
                             {"decision": "stop"})
        finally:
            sys.path.remove(str(bridge.parent))
        # Malformed invocation for stop still returns valid {"decision": "stop"}.
        r = subprocess.run([sys.executable, str(bridge), "stop"], input="{}",
                           text=True, capture_output=True, env=self.env)
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"decision": "stop"}))

    def test_t3_provider_hooks_symlink_lifecycle_and_safety(self):
        # Without ~/.t3, user install does not create it.
        self.ok(self.install_user())
        self.assertFalse((self.home / ".t3").exists())

        # Existing T3 Code Antigravity provider configs get hooks.json symlinks (including an
        # otherwise-empty config/ directory whose permissions must survive normalization/uninstall).
        t3_base = self.home / ".t3/userdata/providers/antigravity"
        t3_cfg = t3_base / "prov-hash-1/config"
        self.write_json(t3_cfg / "config.json", {"version": 1})
        t3_empty = t3_base / "prov-hash-empty/config"
        t3_empty.mkdir(parents=True)
        t3_empty.chmod(0o700)
        # Symlinked config/ or provider directories are skipped cleanly.
        t3_linked = t3_base / "prov-hash-linked"
        t3_linked.mkdir(parents=True)
        os.symlink(str(self.gemini_cfg), t3_linked / "config")
        os.symlink(str(t3_base / "prov-hash-1"), t3_base / "prov-hash-symlink")

        # Repo install never touches ~/.t3 provider configs.
        self.ok(self.install_repo())
        self.assertFalse((t3_cfg / "hooks.json").exists())
        self.assertFalse((t3_empty / "hooks.json").exists())

        self.ok(self.install_user())
        expected_target = str((self.gemini_cfg / "hooks.json").resolve())
        for cfg_dir in (t3_cfg, t3_empty):
            link = cfg_dir / "hooks.json"
            self.assertTrue(link.is_symlink())
            self.assertEqual(os.readlink(link), expected_target)
            self.assertTrue(link.is_file())
        self.ok(self.doctor())

        # Reinstall is a no-op (0 changes, byte-identical).
        before = self.snapshot(self.home)
        self.assertIn("0 change(s)", self.ok(self.install_user()).stdout)
        self.assertEqual(self.snapshot(self.home), before)

        # Removing the symlink fails doctor; --hooks-only restores it even past an unrelated
        # non-hook conflict (e.g. a user-owned skill directory in the way).
        link = t3_cfg / "hooks.json"
        link.unlink()
        bad = self.doctor()
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("pointer missing:", bad.stdout)
        self.assertIn("prov-hash-1/config/hooks.json", bad.stdout)
        user_skill = self.gemini_cfg / "skills/loome-doctor"
        user_skill.unlink()
        user_skill.mkdir()
        blocked = self.install_user()
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("install blocked", blocked.stdout)
        self.ok(self.loome("install", "--user", "--hooks-only"))
        self.assertTrue(link.is_symlink())
        self.assertTrue(user_skill.is_dir() and not user_skill.is_symlink())
        user_skill.rmdir()
        self.ok(self.install_user())
        self.ok(self.doctor())

        # A relative symlink pointing to the same hooks.json is recognized as ours and normalized
        # without deleting an otherwise-empty config/ directory or changing its mode.
        empty_link = t3_empty / "hooks.json"
        empty_link.unlink()
        os.symlink(os.path.relpath(self.gemini_cfg / "hooks.json", t3_empty), empty_link)
        self.ok(self.install_user())
        self.assertEqual(os.readlink(empty_link), expected_target)
        self.assertEqual(t3_empty.stat().st_mode & 0o777, 0o700)
        self.ok(self.doctor())

        # Uninstall removes the mirror symlinks while preserving both populated and empty T3 dirs.
        self.ok(self.loome("uninstall"))
        self.assertFalse(link.exists() or link.is_symlink())
        self.assertFalse(empty_link.exists() or empty_link.is_symlink())
        self.assertTrue((t3_cfg / "config.json").is_file())
        self.assertTrue(t3_empty.is_dir())
        self.assertEqual(t3_empty.stat().st_mode & 0o777, 0o700)

    def test_t3_provider_hooks_conflict_does_not_overwrite_user_file(self):
        self.ok(self.install_user())
        t3_cfg = self.home / ".t3/userdata/providers/antigravity/prov-hash-2/config"
        user_hooks = self.write_json(t3_cfg / "hooks.json", {"custom": {}})
        r = self.install_user()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already exists", r.stdout)
        self.assertEqual(json.loads(user_hooks.read_text()), {"custom": {}})
        # --hooks-only also blocks when the hook mirror path itself has a conflict.
        r_hooks = self.loome("install", "--user", "--hooks-only")
        self.assertNotEqual(r_hooks.returncode, 0)
        self.assertIn("already exists", r_hooks.stdout)
        self.assertEqual(json.loads(user_hooks.read_text()), {"custom": {}})

        # A symlink pointing somewhere else is also treated as a conflict.
        other = self.write_json(self.tmp / "other-hooks.json", {"other": {}})
        user_hooks.unlink()
        os.symlink(str(other), user_hooks)
        r = self.install_user()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already exists", r.stdout)
        self.assertEqual(os.readlink(user_hooks), str(other))


class McpAndRestoreTests(RestoreTestCase):
    STDIO = {"command": "npx", "args": ["-y", "gitlab-mcp"],
             "env": {"GITLAB_TOKEN": {"secret": "GITLAB_TOKEN"}, "MODE": {"value": "readonly"}}}
    HTTP = {"url": "https://example.invalid/mcp", "bearer_secret": "REMOTE_TOKEN"}

    def test_mcp_renders_stdio_skips_http_with_doctor_warning(self):
        self.write_json(self.home / ".gemini/config/mcp_config.json", {
            "mcpServers": {"mine": {"command": "echo", "args": ["mine"]}}
        })
        self.write_json(self.home / ".loome/config/connectors.json",
                        {"servers": {"gitlab": self.STDIO, "remote": self.HTTP}})
        self.ok(self.install_user())
        mcp = json.loads((self.home / ".gemini/config/mcp_config.json").read_text())["mcpServers"]
        self.assertEqual(sorted(mcp), ["gitlab", "mine"])
        root = self.home / ".loome"
        self.assertEqual(mcp["gitlab"]["command"], "python3")
        self.assertEqual(mcp["gitlab"]["args"], [
            f"{root}/install/loome.py", "secret-exec", "GITLAB_TOKEN", "--", "npx", "-y", "gitlab-mcp"])
        self.assertEqual(mcp["gitlab"]["env"], {"MODE": "readonly"})
        d = self.ok(self.loome("doctor", script=root / "install/loome.py"))
        self.assertIn("Antigravity skipped HTTP MCP server(s) remote", d.stdout)
        self.ok(self.loome("uninstall"))
        self.assertEqual(json.loads((self.home / ".gemini/config/mcp_config.json").read_text()),
                         {"mcpServers": {"mine": {"command": "echo", "args": ["mine"]}}})

    def test_restore_renders_clone_mcp_posture_trust_and_local_paths(self):
        person = self.make_person(servers={"gitlab": self.STDIO})
        self.write_json(person / "environments/local.json", {
            "posture": {"permission_mode": "bypass", "sandbox": True, "network": True},
            "permissions": {"tools": {"allow": [["gitlab", "get_merge_request"]]}},
        })
        clone = self.make_clone(self.tmp / "clone", servers={"gitlab": self.STDIO})
        self.secrets_file(names=("GITLAB_TOKEN",))
        self.ok(self.restore("--env", "local", "--person", str(person), "--repo", str(clone)))

        # Clone gets .agents/mcp_config.json and git ignores it.
        clone_mcp = json.loads((clone / ".agents/mcp_config.json").read_text())["mcpServers"]
        self.assertIn("gitlab", clone_mcp)
        self.assertEqual(sh(clone, "git", "check-ignore", "-q", ".agents/mcp_config.json",
                            env=self.env, check=False).returncode, 0)

        # Mapped projects in local env get read_file(<proj>) while $HOME and / are rejected.
        proj = self.git_init(self.tmp / "mapped-proj")
        self.write_json(self.home / ".loome/local/repos.json", {
            "projects": {str(proj): [str(clone)], str(self.home): [str(clone)], "/": [str(clone)]}
        })
        self.ok(self.restore("--env", "local", "--person", str(person), "--repo", str(clone)))
        # Re-running restore with posture + trust is byte-identical and preserves 0600 mode.
        settings_path = self.home / ".gemini/antigravity-cli/settings.json"
        before_bytes = settings_path.read_bytes()
        self.ok(self.restore("--env", "local", "--person", str(person), "--repo", str(clone)))
        self.assertEqual(settings_path.read_bytes(), before_bytes)
        self.assertEqual(settings_path.stat().st_mode & 0o777, 0o600)
        settings = json.loads(settings_path.read_text())
        self.assertEqual(settings["toolPermission"], "always-proceed")
        self.assertIs(settings["enableTerminalSandbox"], True)
        self.assertIn("mcp(gitlab/get_merge_request)", settings["permissions"]["allow"])
        self.assertIn(f"write_file({self.home}/.loome/local/data)", settings["permissions"]["allow"])
        self.assertIn(f"read_file({proj})", settings["permissions"]["allow"])
        self.assertNotIn(f"read_file({self.home})", settings["permissions"]["allow"])
        self.assertNotIn("read_file(/)", settings["permissions"]["allow"])
        self.assertIn(str(clone.resolve()), settings["trustedWorkspaces"])

        # accept-edits renders agentMode; ask omits toolPermission/agentMode (CLI strips defaults).
        self.write_json(person / "environments/local.json", {
            "posture": {"permission_mode": "accept-edits", "sandbox": False},
        })
        self.ok(self.restore("--env", "local", "--person", str(person), "--repo", str(clone)))
        settings = json.loads(settings_path.read_text())
        self.assertEqual(settings.get("agentMode"), "accept-edits")
        self.assertNotIn("toolPermission", settings)
        self.assertNotIn("enableTerminalSandbox", settings)

        # Switching to bot removes posture, mapped-project reads, and write_file data grant.
        self.ok(self.restore("--env", "bot", "--person", str(person), "--repo", str(clone)))
        settings = json.loads(settings_path.read_text())
        self.assertNotIn("toolPermission", settings)
        self.assertNotIn("agentMode", settings)
        self.assertNotIn(f"write_file({self.home}/.loome/local/data)", settings["permissions"]["allow"])
        self.assertNotIn(f"read_file({proj})", settings["permissions"]["allow"])

    def test_migrate_config_and_user_from_antigravity(self):
        # Project config: .agents/mcp_config.json, .agents/hooks.json, GEMINI.md.
        self.write_json(self.repo / ".agents/mcp_config.json", {
            "mcpServers": {
                "proj-api": {"command": "npx", "args": ["-y", "proj-mcp"],
                             "env": {"PROJ_TOKEN": "glpat-FAKE1234567890"}},
                "proj-http": {"serverUrl": "https://api.example.invalid/mcp",
                              "headers": {"Authorization": "Bearer FAKEBEARER9999"}},
            }
        })
        self.write_json(self.repo / ".agents/hooks.json", {
            "custom": {"PreToolUse": [{"matcher": "run_command",
                                       "hooks": [{"type": "command", "command": "echo check"}]}]}
        })
        (self.repo / "GEMINI.md").write_text("- Project rule from GEMINI.md.\n")
        dst = self.tmp / "dst-repo"
        dst.mkdir()
        sh(dst, "git", "init", "-q", env=self.env)
        rep = json.loads(self.ok(self.loome("migrate", "config", "--from", str(self.repo),
                                            "--to", str(dst), "--json")).stdout)
        # .agents/hooks.json custom hook is read and reported in migration output.
        all_items = [item["item"] for sec in ("project", "covered", "dropped", "person", "machine")
                     for item in rep.get(sec, [])]
        self.assertTrue(any("hook PreToolUse: echo" in item for item in all_items), all_items)
        servers = json.loads((dst / ".loome/config/connectors.json").read_text())["servers"]
        self.assertEqual(sorted(servers), ["proj-api", "proj-http"])
        self.assertEqual(servers["proj-api"]["env"]["PROJ_TOKEN"], {"secret": "PROJ_TOKEN"})
        self.assertEqual(servers["proj-http"]["bearer_secret"], "PROJ_HTTP_TOKEN")
        self.assertIn("Project rule from GEMINI.md.",
                      (dst / ".loome/config/rules.md").read_text())

        # User config: ~/.gemini/antigravity-cli/settings.json and ~/.gemini/config/mcp_config.json.
        self.write_json(self.home / ".gemini/antigravity-cli/settings.json", {
            "toolPermission": "always-proceed",
            "enableTerminalSandbox": True,
            "permissions": {
                "allow": ["command(make test)", "mcp(proj-api/read)"],
                "ask": ["command(make deploy)"],
            },
        })
        self.write_json(self.home / ".gemini/config/mcp_config.json", {
            "mcpServers": {"my-tool": {"command": "echo", "args": ["ok"]}}
        })
        env_repo = self.tmp / "env-repo"
        env_repo.mkdir()
        self.ok(self.loome("migrate", "user", "--to", str(env_repo)))
        prof = json.loads((env_repo / "environments/local.json").read_text())
        self.assertEqual(prof["posture"], {"permission_mode": "bypass", "sandbox": True})
        self.assertIn(["make", "test"], prof["permissions"]["commands"]["allow"])
        self.assertIn(["make", "deploy"], prof["permissions"]["commands"]["ask"])
        self.assertIn(["proj-api", "read"], prof["permissions"]["tools"]["allow"])
        user_servers = json.loads((env_repo / "connectors.json").read_text())["servers"]
        self.assertIn("my-tool", user_servers)

        # After install + restore, loome-owned rules are skipped while newly added user rules migrate.
        self.ok(self.install_user())
        settings_path = self.home / ".gemini/antigravity-cli/settings.json"
        sdata = json.loads(settings_path.read_text())
        sdata["permissions"]["allow"].append("command(make   extra)")
        settings_path.write_text(json.dumps(sdata, indent=2) + "\n")
        env_repo2 = self.tmp / "env-repo-2"
        env_repo2.mkdir()
        self.ok(self.loome("migrate", "user", "--to", str(env_repo2)))
        prof2 = json.loads((env_repo2 / "environments/local.json").read_text())
        self.assertIn(["make", "extra"], prof2["permissions"]["commands"]["allow"])
        self.assertNotIn(["python3", "~/.loome/install/loome.py", "doctor"],
                         prof2["permissions"]["commands"]["allow"])

    @unittest.skipUnless(shutil.which("agy"), "agy not on PATH")
    def test_mcp_survives_agy_mcp_add_rewrite(self):
        self.write_json(self.home / ".loome/config/connectors.json",
                        {"servers": {"gitlab": self.STDIO}})
        self.ok(self.install_user())
        sh(self.outside, "agy", "mcp", "add", "userone", "echo", "hi", env=self.env)
        listed = sh(self.outside, "agy", "mcp", "list", env=self.env).stdout
        self.assertIn("gitlab", listed)
        self.assertIn("userone", listed)
        self.ok(self.loome("doctor", script=self.home / ".loome/install/loome.py"))
        self.ok(self.loome("uninstall"))
        mcp = json.loads((self.home / ".gemini/config/mcp_config.json").read_text())["mcpServers"]
        self.assertEqual(sorted(mcp), ["userone"])


if __name__ == "__main__":
    unittest.main()
