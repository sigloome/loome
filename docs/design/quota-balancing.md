# Quota balancing across agent subscriptions

**Status: decided (decisions.md, "2026-12-02 (multi-subscription quota balancing across Claude Code, Codex and Antigravity)"); contracts, readers, selector and the run table with auto-continue are built (S1-S6); the autopilot tick, which is the only caller of `run start` and `run resume-due`, is not.** Intake IN-3fbe9580. Extends [autopilot-and-hitl-loop.md](autopilot-and-hitl-loop.md): `quota()` and the Codex and `agy` runners move from phase 2 into this round.

## 1. Two independent capabilities (balancing is off by default)

- **Auto-continue.** A run stopped by quota exhaustion (`RunnerResult.status == "quota"`, with `resume_after`) becomes `waiting`; the tick resumes it at reset plus jitter with the same session, host, model, account and config (prompt-cache hits). The weekly window is primary; a 5-hour block is just a short wait handled here.
- **Scheduling.** At task start only, choose a quota pool. Never switch pool or host mid-task.

They share only the `QuotaBucket` data; either can be disabled alone. **Scheduling is off by default** (`balancing.enabled: false`): a new user gets no quota-based choice, only the primary pool; auto-continue is unaffected. A person turns balancing on with `delivery.scheduling.balancing.enabled: true` in `user/environments/<env>.json`.

## 2. Pools

A pool is the balancing unit: one subscription on one host. Defaults: `claude` (Claude Code, primary entry), `codex` (Codex), `agy-gemini` (Antigravity, only the first-party "Gemini Models" group, read with `agy usage --json`). Readers live in `adapters/<host>/quota/` and expose `READER` and `DEFAULT_POOLS` (`core/runner/quota.py`); core names no tool: each adapter supplies its own default pool entry (see section 3).

## 3. Config (`delivery.scheduling`)

Merged loome default < person (`user/environments/<env>.json`) < environment profile. The loome default is two parts: the tool-neutral `core/delivery-workflow/config/scheduling.default.json` (`balancing`, `kind_task_type`, `cross_host_review`, `auto_continue`, `stale_after_min`; empty `pools` and `task_types`) and the pool entries each adapter's quota package exposes as `DEFAULT_POOLS`, merged by the loader. A pool entry carries `task_rank` (task type -> position, lower first) that the loader turns into the `task_types` default, so core names no host or pool. The effective default is the JSON below. `auto_continue` is the single owner of quota-wait jitter and the attempt cap (the autopilot's `resume.max_attempts` is for crash resume only).

```json
{"balancing": {"enabled": false},
 "pools": {"claude": {"host": "claude-code", "primary": true, "reserve_weekly": 0.05},
           "codex": {"host": "codex"}, "agy-gemini": {"host": "antigravity", "group": "Gemini Models"}},
 "task_types": {"implement": ["claude", "codex"], "review": ["codex", "agy-gemini", "claude"],
                "research": ["agy-gemini", "codex", "claude"], "chore": ["codex", "agy-gemini"]},
 "kind_task_type": {"bug": "implement", "feature": "implement", "improvement": "implement", "chore": "chore"},
 "cross_host_review": false,
 "auto_continue": {"enabled": true, "jitter_min": [1, 5], "max_attempts": 3},
 "stale_after_min": 30}
```

`balancing.enabled` (default `false`) gates the selector (section 4). A pool entry may also carry `probe` (default `true`) and `probe_model` (default `haiku`), which the Claude reader uses (section 5). `task_types` lists eligible pools per task type, in preference order. The task type is structural: `--task-type`, or `kind_task_type[intake kind]`, or the workflow stage. No keyword classification.

## 4. Selector

Input: task type, optional implementer host (for review), current buckets.

With `balancing.enabled` false, steps 2-5 are skipped: `select_pool`, `quota pick` and `run start` return the pool marked `primary: true` among the candidates (else the first candidate), reason `balancing disabled`; cross-host review (step 1) still applies. Pools at a hard cap are listed under `capped` but not switched away from; a quota stop is handled by auto-continue as usual. `quota status` is unaffected. The rest of this section describes the enabled selector.

