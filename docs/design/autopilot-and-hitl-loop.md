# Autopilot and the HITL loop: run accepted work unattended within machine limits

**Status: decided in principle (decisions.md, "2026-12-02 (autopilot scheduler and HITL loop: phase-1 boundaries)"); the foundation and the tick are built, outlets and the bot are not; open questions in §11.** Drafted 2026-12-02.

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
| C0 | "2026-12-02 (harness core is a skeleton; capabilities are plugins …)" and review dimension HA: core holds only extension points, contracts and the store; capabilities enter through existing extension points; shared code does not branch on host, channel or outlet names; the bot runs on loome's pipeline. | §4.1 splits each piece into skeleton (core) and capability (an adapter, selected by config, loaded by path like `core/handoff`'s sender). No new registration mechanism. The bot only calls loome's admission and `hitl` (§8). |
| C1 | principles.md ("a rejected permission prompt is not a request to stop") and "2026-12-01 (default-continue autonomy …)" (HITL-6) would let a run route around a denied push or send. | **Revised** (decided, EQ / SKIP / GATE, §6): the rule holds for EQ and SKIP only; GATE stops that branch with no route-around, attended or not. Phase 1 edits principles.md and `core/rules/asking-the-user.md`. |
| C2 | Handoff G3 requires `--confirm` for every external send. | Owner-only notices skip G3 (decided 2026-12-02); G1, G2 and G4 still apply. |
| C3 | Routing has quiet hours and a cooldown. | Quiet hours are not used (decided); non-blocking items use a queue flushed together (decided), not a time window. |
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
    READY -. loome repo: self-apply .-> DONE
  READY -. review gate auto: accepted by loome, not merged .-> DONE
  end
  subgraph HL[HITL loop]
    ASK[(HITL item<br/>id, deadline, default, origin)] --> OUT[Outlets<br/>blocking now, others queued]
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
| H4 | branch ready | acceptance, where the review gate is `required` or loome's own acceptance was not clean (a loome branch: only when self-apply fails, its safety guard trips or its independent review is not clean) | `acceptance_release` | keep waiting |
| H5 | merge / release | push, merge, deploy | `acceptance_release` | keep waiting |
| H6 | resume | interrupted run cannot be resumed safely | `permission_admin` | `answer and continue` (recommended) when the run asks something and can be resumed (offered, not recommended, when only its last message is known); `save and remove` (else recommended) or `keep folder` for an item run (`manual`); a repro run keeps `keep waiting` |

## 4. Components and CLI

| Component | Responsibility | Extends |
| --- | --- | --- |
| Admission | may a new run start now (§6) | `core/workflow/` slot counter |
| Run table | one row per run, chat and background, in one DB | `core/workflow/run_store.py` |
| Tick | claim and start ready items; detect interrupted runs; resume due runs; apply deadline defaults | `intake next`, the runner port |
| HITL items | store items; list "waiting on me"; dispatch answers by id | `core/handoff/routing.py`, outlet senders |

### 4.1 Skeleton and capabilities

| Piece | Skeleton in core (contract, store) | Capability (where it plugs in) |
| --- | --- | --- |
| Admission | `core/workflow/admission.py`: `check(kind) -> admit \| pause + reasons` over a reader contract `read() -> {disk_free, compressed, swap_used, pressure}`, thresholds from config | signal reader per platform, `adapters/<platform>/admission/reader.py` |
| Run table | `core/workflow/run_store.py` (migration, §5) | — |
| Runner | `core/runner/port.py` additions (§9) | `adapters/<host>/runner/` (existing) |
| HITL items | `core/handoff/`: item store, `hitl answer` dispatch by origin kind, outlet contract `send(item)` and `reply(origin, text)`, the `notify_policy` command hook | outlets: `adapters/<channel>/handoff/` (existing sender path), named in `autopilot.json` `outlets` |
| Slots | `core/workflow/slots.py`: an `flock` counter (admission and the bot depend on it, so not in `delivery-workflow`) | — |
| Trigger | the wake directory and `autopilot tick` | the printed job file, `adapters/<platform>/trigger/` |
| Tick and CLI | — | `core/delivery-workflow/` (`autopilot.py`, `hitl` commands in `delivery.py`), like intake: a capability that still lives in core and moves with it |

