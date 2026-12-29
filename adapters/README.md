# adapters

Tool adapters. One package per tool (`adapters/<tool>/`), with a subdirectory per port inside the package.

Rules:
- Adapter packages do not import each other.
- Code that involves two tools belongs to the side that holds the credentials or the policy; the other side only supplies data through the core contract.
- Formats shared by several tools go in `core/formats/`, not here.
- The `pointers.json` at the package root declares the pointers to write into host locations at install time (see [install/README.md](../install/README.md)); it is install metadata, not a port. `scopes` can limit it to `user` or `repo` installs; the default is both.

- When a package needs host-specific rendering or health-check logic, point to a Python module inside the package (standard library only) with `module` at the top level of `pointers.json`.

Port directories used by autopilot (one adapter per platform provides each; core loads the file by path, as `core/handoff/drafts.py` loads `handoff/sender.py`):
- `admission/reader.py`: `read()` returns machine readings (disk, compressed memory, RAM, swap, pressure) for `core/workflow/admission.py`; an optional `boot_time()` gives the boot time for run liveness. Core uses the single installed reader; `LOOME_ADMISSION_READER` overrides.
- `trigger/*.template`: platform job template (printed by `autopilot trigger --print`; never installed automatically by `loome init`). Core uses the single installed template; `LOOME_AUTOPILOT_TRIGGER` overrides.
- `trigger/manager.py`: optional platform trigger lifecycle manager (`install_trigger`, `status_triggers`, `uninstall_triggers`, `doctor_check`) discovered by `delivery.py autopilot trigger --install|--status|--uninstall`, `loome doctor`, and `loome uninstall --user`.
- `notify/`: optional desktop notification outlet.
- `workbench/renderer.py`: `render(snapshot) -> str` turns the `delivery.py status` snapshot into the workbench page (`delivery.py workbench render`). Core uses the single installed renderer; `LOOME_WORKBENCH_RENDERER` overrides.
- `workbench/links.py`: optional, any number: `open_with(run) -> [{"label", "command"?, "url"?}]` gives a host adapter's way to open one run's session; it answers only for its own host.
- `stops/`: stop control's host part (`core/delivery-workflow/stops.py`, `core/hooks/stop_judge.py`): `shapes.json` (the host's ask protocol: `recommended_mark`, `action_gates`, `local_actions`; `session_list_id_env` and `session_id_env`: the environment variables holding the id the host's session list uses and the hook session id), `sessions.py` (optional: `session_roots(env)`, the folders it reads, `lineage(listed, env)` and `sessions(env, since_days=)`, the sessions a session was started from), `watchdog.json` (`resumable_states`: the session-list states that mean stopped but resumable; `precheck_prompt_prefix`, optional: how the scheduled watchdog's prompt begins, so the prompt hook can block a run with nothing to resume; `listed_id_prefix`, optional: how every id of the host's session list begins, so that check ignores ids the list can never report; and the host's list and send tools) and `watchdog-task.md` / `audit-task.md`, the prompts of scheduled tasks that `stops task --print` prints (never created by loome). Core uses the single installed directory; `LOOME_ADAPTERS_ROOT` overrides.
- `session_lifecycle/guide.md`: host-specific session identity, read-only discovery, reversible close/archive commands, and safety limits for `core/skills/session-close/` and `core/skills/session-cleanup/`.

