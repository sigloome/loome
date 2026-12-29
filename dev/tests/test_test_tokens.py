"""Tests and Spike 2 verification for core/workflow/test_tokens.py (D-e9f65958, WI-71bd4285)."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "workflow"))

import test_tokens  # noqa: E402


class TestTokensUnitTests(unittest.TestCase):
    """[WI-71bd4285] Unit tests for global flock test-suite slot pool (D-e9f65958)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-test-tokens-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_resolve_slot_dir_precedence(self):
        self.assertEqual(
            test_tokens.resolve_slot_dir(slot_dir="/custom/slots", env={"LOOME_TEST_SLOT_DIR": "/env/slots"}),
            Path("/custom/slots"),
        )
        self.assertEqual(
            test_tokens.resolve_slot_dir(env={"LOOME_TEST_SLOT_DIR": "/env/slots", "LOOME_STATE_ROOT": "/sr"}),
            Path("/env/slots"),
        )
        self.assertEqual(
            test_tokens.resolve_slot_dir(env={"LOOME_STATE_ROOT": "/sr", "LOOME_HOME": "/lh"}),
            Path("/sr/locks/test-slots"),
        )
        self.assertEqual(
            test_tokens.resolve_slot_dir(env={"LOOME_HOME": "/lh", "HOME": "/home/u"}),
            Path("/lh/local/locks/test-slots"),
        )
        self.assertEqual(
            test_tokens.resolve_slot_dir(env={"HOME": "/home/u"}),
            Path("/home/u/.loome/local/locks/test-slots"),
        )
        # Tilde expansion on explicit and env paths.
        self.assertEqual(
            test_tokens.resolve_slot_dir(slot_dir="~/custom-slots", env={}),
            Path("~/custom-slots").expanduser(),
        )
        self.assertEqual(
            test_tokens.resolve_slot_dir(env={"LOOME_TEST_SLOT_DIR": "~/env-slots"}),
            Path("~/env-slots").expanduser(),
        )
        self.assertEqual(
            test_tokens.resolve_slot_dir(env={"LOOME_STATE_ROOT": "~/my-state"}),
            Path("~/my-state").expanduser() / "locks" / "test-slots",
        )

    def test_resolve_slot_dir_reads_loome_json_state_root(self):
        fake_home = self.tmp / "home"
        cfg_dir = fake_home / ".loome" / "config"
        cfg_dir.mkdir(parents=True)
        abs_sr = self.tmp / "custom-state"
        (cfg_dir / "loome.json").write_text(json.dumps({"state_root": str(abs_sr)}), encoding="utf-8")
        self.assertEqual(
            test_tokens.resolve_slot_dir(env={"HOME": str(fake_home)}),
            abs_sr / "locks" / "test-slots",
        )
        # Relative state_root resolves against HOME.
        (cfg_dir / "loome.json").write_text(json.dumps({"state_root": "rel-state"}), encoding="utf-8")
        self.assertEqual(
            test_tokens.resolve_slot_dir(env={"HOME": str(fake_home)}),
            fake_home / "rel-state" / "locks" / "test-slots",
        )
        # Explicit malformed loome.json fails closed with TestSlotError.
        (cfg_dir / "loome.json").write_text("{not-json", encoding="utf-8")
        with self.assertRaises(test_tokens.TestSlotError):
            test_tokens.resolve_slot_dir(env={"HOME": str(fake_home)})

    def test_resolve_wait_timeout_bounds_and_non_finite(self):
        self.assertIsNone(test_tokens.resolve_wait_timeout(env={}))
        for raw in ("", "0", "-1", "abc", "inf", "-inf", "nan"):
            self.assertIsNone(test_tokens.resolve_wait_timeout(env={test_tokens.ENV_WAIT_TIMEOUT: raw}), raw)
        self.assertEqual(test_tokens.resolve_wait_timeout(env={test_tokens.ENV_WAIT_TIMEOUT: "2.5"}), 2.5)

    def test_slotted_default_jobs_caps_total_workers(self):
        self.assertEqual(test_tokens.slotted_default_jobs(18, max_slots=2), 4)
        self.assertEqual(test_tokens.slotted_default_jobs(18, max_slots=1), 8)
        self.assertEqual(test_tokens.slotted_default_jobs(18, max_slots=4), 2)
        self.assertEqual(test_tokens.slotted_default_jobs(2, max_slots=2), 2)
        self.assertEqual(test_tokens.slotted_default_jobs(1, max_slots=2), 1)
        self.assertEqual(test_tokens.slotted_default_jobs(18, env={"LOOME_TEST_MAX_SLOTS": "2"}), 4)
        self.assertEqual(test_tokens.slotted_default_jobs(18, env={"LOOME_TEST_MAX_SLOTS": "bad"}), 4)

    def test_acquire_creates_0700_dir_and_0600_lock_file(self):
        slot_dir = self.tmp / "state" / "locks" / "test-slots"
        with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=2, env={}) as lease:
            self.assertTrue(lease.acquired)
            self.assertEqual(lease.reason, "acquired")
            self.assertEqual(lease.slot_index, 0)
            self.assertIsNotNone(lease.slot_path)
            assert lease.slot_path is not None
            dir_mode = stat.S_IMODE(os.lstat(slot_dir).st_mode)
            file_mode = stat.S_IMODE(os.lstat(lease.slot_path).st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)
            content = lease.slot_path.read_text(encoding="utf-8")
            self.assertIn(f"pid={os.getpid()}", content)

    def test_bypass_flag_and_env_var(self):
        slot_dir = self.tmp / "slots"
        with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=1, env={}) as held:
            self.assertTrue(held.acquired)
            with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=1, bypass=True, env={}) as b1:
                self.assertFalse(b1.acquired)
                self.assertEqual(b1.reason, "bypassed")
            with test_tokens.acquire_test_slot(
                slot_dir=slot_dir,
                max_slots=1,
                env={test_tokens.ENV_NO_SLOT: "1"},
            ) as b2:
                self.assertFalse(b2.acquired)
                self.assertEqual(b2.reason, "bypassed")

    def test_reentrant_env_skips_acquisition_without_deadlock(self):
        slot_dir = self.tmp / "slots"
        with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=1, env={}) as held:
            self.assertTrue(held.acquired)
            with test_tokens.acquire_test_slot(
                slot_dir=slot_dir,
                max_slots=1,
                wait_timeout=0.5,
                env={test_tokens.ENV_SLOT_HELD: "1"},
            ) as nested:
                self.assertFalse(nested.acquired)
                self.assertEqual(nested.reason, "reentrant")

    def test_wait_timeout_emits_single_stderr_notice(self):
        import io
        slot_dir = self.tmp / "slots"
        err = io.StringIO()
        with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=1, env={}):
            with self.assertRaises(test_tokens.SlotWaitTimeoutError):
                with test_tokens.acquire_test_slot(
                    slot_dir=slot_dir,
                    max_slots=1,
                    wait_timeout=0.12,
                    poll_interval=0.02,
                    env={},
                    stderr=err,
                    label="test-timeout",
                    bypass_hint="pass --no-slot to bypass",
                ):
                    pass
        lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn("waiting for test slot (1/1 busy", lines[0])
        self.assertIn("--no-slot", lines[0])

    def test_symlink_dir_and_file_refused(self):
        real_dir = self.tmp / "real-slots"
        real_dir.mkdir()
        link_dir = self.tmp / "link-slots"
        link_dir.symlink_to(real_dir)
        with self.assertRaises(test_tokens.SlotSymlinkError):
            with test_tokens.acquire_test_slot(slot_dir=link_dir, max_slots=2, env={}):
                pass

        # Symlink on parent `locks` dir is also refused.
        real_locks = self.tmp / "real-locks"
        real_locks.mkdir()
        fake_sr = self.tmp / "sr"
        fake_sr.mkdir()
        (fake_sr / "locks").symlink_to(real_locks)
        with self.assertRaises(test_tokens.SlotSymlinkError):
            with test_tokens.acquire_test_slot(
                slot_dir=fake_sr / "locks" / "test-slots",
                max_slots=2,
                env={},
            ):
                pass

        # Symlink on slot-0.lock file is refused.
        slot_dir = self.tmp / "file-symlink-slots"
        slot_dir.mkdir(mode=0o700)
        victim = self.tmp / "victim.txt"
        victim.write_text("do not touch\n", encoding="utf-8")
        (slot_dir / "slot-0.lock").symlink_to(victim)
        with self.assertRaises(test_tokens.SlotSymlinkError):
            with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=2, env={}):
                pass
        self.assertEqual(victim.read_text(encoding="utf-8"), "do not touch\n")

    def test_mkdir_failure_wrapped_as_test_slot_error(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("not a dir\n", encoding="utf-8")
        with self.assertRaises(test_tokens.TestSlotError):
            with test_tokens.acquire_test_slot(slot_dir=blocker / "locks" / "test-slots", max_slots=1, env={}):
                pass

    def test_spike2_four_concurrent_subprocesses_capped_at_two(self):
        """[WI-71bd4285] Spike 2: 4 concurrent subprocesses on K=2 pool -> max observed concurrency <= 2."""
        slot_dir = self.tmp / "spike-slots"
        events_path = self.tmp / "events.jsonl"
        events_lock_path = self.tmp / "events.lock"
        barrier_dir = self.tmp / "barrier"
        barrier_dir.mkdir()
        child_code = (
            "import fcntl, json, pathlib, sys, time\n"
            f"sys.path.insert(0, {str(REPO / 'core' / 'workflow')!r})\n"
            "import test_tokens\n"
            f"slot_dir, events_path, events_lock, bdir, idx = sys.argv[1], sys.argv[2], sys.argv[3], pathlib.Path(sys.argv[4]), int(sys.argv[5])\n"
            "def log_evt(kind, slot):\n"
            "    with open(events_lock, 'a+') as lf:\n"
            "        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)\n"
            "        with open(events_path, 'a', encoding='utf-8') as ef:\n"
            "            ef.write(json.dumps({'t': time.monotonic(), 'kind': kind, 'idx': idx, 'slot': slot}) + '\\n')\n"
            "with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=2, wait_timeout=15.0, poll_interval=0.02, env={}) as lease:\n"
            "    assert lease.acquired\n"
            "    log_evt('enter', lease.slot_index)\n"
            "    (bdir / f'ready-{idx}').write_text('1', encoding='utf-8')\n"
            "    deadline = time.monotonic() + 5.0\n"
            "    while len(list(bdir.glob('ready-*'))) < 2 and time.monotonic() < deadline:\n"
            "        time.sleep(0.01)\n"
            "    time.sleep(0.05)\n"
            "    log_evt('exit', lease.slot_index)\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", child_code, str(slot_dir), str(events_path), str(events_lock_path), str(barrier_dir), str(i)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(4)
        ]
        for p in procs:
            out, err = p.communicate(timeout=15)
            self.assertEqual(p.returncode, 0, out + err)

        events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        events.sort(key=lambda e: (e["t"], 0 if e["kind"] == "exit" else 1))
        active = 0
        max_active = 0
        seen_slots = set()
        for e in events:
            if e["kind"] == "enter":
                active += 1
                max_active = max(max_active, active)
                seen_slots.add(e["slot"])
            else:
                active -= 1
        self.assertEqual(active, 0)
        self.assertLessEqual(max_active, 2)
        self.assertEqual(max_active, 2)
        self.assertTrue(seen_slots.issubset({0, 1}))
        self.assertEqual(len(events), 8)

    def test_spike2_sigkill_releases_flock_immediately(self):
        """[WI-71bd4285] Spike 2: SIGKILL on a slot holder immediately frees the flock for a waiter."""
        slot_dir = self.tmp / "crash-slots"
        holder_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(REPO / 'core' / 'workflow')!r})\n"
            "import test_tokens\n"
            "with test_tokens.acquire_test_slot(slot_dir=sys.argv[1], max_slots=1, env={}):\n"
            "    print('LOCKED', flush=True)\n"
            "    time.sleep(60)\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-B", "-c", holder_code, str(slot_dir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None
            ready = holder.stdout.readline().strip()
            self.assertEqual(ready, "LOCKED")

            acquired_at: list[float] = []
            errors: list[BaseException] = []

            def waiter() -> None:
                try:
                    with test_tokens.acquire_test_slot(
                        slot_dir=slot_dir,
                        max_slots=1,
                        wait_timeout=5.0,
                        poll_interval=0.01,
                        env={},
                    ) as lease:
                        self.assertTrue(lease.acquired)
                        acquired_at.append(time.monotonic())
                except BaseException as exc:
                    errors.append(exc)

            t = threading.Thread(target=waiter, daemon=True)
            t.start()
            time.sleep(0.08)
            self.assertEqual(acquired_at, [])
            killed_at = time.monotonic()
            os.kill(holder.pid, signal.SIGKILL)
            holder.wait(timeout=5)
            t.join(timeout=5)
            self.assertEqual(errors, [])
            self.assertEqual(len(acquired_at), 1)
            self.assertLess(acquired_at[0] - killed_at, 5.0)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait()

    def test_spike2_flock_excludes_raw_external_holder(self):
        slot_dir = self.tmp / "ext-slots"
        slot_dir.mkdir(mode=0o700)
        lock_file = slot_dir / "slot-0.lock"
        fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=2, wait_timeout=1.0, env={}) as lease:
                self.assertTrue(lease.acquired)
                self.assertEqual(lease.slot_index, 1)
        finally:
            os.close(fd)


if __name__ == "__main__":
    unittest.main()
