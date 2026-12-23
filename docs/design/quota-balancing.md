# Quota balancing across agent subscriptions

IN-3fbe9580 and IN-a8af777c. D-009f43df revises the fixed-host rule for quota stops. See also [autopilot-and-hitl-loop.md](autopilot-and-hitl-loop.md).

## 1. Two independent capabilities (balancing is off by default)

- **Auto-continue.** After a quota stop, retry at reset plus jitter in the same session when its pool remains enabled. This works even if balancing is disabled.
- **Scheduling.** With balancing enabled, choose among the enabled pools at startup. When automatic continuation is also on, a quota stop can hand off an unpinned task to another eligible pool before reset. See section 6 for checks and exclusions.

Balancing is off for new users. Set `delivery.scheduling.balancing.enabled` in the personal environment to opt in. To restrict execution to one tool, enable only its pool and include it in every relevant task type. An unavailable single pool cannot fail over to a disabled one.

## 2. Pools

A pool is the balancing unit: one subscription on one host. Defaults: `claude` (Claude Code, primary entry), `codex` (Codex), `agy-gemini` (Antigravity, only the first-party "Gemini Models" group, read with `agy usage --json`). Readers live in `adapters/<host>/quota/` and expose `READER` and `DEFAULT_POOLS` (`core/runner/quota.py`); core names no tool: each adapter supplies its own default pool entry (see section 3).

## 3. Config (`delivery.scheduling`)

Merged loome default < person (`user/environments/<env>.json`) < environment profile. The loome default is two parts: the tool-neutral `core/delivery-workflow/config/scheduling.default.json` (`balancing`, `kind_task_type`, `cross_host_review`, `auto_continue`, `stale_after_min`; empty `pools` and `task_types`; the optional `preflight` section of 4.1 has code defaults and is not in the file) and the pool entries each adapter's quota package exposes as `DEFAULT_POOLS`, merged by the loader. A pool entry carries `task_rank` (task type -> position, lower first) that the loader turns into the `task_types` default, so core names no host or pool. The effective default is the JSON below. `auto_continue` is the single owner of quota-wait jitter and the attempt cap (the autopilot's `resume.max_attempts` is for crash resume only).

```json
{"balancing": {"enabled": false},
 "pools": {"claude": {"host": "claude-code", "primary": true, "reserve_weekly": 0.05},
           "codex": {"host": "codex"},
           "agy-gemini": {"host": "antigravity", "group": "Gemini Models",
                          "model": "gemini-4-hydrogen-medium",
                          "task_models": {"implement": "gemini-4-hydrogen-medium",
                                          "repro": "gemini-4-hydrogen-medium",
                                          "chore": "gemini-4-hydrogen-medium",
                                          "research": "gemini-4-hydrogen-low",
                                          "review": "gemini-4-neon-high"}}},
 "task_types": {"implement": ["claude", "codex", "agy-gemini"], "repro": ["claude", "codex", "agy-gemini"],
                "review": ["codex", "agy-gemini", "claude"], "research": ["agy-gemini", "codex", "claude"],
                "chore": ["codex", "agy-gemini", "claude"]},
 "kind_task_type": {"bug": "implement", "feature": "implement", "improvement": "implement", "chore": "chore"},
 "cross_host_review": false,
 "auto_continue": {"enabled": true, "jitter_min": [1, 5], "max_attempts": 3},
 "stale_after_min": 30}
```

`balancing.enabled` (default `false`) gates the selector (section 4). A pool entry may also carry `model` (default model for that pool), `task_models` (per-`task_type` model overrides, falling back to `model`), `probe` (default `true`) and `probe_model` (default `haiku`), which the Claude reader uses (section 5). `task_types` lists eligible pools per task type, in preference order. The task type is structural: `--task-type`, or `kind_task_type[intake kind]`, or the workflow stage. No keyword classification.

## 4. Selector

Input: task type, optional implementer host (for review), current buckets.

With `balancing.enabled` false, steps 2-5 are skipped: `select_pool`, `quota pick` and `run start` return the pool marked `primary: true` among the candidates (else the first candidate), reason `balancing disabled`; cross-host review (step 1) still applies. Pools at a hard cap are listed under `capped` but not switched away from; a quota stop is handled by auto-continue as usual. `quota status` is unaffected. The rest of this section describes the enabled selector.

