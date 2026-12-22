"""Tests for `branch_sync.py`, `delivery.py branches sync`, and autopilot periodic sync."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import branch_sync  # noqa: E402

DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
GIB = 1024 ** 3


class _StubReader:
    def read(self):
        return {"disk_free": 500 * GIB, "disk_total": 1000 * GIB, "compressed": 0,
                "ram": 32 * GIB, "swap_used": 0, "pressure": "normal"}

    def boot_time(self):
        return "boot-1"


class BranchSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-bsync-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.sr = self.tmp / "state"
        self.proj = self.tmp / "proj"
        for d in (self.home, self.sr, self.proj / ".loome" / "config"):
            d.mkdir(parents=True)
        (self.proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8"
        )
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "LOOME_"))},
            "HOME": str(self.home),
            "LOOME_STATE_ROOT": str(self.sr),
            "LOOME_DATA_DB": str(self.sr / "data" / "loome.db"),
            "LOOME_PROJECT_CONFIG": str(self.proj / ".loome" / "config" / "project.json"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
        }
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.test\n[init]\n\tdefaultBranch = main\n",
            encoding="utf-8",
        )
        patcher = mock.patch.dict(os.environ, self.env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr}")
        return proc.stdout.strip()

    def cli(self, *args: str, rc: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            capture_output=True, text=True, env=self.env, cwd=str(self.proj),
        )
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def _make_pair(self, name: str) -> tuple[Path, Path, Path]:
        """Return (local_checkout, peer_checkout, bare_origin)."""
        origin = self.tmp / f"{name}-origin.git"
        local = self.tmp / name
        peer = self.tmp / f"{name}-peer"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, env=self.env)
        subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True, env=self.env)
        (local / "f.txt").write_text("v0\n", encoding="utf-8")
        self.git(local, "add", "-A")
        self.git(local, "commit", "-q", "-m", "v0")
        self.git(local, "push", "-q", "-u", "origin", "main")
        self.git(local, "remote", "set-head", "origin", "main")
        subprocess.run(["git", "clone", "-q", str(origin), str(peer)], check=True, env=self.env)
        return local, peer, origin

    def _push_upstream(self, peer: Path, count: int = 2, tag: str = "up") -> str:
        sha = ""
        for i in range(1, count + 1):
            (peer / f"{tag}-{i}.txt").write_text(f"{tag} {i}\n", encoding="utf-8")
            self.git(peer, "add", "-A")
            self.git(peer, "commit", "-q", "-m", f"upstream {tag} {i}")
            sha = self.git(peer, "rev-parse", "HEAD")
        self.git(peer, "push", "-q", "origin", "main")
        return sha

    def test_clean_behind_fast_forwards_when_default_checked_out(self):
        local, peer, _ = self._make_pair("r1")
        remote_tip = self._push_upstream(peer, count=2)

        # --check-only reports behind without mutating
        chk = branch_sync.sync_all(self.sr, repos=[local], check_only=True)
        self.assertEqual(chk["repos"][0]["status"], "behind")
        self.assertEqual(chk["repos"][0]["behind"], 2)
        self.assertFalse(chk["repos"][0]["updated"])
        self.assertNotEqual(self.git(local, "rev-parse", "main"), remote_tip)
        self.assertIsNone(branch_sync.read_status(self.sr))

        # Default sync fast-forwards cleanly
        res = self.cli("branches", "sync", "--repo", str(local))["data"]
        row = res["repos"][0]
        self.assertEqual(row["status"], "synced")
        self.assertTrue(row["updated"])
        self.assertEqual(row["method"], "merge_ff_only")
        self.assertEqual(row["commits_synced"], 2)
        self.assertEqual(self.git(local, "rev-parse", "main"), remote_tip)
        self.assertTrue((local / "up-2.txt").is_file())
        # Persisted for status/overview
        self.assertIsNotNone(branch_sync.read_status(self.sr))

    def test_clean_behind_fast_forwards_via_refspec_when_other_branch_checked_out(self):
        local, peer, _ = self._make_pair("r2")
        self.git(local, "checkout", "-q", "-b", "feat/working-here")
        # Even with uncommitted changes on the feature branch, main can be fast-forwarded safely without touching working tree!
        (local / "local-wip.txt").write_text("wip\n", encoding="utf-8")
        remote_tip = self._push_upstream(peer, count=3)

        res = branch_sync.sync_repo(local, check_only=False)
        self.assertEqual(res["status"], "synced")
        self.assertTrue(res["updated"])
        self.assertEqual(res["method"], "fetch_refspec")
        self.assertEqual(res["commits_synced"], 3)
        self.assertEqual(self.git(local, "rev-parse", "refs/heads/main"), remote_tip)
        # Current branch and working tree are completely untouched!
        self.assertEqual(self.git(local, "symbolic-ref", "--short", "HEAD"), "feat/working-here")
        self.assertEqual((local / "local-wip.txt").read_text(encoding="utf-8"), "wip\n")
        self.assertFalse((local / "up-3.txt").exists())

    def test_dirty_default_checkout_is_skipped_safely(self):
        local, peer, _ = self._make_pair("r3")
        before = self.git(local, "rev-parse", "main")
        self._push_upstream(peer, count=2)
        dirty = local / "f.txt"
        dirty.write_text("local uncommitted edit\n", encoding="utf-8")

        res = branch_sync.sync_repo(local, check_only=False)
        self.assertEqual(res["status"], "dirty")
        self.assertFalse(res["updated"])
        self.assertEqual(res["behind"], 2)
        self.assertEqual(self.git(local, "rev-parse", "main"), before)
        self.assertEqual(dirty.read_text(encoding="utf-8"), "local uncommitted edit\n")

    def test_diverged_default_branch_is_skipped_safely(self):
        local, peer, _ = self._make_pair("r4")
        self._push_upstream(peer, count=1)
        (local / "local-only.txt").write_text("local commit\n", encoding="utf-8")
        self.git(local, "add", "-A")
        self.git(local, "commit", "-q", "-m", "local diverged commit")
        before = self.git(local, "rev-parse", "main")

        res = branch_sync.sync_repo(local, check_only=False)
        self.assertEqual(res["status"], "diverged")
        self.assertFalse(res["updated"])
        self.assertEqual(res["ahead"], 1)
        self.assertEqual(res["behind"], 1)
        self.assertEqual(self.git(local, "rev-parse", "main"), before)

    def test_offline_fetch_error_handled_gracefully(self):
        local, _, origin = self._make_pair("r5")
        # Break origin URL to simulate offline/unreachable remote
        shutil.rmtree(origin)
        res = branch_sync.sync_repo(local, check_only=False)
        self.assertEqual(res["status"], "fetch_failed")
        self.assertFalse(res["updated"])
        self.assertIn("error", res)

    def test_repos_json_discovery_and_autopilot_periodic_phase(self):
        local, peer, _ = self._make_pair("r6")
        remote_tip = self._push_upstream(peer, count=1)
        (self.sr / "local").mkdir(parents=True, exist_ok=True)
        (self.sr / "local" / "repos.json").write_text(
            json.dumps({"projects": {str(self.proj): [str(local)]}}),
            encoding="utf-8",
        )
        (self.sr / "config").mkdir(exist_ok=True)
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"enabled": True, "branch_sync": {"enabled": True, "interval_s": 1800}}),
            encoding="utf-8",
        )

        t0 = dt.datetime(2026, 12, 22, 12, 0, 0, tzinfo=dt.timezone.utc)
        out1 = autopilot.tick(self.sr, now=t0, reader=_StubReader(), sched_cfg={"pools": {}, "task_types": {}})
        self.assertIsNotNone(out1["branch_sync"])
        self.assertEqual(out1["branch_sync"]["counts"].get("synced"), 1)
        self.assertEqual(self.git(local, "rev-parse", "main"), remote_tip)

        # Throttled 5 minutes later
        out2 = autopilot.tick(self.sr, now=t0 + dt.timedelta(minutes=5), reader=_StubReader(),
                              sched_cfg={"pools": {}, "task_types": {}})
        self.assertIsNone(out2["branch_sync"])

        # Runs again after 35 minutes
        remote_tip2 = self._push_upstream(peer, count=1, tag="up2")
        out3 = autopilot.tick(self.sr, now=t0 + dt.timedelta(minutes=35), reader=_StubReader(),
                              sched_cfg={"pools": {}, "task_types": {}})
        self.assertIsNotNone(out3["branch_sync"])
        self.assertEqual(self.git(local, "rev-parse", "main"), remote_tip2)

    def test_safety_guards_is_dirty_symlink_write_and_error_envelope(self):
        local, _, _ = self._make_pair("r7")
        # _is_dirty fails closed when rev-parse --absolute-git-dir fails
        orig_git = branch_sync._git

        def fail_gitdir(cwd, *args, **kw):
            if args[:2] == ("rev-parse", "--absolute-git-dir"):
                return subprocess.CompletedProcess(["git", *args], 128, "", "fatal")
            return orig_git(cwd, *args, **kw)

        with mock.patch.object(branch_sync, "_git", side_effect=fail_gitdir):
            self.assertTrue(branch_sync._is_dirty(local))

        # _write_private refuses symlink target
        victim = self.tmp / "victim-sync.json"
        victim.write_text("keep\n", encoding="utf-8")
        st_path = branch_sync.status_path(self.sr)
        st_path.parent.mkdir(parents=True, exist_ok=True)
        st_path.symlink_to(victim)
        with self.assertRaises(OSError):
            branch_sync._write_private(st_path, {"ok": True})
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep\n")

        # BranchSyncError has .extra and delivery.main emits clean JSON error envelope
        err = branch_sync.BranchSyncError("sync broken", "usage", repo="r7")
        self.assertEqual(err.extra, {"repo": "r7"})
        import io
        import delivery as delivery_mod
        buf = io.StringIO()
        with mock.patch.object(branch_sync, "sync_all", side_effect=err), mock.patch("sys.stdout", buf):
            rc = delivery_mod.main(["branches", "sync"])
        self.assertEqual(rc, 2)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage")
        self.assertEqual(payload["error"]["repo"], "r7")


if __name__ == "__main__":
    unittest.main()
