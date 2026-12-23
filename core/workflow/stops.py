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
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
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
CHECKPOINTS_DIR = "checkpoints"
STALLS_DIR = "stalls"
CHECKPOINT_STATES = ("active", "stalled", "replanning", "escalated_hitl", "resolved")
OPEN_CHECKPOINT_STATES = ("active", "stalled", "replanning", "escalated_hitl")
MAX_EDITED_FILES = 50
DEFAULT_PERSISTENT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "max_reminders": 4,
    "no_progress_limit": 2,
    "max_total_reminders_per_issue": 12,
    "max_replans": 2,
}
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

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


def _reject_symlink_chain(path: Path, stop_at: Path | None = None) -> None:
    """Refuse symlinks on `path` and every loome-owned component strictly under `stop_at`."""
    if stop_at is None:
        if path.is_symlink():
            raise StopsError(f"unexpected link in stop state {path}; check the file before writing")
        return
    if stop_at.is_symlink():
        raise StopsError(f"unexpected link in stop state {stop_at}; check the file before writing")
    try:
        rel = path.relative_to(stop_at)
    except ValueError:
        if path.is_symlink():
            raise StopsError(f"unexpected link in stop state {path}; check the file before writing")
        return
    cur = stop_at
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise StopsError(f"unexpected link in stop state {cur}; check the file before writing")


def _ensure_safe_dir(path: Path, stop_at: Path | None = None) -> Path:
    """Create `path` with mode 0700 while refusing symlinks within `stop_at`."""
    _reject_symlink_chain(path, stop_at=stop_at)
    if stop_at is not None:
        try:
            rel = path.relative_to(stop_at)
            stop_at.mkdir(parents=True, exist_ok=True)
            cur = stop_at
            for part in rel.parts:
                cur = cur / part
                if cur.is_symlink():
                    raise StopsError(f"unexpected link in stop state {cur}; check the file before writing")
                cur.mkdir(exist_ok=True)
                try:
                    os.chmod(cur, 0o700)
                except OSError:
                    pass
            return path
        except ValueError:
            pass
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _private_dir(path: Path, stop_at: Path | None = None) -> Path:
    return _ensure_safe_dir(path, stop_at=stop_at)


def _write_private(path: Path, text: str, private_parent: bool = True, stop_at: Path | None = None) -> None:
    _reject_symlink_chain(path, stop_at=stop_at)
    if private_parent:
        _ensure_safe_dir(path.parent, stop_at=stop_at)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    if tmp.is_symlink():
        raise StopsError(f"unexpected link in stop state {tmp}; check the file before writing")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _read_private_json(path: Path, default: Any, *, stop_at: Path | None = None, fail_open: bool = False) -> Any:
    try:
        _reject_symlink_chain(path, stop_at=stop_at)
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW)
    except FileNotFoundError:
        return default
    except StopsError:
        if fail_open:
            return default
        raise
    except OSError as exc:
        if fail_open:
            return default
        raise StopsError(f"cannot read stop state {path}; recover the file before writing") from exc
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        if fail_open:
            return default
        raise StopsError(f"cannot read stop state {path}; recover the file before writing") from exc
    return data if isinstance(data, type(default)) else default


def _read_json(path: Path, default: Any) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


class _Lock:
    def __init__(self, sr: Path | str):
        self.path = _private_dir(_work_dir(sr), stop_at=Path(sr)) / ".lock"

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


def load_persistent_config(sr: Path | str) -> dict[str, Any]:
    """Load the optional `persistent` block from `<state-root>/config/stop-control.json`.

    Defaults to `enabled: False` when absent so existing single-bounce behaviour stays intact
    unless explicitly opted in.
    """
    raw = _read_json(config_path(sr), {}).get("persistent")
    if not isinstance(raw, dict):
        return dict(DEFAULT_PERSISTENT_CONFIG)

    def _int(key: str, default: int, lo: int, hi: int) -> int:
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, int):
            return default
        return max(lo, min(hi, val))

    return {
        "enabled": raw.get("enabled") is True,
        "max_reminders": _int("max_reminders", DEFAULT_PERSISTENT_CONFIG["max_reminders"], 1, 10),
        "no_progress_limit": _int("no_progress_limit", DEFAULT_PERSISTENT_CONFIG["no_progress_limit"], 1, 10),
        "max_total_reminders_per_issue": _int(
            "max_total_reminders_per_issue", DEFAULT_PERSISTENT_CONFIG["max_total_reminders_per_issue"], 1, 100
        ),
        "max_replans": _int("max_replans", DEFAULT_PERSISTENT_CONFIG["max_replans"], 0, 3),
    }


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
    handle = getattr(args, "handle", None)
    retry_condition = getattr(args, "retry_condition", None)
    queued_ref = getattr(args, "queued_ref", None)
    if stage not in HANDOFF_STAGES and any(v is not None for v in (handle, retry_condition, queued_ref)):
        raise StopsError("--handle, --retry-condition, and --queued-ref require --stage delegated or pending_dispatch", "usage")
    for label_name, val, limit in (("handle", handle, 200), ("retry_condition", retry_condition, 300),
                                   ("queued_ref", queued_ref, 120)):
        if val is not None:
            if not isinstance(val, str) or not val.strip() or len(val.strip()) > limit:
                raise StopsError(f"--{label_name.replace('_', '-')} must be 1-{limit} characters", "usage")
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
        for key in ("handle", "retry_condition", "queued_ref", "structured_handoff"):
            work.pop(key, None)
        if stage in HANDOFF_STAGES:
            work["handed_off"] = True
            if handle is not None:
                work["handle"] = handle.strip()
            if retry_condition is not None:
                work["retry_condition"] = retry_condition.strip()
            if queued_ref is not None:
                work["queued_ref"] = queued_ref.strip()
            if handle is not None or retry_condition is not None or queued_ref is not None:
                work["structured_handoff"] = True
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


def move_work(issues, previous, ref, sr: Path | str | None = None):
    """Move an identified record to its new display number without dropping earlier gate keys."""
    if ref in issues:
        raise StopsError(f"{ref} is already bound; reconcile its old number {previous} before resuming")
    issue = issues[ref] = issues.pop(previous)
    issue["ref"] = ref
    history = issue["work"].setdefault("previous_refs", [])
    if previous not in history:
        history.append(previous)
    if sr is not None:
        _rename_checkpoint_and_stall(sr, previous, ref)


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
                move_work(issues, key, ref, sr=sr)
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
    if isinstance(issue, dict):
        refs = work_item_refs(issue)
    else:
        refs = {issue}
        try:
            known = load_issues(sr).get(issue)
            if isinstance(known, dict):
                refs = work_item_refs(known)
        except StopsError:
            pass
    for item in hitl.list_items(Path(sr), status="open"):
        origin = item.get("origin") or {}
        if (origin.get("ref") in refs or origin.get("work_item") in refs
                or origin.get("issue") in refs or origin.get("checkpoint_ref") in refs):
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


