# Track B (B3) Benchmark Results — Multi-Host Shell Read-Command Extraction

- **Benchmark ID:** `track-b-b3-doc-read-telemetry` (`v1.0.0`)
- **Governance:** D11 (`docs/decisions/benchmark-and-eval.md`, `docs/design/sedimentation-and-handoff-layer.md` §9.1 & §10.2 B3)
- **Corpus:** `dev/bench/doc_read_telemetry/corpus.json` — **75 labeled events** across 4 hosts (`codex`: 40, `claude-code`: 18, `antigravity`: 12, `bot`: 5) against **11 registered managed docs** (including dotfiles `.loome/config/rules.md` and paths with spaces).
- **Reproduce:** `python3 -B dev/bench/doc_read_telemetry/run_bench.py` (or `--json` for full diagnostics).

## Competing Pipelines

| Variant | Approach |
| --- | --- |
| `V1_regex` | Fast regex scanning path-like tokens after read-command keywords (`cat`, `head`, `tail`, `sed`, `nl`, `rg`, `grep`, `awk`, `wc`) + direct tool adapter. |
| `V2_shell_ast` | POSIX shell tokenizer (`shlex`) + command-segment AST parser splitting `&&`/`||`/`;`/`|`, tracking `cd` cwd transitions, separating `<` vs `>`/`>>` redirections, excluding in-place write flags (`sed -i`, `--in-place`), skipping search/sed/awk patterns and option values, handling `git -C ... show`, subshells (`sh -c`), and inline read scripts (`python3 -c`), matched strictly against managed doc roots. |
| `V3_hybrid_allowlist` | Managed-doc allowlist substring match (with current-cwd suffix fallback) filtered by a coarse command-level non-write regex. |

## Score Table

Pass gates: `F1 >= 95.0%`, `Codex F1 >= 95.0%`, `FPR (Negatives) == 0.0%`, `Write-Confusion == 0.0%`, `Hook+Transcript Dedup Error == 0.0%`.

| Pipeline | Precision | Recall | F1 | FPR (Neg) | Write-Conf | Dedup Err | ms / 1k ev | Codex F1 | Gate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `V1_regex` | 82.0% | 65.3% | 72.7% | 21.9% | 27.3% | 0.0% | ~3.3 | 65.1% | FAIL |
| **`V2_shell_ast`** | **100.0%** | **100.0%** | **100.0%** | **0.0%** | **0.0%** | **0.0%** | **~25.5** | **100.0%** | **PASS** |
| `V3_hybrid_allowlist` | 92.3% | 73.5% | 81.8% | 9.4% | 0.0% | 0.0% | ~3.4 | 78.3% | FAIL |

### Per-Host Breakdown (F1)

| Pipeline | `codex` (40 ev) | `claude-code` (18 ev) | `antigravity` (12 ev) | `bot` (5 ev) |
| --- | ---: | ---: | ---: | ---: |
| `V1_regex` | 65.1% | 76.2% | 85.7% | 80.0% |
| **`V2_shell_ast`** | **100.0%** | **100.0%** | **100.0%** | **100.0%** |
| `V3_hybrid_allowlist` | 78.3% | 90.9% | 92.3% | 57.1% |

## Failure Analysis

- **`V1_regex` (21 failed events):**
  - **Write-vs-read confusion (27.3% on write traps):** misclassifies `sed -i` / `sed -i ''` / `sed -i.bak` / `sed --in-place` (`e11`, `e27`, `e50`, `e66`) and output redirect targets (`cat /tmp/template.md > project/deployment.md`, `cat <<'EOF' > docs/architecture.md`) as reads.
  - **Shell syntax blind spots:** drops reads after `cd <dir> && ...` (`e09`, `e37`, `e38`, `e43`, `e65`), splits quoted/escaped paths with spaces (`e13`, `e23`, `e38`, `e39`, `e40`, `e72`), splits on `|` inside `grep -E 'staging|prod'` (`e36`), and treats `rg` search pattern `"project/local-dev/foo.md"` as a file path (`e15`).
- **`V3_hybrid_allowlist` (15 failed events):**
  - Eliminates pure write-trap confusion (`0.0%`), and runs fastest (~3.4 ms / 1k events), but fails on **mixed read+write chains** (`cat doc.md > /tmp/out`, `cat doc.md 2>/dev/null`, `cat doc1.md && echo x > doc2.md` — coarse write filter discards the entire command), **relative `cd` / `../` traversals** (`e09`, `e37`, `e38`, `e43`, `e65`, `e69`), and **metadata/pattern false positives** (`ls -la`, `git status --`, `rg "doc.md" src/` — 9.4% FPR on negative events).
- **`V2_shell_ast` (0 failed events):**
  - Clears every pass gate across all 4 hosts, including 100.0% Codex F1, 0.0% FPR on writes and non-managed code files, and 0.0% Hook+Transcript dedup error via `sha1(host, session_id, call_id, canonical_path)`.
  - Latency (~25.5 ms / 1,000 events, ~39,000 events/sec in pure stdlib Python) is negligible for offline incremental transcript scanning and real-time `PostToolUse` hooks.

## Winner

**Selected pipeline:** **`V2_shell_ast`** (POSIX `shlex` tokenizer + command-segment AST parser).

### Known Scope Boundaries for Production Rollout
- Dynamic shell variable expansion (e.g., `f=docs/a.md; cat "$f"`) and opaque multi-line scripts are intentionally not evaluated; per RFC §9.1 & §13, host-independent Git anchor drift remains the backstop whenever shell wrappers obscure reads.
- Real desensitized rollout traces from live Codex/Claude/AGY sessions should be appended to `corpus.json` before promoting `V2_shell_ast` into `core/delivery-workflow/assets.py`.
