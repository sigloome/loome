# Decisions: Principles and process

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-12-02 (harness core is a skeleton; capabilities are plugins; the bot is loome plus bot plugins)

Labels: type=technical, scope=loome

Raised as workspace intake IN-92b5574a. The direction research is in the workspace at `project/research/harness-plugin-framework/`.

- **Core defines only the skeleton; capabilities become plugins or similar structures as far as possible, and are as flexible and configurable as possible.** 〔Agent's reading: core keeps the pipeline stages, the extension points and their contracts, plugin loading and the record store; host adapters, tool adapters, hooks, delivery-workflow features and bot features are candidates to move out. The plugin contract (manifest format, how extension points are declared) is not decided and is settled in a later decision.〕
- **The bot harness is loome plus bot-related plugins, not a separate structure.** 〔Agent's reading: the bot runs on loome's request pipeline in `core/workflow/`, with the DingTalk channel, the Claude CLI runner, the modes and the bot's side capabilities as plugins or plugin configuration, and keeps no second pipeline of its own.〕
- **The current blockers are agreed:** (1) the bot re-implements loome's request pipeline in `bot_handoff.py`; (2) `delivery-workflow` sits in `core/` although it is a capability, and hooks such as commit-gate depend on it directly; (3) the skill table in `core/router.md` is maintained by hand, so it should be generated from plugin declarations; (4) the bot only runs Claude CLI and only connects to DingTalk, leaving loome's `core/runner` and `core/channel` ports unused; (5) Claude Code plugins cannot add to `CLAUDE.md` and monitors do not start under `-p`, so host plugin formats are generated output, not where a capability is defined.
- **This is a standard for loome development and review** (the process side of this decision). It is in [AGENTS.md](../../AGENTS.md) ("Core skeleton and plugins") and in the review dimension [harness-architecture.md](../../core/skills/reviewing-changes/references/dimensions/harness-architecture.md) (HA). 〔Agent's reading: like "2026-12-01 (harness forbids enumerating natural-language copy)", it binds new and changed code. Existing hard-wired code, capabilities that still live in `core/` and the existing hand-maintained `router.md` table are not migrated inside unrelated changes, but a change adds no new hard-wiring to the pipeline code; the migration is its own work. Until the plugin contract is decided, changes use the existing extension points (`adapters/`, `pointers.json`, `user/extensions.json`, `core/environments/`) rather than inventing a new registration mechanism. When a capability has several variants (modes, hosts, channels, runners), shared pipeline code does not branch on their names; the difference lives in the variant's plugin, adapter or existing config. A single variant needs no new configuration (change-scope rule).〕

### 用户原话

The original request (intake IN-92b5574a):

> 将 harness 框架化，core 只规定骨架，能力尽量变成 plugin 等结构，且尽量灵活可配置
> 先调研一下有哪些方向

Replying to the finding that the bot harness hard-imports everything in `bot_handoff.py` and re-implements loome's `core/workflow` pipeline:

> 我希望 bot harness 是 loome 加上一些 bot 相关的 plugin，而不是两个独立的结构

Replying to the five blockers listed above:

> I agree with you
>
> and we should input it as a standard of loome development and review spec

## 2026-12-01 (built-in scheduled full-suite test trigger)

Labels: type=product, scope=loome

Extends "2026-12-01 (parallel test runner, diff-scoped pre-merge check and scheduled full suite)" below, mirroring the print-only trigger architecture of `--reconcile-trigger`.

- **Default scheduled test trigger (`agent-cron`):** recommend a host scheduled task (for example `/schedule` or recurring automation) that runs the repo's full-suite command (`sh dev/check.sh --full` for loome) on its configured schedule and records any test failure or newly skipped test into `loome intake`.
- **Built into `loome init` and `delivery.py`:** `loome init --test-trigger agent-cron|launchd|cron|manual` activates automatically when any repo in `.loome/config/project.json` sets `full_suite: "scheduled"` (and stays silent otherwise unless the flag is passed), persisting the choice in clone-local recorded answers. For manual setup or reconfiguration later, `delivery.py test trigger --repo <repo> [--mode agent-cron|launchd|cron|manual] [--repo-dir <path>]` outputs the print-only prompt, `launchd` plist, `cron` line, or on-demand instructions.
- **Print-only safety:** neither `loome init` nor `delivery.py test trigger` installs OS plists, crontab entries, or host schedules automatically.

