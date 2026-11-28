---
name: tracking-deferred-work
description: Use when the user postpones work ("以后再做", "先记一下", "等…之后统一处理", "do this later"), asks what deferred items are pending, or when a finished task leaves follow-ups that should be recorded rather than done now; also when current work may satisfy a recorded item's trigger.
metadata:
  loome-kind: loome
  source: workspace modules/agent-tooling/skills/tracking-deferred-work @ 037ffd8
---

# Recording deferred work

A cross-session list of deferred items: one Markdown file, each item stating what to do, when to do it, and what it depends on. It does not replace the in-session task list (which only covers the steps of the current session), nor formal work items on the task platform.

Terms used below:

- `<loome>`: the loome install in use: `<repo root>/.loome/` when the repo has a repo-level install (`.loome/install-ledger.json` exists), otherwise `~/.loome/`.
- `<state-root>`: the output of `python3 <loome>/install/loome.py state-root`.

## File location

1. Read `paths.deferred_work` in `.loome/config/project.json` of the project repo (relative to the repo root unless absolute) and use the declared location.
2. When it is not declared, default to `<state-root>/todo.md`, provided the location is not committable (outside any git repo, or `git check-ignore -q <path>` succeeds when it is inside one); otherwise ask the user where to put it first, and do not create a committable file on your own.
3. When the content is useful to the team and needs to be assigned, suggest using the task platform instead; the user decides.

For the placement principle see `<loome>/core/rules/artifact-placement.md`: deferred work is an artifact that is "inside the project, local to this machine only, and must persist across sessions"; this skill's directory holds no data.

## File format

When the file does not exist, create it like this:

```markdown
# Deferred work

Move an item to "Done" once finished, with the date and the result.

## To do

## Done
```

Each item:

```markdown
- [ ] **<short title>**: <what to do, within the scope of the user's own words>
  - Recorded: YYYY-MM-DD
  - When: <a trigger condition that can be judged>
  - Depends on: <prerequisite items; omit this line if none>
```

## Operations

- **Add**: read the existing list first; merge identical or overlapping items instead of recording them twice. Write the scope as the user's own words, without widening it (do not expand "upgrade Node" into "upgrade all repositories and CI"). When the timing is vague (e.g. "after the requirement ships" without saying which requirement), ask one clarifying question; if the user does not want to refine it, record it as stated and note "timing to be confirmed".
- **Query**: list the pending items, marking those whose trigger is met or cannot be judged.
- **Trigger**: when the current work clearly meets an item's trigger, mention that item to the user in one sentence and let the user decide whether to do it now; do not execute it on your own.
- **Complete**: tick it and move it to "Done", adding "Done: YYYY-MM-DD, <result or commit>". Abandoned items are moved there too, with the reason.
- After writing, restate the items that were added or changed.

## Outputs and cleanup

| Path | Nature | When uninstalling this skill |
|---|---|---|
| `paths.deferred_work`, default `<state-root>/todo.md` | Project data, cannot be regenerated | Keep; the user decides whether to delete it |

This skill writes no other files and stores no data in its directory.

## Do not

- Do not write passwords, tokens, cookies or other sensitive information; if needed, write only where it is stored.
- Do not treat an item in the list as authorization: confirm as usual before executing it.
- Do not write this session's step list into it; record only matters that span sessions and need handling later.
