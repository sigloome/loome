"""Process identity and boot identity, for run liveness (standard library only).

A run is alive when its `pid` exists with the recorded start time and the boot time is
unchanged (autopilot design, section 5). The boot time comes from the admission reader
module (an optional `boot_time()`), loaded by path like the readings, so core names no
platform. The process start time uses `ps`, which exists on macOS and Linux.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from typing import Any, Callable


def boot_time(reader: Any = None) -> str | None:
    """Boot time as an opaque string, or None when the reader offers none or fails."""
    try:
        if reader is None:
            from . import admission
            reader = admission.load_reader()
        fn = getattr(reader, "boot_time", None)
        value = fn() if callable(fn) else None
    except Exception:  # noqa: BLE001 - an unreadable boot time just disables that check
        return None
    return str(value) if value not in (None, "") else None


def process_started_at(pid: int | None) -> str | None:
    """Opaque start-time string of `pid` (None when it does not exist or cannot be read)."""
    if not pid:
        return None
    try:
        proc = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))],
                              capture_output=True, text=True, timeout=5,
                              env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"})  # same text in every locale
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    text = " ".join(proc.stdout.split())
    return text if proc.returncode == 0 and text else None


def pid_exists(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def check_process(
    pid: int | None,
    started_at: str | None,
    *,
    recorded_boot: str | None = None,
    current_boot: str | None = None,
) -> str:
    """Tri-state liveness check returning 'live', 'exited', or 'unverifiable'.

    Unlike `same_process`, an unreadable start time for a recorded `started_at` returns
    'unverifiable' rather than conflating uncertainty with 'live'.
    """
    if not pid or not pid_exists(pid):
        return "exited"
    if recorded_boot and current_boot and recorded_boot != current_boot:
        return "exited"
    if started_at:
        current = process_started_at(pid)
        if current is None:
            return "unverifiable"
        if current != started_at:
            return "exited"
    return "live"


def same_process(pid: int | None, started_at: str | None) -> bool:
    """True when `pid` is alive and, if a start time was recorded, still has that start time."""
    return check_process(pid, started_at) != "exited"


def row_liveness(
    row: dict[str, Any],
    *,
    reader: Any = None,
    current_boot: str | None = None,
    check_boot: bool = False,
) -> str:
    """Tri-state liveness ('live' | 'exited' | 'unverifiable') across agent and launcher processes."""
    sa = row.get("start_args") if isinstance(row.get("start_args"), dict) else {}
    ap = sa.get("autopilot") if isinstance(sa.get("autopilot"), dict) else {}
    custody = str(ap.get("custody") or "")
    recorded_boot = row.get("boot_time") if check_boot else None
    boot_now = (current_boot if current_boot is not None else boot_time(reader)) if check_boot else None

    states: list[str] = []
    if row.get("pid"):
        states.append(check_process(
            row["pid"],
            row.get("pid_started_at"),
            recorded_boot=recorded_boot,
            current_boot=boot_now,
        ))
    launcher = ap.get("launcher") or {}
    if isinstance(launcher, dict) and launcher.get("pid"):
        states.append(check_process(
            launcher["pid"],
            launcher.get("started_at"),
            recorded_boot=recorded_boot,
            current_boot=boot_now,
        ))

    if states:
        if all(st == "exited" for st in states):
            return "exited"
        if custody == "stop_unknown":
            return "unverifiable"
        if "live" in states:
            return "live"
        return "unverifiable"

    if custody == "stop_unknown":
        return "unverifiable"
    return "exited"


def process_identity(pid: Any, started_at: Any) -> str:
    """Whether `pid` is the recorded process: 'gone', 'ours', or 'unknown'."""
    state = check_process(int(pid) if pid else None, started_at)
    if state == "exited":
        return "gone"
    if not started_at or state == "unverifiable":
        return "unknown"
    return "ours"


def signal_process(pid: int, sig: int) -> bool:
    """Signal the process group when `pid` leads its own session, else just the process."""
    try:
        if os.getpgid(pid) == pid == os.getsid(pid) and pid != os.getpgrp():
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
        return True
    except OSError:
        return False


def try_reap_child(pid: int) -> None:
    """Reap an exited direct child process so it does not linger as a zombie."""
    if pid <= 0:
        return
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def recorded_agent_pids(row: dict[str, Any]) -> list[tuple[int, Any]]:
    """The distinct agent process recorded on `row` (excluding the launcher's own pid)."""
    sa = row.get("start_args") if isinstance(row.get("start_args"), dict) else {}
    launcher = (sa.get("autopilot") or {}).get("launcher") or {}
    pid = row.get("pid")
    if not pid or (launcher.get("pid") and int(pid) == int(launcher["pid"])):
        return []
    return [(int(pid), row.get("pid_started_at"))]


def wait_and_cleanup_launcher(
    store: Any,
    run_id: str,
    grace: float,
    *,
    identity_fn: Callable[[Any, Any], str] = process_identity,
    signal_fn: Callable[[int, int], bool] = signal_process,
) -> tuple[list[int], list[int]]:
    """Wait briefly for a verified launcher process to exit after stop, terminating it if it lingers."""
    fresh = store.get_run(run_id) or {}
    sa = fresh.get("start_args") if isinstance(fresh.get("start_args"), dict) else {}
    launcher = (sa.get("autopilot") or {}).get("launcher") or {}
    l_pid = launcher.get("pid")
    l_started = launcher.get("started_at")
    if not l_pid or int(l_pid) == os.getpid():
        return [], []
    pid_int = int(l_pid)
    if identity_fn(pid_int, l_started) != "ours":
        return [], []
    wait_grace = min(max(grace, 0.0), 2.0)
    deadline = time.monotonic() + wait_grace
    while time.monotonic() < deadline:
        try_reap_child(pid_int)
        if identity_fn(pid_int, l_started) != "ours":
            return [], []
        time.sleep(0.02)
    signalled: list[int] = []
    killed: list[int] = []
    if identity_fn(pid_int, l_started) == "ours" and signal_fn(pid_int, signal.SIGTERM):
        signalled.append(pid_int)
        kill_deadline = time.monotonic() + min(max(grace, 0.0), 1.0)
        while time.monotonic() < kill_deadline:
            try_reap_child(pid_int)
            if identity_fn(pid_int, l_started) != "ours":
                return signalled, killed
            time.sleep(0.02)
        latest = store.get_run(run_id) or {}
        agent_pid = latest.get("pid")
        has_distinct_agent_pid = bool(agent_pid and int(agent_pid) != pid_int)
        if not has_distinct_agent_pid:
            term_deadline = time.monotonic() + min(max(grace, 0.0), 2.0)
            while time.monotonic() < term_deadline:
                try_reap_child(pid_int)
                if identity_fn(pid_int, l_started) != "ours":
                    return signalled, killed
                latest = store.get_run(run_id) or {}
                agent_pid = latest.get("pid")
                if agent_pid and int(agent_pid) != pid_int:
                    has_distinct_agent_pid = True
                    break
                time.sleep(0.02)
        if has_distinct_agent_pid and identity_fn(pid_int, l_started) == "ours" and signal_fn(pid_int, signal.SIGKILL):
            killed.append(pid_int)
            reap_deadline = time.monotonic() + 0.5
            while time.monotonic() < reap_deadline:
                try_reap_child(pid_int)
                if identity_fn(pid_int, l_started) != "ours":
                    break
                time.sleep(0.02)
    return signalled, killed


def _reap_ours(
    ours_set: set[tuple[int, Any]],
    identity_fn: Callable[[Any, Any], str],
) -> None:
    reap_deadline = time.monotonic() + 0.5
    while time.monotonic() < reap_deadline:
        for p, _t in ours_set:
            try_reap_child(p)
        if not any(identity_fn(p, t) == "ours" for p, t in ours_set):
            break
        time.sleep(0.02)


def stop_verified_processes(
    store: Any,
    run_id: str,
    initial_states: dict[tuple[int, Any], str],
    grace: float,
    *,
    identity_fn: Callable[[Any, Any], str] = process_identity,
    signal_fn: Callable[[int, int], bool] = signal_process,
) -> tuple[list[int], list[int], list[int], list[int], bool]:
    """Terminate verified agent and launcher processes for `run_id`, re-reading concurrent pids."""
    tracked_set: set[tuple[int, Any]] = set(initial_states.keys())
    ours_set = {pair for pair, st in initial_states.items() if st == "ours"}
    signalled: list[int] = []
    for p, _t in sorted(ours_set):
        if signal_fn(p, signal.SIGTERM):
            signalled.append(p)
    deadline = time.monotonic() + grace
    while True:
        fresh = store.get_run(run_id) or {}
        for p, t in recorded_agent_pids(fresh):
            tracked_set.add((p, t))
            if (p, t) not in ours_set and identity_fn(p, t) == "ours":
                ours_set.add((p, t))
                if signal_fn(p, signal.SIGTERM):
                    signalled.append(p)
        for p, _t in ours_set:
            try_reap_child(p)
        if time.monotonic() >= deadline or not any(identity_fn(p, t) == "ours" for p, t in ours_set):
            break
        time.sleep(0.1)
    killed: list[int] = []
    for p, t in sorted(ours_set):
        if identity_fn(p, t) == "ours" and signal_fn(p, signal.SIGKILL):
            killed.append(p)
    if killed:
        _reap_ours(ours_set, identity_fn)
    launcher_signalled, launcher_killed = wait_and_cleanup_launcher(
        store, run_id, grace, identity_fn=identity_fn, signal_fn=signal_fn
    )
    fresh = store.get_run(run_id) or {}
    late_killed = False
    for p, t in recorded_agent_pids(fresh):
        tracked_set.add((p, t))
        if (p, t) not in ours_set and identity_fn(p, t) == "ours":
            ours_set.add((p, t))
            if signal_fn(p, signal.SIGKILL):
                killed.append(p)
                late_killed = True
    if late_killed:
        _reap_ours(ours_set, identity_fn)
    sa = fresh.get("start_args") if isinstance(fresh.get("start_args"), dict) else {}
    launcher = (sa.get("autopilot") or {}).get("launcher") or {}
    l_pid = launcher.get("pid")
    if l_pid and int(l_pid) != os.getpid():
        tracked_set.add((int(l_pid), launcher.get("started_at")))
    for p, _t in tracked_set:
        try_reap_child(p)
    all_exited = all(identity_fn(p, t) == "gone" for p, t in tracked_set)
    return signalled, killed, launcher_signalled, launcher_killed, all_exited
