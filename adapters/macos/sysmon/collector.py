"""macOS system resource monitoring plugin (standard library only, zero daemon).

Implements the host-side resource collector described in WI-e63a4c6c and the manifest layout in
docs/design/plugin-contract.md. Reuses `adapters/macos/admission/reader.py` for shared macOS
readings, stores bounded rolling samples in `<state-root>/telemetry/sysmon-samples.jsonl`,
attributes processes to loome run trees / agent hosts / external interferers (e.g. `mds_stores`),
and emits cooldown-gated diagnostic signals for sustained anomalies.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import importlib.util
import inspect
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping

SAMPLES_NAME = "sysmon-samples.jsonl"
SIGNAL_STATE_NAME = "sysmon-signal-state.json"
TOP = "/usr/bin/top"
IOREG = "/usr/sbin/ioreg"
PS = "/bin/ps"
_BYTE_UNITS = {"B": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
_PLUGIN_DIR = Path(__file__).resolve().parent
_SCHEMA_PATH = _PLUGIN_DIR / "config.schema.json"
_ADMISSION_READER_PATH = _PLUGIN_DIR.parent / "admission" / "reader.py"
_CACHED_READER: Any = None

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "min_interval_s": 30,
    "max_samples": 288,
    "retention_hours": 48,
    "top_external_n": 5,
    "agent_host_names": ["claude", "codex", "antigravity", "agy", "gemini"],
    "external_interferer_names": [
        "fseventsd",
        "mds_stores",
        "mdworker",
        "mdworker_shared",
        "WindowServer",
        "kernel_task",
        "coreaudiod",
    ],
    "thresholds": {
        "memory_used_pct": 85.0,
        "compressed_pct_of_ram": 40.0,
        "disk_write_mb_s": 50.0,
        "min_consecutive_samples": 3,
        "signal_cooldown_s": 1800,
    },
}


def _utc_iso(ts_s: float) -> str:
    return dt.datetime.fromtimestamp(ts_s, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_size_token(num: str, unit: str) -> int:
    mult = _BYTE_UNITS.get(unit.upper()[:1], 1)
    return int(float(num) * mult)


def _schema_defaults(schema: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    props = schema.get("properties")
    if not isinstance(props, Mapping):
        return out
    for key, sub in props.items():
        if not isinstance(sub, Mapping):
            continue
        if "default" in sub:
            val = sub["default"]
            out[key] = list(val) if isinstance(val, list) else (dict(val) if isinstance(val, dict) else val)
        elif isinstance(sub.get("properties"), Mapping):
            nested = _schema_defaults(sub)
            if nested:
                out[key] = nested
    return out


def load_config(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Load default config from config.schema.json and apply optional shallow/threshold overrides."""
    base: dict[str, Any] = {
        **DEFAULT_CONFIG,
        "agent_host_names": list(DEFAULT_CONFIG["agent_host_names"]),
        "external_interferer_names": list(DEFAULT_CONFIG["external_interferer_names"]),
        "thresholds": dict(DEFAULT_CONFIG["thresholds"]),
    }
    try:
        schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
        if isinstance(schema, dict):
            defaults = _schema_defaults(schema)
            for k, v in defaults.items():
                if k == "thresholds" and isinstance(v, dict):
                    base["thresholds"].update(v)
                else:
                    base[k] = v
    except (OSError, ValueError):
        pass
    if isinstance(overrides, Mapping):
        for k, v in overrides.items():
            if k == "thresholds" and isinstance(v, Mapping):
                base["thresholds"].update(v)
            elif k in base:
                base[k] = list(v) if isinstance(v, list) else v
    return base


def _load_admission_reader() -> Any:
    global _CACHED_READER
    if _CACHED_READER is not None:
        return _CACHED_READER
    if not _ADMISSION_READER_PATH.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_loome_macos_admission_reader_shared", _ADMISSION_READER_PATH)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    prev_bc = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        spec.loader.exec_module(mod)
    except Exception:  # noqa: BLE001 - degrade gracefully if admission reader fails
        return None
    finally:
        sys.dont_write_bytecode = prev_bc
    _CACHED_READER = mod
    return mod


def _default_run(*argv: str) -> str | None:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


# --- pure parsers -----------------------------------------------------------------

