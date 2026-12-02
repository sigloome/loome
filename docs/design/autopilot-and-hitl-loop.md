# Autopilot and the HITL loop: run accepted work unattended within machine limits

**Status: decided in principle (decisions.md, "2026-12-02 (autopilot scheduler and HITL loop: phase-1 boundaries)"); not built; open questions in §11.** Drafted 2026-12-02.

**Builds on.** [automatic-feedback-chain.md](automatic-feedback-chain.md) (triggers print commands; state in the store and CLI; hooks only accelerate); [sedimentation-and-handoff-layer.md](sedimentation-and-handoff-layer.md) and decisions.md "2026-12-01 (intake callbacks, HITL routing, …)" (six `HITLType`s, `core/handoff/routing.py`, the callbacks outbox, handoff G1–G4); "2026-12-01 (multi-device intake sync …)"; [principles.md](../principles.md). Evidence (memory history, a watchdog panic, prior art, host matrix) is in the project research that started this work.

## 1. Summary

Nothing starts accepted work today: `intake next` is never called, and computed HITL routes are never sent. The autopilot adds three things:

1. **Start** ready intake items when the machine has room, in their own worktree, headless, up to "branch ready, not pushed".
2. **Continue** runs that stopped: crashed or rebooted, waiting for a quota reset, or waiting for a person who answered or whose deadline passed.
3. **Ask** through a separate **HITL loop**: each point that needs a person becomes one HITL item (id, deadline, default), sent through outlets and answered by id back to its origin.

Four components (§4): admission, run table, tick, HITL items. No daemon, no token budget, no time-of-day rules; nothing is killed.

## 2. Conflicts with the current architecture

| # | Conflict | Resolution |
| --- | --- | --- |
| C1 | principles.md ("a rejected permission prompt is not a request to stop") and "2026-12-01 (default-continue autonomy …)" (HITL-6) would let an unattended run route around a denied push or send. | **Revised for unattended runs only:** a host permission request we do not need is denied, that branch stops, an item is written, no route-around. Phase 1 edits principles.md and `core/rules/asking-the-user.md`. Interpretation of the owner's "可以跳过" pending owner confirmation (§11). |
| C2 | Handoff G3 requires `--confirm` for every external send. | Owner-only notices skip G3 (decided 2026-12-02); G1, G2 and G4 still apply. |
| C3 | Routing has quiet hours and a cooldown. | Quiet hours are not used (decided); cooldown stays as the batching window. |
| C4 | The bot starts one headless run per message with no global cap. | Bot chat runs pass the same admission and slot count (§8). |
| C5 | Two lease implementations in different directories. | Merge into loome (§7). |
| C6 | `run_store.py` lacks worktree, process identity and waiting fields; its `channel`, `conversation_id`, `actor_id` are NOT NULL; it has no migration. | Versioned migration (§5). |
| C7 | Desktop apps cannot be driven from outside. | CLI hosts only; desktop sessions are handed over (§9). |
| C8 | The feedback chain's reconcile trigger is an agent cronjob. | The tick is a separate, zero-token command, not the reconcile trigger; that decision stands (§4). |
| C9 | `intake start` creates a shared iteration record and pushes it live. | An explicit T2 exception, like `personal-main sync` (§6). |

## 3. The two loops

```mermaid
flowchart TB
  subgraph WF[Workflow loop]
    IN[(intake)] -- accepted --> Q[Ready queue<br/>by priority]
    Q --> ADM{Admission}
    ADM -- admit --> RUN[Run<br/>own worktree, headless]
    ADM -- pause --> Q
    RUN --> REV[Independent review] --> READY[Branch ready<br/>not pushed]
    READY -. person accepts .-> DONE[Merge / release]
  end
  subgraph HL[HITL loop]
    ASK[(HITL item<br/>id, deadline, default, origin)] --> OUT[Outlets<br/>blocking now, others batched]
    OUT --> ANS[hitl answer id]
  end
  CHAT[Chat message] --> CR[Chat run] -- real work --> IN
  IN -. H1 .-> ASK
  Q -. H2 .-> ASK
  RUN -. H3 / H6 .-> ASK
  READY -. H4 .-> ASK
  DONE -. H5 .-> ASK
  CR -. confirmation .-> ASK
  ANS -- resume origin --> RUN
  ANS -- record decision --> IN
  TICK[[tick]] -. start / resume / defaults .-> ADM
```

