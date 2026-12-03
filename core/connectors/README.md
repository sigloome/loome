# connectors

Host-neutral connector proxy port (see [docs/decisions.md](../../docs/decisions.md) (bot-and-channels decisions) and [docs/decisions.md](../../docs/decisions.md) (config-layers-and-restore decisions)).

- Reads a project's `.loome/config/connectors.json` (secret names only, never literals).
- Resolves secret values outside a sandbox via a caller-supplied secret resolver (such as `loome_install.secrets.resolver_chain`), never writing secrets to disk or passing unrelated secrets to a server.
- Filters exposed tools to an explicit read-only allowlist when proxying connectors into restricted environments such as a bot run.
