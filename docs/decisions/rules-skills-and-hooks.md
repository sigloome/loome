# Decisions: Rules, skills and hooks

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-12-03 (user feedback becomes a test first)

Labels: type=process, scope=loome, repos=none

- When the user's feedback reports a defect or states expected behaviour that a test can assert, the agent writes a reproducing test in the repo's own framework and runs it red before changing code; after the fix it runs green and stays as a regression test (`FB-1`).
- The test names its source (bug alias, else the gist of the user's words) and is registered with `checks add --kind test`, with the user's words as source and the red run as oracle evidence, so the feedback chain tracks it (`FB-2`). `checks add` has no free-text source flag: `--derived-from` takes a bug, decision or AC record, so feedback without one is first recorded as a decision with `user_words`.
- Feedback that cannot be tested automatically (visual judgement, external system) is said so, and a rubric check or manual check step is recorded instead, never skipped silently (`FB-3`).
- Applies to feedback in any project, in chat, from the bot, or in reviews. Rubric rows live in `core/skills/following-development-process/references/feedback-test-first.md` (the skill keeps a pointer); the always-on rule in `core/router.md` points to them; `change-scope.md` item 7 and `DP-1` point to it. Red/green mechanics stay in `TD-4`/`TD-5`. 〔Agent's reading, where it deviates from the approved wording: `--derived-from` takes records only, so the user's words are carried by a decision recorded with `decisions record` (scope not `person`); bot feedback, which `decisions record` cannot capture, goes through intake to a bug item and the check derives from its `IT-…` alias; the oracle evidence is a recorded red run (`TR-…`), not free output; manual verification follows `TD-1` and `test record --env`, standing checks use a rubric check; formal bug items also follow `FB-2`; "in reviews" means the user's comments in reviews.〕

### 用户原话

> 另外，有些反馈需要用测试用例验证，应该在反馈的时候直接加上保证修的逻辑符合预期
>
> Yes, as drafted

## 2026-12-02 (host-specific parallelism adaptation across Claude Code, Codex and Antigravity, with L1–L3 verification)

Labels: type=product, scope=loome

The user asked to adapt loome's `parallelism` tiers (`max`, `conservative`, `off`) to each supported host's native configuration and orchestration capabilities, starting with loome's three existing hosts (Claude Code, Codex, Antigravity), enabling heavy orchestration (`agy` swarm, Claude Code Agent Teams) together with `max` by default, moving `agy-auto-swarm` from `loome-env` into loome's Antigravity adapter, and verifying every tier with L1/L2 automated tests plus a low-token L3 live-model verification harness.

- **Three-host scope:** Claude Code, Codex, and Antigravity. `core/` remains strictly host-neutral; host-specific config rendering, skills, and one-line session guidance live only inside `adapters/<host>/`.
- **Hard host config via `parallelism-host` (user scope, tracked in `parallelism-values.json`):**
  - **Claude Code (`~/.claude/settings.json`):** `max` sets `env.CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS = "1"` and `teammateMode = "auto"`; `conservative` clears loome-owned parallelism keys; `off` sets `env.CLAUDE_CODE_DISABLE_BACKGROUND_TASKS = "1"` (blocks background concurrency while still permitting a single foreground `Agent` call).
  - **Codex (`$CODEX_HOME/config.toml`):** `max` sets `features.multi_agent = true`, `agents.max_concurrent_threads_per_session = 6`, `agents.max_depth = 1`; `conservative` sets `features.multi_agent = true`, `agents.max_concurrent_threads_per_session = 2`, `agents.max_depth = 1`; `off` sets `agents.max_concurrent_threads_per_session = 1`, `agents.max_depth = 1`. Verified against `codex-cli 0.163.0` (`codex debug prompt-input`).
  - **Antigravity:** no settings file key for parallelism/swarm (App `config.json` is Language Server-owned; CLI `settings.json` has no parallelism knob); enforced via skill gating and `SessionStart` guidance.
- **Host-scoped adapter skills & tier gating (`pointers.py` `skill-links`):**
  - Skills under `adapters/<host>/skills/` link only to their owning host (preferring that host's dedicated `skill-links` directory so Antigravity-only skills do not leak into Codex via `.agents/skills`).
  - Skills may declare `metadata.loome-parallelism` (e.g. `max`) so `install`/`doctor`/`uninstall` link them only when the install's `parallelism` matches.
  - `agy-auto-swarm` moves from `loome-env` into `adapters/antigravity/skills/agy-auto-swarm/` (`loome-parallelism: max`); `adapters/claude-code/skills/claude-agent-teams/` (`loome-parallelism: max`) provides the matching rubric for Claude Code Agent Teams.
- **Host-specific `SessionStart` guidance within budget:** `core/hooks/pointers.json` passes `--host {host}` to `session_rules.py` (`_hook_records` expands `{host}` from the host adapter name); `session_rules.py` reads `<install>/adapters/<host>/parallelism.json` for the effective tier (respecting user > project > default precedence) and appends one compact `Host parallelism: ...` line while keeping `SessionStart` + project `rules.md` within both `CLAUDE_CAP` (10,000 chars) and `CODEX_TOKEN_CAP` (2,500 tokens).
- **Three-layer verification:**
  - **L1 (`dev/tests/test_parallelism.py`, in `dev/check.sh`):** 3 hosts × 3 tiers matrix for rendering, idempotency, tier-switch cleanup, `doctor` drift, `uninstall`, conflict protection, skill host isolation + tier gating, and `SessionStart` budget/output.
  - **L2 (`dev/tests/test_parallelism.py`, in `dev/check.sh`, skips only if binary absent):** validates rendered configs and hooks against real local `codex`, `claude`, and `agy` binaries in isolated fake `HOME`/`CODEX_HOME`.
  - **L3 (`dev/bench/parallelism/verify_parallelism.py`, manual/opt-in, low-token):** runs minimal-token live model probes (`--model haiku` / lightweight Flash, tiny synthetic 3-file read-only fixture, strict turn/token caps) on Claude Code and Antigravity across tiers to verify actual parallel vs sequential tool behavior (Codex has no model quota on this machine).

### 用户原话

> loome 的 parallelism 我想加上各个 agent 的适配，比如 agy 的 swarm。先调研一下其他 agent 都有啥类似的配置或者内置能力吗

On scope ("先只适配 loome 现有的三个宿主（Claude Code / Codex / Antigravity）") and enabling heavy orchestration (`agy swarm`, `Claude Code Agent Teams`) under `max`:

> 这 3 个
> 默认一起开

On testing:

> 并且需要用测试用例验证各个档位的能力是否匹配预期

On the proposed 3-host × 3-tier mapping, migrating `agy-auto-swarm` from `loome-env` into loome, and L1/L2 + low-token L3 verification:

> 是
> l3，但是需要尽量少消耗 token

## 2026-12-01 (parallel browser verification and reviews, plus opt-in host auto-swarm)

Labels: type=process, scope=loome

After observing an Antigravity PM-demo session serialize multi-surface browser checks into one reused browser subagent (10–12 minutes per round) and bundle multi-repo reviews into one reviewer, the user asked to fix loome's parallelism rules for browser/review fan-out and also add an opt-in Antigravity auto-swarm skill with clear thresholds and model policy.

- **`core/rules/delegation.md` ("Parallel browser verification and reviews", `PAR-1`..`PAR-4`):** Host-neutral rubric requiring parallel test-runner workers for automated browser E2E (`PAR-1`), parallel browser subagents/sessions per independent surface/flow instead of reusing one session across surfaces (`PAR-2`), avoiding concurrent calls to stateful single-instance browser tools (`PAR-3`), and per-repo/per-dimension parallel reviews (`PAR-4`).
- **`core/router.md` ("Parallel work" always-on bullet):** Tightened to name test workers, browser checks per surface, and reviews per repo while staying strictly within the `session_rules.py` token budget so project rules remain inlined.
- **Person-layer / host-specific extensions (in `loome-env`, not loome core):** `browser-default` documents the single-instance `edge-devtools` exception for parallel checks, and an opt-in `agy-auto-swarm` skill (`hosts: ["antigravity"]`) governs when Antigravity may invoke its native `swarm` tool automatically on high-threshold multi-track work.

### 用户原话

> for the parallelism in loome, I think sometimes the agents like agy fail to follow it, it didn't split thing like tests on browser into parallelizable tasks, like in the pms demo session, how can I fix it, if I let agent use swarm in agy, would it benefits? and can I let agent use it automatically?

After the agent proposed (1) updating `delegation.md` + `router.md` + personal `browser-default.md` with explicit parallel browser/review fan-out rules, and (2) adding an opt-in Antigravity auto-swarm skill with a size threshold and worker model policy:

> do both

## 2026-11-30 (parallel work uses git worktrees)

Labels: type=process, scope=loome

After seeing another session actively editing `~/code/loome-workspace` while an Antigravity follow-up needed a `.gitignore` update, the user asked that concurrent edits go through git worktrees and that worktree usage be included in loome's parallelism rule (quoted below).

- **`core/rules/delegation.md` ("Parallelism setting" -> "Worktrees for concurrent edits"):** Whenever concurrent tasks edit the same repository, or the shared checkout already has another task's active edits, each editing task creates its own git worktree on a dedicated branch (`git -C <repo> worktree add -b <branch> <path> <base>`) outside the shared checkout, leaves the shared checkout's working tree/stashes untouched (integrating from the worktree when the shared checkout is dirty), and cleans up after merging. Read-only work needs no worktree; multi-agent requirement splits keep the stricter protocol in `parallel-development.md`.
- **`core/router.md` ("Parallel work" always-on bullet):** States the worktree requirement directly in the always-on rule so every session receives it via `session_rules.py` within the host context budget.

### 用户原话

> if you need to edit them, edit with worktree

> also include the worktree usage in the loome parallelism part

## 2026-11-30 (parallel work by default, switchable: decided by the agent)

Labels: type=process, scope=loome

The user asked for parallel work as loome's default, with a config switch for other users (quoted below). How the switch works was decided by the agent; when asked whether a project should be able to restrict the user's setting (like `retention`), the user chose to keep user-wins for now and postpone project overrides until other people use loome on shared projects.

- **One setting, `parallelism`: `max` (default), `conservative` or `off`.** `max` splits independent work (research topics, code pieces with separate files, reviews) and runs it at once: parallel tool calls, parallel subagents, separate sessions where the host has them. `conservative` does so only for clearly independent, large pieces. `off` is sequential; delegating one piece to one subagent still applies. Meanings: `core/rules/delegation.md`, "Parallelism setting".
- **Where it is set and precedence:** `parallelism` in the user install's `~/.loome/config/loome.json` (the user's own choice), then the project's committed `.loome/config/loome.json` (resolved through `project_root()`, so mapped business repos inherit their project's default too); the first valid value wins. The user's setting wins over the project's because the cost and rate limits fall on the user; a project's value is the default for its team. Whether a project may restrict the user's value is postponed until other people use loome on shared projects.
- **How it reaches the agent:** the session-start hook adds one line, "Parallelism setting: `<value>` (from <file>)", after the always-on rules (home paths shortened via `short()`), and the router gains a "Parallel work" bullet saying what each value means. Both hosts run that hook, so no adapter renders anything; a change applies from the next session without a reinstall. An invalid value or symlinked config is skipped, never blocks a session.
- **Not changed:** write-ownership rules, the parallel-development admission conditions (they now also defer to the setting), and the delegation rules themselves.

