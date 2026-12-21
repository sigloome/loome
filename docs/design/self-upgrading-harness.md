# Self-Upgrading Harness Foundation

> **Date:** 2026-12-18  
> **Status:** Decided (2026-12-18, `IT-49cd6c20`); foundation implemented in `core/delivery-workflow/evolve.py` and `core/delivery-workflow/self_apply.py`.

## 1. Overview & Goals

`loome` should proactively discover improvements to itself from real execution evidence, validate every candidate empirically against unit/integration tests and behavioral benchmarks, and surface concise, low-friction review cards for human decisions—while guaranteeing that self-proposed changes can never weaken safety guards, permission boundaries, or benchmark graders.

Four core patterns are combined:

1. **Meta-Harness Filesystem Proposer:** An offline/sleep-time proposer inspects a read-only evidence directory built from raw execution artifacts (`runs.db`, `denial-summary.json`, check probation/health stats, `loome-bench` run metrics, and prior `results.tsv` trial history) rather than lossy scalar summaries.
2. **Sleep-Time "Dreaming" Consolidation:** Add passes are paired with pruning/simplification passes to counter rule/check bloat and stay within `loome`'s 9,000-character context budget.
3. **Karpathy-Loop + GEPA Pareto Ratchet:** Every candidate is validated in an isolated worktree against `dev/check.sh`, independent cross-host review (`apply_review.py`), and `loome-bench` (`screen` for search, immutable `heldout` for promotion) using `is_pareto_improvement()`. Regressions are discarded and logged to `results.tsv`.
4. **Risk-Tiered Autonomy & 5-Minute Morning Brief:** Proposals are classified into four risk tiers, capped at 5 ranked cards in `brief.json`, and linked to HITL items for 1-click approve, reject (with 30-day fingerprint suppression), or rollback.

---

## 2. Architecture

```mermaid
flowchart TB
    subgraph Evidence["1. Read-Only Evidence Bundle (evolve collect)"]
        E1["runs.db (manual / failed runs)"]
        E2["denial-summary.json"]
        E3["Check probation & AssetHealth"]
        E4["loome-bench metrics & results.tsv"]
    end

    subgraph Proposer["2. Sleep-Time Proposer & Dreamer (evolve propose)"]
        P1["Failure Miner"]
        P2["Friction & Interruption Miner"]
        P3["Dreaming / Simplifier"]
        P4["Capability Scout"]
    end

    subgraph Ratchet["3. Verification & Safety Gate (self_apply.py)"]
        V1["SAFETY_PATHS + Grader Diff Scan"]
        V2["dev/check.sh --changed"]
        V3["loome-bench Pareto Gate"]
        V4["Independent Review (apply_review.py)"]
        V1 --> V2 --> V3 --> V4
    end

    subgraph Governor["4. Risk-Tiered Governor & Brief (evolve brief / approve / reject / rollback)"]
        T0["tier0_discard: fail check/bench/Pareto"]
        T1["tier1_auto: non-safety Pareto win + rollback ref"]
        T2["tier2_review: brief 1-card HITL approval"]
        T3["tier3_safety: hard human gate (SAFETY_PATHS / graders)"]
    end

    E1 & E2 & E3 & E4 --> P1 & P2 & P3 & P4
    P1 & P2 & P3 & P4 --> V1
    V4 --> T0 & T1 & T2 & T3
```

---

## 3. Risk Tiers & Safety Gate (`self_apply.py`)

`self_apply.apply()` and `delivery.py self-apply <branch>` accept `--origin {accepted,self-proposed}` (default `accepted`, preserving D-17137585 for human-accepted branches):

| Tier | Trigger | Behavior |
| --- | --- | --- |
| `tier0_discard` | Fails `dev/check.sh`, review, or Pareto check | Discarded; recorded in `results.tsv` |
| `tier1_auto` | Non-safety bugfix/perf/test, `is_pareto_improvement() == True`, clean review | Eligible for auto-apply with `refs/loome/rollback/<timestamp>-<shortsha>` |
| `tier2_review` | New skill/rule/workflow, consolidation, policy/UX shift | Staged; opens `acceptance_release` HITL item for brief approval |
| `tier3_safety` | Touches any `SAFETY_PATHS` or benchmark grader paths (`dev/bench/graders/*`, `dev/bench/runner/*`) | **Hard Human Gate:** `self_apply(..., origin="self-proposed")` refuses with `safety_path_requires_human` |