# -- checkpoints, stalls & progress fingerprinting ---------------------------------------------------


def checkpoints_dir(sr: Path | str) -> Path:
    return _work_dir(sr) / CHECKPOINTS_DIR


def stalls_dir(sr: Path | str) -> Path:
    return _work_dir(sr) / STALLS_DIR


def safe_checkpoint_ref(ref: str) -> str:
    raw = str(ref or "").strip()
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}", raw) and ".." not in raw:
        return raw
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", raw).strip("._") or "ref"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{cleaned[:80]}-{digest}"


def checkpoint_path(sr: Path | str, ref: str) -> Path:
    return checkpoints_dir(sr) / f"{safe_checkpoint_ref(ref)}.json"


def stall_path(sr: Path | str, ref: str) -> Path:
    return stalls_dir(sr) / f"{safe_checkpoint_ref(ref)}.json"


def list_stalls(sr: Path | str) -> list[dict]:
    """Read-only list of stall escalation records under `<state-root>/data/stops/stalls/`."""
    sdir = stalls_dir(sr)
    if not sdir.exists():
        return []
    _reject_symlink_chain(sdir, stop_at=Path(sr))
    rows: list[dict] = []
    for p in sorted(sdir.iterdir()):
        if p.name.startswith(".") or p.suffix != ".json" or p.is_symlink() or not p.is_file():
            continue
        st = _read_private_json(p, {}, stop_at=Path(sr), fail_open=True)
        if isinstance(st, dict) and st.get("ref"):
            rows.append(st)
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows


def remove_stall(sr: Path | str, ref: str) -> None:
    """Safely unlink the stall marker for `ref` if present."""
    if not isinstance(ref, str) or not ref.strip():
        return
    st = stall_path(sr, ref.strip())
    if st.is_symlink():
        raise StopsError(f"unexpected link in stop state {st}; check the file before writing")
    try:
        st.unlink()
    except FileNotFoundError:
        pass


def rename_checkpoint_and_stall(sr: Path | str, previous: str, ref: str) -> None:
    """Rename checkpoint and stall files cleanly when an issue ref is renumbered via `move_work`."""
    sr_path = Path(sr)
    safe_new = safe_checkpoint_ref(ref)
    old_cp = checkpoint_path(sr, previous)
    new_cp = checkpoint_path(sr, ref)
    if old_cp != new_cp and old_cp.exists() and not old_cp.is_symlink():
        cp = _read_private_json(old_cp, {}, stop_at=sr_path, fail_open=True)
        if isinstance(cp, dict) and cp:
            cp["ref"] = ref
            cp["updated_at"] = now_iso()
            _write_private(new_cp, json.dumps(cp, ensure_ascii=False, indent=2) + "\n", stop_at=sr_path)
            try:
                old_cp.unlink()
            except OSError:
                pass
    old_st = stall_path(sr, previous)
    new_st = stall_path(sr, ref)
    if old_st != new_st and old_st.exists() and not old_st.is_symlink():
        st = _read_private_json(old_st, {}, stop_at=sr_path, fail_open=True)
        if isinstance(st, dict) and st:
            st["ref"] = ref
            st["checkpoint"] = f"checkpoints/{safe_new}.json"
            st["updated_at"] = now_iso()
            _write_private(new_st, json.dumps(st, ensure_ascii=False, indent=2) + "\n", stop_at=sr_path)
            try:
                old_st.unlink()
            except OSError:
                pass


_rename_checkpoint_and_stall = rename_checkpoint_and_stall


def _redact_text(value: Any, limit: int = 1000) -> str:
    """Lazy G1 redaction via `core.handoff.hitl.redact` (never imported on hot Stop passes)."""
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from core.handoff.hitl import redact  # noqa: PLC0415
    return redact(value, limit=limit)


def _redact_diagnosis(diag: Any) -> dict | None:
    if not isinstance(diag, dict):
        return None
    out = dict(diag)
    if "root_cause" in out:
        out["root_cause"] = _redact_text(out.get("root_cause"), limit=500)
    if isinstance(out.get("evidence"), list):
        out["evidence"] = [_redact_text(e, limit=300) for e in out["evidence"][:20]]
    pa = out.get("plan_adjustment")
    if isinstance(pa, dict):
        pa_out = dict(pa)
        if "new_approach" in pa_out:
            pa_out["new_approach"] = _redact_text(pa_out.get("new_approach"), limit=500)
        for key in ("revised_steps", "avoid"):
            if isinstance(pa_out.get(key), list):
                pa_out[key] = [_redact_text(x, limit=300) for x in pa_out[key][:20]]
        out["plan_adjustment"] = pa_out
    if "hitl_question" in out and out["hitl_question"] is not None:
        out["hitl_question"] = _redact_text(out["hitl_question"], limit=500)
    if isinstance(out.get("hitl_options"), list):
        out["hitl_options"] = [_redact_text(x, limit=200) for x in out["hitl_options"][:12]]
    if "hitl_recommended" in out and out["hitl_recommended"] is not None:
        out["hitl_recommended"] = _redact_text(out["hitl_recommended"], limit=200)
    return out


def _normalize_remaining(items: Any) -> list[dict]:
    out = []
    for idx, item in enumerate(items or (), 1):
        if isinstance(item, dict):
            rid = str(item.get("id") or f"R{idx}")[:32]
            action = _redact_text(item.get("action") or item.get("text") or "", limit=400).strip()
            if not action:
                continue
            out.append({
                "id": rid,
                "action": action,
                "kind": str(item.get("kind") or "step")[:32],
                "ref": item.get("ref"),
            })
        elif isinstance(item, str) and item.strip():
            out.append({"id": f"R{idx}", "action": _redact_text(item.strip(), limit=400), "kind": "step", "ref": None})
    return out


def _normalize_follow_ups(items: Any) -> list[dict]:
    out = []
    for item in items or ():
        if isinstance(item, dict):
            text = _redact_text(item.get("text") or "", limit=400).strip()
            if not text:
                continue
            out.append({"text": text, "ref": item.get("ref"), "bucket": str(item.get("bucket") or "suggestion")})
        elif isinstance(item, str) and item.strip():
            out.append({"text": _redact_text(item.strip(), limit=400), "ref": None, "bucket": "suggestion"})
    return out


