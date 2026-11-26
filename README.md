# loome

一个以 skills 为基础、与具体 Agent 工具无关的 harness。仓库本身是干净、无状态的 skills 与工具集合；安装到目标仓库后，产生的副作用都收在目标仓库的 `.loome/` 下。

状态：初始化中，尚无可安装的内容。

## 约定（已确认）

- **三处位置**：本仓库只放源码；目标仓库里，安装结果放 `.loome/`，本机状态放 `.loome/local/`。暂不使用 `~/.loome`。
- **安装方式**：把安装结果复制进目标仓库并提交。`.loome/local/` 不入库。
- **宿主位置只放指针**：`.agents/skills` 等目录里的软链、git 的 `core.hooksPath`、合并进 `.claude/settings.json` 的受管条目。每处写入都记入安装账本，卸载按账本逐项移除。`AGENTS.md` 的受管区块是可选项。
- **升级**：按 hash 判断文件归属，只改写未被改动过的受管文件；有改动就阻断，或者保留并列出来。布局变更走单独的迁移命令。
- **状态根**：`LOOME_STATE_ROOT` > `.loome/config` 中的 `state_root` > `.loome/local/`。
- **自用**：本仓库开发时，也从源码把自己安装进 `.loome/`。这份安装结果只是打包输出，在本仓库里被 Git 忽略。
- **构建产物**：不入库。

## 待定

- 适配器怎么分包：每个工具一个包、包内按端口分目录，还是按端口分包？
- 源码怎么分组：core、profiles、tools、lifecycle、practices 五组是否合适？
- 交付核心的命名、标准状态集、工作项内部 ID 格式。

这些定下来之前，不建目录结构。决定记录见 [docs/decisions.md](docs/decisions.md)。