1. Candidates = `task_types[type]`. With `cross_host_review` (off by default, like balancing, so a new user's reviews stay on their primary subscription) and a review task, drop the implementer's host unless it is the only candidate left.
2. Normalise buckets: a bucket whose `reset_at` is at or before now counts as remaining 1.0 (refreshed; a fresh window, so its time to reset is a full week).
3. Drop a pool whose 5-hour bucket is exhausted (remaining 0) or whose weekly remaining is at or below its `reserve_weekly` (default 0 for non-primary pools). These hard caps apply whenever the reset is in the future, however old the reading.
4. Score = weekly pace surplus = `(remaining_fraction − reserve_weekly) − time_to_reset / 7d`. The pace score is neutral (0) only when the bucket is missing or its reset is unknown; a stale reading with a future reset still scores, since remaining only falls until the reset (an upper bound).
5. Pick the highest score; ties go to list order. If nothing is eligible, the task waits (auto-continue's wait path) rather than failing: a blocked pool is free again at the latest of its blocking resets, and the wait ends at the earliest such time over pools (`earliest_reset`).

The choice is recorded on the run row (pool, host, model); resume reads it back.

## 5. Quota sources

- Claude: per window, the first source that has it: (1) the opt-in `LOOME_CLAUDE_USAGE_CMD` (OAuth-usage-shaped JSON); (2) an active CLI probe when the pool's `probe` is true (default): one tiny headless call (`LOOME_CLAUDE_BIN`, default `claude`; `probe_model`, default `haiku`; no tools, no MCP servers, no hooks or settings sources (`--settings '{"disableAllHooks": true}'`, empty `--setting-sources`), no session saved, stdin closed, throwaway cwd, 90 s timeout) whose `rate_limit_event.rate_limit_info.unifiedWindows` gives `five_hour` and `seven_day` `utilization` (a 0-1 fraction, clamped; the exact key wins over model-specific `seven_day_*` keys, which count only when it is missing) and `resetsAt`, falling back to the event's top-level `rateLimitType` / `resetsAt` when `unifiedWindows` is absent; only the opt-in usage command reports 0-100 percent; (3) the passive transcript scan. A failed probe is recorded as the pool's error unless the transcripts still have a reading. The probe costs a few Haiku tokens per refresh, and a refresh happens only when the snapshot is older than `stale_after_min`; it needs the keychain and network, so like `agy` it runs outside the macOS sandbox. Runs keep data fresh for free: after any run whose result carries `quota_windows` (`RunnerResult`, parsed from the same event; any host whose runner fills it, today Claude Code), `run start` and `run resume-due` merge them into that pool's snapshot buckets (source `run-event`, `read_at` = the clock at merge time and never older than the stored bucket's, atomic under the lock, `refreshed_at` unchanged). A `rejected` window gives remaining 0 and a quota stop. The Keychain is never read by loome.
- Codex: `rate_limits` in rollouts, from the newest `token_count` event whose `limit_id` is `codex` (or missing) and that has a usable window; `read_at` is that event's time. The window comes from `window_minutes` (300 = 5h, 10080 = weekly); the runner's quota-stop window does the same and falls back to the reset distance only when it is absent.
- Antigravity: `agy usage --json`, Gemini group only (the pool's `group`). `LOOME_AGY_BIN` overrides the binary. `agy` binds localhost and writes under `~/.gemini`, so **`quota refresh` must run outside the macOS sandbox**; inside it the read fails and the failure is recorded as the pool's error in the snapshot (never an empty success).

## 6. Auto-continue flow

```mermaid
flowchart LR
  R[run] -- quota stop --> W[waiting, resume_after]
  W -- tick, due + jitter --> A{admission}
  A -- ok --> X[resume same session]
  X -- quota again --> W
  X -- attempts over max --> M[manual]
```

Run statuses are the autopilot's (autopilot design sections 3 and 5): `running`, `waiting` (`wait_reason` `quota` or `human`), `ready` (the runner finished), `manual`. The attempt cap (`quota_attempts`), a quota stop with `auto_continue.enabled` false (`quota_auto_continue_off`), a runner failure, a timeout, no recorded session, and any exception after a row is claimed all end in `manual` with a structural `error_code` (`error_detail` repeats a structural code such as `exit_1`, never agent output; the bounded, redacted final message and host error are in `start_args.last_result`, and a configuration error such as `model_not_found` is the `error_code` itself); the autopilot raises the H6/HITL item for `manual` rows. A row is never left `running`. One quota resume per tick; `max_attempts` bounds repeats.

## 7. CLI

```
delivery.py quota refresh
delivery.py quota status [--refresh]
delivery.py quota pick --task-type T [--kind K] [--impl-host H]
delivery.py run start --task-type T|--kind K --cwd DIR --prompt-file F [--intake REF] [--pool P] [--impl-host H] [--tools A,B] [--write|--no-write] [--timeout S] [--out FILE] [--dry-run]
delivery.py run resume-due [--dry-run]
delivery.py run resume --run-id ID --nonce N --prompt-file F  (autopilot-claimed running row)
delivery.py run list [--status S]
```

- `quota refresh` reads every discovered reader and writes `<state-root>/scheduling/quota.json` atomically under the scheduling lock. Each reader gets the configured pools of its host, so renamed or added pools are read under their own ids. Unconfigured or `enabled: false` pools are skipped; an adapter that fails to import is skipped (like `core/runner/registry.py`) and a reader failure is recorded per pool in `errors`, never raised, and the other readers still run. It must run outside the macOS sandbox (section 5).
- `quota status`, `quota pick`, `run list` and `run resume-due --dry-run` only read: no migration, no lock file, no directory is created (the run table is opened read-only; a missing one is empty). `status --refresh` is the one writer. Status shows per pool the buckets, `reserve_weekly`, weekly pace surplus and a `stale` flag.
- `run start` selects a pool (or takes `--pool`), pins host and model (pool config may carry `model`; `--impl-host` feeds cross-host review), records a row in `workflow/runs.db` (`kind=background`, `start_args` = JSON of the pinned fields and the prompt file path, never the prompt text) and runs the host's runner. A quota stop sets `waiting`, `wait_reason=quota`, `resume_after` = the runner's reset time (else the earliest bucket reset) plus a random `jitter_min` minutes. With `balancing.enabled` false, `run start` and `resume-due` never refresh the snapshot (no probe, no `agy`); an existing one only supplies the fallback reset time. No eligible pool: the row waits for the earliest reset and nothing starts. Where the host lets us pre-assign the session id (Claude `--session-id`; the runner sets `assigns_session_id`), it is recorded on the row before launch, so a run that dies early can still resume. The agent runs in its own process group; a timeout kills the whole group. `--write`/`--no-write` says whether the run may edit files (default: yes for `implement` and `chore`, no otherwise); it is independent of `--tools`, so an empty `--tools` does not leave Codex read-only for an `implement` task (`RunnerRequest.write_access`).
- `run resume-due` claims at most one due row under the scheduling lock (conditional update, so concurrent calls claim once), then runs it outside the lock with the pinned host, model and `resume_session_id`; the pool is never re-selected (a row that never started selects now). Each claim adds an attempt; past `max_attempts` the row becomes `manual` (the autopilot raises the H6/HITL item). The session is the recorded one, else the pre-assigned `start_args.session_id`; with neither the row is `manual` (`no_session`). `auto_continue.enabled: false` makes it a no-op.
- `--dry-run` selects and reports; it starts no agent and writes nothing.
- Test seams: `LOOME_ADAPTERS_ROOT` redirects reader and runner discovery.

`run start` creates its row `queued` and claims a background slot (`slots.claim`, limit from the autopilot config) before `running`; with no free slot it stays `queued` and reports `queue_reason: no_slot` (the tick starts it later), and the no-eligible-pool path stays `waiting`/`quota` without a slot. `resume-due` claims through the same slot check; with no slot the row stays `waiting` and `attempts` is unchanged (`no_slot` in the result). `run start --run-id --nonce` and `run resume --nonce` adopt a row the tick already claimed: one conditional update (running, nonce matches, pid empty) lets exactly one launcher adopt it, and every final write of the run is guarded by the same nonce, so a replaced process cannot overwrite a newer state. `resume-due` and a plain `run start` generate their own nonce at claim. `run start` and `run resume-due` are admission-free building blocks: they check neither memory or disk admission nor the worktree `HEAD`. Only the autopilot's `autopilot tick` (not built), which owns admission and the worktree-`HEAD` check, calls them: `run resume-due`, then `run start` for ready intake items, launching `run start` detached so the tick does not block. This design adds no tick of its own. The run table is `core/workflow/run_store.py` schema v2 (autopilot design, section 5; `channel`, `conversation_id` and `actor_id` are nullable, scheduled rows use channel `scheduler`).

## 8. Contracts (S1)

- `RunnerRequest.resume_session_id` (default `None`): a runner's `build_argv` resumes that session and re-passes the original configuration. `ResumableRunner.build_resume_argv(session_id, prompt, request)` (named in the autopilot design) is the optional explicit form.
- `RunnerResult.status` (`done|failed|quota|waiting`, default `done`), `resume_after` (ISO-8601 UTC), `quota_window` (`5h|weekly`).
- `RunnerResult.quota_windows` (tuple of `{window, remaining_fraction, reset_at, status}`, default empty): windows the host reported during the run.
- `RunnerRequest.write_access` (default `None`: infer from `tools`): whether the run may edit files; Codex maps it to its sandbox.
- `QuotaBucket`, `QuotaReader` (`host`, `pools`, `read(env, pools)`), `discover_readers_with_errors` (readers plus per-adapter import errors), `discover_readers` and `discover_default_pools` in `core/runner/quota.py`.

## 9. Subtasks

| ID | Subtask | Depends on |
| --- | --- | --- |
| S1 | Contracts: runner port fields, quota types, reader discovery; this design and decision | none |
| S2 | Claude reader and resume (CLI probe, stream events, transcript `resetsAt`, opt-in command) | S1 |
| S3 | Codex reader and runner resume | S1 |
| S4 | Antigravity reader (`agy usage --json`) and runner resume | S1 |
| S5 | Selector, config merge, `quota` CLI | S1 (readers from S2–S4) |
| S6 | Run table v2, `quota` and `run` CLI, auto-continue (`run resume-due`), cross-host review through `quota pick` | S2–S5 |
