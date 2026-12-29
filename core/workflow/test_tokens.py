"""Global flock-based test-suite slot pool (Python standard library only).

Prevents N concurrent test suites x M workers per suite from saturating the host
(D-e9f65958, WI-71bd4285). All callers acquire one slot file from
`<state-root>/locks/test-slots/slot-{0..K-1}.lock` using non-blocking
``fcntl.flock(LOCK_EX | LOCK_NB)`` with bounded polling and optional timeout.

Anti-reentrancy: callers that already hold a slot export
``LOOME_TEST_SLOT_HELD=1`` into child environments so nested test runner
invocations in the same process tree skip slot acquisition and never deadlock.
"""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import stat
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, TextIO

DEFAULT_MAX_SLOTS = 2
DEFAULT_MAX_TOTAL_WORKERS = 8
DEFAULT_POLL_INTERVAL = 0.05

ENV_MAX_SLOTS = "LOOME_TEST_MAX_SLOTS"
ENV_SLOT_DIR = "LOOME_TEST_SLOT_DIR"
ENV_NO_SLOT = "LOOME_NO_TEST_SLOT"
ENV_SLOT_HELD = "LOOME_TEST_SLOT_HELD"
ENV_WAIT_TIMEOUT = "LOOME_TEST_SLOT_WAIT_TIMEOUT"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


class TestSlotError(RuntimeError):
    """Base error for test slot pool operations."""


class SlotSymlinkError(TestSlotError):
    """Raised when a test slot directory or lock file is a symlink."""


class SlotWaitTimeoutError(TestSlotError):
    """Raised when waiting for a free test slot exceeds the configured timeout."""


@dataclass(frozen=True)
class TestSlotLease:
    acquired: bool
    reason: str  # "acquired" | "reentrant" | "bypassed"
    slot_index: int | None = None
    slot_path: Path | None = None
    max_slots: int = DEFAULT_MAX_SLOTS
    waited_s: float = 0.0


def env_flag_enabled(name: str, env: Mapping[str, str] | None = None) -> bool:
    src = os.environ if env is None else env
    return src.get(name, "").strip().lower() in _TRUTHY


def resolve_max_slots(max_slots: int | None = None, env: Mapping[str, str] | None = None) -> int:
    if max_slots is not None:
        return max(1, int(max_slots))
    src = os.environ if env is None else env
    raw = src.get(ENV_MAX_SLOTS, "").strip()
    if raw.isascii() and raw.isdigit():
        parsed = int(raw)
        if parsed >= 1:
            return parsed
    return DEFAULT_MAX_SLOTS


