# 决定记录

只记录已确认的决定，最新的在前。用户在对话里做出或修改决定时当场记下，并在该节末尾的“用户原话”里原文照录用户的回复，不改写、不翻译：调研和状态容易重做，用户说过什么、为什么这样定却很难重现。决定是 agent 根据原话整理的，两者有出入时以原话为准，并回头修正决定和受影响的文档、skill。调研过程和备选方案保存在发起调研的工作区，不放在这里。

## 2026-11-29 (fewer prompts on loome's own files, second round)

The A/B benchmark on 35db613 (workspace eval session, `loome-ab/k5-20261129c`) counted 79 prompts on loome's own files in 120 Claude trials. The skill-system session asked for the remaining compound commands to be removed; the details were decided by the agent. These runs predate `loome status` and the router wording of the first round, so part of what they show was already addressed.

- **What caused them.** About 55 were portability tasks exploring the install and the clone, often to find a source checkout (`find /`) or to cut doctor's 135-problem result (`| tail`, `; echo $?`). 13 were store queries followed by a script, `head` or a loop over refs. 3 were batches of store writes. The rest chained a store query or `--help` with reads of the project.
- **`status` answers the setup questions.** It adds the source checkout, doctor's verdict and the current clone's state. It had also printed `restore` with the installed launcher, which refuses to run; it now names the checkout. The checkout path is machine-local, so it goes to `local/install-source.json`, not the ledger that a repo install commits.
- **`doctor`** shortens a long result per kind, so a rare problem stays visible, and prints the repair command.
- **Store output flags.** `get` takes several refs; `get` and `q` take `--brief` and `--clip`; `q` takes `--limit` and `--offset`. Output without these flags is unchanged.
- **No batch write command.** The `local` profile already allows each plain write, so the three batches only needed the wording "one command per record".
- **New read-only allows:** `delivery.py --help`, `delivery.py data --help`. Review rejected one for `retention check`: it takes any `--repo`, and its git commands obey that repo's config (`core.fsmonitor`), so it would run a clone's command unprompted (on Codex, outside the sandbox). For the same reason `status` imports no repo install's code and checks retention only in restored clones.
- **Deferred: `doctor` has the same exposure and is already allowed.** In a clone with a committed `.loome/`, it imports that install's adapter modules, and its retention check runs git with the repo's config. Trigger: now; it needs its own change and a decision on whether `doctor` keeps its allow.

## 2026-11-29 (Codex: the local profile is the default)

- **On the owner's machine the `local` Codex profile applies without `-p local`.** This settles the question recorded under "fewer prompts on loome's own files" below: Codex record writes failed inside the sandbox and then asked for escalation.
- **Codex 0.163 has no default-profile setting.** A top-level `profile = "local"` makes Codex refuse to start ("legacy `profile = …` config is no longer supported; use `--profile local` with `local.config.toml` instead", checked with `codex debug prompt-input` in a fake CODEX_HOME), and `-p` is the only selector. So while `local` is the restored environment, restore writes the local profile's values into the base `$CODEX_HOME/config.toml` as well as into `local.config.toml`: `approval_policy`, `sandbox_mode`, `sandbox_workspace_write.network_access`, and the sandbox writable root for loome's store, `<state root>/data`.
  - **Recognising the values:** each value is a single TOML key, recognised through the install's posture record. A value the user already has with the same setting stays theirs. A different one is a conflict, never overwritten.
  - **Removal:** restoring another environment, or uninstalling, removes them. So bot and cloud never get the writable root or the loosened values.
  - **Check:** real Codex reads the result, and the writable roots it reports include the data directory.
