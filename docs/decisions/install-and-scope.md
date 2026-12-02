# Decisions: Install, scopes and pointers

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-12-02 (apply loome changes after merge without asking)

Labels: type=process, scope=loome

- **Reinstall after merge, no consent step.** When a loome change has landed on `main` (merged and pushed), the agent reinstalls the user install (`~/.loome`) from the main checkout with `install --user`, runs `doctor` and reports the result, without asking the user first. The user install is personal and local, and the next reinstall redoes it, so this is not a HITL gate. Worktrees and unmerged branches are never installed. Rule: `AGENTS.md`, "Apply after merge".

### 用户原话

> loome 做完后应该自动应用，不要再让我同意了

## 2026-11-30 (simpler init and optional repo discovery)

Labels: type=product, scope=loome

Raised by the user during the 2026-11-30 switch to loome, after seeing the long flag list needed to settle `REVIEW` items and after registering business repos by hand.

- **Simple `loome init` with later changes.** At a terminal, `init` prompts for each `REVIEW` item with the recommended answer as the default (pressing Enter accepts it), and offers to clone missing business repos or scan a folder. Settled choices are saved clone-locally (`<git dir>/loome/init-answers.json`) so reruns need no long flags. Without a terminal, `--answers FILE` (or committed `.loome/config/init-answers.json` / recorded answers) supplies choices, and `--yes` applies recommended defaults. Everything can still be changed later via flags, the answers file, or editing `.loome/config/`.
- **Optional repo discovery at `init`.** `--scan DIR` (repeatable, or offered interactively at a terminal) scans the named folders for git repositories (excluding the project repo, env repo, old workspace, loome checkouts, repos with their own `.loome/config/`, and already-registered repos). Interactively, `init` asks whether to register all, choose one by one, or skip; non-interactively without `--yes`/`--register-repo`, it prints the discovered list and suggestions for the initializing agent to decide. Selected repos are registered in the project's repository registry (with URL credentials stripped), synced via `repos sync`, restored, and flagged for host trust dialogs where needed.

### 用户原话

On simplifying initialization:

> why's the initialization so complicated, can user just run a simpler one and change configs later?

On optional repo detection at initialization:

> add a todo after loome ready: at initialization, there should be an optional functionality to detect repos in specific folders, and them make them ready, you may ask user if in an interactive way or tell the agents which is initializing loome

## 2026-11-30 (config repos at init: pick or create, diffs and conflicts, sync with the workspace's commits)

Labels: type=product, scope=loome

The user added this after the five answers on the same day (permissions in the env repo, secrets, record sync, drift, and "they should be covered" for bots, cloud and colleagues), with no new question from the agent in between; "these" in the second line means those decisions.

