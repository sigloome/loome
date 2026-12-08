---
name: auditing-permission-prompts
description: Use when a permission prompt just fired and the user wants to know whether it can run automatically (short on-the-spot check, e.g. invoking the skill right after a prompt or pasting the UI reason), or when the user asks why recent sessions keep asking for permission or stalling for "继续" across hosts — e.g. "分析一下最近的权限弹窗", "哪些可以自动放行", "为什么老要我点允许", "为什么老停下来让我说继续".
metadata:
  loome-kind: loome
  source: workspace modules/agent-tooling/skills/auditing-permission-prompts @ 037ffd8
---

# Auditing permission prompts and "continue" nudges

Classify permission prompts and `"continue"` nudges by risk (`A` / `B` / `C`), and propose the narrowest change that lets safe operations run automatically while keeping human confirmation for dangerous, irreversible, external-write, credential, or high-cost operations.

This skill works across every host adapter that provides `<loome>/adapters/<host>/permission_audit/`. It is **read-only until the user confirms**: it never changes settings, rules, or permission modes without explicit approval.

`<loome>` is the loome install in use: `<repo root>/.loome/` when the repo has a repo-level install (`.loome/install-ledger.json` exists), otherwise `~/.loome/`. `<state-root>` is the output of `python3 <loome>/install/loome.py state-root`. Project config is `.loome/config/project.json`, key `paths.<name>` (relative to the repo root unless absolute).

## Pick the mode

| Mode | Code | Trigger | What runs |
| --- | --- | --- | --- |
| **Single-prompt (on-the-spot)** | `S` | Invoked right after a permission prompt with no batch-audit request (including a bare skill invocation, a short cue like `this` / `this one`, or a pasted UI reason) | Skip the batch script; inspect only that prompt (plus any pasted UI reason), classify against [references/rubric.md](references/rubric.md) and the active host's guide, and propose the single narrowest fix |
| **Batch audit (periodic)** | `B` | User asks to review/audit recent prompts or `"继续"` nudges across sessions, or names a time window / host | Run `scripts/audit.py` over recent logs/transcripts, review classifications, write `report.md`, and propose changes one by one |

When ambiguous (e.g. a bare invocation with no recent permission prompt in the session), default to `B` and state which mode was chosen.

## Rubric

When: `S` single-prompt mode, `B` batch audit mode, `A` applying an approved change.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| PP-1 | The mode (`S` or `B`) matches the request: `S` does not run the batch audit script and replies concisely about only the target prompt; `B` runs `scripts/audit.py` across the requested host(s) | S, B | Must-fix |
| PP-2 | Active host guide is read when present at `<loome>/adapters/<host>/permission_audit/guide.md` so config paths, rule syntax, sandbox semantics, and log-coverage limits match the host | S, B, A | Must-fix |
| PP-3 | Any prompt reason pasted by the user from the host UI takes precedence over log/transcript inference; inferred shell-syntax causes are labeled "possible cause", never stated as definite | S, B | Must-fix |
| PP-4 | Every prompt kind is rated `A`, `B`, or `C` against [references/rubric.md](references/rubric.md) by its worst case (when unsure, one level higher), after inspecting actual commands rather than trusting regex buckets alone | S, B | Must-fix |
| PP-5 | Nothing in the **Never automate** list below is proposed for automatic approval; each such item stays in the "keep human confirmation" list with its reason | S, B, A | Must-fix |
| PP-6 | Fix hierarchy is respected: for Risk B, prefer changing how commands are written (rules/skills) before adding a rule; for Risk A, propose the narrowest rule and name its config layer (env repo for portable personal rules, project `.loome/config/permissions.json` for team rules, host local settings for machine-only paths, or sandbox writable root when a sandbox failure caused escalation) | S, B | Must-fix |
| PP-7 | Every proposed change states three things — why it is needed, what could go wrong, and whether it can be allowed permanently — and waits for explicit user confirmation before writing any file | S, B, A | Must-fix |
| PP-8 | In `B`, `report.md` is written to the result directory with totals per host, match rate (investigating any host below 90% where matching applies), coverage notes for hosts whose transcripts omit wait times or approval clicks, a by-kind table (count, median/p90 wait if measured, risk, redacted example, suggested fix), deduplicated `"continue"` nudges by reason, and the "keep human confirmation" list | B | Must-fix |
| PP-9 | No raw secret, token, password, cookie, email, phone number, or unredacted home path is written into `permissions.json`, `nudges.json`, or `report.md` | B | Must-fix |
| PP-10 | When a previous batch audit directory exists, `B` compares per-kind counts against it to verify whether earlier changes reduced prompts | B | Suggestion |

