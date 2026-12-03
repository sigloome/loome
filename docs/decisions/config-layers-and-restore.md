# Decisions: Config layers, retention and restore

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-12-03 (config changes are committed, rebased and pushed automatically: `loome.py config commit`)

Labels: type=technical, scope=loome

Agents and scheduled jobs change a project's shared config (`.loome/config/project.json`, `review-guide.md`, ...) in a project clone that may be on a feature branch with unrelated uncommitted changes. `loome.py config commit --repo R --message M PATH... [--branch B] [--no-push]` takes the named files (only under `.loome/`, no symlinks), builds a commit on the latest `origin/<target>` (default branch unless `--branch`) with only those paths replaced, using git plumbing and a temporary index, so the checkout, branch and other files are never touched or committed. It pushes without force and, when rejected, re-fetches and rebuilds (the rebase), up to 3 tries. A path whose target version differs from ours, from this clone's version (blob at the merge-base of HEAD and the target) and from the blob this command last pushed there (kept per worktree, remote and target in `refs/loome/config-pushed/`, so a weekly job repeating the change from a feature branch never conflicts with itself) is a conflict (exit 3) and nothing is overwritten. If the current branch is the target and nothing overlaps, it is fast-forwarded. `"sync": {"push": false}` in the user install config acts like `--no-push`. Review follow-ups: only regular, git-ignored-free, non-LFS files under `.loome/config/` are taken; a missing merge-base makes any differing target blob a conflict; only lost-race push rejections are retried; `--dry-run` writes nothing; git hooks are skipped because the commit is unattended machine-made config; after a successful push a local problem is a note, not a failure.

### 用户原话

> 这个最后也同步到共用的 loome 的 project 配置中，注意配置需要能自动 rebase 和 commit push

## 2026-12-01 (external installers stay minimal; old workspace deprecated)

Labels: type=product, scope=loome

Confirms the 2026-11-28 external-installer reading and resolves P6 / N5 on the old `~/code/workspace` folder:

- **External installers:** Do not build a separate heavy registry/catalog repo for external installers. Store only minimal metadata (source + basic info), let the agent handle installation, and have loome verify that it works.
- **Old `workspace` folder (P6 / N5):** Do not delete or overwrite `~/code/workspace`; keep it with a deprecated prefix/notice while using `loome-workspace` going forward (rename waits until parallel tasks referencing `~/code/workspace` finish, e.g. `~/code/deprecated-workspace`). This retires the N5 `.gitignore` migration for the old workspace folder (any remaining bot MCP gateway transition is handled under bot migration / Task 04).

### 用户原话

On external installers ("I don't want to do an external repo"):

> Do not build a separate heavy registry/catalog repo for external installers — just store minimal metadata (source + basic info), let the agent handle installation, and have loome verify it works.

On P6 + N5 (replacing old `workspace`):

> not, but add a prefix noting the folder is deprecated, I'll use loome ws in the future

On waiting until parallel tasks referencing `~/code/workspace` finish before renaming it:

> do as you recommend

## 2026-11-30 (config sync: decided by the agent)

Labels: type=technical, scope=loome

How the user's six 2026-11-30 decisions were built: three below in this file, plus "records synced …" in data-store.md, "user-specific permissions …" in permissions-and-prompts.md and "config repos at init …" in install-and-scope.md. Decided by the agent under "does the work; asks only for decisions"; the user can overturn any of it. Practice it follows: chezmoi and yadm keep dotfiles in a git repo and merge a target that changed on both sides three-way (chezmoi keeps the last applied state for that); git merge drivers merge structured files by content; `pass` keeps secrets out of the synced files and 1Password (`op read op://…`) and the macOS Keychain (`security find-generic-password -w`) hand a value to a command at run time.

