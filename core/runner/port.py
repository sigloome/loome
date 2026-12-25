"""Headless runner port contract (standard library only; no host-specific logic)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


class UnsupportedRequest(ValueError):
    """The runner cannot enforce a required constraint. No process was started."""


@dataclass(frozen=True)
class RunnerRequest:
    """Host-neutral specification of a single headless agent invocation."""

    prompt: str
    cwd: Path
    model: str = ""
    system_prompt: str = ""
    replace_system_prompt: bool = False  # replace the host's built-in system prompt rather than appending
    tools: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    plugin_dirs: tuple[Path, ...] = ()
    add_dirs: tuple[Path, ...] = ()
    read_only_dirs: tuple[Path, ...] = ()
    mcp_config: dict[str, Any] | None = None
    settings: dict[str, Any] | None = None
    setting_sources: tuple[str, ...] = ()
    strict_mcp_config: bool = True
    restricted: bool = True
    persist_session: bool = True
    session_id: str | None = None
    resume_session_id: str | None = None  # resume this session instead of starting one
    write_access: bool | None = None  # may the run edit files; None = infer from `tools`
    sandbox: bool = False  # run the agent inside the host's own sandbox, where the host has one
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
    error_code: str = ""  # the host's machine code of a failure (e.g. model_not_found), when it reports one
    status: str = "done"  # done | failed | quota | waiting
    resume_after: str | None = None  # ISO-8601 UTC; when a quota or wait stop clears
    quota_window: str | None = None  # 5h | weekly
    # Quota windows the host reported during the run, e.g. {"window": "5h", "remaining_fraction": 0.88,
    # "reset_at": ISO, "status": "allowed"}; empty when the host reports none.
    quota_windows: tuple[dict[str, Any], ...] = ()
    # Permission requests the host denied, as structural dicts: {"tool", "source", "kind"?, "class"?, "target"?}
    # (`kind`: heredoc, multi, outside-path, network, push, credential or unknown, from the request's shape only)
    # (`class` is EQ, SKIP or GATE when the adapter can judge it; `source` "user" marks a user deny).
    denials: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class Preflight:
    """What a host's cheap, read-only check says before a run starts (no model quota is spent).

    `kind` of a failure: "config" (waiting does not fix it: unsupported model, logged out, unpaid) or
    "transient" (it may clear by itself: network). `cause` is a structural code, never account data."""

    ok: bool = True
    kind: str = "config"
    cause: str = ""


class HeadlessRunner(Protocol):
    """Protocol implemented by host adapters under adapters/<host>/runner/.

    Adapters may also implement optional `parse_error_stream(self, stderr: str) -> str`
    to classify host CLI transport errors on stderr when `parse_output` has no `error_code`,
    and optional `supports_read_only: bool` / `read_only_tools: tuple[str, ...]` when the host
    enforces read-only access (`write_access=False`, `restricted=True`), plus optional
    `binary() -> str` and `job_env() -> dict[str, str]` for unattended job environments."""

    host: str

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]: ...

    def parse_output(self, stdout: str, exit_code: int = 0) -> RunnerResult: ...


class PreflightRunner(HeadlessRunner, Protocol):
    """Optional: a runner without `preflight` is never checked. A check that raises counts as passed."""

    def preflight(self, request: RunnerRequest) -> Preflight: ...


class ResumableRunner(HeadlessRunner, Protocol):
    """Optional explicit resume form; `build_argv` already honours `resume_session_id`."""

    def build_resume_argv(
        self, session_id: str, prompt: str, request: RunnerRequest, binary: Path | str | None = None
    ) -> list[str]: ...