def parse_top_summary(text: str) -> dict[str, Any]:
    """Parse load average, CPU percentages, and PhysMem summary from `top -l 1 -n 0 -s 0`."""
    out: dict[str, Any] = {}
    m_load = re.search(r"Load Avg:\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)", text)
    if m_load:
        out["load_1m"] = float(m_load.group(1))
        out["load_5m"] = float(m_load.group(2))
        out["load_15m"] = float(m_load.group(3))
    m_cpu = re.search(
        r"CPU usage:\s*([\d.]+)%\s*user\s*,\s*([\d.]+)%\s*sys\s*,\s*([\d.]+)%\s*idle",
        text,
    )
    if m_cpu:
        out["cpu_user_pct"] = round(float(m_cpu.group(1)), 2)
        out["cpu_sys_pct"] = round(float(m_cpu.group(2)), 2)
        out["cpu_idle_pct"] = round(float(m_cpu.group(3)), 2)
    m_mem = re.search(
        r"PhysMem:\s*([\d.]+)([BKMGT]?)\s*used\s*\(([^)]*)\)\s*,\s*([\d.]+)([BKMGT]?)\s*unused",
        text,
    )
    if m_mem:
        out["ram_used_bytes"] = _parse_size_token(m_mem.group(1), m_mem.group(2) or "B")
        out["ram_unused_bytes"] = _parse_size_token(m_mem.group(4), m_mem.group(5) or "B")
        detail = m_mem.group(3)
        m_comp = re.search(r"([\d.]+)([BKMGT]?)\s*compressor", detail)
        if m_comp:
            out["compressed_bytes"] = _parse_size_token(m_comp.group(1), m_comp.group(2) or "B")
    return out


def parse_ioreg_disk_io(text: str) -> tuple[int | None, int | None]:
    """Sum exact cumulative read/write bytes from `ioreg -c IOBlockStorageDriver -r -w 0`."""
    reads = [int(m.group(1)) for m in re.finditer(r'"Bytes \(Read\)"\s*=\s*(\d+)', text)]
    writes = [int(m.group(1)) for m in re.finditer(r'"Bytes \(Write\)"\s*=\s*(\d+)', text)]
    if not reads and not writes:
        return None, None
    return sum(reads), sum(writes)


def parse_ps_processes(text: str) -> list[dict[str, Any]]:
    """Parse `ps -A -o pid=,ppid=,pgid=,pcpu=,rss=,comm=` rows into process dicts."""
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        parts = line.strip().split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid = int(parts[2])
            cpu_pct = float(parts[3])
            rss_bytes = int(parts[4]) * 1024
        except ValueError:
            continue
        if not math.isfinite(cpu_pct):
            continue
        comm = parts[5].strip()
        name = Path(comm).name if comm else ""
        rows.append({
            "pid": pid,
            "ppid": ppid,
            "pgid": pgid,
            "cpu_pct": round(cpu_pct, 2),
            "rss_bytes": rss_bytes,
            "name": name,
            "comm": comm,
        })
    return rows


# --- attribution ------------------------------------------------------------------

def _norm_names(names: list[str] | tuple[str, ...] | set[str] | None) -> set[str]:
    return {str(n).strip().lower() for n in (names or ()) if str(n).strip()}


