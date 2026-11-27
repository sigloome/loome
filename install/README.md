# install

安装生命周期：install、uninstall、doctor、状态根解析。只用 Python 标准库。

放这里：把源码装进目标仓库、维护安装账本、检查安装状态的代码；安装时写给用户的初始文件（`templates/`）。

不放这里：具体工具的宿主指针声明（放对应适配器或 `core/formats/` 的 `pointers.json`）；loome 自身的测试（放 `dev/tests/`）。`install/` 可以假定目标是 git 仓库（安装方式就是复制进仓库并提交），其他工具名不出现在这里。

## 命令

在 loome 源码仓库里安装或升级：

```bash
python3 install/loome.py install --target <仓库根目录> [--dry-run] [--skip-conflicts]
```

在目标仓库里检查：

```bash
python3 .loome/install/loome.py doctor [--quiet]
```

其他：`uninstall --target <仓库根目录>`（从源码仓库运行）、`state-root`（打印解析出的状态根及来源）。

| 命令 | 0 | 1 | 2 | 3 |
| --- | --- | --- | --- | --- |
| install / uninstall | 完成 | 有冲突，已阻断，未做任何改动 | 无法运行（不是 git 仓库、源码不对等） | 用了 `--skip-conflicts`：其余已完成，冲突项原样保留并列出 |
| doctor | 安装完好 | 有问题，逐条列出 | 无法检查（没有账本等） | — |

## 安装做什么

1. 把 `core/`、`profiles/`、`practices/`、`install/`、`adapters/` 复制到 `<目标>/.loome/` 下同名目录。`dev/` 不安装。
2. `install/templates/<相对路径>` 复制到 `.loome/<相对路径>`，登记为用户所有：缺失时创建，之后不改写，卸载时保留。目前只有 `.loome/config/loome.json`。
3. 写宿主指针（见下），确保 `.loome/local/` 被 git 忽略（未被忽略时在根 `.gitignore` 末尾追加 `/.loome/local/`），建 `.loome/local/`。
4. 写安装账本 `.loome/install-ledger.json`，随安装结果入库。

### 文件归属（按 hash，不做三方合并）

| 磁盘状态 | 结果 |
| --- | --- |
| 不存在 | 写入（账本里有则为恢复） |
| 与新版本相同 | 不动，登记 |
| 与账本记录的 hash 相同（未被改动） | 改写为新版本 |
| 与账本不同（被改动） | 冲突 |
| 账本里没有、内容不同 | 冲突（未登记文件挡路） |
| 已不再发布且未改动 | 删除 |
| 已不再发布但被改动 | 冲突 |

有冲突时默认整体阻断；`--skip-conflicts` 时冲突文件保持原样，账本保留旧 hash，doctor 会继续报出。

### 指针

适配器包根目录或 `core/formats/<格式>/` 下的 `pointers.json` 声明指针，`install/` 实现通用的几类：

| 声明 | 账本记录 | 说明 |
| --- | --- | --- |
| `skill-links`（`dir`） | `symlink` | 为每个 `*/skills/<name>/SKILL.md` 在 `dir/<name>` 建相对软链；skill 名必须唯一 |
| `json-list-item`（`file`、`path`、`value`） | `json-list-item` | 保证 JSON 文件中某个列表含有该值；文件会以 2 空格缩进重写 |
| `git-config`（`key`、`value`） | `git-config` | 写本机 `.git/config`；`core.hooksPath` 在 `.git/hooks` 有非 sample hook 时算冲突 |
| （安装自带） | `gitignore-line` | `.loome/local/` 的忽略规则 |

每条记录带 `written`：为 true 表示由 loome 写入，卸载时只撤销这类记录；安装前就已满足的记录为 false，卸载不动。已有但内容不同的宿主位置（指向别处的软链、别的 `core.hooksPath` 值）算冲突，不覆盖。

## 状态根

`LOOME_STATE_ROOT` > `.loome/config/loome.json` 的 `state_root` > `.loome/local/`。相对路径按仓库根解析。安装只创建 `.loome/local/`，不创建 `~/.loome`。状态根在仓库内时，doctor 检查它是否被忽略。

## doctor 检查什么

- 账本中的受管文件：缺失、hash 不符（被改动）。
- `.loome/` 下未登记的文件（`local/`、`config/`、账本本身除外）。
- 每条指针是否仍然到位（软链指向、JSON 条目、git config、忽略规则）。
- `.loome/local/` 及仓库内状态根是否被 git 忽略。
- 用户所有的文件缺失只给 WARN，不影响退出码。

## 卸载

按账本撤销：删除未改动的受管文件和 loome 写入的指针；被改动的文件按冲突处理。`.loome/config/`、`.loome/local/` 保留；`.loome/local/` 仍存在时，`.gitignore` 里对它的忽略规则也保留。没有剩余受管项时删除账本。
