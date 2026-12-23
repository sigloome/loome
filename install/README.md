# install

Install lifecycle: install, uninstall, doctor and state-root resolution. Python standard library only.

Goes here: code that copies the source into the install directory, keeps the file ledger, writes and finds host pointers, and checks the install state; the initial files written for the user at install time (`templates/`).

Does not go here: a specific tool's host pointer declarations (they go in the matching adapter's or `core/formats/`'s `pointers.json`); loome's own tests (they go in `dev/tests/`). A repo install may assume the target is a git repository. Other tools' names do not appear here.

## Install scopes

| Scope | Install directory | Host pointers are written to | Purpose |
| --- | --- | --- | --- |
| User (default) | `~/.loome/` | Under `$HOME`: `~/.claude/skills/`, `~/.agents/skills/`, `~/.claude/settings.json`, `mcpServers` in `~/.claude.json` (with `CLAUDE_CONFIG_DIR` set, these Claude items are all under it). Under `$CODEX_HOME` (default `~/.codex`): `hooks.json`, `config.toml`, `rules/loome.rules`. Under `~/.gemini/`: `config/skills/`, `config/hooks.json`, `config/mcp_config.json`, and `antigravity-cli/settings.json` | Applies to every repository |
| Repo (`--repo`) | `<repo>/.loome/` | Under the repo root: `.claude/skills/`, `.agents/skills/`, `.agents/hooks.json`, `.agents/mcp_config.json`, `.claude/settings.json`, `.mcp.json`, `.codex/hooks.json`, `.codex/config.toml`, `.codex/rules/loome.rules`, the local `core.hooksPath`, `.gitignore` | Pinned version, committed |

When both exist: in a repo that has a repo install (`<repo>/.loome/install-ledger.json` exists), the repo install is used and records go to its `local/`; everywhere else the user install is used. The two configs are not merged. The host sees the skill symlinks of both scopes, and doctor gives a WARN for that.

A user install sets no global git hook: a global `core.hooksPath` would disable every repository's own hooks. The pre-commit check only applies with a repo install.

## Commands

Run in the loome source repository (install and uninstall run only from source):

```bash
python3 install/loome.py install [--user | --repo <repo root>] [--dry-run] [--skip-conflicts]
python3 install/loome.py install --user --hooks-only [--dry-run]
python3 install/loome.py uninstall [--user | --repo <repo root>] [--dry-run] [--skip-conflicts]
```

Set up or recover a whole environment (person layer, project repo, also from an existing workspace, records, business repos, secrets by name, doctor) in one command (see "Setting up or recovering an environment (init)" below):

```bash
python3 install/loome.py init --to <project repo> [--from <workspace> | --clone <url>] [--person <env repo or URL>] [--env ENV] [--skip-conflicts] [--dry-run]
```

Keep this machine's settings and records in the config repos (the env repo and the project repos), and the repos in step; the project repo's git hooks run it on commit and push (see "Config repos and sync" below). Set a secret's value without showing it, or check which are missing:

```bash
python3 ~/.loome/install/loome.py sync [--repo PROJECT] [--no-push] [--strategy mine|theirs|merge] [--replace] [--yes]
python3 ~/.loome/install/loome.py secret set NAME [--from-env VAR | --stdin | -- COMMAND …]
python3 ~/.loome/install/loome.py secret check [NAME …]
```

Commit changed shared config files (only regular, not git-ignored files under `.loome/config/` of a project repo; when the project's config is in the central place, below, a `.loome/config/X` path is committed to `.loome/projects/<slug>/config/X`) onto the repo's target branch without checking it out, rebase and push (for agents and scheduled jobs; the checkout may be on a feature branch with other edits, which are never touched or committed):

```bash
python3 ~/.loome/install/loome.py config commit --repo PROJECT --message MSG PATH... [--branch B] [--no-push] [--dry-run]
```

The target is `--branch`, else `origin/HEAD`, else `main`/`master`. It fetches, builds a commit on `origin/<target>` with only those files replaced (temporary index; no checkout, never forced), pushes it, and on a non-fast-forward rejection re-fetches and rebuilds when the push loses a race (non-fast-forward; access or protection rejections are not retried), up to 3 tries. Git hooks are skipped (this is unattended, machine-made config). `--dry-run` writes and fetches nothing and reports what would be committed or what conflicts. A case-only difference from the target's path is refused; with no merge-base any differing target blob is a conflict. The remote is the target branch's configured one, else `origin`. If the target's version of a path differs from ours, from the version this clone started from (its blob at the merge-base of HEAD and the target) and from the version this command last pushed there (`refs/loome/config-pushed/<worktree>/<remote>/<target>`), it stops with exit 3 and changes nothing. Files already equal on the target are a no-op ("unchanged"). When the current branch is the target and nothing local overlaps, it is fast-forwarded too. With `--no-push` or `"sync": {"push": false}` the commit stays at `refs/loome/config-pending/<target>`. Output is a JSON `{ok, data: {commit, target, pushed, tries, local_branch, ...}}`; exit 0 done or unchanged, 1 push failed, 2 invalid input (a path outside `.loome/config/`, a symlink, an ignored file), 3 conflict (needs the user: the output's `next` names the command); a failure after a successful push, such as the local fast-forward, is a note with exit 0 and `pushed: true`.

Check with the installed copy (without a scope argument, it checks the install used by the current directory):

```bash
python3 ~/.loome/install/loome.py doctor [--user | --repo <repo root>] [--quiet | --all]
python3 ~/.loome/install/loome.py state-root [--user | --repo <repo root>]
python3 ~/.loome/install/loome.py status [--user | --repo <repo root>]
```

`status` is read-only and exits 0 when an install is in use. It prints the install in use, the source commit it came from, the state root, the environment the last restore applied (person extensions and posture), the person layer, the restored clones, the source checkout the install was last run from (recorded in `local/install-source.json`; `install` and `restore` run only from a checkout, so the printed commands name it), a health line from doctor's checks, the git repo around the current directory (restored or not, project config files, git hooks, and retention for a restored clone), and the exact commands to copy. Because it runs without a prompt, it runs nothing a repo brings along: it skips health for a foreign repo install and checks retention only in restored clones (`doctor` likewise skips unverified foreign adapter code and disables repo-local git hooks/fsmonitor/diff drivers). Agents run it instead of exploring the install with shell listings, which ask for permission. loome's core policy allows `status` and `--help`, like `doctor` and `state-root`, plus `delivery.py --help` and `delivery.py data --help`. `doctor` shows a long result as a few problems of each kind with a count (`--all` lists them all; `--quiet`, which hooks use, is always complete) and ends with the repair command. `install --dry-run` is not allowed: it runs only from a source checkout, which no `{loome}` rule names.

| Command | 0 | 1 | 2 | 3 |
| --- | --- | --- | --- | --- |
| install / uninstall | done | conflicts, blocked, nothing changed | cannot run (`--repo` is not a repo root, wrong source, etc.) | `--skip-conflicts` was used: the rest is done, conflicting items are left as they were and listed |
| doctor | install is healthy | problems, listed one by one | cannot check (no ledger, etc.) | — |

## What install does

1. Copy `core/`, `profiles/`, `practices/`, `install/` and `adapters/` to the same-named directories under the install directory. `dev/` is not installed.
2. Copy `install/templates/<relative path>` to `<install directory>/<relative path>` and register it as user-owned: created when missing, never rewritten afterwards, kept on uninstall. Currently only `config/loome.json`.
3. Find every loome pointer on disk, delete them all, then write the set that should exist for the source and scope (see below). Create `local/`.
4. Write the ledger `<install directory>/install-ledger.json` (a repo install commits it with the result).

Make the full plan first. If there is any conflict, block as a whole; act only when there is none.

### Upgrading session hooks while keeping host settings

For an existing user install, preview with `python3 install/loome.py install --user --hooks-only --dry-run`. Run the same command without `--dry-run` to apply it. This upgrades **all managed source files and the ledger** so hook dependencies stay in sync. In host files it updates only registered hooks and their trust records. It leaves approvals, sandbox settings, profiles, permission rules, connectors, skill links, user templates and prior skipped-pointer records alone.

Conflicts in managed files, hooks or trust block the upgrade before any writes. Other pointer conflicts remain visible in the plan and in `python3 ~/.loome/install/loome.py doctor --user --all`. A successful hook upgrade can therefore leave existing host differences to resolve separately. This mode requires an explicit `--user` and rejects `--skip-conflicts`.

### File ownership (by hash, no three-way merge)

The ledger records only files copied into the install directory, with paths relative to the install directory.

| State on disk | Result |
| --- | --- |
| Missing | Write (a restore if the ledger has it) |
| Same as the new version | Leave, register |
| Same as the hash in the ledger (unmodified) | Rewrite to the new version |
| Differs from the ledger (modified) | Conflict |
| Not in the ledger, different content | Conflict (an unregistered file is in the way) |
| No longer shipped and unmodified | Delete |
| No longer shipped but modified | Conflict |

With `--skip-conflicts`, conflicting files stay as they are, the ledger keeps the old hash, and doctor keeps reporting them.

A host pointer that cannot be written because the user's own entry is in the way (for example their `[mcp_servers.X]` that the person layer also declares) is left untouched with `--skip-conflicts`. The install records it in `local/skipped-pointers.json`, and doctor then shows it as a warning instead of a problem (while the entry is still in the way). `restore --skip-conflicts` and `init --skip-conflicts` pass the flag to every install and restore they run; skipped items count as done for those two commands (exit 0; `install --skip-conflicts` itself still exits 3), the conflicts are listed in their output, and init's summary lists each as a NOTE. A clone without its own install whose projection has any conflict is left unchanged as a whole; a clone with an install applies the rest.

