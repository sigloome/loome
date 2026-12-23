"""Stop control: issue bindings, stop records and the stop classifier (docs/design/stop-control.md).

Standard library only, no network, no model call: the stop-judgement hook imports this on every
turn end, so it stays small and lazy. Bindings and turn state live under `<state-root>/data/stops/`,
hook logs and indexes under `<state-root>/stops/` (directories 0700, files 0600), and modes in
`<state-root>/config/stop-control.json`.

An issue run may stop for two reasons only: `done` (its acceptance criteria hold) or
`hitl:<gate>` (a hard gate of core/rules/asking-the-user.md). Every other stop is
`avoidable:<cause>`; what rules cannot tell is `uncertain:<cause>` and is only recorded.

The classifier reads structure, never wording (decision "harness forbids enumerating
natural-language copy"): a gate declared in protocol syntax (`[hitl:<gate>]`), the command
class of a named command, and the shape of the ask as the host adapter's `stops/shapes.json`
describes it (an app action, one go-ahead button, an option marked as recommended), the issue's pause flag, its open HITL items and its criteria.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
import sqlite3
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from .run_store import RunStore, default_db_path

DIRNAME = "stops"
ISSUES_FILE = "issues.json"
RECORDS_FILE = "records.jsonl"
TURNS_FILE = "turns.json"
INDEX_FILE = "index.json"   # the issues of the record store, written by `stops index`
AUTO_FILE = "auto.json"     # sessions automatic binding could not place, and when it last tried
INDEX_TTL_S = 600
AUTO_RETRY_S = 600
MIN_KEY_LEN = 6             # a shorter issue key is not trusted as a token of a branch or directory name
CLOSED_STATUSES = ("done", "cancelled", "released", "declined", "duplicate", "archived")
PROMPTED_FILE = "prompted.json"  # sessions whose first prompt was already looked at
PROMPTED_TTL_S = 30 * 86400
PROMPT_SCAN_CHARS = 20000
SOURCES = ("hand", "auto", "inherited", "declared", "prompt_key")
CONFIG_REL = ("config", "stop-control.json")
MODES = ("observe", "enforce")
CAUSES = ("continue", "adopt_recommendation", "idle")  # the avoidable causes; each has a mode
ISSUE_STATUSES = ("draft", "ready", "done")
HANDOFF_STAGES = ("delegated", "pending_dispatch")
HANDOFF_SILENT_S = 2 * 3600  # no report for this long after a handoff: the owner must check the worker
WORK_STAGES = ("working", *HANDOFF_STAGES, "failed", "fixed", "passed", "blocked", "done")
BOUNCE_TTL_S = 6 * 3600  # a bounce mark older than this belongs to a turn that never ended
MAX_RECORDS_BYTES = 8 * 1024 * 1024

# Hard gates. A declared gate outside this list is still a gate (`other`): passing a question
# to the user is the safe direction.
GATES = (
    "delete", "outbound", "deploy", "shared_branch", "db_write", "credentials", "permission",
    "user_pause", "decision_conflict", "decision", "acceptance", "physical", "open_item", "other",
)
DECLARED_RE = re.compile(r"\[hitl:([a-z][a-z0-9_]{0,40})\]", re.I)
_B = r"(?<![\w.-])"  # start of a command word
_GIT = _B + r"git(?:\s+(?:-[Cc]\s+\S+|--no-pager|-p))*\s+"

# Command classes (command syntax, not prose), searched anywhere in the text of an ask: quoted or
# not, behind a wrapper, an env assignment, a path or a pipe. First match wins. A miss is possible
# (the list cannot be complete), so a bounce never claims the step is safe: it asks the agent to
# decide and to declare the gate.
COMMAND_GATES: tuple[tuple[str, re.Pattern], ...] = tuple((gate, re.compile(pat, re.I)) for gate, pat in (
    ("credentials", r"(?<![\w-])(secrets\.env|\.env(\.[\w-]+)?|id_(rsa|ed25519))(?![\w-])"
                    + "|" + _B + r"(gh|glab)\s+auth\b|" + _B + r"aws\s+configure\b|" + _B + r"ssh-keygen\b"
                    + "|" + _B + r"security\s+\S*-(generic|internet)-password\b"),
    ("permission", _B + r"(sudo|chmod|chown|launchctl)\s|settings(\.local)?\.json\b|permissions\.json\b"),
    ("shared_branch", _GIT + r"(push|merge)\b(?!-)|" + _B + r"(gh\s+pr|glab\s+mr)\s+merge\b"),
    ("outbound", _B + r"(gh|glab)\s+(pr|mr|issue|release)\s+(create|comment|edit|close|review)\b"
                 + "|" + _B + r"(gh|glab)\s+api\s.*(-X|--method)\s*(POST|PUT|PATCH|DELETE)\b"
                 + "|" + _B + r"(npm|pnpm|yarn|cargo)\s+publish\b|" + _B + r"twine\s+upload\b"),
    ("deploy", _B + r"kubectl\s+(apply|delete|rollout|scale|patch)\b"
               + "|" + _B + r"helm\s+(install|upgrade|uninstall|rollback)\b|" + _B + r"terraform\s+(apply|destroy)\b"
               + "|" + _B + r"docker\s+push\b|" + _B + r"(fly|flyctl|vercel|netlify|gcloud|aws|az)\s[^\n`]*\bdeploy\b"
               + "|" + _B + r"aws\s+s3\s[^\n`]*--delete\b"),
    ("db_write", r"\b(insert\s+into|update\s+\S+\s+set|delete\s+from|drop\s+(table|database|index|schema)"
                 r"|alter\s+table|truncate\s+table|create\s+(table|index|database))\b"
                 + "|" + _B + r"(alembic\s+(upgrade|downgrade)|prisma\s+migrate|flyway\s+migrate|liquibase\s+update)\b"
                 r"|\b(manage\.py\s+migrate|db:migrate)\b|" + _B + r"(psql|mysql|sqlite3|mongosh|redis-cli)\s"),
    ("delete", _B + r"(rm|unlink|rmdir)(?![\w.-])|" + _B + r"find\s[^\n`]*\s-delete\b"
               + "|" + _GIT + r"(clean\s+-\w*f|reset\s+--hard|branch\s+-D)"),
))

RULES = {
    "continue": "HITL-3",
    "adopt_recommendation": "HITL-4",
    "idle": "HITL-5",
}


class StopsError(Exception):
    """`code` is "usage" (bad input), "invalid" (bad state) or "conflict"."""

    def __init__(self, message: str, code: str = "invalid", **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra


# -- small private files ------------------------------------------------------------------------


def stops_dir(sr: Path | str) -> Path:
    return Path(sr) / DIRNAME


def _work_dir(sr: Path | str) -> Path:
    """State written by sandboxed project commands shares the existing local data root."""
    return Path(sr) / "data" / DIRNAME


def _read_work(sr: Path | str, name: str, default: dict) -> dict:
    """Read the previous location until the first write of each file. Never mask a broken upgrade."""
    for path in (_work_dir(sr) / name, stops_dir(sr) / name):
        try:
            if path.is_symlink():
                raise StopsError(f"unexpected link in stop state {path}; check the file before writing")
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise StopsError(f"cannot read stop state {path}; recover the file before writing") from exc
        if not isinstance(data, dict):
            raise StopsError(f"invalid stop state {path}; recover the file before writing")
        return data
    return default


def config_path(sr: Path | str) -> Path:
    return Path(sr).joinpath(*CONFIG_REL)


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _write_private(path: Path, text: str, private_parent: bool = True) -> None:
    if private_parent:
        _private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


class _Lock:
    def __init__(self, sr: Path | str):
        self.path = _private_dir(_work_dir(sr)) / ".lock"

    def __enter__(self):
        self.fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


def now_iso(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_s(value: Any, now: dt.datetime | None = None) -> float | None:
    try:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return ((now or dt.datetime.now(dt.timezone.utc)) - t).total_seconds()


# -- modes ------------------------------------------------------------------------------------------


def load_modes(sr: Path | str) -> dict[str, str]:
    """Mode per avoidable cause; anything missing or invalid is `observe`."""
    raw = _read_json(config_path(sr), {}).get("modes")
    raw = raw if isinstance(raw, dict) else {}
    return {c: raw[c] if raw.get(c) in MODES else "observe" for c in CAUSES}


def set_mode(sr: Path | str, cause: str, mode: str) -> dict[str, str]:
    if cause not in CAUSES or mode not in MODES:
        raise StopsError(f"expected a cause ({', '.join(CAUSES)}) and a mode ({', '.join(MODES)})", "usage")
    path = config_path(sr)
    path.parent.mkdir(parents=True, exist_ok=True)  # the shared config directory keeps its own mode
    with _Lock(sr):
        data = _read_json(path, {})
        modes = data.get("modes") if isinstance(data.get("modes"), dict) else {}
        modes[cause] = mode
        data["modes"] = modes
        _write_private(path, json.dumps(data, indent=2, sort_keys=True) + "\n", private_parent=False)
    return load_modes(sr)


# -- issues and bindings ----------------------------------------------------------------------------


def load_issues(sr: Path | str) -> dict[str, dict]:
    """Never turn a read error into an empty store that the next writer can overwrite."""
    data = _read_work(sr, ISSUES_FILE, {"schema": 1, "issues": {}})
    issues = data.get("issues") if data.get("schema") == 1 else None
    if not isinstance(issues, dict) or any(
            not isinstance(i, dict) or i.get("ref") != ref or i.get("status") not in ISSUE_STATUSES
            or not isinstance(i.get("sessions"), list) or not isinstance(i.get("criteria"), list)
            for ref, i in issues.items()):
        raise StopsError(f"invalid stop state in {ISSUES_FILE}; recover it before writing")
    return issues


def _save_issues(sr: Path | str, issues: dict[str, dict]) -> None:
    _write_private(_work_dir(sr) / ISSUES_FILE, json.dumps({"schema": 1, "issues": issues}, ensure_ascii=False, indent=1))


def _issue(issues: dict, ref: str, create: bool = False) -> dict:
    if not isinstance(ref, str) or not ref.strip():
        raise StopsError("an issue ref is required", "usage")
    ref = ref.strip()
    if ref not in issues:
        if not create:
            raise StopsError(f"issue {ref} is not known to stop control; bind a session or set its criteria first",
                             "invalid")
        issues[ref] = {"ref": ref, "status": "draft", "criteria": [], "paused": False, "sessions": [],
                       "created_at": now_iso()}
    return issues[ref]


def normalize_criteria(items: Any) -> list[dict]:
    """[{id: ACn, text, met}] from strings or {id, text|title} objects, numbered by position."""
    out, seen = [], set()
    for i, c in enumerate(x for x in (items or []) if isinstance(x, (str, dict))):
        if isinstance(c, dict):
            cid = str(c.get("id") or "").upper()
            text = str(c.get("text") or c.get("title") or c.get("check") or "").strip()
        else:
            cid, text = "", c.strip()
        cid = cid if re.fullmatch(r"AC\d+", cid) else f"AC{i + 1}"
        if not text or cid in seen:
            continue
        seen.add(cid)
        out.append({"id": cid, "text": text[:500], "met": False})
    return out


def safe_session(session) -> bool:
    """Only tokens safe to insert into the registration command in trusted hook context."""
    return isinstance(session, str) and session != "unknown" and bool(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._:-]{0,191}", session))


def host_values(name: str, adapters_root: Path | None = None, env: dict | None = None) -> list[str]:
    """IDs exported by installed adapters. A nested host can inherit more than one."""
    root = adapters_root or Path(os.environ.get("LOOME_ADAPTERS_ROOT") or Path(__file__).resolve().parents[2] / "adapters")
    env = os.environ if env is None else env
    values = []
    for path in sorted(Path(root).glob("*/stops/shapes.json")):
        var = _read_json(path, {}).get(name)
        if isinstance(var, str) and var and env.get(var):
            values.append(env[var])
    return values


def work_session(sr, explicit):
    """A worker must not accidentally act on a different session by copying its command."""
    exported = set(host_values("session_id_env"))
    session = explicit or (next(iter(exported)) if len(exported) == 1 else None)
    turns = _turns(sr)
    if not safe_session(session) or (not explicit and any(session in t.get("inherited", []) for t in turns.values())):
        raise StopsError("pass --session with the ID from the current session hook", "usage")
    inherited = exported - {session}
    if inherited and inherited != set(turns.get(session, {}).get("inherited", [])):
        raise StopsError("the supplied session does not match this host's current session", "usage")
    return session


def managed_run(sr, session, found):
    binding = (found or {}).get("binding") or {}
    ids = dict.fromkeys([session, binding.get("desktop_session"), *binding.get("ids", [])])
    return bool((found or {}).get("via") == "run_store" or str(binding.get("auto", "")).startswith("run_")
                or any(_session_run(sr, sid) for sid in ids if sid))


def owns_work(issue, binding):
    """An issue match alone never turns a reporting worker into the delivery owner."""
    work = issue.get("work")
    return not work or (not work.get("closed") and work["role"] == "owner"
                        and work["owner"] in (binding or {}).get("ids", []))


def work_rows(sr, *, ref=None, project=None, include_done=False):
    """Local progress view. Detailed evidence is available only on an explicit issue lookup."""
    rows = []
    for key, issue in load_issues(sr).items():
        work = issue.get("work")
        if not work or (ref and key != ref) or (project and work.get("project") != project):
            continue
        if not include_done and (is_done(issue) or work.get("closed")):
            continue
        row = {k: work.get(k) for k in ("title", "parent", "stage", "pending", "gate", "role")}
        row.update(ref=key, paused=issue["paused"], updated_at=issue["updated_at"],
                   remaining=[c["id"] for c in unmet(issue)], sessions=sum(len(b["ids"]) for b in issue["sessions"]))
        if ref:
            row.update(evidence=work.get("evidence", {}), criteria=issue["criteria"],
                       owner=work["owner"], bindings=issue["sessions"])
        if work.get("closed"):
            row["closed"] = work["closed"]
        rows.append(row)
    return sorted(rows, key=lambda row: row["updated_at"], reverse=True)


@contextmanager
def edit_work(sr, session, *, dry_run, handoff=False):
    """Serialize owner checks and changes across CLI calls. Dry runs never create the lock file."""
    with (_Lock(sr) if not dry_run else nullcontext()):
        issues = load_issues(sr)
        yield issues
        if not dry_run:
            _save_issues(sr, issues)
            turns = _turns(sr)
            if handoff:
                # Yield only this owner turn. The next track/progress renews work.
                turn = turns.setdefault(session, {})
                turn.pop("awaiting_work", None)
                turn.update(handed_off=True, at=now_iso())
                _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(turns))
            elif session in turns:
                marks = [turns[session].pop(key, None) for key in ("awaiting_work", "handed_off")]
                if any(marks):
                    _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(turns))


def track(issues, ref, item, parent, session, role, criteria, *, project=None, dry_run=False):
    """Register one delivery owner. Other sessions may contribute evidence without taking ownership."""
    issue = _issue(issues, ref, create=True)
    work = issue.get("work")
    if issue["status"] == "done" or issue["paused"]:
        raise StopsError(f"{ref} is done or paused; check the task before resuming")
    if work and work["id"] != item["id"]:
        raise StopsError(f"ambiguous issue number {ref}; check the task identity")
    if issue["criteria"] and normalize_criteria(issue["criteria"]) != criteria:
        raise StopsError(f"the acceptance checks for {ref} differ; review the issue before changing them")
    if role == "worker":
        if not work or work["owner"] == session or work["role"] != "owner":
            raise StopsError("a worker needs a separate owner already tracking this issue")
    elif work and (work["owner"] != session or work["role"] != role):
        raise StopsError("another session or scope owns this issue; use --role worker or a separate child task")
    for other in issues.values():
        for b in list(other["sessions"]):
            if session not in b["ids"]:
                continue
            if other is not issue and (binding_source(b) == "hand" or
                    (other.get("work", {}).get("owner") == session and other["status"] != "done")):
                raise StopsError(f"session already bound to {other['ref']}")
            if other is issue and b.get("role") == role:
                return {"ref": ref, "role": role, "criteria": issue["criteria"], "stage": work["stage"],
                        "dry_run": dry_run}
            b["ids"].remove(session)
            if not b["ids"] and not b.get("cwd"):
                other["sessions"].remove(b)
    if not work:
        issue["work"] = work = {"id": item["id"], "parent": parent, "title": item["data"]["title"],
                                "alias": item["alias"], "local_checks": not item["data"].get("acceptance"),
                                "project": item["data"].get("project") or project, "role": role, "owner": session,
                                "stage": "working", "pending": {}, "evidence": {}}
    issue.update(status="ready", criteria=issue["criteria"] or criteria, updated_at=now_iso())
    issue["sessions"].append({"ids": [session], "declared": True, "cwd": None, "role": role,
                              "bound_at": issue["updated_at"]})
    return {"ref": ref, "role": role, "criteria": issue["criteria"], "stage": work["stage"], "dry_run": dry_run}


def progress(issues, ref, record_id, session, args):
    """Advance only this work item's local checks. No business work item or release is closed here."""
    stage, case, proof = args.stage, args.case, args.evidence.strip()
    if not proof or len(proof) > 500 or not re.fullmatch(r"[\w.-]{1,96}", case):
        raise StopsError("provide a short proof (1-500 characters) and a case ID (1-96 letters, digits, _ . -)", "usage")
    if (stage == "blocked") != bool(args.gate):
        raise StopsError("use --gate exactly when --stage blocked", "usage")
    issue = _issue(issues, ref)
    work = issue.get("work")
    if not work or work["id"] != record_id or issue["paused"]:
        raise StopsError(f"check the binding for {ref}; work is paused or not tracked")
    binding = next((b for b in issue["sessions"] if session in b["ids"]), None)
    owner = session == work["owner"]
    if not binding or (not owner and (binding.get("role") != "worker" or stage != "failed" or args.met)):
        raise StopsError("only a registered worker may report a failure; other updates need the owner")
    if issue["status"] == "done" and (stage != "done" or work["evidence"].get(case, {}).get(stage) != proof):
        raise StopsError("finished issue; track new work on a new task")
    if work.get("gate") and stage not in ("working", "blocked"):
        raise StopsError("resolve the gate first and record --stage working with its evidence")
    if work["role"] == "report" and stage in ("failed", "fixed", "passed"):
        raise StopsError("report scope only; document findings without starting repairs")
    pending = work["pending"]
    met = {cid.upper() for cid in args.met}
    if met - {c["id"] for c in issue["criteria"]} or (met and stage not in ("passed", "done")):
        raise StopsError("only mark known criteria on a pass or completion", "usage")
    for c in issue["criteria"]:
        if c["id"] in met:
            c["met"] = True
    if stage == "failed":
        pending[case] = "fix"
    elif stage == "fixed":
        if case not in pending:
            raise StopsError("record the failing case before the fix")
        pending[case] = "retest"
    elif stage == "passed":
        if pending.get(case) == "fix":
            raise StopsError("record the fix before claiming the retest")
        pending.pop(case, None)
    elif stage == "done":
        tested = any("passed" in stages for stages in work["evidence"].values())
        if pending or unmet(issue) or (work["role"] != "report" and not tested):
            raise StopsError("finish repairs, retest the same cases and verify all criteria before completion")
        issue["status"] = "done"
    work.update(stage=stage, gate=args.gate)
    if owner:  # a worker's report changes the stage, not who holds the work
        work.pop("handed_off", None)
        if stage in HANDOFF_STAGES:
            work["handed_off"] = True
    work["evidence"].setdefault(case, {})[stage] = proof
    issue["updated_at"] = now_iso()
    return {"ref": ref, "stage": stage, "pending": pending, "remaining": [c["id"] for c in unmet(issue)],
            "dry_run": args.dry_run}


