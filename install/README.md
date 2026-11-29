# install

安装生命周期：install、uninstall、doctor、状态根解析。只用 Python 标准库。

放这里：把源码装进安装目录、维护文件账本、写和找宿主指针、检查安装状态的代码；安装时写给用户的初始文件（`templates/`）。

不放这里：具体工具的宿主指针声明（放对应适配器或 `core/formats/` 的 `pointers.json`）；loome 自身的测试（放 `dev/tests/`）。仓库级安装可以假定目标是 git 仓库；其他工具名不出现在这里。

## 安装范围

| 范围 | 安装目录 | 宿主指针写在 | 用途 |
| --- | --- | --- | --- |
| 用户级（默认） | `~/.loome/` | `$HOME` 下：`~/.claude/skills/`、`~/.agents/skills/`、`~/.claude/settings.json`、`~/.claude.json` 的 `mcpServers`（设了 `CLAUDE_CONFIG_DIR` 时 Claude 的这几项都在它下面）；`$CODEX_HOME`（默认 `~/.codex`）下：`hooks.json`、`config.toml`、`rules/loome.rules` | 对所有仓库生效 |
| 仓库级（`--repo`） | `<仓库>/.loome/` | 仓库根下：`.claude/skills/`、`.agents/skills/`、`.claude/settings.json`、`.mcp.json`、`.codex/hooks.json`、`.codex/config.toml`、`.codex/rules/loome.rules`、本机 `core.hooksPath`、`.gitignore` | 固定版本、入库 |

两份同时存在时：在有仓库级安装的仓库里（`<仓库>/.loome/install-ledger.json` 存在），用仓库级安装，记录写进它的 `local/`；其他地方用用户级安装。两份的配置互不合并。宿主会同时看到两级的 skill 软链，doctor 对此给出 WARN。

用户级安装不设全局 git hook：全局 `core.hooksPath` 会让每个仓库自己的 hook 失效。提交前检查只随仓库级安装生效。

## 命令

在 loome 源码仓库里运行（install 和 uninstall 只能从源码运行）：

```bash
python3 install/loome.py install [--user | --repo <仓库根>] [--dry-run] [--skip-conflicts]
python3 install/loome.py uninstall [--user | --repo <仓库根>] [--dry-run] [--skip-conflicts]
```

用安装后的副本检查（不带范围参数时检查当前目录所用的那份安装）：

```bash
python3 ~/.loome/install/loome.py doctor [--user | --repo <仓库根>] [--quiet | --all]
python3 ~/.loome/install/loome.py state-root [--user | --repo <仓库根>]
python3 ~/.loome/install/loome.py status [--user | --repo <仓库根>]
```

`status` is read-only and exits 0 when an install is in use. It prints the install in use, the source commit it came from, the state root, the environment the last restore applied (person extensions and posture), the person layer, the restored clones, the source checkout the install was last run from (recorded in `local/install-source.json`; `install` and `restore` run only from a checkout, so the printed commands name it), a health line from doctor's checks, the git repo around the current directory (restored or not, project config files, git hooks, and retention for a restored clone), and the exact commands to copy. Because it runs without a prompt, it runs nothing a repo brings along: it skips health for a repo install other than the one running it (checking one imports its code) and checks retention only in restored clones. Agents run it instead of exploring the install with shell listings, which ask for permission. loome's core policy allows `status` and `--help`, like `doctor` and `state-root`, plus `delivery.py --help` and `delivery.py data --help`. `doctor` shows a long result as a few problems of each kind with a count (`--all` lists them all; `--quiet`, which hooks use, is always complete) and ends with the repair command. `install --dry-run` is not allowed: it runs only from a source checkout, which no `{loome}` rule names.

| 命令 | 0 | 1 | 2 | 3 |
| --- | --- | --- | --- | --- |
| install / uninstall | 完成 | 有冲突，已阻断，未做任何改动 | 无法运行（`--repo` 不是仓库根、源码不对等） | 用了 `--skip-conflicts`：其余已完成，冲突项原样保留并列出 |
| doctor | 安装完好 | 有问题，逐条列出 | 无法检查（没有账本等） | — |

## 安装做什么

1. 把 `core/`、`profiles/`、`practices/`、`install/`、`adapters/` 复制到安装目录下同名目录。`dev/` 不安装。
2. `install/templates/<相对路径>` 复制到 `<安装目录>/<相对路径>`，登记为用户所有：缺失时创建，之后不改写，卸载时保留。目前只有 `config/loome.json`。
3. 找出磁盘上现有的 loome 指针，全部删掉，再按源码和范围写入应有的一组（见下）。建 `local/`。
4. 写账本 `<安装目录>/install-ledger.json`（仓库级安装随结果入库）。

