"""Claude Code side of the transcripts port (see core/bench/README.md).

Session transcripts live at <config>/projects/<project>/<session>.jsonl, where
<config> is $CLAUDE_CONFIG_DIR or ~/.claude (~ is the HOME of the given env). Subagent transcripts sit next to
it under <session>/subagents/*.jsonl and are collected with it.

Counting rules (here only counts and identifiers leave this module, never content):
  question_rounds        one AskUserQuestion call = 1, however many questions.
  text_questions         heuristic: the last assistant text before a human
                         message ends with a question mark in its tail.
  permission_prompts     a permission prompt the user answered
                         (permissionDecision.source starts with "user"), plus
                         a request denied only because nobody could answer it
                         (unattended runs: the tool result starts with
                         "Claude requested permissions"). Answers to
                         AskUserQuestion are logged the same way and are
                         excluded: they are question rounds.
  user_interrupts        the user stopped a turn ("[Request interrupted by user").
Permission prompts are counted in subagent transcripts too, since they reach
the same person; question rounds, human messages and tokens come from the
main one (subagent tokens are not totalled yet).
"""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
from pathlib import Path

ASK_TOOL = "AskUserQuestion"
UNATTENDED_DENIAL = "Claude requested permissions"
INTERRUPT_PREFIX = "[Request interrupted by user"
QUESTION_TAIL = 400
QUESTION_MARKS = ("?", "？")
# Entrypoints whose real records were checked: only a person's own messages have a human origin there. Checked on
# 2026-12-17 (app versions up to 2.1.347) by comparing 8302 texts agents had written with all 4138 such messages:
# sessions started from another one or from a suggested card have no origin, scheduled prompts `task-notification`,
# forwarded messages `peer`. Agent text was found only in quotes, pastes and the repeats `_echoes` finds.
CHECKED_ENTRYPOINTS = ("claude-desktop",)
QUESTION_MIN, ECHO_MIN = 4, 8  # characters; a shorter line may well be the person's own words
SENTENCE_END = re.compile(r"(?:[?？。!！]|\.(?=[\s*`]|$))[*`]*|(?=：|:\s)")
SHARED_COMMENT = re.compile(r"^\s*\[Artifact comment", re.MULTILINE)  # anyone with the page can write one
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def config_dir(env) -> Path:
    value = env.get("CLAUDE_CONFIG_DIR")
    return Path(value).expanduser() if value else Path(env.get("HOME") or os.path.expanduser("~")) / ".claude"


def read_jsonl(path):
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


def locate(session_id: str, env) -> list[Path]:
    if not SESSION_ID.match(session_id):
        return []
    root = config_dir(env) / "projects"
    return sorted(Path(p) for p in glob.glob(str(root / "*" / f"{session_id}.jsonl")))


def detect(path: Path) -> bool:
    for i, rec in enumerate(read_jsonl(path)):
        if "sessionId" in rec:
            return True
        if rec.get("type") == "session_meta" or i >= 20:
            return False
    return False


def companions(path: Path) -> list[tuple[Path, str]]:
    """Files in the session's folder (subagent transcripts and their .meta.json,
    saved tool results, ...), as (source, path relative to the transcript's folder).
    Symlinks are skipped so nothing outside the folder is copied."""
    sid = path.stem
    folder = path.parent / sid
    if folder.is_symlink() or not folder.is_dir():
        return []
    out = []
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder)
        # rglob does not descend into symlinked folders; skip symlinked files too.
        if p.is_symlink() or not p.is_file() or any(part.startswith(".") for part in rel.parts):
            continue
        out.append((p, f"{sid}/{rel.as_posix()}"))
    return out


def subagent_transcripts(path: Path) -> list[Path]:
    sub = path.parent / path.stem / "subagents"
    return [p for p in sorted(sub.glob("*.jsonl")) if p.is_file() and not p.is_symlink()]


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _tool_results(content) -> list[dict]:
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]


def _result_text(block) -> str:
    c = block.get("content")
    if isinstance(c, str):
        return c
    return _text(c)


