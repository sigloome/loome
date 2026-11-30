# runner

Host-neutral headless execution port (see [docs/decisions/bot-and-channels.md](../../docs/decisions/bot-and-channels.md)).

- `RunnerRequest`: prompt, system prompt, working directory, model, allowed tools/skills, plugin directories, extra readable directories, MCP config, session persistence flag (`persist_session`, default `True` so bot runs keep local session records on this machine) and optional manual slash-command invocation.
- `RunnerResult`: output text, session identifier, exit code, error flag, cost/usage metadata and structured events.
- `HeadlessRunner`: protocol implemented by each host adapter under `adapters/<host>/runner/`.
