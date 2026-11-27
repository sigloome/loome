# claude-code

- skill：为每个 skill 在 `.claude/skills/<name>` 建相对软链（用户级安装在 `~/.claude/skills/`，仓库级在 `<仓库>/.claude/skills/`）。
- 设置：向 `.claude/settings.json` 的 `permissions.allow` 合并一条条目，允许运行只读的 `loome doctor`。条目里的 `{loome}` 按安装范围展开为 `~/.loome` 或 `.loome`。
- hook：通用事件映射到 Claude 的同名事件（见 [codex/README.md](../codex/README.md) 的映射表），条目合并进 `.claude/settings.json` 的 `hooks.<事件>`，按命令路径识别。命令里的 `{loome}` 用户级为 `$HOME/.loome`，仓库级为 `$CLAUDE_PROJECT_DIR/.loome`。
- MCP 服务：尚未渲染（用户级要写 `~/.claude.json`，它是 Claude 频繁改写的状态文件，待定）。
