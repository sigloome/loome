# Claude Code 与 Codex 能力对照

核对日期 2026-11-27。Codex 版本 codex-cli 0.163.0，源码对照 `github.com/openai/codex` 提交 `57b493a`。Claude Code 一栏核对了 code.claude.com 官方文档，并沿用 loome 先前在 Claude Code 2.1.332 上的实测。

标注：
- **实测**：本次在假的 `HOME`/`CODEX_HOME` 下跑 Codex CLI 验证过。本机 Codex 账号跑不了模型，所以用的是 `codex debug prompt-input`、`codex mcp list/get`、`codex execpolicy check`，以及让 `codex exec` 在模型请求失败之前先启动 MCP 服务和 hook。
- **已核实**：读过官方文档或源码，附出处。
- **先前实测**：loome `docs/decisions.md` 里已有的实测结论。

Codex 文档地址 `developers.openai.com/codex/*` 现在会 308 跳转到 `learn.chatgpt.com/docs/*`，下面引的是跳转后的地址。

## 总表

| 能力 | Claude Code | Codex | loome 怎么做 |
| --- | --- | --- | --- |
| skill 位置 | `~/.claude/skills`、`.claude/skills`、插件 `skills/`；frontmatter 的 name、description 都可省（已核实：code.claude.com/docs/en/skills，“Choose where skills load”） | `.agents/skills`（cwd 到仓库根的每一级）、`~/.agents/skills`、`/etc/codex/skills`、内置（已核实：learn.chatgpt.com/docs/build-skills；实测 prompt-input 列出 `~/.agents/skills` 里的 loome skill） | 两边各一组软链；Codex 用共享的 `.agents/skills` |
| skill 软链 | 跟随（先前实测） | 跟随；链接名须等于 frontmatter `name`（先前实测） | 安装时检查 name 与目录名一致 |
| 规则文件 | `CLAUDE.md`（用户、项目、`.claude/`、local），支持 `@` 导入；v2.1.277 起在工作目录及上级都没有 CLAUDE.md 时读 `AGENTS.md`（已核实：code.claude.com/docs/en/memory，“AGENTS.md”） | `AGENTS.md`（`$CODEX_HOME` 全局 + 仓库根到 cwd 每级一个，`AGENTS.override.md` 优先，默认上限 32 KiB），`project_doc_fallback_filenames` 可加别的文件名（已核实：learn.chatgpt.com/docs/agent-configuration/agents-md） | 本次不动（`AGENTS.md` 注入默认关闭） |
| hook 配置位置 | `settings.json` 的 `hooks`（用户、项目、local、托管），插件 `hooks/hooks.json`，skill 与子 agent 的 frontmatter（已核实：code.claude.com/docs/en/hooks，“Where hooks are configured”） | `$CODEX_HOME/hooks.json`、受信任项目的 `.codex/hooks.json`、各层 config.toml 的 `[hooks]`、插件、`requirements.toml`（已核实：learn.chatgpt.com/docs/hooks；实测用户级与仓库级 hooks.json 都加载） | 写 `.claude/settings.json` 与 `hooks.json` |
| hook 格式 | `{"hooks": {Event: [{matcher, hooks: [{type: command, command, timeout}]}]}}` | 同一格式（已核实：`codex-rs/config/src/hook_config.rs`） | 共用 `core/formats/hooks-json` |
| hook 事件 | 34 个，含 6 个通用事件，另有 PermissionRequest、PostToolUseFailure、SubagentStart/Stop、Pre/PostCompact、Notification 等（已核实：code.claude.com/docs/en/hooks，“Hook events”） | SessionStart、SessionEnd、SubagentStart、SubagentStop、PreToolUse、PermissionRequest、PostToolUse、PreModelRequest、PostModelRequest、PreCompact、PostCompact、UserPromptSubmit、Stop、Interrupt（已核实：learn.chatgpt.com/docs/hooks；二进制里的事件名一致） | Spec Kit 6 个通用事件两边都有同名事件，全部映射 |
| hook payload | `session_id`、`transcript_path`、`cwd`、`hook_event_name`、`permission_mode` 等 + 事件字段（已核实：同页“Common input fields”） | 同名字段，另有 `model`、`turn_id`（实测 SessionStart、UserPromptSubmit 的 stdin） | 不转换 |
| hook 输出 | 退出码 2 阻断；`hookSpecificOutput.additionalContext`、`permissionDecision` allow/deny/ask/defer（已核实：同页“JSON output”） | 退出码 2 阻断；`additionalContext`（实测 SessionStart 的上下文进入会话）、`permissionDecision` allow/deny，不支持 ask（已核实） | 写 hook 时避免 `ask` |
| hook matcher | 工具名正则，如 `Bash`、`Edit\|Write` | 工具名正则；shell 报为 `Bash`，`apply_patch` 也匹配 `Edit`、`Write`（已核实：`codex-rs/core/src/hook_runtime.rs`、`hooks/src/engine/dispatcher.rs`） | matcher 原样传 |
| hook 运行目录 | 命令可用 `${CLAUDE_PROJECT_DIR}`（已核实：同页） | 会话 cwd，没有项目目录变量（实测） | 仓库级命令用 `$(git rev-parse --show-toplevel)` |
| hook 信任 | 不需要：settings 里的 hook 在信任文件夹前就会用（已核实：code.claude.com/docs/en/permissions，“What runs before you trust a folder”） | 用户信任后才运行；记在用户 config.toml `[hooks.state."<文件>:<事件>:<组>:<序号>"].trusted_hash`；`--dangerously-bypass-hook-trust` 只对一次运行有效（已核实：`hooks/src/lib.rs`、`config_rules.rs`；实测未信任不运行，加旗标后运行） | 安装时按 Codex 的算法为 loome 自己的 hook 写信任记录（实测不加旗标也运行） |
| MCP 配置位置 | local 与用户范围都在 `~/.claude.json`，项目范围 `.mcp.json`（已核实：code.claude.com/docs/en/mcp，“MCP scopes”） | `config.toml` 的 `[mcp_servers.<名>]`（用户、受信任项目），插件 `.mcp.json`（已核实：learn.chatgpt.com/docs/extend/mcp） | 只渲染 Codex；Claude 暂缓 |
| MCP 变量展开 | 展开 command、args、env、url、headers 里的 `${VAR}`、`${VAR:-默认}`（已核实：同页“Environment variable expansion”） | 不展开 `args`、`env`、`cwd`、`url` 里的 `${VAR}`、`$VAR`（实测；源码未见展开） | 经启动器 `loome.py secret-exec` 注入 |
| MCP 进程环境 | 文档未说明是否继承全部环境，只说会设 `CLAUDE_PROJECT_DIR`（未核实） | 清空后只给白名单（HOME、PATH、SHELL、USER、TMPDIR、LANG 等）+ `env_vars` 转发 + `env` 表（实测；已核实：`rmcp-client/src/utils.rs`） | `env_vars` 列出被引用的名字 |
| MCP HTTP 认证 | `headers` 里写 `${VAR}`；有 `headersHelper` | `bearer_token_env_var`、`env_http_headers`（实测）；变量未设置时 Codex 不连该服务（实测）；`http_headers_helper` 命令输出 JSON 头（实测；助手只拿白名单环境） | 只用助手 `secret-headers` |
| config 改写 | — | Codex 自己写 config.toml 时丢注释、挪尾注释、删未知键（实测 `codex mcp add`、`features enable`） | 不用注释区块，按命令路径认归属 |
| config 分层 | 托管 > 命令行 > local > 项目 > 用户；权限数组跨层合并（已核实：code.claude.com/docs/en/settings，“Settings precedence”） | 托管 > `-c` > 项目 `.codex/config.toml`（须信任）> profile > 用户 > 云端 > `/etc/codex`；没有 include（已核实：`codex-rs/config/src/loader/README.md`） | 只写用户级与仓库级 |
| 项目配置生效条件 | 项目 `permissions.allow` 要等文件夹被信任；hook 不用等（已核实：permissions 页） | `projects."<路径>".trust_level = "trusted"` 后才加载 `.codex/` | doctor 给 WARN |
| 放行与沙箱 | `permissions.allow/ask/deny`，`Bash(命令:*)` 等同 `Bash(命令 *)`；`sandbox.enabled`（已核实：permissions、sandboxing 页） | `sandbox_mode`、`approval_policy`；Starlark `rules/*.rules` 的 `prefix_rule(pattern=…, decision=…)`（已核实：learn.chatgpt.com/docs/agent-configuration/rules；实测 `codex execpolicy check`） | doctor 放行写成 `rules/loome.rules` |
| 插件 | 插件带 skill、子 agent、hook、MCP、LSP 等；市场 `.claude-plugin/marketplace.json`；`enabledPlugins`（已核实：code.claude.com/docs/en/plugins/overview） | `.codex-plugin/plugin.json` 带 skill、hook、MCP、app；市场 `.agents/plugins/marketplace.json`；装进 `~/.codex/plugins/cache/`；`[plugins."名@市场"] enabled`（已核实：developers.openai.com/plugins/build/plugins） | 本次不用插件分发 |
| 设置文件 | JSON | TOML（config）+ JSON（hooks）+ Starlark（rules） | 各用各的写法 |

## 两边能力相同、已对齐

skill 链接、6 个通用 hook 事件、hook 格式与识别方式、只读 doctor 的放行、用户级与仓库级两种范围、无状态重算（重装字节不变、卸载按标记找回）。

## Codex 缺的或不同的

见 [README.md](README.md) 的“Codex 缺的或不同的”。

## 未核实

- Codex 是否还扫描 `$CODEX_HOME/skills` 里的用户 skill（文档没列；loome 不依赖它）。
- Codex hook 信任 hash：已按 `discovery.rs` `hook_hash`、`fingerprint.rs` `version_for_toml` 重写并实测（含 matcher、timeout），但只覆盖 command 类 handler；Codex 升级可能改算法。
- Claude Code 的 stdio MCP 服务是否继承全部环境（文档没说）。