- **User data and project data.** Project data: records of the shared kinds (decision, iteration, task, release, research, testrun) that name a project (`project` or `projects`); each goes to that project's repo. User data: the private kinds (intake, note), which were already kept off exports, and shared records that name no project; they go to the env repo, which is private. Link events go with their source record. A record whose project has no repo on this machine stays in the store until one is restored.
- **Files.** `records.loome.jsonl` at the env repo root and `.loome/records.loome.jsonl` in the project repo: the existing JSONL export, sorted by record and made stable (no device or time in its meta line), so the same records give the same bytes and a diff shows records, not noise. The existing merge driver is registered for both files clone-locally, now without `-diff` for JSONL, so they diff as text.
- **Three-way merge for config files** (`confmerge.py`), like chezmoi: a list is a set of items (rules, hook groups, paths), a connector is one item, any other value is one item. The base is what this machine last wrote into the env repo, kept in the user install's state root (never in a repo), so a rule removed here leaves the repo while another machine's additions stay. Without a base, items are added and nothing is dropped. A conflict is settled by `--strategy mine|theirs|merge` or `--replace`, at a terminal per item, and otherwise stops that file (exit 1, NEEDS YOU in init). A git hook keeps the repo's value without remembering it as decided, so the conflict is reported again (doctor too) until the user settles it.
- **When it runs.** `loome sync` by hand, and git hooks that restore writes into each project repo's own hooks directory (clone-local, like retention's pointers): `pre-commit` captures and exports, and stages the project's records file into the commit being made, with no network; `pre-push` pulls and pushes the env repo. Not the agent-side commit gate: it sees only an agent's commits, and the user said "when the workspace is doing commit and push actions". Not `post-commit`: it would need a second commit. A repo with a hook manager (`core.hooksPath`) or its own hook there gets a NOTE with the line to add, as retention does for lefthook. Hooks never block the user's commit or push, and do nothing while loome commits (`LOOME_SYNC_ACTIVE`).
- **Pushing.** Only to the upstream each repo already has; loome never adds a remote and never forces. On by default (the user's words); `"sync": {"push": false}` or `{"auto": false}` in the user install's `config/loome.json` turns pushing or the hooks off. init commits locally and pushes nothing.
- **What `migrate user` captures.** Every user rule with a loome form, in one spelling (`Bash(x *)`, `Bash(x:*)` and `Bash(x*)` are one rule). Skipped: rules loome wrote (its `permission-rules.json` record) that the person layer does not render (see "Upgrading" below) and posture values loome wrote (`posture-values.json`), because Codex's posture form is lossy (`accept-edits` renders as `on-request`, which reads back as `ask`). New: `hosts.<adapter>` with the user's own Claude hook groups (recorded as they are, home as `{home}`, never run) and the sandbox keys besides `enabled`. Restore renders them back in `local` only; `hosts` elsewhere is refused, since hooks run code and the sandbox keys loosen. When the host already has a rule in another spelling, restore adds none (`rule_key()` in the Claude adapter).
- **What loome keeps.** The `local` profile now holds only loome's own record writes and the project edit allow. The non-destructive commands of `core/permissions.json` (git's read and local commands, `jq`, `ps`, `lsof`, `tsc` …) and the adapters' read-only tools stay as generic policy; moving them out too is the user's call. A project's own broad rule in its settings (`npm *`) is now the project's, no longer "covered by the local profile".
- **Secrets.** `loome secret set NAME`: a hidden prompt (`getpass` on the terminal), or `--from-env VAR`, `--stdin`, or `-- COMMAND` (a password manager's output, never shown). A `command` resolver takes `{name}` inside an argument (`op://Private/{name}/credential`), so 1Password and the Keychain need no copy. `secret check` and doctor name missing and empty secrets; doctor skips command resolvers, which may prompt. The skill tells the agent never to type, print or copy a value and not to run `secret set` itself.
- **Other environments.** `init --env cloud|bot|colleague` runs the same flow with that profile. Only `local` captures host settings, creates `~/code/loome-env` by default, or renders `hosts`. A bot run writes nothing into the owner's env repo (its user part holds the owner's private intake). Tested in fake homes with local bare repos: a second machine, a cloud setup in a fresh home, a bot worktree, and a colleague with their own env repo.
- **Found on the way: "the project rules are too long for the session hook".** The hook's budget (2,450 estimated tokens) was spent on absolute paths: loome's own rules named the install's resolved path, and the project rules' header and links named the project's. A long home path (a fake home under `/private/tmp/…/scratchpad/…`) pushed the same 300-token rules over by about 30 tokens, while a short one fitted. Paths under the home directory are now shown as `~/…`, so the result no longer depends on where the home is. The margin is still small (about 20 tokens with the condensed workspace rules).
- **After the independent review.** A records file that holds records is never rewritten to an empty part (a worktree or a clone under another name had exported nothing under its directory name; the slug now falls back to the main clone's name). A pull leaves a rebase or merge in progress alone and aborts only a rebase it started. A push names the upstream (`git push <remote> HEAD:<branch>`), so `pushRemote` and `push.default` never send it elsewhere. A partial commit's temporary index gets no records file. A missing host settings file empties nothing in the env repo, and a hook applies no removal: removals, like conflicts, wait for a person. A value that is an object on one side and not on the other is one conflict. The export refuses a symlinked `--out` and writes atomically; sync refuses a records file or directory that is a link or leads out of the repo. A bot run commits and pushes nothing in the owner's env repo, and the pre-push hook writes no new export.
- **Upgrading an install an older loome made (b544696).** Rerunning init moves the user's rules into the env repo, removes the second spellings that loome wrote next to the user's own (`Bash(x:*)` beside `Bash(x *)`), and leaves no orphan: a rule loome recorded as its own counts as the user's only when the person layer renders it, so what the old `local` profile wrote is neither captured nor kept. Tested against that commit's own source (`dev/tests/test_upgrade_init.py`).
- **Not done here (listed for the user).** Codex's user-level hooks (`hooks.json`) and other host keys (Claude's plugins, theme) are not captured. Where the bot runs and whether its worktree preparation calls `init --env bot` is the bot deployment's (its own repo); the bot still runs with `--setting-sources ""`, so user-level settings reach it only through its plugin. A record two machines changed is still settled by hand (`loome data resolve`).

