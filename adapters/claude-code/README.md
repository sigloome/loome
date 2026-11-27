# claude-code

- skill：为每个 skill 在 `.claude/skills/<name>` 建相对软链（用户级安装在 `~/.claude/skills/`，仓库级在 `<仓库>/.claude/skills/`）。
- 设置：向 `.claude/settings.json` 的 `permissions.allow` 合并一条条目，允许运行只读的 `loome doctor`。条目里的 `{loome}` 按安装范围展开为 `~/.loome` 或 `.loome`。
