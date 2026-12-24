"""P1 self-apply decoupling, macOS taskpolicy -b QoS, pueue queue, and process-group orphan reaping.

Tests tagged [WI-55bbcdff] (decision D-25562c02). Uses fake HOME, temp git repos, and stub
taskpolicy/pueue binaries in temp dirs; never depends on host pueued.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import landscape  # noqa: E402
import self_apply  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

GIB = 1024 ** 3


def _make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_dead(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def _git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=str(cwd), check=True, capture_output=True, text=True,
    )
    return proc.stdout.strip()


class _StubReader:
    def __init__(self) -> None:
        self.pressure, self.boot = "normal", "boot-1"

    def read(self) -> dict:
        return {
            "disk_free": 500 * GIB,
            "disk_total": 1000 * GIB,
            "compressed": 0,
            "ram": 32 * GIB,
            "swap_used": 0,
            "pressure": self.pressure,
        }

    def boot_time(self) -> str:
        return self.boot


class TestMacOSQueueRunner(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False)
        env.start()
        self.addCleanup(env.stop)

        import importlib.util
        mod_path = REPO / "adapters" / "macos" / "queue" / "pueue_runner.py"
        if not mod_path.is_file():
            self.fail(f"missing {mod_path}")
        spec = importlib.util.spec_from_file_location("pueue_runner_under_test", mod_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.mod = mod

    def test_wrap_background_cmd_applies_taskpolicy_on_darwin(self) -> None:
        """[WI-55bbcdff] wraps with taskpolicy -b on darwin when executable, no double-wrap, opt-out works."""
        tp = _make_executable(self.tmp / "taskpolicy", "#!/bin/sh\nexec \"$@\"\n")
        cmd = [sys.executable, "-c", "print('ok')"]

        with mock.patch.object(self.mod.sys, "platform", "darwin"), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_NO_TASKPOLICY", None)
            wrapped = self.mod.wrap_background_cmd(cmd, taskpolicy_path=str(tp))
            self.assertEqual(wrapped, [str(tp), "-b", *cmd])
            # No double-wrap
            self.assertEqual(self.mod.wrap_background_cmd(wrapped, taskpolicy_path=str(tp)), wrapped)
            # Disabled via explicit flag
            self.assertEqual(self.mod.wrap_background_cmd(cmd, enabled=False, taskpolicy_path=str(tp)), cmd)
            # Absent binary falls back cleanly
            self.assertEqual(self.mod.wrap_background_cmd(cmd, taskpolicy_path=str(self.tmp / "missing")), cmd)

        with mock.patch.object(self.mod.sys, "platform", "darwin"), \
                mock.patch.dict(os.environ, {"LOOME_NO_TASKPOLICY": "1"}):
            self.assertEqual(self.mod.wrap_background_cmd(cmd, taskpolicy_path=str(tp)), cmd)

        with mock.patch.object(self.mod.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_NO_TASKPOLICY", None)
            self.assertEqual(self.mod.wrap_background_cmd(cmd, taskpolicy_path=str(tp)), cmd)

    def test_terminate_process_group_kills_parent_and_child(self) -> None:
        """[WI-55bbcdff] terminate_process_group kills entire session with zero surviving children."""
        child_pid_file = self.tmp / "child.pid"
        script = (
            "import pathlib, subprocess, sys, time\n"
            f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid))\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
        deadline = time.monotonic() + 5.0
        while not child_pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(child_pid_file.is_file())
        child_pid = int(child_pid_file.read_text().strip())
        self.assertTrue(_pid_alive(proc.pid))
        self.assertTrue(_pid_alive(child_pid))

        self.mod.terminate_process_group(proc.pid, grace_s=0.3)
        proc.wait(timeout=3)
        self.assertTrue(_wait_dead(proc.pid))
        self.assertTrue(_wait_dead(child_pid))

        # Invalid pgid and self pgid are safely ignored
        self.mod.terminate_process_group(0)
        self.mod.terminate_process_group(-1)
        self.mod.terminate_process_group(os.getpgrp())

    def test_run_serialized_uses_stub_pueue_and_preserves_output_and_exit_code(self) -> None:
        """[WI-55bbcdff] queues via pueue group tests, auto-creates group, preserves stdout/stderr/rc."""
        state_file = self.tmp / "pueue_state.json"
        state_file.write_text(json.dumps({"groups": {"default": {"status": "Running", "parallel_tasks": 1}},
                                          "tasks": {}, "next_id": 1, "log": []}), encoding="utf-8")
        stub_pueue = _make_executable(self.tmp / "pueue", f"""#!{sys.executable}