## 2026-11-30 (bots, cloud runs and colleagues restore from the same repos)

Labels: type=product, scope=loome

The agent had said: "Bots, cloud runs and colleagues aren't covered by this flow yet." The user replied (verbatim below).

- **The `bot`, `cloud` and `colleague` environments are set up by the same flow as the owner's machine,** from the same repos (loome, the project repo, an env repo), each with its own environment profile, which may only tighten. 〔Agent's reading: at least a cloud setup script entry, the bot's worktree preparation, and a colleague who clones the project repo with their own env repo. Parts that depend on where something is deployed (the bot's host) are listed for the user, not guessed.〕

### 用户原话

> they should be covered

## 2026-11-30 (host settings drift: captured automatically and by hand)

Labels: type=product, scope=loome

The agent had said: "Settings changes don't flow back: if you add a permission directly in ~/.claude/settings.json, nothing puts it into the env repo until you re-run migrate user. Nothing warns you that the two have drifted apart." The user replied (verbatim below).

- **Host-setting changes reach the env repo both ways.** 〔Agent's reading: both, an automatic capture plus a manual command; doctor warns while the host settings and the env repo differ.〕 The automatic part runs with the workspace's own commits and pushes ("config repos at init", install-and-scope.md).

### 用户原话

> can it be update automatically or manually

## 2026-11-30 (secret values: interactive and non-interactive, checked by doctor)

Labels: type=product, scope=loome

The agent had said: "init writes the secret names, and you fill in the values on each machine". The user replied (verbatim below).