### Host pointers (stateless)

Pointers are not in the ledger. A `pointers.json` in an adapter package root or in `core/formats/<format>/` declares them, and `scopes` can limit the scope. `{loome}` in a value expands to `~/.loome` (user install) or `.loome` (repo install).

| Declaration | How a loome pointer is recognised on disk |
| --- | --- |
| `skill-links` (`dir`) | A symlink under `dir` whose target is inside the install directory |
| `json-list-item` (`file`, `path`, `value`) | A JSON list item equal to the declared value |
| `json-list-item` with `"match": "command"` | Any item in that list whose `command` string points inside the install directory (`~/.loome/…`, `$HOME/.loome/…`, `.loome/…` inside the repo, or the absolute install path); used for hook-style items |
| `git-config` (`key`, `value`, repo install only) | The local git config value equals the declared value |
| `toml-table` (expanded from `mcp-host`) | A table in a TOML file (such as `[mcp_servers.<name>]`), recognised by the adapter's `owns_mcp()` from the launch command; a mention of the install directory elsewhere in the table does not count. A table whose content is unchanged is left in place |
| `json-member` (expanded from `mcp-host` when the host file is `.json`) | A member of a JSON object (such as `mcpServers.<name>`), likewise recognised by `owns_mcp()`; other keys in the file are untouched, file permissions are kept on rewrite, and a newly created user-level file is 0600 |
| `managed-file` (`file`, `lines`, optional `comment`) | The whole file is generated by loome, and the first line is a loome marker comment |
| `agents-md` (`file`, optional `only_if_exists`, `skip_if_contains`, `dir_env`) | The block in the file from `<!-- loome -->` to `<!-- /loome -->`. Written only when the `config/loome.json` of the install in use sets `"agents_md": true` (the template of a new install does); a block with unchanged content is left in place. See [core/formats/agents-md/README.md](../core/formats/agents-md/README.md) |
| Built into install: `.loome/local/` ignore rule (repo install only) | The line `/.loome/local/` in `.gitignore` right under the `# loome` marker; not written when the repo already has another rule that ignores it |

Some declarations do not map to one pointer directly. They expand into the records above:

| Declaration | Declared by | Expands to |
| --- | --- | --- |
| `hook` (`event`, `command`, optional `id`, `matcher`, `timeout`) | Any package | One `json-list-item` per `hook-host` (recognised by command path); `event` must be one of the common events: `session_start`, `pre_tool_use`, `post_tool_use`, `user_prompt_submit`, `stop`, `session_end` |
| `hook-host` (`file`, `path`, `events`, `ref`, optional `skip_hooks`) | Host adapter | `events` maps common events to host event names; events the host lacks are not written; hook `id`s listed in `skip_hooks` are not registered. `{loome}` in `command` is replaced by the way that host's shell refers to the install directory (`ref`), and `{host}` expands to the adapter directory name |
| `parallelism-host` (`file`, optional `dir_env`) | Host adapter | User scope: the module's `render_parallelism(level, ctx)` renders the install's `parallelism` (`max`, `conservative`, `off`; default `max`) into `json-member`s or `toml-key`s tracked in `parallelism-values.json` next to the ledger so user-owned settings stay untouched; skills under `adapters/<host>/skills/` link only into their owning host's dedicated `skill-links` dir and may gate on `metadata.loome-parallelism` |
| `hook-trust` | Host adapter | When the host runs only trusted hooks, the adapter module writes a trust record (`toml-table`) for each of loome's own hooks, numbered by position after install |
| `mcp-host` (`file`, `table`, `ref`) | Host adapter | The adapter module's `render_mcp()` renders the servers in `config/connectors.json` as `toml-table` (`json-member` for a `.json` file), and `owns_mcp()` claims only by launch command. `file` can be given per scope as `{"user": …, "repo": …}` |
| `permissions-host` (`file`, and `path` for a `.json` file) | host adapter | The module's `render_permissions(policy, ctx)` turns the merged permission policy (below) into host rules: for a `.json` file, a `json-list-item` per rule under `path` + `allow`/`ask`/`deny`/…; for any other file, the lines of one `managed-file`. The rules are recognised by the install's record of what it wrote (`permission-rules.json` next to the ledger, so a repo install commits it with the settings file), not by value. A rule the user already has stays the user's, and a rule that drops out of the policy (environment switch, a smaller config) is removed. If the ledger says the install keeps a record (`"permission_record": true`) but the record was deleted, rules matching the current policy are taken back as loome's; a user's identical rule is then claimed too. An install from before the record only had the doctor rule, so on upgrade only that one is taken over. The record changes only when the rendered policy changes, so a repo install's committed copy stays put across clones with the same config. `legacy_values` names rules an older loome wrote before the record existed |

**Permission policy.** Which commands and connector tools run without asking is a host-neutral policy (format and layers in `loome_install/permissions.py`). A command entry is a word prefix (`["git", "status"]` covers it with any arguments), a tool entry is `[server, tool]`, and a files entry is `["edit", <pattern>]`, a gitignore-style pattern relative to the session's project directory. Only the `local` profile has files rules: edits anywhere in the project run without asking, except `.claude/`, `.codex/`, `.loome/`, `.mcp.json`, `secrets.env` and `.env` files, and credential and autostart paths at any depth (`.ssh/`, `.aws/`, `.config/`, `.npmrc`, `.pypirc`, `.local/bin/`, `Library/LaunchAgents/` and the like, for a session started in or above the home directory), which ask. Claude gets them as `Edit(./<pattern>)` in `~/.claude/settings.json`; Codex needs none, because its workspace sandbox already lets edits inside the project through. Each layer adds rules, and the host's own order decides conflicts: deny, then ask, then allow.

| Layer | Where |
| --- | --- |
| loome | `core/permissions.json`: local commands that neither run project code nor discard work are allowed (including read-only `loome.py ext list` and `loome.py ext check`); `git push`, `git reset --hard`, the git commands that discard changes or branches (`checkout --`/`.`/`-f`, `switch -f`/`--discard-changes`, `branch -D`, `worktree remove`) ask; `rm -rf` is left to the rm guard hook, which allows temp-dir deletes and refuses the rest with a `trash` hint; force-pushes are denied. An adapter's own `permissions.json` adds rules for its tools (Claude's built-in read tools, the read-only `dws chat` commands). |
| environment (user install only) | `permissions` in the profile the last `loome restore --env` applied (recorded in `local/environment.json`). `local` adds only loome's own record writes, `loome.py sync`, `loome.py ext add|update|enable|disable|remove`, `delivery.py self-apply` (loome's own `main`, after its check and independent review; it runs the branch's tests, so no other profile has it) and the project edit allow; the owner's own rules (interpreters, package managers, linters and test runners, `curl`, `scp` …) come from their env repo's `environments/local.json` (2026-11-30, "user-specific permissions and settings live in the env repo"). The other profiles add none. The person's `environments/<env>.json` `permissions` add to the profile's rules (a union; deny still wins) instead of replacing them. |
| install config | `config/permissions.json` of the install. In a repo install this is the project layer, for example read tools of the project's connectors; in the user install it holds the person's additions. |

Claude renders `Bash(<words>:*)` and `mcp__<server>__<tool>`. In a user install it also adds `additionalDirectories` with the install root, so reading loome's own files doesn't prompt. Codex renders ask and deny as `prefix_rule(...)` with prompt and forbidden. A Codex allow rule would run the command outside the sandbox, and inside the sandbox Codex doesn't ask anyway, so only loome's own commands are rendered as allow: its launcher (`python3 <loome>/install/loome.py …`) and its delivery/store CLI with a subcommand (`python3 -B <loome>/core/delivery-workflow/delivery.py <command> …`). Tool rules have no Codex rules-file form and are skipped. loome's own read-only store commands (`data q`, `data get`, `data history`, `intake list`, `intake show`, `config`, `pipeline status`, `tasks`, `test status`, `test policy`) are in the core policy; its record writes (`data add/update/link/unlink`, `intake add/decide/edit/repro/start/apply-rules`) are in the `local` profile. `data merge`, `data import` and a `--db` before the subcommand are not covered. The rules spell the install as `{loome}` renders it (`~/.loome` for a user install), and the session-start hook tells the agent to write it that way.

