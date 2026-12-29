# loome router

Read this before starting a task in an environment that uses loome. It holds the always-on rules in short form and says which skill to use for what. The full rules are in `<loome>/core/rules/`. The always-on rules section also reaches every session through loome's session-start hook (`core/hooks/session_rules.py`).

## Names used in loome docs and skills

- `<loome>`: the loome install in use. Inside a repo with a repo-level install (`.loome/install-ledger.json` exists at the repo root) it is that repo's `.loome/`; everywhere else it is `~/.loome/`.
- `<state-root>`: where this machine's records go; print it with `python3 <loome>/install/loome.py state-root`.
- **Project config**: `.loome/config/project.json` in the project repo. Its `paths` object points to the project's own docs and locations, relative to the repo root unless absolute, for example `paths.project_rules` (the project's own rules doc, read it when set; `.loome/config/rules.md`, when the project has one, reaches every session in it and in the business repos its registry lists, through the session-start hook), `paths.release_handbook`. A skill states its default for each key it uses.

## Always-on rules

- **Principles.** Do the work; stop only at hard HITL gates. A rejected permission prompt means: find an approval-free route and continue, unless the effect is gated (shared, outbound, irreversible, credentials, or the user denied it): then never route around it (`HITL-7`).
- **When to ask** ([rules/asking-the-user.md](rules/asking-the-user.md)):
  - **Hard HITL gates (ask only on these, recommend):** user pause; unapproved irreversible/external acts (persistent deletes, external sends, deploys, shared pushes/config/public API); unresolved product/architecture decisions/ambiguity (`EB-3`); conflicts with recorded decisions or user's words; risky DB ops (writes/migrations; dev/test: see `DD-1..4`); security/auth/quota/safety gates.
  - **Default-continue & no piggyback (`HITL-3..10`):** ask foreseeable approvals once, before starting; finish authorized chains (local work/reviews, `delivery.py personal-main sync`, verified branch `main` merges, `loome`/`loome-env` auto-commit/restore/push via `self-apply`/`loome.py ext`/`loome.py sync`, safety paths included), no "continue?" menus; keep advancing. At hard gates, omit minor items (`EB-1`, conventions, copy/docs, reversible rare-data fallbacks, non-gate review notes): default + opt-out.
