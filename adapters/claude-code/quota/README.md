# claude-code quota

`READER` (pool id `claude`; override with `LOOME_CLAUDE_POOL` or the constructor) implements `core/runner/quota.py`. Per window (`5h`, `weekly`) the first source with a reading wins:

1. Opt-in: `LOOME_CLAUDE_USAGE_CMD` names a command (run without a shell) printing OAuth-usage-shaped JSON (`five_hour` / `seven_day` with `utilization` 0-100 and `resets_at`).
2. CLI probe (pool config `probe`, default true; `probe_model`, default `haiku`): runs `claude -p` (`LOOME_CLAUDE_BIN` overrides the binary) with a minimal prompt, no tools, an empty strict MCP config, `--no-session-persistence`, stdin closed, a temporary cwd and a 90 s timeout, and reads `rate_limit_info.unifiedWindows` from its `rate_limit_event` (`five_hour` -> `5h`, `seven_day` -> `weekly`; remaining = 1 - `utilization`, a `rejected` window is 0). It costs a tiny Haiku call per refresh (refresh only when the snapshot is older than `stale_after_min`) and needs the keychain and network, so run it outside the macOS sandbox. A failed probe is an error recorded for the pool, unless the passive scan still has data.
3. Passive: scans the newest Claude Code transcripts under `$HOME/.claude/projects/**/*.jsonl` (bounded files and tail bytes) for rate-limit info (`quotaLimits`, `apiErrorParams.rate_limit_info`, `rate_limit_event`) and returns the newest bucket per window. A `rejected` status gives 0 until its reset. No data gives `[]`.

The runner also exposes the windows of every run on `RunnerResult.quota_windows`; `quota_runs` merges them into the snapshot. loome never reads the Keychain itself.