Run status (one column, §5): `queued` → `running` → `waiting` (human or quota; slot released) → `queued` again, or `interrupted` → `queued` (under the attempt cap), ending in `ready` (branch ready) or `manual` (a person took over or the state is unknown; never auto-resumed). Every return to `queued` passes admission again.

| ID | Node | Asks | `HITLType` | Default at deadline |
| --- | --- | --- | --- | --- |
| H1 | intake triage | accept / defer / decline / duplicate | `triage_decision` | none; stays `new` |
| H2 | pre-run plan | actions above the ceiling | `permission_admin` | skip those actions, run the rest |
| H3 | during a run | choice, denial, hard gate | `clarification` / `permission_admin` / `outbound_confirm` | reversible: the recommendation; hard gate: "do not" |
| H4 | branch ready | acceptance | `acceptance_release` | keep waiting |
| H5 | merge / release | push, merge, deploy | `acceptance_release` | keep waiting |
| H6 | resume | interrupted run cannot be resumed safely | `permission_admin` | keep waiting (`manual`) |

## 4. Components and CLI

| Component | Responsibility | Extends |
| --- | --- | --- |
| Admission | may a new run start now (§6) | `leases.py` locking |
| Run table | one row per run, chat and background, in one DB | `core/workflow/run_store.py` |
| Tick | claim and start ready items; detect interrupted runs; resume due runs; apply deadline defaults | `intake next`, the runner port |
| HITL items | store items; list "waiting on me"; dispatch answers by id | `core/handoff/routing.py`, outlet senders |

Phase-1 CLI: `delivery.py autopilot tick`, `delivery.py autopilot status` (admission state and reasons, slots, runs by status), `delivery.py hitl list`, `delivery.py hitl answer <id> <choice> [--text …]`.

**Config.** One machine-level file, `<state-root>/config/autopilot.json` (one loome per machine, decided), read by the tick and the bot: `enabled`, `slots`, admission thresholds, `resume.max_attempts` (3), model rules (item kind or repo → model), `ceiling` (`T1`), `gates.<name>.auto_pass` (default `false`), outlet order.

**Trigger.** Not a timer by necessity (decided). Writers (intake writes, run ends, host stop hooks, `hitl answer`) drop a file into `<state-root>/autopilot/wake/`; anyone may run `autopilot tick`. For unattended use loome prints an optional launchd job for the owner to install (§9); it sets nothing up itself.

**Tick.** Holds an exclusive `flock` on `<state-root>/autopilot/tick.lock` for its whole run, so ticks never overlap. It first consumes wake files (rename then remove), then works. A run is claimed by a conditional update of its row (`UPDATE … SET status='running' WHERE run_id=? AND status='queued'`), not by `intake start`, which is idempotent for linked items.

## 5. Runs and resume

**DB.** Bot chat runs and background runs share `<state-root>/workflow/runs.db`, so slot counts and status are not split. Migration v1 → v2 (`PRAGMA user_version`): rebuild `runs` with `channel`, `conversation_id`, `actor_id` nullable; add `kind` (`chat`, `background`), `intake_ref`, `worktree`, `branch`, `pid`, `pid_started_at`, `boot_time`, `wait_reason`, `resume_after`, `attempts`, `start_args`. Reuse `status` for the run status of §3.

**Start.** Fix the session id before launch, so a run that dies at once can be resumed; record the row, then start the host process in its own session (Python `start_new_session=True`, i.e. `os.setsid`; macOS has no `setsid` command).

**Liveness.** A run is alive when its `pid` (the host agent process) exists with the recorded `pid_started_at`, and `boot_time` is unchanged. A changed boot time marks all `running` rows `interrupted`. Nothing else takes over a run: an expired heartbeat only warns, since sleep stops renewals.

