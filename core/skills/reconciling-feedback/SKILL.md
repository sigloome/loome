---
name: reconciling-feedback
description: Reconcile feedback signals, derived checks, regressions, and harness issue drafts using `delivery.py feedback reconcile`, rubrics CD and RC, and trigger setup commands. Use when running feedback reconciliation, reviewing suspect/draft/probation checks, or setting up a reconcile trigger.
metadata:
  loome-kind: loome
---

# Reconciling feedback

Runs the agent half of the automatic feedback chain on top of the deterministic CLI `delivery.py feedback reconcile`.

`<loome>` is the install in use (`.loome` at the repo root when `.loome/install-ledger.json` exists there, otherwise `~/.loome`). Run each CLI call as one plain command: `python3 -B <loome>/core/delivery-workflow/delivery.py …`.

Session signals come from the hosts of the enabled scheduling pools (`pipeline status` shows `signals_hosts`; override `delivery.pipeline.signals.hosts`). For a one-off backfill after setup or adding an agent, run `feedback reconcile --since-days N`.

## Silence and stage discipline (PS-1 .. PS-5)

- **PS-1 (Must-fix):** Any stage in `off` appears nowhere in your output — no "you could enable…", no question, no data written.
- **PS-2 (Must-fix):** `observe` results reach the conversation only when the user asks for status.
- **PS-3 (Must-fix):** A `suggest` finding is shown once per fingerprint per item in the final report, not as a question unless confirmation is required.
- **PS-5 (Must-fix):** When a stage's provider is `external`, read its output and never re-run the same work yourself.

## Workflow

1. Run `python3 -B <loome>/core/delivery-workflow/delivery.py feedback reconcile` first.
2. Read `enabled_stages` and `next_actions` from its output; work **only** on items in `next_actions` for enabled stages.
3. For each action present in `next_actions`:
   - `derive_checks_for_decisions` / `derive_checks_from_findings`: draft checks via `delivery.py checks add …` following rubric **CD** below. Never use a `scope: person` decision as a check source.
   - `audit_permission_prompts`: crossing `permission` groups no longer become one intake item each; their signals stay recorded and grouped (`route: audit`). Do not open intake items for them. Use the `auditing-permission-prompts` skill (its audit covers prompts and denials across hosts) and report its grouped findings; the items here only show which fingerprints crossed.
   - `derive_checks_from_signals`: each item is a crossing `permission`/`nudge` group, a rule that should have held but did not. First judge whether the behaviour is expected (for example an intentional ask-list prompt): if so derive no check, add a check from `fp:<fingerprint>` and retire it with `--reason "expected: <why>"`, which dismisses the signal; any other retirement reason lists it again. Otherwise the statement traces to the rule text the signal violated (CD-2), and a guard with should-block/should-pass examples (CD-1, CD-4) usually fits better than a red test; use a red regression test (FB-1) when the behaviour is code. Add it with `delivery.py checks add … --derived-from fp:<fingerprint>` and review it per CD-7. When the project has a bench repo configured (`bench_repo` in the repository registry), also add a regression task for it there, per decision D-f234c811 (decision "2026-12-08 (loome test cases all go into the benchmark)": query it with `data q --kind decision --project loome --text "all go into the benchmark"`): synthetic instruction and fixture, a grader that rejects the original behaviour, a short synthetic or redacted `gold/bad` (never raw transcript text), `exercises` naming the hook, rule or file involved, `source.kind = "session"`, the fingerprint in its notes and `review_gate = "required"`; self-check that the reference passes and the no-op and `gold/bad` fail.
   - `review_draft_checks`: have an independent review agent (not the author) judge each draft against its source using rubric **CD** (`CD-1`..`CD-7`), then transition with `delivery.py checks transition <ref> --status active|retired …`. When `needs_person_approval` is true, present the draft to the user and wait for their words (`--approval-words`).
   - `resolve_suspect_checks`: re-confirm (`--status active`), replace with a new check, or retire with `--reason`.
   - `review_probation_proposals`: present each probation proposal (>10% ignored over >=10 hits, or unused >=90 days) to the user with a recommendation (lower per-check mode in project config, rewrite, or retire). Never edit project config without confirmation.
   - `triage_telemetry_intake` / `review_regressions`: list new or regressed telemetry items in the final report (triage itself belongs to `triaging-intake`).
   - `record_fixed_in`: record the fixing commit or loome fingerprint (`delivery.py work-item edit <ref> --fixed-in <ver> --by <you>`) on closed/merged telemetry items that lack `fixed_in`.
   - `review_unverified_merges`: report merged iterations missing a passing `checks verify` verdict and follow up on their telemetry intake item.
   - `add_decision_scopes`: propose `<repo>:<glob>` scopes for in-force decisions that lack them.
   - `draft_harness_issues`: run `delivery.py feedback draft <fp>` (passing `--extension <name>` for user extension issues and `--field KEY=VALUE` for any skill-declared context fields) to write a redacted Markdown draft (never raw transcript text), show the exact draft to the person and ask; only after their explicit yes run `delivery.py feedback send <fp> --confirm`. On `action: gui` (no tracker CLI or token), open `new_issue_url` (or `comment_on_url`) in the person's signed-in browser (a browser-extension tool first, else the host's built-in browser); check the title and body against `body_path` (paste the body when `body_too_long` or commenting), submit only the draft the person confirmed (never sign in for them: if the browser is not signed in to that host, stop and tell them), then run `delivery.py feedback record <fp> --confirm --issue-url <url>` (`--comment-url` for a comment).
