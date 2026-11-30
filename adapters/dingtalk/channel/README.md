# dingtalk channel

Implements the [`core/channel/`](../../../core/channel/README.md) port for DingTalk:

- Normalises DWS inbound envelopes into `InboundMessage`.
- Builds the DingTalk outbound pipeline: optional `/humanizer-zh` polish step (invoking `practices/humanizer-zh/` explicitly with the draft wrapped in a random spotlighting boundary so draft content is treated strictly as data), followed by the mandatory sanitization step before sending.
- If the polish step fails or returns empty text, the pipeline falls back to the unpolished draft and still runs sanitization.