def _sanitize_git_snapshot(git_state: dict | None) -> dict | None:
    if not isinstance(git_state, dict):
        return None
    out: dict[str, Any] = {
        "repo": _redact_text(git_state.get("repo"), limit=300) if git_state.get("repo") else None,
        "branch": git_state.get("branch"),
        "head_sha": git_state.get("head_sha"),
        "worktree": _redact_text(git_state.get("worktree"), limit=300) if git_state.get("worktree") else None,
        "dirty_files": [str(f) for f in (git_state.get("dirty_files") or [])[:50]],
        "diff_stat_sha": git_state.get("diff_stat_sha"),
    }
    if git_state.get("base_sha"):
        out["base_sha"] = git_state["base_sha"]
    if git_state.get("error"):
        out["error"] = str(git_state["error"])
    return out


def _redact_handles(handles: Any) -> list[dict]:
    out = []
    for h in handles or ():
        if not isinstance(h, dict):
            continue
        item = {}
        for k, v in h.items():
            if isinstance(v, str) and k not in ("stage", "at"):
                item[k] = _redact_text(v, limit=400)
            else:
                item[k] = v
        out.append(item)
    return out


def read_checkpoint(sr: Path | str, ref: str, *, fail_open: bool = False) -> dict | None:
    if not isinstance(ref, str) or not ref.strip():
        return None
    path = checkpoint_path(sr, ref.strip())
    data = _read_private_json(path, {}, stop_at=Path(sr), fail_open=fail_open)
    if not isinstance(data, dict) or not data:
        return None
    return data


def list_checkpoints(sr: Path | str, *, states: tuple[str, ...] | set[str] | None = None,
                     include_resolved: bool = False) -> list[dict]:
    cdir = checkpoints_dir(sr)
    if not cdir.exists():
        return []
    _reject_symlink_chain(cdir, stop_at=Path(sr))
    allowed = set(states) if states is not None else (set(CHECKPOINT_STATES) if include_resolved else set(OPEN_CHECKPOINT_STATES))
    rows: list[dict] = []
    for p in sorted(cdir.iterdir()):
        if p.name.startswith(".") or p.suffix != ".json" or p.is_symlink() or not p.is_file():
            continue
        cp = _read_private_json(p, {}, stop_at=Path(sr), fail_open=True)
        if not isinstance(cp, dict) or not cp:
            continue
        if cp.get("state") in allowed or (not include_resolved and cp.get("incomplete") is True and cp.get("state") != "resolved"):
            rows.append(cp)
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows


def write_checkpoint(
    sr: Path | str,
    ref: str,
    *,
    session: str | None = None,
    state: str = "active",
    incomplete: bool = False,
    needs_replan: bool = False,
    summary: str = "",
    done_so_far: Any = None,
    remaining: Any = None,
    follow_ups: Any = None,
    git: dict | None = None,
    handles: list[dict] | None = None,
    failure_trace: list[str] | None = None,
    next_command_or_prompt: str = "",
    diagnosis: dict | None = None,
    stall_reason: str | None = None,
    reminder_count: int | None = None,
    no_progress_streak: int | None = None,
    replan_count: int | None = None,
    max_replans: int | None = None,
    progress_fingerprint: str | None = None,
    turn_id: str | None = None,
    cwd: str | Path | None = None,
    _locked: bool = False,
) -> dict:
    """Write or update a structured checkpoint under `<state-root>/data/stops/checkpoints/`."""
    if not isinstance(ref, str) or not ref.strip():
        raise StopsError("a checkpoint ref is required", "usage")
    if state not in CHECKPOINT_STATES:
        raise StopsError(f"invalid checkpoint state {state!r}", "usage")
    ref = ref.strip()
    sr_path = Path(sr)

    def _do() -> dict:
        path = checkpoint_path(sr, ref)
        existing = _read_private_json(path, {}, stop_at=sr_path, fail_open=False)
        existing = existing if isinstance(existing, dict) else {}
        git_snap = git
        if git_snap is None and cwd is not None:
            from core.workflow.worktree_state import inspect_worktree_state  # noqa: PLC0415
            git_snap = inspect_worktree_state(cwd)
        if git_snap is None and isinstance(existing.get("git"), dict):
            sanitized_git = existing.get("git")
        else:
            sanitized_git = _sanitize_git_snapshot(git_snap)
        now = now_iso()
        now_ns = time.time_ns()
        eff_session = session if session is not None else existing.get("session")
        eff_turn_id = turn_id
        if eff_turn_id is None and eff_session:
            eff_turn_id = (_turns(sr).get(eff_session) or {}).get("turn_id")
        pcfg = load_persistent_config(sr)
        eff_max_replans = max_replans if max_replans is not None else existing.get("max_replans", pcfg["max_replans"])
        eff_replan_count = replan_count if replan_count is not None else int(existing.get("replan_count") or 0)
        eff_rem_count = reminder_count if reminder_count is not None else int(existing.get("reminder_count") or 0)
        eff_streak = no_progress_streak if no_progress_streak is not None else int(existing.get("no_progress_streak") or 0)
        eff_trace = failure_trace if failure_trace is not None else existing.get("failure_trace") or []
        eff_handles = handles if handles is not None else existing.get("handles") or []
        eff_done = (
            [_redact_text(x, limit=400) for x in done_so_far if str(x).strip()]
            if done_so_far is not None else existing.get("done_so_far") or []
        )
        eff_remaining = (
            _normalize_remaining(remaining)
            if remaining is not None else existing.get("remaining") or []
        )
        eff_follow_ups = (
            _normalize_follow_ups(follow_ups)
            if follow_ups is not None else existing.get("follow_ups") or []
        )
        cp = {
            "schema": 1,
            "ref": ref,
            "session": eff_session,
            "state": state,
            "incomplete": bool(incomplete),
            "needs_replan": bool(needs_replan),
            "replan_count": eff_replan_count,
            "max_replans": eff_max_replans,
            "reminder_count": eff_rem_count,
            "no_progress_streak": eff_streak,
            "stall_reason": stall_reason if stall_reason is not None else existing.get("stall_reason"),
            "progress_fingerprint": (
                progress_fingerprint if progress_fingerprint is not None else existing.get("progress_fingerprint")
            ),
            "summary": _redact_text(summary or existing.get("summary") or "", limit=1000),
            "done_so_far": eff_done,
            "remaining": eff_remaining,
            "follow_ups": eff_follow_ups,
            "git": sanitized_git,
            "handles": _redact_handles(eff_handles),
            "failure_trace": [_redact_text(t, limit=300) for t in eff_trace[-20:] if str(t).strip()],
            "next_command_or_prompt": _redact_text(
                next_command_or_prompt or existing.get("next_command_or_prompt") or "", limit=500
            ),
            "diagnosis": _redact_diagnosis(diagnosis) if diagnosis is not None else existing.get("diagnosis"),
            "created_at": existing.get("created_at") or now,
            "updated_at": now,
            "updated_at_ns": now_ns,
        }
        if eff_turn_id:
            cp["turn_id"] = eff_turn_id
        _ensure_safe_dir(checkpoints_dir(sr), stop_at=sr_path)
        _write_private(path, json.dumps(cp, ensure_ascii=False, indent=2) + "\n", stop_at=sr_path)
        return cp

    if _locked:
        return _do()
    with _Lock(sr):
        return _do()