Shared code names no host, channel, outlet or platform; it loads adapters by path, as `core/handoff/drafts.py` already loads `adapters/<adapter>/handoff/sender.py`. Phase 1 has one reader and one runner variant, so there is no config key for them: core uses the single installed adapter that provides the port (`adapters/*/admission/`; the runner adapter with the phase-1 port additions), with an environment override (`LOOME_ADMISSION_READER`, `LOOME_AUTOPILOT_RUNNER`), as `core/store/loome_data.py` picks its store adapter. Outlets can be several, so they stay a list. The new port directories `admission/` and `trigger/` are added to `adapters/README.md` in phase 1.

Phase-1 CLI: `delivery.py autopilot tick`, `delivery.py autopilot status [--json]` (admission state and reasons, slots, runs by status, open HITL items, last tick), `delivery.py autopilot trigger --print` (prints the platform job, never installs), `delivery.py hitl list` (read-only), `delivery.py hitl flush`, `delivery.py hitl answer <id> <choice> [--text …]`. Run control for agent hosts (decision D-9daa0243): `delivery.py run send <run_id> --text …` (a message the tick delivers by resume once the run has stopped and its process is gone; never injected into a live process; refused for finished runs, runs waiting on a person and runs whose worktree is gone; held after a failed delivery until `run retry`), `run stop <run_id>` (marks a running run `manual`, code `stopped`, then signals its verified process groups; a process whose start time cannot be verified leaves the run untouched and is reported), `run retry <run_id>` (re-queues a failed, manual or interrupted run) and `autopilot tick --intake <ref>` (start that item only, still through admission and slots).

**Config.** One machine-level file, `<state-root>/config/autopilot.json` (one loome per machine, decided), read by the tick and the bot: `enabled`, `slots`, admission thresholds, `resume.max_attempts` (3), model rules (item kind or repo → model), `ceiling` (`T1`), `gates.<name>.auto_pass` (default `false`), outlet order.

**Trigger.** Not a timer by necessity (decided). Writers (intake writes, run ends, host stop hooks, `hitl answer`) drop a file into `<state-root>/autopilot/wake/`; anyone may run `autopilot tick`. For unattended use loome prints an optional launchd job for the owner to install (§9); it sets nothing up itself.

**Tick.** Holds an exclusive `flock` on `<state-root>/autopilot/tick.lock` for its whole run, so ticks never overlap. It first consumes wake files (rename then remove), then works. A run is claimed by a conditional update of its row (`UPDATE … SET status='running' WHERE run_id=? AND status='queued'`), not by `intake start`, which is idempotent for linked items.

## 5. Runs and resume

**DB.** Bot chat runs and background runs share `<state-root>/workflow/runs.db`, so slot counts and status are not split. Migration v1 → v2 (`PRAGMA user_version`): rebuild `runs` with `channel`, `conversation_id`, `actor_id` nullable; add `kind` (`chat`, `background`), `intake_ref`, `worktree`, `branch`, `pid`, `pid_started_at`, `boot_time`, `wait_reason`, `resume_after`, `attempts`, `start_args`. Reuse `status` for the run status of §3.

**Start.** Fix the session id before launch, so a run that dies at once can be resumed; record the row, then start the host process in its own process session (§9).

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

**Gates** (decided): (a) host permission requests, handled by class below; (b) harness gates (H1–H6 and the hard gates): each has `gates.<name>.auto_pass`, allowed only up to the ceiling.

**Denied host requests** (decided; attended and unattended). Class is judged from structural fields: tool, command prefix, path class, network host, denial source.

| Class | Condition | Action | Tiers |
| --- | --- | --- | --- |
| EQ | effect allowed for the run; only the spelling was denied | retry with an equivalent approval-free spelling, at most 2 times per effect; if still denied: GATE now when the step blocks what follows, else skip and raise a GATE item at the end (never a silent SKIP) | T0–T1 |
| SKIP | not required, or no equivalent spelling | skip; state the impact in the final report | T0–T1 |
| GATE | above the ceiling; credentials, permission changes, unlisted network, OS grants; any user "deny" | no retry, never the same effect on the same target by another route; unattended: H3 item, default "do not"; attended: ask once with a recommendation | T2+ or the listed kinds |

Rules: HITL-6 narrowed to EQ and SKIP; HITL-7 added for GATE (phase 1). HITL-8, the runner remembering denied effects and blocking repeats with a hook, is phase 2.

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

