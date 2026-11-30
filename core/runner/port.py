"""Headless runner port contract (standard library only; no host-specific logic)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class RunnerRequest:
    """Host-neutral specification of a single headless agent invocation."""

    prompt: str
    cwd: Path
    model: str = ""
    system_prompt: str = ""
    tools: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    plugin_dirs: tuple[Path, ...] = ()
    add_dirs: tuple[Path, ...] = ()
    mcp_config: dict[str, Any] | None = None
    settings: dict[str, Any] | None = None
    setting_sources: tuple[str, ...] = ()
    strict_mcp_config: bool = True
    restricted: bool = True
    persist_session: bool = True
    session_id: str | None = None
    slash_command: str | None = None
    disable_slash_commands: bool = False
    timeout: int = 480
    extra_env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RunnerResult:
    """Structured result parsed from a headless runner's output."""

    text: str
    session_id: str | None = None
    exit_code: int = 0
    is_error: bool = False
    cost_usd: float | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    tool_calls: tuple[str, ...] = ()
    error_message: str = ""


class HeadlessRunner(Protocol):
    """Protocol implemented by host adapters under adapters/<host>/runner/."""

    host: str

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]: ...

    def parse_output(self, stdout: str, exit_code: int = 0) -> RunnerResult: ...