def resolve_checkpoint(sr: Path | str, ref: str, *, note: str | None = None, _locked: bool = False) -> dict | None:
    """Mark a checkpoint as `resolved` and remove any matching stall queue marker."""
    if not isinstance(ref, str) or not ref.strip():
        raise StopsError("a checkpoint ref is required", "usage")
    ref = ref.strip()
    sr_path = Path(sr)

    def _do() -> dict | None:
        path = checkpoint_path(sr, ref)
        cp = _read_private_json(path, {}, stop_at=sr_path, fail_open=False)
        if not isinstance(cp, dict) or not cp:
            return None
        cp["state"] = "resolved"
        cp["incomplete"] = False
        cp["needs_replan"] = False
        if note:
            cp["resolution_note"] = _redact_text(note, limit=300)
        cp["updated_at"] = now_iso()
        cp["updated_at_ns"] = time.time_ns()
        _write_private(path, json.dumps(cp, ensure_ascii=False, indent=2) + "\n", stop_at=sr_path)
        st = stall_path(sr, ref)
        if st.is_symlink():
            raise StopsError(f"unexpected link in stop state {st}; check the file before writing")
        try:
            st.unlink()
        except FileNotFoundError:
            pass
        return cp

    if _locked:
        return _do()
    with _Lock(sr):
        return _do()


def checkpoint_is_fresh(cp: dict | None, git_state: dict | None, *, turn: dict | None = None) -> bool:
    """True only when an active, complete checkpoint matches current git HEAD, dirty files, and turn."""
    if not isinstance(cp, dict) or not cp:
        return False
    if cp.get("state") != "active" or cp.get("incomplete") is not False:
        return False
    if isinstance(turn, dict):
        if turn.get("turn_id") and cp.get("turn_id") and cp["turn_id"] != turn["turn_id"]:
            return False
        if turn.get("turn_started_ns"):
            if int(cp.get("updated_at_ns") or 0) < int(turn["turn_started_ns"]):
                return False
        elif turn.get("turn_started_at"):
            if str(cp.get("updated_at") or "") < str(turn["turn_started_at"]):
                return False
    cp_git = cp.get("git")
    if git_state is None:
        return not (isinstance(cp_git, dict) and cp_git.get("head_sha"))
    if not isinstance(git_state, dict) or git_state.get("error"):
        return False
    if not isinstance(cp_git, dict):
        return False
    if cp_git.get("head_sha") != git_state.get("head_sha"):
        return False
    cur_dirty = set(git_state.get("dirty_files") or [])
    cp_dirty = set(cp_git.get("dirty_files") or [])
    if not cur_dirty.issubset(cp_dirty):
        return False
    if cur_dirty and cp_git.get("diff_stat_sha") != git_state.get("diff_stat_sha"):
        return False
    return True


def lookup_checkpoint_for_issue(sr: Path | str, issue: dict | None) -> dict | None:
    if not isinstance(issue, dict):
        return None
    for ref in (issue.get("ref"), *(issue.get("work", {}).get("previous_refs") or [])):
        if isinstance(ref, str) and ref:
            cp = read_checkpoint(sr, ref, fail_open=True)
            if cp is not None:
                return cp
    return None


def _resolve_norm_path(value: Any) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return Path(value).expanduser().resolve()
    except OSError:
        return None


def _is_open_cp(cp: dict | None) -> bool:
    return bool(cp) and (
        cp.get("state") in OPEN_CHECKPOINT_STATES
        or (cp.get("incomplete") is True and cp.get("state") != "resolved")
    )


def find_open_checkpoint(sr: Path | str, *, ref: str | None = None, session: str | None = None,
                         cwd: str | None = None, previous_refs: Any = None) -> dict | None:
    """Find an open checkpoint (`active`, `stalled`, `replanning`, `escalated_hitl`, or `incomplete`).

    When `ref` is given, strictly scope to `ref`, its `previous_refs`, and `session-<session>` (never
    scan unrelated issues by `cwd`). When `ref` is None, match `cp["session"] == session` across all
    open checkpoints before falling back to `cwd`.
    """
    candidates: list[str] = []
    if ref:
        candidates.append(ref)
        prevs = list(previous_refs) if previous_refs is not None else []
        if not prevs:
            try:
                iss = load_issues(sr).get(ref) or {}
                prevs = list((iss.get("work") or {}).get("previous_refs") or [])
            except StopsError:
                prevs = []
        for prev in prevs:
            if isinstance(prev, str) and prev and prev not in candidates:
                candidates.append(prev)
    if session and safe_session(session):
        sess_ref = f"session-{session}"
        if sess_ref not in candidates:
            candidates.append(sess_ref)
    for cand in candidates:
        cp = read_checkpoint(sr, cand, fail_open=True)
        if _is_open_cp(cp):
            return cp
    if ref:
        return None
    open_cps = list_checkpoints(sr, states=OPEN_CHECKPOINT_STATES)
    if session:
        for cp in open_cps:
            if cp.get("session") == session:
                return cp
    cwd_path = _resolve_norm_path(cwd)
    cwd_place_root = _resolve_norm_path(git_place(cwd).get("root")) if cwd else None
    for cp in open_cps:
        g = cp.get("git") if isinstance(cp.get("git"), dict) else {}
        wt_raw = g.get("worktree") or g.get("repo")
        wt_path = _resolve_norm_path(wt_raw)
        if wt_path is None:
            continue
        if cwd_place_root is not None:
            if cwd_place_root == wt_path:
                return cp
        elif cwd_path is not None and (cwd_path == wt_path or cwd_path.is_relative_to(wt_path)):
            return cp
    return None


def _collapse_ws(value: Any) -> str:
    return " ".join(str(value or "").split())