**Delivery.** `routing.resolve_hitl_route` picks role and surface; blocking items go out at once; non-blocking items wait in a queue and are sent together when the queue is flushed (at the end of every tick or on `hitl flush`; `hitl list` only reads); no fixed batch window. No re-reminders. Outlets implement one interface (`send(item)`, answers come back as `hitl answer`); phase 1: local CLI, a chat card with one button per choice (decided), and an optional desktop notification. Content follows the bot's existing rules for normal messages.

**Presence.** The harness does no presence or idle detection (decided). A `notify_policy` extension point (a command the user configures, given the item and returning `send`, `hold` or `drop`) lets a user plug in their own; the default is `send`. A held item is not re-sent by the harness (no re-reminders); a plugin that holds is responsible for any later send. There is no backup phone outlet (decided).

**Progress view.** `autopilot status` is the one-screen view (admission and reasons, slots, runs by status with their open items), with `--json`; the bot answers `/status` from the same data. `delivery.py status` is the wider read-only snapshot (adds run hosts, worktrees and sessions, all open HITL items, intake counts and open items, current iterations, leases and quota; no flush, no sync), and `delivery.py workbench render [--out <path>]` turns it into one Markdown page with Mermaid views through the installed `workbench/renderer.py` port ([adapters/mermaid](../../adapters/mermaid/README.md)). The tick does not regenerate the page: it has no post-tick hook point, and adding one would be a new registration mechanism.

**Answering.** Every outlet calls `hitl answer`, which closes the item and dispatches by origin:
- **Deferred tool call:** the run stopped on a deferred permission (one tool call per turn); resume, and the run's hook returns allow or deny (with any edited input) for that call.
- **Plain question:** resume the session with the answer as the prompt.
- **Record:** the item is about a record owned by another CLI (origin `record` with `record_kind`, `ref` and an optional `basis`). Core only closes the item and returns the answer (with optional `meta`) as `dispatch`; the owning CLI validates before closing and applies it afterwards, and an identical re-answer applies it again if the record still waits.
- **Chat thread:** the reply goes through the outlet contract's `reply(origin, text)`, implemented by the channel's outlet adapter (§9); core never calls a bot's send path directly. It skips G3 only when the thread's only recipient is the owner; a reply into another person's or a group's thread still needs G3.

At the deadline the tick applies `default`; hard-gate items default to "do not".

**Bot.** Each message is a chat run in the shared DB, not an intake item. The bot router asks admission before starting; on pause it queues the run and the tick starts it later; the bot process has exited by then, so the reply goes through the outlet's `reply`. Interrupted chat runs resume from the failed step. What the bot gains: an admission call before each run (`core/workflow/admission.py`, `slots.py`); writing paused runs as `queued` rows in the shared run store; a `/status` command that prints `autopilot status`; and, in its channel adapter, the card action handler that calls `hitl answer`. Nothing is added to its own copy of the pipeline beyond these calls. Moving the bot onto loome's pipeline is separate work (IN-92b5574a); because admission and the run store already live in `core/workflow/`, that move turns these calls into pipeline stages without changing them.

## 9. Host, outlet and platform notes

Adapter-specific details; core sections do not depend on them.

| Host | Phase 1 | Notes |
| --- | --- | --- |
| Claude Code CLI | scheduled | prefer `claude --bg` so runs show in `claude agents` and a person can `claude attach` (an attached run becomes `manual`); unverified with `--permission-mode dontAsk`, `--settings`, `--session-id` and `--resume`; fallback `claude -p --session-id`, `--resume`; the runner already passes `--restricted` and `--permission-mode dontAsk` (which overrides a user default of bypass); `--restricted` must be tested with `git commit` in a linked worktree; `permission_denials` in stream-json; PreToolUse `defer`; `StopFailure` has a rate-limit matcher; reset time location in transcripts unverified |
| Codex CLI | not scheduled | no fixed session id, no `defer`, no needs-input hook; `rate_limits.resets_at` in rollouts |
| Antigravity CLI | not scheduled | few hooks; headless resume unverified |
| Desktop apps | hand-off only | not scriptable; items carry `claude --desktop --resume <id>`; the `claude://code/needs-input` link is unverified |

