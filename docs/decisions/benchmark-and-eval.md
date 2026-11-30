# Decisions: Benchmark and eval

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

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
- **It uses the same benchmark as the harness benchmark.** 〔Agent's reading: "the highest" is probably a mistranscribed word; "the benchmark of the highest I have mentioned" is taken as the harness benchmark the user described for the eval loop on 2026-11-27, with tasks mined from sessions and merge requests, a focus on orchestration, skills, tools and code review, and runs on several models.〕
- The comparison design is in workspace `project/research/harness-skills-framework/eval-loop.md`, §11.

### 用户原话

> What's the current situation? I think if we can have a first version and then compare it with our current workspace to validate if it can work as we want, you should actually test them with a benchmark. This should be the same as the benchmark of the highest I have mentioned.
>
> However, a subtle difference now is that we are currently comparing the harness loom to our current workspace, instead of comparing two versions.