### 用户原话

On parallel work as the default, with a config switch:

> do things as parallel as possible is also what I want for the harness, but it may be optional and can be switched off in config for other users; if our current harness doesn't support it, tweak it in loome

On whether a project's `parallelism` setting may override/restrict the user's (asked with recommendation: keep user-wins for now and switch to "a project can only restrict it" before other people use loome on shared projects):

> leave it

## 2026-11-30 (repos sync follow-ups: the user's answers)

Labels: type=product, scope=loome

The agent asked: "Accept my recommendations for the five open repos-sync points?" The five recommendations:

1. Shorten the migrated team rules (`rules.md`) and write them in English so they fit both caps (Claude 10,000 characters, Codex about 2,500 tokens) together with loome's always-on rules, so the full text reaches project and business repo sessions instead of a pointer. Keep every rule: condense, don't drop; list what can't fit. An independent agent checks the result against the original rule by rule. init must reproduce it without editing the old workspace (a condensed source that migrate leaves alone, or init offering it).
2. Leave the loome checkout out of `repos sync` by default, since it has its own AGENTS.md; add an opt-out field in the repository registry for any other repo.
3. In the `local` profile only, allow read-only access to the project repo from business repo sessions, so reading the team rules doesn't prompt; as narrow as the hosts allow.
4. Keep `modules/multi-repo` for now: `repos sync` covers the rules, not its worktree tools.
5. Apply the project's connectors and permissions in business repo sessions through the same machine map.

