# Decisions: Project data and the data store

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-12-03 (one central repo for every project's config and shared records)

Labels: type=technical, scope=loome

Revises "2026-12-01 (multi-device intake sync via git rebase, deterministic IDs and optimistic claim)" (its first point deferred a standalone data repo) and the project half of "2026-11-30 (records synced into the env repo and the project repo)":

- **One central place for all projects, for now the `main` branch of the loome-workspace repo** (company GitLab); a standalone repo is split out later only if needed. It holds each project's shared records (`.loome/projects/<slug>/records.loome.jsonl`, loome's own included) and, in a second step, each project's config, so content that spans projects has one source, is maintained in one place, and can later be swapped for online storage.
- **Records live only on `main`, not on business or workspace branches.** loome commits them in a dedicated worktree on `main` and pushes `main` automatically, like the env repo; records no longer join the commit being made on a branch. A branch commit that changes a records file is refused with instructions to move its records into the store and restore the file from `main`.
- **Every record version keeps when and on which branch and repo it was written**, so records made on a branch that is later dropped can be found and marked void or superseded. Sync commits say what changed (counts by kind, record numbers, device, branches).
- **The private part stays in the user's env repo**: the private kinds (`intake`, `note`) and records that name no project, as today.
- **loome's own decisions become records of project `loome` in the central repo**, shared with everyone who can read it. The topic files under `docs/decisions/` are imported section by section (date, labels, decision text and 用户原话 kept) and then deleted; `docs/decisions.md` then says where decisions live and how to query them. Decisions about loome recorded under other projects or under no project are relabelled `project=loome`.
- Background research: the workspace's `project/research/linear-comparison/` ("跨仓库现状与“单独的集中仓库”方向", "集中仓迁移草案").

### 用户原话

> 我现在还是倾向于所有的都放在同一个单独的 repo 中，存放项目配置，这样避免跨项目内容有多个源头，方便统一维护，也方便以后如果想替换成在线存储等场景

On one central repo for all projects or one per project:

> 所有项目共用一个

On whether the private part reuses the env repo or a new private repo:

> 沿用 env 的，且所以项目级的 loome 放在一起，供大家一起用

On whether loome's `docs/decisions` also move into the central repo:

> 要

On where the central repo is hosted (company GitLab or GitHub), whether project config moves too, what happens to `docs/decisions` after the import, and whether to start: the user picked "Company GitLab", "Move it too", "Delete, point there" and "Start it".

Then, instead of a new repo:

> 我觉得还是放在 loome-workspace 里面，以后有需要再拆

> 我希望能统一维护到主干分支，方便多处一起协作，但是可能标记对应的状态或者分支，这样会有什么问题吗

On the sync commit message, branches that already carry records, and records left by dropped branches:

> 这个可以加更多信息

> 有冲突要先处理才行，可以给一个处理的 instruction

> 记录时间，方便后续处理

On loome pushing records to the workspace's `main` automatically:

> 自动推 main

## 2026-12-01 (multi-device intake sync via git rebase, deterministic IDs and optimistic claim)

Labels: type=technical, scope=loome

Extends "2026-11-30 (records synced into the env repo and the project repo)" for multi-device intake sync across primary Mac, DingTalk bot host, and secondary/cloud machines:

- **Keep `records.loome.jsonl` in the existing env repo for now** (splitting into a standalone data repo or orphan branch is deferred). `loome sync --records-only` (and `--pull-only`) syncs only `records.loome.jsonl` under `<state-root>/sync.lock`, works in `bot` without touching config files, and safely handles dirty non-records edits in the env repo (`--autostash` only when upstream does not overlap them).
- **Deterministic cross-machine intake IDs (`UUIDv5`).** `loome data add --key` derives a deterministic UUIDv5 ID; `intake add` keys on `(project, source, ref)` and aligns initial timestamps to `--received-at` when provided so concurrent offline collection converges without duplicates or false conflicts.
- **Additive `seen` auto-merge and local-only raw telemetry.** Divergent intake heads differing only in `seen`, `seen_versions` and `updated_at` auto-merge deterministically in `loome data merge`; raw unpromoted `telemetry` intake items stay local and are excluded from `export --user` unless `--include-telemetry` is passed.
- **Triggering and optimistic claim.** `delivery.py intake` auto-pulls on read when stale (`pull_ttl_seconds`, default 60s), pushes immediately after write in `bot` or via a debounced background worker in `local`/`cloud`, and runs a live `pull -> start -> push` optimistic claim on `intake start` (rolling back and returning `code: "claimed"` with `next_item` if another machine wins the race).