def bind(sr: Path | str, ref: str, *, session: str | None = None, cwd: str | None = None,
         desktop_session: str | None = None, auto: str | None = None, branch: str | None = None,
         declared: bool = False) -> dict:
    """Bind a session (by id and/or working directory) to an issue. Rebinding moves the session."""
    if not (session or cwd or desktop_session):
        raise StopsError("bind needs --session or --cwd (or both)", "usage")
    cwd = str(Path(cwd).expanduser().resolve()) if cwd else None
    with _Lock(sr):
        issues = load_issues(sr)
        for other in issues.values():  # one issue per session id and per directory
            kept = []
            for b in other.get("sessions", []):
                if session and session in b["ids"] and b.get("role") and not is_done(other):
                    raise StopsError(f"session already tracking {other['ref']}; finish the active task first")
                if cwd and b.get("cwd") == cwd:
                    continue
                if session and session in b.get("ids", []):
                    b["ids"] = [i for i in b["ids"] if i != session]
                    if not b["ids"] and not b.get("cwd"):
                        continue
                if declared and b.get("declared") and desktop_session and b.get("desktop_session") == desktop_session:
                    continue  # the same session declaring again: the new declaration replaces the old
                kept.append(b)
            other["sessions"] = kept
        issue = _issue(issues, ref, create=True)
        binding = {"ids": [session] if session else [], "cwd": cwd,
                   "desktop_session": desktop_session, "bound_at": now_iso()}
        if auto:
            binding["auto"] = auto  # which record placed the session (`auto_resolve`)
            binding["branch"] = branch  # the branch it was placed on: a switch makes the binding stale
        if declared:
            binding["declared"] = True  # the session's agent named its issue itself
        issue["sessions"].append(binding)
        issue["updated_at"] = now_iso()
        _save_issues(sr, issues)
        return issue