Limits and side effects:
- Only the Claude rules also cover git global options before the subcommand (`git -C <path> push`, `git -c <key=value> push`, `git --git-dir=<dir> push`, `git --work-tree <dir> branch -D x`, `git --no-pager push --force`, and several in a row): each ask and deny rule gets `git -* <subcommand>` variants, since every global option starts with `-` (an exact one too, since Claude's trailing `:*` matches the bare words only when it is the rule's only wildcard). Its `*` can also match a later ` push --force` inside an argument (a commit message, say) of a command that starts with a global option, which costs a prompt or a refusal (the user then runs it themselves), never an allow. Codex `prefix_rule` matches whole tokens, with alternatives per position but no wildcard (checked with `codex execpolicy check`): it could spell a fixed option such as `--no-pager`, but not `-C <path>`, `-c <key=value>` or `--git-dir=<dir>`, whose values vary, so loome renders no variant there. Antigravity `command(<prefix>)` matches leading words with no documented wildcard, so it has the same limit and no variant either; on both hosts a global option before the subcommand slips past the git ask and deny rules.
- Prefix rules only match the command's leading words. A force flag after the remote (`git push origin main --force`) or written as `--force-with-lease=<ref>` is not caught by a deny rule; that push still asks, through the `git push` rule. In the same way, `git checkout HEAD -- .` runs through the `git checkout` allow rule.
- `secrets.env` writes are denied via Claude's `Edit(...)` deny rule (no `Read(...)` deny, because Claude Code turns `Read(...)` denies into Seatbelt `denyRead` rules that break sandboxed `loome doctor`, `status`, `secret check` and `secret-exec`). Model reads, searches and shell dumps of `secrets.env` are blocked by the built-in `secret-guard` `PreToolUse` hook on both hosts.
- Claude checks ask rules before allow rules across all settings files, so loome's ask rules also apply when the user's own settings allow the same command.
- `additionalDirectories` makes the user install readable without asking, `local/` (the state root) included; `secret-guard` keeps `secrets.env` out of file reads, searches and shell commands.
- A repo install writes the whole policy into the repo's `.claude/settings.json`, which a project usually commits.

Other fields:
- `dir_env`: for example `{"CODEX_HOME": ".codex"}`. In a user install, if that environment variable has a value, paths under `.codex/` move under it. The value can also be a prefix table, such as Claude's `{"CLAUDE_CONFIG_DIR": {".claude": "", ".claude.json": ".claude.json"}}`.
- `ref`: gives, per scope, how a host command refers to the install directory (such as `$CLAUDE_PROJECT_DIR/.loome` for a repo install). It is also added to the "points into the install directory" recognition.
- `module` at the top level of a package's `pointers.json`: a Python module shipped with the adapter (standard library only, imports no other package). It provides `render_mcp(servers, ctx)`, `owns_mcp(table, ctx)`, `render_permissions(policy, ctx)`, optional `render_hook(hook, event, ctx)` (when a host's hook entry format differs from the default Claude/Codex shape), optional `hook_links(hooks_file, ctx)` (symlink mirrors of the host's hooks file, e.g. for isolated provider userdata dirs), `migrate_read(repo)` (`loome migrate config` reads this host's config), `trust_config`, `trust_entry` and `parse_trust_key` for hook trust, an optional `doctor_warnings(ctx, is_ours)`, and for restore an optional `trust_project(clone, servers, ctx)` (trusts a clone at the machine layer).

`value` can be a string or a JSON object, and `{loome}` expands in any string inside it. Pointers generated later from config (such as the PreToolUse hook of `loome repos sync`) are also computed into the "set that should exist": an item at the same location that is recognised by command path but is not in that set counts as stale. Install deletes it, doctor reports it, and uninstall deletes all of them.

Declarations are read from both the source and the installed copy, so the old symlink of a skill deleted from the source can still be found and deleted. The result of delete and rewrite depends only on the source and the scope: installing again, or uninstalling and installing, leaves host file bytes unchanged. JSON files are written with 2-space indentation, and loome's items go at the end of the list.

Cost: JSON items and git config are recognised by value, so a same-valued item the user wrote is taken as loome's and deleted on uninstall. A host location already taken by something else (a non-loome file or symlink of the same name, another `core.hooksPath`, an existing hook in `.git/hooks`) is a conflict and is not overwritten.

## Connectors (MCP servers) and secrets

Connectors are declared in `config/connectors.json` of the install in use (no file means no servers). The format is host-neutral and, per the 2026-11-28 config layers decision, secrets are written as names only:

```json
{"servers": {
  "gitlab": {"command": "npx", "args": ["-y", "gitlab-mcp"],
             "env": {"GITLAB_TOKEN": {"secret": "GITLAB_TOKEN"}, "MODE": {"value": "readonly"}}},
  "remote": {"url": "https://…/mcp", "bearer_secret": "REMOTE_TOKEN",
             "headers": {"X-Team": {"secret": "TEAM_ID"}}}
}}
```

- Each item of `env` and `headers` is `{"value": …}` or `{"secret": name}`. An item whose name looks like a secret (TOKEN, SECRET, PASSWORD, API_KEY, PAT, AUTH, COOKIE, etc.; `-` and `_` are equal) written as `value`, or an argument such as `--token x` carrying a literal value, makes install fail and write nothing. `args` cannot hold secrets.
- Values are fetched only when the server starts. The host config calls `loome.py secret-exec [name …] [--env VAR=name …] -- command …` (gives the server only its own secrets, then execs), or `loome.py secret-headers [--bearer name] [--header Header=name …]` (prints JSON headers).
- The resolver tries the entries of `secrets.resolvers` in `config/loome.json` in order, default `["dotenv", "env"]`: `dotenv` reads the 0600 file `~/.loome/secrets.env` (refused if the permissions are wider), `{"dotenv": path}` swaps the file, `env` reads the process environment (fallback), and `{"command": [argv…]}` runs `argv + [name]` to get the value, for connecting Keychain, 1Password and the like; an argument holding `{name}` gets the name there instead (`["op", "read", "op://Private/{name}/credential"]`, or `["security", "find-generic-password", "-w", "-a", "loome", "-s", "{name}"]` for the macOS Keychain). Values are not written to disk or printed; when one cannot be found, only the name is reported.
- **Setting a value.** Interactive: `loome secret set NAME` asks with a hidden prompt (never echoed or logged) and writes `NAME=value` into the dotenv file (created 0600, replacing init's commented-out placeholder). Non-interactive: `--from-env VAR`, `--stdin`, or `-- COMMAND …` (a password manager's output; its prompts reach the user, its output is never shown). A resolver of the `command` kind needs no copy at all. `loome secret check [NAME …]` prints `set`, `empty` or `missing` per name (default: every name the rendered connectors need) and exits 1 unless all are set. doctor (user install) warns about missing and empty ones, by name; it does not run command resolvers (a password manager may prompt), and says so. Agents never type, print or copy a value: the user runs `secret set` (skill `setting-up-loome`).
- Merging the project, person and environment layers into this file is restore's job, not install's (see restore below). See each adapter's README for how each host connects.

## Restore, fingerprint, retention (English)

These run from a loome source checkout (restore) or any install (the rest). Design: docs/decisions.md "2026-11-28 (config layers)" and "2026-11-28 (restore, Claude MCP rendering and fingerprint)".

```bash
python3 install/loome.py restore --env local|cloud|bot|colleague [--person DIR] [--repo CLONE ...] [--stub-connectors DIR] [--skip-conflicts]
python3 ~/.loome/install/loome.py fingerprint [--repo CLONE ...]
python3 ~/.loome/install/loome.py retention apply|check --repo CLONE
```

**restore** rebuilds the environment of the current `HOME` (and `CODEX_HOME`, `CLAUDE_CONFIG_DIR`) from its layers. It checks every input before writing; then:

1. **Person layer.** `--person DIR` (a checkout of the private env repo) is copied to `~/.loome/user/`; it may hold `connectors.json`, `skills/<name>/SKILL.md`, `environments/<env>.json`, the user's extensions (`extensions.json`, `hooks/`, `rules/`; see "User extensions" below), a README and git files, and no symlinks. Without `--person`, an existing `~/.loome/user/` is used. Restore records what it landed (`local/person-landed.json`); if the landed copy was changed by hand since, it refuses and names the files, so they reach the env repo first. It also records the environment it applied and the env repo path in `local/environment.json`.
2. **User level.** The person's connectors, filtered by the environment, are written to `~/.loome/config/connectors.json` with `"generated_by": "loome restore"` (a hand-written file there is refused, never overwritten). A user install then renders them (`~/.claude.json`, `$CODEX_HOME/config.toml`) and links the user's skills (`~/.loome/user/skills/*`) next to loome's.
3. **Each clone.** Its committed `.loome/config/connectors.json` is the project layer; a person connector with the same name replaces the project's. The result is rendered into the clone's `.mcp.json` and `.codex/config.toml` with the user install's launcher, under the same ownership rules as install (anything else in the way, or a host file git tracks, is a conflict, and that clone is left as it was). The project's permission rules (`.loome/config/permissions.json`) are rendered too, into clone-local files: each `permissions-host` spec's `clone_file` (Claude: `.claude/settings.local.json`) or its usual file (Codex: `.codex/rules/loome.rules`). A clone may be a repo the user doesn't control, and only an environment profile may loosen the posture, so only the project's ask and deny rules and its allows for tools of the connectors restore rendered for that clone go in. Its command allows are listed as NOTE lines and not applied. Ownership is recorded in the clone's own git directory (`<git dir>/loome/permission-rules.json`, never committed, moves with the clone), so a user's own rule in the same file stays theirs and a rule the project drops is removed on the next restore. Loome never writes, edits or deletes a file git tracks there. loome's own policy and the environment's are already in the user install. When connectors were rendered, each adapter's `trust_project()` then trusts the clone (Claude: `hasTrustDialogAccepted` and `enabledMcpjsonServers` in `~/.claude.json`; Codex: `[projects."<clone>"] trust_level = "trusted"`; an entry the user set is left alone). Retention pointers are applied (see below). A clone with its own repo install is installed with `install --repo`, as committed.
4. **Secrets.** The names the rendered connectors need are looked up through the configured resolvers; missing ones are listed by name.

