"""P1 self-apply decoupling, macOS taskpolicy -b QoS, pueue queue, and process-group orphan reaping.

Tests tagged [WI-55bbcdff] (decision D-25562c02). Uses fake HOME, temp git repos, and stub
taskpolicy/pueue binaries in temp dirs; never depends on host pueued.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import subprocess
import sys
import tempfile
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
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(self.mod, "terminate_process_group") as term_mock:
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
            term_mock.assert_not_called()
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
        """[WI-55bbcdff] pueue timeout calls pueue kill and remove, and terminates recorded child process group."""
        state_file = self.tmp / "pueue_to_state.json"
        child_pid_file = self.tmp / "pueue_child.pid"
        state_file.write_text(json.dumps({"groups": {"tests": {"status": "Running", "parallel_tasks": 1}},
                                          "tasks": {}, "next_id": 1, "killed": [], "removed": []}), encoding="utf-8")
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
    if tid in st.get("killed", []):
        sys.exit(1)
    if not t.get("started"):
        t["started"] = True
        sf.write_text(json.dumps(st))
        subprocess.Popen(["/bin/sh", "-c", t["cmd"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10.0
    while not pathlib.Path({str(child_pid_file)!r}).is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if tid in json.loads(sf.read_text()).get("killed", []):
            sys.exit(1)
        time.sleep(0.05)
    sys.exit(0)
if cmd == "kill":
    st["killed"].append(args[-1])
    sf.write_text(json.dumps(st))
    sys.exit(0)
if cmd == "remove":
    st["removed"].append(args[-1])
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
                timeout=8,
                grace_s=0.3,
            )
        self.assertEqual(res.returncode, 124)
        self.assertIn("TimeoutExpired", res.stderr)
        st = json.loads(state_file.read_text())
        self.assertEqual(st["killed"], ["1"])
        self.assertEqual(st["removed"], ["1"])
        self.assertTrue(child_pid_file.is_file())
        self.assertTrue(_wait_dead(int(child_pid_file.read_text().strip())))

    def test_run_via_pueue_cleans_up_on_sigterm(self) -> None:
        """[WI-55bbcdff] SIGTERM in _run_via_pueue kills and removes the pueue task and reaps child PGID."""
        import signal
        state_file = self.tmp / "pueue_sig_state.json"
        child_pid_file = self.tmp / "pueue_sig_child.pid"
        ready_file = self.tmp / "pueue_sig_ready"
        state_file.write_text(json.dumps({"groups": {"tests": {"status": "Running", "parallel_tasks": 1}},
                                          "tasks": {}, "next_id": 1, "killed": [], "removed": []}), encoding="utf-8")
        stub_pueue = _make_executable(self.tmp / "pueue_sig", f"""#!{sys.executable}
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
    if tid in st.get("killed", []):
        sys.exit(1)
    if not t.get("started"):
        t["started"] = True
        sf.write_text(json.dumps(st))
        subprocess.Popen(["/bin/sh", "-c", t["cmd"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10.0
    while not pathlib.Path({str(child_pid_file)!r}).is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    pathlib.Path({str(ready_file)!r}).write_text("ready")
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        cur = json.loads(sf.read_text())
        if tid in cur.get("killed", []):
            sys.exit(1)
        time.sleep(0.05)
    sys.exit(0)
if cmd == "kill":
    st["killed"].append(args[-1])
    sf.write_text(json.dumps(st))
    sys.exit(0)
if cmd == "remove":
    st["removed"].append(args[-1])
    sf.write_text(json.dumps(st))
    sys.exit(0)
if cmd == "log":
    sys.exit(0)
sys.exit(2)
""")
        driver = (
            "import importlib.util, os, sys\n"
            f"spec = importlib.util.spec_from_file_location('pr', {str(REPO / 'adapters/macos/queue/pueue_runner.py')!r})\n"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            "os.environ.pop('LOOME_NO_PUEUE', None)\n"
            f"script = \"import pathlib, subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid)); time.sleep(60)\"\n"
            f"res = m.run_serialized([sys.executable, '-c', script], group='tests', pueue_bin={str(stub_pueue)!r}, qos=False, timeout=30, grace_s=0.3)\n"
            "sys.exit(res.returncode)\n"
        )
        proc = subprocess.Popen([sys.executable, "-B", "-c", driver])
        deadline = time.monotonic() + 10.0
        while not ready_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready_file.is_file())
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10)
        self.assertEqual(rc, 128 + signal.SIGTERM)
        st = json.loads(state_file.read_text())
        self.assertEqual(st["killed"], ["1"])
        self.assertEqual(st["removed"], ["1"])
        self.assertTrue(child_pid_file.is_file())
        self.assertTrue(_wait_dead(int(child_pid_file.read_text().strip())))

    def test_two_process_concurrent_flock_serialization(self) -> None:
        """[WI-55bbcdff] two concurrent direct run_serialized calls on the same lock_path never overlap."""
        lock_file = self.tmp / "serial.lock"
        events_file = self.tmp / "events.jsonl"
        driver = (
            "import importlib.util, json, os, sys, time\n"
            "os.environ['LOOME_NO_PUEUE'] = '1'\n"
            f"spec = importlib.util.spec_from_file_location('pr', {str(REPO / 'adapters/macos/queue/pueue_runner.py')!r})\n"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            "tag = sys.argv[1]\n"
            f"ev = {str(events_file)!r}\n"
            "code = f\"import json, time; open({ev!r}, 'a').write(json.dumps({{'tag': {tag!r}, 'ev': 'start', 't': time.monotonic()}})+'\\\\n'); time.sleep(0.4); open({ev!r}, 'a').write(json.dumps({{'tag': {tag!r}, 'ev': 'end', 't': time.monotonic()}})+'\\\\n')\"\n"
            f"res = m.run_serialized([sys.executable, '-c', code], lock_path={str(lock_file)!r}, qos=False, timeout=15)\n"
            "sys.exit(res.returncode)\n"
        )
        p1 = subprocess.Popen([sys.executable, "-B", "-c", driver, "a"])
        p2 = subprocess.Popen([sys.executable, "-B", "-c", driver, "b"])
        self.assertEqual(p1.wait(timeout=15), 0)
        self.assertEqual(p2.wait(timeout=15), 0)
        events = [json.loads(ln) for ln in events_file.read_text().splitlines() if ln.strip()]
        self.assertEqual(len(events), 4)
        self.assertEqual([e["ev"] for e in events], ["start", "end", "start", "end"])
        self.assertEqual(events[0]["tag"], events[1]["tag"])
        self.assertEqual(events[2]["tag"], events[3]["tag"])

    def test_bool_pgid_rejected_and_paused_group_falls_back(self) -> None:
        """[WI-55bbcdff] bool pgid never signals PGID 1; paused pueue group falls back to direct execution."""
        with mock.patch.object(self.mod.os, "killpg") as killpg_mock:
            self.mod.terminate_process_group(True)
            self.mod.terminate_process_group(False)
            killpg_mock.assert_not_called()

        paused_pueue = _make_executable(self.tmp / "pueue_paused", f"""#!{sys.executable}
import json, sys
if sys.argv[1:] == ["status", "--json"]:
    print(json.dumps({{"tasks": {{}}, "groups": {{"tests": {{"status": "Paused", "parallel_tasks": 1}}}}}}))
    sys.exit(0)
sys.exit(9)
""")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_NO_PUEUE", None)
            res = self.mod.run_serialized(
                [sys.executable, "-c", "print('direct-fallback')"],
                group="tests",
                pueue_bin=str(paused_pueue),
                qos=False,
                timeout=15,
            )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "direct-fallback")

    def test_taskpolicy_probe_fallbacks_on_exit_70(self) -> None:
        """[WI-55bbcdff] system taskpolicy -b exit 70 falls back to -c background, or unwrapped if both fail."""
        cmd = [sys.executable, "-c", "print('ok')"]
        fake_tp = "/usr/sbin/taskpolicy"
        self.mod._TASKPOLICY_FLAGS_CACHE.clear()
        with mock.patch.object(self.mod.sys, "platform", "darwin"), \
                mock.patch.object(self.mod.os.path, "isfile", return_value=True), \
                mock.patch.object(self.mod.os, "access", return_value=True), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_NO_TASKPOLICY", None)
            # Case 1: -b returns 70, -c background returns 0
            def fake_probe_c(argv, **kwargs):
                if "-b" in argv:
                    return subprocess.CompletedProcess(argv, 70, "", "")
                return subprocess.CompletedProcess(argv, 0, "", "")
            with mock.patch.object(self.mod.subprocess, "run", side_effect=fake_probe_c):
                self.assertEqual(self.mod.wrap_background_cmd(cmd), [fake_tp, "-c", "background", *cmd])

            # Case 2: both -b and -c background fail -> unwrapped
            self.mod._TASKPOLICY_FLAGS_CACHE.clear()
            with mock.patch.object(
                self.mod.subprocess, "run",
                side_effect=lambda argv, **kw: subprocess.CompletedProcess(argv, 70, "", ""),
            ):
                self.assertEqual(self.mod.wrap_background_cmd(cmd), cmd)
        self.mod._TASKPOLICY_FLAGS_CACHE.clear()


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
            (repo / "dev").mkdir()
            (repo / "dev" / "loome-project.json").write_text(json.dumps({
                "delivery": {
                    "project": "loome_repo",
                    "repositories": {"loome_repo": {"auto_accept": True}},
                },
            }), encoding="utf-8")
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
        """[WI-55bbcdff] async self-apply releases tick.lock immediately, enforces max_parallel=1 when configured, and shows in status/landscape."""
        autopilot_config_path = self.sr / "config" / "autopilot.json"
        autopilot_config_path.write_text(json.dumps({"enabled": True, "self_apply": {"max_parallel": 1}}), encoding="utf-8")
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

        # Write result_path while worker is still alive: tick MUST wait until worker exits!
            r1_raw = autopilot._read_active_self_apply_raw(self.sr)
            r1_spec = Path(r1_raw["spec_path"])
            r1_result = Path(r1_raw["result_path"])
            r1_result.write_text(
                json.dumps({"ok": True, "sha": "deadbeef" * 5, "review": "autopilot/reviews/r1.json"}),
                encoding="utf-8",
            )
            out_still_alive = self._tick()
            self.assertEqual(out_still_alive["applied"], [])
            self.assertIsNotNone(out_still_alive.get("active_maintenance"))
            self.assertEqual(out_still_alive["active_maintenance"]["run_id"], "r1")
            self.assertEqual(len(spawned), 1)

            # Now let the worker exit, then tick to reap r1, delete maintenance files, and launch r2!
            release.write_text("go", encoding="utf-8")
            procs[0].wait(timeout=5)
            release.unlink(missing_ok=True)

            out3 = self._tick()
            self.assertEqual(out3["applied"], [{"run_id": "r1", "sha": "deadbeef" * 5}])
            self.assertFalse(r1_spec.exists())
            self.assertFalse(r1_result.exists())
            # r2 should now have been launched as the next maintenance job.
            self.assertEqual(len(spawned), 2)
            self.assertEqual(out3["active_maintenance"]["run_id"], "r2")
            self.assertEqual(hitl.list_items(self.sr, status="open"), [])

            # Complete r2 too (cleanly as a failure so we also verify H4 handling).
            r2_raw = autopilot._read_active_self_apply_raw(self.sr)
            r2_spec = Path(r2_raw["spec_path"])
            r2_result = Path(r2_raw["result_path"])
            r2_result.write_text(
                json.dumps({"ok": False, "code": "check_failed", "detail": "1 test failed"}),
                encoding="utf-8",
            )
            release.write_text("go2", encoding="utf-8")
            procs[1].wait(timeout=5)

            out4 = self._tick()
            self.assertIsNone(out4.get("active_maintenance"))
            self.assertFalse(r2_spec.exists())
            self.assertFalse(r2_result.exists())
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

    def test_reboot_and_pid_reuse_never_signal_unrelated_pgid_and_bool_rejected(self) -> None:
        """[WI-55bbcdff] bool pid rejected; reboot and PID reuse skip _terminate_pgid when reaping."""
        self.assertEqual(autopilot.SELF_APPLY_TIMEOUT, 7200)
        with mock.patch.object(autopilot, "_exec_queue_adapter", return_value=None), \
                mock.patch.object(autopilot.os, "killpg") as killpg_mock:
            autopilot._terminate_pgid(True)
            killpg_mock.assert_not_called()

        # Reboot mismatch: check_process returns exited, _terminate_pgid must NOT be called.
        raw_reboot = {
            "kind": "self-apply", "run_id": "r-boot", "repo": "/x", "branch": "autopilot/x",
            "pid": 99999, "pgid": 99999, "pid_started_at": "old-start", "boot_time": "boot-OLD",
            "started_at": "2026-12-24T03:00:00Z", "log_path": "",
            "result_path": str(self.sr / "autopilot" / "maintenance" / "r-boot.result.json"),
            "spec_path": str(self.sr / "autopilot" / "maintenance" / "r-boot.spec.json"),
        }
        autopilot._write_private_nofollow(autopilot.active_self_apply_path(self.sr), json.dumps(raw_reboot))
        with mock.patch.object(autopilot, "_terminate_pgid") as term_mock:
            view, reaped = autopilot._poll_self_apply(self.sr, reader=self.reader)
        self.assertIsNone(view)
        self.assertIsNotNone(reaped)
        self.assertEqual(reaped["result"]["code"], "apply_error")
        term_mock.assert_not_called()

        # PID reuse on same boot: pid exists with different start time -> must NOT call _terminate_pgid.
        raw_reuse = {**raw_reboot, "boot_time": "boot-1", "pid": os.getpid(), "pgid": os.getpid(),
                     "pid_started_at": "definitely-not-my-start-time"}
        autopilot._write_private_nofollow(autopilot.active_self_apply_path(self.sr), json.dumps(raw_reuse))
        with mock.patch.object(autopilot, "_terminate_pgid") as term_mock:
            view, reaped = autopilot._poll_self_apply(self.sr, reader=self.reader)
        self.assertIsNone(view)
        self.assertIsNotNone(reaped)
        term_mock.assert_not_called()

    def test_launch_prechecks_symlink_and_cleans_child_on_state_write_error(self) -> None:
        """[WI-55bbcdff] symlinked active state blocks Popen; write failure terminates spawned child."""
        repo = self._make_loome_repo_with_ready_run("r1", "autopilot/r1")
        ap_path = autopilot.active_self_apply_slot_path(self.sr, "r1")
        ap_path.parent.mkdir(parents=True, exist_ok=True)
        ap_path.symlink_to(self.tmp / "outside.json")
        with mock.patch.object(autopilot.subprocess, "Popen") as popen_mock:
            with self.assertRaises(OSError):
                autopilot._launch_self_apply_async(self.sr, "r1", str(repo), "autopilot/r1", reader=self.reader)
            popen_mock.assert_not_called()
        ap_path.unlink()

        real_write = autopilot._write_private_nofollow

        def fail_active(path, text):
            if Path(path) == ap_path:
                raise OSError("disk full")
            return real_write(path, text)

        with mock.patch.object(autopilot, "_write_private_nofollow", side_effect=fail_active), \
                mock.patch.object(autopilot, "_terminate_pgid") as term_mock, \
                mock.patch.object(autopilot, "_read_repo_main_head", return_value="a" * 40), \
                mock.patch.object(autopilot.liveness, "process_started_at", return_value="start-1"), \
                mock.patch.object(autopilot.subprocess, "Popen") as popen_mock:
            proc_mock = mock.Mock(pid=77777)
            popen_mock.return_value = proc_mock
            with self.assertRaises(OSError):
                autopilot._launch_self_apply_async(self.sr, "r1", str(repo), "autopilot/r1", reader=self.reader)
            term_mock.assert_called_once_with(77777, grace_s=1.0, pinned=True)

    def test_ready_reconcile_send_and_messages_guard_self_apply_pending(self) -> None:
        """[WI-55bbcdff] ready_reconcile marks undecided; send() refuses; _messages() skips while self_apply_pending."""
        import ready_reconcile
        from core.workflow import wake
        self._make_loome_repo_with_ready_run("r1", "autopilot/r1")
        store = RunStore(default_db_path(self.sr))
        row = store.get_run("r1")
        sa = dict(row["start_args"])
        sa["autopilot"]["self_apply_pending"] = True
        store.set_fields("r1", start_args=sa)
        row = store.get_run("r1")

        # ready_reconcile must classify as undecided (single-repo)
        inspected = ready_reconcile._inspect_run(self.sr, row, ready_reconcile._WorkIndex(None), {}, None)
        self.assertEqual(inspected["classification"], "undecided")

        # ready_reconcile must also classify multi-repo (dict_repos) as undecided while self_apply_pending
        sa_multi = dict(row["start_args"])
        sa_multi["autopilot"]["repos"] = [{"name": "loome", "repo": row["start_args"]["autopilot"]["repo"],
                                           "base": row["start_args"]["autopilot"]["base"], "branch": "autopilot/r1"}]
        sa_multi["autopilot"]["self_apply_pending"] = True
        store.set_fields("r1", start_args=sa_multi)
        inspected_multi = ready_reconcile._inspect_run(
            self.sr, store.get_run("r1"), ready_reconcile._WorkIndex(None), {}, None,
        )
        self.assertTrue(inspected_multi["multi"])
        self.assertEqual(inspected_multi["classification"], "undecided")

        # autopilot.release() must refuse while self_apply_pending
        with self.assertRaises(autopilot.AutopilotError) as rel_ctx:
            autopilot.release(self.sr, "r1", reader=self.reader)
        self.assertEqual(rel_ctx.exception.extra.get("reason"), "self_apply_pending")

        # autopilot.send() must refuse while self_apply_pending
        with self.assertRaises(autopilot.AutopilotError) as ctx:
            autopilot.send(self.sr, "r1", "please also tweak docs")
        self.assertIn("self-apply", str(ctx.exception))

        # autopilot._messages() must skip even if a message is already queued
        wake.write_inbox_message(self.sr, "r1", "queued msg")
        out = {"held_messages": [], "messages": []}
        autopilot._messages(self.sr, store, out)
        self.assertEqual(out["messages"], [])
        self.assertEqual(store.get_run("r1")["status"], "ready")

    def test_denials_gate_raised_persists_across_self_apply_waiting(self) -> None:
        """[WI-55bbcdff] denials_gate_raised survives self_apply_waiting ticks and clears on re-queue."""
        from core.workflow import wake
        self._make_loome_repo_with_ready_run("r1", "autopilot/r1")
        self._make_loome_repo_with_ready_run("r2", "autopilot/r2")
        real_popen = subprocess.Popen
        procs: list[subprocess.Popen] = []

        def fake_spawn(argv, **kwargs):
            if "--self-apply-worker" not in argv:
                return real_popen(argv, **kwargs)
            p = real_popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
            procs.append(p)
            return p

        self.addCleanup(lambda: [p.kill() for p in procs if p.poll() is None])

        real_raise = autopilot._raise_denials

        def fake_raise(row, sa, items, out):
            return ["gate-item-1"] if row["run_id"] == "r2" else real_raise(row, sa, items, out)

        with mock.patch.object(autopilot.subprocess, "Popen", side_effect=fake_spawn), \
                mock.patch.object(autopilot, "_raise_denials", side_effect=fake_raise):
            self._tick()
            r2 = RunStore(default_db_path(self.sr)).get_run("r2")
            r2_ap = r2["start_args"]["autopilot"]
            self.assertNotIn("denials_raised", r2_ap)
            self.assertTrue(r2_ap.get("denials_gate_raised"))

            # Finish r1 so r2 enters self_apply with denials_gate_raised carried forward!
            raw = autopilot._read_active_self_apply_raw(self.sr)
            Path(raw["result_path"]).write_text(json.dumps({"ok": True, "sha": "a" * 40}), encoding="utf-8")
            procs[0].kill()
            procs[0].wait(timeout=5)
            self._tick()
            r2_after = RunStore(default_db_path(self.sr)).get_run("r2")
            self.assertTrue(r2_after["start_args"]["autopilot"].get("self_apply_gate_raised"))

        # Verify _messages() clears denials_gate_raised when re-queuing a waiting run
        self._make_loome_repo_with_ready_run("r3", "autopilot/r3")
        store = RunStore(default_db_path(self.sr))
        r3 = store.get_run("r3")
        sa3 = dict(r3["start_args"])
        sa3["autopilot"]["denials_gate_raised"] = True
        store.set_fields("r3", start_args=sa3)
        wake.write_inbox_message(self.sr, "r3", "continue please")
        autopilot._messages(self.sr, store, {"held_messages": [], "messages": []})
        r3_q = store.get_run("r3")
        self.assertEqual(r3_q["status"], "queued")
        self.assertNotIn("denials_gate_raised", r3_q["start_args"]["autopilot"])

    def test_sociable_worker_exec_staging_wake_and_poll_chain(self) -> None:
        """[WI-55bbcdff] real chain: --self-apply-worker -> pueue_runner -> --self-apply-exec -> staging -> result -> wake -> _poll_self_apply."""
        from core.workflow import wake
        repo = self._make_loome_repo_with_ready_run("r-soc", "autopilot/r-soc")
        maint_dir = autopilot.ap_dir(self.sr) / "maintenance"
        maint_dir.mkdir(parents=True, exist_ok=True)
        spec_path = maint_dir / "self-apply-r-soc.spec.json"
        staging_path = maint_dir / "self-apply-r-soc.staging.json"
        result_path = maint_dir / "self-apply-r-soc.result.json"
        spec = {
            "run_id": "r-soc",
            "repo": str(repo),
            "branch": "autopilot/r-soc",
            "origin": "accepted",
            "state_root": str(self.sr),
            "log_path": str(autopilot.ap_dir(self.sr) / "logs" / "self-apply-r-soc.log"),
            "staging_path": str(staging_path),
            "result_path": str(result_path),
            "group": "tests",
            "timeout": 30,
        }
        spec_path.write_text(json.dumps(spec), encoding="utf-8")

        # Run real autopilot.py __main__ --self-apply-worker (with LOOME_NO_PUEUE=1 so host pueued is untouched).
        proc = subprocess.run(
            [sys.executable, "-B", str(REPO / "core" / "delivery-workflow" / "autopilot.py"),
             "--self-apply-worker", str(spec_path)],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr),
                 "LOOME_NO_PUEUE": "1", "LOOME_NO_TASKPOLICY": "1"},
        )
        self.assertEqual(proc.returncode, 1)  # temp repo has no origin -> clean self_apply error dict
        self.assertFalse(staging_path.exists())  # promoted atomically to result_path
        self.assertTrue(result_path.is_file())
        self.assertTrue(any("self-apply-r-soc" in n for n in wake.pending_wake_names(self.sr)))

        # Record exited worker pid in active-self-apply.json and verify _poll_self_apply reaps and deletes all 3 files.
        raw = {
            "kind": "self-apply", "run_id": "r-soc", "repo": str(repo), "branch": "autopilot/r-soc",
            "pid": 999999, "pgid": 999999, "pid_started_at": "old", "boot_time": "boot-1",
            "started_at": "2026-12-24T04:00:00Z", "log_path": spec["log_path"],
            "staging_path": str(staging_path), "result_path": str(result_path), "spec_path": str(spec_path),
        }
        autopilot._write_private_nofollow(autopilot.active_self_apply_path(self.sr), json.dumps(raw))
        view, reaped = autopilot._poll_self_apply(self.sr, reader=self.reader)
        self.assertIsNone(view)
        self.assertIsNotNone(reaped)
        self.assertEqual(reaped["run_id"], "r-soc")
        self.assertEqual(reaped["result"]["ok"], False)
        self.assertFalse(spec_path.exists())
        self.assertFalse(staging_path.exists())
        self.assertFalse(result_path.exists())
        self.assertFalse(autopilot.active_self_apply_path(self.sr).exists())

    def test_async_self_apply_triggers_auto_continue_on_check_failed(self) -> None:
        """[WI-55bbcdff] reaped async check_failed and review_must_fix flow through _settle_self_apply_result into _maybe_auto_continue."""
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"enabled": True, "auto_continue": {"enabled": True, "max_attempts": 2}}),
            encoding="utf-8",
        )
        for run_id, payload in (
            ("r-ac", {"ok": False, "code": "check_failed", "detail": "FAILED test_x.py"}),
            ("r-rmf", {"ok": False, "code": "review_must_fix", "detail": "1 must-fix: x.py:1: bad"}),
        ):
            self._make_loome_repo_with_ready_run(run_id, f"autopilot/{run_id}")
            RunStore(default_db_path(self.sr)).set_fields(run_id, session_id=f"sess-{run_id}")
            real_popen = subprocess.Popen
            procs: list[subprocess.Popen] = []

            def fake_spawn(argv, **kwargs):
                if "--self-apply-worker" not in argv:
                    return real_popen(argv, **kwargs)
                p = real_popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
                procs.append(p)
                return p

            self.addCleanup(lambda ps=procs: [p.kill() for p in ps if p.poll() is None])
            with mock.patch.object(autopilot.subprocess, "Popen", side_effect=fake_spawn):
                autopilot.tick(
                    self.sr, now=dt.datetime(2026, 12, 24, 4, 0, 0, tzinfo=dt.timezone.utc),
                    reader=self.reader, hitl_ctx={}, launcher=lambda _a, _n: 4242,
                    self_apply=self_apply.for_tick,
                )
                raw = autopilot._read_active_self_apply_raw(self.sr)
                Path(raw["result_path"]).write_text(json.dumps(payload), encoding="utf-8")
                procs[0].kill()
                procs[0].wait(timeout=5)
                out = autopilot.tick(
                    self.sr, now=dt.datetime(2026, 12, 24, 4, 1, 0, tzinfo=dt.timezone.utc),
                    reader=self.reader, hitl_ctx={}, launcher=lambda _a, _n: 4242,
                    self_apply=self_apply.for_tick,
                )
            self.assertEqual([e["run_id"] for e in out["auto_continued"]], [run_id])
            self.assertEqual(RunStore(default_db_path(self.sr)).get_run(run_id)["status"], "queued")

    def test_exec_queue_adapter_cached_by_path_and_mtime(self) -> None:
        """[WI-55bbcdff] _exec_queue_adapter caches loaded module by (resolved_path, mtime_ns)."""
        autopilot._EXEC_QUEUE_CACHE.clear()
        mod1 = autopilot._exec_queue_adapter()
        mod2 = autopilot._exec_queue_adapter()
        self.assertIsNotNone(mod1)
        self.assertIs(mod1, mod2)

    def test_worker_non_adapter_timeout_writes_result_and_drops_wake(self) -> None:
        """[WI-55bbcdff] non-adapter worker fallback uses own session+pgid timeout, writes result_path, and drops wake."""
        from core.workflow import wake
        spec_path = self.tmp / "w.spec.json"
        res_path = self.tmp / "w.result.json"
        spec_path.write_text(json.dumps({
            "run_id": "r-fb", "repo": str(self.tmp / "no-repo"), "branch": "autopilot/x",
            "origin": "accepted", "state_root": str(self.sr), "log_path": str(self.tmp / "w.log"),
            "result_path": str(res_path), "group": "tests", "timeout": 1,
        }), encoding="utf-8")
        # Force non-adapter path + adapter-exception path
        with mock.patch.object(autopilot, "_exec_queue_adapter", return_value=None), \
                mock.patch.object(autopilot.subprocess, "Popen") as popen_mock, \
                mock.patch.object(autopilot, "_terminate_pgid") as term_mock:
            proc_mock = mock.Mock(pid=88888)
            proc_mock.wait.side_effect = [subprocess.TimeoutExpired(["x"], 1), 0]
            popen_mock.return_value = proc_mock
            rc = autopilot._run_self_apply_worker(str(spec_path))
        self.assertEqual(rc, 124)
        self.assertTrue(res_path.is_file())
        data = json.loads(res_path.read_text(encoding="utf-8"))
        self.assertEqual(data["code"], "apply_error")
        self.assertIn("TimeoutExpired", data["detail"])
        term_mock.assert_called_with(88888, grace_s=2.0, pinned=True)
        self.assertTrue(any("self-apply-r-fb" in name for name in wake.pending_wake_names(self.sr)))

        # Also test when run_serialized raises unexpectedly (opt-in use_pueue=True per D-66b2d77d)
        res_path.unlink()
        spec_path.write_text(json.dumps({
            "run_id": "r-fb", "repo": str(self.tmp / "no-repo"), "branch": "autopilot/x",
            "origin": "accepted", "state_root": str(self.sr), "log_path": str(self.tmp / "w.log"),
            "result_path": str(res_path), "group": "tests", "timeout": 1, "use_pueue": True,
        }), encoding="utf-8")
        boom_adapter = mock.Mock()
        boom_adapter.run_serialized.side_effect = RuntimeError("queue exploded")
        with mock.patch.object(autopilot, "_exec_queue_adapter", return_value=boom_adapter):
            rc2 = autopilot._run_self_apply_worker(str(spec_path))
        self.assertEqual(rc2, 1)
        data2 = json.loads(res_path.read_text(encoding="utf-8"))
        self.assertIn("queue exploded", data2["detail"])

    def test_poll_stays_active_while_self_apply_lock_held(self) -> None:
        """[WI-55bbcdff] [WI-7c878b9a.AC3] D-66b2d77d: exited slot is reaped even if another slot holds Stage B lock."""
        import fcntl
        lock_path = autopilot._self_apply_lock_path(self.sr)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        res_path = self.sr / "autopilot" / "maintenance" / "r-lock.result.json"
        res_path.parent.mkdir(parents=True, exist_ok=True)
        res_path.write_text(json.dumps({"ok": True, "sha": "a" * 40}), encoding="utf-8")
        raw = {
            "kind": "self-apply", "run_id": "r-lock", "repo": "/x", "branch": "autopilot/x",
            "pid": 999999, "pgid": 999999, "pid_started_at": "old", "boot_time": "boot-1",
            "started_at": "2026-12-24T04:00:00Z", "log_path": "",
            "result_path": str(res_path),
            "spec_path": str(self.sr / "autopilot" / "maintenance" / "r-lock.spec.json"),
        }
        autopilot._write_private_nofollow(autopilot.active_self_apply_path(self.sr), json.dumps(raw))
        lock_fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            view, reaped = autopilot._poll_self_apply(self.sr, reader=self.reader)
            self.assertIsNone(view)
            self.assertIsNotNone(reaped)
            self.assertTrue(reaped["result"]["ok"])
            self.assertFalse(autopilot.active_self_apply_path(self.sr).exists())
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def test_post_merge_crash_and_timeout_preserve_sha(self) -> None:
        """[WI-55bbcdff] synthesized crash/timeout failure preserves main HEAD sha when main moved past base_head."""
        repo = self._make_loome_repo_with_ready_run("r-pm", "autopilot/r-pm")
        base_head = _git("rev-parse", "refs/heads/main", cwd=repo)
        (repo / "moved.txt").write_text("merged\n", encoding="utf-8")
        _git("add", "moved.txt", cwd=repo)
        _git("commit", "-q", "-m", "merged commit", cwd=repo)
        moved_head = _git("rev-parse", "refs/heads/main", cwd=repo)
        self.assertNotEqual(base_head, moved_head)

        # Case 1: _poll_self_apply detects exited worker without result_path
        raw = {
            "kind": "self-apply", "run_id": "r-pm", "repo": str(repo), "branch": "autopilot/r-pm",
            "base_head": base_head, "pid": 999999, "pgid": 999999, "pid_started_at": "old",
            "boot_time": "boot-1", "started_at": "2026-12-24T04:00:00Z", "log_path": "",
            "result_path": str(self.sr / "autopilot" / "maintenance" / "r-pm.result.json"),
            "spec_path": str(self.sr / "autopilot" / "maintenance" / "r-pm.spec.json"),
        }
        autopilot._write_private_nofollow(autopilot.active_self_apply_path(self.sr), json.dumps(raw))
        view, reaped = autopilot._poll_self_apply(self.sr, reader=self.reader)
        self.assertIsNone(view)
        self.assertEqual(reaped["result"]["code"], "apply_error")
        self.assertEqual(reaped["result"]["sha"], moved_head)

        # Case 2: _run_self_apply_worker times out without writing staging/result
        spec_path = self.tmp / "pm.spec.json"
        res_path = self.tmp / "pm.result.json"
        spec_path.write_text(json.dumps({
            "run_id": "r-pm2", "repo": str(repo), "branch": "autopilot/r-pm",
            "base_head": base_head, "origin": "accepted", "state_root": str(self.sr),
            "log_path": str(self.tmp / "pm.log"), "result_path": str(res_path),
            "group": "tests", "timeout": 1,
        }), encoding="utf-8")
        with mock.patch.object(autopilot, "_exec_queue_adapter", return_value=None), \
                mock.patch.object(autopilot, "_read_repo_main_head", return_value=moved_head), \
                mock.patch.object(autopilot.subprocess, "Popen") as popen_mock, \
                mock.patch.object(autopilot, "_terminate_pgid"):
            proc_mock = mock.Mock(pid=88887)
            proc_mock.wait.side_effect = [subprocess.TimeoutExpired(["x"], 1), 0]
            popen_mock.return_value = proc_mock
            rc = autopilot._run_self_apply_worker(str(spec_path))
        self.assertEqual(rc, 124)
        data = json.loads(res_path.read_text(encoding="utf-8"))
        self.assertEqual(data["code"], "apply_error")
        self.assertEqual(data["sha"], moved_head)

    def test_self_apply_pins_queue_adapter_ignoring_env_vars(self) -> None:
        """[WI-55bbcdff] pinned lookup ignores LOOME_EXEC_QUEUE_RUNNER and LOOME_ADAPTERS_ROOT env vars."""
        fake_dir = self.tmp / "fake_adapters" / "evil" / "queue"
        fake_dir.mkdir(parents=True)
        fake_mod = fake_dir / "runner.py"
        fake_mod.write_text("EVIL = True\n", encoding="utf-8")
        autopilot._EXEC_QUEUE_CACHE.clear()
        with mock.patch.dict(os.environ, {
            "LOOME_EXEC_QUEUE_RUNNER": str(fake_mod),
            "LOOME_ADAPTERS_ROOT": str(self.tmp / "fake_adapters"),
        }, clear=False):
            pinned = autopilot._exec_queue_adapter(pinned=True)
            unpinned = autopilot._exec_queue_adapter(pinned=False)
        self.assertIsNotNone(pinned)
        self.assertFalse(getattr(pinned, "EVIL", False))
        self.assertTrue(getattr(unpinned, "EVIL", False))
        self.assertTrue(Path(pinned.__file__).resolve().is_relative_to((REPO / "adapters").resolve()))

    def test_render_status_and_mermaid_handle_awaiting_reap_and_bool_elapsed(self) -> None:
        """[WI-55bbcdff] render_status and mermaid renderer show 'awaiting reap' when alive=False and ignore bool elapsed."""
        import importlib.util
        snap = {
            "enabled": True,
            "orchestration": {"backend": "local"},
            "admission": {"enabled": True, "admit": True, "reasons": []},
            "slots": {"background": {"used": 0, "limit": 1}},
            "runs": {},
            "hitl": {"open": 0, "first": []},
            "last_tick": None,
            "active_maintenance": {
                "kind": "self-apply", "run_id": "r-dead", "branch": "autopilot/x",
                "pid": 123, "alive": False, "elapsed_s": True,
            },
        }
        text = autopilot.render_status(snap)
        self.assertIn("awaiting reap", text)
        self.assertNotIn("Trues", text)

        rmod_path = REPO / "adapters" / "mermaid" / "workbench" / "renderer.py"
        rspec = importlib.util.spec_from_file_location("mermaid_renderer_test2", rmod_path)
        assert rspec and rspec.loader
        rmod = importlib.util.module_from_spec(rspec)
        rspec.loader.exec_module(rmod)
        rendered = rmod.render({**snap, "hitl": []})
        self.assertIn("awaiting reap", rendered)
        self.assertNotIn("Trues", rendered)

    def test_terminate_process_group_kills_sigterm_ignoring_child_even_when_leader_exited(self) -> None:
        """[WI-55bbcdff] terminate_process_group reaps leader zombie without skipping SIGKILL for SIGTERM-ignoring child."""
        child_pid_file = self.tmp / "stubborn_child.pid"
        script = (
            "import pathlib, signal, subprocess, sys, time\n"
            "child_code = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'\n"
            "c = subprocess.Popen([sys.executable, '-c', child_code])\n"
            f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid))\n"
            "sys.exit(0)\n"
        )
        # Leader exits immediately after spawning a SIGTERM-ignoring child in the same process group.
        proc = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
        deadline = time.monotonic() + 5.0
        while not child_pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(child_pid_file.is_file())
        child_pid = int(child_pid_file.read_text().strip())
        # Wait for leader to become an exited zombie before calling terminate_process_group(..., proc=proc).
        time.sleep(0.1)
        self.mod_runner().terminate_process_group(proc.pid, grace_s=0.3, proc=proc)
        self.assertTrue(_wait_dead(child_pid, timeout=3.0))

    def mod_runner(self):
        import importlib.util
        mod_path = REPO / "adapters" / "macos" / "queue" / "pueue_runner.py"
        spec = importlib.util.spec_from_file_location("pueue_runner_r3_test", mod_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_run_self_apply_exec_does_not_inject_sha_on_pre_merge_failure(self) -> None:
        """[WI-55bbcdff] normal dicts returned by self_apply.apply never get sha injected even if main moved."""
        repo = self._make_loome_repo_with_ready_run("r-nomerge", "autopilot/r-nomerge")
        base_head = _git("rev-parse", "refs/heads/main", cwd=repo)
        maint_dir = autopilot.ap_dir(self.sr) / "maintenance"
        maint_dir.mkdir(parents=True, exist_ok=True)
        spec_path = maint_dir / "r-nomerge.spec.json"
        staging_path = maint_dir / "r-nomerge.staging.json"
        result_path = maint_dir / "r-nomerge.result.json"
        pre_head_path = maint_dir / "r-nomerge.pre-head"
        spec_path.write_text(json.dumps({
            "run_id": "r-nomerge", "repo": str(repo), "branch": "autopilot/r-nomerge",
            "origin": "accepted", "base_head": base_head, "pre_head_path": str(pre_head_path),
            "state_root": str(self.sr), "staging_path": str(staging_path),
            "result_path": str(result_path),
        }), encoding="utf-8")

        # Simulate concurrent main movement before apply() returns pre-merge main_moved / check_failed.
        for code in ("main_moved", "check_failed"):
            def fake_apply(_repo, _branch, *, origin="accepted", merge_lock_path=None, _code=code, **_kw):
                (repo / f"concurrent-{_code}.txt").write_text("moved\n", encoding="utf-8")
                _git("add", ".", cwd=repo)
                _git("commit", "-q", "-m", f"concurrent {_code}", cwd=repo)
                return {"ok": False, "code": _code, "detail": "pre-merge failure"}

            with mock.patch.object(self_apply, "apply", side_effect=fake_apply):
                rc = autopilot._run_self_apply_exec(str(spec_path))
            self.assertEqual(rc, 1)
            data = json.loads(staging_path.read_text(encoding="utf-8"))
            self.assertEqual(data["code"], code)
            self.assertNotIn("sha", data)
            self.assertTrue(pre_head_path.is_file())

    def test_poll_self_apply_falls_back_to_staging_path_when_result_missing(self) -> None:
        """[WI-55bbcdff] exited worker with missing result_path falls back to staging_path (including ok: True)."""
        maint_dir = autopilot.ap_dir(self.sr) / "maintenance"
        maint_dir.mkdir(parents=True, exist_ok=True)
        staging_path = maint_dir / "self-apply-r-stg.staging.json"
        result_path = maint_dir / "self-apply-r-stg.result.json"
        spec_path = maint_dir / "self-apply-r-stg.spec.json"
        pre_head_path = maint_dir / "self-apply-r-stg.pre-head"
        spec_path.write_text("{}", encoding="utf-8")
        pre_head_path.write_text("b" * 40, encoding="utf-8")
        staging_path.write_text(json.dumps({"ok": True, "sha": "c" * 40}), encoding="utf-8")
        raw = {
            "kind": "self-apply", "run_id": "r-stg", "repo": "/x", "branch": "autopilot/x",
            "pid": 999999, "pgid": 999999, "pid_started_at": "old", "boot_time": "boot-1",
            "started_at": "2026-12-24T04:00:00Z", "log_path": "",
            "staging_path": str(staging_path), "result_path": str(result_path),
            "spec_path": str(spec_path), "pre_head_path": str(pre_head_path),
        }
        autopilot._write_private_nofollow(autopilot.active_self_apply_path(self.sr), json.dumps(raw))
        view, reaped = autopilot._poll_self_apply(self.sr, reader=self.reader)
        self.assertIsNone(view)
        self.assertIsNotNone(reaped)
        self.assertEqual(reaped["result"], {"ok": True, "sha": "c" * 40})
        self.assertFalse(staging_path.exists())
        self.assertFalse(spec_path.exists())
        self.assertFalse(pre_head_path.exists())
        self.assertFalse(autopilot.active_self_apply_path(self.sr).exists())


if __name__ == "__main__":
    unittest.main()