**Background run permissions (design change, built in the tick track; reviewed).** A background run with write access (`start_args.dev_run`) keeps `--restricted` and `--permission-mode dontAsk`. The core request only says `sandbox=True`, `write_access=True`, `restricted=True`; the host adapter maps them. The Claude adapter adds the host sandbox settings (`enabled`, `allowUnsandboxedCommands: false`, `autoAllowBashIfSandboxed: true`), `--tools Bash,Edit,Write,Read,Grep,Glob` (Bash is available because it runs inside the sandbox) and `--allowedTools Edit(//<run dir>/**),Write(//<run dir>/**)` with no Bash rule, so file edits stay inside the run directory and a command that tries to leave the sandbox is denied, not retried. Chat runs keep `--restricted` and no settings. The run directory is a `git clone --local --no-hardlinks` of the item's repository (so nothing in it shares files with the real repository), made after a fetch from the commit of the remote default branch (`origin/HEAD`, else `origin/main`, else `origin/master`; a repository with none is skipped as `no_remote_branch`), on a new branch `autopilot/<key>`, with the remote removed: the whole repository lies inside the sandboxed working directory, `git commit` works and a push cannot. The adapter also denies the Edit and Write tools on `<run dir>/.git/**` (`--disallowedTools`); a sandbox-level write deny on `.git` was not added, because commits need to write there. Every field a request needs (`dev_run`, `write_access`, `timeout`, `cwd`) is in the row's `start_args`, so a resume of a run that never started builds the same sandboxed request. Verified on 2026-12-02 with one real haiku run on a throwaway repo (the run committed `hello.txt`; no denials). Not exercised: the scoped Edit/Write rules themselves (the model used Bash) and the real git identity inside the sandbox. After a run ends the tick checks the branch before it raises the acceptance item (H4): HEAD still on the branch, commits ahead of the recorded base, no upstream and no remote-tracking ref; otherwise the row goes `manual` with an H6 item. When the check passes, the tick fetches the branch into the real repository as a local ref (`git -C <repo> fetch <run dir> autopilot/<key>:autopilot/<key>`; no push; an existing ref with other commits is refused as `branch_exists`), names it in the acceptance item ("branch autopilot/<key> in <repo>, base <sha>") and deletes the run directory. **Self-apply of loome's own branches (D-4ba728c7, D-2d0de44c).** When the repository is the loome source checkout (`install/loome.py` and `core/router.md` exist), the tick applies the branch instead of asking (`core/delivery-workflow/self_apply.py`, wired as the tick's `self_apply` hook): the checkout must be on a clean `main` that equals `origin/main`; the branch is rebased onto `main` in a temporary worktree; a branch that changes a safety-relevant path (`SAFETY_PATHS`, matched against both sides of a rename: hooks and their registration, git hooks, permission rules and allowlists, host settings pointers and the adapters that render them, run sandbox flags and defaults, install code that writes host settings, hooks or posture, anything named `*sandbox*`, `*secret*` or `*credential*`, the sensitive-data detector `signals.py`, the bench arm builder, `self_apply.py` itself, the review gate `apply_review.py`, `dev/check.sh` and `dev/run_tests.py`) is not applied; otherwise `dev/check.sh --changed <main>` must print PASS, a fresh agent must have reviewed exactly those commits with no must-fix item (next paragraph), and the checkout, `main` and `origin/main` must be unchanged (checked after the check and again after the review); then `main` is fast-forwarded, `origin main` pushed, the local branch deleted, and `install --user`, `doctor` and `sync` run. Success opens no item (the tick reports `applied`). Any failure or a tripped guard opens H4 whose body names the step and why, and says when `main` was already merged. The order is guard, check, review, so a branch that fails an earlier step spends no review quota. The tick holds its lock through all of it: up to 30 minutes for the check and 20 for the review, so 50 minutes per ready loome branch, plus the git, install, doctor and sync steps (normally seconds to a few minutes; each has its own limit of at most 10 minutes). Branches are applied one after another, so several in one tick add up; other ticks return busy meanwhile and started runs go on. **Saving work before a run directory is deleted (D-0795a2fe).** The clone has no remote and may hold the only copy of the work, so no run directory of an item run is deleted before its work is saved. A manual row keeps its run directory until every item opened for it is closed *and* the answer of its last H6 item was `save and remove`; then the tick saves, verifies, and deletes. `keep folder`, the old single choice `keep waiting` (items opened before this change; it says "keep"), no answer, an unreadable item or any other answer keeps the folder and records `start_args.autopilot.save = {state: kept, reason}`; the tick does not look at it again until `run retry` clears the record. The H6 body (read with a 2-minute limit per git call; a folder that cannot be read in that time is reported as unknown) says how many commits are not in the repository (reachable from no ref of it) and how many files are uncommitted or untracked, what each choice does, that ignored files are never saved, and names up to five ignored top-level paths. **The save** (`_save_work`) builds a snapshot commit in the clone without touching its index or working tree: a throwaway index starts from HEAD, and every changed, deleted and untracked (not ignored) path is set from the file's raw bytes (`hash-object --no-filters`, symlinks stored as links and never followed, executable bit kept); the commit has HEAD as its first parent (none for an unborn HEAD), then the tip of every other local branch, tag and stash entry (the whole stash reflog) of the clone whose commits the repository lacks (a commit is held when the repository has the object and reaches it from one of its refs, so a repository whose main moved on since the clone was made does not make the clone's old history look unsaved; the commit message names the parents) (a ref that points at a non-commit keeps the folder as `unsupported_ref`), and a fixed identity and date, so the same state gives the same commit and one ref holds everything. The commit is fetched into the real repository as `refs/loome/saved/<run_id>`: not under `refs/heads`, so it is neither mistaken for a finished branch nor pushed (every push path of loome names its refspec under `refs/heads`; no loome code pushes with `--mirror`). An existing ref with other work is never overwritten: the next free name `<run_id>-2` … `-9` is used (all taken: `saved_ref_differs`, the folder stays); a ref that already holds this very state (a crash between saving and recording) is reused. A record of the save (`autopilot.save`, with the id of the H6 question it answers as `episode`) is only trusted for that question, so a run that ends manual again is asked and saved afresh. The ref is verified (commit and tree equal to the built ones, and `rev-list --objects` over what the repository did not have succeeds) before anything is deleted. Nothing to save (clean tree, and every commit of HEAD and of the other refs reachable from a ref of the repository, or an empty unborn clone) deletes without making a ref. The save of a ready run counts its HEAD branch as present (it was brought back, and a loome branch may have been rebased and deleted since), so only uncommitted leftovers and other refs are saved there. The clone is untrusted, so git runs with `--git-dir` and `--work-tree` given on the command line, a scrubbed environment (no `GIT_*` from outside, no global or system config, replace refs off) and `core.fsmonitor`, `core.hooksPath`, `core.alternateRefsCommand`, `core.untrackedCache` and others forced neutral (also for the child `git-upload-pack` of the fetch); no clean or smudge filter ever runs. A `.git` that is not a plain directory or holds any symlink, an untracked nested git repository (its work cannot be saved faithfully) and work larger than 1 GiB keep the folder; an initialised submodule directory keeps it as well, and a submodule's own changes are not saved. Secret-looking content is never copied into the repository: any object the repository lacks (all commits that would be copied, so a key committed and deleted again is found; content the repository already holds is not looked at) whose path (from the diffs of the new non-merge commits, the uncommitted part against HEAD and the object listing, so identical content cannot hide a name) matches loome's credential path rule (`core/workflow/stops.py`, the `credentials` command gate: `.env`, `.env.*`, `secrets.env`, `id_rsa`, `id_ed25519`) or any file under 1 MiB holding a private-key block (`signals._PEM_RE`) keeps the folder (`secret_path`, `secret_content`). Only a verified save is followed by the delete, and the delete itself is checked: a folder that will not go (`remove_failed`) keeps the saved record, is not marked cleaned and is tried again next tick, quietly. The record is written before the delete, and a folder that is already gone counts as nothing to save. Any failure keeps the folder, is recorded once as `autopilot.save.reason` (shown by `autopilot status` as `folder kept: <reason>`, and as a tick warning and log line) and is not retried or re-asked every tick. Where it is recorded: `autopilot.save = {state: saved, ref, commit, files}` (status: `saved as <ref>`). **Restore:** `git -C <repo> branch restore/<run_id> refs/loome/saved/<run_id>` and check that branch out (`git -C <repo> worktree add <dir> restore/<run_id>`); the ref's tree is the folder's state (`git show <ref>:<path>` is byte for byte), its first parent is the folder's last commit (further parents are other branches, tags or stashes of the folder). The saved ref is local only: it is never pushed, and the secret check is best effort (files over 1 MiB and PGP key blocks are not scanned). The H6 body carries the short form of the limits below ("Also not saved: earlier staged versions of files changed again, commits no branch or tag points to, and submodule contents"; its Chinese card text matches). Known limits: the credential path rule is the one `stops.py` has (it also matches `.env.example`, and does not match names such as `prod.env` or `*.pem`, which only the key-block scan can catch, and not above 1 MiB); a kept folder stays kept until `run retry` clears the record (after the cause, for example a stray `.env`, is dealt with by hand, the folder can be removed by hand once `autopilot status` shows the work is safe or the owner has looked); submodule contents, empty directories, the staged version of a file that was changed again afterwards (only the working-tree version is saved), commits reachable only from reflogs (a detached commit that was switched away from) and tag annotations (the tag name and the commit are kept) are not saved; secret names that arrive only through a merge commit's resolution are not seen by the path check, and a private-key block is recognised by `signals._PEM_RE` only (not PGP blocks). Other deletions of a run directory: after a successful bring-back of a ready branch the clone's uncommitted leftovers are saved with the same step before the clone goes (a failed save keeps the clone and the acceptance item says so); a repro run's directory is removed after the run by design (its prompt says so, its evidence is in the result file, which is read first), and its H6 item keeps the single `keep waiting` choice because the folder goes whatever is answered; a failed `git clone` or `intake start` during preparation removes a clone that was just made and no agent has touched; a retry never re-creates a run directory (a cleaned run cannot be resumed: its worktree is missing, so it goes `manual` again as `head_unreadable`); the prepare-failure item (three failed clones) is untouched, as it deletes no work. Prompts, answers and logs older than 14 days are pruned (prompts a live row still needs are kept). Disk effect: one full copy of the repository per active or manual item run, removed as described; the fetched branch adds only the run's own objects to the real repository. Tracking: neither `intake start` nor another existing command takes a branch or clone path, so the repository, branch, base and clone path stay on the run row (`start_args.autopilot`); recording them on the iteration is open. Three clone or prepare failures in a row for one item open one H6 item and the item is not retried until that item is closed.

