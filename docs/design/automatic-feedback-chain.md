# Automatic feedback chain: signals to checks to merge, one stage at a time

**Status: decided, not built.** The framework (opt-in per stage, modes, presets, contracts, where the choice lives) is decided: decisions.md, "2026-11-30 (automatic feedback chain: opt-in per stage)". The earlier answers on the hard check, triggers, hosts, collection and issue destination are in "2026-11-30 (automatic feedback chain: the user's answers)". The questions of §11 are answered in "2026-11-30 (automatic feedback chain: the open design questions)". The build (§12) is done in the Antigravity desktop app, as the user asked. Drafted 2026-11-30.

**Basis.** The chain in the workspace's draft flow chart: signals (tool errors, permission prompts, nudges, corrections, bot failures, review findings) → grouped by fingerprint → intake past a threshold → decisions → checks derived from decisions and acceptance criteria → code and tests → review that selects checks by the diff → a local hard check before merge → evidence → a watch for regressions after release. Research, in the workspace's `local/research/auto-feedback-pipeline/`: R1 (feedback into rules: soft rubric rules vs hard checks, probation for noisy checks), R2 (decisions into checks: schema and lifecycle), R3 (what exists today), R4 (chaining: hooks are not portable), R5 (opt-in adoption), R6 (test selection, now [test-selection-rubric.md](test-selection-rubric.md)).