- **At init the user sets or creates the repos that store the configs** (the env repo and the project repo), and can replace or add their config in repos that already exist. 〔Agent's reading: by path or git URL; prompts when a terminal is attached, flags for runs without one.〕
- **Replacing or adding needs a way to detect and handle diffs and conflicts.** 〔Agent's reading: show the diff; for each conflict the user keeps theirs (this machine), takes the repo's, or merges; nothing is overwritten silently; `--yes`/`--strategy` decide for runs without a terminal.〕 This supersedes "`migrate user` runs only when the env repo is created" in "loome init: one bootstrap" below.
- **Config repos are committed and pushed when the workspace commits and pushes.** 〔Agent's reading: the project repo's own commit and push run the sync (records export, host settings capture, the env repo's commit and push); pushing goes only to remotes the user set; on by default, with a setting to turn it off.〕
- The second line ("these are decisions for loome", a loop that reviews user inputs) is recorded in principles-and-process.md, "2026-11-30 (decisions for loome are recorded in loome; a loop that collects decisions)".

### 用户原话

> when initializing, user can set or create repo to store the configs, and user can replace or add its config to existed repos, it requires a way to detect and handle diffs and conflicts. and it'd better to commit and push when the workspace is doing commit and push actions
> note that these are decisions for loome, it should be recorded. also there should a loop review user inputs and collect decisions.

## 2026-11-30 (workspace setup: the user's answers)

Labels: type=product, scope=loome

After the hands-off workspace-init trials, the agent asked: "Accept my recommendations for the six setup decisions?" The six recommendations:

1. **Where the setup starts:** from the loome checkout (a new machine clones loome first anyway); the old workspace is not edited. Started elsewhere, a fresh agent followed the old workspace's own setup docs and never opened loome.
2. **Partly replaced modules:** keep the trial's picks (drop `modules/agent-tooling`, `delivery-workflow`, `dev-handbook`, `agent-delegation` and `doc-conventions`, keeping their skills humanizer-zh, reading-dingtalk-chats, domain-modeling, grill-with-docs, grilling and summarizing-requirement-mrs, plus `docs/dingtalk-doc-sync.md` and `docs/documentation-guide.md`, which other kept files link; drop `codex-compatibility-review.md`), with three changes: `drafting-weekly-report` goes to the personal env repo, not the project repo (as decided in "skill placement: weekly report, Figma, DingTalk, humanizer"); `modules/multi-repo` is kept until `loome repos sync` exists; the Figma and DingTalk skills stay in the project repo for now and move to adapters later, as a separate decided item.
3. **Team rules in business repo sessions:** they reach sessions in the business repos through `loome repos sync`, the item decided on 2026-11-27 and never built; build it now.
4. **Env repo:** `~/code/loome-env`, with a private GitHub or GitLab remote the user picks later; nothing is pushed.
5. **Business repos:** cloning the missing ones with `--clone-repos` is OK; the user runs it in the real setup.
6. **`local/requirements/`:** left in the old workspace for now.

Applied: `init` defaults the env repo to `~/code/loome-env`, takes `--person-skill` for a skill that goes to the env repo, keeps `multi-repo` (it holds no loome skill, so nothing drops it), says that uncommitted edits are copied, and runs `repos sync` (see rules-skills-and-hooks.md, "project rules in business repo sessions"). `modules/multi-repo` stays even though `repos sync` now exists; dropping it is a later decision.

### 用户原话

> Yes, accept all

## 2026-11-30 (loome init: one bootstrap, also a project repo from a workspace: decided by the agent)

Labels: type=technical, scope=loome

Background: a hands-off trial (a fresh headless agent in a fake home, asked to "set up my loome workspace at … from …/workspace") found no loome path for it: the agent cloned the old workspace as it was, and loome was never installed, migrated or imported. The user had agreed on the target layout: loome at user level in `~/.loome/`; a new project repo holding `project/`, the team rules, the team-specific skills and `.loome/config/`; business repos stay siblings; modules loome replaces are not copied; records go to the store. Decided by the agent under the "does the work; asks only for decisions" principle; none of it conflicts with a recorded decision.

- **One command, `init`, chains the existing steps** (install, the person layer, the project repo, copy, `migrate config`, project config, commit, `data import`, business repos, `restore`, secret names, doctor), so a setup is one command and a rerun is a no-op. No new layer or format: it only orders what exists, plus the copy step and the delivery-config mapping that core/delivery-workflow/README.md already described.
- **What loome replaces is decided by generic rules, not by names of the workspace's modules** (the repo holds no project data): harness entry points, the git hooks directory, skills named like loome's, and a directory whose skills are all loome's. Partial cases are reported as `REVIEW` and settled with `--drop`/`--keep`, by a recorded decision or by the user.
- **Commit before restore**, because restore hides an uncommitted `.loome/config/` from git.
- **Records are imported from the old workspace as root**, so its ignored `local/intake/` and `local/requirements/` count; the project slug is its `project_id`.
- **`init` is also the fresh-environment bootstrap** asked for in "bench preflight, fresh-environment bootstrap, and testing loome itself" (benchmark-and-eval.md): one entry chains install, the person layer, the project repo (`--from`, `--clone` or new), records, business repos, restore, secrets by name and doctor, and ends with PASS / NEEDS YOU lines. The skill `setting-up-loome` is the agent's how-to.
- **First machine:** with no `--person` and none recorded, init creates a local env repo `~/code/loome-env` (first written as `<parent of the project repo>/loome-env`; the user fixed the path in "2026-11-30 (workspace setup: the user's answers)") filled by `migrate user`, commits it and pushes nothing; the summary gives the commands to add a private remote. `migrate user` runs only when the env repo is created, so an empty new machine never overwrites a real env repo. 〔Superseded in part by "2026-11-30 (config repos at init …)" above: an existing env repo now gets this machine's settings too, through a diff with per-conflict choices, never overwritten silently.〕
- **Downloads are opt-in:** business repos are cloned only with `--clone-repos`; otherwise init prints the clone commands. Secret names are added commented out to `~/.loome/secrets.env` (0600), so the user only types values; init never reads or copies a value. 〔Refined by "2026-11-30 (secret values: interactive and non-interactive, checked by doctor)" in config-layers-and-restore.md.〕
- Not done here: the store stays per machine (a recovered machine gets records by `data merge` of an export). 〔Superseded by "2026-11-30 (records synced into the env repo and the project repo)" in data-store.md.〕

## 2026-11-27 (reproducibility and AGENTS.md injection)

Labels: type=product, scope=loome

- **Core principle: reproducibility.** The harness's whole effect in a repo is determined by three inputs only: loome's source, the project's harness config (`.loome/config/`), and the user's own config and skills. With the same three, the same functionality is obtained again. Generation and injection are designed by this principle, and tests rely on it to build environments. The agent's decisions are random in themselves, so behaviour is not guaranteed to be identical.
- **Injection is stateless and idempotent.** Content written into host files (such as `AGENTS.md`) can be deleted and regenerated directly. Ownership is not judged by a ledger, a hash or machine state, and regenerating gives byte-identical results. Updating means deleting the injected content, then regenerating it.
- **`AGENTS.md` is changed as little as possible.** Nothing is written by default. When it is really needed, only a short block is injected: when to use loome, plus a link to the skill router doc. No module list or rule text goes in. The repo's existing content is untouched.
- **The injection markers are `<!-- loome -->` … `<!-- /loome -->`.** They replace the original proposal's `harness:begin/end`.
- **Skills are split by ownership and saved as side effects, so the environment can be reproduced.** At least project and user; the workspace's current skills are mixed for historical reasons and are reclassified during migration. Skills that loome manages live in the `.loome/` of the install in use, are synced to each host by symlinks, carry a kind tag, and can be reproduced in a new environment. Four kinds: loome (follows loome's version, in the install copy), project (committed in the project repo), user (the user's own directory, kept on uninstall), external (managed by other installers such as ext-suite, host plugins and built-ins; loome only records the source and version, never copies or changes them). The root directory of the symlink target is the kind, and `metadata.loome-kind` in `SKILL.md` is an extra tag; skill names are globally unique. Each skill's classification and the location of the user directory are open; the proposal is in workspace `local/research/harness-skills-framework/skill-types.md`. Basis: tested on Claude Code 2.1.332 and codex-cli 0.163.0, both follow symlinks to load skills; Claude reads `.claude/skills` and `~/.claude/skills`, Codex reads `.agents/skills` and `~/.agents/skills`, so Codex no longer needs `~/.codex/skills`. (Original wording of the kind rule, quoted by later sections: "软链目标所在的根目录即类型，`SKILL.md` 的 `metadata.loome-kind` 另作标签".)
- **The command line is mainly for agents, not for people.** A separate skill for creating CLIs unifies how agent-friendly CLIs are written.
- **Goal: users can install, uninstall and upgrade the harness easily, and every situation is easy to reproduce and test.** The mechanisms below are weighed against this goal.
- **Goal: the harness environment can be synced between environments.** The user's own side effects and each project's side effects can be saved and then reproduced automatically in other environments: the bot, cloud environments, colleagues' computers. The mechanism is to be surveyed.
  - The survey suggests `loome env export` / `loome env apply`, with a user environment manifest (loome version, an allow-list of user config, user skills, secrets recorded only by name and source). Survey in the workspace's `local/research/harness-agnostic-core/E-env-sync.md`.
  - The environment manifest sits in the test directory for now. The export is first compared with the current workspace's actual environment; whether it goes into a separate private repo is decided after that comparison.
  - Personal records (runs, tasks and steps under `local/`) are not synced for now. 〔Superseded by "2026-11-30 (records synced into the env repo and the project repo)" in data-store.md.〕
  - Whether the bot loads the user skills in the environment manifest (which widens what the bot trusts) is discussed in a separate session.
  - Known conflict: the bot runs with `--setting-sources ""` and a read-only plugin built per run, and cloud environments start from a fresh clone each time, so a user-level install reaches neither; a plugin or a setup script has to take it over.
- **Two install scopes: by default at user level (`~/.loome/`), effective for every repo; optionally into a working directory's `.loome/`, to pin a version or commit it.** This replaces the 2026-11-25 "copy into the target repo and commit" as the only way, and also the 2026-11-26 "don't create `~/.loome` for now".
- **Records always follow loome:** whichever install is in use, the record store, ledger and run records are under that `.loome/`'s `local/` (`~/.loome/local/` at user level, `<repo>/.loome/local/` at repo level).
- **Host pointers are stateless:** skill links, settings entries, hooksPath, ignore rules and so on are recomputed from source plus config at every install, with the old ones deleted and rewritten; uninstall finds them by marker or link target, not by a ledger. Files copied into `.loome/` are still owned through the hash ledger, and a local change blocks.

## 2026-11-27 (implementing install scopes and stateless pointers)

Labels: type=technical, scope=loome

- Commands: `install` (user level by default), `install --repo <repo root>`; `doctor` and `state-root` without a scope argument use the install that the current directory uses.
- When both installs exist, a repo with a repo install (judged by `<repo>/.loome/install-ledger.json`) uses the repo install, and everywhere else uses the user install. The two configs are not merged; `LOOME_STATE_ROOT` applies to both.
- The user install's pointers: the `~/.claude/skills/<name>` and `~/.agents/skills/<name>` symlinks, and one doctor allow entry in `~/.claude/settings.json`. No global `core.hooksPath` is set (it would disable every repo's own hooks), so the pre-commit check only comes with a repo install.
- `pointers.json` can limit an entry to `user` / `repo` with `scopes`; `{loome}` in values is expanded per scope. git's `core.hooksPath` and the `.loome/local/` ignore rule are repo-level only.
- Pointers are recognised by "target inside the install directory" (symlinks), "value equals the declared value" (JSON entries, git config) and the `# loome` marker (`.gitignore`); declarations are read from both the source and the installed copy. Every install deletes all the pointers it finds and writes them again; JSON is uniformly indented by 2 spaces, with loome's entries at the end of lists. The cost: a user's own entry with the same value is taken as loome's.
- The ledger records only the files copied into the install directory, with paths relative to it; the `pointers` field is removed.
- This repo's self-install becomes `install --repo .`.
- Room left for the sibling-repo rules hook: `json-list-item` can declare `"match": "command"`, which recognises an entry by whether its `command` string points into this install's directory (`…/.loome/…`); the value can be a JSON object. The user level only recognises `~/.loome/`, `$HOME/.loome/` and absolute paths, and the repo level only the repo's own `.loome/`, so the two levels never take each other's entries. Entries generated by `repos sync` will later join the same computation as pointers computed from config, with no separate ledger; its own declaration has to state the location (such as the repo level's `.claude/settings.local.json`).
- Statements in the previous section ("install and doctor") such as "pointers are recorded in the ledger and undone by `written`" and "`.agents/skills` is recorded in the ledger" are replaced by this section.

