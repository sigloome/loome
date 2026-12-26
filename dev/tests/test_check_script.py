"""dev/check.sh: the pre-merge gate passes only when the whole suite passes.

Runs a copy of the script against a throwaway tree with its own tiny
dev/tests, so the real suite is not run recursively.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "check.sh"
RUNNER = Path(__file__).resolve().parents[1] / "run_tests.py"


class CheckScriptTests(unittest.TestCase):
    def tree(self, body: str | None, name: str = "repo") -> Path:
        base = Path(tempfile.mkdtemp(prefix="loome-check-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        root = base / name
        (root / "dev/tests").mkdir(parents=True)
        shutil.copy(SCRIPT, root / "dev/check.sh")
        if body is not None:
            (root / "dev/tests/test_x.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n" + body)
        return root

    def run_check(self, root: Path):
        # Run from elsewhere: the script finds its own repo root.
        return subprocess.run(["sh", str(root / "dev/check.sh")], cwd=root.parent,
                              capture_output=True, text=True)

    def test_pass(self):
        r = self.run_check(self.tree("        self.assertTrue(True)\n"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dev/check.sh: PASS (full suite, 1 tests, 0 skipped)", r.stdout)

    def test_path_with_spaces(self):
        r = self.run_check(self.tree("        self.assertTrue(True)\n", name="a b"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_no_tests_fails_on_any_python(self):
        r = self.run_check(self.tree(None))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("0 tests ran", r.stderr)

    def test_skips_are_reported(self):
        r = self.run_check(self.tree("        self.skipTest('no host')\n"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 skipped", r.stdout)

    def test_fail(self):
        r = self.run_check(self.tree("        self.fail('broken')\n"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("dev/check.sh: FAIL", r.stderr)
        self.assertIn("do not merge", r.stderr)

    def test_import_error_fails(self):
        r = self.run_check(self.tree("        pass\nimport nonexistent_module_xyz\n"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_fallback_changed_still_labels_full_suite(self):
        root = self.tree("        self.assertTrue(True)\n")
        r = subprocess.run(["sh", str(root / "dev/check.sh"), "--changed", "main"],
                           cwd=root.parent, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dev/check.sh: PASS (full suite, 1 tests, 0 skipped)", r.stdout)

    def test_empty_jobs_exits_2(self):
        root = self.tree("        self.assertTrue(True)\n")
        r = subprocess.run(["sh", str(root / "dev/check.sh"), "--jobs="],
                           cwd=root.parent, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_sigterm_preserves_output_and_cleans_up(self):
        import os
        import signal
        import time

        ready = tempfile.NamedTemporaryFile(prefix="loome-sigterm-ready-", delete=False)
        ready_path = Path(ready.name)
        ready.close()
        ready_path.unlink(missing_ok=True)
        self.addCleanup(ready_path.unlink, True)

        body = (
            "        import sys, time\n"
            "        from pathlib import Path\n"
            "        print('PARTIAL_TEST_OUTPUT_MARKER', flush=True)\n"
            f"        Path({str(ready_path)!r}).write_text('ready')\n"
            "        time.sleep(10)\n"
        )
        root = self.tree(body)
        proc = subprocess.Popen(
            ["sh", str(root / "dev/check.sh")],
            cwd=root.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not ready_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready_path.exists(), "test process did not become ready in time")
            os.killpg(proc.pid, signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()

        self.assertEqual(proc.returncode, 143, stdout + stderr)
        self.assertIn("PARTIAL_TEST_OUTPUT_MARKER", stdout)
        self.assertNotIn("No such file or directory", stderr)

    def test_direct_sigterm_to_sh_forwards_to_child_and_prints_once(self):
        import os
        import signal
        import time

        ready = tempfile.NamedTemporaryFile(prefix="loome-direct-sigterm-", delete=False)
        ready_path = Path(ready.name)
        ready.close()
        ready_path.unlink(missing_ok=True)
        self.addCleanup(ready_path.unlink, True)

        body = (
            "        import time\n"
            "        from pathlib import Path\n"
            "        print('DIRECT_SIGTERM_MARKER', flush=True)\n"
            f"        Path({str(ready_path)!r}).write_text('ready')\n"
            "        time.sleep(10)\n"
        )
        root = self.tree(body)
        proc = subprocess.Popen(
            ["sh", str(root / "dev/check.sh")],
            cwd=root.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not ready_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready_path.exists(), "test process did not become ready in time")
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()

        self.assertEqual(proc.returncode, 143, stdout + stderr)
        self.assertEqual(stdout.count("DIRECT_SIGTERM_MARKER"), 1)
        self.assertNotIn("No such file or directory", stderr)


class CheckScriptParallelTests(unittest.TestCase):
    """dev/check.sh wired to dev/run_tests.py (--full, --changed, --jobs)."""

    def git_repo(self) -> Path:
        base = Path(tempfile.mkdtemp(prefix="loome-check-par-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        root = base / "repo"
        (root / "dev/tests").mkdir(parents=True)
        (root / "src").mkdir(parents=True)
        shutil.copy(SCRIPT, root / "dev/check.sh")
        shutil.copy(RUNNER, root / "dev/run_tests.py")
        (root / "dev/loome-project.json").write_text(
            '{"delivery": {"tests": {"loome": {'
            '"files": ["dev/tests/test_*.py"], '
            '"full_triggers": ["dev/check.sh"], '
            '"map": [{"from": "src/a\\\\.py", "to": "dev/tests/test_a.py"}], '
            '"commands": {"files": "python3 -B dev/run_tests.py --files {files}", "full": "sh dev/check.sh --full"}, '
            '"full_suite": "scheduled", "schedule": "daily"'
            '}}}}\n',
            encoding="utf-8",
        )
        (root / "src/a.py").write_text("A = 1\n", encoding="utf-8")
        (root / "src/other.py").write_text("B = 1\n", encoding="utf-8")
        (root / "dev/tests/test_a.py").write_text(
            "import unittest\nclass A(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        (root / "dev/tests/test_b.py").write_text(
            "import unittest\nclass B(unittest.TestCase):\n    def test_b(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        for cmd in (
            ["git", "init", "-q", "-b", "main"],
            ["git", "config", "user.email", "t@example.invalid"],
            ["git", "config", "user.name", "t"],
            ["git", "add", "-A"],
            ["git", "commit", "-qm", "base"],
        ):
            subprocess.run(cmd, cwd=root, check=True, capture_output=True)
        return root

    def run_check(self, root: Path, *args: str):
        return subprocess.run(["sh", str(root / "dev/check.sh"), *args], cwd=root.parent,
                              capture_output=True, text=True)

    def test_full_and_jobs_flag(self):
        root = self.git_repo()
        r = self.run_check(root, "--full", "--jobs", "2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dev/check.sh: PASS (full suite, 2 tests, 0 skipped)", r.stdout)

    def test_changed_runs_only_mapped_suite(self):
        root = self.git_repo()
        (root / "src/a.py").write_text("A = 2\n", encoding="utf-8")
        r = self.run_check(root, "--changed", "main", "--jobs", "2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dev/check.sh: PASS (changed suite, 1 tests, 0 skipped)", r.stdout)

    def test_changed_escalates_on_unmapped_file(self):
        root = self.git_repo()
        (root / "src/other.py").write_text("B = 2\n", encoding="utf-8")
        r = self.run_check(root, "--changed", "main", "--jobs", "2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("escalated to full suite:", r.stdout)
        self.assertIn("dev/check.sh: PASS (full suite, 2 tests, 0 skipped)", r.stdout)


if __name__ == "__main__":
    unittest.main()
