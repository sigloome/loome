# Generic input collection, sedimentation, and external handoff layer

**Status: decided 2026-12-01 (D1–D11 confirmed), ready for staged implementation.** Every architectural decision (D1–D10) and the benchmark-gated delivery partition (D11) are confirmed. Deterministic infrastructure (Track A) proceeds directly to work items with tests; uncertain or research-recommended pipelines (Track B) must survey feasible variants, implement competing pipelines, and select the production approach by benchmark score (§10). Drafted 2026-12-01.

**Codebase baseline.** Verified against `loome` `main` (`2d6f0cd`), which already ships:
- Automatic Feedback Chain (AFC) Steps 1–10: `core/delivery-workflow/{pipeline,signals,checks,feedback,findings}.py`, `core/hooks/{signal_hook,pre_push_check,session_rules}.py`, `core/skills/reconciling-feedback/SKILL.md`, and `dev/loome-project.json` on `standard@1`;
- Decision stages (`feat/decision-stages`, merged on `main`): `STAGES` (`prototype | dev | online`), `branch_stage()`, `derive_stage()`, and `validate()` in `core/store/model.py`; immutable stage updates and monotonic `promotes` link validation in `core/store/ops.py`; legacy migration in `core/store/migrate_stage.py`.

**Builds on, does not redefine.**
- [automatic-feedback-chain.md](automatic-feedback-chain.md): opt-in stage contracts, modes (`off | observe | suggest | enforce`), versioned presets, the `check` store kind, privacy rules (`PV-1`–`PV-6`), silence rules (`PS-1`–`PS-5`), and rubrics `CD`, `RC`, and `MC`.
- [shared-engineering-core.md](shared-engineering-core.md): shared verification loop, `testrun` records, `review_gate`, and the `dev/bench/` runner adapter port.
- [principles.md](../principles.md): P1 (runs anywhere, configured once) and P2 (does the work; asks only for decisions).
- [decisions.md](../decisions.md) (loome decision records): "2026-11-30 (split decisions by stage: prototype, dev, online)" and "2026-11-30 (records synced into the env repo and the project repo)".
- [decisions.md](../decisions.md) (loome decision records): "2026-12-01 (automatic feedback chain: default agent cronjob trigger and rollout)"; [decisions.md](../decisions.md) (loome decision records): "2026-11-30 (unified intake: absorb to-dos, direct chore completion, lineage and dependencies)".
- [decisions.md](../decisions.md) (loome decision records): "2026-11-30 (decision labels and the capture loop)" and "2026-12-01 (harness forbids enumerating natural-language copy)".
- [decisions.md](../decisions.md) (loome decision records): paired-t / BCa CI statistics, pre-registered manifests, hybrid deterministic + calibrated rubric LLM-judge grading, and the benchmark-gated harness design rule (D11).

## 1. Summary and diagnosis

Today `loome` has strong single-purpose primitives, but for the general problem of **"collect all valuable inputs -> sediment into the cheapest durable form -> hand off external work safely"**, three disconnected silos have emerged:

1. **Decision capture silo (`core/hooks/capture_ledger.py`, `core/decisions/{ledger,review,record}.py`, `reviewing-decisions`):** captures only hooked user turns into `<state-root>/capture/ledger.jsonl` and writes only `decision` records (`preference_rule` produces plain prose with no structured writer to `loome-env`). It skips bot runs (`is_bot_environment()`), misses agent-discovered pitfalls and doc drift, and has major host blind spots (Antigravity skips `capture-ask` and `capture-stop` and lacks a `user_prompt_submit` mapping; Codex skips `capture-ask`).
2. **Automatic Feedback Chain silo (`core/delivery-workflow/{signals,checks,feedback,findings}.py`, `reconciling-feedback`):** collects 9 high-frequency friction `KINDS` into `<state-root>/feedback/events/<yyyy-mm>.jsonl` and groups them with `DEFAULT_THRESHOLDS` (`group_count: 3`, `group_sessions: 2`, `window_days: 14`). Single-occurrence, high-value root causes (e.g., build-cache corruption, environment mismatches, missing permissions) never cross the threshold. External reporting (`is_harness_group()` and `send_issue()`) is restricted to `loome` or user-extension issues via `gh`/`glab`.
3. **Intake, sync, and channel silo (`intake.py`, `install/loome_install/sync.py`, `core/channel/port.py`, `adapters/dingtalk/channel/outbound.py`):** `intake` is built for actionable work items rather than runbooks, rules, or external blockers; `sync.py` merges structured host configs (`confmerge`) and split JSONL store exports (`records.loome.jsonl` / `.loome/records.loome.jsonl`) without guarding context-injection budgets or bridging host-native memories; `OutboundPipeline` (`polish -> sanitize`) is not exposed as a confirmed external handoff adapter.

### 1.1 Confirmed decisions (D1–D11)

| ID | Topic | Confirmed decision | Section |
| --- | --- | --- | --- |
| **D1** | Architecture placement | Extend AFC and decouple pluggable adapters inside `core/`; no parallel store or second inbox. | §2 |
| **D2** | Unprocessed input staging | Machine-local private staging queue `<state-root>/observations/queue.jsonl` (`PV-1` compliant, 90d retention). | §3.1 |
| **D3** | User-facing skill entry | Hybrid C+D+E: heavy logic in `delivery.py`, in-flow closeout in `development-workflow`, thin Hub-and-Spoke user entry (`triaging-intake` + upgraded thin `reconciling-feedback` loading `references/*.md` via `--scope`/`mode`; `reviewing-decisions` kept as a thin compatibility alias); strict `SKILL.md <= 200 lines / 8,000 chars`. | §7.2 |
| **D4** | External handoff & HITL | Strict privilege separation (`safe-outputs` + typed HITL): automatic collection and drafting, mandatory human `--confirm` + SHA-256 + trust-zone redaction + allowlist on all external sends; cascading fallback `PatchMR -> Issue -> Message`. | §6 |
| **D5** | Personal rules & budget guard | Structured `loome-env` config draft writer + context-injection budget guard (`Check > On-Demand Indexed Docs > Rules`), protecting `session_rules.py` (`BUDGET = 9000` chars / `TOKEN_BUDGET = 2450`) and host truncation limits. | §5.3 |
| **D6** | Cross-host coverage | Fix `adapters/antigravity/` hook parity (`PreInvocation`, `stop`, `ask_question`) plus an always-on cross-host incremental transcript scanner fallback (Claude Code, Codex, Antigravity, Bot, subagents). | §3.2 |
| **D7** | Decision lifecycle & squash | Core store/delivery owns schema and deterministic gates (required `decided_by` on `decided` records, Stage-1 cross-stage scope pre-filter, `decisions promote`, MADR/OpenSpec fields, pre-push and manual `decisions squash`); sedimentation/review hooks Stage-2 semantic conflict detection (`conflicts_with` -> existing `checks.py` `suspect` marking) and closeout/cron sweeps. | §8 |
| **D8** | Scheduled & in-flow triggers | Read-only `/schedule` Agent Cronjob producing one consolidated batch digest + closeout checkpoints in `development-workflow`. | §7.1 |
| **D9** | Document placement | Framework specification lives as this English RFC in `loome/docs/design/`; cross-repo project research stays in the project workspace. | — |
| **D10** | AssetHealth & retirement | Unified lifecycle (`draft -> active -> suspect \| probation \| shadow_demoted -> retired`) across checks, on-demand docs, and prompt rules: dual-source multi-agent read telemetry (Transcript primary including Codex shell-read parsing + Hook accelerator + idempotent `dedup_key` + Git anchor drift), Sidecar Asset Registry for zero-invasion Stock onboarding (`baseline_commit`, cold-start protection `max(baseline_at, telemetry_enabled_at)`) + Incremental tracking, and 4-signal prompt rule evaluation. | §9 |
| **D11** | Benchmark-gated delivery | Explicitly partition every component into **Track A** (deterministic plumbing, direct implementation) and **Track B** (uncertain / research-recommended pipelines: must survey variants, implement competing pipelines, build/extend real-scenario benchmarks, and pick the production winner strictly by benchmark score). | §10 |

