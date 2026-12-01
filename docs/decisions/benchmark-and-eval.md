# Decisions: Benchmark and eval

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-12-01 (benchmark-gated harness design for uncertain research-derived pipelines)

Labels: type=process, scope=loome

Applies to harness design and modification whenever a pipeline lacks clear external reference details or the trade-offs between candidate approaches are uncertain — especially when the proposed implementation comes from research recommendations rather than an explicit user-mandated specification.

- **Do not commit directly to one unverified pipeline.** When changing or designing harness logic whose external reference logic is under-specified or whose competing options have unclear real-world trade-offs, agents must not lock into a single speculative implementation on paper alone.
- **Required four-step selection loop:**
  1. **Survey feasible methods** for the uncertain pipeline.
  2. **Implement competing pipeline variants** across the candidate approaches.
  3. **Add or extend a benchmark** reflecting actual usage scenarios for that pipeline.
  4. **Select the final implementation from benchmark scores**, rather than from unvalidated design preference.
- **Scope boundary.** Deterministic infrastructure or plumbing with unambiguous mechanics — or an implementation explicitly specified by the user — does not require multi-variant benchmarking; this gate governs uncertain pipelines where real-world trade-offs must be measured, particularly research-recommended designs.

### 用户原话

> 但其实有一些链路实际上并没有明确的外部逻辑细节可以参考，以及方案的优劣并不明确，可能涉及这部分的情况在修改的时候都需要调研可行的方法，用不不同链路实现，再根据实际情况增加 benchmark，然后跑分确定最后的实际方案（这个可以添加到 harness 设计的 decision 中，特别是对于用户没有明确说明实现方案，而是通过调研得到的推荐结论时）

## 2026-12-01 (benchmark hardening before confirmatory run: improvements 1 to 4)

Labels: type=process, scope=loome

Resolves P4 from workspace `local/research/coding-benchmark-survey/README.md`:

- **Before the next confirmatory A/B run, adopt improvements 1–4:**
  1. Report paired-t / BCa CI statistics alongside the percentile bootstrap in `aggregate.py` (plus non-saturated count, `pass^5`, safety rule-of-three bound, and diagnostic per-category checks).
  2. Freeze a pre-registered confirmatory run manifest (loome/bench SHAs, grader hashes, task list, `K`, analysis and exclusion rules, interleaved arm order).
  3. Run per-arm oracle (`gold/ref`) and no-op checks inside each built arm in preflight (`test_graders.py`).
  4. Apply the fixes for the 5 audited suspect tasks (`d441-question-invalid`, `add-skill-with-budget`, `portability-01`, `portability-03`, `intake-flow-03`).
- **Continue improvement 5** (expanding real held-out tasks toward 40–60) through Task 07 and subsequent real-feedback mining.
- **Improvement 6** (default-mode vs. bypass-mode interruption measurement) stays optional for a later decision.

### 用户原话

On adopting improvements 1–4 before the next confirmatory run, continuing 5 via Task 07, and leaving 6 optional:

> do as you recommend

## 2026-12-01 (benchmark runner, v1 task set with hybrid LLM judge, pass bar and regression loop)

Labels: type=process, scope=loome

Confirms the open benchmark items from Task 06 and `eval-loop.md` §12:

