# claude-code runner

Implements the host-neutral [`core/runner/`](../../../core/runner/README.md) port for `claude -p`.

- Builds `claude -p` argument vectors with `--output-format stream-json --verbose`, `--plugin-dir`, `--add-dir`, `--tools`, `--allowedTools`, `--mcp-config`, `--settings`, `--append-system-prompt`, and explicit `/skill` invocation (`slash_command`).
- Persists local sessions by default (`persist_session=True`, omitting `--no-session-persistence`); adds `--no-session-persistence` only when explicitly disabled.
- Parses `stream-json` lines into `RunnerResult` (text, `session_id`, `cost_usd`, `usage`, tool calls and error state).
- Resume: `RunnerRequest.resume_session_id` (or `build_resume_argv(session_id, prompt, request)`) emits `--resume <id>` and keeps the model, settings, tools and plugin flags of the original start so the prompt cache hits.
- Quota stops: a `rejected` rate-limit info (`rate_limit_event.rate_limit_info`, an assistant record's `quotaLimits` or `apiErrorParams.rate_limit_info`) on an error result gives `status="quota"`, `resume_after` (from `resetsAt`, epoch seconds or ISO) and `quota_window` (`five_hour` -> `5h`, `seven_day*` -> `weekly`); other errors give `failed`, otherwise `done`. Parsing is structural only.
- Preflight (`preflight(request)`): `claude auth status --json`, only the boolean `loggedIn` is read (`False` is a `config` failure `logged_out`); the rest of the output is dropped. The model, the billing state and the network have no status command and pass.