先做完整的计划，有冲突就整体阻断；没有冲突才动手。

### 文件归属（按 hash，不做三方合并）

账本只记复制进安装目录的文件，路径相对安装目录。

| 磁盘状态 | 结果 |
| --- | --- |
| 不存在 | 写入（账本里有则为恢复） |
| 与新版本相同 | 不动，登记 |
| 与账本记录的 hash 相同（未被改动） | 改写为新版本 |
| 与账本不同（被改动） | 冲突 |
| 账本里没有、内容不同 | 冲突（未登记文件挡路） |
| 已不再发布且未改动 | 删除 |
| 已不再发布但被改动 | 冲突 |

`--skip-conflicts` 时冲突文件保持原样，账本保留旧 hash，doctor 会继续报出。

### 宿主指针（无状态）

指针不进账本。适配器包根目录或 `core/formats/<格式>/` 下的 `pointers.json` 声明指针，可用 `scopes` 限定范围；值里的 `{loome}` 展开为 `~/.loome`（用户级）或 `.loome`（仓库级）。

| 声明 | 磁盘上怎么认出是 loome 的 |
| --- | --- |
| `skill-links`（`dir`） | `dir` 下的软链，目标落在安装目录内 |
| `json-list-item`（`file`、`path`、`value`） | JSON 列表里等于声明值的条目 |
| `json-list-item` 加 `"match": "command"` | 该列表里任何 `command` 字符串指向安装目录内（`~/.loome/…`、`$HOME/.loome/…`、仓库内的 `.loome/…` 或安装目录绝对路径）的条目，用于 hook 这类条目 |
| `git-config`（`key`、`value`，仅仓库级） | 本机 git config 的值等于声明值 |
| `toml-table`（由 `mcp-host` 展开） | TOML 文件里某个表（如 `[mcp_servers.<名>]`），由适配器的 `owns_mcp()` 按启动命令认出；表里别处提到安装目录不算。内容完全没变的表原地不动 |
| `json-member`（由 `mcp-host` 展开，宿主文件是 `.json` 时） | JSON 对象里的一个成员（如 `mcpServers.<名>`），同样由 `owns_mcp()` 认出；文件里其他键不动，改写时保留文件权限，用户级新建的文件为 0600 |
| `managed-file`（`file`、`lines`、可选 `comment`） | 整个文件由 loome 生成，首行是 loome 标记注释 |
| `agents-md`（`file`，可选 `only_if_exists`、`skip_if_contains`、`dir_env`） | 文件里 `<!-- loome -->` 到 `<!-- /loome -->` 的区块。只有所用安装的 `config/loome.json` 设了 `"agents_md": true` 才写；内容不变的区块原地不动。见 [core/formats/agents-md/README.md](../core/formats/agents-md/README.md) |
| 安装自带：`.loome/local/` 忽略规则（仅仓库级） | `.gitignore` 里紧跟在 `# loome` 标记下的 `/.loome/local/` 一行；仓库已有别的规则忽略它时不写 |

几种声明不直接对应一条指针，而是展开成上面的记录：

| 声明 | 由谁声明 | 展开成 |
| --- | --- | --- |
| `hook`（`event`、`command`，可选 `id`、`matcher`、`timeout`） | 任何包 | 每个 `hook-host` 一条 `json-list-item`（按命令路径识别）；`event` 必须是通用事件之一：`session_start`、`pre_tool_use`、`post_tool_use`、`user_prompt_submit`、`stop`、`session_end` |
| `hook-host`（`file`、`path`、`events`、`ref`，可选 `skip_hooks`） | 宿主适配器 | `events` 把通用事件映射到宿主事件名；宿主没有的事件不写；`skip_hooks` 列出的 hook `id` 不登记。`command` 里的 `{loome}` 换成该宿主 shell 里指向安装目录的写法（`ref`） |
| `hook-trust` | 宿主适配器 | 宿主只运行信任过的 hook 时，适配器模块为 loome 自己的每个 hook 写信任记录（`toml-table`），序号按安装后的位置算 |
| `mcp-host`（`file`、`table`、`ref`） | 宿主适配器 | 适配器模块的 `render_mcp()` 把 `config/connectors.json` 里的服务渲染成 `toml-table`（`.json` 文件为 `json-member`），`owns_mcp()` 只按启动命令认领。`file` 可以按范围写成 `{"user": …, "repo": …}` |
| `permissions-host` (`file`, and `path` for a `.json` file) | host adapter | The module's `render_permissions(policy, ctx)` turns the merged permission policy (below) into host rules: for a `.json` file, a `json-list-item` per rule under `path` + `allow`/`ask`/`deny`/…; for any other file, the lines of one `managed-file`. The rules are recognised by the install's record of what it wrote (`permission-rules.json` next to the ledger, so a repo install commits it with the settings file), not by value. A rule the user already has stays the user's, and a rule that drops out of the policy (environment switch, a smaller config) is removed. If the ledger says the install keeps a record (`"permission_record": true`) but the record was deleted, rules matching the current policy are taken back as loome's; a user's identical rule is then claimed too. An install from before the record only had the doctor rule, so on upgrade only that one is taken over. The record changes only when the rendered policy changes, so a repo install's committed copy stays put across clones with the same config. `legacy_values` names rules an older loome wrote before the record existed |

