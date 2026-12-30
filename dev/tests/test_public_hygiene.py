"""Tests for core/hooks/public_hygiene.py (pre-commit / pre-push / tracked public-repo hygiene guard)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "core" / "hooks" / "public_hygiene.py"

sys.path.insert(0, str(REPO / "install"))
from loome_install import restore as restore_mod  # noqa: E402


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
    )


class PublicHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="loome-pub-hygiene-")
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self.env.pop("LOOME_PUBLIC_HYGIENE_PRIVATE_CONFIG", None)
        _git(self.repo, "init", "-q", "-b", "main", env=self.env)
        _git(self.repo, "config", "user.name", "oss-dev", env=self.env)
        _git(self.repo, "config", "user.email", "oss-dev@users.noreply.github.com", env=self.env)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {**self.env, **(extra_env or {})}
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "check", "--repo", str(self.repo), *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def _enable(self, extra: dict | None = None) -> None:
        cfg = {"schema": 1, "enabled": True, **(extra or {})}
        (self.repo / ".loome-public-hygiene.json").write_text(json.dumps(cfg), encoding="utf-8")

    def test_noop_without_repo_config(self) -> None:
        sample_path = "/" + "Users" + "/realprivateperson/secret"
        (self.repo / "a.txt").write_text(f"path {sample_path}\n", encoding="utf-8")
        _git(self.repo, "add", "a.txt", env=self.env)
        r = self._run("--staged")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_blocks_real_home_path_and_local_hostname_when_enabled(self) -> None:
        self._enable()
        sample_home = "/" + "Users" + "/privateuser99/work"
        sample_host = "MyLaptop-Pro" + ".local"
        (self.repo / "a.txt").write_text(
            f"home={sample_home}\nhost={sample_host}\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "a.txt", env=self.env)
        r = self._run("--staged")
        self.assertEqual(r.returncode, 1)
        self.assertIn("[home-path]", r.stderr)
        self.assertIn("[local-hostname]", r.stderr)

    def test_allows_generic_placeholders_and_synthetic_test_secrets(self) -> None:
        self._enable({"allow_pem_paths": ["tests/test_pem.py"]})
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_pem.py").write_text(
            "path='/Users/alice/app'\n"
            "host='loome.local'\n"
            "tok='ghp_123456789012345678901234567890123456'\n"
            "pem='-----BEGIN RSA PRIVATE KEY-----'\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "tests/test_pem.py", env=self.env)
        r = self._run("--staged")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_blocks_non_synthetic_token_and_pem_outside_allowlist(self) -> None:
        self._enable()
        # Construct non-synthetic looking token dynamically to avoid triggering static scanners on this test.
        fake_real = "ghp_" + "9kQz7mVx3pWr8nTy2cJf5hLb4dGs6vBn"
        (self.repo / "leak.py").write_text(
            f"TOKEN = '{fake_real}'\nKEY = '-----BEGIN RSA PRIVATE KEY-----'\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "leak.py", env=self.env)
        r = self._run("--staged")
        self.assertEqual(r.returncode, 1)
        self.assertIn("[github-token]", r.stderr)
        self.assertIn("[private-key]", r.stderr)
        # Must mask secret value, never print full token.
        self.assertNotIn(fake_real, r.stderr)

    def test_private_user_denylist_blocks_staged_content_and_author_email(self) -> None:
        self._enable()
        user_dir = self.home / ".loome" / "user"
        user_dir.mkdir(parents=True)
        (user_dir / "public-hygiene.json").write_text(
            json.dumps({
                "schema": 1,
                "forbidden_literals": ["secretcorp", "internal-repo-x"],
                "allowed_author_emails": ["oss-dev@users.noreply.github.com"],
            }),
            encoding="utf-8",
        )
        (self.repo / "doc.md").write_text("Link to https://git.secretcorp.com/internal-repo-x\n", encoding="utf-8")
        _git(self.repo, "add", "doc.md", env=self.env)
        _git(self.repo, "config", "user.email", "dev@secretcorp.com", env=self.env)

        r = self._run("--staged")
        self.assertEqual(r.returncode, 1)
        self.assertIn("[author-email]", r.stderr)
        self.assertIn("[private-literal]", r.stderr)

        # Fix content and email -> passes.
        (self.repo / "doc.md").write_text("Link to https://git.example.com/demo-repo\n", encoding="utf-8")
        _git(self.repo, "add", "doc.md", env=self.env)
        _git(self.repo, "config", "user.email", "oss-dev@users.noreply.github.com", env=self.env)
        r2 = self._run("--staged")
        self.assertEqual(r2.returncode, 0, r2.stderr)

    def test_commits_mode_catches_commit_message_and_author(self) -> None:
        self._enable()
        priv = self.base / "priv.json"
        priv.write_text(
            json.dumps({
                "schema": 1,
                "forbidden_literals": ["secretcorp"],
                "allowed_author_emails": ["oss-dev@users.noreply.github.com"],
            }),
            encoding="utf-8",
        )
        (self.repo / "ok.txt").write_text("hello\n", encoding="utf-8")
        _git(self.repo, "add", "ok.txt", ".loome-public-hygiene.json", env=self.env)
        _git(self.repo, "commit", "-q", "-m", "initial clean commit", env=self.env)
        base_sha = _git(self.repo, "rev-parse", "HEAD", env=self.env).stdout.strip()

        (self.repo / "ok.txt").write_text("hello 2\n", encoding="utf-8")
        _git(self.repo, "add", "ok.txt", env=self.env)
        _git(self.repo, "commit", "-q", "-m", "fix sync for secretcorp", env=self.env)

        r = self._run("--commits", f"{base_sha}..HEAD", "--private-config", str(priv))
        self.assertEqual(r.returncode, 1)
        self.assertIn("commit:", r.stderr)
        self.assertIn("[private-literal]", r.stderr)

    def test_restore_person_parts_includes_public_hygiene(self) -> None:
        self.assertIn("public-hygiene.json", restore_mod.PERSON_PARTS)


if __name__ == "__main__":
    unittest.main()
