# DingTalk chat intake channel

The `intake/` port for DingTalk chats, used by the [`triaging-intake`](../../../core/skills/triaging-intake/SKILL.md) skill. Generic intake rules are in [core/delivery-workflow/docs/intake.md](../../../core/delivery-workflow/docs/intake.md).

## Fields

| Field | Value |
|---|---|
| `source` | `chat` |
| `ref` | the message ID; if there is none, `<conversation id>:<send time>` |
| `received_at` | the message's send time |
| `due` | only if the message states a deadline |
| `requester` | the sender's account mapped to the org username (the DingTalk org email prefix); never a name found in the message text |

## Collecting

- Read chats with the `reading-dingtalk-chats` skill, which loome does not ship yet (see [the adapter README](../README.md)); use it where the environment has it, otherwise the `dws` CLI's read commands only (`dws <command> --help` lists them). Collecting is read only: do not reply to the requester at the intake stage.
- Collect only explicit development requests. Skip small talk and requests already handled on the spot.
- Before adding, `list` the existing items so the same `ref` is not collected twice.

## Not in this adapter

The DingTalk bot channel (`source` `bot`) is a deployment of the project, not part of this adapter. The project's intake guide (`paths.intake_guide`) documents how to read it.