def unbind(sr: Path | str, ref: str) -> dict:
    with _Lock(sr):
        issues = load_issues(sr)
        issue = _issue(issues, ref)
        issue["sessions"] = []
        _save_issues(sr, issues)
        return issue


def unbind_cwd(sr: Path | str, cwd: Path | str) -> int:
    """Prune `cwd` bindings across issues without clobbering unrelated sessions or issues."""
    if cwd is None or not str(cwd).strip():
        return 0
    raw_str = str(cwd)
    try:
        target = str(Path(raw_str).expanduser().resolve())
    except OSError:
        target = str(Path(raw_str).expanduser())
    removed = 0
    with _Lock(sr):
        issues = load_issues(sr)
        changed = False
        for issue in issues.values():
            kept = []
            issue_changed = False
            for b in issue.get("sessions", []):
                b_cwd = b.get("cwd")
                if not b_cwd:
                    kept.append(b)
                    continue
                try:
                    b_norm = str(Path(b_cwd).expanduser().resolve())
                except OSError:
                    b_norm = str(b_cwd)
                if b_norm != target and b_cwd != raw_str:
                    kept.append(b)
                    continue
                issue_changed = True
                removed += 1
                has_session = (
                    any(isinstance(sid, str) and sid.strip() for sid in (b.get("ids") or []))
                    or bool(isinstance(b.get("desktop_session"), str) and b["desktop_session"].strip())
                    or bool(isinstance(b.get("session"), str) and b["session"].strip())
                )
                if has_session:
                    updated = dict(b)
                    updated["cwd"] = None
                    updated.pop("branch", None)
                    kept.append(updated)
            if issue_changed:
                issue["sessions"] = kept
                issue["updated_at"] = now_iso()
                changed = True
        if changed:
            _save_issues(sr, issues)
    return removed