**Permission policy.** Which commands and connector tools run without asking is a host-neutral policy (format and layers in `loome_install/permissions.py`). A command entry is a word prefix (`["git", "status"]` covers it with any arguments), and a tool entry is `[server, tool]`. Each layer adds rules, and the host's own order decides conflicts: deny, then ask, then allow.

| Layer | Where |
| --- | --- |
| loome | `core/permissions.json`: local commands that neither run project code nor discard work are allowed; `git push`, `git reset --hard`, the git commands that discard changes or branches (`checkout --`/`.`/`-f`, `switch -f`/`--discard-changes`, `branch -D`, `worktree remove`) and `rm -rf` ask; force-pushes are denied. An adapter's own `permissions.json` adds rules for its tools (Claude's built-in read tools, the read-only `dws chat` commands). |
| environment (user install only) | `permissions` in the profile the last `loome restore --env` applied (recorded in `local/environment.json`). `local` adds broad rules (interpreters, package managers, linters and test runners, `curl`, `scp`); the other profiles add none. The person's `environments/<env>.json` `permissions` add to the profile's rules (a union; deny still wins) instead of replacing them. |
| install config | `config/permissions.json` of the install. In a repo install this is the project layer, for example read tools of the project's connectors; in the user install it holds the person's additions. |

Claude renders `Bash(<words>:*)` and `mcp__<server>__<tool>`. In a user install it also adds `additionalDirectories` with the install root, so reading loome's own files doesn't prompt. Codex renders ask and deny as `prefix_rule(...)` with prompt and forbidden. A Codex allow rule would run the command outside the sandbox, and inside the sandbox Codex doesn't ask anyway, so only loome's own commands are rendered as allow: its launcher (`python3 <loome>/install/loome.py …`) and its delivery/store CLI with a subcommand (`python3 -B <loome>/core/delivery-workflow/delivery.py <command> …`). Tool rules have no Codex rules-file form and are skipped. loome's own read-only store commands (`data q`, `data get`, `data history`, `intake list`, `intake show`, `config`, `tasks`, `test status`, `test policy`) are in the core policy; its record writes (`data add/update/link/unlink`, `intake add/decide/edit/repro/start/apply-rules`) are in the `local` profile. `data merge`, `data import` and a `--db` before the subcommand are not covered. The rules spell the install as `{loome}` renders it (`~/.loome` for a user install), and the session-start hook tells the agent to write it that way.

Limits and side effects:
- Prefix rules only match the command's leading words. A force flag after the remote (`git push origin main --force`) or written as `--force-with-lease=<ref>` is not caught by a deny rule; that push still asks, through the `git push` rule. In the same way, `git checkout HEAD -- .` runs through the `git checkout` allow rule.
- The `secrets.env` read deny covers Claude's Read tool and simple shell reads. In `local`, where `python3` and `node` are allowed, a script can still read the file without asking.
- Claude checks ask rules before allow rules across all settings files, so loome's ask rules also apply when the user's own settings allow the same command.
- `additionalDirectories` makes the whole user install readable without asking, `local/` (the state root) included. Reading `secrets.env` there stays denied by a `Read(//…/secrets.env)` rule the user install adds.
- A repo install writes the whole policy into the repo's `.claude/settings.json`, which a project usually commits.

其他字段：
- `dir_env`：如 `{"CODEX_HOME": ".codex"}`，用户级安装时，若该环境变量有值，`.codex/` 下的路径改到它下面。值也可以是前缀表，如 Claude 的 `{"CLAUDE_CONFIG_DIR": {".claude": "", ".claude.json": ".claude.json"}}`。
- `ref`：按范围给出宿主命令里指向安装目录的写法（如仓库级的 `$CLAUDE_PROJECT_DIR/.loome`），同时加入“指向安装目录”的识别。
- 包的 `pointers.json` 顶层 `module`：适配器自带的 Python 模块（只用标准库，不 import 其他包），提供 `render_mcp(servers, ctx)`、`owns_mcp(table, ctx)`、`render_permissions(policy, ctx)`、`migrate_read(repo)`（`loome migrate config` 读本宿主的配置）、hook 信任用的 `trust_config`、`trust_entry`、`parse_trust_key`，可选的 `doctor_warnings(ctx, is_ours)`，以及 restore 用的可选 `trust_project(clone, servers, ctx)`（在机器层信任一个 clone）。

