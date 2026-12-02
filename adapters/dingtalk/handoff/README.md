# dingtalk handoff (`adapters/dingtalk/handoff/`)

Implements the `core/handoff/` outbound sender contract for DingTalk using the
`dws` CLI (`+send-to-group` / `+dm` or `chat message send-by-bot`).

Every outbound message passes through `DingTalkChannel.prepare_outbound`
(mandatory sanitize step) before invoking `dws`, and is only executed after
`core/handoff/drafts.py` verifies G1 (trust-zone scan), G2 (target allowlist),
and G3 (`--confirm` + exact `payload_sha256`).