def _session_run(sr: Path | str, session: str) -> dict | None:
    """A missing scheduler is different from an unreadable scheduler."""
    if not session:
        return None
    try:
        db = default_db_path(sr)
        db.stat()
        return RunStore(db, read_only=True).session_run(session)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise StopsError("cannot verify scheduler ownership; retry after the run store is readable") from exc


def lookup(sr: Path | str, session: str | None, cwd: str | None = None, *, learn: bool = True,
           listed: str | None = None) -> dict | None:
    """{issue, via, binding} for a session, else None.

    Order: the session id, then the id the host's session list uses (`listed`; a declared binding
    may know only that one), then the longest bound directory containing `cwd` (the session id is
    then remembered on that binding), then the autopilot run store (`via: run_store`; such a run
    has no criteria here unless the issue was also set up in stop control).
    """
    issues = load_issues(sr)
    if session:
        for issue in issues.values():
            for b in issue.get("sessions", []):
                if session in b.get("ids", []):
                    return {"issue": issue, "via": "session", "binding": b}
    if listed:
        for issue in issues.values():
            for b in issue.get("sessions", []):
                if b.get("desktop_session") == listed and not b.get("cwd"):
                    if session and learn:
                        try:
                            _learn_listed(sr, issue["ref"], listed, session)
                        except Exception:  # noqa: BLE001 - remembering the id is an optimisation
                            pass
                    return {"issue": issue, "via": "listed", "binding": b}
    if cwd:
        try:
            here = Path(cwd).resolve()
        except OSError:
            here = Path(cwd)
        best = None
        for issue in issues.values():
            for b in issue.get("sessions", []):
                root = b.get("cwd")
                if root and (here == Path(root) or Path(root) in here.parents):
                    if best is None or len(root) > len(best[1]["cwd"]):
                        best = (issue, b)
        if best:
            if session and learn:
                try:
                    _learn(sr, best[0]["ref"], best[1]["cwd"], session)
                except Exception:  # noqa: BLE001 - remembering the id is an optimisation
                    pass
            return {"issue": best[0], "via": "cwd", "binding": best[1]}
    ref = (_session_run(sr, session or "") or {}).get("work_item_ref")
    if ref:
        return {"issue": issues.get(ref) or {"ref": ref, "status": "draft", "criteria": [], "sessions": []},
                "via": "run_store", "binding": None}
    return None


# -- automatic binding ------------------------------------------------------------------------------
#
# A session is placed on an issue from records, never from titles or wording: the autopilot run
# store (a run's worktree or branch), then the record store's issues as `stops index` wrote them
# (the issue's work folder, or its key as a whole token of the branch or worktree name). More than
# one answer, or none, leaves the session unbound.


def load_index(sr: Path | str) -> dict:
    data = _read_json(stops_dir(sr) / INDEX_FILE, {})
    return data if isinstance(data, dict) and isinstance(data.get("issues"), list) else {"at": None, "issues": []}


def move_work(issues, previous, ref):
    """Move an identified record to its new display number without dropping earlier gate keys."""
    if ref in issues:
        raise StopsError(f"{ref} is already bound; reconcile its old number {previous} before resuming")
    issue = issues[ref] = issues.pop(previous)
    issue["ref"] = ref
    history = issue["work"].setdefault("previous_refs", [])
    if previous not in history:
        history.append(previous)


def save_index(sr: Path | str, entries: list[dict]) -> dict:
    """Replace the index. Each entry: {ref, keys: [...], workdir, acceptance: [...], status}."""
    data = {"schema": 1, "at": now_iso(), "issues": entries}
    with _Lock(sr):
        # Move known work before the new number becomes available for passive prompt matching.
        by_id = {e["id"]: e for e in entries if e.get("id")}
        issues = load_issues(sr)
        changed = False
        for key, issue in list(issues.items()):
            work = issue.get("work")
            entry = by_id.get(work["id"]) if work else None
            if not entry:
                continue
            ref = entry["ref"]
            if key != ref and ref not in issues:
                move_work(issues, key, ref)
                changed = True
            closed = entry.get("status") if entry.get("status") in CLOSED_STATUSES else None
            if closed != work.get("closed"):
                work["closed"] = closed
                changed = True
        if changed:
            _save_issues(sr, issues)
        _write_private(stops_dir(sr) / INDEX_FILE, json.dumps(data, ensure_ascii=False))
    return data


def index_stale(sr: Path | str, now: dt.datetime | None = None) -> bool:
    age = _age_s(load_index(sr).get("at"), now)
    return age is None or age > INDEX_TTL_S


def git_place(cwd: str | None) -> dict:
    """{root, linked, branch} of the checkout holding `cwd`, read from files (no process is started)."""
    out = {"root": None, "linked": False, "branch": None}
    if not cwd:
        return out
    try:
        here = Path(cwd).expanduser().resolve()
        for d in (here, *here.parents):
            dot = d / ".git"
            if dot.is_dir():
                gitdir, linked = dot, False
            elif dot.is_file():
                first = dot.read_text(encoding="utf-8").splitlines()[0]
                if not first.startswith("gitdir:"):
                    return out
                gitdir = (d / first[7:].strip()).resolve()
                linked = (gitdir / "commondir").is_file()  # a submodule has a `.git` file too, without it
            else:
                continue
            head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
            prefix = "ref: refs/heads/"
            return {"root": str(d), "linked": linked, "branch": head[len(prefix):] if head.startswith(prefix) else None}
    except (OSError, IndexError, UnicodeError):
        pass
    return out


def _has_token(name: str | None, key: str) -> bool:
    """`key` is in `name` as a whole token: not part of a longer word or number."""
    if not name or not isinstance(key, str) or len(key) < MIN_KEY_LEN or not re.search(r"[^A-Za-z]", key):
        return False  # too short, or one plain word (a branch prefix such as a tool's name would match it)
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(key) + r"(?![A-Za-z0-9])", name) is not None


def _workdir_path(sr: Path | str, value: Any) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    p = Path(value).expanduser()
    try:
        return (p if p.is_absolute() else Path(sr).parent / p).resolve()
    except OSError:
        return None


def _within(here: Path | None, root: Path | None) -> bool:
    return bool(here and root) and (here == root or root in here.parents)