`value` 可以是字符串或 JSON 对象，`{loome}` 在其中任何字符串里展开。以后按配置生成的指针（如 `loome repos sync` 的 PreToolUse 钩子）也在“应有的一组”里算出：同一位置上按命令路径认出、但不在应有一组里的条目算过期，安装时删掉，doctor 报出，卸载全部删除。

声明从源码和已安装副本两处读，所以源码里删掉的 skill，其旧软链也能被找到并删除。删掉重写的结果只取决于源码和范围：重复安装、卸载后再装，宿主文件字节不变；JSON 文件统一按 2 空格缩进写出，loome 的条目排在列表末尾。

代价：JSON 条目、git config 按值识别，用户自己写的同值条目会被当成 loome 的，卸载时一并删除。宿主位置已被别的东西占着（同名的非 loome 文件或软链、别的 `core.hooksPath`、`.git/hooks` 里已有的 hook）算冲突，不覆盖。

## 连接器（MCP 服务）与密钥

连接器声明在所用那份安装的 `config/connectors.json`（不存在就没有服务），格式与宿主无关，按 2026-11-28 配置分层的决定，密钥只写名字：

```json
{"servers": {
  "gitlab": {"command": "npx", "args": ["-y", "gitlab-mcp"],
             "env": {"GITLAB_TOKEN": {"secret": "GITLAB_TOKEN"}, "MODE": {"value": "readonly"}}},
  "remote": {"url": "https://…/mcp", "bearer_secret": "REMOTE_TOKEN",
             "headers": {"X-Team": {"secret": "TEAM_ID"}}}
}}
```

- `env`、`headers` 的每一项是 `{"value": …}` 或 `{"secret": 名字}`。名字像密钥（TOKEN、SECRET、PASSWORD、API_KEY、PAT、AUTH、COOKIE 等，`-` 与 `_` 等同）的项写成 `value`，或 `--token x` 这类参数带了字面值，安装报错，什么都不写。`args` 里不能放密钥。
- 值在服务启动时才取：宿主配置调用 `loome.py secret-exec [名字 …] [--env 变量=名字 …] -- 命令 …`（只给这个服务它自己的密钥，再 exec），或 `loome.py secret-headers [--bearer 名字] [--header 头=名字 …]`（输出 JSON 头）。
- 解析器按 `config/loome.json` 的 `secrets.resolvers` 依次尝试，默认 `["dotenv", "env"]`：`dotenv` 读 0600 的 `~/.loome/secrets.env`（权限更宽时拒绝），`{"dotenv": 路径}` 换文件，`env` 读进程环境（退路），`{"command": [argv…]}` 运行 `argv + [名字]` 取值，用来接 Keychain、1Password 等。值不写盘、不打印；取不到时只报名字。
- 项目、个人、环境三层合并成这份文件是 restore 的事，install 不做（见下面的 restore）。各宿主怎么接见对应适配器的 README。

## Restore, fingerprint, retention (English)

These run from a loome source checkout (restore) or any install (the rest). Design: docs/decisions.md "2026-11-28 (config layers)" and "2026-11-28 (restore, Claude MCP rendering and fingerprint)".

```bash
python3 install/loome.py restore --env local|cloud|bot|colleague [--person DIR] [--repo CLONE ...] [--stub-connectors DIR]
python3 ~/.loome/install/loome.py fingerprint [--repo CLONE ...]
python3 ~/.loome/install/loome.py retention apply|check --repo CLONE
```

**restore** rebuilds the environment of the current `HOME` (and `CODEX_HOME`, `CLAUDE_CONFIG_DIR`) from its layers. It checks every input before writing; then:

