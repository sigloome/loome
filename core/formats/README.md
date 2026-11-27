# core/formats

多个工具共用的宿主格式，每种格式一个子目录。例如 `.agents/skills` 目录约定、Claude 式 hook JSON。

放这里：格式说明、按该格式写入宿主位置的指针声明（`pointers.json`，见 [install/README.md](../../install/README.md)）。

不放这里：只有一个工具使用的格式（放该工具的适配器）；读写格式的工具专属代码。

现有格式：
- `agents-skills/`：把每个 skill 以软链形式放进 `.agents/skills/<name>`。
- `hooks-json/`：Claude 式 hook JSON（Claude Code 的 settings.json、Codex 的 hooks.json 共用）。