4. You are the coordinator. Implementation derived from feedback (reproducing tests for FB-1, test checks from findings) may run in the person's other configured agents: `delivery.py run start --task-type <implement type from scheduling task_types> --cwd <worktree> --prompt-file <brief> --out <result file>`. The pool follows the scheduling config (quota choice only with `balancing.enabled`, otherwise the primary pool); read the result only when it says `started: true` and the run ended `ready`, otherwise use an authorized worker on this host or report pending per IS-4. Its independent review follows reviewing-changes RH-1: `delivery.py quota pick --task-type review --impl-host <implementer host>`, and when it returns a pool on another host (only with `cross_host_review` or `balancing`), `run start --task-type review --impl-host <host> --pool <pool> --cwd <worktree> --prompt-file <brief> --out <findings file>`. Runs on the person's own scheduling pools are not "sending outside" (RC-5): the brief is redacted (no raw transcript text, no secrets), the run writes only in its own worktree, and nothing merges without the normal review and merge gates. Third-party destinations (issue trackers, chats) still need the person's yes.
5. End with one grouped report containing only decisions, approvals, and drafts to confirm, each with a recommendation.

## Rubrics

### CD — deriving a check

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| CD-1 | The kind follows the cheapest reliable form: a `test` when the rule is an assertion on behaviour; a `guard` when it must stop an action; a `rubric` only when it needs judgement | D, R, C | Must-fix |
| CD-2 | The statement is traceable to the source's words (`user_words` or the AC text) and adds no rule the source does not contain | D, R, C | Must-fix |
| CD-3 | `scopes` are no wider than the source's; a wider scope is flagged for person approval | D, R, C | Must-fix |
| CD-4 | Oracle evidence is present: a red run before the fix, a killed mutant, or for a guard at least one should-block and one should-pass example run | D, R, C | Must-fix |
| CD-5 | A rubric check gives one example that should be reported and one that should not | D, R, C | Must-fix |
| CD-6 | Before adding, existing checks in the same scope are searched; a near-duplicate is merged into the existing one instead | D, R, C | Suggestion |
| CD-7 | The reviewer of the draft is not its author and judges it against the source, not against the implementation | D, R, C | Must-fix |

