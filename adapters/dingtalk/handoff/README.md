# dingtalk handoff (`adapters/dingtalk/handoff/`)

Implements the `core/handoff/` outbound sender contract for DingTalk using the
`dws` CLI (`chat +messages-send --as=user --group|--user --text`, or with `send_mode="bot"` and a robot code `chat +messages-send --as=bot --robot-code --group|--users --title --text`; the bot's text is rendered as Markdown, and bot mode without a robot code is refused rather than sent as the user).

Every outbound message passes through `DingTalkChannel.prepare_outbound`
(mandatory sanitize step) before invoking `dws`, and is only executed after
`core/handoff/drafts.py` verifies G1 (trust-zone scan), G2 (target allowlist),
and G3 (`--confirm` + exact `payload_sha256`).

## HITL outlet (`outlet.py`, `card.py`)

`outlet.py` (configured as `dingtalk` in `outlets`) is the chat outlet for `core/handoff/hitl.py`,
named in `autopilot.json` `outlets`. `send` delivers a HITL item to the owner as a card and `reply`
posts a normal message into a chat thread. Both always send as the bot, so the owner answers the bot:
the robot code comes from `outlet_settings.dingtalk.robot_code` in `autopilot.json`
(`{"outlet_settings": {"dingtalk": {"robot_code": "…", "unified_app_id": "…"}}}`), and without one
nothing is sent (there is no fallback to the owner's own account). `unified_app_id` is optional: with it,
`dws` looks up the app's credentials and sends a real card; without it `dws` can only send the text form.
Optional `dws_bin` names the dws build to run when the `dws` on PATH has no `dev connect notify`
(for example the bot's `dws-with-router`).
The owner DM is the routing owner's address (`ctx["owner_dm"]`); `target` and `reply_target` declare the
recipient so core applies G2 and decides G3.

Cards use the one owner-card spec shared by every bot message (contract: the DWS fork's
`docs/owner-card.md`, spec `v: 1`). Python only builds the spec dict; `dws` validates it and renders the card
and its text form, so no user-visible layout lives here.

- `card.item_card(item)` builds the spec: `【category】summary` (category by `hitl_type`), the body as
  written, a `截止` fact for a deadline, one `hitl_answer` button per choice (context `{hitl_id, choice}`;
  the recommended choice is `primary` and its label gets `（建议）`) or, when the item has `quick_replies`,
  one `reply` button per quick reply (context `{text}`; tapping sends that text to the bot like a typed
  reply), and the hint `也可以回复「<id> 选项」`. Owner-visible text is Chinese: the adapter maps the
  category, the labels of loome's fixed autopilot choices, the fixed autopilot titles (`Run X needs a
  person`, `Branch ready for X`, …) and the fixed lines by `hitl_type`; free-text bodies stay as written.
  Fixed autopilot bodies are translated the same way; the denied-request lines, run ids, branches and
  free-text reasons keep their values. Fields are clamped to the contract limits (summary 40, label 12,
  body 6000 runes, 6 actions, context values 1024); `#` heading marks outside code fences are removed
  with the same rule dws validates. With more than six choices the recommended one always keeps its
  button and the body lists all choices; quick replies without a button (more than six, or too long) are
  listed in the body as texts to type.
- `sender.send_card(spec, target, robot_code, app_id)` redacts every string field (G1) and runs
  `dws dev connect notify --robot-code=… --users=… [--unified-app-id=…] --spec=- --format=json`
  (spec on stdin). dws answers `{"success", "delivered": "card"|"text", "outTrackIds", "fallback"}`; exit 3
  means the spec was invalid and nothing was sent. When dws fell back to text, or did not say how it
  delivered, the outlet receipt carries `degraded: "text"`. When dws rejects the spec (exit 3) the outlet still
  sends the item as a plain Chinese message (`card.item_text`) through the handoff sender, so a spec problem
  never loses a decision; that receipt is degraded too.
- `parse_card_action(payload)` returns `(hitl_id, choice)` for the bot's card handler, which must check the
  clicker is the owner before calling `hitl answer`. It accepts the card's `{"event": "hitl_answer",
  "context": {"hitl_id", "choice"}}` as well as the older nested shapes; `context` wins over the other nested
  keys, and any `event` other than `hitl_answer` is refused. It does not know who clicked: the bot's handler
  must check that the clicker is the owner before it calls `hitl answer`. A `reply` button never reaches it:
  dws queues its text as a new owner turn.

Tests: `dev/tests/test_dingtalk_cards.py` (golden fixtures in `dev/tests/fixtures/dingtalk_cards/`, rewritten
with `LOOME_UPDATE_GOLDEN=1`). With `DWS_BIN` set it also runs `dws dev connect notify --dry-run` on every
fixture; without it that test is skipped.

G2 is fail-closed: the owner DM (and any thread a reply goes to) must be listed in
`delivery.handoff.allowed_targets`, otherwise DingTalk sends and replies are refused.
