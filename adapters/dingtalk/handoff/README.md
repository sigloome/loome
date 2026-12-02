# dingtalk handoff (`adapters/dingtalk/handoff/`)

Implements the `core/handoff/` outbound sender contract for DingTalk using the
`dws` CLI (`+send-to-group` / `+dm` or `chat message send-by-bot`).

Every outbound message passes through `DingTalkChannel.prepare_outbound`
(mandatory sanitize step) before invoking `dws`, and is only executed after
`core/handoff/drafts.py` verifies G1 (trust-zone scan), G2 (target allowlist),
and G3 (`--confirm` + exact `payload_sha256`).

## HITL outlet (`outlet.py`)

`outlet.py` (`OUTLET = "dingtalk"`) is the chat outlet for `core/handoff/hitl.py`,
named in `autopilot.json` `outlets`. `send` builds an interactive card for the owner
(`build_card`: one button per choice, callback value `{"hitl_id", "choice"}`, the
recommended choice marked) and `reply` posts a normal message into a chat thread; both
reuse `sender.send`. The owner DM comes from `outlet_config.dingtalk.owner` in
`autopilot.json` or the HITL route. `parse_card_action(payload)` returns
`(hitl_id, choice)` for the bot's card handler, which must check the clicker is the owner
before calling `hitl answer`. Gap: the existing send path is text only, so the card is
delivered as its text rendering (the receipt says `delivered_as`).