1. **Person layer.** `--person DIR` (a checkout of the private env repo) is copied to `~/.loome/user/`; it may hold `connectors.json`, `skills/<name>/SKILL.md`, `environments/<env>.json`, the user's extensions (`extensions.json`, `hooks/`, `rules/`; see "User extensions" below), a README and git files, and no symlinks. Without `--person`, an existing `~/.loome/user/` is used. Restore records what it landed (`local/person-landed.json`); if the landed copy was changed by hand since, it refuses and names the files, so they reach the env repo first. It also records the environment it applied and the env repo path in `local/environment.json`.
2. **User level.** The person's connectors, filtered by the environment, are written to `~/.loome/config/connectors.json` with `"generated_by": "loome restore"` (a hand-written file there is refused, never overwritten). A user install then renders them (`~/.claude.json`, `$CODEX_HOME/config.toml`) and links the user's skills (`~/.loome/user/skills/*`) next to loome's.
3. **Each clone.** Its committed `.loome/config/connectors.json` is the project layer; a person connector with the same name replaces the project's. The result is rendered into the clone's `.mcp.json` and `.codex/config.toml` with the user install's launcher, under the same ownership rules as install (anything else in the way, or a host file git tracks, is a conflict, and that clone is left as it was). The project's permission rules (`.loome/config/permissions.json`) are rendered too, into clone-local files: each `permissions-host` spec's `clone_file` (Claude: `.claude/settings.local.json`) or its usual file (Codex: `.codex/rules/loome.rules`). A clone may be a repo the user doesn't control, and only an environment profile may loosen the posture, so only the project's ask and deny rules and its allows for tools of the connectors restore rendered for that clone go in. Its command allows are listed as NOTE lines and not applied. Ownership is recorded in the clone's own git directory (`<git dir>/loome/permission-rules.json`, never committed, moves with the clone), so a user's own rule in the same file stays theirs and a rule the project drops is removed on the next restore. Loome never writes, edits or deletes a file git tracks there. loome's own policy and the environment's are already in the user install. When connectors were rendered, each adapter's `trust_project()` then trusts the clone (Claude: `hasTrustDialogAccepted` and `enabledMcpjsonServers` in `~/.claude.json`; Codex: `[projects."<clone>"] trust_level = "trusted"`; an entry the user set is left alone). Retention pointers are applied (see below). A clone with its own repo install is installed with `install --repo`, as committed.
4. **Secrets.** The names the rendered connectors need are looked up through the configured resolvers; missing ones are listed by name.

Environment profiles live in `core/environments/<env>.json` (`connectors.project`, `connectors.person`, `enabled`, `extensions.person`, `permissions`, `posture`; see core/environments/README.md). The person's `environments/<env>.json` replaces whole keys, except `permissions` (added to the profile's rules) and `posture` (key by key). Outside `local` it may only tighten: allow rules, turning connectors or extensions back on, or widening `enabled` there are refused (exit 2). A value the user already has in a host file (for example their own `defaultMode` after `migrate user`) stays theirs and is not a conflict. This is where the user's own permission mode is stored, bypass included: `"posture": {"permission_mode": "bypass"}` in the env repo's `environments/local.json`. Only `local` may loosen the posture; a looser value for another environment is refused (exit 2). The user install renders the posture of the environment the last restore applied through each adapter's `posture-host`: Claude gets `permissions.defaultMode` (plus `skipDangerousModePermissionPrompt` for bypass) and `sandbox.enabled` in `~/.claude/settings.json`, recorded in `posture-values.json` so a value the user set is never taken (it is a conflict); Codex gets a generated `$CODEX_HOME/<env>.config.toml` (`approval_policy`, `sandbox_mode`, `[sandbox_workspace_write] network_access`), chosen with `codex -p <env>`. The `local` profile is the default on the owner's machine: while `local` is restored, its values, plus loome's `<state root>/data` as a sandbox writable root, are also written as single keys into `$CODEX_HOME/config.toml` (recorded in `posture-values.json`; the user's own value is never overwritten). A restore of another environment, or uninstall, removes them. With `"extensions": {"person": "owner"}` (the `bot` profile) the person's skills are rendered for no run; restore lists them in `local/owner-run.json` for the deployment to add to the runs the owner triggers. `--stub-connectors DIR` renders every connector loome manages as the recording stub (`stub-mcp`) and adds one per `DIR/<name>.json` fixture at user level, so no secret is needed (servers the user added to host files by hand are not replaced); calls go to `<state root>/stub-calls.jsonl`. It refuses clones with a repo install. Benchmark fixtures: `dev/bench/stubs/`.

| Exit | Meaning |
| --- | --- |
| 0 | done |
| 1 | something was blocked (conflicts listed); the rest is done |
| 2 | cannot run (bad input); nothing changed |
| 3 | done, but secrets are missing (named) |

