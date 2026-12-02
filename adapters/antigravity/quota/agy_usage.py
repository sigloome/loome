"""Read Antigravity quota via `agy usage --json` (first-party group only).

`agy` must run outside the macOS sandbox (binds localhost, writes
`~/.gemini/antigravity-cli/log`); inside it the read raises `AgyUsageError`, which
`quota refresh` records for the pool. `LOOME_AGY_BIN` overrides the binary.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from datetime import datetime, timezone

from core.runner.quota import QuotaBucket

NO_WINDOW_TIME = "1970-01-01T00:00:00Z"
TIMEOUT = 30


class AgyUsageError(RuntimeError):
    """`agy usage` could not be read (sandbox, missing binary, bad output); recorded per pool."""


class AgyUsageReader:
    host = "antigravity"
    pools = ("agy-gemini",)

    def __init__(self, pool: str = "agy-gemini", group: str = "Gemini Models") -> None:
        self.pool = pool
        self.group = group
        self.pools = (pool,)

    def read(self, env: Mapping[str, str] | None = None,
             pools: Mapping[str, Mapping] | None = None) -> list[QuotaBucket]:
        """Buckets of each configured pool's group; raises `AgyUsageError` when agy cannot be read."""
        full_env = dict(os.environ)
        if env:
            full_env.update(env)
        binary = full_env.get("LOOME_AGY_BIN") or shutil.which("agy", path=full_env.get("PATH")) or "agy"
        try:
            proc = subprocess.run(
                [binary, "usage", "--json"], capture_output=True, text=True,
                timeout=TIMEOUT, env=full_env, check=False,
            )
            if proc.returncode != 0:
                raise AgyUsageError(f"agy usage exited {proc.returncode}")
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
