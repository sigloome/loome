"""Process identity and boot identity, for run liveness (standard library only).

A run is alive when its `pid` exists with the recorded start time and the boot time is
unchanged (autopilot design, section 5). The boot time comes from the admission reader
module (an optional `boot_time()`), loaded by path like the readings, so core names no
platform. The process start time uses `ps`, which exists on macOS and Linux.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any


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


def same_process(pid: int | None, started_at: str | None) -> bool:
    """True when `pid` is alive and, if a start time was recorded, still has that start time."""
    if not pid_exists(pid):
        return False
    if not started_at:
        return True  # nothing recorded to compare with
    current = process_started_at(pid)
    return current is None or current == started_at