**fingerprint** prints one JSON document: the source commit of the user install (the last commit touching an installed group, so commits that only change `dev/` or `docs/` don't change it; `dirty` is set when installed groups had uncommitted changes), the install's managed files, config and person layer, and for every host file both `loome_sha256` (only loome's entries, with machine paths replaced by placeholders such as `{loome}` and `~`) and `sha256` (the whole file, which hosts rewrite). Per clone it adds HEAD, the project config, the retention modes, the rendered connectors and each host's trust state for the clone (`trust_record()` in the adapters). `digest` covers everything except whole-file hashes and paths, so the same inputs give the same digest in any fake HOME.

Restored clones are listed in `~/.loome/local/restored-clones.json`. `uninstall --user` (from source) first takes loome's connectors and retention pointers out of them, because their required clean filter runs the user install; it stops if a clone has a conflict. Project trust records stay: they are the machine layer, and the user may have trusted the clone anyway.

**retention** applies or checks the clone-local retention pointers (moved from the `dev/research/config_layers` prototype): `.git/info/exclude` and `info/attributes` sections, the required `filter.loome` clean filter (`loome.py retention-clean`), and in repos with a committed `.loome/config/` a marked `.gitignore` block. Modes come from `retention` in the project's `.loome/config/loome.json`. Repos without a committed `.loome/config/` get `strip` only, and their tracked files are never edited. Modes come from the project, then lower-only overrides (they can never raise retention): `retention` in the person's environment profile (`environments/<env>.json`), then `retention` in the machine layer (`~/.loome/config/loome.json`); where both set a kind, the lower mode wins, and a kind or mode retention does not allow is refused. Restore and `retention apply` also merge a `loome retention check --staged --repo .` line (it fails only on what would go into the commit, so an item committed earlier never stalls later commits) marked ` # loome` into the repo's own tracked pre-commit hook of a husky repo (found through `core.hooksPath`), before its first top-level `exec`/`exit`; the clean filter strips it from every commit, so it exists only in the working tree. lefthook (`lefthook.yml`/`.yaml`) and the pre-commit framework (`.pre-commit-config.yaml`) are detected but not edited, since that needs a YAML-aware edit; restore and `apply` print a NOTE naming the file and the line to add by hand (never commit it). `loome doctor` run inside a restored clone (or a repo with its own install that restore has applied retention to) runs `retention check` for it and reports each item as PROBLEM (exit 1); the agent-side commit gate blocks a `git commit` that would take a staged file whose mode is strip or ignore.

**stub-mcp** (`--name`, `--log`, optional `--fixture`) is a stdio MCP server that offers the fixture's tools, answers with their canned results and records every call.

## Migrating a repo's host config (English)

`loome migrate config --from REPO [--to REPO] [--dry-run] [--json]` reads a repository's existing host config and writes the project layer into `<to>/.loome/config/`. `--to` defaults to `--from`. Each host adapter's `migrate_read(repo)` reads its own files: Claude Code reads `.claude/settings.json`, `.claude/settings.local.json` and `.mcp.json`; Codex reads `.codex/config.toml`, `.codex/rules/*.rules` and `.codex/hooks.json`. `loome_install/migrate.py` sorts what they find:

| Layer | What | Where it goes |
| --- | --- | --- |
| project | command prefixes and rules for tools of connectors the repo declares; the connectors; the doc budget a hook names; the repo's own `AGENTS.md` (or `CLAUDE.md`) when the target repo has neither | `permissions.json`, `connectors.json`, `doc-budget.conf`, `rules.md`, written |
| covered | rules already in loome's own policy, or in the `local` environment profile (broad rules belong there) | not written |
| person | rules from `settings.local.json`, host aliases (`ssh`, `scp` …), tools of connectors the repo doesn't declare, a Claude `permissions.defaultMode` (it belongs in the env repo's `environments/local.json` `posture`; see `migrate user`) | reported, for the user's env repo |
| machine | absolute home paths, account-specific connector ids, trust and approval settings, `PATH` | reported only |
| dropped | other tool rules (`Read(…)`, `WebFetch(…)`), wildcards or shell syntax inside a command, whole-server rules, host-only server keys, hooks (loome has its own) | reported with the reason |

Secrets: a value is never written. Env keys and flags that look like secrets become `{"secret": NAME}` (a secret flag in `args`, such as `--figma-api-key=…`, moves to env `FIGMA_API_KEY`). A bearer header becomes `bearer_secret`, and every other header value except protocol headers (`Accept`, `Content-Type`, `User-Agent` …) is kept as a secret. Hooks are reported by executable and a hash, never with their arguments. The report lists the names to place in `~/.loome/secrets.env` or a store. A secret flag without the server's name in it gets one (`--token` in server `gitlab` becomes `GITLAB_TOKEN`), and two different credentials never share a name. A credential-looking argument with no flag name refuses the migration (exit 3). A permission rule or hook that holds a credential (a token, `NAME=value` with a secret name, a URL with `user:pass@`) is dropped. Report text is redacted. As a backstop, the migration is refused if any secret value read from the source appears in a written file or in the report; this catches what the classification missed, but it is not a guarantee on its own. Other exit codes: 1, a file in the way was not written by migrate (`"generated_by": "loome migrate"`, or the budget's first-line marker); 2, bad input. Same input gives the same bytes, so a second run reports `unchanged`; a generated file the source no longer produces is removed. An exact Claude allow rule (no `*`) is dropped rather than widened, because a loome prefix would also allow any arguments after it; exact ask and deny rules become prefixes, which is stricter. Ask and deny rules that don't reach the project are listed again under a WARNING heading (`posture_loss` in `--json`), because the project is looser without them. Malformed host files exit 2. The same server read from two hosts is written once.

