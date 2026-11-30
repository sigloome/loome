# codex runner

Implements the host-neutral [`core/runner/`](../../../core/runner/README.md) port for `codex exec`.

- Builds `codex exec --json` argument vectors with working directory (`-C`), model (`-m`), sandbox mode (`--sandbox`) and optional extra readable directories (`--add-dir`).
- Parses Codex JSONL event streams into `RunnerResult` (assistant text, `thread_id` as `session_id`, usage and error state).
- Note: manual-only slash-skill invocation (such as `/humanizer-zh` with `disable-model-invocation: true`) has not been verified on `codex exec` (see [docs/decisions/bot-and-channels.md](../../../docs/decisions/bot-and-channels.md)).
- Supported `RunnerRequest` fields: `prompt`, `system_prompt`, `cwd`, `model`, `tools` (maps read-only vs write to `--sandbox`), `add_dirs`, `slash_command`. Host-specific isolation flags (`restricted`, `setting_sources`, `plugin_dirs`, `mcp_config`, `settings`, `allowed_tools`, `session_id`) are not supported by `codex exec` and are ignored here.
