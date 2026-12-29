"""Client for the `loome data` CLI (core/store/): runs it and returns the envelope's data.

LOOME_DATA_CLI may name another `loome_data.py`; `Data(home=...)` ignores the environment and reads that home's
own store. Python standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]


def numbers(rec: dict) -> dict:
    """The user's own number of a record view (see core/store), to pass on in outputs."""
    return {k: rec[k] for k in ("number", "full_number") if k in rec}


def label(rec: dict) -> str:
    """How to name a record in one string: the user's number, else the alias."""
    return rec.get("full_number") or rec.get("number") or rec["alias"]


class DataError(Exception):
    def __init__(self, code: str, message: str, exit_code: int, extra: dict | None = None):
        super().__init__(message)
        self.code, self.exit_code, self.extra = code, exit_code, extra or {}


def cli_path() -> Path:
    env = os.environ.get("LOOME_DATA_CLI")
    return Path(env).expanduser() if env else LOOME_ROOT / "core" / "store" / "loome_data.py"


class Data:
    def __init__(self, db: str | None = None, home: Path | None = None, *, no_sync: bool = False):
        self.db = db
        self.is_default_home = (home is None)
        self.no_sync = bool(no_sync) or (home is not None)
        self.cli = cli_path() if home is None else LOOME_ROOT / "core" / "store" / "loome_data.py"
        self.where = (
            {}
            if home is None
            else {"cwd": str(home), "env": {"HOME": str(home), "PATH": os.defpath, "LOOME_RECORDS_SYNC": "0"}, "timeout": 120}
        )

    def run(self, *args: str, stdin: str | None = None):
        cmd = [sys.executable, "-B", str(self.cli)]
        if self.db:
            cmd += ["--db", self.db]
        if self.no_sync and args and args[0] in ("get", "q", "history", "projects"):
            cmd += [args[0], "--no-sync", *args[1:]]
        else:
            if self.no_sync:
                cmd += ["--no-sync"]
            cmd += list(args)
        proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, **self.where)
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

    def add(self, kind: str, data: dict, op_id: str | None = None, key: str | None = None) -> dict:
        args = ["add", kind, "--data", "-"]
        if op_id:
            args += ["--op-id", op_id]
        if key:
            args += ["--key", key]
        res = self.run(*args, stdin=json.dumps(data, ensure_ascii=False))
        if (self.is_default_home and kind == "decision" and isinstance(res, dict)
                and (data.get("supersedes") or data.get("revises")
                     or data.get("status") in ("superseded", "deprecated", "revoked"))):
            try:
                import stale_guardrails
                stale_guardrails.propagate_from_data_write(
                    self, op="add", kind=kind, payload=data, record=res.get("record"),
                )
            except Exception:  # noqa: BLE001 - propagation never breaks store writes
                pass
        return res

    def update(self, ref: str, data: dict, expect_rev: int | None = None, replace: bool = False) -> dict:
        args = ["update", ref, "--data", "-"]
        if expect_rev is not None:
            args += ["--expect-rev", str(expect_rev)]
        if replace:
            args.append("--replace")
        res = self.run(*args, stdin=json.dumps(data, ensure_ascii=False))
        if (self.is_default_home and isinstance(res, dict)
                and (data.get("supersedes") or data.get("revises")
                     or data.get("status") in ("superseded", "deprecated", "revoked"))):
            try:
                import stale_guardrails
                stale_guardrails.propagate_from_data_write(
                    self, op="update", ref=ref, payload=data, record=res.get("record"),
                )
            except Exception:  # noqa: BLE001 - propagation never breaks store writes
                pass
        return res

    def get(self, ref: str) -> dict:
        return self.run("get", ref)

    def get_many(self, refs: list[str]) -> list[dict]:
        """Fetch several records (with links) in one CLI call. Missing refs return error dicts."""
        if not refs:
            return []
        if len(refs) == 1:
            try:
                return [self.run("get", refs[0])]
            except DataError as exc:
                if exc.code == "not_found":
                    return [{"ref": refs[0], "error": exc.code, "message": str(exc)}]
                raise
        try:
            out = self.run("get", *refs)
        except DataError as exc:
            if exc.code == "not_found":
                return [{"ref": r, "error": exc.code, "message": str(exc)} for r in refs]
            raise
        return [out] if isinstance(out, dict) else out

    def q(self, **filters) -> list:
        args = ["q"]
        for key, value in filters.items():
            if value is not None:
                args += [f"--{key.replace('_', '-')}", str(value)]
        return self.run(*args)

    def link(self, src: str, rel: str, dst: str) -> dict:
        res = self.run("link", src, rel, dst)
        if self.is_default_home and rel in ("supersedes", "revises") and isinstance(res, dict) and res.get("changed"):
            try:
                import stale_guardrails
                stale_guardrails.propagate_from_data_write(self, op="link", ref=src, rel=rel, dst=dst)
            except Exception:  # noqa: BLE001 - propagation never breaks store writes
                pass
        return res

    def unlink(self, src: str, rel: str, dst: str) -> dict:
        return self.run("unlink", src, rel, dst)

    def conflicts(self) -> list:
        try:
            return self.run("conflicts")
        except DataError as exc:
            if exc.code == "uninitialized":
                return []
            raise

    def resolve(self, ref: str, data: dict) -> dict:
        return self.run("resolve", ref, "--data", "-", stdin=json.dumps(data, ensure_ascii=False))
