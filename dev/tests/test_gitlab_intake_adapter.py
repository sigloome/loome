"""Tests for the GitLab intake adapter (IT-9e9e29f8 AC1)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
DATA_CLI = REPO / "core" / "store" / "loome_data.py"
LOOME_CLI = REPO / "install" / "loome.py"
HOST_HOME_VARS = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class GitLabIntakeAdapterTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-gitlab-intake-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LOOME_", "GIT_")) and k not in HOST_HOME_VARS
        }
        self.env.update(
            HOME=str(self.home),
            GIT_CONFIG_NOSYSTEM="1",
            PYTHONDONTWRITEBYTECODE="1",
            LOOME_DATA_DB=str(self.tmp / "data.db"),
            LOOME_DATA_CLI=str(DATA_CLI),
        )
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.env, check=True)
        write_json(
            self.repo / "project" / "delivery" / "intake-rules.json",
            {
                "schema_version": 1,
                "owner": "alice",
                "default_priority": "P2",
                "rules": [],
            },
        )
        write_json(
            self.repo / ".loome" / "config" / "project.json",
            {
                "paths": {
                    "intake_rules": "project/delivery/intake-rules.json",
                    "intake_guide": "project/delivery/intake.md",
                    "requirements": "local/requirements",
                },
                "delivery": {
                    "project": "demo",
                    "entrypoints": {
                        "requirements": {"skill": "requirements-management", "provider": "local"},
                        "development": {"skill": "development-workflow", "method": "plain"},
                    },
                },
            },
        )

    def run_delivery(self, *args: str, script: Path = DELIVERY) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(script), *args],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"{args} failed:\n{proc.stdout}\n{proc.stderr}")
        env = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(env["ok"], env)
        return env["data"]

    def test_config_discovers_gitlab_source(self) -> None:
        cfg = self.run_delivery("config")
        self.assertIn("gitlab", cfg["sources"])

    def test_intake_add_gitlab_stays_new_and_dedups(self) -> None:
        first = self.run_delivery(
            "intake", "add",
            "--source", "gitlab",
            "--ref", "group/proj#209",
            "--title", "Fix login redirect",
            "--requester", "bob",
            "--assignee", "alice",
            "--kind", "bug",
            "--priority", "P1",
            "--received-at", "2026-12-20T09:00:00Z",
        )
        self.assertEqual(first["status"], "new")

        repeat = self.run_delivery(
            "intake", "add",
            "--source", "gitlab",
            "--ref", "group/proj#209",
            "--title", "Fix login redirect",
            "--summary", "seen again",
        )
        self.assertEqual(repeat["id"], first["id"])
        self.assertTrue(repeat["duplicate_ref"])

        items = self.run_delivery("intake", "list", "--source", "gitlab")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["ref"], "group/proj#209")

    def test_user_install_copies_gitlab_adapter(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(LOOME_CLI), "install", "--user"],
            cwd=REPO,
            env=self.env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        installed_adapter = self.home / ".loome" / "adapters" / "gitlab"
        self.assertTrue((installed_adapter / "README.md").is_file())
        channel_path = installed_adapter / "intake" / "channel.json"
        self.assertTrue(channel_path.is_file())
        self.assertEqual(json.loads(channel_path.read_text(encoding="utf-8")), {"source": "gitlab"})
        self.assertTrue((installed_adapter / "intake" / "README.md").is_file())

        installed_delivery = self.home / ".loome" / "core" / "delivery-workflow" / "delivery.py"
        cfg = self.run_delivery("config", script=installed_delivery)
        self.assertIn("gitlab", cfg["sources"])


if __name__ == "__main__":
    unittest.main()