### 1.2 Compliance with the natural-language copy rule

Per `docs/decisions.md` (loome decision records) ("2026-12-01 (harness forbids enumerating natural-language copy)"), no new module specified in this RFC may introduce hardcoded natural-language phrase lists, keyword sets, or prose-matching regexes to classify or gate free text. Deterministic code enforces only structural schemas, identity/role checks, explicit protocol syntax (CLI flags, record IDs, git refs, shell command grammar), secret/PII redaction patterns, and verbatim containment checks. Semantic classification, deduplication, conflict judgement, and prose consolidation are delegated to rubric-guided LLM passes evaluated under Track B benchmarks (§10).

## 2. Five-layer decoupled architecture (D1)

The design unifies existing capture, signal, intake, sync, and channel primitives into five decoupled layers without inventing a second data store or duplicating inbox semantics.

```mermaid
flowchart LR
    subgraph L1["1. Unified Collectors (Read / Emit)"]
        C1["Capture (Hooks + Cross-host Transcripts + Bot/Subagents)"]
        C2["Agent Observation CLI (delivery.py observe add)"]
        C3["AFC Signals (signals.py: 9 KINDS + Bot/Sync)"]
        C4["Drift & Backlog (Doc/Check Staleness + Native Memories)"]
    end

    subgraph L2["2. Private Staging & Routing Engine"]
        BUF["Local Private Staging (observations/queue.jsonl + capture + signals)"]
        DEDUP["Deterministic Pre-filter + Ownership & Cheapest-Form Router"]
        BUF --> DEDUP
    end

    subgraph L3["3. Local Target Writers"]
        W1["Store Writer (decision / intake / check / release)"]
        W2["Project Docs Writer (Runbooks / Errata / Index + doc_size)"]
        W3["User Config Writer (loome-env Draft + 9k Budget Guard)"]
    end

    subgraph L4["4. External Outbound Handoff (core/handoff)"]
        POL["Hard Gates: Redaction + Allowlist + SHA-256 + --confirm"]
        A1["PatchMRAdapter"]
        A2["IssueAdapter (gh / glab / internal tracker)"]
        A3["MessageAdapter (via core/channel/port.py)"]
        POL --> A1
        A1 -. "fallback" .-> A2
        A2 -. "fallback" .-> A3
    end

    C1 & C2 & C3 & C4 --> BUF
    DEDUP -->|"Actionable / Decision / Check"| W1
    DEDUP -->|"Scoped Runbook / Errata"| W2
    DEDUP -->|"Personal Rule / Skill"| W3
    DEDUP -->|"Upstream / External Owner"| POL
```

Layer 5 (workflow triggers and Hub-and-Spoke skill entry, §7) orchestrates when Layers 1–4 run without duplicating their logic.

### 2.1 Component placement and classification check (`AGENTS.md`)

| Component | Strategy | Location | Rationale (classification check) |
| --- | --- | --- | --- |
| Observation staging queue & CLI | Extend existing category | `core/delivery-workflow/observations.py`, `delivery.py observe` | Fits alongside `signals.py` and `intake.py` in `core/delivery-workflow/`; private local JSONL log (like `feedback/events/`), not a new store kind. |
| Unified digest & routing engine | Extend existing module | `core/delivery-workflow/feedback.py` (`reconcile` / `digest`) | Extends the existing deterministic reconciliation backbone rather than creating a parallel orchestrator. |
| AssetHealth & sidecar registry | Extend existing category | `core/delivery-workflow/assets.py`, `delivery.py assets` | Generalizes `checks.py` probation (`evaluate_probation()`) across checks, docs, and rules; keeps private telemetry in `<state-root>/telemetry/`. |
| Decision lifecycle extensions | Extend existing modules | `core/store/{model,ops}.py`, `core/delivery-workflow/{decision_check,delivery}.py` | Core store/delivery already owns `stage`, `promotes`, `conflicts_with`, and `decision_check.py`. |
| External handoff abstraction | New decoupled port in `core/` | `core/handoff/` + transport implementations in `adapters/*` | Generalizes `feedback.py` (`draft_issue`/`send_issue`) and `core/channel/port.py` (`OutboundPipeline`) into one tool-neutral handoff layer. No existing `core/` package owns multi-channel confirmed external delivery (`Issue` + `Message` + `PatchMR`). |
| `loome-env` config draft writer | Extend existing installer/sync | `install/loome_install/` (`config_draft.py` / `loome.py`) | `install/loome_install/` already owns person-layer extensions, `sync.py`, and env-repo layout. |
| Host hook parity & transcript readers | Extend existing host adapters | `adapters/{antigravity,codex,claude-code}/` | Tool-specific hook bridges and transcript formats remain strictly inside `adapters/<host>/`; core names no host tool. |

## 3. Layer 1: Unified input collection and cross-host parity (D2, D6)

### 3.1 Private staging queue (`<state-root>/observations/queue.jsonl`, D2)

Unprocessed discoveries must never land directly in shared git repositories or pollute `intake`. All non-friction explicit inputs converge into a private, machine-local append-only log at `<state-root>/observations/queue.jsonl` (directory mode `0700`, file mode `0600`, opened with `O_NOFOLLOW`, rejecting symlinks, 90-day automatic pruning aligned with `signals.py` `RETENTION_DAYS = 90` and `PV-4`).

Each JSONL record uses a uniform staging envelope:

| Field | Values / shape | Purpose |
| --- | --- | --- |
| `id` | `obs-<uuid7>` | Stable local identifier for promotion, batching, and cursor tracking. |
| `source` | `capture \| observation \| signal \| drift \| intake` | Collector origin. |
| `kind` | `decision_candidate \| pitfall \| doc_gap \| config_rule \| blocker \| upstream_bug \| work_item` | Coarse structural category for deterministic pre-routing. |
| `summary` | Redacted concise text (no raw secrets/tokens; scanned by `signals.find_sensitive_data()`) | Human-readable finding description. |
| `evidence_ref` | Commit SHA, session ID, file path, testrun alias, or doc anchor | Traceability back to the originating run without copying raw transcripts (`PV-3`). |
| `repos`, `scopes` | `["<repo>"]`, `["<repo>:<glob>"]` | Scoping for ownership routing, dedup, and anchor binding. |
| `suggested_owner` | `personal \| project \| framework \| external` | Initial ownership tier hint (verified in Layer 2). |
| `severity` | `low \| medium \| high \| blocker` | Ordering inside consolidated digests. |
| `status` | `pending \| batched \| promoted \| dropped` | Local staging lifecycle. |
| `fingerprint` | 12-hex SHA-256 over normalized structural features | Deterministic dedup and suppression-ledger lookup. |
| `created_at` | ISO-8601 UTC timestamp | Ordering and 90-day retention pruning. |

### 3.2 Four collector feeds and cross-host parity (D6)