### Rollback Mechanism

Before fast-forwarding `main`, `self_apply.apply()` creates a local ref `refs/loome/rollback/<timestamp>-<shortsha>` pointing to the previous `main` commit and records `rollback_ref` in the result (both on success and on post-merge failures such as `install_failed` or `doctor_failed`).

`self_apply.rollback(repo, ref)` provides deterministic recovery:
- If `main` has not been pushed to `origin/main`, it resets `main` to the rollback target and re-runs `install --user` + `doctor`.
- If `main` has already been pushed, it never force-pushes; instead it creates a clean `git revert` commit (and optionally pushes when authorized).

---

## 4. Evidence Bundle & Proposer Lenses (`evolve.py`)

`delivery.py evolve collect` writes a read-only (`0444`) evidence bundle under `<state-root>/evolve/evidence/<timestamp>/`:
- `runs_summary.json`: recent `manual`, `failed`, and `stopped` runs from `runs.db` (read-only).
- `denials_summary.json`: grouped entries from `autopilot/denial-summary.json`.
- `checks_health.json`: check probation and health telemetry.
- `bench_summary.json`: aggregated metrics from `<state-root>/bench/runs/*/run.json`.
- `results_history.tsv`: prior trial outcomes from `<state-root>/evolve/results.tsv`.
- `candidates.json`: deterministic candidates extracted across the four lenses (`failure_miner`, `friction_miner`, `dreaming_simplifier`, `capability_scout`) with stable fingerprints.

All collected artifacts are redacted and scanned via `signals.find_sensitive_data()` so secrets, tokens, emails, phone numbers, and home paths never enter the bundle.

---

## 5. Verification Scorecard & Pareto Gate

Each trial records a verification scorecard:
- `check_pass` (`bool`): `dev/check.sh` passed.
- `bench_screen_delta` (`float`): pass-rate delta on `loome-bench` `screen` split.
- `bench_heldout_delta` (`float`): pass-rate delta on `loome-bench` `heldout` split.
- `interruptions_delta` (`float`): change in interruptions per task (negative is better).
- `context_budget_delta` (`int`): change in context characters (negative is better).
- `review_clean` (`bool`): independent review gate passed.

`is_pareto_improvement(scorecard)` returns `True` iff `check_pass` is `True`, `review_clean` is not `False`, no objective regresses (`bench_screen_delta >= 0`, `bench_heldout_delta >= 0`, `interruptions_delta <= 0`, `context_budget_delta <= 0`), and at least one objective strictly improves.

---

## 6. Morning Brief, Suppression & CLI

State lives under `<state-root>/evolve/` (`0700` dir, `0600` files, symlinks refused):
- `results.tsv`: append-only trial ledger.
- `proposals.json`: structured proposal state.
- `brief.json`: capped at 5 ranked items, filtering fingerprints suppressed in `suppressed.json`.
- `suppressed.json`: rejected fingerprints suppressed for N days (default 30).

CLI subcommands under `delivery.py evolve`:
- `collect` / `propose`: build read-only evidence bundle and candidate brief.
- `record`: record a proposal/trial, compute Pareto status, escalate `SAFETY_PATHS` to `tier3_safety`, open linked HITL item if pending review, update `results.tsv` and `brief.json`.
- `brief`: return the capped (max 5) Morning Review Brief JSON.
- `approve <id> --by <who>`: approve proposal and close linked HITL item.
- `reject <id> --by <who> [--suppress-days 30]`: reject proposal, suppress fingerprint, and close linked HITL item.
- `rollback <ref> --by <who>`: execute safe rollback and update proposal state.
- `status`: compact summary (`open_by_tier`, `open_total`, `acceptance_rate`, `counts`, `last_run`, `suppressed_count`) for the unified dashboard.
