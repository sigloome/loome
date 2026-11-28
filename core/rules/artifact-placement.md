# Where skill outputs go

Source: workspace `modules/agent-tooling/docs/artifact-placement.md` (checked 2026-10-15; last section 2026-10-19). Applies when writing or changing a skill and its scripts: where the files produced at run time (docs, records, state, caches, logs, credentials) go. The last section, on shared templates and personal configuration, applies to all docs and configuration.

## Rules

1. **Skill directories are read-only.** Skills are copied, installed and shared through symlinks, and replaced as a whole when a plugin or install updates; the install directory may not be writable. Never write run-time output into a skill directory (including `scripts/` and `assets/`), and never write state into a host plugin root (for example Claude Code's `${CLAUDE_PLUGIN_ROOT}`).
2. **Choose by "who needs to see it, and for how long":**

| Output | Location | Examples |
|---|---|---|
| Conclusions people review and that are shared with the project | A git-tracked doc directory in the project | Designs, plans, repo registry, formal specs |
| Process records and run state of the project (this machine only) | A git-ignored location: the loome state root (`<state-root>`), or a project path set in `.loome/config/project.json` `paths` | Requirement process records, deferred work, run ledgers, dated environment snapshots |
| Personal state and credentials across projects | `${<TOOL>_HOME}`, otherwise `${XDG_STATE_HOME:-~/.local/state}/<tool>` (user data such as databases may use `${XDG_DATA_HOME:-~/.local/share}`) | Cross-project record stores, subscription state |
| Caches and reports that can be regenerated | The system temp directory or `${XDG_CACHE_HOME:-~/.cache}/<tool>` | Doc caches, unpacked archives, preview HTML |
| Persistent data of a skill distributed as a host plugin, for that host only | The host's plugin data directory (for example Claude Code's `${CLAUDE_PLUGIN_DATA}`) | Plugin dependencies, generated code, caches |

3. **Do not write into one agent's private directory.** `~/.codex`, `~/.claude`, `.codex/` and `.claude/` belong to their tools; a general skill writes to the general locations above and puts a symlink in a tool directory only when compatibility needs it.
4. **Locations can be overridden, in three layers:** environment variable (personal) > the project's declaration (project: `.loome/config/project.json` `paths`) > the default written in the skill. The skill doc states its default and how to override it.
5. **An ignored directory proves it is ignored.** When a skill creates a hidden directory inside the project, confirm it is git-ignored; when the project has no rule for it, write a `.gitignore` containing only `*` inside that directory.
6. **Use relative paths.** Paths inside a project are relative to the project root; paths across repos are relative to the project's coordination repo; only local pointer files may hold absolute paths, and they live in ignored locations.
7. **Never store secrets where they can be committed.** Credentials go only in ignored local locations or the system credential store, with file mode `0600`.
8. **Declare outputs; uninstall in two levels.** Agent Skills have no uninstall lifecycle (only host plugins may delete their data directory on uninstall), so cleanup relies on each skill's own declaration:
   - Each skill keeps its run-time data in one dedicated directory (such as `~/.local/state/<tool>/`), so cleanup deletes one directory.
   - A skill that writes anywhere other than git-tracked project docs has an "Outputs and cleanup" section in its SKILL.md listing the paths, whether each is user data, and whether it can be regenerated.
   - Uninstall: remove only the skill directory and its links in the hosts' skill directories.
   - Cleanup: first list the paths to delete and delete them after the user confirms; a `scripts/cleanup` previews by default and deletes only with `--apply`.
   - Never delete automatically: git-tracked project docs, credentials, directories several skills share (such as the state root).

## Hooks

Agent-specific hooks are only a backstop; the rules in the rules docs and skills come first, and agents without the matching hook run the same check by following the rules.

