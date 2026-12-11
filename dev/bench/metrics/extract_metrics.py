#!/usr/bin/env python3
"""Extract per-session cost and human-in-the-loop counts from agent transcripts.

Supports Claude Code session JSONL (~/.claude/projects/<cwd>/<id>.jsonl, plus
<id>/subagents/*.jsonl) and Codex rollouts (~/.codex/sessions/**/rollout-*.jsonl).
Prints only counts and identifiers, never message content.

Usage:
  extract_metrics.py <path | session-id> [...] [--json]

Counting rules:
  question_rounds  one AskUserQuestion / request_user_input(_async) call = 1,
                   regardless of how many questions it carries.
  text_questions   heuristic: the last assistant text before a human message
                   ends with a question mark (ASCII or full-width) in its tail.
  manual_approvals Claude: permissionDecision.source starting with "user".
                   Codex: event_msg types containing "approval" (format not
                   observed locally; counted generically).
"""
import glob
import json
import os
import sys

CLAUDE_ROOT = os.path.expanduser("~/.claude/projects")
CODEX_ROOTS = [os.path.expanduser("~/.codex/sessions"), os.path.expanduser("~/.codex/archived_sessions")]
QUESTION_TAIL = 400
QUESTION_MARKS = ("?", "？")
# Host-injected user items: never typed by the human.
CODEX_INJECTED_PREFIXES = ("# AGENTS.md instructions", "<environment_context", "<user_instructions",
                           "Side conversation boundary")
# Answer to request_user_input(_async): already counted as a question round.
CODEX_QUESTION_REPLY_PREFIX = "<send_user_message_question_reply>"
# Desktop attachments that accompany a human turn (files, selections, annotations).
CODEX_ATTACHMENT_PREFIXES = ("# Files mentioned by the user", "# Selected text", "# Response annotations",
                             "# Browser comments")


def resolve(arg):
    if os.path.isfile(arg):
        return arg
    hits = glob.glob(os.path.join(CLAUDE_ROOT, "*", arg + ".jsonl"))
    for root in CODEX_ROOTS:
        hits += glob.glob(os.path.join(root, "**", "rollout-*" + arg + ".jsonl"), recursive=True)
    if not hits:
        raise SystemExit(f"no transcript found for {arg}")
    return hits[0]


def read_jsonl(path):
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def detect_host(path):
    for rec in read_jsonl(path):
        if rec.get("type") == "session_meta" or "payload" in rec:
            return "codex"
        if "sessionId" in rec or rec.get("type") in ("user", "assistant", "summary"):
            return "claude"
    return "unknown"


def asks_question(text):
    tail = text.rstrip()[-QUESTION_TAIL:]
    return any(m in tail for m in QUESTION_MARKS)


# ---------------------------------------------------------------- Claude Code

def _claude_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _claude_is_human(rec):
    if rec.get("type") != "user" or rec.get("isSidechain") or rec.get("isMeta"):
        return False
    origin = rec.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    if "toolUseResult" in rec:
        return False
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return False
    text = _claude_text(content).lstrip()
    return bool(text) and not text.startswith("<")


def _claude_usage(paths):
    by_id = {}
    for path in paths:
        for rec in read_jsonl(path):
            msg = rec.get("message") if rec.get("type") == "assistant" else None
            if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                continue
            # Streaming splits one API message into several lines sharing message.id.
            by_id[(path, msg.get("id") or rec.get("uuid"))] = (msg.get("model"), msg["usage"])
    # Anthropic convention: input_tokens excludes cache reads and writes.
    tot = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "input_includes_cache": False}
    models = set()
    for model, u in by_id.values():
        if model and not model.startswith("<"):
            models.add(model)
        tot["input"] += u.get("input_tokens", 0) or 0
        tot["output"] += u.get("output_tokens", 0) or 0
        tot["cache_read"] += u.get("cache_read_input_tokens", 0) or 0
        tot["cache_write"] += u.get("cache_creation_input_tokens", 0) or 0
    return tot, sorted(models), len(by_id)


