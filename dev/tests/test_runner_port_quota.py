"""Tests for runner port resume/quota fields and quota reader discovery.

Work item: IN-3fbe9580 (multi-subscription quota balancing), subtask S1.
"""

from __future__ import annotations

import dataclasses
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import LoomeTestCase  # noqa: E402

from core.runner.port import RunnerRequest, RunnerResult  # noqa: E402
from core.runner.quota import (  # noqa: E402
    QuotaBucket, discover_default_pools, discover_readers, discover_readers_with_errors)


class RunnerPortDefaultsTest(LoomeTestCase):
    """IN-3fbe9580: new fields default so existing runners keep working."""

    def test_request_defaults(self):
        req = RunnerRequest(prompt="p", cwd=Path("."))
        self.assertIsNone(req.resume_session_id)
        self.assertIsNone(req.session_id)

    def test_result_defaults_backward_compatible(self):
        res = RunnerResult(text="ok")
        self.assertEqual(res.status, "done")
        self.assertIsNone(res.resume_after)
        self.assertIsNone(res.quota_window)
        self.assertEqual(RunnerResult("t", "sid", 0, False).status, "done")

    def test_quota_result_fields(self):
        res = RunnerResult(text="", status="quota", resume_after="2026-12-02T10:00:00Z", quota_window="5h")
        self.assertEqual((res.status, res.quota_window), ("quota", "5h"))

    def test_bucket_frozen(self):
        b = QuotaBucket("claude", "weekly", 0.5, None, "test", "2026-12-02T00:00:00Z")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            b.pool = "x"  # type: ignore[misc]


class DiscoverReadersTest(LoomeTestCase):
    def test_missing_root_is_silent(self):
        self.assertEqual(discover_readers(Path(self.tmp) / "nope"), [])

    def test_discovers_readers_and_skips_others(self):
        root = Path(tempfile.mkdtemp(dir=self.tmp)) / "adapters"
        good = root / "alpha-host" / "quota"
        good.mkdir(parents=True)
        (good / "__init__.py").write_text(
            textwrap.dedent(
                """
                from core.runner.quota import QuotaBucket

                class _R:
                    pools = ("p1",)

                    def read(self, env=None):
                        return [QuotaBucket("p1", "weekly", 0.4, None, "fake", "2026-12-02T00:00:00Z")]

                READER = _R()
                """
            )
        )
        noreader = root / "beta" / "quota"
        noreader.mkdir(parents=True)
        (noreader / "__init__.py").write_text("X = 1\n")
        (root / "gamma").mkdir()  # no quota dir
        found = discover_readers(root)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].pools, ("p1",))
        self.assertEqual(found[0].read()[0].remaining_fraction, 0.4)

    def test_broken_adapter_is_skipped_and_reported(self):
        root = Path(tempfile.mkdtemp(dir=self.tmp)) / "adapters"
        for name, body in (("a-broken", "raise RuntimeError('bad import')\n"),
                           ("b-good", "class _R:\n    pools = ('p',)\n    def read(self, env=None):\n"
                                      "        return []\nREADER = _R()\n"
                                      "DEFAULT_POOLS = {'p': {'host': 'b-good'}}\n")):
            (root / name / "quota").mkdir(parents=True)
            (root / name / "quota" / "__init__.py").write_text(body)
        readers, errors = discover_readers_with_errors(root)
        self.assertEqual(len(readers), 1)
        self.assertEqual(list(errors), ["a-broken"])
        self.assertIn("bad import", errors["a-broken"])
        self.assertEqual(len(discover_readers(root)), 1)  # does not raise
        self.assertEqual(discover_default_pools(root), {"p": {"host": "b-good"}})


if __name__ == "__main__":
    unittest.main()
