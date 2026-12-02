# Track B (B5) Benchmark Results — Pre-Push & Manual `decisions squash`

- **Benchmark ID:** `track-b-b5-decisions-squash` (`v1.0.0`)
- **Governance:** D11 (`docs/decisions/benchmark-and-eval.md`, `docs/design/sedimentation-and-handoff-layer.md` §8.5 & §10.2 B5)
- **Corpus:** `dev/bench/decisions_squash/corpus.json` — **7 realistic decision-graph scenarios**:
  1. `s1_intra_branch_flip_chain`: unpushed `D1 -> D2 (revises) -> D3 (supersedes)` chain.
  2. `s2_intra_branch_conflicts_with`: unpushed `conflicts_with` resolved by terminal decision + external task links (`T-101`).
  3. `s3_online_and_pushed_immutable`: `online` + already-pushed `dev` boundary guarded against unpushed local chain revisions.
  4. `s4_active_check_referenced`: active `check` (`CK-01`) locking referenced decision and its ancestor vs retired `check` (`CK-02`) allowing fold.
  5. `s5_multi_option_candidates_dedup`: 4-revision chain with overlapping `candidates`, bilingual verbatim `user_words` (`DC-6`), and `human:*` `decided_by` precedence.
  6. `s6_cross_stage_promotes_boundary`: `prototype` -> `dev` `promotes` boundary preventing cross-stage folding.
  7. `s7_manual_iteration_archive_12`: large-scale manual iteration squash (11 eligible historical `dev` decisions + 1 `online` + 1 active-check-locked decision).
- **Reproduce:** `python3 -B dev/bench/decisions_squash/run_bench.py` (or `--json` for per-scenario diagnostics).

## Competing Algorithms

| Variant | Approach |
| --- | --- |
| `V1_latest_wins` | Greedy latest-wins collapse: keeps only the terminal decision, drops intermediate `candidates`/`user_words`/`constraints`, skips incoming link rewiring, and checks only `stage == "online"` for immutability. |
| `V2_madr_lineage_fold` | MADR-preserving lineage fold: strictly guards immutable boundaries (`online`, `pushed=True`, active `check` refs, cross-branch/cross-stage, and ancestors referenced by immutable nodes); folds unpushed intra-branch chains into 1 conflict-free decision; deduplicates/merges `candidates`; preserves verbatim `user_words` (`DC-6`) and `human:*` attribution; rewrites external links safely; and performs non-destructive `manual_archive` (`squashed_from` + `supersedes`/`superseded_by`). |
| `V3_conservative_append_only` | Non-destructive append-only supersede in both `pre_push` and `manual_archive` modes: respects all immutability boundaries and preserves options/quotes/links, but never folds unpushed branch churn in place. |

## Score Table

Pass gates: `Active Noise Reduction >= 50.0%`, `Pre-Push Branch Reduction >= 50.0%`, `Option Fidelity >= 95.0%`, `Verbatim Quotes == 100.0%`, `Constraints >= 95.0%`, `Broken Links == 0`, `Immutable Violations == 0`, `Duplicate Candidates == 0`, `Remaining Intra-Branch Conflicts == 0`.

| Algorithm | Active Noise Red. | Pre-Push Branch Red. | Option Fidelity | Verbatim Quotes (`DC-6`) | Constraints | Broken Links | Imm. Violations | Conflicts Left | ms / 1k | Gate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `V1_latest_wins` | 63.6% | 63.2% | 28.6% (12/42) | 35.3% (6/17) | 69.0% (20/29) | 14 | 15 | 0 | ~160 | FAIL |
| **`V2_madr_lineage_fold`** | **63.6%** | **63.2%** | **100.0% (42/42)** | **100.0% (17/17)** | **100.0% (29/29)** | **0** | **0** | **0** | **~118** | **PASS** |
| `V3_conservative_append_only` | 63.6% | -36.8% | 100.0% (42/42) | 100.0% (17/17) | 100.0% (29/29) | 0 | 0 | 1 | ~135 | FAIL |

*(Total decision surface reduction across all 30 squashable input records -> 8 active surviving records is **73.3%** for `V2_madr_lineage_fold`.)*

## Failure Analysis

- **`V1_latest_wins` (FAIL — severe safety & fidelity loss):**
  - **14 broken links:** leaves dangling `implements` links from `task-s2-101`, dangling `revises`/`supersedes` pointers on terminal nodes, dangling `derived_from` on active checks (`ck-s4-01`, `ck-s7-10`), and missing `squashed_from` archive lineage.
  - **15 immutable-boundary violations:** deletes pushed `dec-s3-pushed`, active-check-locked `dec-s4-2`/`dec-s4-1` and `dec-s7-locked`, cross-stage `dec-s6-proto`, and 10 historical records in `manual_archive` mode.
  - **Severe context loss:** only 28.6% Option-Preservation Fidelity (12/42), 35.3% verbatim `user_words` survival (6/17), and downgrades `human:alice` to `agent:implementer` in `s5`.
- **`V3_conservative_append_only` (FAIL — fails pre-push branch hygiene):**
  - Achieves 0 broken links, 0 immutable violations, and 100% option/quote/constraint fidelity.
  - However, because it never collapses unpushed draft churn in place, it **increases** unpushed branch record count from 19 to 26 (**-36.8% Pre-Push Branch Reduction**) and leaves `1` unresolved intra-branch `conflicts_with` edge in the branch graph (`s2`).
- **`V2_madr_lineage_fold` (PASS — clears all gates):**
  - **63.6% Active Noise Reduction** (and **63.2% Pre-Push Branch Reduction**, **73.3% total squashable-surface reduction**).
  - **100.0% Option-Preservation Fidelity** (42/42 unique options, **0 duplicate candidate entries**), **100.0% verbatim `user_words` fidelity** (17/17, zero `DC-6` mutation), **100.0% active constraint preservation** (29/29), and preserved `human:*` `decided_by` governance.
  - **0 Broken Links**, **0 Immutable-Boundary Violations**, **0 remaining intra-branch conflicts**, and clean non-destructive `manual_archive` (`squashed_from` + `supersedes`).

## Winner

**Selected algorithm:** **`V2_madr_lineage_fold`** (MADR-preserving lineage fold for pre-push branch squash + non-destructive `squashed_from`/`supersedes` consolidation for manual archive squash).

### Next Step for P2 Semantic Consolidation
- `V2_madr_lineage_fold` establishes the deterministic structural backbone (Track A6 + extractive B5 baseline with 0% quote mutation and 0 safety violations). Any optional LLM prose synthesis added in P2 must beat or match `V2_madr_lineage_fold` on this manifest while strictly maintaining `0` broken links, `0` immutable violations, and `100.0%` verbatim `user_words` preservation (`DC-6`).