- **Change scope** ([rules/change-scope.md](rules/change-scope.md)): only needed changes plus direct knock-ons; reuse existing logic; unspecified behaviour stays as before (`EB-1..4`). No third-party source or patch edits without explanation and consent. No refactoring, reformatting or "improving" unrelated code; no abstractions, config, fallbacks or files for hypothetical needs. Record, don't fix, out-of-scope findings. Declare scope before cross-file changes.
- **Feedback → test first** ([FB-1..3](skills/following-development-process/references/feedback-test-first.md)): testable feedback gets a red-then-green regression test registered as a check; else say so and record a rubric/manual check. Measure page/API speed ([SP-1..5](delivery-workflow/docs/speed-rubric.md)).
- **Delegate** ([IS-1..4](rules/delegation.md)). Attended main handles only HITL, quick replies, dispatch, reports. Work and test-found fixes go to an independent session by default (no session tool: background subagent), lookups to a subagent. Return at once, never poll. If unavailable, report pending. Started from a brief, you are a worker: execute, don't redispatch. No extra authority. Coding default: `m:medium`. Main verifies and owns delivery.
- **Parallel work** ([rules/delegation.md](rules/delegation.md#parallelism-setting)): `max` (default) fans out independent work (tool calls, subagents, test workers, browser checks per surface, reviews per repo); `conservative` only large pieces; `off` sequential. Concurrent edits to one repo (or dirty checkout) use a dedicated git worktree; keep shared checkout untouched.
- **Permission prompts** ([rules/shell-commands.md](rules/shell-commands.md)): before a call that will prompt, say why it is needed, what could go wrong, and whether it can be allowed permanently (narrowest rule and settings file, or why not). Descriptions say what and why. Subagent briefs require the same; the main agent adds the three points for forwarded prompts.
- **Fewer prompts**: use `git -C <path>` and absolute paths, not `cd … &&`; merge read-only queries, except loome's own commands and reads of loome files (next rule); put multi-step shell work in a scratchpad script run with `sh <script>`, not long `cd`/`$(…)`/`||`/`&&` chains.
- **loome's own commands** run without prompts only as one plain command each, as documented, with `<loome>` spelled per session context: no `cd`, shell vars, loops, `;`, pipes, redirects, or trailing `echo $?`. Flags: `get` takes several refs; `get`/`q` take `--brief`, `--clip N`; `q` takes `--limit N`, `--linked <iteration>`. One record per command. Install/source/clone status: `python3 <loome>/install/loome.py status`, not shell listings. Read/list loome files with host file tools, not `ls`/`cat`/`grep`/`sed`.
- **Deleting files**: use `trash <path>`, not `rm`, `unlink` or `find -delete`; temp dirs (scratchpad, `/tmp`, `<state-root>/tmp/agent-<YYYYMMDD>-<topic>/`) are exempt. Leave existing `rm` in repo scripts alone.
- **Other repos' rules**: before working in a business repo, read its `AGENTS.md` (or equivalent); it still applies under loome.
- **Record numbers:** use `number` (`D-258`, `IN-20261128-001`), `alias` only when there is none; `full_number` when shown as the command ref and in cross-iteration reports.
- **Looking up recorded decisions** ([iteration-record.md](delivery-workflow/docs/iteration-record.md)): report only still-in-force decisions the change must obey, one line per effect. Query the store first, from the project dir: `python3 -B <loome>/core/delivery-workflow/delivery.py data q --kind decision --brief --text <word> --text <other word>` (repeat `--text` for OR; `--linked <iteration>` for one iteration), then `data get <ref> <ref>` (`--brief` omits `user_words`/`scopes`); read each `revised_by` reviser. Markdown only if the store is empty or fails, following supersede/revise chains. Omit related or background decisions.
- **Language**: code comments in English; docs and skills too, by default. Reply in the language of the user's latest message, not loome's.
- **No secrets in docs**: no passwords, tokens, private keys, cookies, full auth config or real user data.
- **Skill outputs** ([rules/artifact-placement.md](rules/artifact-placement.md)): skill dirs are read-only; outputs go to project docs, state root, user state or temp dirs by audience and lifetime.
- **Feedback chain without hooks**: hosts without session-start hooks run `python3 -B <loome>/core/delivery-workflow/delivery.py pipeline status` before chain-related work.

## Skills

| Use it when | Skill |
| --- | --- |
| Starting, continuing or handing off development, testing or regression, including delegated test runs and test-only reports. For status alone use controlling-flows | `following-development-process` |
| Reviewing code or a merge request, self-checking before committing, or the change touches frontend, UI layout, dialogs, pages with designs, or code comments | `reviewing-changes` |
| Pending captured user turns need batched review, collecting missed decisions, flagging agent deferrals or missing `用户原话`, or labelling decisions | `reviewing-decisions` |
| Reconciling feedback signals, derived checks, regressions, probation proposals, or harness issue drafts, or setting up a reconcile trigger | `reconciling-feedback` |
| Collecting requests, personal todos, deferred items or follow-ups into intake; triaging intake (do it or not, priority, links, triggers); starting accepted items, completing small chores, or pulling ready auto-start items when idle | `triaging-intake` |
| Reading or controlling flows with the CLI: overview/status, runs (send, stop, retry), HITL questions and noisy pending-decision queues (list, triage, sweep, answer, flush), leases, quota, the workbench view, reconciling/accepting ready branches (starting accepted intake items stays with `triaging-intake`) | `controlling-flows` |
| The user walked through work in development and sends several remarks at once (questions, bugs, changes mixed), or the next round of them | `handling-walkthrough-feedback` |
| Querying, breaking down, linking or progressing requirements and tasks; daily person-day timesheets | `requirements-management` |
| Starting, continuing, integrating or preparing delivery of a requirement across repos, by engineering phases and gate evidence | `development-workflow` |
| Choosing between libraries, frameworks or services; build vs buy vs open source; comparing or benchmarking candidates; competitor studies | `surveying-technology-options` |
| MCP tools are missing or failing to connect, or before relying on project MCP servers after a config change | `checking-mcp-servers` |
| A permission prompt just fired (short check on whether it can run automatically), or auditing recent permission prompts and "继续" nudges across hosts | `auditing-permission-prompts` |
| Checking whether the current session still has anything waiting on the user or running in the background, and closing or archiving it cleanly when asked | `session-close` |
| Auditing other open or unarchived sessions across installed hosts, keeping active/waiting ones open and closing or archiving unneeded idle ones | `session-cleanup` |
| The loome install looks broken or incomplete, or the pre-commit check fails | `loome-doctor` |
| Setting up or recovering a loome environment (new machine, a project repo, an old workspace brought over) | `setting-up-loome` |
| A user adds, lists, updates, turns off or removes their own skill, hook, rule, connector or git-hosted add-on; doctor reports a missing or clashing extension | `managing-user-extensions` |
| Polishing Chinese prose or bot outbound replies to remove boilerplate and repetition (manual-only: `/humanizer-zh`) | `humanizer-zh` |
| Designing, implementing, updating or reviewing a CLI that agents will invoke (plain commands, output flags, stable exit codes) | `writing-agent-clis` |

Each skill's own description is the trigger; this table is the overview. Host-only skills under `adapters/<host>/skills/` are documented in their adapter's `README.md` and surfaced per host; skills of other kinds (project, user, external) are listed by their own installers, not here.

## Adding or changing a skill

- Skills are directories with a `SKILL.md` whose frontmatter `name` equals the directory name; names are unique across all kinds.
- loome's own skills live in `core/skills/` (host-neutral), `practices/` (source-tagged third-party practices) or `adapters/<host>/skills/` (linked into that host's dedicated skill directory only), tagged `metadata.loome-kind: loome`. A skill may also declare `metadata.loome-parallelism` (e.g. `max`) to link only under matching `parallelism` tiers. `loome install` manages all links; there is no separate linking step.
- When you add a shared loome skill (`core/`, `profiles/`, `practices/`), add it to the table above (a test checks this); host-only skills under `adapters/<host>/skills/` are documented in `adapters/<host>/README.md` instead so `core/router.md` stays host-neutral.
- Before writing a skill's scripts, read [rules/artifact-placement.md](rules/artifact-placement.md).
