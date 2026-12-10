"""Antigravity (Desktop App and `agy` CLI) side of the transcripts port.

Transcripts live at:
  - <ANTIGRAVITY_HOME or ~/.gemini/antigravity>/brain/<id>/.system_generated/logs/transcript.jsonl
  - <ANTIGRAVITY_CLI_HOME or ~/.gemini/antigravity-cli>/brain/<id>/.system_generated/logs/transcript.jsonl

Counting rules (only counts and identifiers leave `count()`, never raw content):
  question_rounds     one `ask_question` call = 1; `questions_total` sums its `questions` array.
  text_questions      heuristic: the last assistant text before a human message ends with `?` or `？`.
  permission_prompts  None (unmeasured): `transcript.jsonl` records `BypassSandbox=true` escalations
                      and sandbox errors, not interactive UI allow/deny clicks. `permission_by_tool`
                      counts observed `BypassSandbox=true` escalations and sandbox blocks.
  user_interrupts     0 (Antigravity `transcript.jsonl` does not record explicit interrupt markers).

Signal emission (`emit_events()`, design §5.1, §10):
  Reads compact `PLANNER_RESPONSE` / `GENERIC` / `USER_INPUT` steps, pairs tool calls FIFO with
  model tool-output steps in the same turn, and emits redacted `permission`, `tool_error`, and
  structural `nudge` events (PV-2/PV-3: never stores raw user text or secrets). Antigravity
  `transcript.jsonl` records no interrupt markers, so no `correction` events are emitted.

Standard library only. Never follows symlinks outside `brain/`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from pathlib import Path

SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
QUESTION_TAIL = 400
QUESTION_MARKS = ("?", "？")

# Match adapters/antigravity/hook_bridge.py:_translate_tool so live PostToolUse events
# and transcript-emitted events hash to the exact same signal fingerprint (design §5.2).
_CANONICAL_TOOLS = {
    "run_command": "Bash",
    "write_to_file": "Write",
    "write_file": "Write",
    "replace_file_content": "Edit",
    "edit_file": "Edit",
    "multi_replace_file_content": "MultiEdit",
    "view_file": "Read",
    "read_file": "Read",
    "ask_question": "AskUserQuestion",
}

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_META_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.S)
_SETTINGS_RE = re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.S)
_WORKSPACE_RE = re.compile(r"(?:Command Working Directory:\s*|Active Workspaces:\s*\n\s*-\s*)([^\n]+)")
_SANDBOX_ERR_RE = re.compile(r"There were sandbox errors that may or may not be related to the failure", re.I)
_NONZERO_EXIT_RE = re.compile(r"(?:^|\n)\s*(?:Command exited with code|Process exited with code|exit code[: ]+)\s*([1-9]\d*)", re.I)
_TOOL_ERR_RE = re.compile(r"Encountered error in tool execution", re.I)

_SHORT_REPLY_MAX_LEN = 20
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_short_reply(text: str) -> bool:
    s = text.strip()
    return bool(s) and len(s) <= _SHORT_REPLY_MAX_LEN and not s.startswith(("/", "<"))
_AUTH_HDR_RE = re.compile(r"(?i)(authorization[\s:=]+(?:(?:bearer|basic|token)\s+))[^\s\"',;]+")
_SEC_RE = re.compile(
    r"(?i)((?:token|secret|password|passwd|cookie|authorization|api[_-]?key|bearer|private[_-]?key)"
    r"[\s=:\"']+)[^\s\"',;]+"
)
_TOK_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{25,}|xox[baprs]-[A-Za-z0-9-]{16,})\b"
)
_LSEC_RE = re.compile(r"\b(?=[A-Za-z0-9_-]*[A-Za-z])(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{32,}\b")
_MAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PH_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s]?)?(?:1[3-9]\d{9}|\d{3}[-.\s]\d{3}[-.\s]\d{4})(?!\d)")
_HOME_RE = re.compile(r"/(?:Users|home)/[^/\s\"']+")


def _expand_with_home(raw: str, home: Path) -> Path:
    if raw == "~":
        return home
    if raw.startswith("~/"):
        return home / raw[2:]
    return Path(raw).expanduser()


def antigravity_roots(env) -> list[tuple[str, Path]]:
    home = Path(env.get("HOME") or os.path.expanduser("~")).expanduser()
    app_raw = env.get("ANTIGRAVITY_HOME")
    cli_raw = env.get("ANTIGRAVITY_CLI_HOME")
    app = _expand_with_home(app_raw, home) if app_raw else (home / ".gemini" / "antigravity")
    cli = _expand_with_home(cli_raw, home) if cli_raw else (home / ".gemini" / "antigravity-cli")
    return [("app", app), ("cli", cli)]


def _safe_transcript_path(brain: Path, candidate: Path) -> bool:
    """True only when `candidate` and every segment below `brain` are non-symlinks inside `brain`."""
    try:
        brain_res = brain.resolve()
        cur = candidate
        while True:
            if cur.is_symlink():
                return False
            if cur == brain:
                break
            if cur.parent == cur:
                return False
            cur = cur.parent
        return candidate.is_file() and candidate.resolve().is_relative_to(brain_res)
    except OSError:
        return False


def read_jsonl(path: Path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                yield rec


def _unquote(val):
    if not isinstance(val, str):
        return val
    s = val.strip()
    if (s.startswith('"') and s.endswith('"')) or s in ("true", "false", "null") or s.startswith(("{", "[")):
        try:
            return json.loads(s)
        except ValueError:
            pass
    return val


def _as_str(val) -> str:
    u = _unquote(val)
    return "" if u is None else str(u)


def _is_truthy(val) -> bool:
    v = _unquote(val)
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() == "true"
    return bool(v)


def _extract_user_text(content: str) -> str:
    m = _USER_REQ_RE.search(content)
    if m:
        return m.group(1).strip()
    text = _META_RE.sub("", content)
    text = _SETTINGS_RE.sub("", text)
    return text.strip()


def _redact_text(text: str, max_len: int = 200) -> str:
    s = str(text or "")
    for h in sorted({str(Path.home()), str(Path.home().resolve())}, key=len, reverse=True):
        if h and h != "/":
            s = re.sub(re.escape(h) + r"(?=[/'\"\s]|$)", "~", s)
    s = _HOME_RE.sub("~", s)
    s = _AUTH_HDR_RE.sub(r"\1<redacted>", s)
    s = _SEC_RE.sub(r"\1<redacted>", s)
    s = _TOK_RE.sub("<token>", s)
    s = _MAIL_RE.sub("<email>", s)
    s = _PH_RE.sub("<phone>", s)
    s = _LSEC_RE.sub("<id>", s)
    return " ".join(s.split())[:max_len]


def _command_head(cmd: str) -> str:
    if not isinstance(cmd, str) or not cmd.strip():
        return ""
    tokens = cmd.strip().split()
    while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
        tokens.pop(0)
    return _redact_text(" ".join(tokens[:2]), 40) if tokens else ""


def locate(session_id: str, env) -> list[Path]:
    if not SESSION_ID.match(session_id):
        return []
    hits: list[Path] = []
    seen: set[Path] = set()
    for _, root in antigravity_roots(env):
        if root.is_symlink():
            continue
        brain = root / "brain"
        if brain.is_symlink() or not brain.is_dir():
            continue
        cand = brain / session_id / ".system_generated" / "logs" / "transcript.jsonl"
        if not _safe_transcript_path(brain, cand):
            continue
        rp = cand.resolve()
        if rp not in seen:
            seen.add(rp)
            hits.append(cand)
    return sorted(hits)


def detect(path: Path) -> bool:
    for i, rec in enumerate(read_jsonl(path)):
        if "sessionId" in rec or rec.get("type") == "session_meta":
            return False
        if "step_index" in rec and rec.get("type") in (
            "PLANNER_RESPONSE", "USER_INPUT", "GENERIC", "SYSTEM_PROMPT"
        ):
            return True
        if i >= 20:
            break
    return False


def companions(path: Path) -> list[tuple[Path, str]]:
    return []


def describe(path: Path) -> dict:
    parts = path.parts
    session_id = (
        path.parents[2].name
        if (len(parts) >= 4 and path.parent.name == "logs"
            and path.parents[1].name == ".system_generated" and path.parents[2].name)
        else path.stem
    )
    entrypoint = None
    if "antigravity-cli" in parts:
        entrypoint = "cli"
    elif "antigravity" in parts:
        entrypoint = "app"
    meta = {
        "session_id": session_id,
        "cli_version": None,
        "entrypoint": entrypoint,
        "cwd": None,
        "git_branch": None,
        "models": [],
        "started_at": None,
        "ended_at": None,
    }
    models: set[str] = set()
    for rec in read_jsonl(path):
        ts = rec.get("created_at")
        if isinstance(ts, str) and ts:
            meta["started_at"] = meta["started_at"] or ts
            meta["ended_at"] = ts
        model = rec.get("model") or rec.get("model_name")
        if isinstance(model, str) and model.strip():
            models.add(model.strip())
        if meta["cwd"] is None and isinstance(rec.get("content"), str):
            for m in _WORKSPACE_RE.finditer(rec["content"]):
                cand = m.group(1).strip()
                if (cand.startswith(("/", "~/"))
                        and not any(ch in cand for ch in ("<", ">", '"', "'", "\n", "\r", "\\"))):
                    meta["cwd"] = cand
                    break
    meta["models"] = sorted(models)
    return meta


def count(path: Path) -> dict:
    m = {
        "question_rounds": 0,
        "questions_total": 0,
        "text_questions": 0,
        "permission_approved": 0,
        "permission_denied": 0,
        "permission_unattended": 0,
        "permission_by_tool": {},
        "permission_prompts": None,
        "user_interrupts": 0,
        "human_messages": 0,
        "tool_calls": 0,
        "subagent_files": 0,
        "tokens": None,
        "cost_usd": None,
    }
    last_text, pending = "", False
    pending_calls: list[dict] = []

    for step in read_jsonl(path):
        stype = step.get("type")
        source = step.get("source")
        if stype == "PLANNER_RESPONSE":
            pending_calls = []
            content = step.get("content")
            if isinstance(content, str) and content.strip():
                last_text, pending = content, True
            for tc in step.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                m["tool_calls"] += 1
                pending = False
                name = str(tc.get("name") or "")
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                bypass = _is_truthy(args.get("BypassSandbox")) if name == "run_command" else False
                if name == "ask_question":
                    m["question_rounds"] += 1
                    qs = _unquote(args.get("questions"))
                    if isinstance(qs, list):
                        m["questions_total"] += len(qs)
                elif name == "run_command" and bypass:
                    m["permission_by_tool"]["run_command"] = m["permission_by_tool"].get("run_command", 0) + 1
                pending_calls.append({"name": name, "bypass": bypass})
        elif stype == "GENERIC" and source == "MODEL" and pending_calls:
            call = pending_calls.pop(0)
            out_txt = str(step.get("content") or "")
            if call["name"] == "run_command" and not call["bypass"] and _SANDBOX_ERR_RE.search(out_txt):
                m["permission_by_tool"]["run_command"] = m["permission_by_tool"].get("run_command", 0) + 1
        elif source == "USER_EXPLICIT" and stype == "USER_INPUT":
            pending_calls = []
            txt = _extract_user_text(str(step.get("content") or ""))
            if not txt:
                continue
            tail = last_text.rstrip()[-QUESTION_TAIL:]
            if m["human_messages"] and pending and any(q in tail for q in QUESTION_MARKS):
                m["text_questions"] += 1
            m["human_messages"] += 1
            pending = False
    return m


def discover_transcripts(env, *, since_days: int = 14) -> list[Path]:
    """Return Antigravity App and CLI transcript JSONL files modified within `since_days`."""
    cutoff = time.time() - since_days * 86400
    found: list[Path] = []
    seen: set[Path] = set()
    for _, root in antigravity_roots(env):
        if root.is_symlink():
            continue
        brain = root / "brain"
        if brain.is_symlink() or not brain.is_dir():
            continue
        try:
            conv_dirs = sorted(brain.iterdir())
        except OSError:
            continue
        for cdir in conv_dirs:
            if cdir.is_symlink() or not cdir.is_dir():
                continue
            cand = cdir / ".system_generated" / "logs" / "transcript.jsonl"
            if not _safe_transcript_path(brain, cand):
                continue
            try:
                if cand.stat().st_mtime < cutoff:
                    continue
                rp = cand.resolve()
            except OSError:
                continue
            if rp not in seen:
                seen.add(rp)
                found.append(cand)
    return sorted(found)


def _canonical_tool(name: str) -> str:
    return _CANONICAL_TOOLS.get(name, name)


def _mtime_iso(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return dt.datetime.fromtimestamp(0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def emit_events(path: Path, *, repo: str | None = None, subject_version: str = "") -> list[dict]:
    """Extract normalized, redacted signal events from one Antigravity transcript (PV-2, PV-3)."""
    meta = describe(path)
    session_id = meta.get("session_id") or path.stem
    derived_repo = repo if repo is not None else (Path(meta["cwd"]).name if meta.get("cwd") else "")
    fallback_ts = meta.get("started_at") or _mtime_iso(path)
    last_ts = fallback_ts
    pending_calls: list[dict] = []
    events: list[dict] = []
    after_agent_turn = False
    last_tool_kind: str | None = None
    has_wrap_ask = False

    for step in read_jsonl(path):
        raw_ts = step.get("created_at")
        if isinstance(raw_ts, str) and raw_ts.strip():
            last_ts = raw_ts.strip()
        ts = last_ts
        stype = step.get("type")
        source = step.get("source")

        if stype == "PLANNER_RESPONSE":
            pending_calls = []
            content = step.get("content")
            if isinstance(content, str) and content.strip():
                after_agent_turn = True
                last_tool_kind = None
                has_wrap_ask = False
            for tc in step.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                after_agent_turn = True
                raw_name = str(tc.get("name") or "unknown")
                canon_name = _canonical_tool(raw_name)
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                if raw_name in ("ask_question", "AskUserQuestion"):
                    last_tool_kind = "question"
                elif raw_name == "ExitPlanMode":
                    last_tool_kind = "plan"
                else:
                    last_tool_kind = "other"
                has_wrap_ask = raw_name.endswith("wrap_up") and bool(_as_str(args.get("ask")).strip())
                bypass = _is_truthy(args.get("BypassSandbox")) if raw_name == "run_command" else False
                cmd = _as_str(args.get("CommandLine")) if raw_name == "run_command" else ""
                chead = _command_head(cmd)
                if raw_name == "run_command" and bypass:
                    feats = {"tool": canon_name, "mech": "sandbox_bypass"}
                    if chead:
                        feats["command_head"] = chead
                    events.append({
                        "at": ts, "host": "antigravity", "session": session_id, "repo": derived_repo,
                        "kind": "permission", "features": feats,
                        "subject_version": subject_version,
                        "detail": _redact_text(f"BypassSandbox requested for {canon_name} ({chead or 'command'})"),
                    })
                pending_calls.append({"raw_name": raw_name, "name": canon_name, "bypass": bypass, "cmd_head": chead, "ts": ts})

        elif stype == "GENERIC" and source == "MODEL" and pending_calls:
            call = pending_calls.pop(0)
            out_txt = str(step.get("content") or "")
            raw_name = call["raw_name"]
            tname = call["name"]
            chead = call["cmd_head"]
            ev_ts = (raw_ts.strip() if isinstance(raw_ts, str) and raw_ts.strip() else call["ts"]) or last_ts
            if raw_name == "run_command" and not call["bypass"] and _SANDBOX_ERR_RE.search(out_txt):
                feats = {"tool": tname, "mech": "sandbox_error"}
                if chead:
                    feats["command_head"] = chead
                events.append({
                    "at": ev_ts, "host": "antigravity", "session": session_id, "repo": derived_repo,
                    "kind": "permission", "features": feats,
                    "subject_version": subject_version,
                    "detail": _redact_text(f"sandbox error on {tname} ({chead or 'command'})"),
                })
            elif (raw_name == "run_command" and _NONZERO_EXIT_RE.search(out_txt)) or _TOOL_ERR_RE.search(out_txt):
                feats = {"tool": tname, "error_class": "tool_error"}
                if chead:
                    feats["command_head"] = chead
                events.append({
                    "at": ev_ts, "host": "antigravity", "session": session_id, "repo": derived_repo,
                    "kind": "tool_error", "features": feats,
                    "subject_version": subject_version,
                    "detail": _redact_text(f"{tname}: {out_txt}"),
                })

        elif source == "USER_EXPLICIT" and stype == "USER_INPUT":
            pending_calls = []
            txt = _extract_user_text(str(step.get("content") or ""))
            if not txt:
                continue
            if (after_agent_turn and not has_wrap_ask
                    and last_tool_kind not in ("question", "plan")
                    and _is_short_reply(txt)):
                events.append({
                    "at": ts, "host": "antigravity", "session": session_id, "repo": derived_repo,
                    "kind": "nudge", "features": {"mech": "short_reply_after_stop"},
                    "subject_version": subject_version,
                    "detail": "short user reply after agent stop without structured question",
                })
            after_agent_turn = False
            last_tool_kind = None
            has_wrap_ask = False

    return events
