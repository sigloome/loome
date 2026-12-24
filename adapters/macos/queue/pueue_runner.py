"""macOS background QoS, pueue concurrency queue, and process-group orphan reaper.

Standard library only. Loaded by core via `adapters/*/queue/*.py` (or `LOOME_EXEC_QUEUE_RUNNER`).

Environment opt-outs:
- `LOOME_NO_TASKPOLICY=1`: skip wrapping commands with `/usr/sbin/taskpolicy -b`.
- `LOOME_NO_PUEUE=1`: skip routing serialized commands through `pueue` (uses direct execution with optional flock).
"""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_TASKPOLICY = "/usr/sbin/taskpolicy"
DEFAULT_GROUP = "tests"
_TRUTHY = {"1", "true", "yes", "on"}

# Executed inside pueue (or as a standalone wrapper) to pass env/cwd privately,
# preserve separate stdout/stderr and exit code, and reap the child process group.
_PUEUE_SHIM = """\
import json, os, signal, subprocess, sys, tempfile
from pathlib import Path

spec_path = Path(sys.argv[1])
spec = json.loads(spec_path.read_text(encoding="utf-8"))
argv = spec["argv"]
cwd = spec.get("cwd") or None
env = spec.get("env")
out_path = Path(spec["stdout_path"])
err_path = Path(spec["stderr_path"])
rc_path = Path(spec["rc_path"])
pgid_path = Path(spec["pgid_path"])
grace_s = float(spec.get("grace_s", 2.0))


def _kill_group(pgid: int, proc=None) -> None:
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 0 or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = __import__("time").monotonic() + max(0.0, grace_s)
    while __import__("time").monotonic() < deadline:
        if proc is not None:
            proc.poll()
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        __import__("time").sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


proc = None


def _atomic_write_text(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _handle_term(signum, _frame):
    if proc is not None and proc.pid > 0:
        _kill_group(proc.pid, proc=proc)
    _atomic_write_text(rc_path, str(128 + signum))
    sys.exit(128 + signum)


signal.signal(signal.SIGTERM, _handle_term)
signal.signal(signal.SIGINT, _handle_term)

rc = 1
with open(out_path, "wb") as out_fh, open(err_path, "wb") as err_fh:
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
        _atomic_write_text(pgid_path, str(proc.pid))
        rc = proc.wait()
    except OSError as exc:
        err_fh.write(f"{type(exc).__name__}: {exc}\\n".encode("utf-8", errors="replace"))
        rc = 127
    finally:
        if proc is not None and proc.pid > 0:
            _kill_group(proc.pid, proc=proc)
            try:
                proc.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
_atomic_write_text(rc_path, str(rc))
sys.exit(rc)
"""


