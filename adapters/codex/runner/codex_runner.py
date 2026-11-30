"""Codex headless runner (`codex exec`) implementing core/runner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from core.runner.port import RunnerRequest, RunnerResult


class CodexRunner:
    """Builds `codex exec` commands and parses JSONL output."""

    host = "codex"

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]:
        exe = str(binary) if binary is not None else "codex"
        argv = [exe, "exec", "--json", "-C", str(request.cwd)]
        if request.model:
            argv.extend(["-m", request.model])
        sandbox = "read-only" if not any(t in ("Edit", "Write", "Bash") for t in request.tools) else "workspace-write"
        argv.extend(["--sandbox", sandbox])
        for directory in request.add_dirs:
            argv.extend(["--add-dir", str(directory)])
        prompt = request.prompt
        if request.slash_command:
            prompt = f"{request.slash_command} {prompt}".strip()
        if request.system_prompt:
            prompt = f"{request.system_prompt}\n\n{prompt}"
        argv.extend(["--", prompt])
        return argv

    def parse_output(self, stdout: str, exit_code: int = 0) -> RunnerResult:
        return parse_jsonl(stdout.splitlines(), exit_code=exit_code)


def parse_jsonl(lines: Iterable[str], exit_code: int = 0) -> RunnerResult:
    """Parse `codex exec --json` JSONL events into a RunnerResult."""
    session_id = None
    messages: list[str] = []
    usage: dict = {}
    errors: list[str] = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "thread.started" and isinstance(event.get("thread_id"), str):
            session_id = event["thread_id"]
        elif kind == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                messages.append(item["text"])
        elif kind == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
        elif kind in ("error", "turn.failed"):
            err = event.get("error")
            err_msg = err.get("message") if isinstance(err, dict) else (err if isinstance(err, str) else None)
            msg = event.get("message") or err_msg or "codex exec failed"
            errors.append(str(msg))
    is_error = bool(exit_code) or bool(errors)
    text = "\n\n".join(m for m in messages if m)
    return RunnerResult(
        text=text,
        session_id=session_id,
        exit_code=exit_code,
        is_error=is_error,
        usage=usage,
        error_message="; ".join(errors),
    )
