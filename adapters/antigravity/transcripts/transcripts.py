"""Antigravity (Desktop App and `agy` CLI) side of the transcripts port.

Transcripts live at:
  - <ANTIGRAVITY_HOME or ~/.gemini/antigravity>/brain/<id>/.system_generated/logs/transcript.jsonl
  - <ANTIGRAVITY_CLI_HOME or ~/.gemini/antigravity-cli>/brain/<id>/.system_generated/logs/transcript.jsonl
  - <HOME>/Library/Application Support/orca/agy-sessions/<provider>/brain/<id>/.system_generated/logs/transcript.jsonl

Counting rules (only counts and identifiers leave `count()`, never raw content):
  question_rounds     one `ask_question` call = 1; `questions_total` sums its `questions` array.
  text_questions      heuristic: the last assistant text before a human message ends with `?` or `？`.
  permission_prompts  None (unmeasured): `transcript.jsonl` records `BypassSandbox=true` escalations
                      and sandbox errors, not interactive UI allow/deny clicks. `permission_by_tool`
                      counts observed `BypassSandbox=true` escalations and sandbox blocks.
  user_interrupts     0 (Antigravity `transcript.jsonl` does not record explicit interrupt markers).

Signal emission (`emit_events()`, design §5.1, §10):
  Reads compact `PLANNER_RESPONSE` / `GENERIC` / `USER_INPUT` steps, pairs tool calls FIFO with
  model tool-output steps in the same turn, and emits redacted `permission` and `tool_error` events
  (PV-2/PV-3: never stores raw user text or secrets). It records no nudges or corrections.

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
QUESTION_MIN, ECHO_MIN = 4, 8
SENTENCE_END = re.compile(r"(?:[?？。!！]|\.(?=[\s*`]|$))[*`]*|(?=：|:\s)")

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

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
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
    roots: list[tuple[str, Path]] = [("app", app), ("cli", cli)]
    lib_orca = home / "Library" / "Application Support" / "orca"
    orca_base = lib_orca / "agy-sessions"
    if (not any(p.is_symlink() for p in (home / "Library", home / "Library" / "Application Support", lib_orca, orca_base))
            and orca_base.is_dir()):
        try:
            subdirs = sorted(orca_base.iterdir(), key=lambda p: p.name)
        except OSError:
            subdirs = []
        for sub in subdirs:
            if sub.is_symlink() or not sub.is_dir():
                continue
            brain = sub / "brain"
            if not brain.is_symlink() and brain.is_dir():
                roots.append((f"orca:{sub.name}", sub))
    return roots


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


def _locate_in_roots(session_id: str, env, *, include_cli: bool = True) -> list[Path]:
    if not SESSION_ID.match(session_id):
        return []
    hits: list[Path] = []
    seen: set[Path] = set()
    for kind, root in antigravity_roots(env):
        if not include_cli and kind == "cli":
            continue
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


def locate(session_id: str, env) -> list[Path]:
    return _locate_in_roots(session_id, env, include_cli=True)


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
    elif "orca" in parts and "agy-sessions" in parts:
        entrypoint = "orca"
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


def _extract_human_request(raw: str) -> str | None:
    """Strictly extract the user's message from a `<USER_REQUEST>` envelope for `human_turns()`.

    Only `<ADDITIONAL_METADATA>` and `<USER_SETTINGS_CHANGE>` blocks may surround `<USER_REQUEST>`;
    missing/nested `<USER_REQUEST>` tags, `<SYSTEM_MESSAGE>`, artifact comments, or any trailing
    non-whitespace outside the envelope return None so nothing ambiguous passes as owner words.
    """
    n = len(raw)

    def skip_outer_wrappers(pos: int) -> int | None:
        while pos < n:
            while pos < n and raw[pos].isspace():
                pos += 1
            for tag in ("ADDITIONAL_METADATA", "USER_SETTINGS_CHANGE"):
                open_t, close_t = f"<{tag}>", f"</{tag}>"
                if raw.startswith(open_t, pos):
                    end = raw.find(close_t, pos + len(open_t))
                    if end < 0 or open_t in raw[pos + len(open_t):end]:
                        return None
                    pos = end + len(close_t)
                    break
            else:
                break
        return pos

    pos = skip_outer_wrappers(0)
    if pos is None or not raw.startswith("<USER_REQUEST>", pos):
        return None
    body_start = pos + len("<USER_REQUEST>")
    close = raw.find("</USER_REQUEST>", body_start)
    if close < 0:
        return None
    body = raw[body_start:close]
    if "<USER_REQUEST>" in body or "</USER_REQUEST>" in body:
        return None
    tail = skip_outer_wrappers(close + len("</USER_REQUEST>"))
    if tail is None or tail != n:
        return None
    return body.strip()


def _when(step: dict) -> dt.datetime | None:
    raw = step.get("created_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        at = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


def _plain(line: str) -> str:
    """A line without list marks, emphasis and extra spaces."""
    return " ".join(re.sub(r"^\s*(?:\d+[.)]|[-#]+)\s+|[*`]", "", line).split())


def _questions(tool_calls) -> list[tuple[str, list[str]]]:
    """Questions asked via `ask_question`, each with the labels of its offered options."""
    out: list[tuple[str, list[str]]] = []
    for tc in tool_calls if isinstance(tool_calls, list) else ():
        if not isinstance(tc, dict) or tc.get("name") != "ask_question":
            continue
        args = tc.get("args")
        if not isinstance(args, dict):
            continue
        qs = _unquote(args.get("questions"))
        if not isinstance(qs, list):
            continue
        for q in qs:
            if not isinstance(q, dict):
                continue
            text = q.get("question")
            if not isinstance(text, str) or not text.strip():
                continue
            raw_opts = _unquote(q.get("options"))
            labels: list[str] = []
            if isinstance(raw_opts, list):
                for opt in raw_opts:
                    if isinstance(opt, dict) and opt.get("label"):
                        labels.append(str(opt["label"]))
                    elif isinstance(opt, str) and opt.strip():
                        labels.append(opt.strip())
            out.append((text, labels))
    return out


def _shown(content: str, tool_calls) -> str:
    asked = [" ".join([text, *(f"[{label}]" for label in labels)]) for text, labels in _questions(tool_calls)]
    return "\n".join(part for part in (content, *asked) if part.strip())


def _agent_lines(content: str, tool_calls) -> set[str]:
    lines = {_plain(line) for text in (content, *(q for q, _ in _questions(tool_calls))) for line in text.splitlines()}
    return {line for line in lines if len(line) >= (QUESTION_MIN if line.endswith(QUESTION_MARKS) else ECHO_MIN)}


def _echoes(text: str, agent_lines: set[str]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    start = 0
    for line in text.splitlines(keepends=True):
        ends = [len(line.rstrip()), *(m.end() for m in reversed(list(SENTENCE_END.finditer(line))))]
        out += [(start, start + end) for end in ends if _plain(line[:end]) in agent_lines][:1]
        start += len(line)
    return out


def human_turns(session_id: str, env) -> list[dict]:
    """Messages a person typed in an interactive App or Orca session (`app` or `orca:*` roots).

    Excludes `cli` (`~/.gemini/antigravity-cli`), where headless `agy -p` runs also write
    `USER_INPUT` with `source == "USER_EXPLICIT"`.
    """
    out: list[dict] = []
    for path in _locate_in_roots(session_id, env, include_cli=False):
        replies: list[tuple[dt.datetime, str]] = []
        agent_lines: set[str] = set()
        last: dt.datetime | None = None
        for step in read_jsonl(path):
            at = _when(step)
            if at is None:
                continue
            stype, source = step.get("type"), step.get("source")
            if stype == "PLANNER_RESPONSE" and source == "MODEL":
                content = step.get("content") if isinstance(step.get("content"), str) else ""
                tool_calls = step.get("tool_calls")
                agent_lines |= _agent_lines(content, tool_calls)
                shown = _shown(content, tool_calls)
                if shown:
                    replies.append((at, shown))
                continue
            if stype == "USER_INPUT" and source == "USER_EXPLICIT":
                raw = step.get("content")
                if not isinstance(raw, str):
                    continue
                text = _extract_human_request(raw)
                if not text:
                    continue
                seen = [(then, shown) for then, shown in replies if then <= at]
                before = "\n\n".join(shown for then, shown in seen if last is None or then > last) or (seen[-1][1] if seen else "")
                last = at
                out.append({
                    "text": text,
                    "echoes": _echoes(text, agent_lines),
                    "at": step["created_at"],
                    "before": before,
                    "queued": False,
                })
    return out


def session_roots(env) -> list[Path]:
    """Where `discover_transcripts` looks: a caller that must miss nothing checks that all of it can be read."""
    return [root if root.is_symlink() else root / "brain" for _, root in antigravity_roots(env)]


def discover_transcripts(env, *, since_days: int = 14) -> list[Path]:
    """Return Antigravity App, CLI, and Orca transcript JSONL files modified within `since_days`."""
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

    for step in read_jsonl(path):
        raw_ts = step.get("created_at")
        if isinstance(raw_ts, str) and raw_ts.strip():
            last_ts = raw_ts.strip()
        ts = last_ts
        stype = step.get("type")
        source = step.get("source")

        if stype == "PLANNER_RESPONSE":
            pending_calls = []
            for tc in step.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                raw_name = str(tc.get("name") or "unknown")
                canon_name = _canonical_tool(raw_name)
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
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

    return events


_TEL_MAX_API_MS = 600_000
_TEL_MAX_TOOL_MS = 600_000
_TEL_MAX_HUMAN_MS = 1_800_000


def _tel_ts_ms(raw) -> int | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp() * 1000)


def _tel_int(val) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def discover_telemetry_files(env) -> list[tuple[str, str, Path]]:
    """Return `(host, session_id, path)` for Antigravity Desktop, CLI, and Orca session transcripts."""
    out: list[tuple[str, str, Path]] = []
    seen: set[Path] = set()
    for _label, root in antigravity_roots(env):
        if root.is_symlink():
            continue
        brain = root / "brain"
        if brain.is_symlink() or not brain.is_dir():
            continue
        try:
            entries = sorted(brain.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for cdir in entries:
            if cdir.is_symlink() or not cdir.is_dir():
                continue
            sid = cdir.name
            if not SESSION_ID.match(sid):
                continue
            cand = cdir / ".system_generated" / "logs" / "transcript.jsonl"
            if not _safe_transcript_path(brain, cand):
                continue
            try:
                resolved = cand.resolve()
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            out.append(("antigravity", sid, cand))
    return out


def parse_telemetry_line(rec: dict, state: dict) -> list[dict]:
    """Parse one Antigravity `transcript.jsonl` step into normalized telemetry events."""
    ts_ms = _tel_ts_ms(rec.get("created_at"))
    if ts_ms is None:
        return []
    stype = rec.get("type")
    source = rec.get("source")
    last_ts = state.get("last_ts_ms")
    last_kind = state.get("last_kind")
    events: list[dict] = []

    if stype == "PLANNER_RESPONSE" and source == "MODEL":
        raw_model = rec.get("model") or rec.get("model_name")
        model = str(raw_model).strip() if isinstance(raw_model, str) and raw_model.strip() else state.get("last_model")
        if model:
            state["last_model"] = model
        in_tok = _tel_int(rec.get("input_tokens"))
        out_tok = _tel_int(rec.get("output_tokens"))
        cache_read = _tel_int(rec.get("cache_read_tokens"))
        cache_write = _tel_int(rec.get("cache_write_tokens"))
        ctx_tok = in_tok + cache_read + cache_write
        tcs = rec.get("tool_calls")
        tc_names = [
            str(tc.get("name") or "")
            for tc in (tcs if isinstance(tcs, list) else [])
            if isinstance(tc, dict)
        ]
        duration_ms = 0
        if isinstance(last_ts, int) and last_kind in ("human", "tool", "system", "hook"):
            delta = ts_ms - last_ts
            if 0 < delta <= _TEL_MAX_API_MS:
                duration_ms = delta
        step_idx = rec.get("step_index")
        dedup_key = f"step:{step_idx}" if isinstance(step_idx, int) and not isinstance(step_idx, bool) else None
        events.append({
            "ts_ms": ts_ms,
            "kind": "api",
            "model": model,
            "dedup_key": dedup_key,
            "duration_ms": duration_ms,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "context_tokens": ctx_tok,
            "tool_calls": len(tc_names),
        })
        state["pending_tools"] = tc_names
        state["last_kind"] = "api"
        state["last_ts_ms"] = ts_ms
    elif stype == "GENERIC" and source == "MODEL":
        pending = state.get("pending_tools")
        tool_name = None
        if isinstance(pending, list) and pending:
            tool_name = str(pending.pop(0) or "") or None
        duration_ms = 0
        if isinstance(last_ts, int) and last_kind in ("api", "tool"):
            delta = ts_ms - last_ts
            if 0 < delta <= _TEL_MAX_TOOL_MS:
                duration_ms = delta
        events.append({
            "ts_ms": ts_ms,
            "kind": "tool",
            "tool_name": tool_name,
            "duration_ms": duration_ms,
        })
        state["last_kind"] = "tool"
        state["last_ts_ms"] = ts_ms
    elif stype == "USER_INPUT" and source == "USER_EXPLICIT":
        duration_ms = 0
        if isinstance(last_ts, int) and last_kind in ("api", "tool"):
            delta = ts_ms - last_ts
            if 0 < delta <= _TEL_MAX_HUMAN_MS:
                duration_ms = delta
        events.append({
            "ts_ms": ts_ms,
            "kind": "human",
            "duration_ms": duration_ms,
        })
        state["pending_tools"] = []
        state["last_kind"] = "human"
        state["last_ts_ms"] = ts_ms
    elif stype == "SYSTEM_MESSAGE":
        state["last_kind"] = "system"
        state["last_ts_ms"] = ts_ms
    return events