- **Filling in secret values has an interactive and a non-interactive way, and doctor detects missing ones.** 〔Agent's reading: interactive is a hidden prompt per name; non-interactive reads an environment variable, stdin, or a password-manager command the user configures. doctor names missing or empty secrets, never values. The agent never types, prints or copies a value.〕 This refines "Downloads are opt-in … the user only types values" in "loome init: one bootstrap" (install-and-scope.md): the names are still added for the user, and now there is a command to set each value.

### 用户原话

> I think there should be interactive and non-interactive way to let user do these, and doctor command will detect it

## 2026-11-28 (config migration: decided by the agent)

Labels: type=technical, scope=loome

The skill-system session asked for the config half of the workspace→loome migration (v1; the data half is `loome data import`). The A/B arm B builder runs this command, so its project config comes from loome's migration rather than hand-written files. The user can overturn any of it.

- **`loome migrate config --from REPO [--to REPO]`** writes the project layer (`permissions.json`, `connectors.json`, `doc-budget.conf`) and reports everything else by layer: covered, person, machine, dropped. Reading host files is host-specific, so each adapter has a `migrate_read()`; classification and secrets are host-neutral code in `install/`.
- **Rules already in loome's policy or in the `local` profile are not copied into the project.** Broad rules belong to the environment profile (recorded decision), and copying covered rules would only duplicate them. 〔Superseded in part by "2026-11-30 (user-specific permissions and settings live in the env repo)" (permissions-and-prompts.md): the `local` profile no longer holds broad rules (they are the owner's, in the env repo), so a project's own broad rule stays the project's.〕
- **Secrets are names only, in loome's own format.** The request named `${NAME}`. loome's connectors.json writes `{"secret": NAME}`, resolved at start by `secret-exec`, and the migration keeps that format. A secret passed as a flag in `args` moves to an env variable named after the flag; the report asks to check that the server reads it. The output is checked against every secret value read, and is refused if one appears.
- **Found on the way and fixed:** `secrets.literal_in_args` caught only exact flags such as `--token`, so a literal `--figma-api-key=<value>` passed loome's connector validation. It now catches any flag whose last word is a secret word.
- **After the independent review:** credentials inside permission rules and hook commands are dropped and redacted in the report, and the leak backstop scans the report too. A Codex rule's decision is read wherever it stands among the arguments (a `forbidden` rule had become `allow`). Malformed types exit 2. Exact allow rules are not widened. Lost ask and deny rules get a warning section. Secret names carry the server's name when needed and never merge two credentials.
- **Not done:** migrate doesn't edit host files. It tells the user to remove the migrated servers before installing, because loome renders them and treats existing entries as conflicts.

## 2026-11-28 (restore, Claude MCP rendering and fingerprint)

Labels: type=technical, scope=loome

Agent-decided under the "when to ask" rubric, for items 5, 6 and 8 of the benchmark's minimum loome v1 (workspace `project/research/harness-skills-framework/eval-loop.md` §11.5). They follow "2026-11-28 (config layers and secrets in practice)" and the retention decisions; commands and file layouts are in `install/README.md`.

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

## 2026-11-28 (retention modes: declaration and enforcement)

Labels: type=product, scope=loome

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

Labels: type=product, scope=loome

- Each side effect loome produces in a repo gets a configurable retention mode: kept and committed in the repo; created while working but removed before committing; or ignored through git ignore rules. Design to be folded into the config-layers work.
- 〔Agent's reading: for repos the user doesn't control, "ignored" should use the clone-local `.git/info/exclude` rather than editing the repo's `.gitignore`.〕

### 用户原话

> Also, we should be able to set which side effects we can keep in the repo, and which ones we just create when we are working, but remove when committing them, or just set the side effects in gitignore

## 2026-11-28 (decisions after the env comparison)

Labels: type=product, scope=loome

Based on comparing the env export prototype with the workspace's actual environment (workspace `local/research/harness-agnostic-core/E-env-export-compare.md`).