def _run_store_places(sr: Path | str) -> list[tuple[str, str | None, str | None]]:
    """(work_item_ref, worktree, branch) of the runs that name a work item (read-only)."""
    db = Path(sr) / "workflow" / "runs.db"
    if not db.is_file():
        return []
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.2)
        try:
            return [(r[0], r[1], r[2]) for r in conn.execute(
                "SELECT work_item_ref, worktree, branch FROM runs WHERE work_item_ref IS NOT NULL "
                "AND (worktree IS NOT NULL OR branch IS NOT NULL) AND status NOT IN ('done', 'failed', 'cancelled') "
                "ORDER BY created_at DESC LIMIT 500")]
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - an unreadable run store places nothing
        return []


def auto_resolve(sr: Path | str, cwd: str | None, *, branch: str | None = None) -> dict:
    """{ref, via, entry} for the issue a working directory belongs to, else {ref: None, reason}.

    `branch` (a transcript records the session's own) wins over the branch `cwd` is on now. reason: `no_place`
    (no directory), `no_match`, `ambiguous`.
    """
    if not cwd:
        return {"ref": None, "reason": "no_place"}
    place = git_place(cwd)
    branch = branch or place["branch"]
    try:
        here = Path(cwd).expanduser().resolve()
    except OSError:
        here = None
    root = Path(place["root"]) if place["root"] else None
    refs: dict[str, str] = {}
    for ref, worktree, run_branch in _run_store_places(sr):
        wt = _workdir_path(sr, worktree)
        if wt is not None and root is not None and wt == root:  # the run's own checkout, not a folder above it
            refs.setdefault(ref, "run_worktree")
        elif run_branch and branch and run_branch == branch:
            refs.setdefault(ref, "run_branch")
    if len(refs) == 1:
        ref, via = next(iter(refs.items()))
        return {"ref": ref, "via": via, "entry": None}
    if refs:
        return {"ref": None, "reason": "ambiguous"}
    hits: dict[str, tuple[str, int, dict]] = {}
    for entry in load_index(sr)["issues"]:
        if not isinstance(entry, dict) or not entry.get("ref") or entry.get("status") in CLOSED_STATUSES:
            continue
        if _within(here, _workdir_path(sr, entry.get("workdir"))):
            hits[entry["ref"]] = ("workdir", 10 ** 6, entry)
            continue
        for key in sorted((k for k in entry.get("keys") or [] if isinstance(k, str)), key=len, reverse=True):
            via = ("branch" if _has_token(branch, key) else
                   "worktree_name" if root is not None and place["linked"] and _has_token(root.name, key) else None)
            if via:
                hits[entry["ref"]] = (via, len(key), entry)
                break
    if not hits:
        return {"ref": None, "reason": "no_match"}
    best = max(n for _, n, _ in hits.values())
    top = [(ref, h) for ref, h in hits.items() if h[1] == best]
    if len(top) != 1:
        return {"ref": None, "reason": "ambiguous"}  # two issues fit equally well
    ref, (via, _, entry) = top[0]
    return {"ref": ref, "via": via, "entry": entry}


def auto_bind(sr: Path | str, session: str | None, cwd: str | None, *, branch: str | None = None,
              desktop_session: str | None = None) -> dict:
    """Place a session by `auto_resolve` and store the binding. Returns {bound, ref, via|reason,
    no_criteria}. The issue's criteria come from its own record when it has them; an issue without
    criteria is bound all the same and stays `draft` (its idle stops are not judged)."""
    found = auto_resolve(sr, cwd, branch=branch)
    if not found.get("ref"):
        return {"bound": False, "ref": None, "reason": found["reason"]}
    ref = found["ref"]
    place = git_place(cwd)
    # A linked worktree belongs to one piece of work, so its directory is bound too (unless the
    # session was placed by another branch than the one checked out now); a main checkout is
    # shared, so only the session id is.
    bind_cwd = place["root"] if place["linked"] and branch in (None, place["branch"]) else None
    if not session and not bind_cwd:
        return {"bound": False, "ref": None, "reason": "no_session"}
    issue = bind(sr, ref, session=session, cwd=bind_cwd, desktop_session=desktop_session, auto=found["via"],
                 branch=branch or place["branch"])
    criteria = normalize_criteria((found.get("entry") or {}).get("acceptance"))
    if criteria and not issue.get("criteria"):
        issue = mark_ready(sr, ref, criteria)
    return {"bound": True, "ref": ref, "via": found["via"], "no_criteria": not issue.get("criteria")}


def note_listed_id(sr: Path | str, ref: str, session: str, listed: str) -> None:
    """Remember the id the host's session list uses for a bound session (the watchdog needs it)."""
    with _Lock(sr):
        issues = load_issues(sr)
        for b in issues.get(ref, {}).get("sessions", []):
            if session in b.get("ids", []):
                if not b.get("desktop_session"):
                    b["desktop_session"] = listed
                    _save_issues(sr, issues)
                return


def stale_auto(found: dict | None, cwd: str | None) -> bool:
    """An automatic binding made on another branch than the one `cwd` is on now."""
    b = (found or {}).get("binding") or {}
    if not b.get("auto") or not b.get("branch"):
        return False
    now_on = git_place(b.get("cwd") or cwd)["branch"]  # the bound directory's own branch, not a nested checkout's
    return now_on is not None and now_on != b["branch"]


def drop_auto(sr: Path | str, ref: str, *, session: str | None = None, cwd: str | None = None) -> None:
    """Remove an issue's automatic bindings of a session id or a directory (hand bindings stay)."""
    with _Lock(sr):
        issues = load_issues(sr)
        issue = issues.get(ref)
        if not issue:
            return
        kept = []
        for b in issue.get("sessions", []):
            if b.get("auto") and ((cwd and b.get("cwd") == cwd) or (session and session in b.get("ids", []))):
                continue
            kept.append(b)
        if len(kept) != len(issue.get("sessions", [])):
            issue["sessions"] = kept
            _save_issues(sr, issues)


def sync_from_index(sr: Path | str) -> dict:
    """After an index refresh: an issue the record store closed loses its automatic bindings, and
    a known issue without criteria takes the criteria its record has gained."""
    entries = {e["ref"]: e for e in load_index(sr)["issues"] if isinstance(e, dict) and e.get("ref")}
    out = {"unbound_closed": [], "criteria_set": []}
    for ref, issue in load_issues(sr).items():
        entry = entries.get(ref)
        if not entry:
            continue
        if entry.get("status") in CLOSED_STATUSES and any(binding_source(b) != "hand" for b in issue.get("sessions", [])):
            with _Lock(sr):
                issues = load_issues(sr)
                issues[ref]["sessions"] = [b for b in issues[ref].get("sessions", []) if binding_source(b) == "hand"]
                _save_issues(sr, issues)
            out["unbound_closed"].append(ref)
        elif (not issue.get("criteria") and entry.get("status") not in CLOSED_STATUSES
              and any(binding_source(b) != "hand" for b in issue.get("sessions", []))):  # a hand-bound issue is made ready by hand
            criteria = normalize_criteria(entry.get("acceptance"))
            if criteria:
                mark_ready(sr, ref, criteria)
                out["criteria_set"].append(ref)
    return out


def auto_tried(sr: Path | str, session: str, now: dt.datetime | None = None) -> bool:
    """Whether automatic binding failed for this session a short while ago (then it is not retried yet)."""
    age = _age_s(_read_json(stops_dir(sr) / AUTO_FILE, {}).get(session), now)
    return age is not None and age < AUTO_RETRY_S


def mark_auto_tried(sr: Path | str, session: str, now: dt.datetime | None = None) -> None:
    with _Lock(sr):
        data = {k: v for k, v in _read_json(stops_dir(sr) / AUTO_FILE, {}).items()
                if (_age_s(v, now) or AUTO_RETRY_S) < AUTO_RETRY_S}
        data[session] = now_iso(now)
        _write_private(stops_dir(sr) / AUTO_FILE, json.dumps(data))


