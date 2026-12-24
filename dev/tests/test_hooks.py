"""Tests for the built-in hooks in core/hooks and their registration.

Registration tests drive the real install with a fake HOME and a fake
CODEX_HOME (see test_install.py). Hook logic is tested by importing the
scripts from this source tree, or by running the installed command strings
through sh, the way the hosts run them.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from test_install import REPO, LoomeTestCase, sh

sys.path.insert(0, str(REPO / "core/hooks"))
import commit_gate  # noqa: E402
import doc_size  # noqa: E402
import hook_timing  # noqa: E402
import signal_hook  # noqa: E402
import rm_guard  # noqa: E402
from loome_install import repos  # noqa: E402

GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=True, env=dict(os.environ, **GIT_ENV)).stdout


def make_repo(path: Path, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", branch)
    return path


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-hooks-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)


# --- registration -------------------------------------------------------------


class RegistrationTests(LoomeTestCase):
    WITH_CORE_HOOKS = True

    def setUp(self):
        super().setUp()
        self.codex_home = self.tmp / "codex-home"
        self.env["CODEX_HOME"] = str(self.codex_home)

    def claude_hooks(self, base=None):
        return json.loads(((base or self.home) / ".claude/settings.json").read_text())["hooks"]

    def commands(self, entries):
        return [e["hooks"][0]["command"] for e in entries]

    def test_upgrade_drops_the_old_signal_prompt_registration(self):
        self.ok(self.install_user())
        settings = self.home / ".claude/settings.json"
        data = json.loads(settings.read_text())
        old = {"hooks": [{"type": "command", "command":
               'f="$HOME/.loome/core/hooks/signal_hook.py"; [ -f "$f" ] || exit 0; exec python3 "$f" prompt'}]}
        data["hooks"]["UserPromptSubmit"].insert(1, old)
        settings.write_text(json.dumps(data))
        self.ok(self.install_user())
        self.assertFalse(any("signal_hook.py" in c for c in self.commands(self.claude_hooks()["UserPromptSubmit"])))

    def test_user_install_registers_all_on_claude_and_codex(self):
        self.ok(self.install_user())
        claude = self.claude_hooks()
        self.assertEqual(sorted(claude), [
            "PermissionRequest", "PostToolUse", "PostToolUseFailure",
            "PreToolUse", "SessionStart", "Stop", "UserPromptSubmit",
        ])
        rules_cmd = ('f="$HOME/.loome/core/hooks/session_rules.py"; [ -f "$f" ] || exit 0; '
                     'LOOME_HOST=claude-code exec python3 "$f" --host claude-code')
        # No matcher: Claude runs it for every source, including "compact".
        bind_cmd = ('f="$HOME/.loome/core/hooks/stop_judge.py"; [ -f "$f" ] || exit 0; '
                    'LOOME_HOST=claude-code exec python3 "$f" bind')
        self.assertEqual(claude["SessionStart"], [{"hooks": [{"type": "command", "command": rules_cmd}]},
                                                  {"hooks": [{"type": "command", "command": bind_cmd}]}])
        self.assertEqual([e["matcher"] for e in claude["PreToolUse"]],
                         ["Bash", "Bash", "Read|Edit|Write|MultiEdit|NotebookEdit|Grep|Glob|Bash",
                          "AskUserQuestion|mcp__ccd_turn__wrap_up|SendMessage|mcp__ccd_session_mgmt__send_message"])
        self.assertIn('stop_judge.py"; [ -f "$f" ] || exit 0; LOOME_HOST=claude-code exec python3 "$f" ask',
                      self.commands(claude["PreToolUse"])[3])
        self.assertEqual(self.commands(claude["PreToolUse"])[:3], [
            'f="$HOME/.loome/core/hooks/commit_gate.py"; [ -f "$f" ] || exit 0; LOOME_HOST=claude-code exec python3 "$f"',
            'f="$HOME/.loome/core/hooks/rm_guard.py"; [ -f "$f" ] || exit 0; LOOME_HOST=claude-code exec python3 "$f"',
            'f="$HOME/.loome/core/hooks/secret_guard.py"; [ -f "$f" ] || exit 0; LOOME_HOST=claude-code exec python3 "$f"'])
        self.assertEqual([e.get("matcher") for e in claude["PostToolUse"]],
                         ["Write|Edit|MultiEdit", "AskUserQuestion", None, "Write|Edit|MultiEdit"])
        self.assertIn('exec python3 "$f" hook', self.commands(claude["PostToolUse"])[0])
        self.assertIn('capture_ledger.py', self.commands(claude["PostToolUse"])[1])
        self.assertIn('signal_hook.py', self.commands(claude["PostToolUse"])[2])
        self.assertIn('exec python3 "$f" edit', self.commands(claude["PostToolUse"])[3])
        self.assertIn('signal_hook.py', self.commands(claude["PostToolUseFailure"])[0])
        self.assertIn('signal_hook.py', self.commands(claude["PermissionRequest"])[0])
        self.assertIn('capture_ledger.py', self.commands(claude["UserPromptSubmit"])[0])
        # No signal hook runs on a prompt (nudges are not recorded automatically).
        self.assertFalse(any("signal_hook.py" in c for c in self.commands(claude["UserPromptSubmit"])))
        self.assertIn('capture_ledger.py', self.commands(claude["Stop"])[0])
        codex = json.loads((self.codex_home / "hooks.json").read_text())["hooks"]
        self.assertEqual(sorted(codex), [
            "PermissionRequest", "PostToolUse", "PreToolUse", "SessionStart", "Stop", "UserPromptSubmit",
        ])
        self.assertEqual([e["matcher"] for e in codex["PreToolUse"]],
                         ["Bash", "Bash", "Read|Edit|Write|MultiEdit|NotebookEdit|Grep|Glob|Bash"])
        self.assertEqual([c.replace("LOOME_HOST=codex ", "LOOME_HOST=claude-code ")
                          for c in self.commands(codex["PreToolUse"])],
                         self.commands(claude["PreToolUse"])[:3])
        codex_rules_cmd = ('f="$HOME/.loome/core/hooks/session_rules.py"; [ -f "$f" ] || exit 0; '
                           'LOOME_HOST=codex exec python3 "$f" --host codex')
        codex_bind_cmd = ('f="$HOME/.loome/core/hooks/stop_judge.py"; [ -f "$f" ] || exit 0; '
                          'LOOME_HOST=codex exec python3 "$f" bind')
        self.assertEqual(self.commands(codex["SessionStart"]), [codex_rules_cmd, codex_bind_cmd])
        # [IT-5088f73b.AC1] The same issue lifecycle, without the host-specific question tool.
        self.assertIn('stop_judge.py"; [ -f "$f" ] || exit 0; LOOME_HOST=claude-code exec python3 "$f" prompt',
                      self.commands(claude["UserPromptSubmit"])[-1])
        self.assertEqual([c.replace("LOOME_HOST=codex ", "LOOME_HOST=claude-code ")
                          for c in self.commands(codex["UserPromptSubmit"])],
                         self.commands(claude["UserPromptSubmit"]))
        self.assertIn('exec python3 "$f" stop', self.commands(claude["Stop"])[-1])
        self.assertIn("stop_judge.py", self.commands(claude["Stop"])[-1])
        self.assertEqual([c.replace("LOOME_HOST=codex ", "LOOME_HOST=claude-code ")
                          for c in self.commands(codex["Stop"])],
                         self.commands(claude["Stop"]))
        self.assertIn('signal_hook.py', self.commands(codex["PostToolUse"])[0])
        self.assertIn('exec python3 "$f" edit', self.commands(codex["PostToolUse"])[1])
        self.assertIn('signal_hook.py', self.commands(codex["PermissionRequest"])[0])
        # Codex runs only trusted hooks: install trusts commit gate, rm guard, secret guard, rules, capture and signal hooks.
        state = tomllib.loads((self.codex_home / "config.toml").read_text())["hooks"]["state"]
        self.assertEqual(sorted(set(k.rsplit(":", 3)[1] for k in state)),
                         ["permission_request", "post_tool_use", "pre_tool_use",
                          "session_start", "stop", "user_prompt_submit"])
        self.assertTrue(all(v["trusted_hash"].startswith("sha256:") for v in state.values()))
        self.ok(self.loome("doctor", script=self.home / ".loome/install/loome.py"))
        before = self.snapshot(self.home), self.snapshot(self.codex_home)
        self.ok(self.install_user())
        self.assertEqual((self.snapshot(self.home), self.snapshot(self.codex_home)), before)
        self.ok(self.loome("uninstall"))
        self.assertFalse((self.codex_home / "hooks.json").exists())
        settings = self.home / ".claude/settings.json"
        self.assertNotIn("hooks", json.loads(settings.read_text()) if settings.exists() else {})

    def test_repo_install_uses_project_refs(self):
        self.ok(self.install_repo())
        claude = self.commands(self.claude_hooks(self.repo)["PreToolUse"])
        self.assertTrue(all(c.startswith('f="$CLAUDE_PROJECT_DIR/.loome/core/hooks/') for c in claude))
        codex = json.loads((self.repo / ".codex/hooks.json").read_text())["hooks"]
        self.assertEqual(self.commands(codex["PreToolUse"]), [
            'f="$(git rev-parse --show-toplevel)/.loome/core/hooks/commit_gate.py"; '
            '[ -f "$f" ] || exit 0; LOOME_HOST=codex exec python3 "$f"',
            'f="$(git rev-parse --show-toplevel)/.loome/core/hooks/rm_guard.py"; '
            '[ -f "$f" ] || exit 0; LOOME_HOST=codex exec python3 "$f"',
            'f="$(git rev-parse --show-toplevel)/.loome/core/hooks/secret_guard.py"; '
            '[ -f "$f" ] || exit 0; LOOME_HOST=codex exec python3 "$f"'])

    def test_codex_rm_guard_is_registered_trusted_and_blocks_on_codex_payload(self):
        """[D-02a97955] Codex registers and trusts rm-guard on PreToolUse Bash and blocks non-temp rm."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("codex_adapter_t", REPO / "adapters/codex/adapter.py")
        codex_adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(codex_adapter)

        self.ok(self.install_user())
        hooks_file = self.codex_home / "hooks.json"
        pre = json.loads(hooks_file.read_text())["hooks"]["PreToolUse"]
        matches = [(i, g) for i, g in enumerate(pre) if "rm_guard.py" in g["hooks"][0]["command"]]
        self.assertEqual(len(matches), 1, pre)
        idx, group = matches[0]
        self.assertEqual(group.get("matcher"), "Bash")
        rm_cmd = group["hooks"][0]["command"]

        ctx = {"kind": "user", "root": str(self.home / ".loome"), "host": str(self.home)}
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home)}):
            hooks_path = codex_adapter.trust_hooks_path(ctx)
            self.assertEqual(hooks_path, str(self.codex_home / "hooks.json"))
            cfg = tomllib.loads((self.codex_home / "config.toml").read_text())
            key = f"{hooks_path}:pre_tool_use:{idx}:0"
            state = cfg["hooks"]["state"]
            self.assertIn(key, state)
            self.assertEqual(state[key]["trusted_hash"], codex_adapter.hook_hash("PreToolUse", group, group["hooks"][0]))
            trusted, reason = codex_adapter.hooks_trusted(
                ctx, lambda g: any("rm_guard.py" in h.get("command", "") for h in g.get("hooks", [])))
        self.assertTrue(trusted, reason)
        d = self.ok(self.loome("doctor", script=self.home / ".loome/install/loome.py"))
        self.assertIn("chain (codex): live (hooks mapped and trusted)", d.stdout)
        self.assertNotIn("no trust record matches", d.stdout)

        def codex_payload(cmd: str, cwd: str = "/work/repo") -> dict:
            return {
                "session_id": "019c0000-0000-7000-8000-000000000001",
                "transcript_path": str(self.codex_home / "sessions/2026/12/23/rollout-1.jsonl"),
                "cwd": cwd,
                "hook_event_name": "PreToolUse",
                "model": "gpt-5.4",
                "turn_id": "turn-1",
                "tool_name": "Bash",
                "tool_use_id": "call_1",
                "tool_input": {"command": cmd},
            }

        for cmd in ("rm -rf /Users/nobody/src", "rm -rf relative_file"):
            with self.subTest(blocked=cmd):
                r = self.run_hook(rm_cmd, codex_payload(cmd), self.repo)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("rm-guard:", r.stderr)
        for cmd in ("rm -rf /tmp/codex-rm-guard-ok", "trash src"):
            with self.subTest(allowed=cmd):
                r = self.run_hook(rm_cmd, codex_payload(cmd), self.repo)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(r.stderr, "")

    def test_upgrade_enabling_rm_guard_preserves_disabled_secret_guard(self):
        """[CODEX-RM-RV1] Upgrading from [commit-gate, secret-guard(disabled)] keeps rm-guard enabled."""
        ptr = self.source / "adapters/codex/pointers.json"
        orig = ptr.read_text()
        data = json.loads(orig)
        host = next(p for p in data["pointers"] if p["kind"] == "hook-host")
        host["skip_hooks"] = ["rm-guard", *host["skip_hooks"]]
        ptr.write_text(json.dumps(data))
        self.ok(self.install_user())

        hooks_file = self.codex_home / "hooks.json"
        pre_before = json.loads(hooks_file.read_text())["hooks"]["PreToolUse"]
        self.assertEqual(len(pre_before), 2)
        self.assertIn("secret_guard.py", pre_before[1]["hooks"][0]["command"])

        cfg = self.codex_home / "config.toml"
        key1 = f'[hooks.state."{hooks_file}:pre_tool_use:1:0"]\n'
        cfg.write_text(cfg.read_text().replace(key1, key1 + "enabled = false\n"))

        ptr.write_text(orig)
        self.ok(self.install_user())
        pre_after = json.loads(hooks_file.read_text())["hooks"]["PreToolUse"]
        self.assertEqual(len(pre_after), 3)
        self.assertIn("rm_guard.py", pre_after[1]["hooks"][0]["command"])
        self.assertIn("secret_guard.py", pre_after[2]["hooks"][0]["command"])

        state = tomllib.loads(cfg.read_text())["hooks"]["state"]
        self.assertNotIn("enabled", state[f"{hooks_file}:pre_tool_use:0:0"])
        self.assertNotIn("enabled", state[f"{hooks_file}:pre_tool_use:1:0"])
        self.assertIs(state[f"{hooks_file}:pre_tool_use:2:0"]["enabled"], False)
        self.ok(self.loome("doctor", script=self.home / ".loome/install/loome.py"))

    def test_host_skip_list_filters_by_id(self):
        path = self.source / "adapters/codex/pointers.json"
        data = json.loads(path.read_text())
        next(p for p in data["pointers"] if p["kind"] == "hook-host")["skip_hooks"] = [
            "commit-gate", "secret-guard", "doc-size", "stop-judge-ask", "nope"]
        path.write_text(json.dumps(data))
        self.ok(self.install_user())
        codex = json.loads((self.codex_home / "hooks.json").read_text())["hooks"]
        self.assertEqual(len(codex["PreToolUse"]), 1)
        self.assertIn("rm_guard.py", self.commands(codex["PreToolUse"])[0])

    def run_hook(self, command, payload, cwd):
        data = "not json" if payload is None else json.dumps(payload)
        return subprocess.run(["sh", "-c", command], input=data, text=True,
                              capture_output=True, cwd=cwd, env=self.env)

    def test_session_rules_reach_the_agent_and_are_inert_once_removed(self):
        self.ok(self.install_user())
        for event, cmd in (("SessionStart", self.commands(self.claude_hooks()["SessionStart"])[0]),
                           ("SessionStart", self.commands(json.loads(
                               (self.codex_home / "hooks.json").read_text())["hooks"]["SessionStart"])[0])):
            for source in ("startup", "compact"):
                r = self.run_hook(cmd, {"hook_event_name": event, "source": source,
                                        "cwd": str(self.repo)}, self.repo)
                self.assertEqual(r.returncode, 0, r.stderr)
                out = json.loads(r.stdout)["hookSpecificOutput"]
                self.assertEqual(out["hookEventName"], "SessionStart")
                text = out["additionalContext"]
                self.assertIn("trash <path>", text)
                self.assertIn("When to ask", text)
                # Home paths are not spent on the shared budget (session_rules.short).
                self.assertIn("`<loome>` is `~/.loome`;", text)
                self.assertNotIn(str(self.home), text)
                self.assertIn("`<loome>/core/router.md`", text)
                self.assertIn("links below are relative to `<loome>/core/`", text)
                self.assertIn("](rules/asking-the-user.md)", text)
                self.assertNotIn("## Skills", text)
                self.assertLess(len(text), 8000)  # small: the short form only
        # Malformed stdin still injects; a missing router injects nothing.
        r = self.run_hook(cmd, None, self.repo)
        self.assertIn("additionalContext", r.stdout)
        (self.home / ".loome/core/router.md").unlink()
        r = self.run_hook(cmd, {"hook_event_name": "SessionStart"}, self.repo)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        (self.home / ".loome/core/hooks/session_rules.py").unlink()
        r = self.run_hook(cmd, {"hook_event_name": "SessionStart"}, self.repo)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        d = self.loome("doctor", script=self.home / ".loome/install/loome.py")
        self.assertEqual(d.returncode, 1)
        self.ok(self.loome("uninstall"))
        self.assertFalse((self.codex_home / "hooks.json").exists())

    def test_session_rules_state_the_parallelism_setting(self):
        """parallelism: the user install's config wins over the project's; default max; bad values skipped."""
        self.ok(self.install_user())
        cmd = self.commands(self.claude_hooks()["SessionStart"])[0]
        user_cfg = self.home / ".loome/config/loome.json"
        project_cfg = self.repo / ".loome/config/loome.json"
        project_cfg.parent.mkdir(parents=True, exist_ok=True)

        def setting():
            r = self.run_hook(cmd, {"hook_event_name": "SessionStart", "cwd": str(self.repo)}, self.repo)
            self.assertEqual(r.returncode, 0, r.stderr)
            text = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("**Parallel work**", text)
            self.assertNotIn(str(self.home), text)
            return [line for line in text.splitlines() if line.startswith("Parallelism setting:")]

        def write(path, value):
            data = json.loads(path.read_text()) if path.is_file() else {}
            data.pop("parallelism", None)
            if value is not None:
                data["parallelism"] = value
            path.write_text(json.dumps(data))

        self.assertEqual(setting(), ["Parallelism setting: `max` (from loome's default)."])
        write(project_cfg, "off")
        self.assertEqual(setting(), [f"Parallelism setting: `off` (from {project_cfg})."])
        write(user_cfg, "conservative")
        self.assertEqual(setting(), ["Parallelism setting: `conservative` (from ~/.loome/config/loome.json)."])
        write(user_cfg, "fastest")  # not a valid value: skipped, the project's applies
        self.assertEqual(setting(), [f"Parallelism setting: `off` (from {project_cfg})."])
        project_cfg.write_text("not json")
        self.assertEqual(setting(), ["Parallelism setting: `max` (from loome's default)."])
        # A mapped business repo inherits its project's parallelism setting.
        biz = self.git_init(self.tmp / "biz")
        project_cfg.write_text(json.dumps({"parallelism": "conservative"}))
        write(user_cfg, None)
        (self.home / ".loome/local").mkdir(parents=True, exist_ok=True)
        (self.home / ".loome/local/repos.json").write_text(json.dumps(
            {"projects": {str(self.repo): [str(biz)]}}))
        r = self.run_hook(cmd, {"hook_event_name": "SessionStart", "cwd": str(biz)}, biz)
        self.assertEqual(r.returncode, 0, r.stderr)
        biz_lines = [line for line in json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"].splitlines()
                     if line.startswith("Parallelism setting:")]
        self.assertEqual(biz_lines, [f"Parallelism setting: `conservative` (from {project_cfg})."])
        # A symlinked project config (or parent dir) is ignored, never followed.
        target = self.tmp / "outside.json"
        target.write_text(json.dumps({"parallelism": "off"}))
        project_cfg.unlink()
        project_cfg.symlink_to(target)
        self.assertEqual(setting(), ["Parallelism setting: `max` (from loome's default)."])
        project_cfg.unlink()
        linked_cfg_dir = self.tmp / "linked-cfg"
        linked_cfg_dir.mkdir()
        (linked_cfg_dir / "loome.json").write_text(json.dumps({"parallelism": "off"}))
        project_cfg.parent.rmdir()
        project_cfg.parent.symlink_to(linked_cfg_dir)
        self.assertEqual(setting(), ["Parallelism setting: `max` (from loome's default)."])
        project_cfg.parent.unlink()
        project_cfg.parent.mkdir()
        # A ~240-estimated-token English project rules.md still fits in full alongside parallelism and model tiers.
        (self.repo / ".loome/config/rules.md").write_text(
            "- Team rule: keep index files current and link designs before merging.\n" * 10)
        write(user_cfg, "conservative")
        r = self.run_hook(cmd, {"hook_event_name": "SessionStart", "cwd": str(self.repo)}, self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        full = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Parallelism setting: `conservative` (from ~/.loome/config/loome.json).", full)
        self.assertIn("Host model tiers:", full)
        self.assertIn("Claude aliases only", full)
        self.assertIn("Project rules (from", full)
        self.assertIn("Team rule: keep index files current", full)
        self.assertNotIn("too long to include here", full)

    def test_session_rules_model_tiers_reads_state_root_and_user_pins(self):
        self.ok(self.install_user())
        cmd = self.commands(self.claude_hooks()["SessionStart"])[0]
        custom_state = self.tmp / "custom-state"
        (custom_state / "model-tiers").mkdir(parents=True, exist_ok=True)
        (custom_state / "model-tiers" / "auto.json").write_text(json.dumps({
            "schema": 1,
            "hosts": {
                "claude-code": {
                    "updated_at": "2026-12-24T00:00:00Z",
                    "tiers": {
                        "m": {"model": "claude-sonnet-refreshed"},
                    },
                },
            },
        }))
        loome_cfg = self.home / ".loome" / "config" / "loome.json"
        loome_cfg.parent.mkdir(parents=True, exist_ok=True)
        loome_cfg.write_text(json.dumps({"state_root": str(custom_state)}))
        user_pins = self.tmp / "user-pins.json"
        user_pins.write_text(json.dumps({
            "schema": 1,
            "hosts": {
                "claude-code": {
                    "pinned": {
                        "l": {"model": "claude-opus-pinned"},
                    },
                },
            },
        }))
        env = dict(self.env, LOOME_MODEL_TIERS_USER=str(user_pins))
        env.pop("LOOME_STATE_ROOT", None)
        r = subprocess.run(
            ["sh", "-c", cmd],
            input=json.dumps({"hook_event_name": "SessionStart", "cwd": str(self.repo)}),
            text=True, capture_output=True, cwd=self.repo, env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("m->claude-sonnet-refreshed", ctx)
        self.assertIn("l->claude-opus-pinned", ctx)
        self.assertIn("[pinned]", ctx)

    def test_session_rules_with_user_and_repo_installs(self):
        self.ok(self.install_user())
        self.ok(self.install_repo())
        sub = self.repo / "sub"
        sub.mkdir()
        user_cmd = self.commands(self.claude_hooks()["SessionStart"])[0]
        repo_claude = self.commands(self.claude_hooks(self.repo)["SessionStart"])[0]
        repo_codex = self.commands(json.loads(
            (self.repo / ".codex/hooks.json").read_text())["hooks"]["SessionStart"])[0]
        env = dict(self.env, CLAUDE_PROJECT_DIR=str(self.repo))
        payload = {"hook_event_name": "SessionStart", "source": "startup", "cwd": str(sub)}

        def run(cmd):
            return subprocess.run(["sh", "-c", cmd], input=json.dumps(payload), text=True,
                                  capture_output=True, cwd=sub, env=env)
        # Inside the repo only the repo install speaks, naming itself as <loome>.
        self.assertEqual((run(user_cmd).returncode, run(user_cmd).stdout), (0, ""))
        for cmd in (repo_claude, repo_codex):
            text = json.loads(run(cmd).stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn(f"`<loome>` is `.loome` at the repo root ({self.repo}/.loome)", text)
            self.assertIn("trash <path>", text)
        # Outside it the user install speaks.
        payload["cwd"] = str(self.outside)
        r = subprocess.run(["sh", "-c", user_cmd], input=json.dumps(payload), text=True,
                           capture_output=True, cwd=self.outside, env=self.env)
        self.assertIn("`<loome>` is `~/.loome`; write it as `~/.loome`", r.stdout)
        self.assertNotIn(str(self.home), json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        before = self.snapshot(self.repo), self.snapshot(self.home)
        self.ok(self.install_repo())
        self.ok(self.install_user())
        self.assertEqual((self.snapshot(self.repo), self.snapshot(self.home)), before)
        self.ok(self.loome("doctor", cwd=self.repo))

    def test_installed_commands_run_and_are_inert_once_removed(self):
        self.ok(self.install_user())
        claude = self.claude_hooks()
        rm_cmd = self.commands(claude["PreToolUse"])[1]
        # The test repo lives under a temp dir, where rm is allowed; aim outside it.
        payload = {"tool_name": "Bash", "cwd": str(self.repo),
                   "tool_input": {"command": "rm -rf /Users/nobody/src"}}
        r = self.run_hook(rm_cmd, payload, self.repo)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("rm-guard:", r.stderr)
        payload["tool_input"]["command"] = "trash src"
        self.assertEqual(self.run_hook(rm_cmd, payload, self.repo).returncode, 0)
        gate = self.commands(claude["PreToolUse"])[0]
        payload["tool_input"]["command"] = "git commit -m x"
        r = self.run_hook(gate, payload, self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no gate-evidence.json", json.loads(r.stdout)["systemMessage"])
        # A pointer whose target is gone does nothing (exit 0, no output).
        (self.home / ".loome/core/hooks/rm_guard.py").unlink()
        payload["tool_input"]["command"] = "rm -rf /Users/nobody/src"
        r = self.run_hook(rm_cmd, payload, self.repo)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_codex_personal_commits_do_not_prompt_for_requirement_evidence(self):
        # D-5b3a5391 / CK-5d428f20: a personal skill edit via git -C raised a spurious Codex notice.
        person = self.git_init(self.tmp / "profile")
        sh(person, "git", "commit", "--allow-empty", "-m", "base", env=self.env)
        self.ok(self.loome("restore", "--env", "local", "--person", str(person)))
        hooks = json.loads((self.codex_home / "hooks.json").read_text())["hooks"]
        gate = self.commands(hooks["PreToolUse"])[0]
        linked, business = self.tmp / "linked profile", self.tmp / "linked business"
        sh(person, "git", "worktree", "add", "-b", "topic/edit", str(linked), env=self.env)
        self.git("commit", "--allow-empty", "-m", "base")
        self.git("worktree", "add", "-b", "topic/edit", str(business))

        def run(command, cwd):
            return self.run_hook(gate, {"tool_name": "Bash", "cwd": str(cwd),
                                        "tool_input": {"command": command}}, cwd)

        def assert_business_hint(r):
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout, "missing business branch hint")
            message = json.loads(r.stdout)["systemMessage"]
            self.assertEqual(message.count("no gate-evidence.json"), 1)
            self.assertIn("topic/edit", message)

        for cmd, cwd in [("git commit -m edit", person), (f'git -C "{linked}" commit -m edit', self.repo)]:
            with self.subTest(command=cmd):
                r = run(cmd, cwd)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        # Same branch name in another repo: its hint must survive a mixed command.
        assert_business_hint(run(f'git commit -m edit && git -C "{business}" commit -m edit', person))
        # A mapping on either checkout is enough, even when committing in a subdirectory.
        (self.repo / ".loome/config").mkdir(parents=True)
        local = self.home / ".loome/local"
        (linked / "skills").mkdir()
        for project, member in ((self.repo, person), (self.repo, linked), (person, business)):
            with self.subTest(project=project, mapped=member):
                (local / "repos.json").write_text(json.dumps({"projects": {str(project): [str(member)]}}))
                assert_business_hint(run(f'git -C "{linked}/skills" commit -m edit', self.repo))
        (local / "repos.json").write_text('{"projects": {}}')
        # An explicit claim still reaches the installed checker in either repository.
        req = local / "requirements/R1"
        req.mkdir(parents=True)
        (req / "gate-evidence.json").write_text(json.dumps({
            "phase": "verified", "branches": ["topic/edit"], "evidence": {}}))
        for target in (linked, business):
            with self.subTest(target=target):
                r = run("git commit -m edit", target)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("BLOCK verified", r.stderr)

    def test_repo_pre_commit_enforces_doc_budget(self):
        self.ok(self.install_repo())
        cfg = self.repo / ".loome/config/doc-budget.conf"
        cfg.write_text("block 3 0 0 big.md\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "install")
        (self.repo / "big.md").write_text("1\n2\n3\n4\n")
        self.git("add", "big.md")
        r = self.git("commit", "-q", "-m", "big", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("doc-size: BLOCK big.md: 4 lines", r.stderr)
        (self.repo / "big.md").write_text("1\n2\n")
        self.git("add", "big.md")
        self.git("commit", "-q", "-m", "small")


# --- hook timing ----------------------------------------------------------------


class HookTimingTests(TempDirCase):
    PAYLOAD = json.dumps({"tool_name": "Write", "cwd": "/work/repo", "session_id": "s-1",
                          "hook_event_name": "PreToolUse"})

    def setUp(self):
        super().setUp()
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        for patcher in (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "LOOME_STATE_ROOT": str(self.state)}),
            mock.patch.object(hook_timing, "SLOW_SECONDS", 0.05),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def events(self):
        return [json.loads(line) for f in sorted((self.state / "feedback" / "events").glob("*.jsonl"))
                for line in f.read_text().splitlines()]

    def run_hook(self, main, allowed=True):
        seen = {}

        def wrapped():
            seen["stdin"] = sys.stdin.read()
            return main()

        with mock.patch("sys.stdin", io.StringIO(self.PAYLOAD)), \
                mock.patch.object(signal_hook, "_signals_allowed", return_value=allowed):
            result = hook_timing.run("fake_guard", wrapped)
        return result, seen["stdin"]

    def test_slow_run_is_a_signal_and_hook_output_is_unchanged(self):
        result, stdin = self.run_hook(lambda: time.sleep(0.12) or 2)
        self.assertEqual((result, stdin), (2, self.PAYLOAD))
        (event,) = self.events()
        self.assertEqual((event["kind"], event["session"], event["features"]),
                         ("tool_error", "s-1", {"tool": "fake_guard", "error_class": "slow_hook"}))
        self.assertRegex(event["detail"], r"^hook fake_guard took 0\.\d+s \(exit 2\) on PreToolUse Write$")

    def test_fast_run_and_unconsented_run_write_nothing(self):
        self.run_hook(lambda: 0)
        self.run_hook(lambda: time.sleep(0.12) or 0, allowed=False)
        self.assertEqual(self.events(), [])

    def test_system_exit_code_is_recorded_and_reraised(self):
        def blocked():
            time.sleep(0.12)
            sys.exit(2)

        with self.assertRaises(SystemExit):
            self.run_hook(blocked)
        self.assertIn("(exit 2)", self.events()[0]["detail"])

    def test_recording_failure_never_breaks_the_hook(self):
        with mock.patch.object(hook_timing, "record_slow", side_effect=RuntimeError("disk full")):
            result, _ = self.run_hook(lambda: time.sleep(0.12) or 0)
        self.assertEqual(result, 0)

    def test_real_gate_is_silent_without_session_consent(self):
        with mock.patch("sys.stdin", io.StringIO(self.PAYLOAD)):
            hook_timing.run("fake_guard", lambda: time.sleep(0.12))
        self.assertEqual(self.events(), [])

    def test_exception_is_reported_as_raised_type(self):
        def boom():
            time.sleep(0.12)
            raise ValueError("x")

        with self.assertRaises(ValueError):
            self.run_hook(boom)
        self.assertIn("(raised ValueError)", self.events()[0]["detail"])

    def run_script_with_recorder(self, script, argv, stdin=""):
        """Run a real hook script in a child with SLOW_SECONDS=0 and a recorder printing to stderr."""
        driver = (
            "import runpy, sys\n"
            f"sys.path.insert(0, {str(REPO / 'core/hooks')!r})\n"
            "import hook_timing\n"
            "hook_timing.SLOW_SECONDS = 0.0\n"
            "hook_timing.record_slow = lambda *a: print('SLOW', a[0], a[2], file=sys.stderr)\n"
            f"sys.argv = {[str(script), *argv]!r}\n"
            f"runpy.run_path({str(script)!r}, run_name='__main__')\n"
        )
        return subprocess.run([sys.executable, "-c", driver], input=stdin, capture_output=True, text=True,
                              env=dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1"))

    def test_feedback_trigger_run_mode_is_not_timed(self):
        r = self.run_script_with_recorder(REPO / "core/hooks/feedback_trigger.py",
                                          ["--run", str(self.tmp / "status.json"), "--", "true"])
        self.assertNotIn("SLOW", r.stderr)

    def test_real_guard_end_to_end_with_low_threshold(self):
        payload = json.dumps({"tool_name": "Read", "cwd": str(self.tmp),
                              "tool_input": {"file_path": str(self.home / ".loome" / ("secrets" + ".env"))}})
        r = self.run_script_with_recorder(REPO / "core/hooks/secret_guard.py", [], payload)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("is blocked", r.stderr)
        self.assertIn("SLOW secret_guard 2", r.stderr)

    def test_installed_hook_scripts_run_through_the_timer(self):
        for name in ("commit_gate", "secret_guard", "doc_size", "capture_ledger", "feedback_trigger",
                     "session_rules", "signal_hook", "rm_guard", "stop_judge"):
            self.assertIn(f'hook_timing.run("{name}"', (REPO / "core/hooks" / f"{name}.py").read_text(), name)


# --- rm guard (ported workspace tests) ------------------------------------------

SCRATCH = '/private/tmp/claude-501/proj/session/scratchpad'


def run_rm(command, tool='Bash', raw=None):
    payload = raw if raw is not None else json.dumps({'tool_name': tool, 'cwd': '/work/repo',
                                                      'tool_input': {'command': command}})
    with mock.patch('sys.stdin', io.StringIO(payload)), mock.patch('sys.stderr', io.StringIO()):
        return rm_guard.main()


class RmGuardTests(unittest.TestCase):
    def test_blocked(self):
        for cmd in ("rm -rf src", "sh -c 'rm -rf src'", "bash -c 'rm -rf src'", "zsh -c 'rm -rf src'",
                    "bash -lc 'rm src'", "eval rm src", "env rm src", "nice rm src", "timeout 5 rm src",
                    "sudo -u bob rm src", "find . -exec rm {} \\;", "find . -execdir rm {} +",
                    "echo `rm src`", "echo $(rm src)", 'echo "$(rm src)"', "echo it's && rm src",
                    "rm -rf /tmp", "rm -rf /tmp/../etc", "unlink src", "find . -delete",
                    "find /tmp/a src -delete", "xargs rm", "ls; rm src"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 2)

    def test_allowed(self):
        for cmd in (f'rm -rf "{SCRATCH}/x"', "rm -rf /tmp/x", "git rm x", "npm run rm-x", "trash x",
                    "find /tmp/x -delete", "find /tmp/x -exec rm {} \\;", f"sh -c 'rm -rf {SCRATCH}/y'",
                    "echo hello", "echo it's fine"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 0)

    def test_tmpdir_variable(self):
        with mock.patch.dict(os.environ, {'TMPDIR': '/var/folders/ab/T/'}):
            self.assertEqual(run_rm('rm -rf "$TMPDIR/x"'), 0)
            self.assertEqual(run_rm('rm -rf "$OTHER/x"'), 2)

    def test_shell_keywords_and_wrappers(self):
        for cmd in ("for f in a b; do rm $f; done", "if true; then rm a; fi", "{ rm a; }", "! rm a",
                    "while x; do rm a; done", "if x; then :; else rm a; fi", "env -- rm a",
                    "busybox rm a", "doas rm a", "stdbuf -oL rm a", 'r""m a', "r\\m a"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 2)

    def test_tmpdir_assigned_in_command(self):
        with mock.patch.dict(os.environ, {'TMPDIR': '/var/folders/ab/T/'}):
            for cmd in ("export TMPDIR=/Users/x; rm -rf $TMPDIR/proj", "TMPDIR=/Users/x rm -rf $TMPDIR/proj",
                        "declare -x TMPDIR=/Users/x; rm -rf ${TMPDIR}/proj"):
                with self.subTest(cmd=cmd):
                    self.assertEqual(run_rm(cmd), 2)

    def test_workspace_local_tmp(self):
        for cmd in ("rm -rf /work/repo/local/tmp/agent-20261126-x", "rm -rf local/tmp/agent-1/sub",
                    "rm -rf local/tmp/a/../b"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 0)
        for cmd in ("rm -rf local/tmp", "rm -rf local/tmp/..", "rm -rf local/tmp/../x", "rm -rf local/other"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 2)

    def test_local_tmp_falls_back_to_process_cwd(self):
        # Workspace version: $CLAUDE_PROJECT_DIR. loome: the cwd the host starts the hook in.
        raw = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'rm -rf /proj/local/tmp/agent-x'}})
        with mock.patch('os.getcwd', return_value='/proj'):
            self.assertEqual(run_rm(None, raw=raw), 0)

    def test_heredoc_then_rm_is_blocked(self):
        for cmd in ("python3 - <<EOF\nprint(1)  # note\nEOF\nrm -rf t local_x.md",
                    "python3 - <<'EOF'\nprint(\"it's\")\nEOF\nrm -rf t zz",
                    "python3 - <<PY\nx = 1\nPY\necho done; rm -rf t",
                    "cat <<EOF; rm -rf t\nbody\nEOF",
                    "cat <<EOF && rm -rf t\nbody # x\nEOF",
                    "cat <<-EOF\n\tbody\n\tEOF\nrm -rf t",
                    "cat <<-'EOF'\n\tit's\n\tEOF\nrm -rf t",
                    "cat <<A <<'B'\nfirst\nA\nsecond\nB\nrm -rf t",
                    "cat <<A\none\nA\ncat <<B\ntwo # c\nB\nrm -rf t",
                    "echo a # comment\nrm -rf t",
                    "cat <<EOF\n$(rm -rf t)\nEOF",
                    "bash <<EOF\nrm -rf t\nEOF",
                    "cat <<'EOF' | sh\nrm -rf t\nEOF",
                    "cat <<EOF\nno end\nrm -rf t",
                    "python3 - <<'EOF'\nprint('it's')\nEOF\nrm -rf t"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 2)

    def test_heredoc_body_that_gets_run_is_blocked(self):
        for cmd in ("bash -euo pipefail <<'EOF'\nrm -rf t\nEOF", "bash /dev/stdin <<'EOF'\nrm -rf t\nEOF",
                    "sh -s -- a <<'EOF'\nrm -rf t\nEOF", ". /dev/stdin <<'EOF'\nrm -rf t\nEOF",
                    "eval $(cat <<'EOF'\nrm -rf t\nEOF\n)", "bash -c $(cat <<'EOF'\nrm -rf t\nEOF\n)",
                    "bash <(cat <<'EOF'\nrm -rf t\nEOF\n)", "source <(cat <<'EOF'\nrm -rf t\nEOF\n)",
                    "eval \"$(cat <<'EOF'\nrm -rf t\nEOF\n)\"", "cat <<'EOF' |\nrm -rf t\nEOF\nbash",
                    "cat <<<EOF\nrm -rf t\nEOF", "echo \\ #x; rm -rf t",
                    "bash -c 'source /dev/stdin' <<'EOF'\nrm -rf t\nEOF", "sh -c 'cat | sh' <<'EOF'\nrm -rf t\nEOF",
                    "xargs -I{} sh -c {} <<'EOF'\nrm -rf t\nEOF", "sudo -s <<'EOF'\nrm -rf t\nEOF",
                    "tcsh <<'EOF'\nrm -rf t\nEOF", "/bin/csh <<'EOF'\nrm -rf t\nEOF",
                    "ssh localhost <<'EOF'\nrm -rf t\nEOF",
                    "awk '{system($0)}' <<'EOF'\nrm -rf t\nEOF", "perl -ne 'system $_' <<'EOF'\nrm -rf t\nEOF",
                    "python3 -c 'import os,sys; os.system(sys.stdin.read())' <<'EOF'\nrm -rf t\nEOF",
                    "git -c alias.x='!sh' x <<'EOF'\nrm -rf t\nEOF"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 2)

    def test_arithmetic_and_here_string_are_not_heredocs(self):
        for cmd in ("echo $((1<<2))\nrm -rf /tmp/foo", "grep -q x <<<\"$v\"\nrm -rf /tmp/foo"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 0)

    def test_rm_inside_heredoc_body_is_allowed(self):
        for cmd in ("python3 - <<'EOF'\nprint(\"rm -rf src\")  # it's rm\nEOF",
                    "python3 - <<EOF\nimport os\nprint('rm', 'unlink')\nEOF\necho done",
                    "cat <<'EOF' > notes.md\nUse trash, not rm -rf (it's $(rm x) text).\nEOF",
                    "cat <<-EOF\n\trm -rf src\n\tEOF\ngit status",
                    f"cat <<A <<B\nrm a\nA\nrm b\nB\nrm -rf {SCRATCH}/x",
                    "V=$(pwd)\npython3 - <<'EOF'\nrm = 1\nprint(rm)\nEOF",
                    "git commit -F - <<'EOF'\nfix: use trash, not rm -rf\nEOF",
                    "git -C /work/repo commit -F - <<'EOF'\nfix: rm -rf build\nEOF",
                    "git commit -m \"$(cat <<'EOF'\nfix: drop rm -rf usage\nEOF\n)\""):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 0)

    def test_malformed_input_is_allowed(self):
        self.assertEqual(run_rm(None, raw='not json'), 0)
        self.assertEqual(run_rm(None), 0)
        self.assertEqual(run_rm('rm x', tool='Read'), 0)
        self.assertEqual(run_rm(None, raw=json.dumps({'tool_name': 'Bash', 'tool_input': None})), 0)


# --- commit gate (ported workspace tests plus doc-size at commit) --------------------

FAKE_CHECKER = '''import json, sys
data = json.load(open(sys.argv[2]))
missing = [g for g in ("tests", "review") if (data.get("evidence") or {}).get(g, {}).get("status") != "passed"]
if missing:
    print(f"BLOCK {data['phase']}: Missing evidence: {missing[0]}")
    sys.exit(1)
print(f"PASS {data['phase']}: tests, review")
'''


class CommitGateTests(TempDirCase):
    def setUp(self):
        super().setUp()
        home = mock.patch.dict(os.environ, {"HOME": str(self.tmp), "CODEX_HOME": str(self.tmp / ".codex")})
        home.start()
        self.addCleanup(home.stop)
        self.local = self.tmp / ".loome/local"
        self.local.mkdir(parents=True)
        self.ws = make_repo(self.tmp / "ws", "master")
        self.reqs = self.ws / "local/requirements"
        (self.reqs / "R1").mkdir(parents=True)
        self.repo = make_repo(self.tmp / "biz", "feature/x")
        checker = self.tmp / "check_gate.py"
        checker.write_text(FAKE_CHECKER)
        for p in (mock.patch.dict(os.environ, {"LOOME_STATE_ROOT": str(self.ws / "local")}),
                  mock.patch.object(commit_gate, "gate_checker", return_value=checker)):
            p.start()
            self.addCleanup(p.stop)

    def write_evidence(self, evidence, sub=None, branches=("feature/x",), phase="verified"):
        d = self.reqs / "R1" / sub if sub else self.reqs / "R1"
        d.mkdir(parents=True, exist_ok=True)
        (d / "gate-evidence.json").write_text(json.dumps(
            {"phase": phase, "branches": list(branches), "evidence": evidence}), encoding="utf-8")

    def test_non_commit_and_state_repo_commits_pass(self):
        self.assertEqual(commit_gate.decide('git status', str(self.repo)), (0, ''))
        self.assertEqual(commit_gate.decide('git commit -m x', str(self.ws))[0], 0)

    def test_business_commit_without_evidence_is_allowed_with_hint(self):
        code, message = commit_gate.decide(f'cd {self.repo} && git commit -m x', str(self.ws))
        self.assertEqual(code, 0)
        self.assertIn('no gate-evidence.json', message)

    def test_unproven_personal_repo_does_not_silence_business_hint(self):
        nested = self.repo / "profile"
        nested.mkdir()
        # Git can still resolve to the enclosing business repo through an empty .git directory.
        incomplete = self.repo / "partial"
        (incomplete / ".git").mkdir(parents=True)
        broken = self.tmp / "broken"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: missing\n")
        for path in (None, 1, ".", str(nested), str(incomplete), str(broken), str(self.tmp / "gone"),
                     "/bad\0path", "/" + "x" * 4096):
            with self.subTest(person_dir=path):
                (self.local / "environment.json").write_text(json.dumps({"person_dir": path}))
                code, message = commit_gate.decide("git commit", self.repo)
                self.assertEqual(code, 0)
                self.assertIn("no gate-evidence.json", message)

    def test_personal_repo_with_missing_central_worktree_keeps_business_hint(self):
        cfg = self.ws / ".loome/config"
        cfg.mkdir(parents=True)
        (cfg / "project.json").write_text('{"delivery": {"project": "example"}}')
        (self.local / "repos.json").write_text(json.dumps({"projects": {str(self.ws): [str(self.repo)]}}))
        (self.local / "environment.json").write_text(json.dumps({
            "person_dir": str(self.repo), "central_dir": str(self.tmp / "missing" / "example")}))
        code, message = commit_gate.decide("git commit", self.repo)
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json", message)

    def test_personal_repo_distinguishes_unreadable_map_from_empty_map(self):
        (self.local / "environment.json").write_text(json.dumps({"person_dir": str(self.repo)}))
        registry = self.local / "repos.json"
        self.assertEqual(commit_gate.decide("git commit", self.repo), (0, ""))
        registry.write_text('{"projects": {}}')
        self.assertEqual(commit_gate.decide("git commit", self.repo), (0, ""))
        for bad in ('{"projects":', '[]', '{"projects": []}', '{"projects": {"p": [1]}}',
                    '{"projects": {"p": "bad"}}'):
            with self.subTest(registry=bad):
                registry.write_text(bad)
                code, message = commit_gate.decide("git commit", self.repo)
                self.assertEqual(code, 0)
                self.assertIn("no gate-evidence.json", message)
        # Existing non-strict callers still receive usable entries from a partial map.
        registry.write_text('{"projects": {"p": [1, "repo"], "other": "bad"}}')
        self.assertEqual(repos.load(self.local.parent), {"p": ["repo"]})
        registry.rename(self.local / "broken-map")
        registry.mkdir()
        self.assertEqual(repos.load(self.local.parent), {})
        code, message = commit_gate.decide("git commit", self.repo)
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json", message)

    def test_personal_and_target_worktrees_respect_the_primary_project(self):
        git(self.repo, "commit", "--allow-empty", "-m", "base")
        profile, target = self.tmp / "profile", self.tmp / "target"
        for tree in (profile, target):
            git(self.repo, "worktree", "add", "-b", tree.name, str(tree))
        (self.local / "environment.json").write_text(json.dumps({"person_dir": str(profile)}))
        self.assertEqual(commit_gate.decide("git commit", target), (0, ""))
        registry = self.local / "repos.json"
        registry.write_text(json.dumps({"projects": {str(self.ws): [str(profile)]}}))
        code, message = commit_gate.decide("git commit", target)
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json", message)
        registry.write_text('{"projects": {}}')
        (self.repo / ".loome/config").mkdir(parents=True)
        code, message = commit_gate.decide("git commit", target)
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json", message)

    def test_deep_personal_metadata_keeps_checking_later_business_commits(self):
        # D-5dcb640a / CK-9d220a9a: the optional hint must not interrupt later commit checks.
        profile = make_repo(self.tmp / "profile", "personal/edit")
        self.write_evidence({})
        first = f'git -C "{profile}" commit -m edit'
        both = f'{first} && git -C "{self.repo}" commit -m next'
        # The JSON decoder's recursion limit can exceed sys.getrecursionlimit().
        deep = "[" * 20_000 + "0" + "]" * 20_000

        def run(command):
            payload = {"tool_name": "Bash", "cwd": str(self.ws), "tool_input": {"command": command}}
            return subprocess.run([sys.executable, commit_gate.__file__], input=json.dumps(payload),
                                  capture_output=True, text=True)

        for name in ("environment.json", "repos.json"):
            (self.local / "environment.json").write_text(json.dumps({"person_dir": str(profile)}))
            (self.local / name).write_text(deep)
            with self.subTest(source=name, command=first):
                r = run(first)
                self.assertEqual(r.returncode, 0, r.stderr)
                message = json.loads(r.stdout)["systemMessage"]
                self.assertIn("no gate-evidence.json lists branch 'personal/edit'", message)
            with self.subTest(source=name, command=both):
                r = run(both)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("feature/x", r.stderr)
                self.assertIn("BLOCK verified", r.stderr)

    def separate_worktrees(self, metadata):
        primary = self.tmp / "primary"
        primary.mkdir()
        git(primary, "init", "-q", "-b", "main", "--separate-git-dir", str(metadata))
        git(primary, "commit", "--allow-empty", "-m", "base")
        profile, target = self.tmp / "profile", self.tmp / "target"
        for tree in (profile, target):
            git(primary, "worktree", "add", "-b", tree.name, str(tree))
        return primary, profile, target

    def test_separate_git_dir_needs_a_known_primary_checkout(self):
        # D-5dcb640a / CK-3d1bbace: a separate Git directory does not identify its checkout.
        primary, profile, target = self.separate_worktrees(self.tmp / "metadata")
        env = self.local / "environment.json"
        env.write_text(json.dumps({"person_dir": str(primary)}))
        self.assertEqual(commit_gate.decide("git commit", target), (0, ""))
        env.write_text(json.dumps({"person_dir": str(profile)}))
        self.assertEqual(commit_gate.decide("git commit", primary), (0, ""))
        registry = self.local / "repos.json"
        for source in ("unknown", "registered", "configured"):
            with self.subTest(primary=source):
                if source == "registered":
                    registry.write_text(json.dumps({"projects": {str(self.ws): [str(primary)]}}))
                elif source == "configured":
                    registry.write_text('{"projects": {}}')
                    (primary / ".loome/config").mkdir(parents=True)
                code, message = commit_gate.decide("git commit", target)
                self.assertEqual(code, 0)
                self.assertIn("no gate-evidence.json lists branch 'target'", message)

    def test_separate_git_dir_named_dot_git_respects_primary_business_identity(self):
        # D-5dcb640a / CK-3d1bbace: the primary's gitfile can point at another directory's .git.
        storage = self.tmp / "metadata"
        storage.mkdir()
        primary, profile, target = self.separate_worktrees(storage / ".git")
        (self.local / "environment.json").write_text(json.dumps({"person_dir": str(profile)}))
        registry = self.local / "repos.json"
        for projects in ({str(self.ws): [str(primary)]}, {str(primary): []}):
            with self.subTest(projects=projects):
                registry.write_text(json.dumps({"projects": projects}))
                code, message = commit_gate.decide("git commit", target)
                self.assertEqual(code, 0)
                self.assertIn("no gate-evidence.json lists branch 'target'", message)
        registry.write_text('{"projects": {}}')
        config = primary / ".loome/config/project.json"
        config.parent.mkdir(parents=True)
        config.write_text("{}")
        git(primary, "add", ".loome/config/project.json")
        git(primary, "commit", "-m", "main project only")
        code, message = commit_gate.decide("git commit", target)
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json lists branch 'target'", message)
        (primary / ".loome/projects/example").mkdir(parents=True)
        git(primary, "mv", ".loome/config", ".loome/projects/example/config")
        git(primary, "commit", "-m", "move project config")
        code, message = commit_gate.decide("git commit", target)
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json lists branch 'target'", message)
        # Damage only the temporary primary index. The linked target still has its own.
        (storage / ".git/index").write_bytes(b"invalid index")
        with self.assertRaises(subprocess.CalledProcessError):
            git(primary, "ls-files")
        code, message = commit_gate.decide("git commit", target)
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json lists branch 'target'", message)

    def test_separate_git_dir_uses_explicit_primary_worktree_for_local_config(self):
        # D-5dcb640a / CK-3d1bbace: core.worktree can point outside the metadata directory.
        storage = self.tmp / "metadata"
        storage.mkdir()
        primary, profile, target = self.separate_worktrees(storage / ".git")
        git(primary, "config", "core.worktree", str(primary))
        (self.local / "environment.json").write_text(json.dumps({
            "person_dir": str(profile), "central_dir": str(self.tmp / "missing/example")}))
        (self.local / "repos.json").write_text(json.dumps({"projects": {str(self.ws): [str(self.repo)]}}))
        self.assertEqual(commit_gate.decide("git commit", target), (0, ""))
        config = primary / ".loome/config/project.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"delivery": {"project": "example"}}')
        with mock.patch.object(sys, "stderr", io.StringIO()) as err:
            code, message = commit_gate.decide("git commit", target)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json lists branch 'target'", message)

    def test_dangling_registry_link_keeps_the_personal_hint(self):
        # D-5dcb640a / CK-1dd3b18b: only strict readers distinguish a missing map from a dangling link.
        (self.local / "environment.json").write_text(json.dumps({"person_dir": str(self.repo)}))
        registry = self.local / "repos.json"
        target = self.local / "map"
        registry.symlink_to(target)
        self.assertEqual(repos.load(self.local.parent), {})
        code, message = commit_gate.decide("git commit", self.repo)
        self.assertEqual(code, 0)
        self.assertIn("no gate-evidence.json", message)
        with self.assertRaises(FileNotFoundError):
            repos.load(self.local.parent, strict=True)
        target.write_text('{"projects": {}}')
        self.assertEqual(repos.load(self.local.parent, strict=True), {})
        self.assertEqual(commit_gate.decide("git commit", self.repo), (0, ""))

    def test_business_commit_blocked_on_missing_evidence(self):
        self.write_evidence({})
        code, message = commit_gate.decide(f'git -C {self.repo} commit -m x', str(self.ws))
        self.assertEqual(code, 2)
        self.assertIn('Missing evidence', message)
        self.assertIn('requirements/R1/gate-evidence.json', message)

    def test_only_real_commits_are_checked(self):
        self.write_evidence({})
        for cmd in ('git log --grep commit', 'git show commit', f'git -C {self.repo} branch commit',
                    'echo "git commit"'):
            self.assertEqual(commit_gate.decide(cmd, str(self.repo))[0], 0, cmd)
        for cmd in (f'(cd {self.repo} && git commit -m x)', f'{{ cd {self.repo}; git commit; }}',
                    'FOO=1 git commit -m x', 'git -c user.name=a commit -m "a; cd /tmp"'):
            self.assertEqual(commit_gate.decide(cmd, str(self.repo))[0], 2, cmd)

    def test_direction_file_is_used_and_other_branches_unaffected(self):
        self.write_evidence({}, sub="dev-direction3")
        code, message = commit_gate.decide('git commit -m x', str(self.repo))
        self.assertEqual(code, 2)
        self.assertIn('dev-direction3', message)
        git(self.repo, 'checkout', '-q', '-b', 'feature/other')
        self.assertEqual(commit_gate.decide('git commit -m x', str(self.repo))[0], 0)

    def test_branch_claimed_twice_is_blocked(self):
        item = {'status': 'passed', 'evidence': 'ok'}
        for sub in ('dev-direction1', 'dev-direction2'):
            self.write_evidence({'tests': item, 'review': item}, sub=sub, phase='implementing')
        code, message = commit_gate.decide('git commit -m x', str(self.repo))
        self.assertEqual(code, 2)
        self.assertIn('claimed by several', message)

    def test_business_commit_passes_with_complete_evidence(self):
        item = {'status': 'passed', 'evidence': 'ok'}
        self.write_evidence({'tests': item, 'review': item})
        self.assertEqual(commit_gate.decide('git commit -m x', str(self.repo)), (0, ''))

    def test_missing_or_broken_checker_allows_with_a_note(self):
        self.write_evidence({})
        with mock.patch.object(commit_gate, "gate_checker", return_value=None):
            code, message = commit_gate.decide('git commit -m x', str(self.repo))
        self.assertEqual(code, 0)
        self.assertIn('no gate checker', message)
        broken = self.tmp / "broken.py"
        broken.write_text("raise SystemExit(3)\n")
        with mock.patch.object(commit_gate, "gate_checker", return_value=broken):
            code, message = commit_gate.decide('git commit -m x', str(self.repo))
        self.assertEqual(code, 0)
        self.assertIn('gate checker failed', message)
        # A crash with exit 1 (a traceback, e.g. a missing import) is not a verdict either.
        crash = self.tmp / "crash.py"
        crash.write_text("import no_such_module_for_loome_tests\n")
        with mock.patch.object(commit_gate, "gate_checker", return_value=crash):
            code, message = commit_gate.decide('git commit -m x', str(self.repo))
        self.assertEqual(code, 0)
        self.assertIn('gate checker failed', message)

    def test_doc_budget_blocks_at_commit(self):
        cfg = self.repo / ".loome/config"
        cfg.mkdir(parents=True)
        (cfg / "doc-budget.conf").write_text("warn 2 0 0 notes/*\nblock 3 0 0 *.md\n")
        (self.repo / "a.md").write_text("1\n")
        git(self.repo, "add", "a.md")
        git(self.repo, "commit", "-q", "-m", "a")
        (self.repo / "notes").mkdir()
        (self.repo / "notes/w.md").write_text("1\n2\n3\n4\n")
        git(self.repo, "add", "notes/w.md")
        self.assertEqual(commit_gate.decide('git commit -m x', str(self.repo))[0], 0)  # warn only
        (self.repo / "a.md").write_text("1\n2\n3\n4\n")  # modified, not staged
        self.assertEqual(commit_gate.decide('git commit -m x', str(self.repo))[0], 0)
        for cmd in ('git commit -am x', 'git commit --all -m x', 'git commit -a -m x', 'git commit -amx',
                    'git commit -qam "a b"'):
            code, message = commit_gate.decide(cmd, str(self.repo))
            self.assertEqual(code, 2, cmd)
            self.assertIn('doc-size: BLOCK a.md: 4 lines', message)
        self.assertEqual(commit_gate.decide('git commit -m -a', str(self.repo))[0], 0)
        # Pathspec commits take the working-tree copy of the named files only.
        for cmd in ('git commit -m x a.md', 'git commit -m x -- a.md', 'git commit -o a.md -m x',
                    'git commit -i -m x notes/w.md a.md', f'git -C {self.repo}/notes commit -m x ../a.md'):
            self.assertEqual(commit_gate.decide(cmd, str(self.repo))[0], 2, cmd)
        self.assertEqual(commit_gate.decide('git commit -m x notes/w.md', str(self.repo))[0], 0)
        git(self.repo, "add", "a.md")
        self.assertEqual(commit_gate.decide('git commit -m x', str(self.repo))[0], 2)
        # The state-root repository is exempt from the gate, not from doc budgets.
        self.assertEqual(commit_gate.decide(f'git -C {self.repo} commit -m x', str(self.ws))[0], 2)

    def test_main_output(self):
        payload = json.dumps({"tool_name": "Bash", "cwd": str(self.repo),
                              "tool_input": {"command": "git commit -m x"}})
        out = io.StringIO()
        with mock.patch('sys.stdin', io.StringIO(payload)), mock.patch('sys.stdout', out):
            self.assertEqual(commit_gate.main(), 0)
        self.assertIn('systemMessage', json.loads(out.getvalue()))
        for raw in ('not json', json.dumps({"tool_name": "Read"}), json.dumps([1])):
            with mock.patch('sys.stdin', io.StringIO(raw)):
                self.assertEqual(commit_gate.main(), 0)


# --- doc size -------------------------------------------------------------------

CONFIG = """# comment
skip   0    0      0      local/*
block  200  0      100    AGENTS.md
block  3    0      0      */index.md
warn   0    10     0      docs/*
warn   2    0      0      *
"""


class DocSizeTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(self.tmp / "repo")
        (self.repo / ".loome/config").mkdir(parents=True)
        (self.repo / ".loome/config/doc-budget.conf").write_text(CONFIG)

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def check(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(REPO / "core/hooks/doc_size.py"), "check", *args],
                              cwd=cwd or self.repo, capture_output=True, text=True)

    def hook(self, payload, cwd=None):
        return subprocess.run([sys.executable, str(REPO / "core/hooks/doc_size.py"), "hook"],
                              cwd=cwd or self.repo, input=json.dumps(payload),
                              capture_output=True, text=True)

    def test_rules_first_match_and_star_crosses_slash(self):
        self.write("a/b/index.md", "1\n2\n3\n4\n")       # block via */index.md
        self.write("docs/x.md", "中文中文中文中文中文中文")  # 12 chars, 36 bytes: warn on chars
        self.write("local/big.md", "x\n" * 50)           # skip
        self.write("ok.md", "1\n")
        git(self.repo, "add", "-A")
        r = self.check()
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("doc-size: BLOCK a/b/index.md: 4 lines, 8 chars, 8 bytes (limit 3/0/0; 0 = none)",
                      r.stderr)
        self.assertIn("doc-size: WARN docs/x.md: 0 lines, 12 chars, 36 bytes (limit 0/10/0; 0 = none)",
                      r.stderr)
        self.assertNotIn("local/big.md", r.stderr)
        self.assertTrue(r.stderr.rstrip().endswith("(section on splitting)."))

    def test_staged_checks_the_index(self):
        path = self.write("a/index.md", "1\n")
        git(self.repo, "add", "-A")
        path.write_text("1\n2\n3\n4\n")
        self.assertEqual(self.check("--staged").returncode, 0)
        git(self.repo, "add", "-A")
        self.assertEqual(self.check("--staged").returncode, 1)
        self.assertEqual(self.check("--staged", cwd=self.repo / "a").returncode, 1)

    def test_staged_files_and_bad_limits(self):
        path = self.write("a/index.md", "1\n")
        git(self.repo, "add", "-A")
        path.write_text("1\n2\n3\n4\n")
        self.assertEqual(self.check("--staged", "a/index.md").returncode, 0)  # reads the index
        self.assertEqual(self.check("a/index.md").returncode, 1)
        (self.repo / ".loome/config/doc-budget.conf").write_text("block x 0 0 *\n")
        self.assertEqual(self.check("a/index.md").returncode, 0)  # a non-number limit never reports

    def test_files_and_explicit_config(self):
        self.write("x.md", "1\n2\n3\n")
        r = self.check("x.md", "missing.md", "/etc/hosts")
        self.assertEqual(r.returncode, 0)  # warn only
        self.assertIn("WARN x.md", r.stderr)
        self.assertIn("no such file: missing.md", r.stderr)
        self.assertIn("outside repository: /etc/hosts", r.stderr)
        alt = self.write("alt.conf", "block 1 0 0 *\n")
        self.assertEqual(self.check("--config", str(alt), "x.md").returncode, 1)
        self.assertEqual(self.check("--config", "nope.conf", "x.md").returncode, 2)
        self.assertEqual(self.check("--bogus").returncode, 2)

    def test_without_config_nothing_is_checked(self):
        (self.repo / ".loome/config/doc-budget.conf").unlink()
        self.write("x.md", "x\n" * 999)
        self.assertIsNone(doc_size.find_config(self.repo, None))
        self.assertEqual(self.check("x.md").returncode, 0)

    def test_hook_reports_with_hints(self):
        block = self.write("a/index.md", "1\n2\n3\n4\n")
        r = self.hook({"cwd": str(self.repo), "tool_input": {"file_path": str(block)}})
        self.assertEqual(r.returncode, 2)
        self.assertIn("BLOCK a/index.md", r.stderr)
        self.assertIn("the commit will fail", r.stderr)
        warn = self.write("w.md", "1\n2\n3\n")
        r = self.hook({"tool_input": {"file_path": str(warn)}})
        self.assertEqual(r.returncode, 2)
        self.assertIn("Over a WARN budget", r.stderr)
        ok = self.write("o.md", "1\n")
        for payload in ({"tool_input": {"file_path": str(ok)}},
                        {"tool_input": {"file_path": str(self.write("x.txt", "1\n2\n3\n"))}},
                        {"tool_input": {"file_path": str(self.repo / "gone.md")}},
                        {"tool_input": None}, {}):
            self.assertEqual(self.hook(payload).returncode, 0, payload)
        r = subprocess.run([sys.executable, str(REPO / "core/hooks/doc_size.py"), "hook"],
                           input="not json", capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)

    def test_hook_without_git_uses_payload_cwd(self):
        plain = self.tmp / "plain"
        (plain / ".loome/config").mkdir(parents=True)
        (plain / ".loome/config/doc-budget.conf").write_text(CONFIG)
        (plain / "d").mkdir()
        f = plain / "d/index.md"
        f.write_text("1\n2\n3\n4\n")
        r = self.hook({"cwd": str(plain), "tool_input": {"file_path": str(f)}}, cwd=plain)
        self.assertEqual(r.returncode, 2)
        self.assertIn("BLOCK d/index.md", r.stderr)
        self.assertEqual(self.hook({"tool_input": {"file_path": str(f)}}, cwd=plain).returncode, 0)


class SecretGuardTests(LoomeTestCase):
    WITH_CORE_HOOKS = True

    def setUp(self):
        super().setUp()
        self.ok(self.install_user())
        self.sec = self.home / ".loome/secrets.env"
        self.sec.write_text("TOKEN=fake-secret-value\n")
        os.chmod(self.sec, 0o600)
        self.cmd = ('f="$HOME/.loome/core/hooks/secret_guard.py"; '
                    '[ -f "$f" ] || exit 0; exec python3 "$f"')

    def run_guard(self, tool, tool_input, cwd=None):
        payload = json.dumps({"tool_name": tool, "cwd": str(cwd or self.repo), "tool_input": tool_input})
        return subprocess.run(["sh", "-c", self.cmd], input=payload, text=True,
                              capture_output=True, cwd=cwd or self.repo, env=self.env)

    def test_blocks_file_and_search_tools_on_secrets_env(self):
        link = self.repo / "sneaky"
        os.symlink(self.sec, link)
        for tool, inp in (
            ("Read", {"file_path": str(self.sec)}),
            ("Read", {"file_path": "~/.loome/secrets.env"}),
            ("Read", {"file_path": str(link)}),
            ("Edit", {"file_path": str(self.sec)}),
            ("Write", {"file_path": str(self.sec)}),
            ("MultiEdit", {"file_path": str(self.sec)}),
            ("NotebookEdit", {"notebook_path": str(self.sec)}),
            ("Grep", {"path": str(self.sec), "pattern": "TOKEN"}),
            ("Grep", {"path": str(self.home / ".loome"), "pattern": "TOKEN"}),
            ("Grep", {"path": str(self.home), "pattern": "TOKEN"}),
            ("Grep", {"path": str(self.home / ".loome"), "pattern": "TOKEN", "glob": "*.{py,env}"}),
            ("Grep", {"path": str(self.home / ".loome"), "pattern": "TOKEN", "glob": "!*.py"}),
            ("Grep", {"path": str(self.home / ".loome"), "pattern": "TOKEN", "glob": r"secrets\.env"}),
            ("Glob", {"path": str(self.home / ".loome"), "pattern": "*.env"}),
            ("Glob", {"path": str(self.home / ".loome"), "pattern": "./secrets.env"}),
            ("Glob", {"path": str(self.home / ".loome"), "pattern": "core/../secrets.env"}),
            ("Glob", {"path": str(self.home / ".loome"), "pattern": "{core,secrets.env}"}),
            ("Glob", {"path": str(self.home), "pattern": str(self.sec)}),
            ("Glob", {"path": str(self.home), "pattern": r"\.loome/secrets.env"}),
        ):
            with self.subTest(tool=tool, inp=inp):
                r = self.run_guard(tool, inp)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("secret-guard:", r.stderr)

    def test_allows_file_and_search_tools_elsewhere(self):
        for tool, inp in (
            ("Read", {"file_path": str(self.home / ".loome/core/router.md")}),
            ("Grep", {"path": str(self.home / ".loome/core"), "pattern": "loome"}),
            ("Grep", {"path": str(self.repo), "pattern": "repo"}),
            ("Glob", {"path": str(self.home / ".loome"), "pattern": "core/**/*.md"}),
            ("Grep", {"path": str(self.home / ".loome"), "pattern": "def", "glob": "*.py"}),
        ):
            with self.subTest(tool=tool, inp=inp):
                r = self.run_guard(tool, inp)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_bash_blocks_reads_and_dumpers_but_allows_loome_commands(self):
        for bad in (
            "cat ~/.loome/secrets.env",
            "head -n 5 $HOME/.loome/secrets.env",
            "cat ~/.loome/sec''rets.env",
            "cat ~/.loome/*.env",
            "cat ~/.loome/*.{py,env}",
            "cat ~/.loome/{core,secrets.env}",
            "cd ~/.loome && cat s*",
            "cat ~/.loome/secrets.env # it's a comment",
            "echo 'a # b' && cat ~/.loome/secrets.env",
            "python3 ~/.loome/install/loome.py secret-headers --bearer TOKEN",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- env",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- env>/tmp/out",
            "`python3 ~/.loome/install/loome.py secret-exec TOKEN -- env`",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- sh</dev/null",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- node --eval=console.log(process.env)",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- printenv TOKEN",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- sh -c 'echo $TOKEN'",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- sh",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- nice env",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- nohup printenv",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- timeout 5 env",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- env -- printenv",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- jq -n env",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- python3 -c 'import os; print(os.environ)'",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- python3",
            "echo 'import os; print(os.environ)' | python3 ~/.loome/install/loome.py secret-exec TOKEN -- python3 -",
            "L=~/.loome/install/loome.py; python3 $L secret-exec TOKEN -- env",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- 'unterminated",
        ):
            with self.subTest(bad=bad):
                r = self.run_guard("Bash", {"command": bad})
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("secret-guard:", r.stderr)

        for good in (
            "python3 ~/.loome/install/loome.py doctor",
            "python3 ~/.loome/install/loome.py status",
            "python3 ~/.loome/install/loome.py secret check",
            "python3 ~/.loome/install/loome.py secret-exec TOKEN -- npx -y mcp-server",
            "ls ~/.loome/core/hooks/*.py",
            "cd ~/.loome/core && ls *.py",
            "git status",
        ):
            with self.subTest(good=good):
                r = self.run_guard("Bash", {"command": good})
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_bash_quoted_globs_are_not_globs(self):
        for good in (
            'python3 -B ~/.loome/core/delivery-workflow/delivery.py checks add --kind guard '
            '--guard-target permissions --title "Edits to harness config ask (expected)" '
            '--statement "passes when edits to .loome/**, .claude/** and similar harness config '
            "paths ask, as the local profile's files ask list intends\" "
            '--derived-from fp:9387e96b93f0 --level suggestion',
            "python3 $HOME/.loome/install/loome.py doctor '~/.loome/*'",
        ):
            with self.subTest(good=good):
                r = self.run_guard("Bash", {"command": good})
                self.assertEqual(r.returncode, 0, r.stderr)
        for bad in (
            "ls ~/.loome/*",
            "cat $HOME/.loome/*",
            "cat ~/.loome/**/*.env",
            "ls .loome/**",
            'cat "$HOME/.loome/"*',
            "echo 'x' && cat ~/.loome/*.env",
            "cd ~/.loome && cat s*",
            'bash -c "cat ~/.loome/*"',
            "sh -c 'cat ~/.loome/*'",
            'zsh -c "cat ~/.loome/*"',
            'sudo bash -c "cat ~/.loome/*"',
            'env bash -c "cat ~/.loome/*"',
            "echo x | xargs sh -c 'cat ~/.loome/*'",
            'eval "cat ~/.loome/*"',
            "script -q /dev/null -c 'cat ~/.loome/*'",
            "watch 'cat ~/.loome/*'",
            "ssh localhost 'cat ~/.loome/*'",
            'python3 -c "import glob; print(glob.glob(\'/x/.loome/*.env\'))"',
            "perl -e 'print <~/.loome/*.env>'",
            "node -e \"console.log('~/.loome/*.env')\"",
            "ruby -e 'puts Dir[\"~/.loome/*\"]'",
            """awk 'BEGIN{system("cat ~/.loome/*")}'""",
            "git -c alias.x='!cat ~/.loome/*.env' x",
            'echo "$(cat ~/.loome/*.env)"',
            'echo "`cat ~/.loome/*.env`"',
            'cat "$(ls -d ~/.loome/s*)"',
            'python3 ~/.loome/install/loome.py doctor "$(cat ~/.loome/*)"',
            'python3 ~/.loome/install/loome.py doctor "x" && cat "~/.loome/*"',
            'python3 /elsewhere/install/loome.py doctor "~/.loome/*"',
        ):
            with self.subTest(bad=bad):
                r = self.run_guard("Bash", {"command": bad})
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("secret-guard:", r.stderr)

    def test_custom_dotenv_resolver_and_malformed_input(self):
        custom = self.home / ".loome/custom.env"
        custom.write_text("ALT=1\n")
        cfg = self.home / ".loome/config/loome.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"secrets": {"resolvers": [{"dotenv": str(custom)}]}}))
        self.assertEqual(self.run_guard("Read", {"file_path": str(custom)}).returncode, 2)
        self.assertEqual(self.run_guard("Bash", {"command": f"cat {custom}"}).returncode, 2)
        # Malformed stdin and non-string cwd never crash the hook.
        r_bad = subprocess.run(["sh", "-c", self.cmd], input="not json", text=True,
                               capture_output=True, cwd=self.repo, env=self.env)
        self.assertEqual(r_bad.returncode, 0, r_bad.stderr)
        payload = json.dumps({"tool_name": "Read", "cwd": 123, "tool_input": {"file_path": str(self.sec)}})
        r_cwd = subprocess.run(["sh", "-c", self.cmd], input=payload, text=True,
                               capture_output=True, cwd=self.repo, env=self.env)
        self.assertEqual(r_cwd.returncode, 2, r_cwd.stderr)


# --- signal 6e369cc8f0b0: `rm -rf` prompted although the rm guard allows it -----------

class RmPolicyMatchesGuardTests(unittest.TestCase):
    """The ask rules for `rm -rf` (core/permissions.json) and the rm guard must agree on temp dirs."""

    @staticmethod
    def ask_rules():
        policy = json.loads((REPO / "core/permissions.json").read_text())
        return [e for e in policy["commands"]["ask"] if e[0] == "rm"]

    def test_no_ask_rule_for_a_delete_the_guard_allows(self):
        # Shapes of the prompted commands: the session scratchpad and temp folders (synthetic paths).
        for cmd in (f"rm -rf {SCRATCH}/work", "rm -rf /tmp/agent-x/out", "rm -fr /tmp/agent-x/out"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_rm(cmd), 0)  # the guard allows it ...
                words = cmd.split()
                prompted = [e for e in self.ask_rules() if words[:len(e)] == e]
                self.assertEqual(prompted, [], "... so the host must not ask either")

    def guard(self, cmd, cwd=None, state_root=None):
        """Run the installed-layout hook as the host does: `<home>/.loome/core/hooks/rm_guard.py`."""
        if not hasattr(self, "state"):
            home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            hooks = home / ".loome/core/hooks"
            hooks.mkdir(parents=True)
            shutil.copy(REPO / "core/hooks/rm_guard.py", hooks)
            shutil.copytree(REPO / "install/loome_install", home / ".loome/install/loome_install",
                            ignore=shutil.ignore_patterns("__pycache__"))
            self.home, self.hook = home, hooks / "rm_guard.py"
            self.state = home / "state"
            (self.state / "tmp/agent-20261126-demo").mkdir(parents=True)
        payload = json.dumps({'tool_name': 'Bash', 'cwd': cwd or str(self.state / "tmp/agent-20261126-demo"),
                              'tool_input': {'command': cmd}})
        env = {**os.environ, 'HOME': str(self.home), 'LOOME_STATE_ROOT': str(state_root or self.state)}
        # The sandbox's own temp dirs hold the fake install, so the system temp roots are switched off;
        # everything else (layout, state-root lookup, exit code) is the hook as the host runs it.
        runner = ("import importlib.util as u, sys; sp = u.spec_from_file_location('rm_guard', sys.argv[1]); "
                  "m = u.module_from_spec(sp); sp.loader.exec_module(m); m.TEMP_ROOTS[:] = ['/nonexistent']; "
                  "sys.exit(m.main())")
        return subprocess.run([sys.executable, "-c", runner, str(self.hook)], input=payload, text=True,
                              capture_output=True, env=env).returncode

    def test_guard_allows_a_relative_delete_inside_the_agent_temp_folder(self):
        self.assertEqual(self.guard('rm -rf rt/runs rt/reply.txt'), 0)

    def test_guard_allows_an_absolute_delete_under_the_state_root_tmp(self):
        self.guard('true')
        self.assertEqual(self.guard(f'rm -rf {self.state}/tmp/agent-20261126-demo/out'), 0)
        self.assertEqual(self.guard(f'rm -rf {self.state}/tmp/agent-20261126-demo'), 0)

    def test_guard_still_blocks_a_delete_outside_the_agent_temp_folders(self):
        self.guard('true')
        st = self.state
        for cmd in (f'rm -rf {st}/capture', f'rm -rf {st}/tmp', f'rm -rf {st}/tmp/notes.md',
                    f'rm -rf {st}/tmp/other/agent-x', 'rm -rf /work/repo/src'):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.guard(cmd), 2)
        self.assertEqual(self.guard('rm -rf rt', cwd=str(st / "tmp")), 2)

    def test_guard_does_not_trust_a_relative_path_after_cd(self):
        for cmd in ('cd /work && rm -rf repo', 'pushd /work; rm -rf repo', 'cd .. && rm -rf x'):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.guard(cmd), 2)

    def test_guard_blocks_a_delete_through_a_symlink_that_leaves_the_temp_folder(self):
        self.guard('true')
        outside = self.state / "keep"
        outside.mkdir()
        (self.state / "tmp/agent-20261126-demo/link").symlink_to(outside)
        self.assertEqual(self.guard('rm -rf link/'), 2)
        self.assertEqual(self.guard('rm -rf link'), 0)  # removes the link itself


if __name__ == "__main__":
    unittest.main()
