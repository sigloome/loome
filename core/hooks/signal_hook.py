#!/usr/bin/env python3
"""Signal hook: append redacted session signals to `<state-root>/feedback/events/<yyyy-mm>.jsonl`.

Modes (argv[1]):
  tool          - post_tool_use hook: records tool errors when tool_response signals an error.
  tool-failure  - post_tool_use_failure hook: records explicit tool failures.
  prompt        - user_prompt_submit hook: records a structural nudge when a short reply follows an
                  agent stop that did not end in a structured question, read from the bounded tail of
                  the transcript the host passes (`transcript_path`); no transcript, no nudge. Never
                  stores raw text.
  permission    - permission_request hook: records permission prompt events.

Privacy (design §5.4):
  - PV-1 / PV-6: exits 0 silently when `sessions` consent is not true or environment is bot/cloud.
  - PS-1 / PS-5: exits 0 silently when `signals` stage is `off` or `provider: "external"`.
  - PV-2 / PV-3: stores only fingerprints and <= 200 char redacted details; never raw text.
Never blocks, never prints to stdout, and exits 0 on malformed input.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORE = HERE.parent
INSTALL_ROOT = CORE.parent
DELIVERY_DIR = CORE / "delivery-workflow"
for p in (DELIVERY_DIR, HERE, INSTALL_ROOT / "install"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import session_rules  # noqa: E402
import signals as sig_mod  # noqa: E402

# Presets whose `signals` stage is enabled (design §3.2). Unknown presets stay off (PS-1).
SIGNALS_ON_PRESETS = ("standard@1", "full@1")
INTERACTIVE_DECISION_TOOLS = ("AskUserQuestion",)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

STRUCTURED_QUESTION_TOOLS = ("AskUserQuestion", "ExitPlanMode", "ask_question")
STRUCTURED_QUESTION_PREFIXES = ("request_user_input",)
SHORT_REPLY_MAX_LEN = 20
TRANSCRIPT_TAIL_BYTES = 128 * 1024


def _is_structured_question_tool(name: str, args: dict) -> bool:
    if name in STRUCTURED_QUESTION_TOOLS or name.startswith(STRUCTURED_QUESTION_PREFIXES):
        return True
    return name.endswith("wrap_up") and bool(args.get("ask"))


def _is_short_reply_candidate(text: str) -> bool:
    """Structural check only: non-empty reply <= SHORT_REPLY_MAX_LEN, excluding protocol commands/tags."""
    s = text.strip()
    return bool(s) and len(s) <= SHORT_REPLY_MAX_LEN and not s.startswith(("/", "<"))


def _block_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text") or "" for b in content
                       if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _tool_args(raw) -> dict:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _transcript_steps(rec: dict):
    """Yield ("agent_text",), ("agent_tool", name, args) or ("human", text) for one record of a
    Claude Code, Codex or Antigravity transcript; anything else yields nothing."""
    t = rec.get("type")
    if rec.get("isSidechain"):
        return
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    content = msg.get("content")
    if t == "assistant" and isinstance(content, list):
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                yield ("agent_tool", str(b.get("name") or ""), _tool_args(b.get("input")))
            elif b.get("type") == "text" and str(b.get("text") or "").strip():
                yield ("agent_text",)
    elif t == "user":
        if rec.get("isMeta") or "toolUseResult" in rec:
            return
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result"
                                             for b in content):
            return
        text = _block_text(content).strip()
        if text and not text.startswith("<"):
            yield ("human", text)
    elif t == "response_item" and isinstance(rec.get("payload"), dict):
        p = rec["payload"]
        pt = p.get("type")
        if pt in ("function_call", "custom_tool_call"):
            yield ("agent_tool", str(p.get("name") or ""), _tool_args(p.get("arguments") or p.get("input")))
        elif pt == "message" and p.get("role") == "assistant" and _block_text(p.get("content")).strip():
            yield ("agent_text",)
        elif pt == "message" and p.get("role") == "user":
            text = _block_text(p.get("content")).strip()
            if text and not text.startswith("<"):
                yield ("human", text)
    elif t == "PLANNER_RESPONSE":
        if str(rec.get("content") or "").strip():
            yield ("agent_text",)
        for tc in rec.get("tool_calls") or []:
            if isinstance(tc, dict):
                yield ("agent_tool", str(tc.get("name") or ""), _tool_args(tc.get("args")))
    elif t == "USER_INPUT" and str(rec.get("content") or "").strip():
        yield ("human", str(rec["content"]).strip())


def _read_tail_records(transcript_path: str) -> list[dict]:
    """Parse the last TRANSCRIPT_TAIL_BYTES of a JSONL transcript; [] when unusable (fail open)."""
    try:
        path = Path(transcript_path).expanduser()
        if path.is_symlink() or not path.is_file():
            return []
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            start = max(0, size - TRANSCRIPT_TAIL_BYTES)
            fh.seek(start)
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return []
    if start > 0 and lines:
        lines = lines[1:]  # first line is probably cut
    recs = []
    for ln in lines:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if isinstance(rec, dict):
            recs.append(rec)
    return recs


def _stopped_without_structured_question(transcript_path: str, prompt: str) -> bool:
    """True when the agent acted since the previous human turn and its last step was not a
    structured question. A wrap_up ask stays pending through closing text and is cleared only by a
    later tool call; a question tool answered in-turn is cleared by later text or any later tool."""
    steps = [st for rec in _read_tail_records(transcript_path) for st in _transcript_steps(rec)]
    if steps and steps[-1][0] == "human" and steps[-1][1] == prompt:
        steps.pop()  # the host may already have written the prompt being submitted
    acted = asked = wrap_pending = False
    for st in steps:
        if st[0] == "human":
            acted = asked = wrap_pending = False
        elif st[0] == "agent_text":
            acted, asked = True, False
        else:
            wrap_pending = st[1].endswith("wrap_up") and bool(st[2].get("ask"))
            acted, asked = True, _is_structured_question_tool(st[1], st[2]) and not wrap_pending
    return acted and not asked and not wrap_pending


def _load_json(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _user_root() -> Path:
    return Path.home() / ".loome"


def _mapped_project_dir(repo_top: Path, install_root: Path, user_root: Path) -> Path | None:
    """Resolve the owning project repo for a registered business repo via local/repos.json."""
    target = str(repo_top.resolve())
    for root in (install_root, user_root):
        data = _load_json(root / "local" / "repos.json")
        projects = data.get("projects")
        if not isinstance(projects, dict):
            continue
        for proj_path, entries in projects.items():
            if not isinstance(proj_path, str):
                continue
            vals = entries.values() if isinstance(entries, dict) else (entries if isinstance(entries, list) else ())
            for item in vals:
                cand = item.get("path") if isinstance(item, dict) else item
                if isinstance(cand, str) and cand and str(Path(cand).expanduser().resolve()) == target:
                    return Path(proj_path)
    return None


def _project_pipeline(cwd: str, install_root: Path, user_root: Path) -> dict:
    p = Path(cwd).resolve() if cwd else Path.cwd().resolve()
    try:  # the one resolver: the central place, the checkout's own config, or the mapped project's
        from loome_install import projectcfg  # noqa: PLC0415
        found = projectcfg.project_config(p, install_root)
    except Exception as exc:  # noqa: BLE001 - no resolver: the walk below, unless a central place is set
        found = None
        if not session_rules._legacy_ok(install_root, exc):
            return {}
    if found is not None:
        data = _load_json(found.config_dir / "project.json")
        pipe = (data.get("delivery") or {}).get("pipeline") if isinstance(data.get("delivery"), dict) else None
        return pipe if isinstance(pipe, dict) else {}
    git_top: Path | None = None
    for base in (p, *p.parents):
        loome_dir = base / ".loome"
        cfg = loome_dir / "config" / "project.json"
        if not loome_dir.is_symlink() and not (loome_dir / "config").is_symlink() and cfg.is_file():
            data = _load_json(cfg)
            pipe = (data.get("delivery") or {}).get("pipeline") if isinstance(data.get("delivery"), dict) else None
            return pipe if isinstance(pipe, dict) else {}
        if (base / ".git").exists():
            git_top = base
            break
    if git_top is not None:
        mapped = _mapped_project_dir(git_top, install_root, user_root)
        if mapped is not None:
            cfg = mapped / ".loome" / "config" / "project.json"
            if not (mapped / ".loome").is_symlink() and cfg.is_file():
                data = _load_json(cfg)
                pipe = (data.get("delivery") or {}).get("pipeline") if isinstance(data.get("delivery"), dict) else None
                return pipe if isinstance(pipe, dict) else {}
    return {}


def _signals_allowed(cwd: str, install_root: Path, user_root: Path | None = None) -> bool:
    """True only when person consented (`sessions: true`), env is not bot/cloud,
    signals != off, and signals provider != external."""
    uroot = user_root if user_root is not None else _user_root()
    if not sig_mod.sessions_consent_allowed(install_root=install_root, user_root=uroot):
        return False

    person_pipe, _ = sig_mod.person_pipeline_state(install_root=install_root, user_root=uroot)
    proj_pipe = _project_pipeline(cwd, install_root, uroot)

    proj_stages = proj_pipe.get("stages") if isinstance(proj_pipe.get("stages"), dict) else {}
    proj_sig = proj_stages.get("signals") if isinstance(proj_stages.get("signals"), dict) else {}
    # PS-5: when signals is replaced by an external provider, loome hooks do not collect.
    if proj_sig.get("provider") == "external":
        return False

    p_stages = person_pipe.get("stages") if isinstance(person_pipe.get("stages"), dict) else {}
    p_sig = p_stages.get("signals") if isinstance(p_stages.get("signals"), dict) else {}
    if p_sig.get("mode") == "observe":
        return True

    proj_mode = proj_sig.get("mode")
    if proj_mode == "observe":
        return True
    if proj_mode == "off":
        return False
    preset = proj_pipe.get("preset")
    return isinstance(preset, str) and preset in SIGNALS_ON_PRESETS


def _resolve_state_root(install_root: Path) -> Path:
    """Match loome_install.common.resolve_state_root: LOOME_STATE_ROOT > config/loome.json > local/."""
    env_sr = os.environ.get("LOOME_STATE_ROOT")
    if env_sr:
        return Path(env_sr).expanduser()
    cfg = _load_json(install_root / "config" / "loome.json")
    val = cfg.get("state_root")
    if isinstance(val, str) and val.strip():
        p = Path(val.strip()).expanduser()
        return p if p.is_absolute() else (install_root.parent / p)
    return install_root / "local"


def _command_head(tool_input: dict) -> str:
    cmd = tool_input.get("command") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return ""
    tokens = cmd.strip().split()
    # Skip leading VAR=value assignments so secrets in env prefixes never enter command_head.
    while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
        tokens.pop(0)
    return " ".join(tokens[:2])[:40] if tokens else ""


def _repo_name(cwd: str) -> str:
    if not cwd:
        return ""
    p = Path(cwd).resolve()
    for base in (p, *p.parents):
        if (base / ".git").exists():
            return base.name
    return p.name


def _error_from_response(payload: dict) -> tuple[bool, str]:
    if payload.get("is_error") is True:
        return True, str(payload.get("error") or payload.get("tool_response") or "tool error")
    if isinstance(payload.get("error"), str) and payload["error"].strip():
        return True, payload["error"]
    resp = payload.get("tool_response")
    if resp is None:
        resp = payload.get("tool_result")
    if isinstance(resp, dict):
        if resp.get("is_error") is True or resp.get("error"):
            return True, str(resp.get("error") or resp.get("stderr") or resp.get("message") or "tool error")
        rc = resp.get("exit_code", resp.get("returncode"))
        if isinstance(rc, int) and not isinstance(rc, bool) and rc != 0:
            return True, f"exit {rc}: {resp.get('stderr') or resp.get('output') or ''}"
    return False, ""


def handle(mode: str, payload: dict, *, install_root: Path = INSTALL_ROOT,
           user_root: Path | None = None, state_root: Path | None = None) -> bool:
    """Handle one signal hook event. Returns True if an event was written."""
    if not isinstance(payload, dict):
        return False
    raw_cwd = payload.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd.strip() else os.getcwd()
    if session_rules.repo_install_elsewhere(cwd, install_root / "core"):
        return False
    if not _signals_allowed(cwd, install_root=install_root, user_root=user_root):
        return False

    session_id = str(payload.get("session_id") or payload.get("sessionId") or "unknown")
    host = str(payload.get("host") or os.environ.get("LOOME_HOST") or "unknown")
    repo = _repo_name(cwd)
    ts = str(payload.get("timestamp") or payload.get("ts") or "") or sig_mod.iso_now()
    tool_name = str(payload.get("tool_name") or payload.get("tool") or "")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    cmd_head = _command_head(tool_input)

    event: dict | None = None
    if mode == "tool":
        is_err, err_text = _error_from_response(payload)
        if not is_err:
            return False
        features = {"tool": tool_name or "unknown", "error_class": "tool_error"}
        if cmd_head:
            features["command_head"] = cmd_head
        event = {
            "at": ts, "host": host, "session": session_id, "repo": repo,
            "kind": "tool_error", "features": features,
            "detail": f"{tool_name or 'tool'}: {err_text}",
        }
    elif mode == "tool-failure":
        err_text = str(payload.get("error") or payload.get("message") or "tool failure")
        err_class = str(payload.get("error_class") or "tool_error")
        features = {"tool": tool_name or "unknown", "error_class": err_class}
        if cmd_head:
            features["command_head"] = cmd_head
        event = {
            "at": ts, "host": host, "session": session_id, "repo": repo,
            "kind": "tool_error", "features": features,
            "detail": f"{tool_name or 'tool'}: {err_text}",
        }
    elif mode == "permission":
        if tool_name in INTERACTIVE_DECISION_TOOLS:
            return False
        features = {"tool": tool_name or "unknown", "mech": "permission"}
        if cmd_head:
            features["command_head"] = cmd_head
        event = {
            "at": ts, "host": host, "session": session_id, "repo": repo,
            "kind": "permission", "features": features,
            "detail": f"permission requested for {tool_name or 'tool'}" + (f" ({cmd_head})" if cmd_head else ""),
        }
    elif mode == "prompt":
        text = str(payload.get("prompt") or payload.get("user_prompt") or payload.get("message") or "").strip()
        if not text:
            return False
        tx = payload.get("transcript_path")
        if isinstance(tx, str) and tx.strip() and _is_short_reply_candidate(text) \
                and _stopped_without_structured_question(tx, text):
            event = {
                "at": ts, "host": host, "session": session_id, "repo": repo,
                "kind": "nudge", "features": {"mech": "short_reply_after_stop"},
                "detail": "short user reply after agent stop without structured question",
            }
        else:
            return False
    else:
        return False

    sr = state_root if state_root is not None else _resolve_state_root(install_root)
    sig_mod.append_event(sr, event)
    return True


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    mode = argv[0] if argv else ""
    if mode not in ("tool", "tool-failure", "prompt", "permission"):
        return 0
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return 0
    try:
        handle(mode, payload)
    except Exception:  # noqa: BLE001 - signal hooks must never break a session
        return 0
    return 0


if __name__ == "__main__":
    import hook_timing

    sys.exit(hook_timing.run("signal_hook", main))