### 用户原话

Replying to the recommendation to use a host scheduled task (`/schedule`) for daily full-suite runs (`sh dev/check.sh --full`) that log failures or newly skipped tests to loome intake, and asking whether to build it into loome:

> 我建议是这个，且内置到 loome 中，方便初始化和后续手动配置

## 2026-12-01 (default-continue autonomy: stop only at hard HITL gates)

Labels: type=process, scope=loome

Refines "2026-11-28 (core principles)" (principle 2) after agents paused mid-chain to ask whether to continue or offered optional next-step menus on already-authorized work.

- **Default-continue until a hard HITL gate.** Once the user has authorized a goal or plan, the agent executes the full authorized chain (research, design, reversible local edits, tests, independent review, verification, and implied follow-up/cleanup steps) without stopping at phase boundaries to ask "shall I continue?" or presenting optional next-step menus.
- **Stop only at hard HITL gates (`HITL-1`..`HITL-6` in `core/rules/asking-the-user.md`).** Stop and ask (with a recommendation) only when hitting an explicit user pause request, an unauthorized irreversible external side effect (pushing a shared branch, external sends/publishes, deploys, deleting persistent data), genuine unresolved ambiguity or an unmade product/architecture/framework-wide decision, a conflict with recorded decisions or the user's words, a risky database operation, or a credential/security/quota/platform-safety boundary.
- **Aligned across always-on rules and delivery skills.** `core/rules/asking-the-user.md` is converted to rubric checks (`HITL-1`..`HITL-6`), `core/router.md` carries the crisp default-continue boundary within the `session_rules.py` token budget, and `core/rules/change-scope.md`, `core/skills/following-development-process/`, and `core/skills/development-workflow/SKILL.md` remove ambiguous phase-stop phrasing while staying within the 200-line / 8,000-char `SKILL.md` budget.

### 用户原话

> 另外还看看这种情况怎么调整 loome 才能让 agent 直接自动进行，而不是停下来询问，默认需要在遇到必须 hitl 的地方才停下来，这里应该自动继续，调研测试后直接改到 loome 并应用

## 2026-12-01 (parallel test runner, diff-scoped pre-merge check and scheduled full suite)

Labels: type=process, scope=loome

Revises "2026-11-28 (loome's own pre-merge check: decided by the agent)" below, because the serial full suite grew past 25 minutes as integration tests expanded.

- **Pre-merge check runs only relevant tests (`sh dev/check.sh --changed`).** Diff-scoped selection maps changed source files through `dev/loome-project.json` (`map`), runs changed test files plus fast static guardrails (`test_skills.py`, `test_doc_budget.py`, `test_always_on_rules.py`), and automatically escalates to the full suite whenever a `full_triggers` file or an unmapped file changes.
- **Full suite runs periodically on schedule.** `dev/loome-project.json` sets `full_suite: "scheduled"` and `schedule: "daily"` for `sh dev/check.sh --full`.
- **Parallel execution by default.** `dev/run_tests.py` (Python stdlib only) distributes individual test methods across a persistent worker pool (LPT ordering so heavy integration modules queue first).

### 用户原话

> 另外 loome 现在全量测试跑的太慢了，看看能不能加速
> 1. 合 master 时只跑相关的测试，定期跑全量
> 2. 并行

## 2026-12-01 (harness forbids enumerating natural-language copy)

Labels: type=technical, scope=loome

Raised after the DingTalk bot rejected the owner's short consent `"记一条"` because `bot_intake.py` enumerated consent phrases in `CONSENT_ACT` (missing `"记一条"`) and required a 6-character minimum quote for owners.

