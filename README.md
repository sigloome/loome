# loome

一个以 skills 为基础、与具体 Agent 工具无关的 harness。仓库本身是干净、无状态的 skills 与工具集合；安装到目标仓库后，产生的副作用都收在目标仓库的 `.loome/` 下。

状态：已有源码分组、首个 `install`/`uninstall`/`doctor` 和一个占位 skill（`loome-doctor`）。

## 目录

| 目录 | 内容 | 是否安装 |
| --- | --- | --- |
| [core/](core/README.md) | 通用交付模型；`formats/` 放多个工具共用的宿主格式 | 是 |
| [profiles/](profiles/README.md) | 配置档（特化） | 是 |
| [practices/](practices/README.md) | 引入的第三方实践，标注来源 | 是 |
| [install/](install/README.md) | 安装、升级、卸载、体检 | 是 |
| [adapters/](adapters/README.md) | 按工具分包的适配器 | 是 |
| [dev/](dev/README.md) | loome 自身的开发工具与测试 | 否 |

## 使用

```bash
python3 install/loome.py install --target <目标仓库根目录>
python3 .loome/install/loome.py doctor
```

本仓库自安装：`python3 install/loome.py install --target .`。测试：`python3 -m unittest discover -s dev/tests -v`。命令行为、退出码和账本格式见 [install/README.md](install/README.md)。

## 约定（已确认）

- **三处位置**：本仓库只放源码；目标仓库里，安装结果放 `.loome/`，本机状态放 `.loome/local/`。暂不使用 `~/.loome`。
- **安装方式**：把安装结果复制进目标仓库并提交。`.loome/local/` 不入库。
- **宿主位置只放指针**：`.agents/skills` 等目录里的软链、git 的 `core.hooksPath`、合并进 `.claude/settings.json` 的受管条目。每处写入都记入安装账本，卸载按账本逐项移除。`AGENTS.md` 的受管区块是可选项。
- **升级**：按 hash 判断文件归属，只改写未被改动过的受管文件；有改动就阻断，或者保留并列出来。布局变更走单独的迁移命令。
- **状态根**：`LOOME_STATE_ROOT` > `.loome/config` 中的 `state_root` > `.loome/local/`。
- **自用**：本仓库开发时，也从源码把自己安装进 `.loome/`。这份安装结果只是打包输出，在本仓库里被 Git 忽略。
- **构建产物**：不入库。

## 待定

- 迁移命令（布局变更，执行前备份并经人工批准）未实现。
- `AGENTS.md` 受管区块（在 init 和 doctor 时询问）未实现。
- 尚无 `loome` 命令行入口，暂用 `python3 install/loome.py`。
- 只有 `.agents/skills`、Claude Code、git 三类指针；其他宿主的适配器未写。
- 核心的工作项、收件模型代码未写。

决定记录见 [docs/decisions.md](docs/decisions.md)。
