"""Codex side of the transcripts port (see core/bench/README.md).

Rollouts live at <home>/sessions/YYYY/MM/DD/rollout-<time>-<session>.jsonl
(or under archived_sessions/), where <home> is $CODEX_HOME or ~/.codex.

Counting rules (only counts and identifiers leave this module, never content):
  question_rounds     one request_user_input(_async) call = 1.
  text_questions      heuristic: the last assistant text before a human
                      message ends with a question mark in its tail.
  permission_prompts  event_msg types ending in "_approval_request" (exec,
                      apply_patch). No local rollout has one yet, so the
                      format is unverified, and rollouts may not keep them:
                      with no such event the count is None (unmeasured)
                      unless every approval_policy is "never".
  user_interrupts     event_msg turn_aborted with reason "interrupted".
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

QUESTION_TOOL_PREFIX = "request_user_input"
APPROVAL_SUFFIX = "_approval_request"
QUESTION_TAIL = 400
QUESTION_MARKS = ("?", "？")
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
# Host-injected user items: never typed by the human.
INJECTED_PREFIXES = ("# AGENTS.md instructions", "<environment_context", "<user_instructions",
                     "Side conversation boundary")
# Answer to request_user_input: already counted as a question round.
QUESTION_REPLY_PREFIX = "<send_user_message_question_reply>"
# Desktop attachments that accompany a human turn.
ATTACHMENT_PREFIXES = ("# Files mentioned by the user", "# Selected text",
                       "# Response annotations", "# Browser comments")


def codex_home(env) -> Path:
    value = env.get("CODEX_HOME")
    return Path(value).expanduser() if value else Path(os.path.expanduser("~")) / ".codex"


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
    home = codex_home(env)
    hits = []
    for sub in ("sessions", "archived_sessions"):
        root = home / sub
        if root.is_dir():
            hits += root.rglob(f"rollout-*-{session_id}.jsonl")
    return sorted(hits)


def detect(path: Path) -> bool:
    for i, rec in enumerate(read_jsonl(path)):
        if rec.get("type") == "session_meta":
            return True
        if "sessionId" in rec or i >= 20:
            return False
    return False


def companions(path: Path) -> list[tuple[Path, str]]:
    return []


def _text(content) -> str:
    if isinstance(content, list):
        return "".join(x.get("text", "") for x in content if isinstance(x, dict))
    return content if isinstance(content, str) else ""


def describe(path: Path) -> dict:
    meta = {"session_id": None, "cli_version": None, "entrypoint": None, "cwd": None,
            "git_branch": None, "models": [], "started_at": None, "ended_at": None}
    models = set()
    for rec in read_jsonl(path):
        t, p = rec.get("type"), rec.get("payload") or {}
        ts = rec.get("timestamp")
        if isinstance(ts, str):
            meta["started_at"] = meta["started_at"] or ts
            meta["ended_at"] = ts
        if t == "session_meta" and isinstance(p, dict):
            meta["session_id"] = meta["session_id"] or p.get("id") or p.get("session_id")
            meta["cli_version"] = meta["cli_version"] or p.get("cli_version")
            meta["entrypoint"] = meta["entrypoint"] or p.get("originator")
            meta["cwd"] = meta["cwd"] or p.get("cwd")
            git = p.get("git")
            if isinstance(git, dict):
                meta["git_branch"] = meta["git_branch"] or git.get("branch")
        elif t == "turn_context" and isinstance(p, dict) and isinstance(p.get("model"), str):
            models.add(p["model"])
    meta["models"] = sorted(models)
    return meta


def count(path: Path) -> dict:
    m = {"question_rounds": 0, "questions_total": 0, "text_questions": 0,
         "permission_approved": 0, "permission_denied": 0, "permission_unattended": 0,
         "permission_by_tool": {}, "user_interrupts": 0, "human_messages": 0,
         "tool_calls": 0, "subagent_files": 0, "tokens": None, "cost_usd": None,
         "permission_requests": 0, "approval_policy": []}
    policies = set()
    last_total = None
    last_text, pending = "", False
    turn_plain = turn_attach = 0

    def close_turn():
        # A turn whose only human input is an attachment still counts as one message.
        if turn_attach and not turn_plain:
            m["human_messages"] += 1

    for rec in read_jsonl(path):
        t, p = rec.get("type"), rec.get("payload")
        if not isinstance(p, dict):
            continue
        if t == "turn_context" and isinstance(p.get("approval_policy"), str):
            policies.add(p["approval_policy"])
        elif t == "event_msg":
            et = str(p.get("type") or "")
            info = p.get("info")
            if et == "token_count" and isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                last_total = info["total_token_usage"]  # cumulative; keep the last one
            elif et == "task_started":
                close_turn()
                turn_plain = turn_attach = 0
            elif et == "turn_aborted" and p.get("reason") == "interrupted":
                m["user_interrupts"] += 1
                pending = False
            elif et.endswith(APPROVAL_SUFFIX):
                m["permission_requests"] += 1
                kind = et[: -len(APPROVAL_SUFFIX)] or "?"
                m["permission_by_tool"][kind] = m["permission_by_tool"].get(kind, 0) + 1
        elif t == "response_item":
            pt = p.get("type")
            if pt in ("function_call", "custom_tool_call"):
                m["tool_calls"] += 1
                pending = False
                if str(p.get("name") or "").startswith(QUESTION_TOOL_PREFIX):
                    m["question_rounds"] += 1
                    try:
                        args = json.loads(p.get("arguments") or "{}")
                        m["questions_total"] += len(args.get("questions") or [])
                    except (json.JSONDecodeError, AttributeError, TypeError):
                        pass
            elif pt == "message" and p.get("role") == "assistant":
                text = _text(p.get("content"))
                if text.strip():
                    last_text, pending = text, True
            elif pt == "message" and p.get("role") == "user":
                text = _text(p.get("content")).lstrip()
                if not text or text.startswith(INJECTED_PREFIXES):
                    continue
                if text.startswith(QUESTION_REPLY_PREFIX):
                    pending = False
                    continue
                if text.startswith(ATTACHMENT_PREFIXES):
                    turn_attach += 1
                    continue
                tail = last_text.rstrip()[-QUESTION_TAIL:]
                if m["human_messages"] and pending and any(q in tail for q in QUESTION_MARKS):
                    m["text_questions"] += 1
                m["human_messages"] += 1
                turn_plain += 1
                pending = False
    close_turn()
    if last_total:
        m["tokens"] = {
            "input": last_total.get("input_tokens", 0),
            "output": last_total.get("output_tokens", 0),
            "cache_read": last_total.get("cached_input_tokens", 0),
            "cache_write": last_total.get("cache_write_input_tokens", 0),
            "reasoning": last_total.get("reasoning_output_tokens", 0),
            "input_includes_cache": True,  # OpenAI convention: cached tokens are part of input
        }
    m["approval_policy"] = sorted(policies)
    # An approval request is shown to the user whatever they answer; the
    # answer is not in the rollout, so it is not split into approved/denied.
    # Rollouts may not persist approval requests at all, so zero is only
    # trusted when the policy never asks; otherwise it is unmeasured (None).
    if m["permission_requests"] or (policies and policies <= {"never"}):
        m["permission_prompts"] = m["permission_requests"]
    else:
        m["permission_prompts"] = None
    return m