Project rules: the hosts read a repo's `AGENTS.md` / `CLAUDE.md` themselves, so when the target repo has one it stays as it is and nothing is written (AGENTS.md is never edited). When the target has neither (the old harness file was removed), the source's file is copied to `rules.md` with a first-line marker (remove it to keep your own edits; migrate then leaves the file alone), its relative links rewritten for `.loome/config/`; links to paths the target doesn't have become plain text and are listed in the report. loome's session-start hook puts `rules.md` into every session in that repo (see core/hooks/README.md). Credential-looking text is redacted, and the secret backstop covers the file.

After migrating, remove the migrated servers from the host files (the report says which): loome renders them itself on `install --repo` or `restore`, and treats existing entries as conflicts.

### Capturing the user-level host settings

`loome migrate user --to DIR [--dry-run] [--json]` reads the current user's own host settings and writes them into DIR, a checkout of the env repo (the person layer, which `loome restore --person DIR` lands at `~/.loome/user/`), so the environment can be recovered on another machine. `--from` is not used. The adapters read their own user-level files (`migrate_read_user(ctx)`, honouring `$HOME`, `$CLAUDE_CONFIG_DIR` and `$CODEX_HOME`): Claude Code reads `~/.claude/settings.json` and the user-level `mcpServers` of `~/.claude.json`; Codex reads `$CODEX_HOME/config.toml` and `$CODEX_HOME/rules/*.rules`. Classification, redaction and the secret backstop are those of `migrate config`; entries loome rendered itself (`owns_mcp`, its own rules) are skipped. It writes only:

| File in DIR | Content |
| --- | --- |
| `connectors.json` | the user-level MCP servers in the neutral format; secret values become `{"secret": NAME}` (names only) |
| `environments/local.json` | `posture` and `permissions` for the `local` environment |

