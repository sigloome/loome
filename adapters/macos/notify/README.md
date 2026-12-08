# macos notify (`adapters/macos/notify/`)

Optional desktop-notification outlet for `core/handoff/hitl.py` .
Name `macos` in `<state-root>/config/autopilot.json` `outlets` to enable it; core loads `adapters/macos/notify/outlet.py` by path. `target` declares an owner-device notice, so G3 does not apply.

`send(item, config)` runs `osascript -e 'display notification …'` with the item title and a
`hitl answer <id>` hint. Quotes and backslashes are escaped and control characters flattened.
A failure (no `osascript`, non-zero exit, timeout) returns a receipt with `ok: false`; it never raises.

Notifications cannot be sent from inside an agent sandbox or from some launchd contexts
(design section 11, unverified); the receipt then reports the failure and the item stays
visible through `hitl list` (read-only; `hitl flush` sends queued items).
