# adapters

工具适配器。每个工具一个包（`adapters/<tool>/`），包内按端口分子目录。

规则：
- 适配器包之间不互相 import。
- 涉及两个工具的代码归持有凭据或策略的一方，另一方只经核心契约提供数据。
- 多个工具共用的格式放 `core/formats/`，不放这里。
- 包根目录的 `pointers.json` 声明安装时要写入宿主位置的指针（见 [install/README.md](../install/README.md)）；它是安装元数据，不算端口。`scopes` 可限定只用于 `user` 或 `repo` 安装，默认两者都用。

现有适配器：
- `claude-code/`：skill 软链放进 `.claude/skills/`；向 `.claude/settings.json` 合并受管条目。
- `git/`：`hooks/` 端口提供提交前检查；仓库级安装时设置 `core.hooksPath`。