Applied:
- `init --rules FILE` writes FILE to `.loome/config/rules.md` without migrate's marker line, so migrate leaves it alone and a rerun reproduces it. The condensed English rules live outside every repo, next to the agent's worktrees (`loome-worktrees/workspace-init-data/rules.md`), and are passed with `--rules`. They come to about 300 estimated tokens and fit, with loome's rules (about 2,100 of 2,450), with a few tokens to spare. To make room, the project-rules header is the same short line in project and business repos (the "other repos' rules" always-on rule already says a repo's own AGENTS.md applies). Personal rules no longer fit next to them, even as a pointer; any growth of loome's rules turns the project rules back into a pointer.
- The rule-by-rule check classed each original rule as kept, covered by loome's always-on rules, or obsolete (replaced by loome: `setup.sh`, `link-skills.sh`, the rm guard, `local/todo.md`, the delivery-workflow docs reached through skills). It found two errors in the first draft (decisions now go to loome `decision` records, not the iteration's `index.md`; fixed) and suggested additions, now included. Not carried over, as minor or covered by skills: the dated snapshots in `local/machine/`, "at delivery, put conclusions into the business repo spec and the task platform" (the development workflow's stages), the note that `.claude/settings.json` is not committed in the old workspace, and "add a new business repo" as a trigger (the `adding-workspace-repository` skill's own description).
- `repos sync` skips a loome source checkout and any registry row holding `loome-rules: off`.
- The Claude adapter adds `Read(//<project>/**)` allow rules to the user install's settings for each mapped project, only while the `local` environment is restored. Codex needs nothing: its sandbox reads outside the workspace already.
- `restore --repo <business repo>` uses the mapped project's connectors and permission rules (rendered clone-locally and git-excluded, as for any clone; tracked files are never edited), and init passes the mapped repos. This replaces "nothing is written into the business repos" below with "nothing tracked". Unlike other clones, loome does not trust a business repo in the hosts: trusting would also let them run what that repo commits (hooks, servers) without asking, which the user has not agreed to. init says to open each one once and accept the trust dialog; whether loome should trust them is put to the user. init restores the business repos in a separate restore after the project's, so anything in their way is a NEEDS YOU line and never stops the project's setup. The read rule is not rendered for a mapped project at or above HOME.