def _learn_listed(sr: Path | str, ref: str, listed: str, session: str) -> None:
    with _Lock(sr):
        issues = load_issues(sr)
        for b in issues.get(ref, {}).get("sessions", []):
            if b.get("desktop_session") == listed and not b.get("cwd") and session not in b.setdefault("ids", []):
                b["ids"].append(session)
                _save_issues(sr, issues)
                return


def binding_source(b: dict) -> str:
    """How a binding came to be: by hand, declared by the session, or one of the automatic ways."""
    if b.get("declared"):
        return "declared"
    auto = b.get("auto")
    return auto if auto in ("inherited", "prompt_key") else "auto" if auto else "hand"


def _open_entries(sr: Path | str) -> list[dict]:
    return [e for e in load_index(sr)["issues"]
            if isinstance(e, dict) and e.get("ref") and e.get("status") not in CLOSED_STATUSES]


def _take_criteria(sr: Path | str, ref: str, entry: dict | None) -> dict:
    """Give a bound issue without criteria the criteria of its own record, when it has them."""
    issue = load_issues(sr).get(ref) or {}
    criteria = normalize_criteria((entry or {}).get("acceptance"))
    if criteria and not issue.get("criteria"):
        issue = mark_ready(sr, ref, criteria)
    return issue


def declare(sr: Path | str, key: str, *, session: str | None, listed: str | None) -> dict:
    """The session's own agent names its issue. `key` must be a key of an open issue in the
    index (number, alias, requirement id); declaring again moves the session."""
    if not (session or listed):
        raise StopsError("no session to bind: this host does not say which session is calling; "
                         "pass --session <id> or --cwd <worktree>", "usage")
    key = (key or "").strip()
    known = [e for e in load_index(sr)["issues"] if isinstance(e, dict) and (e.get("ref") == key or key in (e.get("keys") or []))]
    if not known:
        raise StopsError(f"{key!r} is not a known work item (run `stops index` after creating one)", "invalid")
    entries = [e for e in known if e.get("status") not in CLOSED_STATUSES]
    if not entries:
        raise StopsError(f"{key!r} is closed ({known[0].get('status')}); nothing to bind", "invalid")
    if len({e["ref"] for e in entries}) > 1:
        raise StopsError(f"{key!r} names more than one open issue: {', '.join(sorted({e['ref'] for e in entries}))}", "invalid")
    ref = entries[0]["ref"]
    held = lookup(sr, session, None, learn=False, listed=listed)
    if held and held.get("binding") and binding_source(held["binding"]) == "hand" and held["issue"]["ref"] != ref:
        raise StopsError(f"this session is bound by hand to {held['issue']['ref']}; a declaration does not replace "
                         "that (rebind it with --session)", "invalid")
    bind(sr, ref, session=session, desktop_session=listed, declared=True)
    issue = _take_criteria(sr, ref, entries[0])
    return {"bound": True, "ref": ref, "via": "declared", "no_criteria": not issue.get("criteria")}


def _prompt_has(text: str, key: str) -> bool:
    """`key` stands in `text` as a whole token: not inside a longer word or number, a path, a URL
    or a file name. A key must look like an identifier (letters and at least one digit or
    separator), so a bare number, a version or a date in a prompt is never an issue key."""
    if (not isinstance(key, str) or len(key) < MIN_KEY_LEN or key not in text or not re.search(r"[A-Za-z]", key)
            or not re.search(r"[^A-Za-z]", key)):
        return False
    return re.search(r"(?<![A-Za-z0-9._/-])" + re.escape(key) + r"(?![A-Za-z0-9_/-]|\.[A-Za-z0-9])", text) is not None


def prompt_key(sr: Path | str, text: str | None) -> dict:
    """The one open issue whose key (number, alias, requirement id) a prompt contains: {ref, entry},
    else {ref: None, reason}. A key lookup against the index; nothing else in the text is read."""
    if not isinstance(text, str) or not text.strip():
        return {"ref": None, "reason": "no_match"}
    text = text[:PROMPT_SCAN_CHARS]  # a pasted log is not searched whole
    hits = {e["ref"]: e for e in _open_entries(sr)
            if any(_prompt_has(text, k) for k in e.get("keys") or [])}
    if len(hits) != 1:
        return {"ref": None, "reason": "ambiguous" if hits else "no_match"}
    ref, entry = next(iter(hits.items()))
    return {"ref": ref, "entry": entry}


def bind_as(sr: Path | str, session: str, ref: str, via: str, *, desktop_session: str | None = None) -> dict:
    """Bind a session to `ref` by inheritance or by a prompt key (`via`). Returns like `auto_bind`."""
    entry = next((e for e in load_index(sr)["issues"] if isinstance(e, dict) and e.get("ref") == ref), None)
    bind(sr, ref, session=session, desktop_session=desktop_session, auto=via)
    issue = _take_criteria(sr, ref, entry)
    return {"bound": True, "ref": ref, "via": via, "no_criteria": not issue.get("criteria")}


def prompted(sr: Path | str, session: str, now: dt.datetime | None = None) -> bool:
    age = _age_s(_read_json(stops_dir(sr) / PROMPTED_FILE, {}).get(session), now)
    return age is not None and age < PROMPTED_TTL_S


def mark_prompted(sr: Path | str, session: str, now: dt.datetime | None = None) -> None:
    with _Lock(sr):
        data = {k: v for k, v in _read_json(stops_dir(sr) / PROMPTED_FILE, {}).items()
                if (_age_s(v, now) or PROMPTED_TTL_S) < PROMPTED_TTL_S}
        data[session] = now_iso(now)
        _write_private(stops_dir(sr) / PROMPTED_FILE, json.dumps(data))


def _learn(sr: Path | str, ref: str, cwd: str, session: str) -> None:
    with _Lock(sr):
        issues = load_issues(sr)
        for b in issues.get(ref, {}).get("sessions", []):
            if b.get("cwd") == cwd and session not in b.setdefault("ids", []):
                b["ids"].append(session)
                _save_issues(sr, issues)
                return


def set_criteria(sr: Path | str, ref: str, criteria: list[dict]) -> dict:
    with _Lock(sr):
        issues = load_issues(sr)
        issue = _issue(issues, ref, create=True)
        if issue.get("work"):
            raise StopsError("tracked criteria belong to the registered task")
        met = {c["id"] for c in issue.get("criteria", []) if c.get("met")}
        issue["criteria"] = [{**c, "met": c["id"] in met} for c in criteria]
        issue["updated_at"] = now_iso()
        _save_issues(sr, issues)
        return issue


def mark_ready(sr: Path | str, ref: str, criteria: list[dict] | None = None) -> dict:
    """The acceptance-criteria gate: an issue is ready to run only with at least one criterion."""
    with _Lock(sr):
        issues = load_issues(sr)
        issue = _issue(issues, ref, create=True)
        if issue.get("work"):
            raise StopsError("a registered task must resume with its existing criteria")
        if criteria:
            met = {c["id"] for c in issue.get("criteria", []) if c.get("met")}
            issue["criteria"] = [{**c, "met": c["id"] in met} for c in criteria]
        if not issue.get("criteria"):
            raise StopsError(
                f"issue {ref} has no acceptance criteria: define what done means (test cases or other checks) "
                "before it is ready to run; pass --criterion or record `acceptance` on the item", "invalid")
        issue["status"] = "ready"
        issue["updated_at"] = now_iso()
        _save_issues(sr, issues)
        return issue