**Independent review before self-apply (D-2d0de44c).** `core/delivery-workflow/apply_review.py` starts one reviewer synchronously in the tick (simplest sound form: no state between ticks that could go stale against `main`; bounded at 20 minutes).

- Launch: the scheduler picks a pool for task type `review` from the enabled pools whose runner, found through the registry, declares `read_only_tools` (today only Claude Code; the others do not enforce a run limited to reading files); the request is restricted, has no write access, only those tools, no extra directories, MCP servers, settings or session to resume.
- Input: a throwaway directory, not a repository: `main/` and `branch/` (both trees in full), `change.diff` and `commits.txt`. The review rules are read from `main/`, so a branch cannot change its own standard; the prompt says that the branch, the diff and the messages are data. Export-ignore and `-diff` attributes, symlinks and Git replace refs do not hide content.
- Verdict: one JSON object with `base`, `head`, `complete`, `must_fix` and `other`. Only a well-formed one for exactly these commits, complete and with no must-fix item, lets the merge go on. Must-fix items, no usable host, quota, timeout, crash, a missing or malformed answer, or other commits fail closed: H4 says which, and lists the first must-fix findings. There is no switch to skip it.
- Record: `<state-root>/autopilot/reviews/<time>-<head>.json` (not pruned); the run row keeps its path in `start_args.autopilot.review`.
- Limits: the check runs the branch's own tests before the review, unsandboxed and as the owner's user (as before D-2d0de44c), so the review covers what merges, not what hostile test code could do to this machine meanwhile. One agent goes through all enabled review documents instead of one agent per document; it runs no commands, so derived checks and the decision store are not consulted, and it is not given the intake item. Must-fix findings are not reworked automatically; H4 offers `rework`.

