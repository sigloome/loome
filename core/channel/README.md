# channel

Host- and tool-neutral port for messaging channels that connect people to an agent workflow (see [docs/decisions/bot-and-channels.md](../../docs/decisions/bot-and-channels.md)).

- `InboundMessage`: normalised incoming request carrying channel name, conversation, actor identity, owner flag, message id and raw text.
- `OutboundPipeline`: ordered outbound processing steps (`polish` before `sanitize`); optional polish steps fall back to the draft on failure, while mandatory steps (such as sanitization) always run and propagate failures.
- `Channel`: protocol implemented by channel adapters (under `adapters/<tool>/channel/`).