**One host's permission mode and sandbox.** `posture.permission_mode` and `posture.sandbox` are shared by every host. In the person layer's `environments/local.json`, `hosts.<adapter>.permission_mode` (`ask`, `accept-edits` or `bypass`) and `hosts.<adapter>.sandbox` (`true` or `false`) replace them for that host only. Network stays shared. For example, with a shared `{"permission_mode": "bypass", "sandbox": true}`, `"hosts": {"codex": {"permission_mode": "ask"}, "claude-code": {"sandbox": false}}` gives Codex `approval_policy = "on-request"` inside its workspace sandbox, in both `config.toml` and `local.config.toml`, and Claude its bypass mode without a sandbox. An older loome refuses these keys, so update every machine that shares the env repo first; the values apply on all of them.

Environment profiles live in `core/environments/<env>.json` (`connectors.project`, `connectors.person`, `enabled`, `extensions.person`, `permissions`, `posture`, and in the person's `local` file `hosts`; see core/environments/README.md). The person's `environments/<env>.json` replaces whole keys, except `permissions` (added to the profile's rules) and `posture` (key by key). Outside `local` it may only tighten: allow rules, turning connectors or extensions back on, or widening `enabled` there are refused (exit 2). A value the user already has in a host file (for example their own `defaultMode` after `migrate user`) stays theirs and is not a conflict. This is where the user's own permission mode is stored, bypass included: `"posture": {"permission_mode": "bypass"}` in the env repo's `environments/local.json`. Only `local` may loosen the posture; a looser value for another environment is refused (exit 2). The user install renders the posture of the environment the last restore applied through each adapter's `posture-host`: Claude gets `permissions.defaultMode` (plus `skipDangerousModePermissionPrompt` for bypass) and `sandbox.enabled` in `~/.claude/settings.json`, recorded in `posture-values.json` so a value the user set is never taken (it is a conflict); Codex gets a generated `$CODEX_HOME/<env>.config.toml` (`approval_policy`, `sandbox_mode`, `[sandbox_workspace_write] network_access`), chosen with `codex -p <env>`. The `local` profile is the default on the owner's machine: while `local` is restored, its values, plus loome's `<state root>/data` as a sandbox writable root, are also written as single keys into `$CODEX_HOME/config.toml` (recorded in `posture-values.json`; the user's own value is never overwritten). A restore of another environment, or uninstall, removes them. With `"extensions": {"person": "owner"}` (the `bot` profile) the person's skills are rendered for no run; restore lists them in `local/owner-run.json` for the deployment to add to the runs the owner triggers. `--stub-connectors DIR` renders every connector loome manages as the recording stub (`stub-mcp`) and adds one per `DIR/<name>.json` fixture at user level, so no secret is needed (servers the user added to host files by hand are not replaced); calls go to `<state root>/stub-calls.jsonl`. It refuses clones with a repo install. Benchmark fixtures: `dev/bench/stubs/`.

| Exit | Meaning |
| --- | --- |
| 0 | done |
| 1 | something was blocked (conflicts listed); the rest is done |
| 2 | cannot run (bad input); nothing changed |
| 3 | done, but secrets are missing (named) |

**fingerprint** prints one JSON document: the source commit of the user install (the last commit touching an installed group, so commits that only change `dev/` or `docs/` don't change it; `dirty` is set when installed groups had uncommitted changes), the install's managed files, config and person layer, and for every host file both `loome_sha256` (only loome's entries, with machine paths replaced by placeholders such as `{loome}` and `~`) and `sha256` (the whole file, which hosts rewrite). Per clone it adds HEAD, the project config, the retention modes, the rendered connectors and each host's trust state for the clone (`trust_record()` in the adapters). `digest` covers everything except whole-file hashes and paths, so the same inputs give the same digest in any fake HOME.

Restored clones are listed in `~/.loome/local/restored-clones.json`. `uninstall --user` (from source) first takes loome's connectors and retention pointers out of them, because their required clean filter runs the user install; it stops if a clone has a conflict. Project trust records stay: they are the machine layer, and the user may have trusted the clone anyway.

**retention** applies or checks the clone-local retention pointers (moved from the `dev/research/config_layers` prototype): `.git/info/exclude` and `info/attributes` sections, the required `filter.loome` clean filter (`loome.py retention-clean`), and in repos with a committed `.loome/config/` a marked `.gitignore` block. Modes come from `retention` in the project's `.loome/config/loome.json`. Repos without a committed `.loome/config/` get `strip` only, and their tracked files are never edited. Modes come from the project, then lower-only overrides (they can never raise retention): `retention` in the person's environment profile (`environments/<env>.json`), then `retention` in the machine layer (`~/.loome/config/loome.json`); where both set a kind, the lower mode wins, and a kind or mode retention does not allow is refused. Restore and `retention apply` also merge a `loome retention check --staged --repo .` check (it fails only on what would go into the commit, so an item committed earlier never stalls later commits) marked ` # loome` into the repo's own tracked hook-manager config: a husky repo's pre-commit hook (found through `core.hooksPath`, before its first top-level `exec`/`exit`), lefthook (`lefthook.yml`/`.yaml`, `.lefthook.yml`/`.yaml`), and pre-commit (`.pre-commit-config.yaml`). The clean filter strips every ` # loome` line from commits, so the check exists only in the working tree. YAML configs that use flow collections (`repos: []`, `commands: {}`), tabs, multi-document YAML or already define a non-loome `loome` entry are left untouched and get a NOTE explaining why and how to add the check by hand (never commit it). `loome doctor` run inside a restored clone (or a repo with its own install that restore has applied retention to) runs `retention check` for it and reports each item as PROBLEM (exit 1); the agent-side commit gate blocks a `git commit` that would take a staged file whose mode is strip or ignore.

**stub-mcp** (`--name`, `--log`, optional `--fixture`) is a stdio MCP server that offers the fixture's tools, answers with their canned results and records every call.

## Setting up or recovering an environment (init)

```bash
python3 install/loome.py init [--to DIR] [--from WORKSPACE | --clone URL] [--person ENV_REPO|URL] [--central DIR] [--env ENV] [--clone-repos]
                              [--project SLUG] [--drop PATH ...] [--keep PATH ...] [--person-skill PATH ...]
                              [--rules FILE] [--answers FILE] [--scan DIR ...] [--register-repo NAME ...]
                              [--strategy mine|theirs|merge] [--replace] [--yes] [--dry-run]
```

The one bootstrap entry: it sets up a new environment, or recovers one on a new machine or HOME, and doctors the result (code: `loome_install/init.py`; the agent's how-to is the skill `setting-up-loome`). It runs from a source checkout. Every input is checked before anything is written (exit 2), and each step is idempotent, so a rerun with the same input changes nothing:

1. `install --user`.
2. The person layer: `--person` (an env repo checkout), else the one the last restore recorded (when that one is gone, a NEEDS YOU line, and nothing is created there), else **first machine**: a new local repo `~/code/loome-env` with a README and what `migrate user` reads from this machine's host settings, committed and never pushed (the summary says how to add a private remote). An existing env repo gets this machine's settings merged in (never replaced; see "The config repos" below). `--person-skill PATH` (with `--from`) copies a workspace skill directory to the env repo's `skills/<name>/` (a user skill, committed there) and leaves it out of the project copy; a different copy already there is kept.
3. The project repo: DIR when it is a repo; `--clone URL` clones it when DIR is missing; otherwise `git init -b main` (a non-empty directory that is not a repo, or a path inside another repo, exits 2). A project repo with staged changes stops here (exit 1).
4. With `--from`: copy WORKSPACE's tracked files with their working-tree content (never git-ignored ones, so its `local/` stays behind; untracked ones only under a `--keep` path, since they may be stray local files). Left out: the old harness entry points (`AGENTS.md`, `CLAUDE.md`, `.claude/`, `.codex/`, `.agents/` except the skill link directories `.agents/skills` and `.claude/skills`, `.mcp.json`), its git hooks directory (`core.hooksPath`), skill directories named like a loome skill, and a directory holding `skills/` whose skills are all loome's (a module loome replaces); links in `.agents/skills` / `.claude/skills` are kept when they still resolve in the copy, so hosts list the project's own skills in sessions there. `--drop PATH` leaves out more, `--keep PATH` copies a path a drop covers (the longest matching path wins). `REVIEW` lines name what loome replaces only in part: a module with loome skills next to others, and a directory without skills next to a replaced module. Copies are recorded in `<git dir>/loome/init-files.json`: a rerun updates a file only while it still holds what init wrote, and lists a file changed in DIR as `KEPT`.
5. `--rules FILE` (for example a condensed version of the old `AGENTS.md` that fits the session hook's budget) is written to `.loome/config/rules.md` without migrate's marker line, so migrate leaves it alone; a newer FILE replaces what init wrote before (its digest is kept in `<git dir>/loome/init-rules.json`), and a rules file edited in DIR is kept. With `--from`: `migrate config --from WORKSPACE --to DIR` (below); without `--rules`, the old `AGENTS.md` becomes `.loome/config/rules.md`. Then `.loome/config/project.json` from WORKSPACE's `project/delivery/` (the mapping in core/delivery-workflow/README.md, "Worked example"; `paths.repositories` names the repository registry), marked `"generated_by": "loome init"`; a hand-written file is kept.
6. Commit the paths init wrote, `.loome/config/` included (`loome init: project layer …`; uncommitted edits of your own under `.loome/config/`, and later in `.gitignore`, go into these commits too). This comes before restore, because restore hides an uncommitted `.loome/config/` from git (it treats the repo as one the user doesn't control). A commit git refuses (no `user.name`) exits 1 before restore.
7. With `--from` and an iteration-record layout: `loome data init`, then `loome data import --from iteration-record --root WORKSPACE --project SLUG` (SLUG: `--project`, else the project config's `delivery.project`, else DIR's name), so records keep the user's numbers. A recovered machine without `--from` gets its records from the two repos (step 10's sync).
8. Business repos: each table row of the registry (`paths.repositories`, default `project/repositories.md`) with a clone URL link and a sibling path in backticks (`../name`) is checked; `--clone-repos` clones the missing ones, otherwise init prints their clone commands (they download from the team's host).
9. `restore --env local --person ENV_REPO --repo DIR`, then a commit of restore's marked `.gitignore` block. The names of missing secrets are added, commented out, to `~/.loome/secrets.env` (created 0600); values are never written. Before restore, `repos sync --project DIR` (below), so sessions in the cloned business repos get the project's rules and config, and restore also renders the project's connectors and permissions into them; a conflict only in a business repo is a NEEDS YOU line.
10. `loome sync --no-push` for the project repo (records and settings into both config repos, committed locally; see "Config repos and sync").
11. A check that the project rules reach sessions in full: when the session hook would only point to them (too long for its budget), a `TO DO` line asks the agent to condense them and rerun with `--rules` (skill `setting-up-loome`). Then `doctor --user`, then a summary: `PASS` lines, `NOTE` and `TO DO` lines, and `NEEDS YOU` lines for what only the user can do (secret values, `REVIEW` items, repos not cloned, doctor problems).

The config repos (2026-11-30, "config repos at init"):

- **Picking or creating them.** `--to` is the project repo (a path; with `--clone URL` cloned there, and `--clone URL` alone clones into `~/code/<name>`). `--person` is the env repo: a checkout, a new directory to create, or a git URL, cloned into `~/code/<name>`. Without them, a terminal asks (a path or a URL; an empty answer creates `~/code/loome-env`); without a terminal the flags and the recorded env repo decide.
- **An existing repo's config.** In the `local` environment, this machine's host settings are merged into an existing env repo (`migrate user`, below) and `migrate config` merges into a project repo's hand-written `.loome/config/` files. init prints the diff; conflicts are settled by `--strategy mine|theirs|merge` or `--replace`, and at a terminal per item; without either a conflict is a `NEEDS YOU` line and the repo stays as it is. `--yes` takes `merge`, applies recommended defaults to remaining `REVIEW` items, and registers repos discovered by `--scan`.
- **Simple init and saved answers.** At a terminal, `init` asks each `REVIEW` item with the recommended answer as the default (Enter accepts it) and offers optional folder scanning and business-repo cloning. Settled choices are stored in `<git dir>/loome/init-answers.json` (and optional project defaults in `.loome/config/init-answers.json`) so reruns need no long flag list; `--answers FILE` (JSON) supplies choices without a terminal (CLI flags override it).
- **Optional repo discovery (`--scan DIR`).** Scans the named folders for unregistered git repos (excluding the project, env repo, old workspace, loome checkouts, and other project repos). At a terminal it asks whether to register all, choose per repo, or skip; without a terminal it lists discovered repos for the initializing agent unless `--yes` or `--register-repo NAME` selects them. Registered repos are added to the project's repository registry (URL credentials stripped), committed, synced via `repos sync`, restored, and flagged for host trust dialogs.
- **The central repo (optional).** `--central DIR` is a checkout of the central repo that holds every project's shared records (`.loome/projects/<slug>/records.loome.jsonl`). It is passed to restore, which records it as `central_dir` in the environment record and keeps it on later restores, like `--person`; init never clones it. Without it nothing changes (see "Config repos and sync").
- **Other environments.** `--env cloud|bot|colleague` restores that profile (default `local`). Only `local` captures host settings, creates `~/code/loome-env` by default, or renders the user's own host settings and hooks. A bot run writes nothing into the env repo.
- **Records and the final sync.** After restore, init runs `loome sync --no-push` for the project repo: the store takes the records both repos hold, and each repo gets the store's part, committed locally. Nothing is pushed by init.

Exit codes: 0 all done; 1 a step was blocked (named; the steps after it did not run); 2 bad input, nothing changed; 3 done, with `NEEDS YOU` items. `--dry-run` prints the plan, the copy plan and its `REVIEW` lines included, and writes nothing.

### Cloud sessions (`install/cloud-setup.sh`)

Fresh cloud containers have no `~/.loome/`, no clone-local retention filters and no rendered `.mcp.json`. Run the portable POSIX script `install/cloud-setup.sh` from a loome checkout (or pass `--loome-url` so it clones loome first):

```sh
sh install/cloud-setup.sh \
  --project-url <project repo URL> \
  [--env-url <private env repo URL or path>] \
  [--project-dir <dir>] \
  [--loome-dir <loome checkout> | --loome-url <loome repo URL>] \
  [--clone-repos] [--dry-run]
```

The same options may be supplied through environment variables (`LOOME_PROJECT_URL`, `LOOME_ENV_URL`, `LOOME_PROJECT_DIR`, `LOOME_DIR`, `LOOME_URL`, `LOOME_CLONE_REPOS=1`) for cloud startup hooks. It runs `loome.py init --env cloud --yes`, which:
- installs loome at user level, clones the project repo (or reuses an existing checkout on rerun) and optional env repo,
- restores project and person connectors and retention pointers into the new clone without loosening security posture (local posture, host hooks and broad local allow rules never carry into `cloud`),
- resolves secrets from cloud environment variables automatically via the `env` fallback in `secrets.resolvers` (exits 0 when every needed secret is present, or 3 naming missing secrets without printing values),
- imports synced project and user records into the local SQLite store.

### Colleague setup

A colleague shares the same project repo with their own private env repo (and never inherits the owner's private intake, skills or local posture):

```bash
git clone <loome repo URL> ~/code/loome
python3 ~/code/loome/install/loome.py init \
  --env colleague \
  --to ~/code/<project-name> \
  --clone <project repo URL> \
  --person <colleague env repo path or private git URL> \
  [--clone-repos]
```

- When `--person` points to a new directory, init creates a local env repo there (without capturing the colleague's host settings into `local.json`) so they can add personal skills, rules or connectors with `loome ext` and push to their own private remote.
- When `--person` points to an existing checkout or private git URL, their personal extensions and connectors are restored alongside the project's rules, connectors and shared records (decisions, iterations, tasks, research).
- The `colleague` profile only tightens: `environments/colleague.json` in their env repo may add `ask`/`deny` rules or turn connectors off, and any attempt to loosen posture is refused (exit 2).
- Missing secret names are listed in `~/.loome/secrets.env` (0600, commented out); the colleague fills in their own credentials with `loome secret set NAME` or a password-manager resolver.
- Commits and pushes in the project repo sync project records via `.loome/records.loome.jsonl` without touching anyone else's env repo.

### Bot worktree preparation

Bot deployments run `python3 <loome>/install/loome.py init --env bot --to <worktree> [--person <env repo>] --yes` (or `restore --env bot --repo <worktree>`) when preparing a run worktree. With `--env bot`, person connectors stay off, the owner's personal skills are written only to `~/.loome/local/owner-run.json` (loaded by the deployment solely in owner-triggered private runs), user records are never read from or written to the owner's env repo, and retention keeps clone-local host files out of bot commits.

## Config repos and sync

```bash
python3 ~/.loome/install/loome.py sync [--repo PROJECT] [--no-push] [--strategy mine|theirs|merge] [--replace] [--yes]
```

Code: `loome_install/sync.py` (and `confmerge.py`); decisions: docs/decisions.md, 2026-11-30 ("records synced into the env repo and the project repo", "host settings drift", "config sync: decided by the agent") and 2026-12-03 ("one central repo for every project's config and shared records"). There are four kinds of repo: loome, the project repo, the user's env repo and, optionally, the central repo; business repos are never written. The config repos are the env repo the last restore landed, each project repo restore set up here (a clone with a committed `.loome/config/` and no repo install) and the central repo (`restore --central DIR`, recorded as `central_dir`; a checkout with a remote like the env repo, never cloned by loome). In order:

1. **Pull** each config repo that has an upstream (`git pull --rebase`; one with uncommitted changes, or a failing rebase, is left as it was and named).
2. **Capture** (`local` only): this machine's host settings into the env repo, through `migrate user`'s merge, three-way against what this machine wrote there last (kept in `<state root>/sync/base/`, never in a repo). A change on one side wins; a conflict is settled by `--strategy`, at a terminal per item, and in a git hook by keeping the repo's value (reported, and reported again until someone decides). When pulling (plain sync or the background stop hook, outside `bot`), if the env repo holds unapplied person-layer changes (`extensions.json`, `skills/`, `rules/`, `hooks/`, `connectors.json`, `environments/`) and there are no local hand-edits in `~/.loome/user/`, no conflicting host files, and (for the stop hook) no uncommitted non-records changes in the env repo, sync automatically lands the person layer and refreshes user-level host pointers; on any conflict it leaves files untouched and reports `NEEDS YOU` with the `restore` command.
3. **Records.** The local SQLite store stays; each repo's export is merged into it (`loome data merge`), then the store's part is written back as a sorted, stable JSONL export (`loome data export --stable`): the **user part** (the private kinds `intake` and `note`, and records naming no project) as `records.loome.jsonl` at the env repo root, and each **project part** (records naming the project's slug, `delivery.project` of its `project.json`, else the repo's name) as `.loome/records.loome.jsonl` in the project repo. The git merge driver (`loome data setup-merge`) is registered for these files, clone-locally, so a pull merges records, not lines. A bot run writes no user part.

   **With a central repo**, the project parts go there instead: for every slug the store's project part names (`loome data projects`) and every `.loome/projects/<slug>/` already holding a records file, the file `.loome/projects/<slug>/records.loome.jsonl` is merged into the store and the slug's part is exported back (`--project <slug> --stable`), under the merge driver pattern `.loome/projects/*/records.loome.jsonl`. Project repos then get no export: a project repo's own `.loome/records.loome.jsonl`, if one is left from before, is only read (merged into the store) and reported as superseded (`NOTE` from sync, a warning from doctor); delete it once the central repo is pushed. Project repos are not pulled, committed to or pushed by sync either. Slugs that are not usable directory names, or that differ only in case, are reported and skipped; a bot run leaves the central repo alone, like the user part; `--central` may not equal or overlap the env repo, a restored clone or a project repo (exit 2).
4. **Commit.** The env repo gets a `loome sync` commit of loome's files only (`connectors.json`, `environments/`, the records file). Extension commands commit their own files separately. Commit manual extension edits explicitly before syncing. The central repo gets a `loome sync: records` commit of its `.loome/projects/*/records.loome.jsonl` only, whatever branch any project repo is on. Without a central repo, the project repo's records file joins the commit being made (the pre-commit hook), or gets its own commit (by hand).
5. **Push** each repo that has an upstream there (the central repo included), never forced; no remote is ever added. Not in the pre-commit hook, not with `--no-push` or `"sync": {"push": false}`. `loome sync --records-only` (also with `--pull-only` and `--debounce`) covers the env repo's user part and the central repo's project parts under the same lock. Ordinary records operations, including intake reads, claims and debounced intake writes, do not apply personal configuration. The stop hook requests a refresh explicitly.

Guards: a records file that holds records is never rewritten to an empty part (a wrong slug or store is reported instead); a records file or directory that is a symlink, or leads out of the repo, is neither read nor written; a pull skips a repo with a rebase or merge in progress; a push goes to the branch's own upstream (`git push <remote> HEAD:<branch>`, so `pushRemote` and `push.default` do not apply); a missing host settings file empties nothing; in a hook, conflicts and removals wait for a person (`loome sync` at a terminal or with `--strategy`/`--replace`). A project without `delivery.project` takes its main clone's directory name as the slug, also in a linked worktree.

The hooks: restore writes `pre-commit` and `pre-push` (marked `# loome sync hook`) into each project repo's own git hooks directory, clone-local. A repo whose hooks belong to a hook manager (`core.hooksPath`), or that has its own hook there, gets a NOTE with the line to add. The pre-commit hook captures and exports (no network) and (without a central repo) stages the project's records file into the commit, except in a partial commit (`git commit -- <paths>`), where it stays changed for the next whole one; with a central repo it exports and commits there and stages nothing in the project repo; the pre-push hook pulls and pushes the env repo and the central repo. Hooks never block a commit or a push, and do nothing while loome itself commits. When a hook cannot write a target (the env repo, or the central worktree's git dir or its common `.git/config`; a host sandbox around the commit gives EPERM there), it does nothing, writes the marker `<state root>/records-sync-deferred.json` and prints one line, `loome sync: deferred (<hook>; cannot write <path> here); `python3 ~/.loome/install/loome.py sync` catches up`; `loome status` and the session-start rules hook show the marker, and the next plain `loome sync` that ends without a PROBLEM clears it. `"sync": {"auto": false}` in the user install's `config/loome.json` turns them off.

**Project config in the central place.** Code: `loome_install/projectcfg.py`. A project's config (`project.json`, `rules.md`, `loome.json`, `connectors.json`, `permissions.json`, `doc-budget.conf`, ...) can live on the central repo's default branch at `.loome/projects/<slug>/config/` instead of `<project repo>/.loome/config/`, so every checkout, branch and linked worktree of the project, and its mapped business repos, read the one current config, and several projects' configs sit side by side. Every lookup (session rules, delivery config, hooks, restore, doctor, retention, repos map, config commit) goes through one resolver, `projectcfg.project_config(path, install_root=None, mapped=True)`, a stdlib-only module that core hooks and the delivery workflow import next to `loome_install.repos` (they already put `<install>/install` on `sys.path` for it). It returns `ProjectConfig(config_dir, project_root, slug, central)` or `None`, in this order: (1) when the checkout shares its git common dir with the recorded `central_dir` worktree, or `local/repos.json` maps it to a project root that does, and `<central_dir>/.loome/projects/<slug>/config/` exists, that config, with `project_root` the checkout itself (or the mapped project root), never the central worktree, so `paths.*` and `paths.repositories` resolve against the checkout; (2) else the legacy `.loome/config/` of the checkout or of the mapped project root, unchanged for installs without a central place. A branch that still carries `.loome/config/` is ignored once the central config exists. The slug is `central_slug` in `local/environment.json`, written by `sync --central-from` and `--move-config`; without it the only `projects/<slug>/config/` in the central worktree (or the one named like the worktree) is used. `mapped=False` asks for the checkout's own config only.

A project repo whose config is in the central place is still a project repo (restore, sync hooks, doctor, retention), with or without a committed `.loome/config/`. `loome sync --move-config` moves it: in the central worktree it runs `git mv .loome/config .loome/projects/<slug>/config`, commits `chore(loome): project config moved to .loome/projects/<slug>/config (central)` and the sync that follows pushes it (idempotent; nothing is touched in the project repo's own checkouts). doctor reports a checkout that still has `.loome/config/` as a stale copy (NOTE), and the pre-commit branch guard refuses a commit in such a checkout that adds or changes files under `.loome/config/` (deleting them is fine): change shared config with `loome.py config commit`, which commits straight to the central default branch. `init` and `migrate` keep writing `.loome/config/` for new projects, but refuse a project whose config is already central (here or on the remote default branch). `config commit` of such a project always targets the central worktree's upstream branch (another `--branch` is refused) and then fast-forwards the central worktree when it is clean. `--move-config` refuses when anything under the central worktree's `.loome/config` is uncommitted, untracked or ignored. `--central-from` on a fresh machine takes the slug from `.loome/projects/*/config` on the remote default branch, and refuses to switch an install's one central place to another project without `--force-central`; doctor warns when a restored project's moved config is not covered by this install's central place and when a cron entry or LaunchAgent still passes `--config <repo>/.loome/config/project.json`. A machine without a central place reads a moved config from the checkout's own only `.loome/projects/<slug>/config/` (matching `delivery.project`). If the resolver cannot be imported, hooks fall back to the legacy `.loome/config/` only when no central place is recorded; otherwise they say so on stderr and read nothing. Known limit: a merge commit that brings legacy `.loome/config/` edits into a branch bypasses the pre-commit guard.

**The central place is the default branch of a project repo (the workspace).** `loome sync --central-from <project repo>` creates a dedicated linked worktree under the user state (`~/.loome/local/central/<slug>`) on a local branch (`loome-central`) that tracks the remote's default branch (`origin/main`), so it never collides with the user's own checkout of `main`, and records it as `central_dir` (`restore --central <that dir>` does the same; such a worktree is the one case where `--central` may be a project repo's worktree; the env repo, restored clones and the user's own checkouts are still refused). The records live at `.loome/projects/<slug>/records.loome.jsonl` relative to that root, so the same layout works if a standalone repo is split out later. Sync pulls it with a rebase onto the upstream and pushes `git push <remote> HEAD:<upstream branch>`, never forced, with the same rebase-and-retry as the env repo. Its commit message names what changed: subject `loome sync: records +2 new ~3 updated (decision 3, intake 2)` (at most 72 characters), body one line per changed record with number or alias, kind, title, the branch and time of its newest version, and the device.

**Branch guard.** In any other checkout or worktree of a repo that has a central worktree (they share its git directory, and so the hooks), the pre-commit hook refuses a commit whose index changes `.loome/projects/**` or `.loome/records.loome.jsonl` to anything but the central branch's own version, and prints the steps:

1. `python3 ~/.loome/install/loome.py sync --settle-branch --repo <checkout>`: merges this checkout's record files into the store, syncs the central branch (so main has them) and does step 2, no commit. By hand: `python3 ~/.loome/core/store/loome_data.py merge <file>` for each file, then `python3 ~/.loome/install/loome.py sync`.
2. `git checkout origin/<main> -- <paths>`, or `git rm --cached -- <path>` (and delete the file) for a path absent on main.
3. Commit again.

The same steps settle an existing branch that already carries record changes, and a merge conflict on those files (take either side of the conflicted file, run step 1, then step 2 and commit the merge). Every record version keeps the `branch` and `repo` of the checkout it was written in, next to its time and device (never in its hash); `loome data q --branch <name>` lists the records with versions written on a branch and their times, so records of a dropped branch can be found and marked void or superseded.

doctor (user install) warns when the store has records a repo's file does not hold yet (the central repo's per-project files included), when `central_dir` is recorded but is not a git checkout, when a project repo still holds a records file the central repo supersedes, when the host settings and the env repo differ (the diff's first items), and when a project repo's hooks are missing.

What counts as user data and project data, and why: docs/decisions.md, "2026-11-30 (config sync: decided by the agent)".

## Project rules in business repos (repos sync)

```bash
python3 ~/.loome/install/loome.py repos sync [--project REPO [--remove]]
python3 ~/.loome/install/loome.py repos list
```

A project repo names its business repos in its repository registry (`paths.repositories` in `.loome/config/project.json`, default `project/repositories.md`): table rows with a clone URL link and a sibling path in backticks (`../name`). `repos sync` (code: `loome_install/repos.py`) records, for the user install, which cloned repos belong to which project: `~/.loome/local/repos.json`, machine-local and never committed. Without `--project` it uses the repo at the current directory when that is a project, else it re-syncs every mapped project. A repo that has its own project config (a `.loome/config/`, or one in the central place) keeps its own rules and is not mapped; a repo already mapped to another project is a `CONFLICT` (exit 1) and stays where it is. `init` runs it after restore.

Left out of the map: a loome source checkout (it has its own rules) and any row whose text holds `loome-rules: off` (in any cell, for example a notes column), the registry's opt-out.

Then, in a session started in a mapped repo, the session-start hook adds the project's `.loome/config/rules.md` as "Project rules" (within the same size budget, else as a pointer; the header names the file), next to the repo's own `AGENTS.md`/`CLAUDE.md`, which the host loads; and `delivery.py` finds the project's `.loome/config/project.json`. Both Claude Code and Codex get it, since both run the user-level session-start hook. The budget is tight: loome's own rules use about 1,900 of its 2,450 estimated tokens, so project rules fit in full when short (about 500 estimated tokens; English is far cheaper than CJK text). `restore --repo <business repo>` renders the mapped project's connectors and permission rules into that repo's clone-local host files (git-excluded, as for any clone restore is given; tracked files are never edited); `init` restores the mapped repos in a second restore after the project's (anything in their way is a NEEDS YOU line). Such a business repo is not trusted in the hosts by loome (trust would let them run the repo's committed hooks and servers unasked); open it once and accept the trust dialog. In the `local` environment, the user install's Claude settings also allow `Read(//<project>/**)` for each mapped project (none for a project at or above HOME), so a business repo session reads the project's rules and docs without a prompt (read only; Codex's sandbox already reads outside the workspace). These are rendered by install, so when `repos sync` changes the set of mapped projects it says to run `install --user` (or `init`) from the checkout, and doctor lists the rule until then. doctor (user install) reports map entries that no longer match a registry: a registered, cloned repo that is not mapped, a mapped repo that is no longer registered or cloned, and a project that is gone.

## Migrating a repo's host config (English)

`loome migrate config --from REPO [--to REPO] [--strategy mine|theirs|merge] [--replace] [--dry-run] [--json]` reads a repository's existing host config and writes the project layer into `<to>/.loome/config/`. `--to` defaults to `--from`. Each host adapter's `migrate_read(repo)` reads its own files: Claude Code reads `.claude/settings.json`, `.claude/settings.local.json` and `.mcp.json`; Codex reads `.codex/config.toml`, `.codex/rules/*.rules` and `.codex/hooks.json`. `loome_install/migrate.py` sorts what they find:

| Layer | What | Where it goes |
| --- | --- | --- |
| project | command prefixes and rules for tools of connectors the repo declares; the connectors; the doc budget a hook names; the repo's own `AGENTS.md` (or `CLAUDE.md`) when the target repo has neither | `permissions.json`, `connectors.json`, `doc-budget.conf`, `rules.md`, written |
| covered | rules already in loome's own policy or in the `local` environment profile (which holds only loome's own record writes and the edit allow; the owner's broad rules come from their env repo) | not written |
| person | rules from `settings.local.json`, host aliases (`ssh`, `scp` …), tools of connectors the repo doesn't declare, a Claude `permissions.defaultMode` (it belongs in the env repo's `environments/local.json` `posture`; see `migrate user`) | reported, for the user's env repo |
| machine | absolute home paths, account-specific connector ids, trust and approval settings, `PATH` | reported only |
| dropped | other tool rules (`Read(…)`, `WebFetch(…)`), wildcards or shell syntax inside a command, whole-server rules, host-only server keys, hooks (loome has its own) | reported with the reason |

Secrets: a value is never written. Env keys and flags that look like secrets become `{"secret": NAME}` (a secret flag in `args`, such as `--figma-api-key=…`, moves to env `FIGMA_API_KEY`). A bearer header becomes `bearer_secret`, and every other header value except protocol headers (`Accept`, `Content-Type`, `User-Agent` …) is kept as a secret. Hooks are reported by executable and a hash, never with their arguments. The report lists the names to place in `~/.loome/secrets.env` or a store. A secret flag without the server's name in it gets one (`--token` in server `gitlab` becomes `GITLAB_TOKEN`), and two different credentials never share a name. A credential-looking argument with no flag name refuses the migration (exit 3). A permission rule or hook that holds a credential (a token, `NAME=value` with a secret name, a URL with `user:pass@`) is dropped. Report text is redacted. As a backstop, the migration is refused if any secret value read from the source appears in a written file or in the report; this catches what the classification missed, but it is not a guarantee on its own. Other exit codes: 1, a file in the way was not written by migrate (`"generated_by": "loome migrate"`, or the budget's first-line marker); 2, bad input. Same input gives the same bytes, so a second run reports `unchanged`; a generated file the source no longer produces is removed. An exact Claude allow rule (no `*`) is dropped rather than widened, because a loome prefix would also allow any arguments after it; exact ask and deny rules become prefixes, which is stricter. Ask and deny rules that don't reach the project are listed again under a WARNING heading (`posture_loss` in `--json`), because the project is looser without them. Malformed host files exit 2. The same server read from two hosts is written once.

Project rules: the hosts read a repo's `AGENTS.md` / `CLAUDE.md` themselves, so when the target repo has one it stays as it is and nothing is written (AGENTS.md is never edited). When the target has neither (the old harness file was removed), the source's file is copied to `rules.md` with a first-line marker (remove it to keep your own edits; migrate then leaves the file alone), its relative links rewritten for `.loome/config/`; links to paths the target doesn't have become plain text and are listed in the report. loome's session-start hook puts `rules.md` into every session in that repo (see core/hooks/README.md). Credential-looking text is redacted, and the secret backstop covers the file.

After migrating, remove the migrated servers from the host files (the report says which): loome renders them itself on `install --repo` or `restore`, and treats existing entries as conflicts.

### Capturing the user-level host settings

`loome migrate user --to DIR [--strategy mine|theirs|merge] [--replace] [--dry-run] [--json]` reads the current user's own host settings and writes them into DIR, a checkout of the env repo (the person layer, which `loome restore --person DIR` lands at `~/.loome/user/`), so the environment can be recovered on another machine. `--from` is not used. The adapters read their own user-level files (`migrate_read_user(ctx)`, honouring `$HOME`, `$CLAUDE_CONFIG_DIR` and `$CODEX_HOME`): Claude Code reads `~/.claude/settings.json` and the user-level `mcpServers` of `~/.claude.json`; Codex reads `$CODEX_HOME/config.toml` and `$CODEX_HOME/rules/*.rules`. Classification, redaction and the secret backstop are those of `migrate config`; entries loome rendered itself (`owns_mcp`, the rules of its own layers, posture values it wrote) are skipped. It writes only:

| File in DIR | Content |
| --- | --- |
| `connectors.json` | the user-level MCP servers in the neutral format; secret values become `{"secret": NAME}` (names only) |
| `environments/local.json` | `posture` and `permissions` for the `local` environment |

`posture` is `{"permission_mode": "ask" | "accept-edits" | "bypass", "sandbox": bool, "network": bool}`, each key optional (absent: the host's default). The mapping: Claude `defaultMode` `default`, `acceptEdits`, `bypassPermissions` give `ask`, `accept-edits`, `bypass` (`plan` and `dontAsk` are reported as dropped); `sandbox.enabled` gives `sandbox`; Codex `approval_policy` `never` gives `bypass`, `on-request` gives `ask` (`untrusted` and `on-failure` are stricter than any posture value and are reported as dropped); `sandbox_mode` `danger-full-access` gives `sandbox: false`, `workspace-write` gives `true` (`read-only` is reported as dropped); `[sandbox_workspace_write] network_access` gives `network`. When both hosts set a key, the stricter value is kept and the report notes the difference. The permission mode is stored whatever it is, bypass included. `permissions` holds all of the user's allow, ask and deny rules that have a loome form, also those loome's own policy has (a rule loome wrote, recorded in `permission-rules.json`, is the user's only when the person layer itself renders it; any other, also one an older loome wrote from a profile it no longer ships, is skipped; so are posture values loome wrote). `Bash(x *)`, `Bash(x:*)` and `Bash(x*)` are one rule, written once; when restore renders the env repo's rules on a machine whose settings already have one in another spelling, it adds none. `hosts.<adapter>` keeps the user's own host settings as they are: Claude's hook groups that are not loome's (for example another tool's startup hook, recorded by command and never run by migrate) and the `sandbox` keys besides `enabled`, with the home directory as `{home}`; restore renders them back in the `local` environment only (another environment's `hosts` is refused). Trust, home paths, account ids and `skipDangerousModePermissionPrompt` are reported, not written.

The env repo is shared by the user's machines, so an existing file there is never replaced: this machine's content is merged into it (`confmerge.py`: a list is a set of items, a connector is one item, any other value is one item), three-way against what this machine wrote there last. A conflict needs `--strategy mine|theirs|merge` (at a terminal migrate asks per item); `--replace` makes the file exactly this machine's. The diff is printed (`+` to the repo, `-` out of it, `~` conflict). `migrate config` merges into a project's hand-written file the same way when given `--strategy` or `--replace`.

Same input gives the same bytes, `--dry-run` writes nothing, and the exit codes are those of `migrate config` (1: a conflict nobody settled). Afterwards remove the migrated servers from the host files and commit DIR (`loome sync` does both commit and push).

### Upgrading an install's layout (`migrate layout`)

```bash
python3 ~/.loome/install/loome.py migrate layout [--user | --repo ROOT] [--dry-run] [--approve] [--backup-dir DIR] [--json]
```

Code: `loome_install/layout_migrate.py`; decision: docs/decisions.md (loome decision records) (2026-11-26). Upgrades an install whose on-disk layout predates the current schema (for example a legacy pre-stateless-pointers ledger carrying `"pointers"` or `schema < 1`), without touching user-owned files (`config/`, `local/` data, `user/`, `secrets.env`).

- **Plan and approval:** `--dry-run` prints the planned steps and backup path and writes nothing. Without `--approve`, an interactive terminal asks `y/N` and a non-interactive run exits `1` without changing anything or creating a backup.
- **Backup first:** before any migration step runs, the install root is copied to `<state-root>/backups/layout-<UTC>-<pid>/` (mode `0700`, or `--backup-dir DIR`, refused if non-empty or inside a git-tracked path) with a `backup-manifest.json` and checksum verification. `secrets.env` is skipped so raw credentials are never duplicated onto disk. There is no flag to skip backup.
- **Exit codes:** `0` already up to date, `--dry-run` shown, or approved + backed up + applied; `1` approval required or cancelled (nothing changed); `2` error (no ledger, newer schema, bad input, backup or step failure). After migrating, run `install` from a loome source checkout to refresh stateless host pointers, then `doctor`.

## User extensions

Any user can add their own skills, hooks, rules, connectors and git-hosted add-ons. They are stored in their env repo (the person layer), rendered only into user-level host files, and travel with that repo. Colleagues restore their own env repo and never get them. Decisions: docs/decisions.md "2026-11-28 (user extensions …)". Code: `loome_install/extensions.py` (reading, rendering, checks) and `loome_install/ext_cli.py` (the `ext` command). The agent-facing how-to is the skill `managing-user-extensions`.

```bash
python3 ~/.loome/install/loome.py ext add skill|hook|rule|connector|external NAME [...] [--person DIR] [--env ENV] [--message MSG] [--no-push]
python3 ~/.loome/install/loome.py ext update NAME [--from PATH | --server JSON | --git URL --ref COMMIT | ...] [--person DIR] [--env ENV] [--message MSG] [--no-push]
python3 ~/.loome/install/loome.py ext enable|disable|remove NAME [--person DIR] [--env ENV] [--message MSG] [--no-push]
python3 ~/.loome/install/loome.py ext list [--json]
python3 ~/.loome/install/loome.py ext check [--repo CLONE]
```

All `ext` commands run from `~/.loome/install/loome.py` (as well as from a loome source checkout). Mutating commands validate and edit the env repo (`--person`, or the one the last restore used), restore `~/.loome/user/` and user-level host pointers for the last environment (default `local`) without clones, and then commit only the paths changed by this extension action (leaving other uncommitted work in the env repo untouched) and push to the env repo's upstream. In-place `ext update NAME` (no `--from`, `--server`, `--git`, or `--ref`) validates existing edits in the env repo (allowing uncommitted edits on that extension's paths, or pushing already-committed ahead commits), restores this machine, commits, and pushes. `add`, `enable`, `disable`, `remove`, and replacement `update` stop before editing if any target path already has staged or unstaged changes so those changes stay private. Pass `--message` / `-m` to override the default commit message, or `--no-push` to keep the commit local; when the env repo has no upstream or `"sync": {"push": false}`, it commits locally without pushing. `remove` moves files to `<state root>/ext-removed/<time>/`.

**Manifest** `extensions.json` at the env repo root (optional; skills, rules and connectors without an entry load with the defaults):

```json
{"extensions": {
  "bob-notes":  {"kind": "skill", "version": "1.2", "hosts": ["codex"]},
  "bob-guard":  {"kind": "hook", "event": "pre_tool_use", "matcher": "Bash", "run": "guard.py",
                 "requires": {"commands": ["jq"]}},
  "bob-hi":     {"kind": "rule", "enabled": false},
  "bob-mcp":    {"kind": "connector", "requires": {"secrets": ["BOB_TOKEN"]}},
  "team-skill": {"kind": "external", "of": "skill",
                 "source": {"git": "https://example.com/team.git", "ref": "<commit>", "path": "skills/team-skill"}}
}}
```

| Kind | Content in the env repo | Rendered as |
| --- | --- | --- |
| `skill` | `skills/<name>/SKILL.md` (frontmatter `name` = `<name>`) | skill links, like loome's; `hosts` picks the link dirs (an adapter declares `uses-format` for a shared format such as `.agents/skills`) |
| `hook` | `hooks/<name>/<run>` (`.py` runs with python3, `.sh` with sh, else executed) | a `hook` on a common event for every host in `hosts`, command `loome.py ext-hook <name>`; trusted like loome's own hooks (Codex trust records included) |
| `rule` | `rules/<name>.md` | appended to the session-rules hook's context as "Personal rules" (at most 4000 characters in all; longer ones are named by path) |
| `connector` | `servers.<name>` in `connectors.json` (secrets by name) | user-level connectors, as before |
| `external` | nothing: only the manifest entry (`git`, `ref` commit, optional `path`, `of`) | once the agent has cloned it into `~/.loome/local/external/<name>/` at `ref`, linked like a skill (`of: skill`) or read like a rule (`of: rule`); until then doctor and `ext check` print the clone command |

Rules:

- Names are lower-case and unique: they may not be a loome skill name or hook id (`ext add` and restore refuse). There is no namespacing, since hosts match skill links by name.
- `hosts` applies to skills, hooks and rules (including `of: rule` externals); connectors go to every host.
- Manifest values that reach a shell are checked: `run` is a plain file name, an external's `git` has no spaces or shell characters and its `path` stays inside the checkout; the printed clone command is quoted.
- `enabled: false` removes the pointers (the content stays). An environment profile with `extensions.person: false` (the `bot` profile) renders none of them.
- `ext-hook` runs the script with the host's stdin, in its own directory, with `LOOME_EXT_STATE=<state root>/ext/<name>/` for state. It does nothing (exit 0) when the hook is disabled, gone, or denied by the project.
- A project denies extensions in `.loome/config/loome.json`: `{"user_extensions": {"deny": ["<name>", "kind:hook"]}}`. Hooks and rules honour it at run time; skills and connectors are loaded by the hosts globally, so doctor warns about them in that project.
- doctor (user install) adds: name clashes with loome (problem), missing content (problem), externals not recovered or off their `ref`, missing `requires.commands`, project denies, and project skills with the same name (warnings, for the repo at the current directory).

## State root

`LOOME_STATE_ROOT` > `state_root` in the `config/loome.json` of the install in use > `local/` of the install in use. A relative path resolves against that install's host root (the repo root or `$HOME`). When the state root is inside a repo, doctor checks that it is ignored.

## Parallelism

How much independent work an agent runs at once (parallel tool calls, subagents, separate sessions): `"parallelism": "max" | "conservative" | "off"`, default `max`. It is read at every session start (`core/hooks/session_rules.py`, both hosts) from the user install's `~/.loome/config/loome.json`, then the project's `loome.json` (the central place's, else the committed `.loome/config/loome.json`; in a business repo mapped by `repos sync`, its project's); the first valid value wins, an invalid one is skipped. To switch it off for yourself, add `"parallelism": "off"` to `~/.loome/config/loome.json`; it applies from the next session, no reinstall needed. What each value means: [core/rules/delegation.md](../core/rules/delegation.md#parallelism-setting).

## What doctor checks

- Managed files in the ledger: missing, hash mismatch (modified).
- Unregistered files under the install directory (except `local/`, `config/`, `user/`, `secrets.env` and the ledger itself).
- Pointers: recompute the set that should exist from the installed copy, compare it with what is found on disk, and report missing, stale (should be deleted but is not) and dangling symlinks.
- Repo install: whether `.loome/local/` and a state root inside the repo are ignored by git.
- Missing user-owned files and both scopes existing at once give only a WARN and do not affect the exit code.
- Reminders from the adapter module's `doctor_warnings()` (such as a hook the host does not trust yet) give only a WARN.
- User extensions (user install): see "User extensions" above.
- Secrets, records and host settings (user install, warnings): missing or empty secrets by name; records not yet synced into a config repo; host settings that differ from the env repo; missing sync hooks (see "Config repos and sync").

## Uninstall

Delete unmodified managed files and every pointer found; modified files are treated as conflicts. `config/` and `local/` are kept. When a repo install's `local/` still exists, the ignore rule for it in `.gitignore` is kept too. When no managed files are left, the ledger is deleted.

## Tests

The tests in `dev/tests/` create a temporary fake `HOME` and a temporary git repository for each case, and do not touch the real home directory.
