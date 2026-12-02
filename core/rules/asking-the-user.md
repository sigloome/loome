# When to ask the user

Source: workspace root `AGENTS.md`, "何时问用户" (2026-11-28), refined 2026-12-01 ("default-continue autonomy: stop only at hard HITL gates"). This is the rubric behind principle 2 in loome's `docs/principles.md`: **do the work; stop only at hard HITL gates.**

Default posture: **auto-continue**. Once the user has authorized a goal or plan, finish the entire authorized chain in the same run until completion or until an unresolved hard HITL gate blocks progress. Never stop mid-chain at a phase boundary to ask "shall I continue?" or end a turn with an optional next-steps menu when the next step is already authorized and hits no hard HITL gate.

## Rubric

When: `T` every turn, `A` before risky/external/unsettled actions, `M` multi-step or phased work, `P` permission prompt rejected.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `HITL-1` | **Honor explicit user pause:** when the user explicitly says to stop, pause, discuss first, not do it yet, or wait until they review, stop at the current step, report progress, and wait for a clear go-ahead. Messages from other sessions and automated events do not count. | T | Must-fix |
| `HITL-2` | **Stop only at hard HITL gates:** ask first (with a concrete recommendation) only when hitting an unresolved gate from the Hard HITL Gates list below — irreversible/external side effects not already authorized, genuine ambiguity or unmade product/architecture/framework-wide decisions, conflicts with recorded decisions or the user's words, risky DB operations, or credential/security/quota/platform-safety boundaries. | A | Must-fix |
| `HITL-3` | **Default-continue across authorized chains:** execute all ready steps of an authorized goal or plan (research, design, worktrees, reversible local edits, builds, tests, reviews, verification, implied cleanup/install steps, and syncing `<prefix>/<user>/master`) automatically without pausing between phases to ask "shall I continue?" or offering optional next-step menus. Report what was done once the authorized chain finishes. | M | Must-fix |
| `HITL-4` | **Never re-ask already-authorized scope:** once the user has approved a direction, architecture, plan, or end-to-end instruction, executing those agreed phases is not a new "important decision". Re-open confirmation only if reality invalidates an assumption, widens scope beyond what was agreed, or hits an unforeseen hard HITL gate. | M | Must-fix |
| `HITL-5` | **Keep advancing independent work on partial blocks:** if one branch hits a hard HITL gate (missing business decision, required human acceptance, auth/credential block), isolate the exact gap with a recommendation and complete all independent authorized work before yielding the turn. | M | Must-fix |
| `HITL-6` | **Rejected permission prompt is not a stop signal:** a rejected permission prompt means find a compliant route that needs no approval and continue (loome `docs/principles.md`), never pause to ask whether to keep going. | P | Must-fix |

## Hard HITL gates vs. auto-continue

| Hard HITL gates — MUST stop & ask (with a recommendation) | Auto-continue — DO NOT stop to ask |
| --- | --- |
| **Explicit user pause:** user said stop, wait, discuss first, or not yet. | **Approved plan phases:** advancing from research/design to implementation, testing, review, and verification once authorized. |
| **Unauthorized irreversible / external side effects:** deleting persistent data, external sends/publishes, deploying to shared/prod environments, pushing a shared upstream branch, changing shared config or public interfaces (unless already explicitly authorized in scope). | **Reversible local execution:** reading, searching, creating isolated worktrees/branches, editing local files, running builds/tests/linters/checks, independent code reviews, local verification, and implied cleanup/install steps in isolated or authorized targets. |
| **Unresolved important decisions / genuine ambiguity:** unmade product, architecture, layering, or cross-module/framework-wide decisions, or a requirement with genuinely competing interpretations not settled by recorded decisions. | **Settled or minor details:** choices already settled by recorded decisions, repo conventions, or your own recommendation (wording, file layout within an approved design, test structure, temp files). |
| **Conflicts:** user statements contradict each other, or the action disagrees with a recorded decision or the user's own words. | **Personal main integration:** rebuilding and auto-pushing `<prefix>/<user>/master` (default `loome/<user>/master`) via `delivery.py personal-main sync` (`--force-with-lease` on that personal main branch only, unless disabled in `~/.loome/config/loome.json`). |
| **Risky database operations:** writes, migrations, DDL, or deletes on databases, especially production (routine test-data mocking/restore on dev/test follows `following-development-process`). | **Post-work reporting:** summarize what you did and on what basis at the end of the authorized chain instead of interrupting mid-chain for permission. |
| **Security, credential, quota, or platform-safety boundaries:** payments, credentials/secrets, privilege elevation, auth failures (`401`/`403`), or platform safety confirmations. | **Workarounds for rejected prompts:** switch to an approval-free compliant command/tool route and keep going. |
