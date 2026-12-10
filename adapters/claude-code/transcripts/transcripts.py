"""Claude Code side of the transcripts port (see core/bench/README.md).

Session transcripts live at <config>/projects/<project>/<session>.jsonl, where
<config> is $CLAUDE_CONFIG_DIR or ~/.claude. Subagent transcripts sit next to
it under <session>/subagents/*.jsonl and are collected with it.

Counting rules (only counts and identifiers leave this module, never content):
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
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def config_dir(env) -> Path:
    value = env.get("CLAUDE_CONFIG_DIR")
    return Path(value).expanduser() if value else Path(os.path.expanduser("~")) / ".claude"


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

_SHORT_REPLY_MAX_LEN = 20
_STRUCTURED_ASK_TOOLS = ("AskUserQuestion", "ExitPlanMode")


def _is_short_reply(text: str) -> bool:
    s = text.strip()
    return bool(s) and len(s) <= _SHORT_REPLY_MAX_LEN and not s.startswith(("/", "<"))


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
        after_agent_turn = False
        last_tool_kind: str | None = None
        has_wrap_ask = False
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
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "tool_use":
                        tid = b.get("id")
                        name = b.get("name") or "unknown"
                        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                        if tid:
                            tool_calls[tid] = (name, _cmd_head(inp))
                        if include_prompts and not rec.get("isSidechain"):
                            after_agent_turn = True
                            if name in _STRUCTURED_ASK_TOOLS:
                                last_tool_kind = "question" if name == ASK_TOOL else "plan"
                            else:
                                last_tool_kind = "other"
                            has_wrap_ask = name.endswith("wrap_up") and bool(inp.get("ask"))
                    elif bt == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                        if include_prompts and not rec.get("isSidechain"):
                            after_agent_turn = True
                            last_tool_kind = None
                            has_wrap_ask = False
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
            if not include_prompts or rec.get("isSidechain"):
                continue
            raw_text = _text(content).lstrip()
            if raw_text.startswith(INTERRUPT_PREFIX):
                events.append({
                    "at": ts, "host": "claude-code", "session": sid, "repo": derived_repo,
                    "kind": "correction", "features": {"mech": "user_interrupt"},
                    "subject_version": subject_version,
                    "detail": "user interrupted agent turn",
                })
                after_agent_turn = False
                last_tool_kind = None
                has_wrap_ask = False
            elif _is_human(rec):
                stripped = raw_text.strip()
                if (after_agent_turn and not has_wrap_ask
                        and last_tool_kind not in ("question", "plan")
                        and _is_short_reply(stripped)):
                    events.append({
                        "at": ts, "host": "claude-code", "session": sid, "repo": derived_repo,
                        "kind": "nudge", "features": {"mech": "short_reply_after_stop"},
                        "subject_version": subject_version,
                        "detail": "short user reply after agent stop without structured question",
                    })
                after_agent_turn = False
                last_tool_kind = None
                has_wrap_ask = False

    _scan_file(path, include_prompts=True)
    for sub in subagent_transcripts(path):
        _scan_file(sub, include_prompts=False)
    return events
