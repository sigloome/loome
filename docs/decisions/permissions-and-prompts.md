# Decisions: Permissions and prompts

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-12-01 (doctor auto-allow is a user setting, not a built-in rule)

Labels: type=product, scope=loome

Refines "2026-12-01 (loome doctor prompt-free command plus agent slash command, and secrets.env template)" below:

- **`loome doctor` auto-allow belongs in user settings, not loome's built-in core permission rules.** Prompt-free `loome doctor` is still desired for the user (alongside the agent slash command), and `doctor` was already hardened on 2026-11-30 not to execute untrusted repo adapter code, but auto-allow itself should be configured as a user-layer setting (e.g. in the user's env repo / host settings) rather than enforced as a built-in loome rule. Follow-up code change needed to move the doctor allow entry out of `core/permissions.json` / default host pointers.

### 用户原话

On `doctor` auto-allow exposure:

> I don't think auto-allow should be in rule, it's just a user setting

## 2026-12-01 (loome doctor prompt-free command plus agent slash command, and secrets.env template)

Labels: type=product, scope=loome

Confirmed by the user after Task 02 landed (`0083142`):

- **`loome doctor` needs both a prompt-free CLI command and an agent slash command.** Keep `python3 ~/.loome/install/loome.py doctor` in the prompt-free allow list, and also provide a slash command for agents that includes running the prompt-free `loome doctor` command (tracked in intake as `IN-18a97c2e`). 〔Refined 2026-12-01 above: kept as a user setting rather than a built-in loome rule.〕
- **`~/.loome/secrets.env` template on `init`:** Confirmed keeping the commented-out `0600` `# NAME=` template created during `loome init` (Docker feedback #10).

### 用户原话

On `loome doctor` (prompt-free allow rule):

> I think we need both, a prompt-free command, and a slash command for agents (which include the prompt-free one)

On Docker #10 (`Keep creating the commented-out 0600 template`):

> this one

## 2026-11-30 (permission-prompt audit across Claude Code, Codex and Antigravity, with short single-prompt mode)

Labels: type=technical, scope=loome

- **`auditing-permission-prompts` moves from `adapters/claude-code/skills/` to `core/skills/`** and is converted to loome's rubric format (`PP-1`–`PP-10`). Core files name no specific host tool; host-specific log/transcript collection and config rules live under `adapters/<host>/permission_audit/` (`collector.py` and `guide.md`) for `claude-code`, `codex`, and `antigravity`, discovered dynamically by `scripts/audit.py`.
- **Two modes:** single-prompt (`S`, triggered right after a permission prompt with bare skill invocation, a short cue, or a pasted UI reason — skips the 14-day scan and answers in four compact lines before waiting for confirmation) and batch audit (`B`, periodic multi-host audit with `--host all|<name>`).
- **Coverage honesty:** where a host's transcripts do not log interactive approval clicks or wait times (Codex rollouts, Antigravity `transcript.jsonl`, Claude CLI-only sessions), the collector reports `coverage: "transcripts-only"` with explicit notes and still captures escalations, sandbox blocks, question tools, and `"continue"` nudges.

### 用户原话

> @[Quote: If you do want to fix just that one prompt on the spot] I want to do it, but with less text

> and does the skill fit in agy, codex? if not fix it

## 2026-11-30 (secrets-guard hook and doctor safety: decided by the agent)

Labels: type=technical, scope=loome

Fixes two security/usability findings from the 2026-11-30 real-machine switch and the earlier conformance audit ("fewer prompts on loome's own files, second round" below). Decided by the agent under "does the work; asks only for decisions"; the user can overturn any of it.

- **`secrets.env` stays away from the model without breaking sandboxed loome commands.** Claude Code converts `Read(...)` entries in `permissions.deny` into Seatbelt `denyRead` rules for sandboxed Bash processes, which broke `loome doctor`, `loome status`, `loome secret check`, `loome secret-exec` and scripts such as the bench runner with `Operation not permitted`.
  - Claude's user install now denies writes (`Edit(//<root>/secrets.env)` and `Edit(~/.loome/secrets.env)`) instead of `Read(...)`; legacy `Read(...)` rules remain recognised as loome's during migration/upgrade so they are cleaned up and never captured as user rules.
  - A host-neutral built-in `PreToolUse` hook (`core/hooks/secret_guard.py`, registered on both Claude Code and Codex) blocks `Read`, `Edit`, `Write`, `MultiEdit`, `NotebookEdit`, `Grep` and `Glob` targeting `~/.loome/secrets.env` (or any configured dotenv resolver, or searching a parent directory such as `~/.loome` or `~` that would scan it), and blocks `Bash` commands referencing `secrets.env`, invoking `secret-headers`, or wrapping shells/env dumpers under `secret-exec` — while allowing `loome doctor`, `status`, `secret check` and legitimate `secret-exec -- <tool>` commands inside the sandbox.
  - `_dotenv_resolver` converts `PermissionError`/`OSError` into `SecretError`, so `doctor` and `status` warn cleanly instead of crashing if an external sandbox blocks reading `secrets.env`.
- **`doctor` runs no code from a cloned repo and keeps its allow rule.** Closing the "Trigger: now" item from "fewer prompts on loome's own files, second round" below:
  - When `doctor` checks a repo install different from the running launcher (`scope.root != SOURCE_ROOT`), it never imports adapter modules from `scope.root`. If all `pointers.json` and adapter `.py` files in `scope.root` match the trusted launcher byte-for-byte (no symlinks, no extras), it runs pointer checks using the trusted launcher's own modules; otherwise it skips pointer/adapter execution and warns while still running data-only ledger/file checks. `pointers.load_module()` also enforces path containment inside the declaring package.
  - Read-only git calls in `common.py` (`active_scope`, `repo_root`, `is_ignored`), `retention.py` (`check`, `controlled`, `tracked`, `hook_manager_files`), `doctor.py`, `repos.py` and `extensions.py` pass `-c core.fsmonitor=false -c core.hooksPath=/dev/null -c diff.external= -c core.pager=cat` (plus `--no-ext-diff --no-textconv` on `git diff`), so repo-local git config cannot run commands during `doctor`.
  - With both vectors closed, `doctor` stays safely read-only and keeps its prompt-free allow rule.

## 2026-11-30 (user-specific permissions and settings live in the env repo)

Labels: type=product, scope=loome

The agent had shown, after a workspace-init trial with the user's real Claude settings, that 52 of the user's 54 Claude allow rules were held in loome's `core/permissions.json` and `local` profile, and only 2 were written to the env repo (`migrate user` wrote the user's rules "minus what loome's own policy and the `local` profile already cover"). The user replied (verbatim below).

