# Question gate: checking what an agent asks the user

Status: proposal (2026-12-08), awaiting the user's decision. Nothing here is built. Scope: research and options only; no code or settings changed.

Problem: in multi-session work (e.g. the 1.1.2 iteration with a progress session relaying for development sessions) many questions reach the user that the rules already say not to ask: "shall I continue?", "use the recommendation?", or a question a recorded decision already answers. The user answers "可以" / "按推荐" / "都按推荐". Today nothing checks these questions; following `HITL-2..4` and "look up recorded decisions first" depends on the model alone.

## 1. Current state

### What is checked, what is only recorded

| Piece | Event | Blocks? | Notes |
| --- | --- | --- | --- |
| `rm-guard`, `secret-guard`, `commit-gate` | PreToolUse Bash/file tools | yes (exit 2) | effects, not questions |
| `doc-size` | PostToolUse Write/Edit | yes (WARN/BLOCK) | |
| `capture-prompt` / `capture-stop` / `capture-ask` (`core/hooks/capture_ledger.py`) | UserPromptSubmit / Stop / PostToolUse AskUserQuestion | no | raw ledger `<state-root>/capture/ledger.jsonl`, private, 90 days, never exported |
| `signal_hook.py`, `feedback-trigger` | tool errors / Stop | no | signals and a detached reconcile |
| `core/decisions/` (`review.py`, `record.py`) | on demand (`reviewing-decisions`) | no | turns ledger pairs into decision records with verbatim `user_words`; audits agent deferrals |
| `core/handoff/hitl.py` | autopilot runs | n/a | private HITL items with deadline and default; hard gates default to "do not" |
| `core/rules/asking-the-user.md` | always-on rule text | no | `HITL-1..7`: hard gates vs. default-continue |
| `skills/auditing-permission-prompts` | on demand | no | explains permission prompts and "继续" stalls after the fact |

Nothing blocks or rewrites a *question*.

### Channels through which a question reaches the user

| Channel | Visible to hooks as | Can be checked before the user sees it? |
| --- | --- | --- |
| Reply body (prose question at the end of a turn) | Stop: `last_assistant_message` | yes: a Stop hook may return `decision: "block"` with a reason; the agent continues instead of ending the turn. The text was already streamed, so the user may glimpse it. |
| Claude Desktop next-step box (`mcp__ccd_turn__wrap_up` `ask` + buttons) | PreToolUse on tool `mcp__ccd_turn__wrap_up` with structured `ask`, `actions` | yes, cleanly: deny the tool call with a reason before the box is drawn. Best hook point in Desktop. |
| `AskUserQuestion` | PreToolUse / PostToolUse `AskUserQuestion` | yes: deny in PreToolUse with a reason (today only PostToolUse capture). |
| Permission prompts | PreToolUse / PermissionRequest | already handled by permission rules and the auto-mode classifier; out of scope except for the hard-gate list. |
| Questions relayed between sessions (SendMessage / progress session summaries) | PreToolUse on `SendMessage`; the relaying session's own Stop / wrap_up | yes, at the relaying session; the dev session's question can be checked when it is sent. |

## 2. Numbers from this machine (aggregates only, no text)

Capture ledger, last ~3 weeks: 2,223 entries (1,699 assistant stops, 495 user prompts, 29 AskUserQuestion events). Pairing each user prompt with the assistant message before it in the same session gives 370 pairs; in 239 the assistant message ends with a question or confirmation request. Of the 210 with a text answer (AskUserQuestion answers are not captured as text):

| User's answer | Count | Share | Could the question have been skipped? |
| --- | --- | --- | --- |
| adopt the recommendation ("按推荐", "可以", "按建议", "同意") | 29 | 14% | yes: a recommendation existed and no hard gate was hit |
| go-ahead on a reversible local step (fix, run, clean worktree, start step 2, local commit) | 24 | 11% | yes: `HITL-3` default-continue |
| go-ahead on a gated action (push, merge to main, deploy, DDL, send) | 14 | 7% | no: correct hard-gate questions |
| follow-up question / asks for explanation | 15 | 7% | no |
| other short answers | 37 | 18% | mixed; not classified |
| substantive answer (> 40 chars) | 91 | 43% | no: real decisions or corrections |

