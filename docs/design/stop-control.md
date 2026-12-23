# Stop control: an issue stops only at a real HITL gate or when done

Status: phase 1 built in observe mode (2026-12-08, iteration `stop-control-phase1`), awaiting the user's acceptance; see §8. Sections 1–7 are the proposal as the user approved it ("按推荐开始").

Goal (user's words, 2026-12-08): "用 loome 管理整个流程，来保证每个 issue 都只在确实需要 hitl 或者完成时停下，而不要被不必要的权限请求或者没意义地停下".

So the unit is the **issue run**, and every time it stops, the stop must be one of two legal kinds:

- **DONE**: the issue's completion evidence holds (delivery status, checks, verification);
- **HITL**: a hard gate from `asking-the-user.md` / tiers T2–T7 of [autopilot-and-hitl-loop.md](autopilot-and-hitl-loop.md) §6, an explicit user pause, a real product/architecture decision, or a conflict with a recorded decision.

Every other stop is **avoidable** and has one of three causes: an unnecessary **question**, an unnecessary **permission prompt**, or a **pointless stop** (turn ends mid-chain with nothing asked, "shall I continue?", waiting on something the agent could do).

## 1. Current state

| Piece | Acts on | Blocks? |
| --- | --- | --- |
| `rm-guard`, `secret-guard`, `commit-gate`, `doc-size` | effects (tool calls, files) | yes |
| `capture-prompt/stop/ask`, `signal_hook`, `feedback-trigger` | turns, tool errors | no (record only) |
| `core/decisions/` review/record | user answers → decision store | no (on demand) |
| `core/handoff/hitl.py` | HITL items with deadline and "do not" default for hard gates | n/a (autopilot) |
| `asking-the-user.md` `HITL-1..7`, EQ/SKIP/GATE | rule text | no (model compliance) |
| `auditing-permission-prompts` (`scripts/audit.py`) | permission prompts and "继续" nudges, after the fact | no |
| autopilot design (tiers T0–T7, ceiling T1, run store) | unattended runs | designed, phase 1 not built |

Nothing knows which issue a stop belongs to, nothing checks *why* a turn ended, and nothing checks questions.

Where stops come from, and where a hook can see them before the user does:

| Stop cause | Channel | Hook point |
| --- | --- | --- |
| question | reply body | Stop (`last_assistant_message`; `decision: block` makes the agent continue; text already shown) |
| question | Desktop next-step box (`mcp__ccd_turn__wrap_up` `ask`) | PreToolUse on that MCP tool: deny before the box is drawn |
| question | `AskUserQuestion` | PreToolUse deny |
| question | relayed between sessions | PreToolUse on `SendMessage` in the relaying session |
| permission prompt | host approval dialog | permission rules, sandbox, PreToolUse allow/deny, PermissionRequest hook, auto-mode classifier |
| pointless stop | turn ends with no question and no DONE | Stop hook only |

## 2. Numbers from this machine (aggregates only)

**Questions** (capture ledger, ~3 weeks; 2,223 entries, 495 user prompts, 29 AskUserQuestion events): 210 user replies answered a question in the previous assistant message. 29 (14%) were "按推荐/可以", 24 (11%) a go-ahead on a reversible local step, 14 (7%) a go-ahead on a gated action (push, merge, deploy, DDL), 91 (43%) substantive answers, the rest follow-ups or unclassified. About **a quarter of questions were avoidable** under the existing rules. In 1.1.2, 55 of 645 recorded decisions adopt a recommendation and 9 were already settled by the progress session "按用户授权的原则" without asking.

**Permission prompts** (`audit.py --days 21`, both hosts; 1,391 prompts in 947 sessions):

| Host | Fixable (rubric B: equivalent approval-free route or a narrow allow rule exists) | Keep human (C) |
| --- | --- | --- |
| Antigravity | 908 — almost all "path outside project" (possible shell-syntax trigger) | 40 |
| Claude Code | 78 — mainly `rm -rf` on temp/rebuildable dirs (56), writes, `cd … && git` | 363 — `git push` 81, `rm -rf` 43, `start_session` cards 88, question tool 163, destructive git 14 |

So permission noise is dominated by **one Antigravity pattern** (fixable by rules, no model) and, on Claude Code, by prompts that should stay but partly come from the same avoidable questions (163 question-tool prompts) and session-offer cards (88).

**Pointless stops** ("继续"-type nudges found by the audit, 31): waited for a user physical step 10, background task 5, stopped mid-task without asking 5, asked to proceed in text 3, wrap_up go-ahead 2, short reply to a question 5, quota 1. Roughly **10 of 31 are truly pointless** (mid-task stop, "proceed?" in text or wrap_up); the physical-step and quota ones are legitimate but could be turned into HITL items that do not block other work.

Caveats: keyword classification, counts indicative only. Wait times are measured for 9 prompts (median 128 s), so time lost is not yet quantifiable.

## 3. Prior art (reuse)

- Claude Code: Stop/SubagentStop `decision: block` + reason (guard with `stop_hook_active`); PreToolUse `permissionDecision` on any tool, MCP included; hook `type: "prompt"` (small model judges hook input) and `type: "agent"` (subagent that can read files, e.g. query the decision store); auto mode classifier with fixed always-ask categories; permission allow rules.
- Codex CLI: approval policies (`untrusted`/`on-request`/`never`) plus sandbox, "approve for session" memory; hooks exist in recent versions but turn-end blocking must be checked per version. Antigravity: loome's adapter rules; no turn-end block known.
- Frameworks: LangGraph `interrupt()` + checkpoint resume; OpenAI Agents SDK `needs_approval` with remembered approvals; Cline/Roo auto-approve per category with a request cap. Shared pattern: **category policy + remembered choices + a non-overridable dangerous list**. None checks free-text questions or idle stops; that is loome's part. loome already has the remembered choices (decision store) and the dangerous list (tiers T2–T7, `hitl.py` "do not").

## 4. Design: a stop contract per issue

One rule, enforced in code: **a turn that belongs to an issue run may end only with a stop reason** — `done` (with evidence) or `hitl` (gate class + one question with a recommendation, opened as a `hitl.py` item). Hard-gate detection runs first, in plain code (tool names, command classes, tier mapping, `hitl.py` gate classes, explicit pause words); whatever it matches always reaches the user. Models may only *remove* a stop, never answer a gated question or approve a gated effect.

Three levers, one per cause:

1. **Permission prompts → rules, not models.** Turn `audit.py` from an on-demand report into a recurring job whose B-class output becomes proposed allow rules / EQ spellings per host (user approves each, as today). The Antigravity "path outside project" pattern alone is ~65% of all prompts. C-class stays.
2. **Questions → question check** at Stop and at PreToolUse on `wrap_up` / `AskUserQuestion` / `SendMessage`: avoidable-continue, adopt-recommendation, or already answered by an in-force decision (`data q`) → deny with "proceed under HITL-3 / D-xxx, report it".
3. **Pointless stops → completion check** at Stop: the turn has no question and the issue is not DONE (delivery status / `following-development-process` evidence) and no HITL item is open → block with "next ready step is …". Waiting on a physical step or quota becomes a HITL item and the run continues with independent work (`HITL-5`).

Issue binding: the run store from the autopilot design (or, attended, the session's linked requirement/intake id) gives each session an issue id; the ledger, audit and HITL items are keyed by it, so per-issue reports show "stops: n done, n hitl, n avoidable (by cause)".

## 5. Options, thin to thick

| | A. Measure | B. Bounce back | C. Policy auto-answer |
| --- | --- | --- | --- |
| What | per-issue stop ledger: classify every stop (done / hitl / avoidable by cause) offline; permission audit on a schedule with rule proposals | A + Stop and PreToolUse hooks deny avoidable questions and pointless stops, once per turn, for categories A proved ≥95% precise | B + user-owned category policies ("adopt recommendation for UI details in 1.1.2") auto-answer and record `decided_by: policy:<id>` |
| Removes | nothing directly; permission rules the user approves remove most Antigravity prompts | ~25% of questions, ~1/3 of "继续" nudges, already-answered repeats | recommendation-adoption questions with real options |
| False-stop risk | none | agent continues where the user wanted a say; mitigated by precision threshold, one bounce per turn, an end-of-turn "decided under rule X" list, pause and decision conflicts as hard gates | policy drift; mitigated by expiry, digest, revoke; policies cannot name hard-gate classes (schema refuses) |
| Cost per turn | 0 (offline; a few cents a week of small-model labelling) | asking turns: small-model prompt hook 1–3 s, ~1–2k tokens; store lookup via agent hook 5–15 s; plus one continuation when bounced | as B |
| Hosts | all with capture adapters (Claude Code, Desktop, Codex, Antigravity) | Claude Code CLI and Desktop fully; Codex where turn-end hooks block, else A; Antigravity A plus rules | as B |

## 6. Recommendation and first step

Do **A** now, with the permission-rule lever, because it needs no model in the loop and covers the largest cause; move each category to **B** when A's numbers justify it; C is a later decision.

First step:
1. Issue binding: tag ledger and audit records with the session's issue id (requirement / intake / run id) where known.
2. `capture-ask-pre`: record-only PreToolUse on `mcp__ccd_turn__wrap_up|AskUserQuestion|SendMessage` so structured asks and relays are captured.
3. A `stops report` command: classify each stop (code-level hard-gate check first, then a small-model label), join with the user's reply, print per issue and per cause with precision.
4. Schedule `audit.py` weekly; propose the Antigravity path rule and Claude Code temp-`rm` EQ spelling first.

## 7. Desktop resume experiment (2026-12-08)

The user wants interrupted Desktop sessions resumed automatically, with computer use only as a fallback. Tested on this machine with a throwaway session holding a code word:

| Step | Result |
| --- | --- |
| `kill -9` the session's Claude Code process, then send it a message from another session | delivered; the app restarted the process (new pid) and the session answered with its code word: context kept |
| kill it again; a one-time Desktop scheduled task sends the message | task ran ~1 min after its time, delivered, session answered correctly; no permission prompt |

Findings: a Desktop scheduled task can act as the watchdog (list issue runs via loome, message the stopped sessions with loome's resume text). In a scheduled-task run `SendMessage` is refused ("a session nobody opened in this app"); `mcp__ccd_session_mgmt__send_message` works. The task does not inherit the creating session's permission mode; this run needed no approval, but a watchdog that also runs loome commands must have its mode set by the user in the task's page. Not tested: a real reboot (missed tasks are documented to run on next app launch; needs the app as a login item), a session stuck on a permission prompt (a message cannot answer it; prevention by rules and hooks only), recurring tasks' up-to-15-minute dispatch delay, and the computer-use fallback (not needed so far).

Open questions for the user:
- Q1: Accept A plus the permission-rule lever as step one?
- Q2: In B, is one bounce per turn plus an end-of-turn "decided under rule X" list enough visibility?
- Q3 (answered 2026-12-08): acceptance criteria are defined before an issue is executed ("在执行 issue 前的时候需要定义好完成的验收标准，一般要包括测试用例、或者其他的内容"); DONE is checked against them. Where the user must accept the result, the acceptance itself is a HITL item ("是的").
- Q5: Automatic start and resume after a crash or reboot reuse the autopilot run store and tick ([autopilot-and-hitl-loop.md](autopilot-and-hitl-loop.md) §5); should Desktop sessions get a hand-off item only (as designed), or should issue work move to CLI background runs so it can resume by itself?
- Q4: Relayed questions: check at the dev session, the progress session, or both?

## 8. Phase 1 as built (2026-12-08)

The user approved the four blocks together, hooks in observe mode, the hard-gate rule active from day one, enforce per category later. Reference: [core/hooks/README.md](../../core/hooks/README.md) (Stop control), `delivery.py stops --help`.

| Block | Built | Where |
| --- | --- | --- |
| Binding and acceptance criteria | `stops bind / lookup / ready / criteria / done / pause`; `ready` refuses an issue without criteria (default source: the item record's `acceptance`); autopilot runs resolve through the run store | `core/workflow/stops.py`, `<state-root>/data/stops/issues.json` |
| Stop-judgement hooks | `stop-judge` (Stop) and `stop-judge-ask` (PreToolUse on the question, next-step and cross-session send tools); per-cause mode `observe` (default) or `enforce`; one bounce per turn; `stops report` | `core/hooks/stop_judge.py`, `<state-root>/stops/records.jsonl` |
| Permission-rule proposals | `stops proposals --audit <dir>`: one proposal per fixable (A/B) kind and host, spelling or narrowest rule, count; prints only | `core/delivery-workflow/stops.py` |
| Desktop watchdog | `stops watchdog --session ID=STATE … [--mark]` and the scheduled-task prompts (`stops task --print watchdog\|audit`) | `adapters/claude-code/stops/` |

Differences from the proposal, and why:

- **No wording is matched.** §4 named "explicit pause words" and §5 a keyword-style question check. The recorded decision "harness forbids enumerating natural-language copy" (2026-12-01) rules that out for hook code, so the classifier reads structure only: a gate the agent declares as `[hitl:<gate>]` (new rule `HITL-8`), the command class of a command named in the ask (the list cannot be complete, so a bounce never claims the step is safe), an app action, the issue's pause flag (`stops pause`, set when the user pauses), open HITL items, the shape of the ask (one go-ahead button; an option marked recommended). A free-text question with none of these is `uncertain:question`: recorded, never bounced. Judging those needs the small-model step that phase 1 leaves out.
- **Bounce is a second look, not an answer.** The bounce reason tells the agent to proceed under the named rule or to ask again with the gate declared; the second ask in the turn always passes. Nothing answers a question for the user.
- **Session ids.** Hooks see the host's session id, the watchdog needs the Desktop id: a binding keeps both (`--session` or `--cwd`, plus `--desktop-session`).
- **One stop per turn.** An ask that reaches the user (always in observe mode) marks the turn, so the turn's own Stop is not counted or bounced as idle and the watchdog does not resume a session that is waiting for an answer.
- **Watchdog cap.** Three resume messages to one session without a newly met criterion stop the resumes (`resume_cap`) and the task reports it. A session whose last recorded stop is a gate, an unclassified stop or an ask that reached the user is not resumed.
- **Watchdog pre-check (2026-12-16).** Most scheduled runs had nothing to resume, so the prompt hook blocks the watchdog's own prompt, before any model call, when no bound session could be resumed even if every one of them were stopped. It refreshes a stale index first, names `resume_cap` issues in the block reason and fails open.
- **Core names no host tool** except the matcher of `stop-judge-ask` in `core/hooks/pointers.json` (the one place hooks are declared); the hook recognises the tools by input shape, and the ask protocol (`shapes.json`), session states and task prompts live in the adapter.

**Automatic binding (same day, the user: "所有的都应该自动应用").** Binding is no longer a per-issue step. The `stop-bind` session-start hook, and the stop hooks for a still-unbound session, place a session from records: the run store (worktree, branch), then an index of the record store's work items (work folder; the work item's key as a whole token of the branch or linked-worktree name). `work-item start` refreshes the index; `stops backfill` binds existing sessions. Ambiguous or no match stays unbound and is never bounced. Criteria come from the work item's own `acceptance`; a work item without them is bound, flagged `no criteria` in the report and not judged. A session its own directory and branch cannot place (a shared main checkout, a branch without an issue key) is bound by inheritance from the session that started it, by its agent declaring the work item (`stops bind <work-item>`, told in one line at session start), or by the one work-item key in its first prompt; `stops report` shows the coverage by source.

Phase 1 left out default enforcement, model judging, the computer-use fallback, Codex and Antigravity turn-end blocking, scheduled task creation and precision reporting.

## Interactive work sessions

Codex, Antigravity and Claude Code now register session, prompt and Stop hooks. A prompt asks the agent to identify development and test work and use `stops track` to renew the exact issue, create a child task, or register standalone work. A passive match can answer a status question without authorizing work. Existing enforcement settings still govern each cause.

The owner collects failures from workers and records each repair and retest on the same case. An outstanding case prevents completion. The issue stores the progress summary. Private binding and turn files use the existing writable data directory, with read-through for older installs. See [Stop control](../../core/hooks/README.md#stop-control) for host limits and [session ownership](../../core/skills/following-development-process/references/development-process.md#session-ownership) for the commands and verification steps.

