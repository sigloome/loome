#!/usr/bin/env python3
"""A JSON-file stand-in for `loome data`, used only until core/store/loome_data.py is installed.

It implements the subset the delivery workflow needs (init, add, update, get, q,
link, unlink) with the same arguments, record view and envelope as the real CLI
(core/store/README.md). It keeps no version DAG and cannot merge; the real store
replaces it. Python standard library only.
"""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]

KINDS = {"decision": ("dec", "D"), "iteration": ("it", "IT"), "task": ("task", "T"),
         "release": ("rel", "R"), "research": ("res", "RS"), "intake": ("in", "IN"),
         "note": ("note", "N")}
PREFIX_KIND = {p: k for k, (p, _) in KINDS.items()}
WORK_STATES = ("draft", "ready", "in_progress", "verifying", "released", "done", "cancelled")
STATES = {"iteration": WORK_STATES, "task": WORK_STATES, "decision": ("proposed", "decided", "rejected")}
DEFAULT_STATE = {"iteration": "draft", "task": "draft", "decision": "proposed"}
EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_CONFLICT = 0, 1, 2, 3


class ShimError(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.extra = code, extra


class UsageError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        emit({"schema": 1, "ok": False, "error": {"code": "usage", "message": message}})
        raise SystemExit(EXIT_USAGE)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def uuid7():
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    value = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | (rand >> 68 & 0xFFF) << 64 | 0b10 << 62 | rand & ((1 << 62) - 1)
    return uuid.UUID(int=value)


def kind_of(ident):
    return PREFIX_KIND.get(ident.split("-", 1)[0]) if isinstance(ident, str) and "-" in ident else None


def alias_of(ident):
    return f"{KINDS[kind_of(ident)][1]}-{ident.replace('-', '')[-8:]}"


def validate(kind, data):
    if not isinstance(data, dict):
        raise ShimError("invalid", "record data must be a JSON object")
    out = dict(data)
    if not isinstance(out.get("title"), str) or not out["title"].strip():
        raise ShimError("invalid", "record needs a non-empty title")
    if kind in STATES:
        out.setdefault("status", DEFAULT_STATE[kind])
        if out["status"] not in STATES[kind]:
            raise ShimError("invalid", f"{kind} status must be one of {', '.join(STATES[kind])}")
    for key in ("projects", "scopes", "topics", "legacy", "repos"):
        if key in out:
            value = [out[key]] if isinstance(out[key], str) else out[key]
            if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
                raise ShimError("invalid", f"{key} must be a list of strings")
            out[key] = value
    for scope in out.get("scopes", []):
        if ":" not in scope:
            raise ShimError("invalid", f"scope {scope!r} must be <repo>:<path glob>")
    parent = out.get("parent")
    if parent is not None:
        if kind != "task":
            raise ShimError("invalid", "only tasks have a parent iteration")
        if kind_of(parent) != "iteration":
            raise ShimError("invalid", "task parent must be an iteration ID")
    return out


def matches_path(scopes, path):
    repo, _, rel = path.partition(":")
    for scope in scopes:
        s_repo, _, glob = scope.partition(":")
        if s_repo == repo and (fnmatch.fnmatchcase(rel, glob) or glob in ("", "**")):
            return True
    return False


class Store:
    """All records in one JSON file, written atomically under an exclusive lock."""

    def __init__(self, path: Path):
        self.path = path
        self.state = None

    @contextmanager
    def tx(self, write: bool):
        if not self.path.exists():
            raise ShimError("uninitialized", f"no data store at {self.path}; run `loome data init`")
        with open(str(self.path) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
            yield self
            if write:
                fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self.state, fh, ensure_ascii=False, sort_keys=True)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)

    # -- lookups
    def resolve(self, ref):
        recs = self.state["records"]
        if ref in recs:
            return ref
        cands = {i for i, r in recs.items() if r["alias"].lower() == str(ref).lower()}
        if not cands:
            cands = {i for i, r in recs.items() if ref in r["data"].get("legacy", [])}
        if not cands and len(ref) >= 6:
            cands = {i for i in recs if i.startswith(ref)}
        if not cands:
            raise ShimError("not_found", f"no record matches {ref!r}")
        if len(cands) > 1:
            raise ShimError("ambiguous", f"{ref!r} matches {len(cands)} records", candidates=sorted(cands))
        return cands.pop()

    def view(self, ident):
        r = self.state["records"][ident]
        return {"id": ident, "kind": r["kind"], "alias": r["alias"], "rev": r["rev"], "head": r["head"],
                "updated_at": r["at"], "data": r["data"], "conflicts": []}

    def links(self):
        return self.state["links"]

    def links_of(self, ident):
        out = [{"rel": l["rel"], "dst": l["dst"]} for l in self.links() if l["src"] == ident]
        inc = [{"rel": l["rel"], "src": l["src"]} for l in self.links() if l["dst"] == ident]
        return {"out": out, "in": inc}

    # -- writes
    def put(self, ident, kind, data, rev):
        prev = self.state["records"].get(ident)
        parents = [prev["head"]] if prev else []
        head = hashlib.sha256(canonical({"id": ident, "kind": kind, "data": data, "rev": rev,
                                         "parents": parents}).encode()).hexdigest()
        versions = (prev.get("versions", []) + [self.version(ident, prev)]) if prev else []
        self.state["records"][ident] = {"kind": kind, "alias": alias_of(ident), "rev": rev, "head": head,
                                        "at": now(), "data": data, "parents": parents, "versions": versions}

    @staticmethod
    def version(ident, r):
        return {"hash": r["head"], "id": ident, "kind": r["kind"], "parents": r.get("parents", []),
                "rev": r["rev"], "data": r["data"], "device": "shim", "at": r["at"]}

    def history(self, ref):
        ident = self.resolve(ref)
        r = self.state["records"][ident]
        return r.get("versions", []) + [self.version(ident, r)]

    def idempotent(self, op_id, payload, fn):
        if not op_id:
            return fn()
        digest = hashlib.sha256(canonical(payload).encode()).hexdigest()
        prior = self.state["ops"].get(op_id)
        if prior:
            if prior["digest"] != digest:
                raise ShimError("conflict", f"op-id {op_id} was already used with different content")
            return dict(prior["result"], replayed=True)
        result = fn()
        self.state["ops"][op_id] = {"digest": digest, "result": result}
        return result

    def check_parent(self, data):
        if data.get("parent") and data["parent"] not in self.state["records"]:
            raise ShimError("invalid", f"parent iteration {data['parent']} does not exist")

    def add(self, kind, data, op_id):
        def run():
            clean = validate(kind, data)
            self.check_parent(clean)
            ident = f"{KINDS[kind][0]}-{uuid7()}"
            self.put(ident, kind, clean, 1)
            return {"created": True, "record": self.view(ident)}
        return self.idempotent(op_id, {"op": "add", "kind": kind, "data": data}, run)

    def update(self, ref, changes, expect_rev, replace, op_id):
        def run():
            ident = self.resolve(ref)
            rec = self.state["records"][ident]
            if expect_rev is not None and rec["rev"] != expect_rev:
                raise ShimError("conflict", f"{ident} is at rev {rec['rev']}, not {expect_rev}",
                                current_rev=rec["rev"], current=self.view(ident))
            merged = dict(changes) if replace else {**rec["data"], **changes}
            merged = {k: v for k, v in merged.items() if v is not None}
            clean = validate(rec["kind"], merged)
            self.check_parent(clean)
            if clean == rec["data"]:
                return {"changed": False, "record": self.view(ident)}
            self.put(ident, rec["kind"], clean, rec["rev"] + 1)
            return {"changed": True, "record": self.view(ident)}
        return self.idempotent(op_id, {"op": "update", "ref": ref, "changes": changes,
                                       "expect_rev": expect_rev, "replace": replace}, run)

    def link(self, src_ref, rel, dst_ref, remove):
        src = self.resolve(src_ref)
        external = ("://" in dst_ref or dst_ref.startswith("repo:")) and not kind_of(dst_ref)
        dst = dst_ref if external else self.resolve(dst_ref)
        key = {"src": src, "rel": rel, "dst": dst}
        present = key in self.links()
        if remove == present:
            if remove:
                self.links().remove(key)
            else:
                self.links().append(key)
            return {"changed": True, "link": key}
        return {"changed": False, "link": key}

    def query(self, kind, project, status, linked, rel, text, path=None):
        superseded = {l["dst"] for l in self.links() if l["rel"] == "supersedes"}
        linked_ids = None
        if linked:
            target = self.resolve(linked)
            linked_ids = set()
            for l in self.links():
                if rel and l["rel"] != rel:
                    continue
                if l["src"] == target:
                    linked_ids.add(l["dst"])
                if l["dst"] == target:
                    linked_ids.add(l["src"])
        out = []
        for ident, r in sorted(self.state["records"].items()):
            d = r["data"]
            if (kind and r["kind"] != kind) or ident in superseded:
                continue
            if linked_ids is not None and ident not in linked_ids:
                continue
            if project and project != d.get("project") and project not in d.get("projects", []):
                continue
            if status and d.get("status") != status:
                continue
            if path and not matches_path(d.get("scopes", []), path):
                continue
            if text and text.lower() not in (d.get("title", "") + "\n" + str(d.get("body", ""))).lower():
                continue
            out.append(self.view(ident))
        return out


