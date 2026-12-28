"""[WI-4a945910] Pool fallback retry on empty/malformed/quota/timeout/failed answers in apply_review.py.

Uses temporary git repos, a fake HOME, and two stub read-only runner adapters; no real agent is run.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import apply_review  # noqa: E402
import quota_runs  # noqa: E402
from review_stub import BEHAVE, RUNNER  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class _MultiPoolStub:
    """Two-host stub adapters root for pool-retry tests."""

    def __init__(self, root: Path):
        self.adapters = Path(root) / "adapters"
        self.dirs: dict[str, Path] = {}
        for name, host in (("stub_a", "host_a"), ("stub_b", "host_b")):
            d = self.adapters / name / "runner"
            d.mkdir(parents=True)
            src = (
                RUNNER.replace('host = "stubhost"', f'host = "{host}"')
                .replace("READ_ONLY", 'read_only_tools = ("Look",)')
            )
            (d / "__init__.py").write_text(src, encoding="utf-8")
            self.dirs[name] = d
            self.behave(name, "say(verdict())")

    def behave(self, name: str, code: str) -> None:
        (self.dirs[name] / "behave.py").write_text(BEHAVE + code + "\n", encoding="utf-8")

    def launches(self, name: str | None = None) -> list[dict]:
        names = [name] if name else list(self.dirs)
        out: list[dict] = []
        for n in names:
            log = self.dirs[n] / "launches.jsonl"
            if log.exists():
                out.extend(json.loads(line) for line in log.read_text(encoding="utf-8").splitlines())
        return out


class ApplyReviewRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "state"
        env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "TMPDIR": str(self.tmp),
                "LOOME_STATE_ROOT": str(self.state),
                **GIT_ENV,
            },
        )
        env.start()
        self.addCleanup(env.stop)

        self.stub = _MultiPoolStub(self.tmp)
        future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=5)).isoformat().replace("+00:00", "Z")
        self.snapshot = {
            "buckets": [
                {"pool": "pool_a", "window": "weekly", "remaining": 0.9, "reset": future},
                {"pool": "pool_b", "window": "weekly", "remaining": 0.5, "reset": future},
            ],
            "errors": {},
        }
        self.cfg = {
            "pools": {
                "pool_a": {"host": "host_a", "primary": True},
                "pool_b": {"host": "host_b"},
            },
            "task_types": {"review": ["pool_a", "pool_b"]},
            "balancing": {"enabled": True},
            "stale_after_min": 30,
        }
        for p in (
            mock.patch.object(apply_review, "ADAPTERS", self.stub.adapters),
            mock.patch.object(quota_runs, "load_config", lambda *a, **k: copy.deepcopy(self.cfg)),
            mock.patch.object(quota_runs, "ensure_snapshot", lambda *a, **k: copy.deepcopy(self.snapshot)),
            mock.patch.object(tempfile, "tempdir", None),
        ):
            p.start()
            self.addCleanup(p.stop)

        self.repo = self.tmp / "repo"
        (self.repo / "core" / "skills" / "reviewing-changes").mkdir(parents=True)
        (self.repo / "core" / "skills" / "reviewing-changes" / "SKILL.md").write_text("MAIN\n", encoding="utf-8")
        (self.repo / "a.txt").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "init")
        self.base = _git(self.repo, "rev-parse", "main")
        _git(self.repo, "checkout", "-q", "-b", "feat/x")
        (self.repo / "b.txt").write_text("2\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "work")
        self.head = _git(self.repo, "rev-parse", "feat/x")

    def _record(self, out: dict) -> dict:
        return json.loads((self.state / out["review"]).read_text(encoding="utf-8"))

    def test_wi_4a945910_single_pool_empty_returns_review_empty(self):
        """[WI-4a945910] Single pool returning empty/whitespace returns review_empty, not review_unavailable."""
        self.cfg["pools"] = {"pool_a": {"host": "host_a", "primary": True}}
        self.cfg["task_types"] = {"review": ["pool_a"]}
        for blank in ('""', '"   \\n"'):
            with self.subTest(blank=blank):
                self.stub.behave("stub_a", f"say({blank})")
                out = apply_review.review(self.repo, self.base, self.head)
                self.assertFalse(out["ok"])
                self.assertEqual(out["code"], "review_empty")
                rec = self._record(out)
                self.assertEqual(rec["code"], "empty")
                self.assertEqual(rec["pool"], "pool_a")

    def test_wi_4a945910_empty_on_primary_switches_to_fallback_pool(self):
        """[WI-4a945910] Empty answer on pool_a switches to pool_b and succeeds cleanly."""
        self.stub.behave("stub_a", 'say("")')
        self.stub.behave("stub_b", "say(verdict())")
        out = apply_review.review(self.repo, self.base, self.head)
        self.assertTrue(out["ok"], out)
        rec = self._record(out)
        self.assertEqual(rec["pool"], "pool_b")
        self.assertIn("verdict", rec)
        self.assertNotIn("answer", rec)
        self.assertEqual(len(rec["attempts"]), 2)
        self.assertEqual([a["pool"] for a in rec["attempts"]], ["pool_a", "pool_b"])
        self.assertEqual([a["code"] for a in rec["attempts"]], ["empty", "clean"])

    def test_wi_4a945910_malformed_on_primary_switches_to_fallback_pool(self):
        """[WI-4a945910] Malformed prose on pool_a switches to pool_b and succeeds."""
        self.stub.behave("stub_a", 'say("Looks good to me, no issues.")')
        self.stub.behave("stub_b", "say(verdict())")
        out = apply_review.review(self.repo, self.base, self.head)
        self.assertTrue(out["ok"], out)
        rec = self._record(out)
        self.assertEqual(rec["pool"], "pool_b")
        self.assertEqual([a["code"] for a in rec["attempts"]], ["malformed", "clean"])

    def test_wi_4a945910_must_fix_does_not_switch_pools(self):
        """[WI-4a945910] must_fix on pool_a is non-retryable: only 1 launch, returns review_must_fix."""
        self.stub.behave("stub_a", 'say(verdict(must_fix=[{"location": "b.txt:1", "issue": "bug"}]))')
        self.stub.behave("stub_b", "say(verdict())")
        out = apply_review.review(self.repo, self.base, self.head)
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "review_must_fix")
        self.assertEqual(len(self.stub.launches()), 1)
        self.assertEqual(len(self.stub.launches("stub_a")), 1)
        self.assertEqual(len(self.stub.launches("stub_b")), 0)

    def test_wi_4a945910_all_pools_fail_preserves_first_failure_code(self):
        """[WI-4a945910] pool_a empty + pool_b malformed returns review_empty with both attempts recorded."""
        self.stub.behave("stub_a", 'say("")')
        self.stub.behave("stub_b", 'say("not json")')
        out = apply_review.review(self.repo, self.base, self.head)
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "review_empty")
        rec = self._record(out)
        self.assertEqual(rec["code"], "empty")
        self.assertEqual(rec["pool"], "pool_a")
        self.assertEqual(len(rec["attempts"]), 2)
        self.assertEqual([a["code"] for a in rec["attempts"]], ["empty", "malformed"])

    def test_wi_4a945910_quota_on_primary_switches_to_fallback_pool(self):
        """[WI-4a945910] Quota stop on pool_a switches to pool_b and succeeds."""
        self.stub.behave("stub_a", 'say("", status="quota", is_error=True, quota_window="5h")')
        self.stub.behave("stub_b", "say(verdict())")
        out = apply_review.review(self.repo, self.base, self.head)
        self.assertTrue(out["ok"], out)
        rec = self._record(out)
        self.assertEqual(rec["pool"], "pool_b")
        self.assertEqual([a["code"] for a in rec["attempts"]], ["quota", "clean"])

    def test_wi_4a945910_balancing_disabled_single_pool_empty_launches_once(self):
        """[WI-4a945910] With balancing disabled, single-pool empty launches exactly once and returns review_empty."""
        self.cfg["balancing"] = {"enabled": False}
        self.cfg["pools"] = {"pool_a": {"host": "host_a", "primary": True}}
        self.cfg["task_types"] = {"review": ["pool_a"]}
        self.stub.behave("stub_a", 'say("")')
        out = apply_review.review(self.repo, self.base, self.head)
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "review_empty")
        self.assertEqual(len(self.stub.launches()), 1)
        rec = self._record(out)
        self.assertEqual(rec["code"], "empty")
        self.assertNotIn("attempts", rec)

    def test_wi_4a945910_balancing_disabled_empty_switches_to_secondary_pool(self):
        """[WI-4a945910] With balancing disabled, empty on primary pool_a switches to pool_b in 2 launches."""
        self.cfg["balancing"] = {"enabled": False}
        self.stub.behave("stub_a", 'say("")')
        self.stub.behave("stub_b", "say(verdict())")
        out = apply_review.review(self.repo, self.base, self.head)
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(self.stub.launches()), 2)
        self.assertEqual(len(self.stub.launches("stub_a")), 1)
        self.assertEqual(len(self.stub.launches("stub_b")), 1)
        rec = self._record(out)
        self.assertEqual(rec["pool"], "pool_b")
        self.assertEqual([a["code"] for a in rec["attempts"]], ["empty", "clean"])

    def test_wi_4a945910_empty_then_must_fix_fails_closed_without_third_pool(self):
        """[WI-4a945910] Attempt 1 empty -> attempt 2 must_fix fails closed with review_must_fix and no 3rd launch."""
        self.cfg["pools"]["pool_c"] = {"host": "host_b"}
        self.cfg["task_types"]["review"] = ["pool_a", "pool_b", "pool_c"]
        self.stub.behave("stub_a", 'say("")')
        self.stub.behave("stub_b", 'say(verdict(must_fix=[{"location": "b.txt:1", "issue": "bug"}]))')
        out = apply_review.review(self.repo, self.base, self.head)
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "review_must_fix")
        self.assertEqual(len(self.stub.launches()), 2)
        rec = self._record(out)
        self.assertEqual(rec["code"], "must_fix")
        self.assertEqual(rec["pool"], "pool_b")
        self.assertIn("verdict", rec)
        self.assertNotIn("answer", rec)
        self.assertEqual([a["code"] for a in rec["attempts"]], ["empty", "must_fix"])

    def test_wi_4a945910_pick_exclude_keeps_pool_enabled_for_ensure_snapshot(self):
        """[WI-4a945910] _pick(..., exclude=('pool_a',)) keeps pool_a enabled during ensure_snapshot, then disables it for select_pool."""
        self.cfg["balancing"] = {"enabled": False}
        seen_enabled: dict[str, bool] = {}

        def fake_snapshot(_sr, cfg, _now, **_kw):
            seen_enabled["pool_a"] = cfg["pools"]["pool_a"].get("enabled", True)
            seen_enabled["pool_b"] = cfg["pools"]["pool_b"].get("enabled", True)
            return copy.deepcopy(self.snapshot)

        with mock.patch.object(quota_runs, "ensure_snapshot", side_effect=fake_snapshot):
            runner, pool, _model = apply_review._pick(
                self.state, dt.datetime.now(dt.timezone.utc), exclude=("pool_a",)
            )
        self.assertTrue(seen_enabled["pool_a"])
        self.assertTrue(seen_enabled["pool_b"])
        self.assertEqual(pool, "pool_b")
        self.assertEqual(runner.host, "host_b")


if __name__ == "__main__":
    unittest.main()