1. Hook scripts live with their owning unit (git-tracked, testable), not inside a host directory; host settings only register the command.
2. Data a hook reads or writes goes where the table above says (requirement evidence in the requirement record).
3. Intercept narrowly: match only the operation you mean to control; when no matching record is found, allow and print a hint, rather than blocking by mistake. Example: the delivery workflow's commit-gate hook blocks only `git commit` in business-repo worktrees, finds the single evidence file that claims the branch through its `branches` field (blocking when several files claim the same branch), and blocks with exit code 2 and a reason when evidence is missing.

## How to choose

1. Does someone need to review this output, or does it ship with the code? Yes → a git-tracked directory in the project.
2. Does it concern only the current project and need to survive across sessions? Yes → an ignored location (the state root or a configured project path).
3. Does it span projects and belong to one person? Yes → the user-level state directory (with an environment-variable override).
4. Can it be regenerated if deleted? Yes → a temp or cache directory.

## Shared templates and personal configuration

Layering is decided by whether the content still holds for another user or another machine (loome splits configuration by owner: loome, project, person, machine; see loome `docs/principles.md`). When separating configuration:

1. Personal values (host names, accounts, absolute paths, hardware and toolchain snapshots, personal devices, credentials) go in the state root or the tool's native user configuration (such as `~/.ssh/config`); git-tracked docs refer only to aliases.
2. Git-tracked docs state the default location and fields of the personal instance, and the default behaviour when it is missing (for example: with no remote test host registered, test on this machine).
3. Precedence: personal instance (state root, tool user configuration, environment variables) > project declarations > loome defaults, consistent with rule 4.
4. The state root is shared by every worktree of a repo through the install in use. Do not use host files that exist only in one worktree for shared state (for example Claude Code's `CLAUDE.local.md`, which exists only in the worktree that created it and, when present, stops Claude Code from reading `AGENTS.md` by default).

## Basis

- [Agent Skills specification](https://agentskills.io/specification): defines only read and execute directories such as `scripts/`, `references/` and `assets/`, and no write location.
- [Claude Code skills](https://code.claude.com/docs/en/skills): provides `${CLAUDE_SKILL_DIR}`, `${CLAUDE_PROJECT_DIR}` and `${CLAUDE_SESSION_ID}`; standalone skills have no official persistent state directory.
- [Claude Code plugins reference](https://code.claude.com/docs/en/plugins-reference): `${CLAUDE_PLUGIN_DATA}` is `~/.claude/plugins/data/<id>/`, kept across updates and deleted on uninstall by default; the plugin root changes with updates and holds no state.
- [Codex skills](https://learn.chatgpt.com/docs/build-skills): loaded from the repo's `.agents/skills`, `~/.agents/skills` and other locations, symlinks supported; no write location defined.
- [XDG Base Directory](https://specifications.freedesktop.org/basedir-spec/latest/): `STATE` holds state worth keeping but not migrating, `DATA` holds user data, `CACHE` holds deletable caches.
- Uninstall and cleanup references: Debian `remove` / `purge`, Homebrew cask `zap` (paths declared in advance, deleted only on explicit request); APM records installed files in a lock file and supports a `--dry-run` uninstall preview.
- Shared vs personal configuration (checked 2026-10-19): [Claude Code settings](https://code.claude.com/docs/en/settings) override the committed `.claude/settings.json` with `.claude/settings.local.json`; [Claude Code memory](https://code.claude.com/docs/en/memory) says `CLAUDE.local.md` is limited to one worktree and stops `AGENTS.md` from being read by default; [mise](https://mise.jdx.dev/configuration.html)'s `mise.local.toml` is not committed and overrides the shared configuration in the same directory.
- Local instances surveyed: Superpowers writes plans into `docs/superpowers/plans/` and its run ledger into `.superpowers/sdd/` with its own `.gitignore`; claude-security's result directory has its own `.gitignore`; skill-creator notes that the install directory may be read-only and copies to a temp directory first; most user-level tools offer an environment-variable override of their directory (`CODEX_HOME`, `CLAUDE_CONFIG_DIR` and so on).