### 用户原话

On target topology (primary Mac + DingTalk bot host + secondary/cloud machine):

> 暂时以这个场景为主

On whether to split a standalone data repo/branch vs keeping the current env repo layout, and whether to include multi-machine optimistic claim on `intake start` in phase 1:

> 先保持现状，以后再改
> 可以加上

## 2026-12-01 (repo-scope store stays in gitignored local directory)

Labels: type=technical, scope=loome

Confirms P5(a) from "2026-11-30 (records synced into the env repo and the project repo)" below:

- **Repo-level installs keep the live SQLite store at `<repo>/.loome/local/data/loome.db`** (gitignored, never committed), matching the state root of the install in use. Reproducibility across machines comes from the git-synced JSONL exports in the project repo (`.loome/records.loome.jsonl`) and the user's env repo (`records.loome.jsonl`).

### 用户原话

On P5(a) (repo-scope store location):

> I think it should stay in .loome/, but I don't know what you worry about, tell me if the decision may not be the best

After reviewing the gitignored `.loome/local/data/loome.db` trade-off and recommendation:

> do as you recommend

## 2026-11-30 (split decisions by stage: prototype, dev, online)

Labels: type=technical, scope=loome

Follows the user's request to keep prototype decisions separate from engineering (`dev`) and shipped (`online`) decisions, and to split `dev` and `online` by labels and repo branches (workspace `local/research/pm-demo/index.md` Q30). The agent decided the model and link rules below; the user can overturn any of them.

- **`stage` field (`prototype | dev | online`).** Optional on decisions and other shared records so older records stay valid (`q --stage none` lists unstaged records; `q --stage <stage>` filters by stage).
- **Deriving and validating `stage` from repo branches.** Records may carry branch-qualified entries in `repos` (`<repo>:<branch>`) or `scopes` (`<repo>@<branch>:<path glob>`, or explicit branch forms without file extensions). Branch names map to stages:
  - `proto/<name>` → `prototype`;
  - `main`, `master`, `prod`, `production`, `release/*`, or semver tags `v<major>.<minor>[.<patch>]` → `online` (and `release` records always derive `stage: online`);
  - all other branches (feature/fix/dev branches such as `feat/*`, `feature/*`, `feat-*`, `fix/*`, `develop`) → `dev`.
  When `stage` is omitted, it is derived from the branches (or `release` kind). When `stage` is explicit and branches are present, they must agree; mixing branches from different stages in one record is rejected. `--repo <repo>` and `--path <repo>:<path>` strip branch suffixes so repo and path queries continue to match.
- **Promotion via links, never in-place mutation.** Once a decision has a `stage`, `update` refuses to change or clear it (migrating an unstaged legacy decision from no stage to a stage is allowed). Moving a rule from `prototype` to `dev` or `dev` to `online` creates a new record in the target stage and links it to the earlier record:
  - `<newer> promotes <older>` when the rule carries forward unchanged into a later stage (`prototype < dev < online`; reverse, same-stage, self, unstaged, or external targets are rejected). Promoted records stay queryable under their own stage and carry `promoted_by`.
  - `<newer> supersedes <older>` when replaced whole (the old record drops out of default queries unless `--include-superseded`).
  - `<newer> revises <older>` when narrowed or partially changed (the old record carries `revised_by`).

### 用户原话

> the decision made in building a prototype should be splitted from the dev or online ones. dev and online also should be splitted by labels, maybe by the branches of the repos, do it in a new session to modify related things and then apply

## 2026-11-30 (records synced into the env repo and the project repo)

Labels: type=product, scope=loome

The agent had said the record store isn't synced: "deliberately: in your words, 'store information data locally in the first version'. Record sync is on your deferred list". The user replied (verbatim below).