- **No enumerating natural-language copy in harness code (both `loome` and `bot`).** Harness code must not use hardcoded phrase lists, keyword sets, or natural-language regex enumerations to classify or gate free-text copy or intent (user messages, agent replies, or prose docs). Natural-language phrasing is open-ended; enumerations inevitably miss valid wording and cause brittle false rejections.
- 〔Agent's reading of the boundary: let the LLM judge natural-language intent under rubric prompts, while harness code enforces only **structural and protocol invariants** — caller identity and role permissions, explicit protocol syntax (slash commands such as `/help`, `/projects`, `/dev`, CLI flags, structured IDs), secret/format validation, and verbatim containment checks (for example, verifying that a quoted consent slice actually appears in the current user message rather than chat history).〕
- 〔Agent's note on existing copy-enumeration regexes in `loome`: `core/hooks/signal_hook.py` and host transcript collectors (`NUDGE_RE`/`CORRECTION_RE`), `core/decisions/review.py` (`DEFERRAL_RE`/`GENERIC_REPLIES`), and `core/skills/auditing-permission-prompts/scripts/audit.py` (`NUDGE`/`ASKS`/`USER_ACT`) must not be extended with more words and need separate follow-up cleanup.〕

### 用户原话

Replying to the quoted note mentioning `CONSENT_ACT 正则本身也漏了「记一条」…`:

> 记一下 harness 禁止在文案相关的部分中使用枚举，包括 loome 以及 bot，其他的问题也修复并复测

## 2026-11-30 (switch to loome now, and build the rest with it)

Labels: type=process, scope=loome

Same reply as "decision labels and the capture loop" below, its second half.

- **Switch to loome now and use it to build the remaining work.** The decision labels and the capture loop (below), and the other open items, are built with loome itself rather than in the old workspace, so using it finds more problems along the way (dogfooding). 〔Agent's reading: the user runs the real `loome init` now; problems found while working in loome go into its records and are fixed there.〕

### 用户原话

> yes, but can we switch to loome first, and apply that harness to resolve these problem, in which we can find other problems meanwhile

## 2026-11-30 (decision labels and the capture loop)

Labels: type=process, scope=loome

Answers the survey pending in "decisions for loome are recorded in loome; a loop that collects decisions" below (survey: workspace `local/research/decision-types-and-capture/README.md`, which recommended labelling decisions instead of splitting them, plus a batched capture loop). On the labels the user had asked: "the process means the harness? the skills? if so, I think they can also be divided into the parts of common harness and user-managed, they should be done in different way. you may reject it if it's not reasonable enough", and "also label the related business repos". The agent then proposed the label set and eight answers below; the user's "yes" accepts all of them. Recorded only: not designed further or built here; it is built later, with loome itself ("switch to loome now" above).

