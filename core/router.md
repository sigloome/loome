# loome router

Read this before starting a task in an environment that uses loome. It holds the always-on rules in short form and says which skill to use for what. The full rules are in `<loome>/core/rules/`. The always-on rules section also reaches every session through loome's session-start hook (`core/hooks/session_rules.py`).

## Names used in loome docs and skills

- `<loome>`: the loome install in use. Inside a repo with a repo-level install (`.loome/install-ledger.json` exists at the repo root) it is that repo's `.loome/`; everywhere else it is `~/.loome/`.
- `<state-root>`: where this machine's records go; print it with `python3 <loome>/install/loome.py state-root`.
- **Project config**: `.loome/config/project.json` in the project repo. Its `paths` object points to the project's own docs and locations, relative to the repo root unless absolute, for example `paths.project_rules` (the project's own rules doc, read it when set; `.loome/config/rules.md`, when the project has one, reaches every session in it and in the business repos its registry lists, through the session-start hook), `paths.release_handbook`, `paths.deferred_work`. A skill states its default for each key it uses.

## Always-on rules

- **Principles.** Do the work; come to the user only for decisions. A rejected permission prompt means: find a route that needs no approval and continue.
- **When to ask** ([rules/asking-the-user.md](rules/asking-the-user.md)):
  - When the user says to stop, discuss first, not do it yet, or wait until they have looked: stop at the current step, report progress, and wait until the user clearly says to continue. Messages from other sessions and automated events do not count.
  - Ask first, with a recommendation, when the decision is important (framework-wide: architecture, layering, core conventions, rules across modules; or it affects others or is visible outside), irreversible (deleting data, sending or publishing externally, pushing to a shared branch, changing shared configuration or a public interface), conflicts with what the user said or a recorded decision, or is a risky database operation (writes, migrations, deletes, above all in production).
  - Do everything else without waiting, and say what you did and why when useful. This does not relax the platform's safety confirmations for payments, credentials and the like.
