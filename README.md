# loome

一个以 skills 为基础、与具体 Agent 工具无关的 harness。仓库本身是干净、无状态的 skills 与工具集合；安装到目标仓库后，产生的副作用都收在目标仓库的 `.loome/` 下。

核心原则见 [docs/principles.md](docs/principles.md)：随处运行、配置一次；能做的自己做完，只有需要人决定时才找人。

状态：已有源码分组、`install`/`uninstall`/`doctor`（用户级和仓库级两种安装范围）、Claude Code 与 Codex 两个宿主适配器（skill、hook、MCP 服务、放行规则）、`restore`（按层恢复环境）、`fingerprint`、`retention`、连接器 stub、可选的 `AGENTS.md` 注入，以及从 workspace 移植的常驻规则（`core/rules/`）、路由文档（[core/router.md](core/router.md)）和核心 skill（开发流程、评审、技术选型、延后事项、MCP 自检、权限弹窗审计、`loome-doctor`）。 Benchmark transcript collection: `core/bench/` (see [core/bench/README.md](core/bench/README.md)). Delivery workflow: `core/delivery-workflow/` (skills `triaging-intake`, `requirements-management`, `development-workflow`). User extensions: any user's own skills, hooks, rules, connectors and git-hosted add-ons, kept in their env repo and managed with `loome ext` (see [install/README.md](install/README.md), "User extensions").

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

在 loome 源码仓库里安装（默认用户级，装到 `~/.loome/`）：

```bash
python3 install/loome.py install
```

装进某个仓库（固定版本或入库）：

```bash
python3 install/loome.py install --repo <仓库根目录>
```

检查当前使用的安装：

```bash
python3 ~/.loome/install/loome.py doctor
```

本仓库自安装：`python3 install/loome.py install --repo .`（结果被忽略）。测试：`python3 -m unittest discover -s dev/tests -v`。命令行为、退出码和账本格式见 [install/README.md](install/README.md)。

## 约定（已确认）

- **安装范围**：默认装在用户级 `~/.loome/`；可选装进工作目录的 `.loome/`。记录等本机状态放在所用那份安装的 `local/` 下。
- **仓库级安装**：安装结果复制进目标仓库并提交，`.loome/local/` 不入库。
- **宿主位置只放指针，指针无状态**：`.agents/skills`、`.claude/skills` 里的软链，宿主设置里的受管条目（用户级安装写 `~/.claude/settings.json`，仓库级安装写 `.claude/settings.local.json`；项目的 `.claude/settings.json` 只放项目权限和 hook），Codex 的 `hooks.json` 条目及其信任记录、`config.toml` 里的 MCP 表和 `rules/loome.rules`，仓库级安装的 `core.hooksPath` 和忽略规则。每次安装从源码加配置重新算出、删掉旧的再写；卸载按标记或链接目标找到它们，不靠账本。`AGENTS.md` 注入默认关闭，在所用安装的 `config/loome.json` 里设 `"agents_md": true` 后重新安装才写（见 [core/formats/agents-md/README.md](core/formats/agents-md/README.md)）。
- **升级**：复制进安装目录的文件按 hash 账本判断归属，只改写未被改动过的；有改动就阻断，或者保留并列出来。布局变更走单独的迁移命令。
- **状态根**：`LOOME_STATE_ROOT` > 所用安装的 `config/loome.json` 中的 `state_root` > 所用安装的 `local/`。在有仓库级安装的仓库里用仓库级安装，其他地方用用户级安装。
- **自用**：本仓库开发时，也从源码把自己安装进 `.loome/`。这份安装结果只是打包输出，在本仓库里被 Git 忽略。
- **构建产物**：不入库。

## 待定

- 迁移命令（布局变更，执行前备份并经人工批准）未实现。
- 尚无 `loome` 命令行入口，暂用 `python3 install/loome.py`。
- `AGENTS.md` 注入在仓库里应按 `strip` 保留模式处理（工作时在、提交时去掉），对应的 clean filter 归 restore，尚未实现。
- restore does not yet apply environment posture (permission mode, sandbox, network), or the hook-manager doctor line from the retention design. Per-host limits for user skills are the extension manifest's `hosts` (see install/README.md, "User extensions").
- 除 Claude Code、Codex、git 外的宿主适配器未写。

决定记录见 [docs/decisions.md](docs/decisions.md)。