import json, pathlib, subprocess, sys
sf = pathlib.Path({str(state_file)!r})
st = json.loads(sf.read_text())
args = sys.argv[1:]
st["log"].append(args)
cmd = args[0] if args else ""
if cmd == "status":
    sf.write_text(json.dumps(st))
    print(json.dumps({{"tasks": st["tasks"], "groups": st["groups"]}}))
    sys.exit(0)
if cmd == "group" and args[1] == "add":
    name = args[2]
    p = 1
    if "--parallel" in args:
        p = int(args[args.index("--parallel") + 1])
    st["groups"][name] = {{"status": "Running", "parallel_tasks": p}}
    sf.write_text(json.dumps(st))
    sys.exit(0)
if cmd == "add":
    tid = str(st["next_id"])
    st["next_id"] += 1
    sep = args.index("--")
    shell_cmd = " ".join(args[sep + 1:])
    grp = args[args.index("--group") + 1] if "--group" in args else "default"
    st["tasks"][tid] = {{"group": grp, "cmd": shell_cmd, "status": "Queued"}}
    sf.write_text(json.dumps(st))
    print(tid)
    sys.exit(0)
if cmd == "wait":
    tid = args[-1]
    t = st["tasks"][tid]
    proc = subprocess.run(["/bin/sh", "-c", t["cmd"]], capture_output=True, text=True)
    t["status"] = "Done"
    t["rc"] = proc.returncode
    t["out"] = proc.stdout + proc.stderr
    sf.write_text(json.dumps(st))
    sys.exit(0 if proc.returncode == 0 else 1)
if cmd == "kill":
    tid = args[-1]
    st["tasks"][tid]["killed"] = True
    sf.write_text(json.dumps(st))
    sys.exit(0)
if cmd == "log":
    tid = args[-1]
    print(st["tasks"][tid].get("out", ""), end="")
    sys.exit(0)
