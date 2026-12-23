"""macOS admission reader: system readings for core/workflow/admission.py.

Standard library only. Each sub-read that fails yields None for its key, never an
exception, so the core decides (a missing signal simply does not fire).
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

VM_STAT = "/usr/bin/vm_stat"
SYSCTL = "/usr/sbin/sysctl"
_UNITS = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
_PRESSURE_LEVELS = {1: "normal", 2: "warning", 4: "critical"}


def parse_vm_stat_compressed(text: str) -> int | None:
    """Bytes held by the compressor, from `vm_stat` output (page size is in the header)."""
    size = re.search(r"page size of (\d+) bytes", text)
    pages = re.search(r"Pages occupied by compressor:\s+(\d+)", text)
    if not size or not pages:
        return None
    return int(pages.group(1)) * int(size.group(1))


def parse_swap_used(text: str) -> int | None:
    """Bytes in use, from `sysctl -n vm.swapusage` ("... used = 1024.50M ...")."""
    m = re.search(r"used\s*=\s*([\d.]+)\s*([KMGT])", text)
    if not m:
        return None
    return int(float(m.group(1)) * _UNITS[m.group(2)])


def parse_pressure(text: str) -> str | None:
    """Level name from `kern.memorystatus_vm_pressure_level` (1 normal, 2 warning, 4 critical)."""
    try:
        return _PRESSURE_LEVELS.get(int(text.strip()))
    except ValueError:
        return None


def parse_int(text: str) -> int | None:
    try:
        return int(text.strip())
    except ValueError:
        return None


def parse_boot_session(text: str) -> str | None:
    """Boot identity from `sysctl -n kern.bootsessionuuid` (changes on every boot, never on a clock change)."""
    value = text.strip()
    return value or None


def parse_boottime_sec(text: str) -> float | None:
    """Epoch seconds from `sysctl -n kern.boottime` (`{ sec = 1797940499, usec = 70068 } ...`)."""
    m = re.search(r"\bsec\s*=\s*(\d+)(?:\s*,\s*usec\s*=\s*(\d+))?", text)
    if not m:
        return None
    sec = int(m.group(1))
    usec = int(m.group(2)) if m.group(2) is not None else 0
    return sec + usec / 1_000_000


def parse_ps_table(text: str) -> list[tuple[int, int, int, int]]:
    """`(pid, ppid, pgid, rss_bytes)` rows from `ps -A -o pid=,ppid=,pgid=,rss=` (rss is in KiB there)."""
    rows: list[tuple[int, int, int, int]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        try:
            pid, ppid, pgid, rss = (int(p) for p in parts)
        except ValueError:
            continue
        rows.append((pid, ppid, pgid, rss * 1024))
    return rows


def sum_process_trees(table: list[tuple[int, int, int, int]], pids: list[int]) -> dict[int, int]:
    """Resident bytes per requested pid: the process, its descendants and its process group (once each)."""
    children: dict[int, list[int]] = {}
    rss = {pid: size for pid, _ppid, _pgid, size in table}
    for pid, ppid, _pgid, _size in table:
        children.setdefault(ppid, []).append(pid)
    out: dict[int, int] = {}
    for root in pids:
        if root not in rss:
            continue
        seen = {root}
        stack = [root]
        while stack:
            for child in children.get(stack.pop(), []):
                if child not in seen:
                    seen.add(child)
                    stack.append(child)
        seen |= {pid for pid, _ppid, pgid, _size in table if pgid == root}
        out[root] = sum(rss[p] for p in seen)
    return out


def process_rss(pids: list[int]) -> dict[int, int]:
    """Resident memory in bytes of each pid's process tree and group; pids that cannot be read are left out."""
    if not pids:
        return {}
    table = _sub(parse_ps_table, "/bin/ps", "-A", "-o", "pid=,ppid=,pgid=,rss=")
    return sum_process_trees(table, [int(p) for p in pids]) if table else {}


def _run(*argv: str) -> str | None:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _sub(parser, *argv: str) -> Any:
    out = _run(*argv)
    if out is None:
        return None
    try:
        return parser(out)
    except Exception:
        return None


def _disk(path: Path) -> tuple[int | None, int | None]:
    # Walk up to an existing directory: the volume is the same as the state root's.
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        st = os.statvfs(probe)
    except OSError:
        return None, None
    return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


def _load_1m() -> float | None:
    try:
        return float(os.getloadavg()[0])
    except (OSError, AttributeError, IndexError):
        return None


def _cpu_count() -> int | None:
    count = os.cpu_count()
    if isinstance(count, int) and count > 0:
        return count
    count = _sub(parse_int, SYSCTL, "-n", "hw.ncpu")
    return count if isinstance(count, int) and count > 0 else None


def _uptime_seconds() -> float | None:
    boot_sec = _sub(parse_boottime_sec, SYSCTL, "-n", "kern.boottime")
    if boot_sec is None:
        return None
    return max(0.0, time.time() - boot_sec)


def read(state_root: str | Path | None = None) -> dict[str, Any]:
    root = Path(state_root) if state_root else Path(os.environ.get("LOOME_STATE_ROOT") or Path.home())
    free, total = _disk(root)
    return {
        "disk_free": free,
        "disk_total": total,
        "compressed": _sub(parse_vm_stat_compressed, VM_STAT),
        "ram": _sub(parse_int, SYSCTL, "-n", "hw.memsize"),
        "swap_used": _sub(parse_swap_used, SYSCTL, "-n", "vm.swapusage"),
        "pressure": _sub(parse_pressure, SYSCTL, "-n", "kern.memorystatus_vm_pressure_level"),
        "load_1m": _load_1m(),
        "cpu_count": _cpu_count(),
        "uptime_s": _uptime_seconds(),
    }


def boot_time() -> str | None:
    """Boot identity (`kern.bootsessionuuid`) as an opaque string, so core can tell that the machine rebooted (liveness)."""
    return _sub(parse_boot_session, "sysctl", "-n", "kern.bootsessionuuid")
