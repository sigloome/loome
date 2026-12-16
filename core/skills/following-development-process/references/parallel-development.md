# Parallel development across multiple worktrees

Updated 2026-11-23. Applies when a large requirement is split by feature and several Agents develop in parallel in different worktrees of the same repository, then merge back into one integration worktree. Across repositories, each repository follows this document on its own, and the repositories coordinate per the project's multi-repo coordination convention. Where a business repository prescribes worktree location or build method, that repository's rules prevail. For `<loome>`, `<state-root>` and `paths.*`, see the SKILL.md of this skill.

## Sources

| Source (read 2026-11-17) | What was adopted |
|---|---|
| [Claude Code Agent teams](https://code.claude.com/docs/en/agent-teams), [Addy Osmani: The Code Agent Orchestra](https://addyosmani.com/blog/code-agent-orchestra/) | Each Agent owns non-overlapping files; tasks are self-contained and state the deliverable |
| [Termdock: git worktree conflicts](https://termdock.com/en/blog/git-worktree-conflicts-ai-agents) | A hotspot file belongs to one Agent only; the rest only add files |
| [Cursor: Scaling agents](https://cursor.com/blog/scaling-agents), [Anthropic: Building a C compiler](https://www.anthropic.com/engineering/building-c-compiler) | Conflicts are resolved by the Agent that owns the branch; a dedicated integrator becomes a bottleneck |
| [Martin Fowler: Branching patterns](https://martinfowler.com/articles/branching-patterns.html), [GitHub merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue) | Semantic conflicts without text conflicts can only be found by post-merge tests; merge and verify one at a time |
| [git merge-tree](https://git-scm.com/docs/git-merge-tree), [Pro Git: Rerere](https://git-scm.com/book/en/v2/Git-Tools-Rerere) | Pre-check conflicts before merging; reuse conflict resolutions |
| [Cognition: Multi-Agents: What's Actually Working](https://cognition.com/blog/multi-agents-working), [OpenAI Codex Subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents) | Be careful with parallel writes |
| Local additions | Admission conditions, per-child-branch review before commit plus whole review after integration, parallel count 0 or 2–10 (public material mostly says 3–5; widened by complexity), vertical split by feature and sub-task granularity, child branch naming, manual worktree creation, tiered conflict handling, merge uncommitted then test, child-worktree integration occupying runtime slots, cleanup against the integration branch; based on local measurements and business-repository constraints |

## When to go parallel

Under the `parallelism` setting `off` (`<loome>/core/rules/delegation.md`, "Parallelism setting"), do not go parallel; under `conservative`, only when the sub-tasks are large. Otherwise go parallel only when all of the following hold; otherwise work serially in one worktree (`subagent-driven-development` may be used):

- The requirement scope and plan are confirmed, and the interface contract can be written down first.
- It can be split into at least two sub-tasks whose writable-file lists do not overlap.
- The target repository has locally runnable tests or build checks that can reveal semantic conflicts.

The parallel count is set by complexity: 0 (do not split; finish in one worktree), or 2 to 10 child worktrees writing at the same time (total across one requirement). The more there are, the more detailed the contracts and file lists must be; when the split is unclear, reduce the count rather than rely on the merge stage to fix it.

## Splitting

- Cut vertically by feature: one sub-task contains that feature's page, interface wrapper and tests; do not cut horizontally by layer.
- Shared parts (contracts, common components, hotspot files) are step 0, done first by the main Agent, reviewed under the project review rules, and committed to the integration branch; child branches are cut after it. Contracts include interfaces, types, mocks and table structures.
- Group the rest by feature, check writable-file lists pairwise, and merge or order the overlapping ones; a task that depends on another's implementation (not only its contract) is ordered after that one is merged.
- Each sub-task is about half a day to two days of work and can be accepted by this worktree's tests alone.
- A hotspot file belongs to one owner only: route and page registration, global config, type aggregation, tokens, `package.json` and lock files, spec aggregation files; assign one sub-task or the main Agent as owner; other sub-tasks only add files, and report to the owner what they need changed in a hotspot. Dependency changes also belong to this owner.

The main Agent writes a task card per sub-task in the requirement record: goal, deliverables, acceptance criteria, writable-file list, dependent sub-tasks, contract location. A frontend task card also links the matching node of the tech-design doc's UI chapter, with acceptance written "compare against <UI chapter node>" (see the tech-design doc convention of the `development-workflow` skill; template in `references/frontend-task-card.md` of the `development-workflow` skill).

## Creating worktrees

- The integration branch keeps `feat/<requirement-id>-<topic>`, and its worktree is the integration worktree. Child branches are named `feat/<requirement-id>-<topic>--<sub-task>`, cut from the integration branch's current commit; `feat/<requirement-id>-<topic>/<sub-task>` cannot be used, since Git does not allow it to coexist with the integration branch.
- Create manually with `git worktree add -b <child-branch> <path> <integration-branch>`, with the path obeying the business repository's rules. Do not use a subagent's `isolation: worktree`: it branches from `origin/HEAD` by default, cannot name the integration branch, and creates inside the project by default.
- The requirement record registers each child worktree's path, branch, baseline commit and the sub-task it owns.
- Each child branch (or a group of child branches in the same direction) creates its own `gate-evidence.json` in the matching directory of the requirement record, with `branches` listing only its own branches; the integration branch's evidence file sits at the root of the requirement record and is maintained by the main Agent. A branch belongs to exactly one evidence file; each direction advances stages on its own evidence without blocking the others; do not develop directly on the integration branch. See `references/stages.md` of the `development-workflow` skill.
- Each child worktree installs dependencies separately; do not symlink `node_modules`; copy needed ignored local config (such as a mini-program's `project.private.config.json`) over and do not commit it. For repositories with submodules, initialise submodules in the new worktree as the repository requires.
- Enable `git config rerere.enabled true` and `rerere.autoUpdate true`. This is repository-level config; it affects all that repository's worktrees (including other requirements') and the cache is shared too.

## Sub-task implementation

- Within the executing session a sub-task goes to a background subagent by default, with the delegation brief stating the worktree's absolute path and the task card; when one line needs separate watching, return it to the main conversation, which may dispatch another session. Every review below is started by the main Agent, or by an independent session the main Agent confirms, and the conclusion goes back to the main Agent. For delegation requirements see `<loome>/core/rules/delegation.md`.
- A child Agent writes only in its own worktree and changes only the files on the task card; when it needs to go beyond the list, it stops and reports to the main Agent.
- When a child worktree needs to start services, integrate or verify on a real device, take a runtime slot per the project's parallel-runtime and resource-allocation convention, start only the services this sub-task changed and use the shared development environment for the rest; scarce resources such as real devices are used by lease. Dev servers start on the ports the project declares, after the port preflight, and leases go through `delivery.py lease` (`core/delivery-workflow/docs/ports.md`). The combined behaviour of several sub-tasks is verified in the integration worktree.
- Delivery order:
  1. After this worktree's tests pass, do not commit yet; report to the main Agent.
  2. The main Agent dispatches an independent Agent under the project review rules to review this child worktree's changes; the child Agent edits per the comments, and commits only after must-fix items are cleared. A child Agent does not commit before review.
  3. Use `git merge --no-commit <integration-branch>` to merge the latest integration branch into the child branch, resolve conflicts in its own worktree and run tests. If only mechanical conflict resolutions were made (only choosing between or concatenating the two sides' content, no logic changed), commit directly and report completion (when the integration branch has no new commits, no merge is needed; report completion directly); if code beyond the conflicts was changed, or a conflict involving business intent was resolved, use the staging and diff method from the last item of step 4 below to extract only one's own changes, go back to step 2 for review, and commit afterwards.
- The requirement record is written per sub-task in separate files; only the main Agent edits the summary.

## Merging back into the integration worktree

The main Agent merges in dependency order, one at a time, in the integration worktree. Before each merge confirm the integration worktree's `git status --porcelain` is empty.

1. Pre-check: `git merge-tree --write-tree --name-only <integration-branch> <child-branch>`; it does not touch the working tree and lists the files that would conflict.
2. Merge: `git merge --no-ff --no-commit <child-branch>`; no rebase, no squash, keeping the child branch's commits so that whether it has been merged can be checked.
3. Conflicts: mechanical conflicts (list appends, import order, etc.; only choosing or concatenating both sides' content) the main Agent resolves directly; those involving business intent or uncertain ones abandon this merge (see step 4) and go back to the child Agent, who repeats delivery-order steps 1–3. Do not use `merge=union` on structured files such as JSON; it produces invalid content.
4. Before committing the merge, run the build and all tests in the integration worktree; once they pass, `git add` the resolved conflict files and confirm `git diff --name-only --diff-filter=U` is empty, check the output of `git clean -n` to confirm only test artefacts are listed, then `git clean -fd` (without `-x`) to remove them, then `git commit`. On failure take the first matching owner in this order:
   - Unrelated to this merge (the integration branch itself already fails, environment problem): abandon this merge, fix the integration branch first, then merge.
   - In the step-0 contract or in a hotspot file the main Agent owns: abandon this merge; the main Agent changes it on the integration branch, reviews it as in step 0 and commits, then merges again.
   - Only within a single sub-task's scope, or involving business intent: abandon this merge and send it back to the matching child Agent to repeat the delivery order; when it spans sub-tasks and involves business intent, the main Agent decides which side changes.
   - Spanning sub-tasks, each correct but wrong together, and the fix does not involve business intent (such as glue code): keep the merge state, clear the test artefacts as above, and after confirming `git diff --name-only --diff-filter=U` is empty run `git add -A`; the main Agent fixes it in place; files added by the fix and by changes made on review comments are each `git add -N` before the next `git clean`, then `git diff` extracts the fix portion and an independent review is dispatched; once cleared, rerun tests, clear the test artefacts, `git add -A`, and commit together with the merge, and record it in the requirement record.

   To abandon this merge, use `git reset --hard HEAD` (the tree was confirmed clean before merging; `git merge --abort` is refused because of unstaged changes and may leave unstaged changes even on success), then confirm with `git clean -n` and run `git clean -fd`, and confirm `git status --porcelain` is empty.
5. Whole review: after everything is merged, per the project review rules first `git fetch`, then run one more independent review of `git diff origin/<target-main>...<integration-branch>` (the integration branch's overall changes against the merge base), focusing on consistency between sub-tasks and duplicate implementations; child worktrees may already be cleaned up by then, so changes are made by the main Agent in the integration worktree, and larger changes rebuild a child worktree. After fixing, re-check per the review rules, and once must-fix items are cleared go back to "release to the test environment" in the [standard development chain](development-process.md#standard-development-chain).

## Cleanup

After a child branch is merged into the integration branch and the integration worktree's tests pass, delete the child worktree and child branch. The two checks go by the integration branch: `git rev-list --count <integration-branch>..<child-branch>` is 0 and the child worktree's `git status --porcelain` is empty; the child branch's unique changes are already in the integration branch. First `git worktree remove <path>` (no `--force`), then `git branch -d` in the integration worktree (it errors while the branch is still checked out by a worktree; `-d` does not replace the `rev-list` check above). The integration branch itself is still cleaned up against main per [Automatic cleanup of merged worktrees](development-process.md#automatic-cleanup-of-merged-worktrees).
