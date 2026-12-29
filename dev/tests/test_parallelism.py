"""Host parallelism adaptation tests (L1 install/skill/hook matrix + L2 real host CLI checks).

Every test runs against a fresh fake HOME and CODEX_HOME; nothing touches the real
home directory. L2 tests invoke the real local `codex`, `claude`, and `agy` binaries
when available on PATH (skipping only if a binary is absent).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "hooks"))

import session_rules  # noqa: E402
from test_install import LoomeTestCase  # noqa: E402

CLAUDE_CAP = 10_000
CODEX_TOKEN_CAP = 2_500


class ParallelismTestCase(LoomeTestCase):
    WITH_CORE_HOOKS = True

    def setUp(self):
        super().setUp()
        self.root = self.home / ".loome"
        self.codex = self.home / ".codex"
        self.gemini_cfg = self.home / ".gemini" / "config"
        self.claude_settings = self.home / ".claude" / "settings.json"
        self.codex_config = self.codex / "config.toml"

    def set_user_parallelism(self, value: str | None) -> None:
        cfg_path = self.root / "config" / "loome.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {"schema": 1}
        data.pop("parallelism", None)
        if value is not None:
            data["parallelism"] = value
        cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def read_claude(self) -> dict:
        return json.loads(self.claude_settings.read_text(encoding="utf-8")) if self.claude_settings.is_file() else {}

    def read_codex(self) -> dict:
        return tomllib.loads(self.codex_config.read_text(encoding="utf-8")) if self.codex_config.is_file() else {}

    def doctor(self, *args, env=None):
        return self.loome("doctor", *args, script=self.root / "install/loome.py", env=env)

    def run_shell(self, command: str, payload: dict, cwd: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", "-c", command],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=cwd,
            env=self.env,
        )


class HostParallelismMatrixTests(ParallelismTestCase):
    def test_claude_code_all_tiers_transitions_and_uninstall(self):
        # Default install -> max: Agent Teams enabled + claude-agent-teams linked to Claude only.
        self.ok(self.install_user())
        s = self.read_claude()
        self.assertEqual(s["env"]["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"], "1")
        self.assertEqual(s["teammateMode"], "auto")
        self.assertNotIn("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", s.get("env", {}))
        self.assertTrue((self.home / ".claude/skills/claude-agent-teams/SKILL.md").is_file())
        self.assertFalse(os.path.lexists(self.home / ".agents/skills/claude-agent-teams"))
        self.assertFalse(os.path.lexists(self.gemini_cfg / "skills/claude-agent-teams"))
        self.ok(self.doctor())

        # Reinstall is idempotent.
        before = self.snapshot(self.home)
        self.assertIn("0 change(s)", self.ok(self.install_user()).stdout)
        self.assertEqual(self.snapshot(self.home), before)

        # Switch to conservative -> doctor flags drift; reinstall clears Agent Teams and skill link.
        self.set_user_parallelism("conservative")
        drift = self.doctor()
        self.assertEqual(drift.returncode, 1, drift.stdout)
        self.assertIn("pointer stale", drift.stdout)
        self.ok(self.install_user())
        s = self.read_claude()
        self.assertNotIn("CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS", s.get("env", {}))
        self.assertNotIn("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", s.get("env", {}))
        self.assertNotIn("teammateMode", s)
        self.assertFalse(os.path.lexists(self.home / ".claude/skills/claude-agent-teams"))
        self.ok(self.doctor())

        # Switch to off -> disables background tasks; Agent Teams and skill stay absent.
        self.set_user_parallelism("off")
        self.ok(self.install_user())
        s = self.read_claude()
        self.assertEqual(s["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1")
        self.assertNotIn("CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS", s.get("env", {}))
        self.assertNotIn("teammateMode", s)
        self.assertFalse(os.path.lexists(self.home / ".claude/skills/claude-agent-teams"))
        self.ok(self.doctor())

        # Switch back to max -> restores Agent Teams and removes DISABLE_BACKGROUND_TASKS.
        self.set_user_parallelism("max")
        self.ok(self.install_user())
        s = self.read_claude()
        self.assertEqual(s["env"]["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"], "1")
        self.assertEqual(s["teammateMode"], "auto")
        self.assertNotIn("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", s.get("env", {}))
        self.assertTrue((self.home / ".claude/skills/claude-agent-teams/SKILL.md").is_file())
        self.ok(self.doctor())

        # Uninstall cleans up all loome-owned parallelism settings and metadata.
        self.ok(self.loome("uninstall"))
        self.assertFalse(self.claude_settings.exists())
        self.assertFalse((self.root / "parallelism-values.json").exists())

    def test_codex_all_tiers_transitions_and_uninstall(self):
        self.codex.mkdir(parents=True, exist_ok=True)
        self.codex_config.write_text('model = "gpt-5"\n', encoding="utf-8")

        # Default -> max
        self.ok(self.install_user())
        c = self.read_codex()
        self.assertEqual(c["model"], "gpt-5")
        self.assertIs(c["features"]["multi_agent"], True)
        self.assertEqual(c["agents"]["max_concurrent_threads_per_session"], 6)
        self.assertEqual(c["agents"]["max_depth"], 1)
        self.ok(self.doctor())

        # conservative -> 2 threads
        self.set_user_parallelism("conservative")
        self.ok(self.install_user())
        c = self.read_codex()
        self.assertIs(c["features"]["multi_agent"], True)
        self.assertEqual(c["agents"]["max_concurrent_threads_per_session"], 2)
        self.assertEqual(c["agents"]["max_depth"], 1)
        self.ok(self.doctor())

        # off -> 1 thread, features.multi_agent dropped cleanly
        self.set_user_parallelism("off")
        self.ok(self.install_user())
        c = self.read_codex()
        self.assertNotIn("features", c)
        self.assertEqual(c["agents"]["max_concurrent_threads_per_session"], 1)
        self.assertEqual(c["agents"]["max_depth"], 1)
        self.ok(self.doctor())

        # Uninstall leaves user's own config.toml untouched.
        self.ok(self.loome("uninstall"))
        self.assertEqual(self.codex_config.read_text(encoding="utf-8"), 'model = "gpt-5"\n')

    def test_antigravity_skill_isolation_and_tier_gating(self):
        self.ok(self.install_user())
        # Under max, agy-auto-swarm links ONLY into ~/.gemini/config/skills/ (not Claude or Codex ~/.agents/skills/).
        agy_link = self.gemini_cfg / "skills" / "agy-auto-swarm"
        self.assertTrue((agy_link / "SKILL.md").is_file())
        self.assertFalse(os.path.lexists(self.home / ".claude/skills/agy-auto-swarm"))
        self.assertFalse(os.path.lexists(self.home / ".agents/skills/agy-auto-swarm"))
        # Desktop App's protected config.json is never created.
        self.assertFalse((self.gemini_cfg / "config.json").exists())

        for tier in ("conservative", "off"):
            with self.subTest(tier=tier):
                self.set_user_parallelism(tier)
                self.ok(self.install_user())
                self.assertFalse(os.path.lexists(agy_link))
                self.assertFalse(os.path.lexists(self.home / ".agents/skills/agy-auto-swarm"))
                self.ok(self.doctor())

        self.set_user_parallelism("max")
        self.ok(self.install_user())
        self.assertTrue((agy_link / "SKILL.md").is_file())
        self.ok(self.doctor())

    def test_repo_install_does_not_leak_adapter_skills_into_shared_agents_dir(self):
        self.ok(self.install_repo())
        # Claude-only skill links into <repo>/.claude/skills/ only.
        self.assertTrue((self.repo / ".claude/skills/claude-agent-teams/SKILL.md").is_file())
        self.assertFalse(os.path.lexists(self.repo / ".agents/skills/claude-agent-teams"))
        # Antigravity-only skill must NOT leak into shared <repo>/.agents/skills/ (visible to Codex).
        self.assertFalse(os.path.lexists(self.repo / ".agents/skills/agy-auto-swarm"))
        self.assertFalse(os.path.lexists(self.repo / ".claude/skills/agy-auto-swarm"))

    def test_coexistence_with_posture_and_codex_existing_agents_tables(self):
        person = self.tmp / "person-env"
        (person / "environments").mkdir(parents=True)
        (person / "environments" / "local.json").write_text(json.dumps({
            "posture": {"permission_mode": "bypass", "sandbox": True, "network": True},
        }))
        self.codex.mkdir(parents=True, exist_ok=True)
        self.codex_config.write_text(
            '[agents]\njob_max_runtime_seconds = 900\n\n'
            '[agents.explorer]\ndescription = "Read-only research"\n',
            encoding="utf-8",
        )
        self.ok(self.install_user())
        self.ok(self.loome("restore", "--env", "local", "--person", str(person)))
        # Both posture and parallelism values coexist in Claude settings and Codex config.
        s = self.read_claude()
        self.assertEqual(s["permissions"]["defaultMode"], "bypassPermissions")
        self.assertEqual(s["env"]["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"], "1")
        c = self.read_codex()
        self.assertEqual(c["approval_policy"], "never")
        self.assertEqual(c["agents"]["max_concurrent_threads_per_session"], 6)
        self.assertEqual(c["agents"]["job_max_runtime_seconds"], 900)
        self.assertEqual(c["agents"]["explorer"]["description"], "Read-only research")
        self.ok(self.doctor())

        # Switching parallelism tier leaves posture and user's [agents] entries intact.
        self.set_user_parallelism("off")
        self.ok(self.install_user())
        s = self.read_claude()
        self.assertEqual(s["permissions"]["defaultMode"], "bypassPermissions")
        self.assertEqual(s["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1")
        c = self.read_codex()
        self.assertEqual(c["approval_policy"], "never")
        self.assertEqual(c["agents"]["max_concurrent_threads_per_session"], 1)
        self.assertEqual(c["agents"]["job_max_runtime_seconds"], 900)
        self.assertEqual(c["agents"]["explorer"]["description"], "Read-only research")
        self.ok(self.doctor())

        # Uninstall cleans loome-owned posture and parallelism keys, restoring user's [agents] tables.
        self.ok(self.loome("uninstall"))
        c = self.read_codex()
        self.assertEqual(c, {"agents": {"job_max_runtime_seconds": 900,
                                        "explorer": {"description": "Read-only research"}}})

    def test_dangling_loome_json_symlink_and_negative_host_hints(self):
        self.ok(self.install_user())
        # Negative tests for session_rules.host_parallelism_hint() and host_model_tiers_hint().
        core = self.root / "core"
        self.assertIsNone(session_rules.host_parallelism_hint("max", "../etc", core))
        self.assertIsNone(session_rules.host_parallelism_hint("max", "unknown-host", core))
        self.assertIsNone(session_rules.host_parallelism_hint("max", None, core))
        self.assertIsNone(session_rules.host_model_tiers_hint("../etc", core))
        self.assertIsNone(session_rules.host_model_tiers_hint("unknown-host", core))
        self.assertIsNone(session_rules.host_model_tiers_hint(None, core))
        self.assertIsNone(session_rules.host_model_tiers_hint("nonexistent-host", core))
        cc_mt = session_rules.host_model_tiers_hint("claude-code", core)
        self.assertIsNotNone(cc_mt)
        self.assertIn("sonnet", cc_mt)
        agy_mt = session_rules.host_model_tiers_hint("antigravity", core)
        self.assertIsNotNone(agy_mt)
        self.assertIn("gemini-4-neon", agy_mt)
        self.assertIn("gemini-4-hydrogen", agy_mt)
        # Boundary cases: whitespace-only hint and oversized model-tiers.json both return None.
        mt_file = self.root / "adapters" / "antigravity" / "model-tiers.json"
        saved_mt = mt_file.read_text(encoding="utf-8")
        try:
            mt_file.write_text(json.dumps({"hint": "   "}), encoding="utf-8")
            self.assertIsNone(session_rules.host_model_tiers_hint("antigravity", core))
            mt_file.write_text(json.dumps({"hint": "x" * (session_rules.CONFIG_LIMIT + 10)}), encoding="utf-8")
            self.assertIsNone(session_rules.host_model_tiers_hint("antigravity", core))
        finally:
            mt_file.write_text(saved_mt, encoding="utf-8")
        # Dangling symlink at config/loome.json must be refused rather than silently defaulting to max.
        cfg = self.root / "config" / "loome.json"
        cfg.unlink()
        cfg.symlink_to(self.tmp / "nonexistent.json")
        res = self.install_user()
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("is a symlink", res.stderr)

    def test_user_owned_values_preserved_and_conflicts_block(self):
        # Identical user-owned values stay user-owned and survive uninstall.
        self.claude_settings.parent.mkdir(parents=True, exist_ok=True)
        self.claude_settings.write_text(json.dumps({"teammateMode": "auto"}, indent=2) + "\n")
        self.codex.mkdir(parents=True, exist_ok=True)
        self.codex_config.write_text("[agents]\nmax_depth = 1\n", encoding="utf-8")
        self.ok(self.install_user())
        self.ok(self.doctor())
        self.ok(self.loome("uninstall"))
        self.assertEqual(self.read_claude(), {"teammateMode": "auto"})
        self.assertEqual(self.read_codex(), {"agents": {"max_depth": 1}})

        # Conflicting user-owned value blocks install; --skip-conflicts keeps user's value.
        self.claude_settings.write_text(json.dumps({"teammateMode": "tmux"}, indent=2) + "\n")
        self.codex_config.write_text("[agents]\nmax_concurrent_threads_per_session = 10\n", encoding="utf-8")
        blocked = self.install_user()
        self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
        self.assertIn("teammateMode", blocked.stdout)
        self.assertIn("max_concurrent_threads_per_session", blocked.stdout)
        skipped = self.loome("install", "--skip-conflicts")
        self.assertEqual(skipped.returncode, 3, skipped.stdout + skipped.stderr)
        self.assertEqual(self.read_claude()["teammateMode"], "tmux")
        self.assertEqual(self.read_codex()["agents"]["max_concurrent_threads_per_session"], 10)
        doc = self.ok(self.doctor())
        self.assertIn("pointer skipped", doc.stdout)

    def test_invalid_parallelism_value_refused_by_install(self):
        self.ok(self.install_user())
        self.set_user_parallelism("turbo")
        res = self.install_user()
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("parallelism must be one of", res.stderr)

    def test_migrate_user_skips_loome_owned_parallelism_values(self):
        self.ok(self.install_user())
        sys.path.insert(0, str(self.source / "install"))
        try:
            from loome_install import migrate  # noqa: PLC0415
            old_env = dict(os.environ)
            os.environ["HOME"] = str(self.home)
            os.environ.pop("CODEX_HOME", None)
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            try:
                reads = migrate.collect_user(self.source)
            finally:
                os.environ.clear()
                os.environ.update(old_env)
        finally:
            sys.path.pop(0)
        by_adapter = {r["adapter"]: r for r in reads}
        claude_items = {n["item"] for n in by_adapter["adapters/claude-code"]["notes"]}
        self.assertNotIn("teammateMode", claude_items)
        self.assertNotIn("env", claude_items)
        codex_items = {n["item"] for n in by_adapter["adapters/codex"]["notes"]}
        self.assertNotIn("features", codex_items)
        self.assertNotIn("agents", codex_items)

    def test_session_rules_host_hints_all_hosts_tiers_and_budget(self):
        self.ok(self.install_user())
        # Include a realistic English project rules.md (~190 estimated tokens, 8 lines) to verify the budget
        # headroom. The always-on rules have grown (6.1k characters), so 13 lines (~300 tokens) with a long
        # temp path no longer fit and correctly degrade to a pointer; keep a margin for long temp paths.
        proj_rules = self.repo / ".loome/config/rules.md"
        proj_rules.parent.mkdir(parents=True, exist_ok=True)
        proj_rules.write_text("- Team rule: keep index files current and link designs before merging.\n" * 8)

        claude_cmd = [h["command"] for g in self.read_claude()["hooks"]["SessionStart"]
                      for h in g["hooks"] if "session_rules.py" in h["command"]][0]
        codex_hooks = json.loads((self.codex / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        codex_cmd = [h["command"] for g in codex_hooks["SessionStart"]
                     for h in g["hooks"] if "session_rules.py" in h["command"]][0]
        agy_hooks = json.loads((self.gemini_cfg / "hooks.json").read_text(encoding="utf-8"))["loome"]
        agy_cmd = [h["command"] for h in agy_hooks["SessionStart"] if "session_rules.py" in h["command"]][0]

        expected_snippets = {
            ("claude-code", "max"): ("claude-agent-teams", "/batch", "worktree"),
            ("claude-code", "conservative"): ("do not use Agent Teams",),
            ("claude-code", "off"): ("sequentially", "no background agents"),
            ("codex", "max"): ("spawn_agent", "6 threads"),
            ("codex", "conservative"): ("spawn_agent", "2 threads"),
            ("codex", "off"): ("sequentially", "at most 1 subagent"),
            ("antigravity", "max"): ("agy-auto-swarm", "invoke_subagent", "run_workflow", "same turn"),
            ("antigravity", "conservative"): ("invoke_subagent", "do not start swarm"),
            ("antigravity", "off"): ("strictly sequentially", "do not start swarm"),
        }

        for tier in ("max", "conservative", "off"):
            self.set_user_parallelism(tier)
            for host, cmd, is_agy in (("claude-code", claude_cmd, False),
                                      ("codex", codex_cmd, False),
                                      ("antigravity", agy_cmd, True)):
                with self.subTest(host=host, tier=tier):
                    payload = ({"hookEventName": "SessionStart", "cwd": str(self.repo),
                                "workspacePaths": [str(self.repo)]} if is_agy
                               else {"hook_event_name": "SessionStart", "cwd": str(self.repo)})
                    r = self.run_shell(cmd, payload, self.gemini_cfg if is_agy else self.repo)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    data = json.loads(r.stdout)
                    text = (data["injectSteps"][0]["systemMessage"]["systemMessage"] if is_agy
                            else data["hookSpecificOutput"]["additionalContext"])
                    self.assertIn(f"Parallelism setting: `{tier}`", text)
                    self.assertIn("Host parallelism:", text)
                    self.assertIn("Host model tiers:", text)
                    if is_agy:
                        self.assertIn("Gemini models only", text)
                        self.assertIn("never third-party Claude", text)
                        self.assertIn("gemini-4-neon", text)
                        self.assertIn("gemini-4-hydrogen", text)
                    elif host == "claude-code":
                        self.assertIn("Claude aliases only", text)
                        self.assertIn("sonnet", text)
                    elif host == "codex":
                        self.assertIn("Verified Codex models only", text)
                        self.assertIn("gpt-6.1-sol", text)
                    for needle in expected_snippets[(host, tier)]:
                        self.assertIn(needle, text)
                    # Budget check: project rules stay inlined, never degraded to pointer.
                    self.assertLessEqual(len(text), CLAUDE_CAP)
                    self.assertLessEqual(session_rules.estimated_tokens(text), CODEX_TOKEN_CAP)
                    self.assertIn("Project rules (from", text)
                    self.assertNotIn("too long to include here", text)

        # Project-level override takes effect dynamically at SessionStart when user does not set parallelism.
        self.set_user_parallelism(None)
        (self.repo / ".loome/config/loome.json").write_text(json.dumps({"parallelism": "off"}))
        r = self.run_shell(agy_cmd, {"hookEventName": "SessionStart", "cwd": str(self.repo),
                                     "workspacePaths": [str(self.repo)]}, self.gemini_cfg)
        self.assertEqual(r.returncode, 0, r.stderr)
        agy_text = json.loads(r.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Parallelism setting: `off`", agy_text)
        self.assertIn("do not start swarm", agy_text)

    def test_verify_parallelism_agy_probe_uses_closed_pipe_stdin_and_new_session(self):
        """Even when invoked with /dev/null on parent stdin, run_agy_probe gives agy a closed FIFO and new session."""
        probe = self.tmp / "vp_stdin_probe.json"
        fake_bin_dir = self.tmp / "fake_bin"
        fake_bin_dir.mkdir()
        fake_agy = fake_bin_dir / "agy"
        fake_agy.write_text(
            f"#!{sys.executable}\n"
            "import json, os, stat, sys\n"
            "st = os.fstat(0).st_mode\n"
            "info = {\n"
            "    'is_fifo': stat.S_ISFIFO(st),\n"
            "    'is_chr': stat.S_ISCHR(st),\n"
            "    'eof_data': sys.stdin.read(),\n"
            "    'new_session': (os.getsid(0) == os.getpid()) if hasattr(os, 'getsid') else True,\n"
            "}\n"
            f"open({str(probe)!r}, 'w', encoding='utf-8').write(json.dumps(info))\n"
            "print(json.dumps({'type': 'result', 'response': 'ok'}))\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        vp_path = Path(__file__).resolve().parents[2] / "dev" / "bench" / "parallelism" / "verify_parallelism.py"
        driver = (
            "import importlib.util\n"
            f"spec = importlib.util.spec_from_file_location('vp', {str(vp_path)!r})\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "res = mod.run_agy_probe('off', None, False, 10)\n"
            "assert res['exit_code'] == 0, res\n"
        )
        env = dict(self.env, PATH=f"{fake_bin_dir}{os.pathsep}{self.env.get('PATH', '')}")
        proc = subprocess.run(
            [sys.executable, "-B", "-c", driver],
            stdin=subprocess.DEVNULL,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        info = json.loads(probe.read_text(encoding="utf-8"))
        self.assertTrue(info["is_fifo"], info)
        self.assertFalse(info["is_chr"], info)
        self.assertEqual(info["eof_data"], "")
        self.assertTrue(info["new_session"], info)


class RealHostCLIVerificationTests(ParallelismTestCase):
    """L2: verify loome-rendered host configs against real installed CLIs in fake HOME."""

    def test_codex_cli_accepts_rendered_config_all_tiers(self):
        if shutil.which("codex") is None:
            self.skipTest("codex CLI not installed")
        env = dict(self.env, CODEX_HOME=str(self.codex))
        for tier in ("max", "conservative", "off"):
            with self.subTest(tier=tier):
                self.set_user_parallelism(tier)
                self.ok(self.loome("install", env=env))
                r = subprocess.run(["codex", "debug", "prompt-input"], env=env,
                                   capture_output=True, text=True, timeout=20)
                self.assertEqual(r.returncode, 0, f"codex rejected tier={tier} config: {r.stderr}")
                f = subprocess.run(["codex", "features", "list"], env=env,
                                   capture_output=True, text=True, timeout=20)
                self.assertEqual(f.returncode, 0, f.stderr)
                multi_line = [line for line in f.stdout.splitlines() if line.startswith("multi_agent ")]
                self.assertTrue(multi_line, f.stdout)
                if tier in ("max", "conservative"):
                    self.assertIn("true", multi_line[0])

    def test_claude_cli_accepts_rendered_settings_all_tiers(self):
        if shutil.which("claude") is None:
            self.skipTest("claude CLI not installed")
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(self.home / ".claude"))
        for tier in ("max", "conservative", "off"):
            with self.subTest(tier=tier):
                self.set_user_parallelism(tier)
                self.ok(self.loome("install", env=env))
                r = subprocess.run(
                    ["claude", "--settings", str(self.claude_settings), "agents", "--json"],
                    env=env, capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(r.returncode, 0, f"claude rejected tier={tier} settings: {r.stderr}")
                self.assertIsInstance(json.loads(r.stdout), list)

    def test_agy_cli_installed_and_tier_skills_consistent(self):
        if shutil.which("agy") is None:
            self.skipTest("agy CLI not installed")
        r = subprocess.run(["agy", "--version"], env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        for tier, expect_swarm in (("max", True), ("conservative", False), ("off", False)):
            with self.subTest(tier=tier):
                self.set_user_parallelism(tier)
                self.ok(self.install_user())
                self.assertEqual((self.gemini_cfg / "skills/agy-auto-swarm/SKILL.md").is_file(), expect_swarm)
                agy_hooks = json.loads((self.gemini_cfg / "hooks.json").read_text(encoding="utf-8"))["loome"]
                agy_cmd = [h["command"] for h in agy_hooks["SessionStart"] if "session_rules.py" in h["command"]][0]
                res = self.run_shell(agy_cmd, {"hookEventName": "SessionStart", "cwd": str(self.repo),
                                               "workspacePaths": [str(self.repo)]}, self.gemini_cfg)
                self.assertEqual(res.returncode, 0, res.stderr)
                msg = json.loads(res.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn(f"Parallelism setting: `{tier}`", msg)


if __name__ == "__main__":
    unittest.main()