| Feed | Current gap on `main` (`2d6f0cd`) | Target design |
| --- | --- | --- |
| **1. Capture & cross-host transcripts** | `adapters/antigravity/pointers.json` maps only 4 events (`session_start`, `pre_tool_use`, `post_tool_use`, `stop`) and skips `capture-ask` and `capture-stop`; `hook_bridge.py` lacks `PreInvocation` (`lastUserInput`), `ask_question` -> `AskUserQuestion`, and `stop` reply forwarding. `adapters/codex/pointers.json` skips `capture-ask`. `core/hooks/capture_ledger.py` skips bot environments via `is_bot_environment()`. | **(a) Antigravity hook parity (Track A):** map `PreInvocation` (`lastUserInput`) -> `user_prompt_submit` (`capture-prompt`; the former `signal-prompt` hook was removed with automatic nudge recording); map `ask_question` -> `AskUserQuestion` in `_translate_tool()` and enable `capture-ask`; forward assistant tail text on `stop` and enable `capture-stop`; preserve `PostToolUse` error translation. **(b) Always-on cross-host transcript scanner fallback (Track A cursor + Track B parsing):** extend the existing `adapters/*/transcripts/transcripts.py` port (Claude Code main + `subagents/*.jsonl`, Codex `rollout-*.jsonl`, Antigravity App & CLI `transcript.jsonl`, and bot `runs/*/session.jsonl`) with per-file `(host, path) -> offset/step_cursor` incremental scanning so hooks only accelerate and never gate recall (`PV-1` / `PV-6` enforced). |
| **2. Agent Observation CLI** | No one-shot CLI for agent-discovered root causes, doc errata, or external blockers; single-occurrence findings never cross AFC's `3 events / 2 sessions` threshold. | Add `delivery.py observe add --kind <kind> --summary "…" [--repo <r> --scope <r:glob> --owner <tier> --evidence <ref> --severity <lvl>]` (plus `observe list`, `observe drop`). Skills (`development-workflow`, `reviewing-changes`) instruct agents to log cross-session pitfalls, doc gaps, and external blockers on the spot with zero interruption. |
| **3. AFC Signals** | Collects 9 `KINDS` (`signals.py`) and optional `<state-root>/bot/feedback.jsonl`; does not ingest bot `outcome.json` failures or `sync.py` `confmerge` conflicts. | Keep `signals.py` high-frequency grouping unchanged (`3 / 2 / 14d`); add deterministic collectors for bot non-`done` outcomes and `loome sync` config merge conflicts. |
| **4. Drift & backlog sweep** | `checks.py:sync()` tracks upstream decision drift on `check` records only; no sweep for stale docs, stale `intake` items, or host-native memory additions. | Add deterministic drift collectors: Git anchor drift on registered docs (§9.1), stalled `intake` items, and read-only diffs against host-native memories (e.g., Claude `MEMORY.md`, Codex `~/.codex/memories/`) staged as `config_rule` candidates rather than auto-merged. |

## 4. Layer 2: Staging, routing, and cheapest durable form (D1, D5)

Layer 2 runs in two stages during closeout or digest sweeps: deterministic pre-filtering first (zero LLM cost), followed by a read-only rubric-guided routing pass (Track B benchmark-gated, §10).

### 4.1 Three ownership tiers

Every staged item is assigned one ownership tier before target selection, preventing cross-machine and team-vs-personal contamination:

| Tier | Scope of knowledge | Destination | Visibility / sync |
| --- | --- | --- | --- |
| `personal` | Working style, personal tool permissions/MCP, personal skills, personal shortcuts | User's `loome-env` (via structured config draft + `loome sync`) | Private to the user across machines; never committed to a project repo. |
| `project` | Product/technical decisions, business-repo pitfalls, local-dev runbooks, repo registry, derived checks, actionable follow-up work | Project `core/store` (`.loome/records.loome.jsonl`) and tracked project docs | Shared with teammates via the project repository. |
| `framework / external` | `loome` core bugs/enhancements, installed extension defects, upstream dependency bugs, issues owned by other teams/admins | Layer 4 `OutboundHandoff` (`core/handoff/`) | Leaves the local machine only through G1–G4 hard gates (§6.3). |

### 4.2 Cheapest durable form routing priority

To prevent always-on rule bloat and turning `intake` into a junk drawer, Layer 2 routes each item to the **cheapest durable form** that reliably preserves its value:

```mermaid
flowchart TD
    Q1{"Enforceable as a deterministic test, guard, or hook?"}
    Q1 -- "yes" --> T1["Check (test / guard / rubric) or Hook"]
    Q1 -- "no" --> Q2{"Actionable new work item, bug, or follow-up chore?"}
    Q2 -- "yes" --> T2["Work Item (delivery.py work-item add)"]
    Q2 -- "no" --> Q3{"Irreversible or multi-option product/technical/process choice?"}
    Q3 -- "yes" --> T3["Decision (core/store + optional ADR)"]
    Q3 -- "no" --> Q4{"Scoped troubleshooting fact, runbook, or doc erratum?"}
    Q4 -- "yes" --> T4["On-Demand Project Doc (+ anchors & index.md)"]
    Q4 -- "no" --> Q5{"Short (<10 lines) cross-file standing behavioral rule?"}
    Q5 -- "yes" --> T5["Rule / Skill (loome-env or .loome/config/rules.md, budget-guarded)"]
    Q5 -- "no" --> T6["Drop / keep in session log only"]
```

### 4.3 Cross-target deduplication and rejection suppression

1. **Deterministic pre-dedup (Track A):** match incoming `fingerprint` against open `intake` items (`source+ref`), active `check` records, active `decision` questions, and `<state-root>/observations/suppression.jsonl`. Any proposal previously marked `reject` by the user enters a suppression cooldown (default 30 days, or cleared early if its bound anchor path changes in git) with the recorded rejection reason preserved.
2. **Semantic dedup & routing (Track B):** a read-only routing pass inspects compact target indexes (`index.md`, active decision titles/scopes, active checks) and classifies each candidate into one of five actions: `create`, `append`, `update`, `supersede`, or `drop_duplicate`.

## 5. Layer 3: Local writers and context-injection budget guard (D5)

### 5.1 Store writer

Reuses existing deterministic store writers (`core/decisions/record.py`, `core/delivery-workflow/intake.py`, `core/delivery-workflow/checks.py`) without bypassing validation. Decisions enforce `decided_by` and `stage` invariants (§8.2); checks enter `draft` and obey rubric `CD` (`CD-1`–`CD-7`) and optional `person_approval`.

### 5.2 Project docs writer

Writes or updates scoped runbooks, errata, and index entries under tracked project documentation directories:
- Supports structured YAML frontmatter (`module`, `symptoms`, `root_cause`, `anchors`, `verified_commit`, `verified_at`, `related_commits`) for machine-readable drift tracking (§9.1) and low retrieval gap;
- Updates the parent `index.md` atomically in the same proposal;
- Runs `core/hooks/doc_size.py` against the repo's `doc-budget.conf` before user confirmation, surfacing split advice whenever a `block` or `warn` limit would be exceeded.

### 5.3 Structured `loome-env` config draft writer and budget guard (D5)

Closes the existing gap where `preference_rule` candidates from `reviewing-decisions` have no structured write path:

1. **Structured draft generation (Track A):** a CLI command (`loome.py config-draft` / `delivery.py observe promote --target env`) prepares a deterministic diff targeting the user's `loome-env` (`rules/`, `skills/`, or `environments/<env>.json`) without silently editing files. Confirmation prints the exact diff and projected injection occupancy; committing triggers the normal `loome sync` path.
2. **Hard context-injection budget guard (Track A):**
   - `core/hooks/session_rules.py` enforces `BUDGET = 9000` characters and `TOKEN_BUDGET = 2450` estimated tokens (`fits()`), because hosts truncate longer `SessionStart` context (Claude Code previews only 2,000 chars over 10,000; Codex caps hook messages at 2,500 tokens). Host-native memory files also impose hard cliffs (Claude Code `MEMORY.md` truncates at 200 lines / 25 KB; Codex `AGENTS.md` targets ~32 KiB).
   - Before confirming any new always-on rule (`rules.md` or `loome-env/rules/`), the budget guard computes the rendered `session_rules.py` size (`len` and `estimated_tokens()`).
   - If the addition pushes total occupancy above the warning threshold (default 80% of `BUDGET` or `TOKEN_BUDGET`) or overflows `fits()`, the writer refuses silent append and presents two options: (a) demote the candidate to an on-demand indexed doc (zero always-on tokens), or (b) evict/demote one or more low-value rules ranked by byte-value density (§9.3).
3. **Framework self-changes:** improvements targeting `loome` itself never mutate the installed checkout silently; they route to Layer 4 (`PatchMR -> Issue`).

## 6. Layer 4: External outbound handoff and privilege separation (D4)

Layer 4 generalizes `core/delivery-workflow/feedback.py` (`draft_issue()` / `send_issue()`) and `core/channel/port.py` (`OutboundPipeline`) into a single declarative handoff layer (`core/handoff/`).

### 6.1 Privilege separation (`safe-outputs` + typed HITL)

Every collector, scanner, and triage agent operates read-only with respect to external systems. External intentions are serialized to `<state-root>/handoff/drafts/<id>.json` (mode `0600`, symlink-safe) as a `HandoffDraft`:

| Field | Meaning |
| --- | --- |
| `id`, `idempotency_key` | Stable draft ID and dedup key preventing duplicate sends. |
| `channel_kind` | `patch_mr \| issue \| message` |
| `target` | Allowlisted target repo slug, tracker destination, or registered owner/group ID. |
| `trust_zone` | `internal_im \| internal_git \| public_oss` |
| `payload` | Channel-normalized title, body, branch/diff summary, or recipient metadata. |
| `redaction_report` | Output of G1 trust-zone scan (pass/blocked categories, redacted replacements). |
| `payload_sha256` | SHA-256 hex digest of the exact canonical payload presented to the human. |
| `fallback_policy`, `fallback_reason` | Configured cascade rule and reason if downgraded from a higher channel. |
| `linked_local_refs` | Local `intake`, `observation`, `decision`, or signal `fp:` references for two-way tracking. |

### 6.2 Pluggable adapters and cascading fallback

```mermaid
flowchart TD
    D["Approved Intent (External / Upstream / Owner)"] --> PMR["PatchMRAdapter: Draft Branch + MR/PR"]
    PMR -- "No push rights / protected path / branch protection" --> ISS["IssueAdapter: gh / glab / Internal Tracker"]
    ISS -- "No tracker rights / non-code org or permission blocker" --> MSG["MessageAdapter: core/channel/port.py (polish -> sanitize)"]
    PMR & ISS & MSG --> GATE["Hard Gates G1-G4: Trust-Zone Redaction + Allowlist + SHA-256 + --confirm"]
    GATE --> SEND["Deterministic Send + Record in handoff/sent.jsonl"]
```

- **`PatchMRAdapter`:** when targeting an allowlisted internal repo, user extension, or fork with a verified fix patch, drafts a branch and MR/PR payload. If push permission is absent, the diff touches protected paths (e.g., permissions, hooks, core skeleton), or branch protection blocks it, it downgrades automatically to `IssueAdapter` carrying the diff summary, block reason, and suggested patch.
- **`IssueAdapter`:** generalizes `feedback.py`'s `gh` and `glab` commands beyond `is_harness_group()` and defines a clean adapter hook for internal team trackers. When tracker access is unavailable or the blocker is organizational (such as requesting repository role elevation), it downgrades to `MessageAdapter`.
- **`MessageAdapter`:** reuses `core/channel/port.py` (`Channel`, `OutboundPipeline`) and channel adapters such as `adapters/dingtalk/channel/outbound.py` (`DingTalkChannel`: `polish -> sanitize`) to draft a structured direct message or registered group notice to an owner mapped in the project's repository registry or `OWNERS` metadata.
- **Gate invariance:** cascading fallback changes only `channel_kind` and records `fallback_reason` on the draft. It **never** skips redaction or human `--confirm`.

### 6.3 Four non-bypassable hard gates (G1–G4)

| Gate | Rule | Enforcement |
| --- | --- | --- |
| **G1 Trust-zone redaction** | Extends `signals.find_sensitive_data()` (`PV-2`/`PV-3`) with zone-aware policies: `public_oss` blocks internal domains, internal business repo names, employee names/IDs, internal IM URLs, home paths, and all secrets/tokens; `internal_git` and `internal_im` still block credentials, private keys, tokens, and cross-project private data. | Runs at draft creation and again right before send; any hit aborts send with line-level diagnostics. |
| **G2 Target allowlist & rate limit** | Only targets explicitly configured under `delivery.handoff.allowed_targets` (repos, trackers, registered owners/groups) may be drafted or sent; per-batch send cap enforced. Unregistered or external contacts are rejected outright. | Deterministic config check in `core/handoff/` before adapter invocation. |
| **G3 Typed HITL & SHA-256 lock** | Every draft starts in `draft` state. Human review resolves to one of four typed decisions: `approve` (requires explicit `--confirm` and exact `payload_sha256` match), `edit` (re-computes SHA-256 and re-runs G1), `reject` (writes reason to suppression ledger), or `defer`. **Never auto-sent**, even under `full@1` / `enforce`. | CLI (`delivery.py handoff send <id> --confirm --sha256 <hash>`) refuses execution without matching hash and `--confirm`. |
| **G4 Idempotency & receipt back-link** | Sent payloads are recorded in `<state-root>/handoff/sent.jsonl` with `idempotency_key`, `payload_sha256`, external URL/receipt ID, and timestamp; external links attach back to `linked_local_refs` (`intake`/`observation`) so later sweeps detect closed/merged external items. | Re-sending an already-sent `idempotency_key` or `payload_sha256` fails cleanly (`state` error). |

## 7. Layer 5: Workflow triggers and Hub-and-Spoke skill UX (D3, D8)

### 7.1 Dual-mode triggers (D8)

| Trigger | Mechanism | Write boundary | Human interaction |
| --- | --- | --- | --- |
| **Real-time in-session** | Lightweight hooks (`capture`, `signal`, `doc-size`, read telemetry) + explicit `delivery.py observe add` | Append-only to machine-local `<state-root>/` only | Silent; zero interruptions. |
| **Workflow closeout (event-driven)** | Embedded closeout checkpoints in `development-workflow` at `gate advance` (`selected`, `planned`, `merged`, `released`) and iteration closeout | Read-only checks + staged previews; writes only after confirmation | Single closeout checklist at the end of the active development session. |
| **Scheduled background sweep** | Default `/schedule` Agent Cronjob (per `2026-12-01` decision; optional OS `launchd`/`cron` for deterministic half) | **Strictly read-only toward shared repos and external systems:** scans collectors, deduplicates, drafts files, writes `<state-root>/feedback/last-digest.json` | Single consolidated batch digest surfaced at next `SessionStart` or summary notice; one reply approves/edits/rejects in batch. |
| **On-demand manual run** | User invokes `reconciling-feedback` (full or scoped) or `triaging-intake` | Same deterministic CLI + confirmation gates | Interactive single-table batch review. |

