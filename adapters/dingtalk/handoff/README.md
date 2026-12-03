# dingtalk handoff (`adapters/dingtalk/handoff/`)

Implements the `core/handoff/` outbound sender contract for DingTalk using the
`dws` CLI (`chat +messages-send --as=user --group|--user --text`, or with `send_mode="bot"` and a robot code `chat +messages-send --as=bot --robot-code --group|--users --title --text`; the bot's text is rendered as Markdown, and bot mode without a robot code is refused rather than sent as the user).

Every outbound message passes through `DingTalkChannel.prepare_outbound`
(mandatory sanitize step) before invoking `dws`, and is only executed after
`core/handoff/drafts.py` verifies G1 (trust-zone scan), G2 (target allowlist),
and G3 (`--confirm` + exact `payload_sha256`).

## HITL outlet (`outlet.py`)

`outlet.py` (configured as `dingtalk` in `outlets`) is the chat outlet for `core/handoff/hitl.py`,
named in `autopilot.json` `outlets`. `send` builds an interactive card for the owner
(`build_card`: one button per choice, callback value `{"hitl_id", "choice"}`, the
recommended choice marked) and `reply` posts a normal message into a chat thread; both
reuse `sender.send`, always as the bot, so the owner answers the bot: the robot code comes from
`outlet_settings.dingtalk.robot_code` in `autopilot.json` (`{"outlet_settings": {"dingtalk": {"robot_code": "…"}}}`),
and without one nothing is sent (there is no fallback to the owner's own account). The owner DM is the routing owner's address (`ctx["owner_dm"]`); `target` and
`reply_target` declare the recipient so core applies G2 and decides G3. `parse_card_action(payload)` returns
`(hitl_id, choice)` for the bot's card handler, which must check the clicker is the owner
before calling `hitl answer`. Gap: the existing send path is text only, so the card is
delivered as its text rendering (the receipt says `degraded: text`). An item with `quick_replies` is rendered as
Markdown with one `dtmd://dingtalkclient/sendMessage?content=<text>` link per quick reply: tapping it sends the
text from the owner to the bot, which answers it like a typed reply.

G2 is fail-closed: the owner DM (and any thread a reply goes to) must be listed in
`delivery.handoff.allowed_targets`, otherwise DingTalk sends and replies are refused.