def default_path():
    env = os.environ.get("LOOME_DATA_DB")
    if env:
        return Path(env).expanduser()
    sys.path.insert(0, str(LOOME_ROOT / "install"))
    from loome_install.common import active_scope, resolve_state_root  # noqa: E402
    scope = active_scope(Path.cwd())
    if scope is None:
        raise UsageError("no loome install found; pass --db or set LOOME_DATA_DB")
    root, _ = resolve_state_root(scope)
    return root / "data" / "loome-shim.json"


def fields_from(a):
    data = {}
    if a.data:
        text = sys.stdin.read() if a.data == "-" else (
            Path(a.data[1:]).read_text(encoding="utf-8") if a.data.startswith("@") else a.data)
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise UsageError(f"--data is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise UsageError("--data must be a JSON object")
    for item in a.set or []:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise UsageError(f"--set expects key=value, got {item!r}")
        try:
            data[key] = json.loads(value)
        except ValueError:
            data[key] = value
    for name in ("title", "status", "project", "parent"):
        if getattr(a, name, None) is not None:
            data[name] = getattr(a, name)
    return data


def parser():
    p = Parser(prog="loome data (shim)")
    p.add_argument("--db")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    for name in ("add", "update"):
        s = sub.add_parser(name)
        if name == "add":
            s.add_argument("kind", choices=sorted(KINDS))
        else:
            s.add_argument("ref")
            s.add_argument("--expect-rev", type=int)
            s.add_argument("--replace", action="store_true")
        for flag in ("--title", "--status", "--project", "--parent", "--data", "--op-id"):
            s.add_argument(flag)
        s.add_argument("--set", action="append")
        s.add_argument("--dry-run", action="store_true")
    g = sub.add_parser("get")
    g.add_argument("ref")
    g.add_argument("--fields")
    q = sub.add_parser("q")
    q.add_argument("--kind", choices=sorted(KINDS))
    for flag in ("--project", "--status", "--linked", "--rel", "--text", "--fields", "--path"):
        q.add_argument(flag)
    q.add_argument("--include-superseded", action="store_true")
    h = sub.add_parser("history")
    h.add_argument("ref")
    for name in ("link", "unlink"):
        s = sub.add_parser(name)
        s.add_argument("src")
        s.add_argument("rel")
        s.add_argument("dst")
        s.add_argument("--dry-run", action="store_true")
    return p


def run(a):
    path = Path(a.db).expanduser() if a.db else default_path()
    if a.cmd == "init":
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(canonical({"schema": 1, "records": {}, "links": [], "ops": {}}), encoding="utf-8")
            os.chmod(path, 0o600)
        return {"db": str(path), "device": "shim"}
    store = Store(path)
    write = a.cmd in ("add", "update", "link", "unlink") and not getattr(a, "dry_run", False)
    with store.tx(write):
        if a.cmd == "add":
            return store.add(a.kind, fields_from(a), a.op_id)
        if a.cmd == "update":
            return store.update(a.ref, fields_from(a), a.expect_rev, a.replace, a.op_id)
        if a.cmd == "get":
            ident = store.resolve(a.ref)
            return {**store.view(ident), "links": store.links_of(ident)}
        if a.cmd == "q":
            return store.query(a.kind, a.project, a.status, a.linked, a.rel, a.text, a.path)
        if a.cmd == "history":
            return store.history(a.ref)
        return store.link(a.src, a.rel, a.dst, remove=a.cmd == "unlink")


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        data = run(a)
    except UsageError as exc:
        emit({"schema": 1, "ok": False, "error": {"code": "usage", "message": str(exc)}})
        return EXIT_USAGE
    except ShimError as exc:
        emit({"schema": 1, "ok": False, "error": {"code": exc.code, "message": str(exc), **exc.extra}})
        return EXIT_CONFLICT if exc.code == "conflict" else EXIT_ERROR
    emit({"schema": 1, "ok": True, "data": data, "warnings": ["data shim: core/store is not installed yet"]})
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