def format_checkpoint_banner(sr: Path | str, cp: dict, *, one_line: bool = False) -> str:
    """Compact recovery banner (<=3 lines, ~300 chars) or single-line pointer for prompt submit."""
    path = checkpoint_path(sr, cp["ref"])
    try:
        disp = "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        disp = str(path)
    state = _collapse_ws(cp.get("state") or "active")
    rem_items = [r for r in (cp.get("remaining") or []) if isinstance(r, dict)]
    rem_text = ", ".join(f"{_collapse_ws(r.get('id', '?'))}: {_collapse_ws(r.get('action'))[:40]}"
                         for r in rem_items[:2])
    pa = (cp.get("diagnosis") or {}).get("plan_adjustment") if isinstance(cp.get("diagnosis"), dict) else None
    plan_text = _collapse_ws(pa.get("new_approach")) if isinstance(pa, dict) else ""
    next_text = _collapse_ws(cp.get("next_command_or_prompt"))
    if one_line:
        tail = plan_text or rem_text or next_text or _collapse_ws(cp.get("summary"))
        line = f"loome checkpoint ({state}) at {disp}" + (f" — {tail}" if tail else "")
        return line[:240]
    lines = [f"loome checkpoint ({state}): {disp} [ref={_collapse_ws(cp['ref'])}]"]
    if plan_text:
        second = f"Plan: {plan_text[:95]}" + (f" | Remaining: {rem_text[:60]}" if rem_text else "")
        lines.append(second[:140])
    elif rem_text:
        lines.append(f"Remaining: {rem_text[:130]}")
    if next_text and len(lines) < 3:
        lines.append(f"Next: {next_text[:120]}")
    out = "\n".join(lines[:3])
    return out[:300]


def compute_progress_fingerprint(issue: dict | None, git_state: dict | None) -> str:
    """Pure-stdlib SHA-256 fingerprint over git state, met criteria, stage, and pending work."""
    gs = git_state if isinstance(git_state, dict) else {}
    iss = issue if isinstance(issue, dict) else {}
    work = iss.get("work") if isinstance(iss.get("work"), dict) else {}
    head_sha = gs.get("head_sha") or ""
    dirty_files = sorted(str(p) for p in (gs.get("dirty_files") or []))
    diff_stat_sha = gs.get("diff_stat_sha") or ""
    met_ac_ids = sorted(str(c.get("id")) for c in (iss.get("criteria") or []) if isinstance(c, dict) and c.get("met"))
    stage = str(work.get("stage") or iss.get("status") or "")
    pending_raw = work.get("pending") if isinstance(work.get("pending"), dict) else {}
    pending = sorted((str(k), str(v)) for k, v in pending_raw.items())
    payload = json.dumps(
        [head_sha, dirty_files, diff_stat_sha, met_ac_ids, stage, pending],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def write_stall_escalation(
    sr: Path | str,
    ref: str,
    *,
    session: str,
    host: str,
    stall_reason: str,
    mode: str | None,
    git_state: dict | None,
    fingerprint: str | None,
    reminder_count: int,
    no_progress_streak: int,
    failure_trace: list[str] | None = None,
    summary: str = "",
) -> dict:
    """Persist emergency stall checkpoint, stall queue item, wake marker, and `escalated:stalled` record."""
    safe_ref = safe_checkpoint_ref(ref)
    sr_path = Path(sr)
    with _Lock(sr):
        existing = read_checkpoint(sr, ref, fail_open=True) or {}
        trace = list(existing.get("failure_trace") or [])
        for entry in (failure_trace or []):
            if entry and entry not in trace[-1:]:
                trace.append(entry)
        trace.append(f"stalled ({stall_reason}) after {reminder_count} reminder(s), no_progress_streak={no_progress_streak}")
        cp = write_checkpoint(
            sr,
            ref,
            session=session,
            state="stalled",
            incomplete=True,
            needs_replan=True,
            summary=summary or existing.get("summary") or f"Stalled on {ref} ({stall_reason}).",
            git=git_state,
            failure_trace=trace,
            stall_reason=stall_reason,
            reminder_count=reminder_count,
            no_progress_streak=no_progress_streak,
            progress_fingerprint=fingerprint,
            _locked=True,
        )
        _ensure_safe_dir(stalls_dir(sr), stop_at=sr_path)
        stall_item = {
            "schema": 1,
            "ref": ref,
            "session": session,
            "stall_reason": stall_reason,
            "reminder_count": reminder_count,
            "no_progress_streak": no_progress_streak,
            "replan_count": cp.get("replan_count", 0),
            "checkpoint": f"checkpoints/{safe_ref}.json",
            "created_at": cp["created_at"],
            "updated_at": cp["updated_at"],
        }
        _write_private(stall_path(sr, ref), json.dumps(stall_item, ensure_ascii=False, indent=2) + "\n",
                       stop_at=sr_path)
    try:
        from core.workflow import wake  # noqa: PLC0415
        wake.drop(sr, f"stall-{safe_ref}")
    except Exception:  # noqa: BLE001 - wake drop is best-effort
        pass
    append_record(sr, {
        "ts": now_iso(),
        "host": host or "unknown",
        "session": session,
        "issue": ref,
        "channel": "stop",
        "class": "escalated:stalled",
        "rule": stall_reason,
        "would": "pass",
        "decision": "pass",
        "mode": mode,
        "guard": stall_reason,
    })
    return cp


# -- one bounce per turn ----------------------------------------------------------------------------


def _turns(sr: Path | str, now: dt.datetime | None = None) -> dict[str, dict]:
    """{session: {bounce: ts, asked: class, at: ts, ...}}, without entries older than the TTL."""
    out = {}
    for k, v in _read_work(sr, TURNS_FILE, {}).items():
        age = _age_s(v.get("at"), now) if isinstance(v, dict) else None
        if age is None or any(not isinstance(v.get(f, []), list) or not all(map(safe_session, v.get(f, [])))
                              for f in ("recent", "inherited")):
            raise StopsError(f"invalid stop state in {TURNS_FILE}; recover it before writing")
        if not isinstance(v.get("edited_files", []), list) or not all(isinstance(x, str) for x in v.get("edited_files", [])):
            raise StopsError(f"invalid stop state in {TURNS_FILE}; recover it before writing")
        if age < BOUNCE_TTL_S:
            out[k] = v
    return out


def turn_state(sr: Path | str, session: str, now: dt.datetime | None = None) -> dict:
    """Read-only copy of the current turn state for `session`."""
    return dict(_turns(sr, now).get(session, {}))


def bounced_this_turn(sr: Path | str, session: str, now: dt.datetime | None = None) -> bool:
    return bool(_turns(sr, now).get(session, {}).get("bounce"))


def begin_prompt(sr, session, turn_id, *, start_git_state: dict | None = None):
    """A fresh user turn may be unrelated. The owner renews work by tracking or reporting progress."""
    with _Lock(sr):
        turns = _turns(sr)
        prior = turns.get(session, {})
        seen = prior.get("recent", [])
        if turn_id and turn_id in seen:
            return False
        now = now_iso()
        entry: dict[str, Any] = {
            "at": now,
            "turn_started_at": now,
            "turn_started_ns": time.time_ns(),
            "awaiting_work": True,
            "turn_id": turn_id,
            "recent": (seen + [turn_id])[-8:] if turn_id else [],
            "reminder_count": 0,
            "no_progress_streak": 0,
            "checkpoint_requested": False,
            "edited_files": [],
        }
        if prior.get("session_start_banner_shown"):
            entry["checkpoint_banner_shown"] = True
        if isinstance(start_git_state, dict) and not start_git_state.get("error"):
            if start_git_state.get("head_sha"):
                entry["start_head_sha"] = start_git_state["head_sha"]
            if start_git_state.get("diff_stat_sha") is not None:
                entry["start_diff_stat_sha"] = start_git_state["diff_stat_sha"]
            if isinstance(start_git_state.get("dirty_files"), list):
                entry["start_dirty_files"] = list(start_git_state["dirty_files"][:50])
        turns[session] = entry
        inherited = {value for value in host_values("session_id_env") if safe_session(value) and value != session}
        if inherited:
            turns[session]["inherited"] = sorted(inherited)
        _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(turns), stop_at=Path(sr))
        return True