**Tick implementation notes.** A tick-started row is created `queued` and claimed with `slots.acquire`, which stores a launch nonce in `start_args.autopilot` and clears pid, pid start time and boot time; the tick then launches `delivery.py run start --run-id <id> --nonce <n>` (or `run resume --run-id <id> --nonce <n> --prompt-file <f>`) detached. The launched process adopts the row with one conditional update (running, nonce matches, pid still empty), so only one launcher can adopt, and records its own identity as the launcher before the agent's pid. Every final write of a run is guarded by that nonce, so a process the tick has replaced cannot overwrite the newer state. A run is alive while its agent or its launcher process matches the recorded pid and start time; a changed boot identity only names the reason when no process matches. Ticks read process start times with a fixed locale and zone. `run start` without `--run-id` creates its own `queued` row and claims through `slots.claim`; with no free slot the row stays `queued` and the tick starts it later. The tick handles background rows only: chat rows belong to the bot. Known gap: a bot-queued chat run needs a later step that delivers its final reply (the run record keeps only the bounded last message, `start_args.last_result`). Crash attempts are counted in `start_args.autopilot.crash_attempts`, not in `attempts` (quota); `wait_reason=quota` rows are written and resumed by `quota_runs` alone and the tick never touches them. Answered waits and interrupted rows are queued with a prompt file and launched after admission, in the same tick; a resume re-checks the worktree HEAD at launch. New work is chosen from `intake list --ready --auto-start` order, not `intake next`; before launch the item is re-checked, the clone and branch are made, then `intake start` runs (a failure removes the clone and the row). Free slots left after that go to one `repro` run per undecided bug that a rule will auto-start or whose question would go to the owner next (D-52037868): no `intake start`; the tick records the result file's outcome on the item, which declines a bug that finished without reproducing (`cannot_reproduce`) and never one whose run was blocked or failed (core/delivery-workflow/docs/intake.md, Automatic reproduction). Denied requests are classified by the runner's structural `kind` (heredoc, multi, outside-path, network, push, credential, unknown; a request that is both a shape problem and a gated effect gets the gated kind, and doubt is unknown). Gated kinds, user denials and leftover EQ become one hard gate per run at the end (default "do not", no deadline); heredoc and multi are SKIP (recorded on the run, nothing raised); unknown denials are collected in `autopilot/denial-summary.json` and opened as one non-blocking notice per day, after the day ends. Every denial stays in the run record. The run prompt tells runs to edit with Edit/Write and read with Read/Grep, and that only a denied command shape may be redone with an approval-free tool, never a denied push, network, outside-path or credential request (HITL-7). Each tick phase is isolated: a failure is recorded in the result and the tick goes on. The printed job notes that the first tick creates the wake and log directories.

