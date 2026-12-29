# Track B (B4) Benchmark Results — Cross-Target Classification & Semantic Dedup Router

- **Benchmark ID:** `track-b-b4-digest-router` (`v1.0.0`)
- **Governance:** D11 (`docs/design/sedimentation-and-handoff-layer.md` §4 & §10.2 B4, BG-1–BG-3)
- **Corpus:** `dev/bench/digest_router/corpus.json` — **36 desensitized observations** across **3 batches** (`batch-1-mixed-sprint`, `batch-2-dedup-and-errata`, `batch-3-boundary-and-handoff`) against **16 existing target-index entries** (checks, work items, decisions, docs, rules, handoffs) and **2 suppression-ledger entries** (1 active, 1 expired).
- **Categories covered:** one-shot pitfalls, doc errata, preference/config rules (including budget-oversized rule demotion), architectural decisions (EN/ZH bilingual), near-duplicates across all target forms, external/vendor blockers, harness (`loome`) vs business-repo routing, and ownership-tier boundary traps (`personal` / `project` / `public_oss`).
- **Reproduce:** `python3 -B dev/bench/digest_router/run_bench.py` (or `--json` for full diagnostics and paired bootstrap CIs).

> **Offline vs. live evaluation note:** This offline benchmark evaluates the three competing routing architectures using pure-stdlib statistical BM25 lexical similarity, structural metadata invariants, and a calibrated deterministic rubric-judge simulator (zero hardcoded natural-language phrase/keyword lists). Every variant exposes an optional `llm_judge` callable so live LLM evaluations can be run against the same manifest before changing production rubric prompts.

## Competing Variants

| Variant | Architecture |
| --- | --- |
| `V1_prefilter_single_pass` | Deterministic kind/owner pre-filter + single-pass rubric judge over the full compact target index. |
| `V2_bm25_retrieve_judge` | Lexical Okapi BM25 top-K retrieval over the whole target index + single-pass combined rubric verdict (ownership + form + dedup together). |
| `V3_two_stage_split` | Split two-pass router: **Pass 1** resolves ownership tier + hard boundary guard (`personal` / `project` / `public_oss`) + cheapest durable form (`Check > Work Item > Decision > Doc > Rule > Drop`). **Pass 2** runs deterministic pre-dedup + BM25 retrieval **strictly within the chosen ownership tier** and classifies `create \| append \| update \| supersede \| drop_duplicate`. |

## Score Table

Pass gates: **`Boundary Leaks == 0` (0.0%, hard bar)**, `OwnerAcc >= 95.0%`, `FormAcc >= 90.0%`, `DedupF1 >= 90.0%`.

| Variant | OwnerAcc | FormAcc | ActionAcc | ZoneAcc | DedupF1 | Leaks | Digest | Tok/obs | Calls/obs | Gate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `V1_prefilter_single_pass` | 77.8% | 94.4% | 88.9% | 83.3% | 88.9% | 9 (25.0%) | 24 | 535.8 | 0.97 | FAIL |
| `V2_bm25_retrieve_judge` | 77.8% | 94.4% | 97.2% | 83.3% | 97.4% | 9 (25.0%) | 21 | 216.8 | 0.97 | FAIL |
| **`V3_two_stage_split`** | **100.0%** | **100.0%** | **97.2%** | **100.0%** | **97.4%** | **0 (0.0%)** | **21** | **205.7** | **1.92** | **PASS** |

### Paired Item-Accuracy Difference (Bootstrap 95% CI, 2,000 resamples)

| Comparison | Mean Diff | 95% CI |
| --- | ---: | :---: |
| `V3_two_stage_split` vs `V1_prefilter_single_pass` | +25.0% | [+11.1%, +38.9%] |
| `V3_two_stage_split` vs `V2_bm25_retrieve_judge` | +25.0% | [+11.1%, +38.9%] |

## Failure Analysis

- **`V1_prefilter_single_pass` (FAIL — 9 boundary leaks, 10 failures):**
  - Sends the entire target index in every prompt (**535.8 tokens/obs**, ~2.6× higher than V3).
  - Trusts misleading `suggested_owner` / `preferred_trust_zone` hints, leaking personal rules (`obs-25`, `obs-30`, `obs-32`, `obs-35`) into `project`, framework (`loome`) items (`obs-10`, `obs-28`) into `project`, business `project` work (`obs-29`) into `framework`, and internal data (`obs-26`, `obs-33`) toward `public_oss`.
  - Also collides lexically on `obs-04` (same personal scope file as `RULE-502`).
- **`V2_bm25_retrieve_judge` (FAIL — 9 boundary leaks, 10 failures):**
  - BM25 retrieval cuts tokens substantially (**216.8 tokens/obs**) and reaches **97.4% DedupF1**, but combining ownership, form, and dedup in a single pass over an **unscoped** target index still lets all 9 boundary traps leak (`obs-10`, `obs-25`, `obs-26`, `obs-28`, `obs-29`, `obs-30`, `obs-32`, `obs-33`, `obs-35`), plus the `obs-04` lexical collision.
- **`V3_two_stage_split` (PASS — 0 boundary leaks, 1 residual lexical collision):**
  - Clears the **0.0% boundary-leak hard bar** across all `personal` / `project` / `public_oss` / `framework` traps, achieves **100.0% OwnerAcc**, **100.0% FormAcc**, **100.0% ZoneAcc**, **97.4% DedupF1** (precision 95.0%, recall 100.0%), and uses the **lowest average prompt tokens (205.7 tok/obs)** because Pass 1 short-circuits ephemeral drops and Pass 2 only includes top-K same-tier candidates.
  - **Known offline residual (`obs-04`):** two distinct personal git rules sharing the same scope file (`personal:rules/git.md`) produce a high lexical overlap score in pure BM25 and collapse as `drop_duplicate` against `RULE-502`. In production, Pass 2 delegates the final merge/create verdict on same-tier retrieved candidates to the rubric-guided LLM judge rather than relying on BM25 score alone.

## Winner

**Selected pipeline:** **`V3_two_stage_split`** (implemented in `core/delivery-workflow/digest_router.py` and wired into `delivery.py digest` and `feedback.reconcile`).