**Resume.** `interrupted` or due `waiting` → admission → resume the same session in the same worktree, re-passing the start arguments, with a fixed preamble: read `git status`, continue from the failed step. If the worktree's `HEAD` left the run's branch, or the run's state cannot be read, the run becomes `manual` with an H6 item. Phase 1 has no side-effect ledger: the ceiling is T1, so a run's only effects are in its worktree and `git status` is the record; outbound effects later reuse the handoff G4 receipts and the callbacks outbox. A session a person has opened is `manual` and never auto-resumed; detecting that automatically (`probe`) is phase 2.

**Quota.** On a rate-limit stop the runner reports the reset time; the run waits until then plus 1–5 minutes of jitter; one quota resume per tick.

## 6. Admission and gates

**Admission** pauses new starts while any signal holds; a running run is never stopped.

| Signal | Default |
| --- | --- |
| Free disk on the state root's volume | < max(10% of the volume, 30 GiB) |
| Compressed memory | ≥ 40% of RAM |
| Swap growth | ≥ 1 GiB over 15 minutes |
| Memory pressure level | critical |

The disk signal goes beyond the owner's words ("memory pressure"); it is added because the investigated panic followed a full disk that blocked swap growth. Defaults are config; `autopilot status` names every pause reason. Admission reads system state, which fails inside agent sandboxes, so it runs in the tick and the bot router, never inside an agent session.

**Slots** are counters under an `flock` (check, then take), never the lease waiting queue; a slot is released when its run leaves `running`. Defaults: background 1, chat 2.

**Gates** (decided): (a) host permission requests: unattended runs deny what is not allowed; a denial of something we do not need stops that branch and writes an item (C1); (b) harness gates (H1–H6 and the hard gates): each has `gates.<name>.auto_pass`, allowed only up to the ceiling.

**Tiers.** T0 read-only; T1 reversible local (worktree edits, builds, tests, local commits, `trash` after a verified copy); T2 reversible shared (namespaced branch push, draft MR); T3 outbound send; T4 irreversible data; T5 production or shared environments; T6 credentials; T7 money. Default ceiling T1. Explicit T2 exceptions allowed unattended and logged on their own line: `personal-main sync`; `intake start` (creates and pushes the shared iteration record). Tier judging (strictest wins, no keyword lists): item fields → a pre-run plan of structured actions mapped deterministically (above-ceiling actions become one H2 item) → the run-time permission profile → a post-run diff check. The sandbox is the primary boundary; allowlists cover only non-sandboxed tools; route-around tools are denied.

## 7. Lease merge

The loome and project-local copies are near-identical; they differ in output format, `held`, and the busy exit code (project copy: 2, which its launch config checks; loome: 1, with 2 meaning usage).

1. loome's `lease` returns `EXIT_CONFLICT` (3) for busy, matching `intake start`; callers check 3.
2. `delivery.py lease migrate --from <dir>` copies live leases and queues once; it refuses while a lease is held unless `--confirmed-by-user`.
3. Migrate the project's slot tool from importing the old module (`Store`, `held_by_other`) to loome's module or CLI, with its tests, and the launch config to exit code 3.
4. Only then replace the old copy with a stub that prints the replacement and exits non-zero; doctor reports remaining copies or callers.

## 8. HITL items

**Storage options.**

| Option | Fits "own loop" | Sync / privacy | Query for "waiting on me" | Cost |
| --- | --- | --- | --- | --- |
| New store kind `hitl` | yes | follows store sync rules; needs private handling | store queries | new kind, schema, merge rules |
| `note` with a subtype | weak: notes are free text | as notes | needs subtype filters | overloads `note` |
| Private machine-local JSONL, `<state-root>/hitl/items.jsonl` (precedent: callbacks outbox, observations queue) | yes | private, never synced, mode 0600 | read and fold the file | none new in the store |

**Chosen: private machine-local JSONL** — thinnest, matches one loome per machine, and HITL items are working state, not shared project records. An answer that decides something is recorded as a `decision` in the store. Items are `open` or `closed` (with a reason); fields: `id`, `hitl_type`, `title`, `body` (G1-redacted), `choices`, `recommended`, `default`, `deadline`, `urgency`, `origin`, `gate`.

**Delivery.** `routing.resolve_hitl_route` picks role and surface; blocking items go out at once, the rest are batched when a run ends or the cooldown closes.