### 用户原话

> Yes, accept all

## 2026-11-30 (project rules in business repo sessions: decided by the agent)

Labels: type=technical, scope=loome

The user decided that the team (project) rules also reach sessions started in the business repos, through `loome repos sync` ("workspace setup: the user's answers", install-and-scope.md). How was left to the agent; decided under "does the work; asks only for decisions". This is the reverse direction of "loading sibling repos' rules" (2026-11-27, a session in the workspace touching a business repo), which stays as designed and unbuilt.

Options surveyed (constraints: no edits to the business repos' tracked files or `AGENTS.md`, both Claude Code and Codex, within the hook size caps):

| Option | Claude Code | Codex | Writes into the business repo | Verdict |
| --- | --- | --- | --- | --- |
| The user-level session-start hook resolves the project from a machine-level map that `repos sync` builds from the registry | yes (SessionStart `additionalContext`) | yes (its SessionStart, tested in the Codex adapter) | nothing | **chosen** |
| Git-excluded pointer files in each business repo (a `.loome/config` link or copy, hidden by `.git/info/exclude`) | yes | yes | untracked files in someone else's repo; links can be committed by `git add -f` and confuse that repo's own tools | rejected: more invasive, and retention would have to own them |
| Host additional-dirs settings (`additionalDirectories`, `--add-dir`) pointing at the project repo | file access only | no equivalent | nothing | rejected: tested on 2026-11-27, they do not deliver rules files |
| A repo-level install in each business repo | yes | yes | commits `.loome/` | rejected: changes repos the user doesn't control |

- **The map** is `~/.loome/local/repos.json` (`{"projects": {project root: [repo roots]}}`), machine-local like `environment.json`, rebuilt by `repos sync` from the registry (`paths.repositories`, the same parser as init's business repo step). Only cloned repos are mapped. A repo with its own `.loome/config/` keeps its own rules and is not mapped; a repo two projects claim stays with the first (`CONFLICT`, exit 1), because the user has to say which project it belongs to.
- **The hook** adds the mapped project's `rules.md` as "Project rules", naming the project and its `project.json`, within the existing budget (9000 characters, 2450 estimated tokens; a pointer when it doesn't fit). The repo's own `AGENTS.md`/`CLAUDE.md` is loaded by the host as before and is said to win where it is more specific. `delivery.py`'s config lookup falls back to the mapped project's `project.json`.
- **doctor** (user install) reports map entries that drifted from a registry: a registered, cloned repo that is not mapped, a mapped one no longer registered or cloned, a project that is gone. The repair is the `repos sync` command it prints.
- Not covered: the project's connectors and permissions in business repo sessions (restore renders those for clones it is given); a registry row that should not get the team rules (for example the harness repo or a third-party fork) has no opt-out yet.

## 2026-11-28 (always-on rules through a session-start hook: decided by the agent)

Labels: type=technical, scope=loome

The main session decided this. The reason: the A/B stage-0 check found that rules were not reaching arm B. loome's rules live in `core/router.md` and `core/rules/`, but the `AGENTS.md` block is off by default. So the loome-arm agent could not quote the "use trash" deletion rule, which the workspace arm could. The decision follows the recorded ones: `AGENTS.md` is left alone by default, and hooks are stateless pointers. It conflicts with nothing the user said, and the user can overturn it.

- **A `session-rules` hook delivers the always-on rules on loome's common `session_start` event, for every session.**
  - The hook is `core/hooks/session_rules.py`.
  - It prints the "Always-on rules" section of `core/router.md` as `additionalContext`, about 4.6k characters, with absolute links.
  - A one-line pointer to the router and `core/rules/` comes before it.
  - The skill table and the full rules are not injected; the agent reads those files.
- **Claude Code runs it at startup, resume, clear and after compaction.** It is registered under `SessionStart` with no matcher, which includes the `compact` source.
- **Codex maps it to its SessionStart event.** Codex's SessionStart `additionalContext` reaches the session (tested; `adapters/codex/capability-map.md`, "hook output" row). Whether Codex runs SessionStart again after compaction is not verified. Its `PostCompact` is not a common event and is not mapped. The codex adapter README records the gap.
- **The hook is installed like every other hook.** Install registers it as a stateless pointer through the hook hosts, and Codex trusts it. Doctor reports it when missing or stale, and uninstall removes it. A missing script or router makes it a no-op.
- **The `AGENTS.md` block stays optional and off by default.**

## 2026-11-28 (built-in hooks: decided by the agent)

Labels: type=technical, scope=loome

Porting the workspace's three hooks (A/B v1 scope item 8). None of these matched an ask case in [principles.md](../principles.md); the user can overturn any of them. Code and details: [core/hooks/README.md](../../core/hooks/README.md).

- **The hooks live in `core/hooks/`, declared once with an `id`.** Hosts register all of them unless their `hook-host` lists the id in `skip_hooks`. Codex skips `rm-guard` and `doc-size` and registers only `commit-gate`, trusted at install, following "Codex's only hard enforcement is the pre-commit check" above; Claude Code registers all three. 〔Since "always-on rules through a session-start hook" above, both hosts also register `session-rules`.〕
- **One doc-size implementation** (`doc_size.py`) replaces the workspace's shell checker, its post-edit wrapper and the bot's Python copy. Its output is byte-identical to the workspace scripts on the workspace's Markdown, tested with the real budget and a tightened one. The budget file is the repository's own `.loome/config/doc-budget.conf`; there is no install-wide fallback, so repositories without a budget (including ones the user doesn't control) are not checked.
- **The commit gate also checks doc budgets of the files a commit takes.** User installs set no git hook, so without this the commit-time budget check would exist only in repo installs. The git `pre-commit` of repo installs runs the same check.
- **Gate evidence is read from `<state root>/requirements/`** in the workspace layout, and checked by the delivery workflow's `scripts/check_gate.py` found in the install. Without a checker the commit is allowed with a note, so the hook can land before the delivery workflow port.
- **Hooks only read.** They write nothing into the repositories they check, so they need no retention handling of their own. Registration follows the install scope: a user install writes only user-level host files.
- **A missing script is inert.** Host commands are `f=…; [ -f "$f" ] || exit 0; exec python3 "$f"`, as "a pointer whose target is gone exits 0" requires.

## 2026-11-28 (porting the workspace rules and core skills: decided by the agent)

Labels: type=technical, scope=loome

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

## 2026-11-28 (skill placement: weekly report, Figma, DingTalk, humanizer)

Labels: type=technical, scope=loome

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

## 2026-11-27 (loading sibling repos' rules)

Labels: type=technical, scope=loome

- Sibling repos' rules (AGENTS.md, CLAUDE.md) are delivered by a PreToolUse hook that `loome repos sync` generates from the repo registry: the first time a tool touches a registered repo, that repo's rules file is injected as additionalContext. Files are chosen the way the host does it (CLAUDE.md with its imports expanded when it exists, otherwise AGENTS.md); each is injected once per session, reset after compaction; when a file is too large, only its path and a summary are injected, and the agent is told to read the whole file. additionalDirectories only handles file access. Basis: tested on Claude Code 2.1.332, `--add-dir`, external `@` imports, symlinks and nested AGENTS.md all fail to deliver the rules; hard links break silently on checkout or atomic save, so they are not used. Survey in the workspace's `local/research/agents-md-loading/`.
- The hook script, rule table, dedup state and injection log live under the `.loome/` of the install in use, and host config holds only a pointer. The pointer is recognised by its `…/.loome/…` command path; uninstall removes only that entry, and doctor can repair it. When the pointer's target is gone, the hook exits 0 with no output. Each install handles only the repos in its own registry.
- Pointers follow the install scope: a user-level install registers in user-level host config (`~/.claude/settings.json`, `~/.codex/hooks.json`), a repo-level install in that repo's `.claude/settings.local.json` (per machine, not committed). 〔The survey session originally registered it in the workspace's settings.local.json by default; aligned with the same day's decision to install at user level by default.〕
- Not verified: Codex hooks (this machine's Codex account can't run models); whether subagents trigger the parent session's hooks.