### 7.2 Hub-and-Spoke skill organization (D3 — C+D+E hybrid)

Rather than multiplying overlapping top-level skills or bloating one `SKILL.md` past context limits, loome adopts a **C+D+E hybrid**:

1. **Heavy logic in CLI (`delivery.py`):** deterministic collection, pre-dedup, digest assembly (`delivery.py digest`), observation queue (`observe`), handoff gating (`handoff`), asset health (`assets`), and decision promotion/squash (`decisions promote|squash`) live in standard-library Python CLI subcommands returning compact JSON envelopes.
2. **In-flow closeout in `development-workflow`:** adds concise closeout pointers (check iteration observations, check Stage-1/Stage-2 decision conflicts, preview unpromoted `dev` decisions on `merged`/`released`) so discoveries are captured while context is fresh.
3. **Thin Hub-and-Spoke user entry:**
   - `triaging-intake` stays focused on the actionable work queue (`intake` add/list/decide/next/start/complete).
   - `reconciling-feedback` becomes the thin Hub skill for all sedimentation, review, asset refresh, and handoff approval, accepting `--scope` / `mode` hints (`all | decisions | observations | checks | handoff | assets | refresh`) and progressively loading detailed rubrics on demand from `core/skills/reconciling-feedback/references/*.md` (e.g., `check-derivation.md`, `decision-review.md`, `handoff-approval.md`, `asset-refresh.md`).
   - `reviewing-decisions` is retained as a thin compatibility alias / scoped entry pointing at the shared decision-review reference and `loome.py decisions review`, preserving existing `session_rules.py` notices and user habits without duplicating logic.
4. **Hard `SKILL.md` size cap:** every `SKILL.md` in `core/skills/` MUST stay **`<= 200 lines` and `<= 8,000 characters`**, verified by static tests in `dev/tests/test_skills.py`.

## 8. Decision lifecycle extensions (D7)

### 8.1 Ownership split and current `main` baseline

On `loome/main` (`2d6f0cd`), `core/store/model.py` already enforces `STAGES = ("prototype", "dev", "online")`, `branch_stage()`, `derive_stage()`, and `validate()` (rejecting cross-stage branch mixing), while `core/store/ops.py` enforces immutable stage updates (`update()`, lines 105–112) and monotonic `promotes` links (`link()`, lines 175–192). `core/delivery-workflow/checks.py:_upstream_suspect_reasons()` (line 618) already marks active checks `suspect` when an upstream decision gains a `conflicts_with` link.

Ownership splits cleanly along the deterministic-vs-judgement boundary:
- **Core (`core/store/`, `core/delivery-workflow/`):** owns schema validation (`decided_by`, MADR/OpenSpec fields), Stage-1 deterministic cross-stage pre-filtering (`decision_check.py`), promotion (`decisions promote`), and squash mechanics (`decisions squash`).
- **Sedimentation & review layer:** hooks Stage-2 LLM semantic conflict detection (Track B) and surfaces unattributed, conflicting, or unpromoted decisions inside `development-workflow` closeout and scheduled digests.

### 8.2 Dual attribution (`decided_by` + branch/stage)

- **Branch/stage provenance:** continues to derive from branch-qualified `repos` (`<repo>:<branch>`) and `scopes` (`<repo>@<branch>:<path glob>`); no redundant `branch` field is added.
- **Actor provenance (`decided_by`, Track A):** `core/store/model.py:validate()` promotes `decided_by` to a **required controlled field** whenever `kind == "decision"` and `status == "decided"`:
  - `human:<user_slug>` for person-confirmed decisions (continuing verbatim `user_words` enforcement per `reviewing-decisions` DC-3 / DC-6);
  - `agent:<role>` (e.g., `agent:pm`, `agent:reviewer`) for authorized autonomous technical choices within policy bounds;
  - Legacy pre-existing records backfill to `legacy:unattributed` via a deterministic migration script (beside `core/store/migrate_stage.py`) so historical stores stay valid.

### 8.3 Two-stage cross-stage conflict detection

Today `core/delivery-workflow/decision_check.py:check()` catches only exact normalized question equality (`same_question` via `_norm()`) and already-linked `conflicts_with` edges. It misses differently worded `prototype`/`dev` decisions that contradict active `online` decisions.

```mermaid
flowchart TD
    NEW["New or Modified Decision (prototype or dev)"] --> S1["Stage 1: Deterministic Pre-filter (decision_check.py, Track A)"]
    S1 -->|"Overlapping scopes glob or shared repo vs. active online & sibling dev decisions (no existing relation)"| CAND["Candidate Pairs (typically 2-8)"]
    CAND --> S2["Stage 2: LLM Semantic Conflict Judge (Review / Gate / Cron, Track B)"]
    S2 -->|"Compatible / unrelated"| SKIP["Record checked pair hash"]
    S2 -->|"Semantic contradiction confirmed"| LINK["Link: new conflicts_with old (never overwrites online)"]
    LINK --> CHK["Existing checks.py marks derived checks 'suspect'"]
    LINK --> BLK["decision_check / merge_check blocks until supersedes, revises, or rejected"]
```

- **Stage 1 (Track A — deterministic in `decision_check.py`):** retrieves all active (`status == "decided"`, non-superseded) `online` and sibling `dev` decisions and emits candidate pairs whenever `scopes` globs intersect or `repos` overlap and no `promotes`, `supersedes`, `revises`, or `conflicts_with` link already connects the pair.
- **Stage 2 (Track B — benchmark-gated LLM judge):** evaluates Stage-1 candidates during review, `gate advance`, or cron sweeps. Confirmed contradictions create a `conflicts_with` link with a concise rationale without overwriting the `online` record. Downstream `checks.py:_upstream_suspect_reasons()` automatically marks affected checks `suspect`, and `merge_check` blocks until the contradiction is explicitly settled via `supersedes`, `revises`, or `rejected`.

### 8.4 Post-merge promotion (`delivery.py decisions promote`)

Adds a controlled semi-automatic promotion command (Track A) closing the post-merge gap:

```text
delivery.py decisions promote --work-item <id> [--release <release-ref>] [--target-branch main] [--confirm]
```

1. **Dry-run preview (default):** finds all `decided` decisions linked to `<id>` with `stage in ("prototype", "dev")` that lack an incoming `promotes` edge; checks branch merge ancestry via `git merge-base --is-ancestor`; previews each new `online` record (inheriting `decided_by`, remapping `repos`/`scopes` to the target `online` branch).
2. **Confirmed execution (`--confirm`):** creates the `online` decision records, adds `<online> promotes <dev>` links, links to `--release` when provided, and invokes `checks.sync()` to check downstream verification baselines.
3. **Workflow integration:** `gate advance --phase merged|released` surfaces unpromoted `dev` decisions with a one-step preview; scheduled digests flag closed iterations whose branches merged to `main` but still leave unpromoted `dev` decisions behind.

### 8.5 MADR/OpenSpec fields and `delivery.py decisions squash`

1. **Structured fields (Track A):** align optional decision fields with MADR (`context`, `candidates` — already validated in `model.py` — `decision`, `consequences`) and OpenSpec deltas (`delta_op: added | modified | removed`) for live-doc sync and loss-free consolidation.
2. **Strict immutability boundary vs. squashable window:**
   - **Strictly immutable:** any `online` decision, any decision already pushed to a shared remote, or any decision referenced by an active `check` record. These never rewrite in place and always evolve via `promotes`, `supersedes`, or `revises`.
   - **Squashable local window:** unpushed draft churn on the current feature/prototype branch (`origin/<branch>..HEAD` or `main..HEAD`), or explicit manual archival consolidation of historical chains.
