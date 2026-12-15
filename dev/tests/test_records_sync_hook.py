"""Stop hook that pushes changed records: `core/hooks/records_sync_hook.py`.

Tested in-process with fake install modules and an injected spawn, so no git or network is used.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "hooks"))

import records_sync_hook as hook  # noqa: E402


class RecordsSyncHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "state"
        (self.state / "data").mkdir(parents=True)
        self.db = self.state / "data" / "loome.db"
        self.db.write_text("x")
        ledger = self.tmp / "ledger.json"
        ledger.write_text("{}")
        self.user = SimpleNamespace(root=self.tmp, ledger=ledger)
        self.cfg = {"auto": True, "push": True}
        self.env = {"env": "local"}
        self.state_doc = {"last_push_at": 0}
        self.upstreams = {"origin/main"}
        self.common = SimpleNamespace(resolve_state_root=lambda u: (self.state, None))
        self.extensions = SimpleNamespace(environment=lambda root: self.env)
        self.sync = SimpleNamespace(
            settings=lambda root: self.cfg,
            env_repo=lambda u: self.tmp / "env",
            central_repo=lambda u: None,
            upstream=lambda r: next(iter(self.upstreams), None),
            read_records_sync_state=lambda u: self.state_doc,
        )
        self.spawned = []
        patcher = mock.patch.object(hook, "_load_install", return_value=(self.common, self.extensions, self.sync))
        patcher.start()
        self.addCleanup(patcher.stop)
        env_patch = mock.patch.dict(os.environ, {"LOOME_RECORDS_SYNC": ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def run_hook(self, payload=None):
        return hook.handle(payload if payload is not None else {}, user=self.user,
                           spawn=lambda u, s: self.spawned.append(u))

    def test_stop_worker_requests_person_restore(self):
        """[IT-5d48a84c.AC4] Only the stop worker requests automatic config landing."""
        sync = mock.Mock()
        with mock.patch.object(hook.subprocess, "Popen") as spawn:
            hook._spawn(self.user, sync)
        self.assertEqual(spawn.call_args.args[0][3:],
                         ["sync", "--records-only", "--debounce", str(hook.DEBOUNCE_SECONDS),
                          "--restore-person"])

    def test_rs_1_changed_store_starts_a_background_sync(self):
        self.assertEqual(self.run_hook(), "started")
        self.assertEqual(self.spawned, [self.user])

    def test_rs_2_store_not_newer_than_last_push_skips(self):
        self.state_doc["last_push_at"] = time.time() + 60
        self.assertEqual(self.run_hook(), "skipped")

    def test_rs_3_wal_write_counts_as_a_change(self):
        self.state_doc["last_push_at"] = time.time() + 60
        wal = self.db.with_name("loome.db-wal")
        wal.write_text("y")
        later = time.time() + 120
        os.utime(wal, (later, later))
        self.assertEqual(self.run_hook(), "started")

    def test_rs_4_off_switches_skip(self):
        self.cfg["auto"] = False
        self.assertEqual(self.run_hook(), "skipped")
        self.cfg["auto"] = True
        self.env["env"] = "bot"
        self.assertEqual(self.run_hook(), "skipped")
        self.env["env"] = "local"
        self.upstreams.clear()
        self.assertEqual(self.run_hook(), "skipped")
        self.upstreams.add("origin/main")
        with mock.patch.dict(os.environ, {"LOOME_RECORDS_SYNC": "0"}):
            self.assertEqual(self.run_hook(), "skipped")
        self.assertEqual(self.run_hook({"stop_hook_active": True}), "skipped")
        self.assertEqual(self.spawned, [])

    def test_rs_6_push_off_skips(self):
        self.cfg["push"] = False
        self.assertEqual(self.run_hook(), "skipped")

    def test_rs_7_failed_sync_not_retried_until_a_new_write(self):
        self.assertEqual(self.run_hook(), "started")
        self.assertEqual(self.run_hook(), "skipped")  # last_push_at unchanged: the sync failed
        later = time.time() + 120
        os.utime(self.db, (later, later))
        self.assertEqual(self.run_hook(), "started")

    def test_rs_8_bad_last_push_at_is_ignored(self):
        self.state_doc["last_push_at"] = "oops"
        self.assertEqual(self.run_hook(), "started")

    def test_rs_5_registered_on_the_stop_event(self):
        pointers = json.loads((REPO / "core/hooks/pointers.json").read_text(encoding="utf-8"))["pointers"]
        hit = [p for p in pointers if p.get("id") == "records-sync"]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["event"], "stop")
        self.assertIn("records_sync_hook.py", hit[0]["command"])


if __name__ == "__main__":
    unittest.main()