**Answering.** Every outlet calls `hitl answer`, which closes the item and dispatches by origin:
- **Deferred tool call:** the run stopped on a deferred permission (one tool call per turn); resume, and the run's hook returns allow or deny (with any edited input) for that call.
- **Plain question:** resume the session with the answer as the prompt.
- **Chat thread:** the reply goes through the bot's existing send queue (§9), it skips G3 only when the thread's only recipient is the owner; a reply into another person's or a group's thread still needs G3 (§11).

At the deadline the tick applies `default`; hard-gate items default to "do not".

**Bot.** Each message is a chat run in the shared DB, not an intake item. The bot router asks admission before starting; on pause it queues the run and the tick starts it later; the bot process has exited by then, so the reply goes through the send queue. Interrupted chat runs resume from the failed step.

## 9. Host and outlet notes

| Host | Phase 1 | Notes |
| --- | --- | --- |
| Claude Code CLI | scheduled | `claude -p --session-id`, `--resume`; the runner already passes `--restricted` and `--permission-mode dontAsk` (which overrides a user default of bypass); `--restricted` must be tested with `git commit` in a linked worktree; `permission_denials` in stream-json; PreToolUse `defer`; `StopFailure` has a rate-limit matcher; reset time location in transcripts unverified |
| Codex CLI | not scheduled | no fixed session id, no `defer`, no needs-input hook; `rate_limits.resets_at` in rollouts |
| Antigravity CLI | not scheduled | few hooks; headless resume unverified |
| Desktop apps | hand-off only | not scriptable; items carry `claude --desktop --resume <id>`; the `claude://code/needs-input` link is unverified |

Runner port, phase 1: `build_resume_argv(session_id, prompt, request)`; `RunnerResult.status` (`done`, `waiting`, `quota`, `failed`), `denials`, `resume_after`. Phase 2: `probe(session_id)`, `quota()`.

Outlets, phase 1: local (`hitl list`), DingTalk direct message to the owner through the adapter sender and the bot's send queue, desktop notification.

macOS reading: `vm_stat` page size from its header (16384 on Apple silicon); `kern.memorystatus_vm_pressure_level` values 1 normal, 2 warning, 4 critical; `vm.swapusage`; `statvfs`.

launchd job (printed): `QueueDirectories` on the wake dir; `StartInterval` 300 (fires missed during sleep or while running are dropped, so coverage is at most the interval); `ThrottleInterval`; `AbandonProcessGroup` true so started runs outlive the tick (to be tested); absolute host binary path and explicit `USER`/`HOME`.

## 10. Tests and rollout

Tests in `dev/tests/` with a fake `HOME`: admission with stubbed readings; liveness (pid reuse, boot change); resume caps and `manual`; quota wait; two concurrent ticks claim a run once; run_store v1 DB migrates to v2 with rows kept; `hitl answer` for deferred tool, plain question and chat thread; deadline defaults (hard gate → "do not"); tier mapping of plan actions; lease busy exit code 3, `lease migrate`, slot tool on loome; `autopilot status` writes nothing.

**Phase 1:** run_store migration; admission and slots; tick (claim, start, interrupted detection, crash/quota/answer resume, deadline defaults); 1 background slot for T0/T1 items; HITL JSONL with `hitl list|answer`; three outlets; bot router admission; lease merge; principles.md and asking-the-user.md edits (C1).

**Phase 2+:** `probe`/`quota`; pre-run plan check (shadow first); Codex and Antigravity runners; more slots; side-effect receipts for T2+ via handoff G4.

**Not doing:** killing or stopping processes under pressure (would revise the 2026-12-02 decision); token budgets; time-of-day rules.

## 11. Open questions

1. **"可以跳过".** Read as "deny, stop that branch, write an item, no route-around" for host permission requests we do not need. Needs the owner's confirmation before the principles.md edit.
2. **Owner notices and G3.** Decided: owner-only notices skip G3; G1, G2 and G4 still apply (decisions.md, "2026-12-02 (owner-only notices skip the G3 confirmation)").

**Unverified** (host details in §9): headless exit code and events on a rate limit; reset time in transcripts; started runs outliving the launchd job; desktop notifications from launchd; `git commit` under `--restricted` in a linked worktree; the needs-input link.