3. **Two squash modes (`delivery.py decisions squash`):**
   - **Mode A — Pre-push branch squash (`--branch <current> [--dry-run]`):** collapses intra-branch unpushed `revises`/`supersedes`/`conflicts_with` chains into one conflict-free record, preserving discarded interim choices in `candidates` and updating branch-local links. Hooked as an advisory check in `gate advance` / `pre_push_check.py`.
   - **Mode B — Manual archive squash (`--work-item <id> | --ids <id1,id2,...> [--dry-run]`):** consolidates large historical decision chains into a single synthesized decision recording `squashed_from: [id1, id2, ...]` while marking original fragments `superseded_by` so default queries stay concise without losing audit history.
   - Structural validation, immutability guards, and link rewiring are Track A; LLM-assisted semantic consolidation fidelity is Track B benchmark-gated (§10.2, B5).

## 9. Unified AssetHealth telemetry, stock/incremental onboarding, and retirement (D10)

Programmatic checks (`test`/`guard`) already report hits and Q1 probation (`checks.py:evaluate_probation()`), but on-demand docs and always-on prompt rules lack observability and accumulate indefinitely. Layer 3/5 generalizes Q1 probation into one `AssetHealth` lifecycle across all three asset types (`check`, `doc`, `rule`):

```mermaid
stateDiagram-v2
    [*] --> draft
    draft --> active: "Confirmed / merged"
    active --> suspect: "Code anchor changed or upstream conflict"
    active --> probation: "High ignored rate or ineffective origin signal"
    active --> shadow_demoted: "Unused > N days or 9k budget pressure"
    suspect --> active: "Updated & verified_commit refreshed"
    probation --> active: "Rewritten or upgraded to guard/test"
    shadow_demoted --> active: "Origin signal rebounded in shadow window"
    suspect --> retired: "Obsolete (user confirmed)"
    probation --> retired: "Low value (user confirmed)"
    shadow_demoted --> retired: "No rebound after 14-30d (user confirmed)"
```

### 9.1 Multi-agent dual-source read telemetry

Binding doc-read telemetry solely to `PostToolUse(Read)` fails across hosts (verified against `adapters/*` on `main`):

| Host / environment | How files are read (verified) | Blind spot of `PostToolUse(Read)` alone | Compatible collection strategy |
| --- | --- | --- | --- |
| **Claude Code** | `Read`/`Grep`/`Glob` + `Bash` + `subagents/*.jsonl` | Misses `Bash` reads and subagent contexts | `PostToolUse` accelerator + Transcript JSONL backfill |
| **Antigravity (AGY)** | `hook_bridge.py` maps `view_file`/`read_file` -> `Read`; plus `run_command` and subagent transcripts | Misses `run_command` reads and subagent sessions | `PostToolUse` accelerator + main & subagent `transcript.jsonl` scan |
| **Codex CLI** | **No standalone `Read` tool**; all reads run via `_SHELL_TOOLS` (`shell`, `exec_command`, `bash`, `run_shell`, `local_shell`) | **100% blind to all file reads** | Parse `rollout-*.jsonl` shell invocations (Track B benchmarked parser) matched against managed doc roots |
| **Bot sandbox** | Sandboxed CLI writing `runs/<id>/session.jsonl` | Cannot write directly to host `<state-root>` | Out-of-sandbox incremental scan of `runs/*/session.jsonl` |
| **Unknown / future host** | Unknown tool names or no hook support | Zero read telemetry | **Git anchor drift (`git diff --stat <verified_commit>..HEAD -- <anchors>`) is 100% host-independent** |

**Normalization and idempotency invariants (Track A):**
- **Transcript primary, hook accelerator:** host transcript readers (`adapters/*/transcripts/transcripts.py`) are the primary source of truth; `PostToolUse` hooks only reduce latency.
- **Idempotent dedup key:** every read event computes `dedup_key = sha1(host, session_id, tool_call_id_or_step, canonical_rel_path)` with `access_kind: "direct" | "shell"`, preventing double-counting between hook events and transcript backfills.
- **Managed-path allowlist:** read telemetry matches only paths registered in the sidecar asset registry (ignoring business source code), storing only `{asset_id, dedup_key, host, access_kind, at}` in `<state-root>/telemetry/asset_health.jsonl` (`0600`, private, never committed to git; `PV-1`/`PV-3`).

### 9.2 Sidecar asset registry: zero-invasion Stock + Incremental tracking

To avoid both ignoring existing knowledge and bulk-rewriting hundreds of legacy Markdown files, metadata lives in a versioned sidecar manifest separate from private runtime counters:

1. **Two-tier storage:**
   - **Shared versioned registry:** `<project>/.loome/asset-registry.jsonl` (project checks/docs/rules) and `<loome-env>/asset-registry.jsonl` (personal rules). Fields: `asset_id`, `path_or_ref`, `asset_type` (`check | doc | rule`), `origin` (`stock | incremental`), `baseline_commit`, `baseline_at`, `verified_commit`, `verified_at`, `anchors`, `origin_signal_fingerprint`, `status`.
   - **Private local telemetry:** `<state-root>/telemetry/asset_health.jsonl` (read counts, host breakdown, last hit, incremental cursors).
2. **Zero-invasion Stock onboarding (`delivery.py assets scan --register-stock`):**
   - Inventories existing project docs, rules, and checks without modifying historical Markdown bodies.
   - Records `origin: "stock"` and initializes `baseline_commit` / `verified_commit` from `git log -1 --format=%H -- <file>`.
   - **Cold-start anti-false-eviction watermark:** unused-day clocks for stock assets start at `max(baseline_at, telemetry_enabled_at)` so turning telemetry on never immediately marks legacy docs stale.
   - Candidate `anchors` are proposed offline in a single confirmation table and refreshed lazily whenever a stock doc is edited.
3. **Incremental birth registration:** every doc, check, or rule written via Layer 3 registers `origin: "incremental"` with required `anchors` (for docs) or `origin_signal_fingerprint` (for rules).
4. **Dual-watermark sweeps and split Digest reporting:** transcript cursors advance per `(host, path)` offset and Git drift scans `last_checked_commit..HEAD`. Consolidated digests report **Stock Health** (verified / suspect / cold / retirement candidates) separately from **Incremental Delta** (added / updated / shadow-demoted / retired).

### 9.3 Four-signal Prompt Rule evaluation and retirement

Every managed prompt rule (`rules.md` or `loome-env/rules/`) gets a short ID (`R-xxx`) and binds the `origin_signal_fingerprint` that motivated it, evaluated via four signals (Track B benchmarked attribution, §10.2, B1):

1. **Origin-signal suppression:** compare recurrence of the bound `correction` / `review_finding` / `tool_error` fingerprint before vs. after activation. If recurrence does not drop after the observation window, the prompt rule is ineffective — move to `probation` and propose upgrading it to a deterministic `guard`/`test` or rewriting it.
2. **Explicit citations and user overrides:** track `R-xxx` citations in review findings against explicit user overrides; repeated overrides trigger `probation`.
3. **Shadow demotion / canary drop (14–30 days) or `dev/bench/` replay:** temporarily demote long-quiet always-on rules to on-demand docs (or disable in a 14–30d shadow window / replay against `dev/bench/` historical tasks). If the origin signal rebounds, restore to `active` and refresh `verified_at`; if zero rebound occurs, propose archival or retirement for user confirmation.
4. **Byte-value density & 9,000-char budget eviction:** when `session_rules.py` approaches `BUDGET` (`9000` chars) or `TOKEN_BUDGET` (`2450` tokens) (e.g., `>= 80%`), rank candidates by value signal per character and propose retiring or demoting the bottom tail.