sys.exit(2)
""")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_NO_PUEUE", None)
            os.environ["LOOME_NO_TASKPOLICY"] = "1"
            res = self.mod.run_serialized(
                [sys.executable, "-c",
                 "import os, sys; print('OUT:' + os.environ.get('TEST_VAL', '')); "
                 "print('ERR:boom', file=sys.stderr); sys.exit(7)"],
                env={**os.environ, "TEST_VAL": "hello"},
                group="tests",
                label="unit-check",
                pueue_bin=str(stub_pueue),
                qos=False,
                timeout=30,
            )
        self.assertEqual(res.returncode, 7)
        self.assertIn("OUT:hello", res.stdout)
        self.assertIn("ERR:boom", res.stderr)
        st = json.loads(state_file.read_text())
        self.assertIn("tests", st["groups"])
        self.assertEqual(st["groups"]["tests"]["parallel_tasks"], 1)
        self.assertEqual(st["tasks"]["1"]["group"], "tests")
        # Wait/add/group add commands were executed through pueue
        cmds = [entry[0] for entry in st["log"]]
        self.assertIn("group", cmds)
        self.assertIn("add", cmds)
        self.assertIn("wait", cmds)

    def test_run_serialized_fallback_when_pueue_disabled_or_unreachable(self) -> None:
        """[WI-55bbcdff] falls back cleanly with flock serialization when LOOME_NO_PUEUE=1 or daemon down."""
        down_pueue = _make_executable(self.tmp / "pueue_down", "#!/bin/sh\necho 'Connection refused' >&2\nexit 1\n")
        lock_file = self.tmp / "fallback.lock"
        # Case 1: daemon unreachable
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_NO_PUEUE", None)
            res = self.mod.run_serialized(
                [sys.executable, "-c", "import sys; print('ok-down'); print('e-down', file=sys.stderr); sys.exit(3)"],
                pueue_bin=str(down_pueue),
                lock_path=lock_file,
                qos=False,
                timeout=15,
            )
        self.assertEqual(res.returncode, 3)
        self.assertEqual(res.stdout.strip(), "ok-down")
        self.assertEqual(res.stderr.strip(), "e-down")
        self.assertTrue(lock_file.exists())

        # Case 2: LOOME_NO_PUEUE=1
        with mock.patch.dict(os.environ, {"LOOME_NO_PUEUE": "1"}):
            res = self.mod.run_serialized(
                [sys.executable, "-c", "print('ok-optout')"],
                pueue_bin=str(down_pueue),
                qos=False,
                timeout=15,
            )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "ok-optout")

    def test_run_serialized_direct_timeout_reaps_child_orphans(self) -> None:
        """[WI-55bbcdff] direct fallback timeout kills entire child process group (no surviving orphans)."""
        child_pid_file = self.tmp / "orphan_child.pid"
        parent_pid_file = self.tmp / "orphan_parent.pid"
        script = (
            "import os, pathlib, subprocess, sys, time\n"
            f"pathlib.Path({str(parent_pid_file)!r}).write_text(str(os.getpid()))\n"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid))\n"
            "time.sleep(60)\n"
        )
        with mock.patch.dict(os.environ, {"LOOME_NO_PUEUE": "1"}):
            res = self.mod.run_serialized(
                [sys.executable, "-c", script],
                qos=False,
                timeout=1,
                grace_s=0.3,
            )
        self.assertEqual(res.returncode, 124)
        self.assertIn("TimeoutExpired", res.stderr)
        parent_pid = int(parent_pid_file.read_text().strip())
        child_pid = int(child_pid_file.read_text().strip())
        self.assertTrue(_wait_dead(parent_pid))
        self.assertTrue(_wait_dead(child_pid))

    def test_run_serialized_pueue_timeout_kills_task_and_reaps_pgid(self) -> None:
        """[WI-55bbcdff] pueue timeout calls pueue kill and terminates recorded child process group."""
        state_file = self.tmp / "pueue_to_state.json"
        child_pid_file = self.tmp / "pueue_child.pid"
        state_file.write_text(json.dumps({"groups": {"tests": {"status": "Running", "parallel_tasks": 1}},
                                          "tasks": {}, "next_id": 1, "killed": []}), encoding="utf-8")
        stub_pueue = _make_executable(self.tmp / "pueue_to", f"""#!{sys.executable}
import json, pathlib, subprocess, sys, time
sf = pathlib.Path({str(state_file)!r})
st = json.loads(sf.read_text())
args = sys.argv[1:]
cmd = args[0] if args else ""
if cmd == "status":
    print(json.dumps({{"tasks": st["tasks"], "groups": st["groups"]}}))
    sys.exit(0)
if cmd == "add":
    tid = str(st["next_id"])
    st["next_id"] += 1
    sep = args.index("--")
    shell_cmd = " ".join(args[sep + 1:])
    st["tasks"][tid] = {{"cmd": shell_cmd}}
    sf.write_text(json.dumps(st))
    print(tid)
    sys.exit(0)
if cmd == "wait":
    tid = args[-1]
    t = st["tasks"][tid]
    proc = subprocess.Popen(["/bin/sh", "-c", t["cmd"]])
    time.sleep(30)
    sys.exit(0)
if cmd == "kill":
    st["killed"].append(args[-1])
    sf.write_text(json.dumps(st))
    sys.exit(0)
if cmd == "log":
    sys.exit(0)