- **Three labels on a decision:**
  - `type`: `product`, `technical` or `process` (process: how work and records run, at any level);
  - `scope`: `loome` (the shared harness: recorded in loome's docs, reviewed and pushed), `project` (the project repo and its record store), or `person` (user-managed, in the env repo);
  - `repos`: the affected business repos, by their registry name.
- **The survey's eight questions:**
  1. the labels above;
  2. a decision that mixes types is one record with a main `type`;
  3. raw messages are kept on this machine for 90 days, private, never exported;
  4. a notice at session start when review items are pending; they are reviewed in that session;
  5. sessions reviewed: loome, workspace and business-repo sessions on this machine; the bot later;
  6. agent deferrals and records that differ from the user's words are flagged for re-confirmation;
  7. preferences found are proposed as rules in the batch, never applied on their own;
  8. the store gets `type` (and `scope`, `repos`); loome's 67 decision sections are labelled in one batch for the user's approval; the workspace's 449 decisions are labelled only when touched.

### 用户原话

On the label set:

> the process means the harness? the skills? if so, I think they can also be divided into the parts of common harness and user-managed, they should be done in different way. you may reject it if it's not reasonable enough

> also label the related business repos

On the agent's proposal (the three labels and the eight answers):

> yes, but can we switch to loome first, and apply that harness to resolve these problem, in which we can find other problems meanwhile

## 2026-11-30 (decisions for loome are recorded in loome; a loop that collects decisions)

Labels: type=process, scope=loome

Said in the same message as "config repos at init" (install-and-scope.md), after the day's answers on permissions, secrets, record sync, drift and other environments; "these" means those answers.

- **These are decisions for loome and are recorded in loome's decision record** (done the same day: the 2026-11-30 sections in permissions-and-prompts.md, config-layers-and-restore.md, data-store.md and install-and-scope.md).
- **A loop that reviews the user's inputs and collects decisions.** 〔Agent's reading: recorded as a direction, survey pending; another session is surveying it, together with how decisions split into product decisions (kept with the project) and technical decisions (kept with loome). Neither is designed or built here.〕 〔Answered by "2026-11-30 (decision labels and the capture loop)" above: labels instead of a split, and a batched capture loop.〕

### 用户原话

> note that these are decisions for loome, it should be recorded. also there should a loop review user inputs and collect decisions.

## 2026-11-28 (loome's own pre-merge check: decided by the agent)

Labels: type=process, scope=loome

This puts the user's direction "loome's own development follows the development workflow, and testing is part of it" (2026-11-28, bench preflight section below) into practice. The main session asked for it. It conflicts with nothing the user said, and the user can overturn it.

- **Rule in `AGENTS.md`.** Main functions that are new or changed come with tests in `dev/tests/`. Before a merge into `main`, the full suite must pass on the branch rebased onto current `main`, and an independent review must clear its must-fix items. The rule links to the ported development-process and review skills and the change-scope rule; it does not repeat them.
- **Enforcement: `dev/check.sh`, which the merge step must run.** The script runs the full suite and prints `PASS` with the test and skip counts, or `FAIL … do not merge`. A run with zero tests fails on any Python version. It is lighter than the alternative of the self-installed commit gate running the suite in the loome repo:
  - the suite took 2–3 minutes in this session's runs, which would block every commit, not only merges;
  - `main` advances by fast-forward, which runs no git hook, so a hook could not guard the merge itself;
  - the commit gate is shared by every repo install, and loome-only logic does not belong in it.
- **No CI for now.** No GitHub Actions. The check is a step of the merge procedure in `AGENTS.md`, not something a machine forces.

## 2026-11-28 (core principles)

Labels: type=product, scope=loome

- Two principles are the basic idea of loome and take precedence in design conflicts; they are written out in [principles.md](../principles.md):
  1. Runs anywhere, configured once: it runs in the user's environment, in the cloud and as a bot, and its configuration is easy to share and portable.
  2. Does the work; asks only for decisions: it handles what it can automatically to cut human-in-the-loop time, comes to a human only for problems that need a decision, and otherwise continues.
- 〔Agent's reading: "It shall continue if the problem is that hard" is taken as "keep going even when the problem is hard, unless it needs a human decision".〕

### 用户原话

> I think I'd like to add award to the harness when we design it, which should be the basic idea of the harness.
>
> The harness should run in our environment, local cloud, or as a bot, etc., so that it shall be able to share the configuration easily, be portable, and it should do things.It can handle what it can handle automatically and reduce the time to reduce human-in-the-loop. If the agent meets a problem that needs a decision, it shall come to a human; otherwise, it shall continue.It shall continue if the problem is that hard.
>
> I think basically these two points, I'd like you to write them down in some docs in the harness repo. They are kind of decisions which are really important.

## 2026-11-28 (pushing and eval budget)

Labels: type=process, scope=loome

- loome `main` is pushed automatically after each reviewed commit (private repo; pushes go to GitHub and the GitLab mirror). Never force-push.
- The workspace is not pushed now; workspace pushes still need the user's go-ahead.
- Evals run on the user's subscription, not a separate API key, so they count against the daily quota.

### 用户原话

On pushing (choices picked): "Auto-push loome main" (and not "Push workspace now").

On the eval budget (choice picked): "Use my subscription".

## 2026-11-28 (decided by the agent under the "when to ask" rubric)

Labels: type=technical, scope=loome

These matched none of the ask cases (pause, framework-wide, irreversible, conflict with the user's words, database), so the agent decided them per its recommendation. The user can overturn any of them.

- No `externals.json`: each external source is one line naming its origin and how to check it (follows the user's "no registry").
- Data that exists only on this machine stays local for now; `doctor` flags it as not recoverable, and an export is added. Its final home follows the project-data storage survey. 〔Revised by "2026-11-30 (config sync: decided by the agent)" (config-layers-and-restore.md): the store's records are synced into the env repo and the project repos, and doctor names what is not synced yet.〕
- Codex's only hard enforcement is the pre-commit check; the doc-cleanup job never pushes on its own; the bot's Claude version is pinned at deploy, like its manifest.
- Pitfall notes about repos the user doesn't control go into the separate project store, tagged with the repo, not into that repo (follows "where project data lives").
- 〔Superseded: this conflicts with the user's accepted decision in "the bot is a channel, a workflow and an environment". There, humanizer is a loome skill that the bot's outbound workflow invokes as an explicit step (`/humanizer-zh <draft>`), and the bot-prompt style section was rejected ("Actually, I think we have made it wrong here…", then "Accept all three").〕 Humanizer: loome owns the style rules as a practice; the user gets an invoke-only skill; the bot prompt gets a short outbound style section.
- The architecture Claude Doc is archived with a banner pointing to this file and the README; it is no longer maintained.
- `research/config-layers` is not merged yet; it lands together with the retention-mode design. 〔Done 2026-11-29: the prototype is in `dev/research/config_layers/`, and retention landed in `install/loome_install/retention.py`.〕
- The bot migration-plan session starts after the storage and retention designs are settled.

Still for the user: storage option B (framework-wide, after the survey), the eval budget and API key (money and credentials), auto-pushing loome main (changes the push rule), pushing the workspace (shared remote).

### 用户原话

> Which of them do you think are not able to be decided by yourself automatically with respect to the rules? I told you to do things automatically

## 2026-11-28 (language of docs and skills)

Labels: type=process, scope=loome

- loome docs and skills are written in English by default. Workspace docs stay as they are; the workspace will be replaced by the harness soon, and its docs will be in English then.
- Existing Chinese docs in loome are not translated in bulk; switch them when they are next edited. 〔Agent's reading, not stated by the user.〕

### 用户原话

> In the harness, we shall write docs skills in English by default, but I don't think we should change the docs in the workspace. Currently, we just started in the harness ripple, which means noon and noon we will replace the workspace with the harness, and these docs would be in English at that time

## 2026-11-27

Labels: type=technical, scope=loome

- Adapters are packaged per tool, with one subdirectory per port inside a package. Formats shared by several tools (such as `.agents/skills` and Claude-style hook JSON) go in `core/formats/`. Code involving two tools belongs to the side that holds the credentials or the policy, and the other side only provides data through a core contract. Adapter packages don't import each other. The generic logic of a port (access control, confirming external writes and so on) goes in core.
- Source groups: `core/`, `profiles/`, `practices/`, `install/` (formerly called lifecycle), `adapters/`, plus `dev/`, which is not installed; there is no `tools` group.
- Config lives in two places: config that machines read goes in `.loome/config/`, registered in the install ledger as user-owned and kept on uninstall; project docs for people stay in `project/`.
- K's side questions go as recommended: the bot service later becomes its own repo; timesheets become a core port plus a TAPD adapter; third-party practices that are brought in are tagged with their source.
- Standard work-item state set: draft → ready → in_progress → verifying → released → done, plus cancelled; blocked is a flag, not a state. Extra fields: `resolution` (done, won't do, duplicate, cannot reproduce and so on), `duplicate_of`, `blocked_reason`, and verifying's sub-stages (testing; tested and waiting for release). Each project names in its config which platform state counts as released; a project without a release step can skip released. Based on comparing TAPD, Linear and Jira.
- The core includes an intake stage, which records requirements, bugs and so on raised internally or externally, before deciding whether to do them. Intake items are a separate entity, not a work item's initial state, and are stored only locally. 〔Revised by "2026-11-30 (config sync: decided by the agent)" (config-layers-and-restore.md): they are synced into the user's private env repo, never into a project repo.〕
  - States: new / needs_info / accepted / deferred / declined / duplicate / linked. needs_info records who it waits on and when to recheck; deferred records the recheck time.
  - Declining and marking a duplicate are decided by a person and need a reason; they don't have to go through deferred first.
  - duplicate can point to another intake item or an existing work item; the sources and attachments of the merged item move to the kept one.
  - Starting work creates a work item (initially ready; draft when a requirement doc still has to be written), or links an existing one. Both sides record it: the intake item writes `work_item`, the work item writes `sources[]`.
  - When a platform has an inbox state (such as Linear Triage), an adapter may mirror intake items there; the core model doesn't depend on it.

## 2026-11-26

Labels: type=technical, scope=loome

- Remotes: both a self-hosted GitLab and GitHub; GitHub first.
- The delivery core keeps the name `delivery-workflow` for now.
- A specialization may only be stricter than the base, never loosen its requirements.
- The classification registry is a separate section of the glossary; a common parent class is extracted once 2 shared instances appear.
- The internal work-item ID format is `wi-<ulid>`. Existing requirement folders named by TAPD ID keep their names, and an alias index is added.
- Hook event names follow Spec Kit's 6 common events (session_start, pre_tool_use, post_tool_use, user_prompt_submit, stop, session_end); each host adapter maps them to its own event names.
- Adapters are written by hand first; generating them is considered once there are 2 or more adapters of the same kind with obvious duplication.
- Asking directly in the session counts as the second real implementation of the human-interaction port, alongside DingTalk.
- Evals use promptfoo first, without depending on Docker. 〔Revised in implementation 2026-11-28, recorded 2026-11-30: the A/B bench uses `@anthropic-ai/claude-agent-sdk` and `codex app-server` directly instead of promptfoo; see [benchmark-and-eval.md](benchmark-and-eval.md#2026-11-30-benchmark-runner-direct-agent-sdks-instead-of-promptfoo-recorded-from-eval-session).〕 The first batch to land is the session ledger and commit trailers.
- The distribution repo's directory is `loome/`; once installed into a target repo, the install directory is `.loome/`.
- The harness is developed only in this repo. Work repos that use it install and upgrade it once features are developed, and don't double as places to develop it.
- 〔Superseded by the 2026-11-27 install scope〕 Don't create `~/.loome` for now. The harness's results and side effects go under the `.loome/` of the repo they are in, unless stated otherwise or truly necessary. Machine state (record store, ledger, run records, local repo paths) goes in `.loome/local/`.
- Whether install results are committed depends on the repo: this repo's self-installed `.loome/` is ignored, because it is only a packaging result; in work repos the install result is committed, while `.loome/local/` is still ignored. Nothing necessary in this repo may be ignored.
- Upgrades do no three-way merge. File ownership is judged by hash or fingerprint, and only managed files that have not been changed are rewritten; a change blocks, or the file is kept and listed. User content produced by the old flow is not touched; layout changes go through a separate migration command, which backs up first and needs a person's approval.
- Build products are not committed.
- The member repos of a multi-repo project can be cloned anywhere on the machine, without symlinks. The shared repo registry is committed; each repo's local path is recorded in a separate layer under `.loome/local/`, and agents find paths through the registry.
- When migrating an existing workspace: design first, then simulate the migration, and apply it for real only when that shows no problems.

## 2026-11-25

Labels: type=product, scope=loome

- The harness is a separate repo, installed by "copying into the target repo and committing" 〔an optional way since 2026-11-27; the default is a user-level install〕. Distribution as a host plugin comes later.
- It is named loome: dot directory `.loome/`, command line `loome`, environment variable prefix `LOOME_`. `loome` on PyPI is taken, so the package gets another name when it is published; check trademarks before going public.
- Host directories hold only pointers; the managed `AGENTS.md` block is optional and is asked about at init and doctor.
- Hooks target Claude Code first and other hosts second. The baseline of enforced checks is the pre-commit check and the evidence check before an MR; agent hooks only find problems earlier.
- The core layer is a generic delivery model with three specializations below it: business software, agent harness, bot harness. Inheritance has only one level, in the form "base + profile".
- Work items use internal IDs; platform IDs are only aliases.
- Both single-project and multi-project modes are supported. Cross-repo work is supported by default; across projects, records can be queried together, but each work item belongs to one project.
