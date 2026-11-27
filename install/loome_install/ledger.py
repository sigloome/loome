"""The install ledger: every file loome installed and every pointer it wrote.

Stored at .loome/install-ledger.json and committed with the install result.
Its content depends only on the source and the target state, so reinstalling
the same source produces a byte-identical ledger.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import pointers
from .common import LEDGER_PATH, LoomeError, dump_json, write_atomic

SCHEMA = 1


def empty() -> dict:
    return {"schema": SCHEMA, "source": None, "files": {}, "pointers": []}


def load(repo: Path) -> dict | None:
    path = repo / LEDGER_PATH
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise LoomeError(f"{LEDGER_PATH} is not valid JSON: {exc}") from exc
    if raw.get("schema") != SCHEMA:
        raise LoomeError(f"{LEDGER_PATH}: unsupported schema {raw.get('schema')!r}")
    files = {}
    for entry in raw.get("files", []):
        files[entry["path"]] = {k: v for k, v in entry.items() if k != "path"}
    return {
        "schema": SCHEMA,
        "source": raw.get("source"),
        "files": files,
        "pointers": list(raw.get("pointers", [])),
    }


def save(repo: Path, ledger: dict) -> None:
    files = [dict(path=p, **ledger["files"][p]) for p in sorted(ledger["files"])]
    ptrs = sorted(ledger["pointers"], key=lambda r: json.dumps(pointers.key(r)))
    out = {"schema": SCHEMA, "source": ledger.get("source"), "files": files, "pointers": ptrs}
    write_atomic(repo / LEDGER_PATH, dump_json(out))
