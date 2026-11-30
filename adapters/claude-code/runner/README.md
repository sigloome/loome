# claude-code runner

Implements the host-neutral [`core/runner/`](../../../core/runner/README.md) port for `claude -p`.

- Builds `claude -p` argument vectors with `--output-format stream-json --verbose`, `--plugin-dir`, `--add-dir`, `--tools`, `--allowedTools`, `--mcp-config`, `--settings`, `--append-system-prompt`, and explicit `/skill` invocation (`slash_command`).
- Persists local sessions by default (`persist_session=True`, omitting `--no-session-persistence`); adds `--no-session-persistence` only when explicitly disabled.
- Parses `stream-json` lines into `RunnerResult` (text, `session_id`, `cost_usd`, `usage`, tool calls and error state).
