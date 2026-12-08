"""Stop control: issue bindings, stop records and the stop classifier (docs/design/stop-control.md).

Standard library only, no network, no model call: the stop-judgement hook imports this on every
turn end, so it stays small and lazy. Everything is machine-local under `<state-root>/stops/`
(directories 0700, files 0600) and the mode file `<state-root>/config/stop-control.json`.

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
from pathlib import Path
from typing import Any

DIRNAME = "stops"
ISSUES_FILE = "issues.json"
RECORDS_FILE = "records.jsonl"
TURNS_FILE = "turns.json"
CONFIG_REL = ("config", "stop-control.json")
MODES = ("observe", "enforce")
CAUSES = ("continue", "adopt_recommendation", "idle")  # the avoidable causes; each has a mode
ISSUE_STATUSES = ("draft", "ready", "done")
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
        self.path = _private_dir(stops_dir(sr)) / ".lock"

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
    data = _read_json(stops_dir(sr) / ISSUES_FILE, {}).get("issues")
    return data if isinstance(data, dict) else {}


def _save_issues(sr: Path | str, issues: dict[str, dict]) -> None:
    _write_private(stops_dir(sr) / ISSUES_FILE, json.dumps({"schema": 1, "issues": issues}, ensure_ascii=False, indent=1))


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


def bind(sr: Path | str, ref: str, *, session: str | None = None, cwd: str | None = None,
         desktop_session: str | None = None) -> dict:
    """Bind a session (by id and/or working directory) to an issue. Rebinding moves the session."""
    if not (session or cwd):
        raise StopsError("bind needs --session or --cwd (or both)", "usage")
    cwd = str(Path(cwd).expanduser().resolve()) if cwd else None
    with _Lock(sr):
        issues = load_issues(sr)
        for other in issues.values():  # one issue per session id and per directory
            kept = []
            for b in other.get("sessions", []):
                if cwd and b.get("cwd") == cwd:
                    continue
                if session and session in b.get("ids", []):
                    b["ids"] = [i for i in b["ids"] if i != session]
                    if not b["ids"] and not b.get("cwd"):
                        continue
                kept.append(b)
            other["sessions"] = kept
        issue = _issue(issues, ref, create=True)
        issue["sessions"].append({"ids": [session] if session else [], "cwd": cwd,
                                  "desktop_session": desktop_session, "bound_at": now_iso()})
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


def _run_store_issue(sr: Path | str, session: str) -> str | None:
    """The intake item of an autopilot run with this session id (read-only; None when unreadable)."""
    db = Path(sr) / "workflow" / "runs.db"
    if not session or not db.is_file():
        return None
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.2)
        try:
            row = conn.execute("SELECT intake_ref FROM runs WHERE session_id = ? AND intake_ref IS NOT NULL "
                               "ORDER BY created_at DESC LIMIT 1", (session,)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - an unreadable run store is "no binding"
        return None
    return row[0] if row and row[0] else None


def lookup(sr: Path | str, session: str | None, cwd: str | None = None, *, learn: bool = True) -> dict | None:
    """{issue, via, binding} for a session, else None.

    Order: the session id, then the longest bound directory containing `cwd` (the id is then
    remembered on that binding), then the autopilot run store (`via: run_store`; such a run has
    no criteria here unless the issue was also set up in stop control).
    """
    issues = load_issues(sr)
    if session:
        for issue in issues.values():
            for b in issue.get("sessions", []):
                if session in b.get("ids", []):
                    return {"issue": issue, "via": "session", "binding": b}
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
    ref = _run_store_issue(sr, session or "")
    if ref:
        return {"issue": issues.get(ref) or {"ref": ref, "status": "draft", "criteria": [], "sessions": []},
                "via": "run_store", "binding": None}
    return None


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
    return issue.get("status") == "done" or (bool(issue.get("criteria")) and not unmet(issue))


def should_run(issue: dict) -> bool:
    """Ready to run, not finished, not paused."""
    return issue.get("status") == "ready" and not is_done(issue) and not issue.get("paused")


def open_items_for(sr: Path | str, ref: str) -> list[dict]:
    """Open HITL items whose origin names this issue (core/handoff/hitl.py; folded read-only)."""
    path = Path(sr) / "hitl" / "items.jsonl"
    if not path.is_file():
        return []
    import sys
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from core.handoff import hitl  # noqa: PLC0415 - only when a HITL store exists
    out = []
    for item in hitl.list_items(Path(sr), status="open"):
        origin = item.get("origin") or {}
        if origin.get("ref") == ref or origin.get("issue") == ref:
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
    for k, v in _read_json(stops_dir(sr) / TURNS_FILE, {}).items():
        age = _age_s(v.get("at"), now) if isinstance(v, dict) else None
        if age is not None and age < BOUNCE_TTL_S:
            out[k] = v
    return out


def _set_turn(sr: Path | str, session: str, now: dt.datetime | None = None, **fields: Any) -> None:
    with _Lock(sr):
        data = _turns(sr, now)
        data[session] = {**data.get(session, {}), **fields, "at": now_iso(now)}
        _write_private(stops_dir(sr) / TURNS_FILE, json.dumps(data))


def bounced_this_turn(sr: Path | str, session: str, now: dt.datetime | None = None) -> bool:
    return bool(_turns(sr, now).get(session, {}).get("bounce"))


def asked_this_turn(sr: Path | str, session: str, now: dt.datetime | None = None) -> str | None:
    """The class of an ask that passed to the user earlier in this turn, if any."""
    return _turns(sr, now).get(session, {}).get("asked")


def mark_bounce(sr: Path | str, session: str, now: dt.datetime | None = None) -> None:
    _set_turn(sr, session, now, bounce=now_iso(now))


def mark_asked(sr: Path | str, session: str, cls: str, now: dt.datetime | None = None) -> None:
    _set_turn(sr, session, now, asked=cls)


def end_turn(sr: Path | str, session: str) -> None:
    """A turn really ended (a Stop that was not blocked): the next turn starts clean."""
    path = stops_dir(sr) / TURNS_FILE
    if session not in _read_json(path, {}):
        return
    with _Lock(sr):
        data = _turns(sr)
        data.pop(session, None)
        _write_private(path, json.dumps(data))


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
    if cause == "idle":
        left = ", ".join(c["id"] for c in unmet(issue or {})) or "none recorded as met"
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
