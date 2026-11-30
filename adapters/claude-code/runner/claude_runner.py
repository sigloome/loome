"""Claude Code headless runner (`claude -p`) implementing core/runner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from core.runner.port import RunnerRequest, RunnerResult


class ClaudeRunner:
    """Builds `claude -p` commands and parses `stream-json` output."""

    host = "claude-code"

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]:
        exe = str(binary) if binary is not None else "claude"
        argv = [exe, "-p"]
        if request.restricted:
            argv.append("--restricted")
        if request.strict_mcp_config:
            argv.append("--strict-mcp-config")
        argv.extend(["--setting-sources", ",".join(request.setting_sources)])
        argv.extend([
            "--permission-mode", "dontAsk",
            "--permission-prompts", "none",
            "--system-prompt-snapshot", "off",
            "--output-format", "stream-json",
            "--verbose",
            "--model", request.model or "sonnet",
        ])
        if not request.persist_session:
            argv.append("--no-session-persistence")
        elif request.session_id:
            argv.extend(["--session-id", request.session_id])
        argv.extend(["--tools", ",".join(request.tools)])
        for plugin in request.plugin_dirs:
            argv.extend(["--plugin-dir", str(plugin)])
        if request.disable_slash_commands and not request.plugin_dirs and not request.slash_command:
            argv.append("--disable-slash-commands")
        for directory in request.add_dirs:
            argv.extend(["--add-dir", str(directory)])
        if request.mcp_config:
            argv.extend(["--mcp-config", json.dumps(request.mcp_config)])
        if request.settings:
            argv.extend(["--settings", json.dumps(request.settings)])
        if request.allowed_tools:
            argv.extend(["--allowedTools", ",".join(request.allowed_tools)])
        if request.system_prompt:
            argv.extend(["--append-system-prompt", request.system_prompt])
        prompt = f"{request.slash_command} {request.prompt}".strip() if request.slash_command else request.prompt
        argv.extend(["--", prompt])
        return argv

    def parse_output(self, stdout: str, exit_code: int = 0) -> RunnerResult:
        return parse_stream(stdout.splitlines(), exit_code=exit_code)


def parse_stream(lines: Iterable[str], exit_code: int = 0) -> RunnerResult:
    """Parse Claude Code `--output-format stream-json` lines into a RunnerResult."""
    result_event = None
    session_id = None
    tool_calls: list[str] = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if isinstance(event.get("session_id"), str) and event["session_id"]:
            session_id = event["session_id"]
        if event.get("type") == "assistant":
            content = (event.get("message") or {}).get("content")
            for item in content if isinstance(content, list) else ():
                if isinstance(item, dict) and item.get("type") == "tool_use":
                    name = item.get("name")
                    if isinstance(name, str):
                        tool_calls.append(name)
        elif event.get("type") == "result":
            result_event = event
    if result_event is None:
        return RunnerResult(
            text="",
            session_id=session_id,
            exit_code=exit_code,
            is_error=True,
            tool_calls=tuple(tool_calls),
            error_message="no result event in stream",
        )
    is_error = bool(exit_code) or bool(result_event.get("is_error"))
    text = str(result_event.get("result") or "")
    cost = result_event.get("total_cost_usd")
    usage = result_event.get("usage") if isinstance(result_event.get("usage"), dict) else {}
    return RunnerResult(
        text=text,
        session_id=result_event.get("session_id") or session_id,
        exit_code=exit_code,
        is_error=is_error,
        cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
        usage=usage,
        tool_calls=tuple(tool_calls),
        error_message=text if is_error else "",
    )