1. Candidates = `task_types[type]`. With `cross_host_review` (off by default, like balancing, so a new user's reviews stay on their primary subscription) and a review task, drop the implementer's host unless it is the only candidate left.
2. Normalise buckets: a bucket whose `reset_at` is at or before now counts as remaining 1.0 (refreshed; a fresh window, so its time to reset is a full week).
3. Drop a pool whose 5-hour bucket is exhausted (remaining 0) or whose weekly remaining is at or below its `reserve_weekly` (default 0 for non-primary pools). These hard caps apply whenever the reset is in the future, however old the reading.
4. Score = weekly pace surplus = `(remaining_fraction − reserve_weekly) − time_to_reset / 7d`. The pace score is neutral (0) only when the bucket is missing or its reset is unknown; a stale reading with a future reset still scores, since remaining only falls until the reset (an upper bound).
5. Skip pools with probe errors and prefer known quota to unknown quota, even when a known pool has a negative pace score. Within each group pick the highest score, breaking ties in list order. When nothing is eligible, wait until the earliest time a pool clears all its blocking resets (`earliest_reset`).

With balancing enabled and no explicit `--pool`, an initial service rejection (structural quota, billing or availability code) or unavailable runner can try the next eligible pool once per candidate. The launcher keeps the row, nonce, slot and prompt, clears the old session and records the failed pools under `start_args.startup_failures`. A text, tool calls, charged usage, a denial or a result file rules out replaying the initial prompt; so does a returned session id, except for the structural environment rejections of 4.1, where nothing ran and the replay is a fresh launch. Timeouts and unrelated errors follow the normal failure path.

The choice is recorded on the run row (pool, host, model); resume reads it back.

### 4.1 Environment preflight (IT-66326755)

An unusable model, login, billing state or network must not start a run, use up its attempts, or open one question per run. Before a pool launches a run (first launch, deferred first launch, and a quota resume or handoff of an existing session; not a resume with an owner's answer, whose prompt must reach the run), the launcher asks the host's runner for a cheap, read-only check: an optional `preflight(request)` returning `core.runner.port.Preflight(ok, kind, cause)`. A host without the method behaves as before; a check that raises or cannot read its answer passes. `kind` is `config` (waiting cannot fix it) or `transient`; `cause` is a structural code, never account data.

- **Failure.** The pool is recorded in `scheduling/env-health/health.json` (`env_health.py`, scope `pool:<name>`, with the model it was found for, so a changed model is tried at once) with a bounded doubling back-off (`preflight.backoff_min`, default `[5, 60]` minutes); a failure that arrives while the back-off still runs is not counted again. A resumed session keeps its old model (it is never switched silently); the row itself counts consecutive coded rejections of its own runs (`env_rejected`, reset by a launch that worked) and goes `manual` with the host's error message after `auto_continue.max_attempts` of them. The cap is deliberately small, so a row can reach `manual` before the pool's owner item opens (`preflight.owner_after_min` counts from the first to the latest failure of the pool). Every other new path to `manual` hands the host's message on too. A health-store error never fails a launch or hides a run's result. Without `--pool` and with balancing on, the next eligible pool is tried; a pinned run only ever uses its own pool. When every attempted pool failed for environment reasons, including when the fallback was unsuitable for the request, the row goes `waiting` with `wait_reason` `environment`, `error_detail` = the cause and `resume_after` = the earliest back-off end plus jitter; with `auto_continue` off nobody would resume it, so it goes `manual` instead. A first launch drops its host and pool, so the resume is a fresh launch and charges no attempt; a resumed session keeps its session and gets its attempt back. The row holds no slot. `resume-due` takes `environment` waits like `quota` waits. One function (`_environment_failure`) classifies the outcome for first launches and resumes alike; only a resume that carries an owner's answer or message is exempt (a crash resume that carries inbox messages is neither held by the tick nor checked, so a rejection cannot lose them; a launch rejected without work leaves the message files in the inbox); a crash resume (`run resume --reason crash`) is checked like any other, and a rejected one waits and gives its crash attempt back.
- **Remembered rejections.** A launch or resume that a host turns down before any work (a failed result with no tool call, denial, cost, token count or message of its own) is recorded the same way (`source` `run`) when it carries a structural code (`model_not_found`, billing and service codes). A run only shows that one launch failed, so every such finding is `transient`; the same Codex model may be accepted again minutes later. A failure with no code that reports a cost of exactly zero proves nothing about the pool: it is kept on its row (`env_uncoded`), retried with a short back-off, and the row goes `manual` after `auto_continue.max_attempts` of them. A run that did work keeps its handling (`manual`); its prompt is never replayed unless the rejection was structural. `preflight.enabled: false` turns all of this off and gives the old behaviour.
- **Owner items.** The tick raises at most one H6 item per scope and cause (`autopilot._environment_items`): at once for `config` (a host's own status command said so), for `transient` only after it has lasted `preflight.owner_after_min` (default 60, counted from the first to the latest failure). With `preflight.enabled: false`, or when the scheduling config is unknown, only the `pool:` records are suppressed; fetch failures still reach the owner. The open item (its origin names scope and cause) is the only state: a tick that died after opening it adopts it; an item whose record is gone, changed cause or whose pool is no longer configured is closed. A passing check, or any successful first launch or resume, clears the record. An item the owner closed is not reopened for the same failure.
- **Repository fetch.** The base is the branch the local `origin/HEAD` names, else the remote's default (`git ls-remote --symref`), else `main`, else `master` (a local `origin/HEAD` branch the remote no longer has gives way to the remote's default, told by `ls-remote` answering without it, never by message text); only that branch is fetched, alone, and both network calls share 120 seconds (`--no-tags --no-recurse-submodules`, one refspec), so tags or other configured refspecs cannot fail it. A failing read or fetch is a `transient` failure of scope `fetch:<repo>` (`fetch_failed`), never a start on the stale remote ref: the item or repro attempt is skipped (a repro attempt is given back, the other repositories' repro work continues, and the tick output lists `{"item", "reason": "fetch_failed"}`), not counted as a preparation failure, and the repository is not fetched again before its back-off ends.
- **Config** (`delivery.scheduling.preflight`, all optional): `enabled` (default true), `backoff_min` (`[first, longest]`), `owner_after_min`.
- **What each host can tell** (read-only; no model quota is spent; a passing check is cached for 3 minutes): Claude Code reads the boolean `loggedIn` of `claude auth status --json`; Codex reads the exit code of `codex login status` (10 s timeout); Antigravity has no check. The model (the Codex catalog lists models an account rejects), the billing state and the network cannot be detected without a real call, so they are learned from the first structural rejection and remembered with the expiry above.

## 5. Quota sources

- Claude: per window, the first source that has it: (1) the opt-in `LOOME_CLAUDE_USAGE_CMD` (OAuth-usage-shaped JSON); (2) an active CLI probe when the pool's `probe` is true (default): one tiny headless call (`LOOME_CLAUDE_BIN`, default `claude`; `probe_model`, default `haiku`; no tools, no MCP servers, no hooks or settings sources (`--settings '{"disableAllHooks": true}'`, empty `--setting-sources`), no session saved, stdin closed, throwaway cwd, 90 s timeout) whose `rate_limit_event.rate_limit_info.unifiedWindows` gives `five_hour` and `seven_day` `utilization` (a 0-1 fraction, clamped; the exact key wins over model-specific `seven_day_*` keys, which count only when it is missing) and `resetsAt`, falling back to the event's top-level `rateLimitType` / `resetsAt` when `unifiedWindows` is absent; only the opt-in usage command reports 0-100 percent; (3) the passive transcript scan. A failed probe is recorded as the pool's error unless the transcripts still have a reading. The probe costs a few Haiku tokens per refresh, and a refresh happens only when the snapshot is older than `stale_after_min`; it needs the keychain and network, so like `agy` it runs outside the macOS sandbox. Runs keep data fresh for free: after any run whose result carries `quota_windows` (`RunnerResult`, parsed from the same event; any host whose runner fills it, today Claude Code), `run start` and `run resume-due` merge them into that pool's snapshot buckets (source `run-event`, `read_at` = the clock at merge time and never older than the stored bucket's, atomic under the lock, `refreshed_at` unchanged). A `rejected` window gives remaining 0 and a quota stop. The Keychain is never read by loome.
- Codex: `rate_limits` in rollouts, from the newest `token_count` event whose `limit_id` is `codex` (or missing) and that has a usable window; `read_at` is that event's time. The window comes from `window_minutes` (300 = 5h, 10080 = weekly); the runner's quota-stop window does the same and falls back to the reset distance only when it is absent.
- Antigravity: `agy usage --json`, Gemini group only (the pool's `group`). `LOOME_AGY_BIN` overrides the binary. `agy` binds localhost and writes under `~/.gemini`, so **`quota refresh` must run outside the macOS sandbox**; inside it the read fails and the failure is recorded as the pool's error in the snapshot (never an empty success).

## 6. Auto-continue flow

```mermaid
flowchart LR
  R[run] -- quota stop --> W[waiting, resume_after]
  W -- tick, eligible alternative or reset + jitter --> A{admission}
  A -- alternative before reset --> Y[handoff in same worktree]
  A -- reset --> X[resume original session]
  Y -- quota again --> W
  X -- quota again --> W
  X -- attempts over max --> M[manual]
```

Run statuses are the autopilot's (autopilot design sections 3 and 5): `running`, `waiting` (`wait_reason` `quota`, `environment` or `human`), `ready` (the runner finished), `manual`. The attempt cap (`quota_attempts`), a quota stop with `auto_continue.enabled` false (`quota_auto_continue_off`), a runner failure, a timeout, a same-pool resume without a session, and any exception after a row is claimed all end in `manual` with a structural `error_code` (`error_detail` repeats a structural code such as `exit_1`, never agent output; the bounded, redacted final message and host error are in `start_args.last_result`, and a configuration error such as `model_not_found` is the `error_code` itself); the autopilot raises the H6/HITL item for `manual` rows. A row is never left `running`. One quota resume per tick; `max_attempts` bounds repeats.

When balancing and automatic continuation are enabled, an unpinned quota stop can resume before reset on another pool from the same task type. The tick excludes the current pool, startup failures and prior handoffs. A switch starts a fresh session in the same worktree under the existing slot, attempt cap and run identity. Its brief includes the original prompt, follow-ups by file reference and the previous runner's bounded, redacted progress as untrusted data. The receiving agent checks the worktree and existing records before acting and stops on unverifiable side effects. This transfers task context, not a host transcript.

Permission gates, a pending result file or a changed worktree stop automatic handoff. An unavailable alternative keeps the original waiting deadline and attempt budget. Explicit pins and rows predating pin tracking stay with their original pool. A disabled pool cannot be resumed automatically.

## 7. CLI

```
delivery.py quota refresh
delivery.py quota status [--refresh]
delivery.py quota pick --task-type T [--kind K] [--impl-host H]
delivery.py run start --task-type T|--kind K --cwd DIR --prompt-file F [--work-item REF] [--pool P] [--impl-host H] [--tools A,B] [--write|--no-write] [--timeout S] [--out FILE | --scheduled] [--dry-run]
delivery.py run resume-due [--dry-run]
delivery.py run resume --run-id ID --nonce N --prompt-file F  (autopilot-claimed running row)
delivery.py run list [--status S]
```

- `quota refresh` reads every discovered reader and writes `<state-root>/scheduling/quota.json` atomically under the scheduling lock. Each reader gets the configured pools of its host, so renamed or added pools are read under their own ids. Unconfigured or `enabled: false` pools are skipped; an adapter that fails to import is skipped (like `core/runner/registry.py`) and a reader failure is recorded per pool in `errors`, never raised, and the other readers still run. It must run outside the macOS sandbox (section 5).
- `quota status`, `quota pick`, `run list` and `run resume-due --dry-run` only read: no migration, no lock file, no directory is created (the run table is opened read-only; a missing one is empty). `status --refresh` is the one writer. Status shows per pool the buckets, `reserve_weekly`, weekly pace surplus and a `stale` flag.
- `run start` selects a pool (or takes `--pool`), pins host and model (pool config may carry `model`; `--impl-host` feeds cross-host review), records a row in `workflow/runs.db` (`kind=background` by default or `kind=scheduled` for `--scheduled`, `start_args` = JSON of the pinned fields and the prompt file path, never the prompt text) and runs the host's runner. A quota stop sets `waiting`, `wait_reason=quota`, `resume_after` = the runner's reset time (else the earliest bucket reset) plus a random `jitter_min` minutes. With `balancing.enabled` false, `run start` and `resume-due` never refresh the snapshot (no probe, no `agy`); an existing one only supplies the fallback reset time. With no eligible pool, a row waits for the earliest reset. If the reset time is unknown, the scheduler uses `stale_after_min` plus jitter. Where the host lets us pre-assign the session id (Claude `--session-id`; the runner sets `assigns_session_id`), it is recorded on the row before launch, so a run that dies early can still resume. The agent runs in its own process group; a timeout kills the whole group. `--write`/`--no-write` says whether the run may edit files (default: yes for `implement` and `chore`, no otherwise); it is independent of `--tools`, so an empty `--tools` does not leave Codex read-only for an `implement` task (`RunnerRequest.write_access`).
- `run resume-due` claims at most one due row under the scheduling lock (conditional update, so concurrent calls claim once), then runs it outside the lock according to section 6. A row that never started selects now. Every actual resume consumes an attempt, and past `max_attempts` the row becomes `manual` (the autopilot raises the H6/HITL item). A same-pool resume needs the recorded session or a pre-assigned `start_args.session_id`. If both are missing, that resume becomes `manual` (`no_session`). An eligible handoff opens a fresh session. `auto_continue.enabled: false` makes it a no-op.
- `--dry-run` selects and reports; it starts no agent and writes nothing.
- Test seams: `LOOME_ADAPTERS_ROOT` redirects reader and runner discovery.

`run start` creates its row `queued` and claims a slot (`slots.background` or the separate `slots.scheduled`, each limited by the autopilot config) before `running`; with no free slot it stays `queued` and reports `queue_reason: no_slot` (the tick starts it later), and the no-eligible-pool path stays `waiting`/`quota` without a slot. `resume-due` claims through the same slot check; with no slot the row stays `waiting` and `attempts` is unchanged (`no_slot` in the result). `run start --run-id --nonce` and `run resume --nonce` adopt a row the tick already claimed: one conditional update (running, nonce matches, pid empty) lets exactly one launcher adopt it, and every final write of the run is guarded by the same nonce, so a replaced process cannot overwrite a newer state. `resume-due` and a plain `run start` generate their own nonce at claim.

The autopilot tick owns memory and disk admission. Both tick and CLI launches check the target directory and branch again before starting a queued job, recovering a quota wait or changing pools. A direct standalone first launch can run on a detached commit if the directory and commit are unchanged. That exception never applies to a retry, handoff, queued launch or `--scheduled` job. Scheduled agents require a Git working directory on a branch and store a bounded, redacted report visible through `run list`. See the [timer examples](../../core/delivery-workflow/README.md) for the distinction between agent jobs and fixed local checks. No additional tick is installed.

The run table is `core/workflow/run_store.py` schema v2 (autopilot design, section 5; `channel`, `conversation_id` and `actor_id` are nullable, scheduled rows use channel `scheduler`).

## 8. Contracts (S1)

- `RunnerRequest.resume_session_id` (default `None`): a runner's `build_argv` resumes that session and re-passes the original configuration. `ResumableRunner.build_resume_argv(session_id, prompt, request)` (named in the autopilot design) is the optional explicit form.
- `RunnerResult.status` (`done|failed|quota|waiting`, default `done`), `resume_after` (ISO-8601 UTC), `quota_window` (`5h|weekly`).
- `RunnerResult.quota_windows` (tuple of `{window, remaining_fraction, reset_at, status}`, default empty): windows the host reported during the run.
- `RunnerRequest.write_access` (default `None` infers from `tools`) determines whether the run may edit files. Codex maps it to its sandbox. Antigravity receives `--sandbox` and session-only terminal restrictions on development runs. It rejects read-only and explicit tool-list requests before spawning because its terminal sandbox cannot enforce those restrictions. A scheduled or background request with an explicit tool list requires a runner that enforces the list. File sandboxing alone cannot provide that restriction. An unpinned launch can try an eligible alternative. A rejected handoff preserves the original session.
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