def checkpoint_banner_shown(sr: Path | str, session: str) -> bool:
    return bool(_turns(sr).get(session, {}).get("checkpoint_banner_shown"))


def mark_checkpoint_banner_shown(sr: Path | str, session: str, *, from_session_start: bool = False) -> None:
    if not safe_session(session):
        return
    with _Lock(sr):
        turns = _turns(sr)
        turn = dict(turns.get(session, {}))
        turn["checkpoint_banner_shown"] = True
        if from_session_start:
            turn["session_start_banner_shown"] = True
        turn.setdefault("at", now_iso())
        turns[session] = turn
        _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(turns), stop_at=Path(sr))


def record_turn_edit(sr: Path | str, session: str, path: str) -> None:
    """Record a file edit path against `session` for the current turn (bounded to MAX_EDITED_FILES)."""
    if not safe_session(session) or not isinstance(path, str) or not path.strip():
        return
    clean = path.strip()[:400]
    with _Lock(sr):
        turns = _turns(sr)
        turn = dict(turns.get(session, {}))
        edited = list(turn.get("edited_files") or [])
        if clean not in edited and len(edited) < MAX_EDITED_FILES:
            edited.append(clean)
        turn["edited_files"] = edited
        turn["at"] = now_iso()
        turns[session] = turn
        _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(turns), stop_at=Path(sr))


def turn_has_edits(sr: Path | str, session: str, cwd: str | None = None, *,
                   git_state: dict | None = None, git_state_fn: Any = None) -> bool:
    """True when the current turn recorded file edits or changed a linked worktree's HEAD/dirty state."""
    turn = _turns(sr).get(session, {})
    if turn.get("edited_files"):
        return True
    place = git_place(cwd)
    if not place.get("linked"):
        return False
    gs = git_state
    if gs is None and git_state_fn is not None:
        gs = git_state_fn(cwd)
    if gs is None:
        from core.workflow.worktree_state import inspect_worktree_state  # noqa: PLC0415
        gs = inspect_worktree_state(cwd)
    if not isinstance(gs, dict) or gs.get("error"):
        return False
    start_head = turn.get("start_head_sha")
    if start_head:
        if gs.get("head_sha") != start_head:
            return True
        cur_dirty = set(gs.get("dirty_files") or [])
        start_dirty = set(turn.get("start_dirty_files") or [])
        if not cur_dirty.issubset(start_dirty):
            return True
        if cur_dirty and gs.get("diff_stat_sha") != turn.get("start_diff_stat_sha"):
            return True
        return False
    return bool(gs.get("dirty_files"))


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


def _eval_persistent_turn(
    turn: dict,
    issue: dict | None,
    *,
    fingerprint: str | None,
    host_limit_hit: bool,
    pcfg: dict[str, Any],
) -> dict[str, Any]:
    """Pure evaluation of persistent turn counters and caps against current `turn` & `issue`."""
    reminder_count = int(turn.get("reminder_count") or 0)
    prev_streak = int(turn.get("no_progress_streak") or 0)
    last_fp = turn.get("last_fingerprint")
    checkpoint_requested = bool(turn.get("checkpoint_requested"))
    if reminder_count == 0:
        new_streak = 0
    elif fingerprint is not None and last_fp is not None and fingerprint == last_fp:
        new_streak = prev_streak + 1
    else:
        new_streak = 0
    max_rem = int(pcfg["max_reminders"])
    no_prog_lim = int(pcfg["no_progress_limit"])
    issue_cap = int(pcfg["max_total_reminders_per_issue"])
    issue_total = int((issue or {}).get("total_reminders") or 0)
    if new_streak == 0 and reminder_count < max_rem - 1:
        checkpoint_requested = False

    stall_reason = None
    if host_limit_hit:
        stall_reason = "host_limit_hit"
    elif reminder_count >= max_rem:
        stall_reason = "reminder_cap"
    elif issue is not None and issue_total >= issue_cap:
        stall_reason = "issue_reminder_cap"
    elif checkpoint_requested and new_streak >= no_prog_lim:
        stall_reason = "no_progress_cap"

    if stall_reason is not None:
        return {
            "exhausted": True,
            "stall_reason": stall_reason,
            "reminder_count": reminder_count,
            "no_progress_streak": new_streak,
        }
    return {
        "exhausted": False,
        "reminder_num": reminder_count + 1,
        "max_reminders": max_rem,
        "no_progress_streak": new_streak,
        "checkpoint_only": (new_streak >= no_prog_lim) or (reminder_count == max_rem - 1),
    }