def mark_criteria(sr: Path | str, ref: str, met: list[str] = (), unmet: list[str] = ()) -> dict:
    with _Lock(sr):
        issues = load_issues(sr)
        issue = _issue(issues, ref)
        if issue.get("work"):
            raise StopsError("a registered task requires evidence to change criteria")
        known = {c["id"] for c in issue.get("criteria", [])}
        want = {str(x).upper() for x in (*met, *unmet)}
        if want - known:
            raise StopsError(f"unknown criteria for {ref}: {', '.join(sorted(want - known))}", "usage")
        for c in issue["criteria"]:
            if c["id"] in {str(x).upper() for x in met}:
                c["met"] = True
            if c["id"] in {str(x).upper() for x in unmet}:
                c["met"] = False
        issue["updated_at"] = now_iso()
        _save_issues(sr, issues)
        return issue


def mark_done(sr: Path | str, ref: str) -> dict:
    with _Lock(sr):
        issues = load_issues(sr)
        issue = _issue(issues, ref)
        if issue.get("work"):
            raise StopsError("completion requires the registered owner's evidence")
        left = unmet(issue)
        if left or not issue.get("criteria"):
            raise StopsError(f"issue {ref} is not done: unmet criteria {', '.join(c['id'] for c in left) or '(none defined)'}",
                             "invalid")
        issue["status"] = "done"
        issue["updated_at"] = now_iso()
        _save_issues(sr, issues)
        return issue


def set_paused(sr: Path | str, ref: str, paused: bool) -> dict:
    with _Lock(sr):
        issues = load_issues(sr)
        issue = _issue(issues, ref)
        issue["paused"] = bool(paused)
        issue["updated_at"] = now_iso()
        _save_issues(sr, issues)
        return issue


def unmet(issue: dict) -> list[dict]:
    return [c for c in issue.get("criteria", []) if not c.get("met")]


def is_done(issue: dict) -> bool:
    if issue.get("work"):
        return issue["status"] == "done"
    return issue.get("status") == "done" or (bool(issue.get("criteria")) and not unmet(issue))


def should_run(issue: dict) -> bool:
    """Ready to run, not finished, not paused."""
    return (issue.get("status") == "ready" and not is_done(issue) and not issue.get("paused")
            and not issue.get("work", {}).get("gate") and not issue.get("work", {}).get("closed"))


def work_item_refs(issue: dict) -> set[str]:
    """HITL items and stop history may predate the current work item number."""
    work = issue.get("work") or {}
    return {r for r in (issue["ref"], work.get("alias"), work.get("id"), *work.get("previous_refs", [])) if r}


issue_refs = work_item_refs


def open_items_for(sr: Path | str, issue: dict | str) -> list[dict]:
    """Open HITL items whose origin names this work item (core/handoff/hitl.py; folded read-only)."""
    path = Path(sr) / "hitl" / "items.jsonl"
    if not path.is_file():
        return []
    import sys
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from core.handoff import hitl  # noqa: PLC0415 - only when a HITL store exists
    out = []
    refs = work_item_refs(issue) if isinstance(issue, dict) else {issue}
    for item in hitl.list_items(Path(sr), status="open"):
        origin = item.get("origin") or {}
        if origin.get("ref") in refs or origin.get("work_item") in refs or origin.get("issue") in refs:
            out.append(item)
    return out


# -- classification ---------------------------------------------------------------------------------


def gate_of_text(text: str) -> tuple[str, str] | None:
    """(gate, rule) for a declared gate tag or a gated command class named in `text`."""
    m = DECLARED_RE.search(text or "")
    if m:
        gate = m.group(1).lower()
        return (gate if gate in GATES else "other"), "declared"
    for gate, pat in COMMAND_GATES:
        if pat.search(text or ""):
            return gate, "command_class"
    return None


def _tail(text: str, limit: int = 1500) -> str:
    """The end of a reply: where a closing question or a pending step is named."""
    return (text or "").rstrip()[-limit:]


def has_question(text: str) -> bool:
    return any(ch in _tail(text) for ch in "?\uff1f")


def classify(event: dict, *, issue: dict | None, open_items: list[dict] | None = None,
             shapes: dict | None = None, asked: str | None = None) -> dict | None:
    """Classify one stop event. Returns {class, rule} or None when the event is not a stop.

    `event`: {channel: stop|wrap_up|ask|relay, text, actions: [{label, action}],
    questions: [[option label, ...], ...], stop_hook_active}. `shapes` is the host adapter's
    protocol (`action_gates`, `local_actions`, `recommended_mark`); without it nothing
    host-shaped is called avoidable. `asked` is the class of an ask that already reached the
    user in this turn: the turn's Stop is then that stop, not a new one. Hard gates are checked
    first, in plain code.
    """
    shapes = shapes or {}
    channel = event.get("channel")
    text = event.get("text") or ""
    actions = [a for a in event.get("actions") or [] if isinstance(a, dict)]
    if channel == "wrap_up" and not text.strip():
        return None  # a recap without a question: the Stop event judges the turn end
    if channel == "relay" and not has_question(text) and not DECLARED_RE.search(text):
        return None  # a message to another session that asks nothing is not a stop
    if issue and issue.get("paused"):
        return {"class": "hitl:user_pause", "rule": "pause_flag"}
    if issue and issue.get("work", {}).get("gate"):
        return {"class": "hitl:" + issue["work"]["gate"], "rule": "work_gate"}
    scan = text if channel != "stop" else _tail(text)
    scan = "\n".join([scan, *(str(a.get("label") or "") for a in actions)])
    found = gate_of_text(text) if DECLARED_RE.search(text) else gate_of_text(scan)
    named = False
    if found and channel == "stop" and found[1] == "command_class" and not has_question(text):
        # A reply that names a gated command and asks nothing is usually a progress note, not a
        # request: it is recorded as uncertain (never bounced), not as a wait on the user.
        found, named = None, True
    if found:
        return {"class": f"hitl:{found[0]}", "rule": found[1]}
    action_gates = shapes.get("action_gates") if isinstance(shapes.get("action_gates"), dict) else {}
    local_actions = shapes.get("local_actions") if isinstance(shapes.get("local_actions"), list) else []
    for a in actions:
        if a.get("action") in action_gates:
            return {"class": f"hitl:{action_gates[a['action']]}", "rule": "app_action"}
    if any(a.get("action") and a["action"] not in local_actions for a in actions):
        return {"class": "uncertain:app_action", "rule": "no_rule"}
    if channel == "wrap_up":
        if not shapes:
            return {"class": "uncertain:question", "rule": "no_rule"}  # the host's ask protocol is unknown
        cause = "continue" if len(actions) <= 1 else "adopt_recommendation"
        return {"class": f"avoidable:{cause}", "rule": RULES[cause]}
    if channel == "ask":
        mark = str(shapes.get("recommended_mark") or "").lower()
        questions = [q for q in event.get("questions") or [] if isinstance(q, list)]
        if mark and questions and all(any(mark in str(o).lower() for o in q) for q in questions):
            return {"class": "avoidable:adopt_recommendation", "rule": RULES["adopt_recommendation"]}
        return {"class": "uncertain:question", "rule": "no_rule"}
    if channel == "relay":
        return {"class": "uncertain:relayed_question", "rule": "no_rule"}
    if channel != "stop":
        return None
    if has_question(text):
        return {"class": "uncertain:question", "rule": "no_rule"}
    if asked:
        return {"class": asked, "rule": "asked_this_turn"}
    if not text.strip():
        return {"class": "uncertain:no_text", "rule": "no_rule"}
    if issue is None:
        return {"class": "uncertain:unbound", "rule": "no_binding"}
    if open_items:
        gate = next((i.get("gate") for i in open_items if i.get("gate") in GATES), None) or "open_item"
        return {"class": f"hitl:{gate}", "rule": "open_item"}
    if is_done(issue):
        return {"class": "done", "rule": "criteria_met"}
    if issue.get("status") != "ready":
        return {"class": "uncertain:not_ready", "rule": "no_criteria"}
    if named:
        return {"class": "uncertain:names_gated_command", "rule": "command_class"}
    return {"class": "avoidable:idle", "rule": RULES["idle"]}