sys.exit(2)
""")
        script = (
            "import pathlib, subprocess, sys, time\n"
            f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid))\n"
            "time.sleep(60)\n"
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_NO_PUEUE", None)
            os.environ["LOOME_NO_TASKPOLICY"] = "1"
            res = self.mod.run_serialized(
                [sys.executable, "-c", script],
                group="tests",
                pueue_bin=str(stub_pueue),
                qos=False,
                timeout=2,
                grace_s=0.3,
            )
        self.assertEqual(res.returncode, 124)
        self.assertIn("TimeoutExpired", res.stderr)
        st = json.loads(state_file.read_text())
        self.assertEqual(st["killed"], ["1"])
        # Wait briefly for pgid kill to settle (when child started before timeout).
        if child_pid_file.is_file():
            self.assertTrue(_wait_dead(int(child_pid_file.read_text().strip())))


class TestAsyncSelfApplyInAutopilot(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        (self.sr / "config").mkdir()
        (self.sr / "config" / "autopilot.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
        self.reader = _StubReader()
        self.env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "LOOME_STATE_ROOT": str(self.sr),
                "LOOME_NO_PUEUE": "1",
                "LOOME_NO_TASKPOLICY": "1",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _make_loome_repo_with_ready_run(self, run_id: str, branch: str) -> Path:
        repo = self.tmp / "loome_repo"
        if not repo.exists():
            repo.mkdir()
            (repo / "install").mkdir()
            (repo / "install" / "loome.py").write_text("# stub\n", encoding="utf-8")
            (repo / "core").mkdir()
            (repo / "core" / "router.md").write_text("# router\n", encoding="utf-8")
            _git("init", "-q", "-b", "main", cwd=repo)
            _git("add", ".", cwd=repo)
            _git("commit", "-q", "-m", "init", cwd=repo)
        wt = self.sr / "autopilot" / "worktrees" / run_id
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "-q", "--local", "--no-hardlinks", str(repo), str(wt), cwd=self.tmp)
        _git("checkout", "-q", "-b", branch, cwd=wt)
        base = _git("rev-parse", "HEAD", cwd=wt)
        _git("remote", "remove", "origin", cwd=wt)
        (wt / f"{run_id}.txt").write_text(f"work {run_id}\n", encoding="utf-8")
        _git("add", ".", cwd=wt)
        _git("commit", "-q", "-m", f"commit {run_id}", cwd=wt)
        wt_tmp = wt / ".loome-tmp"
        wt_tmp.mkdir(parents=True, exist_ok=True)
        (wt_tmp / "result.json").write_text(
            json.dumps({"outcome": "done", "summary": f"did {run_id}", "evidence": ["ok"], "left": []}),
            encoding="utf-8",
        )
        store = RunStore(default_db_path(self.sr))
        store.create_run(
            run_id=run_id, kind="background", status="ready", work_item_ref=f"WI-{run_id}",
            worktree=str(wt), branch=branch,
            start_args={
                "autopilot": {
                    "item": {"id": f"WI-{run_id}", "title": f"Task {run_id}"},
                    "repo": str(repo),
                    "base": base,
                    "branch": branch,
                    "outcome_file": str(wt_tmp / "result.json"),
                }
            },
        )
        return repo

    def _tick(self, *, self_apply_fn=None) -> dict:
        return autopilot.tick(
            self.sr,
            now=dt.datetime(2026, 12, 24, 4, 0, 0, tzinfo=dt.timezone.utc),
            reader=self.reader,
            hitl_ctx={},
            launcher=lambda _a, _n: 4242,
            self_apply=self_apply_fn if self_apply_fn is not None else self_apply.for_tick,
        )

    def test_detached_self_apply_does_not_block_tick_and_surfaces_maintenance(self) -> None:
        """[WI-55bbcdff] async self-apply releases tick.lock immediately, enforces max-1, and shows in status/landscape."""
        self._make_loome_repo_with_ready_run("r1", "autopilot/r1")
        self._make_loome_repo_with_ready_run("r2", "autopilot/r2")
        release = self.tmp / "release"
        result_holder: dict[str, Path] = {}
        spawned: list[list[str]] = []

        real_popen = subprocess.Popen
        procs: list[subprocess.Popen] = []

        # Run a real short-lived child process that stays alive until `release` exists.
        def fake_spawn(argv, **kwargs):
            if "--self-apply-worker" not in argv:
                return real_popen(argv, **kwargs)
            spawned.append(list(argv))
            spec_path = Path(argv[argv.index("--self-apply-worker") + 1])
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
            result_holder["path"] = Path(spec["result_path"])
            code = (
                "import pathlib, time\n"
                f"rel = pathlib.Path({str(release)!r})\n"
                "while not rel.exists():\n"
                "    time.sleep(0.05)\n"
            )
            p = real_popen([sys.executable, "-c", code], start_new_session=True)
            procs.append(p)
            return p

        self.addCleanup(lambda: [p.kill() for p in procs if p.poll() is None])

        with mock.patch.object(autopilot.subprocess, "Popen", side_effect=fake_spawn):
            out1 = self._tick()
            # Only ONE self-apply launched even though both r1 and r2 are ready!
            self.assertEqual(len(spawned), 1)
            self.assertIsNotNone(out1.get("active_maintenance"))
            am = out1["active_maintenance"]
            self.assertEqual(am["kind"], "self-apply")
            self.assertEqual(am["run_id"], "r1")
            self.assertTrue(am["alive"])

            # A subsequent tick runs IMMEDIATELY (tick.lock NOT held!) and does NOT launch r2.
            out2 = self._tick()
            self.assertFalse(out2["busy"])
            self.assertEqual(len(spawned), 1)
            self.assertIsNotNone(out2.get("active_maintenance"))
            self.assertEqual(out2["active_maintenance"]["run_id"], "r1")

            # status() and landscape.snapshot() surface active_maintenance clearly!
            st = autopilot.status(self.sr, reader=self.reader)
            self.assertIsNotNone(st.get("active_maintenance"))
            self.assertEqual(st["active_maintenance"]["run_id"], "r1")
            self.assertIn("maintenance: self-apply r1 autopilot/r1", st["text"])

            snap = landscape.snapshot(self.sr, reader=self.reader)
            self.assertIsNotNone(snap.get("active_maintenance"))
            self.assertEqual(snap["active_maintenance"]["run_id"], "r1")

            # Mermaid renderer displays maintenance line when active.
            import importlib.util
            rmod_path = REPO / "adapters" / "mermaid" / "workbench" / "renderer.py"
            rspec = importlib.util.spec_from_file_location("mermaid_renderer_test", rmod_path)
            assert rspec and rspec.loader
            rmod = importlib.util.module_from_spec(rspec)
            rspec.loader.exec_module(rmod)
            rendered = rmod.render(snap)
            self.assertIn("self-apply", rendered)

            # Now write a successful result and let the worker exit, then tick to reap r1 and launch r2!
            result_holder["path"].write_text(
                json.dumps({"ok": True, "sha": "deadbeef" * 5, "review": "autopilot/reviews/r1.json"}),
                encoding="utf-8",
            )
            release.write_text("go", encoding="utf-8")
            procs[0].wait(timeout=5)
            release.unlink(missing_ok=True)

            out3 = self._tick()
            self.assertEqual(out3["applied"], [{"run_id": "r1", "sha": "deadbeef" * 5}])
            # r2 should now have been launched as the next maintenance job.
            self.assertEqual(len(spawned), 2)
            self.assertEqual(out3["active_maintenance"]["run_id"], "r2")
            self.assertEqual(hitl.list_items(self.sr, status="open"), [])

            # Complete r2 too (cleanly as a failure so we also verify H4 handling).
            result_holder["path"].write_text(
                json.dumps({"ok": False, "code": "check_failed", "detail": "1 test failed"}),
                encoding="utf-8",
            )
            release.write_text("go2", encoding="utf-8")
            procs[1].wait(timeout=5)

            out4 = self._tick()
            self.assertIsNone(out4.get("active_maintenance"))
            self.assertFalse(autopilot.active_self_apply_path(self.sr).exists())
            h4s = [i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"]
            self.assertEqual(len(h4s), 1)
            self.assertIn("check_failed", h4s[0]["body"])

    def test_dead_worker_without_result_is_reaped_as_apply_error(self) -> None:
        """[WI-55bbcdff] a crashed detached self-apply without result JSON is reaped cleanly as apply_error."""
        self._make_loome_repo_with_ready_run("r1", "autopilot/r1")
        real_popen = subprocess.Popen
        procs: list[subprocess.Popen] = []

        def fake_spawn(argv, **kwargs):
            if "--self-apply-worker" not in argv:
                return real_popen(argv, **kwargs)
            p = real_popen([sys.executable, "-c", "import sys; sys.exit(1)"], start_new_session=True)
            procs.append(p)
            return p

        with mock.patch.object(autopilot.subprocess, "Popen", side_effect=fake_spawn):
            self._tick()
            self.assertEqual(len(procs), 1)
            procs[0].wait(timeout=5)
            out = self._tick()
            self.assertIsNone(out.get("active_maintenance"))
            self.assertFalse(autopilot.active_self_apply_path(self.sr).exists())
            h4s = [i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"]
            self.assertEqual(len(h4s), 1)
            self.assertIn("apply_error", h4s[0]["body"])

    def test_active_self_apply_symlink_is_ignored_and_not_overwritten(self) -> None:
        """[WI-55bbcdff] symlinked active-self-apply.json is ignored by reader and refused by writer."""
        outside = self.tmp / "outside.json"
        outside.write_text(json.dumps({"kind": "self-apply", "run_id": "evil"}), encoding="utf-8")
        ap_path = autopilot.active_self_apply_path(self.sr)
        ap_path.parent.mkdir(parents=True, exist_ok=True)
        ap_path.symlink_to(outside)
        self.assertIsNone(autopilot._read_active_maintenance(self.sr))
        with self.assertRaises(OSError):
            autopilot._write_private_nofollow(ap_path, "{}")
        self.assertTrue(ap_path.is_symlink())
        self.assertIn("evil", outside.read_text(encoding="utf-8"))

    def test_sync_mock_self_apply_callable_remains_synchronous(self) -> None:
        """[WI-55bbcdff] custom mock self_apply callables keep synchronous execution contract."""
        self._make_loome_repo_with_ready_run("r1", "autopilot/r1")
        called = []
        out = self._tick(self_apply_fn=lambda r, b: (called.append((r, b)) or {"ok": True, "sha": "abc" * 13 + "a"}))
        self.assertEqual(len(called), 1)
        self.assertEqual(out["applied"], [{"run_id": "r1", "sha": "abc" * 13 + "a"}])
        self.assertIsNone(out.get("active_maintenance"))

    def test_default_launcher_wraps_with_queue_adapter(self) -> None:
        """[WI-55bbcdff] default_launcher delegates command wrapping to the platform queue adapter."""
        fake_adapter = mock.Mock()
        fake_adapter.wrap_background_cmd.side_effect = lambda argv: ["/usr/sbin/taskpolicy", "-b", *argv]
        with mock.patch.object(autopilot, "_exec_queue_adapter", return_value=fake_adapter), \
                mock.patch.object(autopilot.subprocess, "Popen") as popen_mock:
            popen_mock.return_value = mock.Mock(pid=1234)
            launch = autopilot.default_launcher(self.sr)
            pid = launch(["run", "start"], "r-qos")
        self.assertEqual(pid, 1234)
        called_cmd = popen_mock.call_args.args[0]
        self.assertEqual(called_cmd[:2], ["/usr/sbin/taskpolicy", "-b"])


if __name__ == "__main__":
    unittest.main()