def attribute_processes(
    table: list[dict[str, Any]],
    active_runs: list[dict[str, Any]] | None = None,
    *,
    agent_host_names: list[str] | None = None,
    external_interferer_names: list[str] | None = None,
    top_external_n: int = 5,
) -> dict[str, Any]:
    """Split a `ps` snapshot into loome run trees, agent hosts, external interferers, and orphans.

    Each PID is attributed at most once: active loome run trees (descendants + process group)
    take precedence over agent hosts and external interferers.
    """
    by_pid: dict[int, dict[str, Any]] = {}
    children: dict[int, list[int]] = {}
    by_pgid: dict[int, list[int]] = {}
    for row in table:
        pid = int(row["pid"])
        by_pid[pid] = row
        children.setdefault(int(row["ppid"]), []).append(pid)
        by_pgid.setdefault(int(row["pgid"]), []).append(pid)

    claimed: set[int] = set()
    loome_runs_out: list[dict[str, Any]] = []
    loome_rss = 0
    loome_cpu = 0.0
    loome_procs = 0

    for run in (active_runs or []):
        if not isinstance(run, Mapping):
            continue
        raw_pid = run.get("pid")
        if isinstance(raw_pid, bool) or not isinstance(raw_pid, (int, float)):
            continue
        root = int(raw_pid)
        if root <= 0 or root not in by_pid:
            continue
        seen: set[int] = set()
        stack = [root]
        while stack:
            cur = stack.pop()
            if cur in seen or cur not in by_pid:
                continue
            seen.add(cur)
            for child in children.get(cur, ()):
                if child not in seen:
                    stack.append(child)
        for member in by_pgid.get(root, ()):
            seen.add(member)
        new_pids = seen - claimed
        claimed |= new_pids
        rss = sum(int(by_pid[p]["rss_bytes"]) for p in new_pids)
        cpu = round(sum(float(by_pid[p]["cpu_pct"]) for p in new_pids), 2)
        loome_rss += rss
        loome_cpu = round(loome_cpu + cpu, 2)
        loome_procs += len(new_pids)
        loome_runs_out.append({
            "run_id": str(run.get("run_id") or ""),
            "work_item_ref": run.get("work_item_ref"),
            "kind": str(run.get("kind") or ""),
            "host": run.get("host"),
            "pid": root,
            "rss_bytes": rss,
            "cpu_pct": cpu,
            "process_count": len(new_pids),
        })

    loome_runs_out.sort(key=lambda r: (-int(r["rss_bytes"]), -float(r["cpu_pct"]), r["run_id"]))

    agent_set = _norm_names(agent_host_names)
    interferer_set = _norm_names(external_interferer_names)

    agent_buckets: dict[str, dict[str, Any]] = {}
    ext_buckets: dict[str, dict[str, Any]] = {}
    other_rss = 0
    other_cpu = 0.0
    other_procs = 0
    orphans: list[dict[str, Any]] = []

    for row in table:
        pid = int(row["pid"])
        if pid in claimed:
            continue
        name = str(row.get("name") or "")
        low = name.lower()
        rss = int(row.get("rss_bytes") or 0)
        cpu = float(row.get("cpu_pct") or 0.0)
        ppid = int(row.get("ppid") or 0)
        if low in agent_set:
            b = agent_buckets.setdefault(name, {"name": name, "rss_bytes": 0, "cpu_pct": 0.0, "process_count": 0})
            b["rss_bytes"] += rss
            b["cpu_pct"] = round(b["cpu_pct"] + cpu, 2)
            b["process_count"] += 1
            # CLI/worker agent binary reparented to init/launchd and not owned by any active RunStore run.
            # Interactive macOS GUI app bundles (.app/Contents/) normally run directly under launchd (ppid=1).
            comm = str(row.get("comm") or "")
            if ppid == 1 and ".app/Contents/" not in comm:
                orphans.append({
                    "pid": pid,
                    "name": name,
                    "rss_bytes": rss,
                    "cpu_pct": cpu,
                })
        elif low in interferer_set:
            b = ext_buckets.setdefault(name, {"name": name, "rss_bytes": 0, "cpu_pct": 0.0, "process_count": 0})
            b["rss_bytes"] += rss
            b["cpu_pct"] = round(b["cpu_pct"] + cpu, 2)
            b["process_count"] += 1
        else:
            b = ext_buckets.setdefault(name or f"pid:{pid}", {"name": name or f"pid:{pid}", "rss_bytes": 0, "cpu_pct": 0.0, "process_count": 0})
            b["rss_bytes"] += rss
            b["cpu_pct"] = round(b["cpu_pct"] + cpu, 2)
            b["process_count"] += 1

    agent_list = sorted(agent_buckets.values(), key=lambda x: (-x["rss_bytes"], -x["cpu_pct"], x["name"]))
    ext_all = sorted(ext_buckets.values(), key=lambda x: (
        0 if str(x["name"]).lower() in interferer_set else 1,
        -x["rss_bytes"],
        -x["cpu_pct"],
        x["name"],
    ))
    ext_explicit = [x for x in ext_all if str(x["name"]).lower() in interferer_set]
    ext_other_sorted = sorted(
        [x for x in ext_all if str(x["name"]).lower() not in interferer_set],
        key=lambda x: (-x["rss_bytes"], -x["cpu_pct"], x["name"]),
    )
    limit_n = max(1, int(top_external_n))
    keep_other = ext_other_sorted[:max(0, limit_n - len(ext_explicit))] if len(ext_explicit) < limit_n else []
    ext_top = sorted(ext_explicit + keep_other, key=lambda x: (-x["rss_bytes"], -x["cpu_pct"], x["name"]))
    kept_names = {x["name"] for x in ext_top}
    for x in ext_all:
        if x["name"] not in kept_names:
            other_rss += int(x["rss_bytes"])
            other_cpu = round(other_cpu + float(x["cpu_pct"]), 2)
            other_procs += int(x["process_count"])

    orphans.sort(key=lambda x: (-x["rss_bytes"], -x["cpu_pct"], x["pid"]))

    return {
        "loome_runs": {
            "total_rss_bytes": loome_rss,
            "total_cpu_pct": loome_cpu,
            "process_count": loome_procs,
            "runs": loome_runs_out,
        },
        "agent_hosts": {
            "total_rss_bytes": sum(int(x["rss_bytes"]) for x in agent_list),
            "total_cpu_pct": round(sum(float(x["cpu_pct"]) for x in agent_list), 2),
            "process_count": sum(int(x["process_count"]) for x in agent_list),
            "items": agent_list,
        },
        "external_interferers": {
            "total_rss_bytes": sum(int(x["rss_bytes"]) for x in ext_top),
            "total_cpu_pct": round(sum(float(x["cpu_pct"]) for x in ext_top), 2),
            "process_count": sum(int(x["process_count"]) for x in ext_top),
            "items": ext_top,
        },
        "other": {
            "total_rss_bytes": other_rss,
            "total_cpu_pct": other_cpu,
            "process_count": other_procs,
        },
        "orphans": orphans,
    }


# --- local rolling storage --------------------------------------------------------

def samples_path(state_root: Path | str) -> Path:
    return Path(state_root) / "telemetry" / SAMPLES_NAME


