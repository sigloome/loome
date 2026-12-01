"""Tests for automatic feedback chain Step 1: pipeline config, presets, resolution,
`delivery.py pipeline status`, `loome restore` validation, and `loome doctor` checks
and per-host live/degraded reporting.

Uses fake HOME / CODEX_HOME / CLAUDE_CONFIG_DIR and temporary repos only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DELIVERY_DIR = ROOT / "core" / "delivery-workflow"
DELIVERY_CLI = DELIVERY_DIR / "delivery.py"
LOOME_CLI = ROOT / "install" / "loome.py"

sys.path.insert(0, str(DELIVERY_DIR))
import pipeline  # noqa: E402


def _clean_env(home: Path) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("LOOME_", "GIT_"))
        and k not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")
    }
    env.update({
        "HOME": str(home),
        "CODEX_HOME": str(home / ".codex"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def _git(repo: Path, env: dict[str, str], *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )


def _init_repo(path: Path, env: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, env, "init", "-q")
    _git(path, env, "config", "user.email", "test@example.com")
    _git(path, env, "config", "user.name", "Test")
    return path


class PipelineResolveTests(unittest.TestCase):
    def test_default_is_minimal_v1_all_off(self):
        res = pipeline.resolve()
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["warnings"], [])
        self.assertEqual(res["preset"]["id"], "minimal@1")
        self.assertEqual(res["preset"]["source"], "default")
        self.assertIsNone(res["preset"]["newer"])
        for stage in pipeline.STAGES:
            self.assertEqual(res["stages"][stage]["mode"], "off")
            self.assertEqual(res["stages"][stage]["source"], "preset:minimal@1")
        self.assertTrue(res["person_approval"]["value"])
        self.assertEqual(res["person_approval"]["source"], "preset:minimal@1")
        self.assertFalse(res["sessions"]["value"])
        self.assertFalse(res["sessions"]["effective"])
        self.assertEqual(res["thresholds"]["group_count"], 3)
        self.assertEqual(res["thresholds"]["group_sessions"], 2)
        self.assertEqual(res["thresholds"]["window_days"], 14)

    def test_standard_and_full_presets_match_design(self):
        std = pipeline.resolve({"preset": "standard@1"})
        self.assertEqual(std["errors"], [])
        self.assertEqual(
            {s: std["stages"][s]["mode"] for s in pipeline.STAGES},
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
        full = pipeline.resolve({"preset": "full@1"})
        self.assertEqual(full["errors"], [])
        self.assertEqual(
            {s: full["stages"][s]["mode"] for s in pipeline.STAGES},
            {
                "signals": "observe",
                "grouping": "observe",
                "intake": "suggest",
                "decisions": "observe",
                "checks": "enforce",
                "review_selection": "enforce",
                "merge_check": "enforce",
                "regression": "suggest",
                "report": "suggest",
            },
        )

    def test_newer_preset_version_reports_changed_and_added_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            for name in ("minimal@1.json", "standard@1.json"):
                src = pipeline.PRESETS_DIR / name
                (pdir / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            v2 = json.loads((pipeline.PRESETS_DIR / "standard@1.json").read_text(encoding="utf-8"))
            v2["id"] = "standard@2"
            v2["version"] = 2
            v2["stages"]["intake"] = {"mode": "suggest"}
            v2["stages"]["future_stage"] = {"mode": "observe"}
            (pdir / "standard@2.json").write_text(json.dumps(v2), encoding="utf-8")

            res = pipeline.resolve({"preset": "standard@1"}, presets_dir=pdir)
            self.assertEqual(res["errors"], [])
            self.assertEqual(res["preset"]["id"], "standard@1")
            self.assertEqual(
                res["preset"]["newer"],
                {
                    "id": "standard@2",
                    "changes": {
                        "intake": {"from": "observe", "to": "suggest"},
                        "future_stage": {"from": "off", "to": "observe"},
                    },
                },
            )

    def test_project_overrides_and_person_approval(self):
        res = pipeline.resolve({
            "preset": "standard@1",
            "person_approval": False,
            "stages": {
                "review_selection": {"mode": "off", "provider": "external"},
                "merge_check": {"mode": "enforce", "since": "2026-12-01"},
                "report": {"mode": "suggest", "destination": "local"},
            },
            "thresholds": {"group_count": 5, "window_days": 7},
        })
        self.assertEqual(res["errors"], [])
        self.assertFalse(res["person_approval"]["value"])
        self.assertEqual(res["person_approval"]["source"], "project")
        self.assertEqual(res["stages"]["review_selection"]["mode"], "off")
        self.assertEqual(res["stages"]["review_selection"]["provider"], "external")
        self.assertEqual(res["stages"]["review_selection"]["source"], "project")
        self.assertEqual(res["stages"]["merge_check"]["mode"], "enforce")
        self.assertEqual(res["stages"]["merge_check"]["since"], "2026-12-01")
        self.assertEqual(res["stages"]["report"]["destination"], "local")
        self.assertEqual(res["thresholds"]["group_count"], 5)
        self.assertEqual(res["thresholds"]["group_sessions"], 2)
        self.assertEqual(res["thresholds"]["window_days"], 7)

    def test_invalid_modes_cross_stage_and_boundaries(self):
        res = pipeline.resolve({
            "preset": "unknown@9",
            "sessions": True,
            "person_approval": "yes",
            "thresholds": {"group_count": True, "group_sessions": 0, "window_days": -1},
            "stages": {
                "signals": {"mode": "suggest", "provider": "bogus"},
                "report": {"mode": "enforce", "provider": "external", "destination": "  "},
                "checks": {"mode": "enforce"},
                "review_selection": {"mode": "enforce"},
                "merge_check": {"mode": "observe", "since": "2026-02-30"},
            },
        })
        joined = "\n".join(res["errors"])
        self.assertIn("unknown preset", joined)
        self.assertIn("sessions is person-layer only", joined)
        self.assertIn("person_approval must be true or false", joined)
        self.assertIn("thresholds.group_count", joined)
        self.assertIn("thresholds.group_sessions", joined)
        self.assertIn("thresholds.window_days", joined)
        self.assertIn("signals.mode", joined)
        self.assertIn("signals.provider", joined)
        self.assertIn("report.mode", joined)
        self.assertIn("report.provider: 'external' is not valid", joined)
        self.assertIn("report.destination", joined)
        self.assertIn("checks.mode is 'enforce'", joined)
        self.assertIn("review_selection.mode is 'enforce'", joined)
        self.assertIn("ISO date", joined)

    def test_falsy_non_dict_inputs_are_rejected(self):
        res = pipeline.resolve([], [])
        joined = "\n".join(res["errors"])
        self.assertIn("delivery.pipeline must be an object", joined)
        self.assertIn("person delivery.pipeline must be an object", joined)

    def test_per_check_mode_probation_and_cap(self):
        res = pipeline.resolve({
            "preset": "full@1",
            "checks": {
                "CK-1a2b3c4d": {"mode": "observe"},
            },
        })
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["warnings"], [])
        self.assertEqual(res["checks"]["CK-1a2b3c4d"]["mode"], "observe")

        res2 = pipeline.resolve({
            "preset": "standard@1",
            "checks": {
                "CK-deadbeef": {"mode": "enforce"},
                "CK-bad00000": {"mode": "bogus"},
            },
        })
        self.assertEqual(res2["checks"]["CK-deadbeef"]["mode"], "suggest")
        self.assertTrue(any("capped at suggest" in w for w in res2["warnings"]))
        self.assertTrue(any("CK-bad00000" in e for e in res2["errors"]))

    def test_person_layer_tighten_only_and_sessions_consent(self):
        # Project is minimal@1; person raises signals to observe and sets sessions: true.
        res = pipeline.resolve(
            {"preset": "minimal@1"},
            {"sessions": True, "stages": {"signals": {"mode": "observe"}, "report": {"mode": "suggest"}}},
            env_name="local",
        )
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["stages"]["signals"]["mode"], "observe")
        self.assertEqual(res["stages"]["signals"]["source"], "person")
        self.assertEqual(res["stages"]["report"]["mode"], "suggest")
        self.assertEqual(res["stages"]["report"]["source"], "person")
        self.assertTrue(res["sessions"]["value"])
        self.assertTrue(res["sessions"]["effective"])

        # Project signals is off and person only sets sessions: true -> ceiling keeps effective False.
        res_off = pipeline.resolve({"preset": "minimal@1"}, {"sessions": True}, env_name="local")
        self.assertEqual(res_off["errors"], [])
        self.assertTrue(res_off["sessions"]["value"])
        self.assertFalse(res_off["sessions"]["effective"])

        # Person tries to lower report, raise signals past ceiling, pass extra stage key,
        # configure checks, set enforce, or enable sessions in bot / cloud env.
        for bad_env in ("bot", "cloud"):
            bad = pipeline.resolve(
                {"preset": "standard@1"},
                {
                    "sessions": True,
                    "stages": {
                        "signals": {"mode": "suggest", "provider": "external"},
                        "report": {"mode": "observe"},
                        "checks": {"mode": "suggest"},
                        "regression": {"mode": "enforce"},
                    },
                },
                env_name=bad_env,
            )
            joined = "\n".join(bad["errors"])
            self.assertIn("cannot lower", joined)
            self.assertIn("exceeds person ceiling", joined)
            self.assertIn("person layer may only set 'mode'", joined)
            self.assertIn("cannot configure 'checks'", joined)
            self.assertIn("cannot set 'enforce'", joined)
            self.assertIn("PV-6", joined)
            self.assertEqual(bad["stages"]["report"]["mode"], "suggest")
            self.assertFalse(bad["sessions"]["effective"])

    def test_load_person_layer_fallback_and_malformed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # Fallback to user/environments/local.json when local/environment.json has no delivery.
            (root / "local").mkdir(parents=True)
            (root / "local" / "environment.json").write_text(json.dumps({"env": "local"}), encoding="utf-8")
            (root / "user" / "environments").mkdir(parents=True)
            (root / "user" / "environments" / "local.json").write_text(
                json.dumps({"delivery": {"pipeline": {"sessions": True}}}),
                encoding="utf-8",
            )
            pipe, env_name, src, errs = pipeline.load_person_layer(root)
            self.assertEqual(errs, [])
            self.assertEqual(env_name, "local")
            self.assertEqual(pipe, {"sessions": True})
            self.assertTrue(src and src.endswith("user/environments/local.json"))

            # Non-object delivery in local/environment.json is reported, not silently skipped.
            (root / "local" / "environment.json").write_text(
                json.dumps({"env": "local", "delivery": []}), encoding="utf-8"
            )
            pipe2, _, _, errs2 = pipeline.load_person_layer(root)
            self.assertIsNone(pipe2)
            self.assertTrue(any("delivery must be an object" in e for e in errs2))

            # Non-object root in local/environment.json is reported.
            (root / "local" / "environment.json").write_text("[]", encoding="utf-8")
            pipe3, _, _, errs3 = pipeline.load_person_layer(root)
            self.assertIsNone(pipe3)
            self.assertTrue(any("must be an object" in e for e in errs3))


class PipelineCliAndDoctorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = _clean_env(self.home)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd,
            cwd=cwd or self.tmp,
            env=env or self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )

    def test_delivery_pipeline_status_default_warnings_and_restore(self):
        # Without project.json, defaults to minimal@1.
        empty_repo = _init_repo(self.tmp / "empty-proj", self.env)
        p0 = self._run([sys.executable, "-B", str(DELIVERY_CLI), "pipeline", "status"], cwd=empty_repo)
        self.assertEqual(p0.returncode, 0, p0.stdout + p0.stderr)
        env0 = json.loads(p0.stdout)
        self.assertEqual(env0["schema"], 1)
        self.assertTrue(env0["ok"])
        self.assertEqual(env0["data"]["preset"]["id"], "minimal@1")
        self.assertEqual(env0["warnings"], [])

        person = _init_repo(self.tmp / "env-repo", self.env)
        (person / "environments").mkdir()
        (person / "environments" / "local.json").write_text(
            json.dumps({
                "delivery": {
                    "pipeline": {
                        "sessions": True,
                        "stages": {"regression": {"mode": "suggest"}},
                    }
                }
            }),
            encoding="utf-8",
        )
        project = _init_repo(self.tmp / "proj", self.env)
        (project / ".loome" / "config").mkdir(parents=True)
        (project / ".loome" / "config" / "project.json").write_text(
            json.dumps({
                "delivery": {
                    "project": "demo",
                    "pipeline": {
                        "preset": "standard@1",
                        "person_approval": False,
                        "checks": {"CK-11111111": {"mode": "enforce"}},
                    },
                }
            }),
            encoding="utf-8",
        )

        r = self._run([sys.executable, str(LOOME_CLI), "restore", "--env", "local",
                       "--person", str(person), "--repo", str(project)])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        # Verify `delivery.py pipeline status` allow rule rendered for both Claude and Codex.
        claude_settings = json.loads((self.home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertTrue(
            any("delivery.py pipeline status" in rule for rule in claude_settings["permissions"]["allow"])
        )
        codex_rules = (self.home / ".codex" / "rules" / "loome.rules").read_text(encoding="utf-8")
        self.assertIn('"pipeline", "status"', codex_rules)

        p = self._run([sys.executable, "-B", str(DELIVERY_CLI), "pipeline", "status"], cwd=project)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        env = json.loads(p.stdout)
        self.assertTrue(env["ok"])
        self.assertTrue(any("capped at suggest" in w for w in env["warnings"]))
        data = env["data"]
        self.assertEqual(data["preset"]["id"], "standard@1")
        self.assertFalse(data["person_approval"]["value"])
        self.assertEqual(data["stages"]["regression"]["mode"], "suggest")
        self.assertEqual(data["stages"]["regression"]["source"], "person")
        self.assertTrue(data["sessions"]["value"])
        self.assertTrue(data["sessions"]["effective"])
        self.assertEqual(data["errors"], [])

    def test_restore_rejects_invalid_person_pipeline_in_bot_env(self):
        person = _init_repo(self.tmp / "bad-env-repo", self.env)
        (person / "environments").mkdir()
        (person / "environments" / "bot.json").write_text(
            json.dumps({"delivery": {"pipeline": {"sessions": True}}}),
            encoding="utf-8",
        )
        r = self._run([sys.executable, str(LOOME_CLI), "restore", "--env", "bot", "--person", str(person)])
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("PV-6", r.stderr)
        self.assertFalse((self.home / ".loome" / "local" / "environment.json").exists())

    def test_doctor_reports_invalid_modes_person_errors_and_live_degraded_hosts(self):
        r = self._run([sys.executable, str(LOOME_CLI), "install", "--user"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        # Clean install: doctor ok, per-host live, last reconcile never.
        d = self._run([sys.executable, str(LOOME_CLI), "doctor", "--user"])
        self.assertEqual(d.returncode, 0, d.stdout + d.stderr)
        self.assertIn("chain (claude-code): live", d.stdout)
        self.assertIn("chain (codex): live", d.stdout)
        self.assertIn("last reconcile: never", d.stdout)

        # Record a last-reconcile timestamp and verify doctor prints it.
        fb = self.home / ".loome" / "local" / "feedback"
        fb.mkdir(parents=True, exist_ok=True)
        (fb / "last-reconcile.json").write_text(json.dumps({"at": "2026-11-30T21:00:00Z"}), encoding="utf-8")
        d_rec = self._run([sys.executable, str(LOOME_CLI), "doctor", "--user"])
        self.assertEqual(d_rec.returncode, 0, d_rec.stdout + d_rec.stderr)
        self.assertIn("last reconcile: 2026-11-30T21:00:00Z", d_rec.stdout)

        # Remove Codex hook trust -> codex degraded (hooks not trusted) and trust pointers missing.
        codex_cfg = self.home / ".codex" / "config.toml"
        codex_cfg.write_text("", encoding="utf-8")
        d_deg = self._run([sys.executable, str(LOOME_CLI), "doctor", "--user"])
        self.assertEqual(d_deg.returncode, 1, d_deg.stdout + d_deg.stderr)
        self.assertIn("chain (codex): degraded (hooks not trusted; reconcile only)", d_deg.stdout)
        self.assertIn("chain (claude-code): live", d_deg.stdout)

        # Remove Claude hooks -> claude-code degraded (hooks missing).
        claude_path = self.home / ".claude" / "settings.json"
        claude_data = json.loads(claude_path.read_text(encoding="utf-8"))
        claude_data.pop("hooks", None)
        claude_path.write_text(json.dumps(claude_data), encoding="utf-8")
        d_miss = self._run([sys.executable, str(LOOME_CLI), "doctor", "--user"])
        self.assertEqual(d_miss.returncode, 1, d_miss.stdout + d_miss.stderr)
        self.assertIn("chain (claude-code): degraded (hooks missing; reconcile only)", d_miss.stdout)

        # Repair install before checking project/person config errors.
        self.assertEqual(self._run([sys.executable, str(LOOME_CLI), "install", "--user"]).returncode, 0)

        # Hand-edited invalid person layer + malformed project.json: person error is NOT dropped.
        (self.home / ".loome" / "local" / "environment.json").write_text(
            json.dumps({"env": "local", "delivery": {"pipeline": {"stages": {"checks": {"mode": "suggest"}}}}}),
            encoding="utf-8",
        )
        bad_proj = _init_repo(self.tmp / "bad-proj", self.env)
        (bad_proj / ".loome" / "config").mkdir(parents=True)
        (bad_proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": []}), encoding="utf-8"
        )
        d_bad = self._run([sys.executable, str(LOOME_CLI), "doctor", "--user"], cwd=bad_proj)
        self.assertEqual(d_bad.returncode, 1, d_bad.stdout + d_bad.stderr)
        self.assertIn("delivery must be an object", d_bad.stdout)
        self.assertIn("cannot configure 'checks'", d_bad.stdout)

        # Quiet mode suppresses INFO lines and stdout is empty; PROBLEM lines go to stderr.
        d_quiet = self._run([sys.executable, str(LOOME_CLI), "doctor", "--user", "--quiet"], cwd=bad_proj)
        self.assertEqual(d_quiet.returncode, 1)
        self.assertEqual(d_quiet.stdout, "")
        self.assertNotIn("INFO", d_quiet.stderr)
        self.assertIn("PROBLEM pipeline", d_quiet.stderr)

    def test_doctor_repo_scope_codex_project_trust_and_project_config(self):
        repo = _init_repo(self.tmp / "repo-install", self.env)
        r = self._run([sys.executable, str(LOOME_CLI), "install", "--repo", str(repo)])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        # Repo is not trusted in Codex config.toml yet -> codex reports degraded (project not trusted).
        d1 = self._run([sys.executable, str(LOOME_CLI), "doctor", "--repo", str(repo)], cwd=repo)
        self.assertEqual(d1.returncode, 0, d1.stdout + d1.stderr)
        self.assertIn("chain (claude-code): live", d1.stdout)
        self.assertIn("chain (codex): degraded (project not trusted; reconcile only)", d1.stdout)

        # Trust the repo in Codex config.toml -> codex flips to live.
        codex_cfg = self.home / ".codex" / "config.toml"
        existing = codex_cfg.read_text(encoding="utf-8") if codex_cfg.is_file() else ""
        codex_cfg.write_text(
            existing + f'\n[projects.{json.dumps(str(repo))}]\ntrust_level = "trusted"\n',
            encoding="utf-8",
        )
        d2 = self._run([sys.executable, str(LOOME_CLI), "doctor", "--repo", str(repo)], cwd=repo)
        self.assertEqual(d2.returncode, 0, d2.stdout + d2.stderr)
        self.assertIn("chain (codex): live", d2.stdout)

        # Invalid pipeline mode in repo-scope project.json -> doctor fails with PROBLEM.
        (repo / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"pipeline": {"preset": "standard@1", "stages": {"signals": {"mode": "enforce"}}}}}),
            encoding="utf-8",
        )
        d3 = self._run([sys.executable, str(LOOME_CLI), "doctor", "--repo", str(repo)], cwd=repo)
        self.assertEqual(d3.returncode, 1, d3.stdout + d3.stderr)
        self.assertIn("PROBLEM pipeline", d3.stdout)
        self.assertIn("signals.mode", d3.stdout)

    def test_loome_own_project_config_resolves_standard_preset(self):
        cfg = ROOT / "dev" / "loome-project.json"
        r = self._run(
            [sys.executable, "-B", str(DELIVERY_CLI), "--config", str(cfg), "pipeline", "status"],
            cwd=ROOT,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        env = json.loads(r.stdout)
        self.assertTrue(env["ok"])
        data = env["data"]
        self.assertEqual(data["errors"], [])
        self.assertEqual(data["preset"]["id"], "standard@1")
        expected = {
            "signals": "observe",
            "grouping": "observe",
            "intake": "observe",
            "decisions": "observe",
            "checks": "suggest",
            "review_selection": "suggest",
            "merge_check": "observe",
            "regression": "observe",
            "report": "suggest",
        }
        self.assertEqual({k: v["mode"] for k, v in data["stages"].items()}, expected)
        self.assertEqual(data["stages"]["report"]["destination"], "origin")


if __name__ == "__main__":
    unittest.main()