# -- one bounce per turn ----------------------------------------------------------------------------


def _turns(sr: Path | str, now: dt.datetime | None = None) -> dict[str, dict]:
    """{session: {bounce: ts, asked: class, at: ts}}, without entries older than the TTL."""
    out = {}
    for k, v in _read_work(sr, TURNS_FILE, {}).items():
        age = _age_s(v.get("at"), now) if isinstance(v, dict) else None
        if age is None or any(not isinstance(v.get(f, []), list) or not all(map(safe_session, v.get(f, [])))
                              for f in ("recent", "inherited")):
            raise StopsError(f"invalid stop state in {TURNS_FILE}; recover it before writing")
        if age < BOUNCE_TTL_S:
            out[k] = v
    return out


def bounced_this_turn(sr: Path | str, session: str, now: dt.datetime | None = None) -> bool:
    return bool(_turns(sr, now).get(session, {}).get("bounce"))


def begin_prompt(sr, session, turn_id):
    """A fresh user turn may be unrelated. The owner renews work by tracking or reporting progress."""
    with _Lock(sr):
        turns = _turns(sr)
        prior = turns.get(session, {})
        seen = prior.get("recent", [])
        if turn_id and turn_id in seen:
            return False
        turns[session] = {"at": now_iso(), "awaiting_work": True, "turn_id": turn_id,
                          "recent": (seen + [turn_id])[-8:] if turn_id else []}
        inherited = {value for value in host_values("session_id_env") if safe_session(value) and value != session}
        if inherited:
            turns[session]["inherited"] = sorted(inherited)
        _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(turns))
        return True


def awaiting_work(sr, session):
    return bool(_turns(sr).get(session, {}).get("awaiting_work"))


def handed_off(sr, session):
    """The owner dispatched the work this turn, so stopping is right. Asking whether to continue is not."""
    return bool(_turns(sr).get(session, {}).get("handed_off"))


def handoff_silent(issue, since, now=None):
    """None unless the work is handed off; then whether nothing was reported since `since` for too long."""
    if not (issue.get("work") or {}).get("handed_off"):
        return None
    age = _age_s(since, now)
    return age is None or age >= HANDOFF_SILENT_S


def asked_this_turn(sr: Path | str, session: str, now: dt.datetime | None = None) -> str | None:
    """The class of an ask that passed to the user earlier in this turn, if any."""
    return _turns(sr, now).get(session, {}).get("asked")


def record_judgement(sr: Path | str, record: dict, turn_id: str | None) -> bool:
    """Serialize the turn check, record and bounce. Late callbacks must not displace a newer gate."""
    session = record["session"]
    with _Lock(sr):
        data = _turns(sr)
        turn = data.get(session, {})
        if turn.get("terminal_gate") or (turn_id and turn.get("turn_id") and turn["turn_id"] != turn_id):
            return False
        if record["decision"] == "bounce" and (turn.get("bounce") or turn.get("awaiting_work")):
            record.update(decision="pass", would="pass", guard="one_bounce_per_turn")
        bounce = record["decision"] == "bounce"
        # Relayed questions and next-step boxes wait for a later turn. In-turn tools return an answer.
        terminal = record["channel"] == "stop" and record["class"].startswith("hitl:")
        if terminal or bounce or record["channel"] not in ("stop", "ask"):
            now = now_iso()
            key = "terminal_gate" if terminal else "asked"
            fields = {"bounce": now} if bounce else {key: record["class"]}
            data[session] = {**turn, **fields, "at": now}
            _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(data))
        append_record(sr, record)
        return bounce


def end_turn(sr: Path | str, session: str) -> None:
    """A turn really ended (a Stop that was not blocked): the next turn starts clean."""
    if session not in _turns(sr):
        return
    with _Lock(sr):
        data = _turns(sr)
        data.pop(session, None)
        _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(data))


def decide(sr: Path | str, cls: str, *, session: str, bound: bool, stop_hook_active: bool = False,
           asked: bool = False, modes: dict[str, str] | None = None, now: dt.datetime | None = None) -> dict:
    """{would, decision, mode, guard}: `would` is what enforce mode does; `decision` what happens now.

    Only an `avoidable:<cause>` stop of a bound session can bounce, at most once per turn, and
    never the Stop of a turn whose ask already reached the user (`asked`).
    """
    out = {"would": "pass", "decision": "pass", "mode": None, "guard": None}
    if not cls.startswith("avoidable:"):
        return out
    cause = cls.split(":", 1)[1]
    out["mode"] = (modes or load_modes(sr)).get(cause, "observe")
    if not bound:
        out["guard"] = "unbound"
    elif asked:
        out["guard"] = "asked_this_turn"
    elif stop_hook_active or bounced_this_turn(sr, session, now):
        out["guard"] = "one_bounce_per_turn"
    else:
        out["would"] = "bounce"
        if out["mode"] == "enforce":
            out["decision"] = "bounce"
    return out


def reason_for(cls: str, issue: dict | None) -> str:
    """The text a bounce gives the agent: the rule, what to do, and how to declare a hard gate."""
    cause = cls.split(":", 1)[-1]
    rule = RULES.get(cause, "HITL-3")
    gate_hint = ("If this is a hard HITL gate, ask again with the gate declared as `[hitl:<gate>]` in the "
                 f"question (gates: {', '.join(g for g in GATES if g not in ('open_item', 'other'))}); "
                 "a declared gate always reaches the user.")
    ref = (issue or {}).get("ref") or "this issue"
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,191}", ref):
        ref = "this issue"
    if cause == "idle":
        left = ", ".join(c["id"] for c in unmet(issue or {})) or "none outstanding"
        if issue and issue.get("work"):
            return (f"loome stop control ({rule}): local checks for {ref} are still open. "
                    f"Unmet criteria: {left}. Respect the original scope and authorization. " + gate_hint)
        return (f"loome stop control ({rule}): {ref} is not done (unmet criteria: {left}) and no HITL item is open. "
                "Continue with the next ready step; keep independent work going on a partial block. Stop only when "
                "the criteria are met or at a hard gate. " + gate_hint)
    return (f"loome stop control ({rule}): this looks like a question on a step of {ref} that is already authorized "
            f"and reversible. If it is, proceed with your recommendation and list it at the end of the turn as "
            f"decided under {rule}. " + gate_hint)


# -- records ----------------------------------------------------------------------------------------


def append_record(sr: Path | str, record: dict) -> None:
    """One JSON line; never holds message text."""
    path = _private_dir(stops_dir(sr)) / RECORDS_FILE
    try:
        if path.stat().st_size > MAX_RECORDS_BYTES:
            os.replace(path, path.with_suffix(".jsonl.1"))
    except OSError:
        pass
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def read_records(sr: Path | str) -> list[dict]:
    out = []
    for name in (RECORDS_FILE.replace(".jsonl", ".jsonl.1"), RECORDS_FILE):
        try:
            lines = (stops_dir(sr) / name).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out