- **User-level host settings are stored, so they are portable and the environment can be restored at any time.** This covers permissions, hooks and MCP settings; defaults that bypass permissions, such as `bypassPermissions`, are stored too.
- **Things installed from elsewhere are recorded by source only, not installed by loome.** For example an MCP server or skill installed from a git repo: for any kind, only the source and other basic information are recorded, and the agent restores it at run time (possibly just as a note in the agent's prompt); loome runs no heavy install flow.
- **Things changed locally and not stored in any repo have their content stored.** For example a skill edited directly on this machine: it is no longer installed from elsewhere but something new, so it is stored. It must also be convertible into "installed from a remote": for example, a forked and modified bot pushed to GitHub becomes a new source with its own install method.
- **The project layer uses git for storage and versioning for now, laid out the way the workspace does it today; the storage design must be extensible.** Features, decisions and other data may later be stored as Markdown, SQLite, a remote database or some memory software, so the storage will change. It plugs in through connectors or adapters and only has to be recoverable. Not implemented now; the design only leaves room for it.
- **No registry of external installers; keep it simple.** Record only basic information and let the agent restore it automatically. loome checks that it was installed as expected and gives what is wanted (for example, ext-suite can be checked with its own query or search tools).
- **ext-suite is one of the storage sources of project data, made an adapter.** A project will have many data stores and ext-suite is only one of them; ext-suite gets one adapter, and other sources each get their own. This direction is to be surveyed. 〔Confirmed 2026-12-01 above: no separate heavy registry/catalog repo for external installers; store minimal metadata, let the agent install, and have loome verify.〕
- **The user's decisions and words are saved on the spot.** Research, state and context are easy to reproduce; what the user said and decided is the hardest to replay, so the user's replies are recorded during each discussion. See the convention at the top of [the decision record](../decisions.md).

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

## 2026-11-28 (config layers and secrets in practice)

Labels: type=technical, scope=loome

Based on the survey in workspace `local/research/harness-agnostic-core/C-config-layers.md`; the prototype is on branch `research/config-layers`.

- **Ownership has five layers: loome, organization, project, person, machine.** The organization layer only has a reserved place for now; it is created when two projects share something. Two kinds of projection are not ownership:
  - Host adapters (Claude Code, Codex): only format translation and the host's own capabilities.
  - Environment profiles (local, cloud, bot, a colleague's machine): they decide the permission posture, which connectors are on, and where secrets come from. loome ships defaults for each environment; a deployment's own authorization (such as the bot's `policy/routing.json`) stays in the deployment, and loome provides only the schema and a doctor check.
- **Merge rules:** in the order loome < organization < project < person < environment < machine, a later scalar overrides an earlier one; permission lists are a union, and deny always applies; connectors are replaced whole by name.
- **Host files are all generated and never committed.** `.mcp.json`, `.codex/config.toml`, `settings.local.json` and Codex's profile files are deleted and rewritten by every restore.
- **The project layer is committed in the project repo.** What is committed:
  - `.loome/config/connectors.json`: neutral connector definitions, with secret names only;
  - `.loome/config/externals.json`; 〔Superseded by "decided by the agent under the 'when to ask' rubric": no `externals.json`. Each external source is one line naming its origin and how to check it.〕
  - `.claude/settings.json`: only project permissions and hooks. Permissions for host connectors and personal devices move out, to the adapter's local defaults and to the person layer respectively.

  The workspace migrates accordingly: `.claude/settings.json` is no longer ignored; `.mcp.json` and `.codex/config.toml` stay ignored and become generated files. The bot's MCP gateway also switches to reading the project's connectors and taking values from the owner's secret store outside the sandbox, instead of reading literal tokens in `.mcp.json`.
- **The person layer is a separate private GitHub env repo.** It holds personal preferences, personal skills (optionally limited to some hosts), personal connectors, personal external installers and the list of secret names. `~/.loome/user/` in the active install is only where restore lands it; the source is the env repo. Whether cloud setup can clone this repo has to be tested first.
- **Secret values live only in the machine layer.** By default they are in the 0600 `~/.loome/secrets.env`, which is kept on uninstall; macOS Keychain and 1Password are optional backends. By default values are injected per service with `loome secret-exec NAME… -- <command>`: each service gets only its own secrets, and they never appear in the environment of the host process or the agent. Host environment variables are only a fallback: Claude uses `${NAME}`, Codex uses `env_vars` or `bearer_token_env_var`. Claude's http servers can use `headersHelper`. Basis: tested on Claude Code 2.1.332, `${NAME}` in MCP fields is expanded and stdio servers inherit the host's whole environment; tested on codex-cli 0.163.0, nothing is expanded and the parent process's environment is not passed to MCP servers.
- **Only environment profiles loosen the security posture.** `bypassPermissions`, turning off the dangerous-mode prompt, and the sandbox and network settings appear only in the `local` profile; cloud, bot and colleague machines don't inherit them by default. Other layers may only tighten. (Original wording, quoted by later sections: "安全姿态只由环境配置档放宽。`bypassPermissions`、关闭危险模式提示、沙箱和联网设置都只出现在 `local` 配置档；云端、bot、同事机器默认不继承。其他层只能收紧。")
- **Codex environment profiles are generated as `$CODEX_HOME/<env>.config.toml` and chosen with `-p`.** Tested on 0.163.0, a `[profiles.x]` table makes loading fail. Codex's project trust and Claude's folder trust belong to the machine layer and are recomputed by restore from the clone's actual location. (Original wording, quoted by later sections: "Codex 的环境配置档生成为 `$CODEX_HOME/<env>.config.toml`，用 `-p` 选用。")

### 用户原话

用户看过 C-config-layers 报告第 6 节的四项建议（项目层入库并同步改 bot 网关、个人层单独建私有 env 仓库、密钥默认用 `secret-exec` 按服务注入、只有本机配置档能放宽安全姿态）以及其余按建议走的项后回复：

> 按建议，四项都同意

## 2026-11-28 (portable environments and config layers)

Labels: type=product, scope=loome

- **All configuration is portable and stored apart by ownership.** At least project and person: skills, docs, permissions, feature switches and so on that only matter to one project go with the project and are cloned into the environments that use it; personal ones (such as the weekly-report skill) belong to the person and are managed by the harness as personal side effects. They are stored apart and combined as needed in a new environment. Whether there is a better classification is to be surveyed.
- **Target environments:** the local workspace, cloud environments, the bot (with its sandbox), and colleagues' computers. The bot and its sandbox are just one environment, with their own permissions, connectors and so on.
- **Every setting gets an "intended owner":** the project, the person, or a host adapter (for example, cloud-related settings go in the cloud adapter). Where the current state differs from the intended one, it is listed, and then the whole is saved as a snapshot or in another form. When an environment is initialized with a chosen project, it is restored to the same state, so it stays consistent across environments.
- **Secrets belong to the person and are stored apart and kept secret (for example in a dotfile), never written directly into `.mcp.json` or other config.** They are put where they belong after the environment is initialized.
- **Everything is portable by default, and external installers (such as ext-suite) are listed in the manifest too,** so apply and doctor can assemble the environment and check that it is complete. 〔How "listed in the manifest" works is refined by "decisions after the env comparison": only basic information is recorded, the agent restores it at run time, and loome only checks; no registry of external installers.〕
- **Both Claude Code and Codex get adapters; Codex comes into use next week.** Where the two have the same capabilities they behave the same; a host lacking a few hooks or the like is acceptable. loome must be able to generate Codex's `config.toml`.
- **Where the environment manifest lives, and how the bot and sandbox take it over, is surveyed and tested first, then decided.**
