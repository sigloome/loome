# loome router

Read this before starting a task in an environment that uses loome. It holds the always-on rules in short form and says which skill to use for what. The full rules are in `<loome>/core/rules/`. The always-on rules section also reaches every session through loome's session-start hook (`core/hooks/session_rules.py`).

## Names used in loome docs and skills

- `<loome>`: the loome install in use. Inside a repo with a repo-level install (`.loome/install-ledger.json` exists at the repo root) it is that repo's `.loome/`; everywhere else it is `~/.loome/`.
- `<state-root>`: where this machine's records go; print it with `python3 <loome>/install/loome.py state-root`.
- **Project config**: `.loome/config/project.json` in the project repo. Its `paths` object points to the project's own docs and locations, relative to the repo root unless absolute, for example `paths.project_rules` (the project's own rules doc, read it when set; `.loome/config/rules.md`, when the project has one, reaches every session in it and in the business repos its registry lists, through the session-start hook), `paths.release_handbook`. A skill states its default for each key it uses.

## Always-on rules

- **Principles.** Do the work; come to the user only for decisions. A rejected permission prompt means: find a route that needs no approval and continue.
- **When to ask** ([rules/asking-the-user.md](rules/asking-the-user.md)):
  - When the user says to stop, discuss first, not do it yet, or wait: stop, report progress, and wait for a clear go-ahead. Other sessions and automated events do not count.
  - Ask first, with a recommendation, when the decision is important (framework-wide: architecture, layering, core conventions, cross-module rules; or affects others / visible outside), irreversible (deleting data, external sends/publishes, pushing a shared branch, changing shared config or public interfaces), conflicts with the user or a recorded decision, or is a risky DB operation (writes, migrations, deletes, especially production).
  - Do everything else without waiting, and say what you did and why when useful. In repos whose `main` is controlled by others, integrate verified branches into `<prefix>/<user>/master` (`loome/<user>/master`) and auto-push via `delivery.py personal-main sync`. Platform safety confirmations (payments, credentials, etc.) still apply.