- **Change scope** ([rules/change-scope.md](rules/change-scope.md)): make only the changes the requirement needs and their direct knock-on changes. Do not modify third-party dependency source or its patches without explaining first and getting the user's consent. Do not refactor, reformat or "improve" unrelated code, and do not add abstractions, configuration, fallbacks or new files for hypothetical needs. Record out-of-scope findings; do not fix them. Declare the scope before cross-file changes.
- **Delegate** ([rules/delegation.md](rules/delegation.md)): on complex tasks (not only development: also design discussion, research, Q&A, troubleshooting, doc work), delegate actively to subagents and take back only summaries. When the user raises several unrelated groups of questions or comments at once, group them and delegate per group; details go into the requirement record, or `paths.process_records` (default `<state-root>/research/`). No confirmation is needed to delegate; do simple or tightly coupled work directly. Coding delegations default to the `sonnet` model. The main agent verifies and owns the delivery. Delegating does not widen the task's scope or its permission for external actions.
- **Permission prompts** ([rules/shell-commands.md](rules/shell-commands.md)): before a call that will prompt, say why it is needed, what could go wrong, and whether it can be allowed permanently (with the narrowest rule and which settings file it belongs in, or why not). The command description says what it does and why. Briefs for subagents require the same; the main agent adds the three points for prompts forwarded from subagents.
- **Fewer prompts**: use `git -C <path>` and absolute paths, not `cd … &&`; merge read-only queries into one command, except loome's own commands and reads of loome's files, which go alone (next rule); write multi-step shell work as a scratchpad script run with `sh <script>`, not long one-liners with nested `cd`, `$(…)` or `||` / `&&` chains.
- **loome's own commands** run without prompts only as one plain command each, written as the docs show them, with `<loome>` spelled as the session context gives it: no `cd` (the session starts in the project directory), shell variables, loops, `;`, pipes, redirects, or a trailing `echo $?`. Use their flags instead: store `get` takes several refs, `get`/`q` take `--brief` and `--clip N`, `q` takes `--limit N` and `--linked <iteration>`. Write one record per command. For the install, its source checkout and this clone, run `python3 <loome>/install/loome.py status`, not shell listings. Where the host has file-reading and file-search tools, read and list loome's files with them, not `ls`, `cat`, `grep` or `sed`.
- **Deleting files**: use `trash <path>`, not `rm`, `unlink` or `find -delete`; temporary directories (scratchpad, `/tmp`, the agent temp folder `<state-root>/tmp/agent-<YYYYMMDD>-<topic>/`) are exempt. Leave existing `rm` in repository scripts alone.
- **Other repos' rules**: before working in a business repo, read the rules file that applies there (its `AGENTS.md` or equivalent); loome does not replace a repo's own rules.
- **Record numbers:** report and write records by `number` (the user's own: `D-258`, `IN-20261128-001`), by `alias` only when there is none. When `full_number` is shown, use it as the command ref, and in reports spanning iterations.
- **Looking up recorded decisions** ([iteration-record.md](delivery-workflow/docs/iteration-record.md)): report only the decisions still in force that the change has to obey, each with its effect in one line. Query the project data store first, from the project directory: `python3 -B <loome>/core/delivery-workflow/delivery.py data q --kind decision --brief --text <word> --text <other word>` (repeat `--text`: records matching any; add `--linked <iteration>` to keep one iteration's), then read the ones you report with `data get <ref> <ref>` (a `full_number` such as `<iteration>/D-<n>` works as a ref): the brief form leaves out `user_words` and `scopes`. It drops superseded records and marks revised ones `revised_by`; read each reviser. Fall back to the Markdown record only when the store has nothing or the command fails, and follow its supersede and revise notes the same way. Leave related, background or neighbouring decisions off the list.
- **Code comments are in English.** loome docs and skills are in English by default.
- **No secrets in docs**: never store passwords, tokens, private keys, cookies, full auth configuration or real user data in docs.
- **Skill outputs** ([rules/artifact-placement.md](rules/artifact-placement.md)): skill directories are read-only; outputs go to tracked project docs, the state root, user state or temp directories by who needs them and for how long.

## Skills

| Use it when | Skill |
| --- | --- |
| Starting, continuing or handing off implementation; preparing a test deployment, merge or release; reporting whether work is built, tested, deployed or verified | `following-development-process` |
| Reviewing code or a merge request, self-checking before committing, or the change touches frontend, UI layout, dialogs, pages with designs, or code comments | `reviewing-changes` |
| Pending captured user turns need batched review, collecting missed decisions, flagging agent deferrals or missing `用户原话`, or labelling decisions | `reviewing-decisions` |
| Collecting requests from bots, chats or the task platform into intake; triaging intake (do it or not, priority); starting accepted items | `triaging-intake` |
| Querying, breaking down, linking or progressing requirements and tasks; daily person-day timesheets | `requirements-management` |
| Starting, continuing, integrating or preparing delivery of a requirement across repos, by engineering phases and gate evidence | `development-workflow` |
| Choosing between libraries, frameworks or services; build vs buy vs open source; comparing or benchmarking candidates; competitor studies | `surveying-technology-options` |
| The user postpones work, asks what is deferred, or finished work leaves follow-ups to record | `tracking-deferred-work` |
| MCP tools are missing or failing to connect, or before relying on project MCP servers after a config change | `checking-mcp-servers` |
| Why sessions keep asking for permission or stalling for "继续"; which prompts can safely run automatically (Claude desktop) | `auditing-permission-prompts` |
| The loome install looks broken or incomplete, or the pre-commit check fails | `loome-doctor` |
| Setting up or recovering a loome environment (new machine, a project repo, an old workspace brought over) | `setting-up-loome` |
| A user adds, lists, turns off or removes their own skill, hook, rule, connector or git-hosted add-on; doctor reports a missing or clashing extension | `managing-user-extensions` |
| Polishing Chinese prose or bot outbound replies to remove boilerplate and repetition (manual-only: `/humanizer-zh`) | `humanizer-zh` |

Each skill's own description is the trigger; this table is the overview. Skills of other kinds (project, user, external) are listed by their own installers, not here.

## Adding or changing a skill

- Skills are directories with a `SKILL.md` whose frontmatter `name` equals the directory name; names are unique across all kinds.
- loome's own skills live in `core/skills/` (host-neutral), `practices/` (source-tagged third-party practices) or `adapters/<host>/skills/` (one host only), tagged `metadata.loome-kind: loome`. `loome install` links each one into every host's skill directory; there is no separate linking step.
- When you add a loome skill, add it to the table above (a test checks this).
- Before writing a skill's scripts, read [rules/artifact-placement.md](rules/artifact-placement.md).
