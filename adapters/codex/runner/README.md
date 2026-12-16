# codex runner

Implements the host-neutral [`core/runner/`](../../../core/runner/README.md) port for `codex exec`.

- Builds `codex exec --json` argument vectors with working directory (`-C`), model (`-m`), sandbox mode (`--sandbox`) and optional extra readable directories (`--add-dir`).
- Parses Codex JSONL event streams into `RunnerResult` (assistant text, `thread_id` as `session_id`, usage and error state).
- Note: manual-only slash-skill invocation (such as `/humanizer-zh` with `disable-model-invocation: true`) has not been verified on `codex exec` (see [docs/decisions.md](../../../docs/decisions.md) (loome decision records)).
- Supported `RunnerRequest` fields: `prompt`, `system_prompt`, `cwd`, `model`, `tools` (maps read-only vs write to `--sandbox`), `add_dirs`, `slash_command`. Host-specific isolation flags (`restricted`, `setting_sources`, `plugin_dirs`, `mcp_config`, `settings`, `allowed_tools`, `session_id`) are not supported by `codex exec` and are ignored here.
- Resume: `RunnerRequest.resume_session_id` (or `build_resume_argv`) builds `codex exec --json -C … -m … --sandbox … resume <id> -- <prompt>`; the exec-level flags precede `resume` so model and sandbox stay the same as at the start.
- Quota stops: an `error`/`turn.failed` event whose structured `type`/`code`/`codex_error_info` is `usage_limit_reached`, `usage_limit_exceeded` or `rate_limit_exceeded` (also inside a JSON message body) gives `status="quota"`, with `resume_after` from `resets_at` (epoch) or `resets_in_seconds` and `quota_window` (`weekly` when the reset is more than 6 days away, else `5h`). Message text is never matched.
- Quota reading lives in [`../quota/`](../quota/__init__.py) (`READER`, pool `codex`): newest 20 rollout files under `${CODEX_HOME:-$HOME/.codex}/sessions`, latest `token_count` event's `rate_limits` (`primary`/`secondary`, `used_percent`, `window_minutes` 300 = 5h, 10080 = weekly, `resets_at` epoch). Follow-up: app-server `account/rateLimits/read` as a fallback when no rollout exists.
- Preflight (`preflight(request)`): the exit code of `codex login status` (`logged_out`) and, when a model is set, its presence among the `slug` fields of `codex debug models` (`model_unsupported`); neither spends model quota. An unreadable catalog passes. The billing state and the network have no status command.
