# loome

A skills-based harness that does not depend on any one agent tool. The repository itself is a clean, stateless collection of skills and tools. Side effects stay inside the installation in use (user-level `~/.loome/` by default, or repo-level `.loome/`), and host locations hold only pointers that can be recomputed.

The core principles are in [docs/principles.md](docs/principles.md): run anywhere, configure once; do whatever can be done yourself, and ask a person only when a human decision is needed.

Status: in place are the source groups, `install`/`uninstall`/`doctor` (user-level and repo-level install scopes), `init` (set up or recover a whole environment in one command: person layer, project repo, also from an existing workspace, records, business repos, secrets by name, doctor), two host adapters for Claude Code and Codex (skills, hooks, MCP servers, allow rules), `restore` (restores the environment by layer), `sync` (this machine's settings and records into the config repos, the env repo and the project repos, with the project repo's commits and pushes), `secret set`/`check`, `fingerprint`, `retention`, connector stubs, optional `AGENTS.md` injection, the always-on rules ported from the workspace (`core/rules/`), the routing doc ([core/router.md](core/router.md)), and the core skills (development process, review, technology selection, MCP self-check, permission-prompt audit, `loome-doctor`). Benchmark transcript collection: `core/bench/` (see [core/bench/README.md](core/bench/README.md)). Delivery workflow: `core/delivery-workflow/` (skills `triaging-intake`, `requirements-management`, `development-workflow`). User extensions: any user's own skills, hooks, rules, connectors and git-hosted add-ons, kept in their env repo and managed with `loome ext` (see [install/README.md](install/README.md), "User extensions").

## Directories

| Directory | Contents | Installed |
| --- | --- | --- |
| [core/](core/README.md) | Generic delivery model; `formats/` holds host formats shared by several tools | Yes |
| [profiles/](profiles/README.md) | Profiles (specializations) | Yes |
| [practices/](practices/README.md) | Third-party practices brought in, with sources noted | Yes |
| [install/](install/README.md) | Install, upgrade, uninstall, health check | Yes |
| [adapters/](adapters/README.md) | Adapters, one package per tool | Yes |
| [dev/](dev/README.md) | loome's own development tools and tests | No |

## Usage

**Set up or recover a loome environment** in one command from the loome source repository (clone it first on a new machine). It installs loome at user level, lands the person layer from the user's env repo (or creates a local one on the first machine), sets up the project repo (a "loome workspace": team rules, project docs, team skills and `.loome/config/`), checks the business repos the project registers, restores, adds missing secrets by name only and runs doctor, ending with a summary of what needs the user. With `--from`, an existing workspace repo is brought over: its files without what loome replaces, its host config (`migrate config`), its delivery settings and its records (work items, private feedback, decisions). It is safe to rerun:

```bash
python3 install/loome.py init [--to <project repo>] [--from <old workspace> | --clone <project repo URL>] [--person <env repo or URL>] [--env local|cloud|bot|colleague] [--clone-repos] [--scan DIR ...] [--register-repo NAME ...] [--answers FILE] [--yes] [--dry-run]
```

Run it with `--dry-run` first: `REVIEW` lines name directories that loome replaces only in part. At a terminal, `init` asks each one with the recommended answer as the default; without a terminal, settle each with `--drop PATH` or `--keep PATH`, an `--answers FILE` (JSON), or `--yes` for the recommended defaults (or ask the user when nothing recorded decides it). Settled choices are recorded so reruns need no long flags, and can be changed later with flags, an answers file, or by editing `.loome/config/`. `--scan DIR` looks for unregistered git repos in the named folders and prepares them (registering in the repository registry, running `repos sync`, and restoring); at a terminal it asks whether to register all, choose per repo, or skip, and without a terminal it lists `DISCOVERED` repos for the initializing agent unless `--register-repo NAME` or `--yes` selects them. The agent's how-to is the skill `setting-up-loome`; details: [install/README.md](install/README.md), "Setting up or recovering an environment (init)".

Install from the loome source repository (user-level by default, into `~/.loome/`):

```bash
python3 install/loome.py install
```

Install into a repository (to pin a version or commit it):

```bash
python3 install/loome.py install --repo <repo-root>
```

Check the installation in use:

```bash
python3 ~/.loome/install/loome.py doctor
```

Self-install of this repository: `python3 install/loome.py install --repo .` (the result is git-ignored). Tests: `python3 -m unittest discover -s dev/tests -v`. Command behavior, exit codes and the ledger format are in [install/README.md](install/README.md).

## Conventions (confirmed)

- **Install scope**: user-level `~/.loome/` by default; optionally `.loome/` in the working directory. Records and other machine-local state live under `local/` of the installation in use.
- **Repo-level install**: the installed files are copied into the target repository and committed; `.loome/local/` is not committed.
- **Host locations hold only pointers, and pointers are stateless**: the symlinks in `.agents/skills` and `.claude/skills`; managed entries in host settings (user-level installs write `~/.claude/settings.json`, repo-level installs write the repository's `.claude/settings.json`, and restore writes the machine-local `.claude/settings.local.json` for a clone that has no repo-level install); Codex's `hooks.json` entries and their trust records, the MCP tables in `config.toml`, and `rules/loome.rules`; and, for repo-level installs, `core.hooksPath` and the ignore rules. Each install recomputes them from the source plus config, deleting the old ones before writing. Uninstall finds them by marker or link target, not through the ledger. `AGENTS.md` injection is on in the config template of a new installation (`"agents_md": true` in `config/loome.json`, so hosts without session-start hooks still find the router); an existing installation keeps the value in its own config file, and setting it to `false` and reinstalling removes the block (see [core/formats/agents-md/README.md](core/formats/agents-md/README.md)).
- **Upgrade**: files copied into the install directory are attributed by the hash ledger, and only files that have not been modified are rewritten; a modified file blocks the upgrade, or is kept and listed. Layout changes go through `python3 ~/.loome/install/loome.py migrate layout`, which backs up first and runs only after explicit approval.
- **State root**: `LOOME_STATE_ROOT` > `state_root` in the installation's `config/loome.json` > the installation's `local/`. In a repository with a repo-level install, the repo-level install is used; everywhere else, the user-level install.
- **Self-use**: when developing this repository, it also installs itself from source into `.loome/`. That installation is only packaged output and is git-ignored in this repository.
- **Build output**: not committed.

## Open items

- There is no `loome` command-line entry point yet; use `python3 install/loome.py` for now.
- Hook-manager merging handles husky, lefthook (`lefthook.yml`/`.yaml`, `.lefthook.yml`/`.yaml`) and pre-commit (`.pre-commit-config.yaml`) block YAML configs; unsupported flow/tab/multi-doc YAML configs get a NOTE to add the line by hand. Per-host limits for user skills are the extension manifest's `hosts` (see install/README.md, "User extensions").
- Host adapters other than Claude Code, Codex and git are not written.

Decisions are store records of project `loome`; [docs/decisions.md](docs/decisions.md) says how to query and record them. Proposals awaiting a decision are in [docs/design/](docs/design/README.md).