def resolve_wait_timeout(wait_timeout: float | None = None, env: Mapping[str, str] | None = None) -> float | None:
    if wait_timeout is not None:
        return float(wait_timeout) if wait_timeout > 0 else None
    src = os.environ if env is None else env
    raw = src.get(ENV_WAIT_TIMEOUT, "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val if val > 0 else None


def _resolve_path(base: Path, raw: str) -> Path:
    p = Path(raw).expanduser()
    return p if p.is_absolute() else base / p


def _configured_state_root(loome_root: Path, host_base: Path) -> Path | None:
    cfg_path = loome_root / "config" / "loome.json"
    if not cfg_path.is_file():
        return None
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TestSlotError(f"cannot read {cfg_path}: {exc}") from exc
    value = cfg.get("state_root") if isinstance(cfg, dict) else None
    if isinstance(value, str) and value.strip():
        return _resolve_path(host_base, value.strip())
    return None


def resolve_slot_dir(slot_dir: Path | str | None = None, env: Mapping[str, str] | None = None) -> Path:
    if slot_dir is not None:
        return Path(slot_dir).expanduser()
    src = os.environ if env is None else env
    explicit = src.get(ENV_SLOT_DIR, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home_raw = src.get("HOME", "").strip()
    host_base = Path(home_raw).expanduser() if home_raw else Path.home()
    state_root = src.get("LOOME_STATE_ROOT", "").strip()
    if state_root:
        return _resolve_path(host_base, state_root) / "locks" / "test-slots"
    loome_home = src.get("LOOME_HOME", "").strip()
    loome_root = Path(loome_home).expanduser() if loome_home else (host_base / ".loome")
    configured = _configured_state_root(loome_root, host_base)
    if configured is not None:
        return configured / "locks" / "test-slots"
    return loome_root / "local" / "locks" / "test-slots"


def slotted_default_jobs(
    cpus: int,
    max_slots: int | None = None,
    *,
    total_worker_budget: int = DEFAULT_MAX_TOTAL_WORKERS,
    env: Mapping[str, str] | None = None,
) -> int:
    """Cap default per-suite worker jobs so concurrent slotted suites stay within budget."""
    cpu_count = max(1, int(cpus))
    slots = resolve_max_slots(max_slots, env=env)
    per_slot = max(1, int(total_worker_budget) // slots)
    return max(1, min(cpu_count, per_slot, 8))


def _check_not_symlink(path: Path, kind: str) -> None:
    if path.is_symlink():
        raise SlotSymlinkError(f"refusing symlink test slot {kind}: {path}")


def _ensure_secure_dir(target_dir: Path) -> None:
    _check_not_symlink(target_dir, "directory")
    if target_dir.exists() and not target_dir.is_dir():
        raise TestSlotError(f"test slot path is not a directory: {target_dir}")
    # Also guard the immediate parent `locks` directory if it exists as a symlink.
    if target_dir.parent.name == "locks":
        _check_not_symlink(target_dir.parent, "parent directory")
    try:
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _check_not_symlink(target_dir, "directory")
        st = os.lstat(target_dir)
        if not stat.S_ISDIR(st.st_mode):
            raise TestSlotError(f"test slot path is not a directory: {target_dir}")
        if st.st_uid == os.getuid() and (stat.S_IMODE(st.st_mode) & 0o077):
            os.chmod(target_dir, 0o700)
    except SlotSymlinkError:
        raise
    except OSError as exc:
        raise TestSlotError(f"cannot secure test slot directory {target_dir}: {exc}") from exc


def _open_slot_file(lock_path: Path) -> int:
    _check_not_symlink(lock_path, "file")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SlotSymlinkError(f"refusing symlink test slot file: {lock_path}") from exc
        raise TestSlotError(f"cannot open test slot file {lock_path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TestSlotError(f"test slot file is not a regular file: {lock_path}")
        if st.st_uid == os.getuid() and (stat.S_IMODE(st.st_mode) & 0o077):
            os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        raise
    return fd


def _write_holder_info(fd: int, label: str) -> None:
    try:
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        text = f"pid={os.getpid()} label={label} started={stamp}\n"
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, text.encode("utf-8", errors="replace"))
    except OSError:
        pass


def _try_acquire_any(target_dir: Path, max_slots: int) -> tuple[int, int, Path] | None:
    for idx in range(max_slots):
        lock_path = target_dir / f"slot-{idx}.lock"
        fd = _open_slot_file(lock_path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return idx, fd, lock_path
        except BlockingIOError:
            os.close(fd)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                continue
            raise TestSlotError(f"flock failed on {lock_path}: {exc}") from exc
    return None


@contextmanager
def acquire_test_slot(
    *,
    slot_dir: Path | str | None = None,
    max_slots: int | None = None,
    wait_timeout: float | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    bypass: bool = False,
    env: Mapping[str, str] | None = None,
    stderr: TextIO | None = None,
    label: str = "test-runner",
    bypass_hint: str | None = None,
) -> Iterator[TestSlotLease]:
    """Acquire one global test slot for the duration of the context manager.

    Releases the flock automatically on exit or process crash (including SIGKILL).
    """
    resolved_max = resolve_max_slots(max_slots, env=env)
    if bypass or env_flag_enabled(ENV_NO_SLOT, env=env):
        yield TestSlotLease(acquired=False, reason="bypassed", max_slots=resolved_max)
        return
    if env_flag_enabled(ENV_SLOT_HELD, env=env):
        yield TestSlotLease(acquired=False, reason="reentrant", max_slots=resolved_max)
        return

    target_dir = resolve_slot_dir(slot_dir, env=env)
    _ensure_secure_dir(target_dir)
    timeout = resolve_wait_timeout(wait_timeout, env=env)
    interval = max(0.005, float(poll_interval))
    start = time.monotonic()
    warned = False
    fd: int | None = None

    try:
        while True:
            got = _try_acquire_any(target_dir, resolved_max)
            if got is not None:
                idx, fd, lock_path = got
                _write_holder_info(fd, label)
                waited = max(0.0, time.monotonic() - start)
                yield TestSlotLease(
                    acquired=True,
                    reason="acquired",
                    slot_index=idx,
                    slot_path=lock_path,
                    max_slots=resolved_max,
                    waited_s=waited,
                )
                return

            now = time.monotonic()
            elapsed = now - start
            if not warned:
                out = sys.stderr if stderr is None else stderr
                hint = bypass_hint if bypass_hint is not None else f"set {ENV_NO_SLOT}=1 to bypass"
                try:
                    out.write(
                        f"[{label}] waiting for test slot ({resolved_max}/{resolved_max} busy "
                        f"in {target_dir}; {hint})\n"
                    )
                    out.flush()
                except OSError:
                    pass
                warned = True

            if timeout is not None and elapsed >= timeout:
                raise SlotWaitTimeoutError(
                    f"timed out after {elapsed:.2f}s waiting for test slot "
                    f"({resolved_max}/{resolved_max} busy in {target_dir})"
                )

            sleep_s = interval if timeout is None else min(interval, max(0.0, timeout - elapsed))
            time.sleep(sleep_s)
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
