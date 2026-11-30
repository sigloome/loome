# Decisions: User extensions

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-11-28 (user extensions: trust and project control)

Labels: type=product, scope=loome

Background: gap check and survey in workspace `local/research/user-extensions/` (gap check tested in a fake HOME; survey of Claude Code and Codex plugins, VS Code, Spec Kit, chezmoi, home-manager, npm-style manifests).

- **A user's own hooks are trusted by default.** They come from that user's own config, so loome treats them like its own hooks, Codex trust records included. No per-machine confirmation and no hash tracking for now. 〔Agent's reading: which environments load the person layer at all is unchanged. The bot profile already leaves out person connectors, and whether the bot loads user add-ons is still the separate open question from 2026-11-27, so `bot` keeps person extensions off.〕〔Superseded 2026-11-29: the question was already settled in "the bot is a channel, a workflow and an environment" (用户原话 "Accept all three"): the owner's personal skills load in runs the owner triggers. `bot` now sets `extensions.person` to `"owner"`; see "2026-11-29 (conformance fixes …)".〕
- **A project can deny user extensions, partly enforced.** The project's `.loome/config/loome.json` may list `user_extensions.deny` by name or as `kind:<kind>`. Everything is allowed by default. Personal hooks and rules switch themselves off in that project at run time, and doctor warns about denied personal skills and connectors, which the hosts load globally.

### 用户原话

On hook trust (offered "trust own, per env" or "confirm once per machine"):

> I don't think we need that now, just trust by default

On project control (choice picked): "Deny list, partly enforced (Recommended)".

## 2026-11-28 (user extensions: decided by the agent)

Labels: type=technical, scope=loome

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

Labels: type=product, scope=loome

- **loome is extensible by every user, not only the owner.** Anyone can add their own skills and similar add-ons; those are stored in that user's own config, managed by loome and portable like the owner's.
- **The work follows the development workflow:** check what works today, survey how comparable systems do it, decide what to support in detail, implement, test and record. Run it in its own session.
- 〔Agent's reading: "extensive" is taken as "extensible"; "if they add these things from us" as "when they add these things through loome".〕 The design decisions follow in their own sections.

### 用户原话

> And there's another problem, the user.Some other users, except me, if they want to add some customized skills or something else, and I think our harness should be extensive and able to plug in something and make them able to be stored in the users config, if they add these things from us.
>
> So that you may check if we can do it now, and if not, survey how should we support it and what should we support in detail and implement it.That and test and record, you need to do it with respect to the workflow. Yeah, start it in a new session.