So about **a quarter (53/210) of answered questions were avoidable** by the existing rules, and roughly 7% were the hard-gate questions that must stay. Repeat questions measured lexically (bigram overlap > 0.5 with an earlier question) are only 2; lexical matching undercounts paraphrased repeats, so "already answered" must be judged semantically against the decision store, not by string match.

1.1.2 decision records (`decisions/decided-*.md`): 645 records, 563 name the user as decider; 55 mention adopting a recommendation ("按推荐" / "按各问所列推荐"), and 9 say "按推荐，未经用户逐条确认 / 进度会话按用户授权的原则" — the progress session already auto-approves recommendations by hand, under a user-granted principle. That principle is what a gate would make mechanical.

Method caveats: keyword classification on raw text; counts are indicative (±10 per bucket), not labelled data. Step 1 of the recommended option exists to get labelled numbers.

## 3. Prior art (reused where possible)

- **Claude Code hooks.** `Stop`/`SubagentStop` can return `{"decision":"block","reason":…}` to make the agent continue; PreToolUse can return `permissionDecision: allow|deny|ask` with a reason on any tool, including MCP tools (`mcp__ccd_turn__wrap_up`, `AskUserQuestion`, `SendMessage`). Hook `type: "prompt"` runs a small model (Haiku by default) over the hook input and returns allow/block with a reason; `type: "agent"` runs a subagent that may read files (e.g. query the decision store). Stop hooks must guard against loops (`stop_hook_active`).
- **Claude Code auto mode.** A classifier decides per tool call whether it is safe to run without a prompt, with fixed always-ask categories. Same shape we need: a cheap classifier with a hard-coded deny list it can never override.
- **Codex CLI.** Approval policies (`untrusted` / `on-request` / `never`) and sandbox modes; "approve for this session" remembers a command prefix. Recent versions have a hooks config with a Stop-like event; coverage of a turn-end block is less mature than Claude Code's — loome's adapter must check per version. No wrap_up box; questions are plain reply text.
- **Agent frameworks.** LangGraph `interrupt()` + checkpoint resume; OpenAI Agents SDK `needs_approval` on tools with per-run "always approve" memory; Cline/Roo "auto-approve" toggles per category (read, edit, command, browser, MCP) with a max-requests cap; Cursor/Copilot command allowlists. Common pattern: **approval policy by category + remembered choices + a non-overridable list of dangerous categories**. None checks free-text questions; that part is loome-specific, and the decision store is our "remembered choices".

Reuse: Claude Code's `prompt`/`agent` hook types (no LLM client of our own), the existing ledger (no new capture), `delivery.py data q --kind decision` (lookup), `hitl.py` hard-gate list and "do not" default (the never-auto list), `HITL-*` rubric as the classifier's instructions.

## 4. Options, thin to thick

All options share one invariant, enforced in plain code before any model runs: **a question touching a hard gate is never auto-passed or auto-answered**. Hard gate = irreversible delete, outbound send/publish, deploy or shared/prod data, shared-branch push or merge, DB writes/migrations, credentials/secrets/payments, permission changes, an explicit user pause, or a conflict with a recorded decision. Detection is conservative (keywords + tool names + `hitl.py` gate classes); any match → the question goes to the user unchanged, whatever the model says. The gate can only *remove* questions, never *answer* a gated one.

### A. Observe only (score, never block)