def record_judgement(sr: Path | str, record: dict, turn_id: str | None, *,
                     persistent_cfg: dict | None = None, decision_detail: dict | None = None,
                     issue_ref: str | None = None) -> bool:
    """Serialize the turn check, record and bounce. Late callbacks must not displace a newer gate."""
    session = record["session"]
    pcfg = persistent_cfg if persistent_cfg is not None else load_persistent_config(sr)
    is_persistent_stop = bool(pcfg.get("enabled")) and record.get("channel") == "stop"
    has_persistent_detail = isinstance(decision_detail, dict) and any(
        k in decision_detail
        for k in ("reminder_num", "reminder_count", "max_reminders", "no_progress_streak",
                  "checkpoint_only", "stall_reason", "host_limit_hit", "escalate_now", "exhausted")
    )
    emit_telemetry = is_persistent_stop or has_persistent_detail
    with _Lock(sr):
        data = _turns(sr)
        turn = data.get(session, {})
        if (turn.get("terminal_gate") or turn.get("stalled_escalated")
                or (turn_id and turn.get("turn_id") and turn["turn_id"] != turn_id)):
            if isinstance(decision_detail, dict):
                decision_detail["exhausted"] = False
                decision_detail["escalate_now"] = False
                decision_detail["suppressed"] = True
            return False

        detail = decision_detail if isinstance(decision_detail, dict) else {}
        escalated_now = False
        issues: dict[str, dict] = {}
        cur_issue: dict | None = None
        if issue_ref and emit_telemetry:
            issues = load_issues(sr)
            cur_issue = issues.get(issue_ref)
        if is_persistent_stop:
            enforced = detail.get("mode") == "enforce"
            bound_eval = (
                enforced
                and detail.get("guard") not in ("unbound", "asked_this_turn")
                and (record["class"].startswith("avoidable:")
                     or (detail.get("host_limit_hit") and record["class"] == "uncertain:no_text" and detail.get("bound")))
            )
            if bound_eval and turn.get("awaiting_work") and record.get("rule") != "unbound_edits":
                record.update(decision="pass", would="pass", guard="one_bounce_per_turn")
                detail.update(exhausted=False, escalate_now=False)
            elif bound_eval:
                if issue_ref and not issues:
                    issues = load_issues(sr)
                    cur_issue = issues.get(issue_ref)
                ev = _eval_persistent_turn(
                    turn, cur_issue,
                    fingerprint=detail.get("fingerprint"),
                    host_limit_hit=bool(detail.get("host_limit_hit")),
                    pcfg=pcfg,
                )
                if ev["exhausted"]:
                    record.update(decision="pass", would="escalate", guard=ev["stall_reason"])
                    detail.update(
                        exhausted=True,
                        escalate_now=True,
                        stall_reason=ev["stall_reason"],
                        reminder_count=ev["reminder_count"],
                        no_progress_streak=ev["no_progress_streak"],
                    )
                    escalated_now = True
                elif record["class"].startswith("avoidable:"):
                    record.update(decision="bounce", would="bounce", guard=None)
                    detail.update(
                        exhausted=False,
                        escalate_now=False,
                        reminder_num=ev["reminder_num"],
                        max_reminders=ev["max_reminders"],
                        no_progress_streak=ev["no_progress_streak"],
                        checkpoint_only=ev["checkpoint_only"],
                    )
                    if issue_ref and issue_ref in issues:
                        issues[issue_ref]["total_reminders"] = int(issues[issue_ref].get("total_reminders") or 0) + 1
                        _save_issues(sr, issues)
        elif record["decision"] == "bounce" and (turn.get("bounce") or turn.get("awaiting_work")):
            record.update(decision="pass", would="pass", guard="one_bounce_per_turn")

        bounce = record["decision"] == "bounce"
        # Relayed questions and next-step boxes wait for a later turn. In-turn tools return an answer.
        terminal = record["channel"] == "stop" and record["class"].startswith("hitl:")
        if terminal or escalated_now or bounce or record["channel"] not in ("stop", "ask"):
            now = now_iso()
            if escalated_now:
                fields: dict[str, Any] = {
                    "stalled_escalated": True,
                    "terminal_gate": "escalated:stalled",
                }
            elif bounce:
                fields = {"bounce": now}
                if is_persistent_stop and isinstance(decision_detail, dict):
                    fields["reminder_count"] = int(
                        detail.get("reminder_num") or (int(turn.get("reminder_count") or 0) + 1)
                    )
                    fields["no_progress_streak"] = int(detail.get("no_progress_streak") or 0)
                    if detail.get("fingerprint") is not None:
                        fields["last_fingerprint"] = detail["fingerprint"]
                    fields["checkpoint_requested"] = bool(detail.get("checkpoint_only"))
            else:
                key = "terminal_gate" if terminal else "asked"
                fields = {key: record["class"]}
            data[session] = {**turn, **fields, "at": now}
            _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(data), stop_at=Path(sr))
        if emit_telemetry:
            if bounce:
                rec_rem_num = int(detail.get("reminder_num") or (int(turn.get("reminder_count") or 0) + 1))
            elif escalated_now:
                rec_rem_num = int(
                    detail.get("reminder_count") if detail.get("reminder_count") is not None
                    else (turn.get("reminder_count") or 0)
                )
            else:
                rec_rem_num = int(
                    detail.get("reminder_num") if detail.get("reminder_num") is not None
                    else (turn.get("reminder_count") or 0)
                )
            rec_max_rem = int(
                detail.get("max_reminders") if detail.get("max_reminders") is not None else pcfg["max_reminders"]
            )
            rec_streak = int(
                detail.get("no_progress_streak") if detail.get("no_progress_streak") is not None
                else (turn.get("no_progress_streak") or 0)
            )
            rec_total_rem = int((cur_issue or {}).get("total_reminders") or 0)
            record["reminder_num"] = rec_rem_num
            record["max_reminders"] = rec_max_rem
            record["no_progress_streak"] = rec_streak
            record["no_progress_limit"] = int(pcfg["no_progress_limit"])
            record["total_reminders"] = rec_total_rem
            record["max_total_reminders"] = int(pcfg["max_total_reminders_per_issue"])
            record["checkpoint_only"] = bool(detail.get("checkpoint_only", False))
            record["host_limit_hit"] = bool(detail.get("host_limit_hit", False))
            if detail.get("stall_reason"):
                record["stall_reason"] = str(detail["stall_reason"])
        append_record(sr, record)
        return bounce


def end_turn(sr: Path | str, session: str) -> None:
    """A turn really ended (a Stop that was not blocked): the next turn starts clean."""
    if session not in _turns(sr):
        return
    with _Lock(sr):
        data = _turns(sr)
        data.pop(session, None)
        _write_private(_work_dir(sr) / TURNS_FILE, json.dumps(data), stop_at=Path(sr))