- **The store stays local (no remote database), and its records are synced through git.** Records are split into user data and project data, and each part is synced into a different repo, so a new machine can reproduce the environment. 〔Agent's reading: user data goes into the user's env repo, project data into its project repo, as a deterministic, diff-friendly export merged by the existing `loome data merge` and git merge driver; a new machine's init imports both, and doctor flags records not yet synced.〕
- **Supersedes** "Personal records (runs, tasks and steps under `local/`) are not synced for now" (install-and-scope.md, 2026-11-27, "reproducibility and AGENTS.md injection") and "Not done here: the store stays per machine" (install-and-scope.md, 2026-11-30, "loome init: one bootstrap").
- 〔Agent's reading: this answers the open question of where the store goes with a repo-level install (workspace `local/research/loome-conformance/decided-unfinished.md`, P5(a)). The SQLite file stays in the state root of the install in use (its `local/`, never committed); what is recovered is the export in the project repo and the env repo, so the store's location on a machine no longer matters for reproducing it.〕
- 〔Agent's reading of the tension with "I prefer to keep them together instead of just splitting them into a standalone Git" ("data model answers: CLI-first, one shared store", below): that answer rejected one standalone data repo per project. This design adds no repo: project data travels with the project repo the team already has, and user data with the env repo the person layer already has. All projects' records still live together in one local store; only the export is split. That section is marked as partly revised.〕

### 用户原话

> yes, store locally instead of remote db, but I want to sync the database, split the user data and project data, they should be synced into different repo.
> without these, we cannot reproduce the env in a new machine

## 2026-11-28 (first-version data store: decided by the agent)

Labels: type=technical, scope=loome

Decided by the agent after the user's "[No preference]" answers, following the user's own words in "store for the first version: local SQLite". The main session's earlier shared-store proposals (store-issued D-numbers, intake in a shared store, Supabase hosting, building a shared HTTPS service first) were never recorded as decided and are dropped.

- **Local SQLite on each machine, behind a store port.** Agents use only the `loome data` CLI. A shared store (an HTTPS service, Postgres) can later be added as another adapter behind the same port, with no change to the commands. Store trials T1–T3 are deferred.
- **Merging databases from different sources:** `loome data merge <other>` takes a database file or a JSONL export.
  - Records are merged by ID. Each version carries a content hash and its parents, like git, so the merge can tell three cases apart:
    - one side is simply ahead: fast-forward;
    - both sides are the same: nothing to do;
    - both sides changed the record: the record is kept as ours and listed as a conflict.
  - A conflict is settled with `loome data resolve`, which writes a version with both parents.
  - Links are add and remove events, merged as a set union, so they never conflict.
- **Merging is offered two ways, and the user wants both.**
  - It can be run by hand.
  - It can run as a git merge driver (`loome data merge-driver %O %A %B`), so that merging two branches merges their data automatically. The driver exits non-zero while conflicts remain.
  - Every merge, by hand or from git, writes a report the user can review: a summary plus each conflict, showing both versions.
  - 〔Agent's decisions on how:〕
    - The driver takes either a database file or a JSONL export, and tells which by its content, because git hands drivers temporary files without the original name.
    - A tracked binary `.db` merges safely, because the driver opens both sides with SQLite (tested). A JSONL export is the better choice for files kept in git, since it diffs as text; the driver merges it in memory and writes the export back.
    - Reports go to `<git dir>/loome/merge-reports/` when the database is inside a git work tree, so nothing untracked lands in the repo. Otherwise they go to a `merge-reports/` directory next to the database.
    - `loome data setup-merge` registers the driver clone-locally: in `.git/config` and in a marked block in `.git/info/attributes`, never in tracked files. This follows the retention rule for repos the user doesn't control.