## 2026-11-27 (install and doctor)

Labels: type=technical, scope=loome

- The install command is `python3 install/loome.py install --target <repo root>`, and it runs only from the source repo; doctor uses the installed copy, `python3 .loome/install/loome.py doctor`. Only the Python standard library is used.
- The install ledger is `.loome/install-ledger.json`, committed with the install result (not in `.loome/local/`): other clones need it to judge file ownership when they upgrade. The ledger holds only the source commit and the target state, with no timestamps or machine absolute paths, so reinstalling the same source is byte-identical.
- Pointers are declared by a `pointers.json` at an adapter package's root or under `core/formats/<format>/`; `install/` implements only the generic record types: `symlink` (expanded from `skill-links`), `json-list-item`, `git-config`, `gitignore-line`. `pointers.json` is install metadata, not a port.
- `install/` may assume the target is a git repo (checking ignore rules, writing `.gitignore`); git hooks and `core.hooksPath` belong to `adapters/git/`.
- Skills are placed as one symlink per skill in `.agents/skills/<name>` and `.claude/skills/<name>`, never by linking the whole directory, so skills already in a host directory are unaffected. Skill names must be unique across all groups.
- By default a conflict blocks the whole install with no change (exit code 1); `--skip-conflicts` applies the rest, leaves conflicting items as they are and lists them (exit code 3). A pointer left out this way is recorded in `local/skipped-pointers.json`; while the user's own entry still blocks it, doctor shows it as a warning, not a problem. `restore` and `init` take the flag too and pass it to every install and restore they run (2026-11-30). `migrate user` leaves a connector whose command is inside an application bundle (`/Applications/*.app/`) in the machine layer: it belongs to that app, not to the person. An existing host location with different content (a symlink pointing elsewhere, another `core.hooksPath`, a hook already in `.git/hooks`) is a conflict too.
- Pointer records carry `written`, and uninstall undoes only what loome itself wrote; entries that were already satisfied before the install stay.
- User-owned files come from `install/templates/`; for now that is only `.loome/config/loome.json` (`state_root`, default null).
- Uninstall is implemented: it keeps `.loome/config/` and `.loome/local/`, and keeps the ignore rule for `.loome/local/` while that directory remains.
- Pre-commit check: `adapters/git/hooks/pre-commit` runs doctor and blocks the commit when it finds problems.
- The host pointers that this repo's self-install writes (`.agents/skills/loome-*`, `.claude/skills/loome-*`, `.claude/settings.json`) are ignored, like `.loome/`. This changes when this repo later needs committed Claude settings.
