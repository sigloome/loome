# adapters

工具适配器。每个工具一个包（`adapters/<tool>/`），包内按端口分子目录。

规则：
- 适配器包之间不互相 import。
- 涉及两个工具的代码归持有凭据或策略的一方，另一方只经核心契约提供数据。
- 多个工具共用的格式放 `core/formats/`，不放这里。
- 包根目录的 `pointers.json` 声明安装时要写入宿主位置的指针（见 [install/README.md](../install/README.md)）；它是安装元数据，不算端口。`scopes` 可限定只用于 `user` 或 `repo` 安装，默认两者都用。

- 包需要宿主专属的渲染或体检逻辑时，在 `pointers.json` 顶层用 `module` 指向包内的 Python 模块（只用标准库）。

现有适配器：
- `claude-code/`：skill 软链放进 `.claude/skills/`；向 `.claude/settings.json` 合并受管条目（doctor 放行、hook）。 The `transcripts/` port finds and counts session transcripts for `core/bench/`.
- `codex/`：hook 写进 `hooks.json` 并在用户 config.toml 里写信任记录，MCP 服务写进 `config.toml` 的表，doctor 放行写成 `rules/loome.rules`；skill 走 `.agents/skills`。见 [codex/README.md](codex/README.md)。 The `transcripts/` port finds and counts rollouts for `core/bench/`.
- `git/`：`hooks/` 端口提供提交前检查；仓库级安装时设置 `core.hooksPath`。
- `sqlite/`: the `store/` port backs the first-version data store (`core/store/`), with one local database per machine. See [sqlite/README.md](sqlite/README.md).
- `iteration-record/`: the `store/` importer reads a workspace that follows the iteration-record convention into the data store. See [iteration-record/README.md](iteration-record/README.md).
- `git/store_merge.py`: clone-local registration of the data store's merge driver, and where merge reports go inside a work tree.
- `tapd/`: requirements provider, intake channel (`source` `tapd`) and timesheet notes for the delivery workflow. See [tapd/README.md](tapd/README.md).
- `dingtalk/`: chat intake channel and document sync for the delivery workflow. See [dingtalk/README.md](dingtalk/README.md).
- `test-runners/`: recipes for `delivery.tests` in project config (naming tests after items, selection commands, count patterns) for common runners; config only, no code. See [test-runners/README.md](test-runners/README.md).
- An adapter that adds an intake source declares it in `<tool>/intake/channel.json` (`{"source": "<name>"}`); `core/delivery-workflow/delivery.py` reads these.
