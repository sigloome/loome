# workflow

Host- and channel-neutral request workflow and local SQLite run store (see [docs/decisions/bot-and-channels.md](../../docs/decisions/bot-and-channels.md)).

- **Steps (`request.py`)**: `receive` -> `authorize` -> `route` -> `prepare` -> `run` -> `polish` -> `sanitize` -> `send` -> `record`.
- **Run store (`run_store.py`)**: SQLite database in the active install's `local/` state root (`<state-root>/bot-runs.db` by default, mode `0600`), storing per-run metadata, step transitions, retryable failure markers and local session records (`session_id`, `transcript_path`, `cost_usd`). Never contains message bodies or secret values.
