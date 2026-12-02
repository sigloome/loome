"""Claude Code quota reader: CLI probe, opt-in usage command and a passive transcript scan."""

from __future__ import annotations

import glob
import importlib.util
import json
import os
import shlex
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from core.runner.quota import QuotaBucket

_RUNNER_PATH = Path(__file__).resolve().parents[1] / "runner" / "claude_runner.py"
_spec = importlib.util.spec_from_file_location("_loome_claude_runner_for_quota", _RUNNER_PATH)
_runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_runner)  # type: ignore[union-attr]

MAX_FILES = 40
TAIL_BYTES = 512 * 1024
MAX_LINES = 4000
COMMAND_TIMEOUT = 20
PROBE_TIMEOUT = 90
PROBE_PROMPT = "reply ok"
_USAGE_KEYS = {"five_hour": "5h", "seven_day": "weekly"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tail_lines(path: str) -> list[str]:
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - TAIL_BYTES))
        data = handle.read()
    lines = data.decode("utf-8", errors="ignore").splitlines()
    return lines[-MAX_LINES:]


def _utilization_fraction(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value)))  # a 0-1 fraction; only the usage command is percent


class ClaudeQuotaReader:
    """Reads Claude subscription quota without touching credentials."""

    host = "claude-code"

    def __init__(self, pool: str | None = None, probe: bool = True) -> None:
        self._pool = pool
        self._probe = probe  # default when the pool config has no `probe` key

    @property
    def pools(self) -> tuple[str, ...]:  # type: ignore[override]
        return (self._pool or os.environ.get("LOOME_CLAUDE_POOL") or "claude",)

    def read(self, env: Mapping[str, str] | None = None,
             pools: Mapping[str, Mapping] | None = None) -> list[QuotaBucket]:
        """Buckets for every configured pool of this host (one account: the first pool's config reads)."""
        env = os.environ if env is None else env
        ids = list(pools) if pools else [self._pool or env.get("LOOME_CLAUDE_POOL") or "claude"]
        base = self._read_one(env, ids[0], (pools or {}).get(ids[0]) or {})
        return base + [replace(b, pool=p) for p in ids[1:] for b in base]

    def _read_one(self, env: Mapping[str, str], pool: str, pcfg: Mapping) -> list[QuotaBucket]:
        """Per window, the first source that has it: usage command, CLI probe, transcripts.

        A failed probe raises unless the transcripts still have a reading (then that is returned).
        """
        found: dict[str, QuotaBucket] = {}
        command = (env.get("LOOME_CLAUDE_USAGE_CMD") or "").strip()
        if command:
            found.update(self._from_command(command, env, pool))
        probe_error: Exception | None = None
        if len(found) < 2 and pcfg.get("probe", self._probe):
            try:
                for window, bucket in self._from_probe(env, pool, str(pcfg.get("probe_model") or "haiku")).items():
                    found.setdefault(window, bucket)
            except Exception as exc:  # noqa: BLE001 - reported below unless transcripts cover it
                probe_error = exc
        if len(found) < 2:
            try:
                for window, bucket in self._from_transcripts(env, pool).items():
                    found.setdefault(window, bucket)
            except OSError:
                pass
        if probe_error is not None and not found:
            raise probe_error
        return [found[w] for w in ("5h", "weekly") if w in found]

    def _from_probe(self, env: Mapping[str, str], pool: str, model: str) -> dict[str, QuotaBucket]:
        """Run one tiny headless `claude -p` call and read the windows of its `rate_limit_event`.

        The call costs a few Haiku tokens, leaves no session, loads no MCP servers or tools and
        runs in a throwaway directory. It needs the keychain and network, so run it outside the
        macOS sandbox. stdin is closed (an open stdin makes `claude -p` hang).
        """
        binary = (env.get("LOOME_CLAUDE_BIN") or "").strip() or "claude"
        argv = [binary, "-p", "--model", model, "--output-format", "stream-json", "--verbose",
                "--no-session-persistence", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--settings", '{"disableAllHooks": true}', "--setting-sources", "",
                "--tools", "", "--", PROBE_PROMPT]
        with tempfile.TemporaryDirectory(prefix="loome-claude-probe-") as cwd:
            try:
                proc = subprocess.run(argv, capture_output=True, text=True, timeout=PROBE_TIMEOUT,
                                      env=dict(env), cwd=cwd, stdin=subprocess.DEVNULL, check=False)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"claude probe timed out after {PROBE_TIMEOUT}s") from exc
            except OSError as exc:
                raise RuntimeError(f"claude probe could not run {binary!r}: {exc}") from exc
        windows: list[dict] = []
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            info = _runner.rate_limit_info(event) if isinstance(event, dict) else None
            found = (_runner.windows_from_info(info) or self._top_level_window(info)) if info else []
            if found:
                windows = found
        if not windows:
            raise RuntimeError(f"claude probe returned no rate limit windows (exit {proc.returncode})")
        read_at = _now()
        return {w["window"]: QuotaBucket(pool, w["window"], w["remaining_fraction"], w["reset_at"],
                                         "claude-probe", read_at) for w in windows}

    @staticmethod
    def _top_level_window(info: dict) -> list[dict]:
        """Fallback when `unifiedWindows` is absent: the event's own `rateLimitType` / `resetsAt`."""
        window = _runner.window_for(info.get("rateLimitType"))
        bucket = ClaudeQuotaReader._bucket_from_info(info, window, "", "", "") if window else None
        if bucket is None:
            return []
        return [{"window": window, "remaining_fraction": bucket.remaining_fraction,
                 "reset_at": bucket.reset_at, "status": info.get("status")}]

    def _from_transcripts(self, env: Mapping[str, str], pool: str) -> dict[str, QuotaBucket]:
        home = env.get("HOME") or os.environ.get("HOME") or ""
        if not home:
            return {}
        pattern = os.path.join(home, ".claude", "projects", "**", "*.jsonl")
        files = []
        for name in glob.glob(pattern, recursive=True):
            try:
                files.append((os.path.getmtime(name), name))
            except OSError:
                continue
        files.sort(reverse=True)
        newest: dict[str, tuple[str, QuotaBucket]] = {}
        read_at = _now()
        for mtime, name in files[:MAX_FILES]:
            fallback_ts = datetime.fromtimestamp(mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                lines = _tail_lines(name)
            except OSError:
                continue
            for line in lines:
                if "rateLimitType" not in line and "rate_limit_info" not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                info = _runner.rate_limit_info(event)
                if info is None:
                    continue
                window = _runner.window_for(info.get("rateLimitType"))
                if window is None:
                    continue
                stamp = _runner.to_iso_utc(event.get("timestamp")) or fallback_ts
                bucket = self._bucket_from_info(info, window, pool, read_at, stamp)
                if bucket is None:
                    continue
                if window not in newest or stamp >= newest[window][0]:
                    newest[window] = (stamp, bucket)
        return {w: b for w, (_, b) in newest.items()}

    @staticmethod
    def _bucket_from_info(info: dict, window: str, pool: str, read_at: str, stamp: str) -> QuotaBucket | None:
        reset = _runner.to_iso_utc(info.get("resetsAt", info.get("resets_at")))
        used = _utilization_fraction(info.get("utilization"))
        if used is not None:
            remaining = max(0.0, min(1.0, 1.0 - used))
        elif info.get("status") == "rejected":
            remaining = 0.0
        else:
            return None
        if reset is not None and reset <= read_at and used is None:
            return None  # the rejected window has already reset; no current figure
        return QuotaBucket(pool, window, remaining, reset, "claude-transcript", stamp)

    def _from_command(self, command: str, env: Mapping[str, str], pool: str) -> dict[str, QuotaBucket]:
        try:
            argv = shlex.split(command)
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT,
                                  env=dict(env), check=False)
            payload = json.loads(proc.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            return {}
        if proc.returncode != 0 or not isinstance(payload, dict):
            return {}
        out: dict[str, QuotaBucket] = {}
        read_at = _now()
        for key, window in _USAGE_KEYS.items():
            item = payload.get(key)
            if not isinstance(item, dict):
                continue
            util = item.get("utilization")
            if isinstance(util, bool) or not isinstance(util, (int, float)):
                continue
            remaining = max(0.0, min(1.0, 1.0 - float(util) / 100.0))
            out[window] = QuotaBucket(pool, window, remaining, _runner.to_iso_utc(item.get("resets_at")),
                                      "claude-usage-cmd", read_at)
        return out