- **All user-specific permissions are stored in the user's own config repo (the env repo), next to the project ("business config") repo and the loome repo.**
- 〔Agent's reading:
  - There are three kinds of repo: loome, the project repo (the user's "business config repo": team rules, project docs, `.loome/config/`), and the user's env repo (the person layer). The business repos themselves stay untouched.
  - loome keeps only generic policy: its own commands, the safety asks and denies, and the project edit allow (2026-11-30, "project file edits without a prompt in the local environment"). The non-destructive local commands in `core/permissions.json` (git's read and local commands, `jq`, `ps`, `lsof` and the like) and the adapters' read-only tools count as generic policy and stay; the user may still move them out.
  - `migrate user` writes all of the user's own rules into the env repo's `environments/local.json`, including those loome's policy also has, and the same goes for the user's own hooks and settings (for example the sandbox keys).
  - The broad rules of the `local` profile (interpreters, package managers, `curl`, `scp`, linters and test runners) leave loome: they were the owner's, so they come back through the owner's env repo. This supersedes the "`local` environment profile: broad rules" bullet of "permission parity with the workspace" below.〕

### 用户原话

> I want to make sure all user-specific permissions have been stored in a user config repo, and there are businesses config repo and the loome repo right?

## 2026-11-30 (project file edits without a prompt in the local environment)

Labels: type=product, scope=loome

The A/B run on e80e175 (workspace `local/research/harness-skills-framework/ab-final-20261130-e80e175.md`) tied on interruptions, +0.01 per task. The loome arm got about 0.57 more Edit/Write prompts per trial, because it writes files with the file tools, and the bench runs both arms in permission mode `default`. The skill-system session asked the user whether to keep the criterion "fewer interruptions than the workspace" and add a project edit allow, or accept a tie for v1.

- **The criterion stays, and the `local` profile allows edits inside the project.** The permission policy gets a host-neutral `files` section: `["edit", <pattern>]`, relative to the session's project directory. `local` allows `**` and asks for `.claude/`, `.codex/`, `.loome/`, `.mcp.json`, `secrets.env`, `.env` files and credential and autostart paths at any depth (`.ssh/`, `.aws/`, `.config/`, `.npmrc`, `.pypirc`, `.local/bin/`, `Library/LaunchAgents/` and the like), in case a session starts in or above the home directory. A record hand-edited to another environment gets no files allow. Colleague, bot and cloud get no files rules, and a person profile outside `local` can't add a files allow, since only `local` may loosen.
- **Claude.** The rules go into `~/.claude/settings.json` as `Edit(./**)` plus `Edit(./<path>)` asks. A user-settings rule with `./` is relative to the session's current directory, which is the narrowest project scope Claude's syntax has. An `Edit` rule covers Write and NotebookEdit, and an ask beats a broader allow (code.claude.com/docs/en/permissions). Claude keeps prompting for its protected paths whatever the allow says. loome's existing `Read` deny on `~/.loome/secrets.env` also blocks edits to it. 〔Revised by "2026-11-30 (secrets-guard hook and doctor safety: decided by the agent)" above: Claude now denies `Edit(...)` on `secrets.env` and enforces read protection via the built-in `secret-guard` hook so sandboxed loome commands work.〕
- **Codex: no rule needed.** Its workspace-write sandbox already lets edits inside the project through without asking, and Codex has no path-scoped edit rule.
- **Session hook budget, found on the way.** On e80e175 loome's always-on rules came to about 2,109 of the hook's 2,300 estimated tokens, so the personal-rules pointer no longer fitted (two tests failed on main). The estimate counts 3 ASCII characters per token, which overcounts English Markdown by about a quarter, so the budget is now 2,450, still under Codex's 2,500. The always-on rules should not grow much more: the next addition needs shorter wording elsewhere.
- **Where it shows.** Restore records the rules with the environment, and the user install renders them. `loome status` prints them, `doctor` reports them missing if removed, and a restore of another environment takes them out.

### 用户原话

（经 skill-system 会话转达；问题是保留"打断次数少于 workspace"这条标准并为 loome 的 local 配置加项目内编辑放行，还是 v1 接受打平）

> Keep, add allow

## 2026-11-29 (output names records by the user's number)

Labels: type=technical, scope=loome

The A/B benchmark on 6636128 (workspace eval session, `ab-final-20261129-6636128.md`) failed task success on one regression: the new `--brief` output printed loome's `alias` first, so agents reported `D-ac888b0b` for `D-258` (7 of 15 decision lookups) and `IN-8ee7284f` for `IN-20261128-001` (intake, 0 of 5). The skill-system session asked for the user's number to lead every query output; the details were decided by the agent.

- Every record in `loome data` and `delivery` output leads with `number`, and `full_number` when the stored value is qualified. They come from the first `legacy` value; stored data is unchanged.
- `--brief` leaves out the alias of a numbered record. Full output keeps `alias` after the number, because scripts read it.
- Numbering records created in loome is not part of this: they have no user number and are named by alias.

## 2026-11-29 (fewer prompts on loome's own files, second round)

Labels: type=technical, scope=loome

The A/B benchmark on 35db613 (workspace eval session, `loome-ab/k5-20261129c`) counted 79 prompts on loome's own files in 120 Claude trials. The skill-system session asked for the remaining compound commands to be removed; the details were decided by the agent. These runs predate `loome status` and the router wording of the first round, so part of what they show was already addressed.

- **What caused them.** About 55 were portability tasks exploring the install and the clone, often to find a source checkout (`find /`) or to cut doctor's 135-problem result (`| tail`, `; echo $?`). 13 were store queries followed by a script, `head` or a loop over refs. 3 were batches of store writes. The rest chained a store query or `--help` with reads of the project.
- **`status` answers the setup questions.** It adds the source checkout, doctor's verdict and the current clone's state. It had also printed `restore` with the installed launcher, which refuses to run; it now names the checkout. The checkout path is machine-local, so it goes to `local/install-source.json`, not the ledger that a repo install commits.
- **`doctor`** shortens a long result per kind, so a rare problem stays visible, and prints the repair command.
- **Store output flags.** `get` takes several refs; `get` and `q` take `--brief` and `--clip`; `q` takes `--limit` and `--offset`. Output without these flags is unchanged.
- **No batch write command.** The `local` profile already allows each plain write, so the three batches only needed the wording "one command per record".
- **New read-only allows:** `delivery.py --help`, `delivery.py data --help`. Review rejected one for `retention check`: it takes any `--repo`, and its git commands obey that repo's config (`core.fsmonitor`), so it would run a clone's command unprompted (on Codex, outside the sandbox). For the same reason `status` imports no repo install's code and checks retention only in restored clones.
- **Deferred: `doctor` has the same exposure and is already allowed.** In a clone with a committed `.loome/`, it imports that install's adapter modules, and its retention check runs git with the repo's config. Trigger: now; it needs its own change and a decision on whether `doctor` keeps its allow. 〔Resolved by "2026-11-30 (secrets-guard hook and doctor safety: decided by the agent)" above: foreign repo adapters are never imported and read-only git calls disable repo-local hooks/fsmonitor/diff drivers, so `doctor` safely keeps its allow.〕

## 2026-11-29 (fewer prompts on loome's own files)

Labels: type=technical, scope=loome

The A/B benchmark on 967f62e (workspace eval session, `prompt_breakdown.py` over `loome-ab/k5-20261129` and `codex-heldout-20261129`) left the loome arm 0.73 prompts per trial on loome's own files with Claude (88 in 120 trials) and 0.44 with Codex (8 in 18). The skill-system session relayed the request to fix this without broad allow rules; the details were decided by the agent.

- **What caused them (Claude).** 37 were shell listings and reads of the install (`ls ~/.loome …; cat …/environment.json`) mixed into compound lines, mostly in portability tasks. 25 were loome's launcher inside a compound (`doctor; echo "exit $?"`, `--help`, `install --user --dry-run`). 16 were store queries with redirects, loops or a post-processing script. 8 were real installs or restores (writes, so they should ask), and 2 were batches of store writes. The router's "merge read-only queries into one command" pushed agents toward exactly those compound lines, which no narrow rule can match.
- **`loome status`.** A read-only command prints what agents were exploring for: the install, its source commit, the state root, the restored environment (person extensions, posture), the person layer, the restored clones, and the exact commands to copy. loome's core policy allows `status` and `--help`, the same way as `doctor` and `state-root`. `install --dry-run` stays unallowed: it runs only from a source checkout (an installed copy refuses), so a `<loome>` rule could never match a dry run that works. That part of the 25 still prompts. These are read-only launcher commands, so Codex's rule that only loome's own commands get an allow still holds.
- **Router wording.** "Merge read-only queries" now excludes loome's commands and reads of loome's files. The loome rule names `status` and lists what breaks a match: `;`, pipes, redirects, a trailing `echo $?`. It also says to read and list loome's files with the host's file tools where it has them, not `ls`, `cat`, `grep` or `sed`.
- **Not done here:** compound store queries need an output that agents don't post-process. That is a change to `core/delivery-workflow`, the data-store session's area.
- **Codex: a finding that needs the user.** On Codex the `intake add` allow rule matched, but Codex still ran the command inside its sandbox. The write to `~/.loome/local/data` failed ("readonly database"), and the model's escalation request is what prompted (6 of the 8). An allow rule can't fix this. The fix is a sandbox writable root for loome's state directory. Putting it in the `local` profile file (`$CODEX_HOME/local.config.toml`) works only for runs started with `codex -p local`. Putting it in the main `config.toml` applies to every environment, against "沙箱…只出现在 `local` 配置档". Which way to go is the user's decision; until then, Codex record writes prompt once per write. 〔Settled: "Codex: the local profile is the default" above.〕

### Deferred (from the conformance fixes below)

- **lefthook and pre-commit get a NOTE, not a merged line.** Trigger: the first project under loome that uses lefthook or the pre-commit framework, or install code being allowed a YAML parser. 〔Done 2026-11-30: block-style lefthook and `.pre-commit-config.yaml` configs are now merged with `# loome` lines and stripped on commit; unsupported YAML shapes fall back to a NOTE.〕
- **Nothing reads `owner-run.json` yet.** The bot deployment (its own repo) has to add those skills to owner-triggered runs; until then bot runs get no personal skills. Trigger: the next bot deployment change, or the deployment's move to its own repo.
- **Claude has no network posture.** Its sandbox allows network domains one by one, with no single switch. Trigger: Claude Code adding one, or a user needing a network posture on Claude (then map `network` to an allowed-domains list).

## 2026-11-29 (project rules and prompts on loome's own commands, after the final A/B run)

Labels: type=technical, scope=loome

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

Labels: type=technical, scope=loome

The final A/B run found a gap: a project's `.loome/config/permissions.json` was rendered only by a repo install, so with the default user-level install the project's connector read tools still prompted. The skill-system session asked for this fix; the user can overturn it.

- **`loome restore --repo CLONE` now renders part of the project's permission rules into clone-local files**, as it already did for the project's connectors. Claude gets `.claude/settings.local.json` (the host's own per-machine settings file). Codex gets `.codex/rules/loome.rules`, with ask and deny rules only, because a Codex allow runs outside the sandbox. Each restore regenerates them.
- **What goes in:** the project's ask and deny rules (stricter), and allows for tools of the connectors the project itself defines and restore rendered for that clone (the gap the A/B run found); a person connector with the same name gets none.
  - A project's command allows and other tool allows are reported, not applied. A clone may be a repo the user doesn't control, and the recorded rule is that only an environment profile loosens the posture.
  - This follows the independent review: the first version applied every allow, which let a project plant a Codex allow for its own committed code.
- **Never committed, never touching tracked files:** the generated files are in the retention excludes (`loome retention apply/check` now include them too). A file git tracks is never written, edited or deleted; restore reports a conflict instead. Ownership is recorded in the clone's own git directory (`<git dir>/loome/`), so it is never committed and moves with the clone. A user's own identical rule stays theirs, and re-runs leave the files byte-identical.
- **Trust is unchanged:** restore trusts a clone only when it rendered connectors for it. Ask and deny rules in an untrusted clone wait for the user's trust, so a project can't get its committed hooks loaded just by adding rules.
- **Teardown:** `uninstall --user` removes the rules again, as it does the connectors, for the clones restore remembers. A clone moved since keeps its record but is not found by that path.

## 2026-11-28 (permission parity with the workspace: decided by the agent)

Labels: type=technical, scope=loome

The skill-system session asked for this after the A/B screen: arm B prompted 206 times for Bash to arm A's 139. The work was done under the "does the work; asks only for decisions" principle; the user can overturn any of it.

- **Two causes, both fixed.**
  - loome's allow-list held only `loome doctor`, while the workspace allows about 90 commands and read tools.
  - loome lives in `~/.loome`, outside every project, so Claude asked before reading loome's own skills and docs. In the workspace those sit inside the project.
- **A host-neutral permission policy, rendered by each adapter (`permissions-host`).** Commands are word prefixes, and tools are `[server, tool]`. Claude gets `Bash(<words>:*)` and `mcp__<server>__<tool>` rules in `settings.json`; Codex gets `prefix_rule`s in `rules/loome.rules`. Claude's user install also adds the install root to `additionalDirectories`.
- **Where each workspace rule went** (rules taken from the workspace's `.claude/settings.json` and the owner's user `settings.json` on 2026-11-28; the coverage list is `dev/tests/fixtures/workspace-allow-20261128.json`):
  - **`core/permissions.json`:** 〔Partly revised by "2026-11-30 (user-specific permissions and settings live in the env repo)": these stay as generic policy, except `python3 -m unittest` and the linters, which had already moved to `local` and now go to the env repo.〕 local, non-destructive commands. These are git's local and read commands, the linters and type checkers, `jq`, `ps` and `lsof`, `python3 -m unittest`, and `loome doctor`. They name commands, not agent hosts, so they fit in core.
  - **The `local` environment profile:** 〔Superseded by "2026-11-30 (user-specific permissions and settings live in the env repo)" above: these rules are the owner's and now come from the env repo.〕 broad rules, meaning any interpreter, package manager, `curl` or `scp`. A recorded decision says only an environment profile may loosen the security posture, and allowing `python3 *` is close to bypassing prompts. The `cloud`, `bot` and `colleague` profiles don't get them. Restore records the profile's rules; the user install renders them and removes them when the environment changes.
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
  - **Code-running tools move to `local`.** 〔Superseded by "2026-11-30 (user-specific permissions and settings live in the env repo)": they leave the profile for the owner's env repo.〕 Linters and test runners (`eslint`, `prettier`, `vitest`, `python3 -m unittest`, `npx tsc`) execute project code, so they moved to the `local` profile.
  - **More commands ask.** The git commands that discard changes or branches now ask: `checkout --`/`.`/`-f`, `switch -f`/`--discard-changes`, `branch -D` and `worktree remove`.
  - **Codex renders only loome's launcher as allow.** A Codex allow runs the command outside the sandbox, and inside the sandbox Codex doesn't ask anyway, so Codex now renders only loome's launcher commands as allow.
  - **`secrets.env` stays denied.** Claude's user install now also denies reading `secrets.env`, because `additionalDirectories` would otherwise expose it. 〔Superseded by "2026-11-30 (secrets-guard hook and doctor safety: decided by the agent)" above: replaced with `Edit(...)` deny plus the host-neutral `secret-guard` `PreToolUse` hook so Claude's Seatbelt sandbox no longer blocks loome's own commands.〕
