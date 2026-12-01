---
name: surveying-technology-options
description: Use when choosing between libraries, frameworks, engines or services for a capability, deciding build vs buy vs adopt open source, comparing or benchmarking candidates, studying how competitors implement something, or continuing or updating an existing selection survey — e.g. "技术选型", "调研一下有哪些方案", "竞品怎么做的", "对比这几个库", "自研还是用开源", "benchmark 一下".
metadata:
  loome-kind: loome
  source: workspace modules/dev-handbook @ 037ffd8
---

# Technology selection survey

Set the conditions before looking at candidates; label conclusions with an evidence level; always keep build-it-yourself as the baseline; run benchmarks in the real runtime environment and keep the code; split documents into a summary and detail files, with "done / to do". The steps come from public methods (MADR, ATAM scenarios, XP spike, Gregg's active benchmarking, OpenSSF Scorecard / CHAOSS).

The user decides the conclusion: the survey gives a "recommendation", and it is written as "decided" only after the user confirms.

## Document location

1. Use the survey location the project declares (`paths.research` in `.loome/config/project.json`; a project index or the project's `AGENTS.md` may also declare it); when a survey on the same topic already exists, continue in its directory.
2. When nothing is declared, the default is `docs/research/<topic>/`: summary and detail files go in this Git-tracked directory inside the project, while raw evidence (fetched files, result logs, screenshots, third-party code) goes in a Git-ignored local directory (`paths.process_records`, default `<state-root>/research/`) and the documents only reference its path. Before using the default location for the first time, confirm with the user once.
3. After creating a directory, update this level's and the parent level's index per the project's index convention.
4. Third-party or competitor code, accounts, tokens, cookies and real user data never enter Git-tracked documents.

For the document skeleton see `references/templates.md`; read it when writing documents.

`<loome>` is the loome install in use (`<repo root>/.loome/` when the repo has a repo-level install, i.e. `.loome/install-ledger.json` exists, otherwise `~/.loome/`); `<state-root>` is the output of `python3 <loome>/install/loome.py state-root`; `paths.*` are keys in `.loome/config/project.json` in the project repo.

## Steps

Skip a step that does not apply, stating the reason in the summary.

1. **Define the problem.** Look at your own repository read-only to understand the runtime environment (platform, versions, runtime limits, size or performance ceilings) and the current state; list existing and expected usage scenarios, non-goals, and who uses and who maintains it. Whatever the user has not said is written as "to confirm"; do not invent scenarios for the user.
2. **Set conditions.** Write hard conditions as pass / fail, not offsettable by other strengths; write desired items as measurable scenarios ("under X, Y does not exceed Z"). Later changes to conditions note the date and reason.
3. **Confirm steps 1 and 2 with the user** (scenarios, conditions, the time cap on survey effort), and continue only after getting an answer. While waiting, only do the material gathering that does not depend on the answer.
4. **How others do it.** Pick 2 to 4 products that solve the same user problem (competitors, or well-known products that have published their approach) and ask each the same questions. Every relevant component of each product must be seen; state how the evidence was obtained and **what was not seen**; when only part was seen, the conclusion only reaches that part. For each referenced open-source project, record verifiable repository health metrics with the check date (repo URL, stars, forks, open issues, licence, latest push/release, archived state — via GitHub/GitLab API or official page); for closed-source/SaaS products, mark them as commercial/closed-source. When there is no comparable product, say so and skip.
5. **List candidates and screen.** Ready-made products and open-source packages, plus "build it yourself" as the baseline. For each, record the version, date checked, licence, latest release/push, maintenance/archived state, and adoption/health metrics (for open-source repos: repo URL, stars, forks, open issues; for commercial/SaaS: closed-source status and verifiable public adoption signals). Desk-screen with the hard conditions and keep 2 to 4 finalists; keep a one-line reason for each one eliminated.
6. **Relation to existing code.** For each finalist mark which existing components can be reused, need adapting, would be replaced, or would be duplicated.
7. **Spike (validation experiment).** In the real runtime environment, verify each finalist's riskiest hard condition. Before starting, write down "what result eliminates it".
8. **Benchmark.** All finalists and the hand-written baseline run the same test code. First read `references/benchmarking.md`.
9. **Write the conclusion.** The summary first gives a one-sentence recommendation, then a comparison table (relative to the baseline: better / same / worse, with numbers). State the runner-up and the conditions under which it wins, the cost of switching, and the unverified items that would overturn the conclusion. No weighted scoring.

Before each session ends, update the summary: status, current recommendation ("none yet" if there is none), done, to do, questions awaiting the user's answer.

## Evidence levels

Label each conclusion with one of these, with date and version:

| Label | Meaning |
|---|---|
| Measured | Obtained by running it yourself in the stated environment |
| Verified | Read the source or official docs, with the source given |
| Inferred | Derived from other facts, or from memory or secondhand material; not verified |

- A number that decides between the top two needs another independent run (another time or another environment) or another source to corroborate it.
- Your own repository's current state is used to define the environment and conditions; a candidate's strengths and weaknesses rest only on measurement or verification of the candidate itself.

## Corrections

When an old conclusion is found wrong: mark "corrected (date)" at the original place and point to the new conclusion, and add a line to the correction log in the summary. Do not rewrite silently; superseded numbers are kept and note which section supersedes them.

## Common mistakes

- Concluding about a whole product after seeing only part of it.
- Not validating the timing method with the baseline first, so the method's own latency is taken as a difference between candidates.
- Writing simulator or desktop numbers as real-device conclusions.
- Not integrating the candidate in its recommended way, so what was measured is the overhead of the integration.
- Writing a "recommendation" as "decided".

## Outputs and cleanup

| Path | Nature | Regenerable | On uninstalling this skill |
|---|---|---|---|
| The project's survey directory (summary, details, test code) | Git-tracked project documents | No | Keep |
| Raw evidence in the local ignored directory | Process records | Partly not | Keep; the user decides whether to delete |

This skill's directory stores no data.