def _env_truthy(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in _TRUTHY


def _is_taskpolicy_cmd(argv: list[str]) -> bool:
    return bool(argv) and os.path.basename(argv[0]) == "taskpolicy"


_TASKPOLICY_FLAGS_CACHE: dict[str, tuple[str, ...] | None] = {}


def _probe_taskpolicy_flags(tp: str) -> tuple[str, ...] | None:
    """Probe supported QoS flags for the system taskpolicy binary (cached per path).

    In sandboxed macOS, `taskpolicy -b` may fail with exit 70 (Operation not permitted);
    fall back to `-c background`, or None (run unwrapped) if neither works.
    """
    if tp in _TASKPOLICY_FLAGS_CACHE:
        return _TASKPOLICY_FLAGS_CACHE[tp]
    chosen: tuple[str, ...] | None = None
    probe_target = "/usr/bin/true" if os.path.isfile("/usr/bin/true") else "true"
    for flags in (("-b",), ("-c", "background")):
        try:
            proc = subprocess.run(
                [tp, *flags, probe_target],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                chosen = flags
                break
        except (OSError, subprocess.SubprocessError):
            continue
    _TASKPOLICY_FLAGS_CACHE[tp] = chosen
    return chosen


def wrap_background_cmd(
    argv: list[str],
    *,
    enabled: bool | None = None,
    taskpolicy_path: str | None = None,
) -> list[str]:
    """Prefix `argv` with `taskpolicy` QoS flags on macOS when available and enabled.

    Falls back cleanly to `list(argv)` on non-darwin hosts, when disabled via
    `enabled=False` or `LOOME_NO_TASKPOLICY=1`, when `taskpolicy` is absent, or
    when the system binary rejects both `-b` and `-c background`.
    """
    cmd = list(argv)
    if not cmd or _is_taskpolicy_cmd(cmd):
        return cmd
    if enabled is False or (enabled is None and _env_truthy("LOOME_NO_TASKPOLICY")):
        return cmd
    if sys.platform != "darwin":
        return cmd
    tp = taskpolicy_path or DEFAULT_TASKPOLICY
    if not (os.path.isfile(tp) and os.access(tp, os.X_OK)):
        return cmd
    if taskpolicy_path is None:
        flags = _probe_taskpolicy_flags(tp)
        if not flags:
            return cmd
        return [tp, *flags, *cmd]
    return [tp, "-b", *cmd]


def terminate_process_group(
    pgid: int,
    *,
    grace_s: float = 2.0,
    proc: subprocess.Popen | None = None,
) -> None:
    """Terminate an entire process group (`SIGTERM`, grace poll, then `SIGKILL`).

    Safely ignores invalid, missing, boolean, or inaccessible process groups and
    refuses to signal the caller's own process group. When `proc` is supplied,
    reaps it during the poll loop without returning early so surviving children
    that ignore `SIGTERM` still receive `SIGKILL`.
    """
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 0:
        return
    try:
        if pgid == os.getpgrp():
            return
    except OSError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return
    deadline = time.monotonic() + max(0.0, grace_s)
    while time.monotonic() < deadline:
        if proc is not None:
            proc.poll()
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except (PermissionError, OSError):
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _resolve_pueue_bin(pueue_bin: str | None = None) -> str | None:
    if pueue_bin:
        return pueue_bin if os.path.isfile(pueue_bin) and os.access(pueue_bin, os.X_OK) else None
    return shutil.which("pueue")


def _pueue_status(pueue_bin: str, timeout: float = 5.0) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            [pueue_bin, "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _ensure_pueue_group(pueue_bin: str, group: str, status_data: dict[str, Any], timeout: float = 5.0) -> None:
    groups = status_data.get("groups")
    if isinstance(groups, dict) and group in groups:
        return
    try:
        subprocess.run(
            [pueue_bin, "group", "add", group, "--parallel", "1"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _read_pgid(path: Path) -> int | None:
    raw = _read_text(path).strip()
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val > 0 else None


def _write_private_file(path: Path, text: str) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def _cleanup_pueue_task(pueue_bin: str, task_id: str, pgid_path: Path, grace_s: float) -> None:
    """Kill, briefly wait on, and remove a pueue task, then reap any recorded child PGID."""
    for cmd, cmd_timeout in (
        ([pueue_bin, "kill", task_id], 10),
        ([pueue_bin, "wait", "--quiet", task_id], 3),
        ([pueue_bin, "remove", task_id], 10),
    ):
        try:
            subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=cmd_timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    child_pgid = _read_pgid(pgid_path)
    if child_pgid is not None:
        terminate_process_group(child_pgid, grace_s=grace_s)


def _run_via_pueue(
    pueue_bin: str,
    status_data: dict[str, Any],
    orig_argv: list[str],
    wrapped_argv: list[str],
    *,
    timeout: int,
    cwd: str | Path | None,
    env: dict[str, str] | None,
    group: str,
    label: str | None,
    grace_s: float,
) -> subprocess.CompletedProcess | None:
    """Enqueue and wait via pueue. Returns None only if enqueue itself failed or group is paused."""
    groups = status_data.get("groups")
    if isinstance(groups, dict):
        grp_info = groups.get(group)
        if isinstance(grp_info, dict) and str(grp_info.get("status") or "") == "Paused":
            return None
    _ensure_pueue_group(pueue_bin, group, status_data)
    with tempfile.TemporaryDirectory(prefix="loome-pueue-", ignore_cleanup_errors=True) as td:
        tdir = Path(td)
        try:
            os.chmod(tdir, 0o700)
        except OSError:
            pass
        shim_path = tdir / "shim.py"
        spec_path = tdir / "spec.json"
        out_path = tdir / "stdout.txt"
        err_path = tdir / "stderr.txt"
        rc_path = tdir / "rc.txt"
        pgid_path = tdir / "pgid.txt"
        _write_private_file(shim_path, _PUEUE_SHIM)
        spec = {
            "argv": wrapped_argv,
            "cwd": str(cwd) if cwd is not None else None,
            "env": dict(env) if env is not None else None,
            "stdout_path": str(out_path),
            "stderr_path": str(err_path),
            "rc_path": str(rc_path),
            "pgid_path": str(pgid_path),
            "grace_s": grace_s,
        }
        _write_private_file(spec_path, json.dumps(spec))

        shell_cmd = shlex.join([sys.executable, "-B", str(shim_path), str(spec_path)])
        add_cmd = [pueue_bin, "add", "--group", group, "--print-task-id"]
        if label:
            add_cmd.extend(["--label", label])
        add_cmd.extend(["--", shell_cmd])
        try:
            added = subprocess.run(
                add_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        task_id = (added.stdout or "").strip().splitlines()[-1].strip() if (added.stdout or "").strip() else ""
        if added.returncode != 0 or not task_id.isdigit():
            return None

        timed_out = False
        interrupted_sig: int | None = None
        wait_error: str | None = None
        wait_proc: subprocess.CompletedProcess | None = None
        prev_handlers: dict[int, Any] = {}

        def _on_signal(signum: int, _frame: Any) -> None:
            nonlocal interrupted_sig
            interrupted_sig = signum
            _cleanup_pueue_task(pueue_bin, task_id, pgid_path, grace_s)
            raise InterruptedError(f"interrupted by signal {signum}")

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass
        try:
            wait_proc = subprocess.run(
                [pueue_bin, "wait", "--quiet", task_id],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            timed_out = True
            _cleanup_pueue_task(pueue_bin, task_id, pgid_path, grace_s)
        except InterruptedError:
            pass
        except (OSError, subprocess.SubprocessError) as exc:
            wait_error = f"{type(exc).__name__}: {exc}"
        finally:
            for sig, handler in prev_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass
            if interrupted_sig is None and (timed_out or wait_error or not rc_path.is_file()):
                child_pgid = _read_pgid(pgid_path)
                if child_pgid is not None:
                    terminate_process_group(child_pgid, grace_s=grace_s)

        stdout = _read_text(out_path)
        stderr = _read_text(err_path)
        rc_raw = _read_text(rc_path).strip()
        if interrupted_sig is not None:
            suffix = f"Interrupted by signal {interrupted_sig}"
            stderr = f"{stderr}\n{suffix}" if stderr else suffix
            return subprocess.CompletedProcess(orig_argv, 128 + interrupted_sig, stdout, stderr)
        if timed_out:
            suffix = f"TimeoutExpired: timed out after {timeout}s"
            stderr = f"{stderr}\n{suffix}" if stderr else suffix
            return subprocess.CompletedProcess(orig_argv, 124, stdout, stderr)
        if wait_error:
            stderr = f"{stderr}\n{wait_error}" if stderr else wait_error
            return subprocess.CompletedProcess(orig_argv, 1, stdout, stderr)
        try:
            rc = int(rc_raw)
        except ValueError:
            # Fall back to pueue log and wait diagnostics if the shim did not write rc_path.
            if not stdout and not stderr:
                try:
                    logged = subprocess.run(
                        [pueue_bin, "log", "--full", task_id],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    stdout = logged.stdout or ""
                    stderr = logged.stderr or ""
                except (OSError, subprocess.SubprocessError):
                    pass
            if wait_proc is not None and (wait_proc.returncode != 0 or wait_proc.stderr):
                diag = f"pueue wait exited {wait_proc.returncode}"
                if (wait_proc.stderr or "").strip():
                    diag = f"{diag}: {(wait_proc.stderr or '').strip()}"
                stderr = f"{stderr}\n{diag}" if stderr else diag
            rc = wait_proc.returncode if (wait_proc is not None and wait_proc.returncode != 0) else 1
        return subprocess.CompletedProcess(orig_argv, rc, stdout, stderr)


def _run_direct(
    orig_argv: list[str],
    wrapped_argv: list[str],
    *,
    timeout: int,
    cwd: str | Path | None,
    env: dict[str, str] | None,
    lock_path: str | Path | None,
    grace_s: float,
) -> subprocess.CompletedProcess:
    lock_fd = None
    try:
        if lock_path is not None:
            lp = Path(lock_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(
                str(lp),
                os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            fcntl.flock(lock_fd, fcntl.LOCK_EX)

        with tempfile.TemporaryDirectory(prefix="loome-exec-") as td:
            out_path = Path(td) / "stdout.txt"
            err_path = Path(td) / "stderr.txt"
            proc = None
            timed_out = False
            interrupted_sig: int | None = None
            prev_handlers: dict[int, Any] = {}
            rc = 1

            def _on_signal(signum: int, _frame: Any) -> None:
                nonlocal interrupted_sig
                interrupted_sig = signum
                if proc is not None and proc.pid > 0:
                    terminate_process_group(proc.pid, grace_s=grace_s, proc=proc)
                raise InterruptedError(f"interrupted by signal {signum}")

            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _on_signal)
                except (ValueError, OSError):
                    pass
            with open(out_path, "wb") as out_fh, open(err_path, "wb") as err_fh:
                try:
                    proc = subprocess.Popen(
                        wrapped_argv,
                        stdin=subprocess.DEVNULL,
                        stdout=out_fh,
                        stderr=err_fh,
                        cwd=str(cwd) if cwd is not None else None,
                        env=env,
                        start_new_session=True,
                    )
                    rc = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    rc = 124
                except InterruptedError:
                    rc = 128 + (interrupted_sig or signal.SIGTERM)
                except (OSError, subprocess.SubprocessError) as exc:
                    err_fh.write(f"{type(exc).__name__}: {exc}\n".encode("utf-8", errors="replace"))
                    rc = 1
                finally:
                    for sig, handler in prev_handlers.items():
                        try:
                            signal.signal(sig, handler)
                        except (ValueError, OSError):
                            pass
                    if proc is not None and proc.pid > 0:
                        terminate_process_group(proc.pid, grace_s=grace_s, proc=proc)
                        try:
                            proc.wait(timeout=1.0)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
            stdout = _read_text(out_path)
            stderr = _read_text(err_path)
            if interrupted_sig is not None:
                suffix = f"Interrupted by signal {interrupted_sig}"
                stderr = f"{stderr}\n{suffix}" if stderr else suffix
            elif timed_out:
                suffix = f"TimeoutExpired: timed out after {timeout}s"
                stderr = f"{stderr}\n{suffix}" if stderr else suffix
            return subprocess.CompletedProcess(orig_argv, rc, stdout, stderr)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def run_serialized(
    argv: list[str],
    *,
    timeout: int = 1800,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    group: str = DEFAULT_GROUP,
    label: str | None = None,
    qos: bool = True,
    lock_path: str | Path | None = None,
    pueue_bin: str | None = None,
    grace_s: float = 2.0,
) -> subprocess.CompletedProcess:
    """Run `argv` serialized through `pueue` (when available) with QoS and pgid reaping.

    Falls back cleanly to direct execution (serialized via optional `lock_path` flock)
    when `pueue` is unavailable, disabled (`LOOME_NO_PUEUE=1`), or fails to enqueue.
    """
    orig_argv = list(argv)
    wrapped_argv = wrap_background_cmd(orig_argv) if qos else orig_argv
    if not _env_truthy("LOOME_NO_PUEUE"):
        binary = _resolve_pueue_bin(pueue_bin)
        if binary:
            status_data = _pueue_status(binary)
            if status_data is not None:
                res = _run_via_pueue(
                    binary,
                    status_data,
                    orig_argv,
                    wrapped_argv,
                    timeout=timeout,
                    cwd=cwd,
                    env=env,
                    group=group,
                    label=label,
                    grace_s=grace_s,
                )
                if res is not None:
                    return res
    return _run_direct(
        orig_argv,
        wrapped_argv,
        timeout=timeout,
        cwd=cwd,
        env=env,
        lock_path=lock_path,
        grace_s=grace_s,
    )