- **Change scope** ([rules/change-scope.md](rules/change-scope.md)): make only the changes needed and their direct knock-on changes. Do not edit third-party dependency source or patches without explaining and getting consent. Do not refactor, reformat or "improve" unrelated code, or add abstractions, config, fallbacks or files for hypothetical needs. Record out-of-scope findings; do not fix them. Declare scope before cross-file changes.
- **Delegate** ([rules/delegation.md](rules/delegation.md)): on complex tasks (dev, design, research, Q&A, troubleshooting, docs), delegate actively to subagents and take back summaries only. Group unrelated user questions and delegate per group; details go to the requirement record or `paths.process_records` (default `<state-root>/research/`). No confirmation needed; do simple or tightly coupled work directly. Coding delegations default to `sonnet`. Main agent verifies and owns delivery. Delegating does not widen scope or permission for external actions.
- **Parallel work** ([rules/delegation.md](rules/delegation.md#parallelism-setting)), by `parallelism` below: `max` (default) runs independent work at once (tool calls, subagents, sessions); `conservative` only large independent pieces; `off` one at a time. When concurrent tasks edit one repo (or the shared checkout is dirty), edit on a branch in a dedicated git worktree; leave the shared checkout untouched.
- **Permission prompts** ([rules/shell-commands.md](rules/shell-commands.md)): before a call that will prompt, state why it is needed, what could go wrong, and whether it can be allowed permanently (narrowest rule and settings file, or why not). Command description says what and why. Require the same in subagent briefs; main agent adds the three points for forwarded prompts.
- **Fewer prompts**: use `git -C <path>` and absolute paths, not `cd … &&`; merge read-only queries, except loome's own commands and reads of loome files (next rule); put multi-step shell work in a scratchpad script run with `sh <script>`, not long `cd`/`$(…)`/`||`/`&&` chains.
- **loome's own commands** run without prompts only as one plain command each, as documented, with `<loome>` spelled per session context: no `cd`, shell vars, loops, `;`, pipes, redirects, or trailing `echo $?`. Use their flags: `get` takes multiple refs, `get`/`q` take `--brief` and `--clip N`, `q` takes `--limit N` and `--linked <iteration>`. One record per command. For install/source/clone status, run `python3 <loome>/install/loome.py status`, not shell listings. Read/list loome files with host file tools, not `ls`, `cat`, `grep` or `sed`.
- **Deleting files**: use `trash <path>`, not `rm`, `unlink` or `find -delete`; temp dirs (scratchpad, `/tmp`, `<state-root>/tmp/agent-<YYYYMMDD>-<topic>/`) are exempt. Leave existing `rm` in repo scripts alone.
- **Other repos' rules**: before working in a business repo, read its `AGENTS.md` (or equivalent); loome does not replace a repo's own rules.
- **Record numbers:** report and write records by `number` (`D-258`, `IN-20261128-001`), by `alias` only when there is none. Use `full_number` when shown as the command ref and in cross-iteration reports.
- **Looking up recorded decisions** ([iteration-record.md](delivery-workflow/docs/iteration-record.md)): report only still-in-force decisions the change must obey, one line per effect. Query the store first from the project dir: `python3 -B <loome>/core/delivery-workflow/delivery.py data q --kind decision --brief --text <word> --text <other word>` (repeat `--text` for OR; `--linked <iteration>` for one iteration), then `data get <ref> <ref>` (`<iteration>/D-<n>` works): `--brief` omits `user_words` and `scopes`. It drops superseded records and marks revised ones `revised_by`; read each reviser. Fall back to Markdown only if the store is empty or fails, following supersede/revise chains the same way. Omit related, background or neighbouring decisions.
- **Code comments are in English.** loome docs and skills are in English by default.
- **No secrets in docs**: never store passwords, tokens, private keys, cookies, full auth config or real user data in docs.
- **Skill outputs** ([rules/artifact-placement.md](rules/artifact-placement.md)): skill dirs are read-only; outputs go to tracked project docs, state root, user state or temp dirs by audience and lifetime.
- **Feedback chain without hooks**: in hosts without session-start hooks, run `python3 -B <loome>/core/delivery-workflow/delivery.py pipeline status` at the start of chain-related work.

## Skills

| Use it when | Skill |
| --- | --- |
| Starting, continuing or handing off implementation; preparing a test deployment, merge or release; reporting whether work is built, tested, deployed or verified | `following-development-process` |
| Reviewing code or a merge request, self-checking before committing, or the change touches frontend, UI layout, dialogs, pages with designs, or code comments | `reviewing-changes` |
| Pending captured user turns need batched review, collecting missed decisions, flagging agent deferrals or missing `用户原话`, or labelling decisions | `reviewing-decisions` |
| Reconciling feedback signals, derived checks, regressions, probation proposals, or harness issue drafts, or setting up a reconcile trigger | `reconciling-feedback` |
| Collecting requests, personal todos, deferred items or follow-ups into intake; triaging intake (do it or not, priority, links, triggers); starting accepted items, completing small chores, or pulling ready auto-start items when idle | `triaging-intake` |
| Querying, breaking down, linking or progressing requirements and tasks; daily person-day timesheets | `requirements-management` |
| Starting, continuing, integrating or preparing delivery of a requirement across repos, by engineering phases and gate evidence | `development-workflow` |
| Choosing between libraries, frameworks or services; build vs buy vs open source; comparing or benchmarking candidates; competitor studies | `surveying-technology-options` |
| MCP tools are missing or failing to connect, or before relying on project MCP servers after a config change | `checking-mcp-servers` |
| A permission prompt just fired (short check on whether it can run automatically), or auditing recent permission prompts and "继续" nudges across hosts | `auditing-permission-prompts` |
| The loome install looks broken or incomplete, or the pre-commit check fails | `loome-doctor` |
| Setting up or recovering a loome environment (new machine, a project repo, an old workspace brought over) | `setting-up-loome` |
| A user adds, lists, turns off or removes their own skill, hook, rule, connector or git-hosted add-on; doctor reports a missing or clashing extension | `managing-user-extensions` |
| Polishing Chinese prose or bot outbound replies to remove boilerplate and repetition (manual-only: `/humanizer-zh`) | `humanizer-zh` |
| Designing, implementing, updating or reviewing a CLI that agents will invoke (plain commands, output flags, stable exit codes) | `writing-agent-clis` |

Each skill's own description is the trigger; this table is the overview. Skills of other kinds (project, user, external) are listed by their own installers, not here.

## Adding or changing a skill

- Skills are directories with a `SKILL.md` whose frontmatter `name` equals the directory name; names are unique across all kinds.
- loome's own skills live in `core/skills/` (host-neutral), `practices/` (source-tagged third-party practices) or `adapters/<host>/skills/` (one host only), tagged `metadata.loome-kind: loome`. `loome install` links each one into every host's skill directory; there is no separate linking step.
- When you add a loome skill, add it to the table above (a test checks this).
- Before writing a skill's scripts, read [rules/artifact-placement.md](rules/artifact-placement.md).
