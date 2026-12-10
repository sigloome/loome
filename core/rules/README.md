# rules

loome's always-on working rules for agents. Each file is the full rule; [../router.md](../router.md) holds the short form that agents read first.

Put here: rules that apply to every task, whatever the project or host. Not here: steps of one kind of work (those are skills, in `skills/`), host-specific mechanics (adapters), project-specific conventions (the project's own rules doc, `paths.project_rules` in `.loome/config/project.json`).

| File | Rule | Ported from (workspace) |
| --- | --- | --- |
| [asking-the-user.md](asking-the-user.md) | When to stop and ask, and when to just do it | root `AGENTS.md` "何时问用户" |
| [change-scope.md](change-scope.md) | Change only what the requirement needs; unspecified behaviour keeps existing behaviour; new designs reuse existing logic; declare scope; record out-of-scope findings | `modules/dev-handbook/docs/change-scope.md` |
| [delegation.md](delegation.md) | When and how to delegate to subagents; the `parallelism` setting; grouping many unrelated questions | `modules/agent-delegation/docs/subagent-delegation.md` |
| [shell-commands.md](shell-commands.md) | Explaining permission prompts, writing commands that need fewer prompts, deleting with `trash`, agent temp folders | root `AGENTS.md`; `modules/agent-tooling/docs/temp-folders.md` |
| [artifact-placement.md](artifact-placement.md) | Where skill outputs go; hooks as a backstop; shared vs personal configuration | `modules/agent-tooling/docs/artifact-placement.md` |
