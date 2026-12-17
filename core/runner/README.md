# runner

Host-neutral headless execution port (see [docs/decisions.md](../../docs/decisions.md) (loome decision records)).

- `RunnerRequest`: prompt, system prompt, working directory, model, allowed tools/skills, plugin directories, extra readable directories, MCP config, session persistence flag (`persist_session`, default `True` so bot runs keep local session records on this machine) and optional manual slash-command invocation.
- `RunnerResult`: output text, session identifier, exit code, error flag, cost/usage metadata and structured events.
- `HeadlessRunner`: protocol implemented by each host adapter under `adapters/<host>/runner/`.
- `RunnerRequest.resume_session_id` and `RunnerResult.status` (`done|failed|quota|waiting`), `resume_after`, `quota_window`: resume and quota-stop reporting; `build_argv` honours `resume_session_id`, `ResumableRunner.build_resume_argv` is the optional explicit form. Defaults keep existing runners working.
- `Preflight` and the optional `PreflightRunner.preflight(request)`: a host's cheap, read-only check before a run starts (`ok`, `kind` `config|transient`, structural `cause`); runners without it are never checked. See quota-balancing 4.1.
- `quota.py`: `QuotaBucket` (pool, window, remaining fraction, reset time, source, read time), the `QuotaReader` protocol and `discover_readers(root)`, which imports `adapters/*/quota/__init__.py` modules exposing `READER`. See [docs/design/quota-balancing.md](../../docs/design/quota-balancing.md).
- `read_only_tools` (optional runner attribute): the `tools` of a restricted request that can only read files in its working directory (no edits, commands or network). A runner declares it only when its host enforces that; one without it is never used where a read-only run is required (the review gate of autopilot self-apply, `core/delivery-workflow/apply_review.py`).
