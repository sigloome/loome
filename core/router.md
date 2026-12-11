# loome router

Read this before starting a task in an environment that uses loome. It holds the always-on rules in short form and says which skill to use for what. The full rules are in `<loome>/core/rules/`. The always-on rules section also reaches every session through loome's session-start hook (`core/hooks/session_rules.py`).

## Names used in loome docs and skills

- `<loome>`: the loome install in use. Inside a repo with a repo-level install (`.loome/install-ledger.json` exists at the repo root) it is that repo's `.loome/`; everywhere else it is `~/.loome/`.
- `<state-root>`: where this machine's records go; print it with `python3 <loome>/install/loome.py state-root`.
- **Project config**: `.loome/config/project.json` in the project repo. Its `paths` object points to the project's own docs and locations, relative to the repo root unless absolute, for example `paths.project_rules` (the project's own rules doc, read it when set; `.loome/config/rules.md`, when the project has one, reaches every session in it and in the business repos its registry lists, through the session-start hook), `paths.release_handbook`. A skill states its default for each key it uses.

## Always-on rules

- **Principles.** Do the work; stop only at hard HITL gates. A rejected permission prompt means: find an approval-free route and continue, unless the effect is gated (shared, outbound, irreversible, credentials, or the user denied it): then never route around it (`HITL-7`).
- **When to ask** ([rules/asking-the-user.md](rules/asking-the-user.md)):
  - **Hard HITL gates (stop & ask with a recommendation):** user asked to pause (other sessions/events don't count); unauthorized irreversible/external actions (deleting persistent data, external sends/publishes, deploys, shared-branch pushes, shared config/public interface changes); unresolved product/architecture/framework decisions or ambiguity; conflicts with recorded decisions or user's words; risky DB ops (writes/migrations/deletes, especially prod; dev/test exceptions: `DD-1..4` in `following-development-process`); credential/security/quota/platform-safety gates.
  - **Default-continue (never pause to ask):** finish the full authorized chain (approved phases, reversible local edits/tests/reviews/verification, implied cleanup, and `delivery.py personal-main sync` to `<prefix>/<user>/master`) without stopping mid-chain for "shall I continue?" or optional next-step menus. On a partial HITL block, keep doing independent ready work.
- **Change scope** ([rules/change-scope.md](rules/change-scope.md)): only needed changes plus direct knock-ons; reuse existing logic; unspecified behaviour stays as before (`EB-1..4`). No third-party source or patch edits without explanation and consent. No refactoring, reformatting or "improving" unrelated code; no abstractions, config, fallbacks or files for hypothetical needs. Record, don't fix, out-of-scope findings. Declare scope before cross-file changes.
- **Feedback → test first** ([FB-1..3](skills/following-development-process/references/feedback-test-first.md)): testable feedback gets a red-then-green regression test registered as a check; else say so and record a rubric/manual check.
- **Delegate** ([rules/delegation.md](rules/delegation.md)): delegate complex tasks (dev, design, research, Q&A, troubleshooting, docs) to subagents and take back summaries only; group unrelated user questions, one subagent per group; details go to the requirement record or `paths.process_records` (default `<state-root>/research/`). No confirmation needed; do simple or tightly coupled work directly. Coding delegations default to `sonnet`. Main agent verifies and owns delivery. Delegating does not widen scope or permission for external actions.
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
| Starting, continuing or handing off implementation; preparing a test deployment, merge or release; reporting whether work is built, tested, deployed or verified | `following-development-process` |
| Reviewing code or a merge request, self-checking before committing, or the change touches frontend, UI layout, dialogs, pages with designs, or code comments | `reviewing-changes` |
| Pending captured user turns need batched review, collecting missed decisions, flagging agent deferrals or missing `用户原话`, or labelling decisions | `reviewing-decisions` |
| Reconciling feedback signals, derived checks, regressions, probation proposals, or harness issue drafts, or setting up a reconcile trigger | `reconciling-feedback` |
| Collecting requests, personal todos, deferred items or follow-ups into intake; triaging intake (do it or not, priority, links, triggers); starting accepted items, completing small chores, or pulling ready auto-start items when idle | `triaging-intake` |
| Reading or controlling flows with the CLI: overview/status, runs (send, stop, retry), HITL questions (list, answer, flush), leases, quota, the workbench view, recording the verdict on a ready branch (starting accepted intake items stays with `triaging-intake`) | `controlling-flows` |
| The user walked through work in development and sends several remarks at once (questions, bugs, changes mixed), or the next round of them | `handling-walkthrough-feedback` |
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

Each skill's own description is the trigger; this table is the overview. Host-only skills under `adapters/<host>/skills/` are documented in their adapter's `README.md` and surfaced per host; skills of other kinds (project, user, external) are listed by their own installers, not here.

## Adding or changing a skill

- Skills are directories with a `SKILL.md` whose frontmatter `name` equals the directory name; names are unique across all kinds.
- loome's own skills live in `core/skills/` (host-neutral), `practices/` (source-tagged third-party practices) or `adapters/<host>/skills/` (linked into that host's dedicated skill directory only), tagged `metadata.loome-kind: loome`. A skill may also declare `metadata.loome-parallelism` (e.g. `max`) to link only under matching `parallelism` tiers. `loome install` manages all links; there is no separate linking step.
- When you add a shared loome skill (`core/`, `profiles/`, `practices/`), add it to the table above (a test checks this); host-only skills under `adapters/<host>/skills/` are documented in `adapters/<host>/README.md` instead so `core/router.md` stays host-neutral.
- Before writing a skill's scripts, read [rules/artifact-placement.md](rules/artifact-placement.md).
