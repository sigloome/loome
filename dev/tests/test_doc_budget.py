"""loome's own doc budget (dev/doc-budget.conf), checked with core/hooks/doc_size.py."""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "dev/doc-budget.conf"

sys.path.insert(0, str(REPO / "core/hooks"))
import doc_size  # noqa: E402


def rules():
    return doc_size.parse_rules(CONFIG.read_text(encoding="utf-8"))


def covered() -> list[str]:
    """Repo-relative Markdown files under docs/ that a non-skip rule covers.

    Walks the file system rather than `git ls-files`, so new files count before they are
    committed and the test also runs outside a git checkout.
    """
    out = []
    for path in sorted((REPO / "docs").rglob("*.md")):
        rel = path.relative_to(REPO).as_posix()
        if doc_size.rule_for(rules(), rel)[0] != "skip":
            out.append(rel)
    return out


class DocBudgetTest(unittest.TestCase):
    def test_decision_record_is_covered(self):
        files = covered()
        self.assertIn("docs/decisions.md", files)
        self.assertTrue(any(f.startswith("docs/decisions/") for f in files), files)

    def test_no_block_overrun(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status = doc_size.check_files(REPO, rules(), covered(), staged=False)
        self.assertEqual(status, 0, err.getvalue())

    def test_block_rule_is_live(self):
        # An oversized topic file must trip the budget, so the limits above are real.
        data = b"line\n" * 1000
        message, block = doc_size.verdict(rules(), "docs/decisions/example.md", data)
        self.assertTrue(block, message)


if __name__ == "__main__":
    unittest.main()
