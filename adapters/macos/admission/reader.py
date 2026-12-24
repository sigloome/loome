"""macOS admission reader: system readings for core/workflow/admission.py.

Standard library only. Each sub-read that fails yields None for its key, never an
exception, so the core decides (a missing signal simply does not fire).
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

VM_STAT = "/usr/bin/vm_stat"
SYSCTL = "/usr/sbin/sysctl"
PS = "/bin/ps"
_UNITS = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
_PRESSURE_LEVELS = {1: "normal", 2: "warning", 4: "critical"}

# Mach host_processor_info constants.
_PROCESSOR_CPU_LOAD_INFO = 2
_CPU_STATE_USER = 0
_CPU_STATE_SYSTEM = 1
_CPU_STATE_IDLE = 2
_CPU_STATE_NICE = 3
_CPU_STATE_MAX = 4

_COLD_START_SAMPLE_S = 0.1
_MACMON_TIMEOUT_S = 2.0
_MACMON_INTERVAL_MS = 200
_MACMON_ENV = "LOOME_MACMON_BIN"
_NO_MACMON_ENV = "LOOME_NO_MACMON"

_last_cpu_ticks: tuple[int, int, int, int] | None = None
_libc: Any = None
_libc_checked = False


def _load_libc() -> Any:
    """Load libSystem lazily on Darwin with Mach CPU-load signatures configured."""
    global _libc, _libc_checked
    if _libc_checked:
        return _libc
    _libc_checked = True
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        lib.mach_host_self.argtypes = []
        lib.mach_host_self.restype = ctypes.c_uint32
        lib.host_processor_info.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_int32)),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        lib.host_processor_info.restype = ctypes.c_int
        lib.vm_deallocate.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t]
        lib.vm_deallocate.restype = ctypes.c_int
        lib.mach_port_deallocate.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        lib.mach_port_deallocate.restype = ctypes.c_int
        _libc = lib
    except (OSError, AttributeError):
        _libc = None
    return _libc


def read_mach_cpu_ticks() -> tuple[int, int, int, int] | None:
    """Read cumulative Mach CPU ticks `(user, system, idle, nice)` across all logical CPUs."""
    lib = _load_libc()
    if lib is None:
        return None
    try:
        task_self = ctypes.c_uint32.in_dll(lib, "mach_task_self_").value
        host = lib.mach_host_self()
        if not host:
            return None
        ncpu = ctypes.c_uint32(0)
        info = ctypes.POINTER(ctypes.c_int32)()
        count = ctypes.c_uint32(0)
        try:
            kr = lib.host_processor_info(
                host,
                _PROCESSOR_CPU_LOAD_INFO,
                ctypes.byref(ncpu),
                ctypes.byref(info),
                ctypes.byref(count),
            )
            if kr != 0 or not info:
                return None
            try:
                stride = _CPU_STATE_MAX
                needed = ncpu.value * stride
                if ncpu.value == 0 or count.value < needed:
                    return None
                user = sys_t = idle = nice = 0
                for idx in range(ncpu.value):
                    base = idx * stride
                    user += int(info[base + _CPU_STATE_USER]) & 0xFFFFFFFF
                    sys_t += int(info[base + _CPU_STATE_SYSTEM]) & 0xFFFFFFFF
                    idle += int(info[base + _CPU_STATE_IDLE]) & 0xFFFFFFFF
                    nice += int(info[base + _CPU_STATE_NICE]) & 0xFFFFFFFF
                return (user, sys_t, idle, nice)
            finally:
                lib.vm_deallocate(
                    task_self,
                    ctypes.cast(info, ctypes.c_void_p),
                    count.value * ctypes.sizeof(ctypes.c_int32),
                )
        finally:
            lib.mach_port_deallocate(task_self, host)
    except Exception:
        return None


def cpu_pct_from_ticks(
    prev: tuple[int, int, int, int] | list[int] | None,
    curr: tuple[int, int, int, int] | list[int] | None,
) -> float | None:
    """Compute busy CPU% in [0, 100] from two cumulative `(user, system, idle, nice)` tick tuples."""
    if not prev or not curr or len(prev) != 4 or len(curr) != 4:
        return None
    try:
        deltas = [int(c) - int(p) for p, c in zip(prev, curr)]
    except (TypeError, ValueError):
        return None
    if any(d < 0 for d in deltas):
        return None
    total = sum(deltas)
    if total <= 0:
        return None
    busy = deltas[0] + deltas[1] + deltas[3]
    pct = 100.0 * busy / total
    return round(max(0.0, min(100.0, pct)), 2)


def _ratio_to_pct(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0:
        return None
    return round(min(100.0, num * 100.0), 2)


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num):
        return None
    return round(num, 2)


def parse_macmon_json(text: str) -> dict[str, float]:
    """Parse one `macmon pipe` JSON sample into optional enrichment keys.

    `macmon` reports CPU ratios in `[0.0, 1.0]`, temperature under `temp.cpu_temp_avg`,
    and power in watts under `chip_power` (falling back to `all_power` / `cpu_power`).
    """
    raw: dict[str, Any] | None = None
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            raw = obj
            break
    if raw is None:
        return {}
    out: dict[str, float] = {}
    cpu_pct = _ratio_to_pct(raw.get("cpu_usage_pct"))
    if cpu_pct is not None:
        out["cpu_pct"] = cpu_pct

    p_ratio: Any = None
    p_usage = raw.get("pcpu_usage")
    if isinstance(p_usage, list) and len(p_usage) >= 2:
        p_ratio = p_usage[1]
    elif raw.get("pcpu_scaled_ratio") is not None:
        p_ratio = raw.get("pcpu_scaled_ratio")
    p_pct = _ratio_to_pct(p_ratio)
    if p_pct is not None:
        out["p_core_pct"] = p_pct

    e_ratio: Any = None
    e_usage = raw.get("ecpu_usage")
    if isinstance(e_usage, list) and len(e_usage) >= 2:
        e_ratio = e_usage[1]
    elif raw.get("ecpu_scaled_ratio") is not None:
        e_ratio = raw.get("ecpu_scaled_ratio")
    e_pct = _ratio_to_pct(e_ratio)
    if e_pct is not None:
        out["e_core_pct"] = e_pct

    temp = raw.get("temp")
    if isinstance(temp, dict):
        soc_temp = _finite_float(temp.get("cpu_temp_avg"))
        if soc_temp is not None:
            out["soc_temp_c"] = soc_temp

    for key in ("chip_power", "all_power", "cpu_power"):
        watts = _finite_float(raw.get(key))
        if watts is not None:
            out["package_watts"] = watts
            break
    return out


def _macmon_bin() -> str | None:
    if os.environ.get(_NO_MACMON_ENV) == "1":
        return None
    override = os.environ.get(_MACMON_ENV)
    if override:
        return override
    found = shutil.which("macmon")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/macmon", "/usr/local/bin/macmon"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _read_macmon() -> dict[str, float]:
    binary = _macmon_bin()
    if not binary:
        return {}
    out = _run_bounded((binary, "pipe", "-s", "1", "-i", str(_MACMON_INTERVAL_MS)), _MACMON_TIMEOUT_S)
    if not out:
        return {}
    try:
        return parse_macmon_json(out)
    except Exception:
        return {}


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


def _safe_proc_name(raw: str) -> str:
    """Return a basename-only process label stripped of paths, URL queries, and control chars."""
    text = raw.split("?", 1)[0].strip()
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    text = "".join(ch for ch in text if 32 <= ord(ch) < 127).strip()
    return (text or "unknown")[:48]


_LOOME_MARKERS = ("/.loome/", "/loome/", "loome-wt-", "/autopilot/worktrees/")


def classify_process(name: str, args: str | None = None) -> str:
    """Structurally classify a process by script/path identity without free-text wordlists."""
    haystack = (args if args is not None else name).lower()
    in_loome = any(marker in haystack for marker in _LOOME_MARKERS)
    if "self_apply" in haystack or "self-apply" in haystack or "loome-self-apply" in haystack:
        return "loome_self_apply"
    if "dev/run_tests.py" in haystack or "dev/check.sh" in haystack or (in_loome and "unittest" in haystack):
        return "loome_test"
    if in_loome or "delivery.py" in haystack or "autopilot.py" in haystack:
        return "loome_run"
    return "external"


def parse_top_processes(
    text: str,
    *,
    limit: int = 5,
    argv_by_pid: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    """Parse `ps -Aceo pid=,ppid=,pcpu=,rss=,comm=` rows and return top `limit` entries."""
    if limit <= 0:
        return []
    entries: list[dict[str, Any]] = []
    for line in text.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            cpu_pct = float(parts[2])
            rss_kib = int(parts[3])
        except ValueError:
            continue
        if not math.isfinite(cpu_pct):
            continue
        raw_comm = parts[4]
        name = _safe_proc_name(raw_comm)
        args = argv_by_pid.get(pid) if argv_by_pid else None
        cls = classify_process(raw_comm, args)
        entries.append({
            "pid": pid,
            "ppid": ppid,
            "cpu_pct": round(max(0.0, cpu_pct), 1),
            "rss_mib": round(max(0, rss_kib) / 1024.0, 1),
            "name": name,
            "class": cls,
        })
    entries.sort(key=lambda item: (item["cpu_pct"], item["rss_mib"]), reverse=True)
    return entries[:limit]


def _parse_pid_args(text: str) -> dict[int, str]:
    out: dict[int, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        try:
            out[int(parts[0])] = parts[1]
        except ValueError:
            continue
    return out


def top_processes(limit: int = 5) -> list[dict[str, Any]]:
    """Return top `limit` processes by CPU/RSS with safe names and structural classification."""
    if limit <= 0:
        return []
    out = _run(PS, "-Aceo", "pid=,ppid=,pcpu=,rss=,comm=")
    if not out:
        return []
    prelim = parse_top_processes(out, limit=limit)
    if not prelim:
        return []
    pid_arg = ",".join(str(p["pid"]) for p in prelim)
    argv_raw = _run_bounded((PS, "-p", pid_arg, "-o", "pid=,args="), 2.0)
    argv_map = _parse_pid_args(argv_raw) if argv_raw else None
    if argv_map:
        return parse_top_processes(out, limit=limit, argv_by_pid=argv_map)
    return prelim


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
    table = _sub(parse_ps_table, PS, "-A", "-o", "pid=,ppid=,pgid=,rss=")
    return sum_process_trees(table, [int(p) for p in pids]) if table else {}


def _run_bounded(argv: tuple[str, ...], timeout: float) -> str | None:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _run(*argv: str) -> str | None:
    return _run_bounded(argv, 5.0)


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
    global _last_cpu_ticks
    root = Path(state_root) if state_root else Path(os.environ.get("LOOME_STATE_ROOT") or Path.home())
    free, total = _disk(root)

    prev_ticks = _last_cpu_ticks
    t1 = read_mach_cpu_ticks()
    macmon = _read_macmon()

    t2 = t1
    if t1 is not None and prev_ticks is None:
        # On a cold call, either macmon already elapsed ~200ms or we sleep briefly for a delta.
        if not macmon:
            time.sleep(_COLD_START_SAMPLE_S)
        t2 = read_mach_cpu_ticks() or t1
        cpu_pct = cpu_pct_from_ticks(t1, t2)
    else:
        cpu_pct = cpu_pct_from_ticks(prev_ticks, t1)

    if t2 is not None:
        _last_cpu_ticks = t2
    if cpu_pct is None and "cpu_pct" in macmon:
        cpu_pct = macmon["cpu_pct"]

    result: dict[str, Any] = {
        "disk_free": free,
        "disk_total": total,
        "compressed": _sub(parse_vm_stat_compressed, VM_STAT),
        "ram": _sub(parse_int, SYSCTL, "-n", "hw.memsize"),
        "swap_used": _sub(parse_swap_used, SYSCTL, "-n", "vm.swapusage"),
        "pressure": _sub(parse_pressure, SYSCTL, "-n", "kern.memorystatus_vm_pressure_level"),
        "load_1m": _load_1m(),
        "cpu_count": _cpu_count(),
        "uptime_s": _uptime_seconds(),
        "cpu_ticks": list(t2) if t2 is not None else None,
        "cpu_pct": cpu_pct,
        "p_core_count": _sub(parse_int, SYSCTL, "-n", "hw.perflevel0.logicalcpu"),
        "e_core_count": _sub(parse_int, SYSCTL, "-n", "hw.perflevel1.logicalcpu"),
        "thermal_level": _sub(parse_int, SYSCTL, "-n", "machdep.xcpm.cpu_thermal_level"),
    }
    for key in ("p_core_pct", "e_core_pct", "soc_temp_c", "package_watts"):
        if key in macmon:
            result[key] = macmon[key]
    return result


def boot_time() -> str | None:
    """Boot identity (`kern.bootsessionuuid`) as an opaque string, so core can tell that the machine rebooted (liveness)."""
    return _sub(parse_boot_session, "sysctl", "-n", "kern.bootsessionuuid")
