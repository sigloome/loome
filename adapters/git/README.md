# git

- `hooks/`：git hook 脚本。仓库级安装时把本机 `.git/config` 的 `core.hooksPath` 指向 `.loome/adapters/git/hooks`。
  - `pre-commit`：运行 `loome doctor`，安装有问题时阻止提交；再运行 `core/hooks/doc_size.py check --staged`，暂存的 Markdown 超过 BLOCK 预算时阻止提交（没有 `doc-budget.conf` 时不检查）。
- 只用于仓库级安装（`pointers.json` 里 `scopes: ["repo"]`）。用户级安装不设全局 `core.hooksPath`：它会让每个仓库自己的 hook（如 husky）失效。
- 目标仓库的 `.git/hooks/` 里已有非 sample 的 hook，或 `core.hooksPath` 已被设为别的值时，安装把它列为冲突，不覆盖。
- `core.hooksPath` 不随仓库提交；新 clone 后重新运行一次安装即可补上（未改动的文件不会被改写）。
