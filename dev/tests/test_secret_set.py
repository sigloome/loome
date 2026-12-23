"""loome secret set / check and doctor's secret warnings: values by hidden prompt, environment
variable, stdin or a command; names only in every output. Fake HOME; values are made up."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase  # noqa: E402

VALUE = "fake-" + "VALUE-0123456789abcdef"
SERVERS = {"servers": {"gitlab": {"command": "npx", "args": ["-y", "gitlab-mcp"],
                                  "env": {"GITLAB_TOKEN": {"secret": "GITLAB_TOKEN"}}},
                       "docs": {"url": "https://docs.example.invalid/mcp", "bearer_secret": "DOCS_TOKEN"}}}


class SecretSetTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.dotenv = self.home / ".loome/secrets.env"
        cfg = self.home / ".loome/config/connectors.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps(dict(SERVERS, generated_by="loome restore")))
        self.ok(self.install_user())

    def secret(self, *args, env=None, stdin=None):
        return subprocess.run([sys.executable, str(self.source / "install/loome.py"), "secret", *args],
                              cwd=self.outside, env=env or self.env, input=stdin, text=True,
                              capture_output=True)

    def test_set_from_env_stdin_and_command_never_shows_the_value(self):
        # init's commented-out placeholder is replaced, not shadowed.
        self.dotenv.write_text("# GITLAB_TOKEN=   (fill in the value and remove '# ')\n")
        os.chmod(self.dotenv, 0o600)
        p = self.secret("set", "GITLAB_TOKEN", "--from-env", "SRC", env=dict(self.env, SRC=VALUE))
        self.assertEqual(p.returncode, 0, p.stderr)
        p2 = self.secret("set", "DOCS_TOKEN", "--stdin", stdin=VALUE + "2\n")
        p3 = self.secret("set", "OTHER", "--", sys.executable, "-c", f"print({VALUE + '3'!r})")
        for proc in (p, p2, p3):
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn(VALUE, proc.stdout + proc.stderr)
        text = self.dotenv.read_text()
        self.assertEqual(text.count("GITLAB_TOKEN="), 1)
        self.assertIn(f"GITLAB_TOKEN={VALUE}\n", text)
        self.assertIn(f"DOCS_TOKEN={VALUE}2\n", text)
        self.assertIn(f"OTHER={VALUE}3\n", text)
        self.assertEqual(stat.S_IMODE(self.dotenv.stat().st_mode), 0o600)
        check = self.secret("check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("set      GITLAB_TOKEN", check.stdout)
        self.assertNotIn(VALUE, check.stdout + check.stderr)

    def test_without_a_terminal_or_source_nothing_is_written(self):
        p = self.secret("set", "GITLAB_TOKEN")
        self.assertEqual(p.returncode, 2)
        self.assertIn("no terminal", p.stderr)
        self.assertFalse(self.dotenv.exists())
        self.assertEqual(self.secret("set", "GITLAB_TOKEN", "--stdin", stdin="").returncode, 2)  # empty

    def test_doctor_and_check_name_missing_and_empty_secrets(self):
        self.dotenv.write_text("DOCS_TOKEN=\n")
        os.chmod(self.dotenv, 0o600)
        doc = self.loome("doctor", "--user")
        self.assertIn("secrets missing", doc.stdout)
        self.assertIn("GITLAB_TOKEN", doc.stdout)
        self.assertIn("secrets set but empty: DOCS_TOKEN", doc.stdout)
        self.assertEqual(doc.returncode, 0, doc.stdout)  # a warning: values are the user's to add
        check = self.secret("check")
        self.assertEqual(check.returncode, 1)
        self.assertIn("missing  GITLAB_TOKEN", check.stdout)
        self.assertIn("empty    DOCS_TOKEN", check.stdout)

    def test_a_password_manager_command_resolves_by_name(self):
        tool = self.tmp / "pm.py"
        tool.write_text("import sys\nprint('pm-' + sys.argv[1].split('/')[1])\n")
        cfg = self.home / ".loome/config/loome.json"
        data = json.loads(cfg.read_text()) if cfg.is_file() else {}
        data["secrets"] = {"resolvers": ["dotenv", {"command": [sys.executable, str(tool), "vault/{name}/x"]}]}
        cfg.write_text(json.dumps(data))
        doc = self.loome("doctor", "--user")
        self.assertIn("a command resolver may still have them", doc.stdout)  # not run by doctor
        check = self.secret("check")
        self.assertEqual(check.returncode, 0, check.stdout)
        self.assertNotIn("pm-GITLAB_TOKEN", check.stdout + check.stderr)

    def test_unreadable_secrets_env_warns_instead_of_crashing_doctor_and_status(self):
        self.dotenv.write_text("GITLAB_TOKEN=fake\n")
        os.chmod(self.dotenv, 0o000)
        self.addCleanup(os.chmod, self.dotenv, 0o600)
        doc = self.loome("doctor", "--user")
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
        self.assertIn("cannot be read", doc.stdout)
        st = self.loome("status", "--user")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        self.assertIn("health: ok", st.stdout)

    def test_secret_exec_and_headers_skip_tomllib_and_pointers(self):
        self.dotenv.write_text(f"GITLAB_TOKEN={VALUE}\n")
        os.chmod(self.dotenv, 0o600)
        shadow = self.tmp / "no_tomllib"
        shadow.mkdir()
        (shadow / "tomllib.py").write_text("raise ModuleNotFoundError(\"No module named 'tomllib'\")\n")
        env = dict(self.env, PYTHONPATH=str(shadow))

        # Running secret-exec as __main__ must not import tomllib or loome_install.pointers.
        p = subprocess.run(
            [sys.executable, str(self.source / "install/loome.py"),
             "secret-exec", "GITLAB_TOKEN", "--",
             sys.executable, "-c", "import os; print(os.environ['GITLAB_TOKEN'])"],
            cwd=self.outside, env=env, text=True, capture_output=True,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), VALUE)

        h = subprocess.run(
            [sys.executable, str(self.source / "install/loome.py"),
             "secret-headers", "--bearer", "GITLAB_TOKEN"],
            cwd=self.outside, env=env, text=True, capture_output=True,
        )
        self.assertEqual(h.returncode, 0, h.stderr)
        self.assertEqual(json.loads(h.stdout), {"Authorization": f"Bearer {VALUE}"})

        if Path("/usr/bin/python3").exists() and \
                subprocess.run(["/usr/bin/python3", "-c", "pass"], capture_output=True).returncode == 0:
            p39 = subprocess.run(
                ["/usr/bin/python3", str(self.source / "install/loome.py"),
                 "secret-exec", "GITLAB_TOKEN", "--",
                 sys.executable, "-c", "import os; print(os.environ['GITLAB_TOKEN'])"],
                cwd=self.outside, env=self.env, text=True, capture_output=True,
            )
            self.assertEqual(p39.returncode, 0, p39.stderr)
            self.assertEqual(p39.stdout.strip(), VALUE)

            h39 = subprocess.run(
                ["/usr/bin/python3", str(self.source / "install/loome.py"),
                 "secret-headers", "--bearer", "GITLAB_TOKEN"],
                cwd=self.outside, env=self.env, text=True, capture_output=True,
            )
            self.assertEqual(h39.returncode, 0, h39.stderr)
            self.assertEqual(json.loads(h39.stdout), {"Authorization": f"Bearer {VALUE}"})


if __name__ == "__main__":
    unittest.main()