## 10. Delivery partition: Track A vs. Track B (benchmark-gated, D11)

Per the confirmed harness engineering principle (D11) and [decisions.md](../decisions.md) (loome decision records), implementation is strictly partitioned into two tracks.

### 10.1 Track A — Deterministic infrastructure (direct implementation)

Track A covers unambiguous plumbing, schemas, security gates, and mechanical invariants. Each item ships as a standard loome work item with deterministic unit and integration tests in `dev/tests/` (passing `sh dev/check.sh --changed`).

| # | Component | Target files / CLI | Deterministic acceptance bar |
| --- | --- | --- | --- |
| A1 | Antigravity hook parity + cross-host transcript cursor interface | `adapters/antigravity/{pointers.json,hook_bridge.py}`, `adapters/*/transcripts/transcripts.py` | `PreInvocation`, `stop`, `ask_question`, and `PostToolUse` errors translate cleanly; cursor resumes without duplicate events; `PV-1`/`PV-6` hold. |
| A2 | Private observation staging queue & suppression ledger | `core/delivery-workflow/observations.py`, `delivery.py observe` | `0600` files, `O_NOFOLLOW`, 90d pruning, redaction check, deterministic fingerprint dedup, 30d rejection cooldown. |
| A3 | Required `decided_by` schema & legacy migration | `core/store/model.py`, `core/store/migrate_*.py`, `core/decisions/record.py` | `status == "decided"` requires `human:*` or `agent:*`; legacy records migrate to `legacy:unattributed`; verbatim quote rules preserved. |
| A4 | Stage-1 cross-stage decision conflict pre-filter | `core/delivery-workflow/decision_check.py` | Deterministically returns candidate pairs overlapping `scopes` or `repos` against active `online` & sibling `dev` decisions with zero false drops. |
| A5 | Post-merge decision promotion CLI | `core/delivery-workflow/delivery.py` (`decisions promote`) | Dry-run default, git ancestry check, `--confirm` creates `online` record + `promotes` (+ optional `release`) link + `checks.sync()`. |
| A6 | MADR/OpenSpec fields & deterministic squash plumbing | `core/store/model.py`, `delivery.py decisions squash`, `core/hooks/pre_push_check.py` | Validates optional `context`/`consequences`/`delta_op`/`squashed_from`; enforces immutability boundary (`online`, pushed, or check-referenced records refused). |
| A7 | Generic outbound handoff port & G1–G4 hard gates | `core/handoff/`, `adapters/dingtalk/channel/`, `delivery.py handoff` | Trust-zone redaction (`public_oss` / `internal_git` / `internal_im`), allowlist, SHA-256 + `--confirm`, `sent.jsonl` idempotency, cascading `PatchMR -> Issue -> Message` state machine. |
| A8 | Structured `loome-env` config draft writer & 9k budget guard | `install/loome_install/`, `core/hooks/session_rules.py`, `core/hooks/doc_size.py` | Exact diff preview, `BUDGET = 9000` / `TOKEN_BUDGET = 2450` guard, `doc-budget.conf` verification before confirmation. |
| A9 | Sidecar Asset Registry, Stock scan & Git anchor drift | `core/delivery-workflow/assets.py`, `delivery.py assets` | Zero-invasion `--register-stock`, `max(baseline_at, telemetry_enabled_at)` cold-start guard, deterministic `git diff` anchor drift, `dedup_key` idempotency. |
| A10 | Hub-and-Spoke skill refactor & size test | `core/skills/{reconciling-feedback,reviewing-decisions,development-workflow}/`, `dev/tests/test_skills.py` | Every `SKILL.md <= 200 lines` and `<= 8,000 chars`; `references/*.md` pass symlink-safe internal-link tests. |

### 10.2 Track B — Uncertain / research-recommended pipelines (benchmark-gated)

**Mandatory governance rule (D11):** None of the five pipelines below has a single externally settled optimal algorithm. None may ship a single unverified implementation directly to production. For every Track B pipeline, implementation **must**:
1. **Survey** feasible candidate approaches;
2. **Implement at least 2–3 competing pipelines** behind a shared interface;
3. **Build or extend a pre-registered real-scenario benchmark** (aligned with `dev/bench/` and `docs/decisions.md` (loome decision records): frozen manifest, desensitized real traces, paired statistics / BCa CI, and deterministic + human-calibrated hybrid rubric LLM judge where semantic grading is needed);
4. **Select the production winner strictly by benchmark score** (with zero safety violations as a hard bar) and record the evidence and chosen pipeline as a `project=loome` decision record (`docs/decisions.md`).

| # | Track B pipeline | Competing pipeline variants to implement & compare | Benchmark dataset (real-scenario) | Evaluation metrics & selection bar |
| --- | --- | --- | --- | --- |
| **B1** | **Prompt rule effectiveness, shadow demotion & `origin_signal_fingerprint` attribution** (§9.3) | **V1:** exact fingerprint rate delta + time-window z-score.<br>**V2:** matched-repo difference-in-differences + 14–30d shadow-demotion canary.<br>**V3:** offline `dev/bench/` historical replay ablation (rule-on vs. rule-off arms) + calibrated hybrid rubric judge. | Historical rule lifecycle traces containing known-effective guard/prompt rules, known-noisy/redundant rules, and seeded regressions across multiple repos. | **Primary:** false-eviction rate on effective rules (hard safety ceiling) + dead-rule recall.<br>**Secondary:** attribution precision, time-to-verdict, token/compute cost. |
| **B2** | **Stage-2 cross-stage semantic decision conflict detection** (§8.3) | **V1:** single-pass rubric-prompted LLM pairwise judge over Stage-1 candidates.<br>**V2:** structured invariant extraction per decision + NLI contradiction check.<br>**V3:** two-pass proposer + skeptic critique with repository context retrieval. | Desensitized real `prototype`/`dev`/`online` decision pairs covering true semantic contradictions with different phrasing, compatible refinements (`revises`), unrelated same-repo decisions, and bilingual (EN/ZH) pairs. | **Primary:** contradiction recall (minimizing missed conflicts) + false-positive rate (controlling review fatigue).<br>**Secondary:** F1, human-judge agreement, tokens per sweep. |
| **B3** | **Multi-host shell read-command extraction & transcript backfill accuracy** (§9.1) | **V1:** POSIX shell lexer/AST grammar (`shlex`, pipelines, redirections, `git -C`, read-cmd allowlist) verified against registered doc roots.<br>**V2:** path-token extractor filtered by canonicalized managed-root existence + write-command exclusion.<br>**V3:** hybrid lexer + lightweight classifier for script one-liners (`python -c`, `node -e`, heredocs). | Real labeled session logs from Codex (`rollout-*.jsonl`), Antigravity (`transcript.jsonl`), Claude Code (`*.jsonl` + `subagents/*.jsonl`), and Bot (`runs/*/session.jsonl`), including pipes, spaces in paths, relative paths, and write/edit trap commands. | **Primary:** per-host precision & recall on managed-doc reads (especially Codex) + read-vs-write confusion rate.<br>**Secondary:** Hook+Transcript dedup error rate (must be 0%), ms per 1,000 events. |
| **B4** | **Cross-target classification & semantic deduplication router** (§4) | **V1:** deterministic ownership/kind pre-filter + single-pass rubric LLM router over compact target indexes.<br>**V2:** two-stage lexical retrieve (BM25/TF-IDF over docs/decisions/checks) + rubric LLM merge/route verdict.<br>**V3:** split two-pass router (Pass 1: Ownership + Cheapest Durable Form; Pass 2: target-specific dedup `create\|append\|update\|supersede\|drop_duplicate`). | Mixed real observation batches (one-shot pitfalls, doc errata, user preferences, architectural choices, near-duplicate findings, external blockers, harness vs. business issues). | **Primary:** ownership-tier boundary accuracy (0% `personal`/`project`/`public_oss` leaks) + Cheapest Durable Form accuracy.<br>**Secondary:** duplicate-merge precision/recall, batch digest item count, token cost. |
| **B5** | **Pre-push / manual `decisions squash` semantic fidelity** (§8.5) | **V1:** template-guided single-pass LLM synthesis preserving `user_words`, constraints, and `candidates`.<br>**V2:** structured constraint extraction + deterministic post-check verifying every active constraint, `scope`, and `decided_by` survives.<br>**V3:** extractive-first consolidation (verbatim final `decision` + structured bullet summary of discarded `candidates`, zero quote paraphrasing). | Multi-revision unpushed branch decision chains and multi-iteration historical decision clusters with known binding constraints and verbatim `user_words`. | **Primary:** binding-constraint preservation rate (information losslessness) + zero verbatim-quote mutation (`DC-6`, hard bar).<br>**Secondary:** false-conflict elimination rate, token compression ratio. |