`posture` is `{"permission_mode": "ask" | "accept-edits" | "bypass", "sandbox": bool, "network": bool}`, each key optional (absent: the host's default). The mapping: Claude `defaultMode` `default`, `acceptEdits`, `bypassPermissions` give `ask`, `accept-edits`, `bypass` (`plan` and `dontAsk` are reported as dropped); `sandbox.enabled` gives `sandbox`; Codex `approval_policy` `never` gives `bypass`, `on-request` gives `ask` (`untrusted` and `on-failure` are stricter than any posture value and are reported as dropped); `sandbox_mode` `danger-full-access` gives `sandbox: false`, `workspace-write` gives `true` (`read-only` is reported as dropped); `[sandbox_workspace_write] network_access` gives `network`. When both hosts set a key, the stricter value is kept and the report notes the difference. The permission mode is stored whatever it is, bypass included. `permissions` holds the user's allow, ask and deny rules that have a loome form, minus what loome's own policy and the `local` profile already cover; restore adds them to the profile's own rules. Trust, home paths, account ids, `skipDangerousModePermissionPrompt` and hooks are reported, not written.

A file is written only when absent or marked `"generated_by": "loome migrate"`; a hand-written one is a conflict (exit 1) and is left as it is. Same input gives the same bytes, `--dry-run` writes nothing, and the exit codes are those of `migrate config`. Afterwards remove the migrated servers from the host files and commit DIR.

## User extensions

Any user can add their own skills, hooks, rules, connectors and git-hosted add-ons. They are stored in their env repo (the person layer), rendered only into user-level host files, and travel with that repo. Colleagues restore their own env repo and never get them. Decisions: docs/decisions.md "2026-11-28 (user extensions …)". Code: `loome_install/extensions.py` (reading, rendering, checks) and `loome_install/ext_cli.py` (the `ext` command). The agent-facing how-to is the skill `managing-user-extensions`.

```bash
python3 install/loome.py ext add skill|hook|rule|connector|external NAME [...] [--person DIR] [--env ENV]
python3 install/loome.py ext enable|disable|remove NAME
python3 ~/.loome/install/loome.py ext list [--json]
python3 ~/.loome/install/loome.py ext check [--repo CLONE]
```

Mutating commands edit the env repo (`--person`, or the one the last restore used), then run a restore of the last environment (default `local`) without clones, so the exit codes are restore's. Committing the env repo is left to the user or agent. `remove` moves files to `<state root>/ext-removed/<time>/`.

**Manifest** `extensions.json` at the env repo root (optional; skills, rules and connectors without an entry load with the defaults):

```json
{"extensions": {
  "bob-notes":  {"kind": "skill", "version": "1.2", "hosts": ["codex"]},
  "bob-guard":  {"kind": "hook", "event": "pre_tool_use", "matcher": "Bash", "run": "guard.py",
                 "requires": {"commands": ["jq"]}},
  "bob-hi":     {"kind": "rule", "enabled": false},
  "bob-mcp":    {"kind": "connector", "requires": {"secrets": ["BOB_TOKEN"]}},
  "team-skill": {"kind": "external", "of": "skill",
                 "source": {"git": "https://example.com/team.git", "ref": "<commit>", "path": "skills/team-skill"}}
}}
```

| Kind | Content in the env repo | Rendered as |
| --- | --- | --- |
| `skill` | `skills/<name>/SKILL.md` (frontmatter `name` = `<name>`) | skill links, like loome's; `hosts` picks the link dirs (an adapter declares `uses-format` for a shared format such as `.agents/skills`) |
| `hook` | `hooks/<name>/<run>` (`.py` runs with python3, `.sh` with sh, else executed) | a `hook` on a common event for every host in `hosts`, command `loome.py ext-hook <name>`; trusted like loome's own hooks (Codex trust records included) |
| `rule` | `rules/<name>.md` | appended to the session-rules hook's context as "Personal rules" (at most 4000 characters in all; longer ones are named by path) |
| `connector` | `servers.<name>` in `connectors.json` (secrets by name) | user-level connectors, as before |
| `external` | nothing: only the manifest entry (`git`, `ref` commit, optional `path`, `of`) | once the agent has cloned it into `~/.loome/local/external/<name>/` at `ref`, linked like a skill (`of: skill`) or read like a rule (`of: rule`); until then doctor and `ext check` print the clone command |

Rules:

- Names are lower-case and unique: they may not be a loome skill name or hook id (`ext add` and restore refuse). There is no namespacing, since hosts match skill links by name.
- `hosts` applies to skills and hooks; connectors and rules go to every host.
- Manifest values that reach a shell are checked: `run` is a plain file name, an external's `git` has no spaces or shell characters and its `path` stays inside the checkout; the printed clone command is quoted.
- `enabled: false` removes the pointers (the content stays). An environment profile with `extensions.person: false` (the `bot` profile) renders none of them.
- `ext-hook` runs the script with the host's stdin, in its own directory, with `LOOME_EXT_STATE=<state root>/ext/<name>/` for state. It does nothing (exit 0) when the hook is disabled, gone, or denied by the project.
- A project denies extensions in `.loome/config/loome.json`: `{"user_extensions": {"deny": ["<name>", "kind:hook"]}}`. Hooks and rules honour it at run time; skills and connectors are loaded by the hosts globally, so doctor warns about them in that project.
- doctor (user install) adds: name clashes with loome (problem), missing content (problem), externals not recovered or off their `ref`, missing `requires.commands`, project denies, and project skills with the same name (warnings, for the repo at the current directory).

## 状态根

`LOOME_STATE_ROOT` > 所用安装的 `config/loome.json` 中的 `state_root` > 所用安装的 `local/`。相对路径按该安装的宿主根解析（仓库根或 `$HOME`）。状态根在仓库内时，doctor 检查它是否被忽略。

## doctor 检查什么

- 账本中的受管文件：缺失、hash 不符（被改动）。
- 安装目录下未登记的文件（`local/`、`config/`、`user/`、`secrets.env`、账本本身除外）。
- 指针：按已安装副本重新算出应有的一组，与磁盘上找到的比较，报缺失、过期（应删未删）、悬空软链。
- 仓库级：`.loome/local/` 及仓库内状态根是否被 git 忽略。
- 用户所有的文件缺失、两级安装同时存在，只给 WARN，不影响退出码。
- 适配器模块的 `doctor_warnings()` 给出的提醒（如宿主还没信任的 hook），只给 WARN。
- User extensions (user install): see "User extensions" above.

## 卸载

删除未改动的受管文件和找到的全部指针；被改动的文件按冲突处理。`config/`、`local/` 保留；仓库级安装的 `local/` 仍存在时，`.gitignore` 里对它的忽略规则也保留。没有剩余受管文件时删除账本。

## 测试

`dev/tests/` 的测试为每个用例建临时的假 `HOME` 和临时 git 仓库，不碰真实的家目录。