def decide(sr: Path | str, cls: str, *, session: str, bound: bool, stop_hook_active: bool = False,
           asked: bool = False, modes: dict[str, str] | None = None, now: dt.datetime | None = None,
           issue: dict | None = None, fingerprint: str | None = None, host_limit_hit: bool = False,
           stop_attempt: int | None = None, persistent_cfg: dict | None = None,
           channel: str = "stop") -> dict:
    """{would, decision, mode, guard, ...}: `would` is what enforce mode does; `decision` what happens now.

    When `persistent.enabled` is False (default), enforces at most one bounce per turn.
    When `persistent.enabled` is True, allows multi-reminder continuations up to `max_reminders`
    (fast-forwarding at `no_progress_limit` to `checkpoint_only`) and signals exhaustion on cap
    or `host_limit_hit` (only in `enforce` mode).
    """
    pcfg = persistent_cfg if persistent_cfg is not None else load_persistent_config(sr)
    resolved_modes = modes or load_modes(sr)
    out: dict[str, Any] = {
        "would": "pass",
        "decision": "pass",
        "mode": None,
        "guard": None,
        "bound": bound,
        "host_limit_hit": host_limit_hit,
        "fingerprint": fingerprint,
        "stop_attempt": stop_attempt,
    }
    if not cls.startswith("avoidable:"):
        if host_limit_hit and pcfg.get("enabled") and channel == "stop" and bound and cls == "uncertain:no_text":
            idle_mode = resolved_modes.get("idle", "observe")
            out["mode"] = idle_mode
            out["guard"] = "host_limit_hit"
            if idle_mode == "enforce":
                turn = _turns(sr, now).get(session, {})
                out.update(
                    exhausted=True,
                    stall_reason="host_limit_hit",
                    reminder_count=int(turn.get("reminder_count") or 0),
                    no_progress_streak=int(turn.get("no_progress_streak") or 0),
                )
        return out
    cause = cls.split(":", 1)[1]
    out["mode"] = resolved_modes.get(cause, "observe")

    if not pcfg.get("enabled") or channel != "stop":
        if host_limit_hit:
            out["guard"] = "host_limit_hit"
        elif not bound:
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

    if not bound:
        out["guard"] = "unbound"
        return out
    if asked:
        out["guard"] = "asked_this_turn"
        return out

    turn = _turns(sr, now).get(session, {})
    ev = _eval_persistent_turn(turn, issue, fingerprint=fingerprint, host_limit_hit=host_limit_hit, pcfg=pcfg)
    if ev["exhausted"]:
        out["guard"] = ev["stall_reason"]
        out["stall_reason"] = ev["stall_reason"]
        out["reminder_count"] = ev["reminder_count"]
        out["no_progress_streak"] = ev["no_progress_streak"]
        out["would"] = "escalate"
        if out["mode"] == "enforce":
            out["exhausted"] = True
        return out

    out.update(
        would="bounce",
        reminder_num=ev["reminder_num"],
        max_reminders=ev["max_reminders"],
        no_progress_streak=ev["no_progress_streak"],
        checkpoint_only=ev["checkpoint_only"],
    )
    if out["mode"] == "enforce":
        out["decision"] = "bounce"
    return out


def reason_for(
    cls: str,
    issue: dict | None,
    *,
    rule: str | None = None,
    checkpoint_only: bool = False,
    reminder_num: int | None = None,
    max_reminders: int | None = None,
    dirty_files: list[str] | None = None,
    session: str | None = None,
) -> str:
    """The text a bounce gives the agent: the rule, what to do, and how to declare a hard gate."""
    cause = cls.split(":", 1)[-1]
    rule_code = RULES.get(cause, "HITL-3")
    gate_hint = ("If this is a hard HITL gate, ask again with the gate declared as `[hitl:<gate>]` in the "
                 f"question (gates: {', '.join(g for g in GATES if g not in ('open_item', 'other'))}); "
                 "a declared gate always reaches the user.")
    ref = (issue or {}).get("ref") or "this issue"
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,191}", ref):
        ref = "this issue"
    rem_prefix = f"(reminder {reminder_num} of {max_reminders}) " if reminder_num and max_reminders else ""
    cli_cp = "python3 -B ~/.loome/core/delivery-workflow/delivery.py stops checkpoint"

    if checkpoint_only:
        target_flag = (
            f"--work-item {ref}"
            if issue is not None
            else (f"--session {session}" if session and safe_session(session) else "--session <id>")
        )
        return (
            f"loome stop control ({rule_code}) {rem_prefix}checkpoint_only: no further work retries remain before "
            f"escalation. Either complete the final check cleanly now, run `{cli_cp} {target_flag} "
            "--summary ... --remaining ...` to save exact progress and remaining work, or ask with `[hitl:<gate>]` "
            "if a hard gate blocks progress. " + gate_hint
        )

    if rule == "dirty_worktree":
        listed = ", ".join(str(f) for f in (dirty_files or [])[:5]) or "uncommitted files"
        extra = f" (+{len(dirty_files) - 5} more)" if dirty_files and len(dirty_files) > 5 else ""
        return (
            f"loome stop control ({rule_code}) {rem_prefix}dirty_worktree: {ref} cannot finish as done while "
            f"uncommitted changes remain ({listed}{extra}). Commit or clean the changes, or record them explicitly "
            f"with `{cli_cp} --work-item {ref} --summary ...`. " + gate_hint
        )

    if rule == "unbound_edits":
        sess_flag = f"--session {session}" if session and safe_session(session) else "--session <id>"
        return (
            f"loome stop control ({rule_code}) {rem_prefix}unbound_edits: this unbound turn modified files. "
            f"Continue if unfinished, bind/track the task (`stops track {sess_flag} ...` or `stops bind <issue>`), "
            f"or save a checkpoint (`{cli_cp} {sess_flag} --summary ...`) before stopping. "
            + gate_hint
        )

    if cause == "idle":
        left = ", ".join(c["id"] for c in unmet(issue or {})) or "none outstanding"
        if issue and issue.get("work"):
            return (f"loome stop control ({rule_code}): {rem_prefix}local checks for {ref} are still open. "
                    f"Unmet criteria: {left}. Respect the original scope and authorization. " + gate_hint)
        return (f"loome stop control ({rule_code}): {rem_prefix}{ref} is not done (unmet criteria: {left}) and no HITL item is open. "
                "Continue with the next ready step; keep independent work going on a partial block. Stop only when "
                "the criteria are met or at a hard gate. " + gate_hint)
    return (f"loome stop control ({rule_code}): {rem_prefix}this looks like a question on a step of {ref} that is already authorized "
            f"and reversible. If it is, proceed with your recommendation and list it at the end of the turn as "
            f"decided under {rule_code}. " + gate_hint)


# -- records ----------------------------------------------------------------------------------------


def append_record(sr: Path | str, record: dict) -> None:
    """One JSON line; never holds message text."""
    path = _private_dir(stops_dir(sr), stop_at=Path(sr)) / RECORDS_FILE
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