def _is_human(rec) -> bool:
    if rec.get("type") != "user" or rec.get("isSidechain") or rec.get("isMeta"):
        return False
    origin = rec.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    content = (rec.get("message") or {}).get("content")
    if "toolUseResult" in rec or _tool_results(content):
        return False
    text = _text(content).lstrip()
    return bool(text) and not text.startswith(("<", INTERRUPT_PREFIX))


def _when(rec: dict) -> dt.datetime | None:
    try:
        at = dt.datetime.fromisoformat(str(rec.get("timestamp")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


def _plain(line: str) -> str:
    """A line without list marks, emphasis and extra spaces."""
    return " ".join(re.sub(r"^\s*(?:\d+[.)]|[-#]+)\s+|[*`]", "", line).split())


def _questions(content) -> list[tuple[str, list[str]]]:
    """The questions an assistant record asked with a tool, each with the labels of the answers it offered."""
    out = []
    for block in content if isinstance(content, list) else []:
        given = block.get("input") if isinstance(block, dict) and block.get("type") == "tool_use" else None
        if not isinstance(given, dict):
            continue
        asked = [(given.get("ask"), given.get("actions"))]
        asked += [(q.get("question"), q.get("options")) for q in given.get("questions") or [] if isinstance(q, dict)] \
            if isinstance(given.get("questions"), list) else []
        out += [(text, [str(o["label"]) for o in offered if isinstance(o, dict) and o.get("label")]
                 if isinstance(offered, list) else []) for text, offered in asked if isinstance(text, str) and text.strip()]
    return out


def _shown(content) -> str:
    """What an assistant record put before the person: its text, then its questions with the offered answers."""
    asked = [" ".join([text, *(f"[{label}]" for label in labels)]) for text, labels in _questions(content)]
    return "\n".join(part for part in (_text(content), *asked) if part.strip())


def _agent_lines(content) -> set[str]:
    """The lines an assistant record wrote for the person to read. Labels are left out: one the person clicked is
    their answer. A question counts when short too, as Chinese ones are."""
    lines = {_plain(line) for text in (_text(content), *(q for q, _ in _questions(content))) for line in text.splitlines()}
    return {line for line in lines if len(line) >= (QUESTION_MIN if line.endswith(QUESTION_MARKS) else ECHO_MIN)}


def _echoes(text: str, agent_lines: set[str]) -> list[tuple[int, int]]:
    """Where `text` repeats a whole line of the agent: as a line, or as the sentences a line begins with (a question
    put before its answer). Never part of a sentence: the rest of "Please do not merge it" would say the opposite."""
    out, start = [], 0
    for line in text.splitlines(keepends=True):
        ends = [len(line.rstrip()), *(m.end() for m in reversed(list(SENTENCE_END.finditer(line))))]
        out += [(start, start + end) for end in ends if _plain(line[:end]) in agent_lines][:1]
        start += len(line)
    return out


def human_turns(session_id: str, env) -> list[dict]:
    """Every message a person typed in this session: `text`, `echoes` (the [start, end) places in it that repeat
    the agent's lines without a mark), `at`, `before` (what the agent wrote
    and asked since the person's last message and by then, which is what the person could have seen) and
    `queued` (sent while the session was busy, so delivered later than `at`). Unlike `_is_human` this is proof, so it
    guesses nothing: the host must have recorded a human origin, at an entrypoint whose records were checked. Another session's message, a
    notification, a prompt that started a run and a comment from a shared page (anyone's) are left out."""
    out = []
    for path in locate(session_id, env):
        replies: list = []
        agent_lines: set[str] = set()
        last = None
        for rec in read_jsonl(path):
            at = _when(rec)
            if rec.get("isSidechain") or at is None:
                continue
            kind, src, content = rec.get("type"), rec, (rec.get("message") or {}).get("content")
            if kind == "assistant":
                agent_lines |= _agent_lines(content)
                replies += [(at, _shown(content))] if _shown(content) else []
                continue
            queued = kind == "attachment" and isinstance(rec.get("attachment"), dict)
            if queued:
                src = rec["attachment"]
                content = src.get("prompt")
                if src.get("type") != "queued_command":
                    continue
            elif kind != "user":
                continue
            # Blocks are stored without a line break; one that starts with a quote must stay a quote.
            text = "\n".join(_text([block]) for block in content) if isinstance(content, list) else _text(content)
            origin = src.get("origin")
            if (text.strip() and not src.get("isMeta") and isinstance(origin, dict) and origin.get("kind") == "human"
                    and rec.get("entrypoint") in CHECKED_ENTRYPOINTS
                    and not SHARED_COMMENT.search(text)):
                seen = [(then, shown) for then, shown in replies if then <= at]
                # All since the person's last message: a question may be followed by another one.
                before = "\n\n".join(shown for then, shown in seen if last is None or then > last) or (seen[-1][1] if seen else "")
                last = at
                out.append({"text": text, "echoes": _echoes(text, agent_lines), "at": rec["timestamp"], "before": before, "queued": queued})
    return out


def first_prompt(path: Path) -> str:
    """The text of the session's first prompt (typed, or sent by the session that started it)."""
    for rec in read_jsonl(path):
        if rec.get("type") != "user" or rec.get("isSidechain") or rec.get("isMeta"):
            continue
        content = (rec.get("message") or {}).get("content")
        if "toolUseResult" in rec or _tool_results(content):
            continue
        text = _text(content).strip()
        if text:
            return text
    return ""


def describe(path: Path) -> dict:
    meta = {"session_id": path.stem, "cli_version": None, "entrypoint": None, "cwd": None,
            "git_branch": None, "models": [], "started_at": None, "ended_at": None}
    models = set()
    for rec in read_jsonl(path):
        for key, field in (("cli_version", "version"), ("entrypoint", "entrypoint"),
                           ("cwd", "cwd"), ("git_branch", "gitBranch")):
            if meta[key] is None and isinstance(rec.get(field), str):
                meta[key] = rec[field]
        ts = rec.get("timestamp")
        if isinstance(ts, str):
            meta["started_at"] = meta["started_at"] or ts
            meta["ended_at"] = ts
        msg = rec.get("message")
        if rec.get("type") == "assistant" and isinstance(msg, dict):
            model = msg.get("model")
            if isinstance(model, str) and model and not model.startswith("<"):
                models.add(model)
    meta["models"] = sorted(models)
    return meta


def _permission_counts(path: Path, m: dict) -> None:
    tool_names = {}
    for rec in read_jsonl(path):
        t = rec.get("type")
        content = (rec.get("message") or {}).get("content")
        if t == "assistant" and isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tool_names[b.get("id")] = b.get("name") or "?"
            continue
        if t != "user":
            continue
        results = _tool_results(content)
        names = [tool_names.get(b.get("tool_use_id"), "?") for b in results]
        if ASK_TOOL in names:
            continue
        pd = rec.get("permissionDecision")
        source = str(pd.get("source") or "") if isinstance(pd, dict) else ""
        if source.startswith("user"):
            accepted = str(pd.get("decision") or "").startswith(("accept", "allow"))
            m["permission_approved" if accepted else "permission_denied"] += 1
            for name in names or ["?"]:
                m["permission_by_tool"][name] = m["permission_by_tool"].get(name, 0) + 1
        elif any(b.get("is_error") and _result_text(b).lstrip().startswith(UNATTENDED_DENIAL)
                 for b in results):
            m["permission_unattended"] += 1
            for name in names or ["?"]:
                m["permission_by_tool"][name] = m["permission_by_tool"].get(name, 0) + 1


def count(path: Path) -> dict:
    m = {"question_rounds": 0, "questions_total": 0, "text_questions": 0,
         "permission_approved": 0, "permission_denied": 0, "permission_unattended": 0,
         "permission_by_tool": {}, "user_interrupts": 0, "human_messages": 0,
         "tool_calls": 0, "subagent_files": 0, "tokens": None, "cost_usd": None}
    last_text, pending = "", False
    usage = {}
    for rec in read_jsonl(path):
        t = rec.get("type")
        if t == "cost-state" and isinstance(rec.get("totalCostUSD"), (int, float)):
            m["cost_usd"] = rec["totalCostUSD"]  # cumulative; keep the last one
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        if t == "assistant" and isinstance(msg.get("usage"), dict):
            # Streaming splits one API message into several lines sharing message.id.
            usage[msg.get("id") or rec.get("uuid")] = msg["usage"]
        if rec.get("isSidechain"):
            continue
        content = msg.get("content")
        if t == "assistant" and isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    m["tool_calls"] += 1
                    pending = False
                    if b.get("name") == ASK_TOOL:
                        m["question_rounds"] += 1
                        m["questions_total"] += len((b.get("input") or {}).get("questions") or [])
                elif b.get("type") == "text" and b.get("text", "").strip():
                    last_text, pending = b["text"], True
        elif t == "user":
            if _text(content).lstrip().startswith(INTERRUPT_PREFIX):
                m["user_interrupts"] += 1
                pending = False
            elif _is_human(rec):
                tail = last_text.rstrip()[-QUESTION_TAIL:]
                if m["human_messages"] and pending and any(q in tail for q in QUESTION_MARKS):
                    m["text_questions"] += 1
                m["human_messages"] += 1
                pending = False
    if usage:
        # Anthropic convention: input_tokens excludes cache reads and writes.
        m["tokens"] = {
            "input": sum(u.get("input_tokens", 0) or 0 for u in usage.values()),
            "output": sum(u.get("output_tokens", 0) or 0 for u in usage.values()),
            "cache_read": sum(u.get("cache_read_input_tokens", 0) or 0 for u in usage.values()),
            "cache_write": sum(u.get("cache_creation_input_tokens", 0) or 0 for u in usage.values()),
            "input_includes_cache": False,
        }
    _permission_counts(path, m)
    subs = subagent_transcripts(path)
    m["subagent_files"] = len(subs)
    for sub in subs:
        _permission_counts(sub, m)
    m["permission_prompts"] = (m["permission_approved"] + m["permission_denied"]
                               + m["permission_unattended"])
    return m


# --- automatic feedback chain: signal event emission (design §5.1, §12 step 3) ---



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


def _redact_text(text: str, max_len: int = 200) -> str:
    """Redact full text BEFORE truncating so secrets straddling the boundary are never leaked."""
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


def _cmd_head(tool_input) -> str:
    if not isinstance(tool_input, dict):
        return ""
    cmd = tool_input.get("command") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return ""
    tokens = cmd.strip().split()
    while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
        tokens.pop(0)
    return _redact_text(" ".join(tokens[:2]), 40) if tokens else ""


def session_roots(env) -> list[Path]:
    """Where `discover_transcripts` looks: a caller that must miss nothing checks that all of it can be read."""
    return [config_dir(env) / "projects"]


def discover_transcripts(env, *, since_days: int = 14) -> list[Path]:
    """Return top-level Claude Code session JSONL files modified within `since_days`."""
    import time  # noqa: PLC0415
    root = config_dir(env) / "projects"
    if root.is_symlink() or not root.is_dir():
        return []
    cutoff = time.time() - since_days * 86400
    found = []
    for proj in sorted(root.iterdir()):
        if proj.is_symlink() or not proj.is_dir():
            continue
        for p in sorted(proj.iterdir()):
            if p.is_symlink() or not p.is_file() or p.suffix != ".jsonl":
                continue
            try:
                if p.stat().st_mtime >= cutoff:
                    found.append(p)
            except OSError:
                continue
    return found


def emit_events(path: Path, *, repo: str | None = None, subject_version: str = "") -> list[dict]:
    """Extract normalized, redacted signal events from one Claude Code transcript (PV-2, PV-3)."""
    meta = describe(path)
    session_id = meta.get("session_id") or path.stem
    derived_repo = repo if repo is not None else (Path(meta["cwd"]).name if meta.get("cwd") else "")
    tool_calls: dict[str, tuple[str, str]] = {}
    events: list[dict] = []

    def _scan_file(file_path: Path, *, include_prompts: bool) -> None:
        for rec in read_jsonl(file_path):
            ts = rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else ""
            # A forked or resumed session copies earlier records, sessionId included, into a new
            # file (often in another project folder); keep the session the record happened in so
            # every copy shares one event key and is counted once.
            rec_sid = rec.get("sessionId")
            sid = rec_sid if isinstance(rec_sid, str) and SESSION_ID.match(rec_sid) else session_id
            t = rec.get("type")
            content = (rec.get("message") or {}).get("content")
            if t == "assistant" and isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        tid = b.get("id")
                        if tid:
                            tool_calls[tid] = (b.get("name") or "unknown", _cmd_head(b.get("input")))
                continue
            if t != "user":
                continue
            results = _tool_results(content)
            if results:
                names = [tool_calls.get(b.get("tool_use_id"), ("unknown", "")) for b in results]
                if any(n == ASK_TOOL for n, _ in names):
                    continue
                pd = rec.get("permissionDecision")
                source = str(pd.get("source") or "") if isinstance(pd, dict) else ""
                if source.startswith("user"):
                    tname, chead = names[0] if names else ("unknown", "")
                    feats = {"tool": tname, "mech": "permission"}
                    if chead:
                        feats["command_head"] = chead
                    events.append({
                        "at": ts, "host": "claude-code", "session": sid, "repo": derived_repo,
                        "kind": "permission", "features": feats, "subject_version": subject_version,
                        "detail": _redact_text(f"permission prompt for {tname}" + (f" ({chead})" if chead else "")),
                    })
                    continue
                for b in results:
                    tname, chead = tool_calls.get(b.get("tool_use_id"), ("unknown", ""))
                    rtext = _result_text(b).lstrip()
                    if b.get("is_error") and rtext.startswith(UNATTENDED_DENIAL):
                        feats = {"tool": tname, "mech": "permission"}
                        if chead:
                            feats["command_head"] = chead
                        events.append({
                            "at": ts, "host": "claude-code", "session": sid, "repo": derived_repo,
                            "kind": "permission", "features": feats, "subject_version": subject_version,
                            "detail": _redact_text(f"unattended permission denial for {tname}"),
                        })
                    elif b.get("is_error"):
                        feats = {"tool": tname, "error_class": "tool_error"}
                        if chead:
                            feats["command_head"] = chead
                        events.append({
                            "at": ts, "host": "claude-code", "session": sid, "repo": derived_repo,
                            "kind": "tool_error", "features": feats, "subject_version": subject_version,
                            "detail": _redact_text(f"{tname}: {rtext}"),
                        })
                continue
            if not include_prompts:
                continue
            raw_text = _text(content).lstrip()
            if raw_text.startswith(INTERRUPT_PREFIX):
                events.append({
                    "at": ts, "host": "claude-code", "session": sid, "repo": derived_repo,
                    "kind": "correction", "features": {"mech": "user_interrupt"},
                    "subject_version": subject_version,
                    "detail": "user interrupted agent turn",
                })

    _scan_file(path, include_prompts=True)
    for sub in subagent_transcripts(path):
        _scan_file(sub, include_prompts=False)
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
    """Return `(host, session_id, path)` for Claude Code session transcripts."""
    cdir = config_dir(env)
    if cdir.is_symlink():
        return []
    root = cdir / "projects"
    if root.is_symlink() or not root.is_dir():
        return []
    out: list[tuple[str, str, Path]] = []
    for proj in sorted(root.iterdir()):
        if proj.is_symlink() or not proj.is_dir():
            continue
        for p in sorted(proj.glob("*.jsonl")):
            if p.is_symlink() or not p.is_file():
                continue
            sid = p.stem
            if not SESSION_ID.match(sid):
                continue
            out.append(("claude-code", sid, p))
    return out


def parse_telemetry_line(rec: dict, state: dict) -> list[dict]:
    """Parse one Claude Code JSONL record into normalized telemetry events."""
    t = rec.get("type")
    if rec.get("isSidechain"):
        return []
    ts_ms = _tel_ts_ms(rec.get("timestamp"))
    last_ts = state.get("last_ts_ms")
    last_kind = state.get("last_kind")
    events: list[dict] = []

    if t == "assistant" and ts_ms is not None:
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        content = msg.get("content")
        tool_map = state.setdefault("tool_names", {})
        msg_id = msg.get("id") or rec.get("uuid")
        dedup_key = f"msg:{msg_id}" if isinstance(msg_id, str) and msg_id else None
        turn_tool_ids = state.setdefault("turn_tool_ids", {})
        seen_ids = list(turn_tool_ids.get(dedup_key) or []) if dedup_key else []
        anon_tools = 0
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tid = b.get("id")
                    if tid:
                        tid_s = str(tid)
                        tool_map[tid_s] = str(b.get("name") or "")
                        if dedup_key:
                            if tid_s not in seen_ids:
                                seen_ids.append(tid_s)
                        else:
                            anon_tools += 1
                    else:
                        anon_tools += 1
        if len(tool_map) > 256:
            keys = list(tool_map.keys())[-128:]
            state["tool_names"] = {k: tool_map[k] for k in keys}
        tool_calls = len(seen_ids) + anon_tools
        if dedup_key and seen_ids:
            turn_tool_ids[dedup_key] = seen_ids
        if len(turn_tool_ids) > 128:
            keys = list(turn_tool_ids.keys())[-64:]
            state["turn_tool_ids"] = {k: turn_tool_ids[k] for k in keys}
        raw_model = msg.get("model")
        in_tok = _tel_int(usage.get("input_tokens"))
        out_tok = _tel_int(usage.get("output_tokens"))
        cache_read = _tel_int(usage.get("cache_read_input_tokens"))
        cache_write = _tel_int(usage.get("cache_creation_input_tokens"))
        if (
            isinstance(raw_model, str)
            and raw_model.strip() == "<synthetic>"
            and (in_tok + out_tok + cache_read + cache_write) == 0
            and tool_calls == 0
        ):
            return []
        model = str(raw_model).strip() if isinstance(raw_model, str) and raw_model.strip() and not raw_model.startswith("<") else state.get("last_model")
        if model:
            state["last_model"] = model
        ctx_tok = in_tok + cache_read + cache_write
        # Keep API turn start timestamp consistent across streaming chunks of the same message.id
        turn_start_map = state.setdefault("turn_starts", {})
        if dedup_key and dedup_key in turn_start_map:
            duration_ms = max(0, min(_TEL_MAX_API_MS, ts_ms - int(turn_start_map[dedup_key])))
        else:
            duration_ms = 0
            if isinstance(last_ts, int) and last_kind in ("human", "tool", "hook"):
                delta = ts_ms - last_ts
                if 0 <= delta <= _TEL_MAX_API_MS:
                    duration_ms = delta
                    if dedup_key:
                        turn_start_map[dedup_key] = last_ts
        if len(turn_start_map) > 128:
            keys = list(turn_start_map.keys())[-64:]
            state["turn_starts"] = {k: turn_start_map[k] for k in keys}
        if usage or tool_calls:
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
                "tool_calls": tool_calls,
            })
        state["last_kind"] = "api"
        state["last_ts_ms"] = ts_ms
    elif t == "user" and ts_ms is not None:
        msg = rec.get("message")
        if not isinstance(msg, dict):
            return []
        content = msg.get("content")
        results = _tool_results(content)
        if results:
            tool_map = state.get("tool_names") or {}
            duration_ms = 0
            if isinstance(last_ts, int) and last_kind in ("api", "tool", "hook"):
                delta = ts_ms - last_ts
                if 0 < delta <= _TEL_MAX_TOOL_MS:
                    duration_ms = delta
            first_tid = str(results[0].get("tool_use_id") or "")
            tool_name = tool_map.get(first_tid) or None
            events.append({
                "ts_ms": ts_ms,
                "kind": "tool",
                "tool_name": tool_name,
                "duration_ms": duration_ms,
            })
            state["last_kind"] = "tool"
            state["last_ts_ms"] = ts_ms
        elif _is_human(rec):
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
            state["last_kind"] = "human"
            state["last_ts_ms"] = ts_ms
    elif t == "attachment" and ts_ms is not None:
        att = rec.get("attachment")
        if isinstance(att, dict) and str(att.get("type") or "").startswith("hook"):
            raw_dur = att.get("durationMs")
            if raw_dur is None:
                raw_dur = att.get("duration_ms")
            duration_ms = _tel_int(raw_dur) if raw_dur is not None else 0
            if duration_ms > 0:
                events.append({
                    "ts_ms": ts_ms,
                    "kind": "hook",
                    "tool_name": str(att.get("hookName") or att.get("type") or "") or None,
                    "duration_ms": duration_ms,
                })
                state["last_kind"] = "hook"
                state["last_ts_ms"] = ts_ms
    return events
