# bench

Collects benchmark runs' transcripts so graders can read them and so the A/B comparison can count how often each harness stops for a human (workspace `project/research/harness-skills-framework/eval-loop.md`, §11, item 10 of the v1 scope).

The runner calls `collect` once per trial, after the agent session ends:

```bash
python3 ~/.loome/core/bench/loome_bench.py collect --session <id> \
  --arm loome --task <task-id> --trial 1 --fingerprint <harness fingerprint>
```

| Command | What it does |
| --- | --- |
| `collect` | Finds the session's transcript in the host's home (`--session`, optionally `--host`) or takes a path (`--transcript`). Copies it, with the companion files its adapter names (such as subagent transcripts and saved tool results), to `<state root>/bench/runs/<host>-<session>/transcript/`. Writes `run.json` next to it with the tags, the session metadata, each file's sha256 and the counts below. |
| `list` | Summaries of the collected runs; `--arm`, `--task` and `--host` filter, and can be repeated. |
| `export` | A `.tar.gz` for graders: `manifest.jsonl` (one `run.json` per line) and `runs/<run id>/…`. Takes the same filters. `--metadata-only` leaves the transcripts out. |
| `metrics` | The counts for one transcript, without collecting it. |

The state root is the active install's, as for every loome command: `LOOME_STATE_ROOT`, then `state_root` in the install's `config/loome.json`, then the install's `local/`. A relative `LOOME_STATE_ROOT` resolves against the install's host folder, or the current directory when there is no install.

A trial usually runs in a throwaway copy that may carry its own repo-scope install, which is deleted with the copy. The runner should therefore set `LOOME_STATE_ROOT` to a folder that outlives the copies, or run `collect` from outside them.

Output is one JSON envelope on stdout, `{"schema": 1, "ok": …, "data" | "error": …, "warnings": […]}`. Exit codes: 0 ok, 1 error, 2 usage.

## Tags and re-collecting

- `--arm`, `--task` and `--trial` identify the trial. `--fingerprint` is the arm's harness fingerprint, a single line supplied by the runner; loome does not compute it here.
- The run ID is `<host>-<session id>`, so one session is one run.
  - Collecting it again with the same tags is a no-op if the files are unchanged. If the session went on, the copy is refreshed and a warning says so.
  - Collecting it with different tags is refused.
- A copy is staged in a hidden folder and renamed into place, so a failed collect leaves the previous copy intact.
- `export` trusts only runs whose `run.json` names its own folder, includes only regular files with safe relative names, drops the local source path and clears owner names in the archive.

## Counts

Each adapter reports the same keys; only counts and identifiers are stored, never message content.

| Key | Meaning |
| --- | --- |
| `question_rounds`, `questions_total` | Structured question calls (one call is one round) and the questions they carried. |
| `permission_prompts` | Permission prompts that reached a person: answered ones (`permission_approved`, `permission_denied`), and, for unattended runs, requests denied only because nobody could answer (`permission_unattended`). `permission_by_tool` splits them by tool. |
| `interruptions` | `question_rounds + permission_prompts`, the per-task interruption count of eval-loop §11.3. `null` when the host could not measure prompts, so an unmeasured run never looks uninterrupted. |
| `user_interrupts` | Turns the user stopped. Reported separately. |
| `text_questions` | Heuristic: the last assistant text before a human message ends with a question mark. Reported separately because it over- and under-counts. |
| `human_messages`, `tool_calls`, `tokens`, `cost_usd` | Context for the counts. Token conventions differ by host (`input_includes_cache`). |

## Port

A host supports collection by providing `adapters/<host>/transcripts/transcripts.py` with:

- `locate(session_id, env) -> list[Path]`: candidate transcripts for a session id. `env` is the process environment, so that host-home overrides apply.
- `detect(path) -> bool`: whether a file is this host's transcript.
- `companions(path) -> list[(Path, relative path)]`: files to copy alongside it.
- `describe(path) -> dict`: `session_id, cli_version, entrypoint, cwd, git_branch, models, started_at, ended_at`.
- `count(path) -> dict`: the keys above, except `interruptions`, which the core adds.
- `human_turns(session_id, env) -> list[dict]` (optional; only a host that records who wrote a message): the messages a person typed (`text`, `echoes` for the parts that repeat the agent's own lines without a mark, `at`, and `queued` for one sent to a busy session), each with what the agent wrote and asked `before` it was sent, since the person's last message. The self-apply review takes it as proof of the owner's words (`core/delivery-workflow/owner_decisions.py`), so it never guesses.

The host-specific counting rules are in each adapter's module docstring.

## Not done yet

- Transcripts are copied as they are. They are only shared through `export`, which stays on this machine. Redaction comes with the shared redactor.
- Some hosts' prompt records are unverified or may not be stored at all; the adapter's docstring says which, and such runs report `permission_prompts: null`.
- Importing runs into the data store as `trial` records (eval-loop §6.1) is left to the runner.