**Builds on, does not redefine.**
- [shared-engineering-core.md](shared-engineering-core.md): intake, red evidence, the `testrun` record, selection, `review_gate`, flakes. This chain adds steps *around* that loop; every term in its §4.1 keeps its meaning here, with one overload named: the core's **stage** is a named selection plus a pass condition (`tests.<repo>.stages`: item, diff, full, release); this doc's **chain stage** is a step of the feedback chain (`delivery.pipeline.stages`). The two never share a key, and the doc says "chain stage" wherever the two could be confused.
- [test-selection-rubric.md](test-selection-rubric.md): which tests a change adds (TA) and which cases a run includes (SEL). A `test` check is the assertion; the case (the test file, the core's unit of selection) is where it lives, named in the check's `impl`.
- decisions.md, "2026-11-30 (decision labels and the capture loop)": decisions carry `type`, `scope`, `repos`; a batched capture loop proposes decisions and preferences for review at session start. The `decisions` chain stage below is that loop's output as the chain reads it; the loop itself runs by its own decision, whatever the chain's config.
- decisions.md, "2026-11-27 (feedback loop and the bot)": a kind of problem enters intake only after it passes a threshold, with no separate entity; a draft is confirmed by a person before data leaves the machine.
- decisions.md, "2026-11-28 (tests as the definition of done: the user's answers)": no mechanical gate on test runs; the workflow is a flow graph the agent follows. The hard check in §8 respects that at `minimal` and `standard`; under `merge_check: enforce` it is narrowed (Q2 in §11, decided).
- [principles.md](../principles.md): runs anywhere (state in the CLI, hooks only accelerate), and asks only for decisions (a stage that is off is silent).

## 1. Summary

The chain is a list of **stages**. Each stage has a **contract** (what it reads, what it writes, what happens when its upstream is off) and a **mode** (`off`, `observe`, `suggest`, `enforce`); for `intake` and `decisions` the mode covers only what the chain adds (§2). A project picks a versioned **preset** and overrides stages in `.loome/config/project.json` `delivery.pipeline`; a project with no config runs `minimal@1`, which is today's behaviour. State lives in the loome store and the CLI (`delivery.py`); the agent's work is done by skills written as rubrics; a **trigger** (a scheduled job or a person's input) starts the reconcile skill; host hooks only make things faster, and every stage works without them.

New pieces (classification in §4.5): one store kind (`check`), a local event log for signals (not a store kind), the `delivery.pipeline` config key (with `person_approval`, §4.3), `delivery.py pipeline|signals|checks|feedback` commands, one skill (`reconciling-feedback`), one new hook pointer (`signal`) plus a new branch in the existing `commit-gate`, transcript readers per host adapter, and an Antigravity adapter.

## 2. Stages and their contracts

Each stage reads and writes records in a stated shape, so a team's own tool can replace it (`provider: "external"`): loome then only reads the tool's output, imported through the named command, and does not run the same work itself.

| Stage | Reads | Writes | Default provider | Replaced by an external tool through | When the upstream is off or missing |
| --- | --- | --- | --- | --- | --- |
| `signals` | host transcripts, hook events, bot run dirs, `testrun` failures, review findings (§5.3) | events in the local event log (§5.2) | transcript readers in the host adapters; the `signal` hook | `delivery.py signals import --from <jsonl>` (same event shape) | — (first stage) |
| `grouping` | events | groups: fingerprint, counts, sessions, repos, first/last seen, versions (a derived index, rebuilt from events) | `delivery.py signals group` (deterministic, no agent) | an external aggregator (Sentry issues and the like) imported as events with its own fingerprint | nothing to group; no error |
| `intake` | people's requests (as today); groups past the threshold (§5.2) | `work_item` records (`visibility: private`, `status: intake`, `bucket: telemetry`) + linked private `feedback` sidecar, `source: telemetry`, `ref: fp:<fingerprint>` | `delivery.py work-item add` (existing, deduplicated by source+ref) | the project's issue system through its existing provider adapter | only people's requests, as today |
| `decisions` | session inputs; the capture loop's batch | `decision` records with `type`, `scope`, `repos`, `user_words`, `scopes` | the capture loop (decisions.md, "decision labels and the capture loop") | an ADR directory read through an import adapter | checks are derived from acceptance criteria only |
| `checks` | `decision` and the item's acceptance criteria; review findings marked reusable | `check` records (§4), status `draft` until reviewed | the `reconciling-feedback` and `development-workflow` skills, rubric CD (§9) | hand-written tests, lint rules or review rules registered with `delivery.py checks add --impl …` | review uses only the generic review dimensions |
| `review_selection` | the diff, `active` checks, decisions with `scopes` | the selected checks with their reasons, put into the review brief; structured findings | `delivery.py checks select --diff` (generalises `scope_aliases()` from `testing.py`) | the team's review bot; its results imported with `delivery.py checks record --from <jsonl>` | review as today (dimensions by change type, DV-11) |
| `merge_check` | selected checks, their results, `testrun` records, the gate evidence | a pass/fail verdict with the missing items; on `observe`, what it would have blocked | `delivery.py checks verify --diff` (§8) | an existing CI job in the business repo whose result is recorded | merge as today (phase gates and `review_gate`) |
| `regression` | closed groups with `fixed_in`; new events | `regressed` on the intake item, which reopens it | `delivery.py signals group` during reconcile | the team's alerting, imported as events | no watch |
| `report` | groups and checks the reconcile marks for outside reporting | an issue draft in the state root; after a person confirms, the issue link on the group | `delivery.py feedback draft` / `feedback send` (§7) | none: the project's own tracker is a destination (§7), not a replacement | nothing to report |

Chain stage IDs are stable; a later preset version may add stages, never rename one.

**`intake` and `decisions` modes cover only what the chain adds.** Intake from people, decision recording and the capture loop are delivery-workflow behaviour decided elsewhere; no mode turns them off. The `intake` mode governs telemetry items: `off` writes none; `observe` writes them as `new` items that appear only when someone lists intake; `suggest` also names them in the reconcile report. The `decisions` mode governs the chain's use of decisions: `off` means checks are derived from acceptance criteria only and review selection ignores decisions; `observe` makes decisions with `scopes` sources for derivation and selection; `suggest` also lists, in the reconcile report, decisions in force that have no `scopes`.

## 3. Modes, presets and configuration

### 3.1 Modes

| Mode | Runs | Shown to | Blocks | Precedent (R5) |
| --- | --- | --- | --- | --- |
| `off` | no | nobody: no notice, no prompt, no data collected, not mentioned in any skill's next steps | no | ESLint `off`, GitHub ruleset Disabled |
| `observe` | yes, writes records | nobody in the conversation; visible in `delivery.py pipeline status` and when the user asks | no | Semgrep Monitor, ruleset Evaluate |
| `suggest` | yes | once per fingerprint per item, in the agent's final report; never as a question unless the "when to ask" rule applies anyway | no | Semgrep Comment, ESLint `warn` |
| `enforce` | yes | as `suggest` | yes, through the merge check (§8) — only for work created after `since` | Semgrep Block, SonarQube new code |

Not every mode applies to every stage. Only `merge_check` blocks; `intake` and `decisions` stop at `suggest`. `enforce` is valid for `checks`, `review_selection` and `merge_check`, and is effective only while `merge_check` is `enforce` (otherwise doctor reports a config error): `checks: enforce` makes MC-6 apply (new decisions and criteria in scope need a check); `review_selection: enforce` makes MC-1 apply (selected checks need a result); `signals` and `grouping` stop at `observe` (they never talk); `report` stops at `suggest`, because sending outside always needs a person's confirmation whatever the mode (§7). An invalid mode is a config error reported by `doctor`.

`enforce` binds only work created after the stage's `since`, an ISO date compared with records' `created_at` and with the first commit of a change (default: the date of the commit that turned it on): items, decisions and checks created later, and the diff of a change started later. Older work is reported at `suggest`, like a baseline (R2: ArchUnit freeze, ESLint bulk suppressions).

### 3.2 Presets

Presets ship with loome and are referenced by name and version. A version never changes after release; a new version may add stages, and a stage added in `@2` stays `off` for a project pinned to `@1`. `delivery.py pipeline status` says when a newer version exists and what it changes; a person edits the version. Nothing is raised to `enforce` by an upgrade.

| Stage | `minimal@1` | `standard@1` | `full@1` |
| --- | --- | --- | --- |
| `signals` | off | observe | observe |
| `grouping` | off | observe | observe |
| `intake` | off | observe | suggest |
| `decisions` | off | observe | observe |
| `checks` | off | suggest (drafts) | enforce |
| `review_selection` | off | suggest | enforce |
| `merge_check` | off | observe | enforce |
| `regression` | off | observe | suggest |
| `report` | off | suggest | suggest |

People's intake, decision recording and the capture loop run at every preset (§2).

### 3.3 Where the choice lives

```json
{"delivery": {"pipeline": {
  "preset": "standard@1",
  "stages": {
    "review_selection": {"mode": "off", "provider": "external"},
    "merge_check": {"mode": "enforce", "since": "2026-12-01"},
    "report": {"mode": "suggest", "destination": "origin"}
  },
  "checks": {"CK-1a2b3c4d": {"mode": "observe"}},
  "thresholds": {"group_count": 3, "group_sessions": 2, "window_days": 14}
}}}
```

- **Project layer** (`.loome/config/project.json`, committed): the team's choice; the only place that may set `enforce`.
- **Person layer** (env repo `environments/<env>.json`, key `delivery.pipeline.stages`): may only tighten — raise `signals` or `grouping` up to `observe`, and `regression` or `report` up to `suggest`, on that person's machine. It cannot raise `checks`, `review_selection` or `merge_check` (they write or block on shared records), cannot lower anything the project set and cannot set `enforce`. There is no personal exception (decided).
- **Consent to read sessions** (`delivery.pipeline.sessions`, person layer only, default `false`): the sources that read a person's own sessions (transcripts and the `signal` hook) run only where that person set it to `true`. For them the project's `signals` mode is a ceiling, not a switch. This is not an exception to "only tighten": it is the collection consent the user decided (own sessions, own machine, off by default on colleagues' machines), and it can only narrow what runs. Shared sources (`testrun`, review findings, decision conflicts, bot runs on the bot) follow the project mode. The owner's env repo sets it to `true` for their machine.
- **Environment profile** (`core/environments/<env>.json`): changes *how* `signals` collects (the bot and cloud read run output after the fact instead of hooks); never a mode.
- **Per check**: project config `checks.<alias>.mode` may only be *below* the `checks` stage's mode, so a noisy check runs on probation (§4.3) while its stage stays strict. A check's **effective mode** is the lower of the `checks` stage's mode and its own; MC-1 applies to it only when it is `enforce` and both `review_selection` and `merge_check` are `enforce`. The mode lives only in config, not on the record, so a project's choice is reviewed like any config change.
- **Resolution**: preset → project overrides → per-check (capped at the stage) → person (tighten only, capped at `suggest`). `delivery.py pipeline status` prints the result with where each value came from; every skill reads the enabled stages from it (or from the `next_actions` of other commands) instead of assuming the whole chain.

### 3.4 Silence when off

| ID | Passes when | When | Level |
| --- | --- | --- | --- |
| PS-1 | A stage in `off` appears nowhere in the agent's output: no "you could enable…", no question, no data written | always | Must-fix |
| PS-2 | `observe` results reach the conversation only when the user asks for status | always | Must-fix |
| PS-3 | A `suggest` finding is shown once per fingerprint per item, in the final report, not as a question | always | Must-fix |
| PS-4 | The only unprompted mention of the chain is one line from `pipeline status` / doctor after install or a preset change, listing stages and modes, shown once | install, upgrade | Suggestion |
| PS-5 | When a stage's provider is `external`, the agent reads its output and does not run the same work itself | always | Must-fix |

## 4. Records

### 4.1 Reused kinds

- **`testrun`** (shared core §4.2): the result of a `test` check is a testrun that `verifies` the item; the check links to the testrun alias in its result. No new run record.
- **`intake`** (private): groups past the threshold enter as `source: telemetry` (a new core source beside `CORE_SOURCES`), `ref: fp:<fingerprint>`, one item per fingerprint through the existing source+ref deduplication. Two additions: `fixed_in` (the subject version that closed it: the business commit or the loome fingerprint) and, in `intake add`, a branch that turns an item in `declined`, `duplicate` or `linked` (the states outside `OPEN_STATES`; `linked` with its work item done) back to `new` with a `regressed` history entry when the incoming event's version is newer than `fixed_in` (R3 §1.9). Problems from people and from signals stay one queue.
- **`decision`** (shared): unchanged, with the labels of the capture loop. Derivation needs `scopes`; the importer's gap (imported decisions have no `question`, `decision` or `scopes`, so DV-11 is inert on them, R3 §1.5) is fixed by migration step 2, and the checks stage fills `scopes` when it derives a check from a decision that has none (proposed in the draft, confirmed in its review).

### 4.2 The `check` kind (new, shared)

Prefix `ck`, alias `CK-<8 hex>` like every kind (`model.py` `alias_of`), plus the user's own `number` where a project numbers them; shared like `decision`: a check is project knowledge, reviewed and synced with the project repo. It is not private because it holds no raw signal text, only statements and links. A decision with `scope: person` is never a source: it stays a preference that the capture loop may propose as a rule. Fields:

| Field | Meaning |
| --- | --- |
| `kind` | `test` (an assertion in a test), `guard` (a mechanical rule that blocks an action or a commit: a permission rule, a hook, a lint or Semgrep rule), `rubric` (a review line that needs judgement) |
| `title`, `statement` | the pass condition, written as "passes when …" |
| `level` | `must-fix` or `suggestion`, as in the review rubrics |
| `when` | codes from test-rubric.md (P, D, R, M, V) and test-selection-rubric.md (C, S) |
| `derived_from` | links to decisions (`D-…`), acceptance criteria (`<item>.AC<n>`) or a signal group (`fp:<fingerprint>`); at least one |
| `source_rev` | the revision (content hash) of each upstream record when the check was derived or last confirmed |
| `scopes` | `<repo>:<glob>` list; by default the upstream's, may be narrower, never wider without the approval in §4.3 |
| `impl` | where it lives: the test alias or file; the rule file and rule ID; for a rubric, the review document and row ID |
| `oracle_evidence` | why we believe the check works: a red run (`TR-…` with `expect: fail`), a killed mutant (TA-7), or a guard's should-block / should-pass examples and their result |
| `status` | `draft`, `active`, `suspect`, `retired` |
| `counts` | `hit`, `acted`, `ignored`, `last_hit` |
| `approved_by`, `approval_words` | the independent review run, or the person and their words when a person had to approve |
| `retired_reason` | `superseded_by D-…`, `replaced_by CK-…`, `source_removed`, `obsolete` |

`baseline` and `exceptions` (R2) are left out of v1: `since` (§3.1) covers old work, and an exception is a decision that revises the source.

### 4.3 Lifecycle and counts

```mermaid
stateDiagram-v2
  [*] --> draft: derived (agent) or registered (person)
  draft --> active: independent review passes CD rubric, oracle evidence present, approval if required
  draft --> retired: review rejects
  active --> suspect: an upstream record's revision differs from source_rev, or it is revised, superseded or in conflict
  suspect --> active: re-confirmed, source_rev updated
  suspect --> retired: no longer holds; or a new check replaces it
  active --> retired: scope paths all removed, or replaced
```

- **Mechanical transitions** (reconcile, no agent): `source_rev` mismatch, `revises`, `supersedes` or `conflicts_with` on an upstream decision → `suspect`. A `suspect` check is reported, never blocks. Orphans (`derived_from` pointing to nothing live) are listed.
- **Judged transitions** (agent or person): `draft → active`, `suspect → active | retired`.
- **Who approves `draft → active`**: an independent review agent, not the one that wrote the check, judging it against the source's words (not against the code). A person must also approve (asking-the-user rule: shared configuration, framework-wide) when the check is a `guard` that changes permissions, hooks or always-on rules, or when its scope is the whole repo, several repos or loome itself (Q3 in §11, decided). That step is optional (the user's answer). 〔Agent's reading: `delivery.pipeline.person_approval` (project layer, default `true`); set to `false`, the independent review agent is the only approver.〕
- **Counts** are behavioural (R1: "effective false positive" = no positive action): a selected check that produced a finding is a `hit`; if the same change then touched the flagged lines or the finding was fixed, `acted`; if not and nobody wrote why, `ignored`. Passing checks are not hits.
- **Probation**: a check with `ignored / hit > 10%` over at least 10 hits, or unused for 90 days (not selected for any change; passing runs count as use), is proposed in the reconcile report for a lower mode, a rewrite or retirement. Lowering a project-set mode is a project config change, so it is proposed, not applied (the asking-the-user rule); the thresholds are Q1 in §11, decided as written.
- A check's own change takes effect after it merges (R1: Bugbot reads the base branch); a check created in the same change may run there as information, not as a gate.

### 4.4 What is deliberately not a record

- **Events and groups** are not store kinds (2026-11-27: "no separate entity"; R3 §1.2). Events are a local append-only log; groups are an index rebuilt from it.
- **Review findings** stay in the review's evidence, with a structured part (§5.3) that the signals stage reads.

### 4.5 Classification check (AGENTS.md)

- **`check` is not a `decision`**: a decision says what was chosen and why, in the user's words; a check is one verifiable consequence with an implementation and evidence, and one decision has many. It is not a rubric row either: rubric rows are generic and live in review documents; a check is project-specific, scoped and linked, and a `rubric` check points at the row it adds (`impl`).
- **Events are not intake**: intake holds requests someone acts on; events are raw observations, most never crossing a threshold (2026-11-27: no separate entity until then).
- **`reconciling-feedback` does not duplicate `triaging-intake` or `auditing-permission-prompts`**: triage decides on items already in intake, and stays the place where telemetry items are accepted or declined; the permission audit is one manual signal reader, which becomes a source of `permission` events (its classifier reused) rather than a second report. Reconcile is the only skill that runs the chain's maintenance.
- **No new top-level group**: commands go into `core/delivery-workflow/`, the event log into the state root's `local/`, host specifics into `adapters/<host>/`; `adapters/antigravity/` is a new package of an existing category, like `claude-code` and `codex`.

## 5. Signals: what is collected, and privacy

### 5.1 Sources

| Source | Read by | Live (with hooks) | After the fact (without) |
| --- | --- | --- | --- |
| tool errors | host adapter | `post_tool_use` (and the host's tool-failure event where it has one) | transcript reader |
| permission prompts | host adapter | the host's permission event where exposed | transcript reader (what `auditing-permission-prompts` does today) |
| "continue" nudges | none | none: recording them automatically was dropped (a short reply is usually an ordinary answer); `auditing-permission-prompts` lists candidates in its on-demand report for a model to review, and `nudge` events already stored are still read | none |
| user corrections | host adapter | none (no prompt hook) | transcript reader, interrupt events only (Claude Code, Codex); Antigravity records none |
| bot failures and thumbs | bot run dirs, `feedback.jsonl` | — | reconcile reads them |
| test regressions, flakes | `testrun` records | — | reconcile reads them |
| review findings | the review's structured findings | — | reconcile reads them |
| decision conflicts | `decision_check.py` | — | reconcile reads them |

### 5.2 Event shape, fingerprint, threshold

One JSON line per event in `<state-root>/local/feedback/events/<yyyy-mm>.jsonl`: `at`, `host`, `session`, `repo`, `kind` (`tool_error`, `permission`, `nudge`, `correction`, `bot_failure`, `test_failure`, `flake`, `review_finding`, `decision_conflict`), `fingerprint`, `subject_version` (loome fingerprint or business commit), and a short redacted `detail`. The fingerprint is a hash of the kind plus normalised, non-text features (tool name, error class, command head, rule ID, check ID). A group crosses the threshold at `group_count` events (default 3) from `group_sessions` sessions (default 2) within `window_days` (default 14); these are starting values, tuned like the rubric thresholds.

### 5.3 Structured review findings

A review that follows the reviewing-changes skill writes, beside its Markdown, one line per finding: rubric or check ID, `file:line`, level, `fixed_here: true|false`, `reusable: true|false`. `reusable` findings feed the checks stage as candidate checks; all findings feed the check counts (§4.3).

### 5.4 Privacy (decided: own sessions, own machine, fingerprints)

| ID | Passes when | When | Level |
| --- | --- | --- | --- |
| PV-1 | Only the person's own sessions on their own machine are read, and only where that person set `sessions: true` (§3.3); colleague machines read none by default | always | Must-fix |
| PV-2 | The event log holds fingerprints, counts and a redacted detail of at most 200 characters; secrets, tokens, emails, phone numbers and paths under home are replaced before writing | always | Must-fix |
| PV-3 | Raw transcript text is never copied into the store, the project repo, the env repo or an issue; it stays where the host wrote it | always | Must-fix |
| PV-4 | The event log is private local state: never synced to the env repo or the project repo; kept 90 days (the capture loop's retention for raw messages), then deleted | always | Must-fix |
| PV-5 | Nothing leaves the machine without a person confirming the exact draft (§7) | always | Must-fix |
| PV-6 | The bot and cloud environments collect only their own run output, never a person's transcripts | always | Must-fix |

## 6. Triggers and the reconcile skill

The work has two halves. A deterministic part needs no agent: read new transcripts, append events, rebuild groups, apply the threshold, mark `suspect` checks, detect regressions, find stalled chains (a decision with no check while `checks` is on; a merged item whose group has no `fixed_in`). An agent part needs judgement: draft checks, re-confirm suspects, prepare issue drafts, run the capture loop's batch. The deterministic part is `delivery.py feedback reconcile`; the agent part is the skill **`reconciling-feedback`**, which calls it first and works from its `next_actions`.

**Trigger.** Decided: a trigger, not a new runner. When a project first enables a stage that needs reconcile, the skill asks the user which trigger to set up and prints the exact commands; it sets nothing up by itself.

| Trigger | Command printed for the user | Coverage |
| --- | --- | --- |
| machine schedule (macOS launchd / cron) | a `launchd` plist or crontab line that runs `delivery.py feedback reconcile` (deterministic only) and, optionally, a headless host session (`claude -p`, `codex exec`, `agy -p --output-format stream-json`) that runs the skill | everything on that machine; the agent half only if a headless host is allowed |
| host schedule (a Claude Code scheduled task or routine) | the task text "run the reconciling-feedback skill" | the agent half; runs where the host runs |
| person's input | "run reconciling-feedback" in a session, or the bot's command | on demand |
| session start (accelerator) | none: the `session-rules` hook prints one line when `pipeline status` says items await review (the capture loop's notice) | a nudge, not a trigger |

Without any trigger the chain still advances when a person runs the skill; reconcile is idempotent (store op-ids), so running it late loses nothing but time.

## 7. Feedback issues to the harness project

Decided: problems found by signals go by default to the issue tracker of the GitLab or GitHub project the harness was cloned from, and every issue is a draft a person confirms before it is sent.

- **Destination** (`delivery.pipeline.stages.report.destination`, default `origin`). For loome problems: the install source checkout's `origin` (GitHub, with the GitLab mirror as the alternative push URL). 〔Agent's extension of the user's words: a problem in a user extension goes to the repo that extension was installed from (`extensions.json` `source`).〕 A project may set its own tracker; `"local"` keeps everything as intake.
- **Which problems.** Groups whose events point at the harness (loome commands, hooks, skills, rules, permission rules), not business code. Business problems stay in the project's intake.
- **Draft.** `delivery.py feedback draft <fp>` writes a Markdown draft in the state root: title, kind, fingerprint, counts, hosts, loome fingerprint and version range, the redacted details, and the fields the user's skills declare. 〔Agent's reading of "with info I added in skills": a skill (the user's own or loome's) may declare, in its rubric, fields to add to its feedback drafts — for example the ext-feedback skill's context — and the draft fills them; no raw transcript text.〕
- **Send.** The agent shows the draft and asks; on the person's yes, `delivery.py feedback send <fp>` files it with the host's CLI (`gh issue create` / `glab issue create`) or MCP connector and records the link on the group. Without a tracker CLI or a valid token it returns `action: gui` with a prefilled new-issue URL instead of failing; the agent files it in the browser and `feedback record` stores the link. An existing link means the next occurrence is added as a comment draft, also confirmed. `report` can never send unconfirmed (§3.1).

## 8. The local hard check before merge

Decided: the hard check runs locally; it goes into a business repo's CI only when the user allows it or the repo already has CI that can run it.

**What it checks** (`delivery.py checks verify --diff <base>`; rubric MC, mechanical except where marked):

| ID | Passes when | When | Level |
| --- | --- | --- | --- |
| MC-1 | Every `active` check selected for the diff whose effective mode is `enforce` (§3.1) has a result in this change: `guard` → its rule ran and passed; `rubric` → the independent review recorded a verdict for its row; `test` → a passing `testrun` recorded at the head commit (red-then-green for a bug; Q2, decided) | M | Must-fix |
| MC-2 | No must-fix finding from an enforced check is open, unless a decision recorded for this change waives it with a reason | M | Must-fix |
| MC-3 | `unmapped` changed paths are listed and handled as SEL-7 | M | Must-fix |
| MC-4 | Suspect checks and checks on probation are listed and do not block | M | Must-fix |
| MC-5 | The verdict, the selected checks and their results are written to the item's gate evidence (`checks` key), so the gate and a later reconcile can read them | M | Must-fix |
| MC-6 | With `checks: enforce`: each decision created after `since`, and each acceptance criterion of an item created after `since`, whose scopes meet the diff has an `active` check, or a recorded reason why none is possible (`manual`) | M | Must-fix |

When the stage is `observe`, the verdict is recorded as "would have blocked" and shown nowhere; at `suggest`, failures are listed in the final report.

**Where it runs.**
1. **Driver (all hosts):** the development and following-development-process skills call `checks verify` before a merge, as their flow graph's last node before "merge".
2. **Accelerator (hooks):** the existing `commit-gate` pre-tool-use hook, which today inspects only `git commit`, learns to recognise a merge into or a push to the main branch (new work, migration step 7), runs `checks verify` then, and blocks on failure. Where loome is installed at repo level, the git `pre-push` hook does the same.
3. **Backstop:** reconcile flags a merge to main without a passing verdict (when `merge_check` is `enforce`) as a stalled chain and opens an intake item.
4. **CI (opt-in only):** a job template that runs the same command, added only on the user's request or into an existing pipeline.

This adds no gate on test runs to projects that did not choose `enforce` for `merge_check`; at `minimal@1` and `standard@1` the 2026-11-28 decision is unchanged. Under `enforce`, MC-1 requires recorded test runs (Q2, decided).

## 9. Agent rubrics for the new skill work

Written as rubrics (AGENTS.md); they go into the `reconciling-feedback` skill and the reviewing-changes references when built.

**CD — deriving a check**:

| ID | Passes when | When | Level |
| --- | --- | --- | --- |
| CD-1 | The kind follows the cheapest reliable form: a `test` when the rule is an assertion on behaviour; a `guard` when it must stop an action; a `rubric` only when it needs judgement | D, R, C | Must-fix |
| CD-2 | The statement is traceable to the source's words (`user_words` or the AC text) and adds no rule the source does not contain | D, R, C | Must-fix |
| CD-3 | `scopes` are no wider than the source's; a wider scope is flagged for approval (§4.3) | D, R, C | Must-fix |
| CD-4 | Oracle evidence is present: a red run before the fix, a killed mutant, or for a guard at least one should-block and one should-pass example run | D, R, C | Must-fix |
| CD-5 | A rubric check gives one example that should be reported and one that should not | D, R, C | Must-fix |
| CD-6 | Before adding, existing checks in the same scope are searched; a near-duplicate is merged into the existing one instead | D, R, C | Suggestion |
| CD-7 | The reviewer of the draft is not its author and judges it against the source, not against the implementation | D, R, C | Must-fix |

**RC — a reconcile run**:

| ID | Passes when | When | Level |
| --- | --- | --- | --- |
| RC-1 | `feedback reconcile` ran first and the run works only from its `next_actions` and the enabled stages | C | Must-fix |
| RC-2 | Each group past the threshold became an intake item or was attached to an existing one (same fingerprint); groups with `route: audit` (`permission`) are left to the permission audit and open no item | C | Must-fix |
| RC-3 | Each `suspect` check was re-confirmed, rewritten as a new check, or retired with a reason | C | Suggestion |
| RC-4 | The report to the person contains only decisions and drafts to confirm, grouped, each with a recommendation; nothing about stages that are off | C | Must-fix |
| RC-5 | Nothing was sent outside and no config was changed without the person's confirmation in this run | C | Must-fix |

## 10. Hosts

Hooks only accelerate; every stage has a degraded path (R4). Hook events are loome's common names (`install/loome_install/pointers.py` `COMMON_EVENTS`), mapped by each host adapter; the one new pointer is `signal` (post-tool-use and user-prompt-submit, append-only); `commit-gate` gains a `checks verify` branch.

| Accelerator | Claude Code | Codex | Antigravity (`agy`) | Without hooks |
| --- | --- | --- | --- | --- |
| session-start notice (capture loop, pending reviews) | `SessionStart` | `SessionStart` (trusted hooks) | `SessionStart` (`injectSteps`) | the router's always-on rules tell the agent to run `pipeline status` at the start of chain-related work |
| pre-merge block (`commit-gate`) | `PreToolUse` Bash, exit 2 | `PreToolUse`, deny | `PreToolUse` on `run_command`, `decision: deny` | the skill's flow graph calls `checks verify`; reconcile backstop |
| live events (tool errors, corrections) | `PostToolUse`, `PostToolUseFailure`, `UserPromptSubmit` | `PostToolUse`, `UserPromptSubmit` | `PostToolUse` (failures in its `error` field); no prompt-submit event — `PreInvocation` carries `lastUserInput` before each model call | transcript reader at reconcile |
| permission-prompt events | `PermissionRequest` / `Notification` | `PermissionRequest` | none found; transcript reader | transcript reader |
| transcript reader | exists (`adapters/claude-code/transcripts/`) | exists (`adapters/codex/transcripts/`) | exists (`adapters/antigravity/transcripts/`): reads both `~/.gemini/antigravity/brain/<conversationId>/.system_generated/logs/transcript.jsonl` (App) and `~/.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/transcript.jsonl` (CLI, matching the hook input's `transcriptPath`) | — |

Antigravity facts (verified 2026-11-30 against Google's docs, `antigravity.google/docs/hooks.md` and `docs/cli/headless.md`, and the copies bundled with `agy` 1.5.20 under `~/.gemini/antigravity-cli/builtin/skills/agy-customizations/docs/`; empirically tested 2026-12-01 against installed `agy 1.5.20`): hooks are command handlers in `.agents/hooks.json` (project) or `~/.gemini/config/hooks.json` (user), JSON on stdin and stdout, 30-second default timeout; events `SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation`, `PostInvocation`, `Stop`, with no session-end event (`Stop` fires every turn); rules from `AGENTS.md` and `GEMINI.md` walking up to the repo root, plus `.agents/rules/`; skills in `.agents/skills/<name>/SKILL.md` and `~/.gemini/config/skills/`. Confirmed empirically with `agy 1.5.20 -p`: (1) `-p` writes cleanly to non-terminal piped stdout in both `--output-format text` and `--output-format stream-json` (NDJSON events starting with `{"event":"init",...}`); (2) hooks in workspace `.agents/hooks.json` fire in `-p` mode in both output formats; (3) CLI transcripts are written at `~/.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/transcript.jsonl` (matching `transcriptPath` in hook stdin).

`doctor` reports per host whether the chain runs **live** (hooks mapped and trusted) or **degraded** (reconcile only), and when reconcile last ran. The Antigravity adapter package `adapters/antigravity/` provides the pointers, rules file rendering, `PostToolUse` signal bridge, and transcript reader required by §10's row.

## 11. Questions for the user

All four are answered (decisions.md, "2026-11-30 (automatic feedback chain: the open design questions)"): the user accepted each recommendation; for Q3 the person-approval step is optional (`person_approval`, §4.3).

| # | Question | Recommendation | Why |
| --- | --- | --- | --- |
| Q1 | Probation thresholds: a check is proposed for a lower mode, a rewrite or retirement when its ignored rate is over 10% (at least 10 hits) or it is unused for 90 days? (That it is only proposed, never applied, already follows from the asking-the-user rule.) | **Yes, as starting values** | Tricorder's and Copilot Memory's order of magnitude (R1); tuned after a trial |
| Q2 | Framework-wide. Under `merge_check: enforce` only, may MC-1 require a recorded passing `testrun` for each enforced `test` check? This narrows the 2026-11-28 "no mechanical gate on test runs" for projects that opt in; `minimal` and `standard` keep that decision unchanged | **Yes, only under enforce** | A team that chose enforce asked for a hard check; without a recorded run, a `test` check cannot be verified mechanically |
| Q3 | Framework-wide. Which checks need a person's approval before `active`: guards on permissions, hooks or always-on rules, and checks scoped to a whole repo, several repos or loome itself; path-scoped tests and rubric rows need only the independent review agent? | **Yes** | Matches the asking-the-user rule (shared configuration) and R1's practice: small scope auto, large scope approved |
| Q4 | Which preset does loome's own repo use (`dev/loome-project.json`): `standard@1` now and `full@1` after the checks have a month of hit data? | **`standard@1` now** | `full` would block loome merges on checks that have no probation data yet |

## 12. Migration steps

Each step is its own work item with tests, under the development process; steps 1–4 are independent of each other.

1. **Pipeline config.** `delivery.pipeline` parsing, presets `minimal@1`/`standard@1`/`full@1` as data files in `core/delivery-workflow/config/`, the resolution rules of §3.3 including the person-layer key and `sessions` consent in the env repo, `person_approval` (§4.3), `delivery.py pipeline status`, doctor's checks for invalid modes and its live/degraded line per host (§10). No behaviour changes: at `minimal@1` every chain stage is off, and people's intake, decision recording and the capture loop run as today.
2. **Importer and decision scopes.** The iteration-record importer writes `question` and `decision`; `scope_aliases()` generalised to decisions so DV-11's `--path` works (R3 §1.5, §1.8).
3. **Signals and regression.** Event log, redaction, fingerprints and the 90-day deletion (PV-4); the transcript readers emit events; `signals import|group`; `intake` gains the `telemetry` source, `fixed_in` and the `regressed` reopen. The `signal` hook pointer and the common events `permission_request` and `post_tool_use_failure` where hosts have them.
4. **Structured findings.** The review writes its findings lines (§5.3).
5. **The `check` kind.** Store kind, `checks add|select|record|verify`, the lifecycle's mechanical transitions, counts. `testing.py` accepts decisions as tokens, so `[D-…]` names a test (R3 §1.6).
6. **Reconcile.** `feedback reconcile` and the `reconciling-feedback` skill with rubrics CD and RC; trigger commands for launchd, cron and host schedules; the `session-rules` notice (PS-4 and the capture loop's pending reviews) and the router line for hosts without hooks (§10).
7. **Merge check.** `checks verify` in the development skills' flow graphs; merge and push detection in `commit-gate`; the repo-level `pre-push`; MC rubric; the CI template (documentation only).
8. **Report.** `feedback draft|send`, destination resolution, skill-declared fields.
9. **Antigravity adapter**, after the hook facts in §10 are verified on the user's machine.
10. **Switch loome to `standard@1`** (Q4, decided) and the workspace project to `minimal@1` explicitly, then raise it stage by stage as the team decides.

## 13. What would make this design wrong

- **Modes multiply the paths to test.** If skills cannot reliably read `pipeline status` and keep quiet about off stages, PS-1 fails in practice; then the stage list is too long and should collapse into fewer stages.
- **Fingerprints group badly.** If one group mixes unrelated problems, or one problem spreads over many fingerprints, the threshold is meaningless; the fingerprint features (§5.2) need redesign before telemetry intake is trusted.
- **Derived checks are weak or circular.** If `oracle_evidence` is routinely a red run that proves nothing about the source's intent, CD-4 is not enough and checks need mutation evidence by default.
- **Nobody runs reconcile.** If no trigger is set up and nobody runs the skill, the backbone exists only on paper; the session-start notice then has to carry more of the load.
- **Issues get no answer.** If confirmed drafts pile up unanswered at the harness project, `report` should default to `local` and the destination become opt-in.