def claude_metrics(path):
    sid = os.path.splitext(os.path.basename(path))[0]
    sub_paths = sorted(glob.glob(os.path.join(os.path.dirname(path), sid, "subagents", "*.jsonl")))
    tokens, models, api_calls = _claude_usage([path])
    sub_tokens, _, sub_calls = _claude_usage(sub_paths)
    m = {
        "host": "claude-code", "session_id": sid, "version": None, "entrypoint": None,
        "models": models, "tokens": tokens, "api_calls": api_calls,
        "subagent_files": len(sub_paths), "subagent_tokens": sub_tokens, "subagent_api_calls": sub_calls,
        "cost_usd": None, "cost_source": None, "human_messages": 0, "question_rounds": 0,
        "questions_total": 0, "question_rounds_unanswered": 0, "text_questions": 0,
        "manual_approvals": 0, "manual_denials": 0, "manual_by_tool": {}, "auto_approvals": 0, "tool_calls": 0,
    }
    ask_ids = set()
    tool_names = {}
    last_assistant_text = ""
    pending_text = False
    for rec in read_jsonl(path):
        t = rec.get("type")
        m["version"] = m["version"] or rec.get("version")
        m["entrypoint"] = m["entrypoint"] or rec.get("entrypoint")
        if t == "cost-state" and isinstance(rec.get("totalCostUSD"), (int, float)):
            m["cost_usd"] = rec["totalCostUSD"]  # cumulative; keep the last one
            m["cost_source"] = "cost-state"
        if rec.get("isSidechain"):
            continue
        if t == "assistant":
            for b in (rec.get("message") or {}).get("content") or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    m["tool_calls"] += 1
                    tool_names[b.get("id")] = b.get("name") or "?"
                    pending_text = False
                    if b.get("name") == "AskUserQuestion":
                        m["question_rounds"] += 1
                        m["questions_total"] += len((b.get("input") or {}).get("questions") or [])
                        ask_ids.add(b.get("id"))
                elif b.get("type") == "text" and b.get("text", "").strip():
                    last_assistant_text = b["text"]
                    pending_text = True
        elif t == "user":
            content = (rec.get("message") or {}).get("content")
            result_tools = [tool_names.get(b.get("tool_use_id"), "?") for b in content or []
                            if isinstance(b, dict) and b.get("type") == "tool_result"] if isinstance(content, list) else []
            pd = rec.get("permissionDecision")
            # Answering AskUserQuestion is also logged as a user permission decision;
            # it is already counted as a question round, so it is not an approval.
            if isinstance(pd, dict) and "AskUserQuestion" not in result_tools:
                src = str(pd.get("source") or "")
                if src.startswith("user"):
                    key = "manual_approvals" if str(pd.get("decision", "")).startswith(("accept", "allow")) else "manual_denials"
                    m[key] += 1
                    for name in result_tools or ["?"]:
                        m["manual_by_tool"][name] = m["manual_by_tool"].get(name, 0) + 1
                else:
                    m["auto_approvals"] += 1
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in ask_ids:
                        if b.get("is_error") or not rec.get("toolUseResult"):
                            m["question_rounds_unanswered"] += 1
            if _claude_is_human(rec):
                if m["human_messages"] > 0 and pending_text and asks_question(last_assistant_text):
                    m["text_questions"] += 1
                m["human_messages"] += 1
                pending_text = False
    return m


# ---------------------------------------------------------------------- Codex

def _codex_text(content):
    if isinstance(content, list):
        return "".join(x.get("text", "") for x in content if isinstance(x, dict))
    return content if isinstance(content, str) else ""


