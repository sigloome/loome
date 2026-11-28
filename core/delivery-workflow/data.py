"""Client for the `loome data` CLI: runs it and returns the envelope's data.

The CLI is, in order: LOOME_DATA_CLI, core/store/loome_data.py in this loome tree,
or data_shim.py while the store is not installed. Python standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]


class DataError(Exception):
    def __init__(self, code: str, message: str, exit_code: int, extra: dict | None = None):
        super().__init__(message)
        self.code, self.exit_code, self.extra = code, exit_code, extra or {}


def cli_path() -> Path:
    env = os.environ.get("LOOME_DATA_CLI")
    if env:
        return Path(env).expanduser()
    real = LOOME_ROOT / "core" / "store" / "loome_data.py"
    return real if real.is_file() else HERE / "data_shim.py"


def is_shim() -> bool:
    return cli_path().resolve() == (HERE / "data_shim.py").resolve()


class Data:
    def __init__(self, db: str | None = None):
        self.db = db
        self.cli = cli_path()

    def run(self, *args: str, stdin: str | None = None):
        cmd = [sys.executable, "-B", str(self.cli)]
        if self.db:
            cmd += ["--db", self.db]
        cmd += list(args)
        proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
        try:
            env = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else None
        except ValueError:
            env = None
        if not isinstance(env, dict):
            raise DataError("storage", f"loome data gave no envelope (exit {proc.returncode}): "
                            f"{(proc.stderr or proc.stdout).strip()[:500]}", proc.returncode or 1)
        if not env.get("ok"):
            err = env.get("error", {})
            extra = {k: v for k, v in err.items() if k not in ("code", "message")}
            raise DataError(err.get("code", "error"), err.get("message", ""), proc.returncode, extra)
        return env.get("data")

    # Thin wrappers over the commands the workflow uses.
    def ensure(self):
        """Create the store when missing; an existing one is left as it is."""
        return self.run("init")

    def add(self, kind: str, data: dict, op_id: str | None = None) -> dict:
        args = ["add", kind, "--data", "-"]
        if op_id:
            args += ["--op-id", op_id]
        return self.run(*args, stdin=json.dumps(data, ensure_ascii=False))

    def update(self, ref: str, data: dict, expect_rev: int | None = None, replace: bool = False) -> dict:
        args = ["update", ref, "--data", "-"]
        if expect_rev is not None:
            args += ["--expect-rev", str(expect_rev)]
        if replace:
            args.append("--replace")
        return self.run(*args, stdin=json.dumps(data, ensure_ascii=False))

    def get(self, ref: str) -> dict:
        return self.run("get", ref)

    def q(self, **filters) -> list:
        args = ["q"]
        for key, value in filters.items():
            if value is not None:
                args += [f"--{key.replace('_', '-')}", str(value)]
        return self.run(*args)

    def link(self, src: str, rel: str, dst: str) -> dict:
        return self.run("link", src, rel, dst)