- **IDs are a kind prefix plus a UUIDv7** (`dec-…`, `it-…`, `task-…`, `rel-…`, `in-…`). The short alias is the kind letter plus the last 8 hex characters (`D-1a2b3c4d`). No central store hands out numbers, because databases are merged. Lookups accept the full ID, the alias or a unique prefix, and an ambiguous one is an error that lists the candidates. Old D-numbers go in `legacy` and can be looked up.
- **Requirement and iteration are one level** (kind `iteration`), with `release` records as a light grouping (`ships_in` links). Iterations and tasks use the 7 work-item states. A task has at most one parent iteration at a time.
- **Intake stays local.** Kinds `intake` and `note` are private: export and merge leave them out unless `--include-private` is given. 〔Revised by "2026-11-30 (config sync: decided by the agent)" (config-layers-and-restore.md): they are synced into the user's private env repo as the user part, and still never into a project repo.〕
- **Importing the workspace** (for the eval's minimum v1, item 4): `loome data import --from iteration-record --root <workspace> --project <slug>`. 〔Agent's decisions:〕
  - The parsing lives in an importer adapter (`adapters/iteration-record/store/importer.py`), because the iteration-record layout is one workspace's convention, not a core concept. Core does the writes.
  - The import is idempotent, keyed by each item's import key. Changed source rows get a new version; fields edited in loome that the importer doesn't set are kept.
  - TAPD child stories and `T-xx` design items become tasks under the iteration. Decisions link `applies_to` the iteration and any `T-xx` they mention, and get `supersedes` and `revises` links parsed from their status text, plus `repos` from repo names in `project/repositories.md`.
  - Rows it can't map cleanly are reported, not guessed silently: wrong column counts, "同上" rows, and requirement folders whose status is unknown.
- **Layout:**
  - `core/store/` holds the port contract, IDs, the merge logic and the CLI, with no tool names in it.
  - `adapters/sqlite/store/` holds the SQLite backend.
  - The database lives at `<state root>/data/loome.db`. `--db` or `LOOME_DATA_DB` overrides that.
  - The CLI only uses the Python standard library.
  - `records.py`'s design is reused (versioned history, optimistic checks, canonical JSON), but each record has its own revision instead of one global store revision, so that two machines can merge.

### 用户原话

On whether merging two branches runs the data merge automatically, or produces a report:

> Both

## 2026-11-28 (store survey: "no preference" on the four follow-up questions)

Labels: type=technical, scope=loome

The main session relayed the user's answers to the four questions at the end of the store survey (workspace `M3-store-selection.md` §6.4):
1. approving trials T1 to T3;
2. hosting test data abroad on Supabase;
3. the data-model choices (IDs, merging requirement and iteration);
4. intake in the shared store.

The user gave "[No preference]" to all four.

〔The main session proposed that the agent decide by recommendation: shared-store IDs issued by the store, intake in the shared store, Supabase hosting, and building a shared HTTPS service. Those are **not recorded as decided**, because they conflict with the user's direct words in "store for the first version: local SQLite" below: the first version is local SQLite, and a CLI merges databases from different sources, so short numbers can't come from one central store. They wait for the conflict to be reconciled with the user.〕

### 用户原话

> [No preference]

(the same answer to each of the four questions)

## 2026-11-28 (store for the first version: local SQLite)

Labels: type=technical, scope=loome

- **The first version stores project data locally in SQLite.** Optimizing the store, including a shared online one, comes later. 〔Agent's reading: "circle" is dictation for SQLite.〕
- 〔Agent's reading of the consequences, not the user's words:〕
  - This defers the survey's provisional direction (workspace `M3-store-selection.md`: Postgres with PostgREST and row-level security, tried on Supabase) and its trials T1 to T4.
  - Cloud-session access and colleagues writing, both confirmed as needs in "store selection: constraint answers", are not met in the first version.
  - The loome CLI should keep the store behind its own interface, so that a shared store can replace it later without changing the commands agents use.
  - The ID scheme, merging the requirement and iteration levels, and whether intake goes into a shared store stay open.

- **A CLI command merges two databases from different sources,** and it is tied to merging two branches. 〔The user's phrase "generates a code when merging two branches" is unclear; the agent's guesses are below, and the user is asked which one is meant.〕 〔Agent's reading of the consequences, not the user's words:〕
  - Guess (a): merging two git branches runs the database merge automatically, for example as a git merge driver or hook.
  - Guess (b): the merge produces a code or report, such as a conflict list.
  - Records then need IDs that stay unique across machines, so short numbers can't be handed out in order by one central store.
  - A record changed on both sides must show up as a conflict, not be overwritten silently. The per-record revision and history in `records.py` fit this.

### 用户原话

> I think we should go with circle and store information data locally in the first version, and we will optimize it later

> There should also be a command line that merges two databases from different sources, which generates a code when merging two branches

## 2026-11-28 (store selection: constraint answers)

Labels: type=product, scope=loome

The user's answers to the store survey's constraint questions (workspace `local/research/harness-agnostic-core/M3-store-selection.md` §2.3), as relayed by the main session.

- **Hosting:** no preference. Overseas SaaS and China or intranet hosting are both allowed. It is a trade-off to show, not a filter.
- **Ops and budget:** no preference. The survey compares running each finalist on a company server, on a small budget the user maintains, and on a free or serverless tier.
- **Reach and writers:** "all". Cloud sessions need the data, so the store must be reachable from the internet. Colleagues write, and so does the bot. 〔Agent's reading of "all" across the three sub-questions in that question.〕
- **Tooling:** the user chose "Something else" and wrote nothing. 〔The main session's reading: installing trial tools on this Mac is not approved, so spikes use only what is already installed. Whether the loome CLI may add a DB driver stays open.〕
- **Time cap:** no answer. 〔The main session's working assumption: report within the working day.〕

### 用户原话

Hosting:

> [No preference]

Ops and budget:

> [No preference]

Reach and writers:

> all

Tooling (option picked, no text given):

> Something else

Time cap: no answer.

## 2026-11-28 (store selection: a full database comparison first)

Labels: type=process, scope=loome

- **The database choice gets a thorough comparison before any store is picked.** It shouldn't be limited to the options the user or the agent named: what the user stores today is not necessarily the best fit, so the requirements come from how the data is used, not from the current files. The survey's four open questions (where the store is hosted, IDs, merging requirement and iteration, intake in the shared store) stay open until this comparison is done. 〔Agent's reading: the "central Postgres" recommendation in workspace `M2-shared-store.md` is not accepted yet.〕

### 用户原话

> I need a thorough comparison of dbs for our project, and they could be different from what I said, because the data I store now is not necessarily the best choice for my situation

## 2026-11-28 (data model answers: CLI-first, one shared store)

Labels: type=technical, scope=loome

The user's answers to the four questions in the data-model survey (workspace `local/research/harness-agnostic-core/M-project-data-model.md`). The storage type is being surveyed next.

- **Agents use a CLI, not the storage.** Agents are expected to query and write project data through loome CLI commands; how records are stored underneath doesn't matter to them.
- **The storage type is to be surveyed, not assumed.** The user worries that one file per decision, plus the link indexes it needs, costs too much extra storage. So the survey's "one file per decision with generated indexes" proposal is not adopted for now; the storage type is surveyed first.
- **One store shared by all projects.** 〔Partly revised by "2026-11-30 (records synced into the env repo and the project repo)": the one local store stays, and its export is split into the project repo and the env repo, with no standalone data repo.〕 Much of the data is shared by several projects, so the user prefers keeping all projects' data together where possible, for example mixed in one online database, rather than split into standalone per-project git repos. The user doesn't consider the survey's recommendation ("one private git data repo per project", with the one-file-per-decision format) the best way, so it is not adopted. It partly revises "where project data lives" below: data still goes into a project's own repo where possible, but data that can't, including data shared across projects, goes into one common store, not per-project stores.
- **Intake stays a separate record from iterations and tasks.** An intake item can lead to one or more iterations, an iteration can split into several tasks, and tasks can be appended to an iteration later. The relationships still need to be worked out to fit these requirements. 〔Refines "project data model" below: the records stay separate, and an accepted intake item leads to its iterations rather than becoming one.〕
- **ID scheme is deferred** until the storage type is chosen. 〔The survey's proposals, ULID with an 8-character alias, are not decided.〕

### 用户原话

On one file per decision:

> I think maybe you should survey for the proper storage type. Actually, for the agent, we may just need to provide certain CLI for query and write, but it doesn't matter what we store them in detail.
>
> If we just use one for decision, I think it will take too much extra storage to make the link index or something else, which would cost too much. And so, maybe you need to do a survey on it.

On ULID IDs:

> I think we need to decide it later，After we define the type of storage

On keeping intake separate:

> Yes, it's okay to make them separate. Moreover, I think for example, intake may have one or more iterations, and an iteration can be split into multiple tasks. We may append tasks to iterations.
>
> I just want to figure out their relationship and how we should construct it to fit our requirements.

On the per-project data repo plus option B:

> Actually, I don't think it's the best way because much of the storage is shared among multiple projects. If we can store them together, it would be easier to manage. For example, if we use a database to store them online, they should be mixed together. So, I prefer to keep them together instead of just splitting them into a standalone Git

## 2026-11-28 (project data model: decisions, iterations, intake, IDs)

Labels: type=technical, scope=loome

〔Partly revised by "2026-11-28 (data model answers: CLI-first, one shared store)": intake stays a separate record that leads to iterations, and the ID scheme waits for the storage type.〕

The direction the user asked for; the design is still being surveyed (workspace `local/research/harness-agnostic-core/D-storage-adapters.md` and its data-model follow-up).

- **Decisions are managed, structured records**, so agents can find them even when there are many. The same goes for iterations.
- **Decisions are managed as they grow.** Past a size limit they are reorganized, split and indexed so agents can find them. The user wants the same for most documents and thinks a skill or doc already covers it. 〔Agent's reading: that is the workspace's doc-size convention in `modules/doc-conventions`.〕
- **Decisions are combined with iterations in some way, and one decision may relate to many iterations.** A review can then gather the decisions a piece of work made and review by them.
- **The review phase rechecks decisions against the code:** first, that the decisions are sound and don't conflict with each other; second, that the implementation fits them.
- **Intake and iterations should be combined to some extent and be more alike:** an accepted intake item should count as an iteration.
- **How requirements differ from iterations is open;** the user sees them as similar. Requirements relate to research. A way is needed to say how these kinds of data connect and are indexed, and how a project gets all its related data, including data belonging to one or more repos, plus skills and docs.
- **Auto-incremented decision numbers are dropped,** because several developers writing the same repo would collide. Whether a number is still needed for indexing is open; the user suggests randomly generated IDs that suit a distributed setup, such as Snowflake or UUID. 〔Agent's test, not the user's words: in the storage survey, a `merge=union` merge of two machines' appends kept both rows, and both were numbered `D-2`.〕
- 〔Agent's reading: "report" in the user's words means repo, and "dogs" means docs.〕

### 用户原话

On "Markdown in the workspace git repo: decisions and iterations":

> Actually, I'd like them to be more structured. I think I will make a lot of decisions, and if it's not well organized, the agent will just fail to find them, which is the same as an iteration.
>
> I also think iterations and intakes should be combined to some extent, because an intake should count as an iteration if it's accepted.So they are related, and I think they should be more similar.
>
> As for the decisions, I think you should design a way to manage them. When we are making decisions, it just keeps growing, but maybe when it exceeds a certain limitation, we should reorganize it, split them, and create an index so that the agent can go there.I think that should also be applied to most documents. I think I have written a skill or docs for it.
>
> So, I want it also to be applied to decisions. I think maybe decisions should be combined with iterations in some way, so that when we review, we can easily get the decisions it made and review by the decisions.Yeah, I think in our review phase, we should recheck the decisions with the code to make sure:
> First, the decision is okay and there are no conflicts.
> Second, the implementation fits into the decisions.
>
> Yes, that's right. But the decisions may relate to a lot of iterations and there may be many of them, so maybe you should find a way to manage them. I think they should be managed.

On "Local files only: requirements and research":

> I don't know how the requirements here differ from the iterations. I think they are kind of similar concepts.
>
> I know the requirements should relate to research, so I think we have some concept of how this data connects to each other, how we should index one to one, and moreover, how a project should get its related data, because these data belong to certain reports—sometimes one, sometimes...more than one, and also skills and some dogs, and how to manage this relationship is also a problem.

On decision numbering:

> Also, the names of decisions are auto-incremented in numbers, which may conflict if we have multiple developers managing the same report. So that should be discarded, but I don't know if we still need a type of number. Oh yeah, maybe because we need to get indexation.
>
> Would it be better if we just have some randomly generated numbers, which should suit a distributed environment like Snowflake or uuid?

## 2026-11-28 (where project data lives)

Labels: type=technical, scope=loome

〔Partly revised by "2026-11-28 (data model answers: CLI-first, one shared store)": data that can't go into a project repo goes into one store shared by all projects.〕

- Keeping project data in the project's own repo is preferred where possible. Some repos can't take these files (the user can't freely add harness data to them), so only some data goes into project repos, and the rest needs separate storage — possibly a database, possibly in the cloud. To be surveyed.
- Every stored skill, decision and doc is tagged with its project, requirement and repos; one item can link to several repos, and data must be queryable by repo. 〔Relayed from the eval session's reading of the user's dictation; the tagging itself was not contradicted.〕
- 〔Agent's reading: "almost never reproduce" is likely dictation for repos the user doesn't control (business repos owned by other teams).〕

### 用户原话

> Actually, I think it's very good if it stays in the project report. But Nielsen has a problem that I almost never reproduce, so I can't just decide to add such files into them.
>
> I think we can put data into some of them, but not all, so we need another storage to store them. I think it may be a database, and it could be something in the cloud. Maybe you can You can survey  it.