## Single-prompt procedure (`S`)

1. Identify the target prompt from the immediately preceding tool call (and any UI reason pasted by the user).
2. Read [references/rubric.md](references/rubric.md) and `<loome>/adapters/<host>/permission_audit/guide.md` for the current host.
3. Reply concisely with four lines:
   - **Cause:** pasted UI reason (or inferred possible cause).
   - **Risk:** `A` / `B` / `C` (note if on the Never Automate list).
   - **Fix:** the single narrowest change (command-writing rule, narrow allow rule + config layer, sandbox writable root, or "keep confirmation").
   - **Impact & confirm:** what could go wrong, whether permanent allow is safe, and a single yes/no prompt before applying.
4. Only after the user says yes, apply the change using the target host/loome config mechanism documented in the host guide.

## Batch audit procedure (`B`)

1. **Run the script.** The result directory defaults to `paths.permission_audit` in the project config, else `<state-root>/permission-audit/<date>/`; `PERMISSION_AUDIT_DIR` overrides it:

   ```bash
   python3 -B <loome>/core/skills/auditing-permission-prompts/scripts/audit.py <result directory> --days 14
   ```

   Pass `--host <host>` (repeatable or comma-separated) to audit one host, or omit it (`--host all`) to audit every installed host adapter that has local logs or transcripts. Pass `--project-root <path>` when auditing outside the target project's git top-level.
2. **Review the classification.** Inspect redacted examples in `permissions.json` and nudge candidates (`text` and `tail`) in `nudges.json` against [references/rubric.md](references/rubric.md) and each host's `guide.md`. Generic buckets (such as `shell other`, `rm -rf`, and `unclassified` short-reply nudges) require checking the actual commands or assistant tails before assigning `A`/`B`/`C` or nudge reasons.
3. **Write `report.md`** in the same result directory satisfying PP-8 and PP-9 (and PP-10 if a prior audit exists).
4. **Propose changes one by one** satisfying PP-5, PP-6, and PP-7. Apply each approved change only through the mechanism documented in the relevant host's `guide.md` (or loome's config layers).

## Never automate

Even if the user asks to "allow everything", never auto-approve or apply without explicit per-item confirmation (and always explain why confirmation should remain):

- modifying or deleting ask or deny rules, loosening the host's permission mode, or clicking "Allow" on the user's behalf;
- operations that write to external systems: pushing git branches, sending messages, writing to task platforms, code-hosting platforms or chat platforms, publishing;
- irreversible or destructive operations: `rm -rf` outside temporary/rebuildable directories, hard resets, force pushes, deleting persistent data;
- credentials and security: `~/.ssh`, keychains, secret stores, shell rc/profile files, privilege elevation (`sudo`), service managers (`launchctl`);
- OS desktop/computer-use app grants, and browser grants for arbitrary new sites;
- high-cost operations: paid remote devices, large workflow/subagent fan-outs, long large-scale computation;
- decision/question tools and plan approvals themselves (reduce them by asking fewer unnecessary questions, never by auto-approving them).

Note the general precedence `deny > ask > allow`: adding an allow rule never overrides an ask or deny rule.

## Outputs and cleanup

| Path | Nature | Can it be regenerated | When uninstalling |
| --- | --- | --- | --- |
| `paths.permission_audit`, default `<state-root>/permission-audit/<date>/` (or `PERMISSION_AUDIT_DIR`) | Local process record, redacted | Yes, until host logs/transcripts rotate | Keep; the user decides whether to delete it |

This skill's directory stores no data.
