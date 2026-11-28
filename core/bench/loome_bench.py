#!/usr/bin/env python3
"""loome bench: collect benchmark runs' transcripts for grading.

Commands:
  collect  copy one session's transcript (and its companion files) into the
           active install's state root, tagged with arm, task, trial and
           harness fingerprint, with session metadata and HITL counts.
  list     the collected runs, filtered by arm, task or host.
  export   a tar.gz of selected runs (manifest.jsonl plus the files) for graders.
  metrics  counts for any transcript, without collecting it.

stdout carries one JSON envelope: {"schema": 1, "ok": true, "data": ..., "warnings": []}
or {"schema": 1, "ok": false, "error": {"code", "message"}}.
Exit codes: 0 ok, 1 error, 2 usage.

Python standard library only. Host-specific parsing lives in each adapter's
transcripts port: adapters/<host>/transcripts/transcripts.py.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
EXIT_OK, EXIT_ERROR, EXIT_USAGE = 0, 1, 2
SCHEMA = 1
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_FINGERPRINT = 512


class UsageError(Exception):
    pass


class BenchError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ------------------------------------------------------------------ adapters

def host_names() -> list[str]:
    base = LOOME_ROOT / "adapters"
    return sorted(p.parent.parent.name for p in base.glob("*/transcripts/transcripts.py"))


def load_host(name: str):
    if not ID.match(name):
        raise UsageError(f"bad host name {name!r}")
    path = LOOME_ROOT / "adapters" / name / "transcripts" / "transcripts.py"
    if not path.is_file():
        raise UsageError(f"no transcripts adapter for host {name!r}; known: {', '.join(host_names())}")
    spec = importlib.util.spec_from_file_location(f"loome_transcripts_{name.replace('-', '_')}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def resolve_transcript(args) -> tuple[str, object, Path]:
    """Find (host name, adapter, main transcript path) from --session or --transcript."""
    hosts = [args.host] if args.host else host_names()
    if args.transcript:
        path = Path(args.transcript).expanduser().resolve()
        if not path.is_file():
            raise BenchError("not_found", f"no such transcript: {path}")
        for name in hosts:
            mod = load_host(name)
            if mod.detect(path):
                return name, mod, path
        raise BenchError("unknown_format", f"{path} is not a transcript of {', '.join(hosts)}")
    hits = []
    for name in hosts:
        mod = load_host(name)
        hits += [(name, mod, p.resolve()) for p in mod.locate(args.session, os.environ)]
    if not hits:
        raise BenchError("not_found", f"no transcript found for session {args.session!r}")
    if len(hits) > 1:
        listed = "; ".join(f"{h}: {p}" for h, _, p in hits)
        raise BenchError("ambiguous", f"session {args.session!r} matches several transcripts ({listed}); "
                                      "pass --host or --transcript")
    return hits[0]


# --------------------------------------------------------------- state root

def bench_dir() -> Path:
    sys.path.insert(0, str(LOOME_ROOT / "install"))
    from loome_install.common import LoomeError, active_scope, resolve_state_root  # noqa: E402
    if os.environ.get("LOOME_STATE_ROOT"):
        # Same precedence as resolve_state_root, without needing an install.
        return Path(os.environ["LOOME_STATE_ROOT"]).expanduser().resolve() / "bench"
    scope = active_scope(Path.cwd())
    if scope is None:
        raise BenchError("no_install", "no loome install found here; install loome or set LOOME_STATE_ROOT")
    try:
        root, _ = resolve_state_root(scope)
    except LoomeError as exc:
        raise BenchError("config", str(exc)) from exc
    return root / "bench"


def runs_dir() -> Path:
    return bench_dir() / "runs"


# ------------------------------------------------------------------ helpers

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def check_id(value: str, what: str) -> str:
    if not ID.match(value or ""):
        raise UsageError(f"{what} must match {ID.pattern}, got {value!r}")
    return value


def interruptions(metrics: dict) -> int:
    # eval-loop §11.3: interruptions per task = question rounds + permission prompts.
    return int(metrics.get("question_rounds") or 0) + int(metrics.get("permission_prompts") or 0)


def measure(mod, path: Path) -> dict:
    m = mod.count(path)
    m["interruptions"] = interruptions(m)
    return m


def read_run(run_dir: Path) -> dict | None:
    try:
        rec = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def all_runs() -> list[dict]:
    base = runs_dir()
    if not base.is_dir():
        return []
    runs = [read_run(d) for d in sorted(base.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    return [r for r in runs if r]


def select(runs: list[dict], args) -> list[dict]:
    out = []
    for r in runs:
        if args.arm and r.get("arm") not in args.arm:
            continue
        if args.task and r.get("task") not in args.task:
            continue
        if args.host and r.get("host") not in args.host:
            continue
        out.append(r)
    return out


def summary(r: dict) -> dict:
    m = r.get("metrics") or {}
    return {k: r.get(k) for k in ("run_id", "arm", "task", "trial", "fingerprint", "host", "collected_at")} | {
        "session_id": (r.get("session") or {}).get("session_id"),
        "interruptions": m.get("interruptions"),
        "question_rounds": m.get("question_rounds"),
        "permission_prompts": m.get("permission_prompts"),
        "user_interrupts": m.get("user_interrupts"),
    }


# ----------------------------------------------------------------- commands

def cmd_collect(args) -> tuple[dict, list[str]]:
    check_id(args.arm, "--arm")
    check_id(args.task, "--task")
    if args.trial < 1:
        raise UsageError("--trial must be 1 or more")
    fingerprint = args.fingerprint.strip()
    if not fingerprint or len(fingerprint) > MAX_FINGERPRINT or any(c in fingerprint for c in "\r\n"):
        raise UsageError(f"--fingerprint must be one non-empty line of at most {MAX_FINGERPRINT} characters")
    if args.session:
        check_id(args.session, "--session")
    host, mod, path = resolve_transcript(args)
    meta = mod.describe(path)
    session_id = meta.get("session_id") or path.stem
    if args.session and session_id != args.session:
        raise BenchError("mismatch", f"transcript is session {session_id!r}, not {args.session!r}")
    check_id(session_id, "session id")
    run_id = f"{host}-{session_id}"
    tags = {"arm": args.arm, "task": args.task, "trial": args.trial, "fingerprint": fingerprint}

    files = [(path, path.name)] + list(mod.companions(path))
    listing = [{"path": f"transcript/{rel}", "sha256": sha256_file(src), "bytes": src.stat().st_size}
               for src, rel in files]
    base = runs_dir()
    final = base / run_id
    warnings = []
    old = read_run(final) if final.exists() else None
    if final.exists() and old is None:
        raise BenchError("corrupt", f"{final} exists but has no readable run.json; move it aside first")
    if old:
        old_tags = {k: old.get(k) for k in tags}
        if old_tags != tags:
            raise BenchError("conflict", f"session already collected as {run_id} with other tags {old_tags}")
        if old.get("files") == listing:
            return {"run_id": run_id, "status": "unchanged", "path": str(final)}, warnings
        warnings.append("transcript changed since the last collect (session resumed?); copy refreshed")

    record = {"schema": SCHEMA, "run_id": run_id, **tags, "host": host,
              "collected_at": now(), "source": str(path), "session": meta,
              "files": listing, "metrics": measure(mod, path)}
    base.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{run_id}.", dir=base))
    try:
        for src, rel in files:
            dest = stage / "transcript" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        # The source may still be written to; hash what was actually copied.
        for entry in listing:
            copied = stage / entry["path"]
            entry["sha256"], entry["bytes"] = sha256_file(copied), copied.stat().st_size
        record["metrics"] = measure(mod, stage / "transcript" / path.name)
        (stage / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n",
                                        encoding="utf-8")
        if final.exists():
            retired = base / f".{run_id}.old-{os.getpid()}"
            final.rename(retired)
            stage.rename(final)
            shutil.rmtree(retired, ignore_errors=True)
        else:
            stage.rename(final)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    status = "refreshed" if old else "collected"
    return {"run_id": run_id, "status": status, "path": str(final), **summary(record)}, warnings


def cmd_list(args) -> tuple[list, list[str]]:
    return [summary(r) for r in select(all_runs(), args)], []


def cmd_export(args) -> tuple[dict, list[str]]:
    out = Path(args.out).expanduser().resolve()
    if not out.name.endswith((".tar.gz", ".tgz")):
        raise UsageError("--out must end in .tar.gz or .tgz")
    if out.exists() and not args.force:
        raise BenchError("exists", f"{out} already exists; pass --force to replace it")
    runs = select(all_runs(), args)
    if not runs:
        raise BenchError("empty", "no collected runs match the filters")
    base = runs_dir()
    warnings = []
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    try:
        with tarfile.open(tmp, "w:gz") as tar:
            manifest = io.BytesIO()
            for r in runs:
                manifest.write((json.dumps(r, ensure_ascii=False) + "\n").encode("utf-8"))
            data = manifest.getvalue()
            info = tarfile.TarInfo("manifest.jsonl")
            info.size, info.mtime = len(data), int(time.time())
            tar.addfile(info, io.BytesIO(data))
            for r in runs:
                run_dir = base / r["run_id"]
                tar.add(run_dir / "run.json", arcname=f"runs/{r['run_id']}/run.json")
                if args.metadata_only:
                    continue
                for entry in r.get("files") or []:
                    src = run_dir / entry["path"]
                    if not src.is_file() or sha256_file(src) != entry["sha256"]:
                        warnings.append(f"{r['run_id']}: {entry['path']} is missing or changed since collect")
                    if src.is_file():
                        tar.add(src, arcname=f"runs/{r['run_id']}/{entry['path']}")
        os.replace(tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {"path": str(out), "runs": len(runs), "metadata_only": args.metadata_only}, warnings


def cmd_metrics(args) -> tuple[dict, list[str]]:
    if args.session:
        check_id(args.session, "--session")
    host, mod, path = resolve_transcript(args)
    return {"host": host, "transcript": str(path), "session": mod.describe(path),
            "metrics": measure(mod, path)}, []


# ---------------------------------------------------------------------- cli

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="loome bench", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    def source(sp):
        g = sp.add_mutually_exclusive_group(required=True)
        g.add_argument("--session", help="host session id; the transcript is looked up in the host's home")
        g.add_argument("--transcript", help="path to the session transcript")
        sp.add_argument("--host", help="adapter name (default: try every adapter with a transcripts port)")

    c = sub.add_parser("collect", help="copy one session's transcript into the state root")
    source(c)
    c.add_argument("--arm", required=True, help="harness arm, e.g. workspace or loome")
    c.add_argument("--task", required=True, help="benchmark task id")
    c.add_argument("--trial", type=int, default=1, help="repeat number k (default 1)")
    c.add_argument("--fingerprint", required=True, help="harness fingerprint of the arm")

    def filters(sp):
        sp.add_argument("--arm", action="append")
        sp.add_argument("--task", action="append")
        sp.add_argument("--host", action="append")

    ls = sub.add_parser("list", help="list collected runs")
    filters(ls)

    e = sub.add_parser("export", help="write selected runs to a tar.gz for graders")
    filters(e)
    e.add_argument("--out", required=True, help="output .tar.gz path")
    e.add_argument("--metadata-only", action="store_true", help="only run.json files, no transcripts")
    e.add_argument("--force", action="store_true", help="replace an existing output file")

    m = sub.add_parser("metrics", help="count interruptions and permission prompts in one transcript")
    source(m)
    return p


COMMANDS = {"collect": cmd_collect, "list": cmd_list, "export": cmd_export, "metrics": cmd_metrics}


def emit(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def main(argv=None) -> int:
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code == 0 else EXIT_USAGE
    try:
        data, warnings = COMMANDS[args.cmd](args)
    except UsageError as exc:
        emit({"schema": SCHEMA, "ok": False, "error": {"code": "usage", "message": str(exc)}})
        return EXIT_USAGE
    except BenchError as exc:
        emit({"schema": SCHEMA, "ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return EXIT_ERROR
    emit({"schema": SCHEMA, "ok": True, "data": data, "warnings": warnings})
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