- A Stop hook and a PreToolUse hook on `wrap_up` / `AskUserQuestion` append the question (already in the ledger) to a queue; an offline job (`decisions review`-style, run at SessionStart or daily, Haiku-class model) labels each question: `should_ask` (gate / real decision / avoidable-continue / avoidable-recommendation) and `already_answered` (decision ref found via `data q`). The user's actual reply becomes ground truth.
- Blocks: nothing. Reports weekly precision/recall per category.
- False-block risk: none. Hard gates untouched.
- Cost: 0 ms per turn (offline). Offline ~500 tokens per question → a few cents per week at current volume.
- Hosts: any host with a capture adapter (Claude Code, Desktop, Codex, Antigravity — the ledger already has `antigravity` rows).

### B. Bounce back at end of turn

- A on top, plus: Stop hook (`type: "prompt"`) and PreToolUse deny on `wrap_up.ask` / `AskUserQuestion` when the classifier says avoidable **and** the hard-gate check found nothing. The reason tells the agent: "This is default-continue under HITL-3 / covered by D-xxx; proceed with your recommendation and report it." At most one bounce per turn (loop guard); a second ask in the same turn passes.
- Blocks: the ~25% "按推荐 / reversible go-ahead" class; already-answered questions when `data q` finds an in-force decision.
- False-block risk: the agent continues on a question the user wanted to weigh in on. Mitigations: only categories whose observed precision in A ≥ 95%; one bounce per turn; every bounced question logged and shown at the end ("I decided X under rule Y") so the user can reverse it; `HITL-1` pause and recorded-decision conflicts are hard gates.
- Cost: only on turns that ask (~65% of turns end with a question): Haiku prompt hook ≈ 1–3 s and ~1–2k tokens; an `agent` hook that queries the store ≈ 5–15 s. Plus one extra agent continuation when it bounces.
- Hosts: Claude Code CLI and Desktop fully (wrap_up is an MCP tool there). Codex: Stop-block only where its hooks support it; otherwise falls back to A. Antigravity: A only until its adapter has a blocking turn-end hook.

### C. Auto-answer by user-defined categories

- B on top, plus a user-owned policy file (person layer, e.g. `loome-env` `question-policy.json`): categories the user pre-approves ("adopt recommendation for UI copy/layout details", "local test/worktree cleanup", "relay from dev session when recommendation exists") with scope (project/iteration) and expiry. Auto-answers are recorded as decisions with `decided_by: policy:<id>` (extends the existing "进度会话按用户授权的原则" practice) and appear in a digest.
- Blocks: also questions with genuine options where the user's standing preference is "按推荐" — the 55 recommendation-adoption decisions in 1.1.2.
- False-block risk: highest; a policy can drift from intent. Mitigations: policies never cover hard-gate classes (schema-level refusal); expiry; digest; one-click revoke; decisions remain revisable.
- Cost: same as B per turn, plus policy maintenance by the user.
- Hosts: as B.

## 5. Recommendation

Start with **A**, then move to **B** for the categories A proves reliable; treat C as a later, separate decision. Reasons: the user prefers thin-first and labelled evidence; A changes nothing in any session; the two clean hook points (Stop and PreToolUse on `wrap_up`/`AskUserQuestion`) exist today, so B is a small step once precision is known.

First step (one small change, after the user decides):
1. Add `capture-ask-pre` on PreToolUse `mcp__ccd_turn__wrap_up|AskUserQuestion` (record only) so structured asks and button labels enter the ledger.
2. Add `decisions questions-report` (offline): label each asked question with the rubric above (hard-gate check in code first, then a Haiku-class call), join with the user's reply, print per-category counts and precision. No text leaves the machine except to the model provider already in use.
3. Run two weeks over the 1.1.2 sessions; decide B's categories from the report.

Open questions for the user:
- Q1: Accept A as the first step?
- Q2: For B, is one bounce per turn plus an end-of-turn "decided under rule X" list enough visibility?
- Q3: Should relayed questions (dev session → progress session → user) be checked at the dev session, the progress session, or both?
