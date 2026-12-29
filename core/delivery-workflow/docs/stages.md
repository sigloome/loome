# Phases and evidence

The engineering lifecycle the [`development-workflow`](../../skills/development-workflow/SKILL.md) skill follows. The project config chooses the entry points; this is the default lifecycle. `delivery.py gate` checks the evidence; whether a single task is done is judged by its own acceptance criteria in requirements management.

```mermaid
flowchart TD
  P0[Optional: product prototype on a proto/ branch] -. handoff .-> A
  A[Read the requirement and existing records] --> B[Map repos and same-name worktrees]
  B --> C[Split tasks and define interfaces]
  C --> D[Design, plan, and get needed confirmations]
  D --> E[Implement and record discussion and engineering work]
  E --> F[Test, review, sync each repo's spec]
  F --> G{Evidence matches the current version?}
  G -- no --> E
  G -- yes --> H[MR ready and test deployment]
  H --> I{This test version accepted?<br/>by a person or by loome, per review_gate}
  I -- no --> E
  I -- yes --> J[Merge to main and release, when authorized]
  J --> K[Check delivered docs, platform records and leftovers]
```

| Phase | Evidence needed to enter it | Work-item status |
| --- | --- | --- |
| `prototype` | optional, only for work that starts as a product prototype: the work item is created in it (`data update <WI-ref> --set phase=prototype --status ready`); a product manager builds the prototype on its own `proto/<name>` branch and records product and technical decisions and acceptance cases ([prototype-flow.md](prototype-flow.md)) | `ready` |
| `selected` | the iteration and task identities and scope; it does not mean development started. Coming from `prototype`, also `handoff`: `prototype_branch` (`proto/<name>`), `acceptance_cases` (more than 0) and `open_product_decisions: 0`; `gate advance` also refuses while the iteration has no `acceptance` criteria or a product decision linked to it is still `proposed` | `ready` |
| `prepared` | `readiness`: repos, toolchain, isolated worktree and interface boundaries checked | `in_progress` |
| `planned` | `plan`: task graph, acceptance, owned files and dependencies settled; needed design and plan confirmations obtained. `ui_basis`: each page's design basis. after a prototype handoff, `gate advance` also refuses while a `technical` decision linked to the iteration is still `proposed` | `in_progress` |
| `implementing` | `plan`; actual work sessions are recorded per task | `in_progress` |
| `verified` | `tests` (a valid loome test run, see [Test runs](#test-runs-the-tests-and-regression_test-gates)), `review`, `render` (automated functional rendering); actual changes, cross-repo scenarios, commands and limits | `verifying` (testing) |
| `mr_ready` | `tests`, `review`, `specs`, `render`; each repo's check report and semantic review, in the repo's format | `verifying` (testing) |
| `test_deployed` | the above plus `design_check`, `proposals`, `test_deploy`: actual test version, entry, pipeline, business scenario | `verifying` (testing) |
| `accepted` | the above plus the acceptance the [review gate](#review-gate-who-accepts) asks for: `human_acceptance` (`person`, `confirmed_at`, the version) or `agent_acceptance` (`verifier`, `confirmed_at`, the version) | `verifying` (awaiting release) |
| `merged` | the above plus `merge`: the actual merge and its authorization, with `commit` (what landed on the target); "mergeable" does not count. Open pre-release intake items (`blocks_release` and `warns_release`) emit `WARN` reminders without blocking | `verifying` (awaiting release) |
| `released` | `production`: actual production version, release authorization and check. Open `blocks_release` intake items **block** release (`BLOCK released`); open `warns_release` and `blocks_completion` items emit `WARN` reminders without blocking. Declared `pre_release` entries in `release-checks.json` are enforced (`post_deploy` entries never block `released`). Records `released_at` on the work item if not already set | `released` |
| `completed` | `production`, `documents_delivered`, `requirements_synced`; nothing unsynced may be reported as done. Open `blocks_release` and `blocks_completion` items **block** `completed`; both `pre_release` and `post_deploy` entries in `release-checks.json` are enforced | `done` |

The `tests` evidence is the item's own tests passing ([tests.md](tests.md)): list the passing runs' `TR-…` aliases in its `runs`; the gate reads those records and accepts nothing typed by hand. Before a merge into a main branch, the repo's full-suite policy applies. The reviewer applies [test-rubric.md](test-rubric.md).

Plan the [speed matrix](speed-rubric.md) with scope and budgets. Link it from `tests` at verification and MR review. Recheck on the deployed build for both acceptance modes and for authorized production verification. A stage checker PASS or branch-only review does not certify speed. Route long tests and all fixes found during testing per [IS-1..4](../../rules/delegation.md).

The `review` evidence includes the decision recheck (review check DV-11): `delivery.py decisions <iteration> --path <repo>:<path> …`, one `--path` per changed file. It pulls the decisions linked to the iteration and those whose scopes cover the changed files, and flags superseded, revised and undecided ones and conflicting pairs; the reviewer then checks that the decisions in force don't contradict each other and that the code obeys each one. A conflict between decisions goes to the user.

Bugs add `root_cause` and `fix_decision` (planned on), `regression_test` (verified on) and `reporter_notified` (completed); see [bug-workflow.md](bug-workflow.md).

## Review gate: who accepts

`delivery.policies.review_gate` decides per iteration whether a person accepts the work (`required`) or loome does (`auto`). It changes only who accepts: tests, review, the other evidence and the authorization to merge into a shared main, deploy or release stay as they are.

```json
"review_gate": {
  "default": "auto",
  "rules": [
    {"when": {"type": ["bug", "improvement"]}, "gate": "auto"},
    {"when": {"work_item": ["1.1.2"]}, "gate": "required"}
  ]
}
```

- Order: the work item's own `review_gate` field, else the first matching rule in `rules`, else `default`. Each rule's `when` object may specify `work_item` (or legacy `iteration`) globs matched against number, alias or requirement ids, and/or `type` (a non-empty list of work-item types such as `["bug", "improvement"]`). When multiple keys appear in one `when` object, all of them must match.
- A large business iteration that no rule matches gets the field when it is created: `delivery.py data update <iteration> --set review_gate=required`. The same field set to `auto` exempts one requirement; only the user decides that.
- An intake item linked to several iterations needs a person when any of them does, also for the iteration started from it. A `review_gate` field on that own iteration decides alone. When a child work item's own record explicitly matches a `when.type` rule whose `gate` is `auto` (for example `{"when": {"type": ["bug", "improvement"]}, "gate": "auto"}`), a parent or linked iteration's rule match does not override that child back to `required`; an explicit `review_gate: "required"` field on the parent/linked record still guards it unless the child sets its own `review_gate: "auto"`. Non-`when.type` (`when.work_item`/`when.iteration`) `auto` rules never override a linked or parent `required` rule.
- Without a policy, or when the requirement is not in the store, a person accepts. A malformed policy blocks. The older `human_acceptance_before_merge` is read only when `review_gate` is absent (`true`: `required`; `false`: `auto`).
- **`agent_acceptance`** is the verdict of an agent that did not implement the work: it goes through every acceptance criterion on the matching test version (runs the app, browser or device, or compares screenshots, as the criterion needs) and keeps the evidence. A criterion it cannot verify, or a failed one, is not a pass: fix it, or ask the person for that criterion. `human_acceptance` is also enough under `auto`.
- A ready autopilot branch under `auto` is accepted by an independent read-only review against the intake item (`acceptance.py`). This replaces only the branch-ready question (H4): it reads the code and runs nothing, so it is not `agent_acceptance` evidence for the `accepted` phase, which still needs the verification above on the test version. The verdict stays on the run, with what could not be judged listed in its record, and nothing is merged; a verdict that is not clean opens H4.
- A ready autopilot branch under `required` (unless the repository explicitly sets `auto_accept: false`) still runs the same independent read-only pre-review (`acceptance.review_branch`) before opening H4. A `review_must_fix` verdict auto-continues rework up to the configured retry budget instead of handing an unreviewed buggy branch to the owner. Once review finishes `clean` (or retries are exhausted / non-retryable failure occurs), H4 always opens for human acceptance (never auto-accepted or skipped) with `review_status` (`clean`, `must_fix`, or `failed`), the verdict summary, and the saved review JSON path attached in `outcome`, `binding`, and the H4 body (surfaced in `hitl list` and `h4_groups`).

### Per-repo auto-accept (`D-332f350e`)

AI auto-accept is configured per repository under `delivery.repositories.<repo>.auto_accept` (default: disabled). It accepts a boolean (`true` / `false`) or a policy object:

```json
"auto_accept": {
  "enabled": true,
  "max_retries": 3,
  "rebase_retries": 2,
  "fetch_retries": 3,
  "retry_backoff_seconds": 60,
  "max_backoff_seconds": 1800,
  "continue_on": ["check_failed", "review_must_fix"],
  "rebase_on": ["main_moved"],
  "backoff_on": [
    "fetch_failed",
    "review_quota",
    "review_malformed",
    "review_empty",
    "review_unavailable",
    "review_timeout",
    "review_failed"
  ]
}
```

- When explicitly disabled (`auto_accept: false`), both `self_apply.for_tick` (loome checkouts) and `acceptance.for_tick` (non-loome repos, overriding `review_gate`) return `None` and finished branches open H4 for human acceptance. When `auto_accept` is unset for a repo, `self_apply.for_tick` stays disabled and `acceptance.for_tick` falls back to `delivery.policies.review_gate` (which itself defaults to `required`).
- When explicitly enabled (`auto_accept: true` or an object with `"enabled": true`; for example, `loome` in `dev/loome-project.json`), loome checkouts run `self_apply.for_tick`, non-loome repos run `acceptance.for_tick`, and recoverable failures are handled automatically before opening H4:
  - Under `D-66b2d77d`, autopilot runs loome `self-apply` in two stages across up to `self_apply.max_parallel` (default `3`) concurrent slots via direct isolated session workers (`use_pueue: false`, `qos: false` by default): Stage A runs unlocked in isolated worktrees (rebase, `dev/check.sh --changed <base>`, `review_gate`), while Stage B acquires `self-apply.lock` only for final reconciliation, merge, push, reinstall, and sync. If `main` fast-forwarded on disjoint files during Stage A, Stage B fast-rebases onto `cur_main`, re-runs `dev/check.sh --changed cur_main`, reuses the clean review (`review_reused_after_disjoint_rebase`), and merges.
  - `continue_on` (`check_failed`, `check_timeout`, `review_must_fix`, `rebase_conflict`): resumes the run with failure details and review record path (for `rebase_conflict`, fetching the base branch into `refs/loome/rebase-base` in the remoteless worktree), up to `max_retries` (subject to `_maybe_auto_continue` liveness, loop detection, and `auto_continue.enabled`).
  - `rebase_on` (`main_moved`): retries rebase, check and review on the next tick, up to `rebase_retries`.
  - `backoff_on` (`fetch_failed`, `review_quota`, `review_malformed`, `review_empty`, `review_unavailable`, `review_timeout`, `review_failed`): retries with exponential backoff (`retry_backoff_seconds` doubling up to `max_backoff_seconds`), up to `fetch_retries`.
  - Environment transient blockers (`main_dirty`, `main_not_synced`, `fetch_failed`; D-a7075474 / D-9b711ba7): retry with exponential backoff up to `fetch_retries`; once exhausted, route to `ops_recovery` (`env_wait`, no human H4) latched on a generation token computed from `(repo, source_sha, target_sha, h4_answer_id, env_health)`. The same generation is an idempotent no-op; environment recovery or external fact change breaks the latch automatically and re-enqueues the run.
- Hard gates (`safety_path_requires_human`, `needs_decision`/`blocked` outcomes, post-merge failures with `sha`, `main_not_checked_out`) and exhausted non-environment retry budgets escalate to H4.

## Checking and advancing

Before advancing a phase, and before reporting "reached phase X", run the check and include its output:

```bash
python3 -B <loome>/core/delivery-workflow/delivery.py gate check --evidence <gate-evidence.json> [--phase <phase>] [--work-item <WI-ref>]
python3 -B <loome>/core/delivery-workflow/delivery.py gate advance <WI-ref> --phase <phase> --evidence <gate-evidence.json> --by <who>
python3 -B <loome>/core/delivery-workflow/delivery.py gate pre-release <WI-ref>
```

`check` writes nothing and prints `PASS …` or `BLOCK …` (what is missing), plus any `WARN pre-release …` lines on `merged`/`released`/`completed`. `pre-release` is read-only and lists all `blocks_release` (hard) and `warns_release` (soft) intake items linked to `<iteration>` with open/closed and confirmation status. `advance` first checks that the file's `requirement_id` is the iteration (its requirement ID, alias or ID), runs the same check, then records `phase`, the work-item `status`, `verifying_stage` and a `phase_history` entry on the iteration. Phases advance one at a time; going back to `implementing` from later needs `--rework-reason` and no evidence. Advance only on `PASS`.

### Pre-release and completion gates (`blocks_release`, `warns_release`, `blocks_completion`)

Private `intake` items can attach to an iteration as hard pre-release blockers (`blocks_release`), soft reminders (`warns_release`), or post-release completion blockers (`blocks_completion`; see [intake.md](intake.md#relationships)):

- **`merged`:** never blocks on pre-release or completion items, but prints `WARN` reminders (stderr, JSON `warnings`, `notes`, and `pre_release` payload) for every open `blocks_release` and `warns_release` item so the agent sees them before merging.
- **`released`:** any open `blocks_release` item blocks the gate (`BLOCK released`, exit 1, with `error.pre_release` details); open `warns_release` and `blocks_completion` items emit `WARN` reminders without blocking (so post-deploy items never deadlock release). Any open item whose mode is unconfirmed (`pre_release_mode_confirmed: false` from `--pre-release-mode auto`) also emits a reminder to confirm hard vs soft mode.
- **`completed`:** any open `blocks_release` or `blocks_completion` item blocks the gate (`BLOCK completed`, exit 1). Open `warns_release` items emit `WARN` reminders without blocking.
- **Open vs closed:** `blocks_release`/`warns_release` are closed when the work item's status is `done`, `released`, `declined`, `duplicate`, `cancelled`, or `archived`. `blocks_completion` is closed only when `done`, `declined`, `duplicate`, `cancelled`, or `archived` (`released` stays open until the post-deploy check finishes). `delivery.py status` also surfaces open pre-release counts and items on each open work item.

### Declarative release checks (`release-checks.json`)

Lightweight checks that do not warrant their own `work_item` live in `release-checks.json` (by default a sibling of `gate-evidence.json`, overridable via `--checks <path>`):

```json
{
  "schema_version": 1,
  "requirement_id": "WI-...",
  "checks": [
    {
      "id": "RC-1",
      "when": "pre_release",
      "mode": "block",
      "verify": "<read-only command, log/SQL query, or verification instruction>",
      "fallback": "<optional rollback / escalation guidance>",
      "title": "<optional short label>"
    }
  ]
}
```

Execution outcomes are stored in `gate-evidence.json` under `evidence.release_checks.<id>` (`status`: `"passed" | "failed" | "escalated"`, `evidence`, `checked_at`, `checked_by`, and `work_item` when escalated):

- `delivery.py gate checks add --evidence <gate-evidence.json> --id RC-1 --when pre_release|post_deploy --mode block|warn --verify "<cmd>" [--fallback "<text>"] [--title "<label>"]`
- `delivery.py gate checks list --evidence <gate-evidence.json>`
- `delivery.py gate checks record --evidence <gate-evidence.json> --id RC-1 --status passed|failed --proof "<proof>" [--by <who>]`
- `delivery.py gate checks escalate --evidence <gate-evidence.json> --id RC-1 --work-item <WI-ref> --reason "<why>" [--by <who>]` — creates a follow-up `work_item` (`derived_from` target; if `mode == "block"`, links `blocks_release` for `when == "pre_release"` or `blocks_completion` for `when == "post_deploy"`) and records `status: "escalated"` + `work_item`.

On `released`, only `when == "pre_release"` checks are enforced (`post_deploy` never blocks `released`). On `completed`, both `pre_release` and `post_deploy` checks are enforced; a `mode == "block"` check passes when `status == "passed"` with non-empty `evidence`, or when `status == "escalated"` and the linked `work_item` is closed. When no `release-checks.json` exists, existing gate flows behave unchanged.

The evidence file `gate-evidence.json` is `{"requirement_id", "scope", "phase", "kind", "branches": [business repo branch names], "evidence": {key: item}}`. **One branch belongs to exactly one evidence file:**

| File | Branches | Kept by |
| --- | --- | --- |
| `<iteration workdir>/<direction or sub-task>/gate-evidence.json` | that direction's or sub-task's own branch | that direction's development agent |
| `<iteration workdir>/gate-evidence.json` | the integration branch | the main agent |

A requirement that isn't split uses one file at the workdir root. Directions advance on their own evidence without blocking each other. The integration branch's evidence covers the whole after merging (full tests, whole-branch review, design comparison after merge); the main agent runs the check before and after merging sub-branches and before test deployment. The check validates content only, not git fingerprints. The commit-gate hook (`core/hooks/`) runs the same check on `git commit` in business repos, for evidence under `<state-root>/requirements/`; a merge commit made by plain `git merge` or `git merge --continue` doesn't pass through it, so the main agent still runs the check by hand before merging.

### Evidence items

Every item has `status: "passed"`, `evidence` (a reviewable path or result summary), `scope_revision`, and `fingerprints` (repo id → full fingerprint from `delivery.py snapshot`). `specs.reports` holds each participating repo's `status` and `fingerprint`; read-only or runtime repos pass the mechanical check with an explicit not-applicable reason. When the run's repos or scope change, old evidence no longer counts; going back to `implementing` needs a rework reason. Never hand-write `passed` instead of running the tool or the review; the test gates refuse it.

### Test runs: the `tests` and `regression_test` gates

A typed `status: "passed"` does not pass these two gates. The item must carry `runs`, a list of `TR-…` aliases, and at least one of them must be a record that `delivery.py test run` made, because the program ran the registered command itself ([tests.md](tests.md), "Recording runs"). The gate reads the record and requires all of:

- the run verifies this requirement or an item under it (its tasks): `test run --for <requirement>`, as the block message prints it;
- `source: "run"` (a `test record` is `source: "recorded"`, and a record added by hand has neither), `expect` not `fail`;
- `outcome: "passed"` with `exit_code` 0;
- at least one executed test (`counts.total` minus `counts.skipped` above 0), and `counts.failed` and `counts.errors` at 0;
- `dirty: false`, a `log`, and no `changed_during_run` (`test run` compares HEAD and the tracked files before and after the command, and records such a run as `error`);
- `commit` equal to the current tip of an evidence-file `branches` entry in the checkout the run recorded (`root`). `branches` is required from `verified` on. When the gate runs in another checkout of the same repository (a clone, worktree or shallow clone: it shares a root commit or holds the run's commit), the branch tip there must match too. A deleted `root` is judged against the current checkout when it has the commit, else it blocks as gone. A run that could be compared with no checkout (the gate ran outside its repository) blocks in every strict check: `gate check`, `gate advance` and `check_gate.py` without `--commit-time`. The checkout compared is `--root <repo>=<checkout>`, else a plain `--root`, else the current directory, the last two only when they are a checkout of that repository; otherwise the run is uncompared and the message prints the `--root <repo>=<checkout>` to add. Naming the stale clone itself as `--root` passes: the caller chooses what the run is compared with (an accepted limit). `check_gate.py` takes the same `--root` (repeatable), and loads the project config from it only when its working directory has none;
- from `merged` on the evidence's `merge.commit` is required (with several repos: `merge.repos.<repo>.commit`, plus `.target` where it differs, for each repo; each run is judged against its own repo's entry) (the commit that landed on the merge target, `merge.target`, else `main` or `master`) and must be in the target's history. The run must be on that commit, on a later commit of the target that contains it, or, for a true merge commit, on its merged-in parent; work committed after the run therefore needs a new run. A feature branch that still exists must be in the target; a branch with commits outside the target blocks, and the message says to look at them (`git log <target>..<branch>`), to merge the work if it has not landed, or, if it landed by squash or rebase, to rename the leftover branch (`git branch -m <branch> merged/<branch>`, recoverable; never a forced delete). A follow-up commit after the merge needs the evidence phase set back to `implementing`, a commit and a new run. Fast-forward: the run on the feature tip is `merge.commit`. Squash or rebase: rerun in a checkout of the target at the landed commit, with the command the message prints. Every run also needs a `requirement_id` in the evidence;

The match is strict: any later commit, including one that changes only documents, makes the run stale and the tests are run again, and a run on uncommitted changes never counts. `check_gate.py` (what the commit hook runs) is strict too; only the hook passes `--commit-time`, which accepts a valid run on any earlier commit in the branch's history, so a fix commit after a run is not blocked while the run stays in the history. A run from outside it still blocks (after an amend or rebase: set the evidence phase back to `implementing`, commit, rerun the tests). Merge and push checks do not read this evidence through the gate. The block message names the exact `delivery.py test run …` command. `regression_test` (bugs) follows the same rule, and may cite the same run when it covers the regression test.

**Exception, visible and named.** When the repo has no registered test command (`delivery.tests` has no entry for it), or its tests can only run elsewhere (for example remote CI), the item carries `exception`: `{"kind": "no_registered_command" | "remote_only", "reason", "approved_by", "approved_at"}`. `approved_by` is the person who agreed, taken from the user's own words and never filled in by the agent for itself. `no_registered_command` also needs the item's `repo`, and is accepted only when a project config file was loaded and `delivery.tests` is absent or an object without that repo. No config file here (run the gate in the project, or pass `--config`), a `tests` that is not an object, an entry that cannot run, or a registered command all block. `remote_only` still needs a recorded run in `runs` (`delivery.py test record --env <where> --commit <HEAD> …`) that passed with executed tests, no failures and the current commit. A pass with an exception prints it (`PASS … [tests exception …]`), so a reviewer sees it in the gate output.

**Repositories and branches.** Evidence names its repositories as the keys of `fingerprints` (any item) and `specs.reports`, or by `tests.repo`. A named repo must equal the run's `repo` (the `--repo` of `test run`), also with one repo. Every listed branch needs its own valid run or exception; with two or more repos each repo also needs its own run, or its own exception in a list, each entry with `repo` (and `branches` to cover branches without a run). A `specs.reports` entry with a non-empty `not_applicable` reason skips that repo, and the PASS line shows the skip. The same branch name in two repos cannot be told apart, because evidence has no repo ids for branches. A run of another repo does not count, and the block message names the repo and where the evidence named it. Evidence with one or no such repo needs no new field.

**Limit.** Also accepted: naming an older tested commit as `merge.commit` on purpose. This stops a typed claim, not a forgery: an agent running as the same OS user can write a record into the store, or edit the evidence file, without running anything. The gate raises the cost of a careless or optimistic claim and makes it checkable; the reviewer's check of the run (`TD-8`, `test status`) stays. No signature or tamper-proofing is claimed.

**Existing evidence.** Evidence files written before this rule keep their `tests` item without `runs`. Phases that do not need `tests` (`prototype` to `implementing`) check as before. From `verified` on, such a file now blocks at `gate check`, `gate advance` and the commit-gate hook until the item lists a valid run or an exception. Phases already advanced stay recorded.

UI evidence fields (checked):
- `ui_basis.pages`: page → design node / UI chapter node. When it has pages, each names a design or PRD node, `task_cards` are required (see [frontend-task-card.md](frontend-task-card.md)), and `render`, `design_check`, `proposals` can't use `no_ui_reason`.
- `render.case_count > 0` (render assertions or smoke cases, with screenshot paths).
- `design_check.complete = true` and `unresolved_omissions = 0` (each page's differences classified from the render screenshots; an incomplete comparison doesn't pass).
- `proposals.path`: the improvement-proposal table in the design's UI chapter, including "found during development" rows. The file must exist; a relative path resolves against the evidence file's folder.
- With no UI change **and** no input issue, bug report, or requirement raised on or specifying a UI/user-visible surface, all four give `no_ui_reason`, still with `status: "passed"`. When an input issue, bug report, or requirement was raised on or specifies a UI/user-visible surface but has no frontend or design changes (e.g., backend-only, config-only, or DB/data-migration fix), `render` cannot use `no_ui_reason` — it must record real-UI verification proof (`case_count > 0` with screenshot/proof per `DP-11` / `UV-1`, D-42c54d5c); `ui_basis`, `design_check`, and `proposals` may still use `no_ui_reason` when no frontend pages or designs changed (forbidding `render.no_ui_reason` when `ui_basis` has no pages is enforced by review/process rather than mechanically by `gates.py`).

UI evidence is bound to fingerprints like tests: after new commits past `verified`, rerun `render` and update `design_check` before test deployment. See [tech-design-doc.md](tech-design-doc.md).

`fix_decision` (bugs) needs `choice` and either `candidates` (two or more, each `{"name", "result"}` with what the benchmark found) or `skip_reason`.

The tool can't verify that a person really confirmed, or that a deployment really served the version. Take that evidence from the user's own messages and real tool results; never sign off human acceptance yourself.

When the project only asks for local development or configuration, finish at the agreed milestone and report that phase; don't invent deployment or platform evidence to reach `completed`. The lifecycle table authorizes no merge or release that wasn't asked for.
