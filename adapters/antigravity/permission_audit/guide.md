# Antigravity permission-audit guide

Host-specific details for `core/skills/auditing-permission-prompts/` covering both Antigravity Desktop App and `agy` CLI.

## Data sources

| Source | Content |
| --- | --- |
| `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl` | Antigravity Desktop App conversation transcripts (`BypassSandbox: true` calls, sandbox error outputs, `ask_question` calls, `"continue"` nudges) |
| `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl` | `agy` CLI conversation transcripts (same schema) |
| `~/.gemini/antigravity-cli/settings.json` | CLI `permissions.{allow,ask,deny}`, `toolPermission`, `enableTerminalSandbox`, `trustedWorkspaces` |

`transcript.jsonl` does not log interactive approval button clicks (`once` / `always` / `deny`) or wait times. Any prompt reason or details pasted by the user from the UI take precedence.

## Desktop App vs `agy` CLI split

- **`agy` CLI** stores permissions in plain JSON at `~/.gemini/antigravity-cli/settings.json` (or interactively via `/permissions`), using `command(<words>)`, `mcp(<server>/<tool>)`, `read_file(<path>)`, and `write_file(<path>)` rules. Note that `agy` strips default keys (`toolPermission: "request-review"`, `enableTerminalSandbox: false`) on startup.
- **Antigravity Desktop App** manages permissions in **Settings** (Global and Project-level: Tool Execution Policy, Terminal Sandbox, Non-Workspace File Access, Internet Access Policy, Command Allowlist / Denylist, Browser Allowlist). **Never hand-edit `~/.gemini/config/config.json`** — it is owned by the Language Server and protected by a boundary.

## Command-shape fixes (Class B)

In Antigravity's terminal sandbox, "always allow" generalizes by **prefix-matching the binary and subcommand**. Fix recurring prompts by keeping commands prefix-matchable and sandboxed:

- **Try sandboxed first (`BypassSandbox: false`).** Once a command works in the sandbox, keep running it sandboxed.
- **Never elevate a whole chain.** Split `&&` / `;` / `||` chains so prep, build, and test steps stay sandboxed and only the single step needing network or outside-workspace access runs with `BypassSandbox: true`.
- **Keep prefix matching intact:** avoid `$(...)` / backticks, `$VAR` / `${VAR}`, wrapper or eval binaries (`env`, `sudo`, `timeout`, `xargs`, `eval`), shell backgrounding (`&`), brace expansion (`{a,b}`), and unnecessary quoting/escaping.

## Rule syntax and where changes belong

| Change kind | Syntax / target |
| --- | --- |
| Portable personal rule for `agy` CLI (Class A) | User's loome env repo (`environments/local.json`, rendered via `loome restore` into `~/.gemini/antigravity-cli/settings.json`), or directly in `~/.gemini/antigravity-cli/settings.json` / `/permissions` (`"command(git status)"`, `"mcp(server/tool)"`, `"read_file(/path)"`) |
| Desktop App allowlist / policy (Class A) | User applies in Antigravity **Settings** UI (Global or Project-level Command Allowlist / Non-Workspace File Access / Browser Allowlist) — never hand-edit `config.json` |
| Command-writing fix (Class B) | `AGENTS.md` / `<loome>/core/rules/shell-commands.md` / relevant skill |
