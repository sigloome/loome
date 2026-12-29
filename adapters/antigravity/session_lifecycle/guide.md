# Antigravity session-lifecycle guide

Host-specific details for `core/skills/session-close/` and `core/skills/session-cleanup/`, covering standalone Antigravity Desktop App / IDE and Orca's embedded Antigravity chat runtime.

## Session identity & environment

- Environment variables: `$ANTIGRAVITY_LS_ADDRESS`, `$ANTIGRAVITY_CSRF_TOKEN`, `$ANTIGRAVITY_CONVERSATION_ID`.
- Record `$ANTIGRAVITY_CONVERSATION_ID` up front so `session-cleanup` always excludes the current conversation.

## Discovery (read-only)

When `$ANTIGRAVITY_LS_ADDRESS` and `$ANTIGRAVITY_CSRF_TOKEN` are set, query active (unarchived) conversations via `ConversationService/ListConversations`:

```bash
curl -sS -w '\nHTTP_STATUS:%{http_code}\n' -X POST \
  "http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/ListConversations" \
  -H "Content-Type: application/json" \
  -H "Connect-Protocol-Version: 1" \
  -H "x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN" \
  -d '{"pageSize": 50, "includeArchived": false}'
```

- Inspect `state.runState`, `annotations.pinned`, `annotations.starred`, `annotations.title`, `state.summary`, and `state.updateTime`.
- Use `ConversationService/GetConversation` (`{"conversationId": "<id>"}`) or a bounded tail read when completion is unclear; never dump raw multi-MB `transcript.jsonl` files into context.

## Reversible archive action

Archive via `ConversationService/UpdateConversation` (preserves transcript), **always** passing `-w '\nHTTP_STATUS:%{http_code}\n'` and checking the HTTP status.

- In `session-close`, pass `"$ANTIGRAVITY_CONVERSATION_ID"`.
- In `session-cleanup`, pass the **target non-current** `<conversation-id>` — **never** copy `"$ANTIGRAVITY_CONVERSATION_ID"` when archiving other sessions.

```bash
curl -sS -w '\nHTTP_STATUS:%{http_code}\n' -X POST \
  "http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/UpdateConversation" \
  -H "Content-Type: application/json" \
  -H "Connect-Protocol-Version: 1" \
  -H "x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN" \
  -d '{"conversationId": "<conversation-id>", "annotations": {"archived": true}}'
```

## Verified HTTP status handling

- **HTTP `200`** (standalone Antigravity Desktop App / IDE): conversation archived cleanly with its transcript preserved.
- **HTTP `404`** (Orca's embedded Antigravity chat runtime does not mount `ConversationService`): **do NOT claim the conversation was archived or closed**. Fall back to `<loome>/adapters/orca/session_lifecycle/guide.md` and report clearly that checks passed and the Orca chat tab is safe to close manually in the UI (`×` / `Cmd+W`) with its exact title and workspace.

## Forbidden actions

- Never call `ConversationService/DeleteConversation`.
- Never delete `~/.gemini/antigravity/brain/<id>`, `~/.gemini/antigravity-cli/brain/<id>`, or Orca-hosted Antigravity brains (`~/Library/Application Support/orca/agy-sessions/<provider>/brain/<id>`).