def codex_metrics(path):
    m = {
        "host": "codex", "session_id": None, "version": None, "entrypoint": None, "models": [],
        "tokens": None, "api_calls": 0, "cost_usd": None, "cost_source": None,
        "human_messages": 0, "question_rounds": 0, "questions_total": 0, "text_questions": 0,
        "manual_approvals": 0, "manual_denials": 0, "approval_policy": [], "tool_calls": 0,
        "subagent_spawns": 0, "question_replies": 0,
    }
    models, policies = set(), set()
    last_total = None
    last_assistant_text = ""
    pending_text = False
    turn_plain = turn_attach = 0
    def close_turn():
        # A turn whose only human input is an attachment still counts as one human message.
        if turn_attach and not turn_plain:
            m["human_messages"] += 1
    for rec in read_jsonl(path):
        t, p = rec.get("type"), rec.get("payload") or {}
        if t == "session_meta":
            m["session_id"] = m["session_id"] or p.get("id") or p.get("session_id")
            m["version"] = m["version"] or p.get("cli_version")
            m["entrypoint"] = m["entrypoint"] or p.get("originator")
        elif t == "turn_context":
            if p.get("model"):
                models.add(p["model"])
            if isinstance(p.get("approval_policy"), str):
                policies.add(p["approval_policy"])
        elif t == "event_msg":
            et = str(p.get("type") or "")
            if et == "token_count" and isinstance((p.get("info") or {}).get("total_token_usage"), dict):
                last_total = p["info"]["total_token_usage"]  # cumulative; keep the last one
                m["api_calls"] += 1
            elif et == "task_started":
                close_turn()
                turn_plain = turn_attach = 0
            elif "approval" in et:
                m["manual_approvals"] += 1  # unverified event format, see module docstring
        elif t == "response_item":
            pt = p.get("type")
            if pt in ("function_call", "custom_tool_call"):
                m["tool_calls"] += 1
                pending_text = False
                name = p.get("name") or ""
                if name.startswith("request_user_input"):
                    m["question_rounds"] += 1
                    try:
                        m["questions_total"] += len(json.loads(p.get("arguments") or "{}").get("questions") or [])
                    except (json.JSONDecodeError, AttributeError):
                        pass
                elif name == "spawn_agent":
                    m["subagent_spawns"] += 1
            elif pt == "message" and p.get("role") == "assistant":
                text = _codex_text(p.get("content"))
                if text.strip():
                    last_assistant_text, pending_text = text, True
            elif pt == "message" and p.get("role") == "user":
                text = _codex_text(p.get("content")).lstrip()
                if not text or text.startswith(CODEX_INJECTED_PREFIXES):
                    continue
                if text.startswith(CODEX_QUESTION_REPLY_PREFIX):
                    m["question_replies"] += 1
                    pending_text = False
                    continue
                if text.startswith(CODEX_ATTACHMENT_PREFIXES):
                    turn_attach += 1
                    continue
                if m["human_messages"] > 0 and pending_text and asks_question(last_assistant_text):
                    m["text_questions"] += 1
                m["human_messages"] += 1
                turn_plain += 1
                pending_text = False
    close_turn()
    if last_total:
        m["tokens"] = {
            "input": last_total.get("input_tokens", 0),
            "cache_read": last_total.get("cached_input_tokens", 0),
            "cache_write": last_total.get("cache_write_input_tokens", 0),
            "output": last_total.get("output_tokens", 0),
            "reasoning": last_total.get("reasoning_output_tokens", 0),
            "input_includes_cache": True,  # OpenAI convention: cached tokens are a subset of input
        }
    m["models"], m["approval_policy"] = sorted(models), sorted(policies)
    return m


def main(argv):
    as_json = "--json" in argv
    args = [a for a in argv if a != "--json"]
    if not args:
        raise SystemExit(__doc__)
    rows = []
    for arg in args:
        path = resolve(arg)
        host = detect_host(path)
        row = claude_metrics(path) if host == "claude" else codex_metrics(path) if host == "codex" else {"error": "unknown format"}
        row["transcript"] = path
        rows.append(row)
    if as_json:
        for r in rows:
            print(json.dumps(r, ensure_ascii=False))
        return
    for r in rows:
        tok = r.get("tokens") or {}
        print(f"{r.get('host')} {r.get('session_id')} v{r.get('version')} {','.join(r.get('models') or [])}")
        print(f"  tokens in={tok.get('input')} out={tok.get('output')} cache_r={tok.get('cache_read')} cache_w={tok.get('cache_write')}"
              f" cost_usd={r.get('cost_usd')} ({r.get('cost_source')})")
        print(f"  human={r.get('human_messages')} question_rounds={r.get('question_rounds')} (questions={r.get('questions_total')})"
              f" text_questions={r.get('text_questions')} manual_approvals={r.get('manual_approvals')}"
              f" manual_denials={r.get('manual_denials', 0)} by_tool={r.get('manual_by_tool')} tool_calls={r.get('tool_calls')}")


if __name__ == "__main__":
    main(sys.argv[1:])
