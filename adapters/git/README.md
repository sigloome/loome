# git

- `hooks/`: git hook scripts. A repo-level install points `core.hooksPath` in the local `.git/config` at `.loome/adapters/git/hooks`.
  - `pre-commit`: runs `loome doctor` and blocks the commit when the installation has problems; then runs `core/hooks/doc_size.py check --staged` and blocks the commit when staged Markdown exceeds the BLOCK budget (no check when there is no `doc-budget.conf`).
  - `pre-push`: runs `core/hooks/pre_push_check.py` before pushes to a main branch; when `delivery.pipeline.stages.merge_check` is `enforce`, runs `delivery.py checks verify` against the pushed commit and blocks on failure (no-op at `off`, `observe`, or `suggest`).
- Used only for repo-level installs (`scopes: ["repo"]` in `pointers.json`). A user-level install does not set a global `core.hooksPath`: it would disable each repository's own hooks (such as husky).
- When the target repository's `.git/hooks/` already holds a non-sample hook, or `core.hooksPath` is already set to another value, the install lists it as a conflict and does not overwrite it.
- `core.hooksPath` is not committed with the repository; after a fresh clone, run the install once more to add it (unmodified files are not rewritten).