Existing adapters:
- `mermaid/`: the `workbench/` renderer, a Markdown page with Mermaid views of the landscape. See [mermaid/README.md](mermaid/README.md).
- `claude-code/`: puts skill symlinks in `.claude/skills/`; merges managed entries (doctor allow rule, hooks) into `.claude/settings.json`. Its `workbench/links.py` gives the `claude --resume` commands for a run's session. The `transcripts/` port finds and counts session transcripts for `core/bench/`. The `runner/` port builds `claude -p` commands and parses `stream-json` output for `core/runner/`.
- `orca/`: implements `D-4904b03c` and `D-1f62f793` with `plugin.json` (providing the `orchestration` port), `workbench/links.py` (worktree activation, diff review, cockpit tab links), `workbench-plugin/` (Workbench Orca plugin), `worktree/sync.py` (issue/MR metadata sync and worktree discovery), `verify/browser.py` (embedded browser verification executor), and `orchestration/` (`executor.py`, `seam.py` three-layer orchestration plugin). See [orca/README.md](orca/README.md).
- `codex/`: writes hooks into `hooks.json` and trust records into the user's config.toml, MCP servers into tables in `config.toml`, and the doctor allow rule as `rules/loome.rules`; skills go through `.agents/skills`. See [codex/README.md](codex/README.md). The `transcripts/` port finds and counts rollouts for `core/bench/`. The `runner/` port builds `codex exec` commands and parses JSONL output for `core/runner/`.
- `antigravity/`: writes skill symlinks in `~/.gemini/config/skills/` (shared `.agents/skills/` for repos), hooks into `~/.gemini/config/hooks.json` / `.agents/hooks.json` via `hook_bridge.py`, stdio MCP servers into `~/.gemini/config/mcp_config.json` / `.agents/mcp_config.json`, and CLI permissions, posture and project trust into `~/.gemini/antigravity-cli/settings.json`. See [antigravity/README.md](antigravity/README.md) and [antigravity/capability-map.md](antigravity/capability-map.md).
- `git/`: the `hooks/` port provides the pre-commit check; a repo-level install sets `core.hooksPath`.
- `sqlite/`: the `store/` port backs the first-version data store (`core/store/`), with one local database per machine. See [sqlite/README.md](sqlite/README.md).
- `iteration-record/`: the `store/` importer reads a workspace that follows the iteration-record convention into the data store. See [iteration-record/README.md](iteration-record/README.md).
- `git/store_merge.py`: clone-local registration of the data store's merge driver, and where merge reports go inside a work tree.
- `tapd/`: requirements provider, intake channel (`source` `tapd`) and timesheet notes for the delivery workflow. See [tapd/README.md](tapd/README.md).
- `gitlab/`: generic GitLab intake channel (`source` `gitlab`) for the delivery workflow. See [gitlab/README.md](gitlab/README.md).
- `review-desk/`: project-neutral PRD-to-prototype review shell, cross-origin `data-pid` overlay protocol, spec builder, anchor sync scanner, and prototype decision bridge (`plugin.json` id `review-desk`). See [review-desk/README.md](review-desk/README.md).
- `dingtalk/`: chat intake channel, document sync for the delivery workflow, and `channel/` outbound pipeline (humanizer + sanitize) for `core/channel/`. See [dingtalk/README.md](dingtalk/README.md).
- `test-runners/`: recipes for `delivery.tests` in project config (naming tests after items, selection commands, count patterns) for common runners; config only, no code. See [test-runners/README.md](test-runners/README.md).
- `macos/`: platform adapter for autopilot. The `admission/` port reads disk, memory and swap state for `core/workflow/admission.py`; `notify/` sends desktop alerts; `trigger/` provides the launchd job template and managed LaunchAgent lifecycle (`trigger/manager.py`); `queue/` wraps background runs with macOS QoS (`taskpolicy`), serializes heavy checks through `pueue`, and reaps child process groups. See [macos/README.md](macos/README.md).
- An adapter that adds an intake source declares it in `<tool>/intake/channel.json` (`{"source": "<name>"}`); `core/delivery-workflow/delivery.py` reads these.
- Optional intake and completion callback ports loaded dynamically by `core/delivery-workflow/callbacks.py` and `core/handoff/drafts.py`:
- `adapters/gitlab/intake/hooks.py` (and `adapters/tapd/intake/hooks.py`): `default_callbacks(item) -> list[dict]` parses source refs and returns default human-gated completion callback specs (`work_item.*` events) for auto-attach on import and retro-resolution on already-imported items.
  - `callback/handler.py`: `prepare_completion(payload, ...)` renders reviewable completion drafts (comment + status/assignee check) and `deliver(draft, client=..., dry_run=...)` executes confirmed external updates; `handoff/sender.py` delegates `send()` to `deliver()`.