## 11. Staged rollout plan and Phase 3 future todo

### 11.1 Staged rollout (P0–P2)

1. **P0 — Collection base & decision core (Track A):** A1 (Antigravity hook parity + cross-host transcript cursor), A2 (`observations/queue.jsonl` + `delivery.py observe`), A3 (`decided_by` schema + migration), A4 (Stage-1 `decision_check` pre-filter), A5 (`delivery.py decisions promote`), A6 (MADR/OpenSpec fields + deterministic squash boundary).
2. **P1 — Multi-target writers, cascading handoff & stock telemetry (Track A + Track B #B3):** A7 (`core/handoff/` + `PatchMR -> Issue -> Message` + G1–G4 + `MessageAdapter`), A8 (`loome-env` config draft writer + 9k budget guard), A9 (sidecar `asset-registry.jsonl` + `assets scan --register-stock` + Git anchor drift), plus **Track B benchmark & winner ship for B3** (multi-host shell-read extraction).
3. **P2 — Benchmarked semantic pipelines & Hub-and-Spoke UX (Track B #B1, #B2, #B4, #B5 + Track A #A10):** run pre-registered benchmarks and ship winning pipelines for Stage-2 semantic conflict detection (B2), cross-target dedup router (B4), prompt rule attribution & shadow demotion (B1), and semantic `decisions squash` (B5), paired with A10 (`reconciling-feedback` thin hub + `references/*.md` + `reviewing-decisions` alias + `development-workflow` closeout hooks).

### 11.2 Phase 3 future todo: Triage Intelligence x Sentry Seer convergence

Explicitly deferred beyond P0–P2 so it does not block the core foundation. Phase 3 unifies **Linear Asks + Triage Intelligence** patterns with **Sentry Seer & Autofix** patterns on top of Layers 1–4:
- **End-to-end flow:** inbound group/DM help requests or runtime/CI error alerts -> semantic duplicate detection and module `OWNERS` routing -> automated read-only root-cause analysis (RCA) and candidate Autofix patch drafts -> Layer 4 `OutboundHandoff` (preserving cascading `PatchMR -> Issue -> Message` fallback and mandatory human `--confirm`) -> **two-way status synchronization** back to the originating chat thread once the linked work item or MR closes.

## 12. Rubrics for implementation

Written in loome's rubric format (`AGENTS.md`); moved into `core/skills/reconciling-feedback/references/` when built.

### 12.1 HO — External handoff safety

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| HO-1 | Every external write is staged as a `HandoffDraft` under `<state-root>/handoff/drafts/` with `payload_sha256` and `trust_zone`; no agent invokes `gh`, `glab`, or a messaging transport directly to send unconfirmed output | Always | Must-fix |
| HO-2 | G1 trust-zone redaction passes with zero hits both at draft time and immediately before send (`public_oss` additionally blocks internal domains, business repo names, and staff identifiers) | Draft, Send | Must-fix |
| HO-3 | Target matches `delivery.handoff.allowed_targets`; unregistered external recipients or repos are rejected | Draft, Send | Must-fix |
| HO-4 | Execution requires explicit human `--confirm` and exact `payload_sha256` match, regardless of pipeline preset or fallback downgrades | Send | Must-fix |
| HO-5 | Sent items record an idempotent receipt in `<state-root>/handoff/sent.jsonl` and back-link to `linked_local_refs` | Send | Must-fix |

### 12.2 SD — Sedimentation and routing

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| SD-1 | Ownership tier (`personal \| project \| framework \| external`) matches target repository boundaries with zero personal-to-project or internal-to-OSS leakage | Route, Write | Must-fix |
| SD-2 | Target follows the Cheapest Durable Form order (`Check > Intake > Decision > On-Demand Doc > Always-On Rule`) | Route | Suggestion |
| SD-3 | Any new or edited always-on rule passes the `session_rules.py` budget check (`BUDGET = 9000` chars / `TOKEN_BUDGET = 2450` tokens) and any doc edit passes `doc_size.py` | Write | Must-fix |
| SD-4 | Harness code introduces zero hardcoded natural-language phrase/keyword enumerations to classify or gate free text | Always | Must-fix |

### 12.3 BG — Benchmark-gated Track B delivery (D11)

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| BG-1 | Every Track B pipeline (§10.2) surveys feasible approaches and implements at least two competing variants behind a common interface | Before selection | Must-fix |
| BG-2 | Competing variants are evaluated on a pre-registered real-scenario benchmark manifest with paired statistics / BCa CI and zero safety violations | Before merge | Must-fix |
| BG-3 | The winning pipeline and its benchmark scores are recorded as a `project=loome` decision record (`docs/decisions.md`) before enabling it as the default | Before rollout | Must-fix |

## 13. What would make this design wrong

- **Track B benchmarks fail to clear noise floors.** If Stage-2 semantic conflict detection (B2) produces high false positives or prompt rule attribution (B1) cannot distinguish real suppression from normal workload variance, those stages must stay manual/opt-in rather than shipping noisy automation.
- **Approval fatigue defeats single-table batching.** If scheduled digests still surface too many low-value observations per week, users will ignore them; stricter pre-filtering or tighter `observe add` criteria will be needed before expanding collectors.
- **Shell-read extraction on Codex (B3) proves too brittle.** If real Codex rollouts use complex wrapper scripts that obscure managed doc reads, Codex doc telemetry should rely primarily on host-independent Git anchor drift plus explicit citations rather than shell parsing.
- **The 9,000-char budget guard pushes users to bypass `loome-env`.** If rejecting oversized rules feels obstructive instead of helpful, users may dump rules into untracked host files; the draft writer must make demoting a rule to an on-demand indexed doc effortless (one-step conversion).
- **The private `observations/queue.jsonl` turns into an unreviewed graveyard.** If users rarely run `reconciling-feedback` and never enable a `/schedule` cronjob, staged observations will silently expire after 90 days; in-flow closeout inside `development-workflow` then has to carry the primary capture load.
