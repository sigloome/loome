# claude-code

- Skills: a relative symlink per skill in `.claude/skills/<name>` (user install: `~/.claude/skills/`; repo install: `<repo>/.claude/skills/`).
- Settings: one entry merged into `permissions.allow` in `.claude/settings.json`, allowing the read-only `loome doctor`. `{loome}` in the entry expands to `~/.loome` or `.loome` by scope.
- Hooks: the common events map to Claude's events of the same name (see the table in [codex/README.md](../codex/README.md)); entries are merged into `hooks.<event>` of `.claude/settings.json` and recognised by command path. `{loome}` in commands is `$HOME/.loome` for a user install and `$CLAUDE_PROJECT_DIR/.loome` for a repo install.
- Rules file (optional, off by default): the `<!-- loome -->` block in `~/.claude/CLAUDE.md` (user install), and in a repo's `CLAUDE.md` only when that file exists on its own and does not import `@AGENTS.md` (repo install; the repo's `AGENTS.md` gets the block from `core/formats/agents-md/`). See [core/formats/agents-md/README.md](../../core/formats/agents-md/README.md).
- Skills only for this host: `skills/` (`auditing-permission-prompts`, which reads Claude desktop logs and sessions).
- MCP servers: not rendered yet (a user install would have to write `~/.claude.json`, a state file Claude rewrites often; open).