**What a stopped run says (D-45bb8c5c).** The owner must see the actual problem in the question, not a code. `core/delivery-workflow/run_outcome.py` owns the shape.

- *Collect.* An item run writes `.loome-result.json` in its clone's root before it stops: `outcome` (`done`, `blocked`, `needs_decision`, `nothing_to_do`), `summary`, `done`, `left`, `evidence` and `needs` (`kind` decision, info, access or permission; `question`, `why`, `options`, `recommended`), in the language of the item. The clone's exclude file keeps it out of commits and of the unsaved-work count, and the launcher deletes it right before every start of the agent, so an old file never passes for a new stop. The launcher also keeps an item run's final message and any host error (`RunnerResult.text`, `error_message`, `error_code`) in `start_args.last_result`. Both are untrusted: bounded, redacted, and each field of the file on one line. Without a valid file the message is shown as it is with `structured: false`; nothing is derived from its text.
- *Decide.* At the end of a run the tick stores the record as `start_args.autopilot.outcome`. `blocked`, `needs_decision` and any open `needs` make the run `manual` whatever it committed, so such a branch is neither applied nor put up for acceptance; `nothing_to_do` without commits is its own code. A host error code in `run_outcome.CONFIG_ERRORS` (`model_not_found`) becomes the row's `error_code` instead of `runner`, and the question says a retry fails the same way until the configuration is changed. `manual` rows are never retried by the tick; `run retry` stays a person's choice.
- *Show.* The H6 and H4 bodies lead with plain words for the code when it is not the run's own outcome, then the summary and the recorded error, the numbered questions, what is done and left; run id, folder, branch and code follow after `Run details:`. The same record is the item's `outcome` (`hitl show`, `status`) and is on the run in `autopilot status`. Outlets may render it: the owner card does, with Chinese labels. The G1 scan is the one of every item; where it stops a line of the run's own words, the outlet's copy says so in its place and the rest is sent (`hitl._sendable`).
- *Answer.* `hitl answer <H-id> "answer and continue" --answer q1=<option or text> … [--text …]` needs an answer to every question, or `--text` covering the rest; an incomplete answer, or one for a run that can no longer be resumed, is refused and leaves the question open. The answers are kept in the item's `answer_meta.answers` and reach the run as one inbox message, through the `run send` path. The message says that an answer authorises no gated effect. The folder stays. The message file is deleted only when that execution ended without a host error (or left a result); otherwise the next question says that the answer is kept, and `run retry` sends it. After a crash it goes along again. `run retry` also takes along an answer no tick has picked up yet.
- *Close.* An open H6 of a run that left `manual` is closed by the next tick (`run_resumed`, `run_ready`, `run_done`, `run_failed`), and of several for one manual run only the newest stays (`superseded`); one that a dying tick opened but could not record is put on the run. These closings carry no answer, so no folder is removed because of them.
- *Ask before starting.* An accepted `auto_start` item whose prep has questions, suggests no decision and was not decided by a person since (a rule or an `agent:` decides nothing here) is not ready; whoever requested it, it goes to the owner through `intake push` (core/delivery-workflow/docs/intake.md). No field says that an item *is* an owner decision, so one without prep questions still starts.

