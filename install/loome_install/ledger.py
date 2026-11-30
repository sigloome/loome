"""The install ledger: hash and owner of every file copied into the install root.

Stored at <root>/install-ledger.json (committed with a repo install). Paths are
relative to the install root. Host pointers are not recorded here; they are
stateless (see pointers.py). The ledger depends only on the source and the
install root's content, so reinstalling the same source is byte-identical.
"""

from __future__ import annotations

import json

from .common import LoomeError, Scope, dump_json, write_atomic

SCHEMA = 1


def empty() -> dict:
    return {"schema": SCHEMA, "source": None, "files": {}}


def load(scope: Scope) -> dict | None:
    path = scope.ledger
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise LoomeError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise LoomeError(f"{path}: unsupported ledger format")
    raw_schema = raw.get("schema")
    if raw_schema != SCHEMA or "pointers" in raw or not isinstance(raw.get("files", []), list):
        migratable = (
            raw_schema is None
            or (isinstance(raw_schema, int) and not isinstance(raw_schema, bool) and 0 <= raw_schema <= SCHEMA)
        )
        hint = "; run `loome migrate layout` to upgrade" if migratable else ""
        raise LoomeError(f"{path}: unsupported ledger format{hint}")
    files = {e["path"]: {k: v for k, v in e.items() if k != "path"} for e in raw.get("files", [])}
    out = {"schema": SCHEMA, "source": raw.get("source"), "files": files}
    if raw.get("permission_record"):
        out["permission_record"] = True
    return out


def save(scope: Scope, ledger: dict) -> None:
    files = [dict(path=p, **ledger["files"][p]) for p in sorted(ledger["files"])]
    out = {"schema": SCHEMA, "source": ledger.get("source"), "files": files}
    if ledger.get("permission_record"):
        # This install keeps a record of the permission rules it wrote (pointers.py).
        out["permission_record"] = True
    write_atomic(scope.ledger, dump_json(out))