### RC — a reconcile run

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| RC-1 | `feedback reconcile` ran first and the run works only from its `next_actions` and the enabled stages | C | Must-fix |
| RC-2 | Each group past the threshold became an intake item or was attached to an existing one (same fingerprint); groups with `route: audit` (`permission`) are left to the permission audit and open no item | C | Must-fix |
| RC-3 | Each `suspect` check was re-confirmed, rewritten as a new check, or retired with a reason | C | Suggestion |
| RC-4 | The report to the person contains only decisions and drafts to confirm, grouped, each with a recommendation; nothing about stages that are off | C | Must-fix |
| RC-5 | Nothing was sent outside and no config was changed without the person's confirmation in this run | C | Must-fix |
| RC-7 | Interactive handoff follows `<loome>/core/rules/delegation.md` (IS-1..4). Page or API regressions retain real timing evidence per `<loome>/core/delivery-workflow/docs/speed-rubric.md` before closing. | C | Must-fix |
| RC-6 | Where the scheduling config enables other pools, implementation derived from feedback and its review were dispatched per step 4 (RH-1 for the review host), not only in the host running this skill | C, when a check or test is written | Suggestion |

### RN — notifying the owner

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| RN-1 | After a scheduled run the digest is pushed with `delivery.py feedback notify --body-file <file> [--title T]` (one owner notice through the HITL outlets), not left only in the session | Scheduled or unattended run with something to report | Must-fix |
| RN-2 | The digest body carries counts, titles and the next step only; it names nothing from a stage in `off` (PS-1) and no raw transcript text | RN-1 | Must-fix |
| RN-3 | `feedback reconcile --notify` is used instead of `notify` when the run only needs the deterministic "new actionable items" notice; it stays silent when nothing is new | Deterministic runs (completion trigger, launchd, cron) | Suggestion |

## Trigger setup (print only — never install automatically)

Two triggers run together. The **completion trigger** is built in: the `feedback-trigger` hook on `stop` starts a background `feedback reconcile --notify` after an agent finishes a turn (debounced, `delivery.pipeline.trigger.min_interval_minutes`, default 30; nothing to set up). The **daily schedule** below is the default scheduled trigger and the safety net for days without sessions.

### RT — reconcile trigger setup rubric

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| RT-1 | Trigger setup is offered only when at least one pipeline stage is enabled (never when all stages are `off`, PS-1) or when the user asks to configure or change the trigger | Trigger setup | Must-fix |
| RT-2 | Agent cronjob (host scheduled task with the single prompt) is recommended as the default; OS `launchd`, `cron`, and on-demand are offered as optional alternatives | Trigger setup | Suggestion |
| RT-3 | Commands and prompts are printed for confirmation only; no `launchd` plist, crontab entry, or host schedule is installed automatically without explicit confirmation | Trigger setup | Must-fix |

Users can set or change their trigger during `loome init` (`--reconcile-trigger agent-cron|launchd|cron|manual`) or at any time through this skill.

1. **Agent cronjob / host scheduled task (Default, recommended):**
   A single prompt is sufficient — no OS `launchd` or `cron` entry is required. Schedule a recurring task in any host that supports scheduled tasks, routines, or automations (for example, a host's `/schedule` command or recurring automation UI) with the prompt:
   ```text
   Run the reconciling-feedback skill for <project>.
   ```
2. **macOS `launchd` (optional — deterministic daily reconcile at 09:00):**
   Save `~/Library/LaunchAgents/com.loome.reconcile.plist` and load with `launchctl load -w ~/Library/LaunchAgents/com.loome.reconcile.plist`:
   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0"><dict>
     <key>Label</key><string>com.loome.reconcile</string>
     <key>WorkingDirectory</key><string>/path/to/project</string>
     <key>ProgramArguments</key><array>
       <string>/usr/bin/python3</string><string>-B</string>
       <string>/Users/YOU/.loome/core/delivery-workflow/delivery.py</string>
       <string>--config</string><string>/path/to/project/.loome/config/project.json</string>
       <string>feedback</string><string>reconcile</string>
     </array>
     <key>StartCalendarInterval</key><dict><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
   </dict></plist>
   ```
3. **`cron` (optional — `crontab -e`, deterministic daily reconcile at 09:00):**
   ```cron
   0 9 * * * cd /path/to/project && /usr/bin/python3 -B "$HOME/.loome/core/delivery-workflow/delivery.py" --config /path/to/project/.loome/config/project.json feedback reconcile >/dev/null 2>&1
   ```
4. **On demand (optional):**
   Ask the agent `"run reconciling-feedback"` whenever convenient; reconcile is idempotent, so running it late loses nothing.