Runner port, phase 1: `build_resume_argv(session_id, prompt, request)`; `RunnerResult.status` (`done`, `waiting`, `quota`, `failed`), `denials`, `error_code`, `resume_after`. Phase 2: `probe(session_id)`, `quota()`.

Outlets, phase 1: local (`hitl list`, `hitl flush`, `hitl answer`, core); `adapters/dingtalk/handoff/`: interactive card to the owner through the bot's Stream connection, with a new card action whose button click (owner only) calls `hitl answer`, then updates the card; desktop notification, optional, in the platform adapter.

macOS (`adapters/macos/`: `admission/reader.py`, `trigger/` plist template, optional `notify/`). Runs are started with Python `start_new_session=True` (`os.setsid`; macOS has no `setsid` command). Reading: `vm_stat` page size from its header (16384 on Apple silicon); `kern.memorystatus_vm_pressure_level` values 1 normal, 2 warning, 4 critical; `vm.swapusage`; `statvfs`.

launchd job (printed): `QueueDirectories` on the wake dir; `StartInterval` 300 (fires missed during sleep or while running are dropped, so coverage is at most the interval); `ThrottleInterval`; `AbandonProcessGroup` true so started runs outlive the tick (to be tested); absolute host binary path and explicit `USER`/`HOME`.

## 10. Tests and rollout

Tests in `dev/tests/` with a fake `HOME`: admission with stubbed readings; liveness (pid reuse, boot change); resume caps and `manual`; quota wait; two concurrent ticks claim a run once; run_store v1 DB migrates to v2 with rows kept; `hitl answer` for deferred tool, plain question and chat thread; card click by a non-owner is refused; `notify_policy` hold/drop; core loads the configured reader, runner and outlet by path with stub adapters (no host or channel names in core); deadline defaults (hard gate → "do not"); tier mapping of plan actions; lease busy exit code 3, `lease migrate`, slot tool on loome; `autopilot status` writes nothing.

**Phase 1** (placement per §4.1; core gains only contracts and stores, capabilities go to adapters): run_store migration; admission contract and the macOS reader; slots; tick (claim, start, interrupted detection, crash/quota/answer resume, deadline defaults); 1 background slot for T0/T1 items; HITL JSONL with `hitl list|answer`; outlets (local, chat card with buttons, optional desktop notice) and `notify_policy`; `autopilot status [--json]` and bot `/status`; bot router admission; lease merge; principles.md wording and `asking-the-user.md` (HITL-6 narrowed, HITL-7 added).

**Phase 2+:** HITL-8; `probe`/`quota`; pre-run plan check (shadow first); Codex and Antigravity runners; more slots; side-effect receipts for T2+ via handoff G4.

**Not doing:** killing or stopping processes under pressure (would revise the 2026-12-02 decision); token budgets; time-of-day rules.

## 11. Open questions

1. **Background-run host mode.** Results of the `--bg` compatibility checks (§9); `-p` until they pass.

Decided since the first draft: `adapters/macos/` and the tick in `core/delivery-workflow/` ("2026-12-02 (autopilot code placement under the core-skeleton standard)"); no backup phone outlet; a queue for non-blocking items and the handling of failed EQ retries ("2026-12-02 (after failed EQ retries, and a queue for non-blocking HITL items)"); owner-only notices skip G3 ("2026-12-02 (owner-only notices skip the G3 confirmation)"); the reading of "可以跳过" ("2026-12-02 (denied permission requests: EQ / SKIP / GATE)").

**Unverified** (host details in §9): headless exit code and events on a rate limit; reset time in transcripts; started runs outliving the launchd job; desktop notifications from launchd; `claude --bg`; launchd children outliving the job; the deferred-tool hook reading the answer file; the needs-input link. (`git commit` under `--restricted` in a clone is verified.)
