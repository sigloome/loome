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


class CheckScriptTests(unittest.TestCase):
    def tree(self, body: str) -> Path:
        root = Path(tempfile.mkdtemp(prefix="loome-check-")).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        (root / "dev/tests").mkdir(parents=True)
        shutil.copy(SCRIPT, root / "dev/check.sh")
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
        self.assertIn("dev/check.sh: PASS", r.stdout)

    def test_fail(self):
        r = self.run_check(self.tree("        self.fail('broken')\n"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("dev/check.sh: FAIL", r.stderr)
        self.assertIn("do not merge", r.stderr)

    def test_import_error_fails(self):
        r = self.run_check(self.tree("        pass\nimport nonexistent_module_xyz\n"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
