# codex

Codex（codex-cli）的适配器。与 Claude Code 适配器能力相同的地方保持一致；Codex 没有的能力跳过并在下面列出。实测版本 codex-cli 0.163.0，能力对照见 [capability-map.md](capability-map.md)。

## 写什么

| 能力 | 写到哪里（用户级 / 仓库级） | 怎么认出是 loome 的 |
| --- | --- | --- |
| skill | 不写：Codex 读 `~/.agents/skills`、`<仓库>/.agents/skills`，由 `core/formats/agents-skills/` 负责 | 软链目标在安装目录内 |
| hook | `$CODEX_HOME/hooks.json` / `<仓库>/.codex/hooks.json`，格式同 Claude 式 hook JSON | 条目的 `command` 指向安装目录 |
| hook 信任 | 用户级 `$CODEX_HOME/config.toml` 的 `[hooks.state."…"]`（两种范围都写这里） | 记录的键指向 loome 的 hook 位置 |
| MCP 服务 | `$CODEX_HOME/config.toml` / `<仓库>/.codex/config.toml` 里的 `[mcp_servers.<名>]` 表 | 表里的命令（启动器或 header 助手）指向安装目录 |
| Environment posture | `$CODEX_HOME/<env>.config.toml`, chosen with `codex -p <env>`. While `local` is the restored environment its values are also top-level keys of `$CODEX_HOME/config.toml` (Codex 0.163 has no default-profile setting; a top-level `profile` is refused as legacy), so it applies without `-p`, and `sandbox_workspace_write.writable_roots` holds loome's `<state root>/data`, so record writes to the store work inside the sandbox. Other environments and uninstall remove them; a value the user set is left alone (same value) or is a conflict (different value).  `render_posture()` writes `approval_policy` (`never` for bypass, else `on-request`; Codex has no accept-edits mode, and edits in the workspace sandbox don't ask), `sandbox_mode` (`workspace-write` or `danger-full-access`) and `[sandbox_workspace_write] network_access`, only for the environment the last restore applied | 整个文件由 loome 生成，首行是 loome 标记 |
| Command rules | `$CODEX_HOME/rules/loome.rules` / `<仓库>/.codex/rules/loome.rules`: loome's permission policy (see "Permission policy" in install/README.md) as `prefix_rule(pattern=[…], decision=…)`: ask and deny become prompt and forbidden. A Codex allow runs the command outside the sandbox (learn.chatgpt.com/docs/agent-configuration/rules), so only loome's own commands are rendered as allow: its launcher (`loome doctor`, `state-root`) and its delivery/store CLI (`python3 -B <loome>/core/delivery-workflow/delivery.py <command>`; reads everywhere, record writes in the `local` profile, which the store under `~/.loome/local/` needs because it is outside the sandbox's writable roots). Tool rules are not rendered. Verified with `codex execpolicy check` (dev/tests/test_permissions.py) | 整个文件由 loome 生成，首行是 loome 标记 |
| Rules file (optional, off by default) | User install only: the `<!-- loome -->` block in `$CODEX_HOME/AGENTS.md`; a repo's `AGENTS.md` is handled by `core/formats/agents-md/` (see its README) | The marker lines |

`$CODEX_HOME` 未设置时为 `~/.codex`。用户级安装按安装时的 `CODEX_HOME` 落位；换了 `CODEX_HOME` 后要重新安装，卸载也要在同样的 `CODEX_HOME` 下运行。

## 为什么这样写（实测结论）

- **config.toml 不能用注释区块。** Codex 自己改写 config.toml（`codex mcp add`、`features enable`、信任 hook 等）时会丢掉注释、把尾部注释挪走、删掉不认识的键。所以不用 `# loome` 标记，也不加标记键；loome 的表只按启动命令（`… loome.py secret-exec` 或 `… secret-headers`）认出，表里别处出现安装目录路径不算。Codex 改写后，install、doctor、uninstall 仍能认出（有测试）。内容没变的表原地不动；用户的注释、CRLF 换行保留。
- **没有 include。** config.toml 没有引入其他文件的写法；`--profile` 要每次加参数，不适合作默认。所以 MCP 只能写进 config.toml 本身；hook 用独立的 hooks.json。
- **每个 stdio 服务都经启动器 `loome.py secret-exec`。** Codex 不展开 `args`、`env`、`url` 里的 `${VAR}` / `$VAR`，服务进程拿到的是清空后的环境（固定白名单 + `env_vars` 列出的变量 + `env` 表）。启动器先查 `~/.loome/secrets.env`（或配置的密钥库），再查环境；`env_vars` 列出用到的密钥名，作为环境变量退路。每个服务只拿到自己的密钥。config.toml 里只有名字。
- **HTTP 服务的密钥只走 `http_headers_helper = "… loome.py secret-headers …"`。** 实测 `bearer_token_env_var` 指向的变量没设置时，Codex 根本不连这个服务，助手也不运行，所以不能把它和助手并用作退路。助手只拿到白名单环境，实际从密钥库取值；环境变量退路对 HTTP 不可用。字面值的头写成 `http_headers`。助手同时是这张表的归属标记。
- **不能用相对路径。** Codex 在会话 cwd（可能是子目录）启动 MCP 服务、header 助手和 hook，没有类似 `$CLAUDE_PROJECT_DIR` 的变量。config.toml 按 2026-11-28 的决定是每个 clone 生成、不入库的文件，所以 MCP 启动器两种范围都写绝对路径；仓库级 doctor 在 `.codex/config.toml` 没被忽略时给 WARN。hooks.json 的仓库级命令写成 `"$(git rev-parse --show-toplevel)/.loome/…"`。服务声明的 `cwd` 交给启动器（`--cwd`），不写进表里，否则启动器自己会在那个目录里启动。
- **loome 在安装时信任自己的 hook。** Codex 只运行用户信任过的 hook，信任记在用户 config.toml 的 `[hooks.state."<hooks 文件>:<事件>:<组>:<序号>"].trusted_hash`（仓库级 hook 也记在用户级 config.toml）。loome 按 Codex 源码的算法（规范化后的 handler 加事件名、matcher，排序键的紧凑 JSON 取 sha256）为自己的每个 hook 写这条记录，按 hook 安装后的位置算序号；和其他指针一样每次重算，卸载删除。用户在 Codex 里把某个 loome hook 关掉（`enabled = false`）会被保留。实测真实 Codex 不加 `--dangerously-bypass-hook-trust` 也运行了 loome 的 hook。算法是 Codex 内部实现，升级后若对不上，Codex 会把 hook 显示为“已修改”并重新询问，doctor 也会报 WARN。用户自己的 hook 排在 loome 的后面时，安装会把 loome 的挪到最后，用户那几条的信任记录随之挪到新位置，仍然有效。信任键里的路径与 Codex 一致：设了 `CODEX_HOME` 用解析后的路径，没设时用 `$HOME/.codex` 原样（不解析软链）。仓库级 `.codex/` 只在项目被信任（`projects."<路径>".trust_level = "trusted"`）后加载，doctor 给 WARN。

## 事件映射

loome 的通用事件（Spec Kit 的 6 个）在两个宿主上都有同名事件，payload 字段（`session_id`、`cwd`、`hook_event_name`、`tool_name`、`tool_input` 等）和输出约定（退出码 2 阻断、`hookSpecificOutput.additionalContext`）基本一致。Codex 把 shell 工具报为 `Bash`，`apply_patch` 也匹配 `Edit`、`Write`，所以 Claude 式的 matcher 两边都能用。

| loome 通用事件 | Claude Code | Codex |
| --- | --- | --- |
| `session_start` | SessionStart | SessionStart |
| `pre_tool_use` | PreToolUse | PreToolUse |
| `post_tool_use` | PostToolUse | PostToolUse |
| `user_prompt_submit` | UserPromptSubmit | UserPromptSubmit |
| `stop` | Stop | Stop |
| `session_end` | SessionEnd | SessionEnd |

## 内置 hook

`core/hooks` 里，Codex 登记 `session-rules` 和 `commit-gate`（`pointers.json` 里 hook-host 的 `skip_hooks` 跳过 `rm-guard`、`doc-size`），安装时同样写信任记录。原因：Codex 唯一的硬性强制是提交检查（decisions 2026-11-28）；`apply_patch` 的输入没有 `file_path`，文档体积要另写 patch 解析，提交时的检查已覆盖；删除交给 Codex 自己的审批和沙箱。实测未做：Codex 下 `PreToolUse` 真正拦截一次 `git commit`（本机 Codex 跑不了模型）。

Session rules on Codex: the SessionStart hook injects loome's always-on rules as `additionalContext`. That SessionStart `additionalContext` reaches the Codex session is recorded in [capability-map.md](capability-map.md) ("hook 输出" row, tested). Not verified:
- whether Codex fires SessionStart again after compaction (Claude Code does, with source `compact`). Codex has its own `PostCompact` event, but it is not one of loome's common events and its support for `additionalContext` is untested, so it is not mapped;
- a repo install's `.codex/hooks.json` loads only in a trusted project (doctor warns). Until then, inside that repo neither hook injects, because the user install's hook defers to the repo install.

If the rules are missing on Codex, the agent can still read `core/router.md`, and the optional `AGENTS.md` block can be switched on.

## Codex 缺的或不同的

- hook 需要信任记录才运行（Claude 不需要）；loome 自己写，算法依赖 Codex 内部实现。hook 的 cwd 是会话 cwd，没有项目目录变量。
- config.toml 被 Codex 改写时丢注释和未知键，没有 include。
- MCP 不展开环境变量；HTTP 头的助手看不到 Codex 的环境变量，HTTP 服务没有环境变量退路。
- 密钥不能出现在参数里（两边都一样：中性格式只在 `env`、头里放密钥）。
- `PreToolUse` 不支持 `permissionDecision: "ask"`。
- 放行规则是 Starlark 的 `prefix_rule`（按参数前缀匹配），不是 Claude 的 `Bash(...)` 通配写法。
- 仓库级 `.codex/` 要项目被信任才生效。

## 不在这里

- `env.json`（环境清单盘点）在 `feat/env-export` 分支上，没有并进来。
- 连接器的分层合并和 restore（含 Codex profile 文件、项目信任）由配置分层那边实现；这里只读 `config/connectors.json`，解析器接口见 `install/loome_install/secrets.py`。

## Project trust (restore)

`trust_project()` appends `[projects."<clone>"] trust_level = "trusted"` to `$CODEX_HOME/config.toml` when the clone has no entry, so Codex loads the clone's generated `.codex/config.toml`. An entry the user set to another level is left alone and reported. The result is parsed before it is written.

Migration (`migrate_read`, used by `loome migrate config`): reads `.codex/config.toml` (`mcp_servers`, with `bearer_token_env_var` and `env_http_headers` as secret names; timeouts and other keys are reported as dropped), `.codex/rules/*.rules` (plain `prefix_rule`s; loome's own file is skipped) and `.codex/hooks.json`.
