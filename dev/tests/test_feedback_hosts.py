"""Signal collection follows the multi-agent (scheduling pool) configuration; `--since-days` backfill."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_testing import TestsTestCase, write_json  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))
import pipeline  # noqa: E402
import signals  # noqa: E402

READER = (
    "def discover_transcripts(env, since_days=14):\n    return ['x']\n"
    "def emit_events(path):\n    yield {'kind': 'nudge', 'host': '%s', 'session': 's', "
    "'at': '2026-12-01T00:00:00Z', 'detail': 'd'}\n"
)


class HostFilterTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)
        self.home = self.tmp / "home"
        (self.home / ".loome" / "local").mkdir(parents=True)
        self.env = {"HOME": str(self.home)}

    def _person(self, delivery: dict) -> None:
        (self.home / ".loome" / "local" / "environment.json").write_text(
            json.dumps({"env": "local", "delivery": {"pipeline": {"sessions": True}, **delivery}}),
            encoding="utf-8")

    def _loome(self, *hosts: str) -> Path:
        root = self.tmp / "loome"
        for h in hosts:
            d = root / "adapters" / h / "transcripts"
            d.mkdir(parents=True)
            (d / "transcripts.py").write_text(READER % h, encoding="utf-8")
        return root

    def _hosts(self, evs):
        return sorted({e["host"] for e in evs})

    def test_collect_limits_to_hosts_and_none_reads_all(self):
        self._person({})
        root = self._loome("claude-code", "codex")
        kw = dict(env=self.env, user_root=self.home / ".loome")
        self.assertEqual(self._hosts(signals.collect_transcript_events(root, **kw)), ["claude-code", "codex"])
        self.assertEqual(self._hosts(signals.collect_transcript_events(root, hosts=["claude-code"], **kw)),
                         ["claude-code"])
        self.assertEqual(signals.collect_transcript_events(root, hosts=[], **kw), [])

    def _sched(self, scheduling) -> Path:
        user = self.home / ".loome"
        (user / "local" / "environment.json").write_text(json.dumps({
            "env": "local", "delivery": {"scheduling": scheduling}}), encoding="utf-8")
        return user

    def _pool_hosts(self, user: Path, *, enabled: bool) -> set:
        import scheduling
        pools = scheduling.load_config(user_root=user)["pools"]
        return {p["host"] for p in pools.values() if p.get("enabled", True) is enabled}

    def test_effective_hosts_follow_enabled_pools(self):
        user = self._sched({"pools": {"codex": {"enabled": False}}})
        res = pipeline.effective_signal_hosts(user)
        self.assertEqual(set(res["effective"]), self._pool_hosts(user, enabled=True))
        self.assertNotIn("codex", res["effective"])
        self.assertEqual(res["warnings"], [])

    def test_all_pools_disabled_falls_back_to_all_adapters_with_warning(self):
        import scheduling
        names = scheduling.load_config(user_root=self.home / ".loome")["pools"]
        user = self._sched({"pools": {n: {"enabled": False} for n in names}})
        res = pipeline.effective_signal_hosts(user)
        self.assertIsNone(res["effective"])
        self.assertTrue(any("disabled" in w for w in res["warnings"]), res)

    def test_broken_quota_package_is_a_warning_and_other_pools_stay(self):
        adapters = self.tmp / "adapters"
        for name, body in (("good", "DEFAULT_POOLS = {'p': {'host': 'good'}}\n"), ("bad", "raise RuntimeError('x')\n")):
            d = adapters / name / "quota"
            d.mkdir(parents=True)
            (d / "__init__.py").write_text(body, encoding="utf-8")
        with mock.patch.dict(os.environ, {"LOOME_ADAPTERS_ROOT": str(adapters)}):
            res = pipeline.effective_signal_hosts(self.home / ".loome")
        self.assertEqual(res["effective"], ["good"])
        self.assertTrue(any("bad" in w and "quota" in w for w in res["warnings"]), res)

    def test_broken_scheduling_config_is_a_warning(self):
        user = self._sched("not-an-object")
        res = pipeline.effective_signal_hosts(user)
        self.assertTrue(res["warnings"], res)

    def test_broken_adapter_warns_and_other_hosts_still_collected(self):
        self._person({})
        root = self._loome("claude-code")
        bad = root / "adapters" / "broken" / "transcripts"
        bad.mkdir(parents=True)
        (bad / "transcripts.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
        warns: list = []
        evs = signals.collect_transcript_events(root, env=self.env, user_root=self.home / ".loome",
                                                warnings=warns)
        self.assertEqual(self._hosts(evs), ["claude-code"])
        self.assertTrue(any("broken" in w for w in warns), warns)

    def test_override_host_without_adapter_warns(self):
        res = {"signals_hosts": {"value": ["claude-code", "nope-host"], "source": "project"}, "warnings": []}
        pipeline.resolve_signal_hosts(res, self.home / ".loome")
        self.assertTrue(any("nope-host" in w for w in res["warnings"]), res)
        self.assertEqual(res["signals_hosts"]["effective"], ["claude-code", "nope-host"])

    def test_no_pools_means_all_adapters(self):
        empty = self.tmp / "no-adapters"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"LOOME_ADAPTERS_ROOT": str(empty)}):
            self.assertIsNone(pipeline.effective_signal_hosts(self.home / ".loome")["effective"])

    def test_project_override_list_and_validation(self):
        res = pipeline.resolve({"signals": {"hosts": ["claude-code"]}})
        self.assertEqual(res["signals_hosts"]["value"], ["claude-code"])
        self.assertEqual(res["signals_hosts"]["source"], "project")
        self.assertEqual(res["errors"], [])
        bad = pipeline.resolve({"signals": {"hosts": "claude-code"}})
        self.assertTrue(any("signals.hosts" in e for e in bad["errors"]))


class ReconcileSinceDaysTests(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.env["LOOME_STATE_ROOT"] = str(self.state_root)
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = {"preset": "full@1", "signals": {"hosts": ["claude-code"]}}
        write_json(path, conf)
        env_file = self.home / ".loome" / "local" / "environment.json"
        env_file.parent.mkdir(parents=True, exist_ok=True)
        write_json(env_file, {"env": "local", "delivery": {"pipeline": {"sessions": True}}})
        self.env["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude")
        proj = self.home / ".claude" / "projects" / "demo"
        proj.mkdir(parents=True)
        tx = proj / "sess-old.jsonl"
        tx.write_text(json.dumps({"type": "user", "timestamp": "2026-11-10T10:00:00Z",
                                  "message": {"content": "[Request interrupted by user for tool use]"}}) + "\n",
                      encoding="utf-8")
        old = time.time() - 20 * 86400
        os.utime(tx, (old, old))

    def test_since_days_widens_the_transcript_scan_only(self):
        self.assertEqual(self.ok("feedback", "reconcile")["signals"]["collected"], 0)
        res = self.ok("feedback", "reconcile", "--since-days", "40")
        self.assertGreater(res["signals"]["collected"], 0)

    def test_since_days_must_be_positive(self):
        for bad in ("0", "-3"):
            self.fails("feedback", "reconcile", "--since-days", bad, error="usage")

    def test_reconcile_follows_enabled_pools(self):
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = {"preset": "full@1"}
        write_json(path, conf)
        env_file = self.home / ".loome" / "local" / "environment.json"
        base = {"env": "local", "delivery": {"pipeline": {"sessions": True}}}
        write_json(env_file, {**base, "delivery": {**base["delivery"], "scheduling": {
            "pools": {"claude": {"enabled": False}}}}})
        self.assertEqual(self.ok("feedback", "reconcile", "--since-days", "40")["signals"]["collected"], 0)
        write_json(env_file, base)
        self.assertGreater(self.ok("feedback", "reconcile", "--since-days", "40")["signals"]["collected"], 0)

    def test_pipeline_status_shows_effective_hosts(self):
        res = self.ok("pipeline", "status")
        self.assertEqual(res["signals_hosts"]["effective"], ["claude-code"])


if __name__ == "__main__":
    unittest.main()