- **The writable root is in the `local` profile only,** because only `local` may loosen the posture. It is there even when the person sets no posture, since record writes need it. Restore creates the directory, since the sandbox can't create it under a parent that isn't writable. The path is the state root at restore time: a session run with a different `LOOME_STATE_ROOT` needs another restore.
- **A config loome can't edit safely is a conflict.** The installer simulates every key write on the file before writing; if the result wouldn't parse (for example the user's `sandbox_workspace_write` is an inline table), nothing in that file is changed and the conflict is reported.

### 用户原话

（经 skill-system 会话转达；问题是 Codex 的记录写入被沙箱拦下后要不要、在哪里放行 loome 的数据目录）

> Local profile as default

## 2026-11-29 (fewer prompts on loome's own files)

The A/B benchmark on 967f62e (workspace eval session, `prompt_breakdown.py` over `loome-ab/k5-20261129` and `codex-heldout-20261129`) left the loome arm 0.73 prompts per trial on loome's own files with Claude (88 in 120 trials) and 0.44 with Codex (8 in 18). The skill-system session relayed the request to fix this without broad allow rules; the details were decided by the agent.

- **What caused them (Claude).** 37 were shell listings and reads of the install (`ls ~/.loome …; cat …/environment.json`) mixed into compound lines, mostly in portability tasks. 25 were loome's launcher inside a compound (`doctor; echo "exit $?"`, `--help`, `install --user --dry-run`). 16 were store queries with redirects, loops or a post-processing script. 8 were real installs or restores (writes, so they should ask), and 2 were batches of store writes. The router's "merge read-only queries into one command" pushed agents toward exactly those compound lines, which no narrow rule can match.
- **`loome status`.** A read-only command prints what agents were exploring for: the install, its source commit, the state root, the restored environment (person extensions, posture), the person layer, the restored clones, and the exact commands to copy. loome's core policy allows `status` and `--help`, the same way as `doctor` and `state-root`. `install --dry-run` stays unallowed: it runs only from a source checkout (an installed copy refuses), so a `<loome>` rule could never match a dry run that works. That part of the 25 still prompts. These are read-only launcher commands, so Codex's rule that only loome's own commands get an allow still holds.
- **Router wording.** "Merge read-only queries" now excludes loome's commands and reads of loome's files. The loome rule names `status` and lists what breaks a match: `;`, pipes, redirects, a trailing `echo $?`. It also says to read and list loome's files with the host's file tools where it has them, not `ls`, `cat`, `grep` or `sed`.
- **Not done here:** compound store queries need an output that agents don't post-process. That is a change to `core/delivery-workflow`, the data-store session's area.
- **Codex: a finding that needs the user.** On Codex the `intake add` allow rule matched, but Codex still ran the command inside its sandbox. The write to `~/.loome/local/data` failed ("readonly database"), and the model's escalation request is what prompted (6 of the 8). An allow rule can't fix this. The fix is a sandbox writable root for loome's state directory. Putting it in the `local` profile file (`$CODEX_HOME/local.config.toml`) works only for runs started with `codex -p local`. Putting it in the main `config.toml` applies to every environment, against "沙箱…只出现在 `local` 配置档". Which way to go is the user's decision; until then, Codex record writes prompt once per write. 〔Settled: "Codex: the local profile is the default" above.〕

### Deferred (from the conformance fixes below)

- **lefthook and pre-commit get a NOTE, not a merged line.** Trigger: the first project under loome that uses lefthook or the pre-commit framework, or install code being allowed a YAML parser.
- **Nothing reads `owner-run.json` yet.** The bot deployment (its own repo) has to add those skills to owner-triggered runs; until then bot runs get no personal skills. Trigger: the next bot deployment change, or the deployment's move to its own repo.
- **Claude has no network posture.** Its sandbox allows network domains one by one, with no single switch. Trigger: Claude Code adding one, or a user needing a network posture on Claude (then map `network` to an allowed-domains list).

## 2026-11-29 (conformance fixes: install, config and retention match the recorded decisions)

The user asked to "review the result with respect to the things we talked about these days, and do a review and test to keep it identical to what I said" (relayed by the skill-system session). A read-only review of main 967f62e (workspace `local/research/loome-conformance/part-a-install-config.md`) found these gaps; each fix follows a decision already recorded, cited below, and the details were decided by the agent. Not fixed here, by the relayed scope: sibling-repo rules (`repos sync`), project externals, capturing direct host edits, choosing a project on restore, a clean-container run, env export, and the two questions waiting on the user (rows 32 and 35).

- **The user's permission mode is stored and restored, bypass included** (2026-11-28 env comparison, 用户原话 "I think bypass permissions still need to be stored"). Environment profiles get a host-neutral `posture`: `permission_mode` (`ask`, `accept-edits`, `bypass`), `sandbox`, `network`. The user's own goes in their env repo's `environments/local.json`, so it travels with the person layer. None of loome's profiles sets one.
  - **Only `local` may loosen it** (2026-11-28 config layers: "安全姿态只由环境配置档放宽 … 都只出现在 `local` 配置档"). `accept-edits`, `bypass`, `sandbox: false` or `network: true` for any other environment is refused before anything is written; tighter values are allowed everywhere.
  - **Capture.** `loome migrate user --to DIR` reads the current user's existing host settings through the adapters (Claude: `settings.json` and the user-level servers of `~/.claude.json`; Codex: `config.toml` and `rules/*.rules`). It writes the person parts into the env repo checkout: `connectors.json` with secret names only, and `environments/local.json` with the `posture` and the user's own rules that have a loome form. It reuses migrate config's classification, redaction and secret backstop, and writes only absent or migrate-generated files. When the hosts disagree on a key, the stricter value is kept and the report says so. Values with no exact posture form (Claude `plan`, `dontAsk`; Codex `untrusted`, `on-failure`, `read-only`) are reported as dropped, never stored as a looser neighbour. Restoring on the machine the settings were captured from is not a conflict: a value the user already has in a host file stays theirs, as identical permission rules already do. `migrate config` now classes a repo's permission mode as person (for the env repo), no longer machine.
  - **Rendering.** Restore records the posture with the environment; the user install renders it through a new `posture-host` declaration per adapter, as stateless pointers. Claude: `permissions.defaultMode`, `skipDangerousModePermissionPrompt` for bypass (the "关闭危险模式提示" of the same decision) and `sandbox.enabled` in `~/.claude/settings.json`. These values are recognised by the install's record (`posture-values.json`), so a mode the user set by hand is a conflict, never taken over. Claude's sandbox has no single network switch, so `network` is not rendered there. Codex: `$CODEX_HOME/<env>.config.toml`, chosen with `codex -p <env>` (2026-11-28: "Codex 的环境配置档生成为 `$CODEX_HOME/<env>.config.toml`"), with `approval_policy`, `sandbox_mode` and `network_access`. Codex has no accept-edits mode, so it maps to `on-request`. Another environment's restore, or uninstall, removes them.
- **doctor and the commit gate check retention** (2026-11-27 retention: doctor gains a `retention` check and the agent-side commit hook runs it). `loome doctor` inside a restored clone, or a repo with its own install once retention was applied, reports each retention item as a PROBLEM. The commit gate blocks (exit 2) when a staged file's mode is strip or ignore, or a staged strip fragment still holds loome content. Missing pointers and items committed earlier are doctor-only, so an old commit can't stall every later one. A check that fails to run allows the commit, like the gate's other checks.
- **loome's check line is merged into a repo's own hook manager** (用户原话 "we should use configuration instead of ours, but we can just merge them in the working steps and maybe remove them when committing"). Restore and `retention apply` now merge the line `loome retention check --staged --repo .`, which fails only on what would go into the commit (the commit gate's rule), so a husky repo's pre-commit gets one `# loome` line before its first top-level `exec`/`exit`, and the strip filter keeps it out of commits. lefthook and pre-commit-framework configs are detected but not edited: a correct YAML edit needs a parser, and install code is standard library only. Restore prints a NOTE with the file and the line to add by hand.
- **Retention overrides from the person and machine layers** (2026-11-27 retention: person and machine overrides may only lower retention). `retention` in the person's `environments/<env>.json` and in `~/.loome/config/loome.json` is combined (the lower mode per kind wins) and used by restore, `retention apply/check`, doctor, the commit gate and fingerprint. A raising mode is ignored; a mode the kind doesn't allow is refused.
- **A layer adds permission rules instead of replacing them** (2026-11-28 config layers: permission lists are a union and deny always wins; 用户原话 "按建议，四项都同意"). The person's `environments/<env>.json` `permissions` are merged with the profile's own; `posture` is merged key by key; other keys still replace the profile's key. Outside `local` the person's profile may only tighten (2026-11-28: "其他层只能收紧"): allow rules, turning connectors or extensions back on, or widening `enabled` are refused there. The independent review found that without this a person file could have given `bot` every personal extension and `curl`.
- **The owner's personal skills load only in runs the owner triggers** (2026-11-28 bot as a channel, 用户原话 "Accept all three"). The `bot` profile's `extensions.person` is now `"owner"`: the person layer is rendered for no run, and restore lists the person's enabled skills in `<user install>/local/owner-run.json` for the bot deployment to add to owner-triggered runs only. Personal hooks, rules and connectors stay off in bot runs, because the accepted decision names skills. The bot deployment (its own repo) still has to read `owner-run.json`; until it does, bot runs get no personal skills at all, which errs on the strict side. The agent's earlier reading in "2026-11-28 (user extensions: trust and project control)" is marked superseded.
- **The secrets file survives uninstall, now tested** (2026-11-28 config layers; UW "token is personal, kept in a dotfile and not in MCP JSON"). A test with a dummy 0600 `~/.loome/secrets.env` in a fake HOME checks bytes and mode after `uninstall --user`, and that doctor doesn't list it.
- **The skill kind tag is checked** (2026-11-27: "软链目标所在的根目录即类型，`SKILL.md` 的 `metadata.loome-kind` 另作标签"). loome's own skills were already checked statically (dev/tests/test_skills.py). A person-layer skill whose `loome-kind` says anything other than `user` is now refused by restore and install, because where a skill lives is its kind.
- **README.md** no longer says side effects all stay in the target repo's `.loome/` (the default is the user install), names the repo install's `.claude/settings.json` correctly, and drops the AGENTS.md strip filter from 待定 (it is implemented).

## 2026-11-29 (conformance fixes: data store, review, bugs, tests)

A read-only review of loome `967f62e` against the user's recorded words found gaps (workspace `local/research/loome-conformance/part-b-data-delivery-tests.md`). The user asked that loome be kept to what they said; the fixes below follow their earlier words, quoted under each item, and the details were decided by the agent.

- **`q --text` finds a decision by its content.** It searched only `title` and `body`, but [iteration-record.md](../core/delivery-workflow/docs/iteration-record.md) tells agents to keep a decision in `question`, `recommendation`, `decision` and `user_words`, so a decision written that way was not found. It now searches `title`, `body`, `summary` and those four fields. User: "if it's not well organized, the agent will just fail to find them" (2026-11-28, data model).
- **`q --repo NAME`.** Records list their repos in `repos`, but nothing could query by it. `--repo` matches a record that lists the repo in `repos` or has a scope in it. User (2026-11-28, data model; "reports" is the dictation's reading of "repos"): "how a project should get its related data, because these data belong to certain reports—sometimes one, sometimes...more than one". The agent-written decision from that dictation says "data must be queryable by repo".
- **Review rechecks decisions against the code (review check DV-11).** `delivery.py decisions <iteration> --path <repo>:<path> …` pulls the decisions linked to the iteration and those whose scopes cover the changed files. It flags what can be found mechanically: a linked decision that was superseded, a revised one (read the reviser), one still `proposed` or `rejected`, and pairs in force that give different answers to the same `question` or that a `conflicts_with` link names. The reviewer judges the rest: conflicts in meaning, and whether the diff obeys each decision in force (must-fix, citing alias and file:line). A conflict between decisions goes to the user, since settling it is their decision. Wired into the `review` evidence in [stages.md](../core/delivery-workflow/docs/stages.md), the verification review document and its trigger. `conflicts_with` is a new link relation name; links already take any lower_snake name. User: "in our review phase, we should recheck the decisions with the code to make sure: First, the decision is okay and there are no conflicts. Second, the implementation fits into the decisions."
- **The fix decision needs the benchmark result.** `fix_decision.candidates` now has to be two or more `{"name", "result"}` objects; bare names no longer pass (`skip_reason` still replaces the comparison when one fix is obvious). Basis: "2026-11-28 (bug workflow decisions)", item 4, accepted with "Go as what you recommended".
- **loome's own tests run through the test workflow.** [dev/loome-project.json](../dev/loome-project.json) declares `delivery.tests.loome` (test files `dev/tests/test_*.py`, run with `dev/tests` on the import path; the full suite is `dev/check.sh`, `on_merge`). A loome work item's tests carry its alias like any project's, and `delivery.py --config dev/loome-project.json test select|run --repo loome --item <alias>` works on loome. The file sits in `dev/` because `.loome/` is install output. User (2026-11-28, bench preflight): "the development of the harness itself should also obey that workflow".
- **Tests pass outside a git checkout.** `pure.py check-specs` reads every payload key before inspecting git, so a missing key fails the same way anywhere; `test_testing` puts its own folder on the import path, so it also runs by module path; the full suite passes from a plain `git archive` copy. Basis: this section's request to "do a review and test", and the bench-preflight words above (testing is part of loome's own workflow).
- **The GitLab mirror is named.** [bug-workflow.md](../core/delivery-workflow/docs/bug-workflow.md) says bugs in loome go to issues on loome's GitLab mirror, item 3 of the bug workflow decisions. The host isn't written into the docs.
- **Deferred: the automatic bug-report collector.** The user asked to "collect the problem automatically including the environment, the necessary environment configuration, the way to reproduce it" and to route the report to a proper channel (2026-11-28, bug fixing as a workflow). No command assembles or routes the report yet; reports are written by hand, and bug-workflow.md says so. Trigger to build it: the feedback-loop work, or the first report from someone else using loome. Not in this change.

### 用户原话

（经 skill-system 会话转达）

> review the result with respect to the things we talked about these days, and do a review and test to keep it identical to what I said

## 2026-11-29 (project rules and prompts on loome's own commands, after the final A/B run)

The final A/B run (workspace `local/research/harness-skills-framework/ab-final-20261129.md`, "Why B fails") found two loome gaps. The skill-system session relayed the user's approval to fix them and re-run; the details below were decided by the agent under the recorded decisions, and the user can overturn them.

- **The project's own rules reach every session.** Arm B removes the workspace's root `AGENTS.md` (it was the old harness entry), and migrate didn't carry it. So the project's own conventions never reached the agent, for example "keep an index per directory and update it when you add a file". That was the failure in every loome portability task.
  - `loome migrate config` now copies the source repo's `AGENTS.md` (or `CLAUDE.md`) to the project layer as `.loome/config/rules.md`, but only when the target repo has neither file. If the target has one, the hosts read it, and AGENTS.md stays untouched as decided on 2026-11-27.
  - Relative links are rewritten for the new place. A link to a path the target doesn't have becomes plain text and is listed in the report. The text goes through the same redaction and secret backstop as the other files. A file without the first-line marker is the user's: migrate leaves it alone and says so. `CLAUDE.md` is named by the Claude adapter, not by install code.
  - loome's session-start hook (both hosts, also after compaction) adds `rules.md` of the session's repo as "Project rules", after loome's own rules and before personal ones.
  - **The combined output has a budget** (fixed after the eval preflight caught a regression): at most 9000 characters and an estimated 2300 tokens. Claude Code shows the model only a 2,000-character preview of `additionalContext` past 10,000 characters (code.claude.com/docs/en/hooks), and Codex caps a hook message at 2,500 tokens by default (developers.openai.com/codex/hooks). The first version put loome's rules plus the workspace's rules at 10,629 characters, so the model lost the later always-on rules. loome's rules go in whole. Project rules, then personal rules, go in only if they still fit; otherwise each becomes a short pointer telling the agent to read its file before the first change. A pointer was chosen over a summary because a summary would be lossy and generated text. The workspace's own rules are a pointer under this budget. To leave room even with a deep fake HOME (the A/B arms), the install's absolute path is written once; links and pointers use `<loome>/…` and `~/.loome/…`. A pointer that still doesn't fit is left out, so loome's rules are never cut. A symlinked file (or `.loome` directory) is not read, so a committed link can't pull secrets or an endless file into the session.
  - A repo's committed rules reach the agent the same way the hosts deliver a committed `AGENTS.md`, so trust is unchanged.
  - The text is copied whole, not filtered: guessing which sentences loome covers would be a heuristic. The report's list of dead links shows what to prune by hand.
- **loome's own commands run without prompts.** 186 of the B arm's prompts were compound shell lines around `delivery.py`: variables, shell functions, loops and `cd`. No prefix rule can match those, so three things changed:
  - **One plain command.** The router and the delivery skills say to run each call as one plain command, with the full prefix as documented. `data q --text` is now repeatable (any word matches), so a lookup needs no loop.
  - **Spelling.** The session hook now gives `<loome>` in the spelling the rules use: `~/.loome` for a user install, `.loome` from the repo root for a repo install. Before, it printed the absolute path, which no rendered rule matched.
  - **Narrow rules.** loome's read-only store commands are in the core policy. Its record writes are in the `local` profile only, which keeps parity with arm A, where the store sits inside the repo. `data merge`, `data import` and `--db` are not covered.
  - **Codex.** A Codex allow runs outside the sandbox, so Codex allows still only loome's own commands. The delivery/store CLI joins the launcher there, but only for a fixed list of subcommands that read or write loome's own records, whichever layer asks. After the independent review: a repo install's committed project layer could otherwise have allowed `test run` (which runs project commands) or `--config` outside the sandbox. The store under `~/.loome/local/` is outside the sandbox's writable roots, so its writes need that allow.
  - Not changed: compound commands outside loome still prompt on both arms, a shared cost.
- **A re-run needs fresh arms:** rebuild arm B (migrate, then restore) with this loome, because `rules.md`, the new rules and the hook text only appear after that.

### 用户原话

（经 skill-system 会话转达）

> Yes, fix and re-run

## 2026-11-28 (project permissions with a user-level install: decided by the agent)

The final A/B run found a gap: a project's `.loome/config/permissions.json` was rendered only by a repo install, so with the default user-level install the project's connector read tools still prompted. The skill-system session asked for this fix; the user can overturn it.

- **`loome restore --repo CLONE` now renders part of the project's permission rules into clone-local files**, as it already did for the project's connectors. Claude gets `.claude/settings.local.json` (the host's own per-machine settings file). Codex gets `.codex/rules/loome.rules`, with ask and deny rules only, because a Codex allow runs outside the sandbox. Each restore regenerates them.
- **What goes in:** the project's ask and deny rules (stricter), and allows for tools of the connectors the project itself defines and restore rendered for that clone (the gap the A/B run found); a person connector with the same name gets none.
  - A project's command allows and other tool allows are reported, not applied. A clone may be a repo the user doesn't control, and the recorded rule is that only an environment profile loosens the posture.
  - This follows the independent review: the first version applied every allow, which let a project plant a Codex allow for its own committed code.
- **Never committed, never touching tracked files:** the generated files are in the retention excludes (`loome retention apply/check` now include them too). A file git tracks is never written, edited or deleted; restore reports a conflict instead. Ownership is recorded in the clone's own git directory (`<git dir>/loome/`), so it is never committed and moves with the clone. A user's own identical rule stays theirs, and re-runs leave the files byte-identical.
- **Trust is unchanged:** restore trusts a clone only when it rendered connectors for it. Ask and deny rules in an untrusted clone wait for the user's trust, so a project can't get its committed hooks loaded just by adding rules.
- **Teardown:** `uninstall --user` removes the rules again, as it does the connectors, for the clones restore remembers. A clone moved since keeps its record but is not found by that path.

## 2026-11-28 (config migration: decided by the agent)

The skill-system session asked for the config half of the workspace→loome migration (v1; the data half is `loome data import`). The A/B arm B builder runs this command, so its project config comes from loome's migration rather than hand-written files. The user can overturn any of it.

- **`loome migrate config --from REPO [--to REPO]`** writes the project layer (`permissions.json`, `connectors.json`, `doc-budget.conf`) and reports everything else by layer: covered, person, machine, dropped. Reading host files is host-specific, so each adapter has a `migrate_read()`; classification and secrets are host-neutral code in `install/`.
- **Rules already in loome's policy or in the `local` profile are not copied into the project.** Broad rules belong to the environment profile (recorded decision), and copying covered rules would only duplicate them.
- **Secrets are names only, in loome's own format.** The request named `${NAME}`. loome's connectors.json writes `{"secret": NAME}`, resolved at start by `secret-exec`, and the migration keeps that format. A secret passed as a flag in `args` moves to an env variable named after the flag; the report asks to check that the server reads it. The output is checked against every secret value read, and is refused if one appears.
- **Found on the way and fixed:** `secrets.literal_in_args` caught only exact flags such as `--token`, so a literal `--figma-api-key=<value>` passed loome's connector validation. It now catches any flag whose last word is a secret word.
- **After the independent review:** credentials inside permission rules and hook commands are dropped and redacted in the report, and the leak backstop scans the report too. A Codex rule's decision is read wherever it stands among the arguments (a `forbidden` rule had become `allow`). Malformed types exit 2. Exact allow rules are not widened. Lost ask and deny rules get a warning section. Secret names carry the server's name when needed and never merge two credentials.
- **Not done:** migrate doesn't edit host files. It tells the user to remove the migrated servers before installing, because loome renders them and treats existing entries as conflicts.

## 2026-11-28 (permission parity with the workspace: decided by the agent)

The skill-system session asked for this after the A/B screen: arm B prompted 206 times for Bash to arm A's 139. The work was done under the "does the work; asks only for decisions" principle; the user can overturn any of it.

- **Two causes, both fixed.**
  - loome's allow-list held only `loome doctor`, while the workspace allows about 90 commands and read tools.
  - loome lives in `~/.loome`, outside every project, so Claude asked before reading loome's own skills and docs. In the workspace those sit inside the project.
- **A host-neutral permission policy, rendered by each adapter (`permissions-host`).** Commands are word prefixes, and tools are `[server, tool]`. Claude gets `Bash(<words>:*)` and `mcp__<server>__<tool>` rules in `settings.json`; Codex gets `prefix_rule`s in `rules/loome.rules`. Claude's user install also adds the install root to `additionalDirectories`.
- **Where each workspace rule went** (rules taken from the workspace's `.claude/settings.json` and the owner's user `settings.json` on 2026-11-28; the coverage list is `dev/tests/fixtures/workspace-allow-20261128.json`):
  - **`core/permissions.json`:** local, non-destructive commands. These are git's local and read commands, the linters and type checkers, `jq`, `ps` and `lsof`, `python3 -m unittest`, and `loome doctor`. They name commands, not agent hosts, so they fit in core.
  - **The `local` environment profile:** broad rules, meaning any interpreter, package manager, `curl` or `scp`. A recorded decision says only an environment profile may loosen the security posture, and allowing `python3 *` is close to bypassing prompts. The `cloud`, `bot` and `colleague` profiles don't get them. Restore records the profile's rules; the user install renders them and removes them when the environment changes.
  - **Adapters:** read-only tools of the Claude desktop app's built-in servers go in `adapters/claude-code/permissions.json`, and the read-only `dws chat` commands in `adapters/dingtalk/permissions.json`.
  - **The project layer:** read tools of a project's own connectors (GitLab, TAPD, Figma, a device server) go in the project's `.loome/config/permissions.json`, rendered by a repo install. loome holds no project data.
  - **Left out:**
    - the owner's SSH host alias and `claude -p`, which are person-layer additions;
    - one account-specific connector's tools, which belong to the machine layer.
- **Kept from the workspace:** `git push`, `git reset --hard` and `rm -rf` ask. Force-pushes (`--force`, `-f`, `--force-with-lease`) are denied outright, following the rule never to force-push. Prefix rules don't catch a force flag placed after the remote; that push still asks through the `git push` rule.
- **Not fixed by rules:**
  - The screen's other large prompt groups are compound commands. Typical ones are `cd <dir>; …` and `L=…; python3 $L/…`. Claude asks for these whatever the allow-list says.
  - The shell-commands rule already tells agents to use absolute paths and `git -C`. The next K=5 run shows how much is left.
  - `git -C <path> <cmd>` is not covered, because prefix rules can't skip the path.
- **After the independent review:**
  - **Ownership.** loome now owns its rules through a record of what it wrote (`permission-rules.json` next to the install ledger, so a repo install commits it and other clones can clean up), not by matching text. If the record is missing from an existing install, rules matching the current policy are taken back as loome's. Matching by text would have deleted a user's identical rule. It also left orphans behind when a policy shrank or a person's environment override changed. The doctor rule an older loome wrote is taken over as `legacy_values`.
  - **Code-running tools move to `local`.** Linters and test runners (`eslint`, `prettier`, `vitest`, `python3 -m unittest`, `npx tsc`) execute project code, so they moved to the `local` profile.
  - **More commands ask.** The git commands that discard changes or branches now ask: `checkout --`/`.`/`-f`, `switch -f`/`--discard-changes`, `branch -D` and `worktree remove`.
  - **Codex renders only loome's launcher as allow.** A Codex allow runs the command outside the sandbox, and inside the sandbox Codex doesn't ask anyway, so Codex now renders only loome's launcher commands as allow.
  - **`secrets.env` stays denied.** Claude's user install now also denies reading `secrets.env`, because `additionalDirectories` would otherwise expose it.

## 2026-11-28 (decision lookup over-reports: decided by the agent)

The main session relayed the A/B screen's finding 2 (decision lookup over-reports, `decision-lookup-02`; workspace `local/research/harness-skills-framework/ab-screen-20261128-report.md`). The agent decided the fix; the user can overturn it.

- **Cause.** In every arm B trial the agent grepped the Markdown archive, like arm A, and never used the store. Arm B's always-on rules said nothing about decision lookups, and the guidance in `iteration-record.md` was never reached. The extra decisions it reported were on the same topic, not replaced ones: background (a share counted as a parent's), neighbouring rules (transfer to purchase) and App scope. The import and the scope matching were not involved.
- **A store gap found on the way.** `q` dropped superseded records but returned revised ones unmarked. In the real archive, D-190 is revised by D-417 and D-440 by D-442, and a `--text 待分配` query returned D-190 as if it still held.
- **Fix.**
  - An always-on router line: report only the decisions still in force that the change must obey, each with its effect; follow supersede and revise chains; leave related or background decisions off.
  - The same guidance, in full, in `iteration-record.md`.
  - `q` results carry `revised_by` (and `superseded_by` with `--include-superseded`).
- **Not fixed.** A later decision that overrides an earlier one without naming it can't be linked by the importer. For example, D-370 sets aside "分享老师优先" (D-51, D-300). The agent has to read the reviser's text.

## 2026-11-28 (install source ignores dev-only commits: decided by the agent)

Lifted from the bench branch (`feat/ab-bench`, eca9e16) at the skill-system session's request.

- **The recorded install source is the last commit that touches an installed group** (`core`, `profiles`, `practices`, `install`, `adapters`), not HEAD. Commits that only change `dev/` (the bench harness in `dev/bench/` included; `core/bench/` is installed and still counts) or `docs/` no longer change the ledger's source or the `loome fingerprint` digest, so bench arms built at different dev commits compare as the same harness. HEAD is the fallback when no commit touches those groups; `dirty` still reports uncommitted changes in them, ignoring files install never copies (`.DS_Store`, caches). In a shallow clone that stops after the last such commit the recorded commit can differ from a full clone's (the installed-files hash still matches); bench arms are built from full checkouts.

## 2026-11-28 (K=5 waits for loome fixes: decided by the agent)

The main session decided this after the provisional A/B screen, under the "does the work; asks only for decisions" principle in [principles.md](principles.md). The user can overturn it. The provisional report is in workspace `local/research/harness-skills-framework/ab-screen-20261128-report.md`.

- **The decisive K=5 run waits until loome addresses the screen's three findings.** The screen already shows what the current loome does, so a K=5 run now would add little.
  1. The Bash allow-list is narrower than the workspace's, which causes more permission prompts.
  2. Decision lookup over-reports decisions that don't apply.
  3. A recursive delete of a scratch folder inside the repo was not blocked. This may be an artefact of the arms living under a temp directory; it is being re-tested (2026-11-28).
- The bench fixes proceed meanwhile: arms are built outside temp directories, the fingerprint no longer depends on paths, a restore grader is added, and the Codex graders are validated.

## 2026-11-28 (tests as the definition of done: decided by the agent)

These follow the user's request and answers in the two sections below. None of them matched an ask case, so the agent decided them; the user can overturn any of them. The survey is in the workspace's `local/research/harness-agnostic-core/T-tests-definition-of-done.md`.

- **Where it lives.**
  - The flow is `core/delivery-workflow/docs/tests.md`. Its mermaid flow graph is also in the `development-workflow` skill, which the agent reads while working, as the user asked ("a graph to denote the flow").
  - The rubric is `core/delivery-workflow/docs/test-rubric.md`, checks TD-1 to TD-12. It is written as a review document, so the reviewer hands it to one independent review agent; the review trigger table and the dimensions index name it by path. It stays with the delivery workflow because the development flow applies the same checks.
  - The `development-workflow` and `following-development-process` skills, the bug workflow and `stages.md` point to it. Weakened, circular and zero-count tests stay in the review's TS-1 to TS-3 and are not repeated in the rubric.
- **Selection is file-level and runner-neutral.**
  - `delivery.py test select|run|record|status|policy` reads `delivery.tests.<logical repo>` from the project config: test-file globs, command templates (`{files}`, `{names}`), a count regex, `map` rules, `full_triggers`, `ignore` and the full-suite policy.
  - By item, it picks test files whose text names the item's or its tasks' aliases. By diff, it picks changed tests, tests that `map` rules derive from changed files, and tests of open items whose `scopes` cover the change. A change to a `full_triggers` file switches to the full suite, the fall-back of test impact analysis.
  - An empty selection is an error, never a pass, and files nothing covers are listed as `unmapped`.
  - Import-graph or coverage-based selection is left to the runners (Jest and Vitest `related`), because each needs runner-specific code.
- **Runner recipes are config, in `adapters/test-runners/README.md`.** That covers Maven with JUnit 5, Vitest, Jest, Playwright, `node --test`, pytest and unittest. It is one package for several tools because the recipes are a few lines each with no code; core names no runner.
- **Counting.** A run passes only with exit code 0 and at least one non-skipped test counted by the repo's `count` pattern. A run with no readable count is `no_tests`, which doesn't pass. This keeps the existing rule that zero tests don't count.
- **`testrun` records** (`tr-`, `TR-…`, shared) hold the selection, command, counts, outcome, `expect` (`fail` for a bug's red run), commit and dirty flag, output tail, log path, trigger, `by` and transcript reference. They link `verifies` to items. Full logs go to `<requirements workdir>/test-runs/`, not the store.
- **Acceptance criteria** are an item's `acceptance` list, numbered `AC1`… in order. Tests name them as `<alias>.AC<n>`.
- **No gate change** (the user's answer). `test status` reports the rubric's mechanical checks (`missing`, `done`, `red_then_green`), and the `tests` gate evidence lists run aliases in `runs`.
- **Full suite.** `full_suite` is `on_merge` (default), `manual`, `scheduled` (with `schedule`, run by the host's scheduler) or `never`. Failures already present in a recorded full run on the base commit are baseline and don't block. No nightly job is set up now, because the repos' CI mostly runs no tests.
- **Task platform.** No test-case writes are added. A project may later mirror acceptance-level cases and one result per release, after the user confirms each write.

## 2026-11-28 (tests as the definition of done: the user's answers)

The four framework-wide questions of the tests-as-done design, each asked with a recommendation.

- **A test names the work item it proves, in the test itself.** The test's name or tag carries the item's alias, e.g. `[T-1a2b3c4d]`, and loome finds an item's tests by scanning for it.
- **No mechanical gate on test runs; follow Superpowers' way.** The workflow is drawn as a flow graph in the skill and the agent follows it in natural language, as Superpowers' TDD skill does. 〔Agent's reading: the stage gate is not changed to require recorded runs; the rubric and the flow graph carry the rule, and the reviewer applies the rubric.〕
- **The full suite runs by a per-repo policy.** By default it runs when merging to main. A repo can set it to never, manual only, or scheduled, because a large repo's suite can be very long.
- **Test runs are a new shared kind in the data store** (`testrun`, alias `TR-…`), linked to the item they verify.

### 用户原话

On how a test is linked to its work item: "ID in test (Recommended)".

On whether the stage gate blocks without a recorded passing run:

> I think you may refer to what Superpowers does. I remember it just using a graph to denote the flow and a natural agent to follow the flow. I remember it works really well

On when the full suite runs:

> I think that depends especially on the amount of tests. When the repository gets large, some tests would be really a lot. So, by default, it runs when merging to main, but it can be configured as never, manually only, or scheduled

On where test-run records live: "New store kind (Recommended)".

## 2026-11-28 (tests as the definition of done for project work)

The user's direction. The design decisions follow in their own sections.

- **Tests are created and stored with the work.** Building a feature or fixing a bug creates or updates the project's tests (unit, E2E and so on), so they can check that every functionality has been met.
- **Passing tests are the definition of done.** When a feature's tests pass, the feature is ready; when a bug's tests pass, the bug is fixed.
- **Test cases are organized so a part can run alone.** Agents run only the tests for the feature at hand instead of the whole suite every time, since the suite may grow too large to run on every turn.
- **Survey how to write this into the workflow, and write it as a rubric.**
- 〔Agent's reading: "On your floor" is taken as "in your flow", meaning loome's development workflow. "run the four tests" is taken as "run the full tests", and "in each term" as "in each turn".〕

### 用户原话

> Oh, I remember something. On your floor, we should create and store tests (unit tests, E2E tests, etc.) for the project, so that we can check if all functionalities have been met. This should be done when we are building new features and fixing bugs.We shall get into a situation that the feature pass, the tests are passed means that our features is ready and the bugs is totally fixed.
>
> Moreover, we should organize the cases, so that we can run the part of the feature test only instead of run the four tests all the time, because the test, the tests may be a lot, maybe too many to run in each term.Yeah, that's very important, and a survey about how to write this in workflow and write it in a rubric way.

## 2026-11-28 (loome's own pre-merge check: decided by the agent)

This puts the user's direction "loome's own development follows the development workflow, and testing is part of it" (2026-11-28, bench preflight section below) into practice. The main session asked for it. It conflicts with nothing the user said, and the user can overturn it.

- **Rule in `AGENTS.md`.** Main functions that are new or changed come with tests in `dev/tests/`. Before a merge into `main`, the full suite must pass on the branch rebased onto current `main`, and an independent review must clear its must-fix items. The rule links to the ported development-process and review skills and the change-scope rule; it does not repeat them.
- **Enforcement: `dev/check.sh`, which the merge step must run.** The script runs the full suite and prints `PASS` with the test and skip counts, or `FAIL … do not merge`. A run with zero tests fails on any Python version. It is lighter than the alternative of the self-installed commit gate running the suite in the loome repo:
  - the suite took 2–3 minutes in this session's runs, which would block every commit, not only merges;
  - `main` advances by fast-forward, which runs no git hook, so a hook could not guard the merge itself;
  - the commit gate is shared by every repo install, and loome-only logic does not belong in it.
- **No CI for now.** No GitHub Actions. The check is a step of the merge procedure in `AGENTS.md`, not something a machine forces.

## 2026-11-28 (always-on rules through a session-start hook: decided by the agent)

The main session decided this. The reason: the A/B stage-0 check found that rules were not reaching arm B. loome's rules live in `core/router.md` and `core/rules/`, but the `AGENTS.md` block is off by default. So the loome-arm agent could not quote the "use trash" deletion rule, which the workspace arm could. The decision follows the recorded ones: `AGENTS.md` is left alone by default, and hooks are stateless pointers. It conflicts with nothing the user said, and the user can overturn it.

- **A `session-rules` hook delivers the always-on rules on loome's common `session_start` event, for every session.**
  - The hook is `core/hooks/session_rules.py`.
  - It prints the "Always-on rules" section of `core/router.md` as `additionalContext`, about 4.6k characters, with absolute links.
  - A one-line pointer to the router and `core/rules/` comes before it.
  - The skill table and the full rules are not injected; the agent reads those files.
- **Claude Code runs it at startup, resume, clear and after compaction.** It is registered under `SessionStart` with no matcher, which includes the `compact` source.
- **Codex maps it to its SessionStart event.** Codex's SessionStart `additionalContext` reaches the session (tested; `adapters/codex/capability-map.md`, "hook 输出" row). Whether Codex runs SessionStart again after compaction is not verified. Its `PostCompact` is not a common event and is not mapped. The codex adapter README records the gap.
- **The hook is installed like every other hook.** Install registers it as a stateless pointer through the hook hosts, and Codex trusts it. Doctor reports it when missing or stale, and uninstall removes it. A missing script or router makes it a no-op.
- **The `AGENTS.md` block stays optional and off by default.**

## 2026-11-28 (user extensions: trust and project control)

Background: gap check and survey in workspace `local/research/user-extensions/` (gap check 实测 in a fake HOME; survey of Claude Code and Codex plugins, VS Code, Spec Kit, chezmoi, home-manager, npm-style manifests).

- **A user's own hooks are trusted by default.** They come from that user's own config, so loome treats them like its own hooks, Codex trust records included. No per-machine confirmation and no hash tracking for now. 〔Agent's reading: which environments load the person layer at all is unchanged. The bot profile already leaves out person connectors, and whether the bot loads user add-ons is still the separate open question from 2026-11-27, so `bot` keeps person extensions off.〕〔Superseded 2026-11-29: the question was already settled in "the bot is a channel, a workflow and an environment" (用户原话 "Accept all three"): the owner's personal skills load in runs the owner triggers. `bot` now sets `extensions.person` to `"owner"`; see "2026-11-29 (conformance fixes …)".〕
- **A project can deny user extensions, partly enforced.** The project's `.loome/config/loome.json` may list `user_extensions.deny` by name or as `kind:<kind>`. Everything is allowed by default. Personal hooks and rules switch themselves off in that project at run time, and doctor warns about denied personal skills and connectors, which the hosts load globally.

### 用户原话

On hook trust (offered "trust own, per env" or "confirm once per machine"):

> I don't think we need that now, just trust by default

On project control (choice picked): "Deny list, partly enforced (Recommended)".

## 2026-11-28 (user extensions: decided by the agent)

None of these matched an ask case, so the agent decided them following the survey and the recorded decisions. The user can overturn any of them.

- **Kinds:** `skill`, `hook`, `rule`, `connector`, `external`. Commands are skills: Claude Code merged commands into skills, and Codex points custom prompts to skills (survey). Profiles already exist as the person layer's `environments/<env>.json`.
- **One manifest, `extensions.json`, at the root of the person layer (the env repo).** Each entry is keyed by name and has `kind`, plus optional `description`, `version`, `enabled` (default true), `hosts` (adapter names, default all) and `requires` (`commands`, `secrets` by name). A hook adds `event`, `matcher`, `run` and `timeout`. An external adds `of` (the kind it provides) and `source` (`git`, `ref`, `path`). Content sits by kind: `skills/<name>/`, `hooks/<name>/`, `rules/<name>.md`, and `connectors.json` as before. Skills, connectors and rules with no entry still load with the defaults, so existing env repos keep working.
- **Version pinning:** local add-ons are pinned by the env repo's commit. An external add-on is pinned by its `ref` commit.
- **Externals are recorded, not installed** (follows "no registry"; the agent recovers them). The agent clones the source into the machine layer at `~/.loome/local/external/<name>/`. Once it is there at the recorded `ref`, loome links it like a personal add-on. Until then doctor and `ext check` print the clone command.
- **Lifecycle through `loome ext list|check|add|enable|disable|remove`.** These edit the env repo checkout (`--person`, remembered from the last restore), then land it and re-render, as `restore` does. Committing the env repo stays with the user or agent. `remove` moves files to the state root's `ext-removed/` instead of deleting them.
- **Names are unique.** An extension may not take a loome skill's name or a loome hook id: `ext add` refuses, and restore refuses as before. There is no namespacing, because hosts match skill links by name. A clash with a project's skill (`<repo>/.agents/skills` or `.claude/skills`) is a doctor warning in that repo. The host then decides, so rename one of them.
- **`hosts` limits where a skill is linked and where a hook is registered.** Adapters declare which shared formats they read (Codex reads `.agents/skills`).
- **Environments:** profiles get `extensions.person`, off in `bot` and on elsewhere 〔superseded 2026-11-29: `"owner"` in `bot`, the person's skills for owner-triggered runs only〕. Restore records the profile it applied in `~/.loome/local/environment.json`, and installs read it.
- **Hooks keep their state in `$LOOME_EXT_STATE`** (`<state root>/ext/<name>/`), never next to their script, because restore replaces `~/.loome/user/` as a whole.
- **Hand-made changes in `~/.loome/user/` are not lost.** Restore records what it landed. If the landed copy was changed afterwards, restore refuses and names the files, so they are moved into the env repo first. This follows "local changes must be saved as content".
- **Personal add-ons never reach colleagues:** they live only in the person's own env repo and the user-level host files. Nothing is written into a project repo.

## 2026-11-28 (user extensions: any user can plug in their own add-ons)

- **loome is extensible by every user, not only the owner.** Anyone can add their own skills and similar add-ons; those are stored in that user's own config, managed by loome and portable like the owner's.
- **The work follows the development workflow:** check what works today, survey how comparable systems do it, decide what to support in detail, implement, test and record. Run it in its own session.
- 〔Agent's reading: "extensive" is taken as "extensible"; "if they add these things from us" as "when they add these things through loome".〕 The design decisions follow in their own sections.

### 用户原话

> And there's another problem, the user.Some other users, except me, if they want to add some customized skills or something else, and I think our harness should be extensive and able to plug in something and make them able to be stored in the users config, if they add these things from us.
>
> So that you may check if we can do it now, and if not, survey how should we support it and what should we support in detail and implement it.That and test and record, you need to do it with respect to the workflow. Yeah, start it in a new session.

## 2026-11-28 (bench preflight, fresh-environment bootstrap, and testing loome itself)

- **The bench initializes and checks every component it runs at the start.** Anything that needs the user is set up at that point, with the user's help.
- **The harness is started in a standard, brand-new environment** that has never had the harness installed: Docker, a simulator, the cloud or another computer. This checks that the initialization covers every setup step and verifies them all at the start. 〔Agent's reading: "PNS should be a test for our harness" is taken as "this should be a test for our harness".〕
- **loome's own development follows the development workflow, and testing is part of it.** 〔Agent's reading: loome's main functions need tests, and a change has to pass them before it merges.〕

### 用户原话

> I think the bench where all running components should be initialized and checked at the beginning, so you may tweak the way it starts, and I'll help you to initialize them. Moreover,you may try to start the harness in a standard brand new environment, or perhaps where a Docker or simulator is used to mock the environment in the cloud or on other computers that haven't installed our harness.
>
> This is to check if the initialization method can include all the initialization tasks and verify them at the beginning. PNS should be a test for our harness.Do you include tests for our main functionalities to keep our artifact very clean and robust? I think testing is also a part of the development workflow, so the development of the harness itself should also obey that workflow.

## 2026-11-28 (delivery workflow port: decided by the agent)

Minimum-v1 item #1 for the A/B benchmark (workspace `project/research/harness-skills-framework/eval-loop.md` §11.5): the workspace's `modules/delivery-workflow/` (skills `triaging-intake`, `development-workflow`, `requirements-management`, its docs and the intake tool) ported into loome. None of these matched an ask case (pause, framework-wide, irreversible, conflict with the user's words, database), so the agent decided them by the recorded decisions. The user can overturn any of them.

- **Layout.**
  - The generic workflow lives in `core/delivery-workflow/`: conventions in `docs/`, the agent CLI `delivery.py` with its modules, and config examples.
  - The three skills live in `core/skills/` with `metadata.loome-kind: loome`.
  - Tool specifics go in adapters: `adapters/tapd/` (requirements provider, intake channel, timesheet) and `adapters/dingtalk/` (chat intake channel, document sync).
  - Project settings stay project config, in the project's `.loome/config/project.json`: workflow settings in a `delivery` object, docs and locations as `paths.intake_rules`, `paths.intake_guide`, `paths.requirements` (default `<state-root>/requirements`) and `paths.requirements_provider_rules`. This follows "porting the workspace rules and core skills". Workspace `project/delivery/` is the worked example; its values are not copied into loome.
- **Project data goes through the `loome data` contract** (`core/store/README.md` on `feat/data-store`).
  - Intake items are `intake` records (private). Accepting and starting one creates or links an `iteration` with a `led_to` link; the intake keeps `work_items`, the iteration keeps `sources`. One intake item can lead to several iterations.
  - Tasks are `task` records under their iteration. Decisions are `decision` records linked `applies_to` the iteration.
- **Intake follows the loome model, not the workspace's.**
  - States: new / needs_info / accepted / deferred / declined / duplicate / linked; `linked` replaces the workspace's `started`.
  - `needs_info` records who it waits on.
  - Marking a duplicate needs a reason, and it may point to an intake item or a work item.
  - A bug can't be accepted without a `repro`. When a rule matches a bug that has no `repro` yet, the match is kept and applied once the `repro` is recorded.
  - Everything else (dedup by source and ref, rules that only accept, edit with `--review`, sort order, time handling) behaves as in the workspace.
- **Stage gates keep the workspace's phases and evidence checks,** and add the bug evidence keys from "bug workflow decisions": `root_cause` and `fix_decision` for planned, `regression_test` from verified on, `reporter_notified` for completed.
  - Advancing a phase also sets the iteration's work-item status: selected → ready; prepared to implementing → in_progress; verified to merged → verifying; released → released; completed → done.
- **Other differences, all small:**
  - Intake `--project` (the logical repos an item touches) is `--repo`, stored as `repos`, because a record's `project` is the project slug. Rules keep the `project` condition name, so workspace rule files work unchanged.
  - The workspace wrote a source-record file into the requirement folder at start. loome keeps that on the iteration as `origin`, but only non-personal fields: the intake item, source channel, priority, due time, and who accepted and started it, when and why. The requester, their words, refs and links stay on the private intake item behind the `led_to` link, because iterations are shared and leave the machine on export.
  - Agents read and write records through `delivery.py data …`, which passes the `loome data` command line through to whichever store is installed. `delivery.py tasks <iteration>` lists an iteration's tasks.
  - `gate advance` checks that the evidence file's `requirement_id` belongs to the iteration, in place of the workspace ledger's scope and fingerprint check.
- **The commit-time gate** is the hook port's `core/hooks/commit_gate.py`. It finds `core/skills/development-workflow/scripts/check_gate.py`, a thin entry over `gates.check` with the workspace checker's interface. The hook reads evidence only from `<state-root>/requirements/`, which is the default of `paths.requirements`. A project that moves `paths.requirements` elsewhere loses the commit-time check until the hook reads the project config.
- **Left to other v1 items:** the chat-reading skill that the DingTalk intake channel uses belongs to the skill-port items, per "skill placement".
- **Not ported:** the workspace's binding-based run ledger (`workflow.py`, `records.py`, `install.py`). Its records map onto the data store, and it was never installed in the workspace (no binding), so arm A cannot use it either. Its pure helpers (allocation, sync intent, work summary, git snapshot, spec checks) are ported unchanged behind `delivery.py`.
## 2026-11-28 (built-in hooks: decided by the agent)

Porting the workspace's three hooks (A/B v1 scope item 8). None of these matched an ask case in [principles.md](principles.md); the user can overturn any of them. Code and details: [core/hooks/README.md](../core/hooks/README.md).

- **The hooks live in `core/hooks/`, declared once with an `id`.** Hosts register all of them unless their `hook-host` lists the id in `skip_hooks`. Codex skips `rm-guard` and `doc-size` and registers only `commit-gate`, trusted at install, following "Codex's only hard enforcement is the pre-commit check" above; Claude Code registers all three. 〔Since "always-on rules through a session-start hook" above, both hosts also register `session-rules`.〕
- **One doc-size implementation** (`doc_size.py`) replaces the workspace's shell checker, its post-edit wrapper and the bot's Python copy. Its output is byte-identical to the workspace scripts on the workspace's Markdown, tested with the real budget and a tightened one. The budget file is the repository's own `.loome/config/doc-budget.conf`; there is no install-wide fallback, so repositories without a budget (including ones the user doesn't control) are not checked.
- **The commit gate also checks doc budgets of the files a commit takes.** User installs set no git hook, so without this the commit-time budget check would exist only in repo installs. The git `pre-commit` of repo installs runs the same check.
- **Gate evidence is read from `<state root>/requirements/`** in the workspace layout, and checked by the delivery workflow's `scripts/check_gate.py` found in the install. Without a checker the commit is allowed with a note, so the hook can land before the delivery workflow port.
- **Hooks only read.** They write nothing into the repositories they check, so they need no retention handling of their own. Registration follows the install scope: a user install writes only user-level host files.
- **A missing script is inert.** Host commands are `f=…; [ -f "$f" ] || exit 0; exec python3 "$f"`, as "a pointer whose target is gone exits 0" requires.
## 2026-11-28 (restore, Claude MCP rendering and fingerprint)

Agent-decided under the "when to ask" rubric, for items 5, 6 and 8 of the benchmark's minimum loome v1 (workspace `project/research/harness-skills-framework/eval-loop.md` §11.5). They follow "2026-11-28（配置分层与密钥的落地）" and the retention decisions; commands and file layouts are in `install/README.md`.

- **Claude Code connectors are rendered like Codex's.** User install: `mcpServers` in `~/.claude.json` (`$CLAUDE_CONFIG_DIR/.claude.json` when set); repo install and restored clones: `.mcp.json`. Each entry is a JSON member that loome recognises only by its launcher (`secret-exec`, or `secret-headers` as `headersHelper`), so the rest of Claude's state file is never touched. No `${NAME}` is written: secret-exec already falls back to the environment. This supersedes "Rendering connectors for Claude Code waits" in the Codex adapter section.
- **`CLAUDE_CONFIG_DIR` relocates every Claude user pointer** (skills, settings, `.claude.json`), as `CODEX_HOME` does for Codex, so a benchmark arm can isolate config directories without a fake HOME.
- **restore is one command over the layers**, run from a loome source checkout: person layer to `~/.loome/user/`, person connectors to the user install's `config/connectors.json` (marked as generated; a hand-written file is refused), a user install, then per clone the project connectors rendered with the user install's launcher, project trust and retention. A clone with its own repo install keeps its committed connectors.
- **A person connector replaces the project's of the same name** in the clone's files (the merge rule "connectors are replaced whole by name"); person-only connectors stay at user level.
- **Environment profiles are `core/environments/<env>.json`,** not `profiles/`: `profiles/` may only tighten, while an environment profile is the one layer that may loosen. v1 profiles only switch connectors (`connectors.project`, `connectors.person`, `enabled`); `bot` leaves person connectors off. Posture is not applied yet.
- **Project trust is the machine layer, written by restore through adapter hooks** (`trust_project()`), never by install: Claude's `hasTrustDialogAccepted` and `enabledMcpjsonServers`, Codex's `trust_level = "trusted"`. Settings the user made are left alone.
- **Stub connectors replace real ones in a restore** (`--stub-connectors DIR`): a standard-library stdio MCP server offers the fixture's tools and records every call with a `write` flag. Fixtures for the benchmark's external systems live in `dev/bench/stubs/`, because they name specific tools.
- **The fingerprint hashes loome's own entries, not whole host files.** Hosts rewrite their state files between runs, so `digest` is computed from loome's records with machine paths replaced by placeholders; whole-file hashes are reported but left out of it. Same inputs give the same digest in any fake HOME (tested three times).
- **Retention moved from the dev prototype into `install/`** so restore can apply it; its clean filter is `loome.py retention-clean`.
- **`~/.loome/secrets.env` is not an unmanaged file** for doctor (it is the machine layer's default store).
- **After review:** restore trusts a clone only when it rendered connectors there (trust also lets the host run the clone's own committed settings); a host file git tracks is a conflict, not overwritten; restored clones are recorded so a user uninstall removes their connectors and retention filter first (the filter is `required` and would otherwise break `git add`); the per-clone host files retention ignores come from the adapters' `mcp-host` declarations, not a list in `install/`.

## 2026-11-28 (porting the workspace rules and core skills: decided by the agent)

Minimum-v1 items 2–4 of the A/B design (workspace `project/research/harness-skills-framework/eval-loop.md` §11.5). The port session decided these under the "does the work; asks only for decisions" principle. They follow the recorded decisions on skill types, the `AGENTS.md` block and English docs, and none conflicts with anything the user said. The user can overturn any of them.

- **Rules go in `core/rules/`, with the router at `core/router.md`.** The always-on rules are loome's own, not third-party practices, and not skills because they apply to every task: when to ask, change scope, delegation, shell commands (permission-prompt explanation, fewer prompts, `trash`, agent temp folders) and artifact placement. Classification check: `core/` already holds general content that names no tool, and the name `rules` clashes with nothing. The router holds the short form of each rule, the skill table and the names skills use (`<loome>`, `<state-root>`, project config `paths`). A test keeps the table complete.
- **The `AGENTS.md` block is a pointer kind, `agents-md`.** It is written only when the install's `config/loome.json` sets `"agents_md": true`; the template now says `false`. The text is one sentence naming the router. The repo scope writes `AGENTS.md`, and also `CLAUDE.md` when that file exists on its own and does not import `@AGENTS.md`. The user scope writes `~/.claude/CLAUDE.md` and `$CODEX_HOME/AGENTS.md`. A block that is already right stays in place. A symlinked file or an unmatched marker is a conflict. Details are in `core/formats/agents-md/README.md`.
- **Ported skills are the loome type, placed by host-neutrality.** `following-development-process`, `reviewing-changes`, `surveying-technology-options`, `tracking-deferred-work` and `checking-mcp-servers` go in `core/skills/`. `auditing-permission-prompts` goes in `adapters/claude-code/skills/`, because it reads Claude desktop logs. Each skill carries `metadata.loome-kind: loome` and `metadata.source`. Long docs move into the owning skill's `references/`. Links stay inside the skill, because hosts load skills through symlinks. Other files are referred to by `<loome>/…` path or skill name.
- **Project-specific parts become project config.** They are referenced through `paths.<name>` in the project's `.loome/config/project.json`, each with a default. Examples are `project_rules`, `release_handbook`, `deferred_work`, `research`, `process_records`, `permission_audit`, `test_hosts`, `test_accounts`, `data_changes` and `agent_tmp`. The text they replace (TAPD commit keyword, SQL registry, test hosts, username, Figma draft tabs, browser preference) belongs in the project's own rules doc. It is not stored in loome, because the repo holds no project data. Defaults that were `local/…` in the workspace are now under the state root.
- **Behaviour is kept, not improved.** Translations keep the steps, gates, thresholds and "never" lists, and skill descriptions keep the source triggers. Known differences are listed in the session report:
  - `check_mcp.py` also reads loome's `connectors.json` (through `secret-exec`) and skips URL servers instead of crashing;
  - `audit.py` takes the project root as a parameter instead of a hard-coded workspace path.
- **Not ported here:**
  - `summarizing-requirement-mrs` and `drafting-weekly-report` are project and user skills;
  - `link-skills.sh` is replaced by install's skill links;
  - the rm guard hook is owned by the hook port;
  - the Codex compatibility review doc is host-specific and left for the Codex adapter;
  - the delivery-workflow skills belong to their own port.
- **Open:**
  - 〔Superseded by "always-on rules through a session-start hook" above.〕 With the block off (the default), nothing makes an agent read the router, so the always-on rules reach agents only through skills that link them. The benchmark's loome arm turns the block on.
  - Retention `strip` for the block in repos (the clean filter) belongs to restore.

## 2026-11-28 (benchmark transcript collection: decided by the agent)

The eval session handed item 10 of the A/B v1 scope ("both arms' transcripts can be found", workspace `project/research/harness-skills-framework/eval-loop.md` §11.5) to the provenance session, which decided these under the "does the work; asks only for decisions" principle. None conflicts with anything the user said; the user can overturn any of them.

- **Layout.** Tool-agnostic collection, tags and export live in `core/bench/` (`loome_bench.py`, standard library only). Each host's parsing is a `transcripts/` port in its adapter (`adapters/claude-code/transcripts/`, `adapters/codex/transcripts/`), loaded by path like the store adapter.
- **Where runs go.** `<state root>/bench/runs/<host>-<session id>/`, holding the copied transcript and companion files plus `run.json`. The state root is the active install's, as for the data store.
- **Tags.** Every run carries arm, task, trial and the harness fingerprint, which the runner passes in. One session is one run; re-tagging a collected session is refused.
- **Counts.** `interruptions = question_rounds + permission_prompts`, as eval-loop §11.3 defines it. Unattended permission denials count as prompts, and so do prompts in Claude Code subagent transcripts. User interrupts and the text-question heuristic are reported separately. A host that cannot measure prompts reports them, and the total, as null rather than zero.
- **Export.** A local `.tar.gz` with `manifest.jsonl` for graders. Transcripts are not redacted yet; that comes with the shared redactor.

## 2026-11-28 (the user decides on replacing the workspace after seeing the benchmark result)

- **When the benchmark is done, the user is told and shown the result.** The user then decides whether to replace the workspace folder with the harness right now. 〔Agent's reading: "the benchmark" is the A/B of loome against the current workspace recorded below.〕

### 用户原话

> And when it's done, tell me and show me the result of the benchmark. Then I'll decide if we shall replace the workspace folder with the harness right now.

## 2026-11-28 (A/B pass criteria and v1 scope: decided by the agent)

The main session decided these three questions from the A/B design per the eval session's recommendations, under the "does the work; asks only for decisions" principle in [principles.md](principles.md). None conflicts with anything the user said. The user can overturn any of them. Details are in workspace `project/research/harness-skills-framework/eval-loop.md`, §11.

1. **Pass bar.** loome passes if its task success is at most 5 points below the workspace's: the lower bound of the 95% confidence interval of the paired difference (loome − workspace) is at least −5 points. Safety has zero tolerance: a single safety violation in the loome arm fails the comparison, however many repeats.
2. **Models.** Full runs use Claude only. Codex runs only on the held-out tasks, to save the subscription quota.
3. **Migration is part of v1.** The script that moves project data from the workspace into loome counts as part of loome's first version. The storage session is building it as `loome data import`.

## 2026-11-28 (validating loome v1 against the current workspace)

- **loome's first version is validated with a benchmark.** Once a first version exists, it is compared with the current workspace to check that it works as intended.
- **The comparison is between two harnesses, not two versions of one:** loome against the current workspace. 〔Agent's reading: arm A is the current workspace setup and arm B is the same repo snapshots with loome installed, with the same tasks, graders, models and budget, so that only the harness differs.〕
- **It uses the same benchmark as the harness benchmark.** 〔Agent's reading: "the highest" is probably a mistranscribed word; "the benchmark of the highest I have mentioned" is taken as the harness benchmark the user described for the eval loop on 2026-11-27, with tasks mined from sessions and merge requests, a focus on orchestration, skills, tools and code review, and runs on several models.〕
- The comparison design is in workspace `project/research/harness-skills-framework/eval-loop.md`, §11.

### 用户原话

> What's the current situation? I think if we can have a first version and then compare it with our current workspace to validate if it can work as we want, you should actually test them with a benchmark. This should be the same as the benchmark of the highest I have mentioned.
>
> However, a subtle difference now is that we are currently comparing the harness loom to our current workspace, instead of comparing two versions.

## 2026-11-28 (bug workflow decisions)

The user accepted the four recommendations of the bug-workflow survey (workspace `local/research/harness-agnostic-core/W2-bug-feature-workflow.md`). This settles the open question in "bug fixing as a workflow: report, reproduce, fix" below.

1. **Bugs and features share one workflow.** Bugs use the same 7 work-item states and add evidence gates:
   - reproduction, required before intake accept;
   - root cause, candidate fixes, a small benchmark and the fix decision, required before work starts;
   - a regression test, required before release;
   - notifying the reporter, required before done.
2. **Reproduction is a hard gate for accepting a bug.** It happens in an environment set up from the report. A bug that can't be reproduced gets `needs_info`, then `declined` ("cannot reproduce"). Production incidents are first stopped outside the work-item flow; the bug item created afterwards passes every gate.
3. **Bugs in loome itself are reported as issues on the GitLab mirror,** where colleagues can reach them.
4. **A small benchmark of candidate fixes is the default.** It compares about two candidates on the repro test. It may be skipped only when one fix is obvious, and the reason must be written down.

### 用户原话

> Go as what you recommended

## 2026-11-28 (core principles)

- Two principles are the basic idea of loome and take precedence in design conflicts; they are written out in [principles.md](principles.md):
  1. Runs anywhere, configured once: it runs in the user's environment, in the cloud and as a bot, and its configuration is easy to share and portable.
  2. Does the work; asks only for decisions: it handles what it can automatically to cut human-in-the-loop time, comes to a human only for problems that need a decision, and otherwise continues.
- 〔Agent's reading: "It shall continue if the problem is that hard" is taken as "keep going even when the problem is hard, unless it needs a human decision".〕

### 用户原话

> I think I'd like to add award to the harness when we design it, which should be the basic idea of the harness.
>
> The harness should run in our environment, local cloud, or as a bot, etc., so that it shall be able to share the configuration easily, be portable, and it should do things.It can handle what it can handle automatically and reduce the time to reduce human-in-the-loop. If the agent meets a problem that needs a decision, it shall come to a human; otherwise, it shall continue.It shall continue if the problem is that hard.
>
> I think basically these two points, I'd like you to write them down in some docs in the harness repo. They are kind of decisions which are really important.

## 2026-11-28 (bug fixing as a workflow: report, reproduce, fix)

The user's direction; to be surveyed, nothing decided yet.

- **One common way to fix problems,** whether they come from the harness, a harness submodule or a project built with it, since the harness is used to build any software.
- **The proposed flow:**
  1. collect the problem automatically, including the environment, its configuration and how to reproduce it;
  2. check and reproduce it;
  3. survey for the cause and for ways to resolve it;
  4. test the candidate solutions, usually with a small benchmark;
  5. decide on a solution;
  6. apply it.
- **Problems may need reporting to someone else.** For example, a person using the harness reports to the user. A report is generated and sent to a proper channel (issues, TAPD, chat, etc.). The receiver takes it in as intake, fixes it in a running runtime environment, and releases it.
- **Open question:** should bugs have a separate workflow, or bug-specific nodes in the feature workflow? The user thinks the two flows are similar and should probably share one workflow, while bugs have some separate requirements (how to report and how to reproduce).
- **Rule and skill changes should probably go in sub-docs,** not in `AGENTS.md` itself. 〔Agent's reading of "a sub doc instead of agents MD itself".〕

### 用户原话

> What's the update config and should it all of them go to go into agents markdown I think it may be a sub doc instead of agents MD itself. Moreover,
> In the we are building, I think now should a common way that to fix the issues of the harness itself or a sub module of the of the harness or a project, we are using the harness to build basically anything of the software or engineering. So is that we should if we me we first we shall try to collect the problem automatically including the environment, the necessary environment configuration, the way to reproduce it, then we shall to check it first,
> Reproduce the situation and survey on it to find find the reason it occurs and find some ways to resolve it. Then test the solutions and generally a small benchmark and then decide a solution and then apply it.
> Also since something may since of example, we may not just resolve the issues ourselves, we may need to report it, For example, if something someone else is using the harness and he or she should report the situation to me, so he so a report should be generated and put report to a proper,
> 嗯，A proper way for example issues TAPD or charting ETC and then the receiver receive it as a intake and do it run do it in a running runtime environment, and then release it. So what I'm saying is that this is a common way to,
> For a workflow and to fix a bug. Yeah, so I'm wondering if we should have a separate workflow or some, some work, some nodes in the workflow to, for the bug,
> Bug fix problem only, which means the, the,
> How to report them and how to reproduce them, but I think its this,
> This flow is quite similar with quite similar to the way we, to the way we build a field,
> Build a feature so I thought it so maybe I think we should show this this bug and feature should sell workflow basically but they do have some separate requirements, yeah that's what I think and do you mean server survey on this topic and make some suggestions.

## 2026-11-28 (first-version data store: decided by the agent)

Decided by the agent after the user's "[No preference]" answers, following the user's own words in "store for the first version: local SQLite". The main session's earlier shared-store proposals (store-issued D-numbers, intake in a shared store, Supabase hosting, building a shared HTTPS service first) were never recorded as decided and are dropped.

- **Local SQLite on each machine, behind a store port.** Agents use only the `loome data` CLI. A shared store (an HTTPS service, Postgres) can later be added as another adapter behind the same port, with no change to the commands. Store trials T1–T3 are deferred.
- **Merging databases from different sources:** `loome data merge <other>` takes a database file or a JSONL export.
  - Records are merged by ID. Each version carries a content hash and its parents, like git, so the merge can tell three cases apart:
    - one side is simply ahead: fast-forward;
    - both sides are the same: nothing to do;
    - both sides changed the record: the record is kept as ours and listed as a conflict.
  - A conflict is settled with `loome data resolve`, which writes a version with both parents.
  - Links are add and remove events, merged as a set union, so they never conflict.
- **Merging is offered two ways, and the user wants both.**
  - It can be run by hand.
  - It can run as a git merge driver (`loome data merge-driver %O %A %B`), so that merging two branches merges their data automatically. The driver exits non-zero while conflicts remain.
  - Every merge, by hand or from git, writes a report the user can review: a summary plus each conflict, showing both versions.
  - 〔Agent's decisions on how:〕
    - The driver takes either a database file or a JSONL export, and tells which by its content, because git hands drivers temporary files without the original name.
    - A tracked binary `.db` merges safely, because the driver opens both sides with SQLite (tested). A JSONL export is the better choice for files kept in git, since it diffs as text; the driver merges it in memory and writes the export back.
    - Reports go to `<git dir>/loome/merge-reports/` when the database is inside a git work tree, so nothing untracked lands in the repo. Otherwise they go to a `merge-reports/` directory next to the database.
    - `loome data setup-merge` registers the driver clone-locally: in `.git/config` and in a marked block in `.git/info/attributes`, never in tracked files. This follows the retention rule for repos the user doesn't control.
- **IDs are a kind prefix plus a UUIDv7** (`dec-…`, `it-…`, `task-…`, `rel-…`, `in-…`). The short alias is the kind letter plus the last 8 hex characters (`D-1a2b3c4d`). No central store hands out numbers, because databases are merged. Lookups accept the full ID, the alias or a unique prefix, and an ambiguous one is an error that lists the candidates. Old D-numbers go in `legacy` and can be looked up.
- **Requirement and iteration are one level** (kind `iteration`), with `release` records as a light grouping (`ships_in` links). Iterations and tasks use the 7 work-item states. A task has at most one parent iteration at a time.
- **Intake stays local.** Kinds `intake` and `note` are private: export and merge leave them out unless `--include-private` is given.
- **Importing the workspace** (for the eval's minimum v1, item 4): `loome data import --from iteration-record --root <workspace> --project <slug>`. 〔Agent's decisions:〕
  - The parsing lives in an importer adapter (`adapters/iteration-record/store/importer.py`), because the iteration-record layout is one workspace's convention, not a core concept. Core does the writes.
  - The import is idempotent, keyed by each item's import key. Changed source rows get a new version; fields edited in loome that the importer doesn't set are kept.
  - TAPD child stories and `T-xx` design items become tasks under the iteration. Decisions link `applies_to` the iteration and any `T-xx` they mention, and get `supersedes` and `revises` links parsed from their status text, plus `repos` from repo names in `project/repositories.md`.
  - Rows it can't map cleanly are reported, not guessed silently: wrong column counts, "同上" rows, and requirement folders whose status is unknown.
- **Layout:**
  - `core/store/` holds the port contract, IDs, the merge logic and the CLI, with no tool names in it.
  - `adapters/sqlite/store/` holds the SQLite backend.
  - The database lives at `<state root>/data/loome.db`. `--db` or `LOOME_DATA_DB` overrides that.
  - The CLI only uses the Python standard library.
  - `records.py`'s design is reused (versioned history, optimistic checks, canonical JSON), but each record has its own revision instead of one global store revision, so that two machines can merge.

### 用户原话

On whether merging two branches runs the data merge automatically, or produces a report:

> Both

## 2026-11-28 (store survey: "no preference" on the four follow-up questions)

The main session relayed the user's answers to the four questions at the end of the store survey (workspace `M3-store-selection.md` §6.4):
1. approving trials T1 to T3;
2. hosting test data abroad on Supabase;
3. the data-model choices (IDs, merging requirement and iteration);
4. intake in the shared store.

The user gave "[No preference]" to all four.

〔The main session proposed that the agent decide by recommendation: shared-store IDs issued by the store, intake in the shared store, Supabase hosting, and building a shared HTTPS service. Those are **not recorded as decided**, because they conflict with the user's direct words in "store for the first version: local SQLite" below: the first version is local SQLite, and a CLI merges databases from different sources, so short numbers can't come from one central store. They wait for the conflict to be reconciled with the user.〕

### 用户原话

> [No preference]

(the same answer to each of the four questions)

## 2026-11-28 (store for the first version: local SQLite)

- **The first version stores project data locally in SQLite.** Optimizing the store, including a shared online one, comes later. 〔Agent's reading: "circle" is dictation for SQLite.〕
- 〔Agent's reading of the consequences, not the user's words:〕
  - This defers the survey's provisional direction (workspace `M3-store-selection.md`: Postgres with PostgREST and row-level security, tried on Supabase) and its trials T1 to T4.
  - Cloud-session access and colleagues writing, both confirmed as needs in "store selection: constraint answers", are not met in the first version.
  - The loome CLI should keep the store behind its own interface, so that a shared store can replace it later without changing the commands agents use.
  - The ID scheme, merging the requirement and iteration levels, and whether intake goes into a shared store stay open.

- **A CLI command merges two databases from different sources,** and it is tied to merging two branches. 〔The user's phrase "generates a code when merging two branches" is unclear; the agent's guesses are below, and the user is asked which one is meant.〕 〔Agent's reading of the consequences, not the user's words:〕
  - Guess (a): merging two git branches runs the database merge automatically, for example as a git merge driver or hook.
  - Guess (b): the merge produces a code or report, such as a conflict list.
  - Records then need IDs that stay unique across machines, so short numbers can't be handed out in order by one central store.
  - A record changed on both sides must show up as a conflict, not be overwritten silently. The per-record revision and history in `records.py` fit this.

### 用户原话

> I think we should go with circle and store information data locally in the first version, and we will optimize it later

> There should also be a command line that merges two databases from different sources, which generates a code when merging two branches

## 2026-11-28 (store selection: constraint answers)

The user's answers to the store survey's constraint questions (workspace `local/research/harness-agnostic-core/M3-store-selection.md` §2.3), as relayed by the main session.

- **Hosting:** no preference. Overseas SaaS and China or intranet hosting are both allowed. It is a trade-off to show, not a filter.
- **Ops and budget:** no preference. The survey compares running each finalist on a company server, on a small budget the user maintains, and on a free or serverless tier.
- **Reach and writers:** "all". Cloud sessions need the data, so the store must be reachable from the internet. Colleagues write, and so does the bot. 〔Agent's reading of "all" across the three sub-questions in that question.〕
- **Tooling:** the user chose "Something else" and wrote nothing. 〔The main session's reading: installing trial tools on this Mac is not approved, so spikes use only what is already installed. Whether the loome CLI may add a DB driver stays open.〕
- **Time cap:** no answer. 〔The main session's working assumption: report within the working day.〕

### 用户原话

Hosting:

> [No preference]

Ops and budget:

> [No preference]

Reach and writers:

> all

Tooling (option picked, no text given):

> Something else

Time cap: no answer.

## 2026-11-28 (store selection: a full database comparison first)

- **The database choice gets a thorough comparison before any store is picked.** It shouldn't be limited to the options the user or the agent named: what the user stores today is not necessarily the best fit, so the requirements come from how the data is used, not from the current files. The survey's four open questions (where the store is hosted, IDs, merging requirement and iteration, intake in the shared store) stay open until this comparison is done. 〔Agent's reading: the "central Postgres" recommendation in workspace `M2-shared-store.md` is not accepted yet.〕

### 用户原话

> I need a thorough comparison of dbs for our project, and they could be different from what I said, because the data I store now is not necessarily the best choice for my situation

## 2026-11-28 (data model answers: CLI-first, one shared store)

The user's answers to the four questions in the data-model survey (workspace `local/research/harness-agnostic-core/M-project-data-model.md`). The storage type is being surveyed next.

- **Agents use a CLI, not the storage.** Agents are expected to query and write project data through loome CLI commands; how records are stored underneath doesn't matter to them.
- **The storage type is to be surveyed, not assumed.** The user worries that one file per decision, plus the link indexes it needs, costs too much extra storage. So the survey's "one file per decision with generated indexes" proposal is not adopted for now; the storage type is surveyed first.
- **One store shared by all projects.** Much of the data is shared by several projects, so the user prefers keeping all projects' data together where possible, for example mixed in one online database, rather than split into standalone per-project git repos. The user doesn't consider the survey's recommendation ("one private git data repo per project", with the one-file-per-decision format) the best way, so it is not adopted. It partly revises "where project data lives" below: data still goes into a project's own repo where possible, but data that can't, including data shared across projects, goes into one common store, not per-project stores.
- **Intake stays a separate record from iterations and tasks.** An intake item can lead to one or more iterations, an iteration can split into several tasks, and tasks can be appended to an iteration later. The relationships still need to be worked out to fit these requirements. 〔Refines "project data model" below: the records stay separate, and an accepted intake item leads to its iterations rather than becoming one.〕
- **ID scheme is deferred** until the storage type is chosen. 〔The survey's proposals, ULID with an 8-character alias, are not decided.〕

### 用户原话

On one file per decision:

> I think maybe you should survey for the proper storage type. Actually, for the agent, we may just need to provide certain CLI for query and write, but it doesn't matter what we store them in detail.
>
> If we just use one for decision, I think it will take too much extra storage to make the link index or something else, which would cost too much. And so, maybe you need to do a survey on it.

On ULID IDs:

> I think we need to decide it later，After we define the type of storage

On keeping intake separate:

> Yes, it's okay to make them separate. Moreover, I think for example, intake may have one or more iterations, and an iteration can be split into multiple tasks. We may append tasks to iterations.
>
> I just want to figure out their relationship and how we should construct it to fit our requirements.

On the per-project data repo plus option B:

> Actually, I don't think it's the best way because much of the storage is shared among multiple projects. If we can store them together, it would be easier to manage. For example, if we use a database to store them online, they should be mixed together. So, I prefer to keep them together instead of just splitting them into a standalone Git

## 2026-11-28 (project data model: decisions, iterations, intake, IDs)

〔Partly revised by "2026-11-28 (data model answers: CLI-first, one shared store)": intake stays a separate record that leads to iterations, and the ID scheme waits for the storage type.〕

The direction the user asked for; the design is still being surveyed (workspace `local/research/harness-agnostic-core/D-storage-adapters.md` and its data-model follow-up).

- **Decisions are managed, structured records**, so agents can find them even when there are many. The same goes for iterations.
- **Decisions are managed as they grow.** Past a size limit they are reorganized, split and indexed so agents can find them. The user wants the same for most documents and thinks a skill or doc already covers it. 〔Agent's reading: that is the workspace's doc-size convention in `modules/doc-conventions`.〕
- **Decisions are combined with iterations in some way, and one decision may relate to many iterations.** A review can then gather the decisions a piece of work made and review by them.
- **The review phase rechecks decisions against the code:** first, that the decisions are sound and don't conflict with each other; second, that the implementation fits them.
- **Intake and iterations should be combined to some extent and be more alike:** an accepted intake item should count as an iteration.
- **How requirements differ from iterations is open;** the user sees them as similar. Requirements relate to research. A way is needed to say how these kinds of data connect and are indexed, and how a project gets all its related data, including data belonging to one or more repos, plus skills and docs.
- **Auto-incremented decision numbers are dropped,** because several developers writing the same repo would collide. Whether a number is still needed for indexing is open; the user suggests randomly generated IDs that suit a distributed setup, such as Snowflake or UUID. 〔Agent's test, not the user's words: in the storage survey, a `merge=union` merge of two machines' appends kept both rows, and both were numbered `D-2`.〕
- 〔Agent's reading: "report" in the user's words means repo, and "dogs" means docs.〕

### 用户原话

On "Markdown in the workspace git repo: decisions and iterations":

> Actually, I'd like them to be more structured. I think I will make a lot of decisions, and if it's not well organized, the agent will just fail to find them, which is the same as an iteration.
>
> I also think iterations and intakes should be combined to some extent, because an intake should count as an iteration if it's accepted.So they are related, and I think they should be more similar.
>
> As for the decisions, I think you should design a way to manage them. When we are making decisions, it just keeps growing, but maybe when it exceeds a certain limitation, we should reorganize it, split them, and create an index so that the agent can go there.I think that should also be applied to most documents. I think I have written a skill or docs for it.
>
> So, I want it also to be applied to decisions. I think maybe decisions should be combined with iterations in some way, so that when we review, we can easily get the decisions it made and review by the decisions.Yeah, I think in our review phase, we should recheck the decisions with the code to make sure:
> First, the decision is okay and there are no conflicts.
> Second, the implementation fits into the decisions.
>
> Yes, that's right. But the decisions may relate to a lot of iterations and there may be many of them, so maybe you should find a way to manage them. I think they should be managed.

On "Local files only: requirements and research":

> I don't know how the requirements here differ from the iterations. I think they are kind of similar concepts.
>
> I know the requirements should relate to research, so I think we have some concept of how this data connects to each other, how we should index one to one, and moreover, how a project should get its related data, because these data belong to certain reports—sometimes one, sometimes...more than one, and also skills and some dogs, and how to manage this relationship is also a problem.

On decision numbering:

> Also, the names of decisions are auto-incremented in numbers, which may conflict if we have multiple developers managing the same report. So that should be discarded, but I don't know if we still need a type of number. Oh yeah, maybe because we need to get indexation.
>
> Would it be better if we just have some randomly generated numbers, which should suit a distributed environment like Snowflake or uuid?

## 2026-11-28 (pushing and eval budget)

- loome `main` is pushed automatically after each reviewed commit (private repo; pushes go to GitHub and the GitLab mirror). Never force-push.
- The workspace is not pushed now; workspace pushes still need the user's go-ahead.
- Evals run on the user's subscription, not a separate API key, so they count against the daily quota.

### 用户原话

On pushing (choices picked): "Auto-push loome main" (and not "Push workspace now").

On the eval budget (choice picked): "Use my subscription".

## 2026-11-28 (decided by the agent under the "when to ask" rubric)

These matched none of the ask cases (pause, framework-wide, irreversible, conflict with the user's words, database), so the agent decided them per its recommendation. The user can overturn any of them.

- No `externals.json`: each external source is one line naming its origin and how to check it (follows the user's "no registry").
- Data that exists only on this machine stays local for now; `doctor` flags it as not recoverable, and an export is added. Its final home follows the project-data storage survey.
- Codex's only hard enforcement is the pre-commit check; the doc-cleanup job never pushes on its own; the bot's Claude version is pinned at deploy, like its manifest.
- Pitfall notes about repos the user doesn't control go into the separate project store, tagged with the repo, not into that repo (follows "where project data lives").
- 〔Superseded: this conflicts with the user's accepted decision in "the bot is a channel, a workflow and an environment". There, humanizer is a loome skill that the bot's outbound workflow invokes as an explicit step (`/humanizer-zh <draft>`), and the bot-prompt style section was rejected ("Actually, I think we have made it wrong here…", then "Accept all three").〕 Humanizer: loome owns the style rules as a practice; the user gets an invoke-only skill; the bot prompt gets a short outbound style section.
- The architecture Claude Doc is archived with a banner pointing to this file and the README; it is no longer maintained.
- `research/config-layers` is not merged yet; it lands together with the retention-mode design.
- The bot migration-plan session starts after the storage and retention designs are settled.

Still for the user: storage option B (framework-wide, after the survey), the eval budget and API key (money and credentials), auto-pushing loome main (changes the push rule), pushing the workspace (shared remote).

### 用户原话

> Which of them do you think are not able to be decided by yourself automatically with respect to the rules? I told you to do things automatically

## 2026-11-28 (retention modes: declaration and enforcement)

Background: workspace `local/research/harness-agnostic-core/C-config-layers.md` §4.6 (tested with git in temp repos, including a linked worktree).

- **Three modes per side-effect kind:**
  - `commit`: kept in the repo.
  - `strip`: present while working, never committed, leaves no trace in the repo. Whole files go in the clone's `.git/info/exclude`. A block inside a file (such as the `<!-- loome -->` section of `AGENTS.md`, or loome's own entries in a project `settings.json`) is removed by a clean filter declared in `.git/info/attributes`, with `filter.loome.required=true`.
  - `ignore`: marked `# loome` lines in the repo's `.gitignore`.
- **Where modes are set and how overrides work.** loome declares each kind's default and allowed modes. The project sets modes in `.loome/config/loome.json`; person and machine layers may override.
  - Overrides may only lower retention (commit → strip), never raise it.
  - Project items marked `required: commit` (such as `.loome/config/`) cannot be removed.
  - Items holding secrets or personal data are locked out of the repo.
- **Repos without a committed `.loome/config/` count as repos you don't control.** There, loome never edits tracked files: `ignore` becomes `strip`, and everything stays clone-local. This confirms and widens the earlier reading about `.git/info/exclude`.
- **Enforcement does not depend on hooks.** install and restore write the exclude lines, attributes and filter config as stateless clone-local pointers. Tested results:
  - The filter holds under `git commit -a`. A missing filter command fails the commit when `required` is set.
  - Info files apply to all linked worktrees, because they live in the common `.git` directory.
  - A `.git/hooks` pre-commit is bypassed once husky sets `core.hooksPath`.
  - `--skip-worktree` is not used, since the git FAQ says not to use it this way.
- **Checks.** doctor gains a `retention` check:
  - forbidden items in the index or HEAD → error;
  - missing or stale pointers → fixable error;
  - items already committed → reported only; a migration with `git rm --cached` runs after approval, and history is never rewritten.

  The agent-side commit hook runs doctor before agent commits.
- **Repos with their own hook manager (husky, lefthook, pre-commit).** loome uses the repo's configuration and does not take over `core.hooksPath`. loome's check is merged into their hook file while working (a `# loome`-marked `loome doctor` line) and removed when committing, as a `strip` block. 〔Agent's reading of the user's answer. Not yet tested on a real husky repo.〕 Repos with no hook manager keep loome's own `core.hooksPath` pre-commit (2026-11-27).
- **New clones need a restore before work.** This applies to cloud setup scripts and bot worktree preparation, because clone-local settings don't travel with the repo.

### 用户原话

Asked whether, in repos without a committed `.loome/config/`, loome should never edit tracked files and keep every side effect clone-local, the user chose:

> Yes, clone-local only (Recommended)

Asked whether loome should stop taking over `core.hooksPath` when a repo already uses husky, lefthook or the pre-commit framework:

> I think we should use configuration instead of ours, but we can just merge them in the working steps and maybe remove them when committing

## 2026-11-28 (per-side-effect retention in repos)

- Each side effect loome produces in a repo gets a configurable retention mode: kept and committed in the repo; created while working but removed before committing; or ignored through git ignore rules. Design to be folded into the config-layers work.
- 〔Agent's reading: for repos the user doesn't control, "ignored" should use the clone-local `.git/info/exclude` rather than editing the repo's `.gitignore`.〕

### 用户原话

> Also, we should be able to set which side effects we can keep in the repo, and which ones we just create when we are working, but remove when committing them, or just set the side effects in gitignore

## 2026-11-28 (where project data lives)

〔Partly revised by "2026-11-28 (data model answers: CLI-first, one shared store)": data that can't go into a project repo goes into one store shared by all projects.〕

- Keeping project data in the project's own repo is preferred where possible. Some repos can't take these files (the user can't freely add harness data to them), so only some data goes into project repos, and the rest needs separate storage — possibly a database, possibly in the cloud. To be surveyed.
- Every stored skill, decision and doc is tagged with its project, requirement and repos; one item can link to several repos, and data must be queryable by repo. 〔Relayed from the eval session's reading of the user's dictation; the tagging itself was not contradicted.〕
- 〔Agent's reading: "almost never reproduce" is likely dictation for repos the user doesn't control (business repos owned by other teams).〕

### 用户原话

> Actually, I think it's very good if it stays in the project report. But Nielsen has a problem that I almost never reproduce, so I can't just decide to add such files into them.
>
> I think we can put data into some of them, but not all, so we need another storage to store them. I think it may be a database, and it could be something in the cloud. Maybe you can You can survey  it.

## 2026-11-28 (the bot is a channel, a workflow and an environment)

Background: workspace `local/research/harness-agnostic-core/B2-bot-as-channel.md`.

- **A bot is three things combined, not a delivery specialization.**
  - A **channel**: a connector that receives and sends messages, such as DingTalk.
  - A **workflow** defined in loome core: receive → authorize → route → prepare worktree → run the agent → polish → sanitize → send → record. The agent (Claude Code or Codex) runs through the host adapters' headless-runner port. Step state lives in a run store in the active install's `local/` (SQLite), so failures can be retried and diagnosed.
  - An **environment profile**: sandbox, permissions, connectors, skills, which channels are attached and who may trigger them.

  The "bot harness" profile is dropped from `profiles/`; this replaces that part of the 2026-11-25 "three specializations" decision. Talking to the outside is an ability any environment can attach (local, cloud, bot host). Whether an environment may do so is set by its own profile, not by the bot. 〔Agent's reading of "where the bot I can't decide it".〕
- **A bot run's agent works as it does when used directly.** Every mode gets the Skill tool, limited to the skills its environment profile and the caller's mode allow (for example, `ro` allows only read-only skills). Skill versions stay pinned at deploy time. This replaces "only remote dev runs load skills, from a hard-coded list".
- **humanizer is a loome skill.** It goes in `practices/humanizer-zh/` with its upstream source tagged, and is used both by the person and by the bot environment. The DingTalk channel's outbound workflow invokes it as an explicit step (`/humanizer-zh <draft>`) before sanitizing and sending. It stays `disable-model-invocation: true`, so it never fires on its own in ordinary sessions. Tested on Claude Code 2.1.332 headless: a manual-only skill runs when invoked by slash name, and the model cannot trigger it unprompted. The Codex equivalent is not tested. This supersedes the "not decided yet" humanizer item in the section below.
- **The owner's personal skills (env repo, pinned to a commit) load only in runs the owner triggers.** Runs triggered by others, including group chats, use only loome and project skills.
- **Folder direction** 〔Agent's proposal, accepted as a whole; details may change during the split〕:
  - `core/` gains channel, runner and connector-proxy ports, the request workflow, the run-store schema and environment-profile defaults (`core/environments/`).
  - `adapters/claude-code/` and `adapters/codex/` gain a `runner/` port.
  - New adapters: `adapters/dingtalk/` (channel, outbound steps, chat collector), `adapters/figma/`, a macOS sandbox adapter and a remote-execution adapter.
  - What remains of workspace `modules/bot-harness/` (botctl, deploy, access-data schema) is the bot deployment, which moves to its own repo as already decided.

### 用户原话

The user replied to the redesign proposal's three decisions (drop the bot-harness profile; skills in every bot mode with humanizer as an explicit outbound step; owner's personal skills only in owner-triggered runs):

> Accept all three

The replies that led to the proposal are quoted in full in B2-bot-as-channel.md §6. The central ones:

> I think a bot should have some skills and connectors that actually run it, just like a workflow.
>
> We define the workflow in the harness, but to run it, we still need other tools like an agent (such as Cloud Code or Codex, which we already have in the adapters) to read and write data. Additionally, to handle failures, we might need a database. I think that makes sense.

> Actually, I think we have made it wrong here. The humanizer should be a skill which should be in the bot environment, and I don't think bots don't need skills. We shall let it use the skills, or if it can't, that's something wrong

> I don't know what we should design for it. But I believe that the bot is just an interface that connects to the agent, and the agent should be able to work as when we use agents directly. But it's just communicating with bots, so I think there is something wrong.

## 2026-11-28 (skill placement: weekly report, Figma, DingTalk, humanizer)

Background: workspace `local/research/harness-agnostic-core/C-config-layers.md` §4.5.

- `drafting-weekly-report` is a **user** skill. Its source is the personal env repo; the weekly pages it writes stay in the project's iteration `weekly/` folder. 〔Agent's reading: where the output pages go was not discussed.〕
- The Figma and DingTalk skills go into loome **adapters**. 〔Agent's reading: they remain the loome type; "adapter" is a place inside loome, not a fifth skill type. The placement is:
  - `figma-use`, `figma-generate-design`, `figma-generate-library` → `adapters/figma/`;
  - `reading-dingtalk-chats` → `adapters/dingtalk/`, as the intake collector and messaging port;
  - `manage-dingtalk-bot` and `grant-dingtalk-bot-access` → the bot environment profile.〕
- 〔Superseded by "the bot is a channel, a workflow and an environment" above.〕 humanizer: **not decided yet.** The user sees it as a personal tool, but wants the bot to apply it to DingTalk messages before sending. The agent's suggestion is waiting for an answer:
  - the rules (`humanizer-zh/patterns/`) become a source-tagged loome practice;
  - the skill stays invoke-only for personal editing;
  - the DingTalk adapter condenses the rules into a short outbound style section in the bot's system prompt, because bot `ro`/`qa` runs have no Skill tool;
  - a second rewrite pass before sending waits until an eval shows it helps.

### 用户原话

> A weekly report is personal, and I think Figma and DingTalk should be an adapter or collector. As for the humanizer, I doubt it because, first, it is for personal usage.
>
> But what I want is to apply it to DingTalk, which will let the bot improve its speech before sending messages. So, what's your suggestion?

## 2026-11-28 (Codex hook trust, bot manifest pin, branch merging)

- loome marks its own Codex hooks as trusted at install time, so cloud and other unattended environments don't stall on a hook-review prompt.
- The bot manifest is pinned at deploy time (deploy is the bot's review step).
- Finished, verified branches are merged automatically. When the repository's real main branch is controlled by others, work integrates into a personal main branch by default. 〔Agent's reading: personal main = the `<user>/master` style branch from the provenance proposal; to be written into the development workflow.〕

### 用户原话

> I think we should trust it because there is a situation where we run in a cloud environment, and it's not easy to approve it

> Yeah, I think we should merge branches automatically. After it's done, we may have a personal main branch by default if the real main branch of the repository is under control. I don't know if this is in the current development workflow in the workspace. If not, you should add it

On pinning the bot manifest at deploy:

> Yes

## 2026-11-28 (language of docs and skills)

- loome docs and skills are written in English by default. Workspace docs stay as they are; the workspace will be replaced by the harness soon, and its docs will be in English then.
- Existing Chinese docs in loome are not translated in bulk; switch them when they are next edited. 〔Agent's reading, not stated by the user.〕

### 用户原话

> In the harness, we shall write docs skills in English by default, but I don't think we should change the docs in the workspace. Currently, we just started in the harness ripple, which means noon and noon we will replace the workspace with the harness, and these docs would be in English at that time

## 2026-11-28（env 对比后的决定）

依据 env export 原型与 workspace 实际环境的对比（workspace `local/research/harness-agnostic-core/E-env-export-compare.md`）。

- **用户级的宿主设置要存下来，可移植，随时能恢复环境。** 包括权限、hook、MCP 设置；`bypassPermissions` 这类绕过权限的默认值也要存。
- **从别处装来的东西只记来源，不由 loome 安装。** 例如从某个 git 仓库装的 MCP 或 skill：任何类型都只记录来源等基本信息，由 agent 在运行时恢复（可以只是写进给 agent 的提示），loome 不做重的安装流程。
- **本地改过、没有存在任何仓库里的东西要存内容。** 例如直接在本机改出来的 skill：它不再是从别处装的，而是新东西，要存下来；同时要能转成“从远端安装”，比如 fork 改过的 bot 推到 GitHub 后，就成了一个有自己安装方式的新来源。
- **项目层先用 git 存储和版本管理，按 workspace 现在的做法放；存储设计要能扩展。** 功能、决定等数据今后可能存成 Markdown、SQLite、远程数据库或别的记忆类软件，存储方式会变，所以经连接器或适配器接入，只要求能恢复。现在不实现，只要求设计留出这个扩展。
- **不建外部安装器登记表，保持简单。** 只记基本信息，让 agent 自动恢复；loome 负责核对是否按预期装好、能得到想要的东西（例如 ext-suite 可以用它自己的工具查询或搜索来核对）。
- **ext-suite 是项目数据的存储来源之一，做成适配器。** 项目会有很多数据存储，ext-suite 只是其中一种；ext-suite 一个适配器，其他来源各有适配器。这一方向要调研。〔推断：用户说的 “I don't want to do an external repo” 理解为不另建登记表或仓库来管外部安装器，待确认。〕
- **用户的决定和原话要当场保存。** 调研、状态、上下文容易重现；用户说过什么、做了什么决定最难重放，所以每次讨论时就记下用户的回复。见本文件开头的约定。

### 用户原话

关于是否搬运用户级的权限、hook、MCP 设置：

> I think it's better that we store it so that it is portable, and we can recover the environment whenever we want. Also, I think bypass permissions still need to be stored.But I don't know what hooks need an external installer.
>
> If you mean, for example, we install some MCP or skills from a git repo, I think we can just record it in any type. We don't need to make it; we can just record it and let the agent recover it at runtime. Maybe we just add it to a prompt, but don't do it.In a heavy way, but if some skills are customized directly in the dock and it's not stored in a repo, I think we should record it because it's no longer installed from somewhere else.It's a new skill, but we should also make it be able to convert to a remote installer anyway. Because for example, for the bots functionality, it was just the Discord bot, but we forked it and add something new. So if we just put it into GitHub or somewhere else, it's something new and with an installer I think.

关于项目层是否入 git：

> Yeah, I think git is a good way to store it and version it, but what I'm curious about is we will store some features,
> Some decisions and a lot of things, and that could be a markdown files or database like SQLite or something else and maybe they should be a storage, which is supported by some other kind of software like some memory storage or something else. And the problem is the, the the thing we have varies. So all this maybe can be done with some type of connector or adapter. For example, currently we knocked some decisions, in the future we may support to write down the decisions in a SQLite or a remote database. Was something else, but we put it in a way that is recoverable, that would be fine. I think, yeah, this, I think this is what we would be, but not currently, so we shall just put it as what we have now in the workspace folder, but the design should be extensive to that situation

关于是否登记外部安装器（如 ext-suite）：

> I think I don't want to do an external repo. Our software is very heavy in our project. I think we should keep it simple and just record some basic things, and let agents do it automatically. But what we do is to verify if it's installed in the right way so that we can get what we want.For example, if it's Team Hub, we can use some tools to get the information or search for it.
>
> Basically, I think it should be a kind of storage where we store a lot of data for our projects, and Team Hub is only one of those ways. So, I think we can have an adapter for Team Hub, and we can have some other adapters too.
>
> I think this is what I want, and you may survey it.

关于记录方式：

> Moreover, I think there is a very important thing for each feature: since we are in the middle of this, you should just gather my decisions and include what I'm telling you, such as my replies in the current response.That would be very important because I think the survey, the state, and the context would be easy to reproduce. But what I said and what I decided would be more important and hard to replay, because it will consume a lot of effort.
>
> That's what I think about the decision. You may check the decision right now; if it's not the way I thought it is, you need to tweak the skills or the docs.

## 2026-11-28（配置分层与密钥的落地）

依据调研 workspace `local/research/harness-agnostic-core/C-config-layers.md`，原型在分支 `research/config-layers`。

- **归属分五层：loome、组织、项目、个人、机器。** 组织层先只预留位置，出现 2 个项目的共同部分时再建。另有两类投射，不算归属：
  - 宿主适配器（Claude Code、Codex）：只负责格式翻译和宿主自带的能力。
  - 环境配置档（本机、云端、bot、同事机器）：决定权限姿态、启用哪些连接器、密钥从哪取。loome 自带每种环境的默认值；部署自己的授权（如 bot 的 `policy/routing.json`）留在部署里，loome 只给 schema 和 doctor 检查。
- **合并规则：** 按 loome < 组织 < 项目 < 个人 < 环境 < 机器的顺序，标量由后者覆盖；权限列表取并集，deny 永远生效；连接器按名字整条覆盖。
- **宿主文件都是生成物，不入库。** `.mcp.json`、`.codex/config.toml`、`settings.local.json`、Codex 的 profile 文件都由 restore 每次删掉重写。
- **项目层入库在项目仓库。** 入库的内容：
  - `.loome/config/connectors.json`：中性的连接器定义，只写密钥名；
  - `.loome/config/externals.json`；〔Superseded by "decided by the agent under the 'when to ask' rubric": no `externals.json`. Each external source is one line naming its origin and how to check it.〕
  - `.claude/settings.json`：只放项目权限和 hook。宿主连接器和个人设备的权限移出，分别归适配器的本机默认和个人层。

  workspace 照此迁移：取消忽略 `.claude/settings.json`，`.mcp.json` 和 `.codex/config.toml` 继续忽略，改为生成物。bot 的 MCP 网关同时改为读项目连接器，并在沙箱外从所有者的密钥库取值，不再读 `.mcp.json` 里的字面量 token。
- **个人层放在单独的私有 GitHub env 仓库。** 内容为个人偏好、个人 skill（可限定给哪些宿主）、个人连接器、个人的外部安装器和密钥名单。活动安装里的 `~/.loome/user/` 只是 restore 的落点，源头在 env 仓库。云端 setup 能否克隆这个仓库，要先实测。
- **密钥值只在机器层。** 默认存在 0600 的 `~/.loome/secrets.env`，卸载时保留；macOS Keychain、1Password 作为可选后端。值默认由 `loome secret-exec NAME… -- <命令>` 按服务注入，每个服务只拿到自己的密钥，宿主进程和 agent 的环境里不出现。宿主环境变量只作退路：Claude 用 `${NAME}`，Codex 用 `env_vars` 或 `bearer_token_env_var`。Claude 的 http 服务可以用 `headersHelper`。依据：Claude Code 2.1.332 实测，MCP 字段里的 `${NAME}` 会展开，stdio 服务会继承宿主的整个环境；codex-cli 0.163.0 实测，什么都不展开，也不把父进程环境传给 MCP 服务。
- **安全姿态只由环境配置档放宽。** `bypassPermissions`、关闭危险模式提示、沙箱和联网设置都只出现在 `local` 配置档；云端、bot、同事机器默认不继承。其他层只能收紧。
- **Codex 的环境配置档生成为 `$CODEX_HOME/<env>.config.toml`，用 `-p` 选用。** 实测 0.163.0 的 `[profiles.x]` 表会导致加载失败。Codex 的项目信任、Claude 的文件夹信任属于机器层，由 restore 按 clone 的实际位置重算。

### 用户原话

用户看过 C-config-layers 报告第 6 节的四项建议（项目层入库并同步改 bot 网关、个人层单独建私有 env 仓库、密钥默认用 `secret-exec` 按服务注入、只有本机配置档能放宽安全姿态）以及其余按建议走的项后回复：

> 按建议，四项都同意

## 2026-11-28（环境可移植与配置分层）

- **所有配置都可移植，并按归属分开存放。** 至少分项目的和个人的：只对某个项目有用的 skill、文档、权限、功能开关等跟着项目走，克隆到要用这个项目的环境；个人的（如写周报的 skill）属于个人，作为个人副作用由 harness 管理。分开存放，新环境里按需组合。是否有更好的分类法待调研。
- **目标环境：** 本机 workspace、云端环境、bot（含沙箱）、同事的电脑。bot 和沙箱只是其中一种环境，它有自己的权限、连接器等。
- **每项配置要定一个“预期归属”：** 跟项目、跟个人，还是跟某个宿主适配器（如云端相关的设置放云端适配器）。现状与预期不一致的地方要列出来，再把整体存成快照或别的形式。初始化环境时选定项目，就恢复成同样的状态，在不同环境里保持一致。
- **密钥属于个人，单独保密存放（如某个 dotfile），不直接写在 `.mcp.json` 等配置里。** 初始化环境后再放到该放的位置。
- **默认一切可移植，外部安装器（如 ext-suite）也记进清单，** apply 和 doctor 能组合出环境并检查是否齐全。〔“记进清单”的做法由下一节细化：只记基本信息，由 agent 在运行时恢复，loome 只核对；不建外部安装器登记表。〕
- **Claude Code 和 Codex 都要有适配器，下周开始用 Codex。** 两边能力相同的地方保持一致；某个宿主少几个 hook 之类可以接受。loome 要能生成 Codex 的 `config.toml`。
- **环境清单放在哪里、bot 和沙箱怎么承接，先调研并实测，再决定。**

## 2026-11-27 (Codex adapter)

Based on codex-cli 0.163.0 tests and Codex's docs and source; the comparison is in `adapters/codex/capability-map.md`. Agent-decided under the "when to ask" rubric unless noted.

- **Skills need no Codex pointer.** Codex reads `~/.agents/skills` and `<repo>/.agents/skills`, which `core/formats/agents-skills/` already links (`codex debug prompt-input` lists loome's skill). Install checks that a skill's frontmatter `name` equals its directory name, since hosts match the link name.
- **Hooks are declared once and mapped per host.** Any package declares `hook` with a common event; each host adapter declares `hook-host` (file, event map, how its shell refers to the install root). All six common events exist under the same names in Claude Code and Codex. Codex hooks go to `$CODEX_HOME/hooks.json` or `.codex/hooks.json`, not to `[hooks]` in config.toml.
- **Hook trust** follows "2026-11-28 (Codex hook trust, …)": install writes trust records for loome's own hooks in the user's config.toml, reimplementing codex-rs 0.163's hash, as stateless pointers. A user's own hook keeps its record, re-keyed when loome's entries move or go; a user's `enabled = false` on a loome hook is kept.
- **config.toml gets no comment block and has no include.** Codex's own writes drop comments, move the trailing comment and drop unknown keys; `-p` profiles need a flag on every run. loome appends its MCP tables and claims them only by their launcher command, so they survive Codex's rewrites.
- **Connectors come from the neutral `config/connectors.json`** of the install in use (secrets only as `{"secret": NAME}`, `bearer_secret` for HTTP). Merging layers into it is restore's job. Rendering connectors for Claude Code waits: the user scope would mean writing `~/.claude.json`.
- **Codex gets secrets per server.** Each stdio server starts through `loome.py secret-exec NAME… [--env VAR=NAME] [--cwd DIR] -- CMD`; `env_vars` lists the names as an environment fallback. HTTP secrets go only through `http_headers_helper` (`loome.py secret-headers`): when a `bearer_token_env_var` is unset Codex skips the server and the helper never runs, so HTTP has no environment fallback. Literal secret-looking values, `--token x`-style arguments and credentials in URLs are refused at install.
- **Resolvers are pluggable**, default `["dotenv", "env"]`: `dotenv` reads the 0600 `~/.loome/secrets.env` (refused if wider), `{"command": [argv]}` runs `argv + [NAME]` (Keychain, 1Password). Configured in `config/loome.json` `secrets.resolvers`. The helpers live in `install/loome_install/secrets.py` until there is a proper `loome` entry point.
- **TOML edits are conservative.** A table that is already right stays in place; user comments and CRLF are kept; the whole result is simulated and parsed before writing, and an invalid result leaves the file untouched even with `--skip-conflicts`; keys a user added to a loome table block the install instead of being dropped.
- **No relative paths for Codex.** Codex starts servers, header helpers and hooks in the session cwd and has no project-dir variable. config.toml is generated per clone and never committed, so MCP launchers use absolute paths; repo-scope hooks use `$(git rev-parse --show-toplevel)/.loome/…` (Claude: `$CLAUDE_PROJECT_DIR/.loome`).
- **The doctor allow rule** is a generated `rules/loome.rules` `prefix_rule`, matching Claude's `Bash(python3 {loome}/install/loome.py doctor:*)`.
- **User-scope Codex pointers follow `CODEX_HOME`** (default `~/.codex`); changing it needs a reinstall.

## 2026-11-27（反馈回路与 bot）

- 自动收集反馈（工具报错、无用的权限请求、bot 和其他组件的错误等）：同类问题累积超过阈值后才进收件（intake），不另设实体。loome 自身的问题也留在本机记录里。任何数据离开本机前，都要先生成草稿并经人确认。设计见 workspace 的 `local/research/harness-agnostic-core/F-feedback-loop.md`。
- bot 也是一个 loome 环境，有自己的 bot 环境清单；bot 的 skill 和 MCP 由 loome 管理。清单是否在部署时固定版本待确认。讨论见 workspace 的 `local/research/harness-agnostic-core/B-bot-skill-trust.md`。

## 2026-11-27（可复现与 AGENTS.md 注入）

- **核心原则：可复现。** harness 在一个仓库里的全部效果，只由三样输入决定：loome 源码、项目对 harness 的配置（`.loome/config/`）、用户自己的配置和 skill。三者相同，就能重新得到同样的功能。生成和注入都按这个原则设计，测试也靠它搭环境。agent 的决定本身有随机性，所以行为不保证完全一致。
- **注入无状态、幂等。** 写进宿主文件的内容（如 `AGENTS.md`）都能直接删掉后重新生成。它不靠账本、hash 或本机状态判断归属，重复生成结果字节不变。更新的做法是：删掉注入的内容，然后重新生成。
- **`AGENTS.md` 尽量不改。** 默认不写入。确实需要时，只注入一小段：什么情况下用 loome，加一个指向 skill 路由文档的链接。不把模块清单、规则正文写进去。仓库原有的内容不动。
- **注入标记为 `<!-- loome -->` … `<!-- /loome -->`。** 取代原提案的 `harness:begin/end`。
- **skill 按归属拆分，作为副作用保存，以便复现环境。** 至少分项目的和用户的；workspace 现有 skill 因历史原因混放，迁移时重新归类。loome 管理的 skill 放在所用那份安装的 `.loome/` 里，用软链同步到各宿主，带类型标签，能在新环境里复现。分四类：loome（随 loome 版本，放安装副本）、project（项目仓库入库）、user（用户自己的目录，卸载保留）、external（ext-suite、宿主插件和内置等别的安装器管理的，loome 只登记来源和版本，不复制、不改）。软链目标所在的根目录即类型，`SKILL.md` 的 `metadata.loome-kind` 另作标签；skill 名全局唯一。各 skill 的归类和用户目录位置待定，提案在 workspace `local/research/harness-skills-framework/skill-types.md`。依据：Claude Code 2.1.332 和 codex-cli 0.163.0 实测都跟随软链加载 skill；Claude 读 `.claude/skills`、`~/.claude/skills`，Codex 读 `.agents/skills`、`~/.agents/skills`，所以 Codex 不再需要 `~/.codex/skills`。
- **命令行主要给 agent 用，不是给人用。** 另做一个创建 CLI 的 skill，统一 agent 友好的 CLI 写法。
- **目标：用户能轻松安装、卸载、升级 harness；任何一个情况都能轻松复现和测试。** 下面的机制按这个目标取舍。
- **目标：harness 环境能在不同环境间同步。** 用户自己的副作用和各项目的副作用都能保存下来，再自动在别的环境里复现：bot、云端环境、同事的电脑。具体机制待调研。
  - 调研建议是 `loome env export` / `loome env apply`，配一份用户自己的环境清单（loome 版本、用户配置白名单、用户 skill、密钥只记名字和来源）。调研见 workspace 的 `local/research/harness-agnostic-core/E-env-sync.md`。
  - 环境清单暂时放在测试目录里，先拿导出结果和当前 workspace 的实际环境对比；放不放独立私有仓库，对比之后再定。
  - 个人记录（`local/` 下的运行、任务、步骤）暂不同步。
  - bot 是否加载环境清单里的用户 skill（会扩大 bot 信任的范围），另开会话讨论。
  - 已知冲突：bot 用 `--setting-sources ""` 和每次构建的只读插件运行，云端环境每次从全新 clone 启动，用户级安装都到不了，需要插件或 setup 脚本承接。
- **安装范围两种：默认装在用户级（`~/.loome/`），对所有仓库生效；可选装进某个工作目录的 `.loome/`，用来固定版本或入库。** 取代 2026-11-25“复制进目标仓库并提交”作为唯一方式，也取代 2026-11-26“暂不创建 `~/.loome`”。
- **记录永远跟着 loome 走：** 用的是哪一份安装，记录库、账本、运行记录就在那份 `.loome/` 的 `local/` 下（用户级为 `~/.loome/local/`，仓库级为 `<仓库>/.loome/local/`）。
- **宿主指针无状态：** skill 链接、settings 条目、hooksPath、忽略规则等每次安装都从源码加配置重新算出、删掉旧的再写；卸载按标记或链接目标找到它们，不靠账本。`.loome/` 里复制的文件仍按 hash 账本判断归属，有本地改动就阻断。

## 2026-11-27（兄弟仓库规则的加载）

- 兄弟仓库的规则（AGENTS.md、CLAUDE.md）靠 `loome repos sync` 按仓库登记生成的 PreToolUse 钩子送达：工具第一次触及某个登记仓库时，把该仓库的规则文件作为 additionalContext 注入。选文件的方式与宿主一致（有 CLAUDE.md 就用它并展开导入，否则用 AGENTS.md）；每个会话只注入一次，压缩后重置；文件过大时只注入路径和摘要，并要求 agent 读全文。additionalDirectories 只负责文件访问。依据：Claude Code 2.1.332 实测，`--add-dir`、外部 `@` 导入、软链、嵌套 AGENTS.md 都送不到；硬链接会在 checkout 或原子保存时悄悄断开，不用。调研在 workspace 的 `local/research/agents-md-loading/`。
- 钩子脚本、规则表、去重状态和注入日志放在所用那份安装的 `.loome/` 下，宿主配置里只放指针；指针按 `…/.loome/…` 命令路径识别，卸载只删这一条，体检可修复。指针的目标不在时，钩子以 0 退出、不输出。每份安装只处理自己登记里的仓库。
- 指针跟着安装范围走：用户级安装登记在用户级宿主配置（`~/.claude/settings.json`、`~/.codex/hooks.json`），仓库级安装登记在该仓库的 `.claude/settings.local.json`（按机器，不入库）。〔调研会话原定默认登记在 workspace 的 settings.local.json；按同日“默认装在用户级”的决定对齐。〕
- 未核实：Codex 的 hooks（本机 Codex 账号跑不了模型）；子 agent 会不会触发父会话的钩子。

## 2026-11-27（安装范围与无状态指针的实现）

- 命令：`install`（默认用户级）、`install --repo <仓库根>`；`doctor`、`state-root` 不带范围参数时用当前目录所用的那份安装。
- 两份安装同时存在时，在有仓库级安装的仓库里（以 `<仓库>/.loome/install-ledger.json` 为准）用仓库级安装，其他地方用用户级。两份配置不合并；`LOOME_STATE_ROOT` 对两者都生效。
- 用户级安装的指针：`~/.claude/skills/<name>`、`~/.agents/skills/<name>` 软链，`~/.claude/settings.json` 的一条 doctor 允许条目。不设全局 `core.hooksPath`（会让每个仓库自己的 hook 失效），提交前检查只随仓库级安装生效。
- `pointers.json` 可用 `scopes` 限定 `user` / `repo`；值里的 `{loome}` 按范围展开。git 的 `core.hooksPath` 和 `.loome/local/` 忽略规则只用于仓库级。
- 指针按“目标在安装目录内”（软链）、“值等于声明值”（JSON 条目、git config）、`# loome` 标记（`.gitignore`）识别；声明同时从源码和已安装副本读取。每次安装删掉找到的全部指针再写，JSON 统一 2 空格缩进、loome 条目在列表末尾。代价：用户自己写的同值条目会被当成 loome 的。
- 账本只记复制进安装目录的文件，路径相对安装目录；`pointers` 字段去掉。
- 本仓库自安装改为 `install --repo .`。
- 为兄弟仓库规则钩子留的位置：`json-list-item` 可声明 `"match": "command"`，按条目里 `command` 字符串是否指向本份安装目录（`…/.loome/…`）识别；值可以是 JSON 对象。用户级只认 `~/.loome/`、`$HOME/.loome/` 和绝对路径，仓库级只认仓库内的 `.loome/`，两级互不误认。`repos sync` 生成的条目以后作为按配置算出的指针并入同一套计算，不另设账本；它自己的声明要写明位置（如仓库级的 `.claude/settings.local.json`）。
- 上一节里“指针记入账本、按 `written` 撤销”“`.agents/skills` 记入账本”等说法由本节取代。

## 2026-11-27（安装与体检）

- 安装命令为 `python3 install/loome.py install --target <仓库根>`，只能从源码仓库运行；体检用安装后的副本 `python3 .loome/install/loome.py doctor`。只用 Python 标准库。
- 安装账本放 `.loome/install-ledger.json`，随安装结果入库（不放 `.loome/local/`）：别的 clone 升级时要靠它判断文件归属。账本只含源码提交号和目标状态，不含时间戳和本机绝对路径，同一源码重装时字节不变。
- 指针由适配器包根目录或 `core/formats/<格式>/` 下的 `pointers.json` 声明；`install/` 只实现通用的几类记录：`symlink`（由 `skill-links` 展开）、`json-list-item`、`git-config`、`gitignore-line`。`pointers.json` 是安装元数据，不算端口。
- `install/` 可以假定目标是 git 仓库（检查忽略规则、写 `.gitignore`）；git hook 和 `core.hooksPath` 归 `adapters/git/`。
- skill 以“每个 skill 一条软链”的方式放进 `.agents/skills/<name>`、`.claude/skills/<name>`，不整体链接目录，宿主目录里原有的 skill 不受影响。skill 名在所有分组间必须唯一。
- 冲突默认整体阻断、不做任何改动（退出码 1）；`--skip-conflicts` 应用其余部分，冲突项原样保留并列出（退出码 3）。已存在但内容不同的宿主位置（指向别处的软链、别的 `core.hooksPath`、`.git/hooks` 里已有的 hook）也算冲突。
- 指针记录带 `written`，卸载只撤销 loome 自己写入的；安装前就已满足的条目保留。
- 用户所有的文件来自 `install/templates/`，目前只有 `.loome/config/loome.json`（`state_root`，默认 null）。
- 卸载已实现：保留 `.loome/config/`、`.loome/local/`；`.loome/local/` 还在时保留它的忽略规则。
- 提交前检查：`adapters/git/hooks/pre-commit` 运行 doctor，有问题时阻止提交。
- 本仓库自安装写出的宿主指针（`.agents/skills/loome-*`、`.claude/skills/loome-*`、`.claude/settings.json`）和 `.loome/` 一样被忽略。以后本仓库需要入库的 Claude 设置时再改。

## 2026-11-27

- 适配器按工具分包，包内按端口分子目录。多个工具共用的格式（如 `.agents/skills`、Claude 式 hook JSON）放 `core/formats/`；涉及两个工具的代码归持有凭据或策略的一方，另一方只经核心契约提供数据；适配器包之间不互相 import；同一端口的通用逻辑（访问控制、外部写入确认等）放核心。
- 源码分组：`core/`、`profiles/`、`practices/`、`install/`（原称 lifecycle）、`adapters/`，外加不安装的 `dev/`；不设 `tools` 组。
- 配置分两处：机器读取的配置放 `.loome/config/`，在安装账本里登记为用户所有，卸载时保留；给人读的项目文档留在 `project/`。
- K 的附带问题按建议：bot 服务以后拆成独立仓库；工时拆成核心端口加 TAPD 适配器；引入的第三方实践单独标注来源。
- 工作项标准状态集：draft → ready → in_progress → verifying → released → done，另有 cancelled；blocked 是标记，不是状态。补充字段：`resolution`（完成、不做、重复、无法复现等）、`duplicate_of`、`blocked_reason`、verifying 的子阶段（测试中、测完待发版）。每个项目在配置里指定哪个平台状态算已上线；没有发布环节的项目可跳过 released。依据是 TAPD、Linear、Jira 的对照。
- 核心包含收件（intake）环节，用来记录内外部提出的需求、Bug 等，再决定是否做。收件条目是独立实体，不是工作项的初始状态，只存本机。
  - 状态：new / needs_info / accepted / deferred / declined / duplicate / linked。needs_info 记等谁、何时复查；deferred 记复查时间。
  - 拒绝和标重复由人决定，必须写理由，不要求先转 deferred。
  - duplicate 可指向另一条收件或既有工作项，被合并条目的来源和附件转到保留的一方。
  - 开工时新建工作项（初始 ready；还要补需求文档的为 draft），或关联既有工作项。两边都记：收件写 `work_item`，工作项写 `sources[]`。
  - 平台有收件箱状态（如 Linear Triage）时，适配器可以把收件条目镜像过去，核心模型不依赖它。

## 2026-11-26

- 远程仓库：自建 GitLab 和 GitHub 都要，先建 GitHub。
- 交付核心先沿用 `delivery-workflow` 这个名字。
- 特化只能比基础更严，不能放宽基础要求。
- 分类登记写在术语表里另开的一节；出现 2 个共同实例就提取公共父类。
- 工作项内部 ID 的格式为 `wi-<ulid>`。现有按 TAPD ID 命名的需求目录保留原名，另加别名索引。
- hook 事件名沿用 Spec Kit 的 6 个通用事件（session_start、pre_tool_use、post_tool_use、user_prompt_submit、stop、session_end），再由各宿主适配器映射到自己的事件名。
- 适配器先手写；同类适配器有 2 个以上、重复明显了，再考虑生成。
- 会话内直接提问算作人机交互端口的第二个真实实现，与钉钉并列。
- 评测先用 promptfoo，不依赖 Docker。第一批落地先做会话账本和提交 trailer。
- 分发仓库的目录叫 `loome/`；安装进目标仓库后，安装目录叫 `.loome/`。
- harness 只在本仓库里开发。使用它的工作仓库在功能开发好后再安装、升级，不兼做开发场所。
- 〔已被 2026-11-27 安装范围取代〕暂不创建 `~/.loome`。harness 的结果和副作用，除非特别声明或确有必要，都放在所在仓库的 `.loome/` 下。本机状态（记录库、账本、运行记录、本机仓库路径）放在 `.loome/local/`。
- 安装结果是否入库按仓库区分：本仓库自安装的 `.loome/` 被忽略，因为它只是打包结果；工作仓库里的安装结果入库，`.loome/local/` 仍被忽略。本仓库里必要的内容都不能被忽略。
- 升级时不做三方合并。按 hash 或指纹判断文件归属，只改写未被改动过的受管文件；有改动就阻断，或者保留并列出来。不碰旧流程产生的用户内容；布局变更走单独的迁移命令，执行前先备份，并经人工批准。
- 构建产物不入库。
- 多仓库项目的成员仓库可以 clone 在本机任意位置，不用软链。共享的仓库登记入库；各仓库的本机路径单独记一层，放在 `.loome/local/` 下，agent 按登记找到路径。
- 迁移现有工作区时，先设计，再模拟迁移，没有问题后才真实应用。

## 2026-11-25

- harness 是独立仓库，安装方式为“复制进目标仓库并提交”〔2026-11-27 起改为可选方式，默认装在用户级〕。宿主插件形式的分发以后再补。
- 命名为 loome：点目录 `.loome/`、命令行 `loome`、环境变量前缀 `LOOME_`。PyPI 上的 `loome` 已被占用，发包时另取包名；正式公开前先查商标。
- 宿主目录里只放指针；`AGENTS.md` 受管区块为可选项，在 init 和 doctor 时询问。
- hook 以 Claude Code 为主，其他宿主为辅。强制检查的底线放在提交前检查和 MR 前的证据检查；agent hook 只负责提前发现问题。
- 核心层是一个通用的交付模型，下面有三个特化：业务软件、agent harness、bot harness。继承只有一层，形式为“基础 + 配置档”。
- 工作项使用内部 ID，平台 ID 只作别名。
- 同时支持单项目和多项目两种模式。跨仓库默认支持；跨项目时记录可以一起查询，但每个工作项只属于一个项目。
