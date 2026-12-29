"""Read Antigravity quota via `agy usage --json` (first-party group only).

`agy` must run outside the macOS sandbox (binds localhost, writes
`~/.gemini/antigravity-cli/log`); inside it the read raises `AgyUsageError`, which
`quota refresh` records for the pool. `LOOME_AGY_BIN` overrides the binary.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from core.runner.quota import QuotaBucket

NO_WINDOW_TIME = "1970-01-01T00:00:00Z"
TIMEOUT = 30
# ACP / isolated host environments set these to isolate child sessions; inherited values
# would divert `agy` away from the owner's real Keychain/auth store.
_STRIPPED_ENV_VARS = (
    "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
    "AGY_ACP_FORCE_FILE_TOKEN_STORAGE",
    "ANTIGRAVITY_APP_DATA_DIR",
    "GEMINI_HOME",
    "GEMINI_DIR",
)
_SIGNALS = None


def _signals():
    global _SIGNALS
    if _SIGNALS is None:
        path = Path(__file__).resolve().parents[3] / "core" / "delivery-workflow" / "signals.py"
        spec = importlib.util.spec_from_file_location("loome_antigravity_signals", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load signals module from {path}")
        mod = importlib.util.module_from_spec(spec)
        previous = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.dont_write_bytecode = previous
        _SIGNALS = mod
    return _SIGNALS


def _error_snippet(stderr: str | None, stdout: str | None) -> str:
    raw = (stderr or "").strip() or (stdout or "").strip()
    if not raw:
        return ""
    sig = _signals()
    # Apply PEM masking before signals.redact() (which does not strip PEM blocks itself),
    # and redact the full text before signals.redact() collapses whitespace and truncates.
    cleaned = sig._PEM_BLOCK_RE.sub("<redacted>", raw)
    return sig.redact(cleaned)


class AgyUsageError(RuntimeError):
    """`agy usage` could not be read (sandbox, missing binary, bad output); recorded per pool."""


class AgyUsageReader:
    host = "antigravity"
    pools = ("agy-gemini",)
    scrub_env = _STRIPPED_ENV_VARS

    def __init__(self, pool: str = "agy-gemini", group: str = "Gemini Models") -> None:
        self.pool = pool
        self.group = group
        self.pools = (pool,)

    def read(self, env: Mapping[str, str] | None = None,
             pools: Mapping[str, Mapping] | None = None) -> list[QuotaBucket]:
        """Buckets of each configured pool's group; raises `AgyUsageError` when agy cannot be read."""
        full_env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV_VARS}
        if env:
            full_env.update(env)
        binary = full_env.get("LOOME_AGY_BIN") or shutil.which("agy", path=full_env.get("PATH")) or "agy"
        try:
            # Closed-pipe stdin (FIFO, not /dev/null char device) + start_new_session=True
            # triggers agy's headless guard so it never launches interactive browser OAuth.
            proc = subprocess.run(
                [binary, "usage", "--json"], input="", capture_output=True, text=True,
                timeout=TIMEOUT, env=full_env, start_new_session=True, check=False,
            )
            if proc.returncode != 0:
                snippet = _error_snippet(proc.stderr, proc.stdout)
                msg = f"agy usage exited {proc.returncode}: {snippet}" if snippet else f"agy usage exited {proc.returncode}"
                raise AgyUsageError(msg)
            data = json.loads(proc.stdout)
            if data.get("status") != "SUCCESS":
                raise AgyUsageError(f"agy usage status {data.get('status')}")
            groups = data["command"]["data"]["groups"]
        except AgyUsageError:
            raise
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise AgyUsageError(f"agy usage failed: {type(exc).__name__}") from exc
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        wanted = ({name: (cfg or {}).get("group") or self.group for name, cfg in pools.items()}
                  if pools else {self.pool: self.group})
        out: list[QuotaBucket] = []
        for pool, group_name in wanted.items():
            for group in groups if isinstance(groups, list) else []:
                if not isinstance(group, dict) or group.get("name") != group_name:
                    continue
                for b in group.get("buckets") or []:
                    try:
                        fraction = float(b["remaining_fraction"])
                        window = str(b["window"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    reset = b.get("reset_time")
                    if not isinstance(reset, str) or reset == NO_WINDOW_TIME:
                        reset = None
                    out.append(QuotaBucket(
                        pool=pool, window=window,
                        remaining_fraction=max(0.0, min(1.0, fraction)), reset_at=reset,
                        source="agy usage --json", read_at=now,
                    ))
        return out


READER = AgyUsageReader()
