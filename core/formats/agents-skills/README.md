# agents-skills

约定：宿主从 `.agents/skills/<name>/SKILL.md` 读取 skill。安装时为安装目录中的每个 skill 在 `.agents/skills/` 下建一个相对软链：用户级安装放 `~/.agents/skills/`，仓库级放 `<仓库>/.agents/skills/`。软链不记入账本，按“目标在安装目录内”识别。

skill 的 frontmatter `name` 必须等于目录名（软链名）：Codex 按链接名匹配，不一致时安装报错。
