# Survey document skeleton

One survey, one directory. The entry file is the summary and also this directory's index; its file name follows the project's index convention (`README.md` when there is none, used as the example below); detail files are created only when they have content.

```text
<survey-directory>/<topic>/
  README.md               summary: problem, recommendation, comparison table, correction log, done / to do, file table
  context.md              usage scenarios, runtime environment, hard conditions and desired items
  competitors.md          how competitors do it, how evidence was obtained, what was not covered
  candidates.md           candidate list (including the build-it-yourself baseline), screening and elimination reasons
  existing-components.md  relation to existing code
  benchmark.md            spikes and benchmarks: method, environment, results, limits, reproduction steps
  bench/                  benchmark and spike code (see "Keeping the code" in benchmarking.md)
```

## Summary

```markdown
# <topic> survey

Status: surveying | recommendation given, awaiting confirmation | decided (date, who confirmed). Updated: YYYY-MM-DD.

## Problem

One or two sentences: what to solve, in what environment, who uses it.

## Current recommendation

One-sentence recommendation, stating whether it is a "recommendation" or "decided".
- Runner-up: <candidate>; better under <condition>.
- Cost of switching: <which parts must be redone>.
- Unverified items that would overturn this recommendation: <list>.

## Hard conditions

| Condition | Source | Does each candidate pass |

## Comparison

| | Build-it-yourself baseline | Candidate A | Candidate B |
(each cell gives the conclusion and numbers, labelled with the evidence level; numbers from different environments go on separate rows)

## Correction log

- YYYY-MM-DD: <original conclusion> → <new conclusion>; reason; see <detail file#section>.

## Done

- [x] YYYY-MM-DD <item> (see <detail file>)

## To do

- [ ] <item>: <why it is needed, which conclusion it affects>

## Awaiting confirmation

- <questions put to the user and not yet answered>

## Files

| Path | Description |
```

## Detail files

Each detail file opens with its scope and update date, and the body is appended by date; new conclusions also update the summary.

- `context.md`: scenarios in three groups, "existing", "expected (confirmed)", "to confirm"; each environment limit gives its source; hard conditions and desired items each get a table, with the date written.
- `competitors.md`: a health/adoption metrics table for referenced projects (repo URL, stars, forks, open issues, licence, latest push/release, archived or commercial/closed-source status, with check date), followed by one comparison table (the same questions asked of every competitor), "how evidence was obtained", and "not covered".
- `candidates.md`: one list table (repo URL / product, version, date checked, stars/forks/open issues or closed-source status, licence, latest release/push, maintenance/archived state, status: finalist / eliminated with reason), followed by the key points of each finalist.
- `existing-components.md`: one table (existing component, location, and for each candidate whether it is reuse / adapt / replace / unrelated), followed by notes on what can and cannot be reused.
- `benchmark.md`: per "How to write results" in [benchmarking.md](benchmarking.md).
