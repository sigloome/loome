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