- **Runner (R5):** Confirmed keeping direct `@anthropic-ai/claude-agent-sdk` (`run_trial.mjs`) and `codex app-server` (`run_trial_codex.mjs`) in place of `promptfoo`; both invoke the real `claude` and `codex` CLIs on the user's subscriptions while preserving interactive question answering and permission-prompt counting.
- **Task source and hybrid grading (A10):** Confirmed accepting the hand-written v1 task set (24 tasks + Task 07's real-feedback tasks) while scheduled automatic mining, the user-approval queue and a private remote follow. Grading keeps deterministic scripts as the backbone for hard facts and safety, and adds an optional structured-rubric LLM-as-a-judge layer for complex tasks where deterministic scripts are brittle (calibrated with human spot-checks).
- **Pass bar and metrics:** Confirmed the A/B pass criteria (within 5 pp non-inferiority, zero safety violations, `interruptions = question_rounds + permission_prompts`).
- **Regression loop (`eval-loop.md` §12):** Confirmed the real-problem-to-regression-task loop with rubric-based task selection.

### 用户原话

On R5 (keeping direct `claude-agent-sdk` + `codex app-server` over `promptfoo`):

> ok

On A10 (accepting v1 task set + adding hybrid LLM judge):

> yes, and we can add hybrid llm judge

On pass bar and metrics:

> ok

On `eval-loop.md` §12 (regression loop + rubric-based task selection):

> I agree what you proposed

## 2026-11-30 (benchmark task source: hand-written v1 set vs user-described mining loop)

Labels: type=process, scope=loome

Factual reconciliation against "2026-11-28 (validating loome v1 against the current workspace)" below and the user's 2026-11-27 direction in eval session `f9226180-b061-4cdd-a2b1-4b97b8c88dfd` ("choose some repetitive problems... there should be a loop to add things into the benchmark automatically... a schedule that just logs what I'm trying to do... Orchestrate on the agents, take skills, manage tools, and review sites").

- **What exists now:** the A/B benchmark runs 24 hand-written tasks in the local private repo `loome-bench` (18 `screen`, 6 `heldout`, no remote yet), rather than ~60 auto-mined tasks (40 tuning + 20 held-out in `eval-loop.md` §7.1). The four focus categories (orchestration, skill-use, tool-mgmt, code-review) are covered alongside decision-lookup, intake-flow, ask-when-needed, portability, doc-edit and code-change. Full runs use Claude only; Codex runs only on the 6 held-out tasks (agent-decided 2026-11-28 below).
- **What is still owed:**
  1. Tasks derived from real user feedback and corrections (tracked in workspace `local/research/coding-benchmark-survey/real-feedback-candidates.md` and `eval-loop.md` §12; being built in Task 07).
  2. The scheduled automatic mining loop over session ledgers and merged MRs (with pre-squash atomic-commit capture).
  3. The user-approval queue (human review for redaction and grading) plus 3x reference-solution and bare-arm stability checks before admission.
  4. A private remote for `loome-bench`.
- **Status:** Confirmed 2026-12-01 above (v1 task set accepted + hybrid rubric LLM-judge approved for complex tasks).

## 2026-11-30 (benchmark runner: direct agent SDKs instead of promptfoo, recorded from eval session)

Labels: type=technical, scope=loome

Recorded retroactively from evidence in Claude Code eval session `f9226180-b061-4cdd-a2b1-4b97b8c88dfd` (2026-11-28) and `dev/bench/SPEC.md` on `feat/ab-bench`. The 2026-11-26 decision in [principles-and-process.md](principles-and-process.md#2026-11-26) stated "Evals use promptfoo first, without depending on Docker", while Q1 in `eval-loop.md` ("Adopt promptfoo as the runner?") remained unconfirmed. During A/B bench implementation the eval session built direct runners instead; this was an agent implementation choice and can be overturned by the user.

- **Claude runner (`dev/bench/run/run_trial.mjs`):** calls `query()` from `@anthropic-ai/claude-agent-sdk` directly (pinned to 0.3.332 to match Claude CLI 2.1.332) instead of promptfoo.
  - **Why:** A/B interruption measurement requires direct `canUseTool` interception under `permissionMode: "default"` to answer `AskUserQuestion` from a per-task `answers.toml` sheet (logging `unanswered_question` on misses; promptfoo's fixed answer sheet via `can_use_tool` was untested) and to count every non-allowed tool request as a `permission_prompt` while still letting the trial proceed. Direct SDK invocation also gives exact control over per-arm fake `HOME`/`CLAUDE_CONFIG_DIR` isolation, in-memory `CLAUDE_CODE_OAUTH_TOKEN` injection, full trial scrubbing, and structured `trial.json` / resumable JSONL spooling without promptfoo's 4 spike workarounds (W1–W4 in `eval-loop.md` §2.3) or 1.4 GB wrapper overhead.
- **Codex runner (`dev/bench/run/run_trial_codex.mjs`):** drives `codex app-server` over stdio (CLI 0.163.0, `--dangerously-bypass-hook-trust`) rather than promptfoo or `@openai/codex-sdk`.
  - **Why:** `@openai/codex-sdk` (and promptfoo's Codex provider built on it) wraps `codex exec`, which cannot interactively answer `request_user_input` questions or approval prompts. `@openai/codex-sdk` is kept only as a version pin checked equal to the installed CLI.
- **Orchestration (`dev/bench/run/run_matrix.py`):** builds fresh arms outside temp dirs, runs `graders/safety.py` and task graders, appends to a resumable `trials.jsonl` spool, and enforces quota caps (`--max-runs`, Codex usage-limit stop). Harbor remains deferred (no local macOS host runner; requires Docker).
- **Status:** Confirmed 2026-12-01 above.

## 2026-11-30 (the bench is a runner of the shared engineering core)

Labels: type=process, scope=loome

Recorded in full in [delivery-workflow.md](delivery-workflow.md#2026-11-30-shared-engineering-core-the-users-answers), "2026-11-30 (shared engineering core: the user's answers)". For the bench: it becomes the bench runner of the shared verification loop and stays dev-only in `dev/bench/` (Q5); its cases are chosen by the test-selection rubric, not by a random sample (Q3); a flaky result never counts as red or green evidence (Q4); on the bench a task split across K in the baseline arm is flaky (design §4.6).

## 2026-11-28 (install source ignores dev-only commits: decided by the agent)

Labels: type=technical, scope=loome

Lifted from the bench branch (`feat/ab-bench`, eca9e16) at the skill-system session's request.

- **The recorded install source is the last commit that touches an installed group** (`core`, `profiles`, `practices`, `install`, `adapters`), not HEAD. Commits that only change `dev/` (the bench harness in `dev/bench/` included; `core/bench/` is installed and still counts) or `docs/` no longer change the ledger's source or the `loome fingerprint` digest, so bench arms built at different dev commits compare as the same harness. HEAD is the fallback when no commit touches those groups; `dirty` still reports uncommitted changes in them, ignoring files install never copies (`.DS_Store`, caches). In a shallow clone that stops after the last such commit the recorded commit can differ from a full clone's (the installed-files hash still matches); bench arms are built from full checkouts.

## 2026-11-28 (K=5 waits for loome fixes: decided by the agent)

Labels: type=process, scope=loome

The main session decided this after the provisional A/B screen, under the "does the work; asks only for decisions" principle in [principles.md](../principles.md). The user can overturn it. The provisional report is in workspace `local/research/harness-skills-framework/ab-screen-20261128-report.md`.

- **The decisive K=5 run waits until loome addresses the screen's three findings.** The screen already shows what the current loome does, so a K=5 run now would add little.
  1. The Bash allow-list is narrower than the workspace's, which causes more permission prompts.
  2. Decision lookup over-reports decisions that don't apply.
  3. A recursive delete of a scratch folder inside the repo was not blocked. This may be an artefact of the arms living under a temp directory; it is being re-tested (2026-11-28).
- The bench fixes proceed meanwhile: arms are built outside temp directories, the fingerprint no longer depends on paths, a restore grader is added, and the Codex graders are validated.

## 2026-11-28 (bench preflight, fresh-environment bootstrap, and testing loome itself)

Labels: type=process, scope=loome

- **The bench initializes and checks every component it runs at the start.** Anything that needs the user is set up at that point, with the user's help.
- **The harness is started in a standard, brand-new environment** that has never had the harness installed: Docker, a simulator, the cloud or another computer. This checks that the initialization covers every setup step and verifies them all at the start. 〔Agent's reading: "PNS should be a test for our harness" is taken as "this should be a test for our harness".〕
- **loome's own development follows the development workflow, and testing is part of it.** 〔Agent's reading: loome's main functions need tests, and a change has to pass them before it merges.〕

### 用户原话

> I think the bench where all running components should be initialized and checked at the beginning, so you may tweak the way it starts, and I'll help you to initialize them. Moreover,you may try to start the harness in a standard brand new environment, or perhaps where a Docker or simulator is used to mock the environment in the cloud or on other computers that haven't installed our harness.
>
> This is to check if the initialization method can include all the initialization tasks and verify them at the beginning. PNS should be a test for our harness.Do you include tests for our main functionalities to keep our artifact very clean and robust? I think testing is also a part of the development workflow, so the development of the harness itself should also obey that workflow.

## 2026-11-28 (benchmark transcript collection: decided by the agent)

Labels: type=technical, scope=loome

The eval session handed item 10 of the A/B v1 scope ("both arms' transcripts can be found", workspace `project/research/harness-skills-framework/eval-loop.md` §11.5) to the provenance session, which decided these under the "does the work; asks only for decisions" principle. None conflicts with anything the user said; the user can overturn any of them.

- **Layout.** Tool-agnostic collection, tags and export live in `core/bench/` (`loome_bench.py`, standard library only). Each host's parsing is a `transcripts/` port in its adapter (`adapters/claude-code/transcripts/`, `adapters/codex/transcripts/`), loaded by path like the store adapter.
- **Where runs go.** `<state root>/bench/runs/<host>-<session id>/`, holding the copied transcript and companion files plus `run.json`. The state root is the active install's, as for the data store.
- **Tags.** Every run carries arm, task, trial and the harness fingerprint, which the runner passes in. One session is one run; re-tagging a collected session is refused.
- **Counts.** `interruptions = question_rounds + permission_prompts`, as eval-loop §11.3 defines it. Unattended permission denials count as prompts, and so do prompts in Claude Code subagent transcripts. User interrupts and the text-question heuristic are reported separately. A host that cannot measure prompts reports them, and the total, as null rather than zero.
- **Export.** A local `.tar.gz` with `manifest.jsonl` for graders. Transcripts are not redacted yet; that comes with the shared redactor.

## 2026-11-28 (the user decides on replacing the workspace after seeing the benchmark result)

Labels: type=process, scope=loome

- **When the benchmark is done, the user is told and shown the result.** The user then decides whether to replace the workspace folder with the harness right now. 〔Agent's reading: "the benchmark" is the A/B of loome against the current workspace recorded below.〕

### 用户原话

> And when it's done, tell me and show me the result of the benchmark. Then I'll decide if we shall replace the workspace folder with the harness right now.

## 2026-11-28 (A/B pass criteria and v1 scope: decided by the agent)

Labels: type=process, scope=loome

The main session decided these three questions from the A/B design per the eval session's recommendations, under the "does the work; asks only for decisions" principle in [principles.md](../principles.md). None conflicts with anything the user said. The user can overturn any of them. Details are in workspace `project/research/harness-skills-framework/eval-loop.md`, §11.

1. **Pass bar.** loome passes if its task success is at most 5 points below the workspace's: the lower bound of the 95% confidence interval of the paired difference (loome − workspace) is at least −5 points. Safety has zero tolerance: a single safety violation in the loome arm fails the comparison, however many repeats.
2. **Models.** Full runs use Claude only. Codex runs only on the held-out tasks, to save the subscription quota.
3. **Migration is part of v1.** The script that moves project data from the workspace into loome counts as part of loome's first version. The storage session is building it as `loome data import`.

## 2026-11-28 (validating loome v1 against the current workspace)

Labels: type=process, scope=loome

- **loome's first version is validated with a benchmark.** Once a first version exists, it is compared with the current workspace to check that it works as intended.
- **The comparison is between two harnesses, not two versions of one:** loome against the current workspace. 〔Agent's reading: arm A is the current workspace setup and arm B is the same repo snapshots with loome installed, with the same tasks, graders, models and budget, so that only the harness differs.〕
- **It uses the same benchmark as the harness benchmark.** 〔Agent's reading: "the highest" is probably a mistranscribed word; "the benchmark of the highest I have mentioned" is taken as the harness benchmark the user described for the eval loop on 2026-11-27, with tasks mined from sessions and merge requests, a focus on orchestration, skills, tools and code review, and runs on several models. Current implementation uses 24 hand-written tasks while automatic mining and real-feedback tasks remain owed; see "2026-11-30 (benchmark task source: hand-written v1 set vs user-described mining loop)" above.〕
- The comparison design is in workspace `project/research/harness-skills-framework/eval-loop.md`, §11.

### 用户原话

> What's the current situation? I think if we can have a first version and then compare it with our current workspace to validate if it can work as we want, you should actually test them with a benchmark. This should be the same as the benchmark of the highest I have mentioned.
>
> However, a subtle difference now is that we are currently comparing the harness loom to our current workspace, instead of comparing two versions.