def signal_state_path(state_root: Path | str) -> Path:
    return Path(state_root) / "telemetry" / SIGNAL_STATE_NAME


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _has_symlink_rel(path: Path, root: Path | None = None) -> bool:
    """Return True if `path` or any parent strictly beneath `root` (or `path.parent` if no root) is a symlink."""
    if path.is_symlink():
        return True
    if root is None:
        return path.parent.is_symlink()
    cur = path.parent
    while cur != root and cur.parent != cur:
        if cur.is_symlink():
            return True
        cur = cur.parent
    return False


@contextmanager
def _sysmon_lock(state_root: Path):
    """Serialize read-modify-write across concurrent autopilot/metrics/workbench callers."""
    sr = Path(state_root)
    tel_dir = sr / "telemetry"
    lock_path = tel_dir / ".sysmon.lock"
    if _has_symlink_rel(lock_path, sr):
        raise ValueError(f"refusing symlink path: {lock_path}")
    existed = tel_dir.exists()
    tel_dir.mkdir(parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(tel_dir, 0o700)
        except OSError:
            pass
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_write_private(path: Path, text: str, *, root: Path | None = None) -> None:
    if _has_symlink_rel(path, root):
        raise ValueError(f"refusing symlink path: {path}")
    existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_history(
    state_root: Path | str,
    *,
    limit: int | None = None,
    max_age_s: float | None = None,
    now_s: float | None = None,
) -> list[dict[str, Any]]:
    """Read rolling sysmon samples safely (refuses symlinks, skips malformed lines)."""
    sr = Path(state_root)
    path = samples_path(sr)
    if _has_symlink_rel(path, sr) or not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    cutoff = (float(time.time() if now_s is None else now_s) - float(max_age_s)) if max_age_s is not None else None
    out: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        t = rec.get("ts")
        if isinstance(t, bool) or not isinstance(t, (int, float)):
            continue
        if cutoff is not None and float(t) < cutoff:
            continue
        out.append(rec)
    if limit is not None and limit > 0 and len(out) > limit:
        out = out[-limit:]
    return out


def _save_history(path: Path, samples: list[dict[str, Any]], *, root: Path | None = None) -> None:
    payload = "".join(json.dumps(s, ensure_ascii=False, separators=(",", ":")) + "\n" for s in samples)
    _atomic_write_private(path, payload, root=root)


# --- disk rate & anomaly evaluation -----------------------------------------------

def compute_io_rates(
    prev: dict[str, Any] | None,
    *,
    ts: float,
    disk_read_bytes: int | None,
    disk_write_bytes: int | None,
    boot_session: str | None = None,
) -> tuple[float | None, float | None]:
    """Compute disk read/write delta bytes/sec against previous sample (None on reset/first)."""
    if not isinstance(prev, dict):
        return None, None
    prev_boot = (prev.get("host") or {}).get("boot_session")
    if boot_session and prev_boot and boot_session != prev_boot:
        return None, None
    prev_ts = prev.get("ts")
    if not _is_num(prev_ts) or not _is_num(ts):
        return None, None
    dt_s = float(ts) - float(prev_ts)
    if dt_s <= 0:
        return None, None
    prev_host = prev.get("host") or {}
    pr = prev_host.get("disk_read_bytes")
    pw = prev_host.get("disk_write_bytes")
    read_bps: float | None = None
    write_bps: float | None = None
    if _is_int(disk_read_bytes) and _is_int(pr) and disk_read_bytes >= pr:
        read_bps = round((disk_read_bytes - pr) / dt_s, 1)
    if _is_int(disk_write_bytes) and _is_int(pw) and disk_write_bytes >= pw:
        write_bps = round((disk_write_bytes - pw) / dt_s, 1)
    return read_bps, write_bps


def _top_actor_from_sample(sample: dict[str, Any]) -> str:
    attr = sample.get("attribution") or {}
    candidates: list[tuple[int, str]] = []
    for run in (attr.get("loome_runs") or {}).get("runs") or []:
        label = run.get("work_item_ref") or run.get("run_id") or f"pid:{run.get('pid')}"
        candidates.append((int(run.get("rss_bytes") or 0), f"run:{label}"))
    for ag in (attr.get("agent_hosts") or {}).get("items") or []:
        candidates.append((int(ag.get("rss_bytes") or 0), f"agent:{ag.get('name')}"))
    for ext in (attr.get("external_interferers") or {}).get("items") or []:
        candidates.append((int(ext.get("rss_bytes") or 0), f"external:{ext.get('name')}"))
    if not candidates:
        return "unknown"
    candidates.sort(key=lambda x: -x[0])
    return candidates[0][1]


def _trailing_streak(samples: list[dict[str, Any]], predicate: Callable[[dict[str, Any]], bool]) -> int:
    streak = 0
    for s in reversed(samples):
        if predicate(s):
            streak += 1
        else:
            break
    return streak


def _fingerprint(code: str, actor: str) -> str:
    raw = f"sysmon:{code}:{actor}".encode("utf-8")
    return "sysmon-" + hashlib.sha256(raw).hexdigest()[:12]


def evaluate_anomalies(
    history: list[dict[str, Any]],
    cfg: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Detect sustained anomalies over trailing consecutive samples."""
    if not history:
        return []
    eff = load_config(cfg)
    th = eff.get("thresholds") or {}
    need = max(1, int(th.get("min_consecutive_samples", 3)))
    mem_pct_limit = float(th.get("memory_used_pct", 85.0))
    comp_pct_limit = float(th.get("compressed_pct_of_ram", 40.0))
    write_bps_limit = float(th.get("disk_write_mb_s", 50.0)) * 1024 * 1024
    latest = history[-1]
    actor = _top_actor_from_sample(latest)
    anomalies: list[dict[str, Any]] = []

    def _is_high_mem(s: dict[str, Any]) -> bool:
        h = s.get("host") or {}
        if h.get("pressure") == "critical":
            return True
        ram = h.get("ram_total_bytes")
        used = h.get("ram_used_bytes")
        comp = h.get("compressed_bytes")
        if _is_num(ram) and ram > 0:
            if _is_num(used) and (used / ram) * 100.0 >= mem_pct_limit:
                return True
            if _is_num(comp) and (comp / ram) * 100.0 >= comp_pct_limit:
                return True
        return False

    mem_streak = _trailing_streak(history, _is_high_mem)
    if mem_streak >= need:
        h = latest.get("host") or {}
        ram = h.get("ram_total_bytes") or 0
        used_pct = round((h.get("ram_used_bytes") or 0) / ram * 100.0, 1) if ram else None
        comp_pct = round((h.get("compressed_bytes") or 0) / ram * 100.0, 1) if ram else None
        sev = "critical" if h.get("pressure") == "critical" else "warning"
        anomalies.append({
            "code": "high_memory",
            "severity": sev,
            "consecutive": mem_streak,
            "top_actor": actor,
            "fingerprint": _fingerprint("high_memory", actor),
            "summary": f"Sustained high memory for {mem_streak} samples (used={used_pct}%, compressed={comp_pct}%, pressure={h.get('pressure')}, top={actor})",
            "metrics": {"ram_used_pct": used_pct, "compressed_pct": comp_pct, "pressure": h.get("pressure")},
        })

    def _is_write_amp(s: dict[str, Any]) -> bool:
        bps = (s.get("host") or {}).get("disk_write_bps")
        return _is_num(bps) and float(bps) >= write_bps_limit

    write_streak = _trailing_streak(history, _is_write_amp)
    if write_streak >= need:
        bps = float((latest.get("host") or {}).get("disk_write_bps") or 0.0)
        mb_s = round(bps / (1024 * 1024), 2)
        anomalies.append({
            "code": "disk_write_amplification",
            "severity": "warning",
            "consecutive": write_streak,
            "top_actor": actor,
            "fingerprint": _fingerprint("disk_write_amplification", actor),
            "summary": f"Sustained disk write amplification for {write_streak} samples ({mb_s} MB/s, top={actor})",
            "metrics": {"disk_write_mb_s": mb_s},
        })

    def _is_adm_blocked(s: dict[str, Any]) -> bool:
        adm = s.get("admission") or {}
        return adm.get("admit") is False

    adm_streak = _trailing_streak(history, _is_adm_blocked)
    if adm_streak >= need:
        reasons = list((latest.get("admission") or {}).get("reasons") or [])
        anomalies.append({
            "code": "admission_blocked",
            "severity": "warning",
            "consecutive": adm_streak,
            "top_actor": actor,
            "fingerprint": _fingerprint("admission_blocked", reasons[0] if reasons else "blocked"),
            "summary": f"Admission blocked for {adm_streak} consecutive samples ({'; '.join(reasons[:2]) or 'pressure'})",
            "metrics": {"reasons": reasons[:5]},
        })

    def _has_orphans(s: dict[str, Any]) -> bool:
        return bool((s.get("attribution") or {}).get("orphans"))

    orphan_streak = _trailing_streak(history, _has_orphans)
    if orphan_streak >= need:
        orphans = list((latest.get("attribution") or {}).get("orphans") or [])
        names = sorted({str(o.get("name") or "") for o in orphans if o.get("name")})
        label = ",".join(names[:3]) or "unknown"
        anomalies.append({
            "code": "orphan_process",
            "severity": "warning",
            "consecutive": orphan_streak,
            "top_actor": f"orphan:{label}",
            "fingerprint": _fingerprint("orphan_process", label),
            "summary": f"Orphan agent process(es) detected for {orphan_streak} samples ({len(orphans)} procs: {label})",
            "metrics": {"orphan_count": len(orphans), "names": names[:5]},
        })

    return anomalies


# --- signal emission (cooldown-gated, bucket=telemetry) ---------------------------

def _load_signal_state(path: Path, *, root: Path | None = None) -> dict[str, float]:
    if _has_symlink_rel(path, root) or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = float(v)
    return out


def emit_anomaly_signals(
    state_root: Path | str,
    anomalies: list[dict[str, Any]],
    *,
    cfg: Mapping[str, Any] | None = None,
    now_s: float | None = None,
    record_fn: Callable[[dict[str, Any]], Any] | None = None,
    intake_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> list[dict[str, Any]]:
    """Emit cooldown-gated diagnostic signals for sustained anomalies.

    Each emitted signal targets `bucket=telemetry` (aligned with IN-314e7543 / D-aab02927:
    no idle-time concept, lower priority after triage/clustering).
    """
    if not anomalies:
        return []
    sr = Path(state_root)
    state_file = signal_state_path(sr)
    if _has_symlink_rel(state_file, sr):
        return []
    eff = load_config(cfg)
    cooldown_s = float((eff.get("thresholds") or {}).get("signal_cooldown_s", 1800))
    now_val = float(time.time() if now_s is None else now_s)
    emitted: list[dict[str, Any]] = []
    changed = False

    try:
        with _sysmon_lock(sr):
            if _has_symlink_rel(state_file, sr):
                return []
            last_sent = _load_signal_state(state_file, root=sr)
            for anomaly in anomalies:
                fp = str(anomaly.get("fingerprint") or "")
                if not fp:
                    continue
                prev = last_sent.get(fp)
                if prev is not None and 0 <= (now_val - prev) < cooldown_s:
                    continue
                signal_payload = {
                    "kind": "sysmon_anomaly",
                    "source": "telemetry",
                    "bucket": "telemetry",
                    "priority": "P3",
                    "code": str(anomaly.get("code") or "sysmon"),
                    "severity": str(anomaly.get("severity") or "warning"),
                    "fingerprint": fp,
                    "summary": str(anomaly.get("summary") or ""),
                    "top_actor": str(anomaly.get("top_actor") or "unknown"),
                    "consecutive": int(anomaly.get("consecutive") or 1),
                    "metrics": dict(anomaly.get("metrics") or {}),
                    "ts": _utc_iso(now_val),
                }
                if record_fn is not None:
                    record_fn(signal_payload)
                if intake_fn is not None:
                    intake_fn(signal_payload)
                last_sent[fp] = now_val
                emitted.append(signal_payload)
                changed = True

            if changed and not _has_symlink_rel(state_file, sr):
                # Prune stale cooldown entries older than 7 days to keep file bounded.
                keep_cutoff = now_val - 7 * 86400
                pruned = {k: v for k, v in last_sent.items() if v >= keep_cutoff}
                try:
                    _atomic_write_private(state_file, json.dumps(pruned, sort_keys=True, indent=2) + "\n", root=sr)
                except (OSError, ValueError):
                    pass
    except (OSError, ValueError):
        return []
    return emitted


# --- collection & snapshot --------------------------------------------------------

def _build_summary(history: list[dict[str, Any]]) -> dict[str, Any]:
    if not history:
        return {
            "sample_count": 0,
            "peak_ram_used_pct": None,
            "peak_compressed_pct": None,
            "peak_disk_write_bps": None,
            "admission_blocked_samples": 0,
        }
    peak_ram = None
    peak_comp = None
    peak_write = None
    blocked = 0
    for s in history:
        h = s.get("host") or {}
        ram = h.get("ram_total_bytes")
        used = h.get("ram_used_bytes")
        comp = h.get("compressed_bytes")
        if _is_num(ram) and ram > 0:
            if _is_num(used):
                pct = round((used / ram) * 100.0, 1)
                peak_ram = pct if peak_ram is None else max(peak_ram, pct)
            if _is_num(comp):
                cpct = round((comp / ram) * 100.0, 1)
                peak_comp = cpct if peak_comp is None else max(peak_comp, cpct)
        wbps = h.get("disk_write_bps")
        if _is_num(wbps):
            peak_write = float(wbps) if peak_write is None else max(peak_write, float(wbps))
        if (s.get("admission") or {}).get("admit") is False:
            blocked += 1
    return {
        "sample_count": len(history),
        "peak_ram_used_pct": peak_ram,
        "peak_compressed_pct": peak_comp,
        "peak_disk_write_bps": peak_write,
        "admission_blocked_samples": blocked,
    }


def collect_sample(
    state_root: Path | str,
    *,
    active_runs: list[dict[str, Any]] | None = None,
    admission: Mapping[str, Any] | None = None,
    cfg: Mapping[str, Any] | None = None,
    now_s: float | None = None,
    reader: Any = None,
    runner: Callable[..., str | None] | None = None,
    emit_signals: bool = False,
    record_fn: Callable[[dict[str, Any]], Any] | None = None,
    intake_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Collect one host & process-attribution sample, persist it, and evaluate sustained anomalies."""
    eff = load_config(cfg)
    sr = Path(state_root)
    ts = float(time.time() if now_s is None else now_s)
    run_cmd = _default_run if runner is None else runner

    # Reuse admission reader for shared macOS readings (disk_free, compressed, ram, swap, pressure, load, uptime).
    adm_mod = reader if reader is not None else _load_admission_reader()
    base: dict[str, Any] = {}
    boot_session: str | None = None
    if adm_mod is not None:
        try:
            read_fn = adm_mod.read if hasattr(adm_mod, "read") else adm_mod
            try:
                params = inspect.signature(read_fn).parameters
            except (TypeError, ValueError):
                params = {}
            got = read_fn(state_root=sr) if "state_root" in params else read_fn()
            if isinstance(got, dict):
                base = got
        except Exception:  # noqa: BLE001 - missing signal simply yields None
            base = {}
        try:
            if callable(getattr(adm_mod, "boot_time", None)):
                boot_session = adm_mod.boot_time()
        except Exception:  # noqa: BLE001
            boot_session = None

    top_out = run_cmd(TOP, "-l", "1", "-n", "0", "-s", "0")
    top_info = parse_top_summary(top_out) if isinstance(top_out, str) else {}

    ioreg_out = run_cmd(IOREG, "-c", "IOBlockStorageDriver", "-r", "-w", "0")
    read_bytes, write_bytes = parse_ioreg_disk_io(ioreg_out) if isinstance(ioreg_out, str) else (None, None)

    ps_out = run_cmd(PS, "-A", "-o", "pid=,ppid=,pgid=,pcpu=,rss=,comm=")
    ps_rows = parse_ps_processes(ps_out) if isinstance(ps_out, str) else []

    retention_s = float(eff.get("retention_hours", 48)) * 3600.0
    max_samples = max(1, int(eff.get("max_samples", 288)))

    ram_total = base.get("ram")
    ram_used = top_info.get("ram_used_bytes")
    ram_free = top_info.get("ram_unused_bytes")
    compressed = base.get("compressed") if base.get("compressed") is not None else top_info.get("compressed_bytes")
    ram_used_pct = (
        round((ram_used / ram_total) * 100.0, 1)
        if _is_num(ram_total) and ram_total > 0 and _is_num(ram_used)
        else None
    )

    runs_list = list(active_runs or [])
    attribution = attribute_processes(
        ps_rows,
        runs_list,
        agent_host_names=eff.get("agent_host_names"),
        external_interferer_names=eff.get("external_interferer_names"),
        top_external_n=int(eff.get("top_external_n", 5)),
    )

    adm_info: dict[str, Any] = {}
    if isinstance(admission, Mapping):
        adm_info = {
            "enabled": admission.get("enabled"),
            "admit": admission.get("admit"),
            "reasons": list(admission.get("reasons") or []),
        }

    def _build_sample(read_bps: float | None, write_bps: float | None) -> dict[str, Any]:
        return {
            "ts": round(ts, 3),
            "collected_at": _utc_iso(ts),
            "host": {
                "load_1m": base.get("load_1m") if base.get("load_1m") is not None else top_info.get("load_1m"),
                "load_5m": top_info.get("load_5m"),
                "load_15m": top_info.get("load_15m"),
                "cpu_count": base.get("cpu_count"),
                "cpu_user_pct": top_info.get("cpu_user_pct"),
                "cpu_sys_pct": top_info.get("cpu_sys_pct"),
                "cpu_idle_pct": top_info.get("cpu_idle_pct"),
                "ram_total_bytes": ram_total,
                "ram_used_bytes": ram_used,
                "ram_unused_bytes": ram_free,
                "ram_used_pct": ram_used_pct,
                "compressed_bytes": compressed,
                "pressure": base.get("pressure"),
                "swap_used_bytes": base.get("swap_used"),
                "disk_free_bytes": base.get("disk_free"),
                "disk_total_bytes": base.get("disk_total"),
                "disk_read_bytes": read_bytes,
                "disk_write_bytes": write_bytes,
                "disk_read_bps": read_bps,
                "disk_write_bps": write_bps,
                "uptime_s": base.get("uptime_s"),
                "boot_session": boot_session,
            },
            "admission": adm_info,
            "active_run_count": len(runs_list),
            "attribution": attribution,
        }

    path = samples_path(sr)
    history: list[dict[str, Any]] = []
    sample = _build_sample(None, None)
    if not _has_symlink_rel(path, sr):
        try:
            with _sysmon_lock(sr):
                if not _has_symlink_rel(path, sr):
                    history = load_history(sr, max_age_s=retention_s, now_s=ts)
                    prev = history[-1] if history else None
                    read_bps, write_bps = compute_io_rates(
                        prev,
                        ts=ts,
                        disk_read_bytes=read_bytes,
                        disk_write_bytes=write_bytes,
                        boot_session=boot_session,
                    )
                    sample = _build_sample(read_bps, write_bps)
                    history.append(sample)
                    if len(history) > max_samples:
                        history = history[-max_samples:]
                    _save_history(path, history, root=sr)
        except (OSError, ValueError):
            history = [sample]
    else:
        history = [sample]

    anomalies = evaluate_anomalies(history, eff)
    emitted: list[dict[str, Any]] = []
    if emit_signals and anomalies:
        emitted = emit_anomaly_signals(
            sr,
            anomalies,
            cfg=eff,
            now_s=ts,
            record_fn=record_fn,
            intake_fn=intake_fn,
        )

    return {
        "enabled": True,
        "plugin": "macos-sysmon",
        "collected_at": sample["collected_at"],
        "host": sample["host"],
        "admission": sample["admission"],
        "active_run_count": sample["active_run_count"],
        "attribution": sample["attribution"],
        "anomalies": anomalies,
        "signals_emitted": len(emitted),
        "history": _build_summary(history),
    }


def snapshot(
    state_root: Path | str,
    *,
    active_runs: list[dict[str, Any]] | None = None,
    admission: Mapping[str, Any] | None = None,
    cfg: Mapping[str, Any] | None = None,
    now_s: float | None = None,
    refresh: bool = True,
    reader: Any = None,
    runner: Callable[..., str | None] | None = None,
) -> dict[str, Any]:
    """Return the latest sysmon snapshot, sampling lazily only if older than `min_interval_s`."""
    eff = load_config(cfg)
    if not eff.get("enabled", True):
        return {"enabled": False, "plugin": "macos-sysmon", "anomalies": [], "history": _build_summary([])}
    sr = Path(state_root)
    ts = float(time.time() if now_s is None else now_s)
    retention_s = float(eff.get("retention_hours", 48)) * 3600.0
    min_interval = float(eff.get("min_interval_s", 30))
    history = load_history(sr, max_age_s=retention_s, now_s=ts)

    last_ts = float(history[-1].get("ts") or 0.0) if history else 0.0
    if refresh and (not history or ts < last_ts or (ts - last_ts) >= min_interval):
        return collect_sample(
            sr,
            active_runs=active_runs,
            admission=admission,
            cfg=eff,
            now_s=ts,
            reader=reader,
            runner=runner,
            emit_signals=False,
        )

    if not history:
        return {
            "enabled": True,
            "plugin": "macos-sysmon",
            "collected_at": None,
            "host": {},
            "admission": dict(admission or {}),
            "active_run_count": len(active_runs or []),
            "attribution": {},
            "anomalies": [],
            "signals_emitted": 0,
            "history": _build_summary([]),
        }

    latest = history[-1]
    anomalies = evaluate_anomalies(history, eff)
    return {
        "enabled": True,
        "plugin": "macos-sysmon",
        "collected_at": latest.get("collected_at"),
        "host": latest.get("host") or {},
        "admission": latest.get("admission") or {},
        "active_run_count": int(latest.get("active_run_count") or 0),
        "attribution": latest.get("attribution") or {},
        "anomalies": anomalies,
        "signals_emitted": 0,
        "history": _build_summary(history),
    }


class MacOSSysmonProvider:
    """Thin `sysmon` port provider wrapping the macOS collector and rolling history APIs."""

    plugin_id = "macos-sysmon"

    def collect_sample(
        self,
        state_root: Path | str,
        *,
        active_runs: list[dict[str, Any]] | None = None,
        admission: Mapping[str, Any] | None = None,
        cfg: Mapping[str, Any] | None = None,
        now_s: float | None = None,
        emit_signals: bool = False,
        reader: Any = None,
        runner: Callable[..., str | None] | None = None,
        record_fn: Callable[[dict[str, Any]], Any] | None = None,
        intake_fn: Callable[[dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        return collect_sample(
            state_root,
            active_runs=active_runs,
            admission=admission,
            cfg=cfg,
            now_s=now_s,
            reader=reader,
            runner=runner,
            emit_signals=emit_signals,
            record_fn=record_fn,
            intake_fn=intake_fn,
        )

    def snapshot(
        self,
        state_root: Path | str,
        *,
        active_runs: list[dict[str, Any]] | None = None,
        admission: Mapping[str, Any] | None = None,
        cfg: Mapping[str, Any] | None = None,
        now_s: float | None = None,
        refresh: bool = True,
        reader: Any = None,
        runner: Callable[..., str | None] | None = None,
    ) -> dict[str, Any]:
        return snapshot(
            state_root,
            active_runs=active_runs,
            admission=admission,
            cfg=cfg,
            now_s=now_s,
            refresh=refresh,
            reader=reader,
            runner=runner,
        )

    def load_history(
        self,
        state_root: Path | str,
        *,
        limit: int | None = None,
        max_age_s: float | None = None,
        now_s: float | None = None,
    ) -> list[dict[str, Any]]:
        return load_history(state_root, limit=limit, max_age_s=max_age_s, now_s=now_s)

    def summarize(
        self,
        state_root: Path | str,
        *,
        max_age_s: float | None = None,
        now_s: float | None = None,
    ) -> dict[str, Any]:
        return _build_summary(load_history(state_root, max_age_s=max_age_s, now_s=now_s))

    def evaluate_anomalies(
        self,
        history: list[dict[str, Any]],
        cfg: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        return evaluate_anomalies(history, cfg)


PROVIDER = MacOSSysmonProvider()
