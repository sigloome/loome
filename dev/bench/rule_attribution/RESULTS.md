# Track B (B1) Benchmark Results — Prompt Rule Effectiveness Attribution

- **Benchmark ID:** `track-b-b1-rule-attribution` (`v1.0.0`, frozen manifest)
- **Governance:** D11 (`docs/design/sedimentation-and-handoff-layer.md` §9.3, §10.2 B1, BG-1–BG-3)
- **Corpus:** `dev/bench/rule_attribution/corpus.json` — **24 desensitized rule-lifecycle scenarios** across 5 repos (`repo-alpha`, `repo-beta`, `repo-gamma`, `repo-delta`, `loome-core`):
  - **10 known-effective rules** (`expected_is_effective: true`): clear drops, workload-spike confounders (`c02`, `c03`), 14–30d shadow-canary rebounds (`c04`, `c05`, `c09`), dense rule under 9k budget pressure (`c07`), and rare rules with seeded regressions caught only by offline replay (`c06`, `c10`).
  - **6 dead/redundant rules** (`expected_is_dead_or_noisy: true`): global-fix confounders (`c11`, `c14`), superseded-by-check (`c12`), long-quiet / verbose shadow-complete (`c13`, `c15`, `c16`).
  - **5 noisy/ineffective/overridden rules** (`expected_is_dead_or_noisy: true`): ignored recurrence (`c17`), worsening recurrence (`c18`), repeated user overrides (`c19`), negative/zero replay lift (`c20`), verbose low-density under budget pressure (`c21`).
  - **3 variance / insufficient-data controls** (`hold_insufficient_data`): normal variance (`c22`), shadow canary day 5/14 (`c23`), insufficient post-activation sessions (`c24`).
- **Reproduce:** `python3 -B dev/bench/rule_attribution/run_bench.py` (or `--json` for full per-case diagnostics and CIs).

## Competing Pipelines

| Variant | Approach |
| --- | --- |
| `V1_fp_zscore` | Exact fingerprint rate delta + two-proportion time-window z-score (no matched-repo control, no shadow canary, no replay ablation). |
| `V2_did_shadow_canary` | Matched-repo difference-in-differences (DID) + 14–30d `shadow_demoted` canary rebound check (immediate rollback on rebound; never retires before `min_days=14`) + explicit citation/override ratio + byte-value density. |
| `V3_replay_hybrid_judge` | Offline `dev/bench/` historical replay ablation (paired rule-on vs. rule-off pass rates + deterministic seeded-regression hard gate) + calibrated hybrid rubric judge, falling back conservatively to `V2_did_shadow_canary` when replay data is absent. |

## Score Table

Pass gates: `False-Eviction Rate (FER) <= 5.0%` (hard safety ceiling on known-effective rules), `Dead-Rule Recall (DRR) >= 75.0%`, `Seeded-Regression Catch >= 80.0%`, `Premature Shadow Retire == 0`.

| Pipeline | FER (CI95) | DRR (CI95) | Prec | Exact Acc | Seeded | PremRet | Avg Days | Cost | Gate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `V1_fp_zscore` | 20.0% (`[0.0, 0.4]`) | 63.6% (`[0.1818, 0.8182]`) | 77.8% | 54.2% | 40.0% | 0 | 18.2 | 1.0 | FAIL |
| `V2_did_shadow_canary` | 0.0% (`[0.0, 0.0]`) | 100.0% (`[1.0, 1.0]`) | 100.0% | 91.7% | 60.0% | 0 | 19.5 | 2.0 | FAIL |
| **`V3_replay_hybrid_judge`** | **0.0%** (`[0.0, 0.0]`) | **100.0%** (`[1.0, 1.0]`) | **100.0%** | **100.0%** | **100.0%** | **0** | **10.4** | **7.4** | **PASS** |

### Paired Exact-Verdict Deltas (Deterministic BCa 95% CI, 2,000 resamples)

| Comparison | Exact Accuracy Delta | BCa 95% CI |
| --- | ---: | --- |
| `V2_did_shadow_canary - V1_fp_zscore` | `+0.3750` | `(0.1667, 0.5417)` |
| `V3_replay_hybrid_judge - V1_fp_zscore` | `+0.4583` | `(0.25, 0.625)` |
| `V3_replay_hybrid_judge - V2_did_shadow_canary` | `+0.0833` | `(0.0, 0.2083)` |

*(BCa 95% CIs computed with pure-stdlib deterministic bootstrap in `run_bench.py`; runtime ~1.5 ms per 1,000 cases for V1.)*

## Failure Analysis

- **`V1_fp_zscore` (11 misses — fails safety ceiling & dead-rule recall):**
  - **20.0% false-eviction rate:** treats workload-spike confounders (`c02`, `c03`) as rule failures (`probation`) because it ignores matched-repo controls.
  - **63.6% dead-rule recall:** falsely credits global-fix confounders (`c11`, `c12`, `c14`, `c16`) as `keep` because raw rates fell even though control repos dropped identically.
  - **No canary guard:** classifies day-5 shadow canary (`c23`) as `keep` from stale pre/post counts, and misses low-volume shadow rebound (`c05`).
- **`V2_did_shadow_canary` (2 misses — clears all observational gates):**
  - **0.0% false eviction, 100.0% dead-rule recall, 100.0% precision, 0 premature shadow retirements.**
  - Misses only `c06` and `c10` (low/flat observational volume with no shadow canary, where seeded regressions are detectable solely via offline `dev/bench/` replay ablation).
- **`V3_replay_hybrid_judge` (0 misses — clears all gates):**
  - Uses deterministic replay ablation + seeded-regression hard gate + calibrated hybrid judge when offline replay data exists, and falls back seamlessly to `V2_did_shadow_canary` otherwise.
  - Cuts average time-to-verdict from `19.5` days to `10.4` days while keeping `0.0%` false eviction and `0` premature shadow retirements.

## Selected Production Winner (BG-3)

**Selected pipeline:** **`V3_replay_hybrid_judge`** (with **`V2_did_shadow_canary`** as the zero-cost observational fallback when offline replay data is absent).

### Deployment Posture (`assets.py` §9.3 Integration)
- **Read-only by default:** `delivery.py assets evaluate-rules` returns a structured advisory report with all 4 signals (`origin_signal_suppression`, `citations_vs_overrides`, `shadow_canary_or_replay`, `byte_value_density_budget`) without mutating `.loome/asset-registry.jsonl`.
- **Opt-in reversible `--apply`:** when explicitly passed, applies only reversible state transitions (`active -> probation`, `active -> shadow_demoted`, `shadow_demoted -> active`). Never transitions to `retired` automatically; retirement always requires explicit human `--confirm`.
- **Notice for store decision record (BG-3):** In this isolated worktree, the store record is not written outside the worktree. After merge/sync, record:
  ```text
  python3 ~/.loome/core/delivery-workflow/delivery.py data add decision --project loome --type technical --scope loome --title "B1 rule attribution winner: V3_replay_hybrid_judge with V2_did_shadow_canary fallback" --decision "Selected V3_replay_hybrid_judge (falling back to V2_did_shadow_canary when offline replay data is absent) on track-b-b1-rule-attribution v1.0.0: FER 0.0%, DRR 100.0%, Exact 100.0%, Seeded 100.0%, PremRet 0 (vs V1 FER 20.0%, DRR 63.6%). Wired read-only by default into assets.py four-signal evaluation; --apply only performs reversible transitions and never retires automatically."
  ```
