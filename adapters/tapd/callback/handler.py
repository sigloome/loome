"""TAPD completion callback handler (comment rendering, status/owner check, delivery).

By default, completion callbacks use `mode: "auto"` (configurable to `"draft"`): a G1/G2-checked
`core/handoff` draft is always created first, and external writes run via
`core/handoff/drafts.py:send_draft` (recording a G4 idempotent receipt) once G1 secret scan,
G2 allowlist/verified-origin, and non-`public_oss` checks pass and a live TAPD client is
supplied. When no live client is available, the draft stays `pending` for later flush.

Python standard library only.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[2]
WORKFLOW_DIR = LOOME_ROOT / "core" / "delivery-workflow"
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))
if str(WORKFLOW_DIR) not in sys.path:
    sys.path.append(str(WORKFLOW_DIR))

import signals as signals_mod  # noqa: E402
from core.handoff.drafts import HandoffError  # noqa: E402


def _load_intake_hooks():
    hooks_path = HERE.parent / "intake" / "hooks.py"
    spec = importlib.util.spec_from_file_location("loome_tapd_intake_hooks", hooks_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {hooks_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOKS = _load_intake_hooks()
CALLBACK_ID = _HOOKS.CALLBACK_ID
COMPLETION_EVENTS = _HOOKS.COMPLETION_EVENTS
parse_tapd_ref = _HOOKS.parse_tapd_ref
default_callbacks = _HOOKS.default_callbacks


def _owner_name(val: Any) -> str | None:
    if isinstance(val, str) and val.strip():
        # TAPD owner fields may be semicolon-separated; pick first non-empty token.
        parts = [p.strip() for p in val.split(";") if p.strip()]
        return parts[0] if parts else None
    return None


def evaluate_status_check(
    payload: dict[str, Any],
    *,
    entity_type: str = "story",
    current_entity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate TAPD status & owner transition for a bug, story, or task."""
    event = str(payload.get("event") or "")
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    cur = current_entity if isinstance(current_entity, dict) else (
        ctx.get("current_entity") if isinstance(ctx.get("current_entity"), dict) else {}
    )

    etype = str(entity_type or "story").lower()
    default_status = {"bug": "new", "task": "open", "story": "planning"}.get(etype, "open")
    current_status = str(cur.get("status") or ctx.get("current_status") or default_status).strip()
    tester = (
        _owner_name(ctx.get("tester"))
        or _owner_name(cur.get("te"))
        or _owner_name(cur.get("reporter"))
        or _owner_name(item.get("requester"))
    )
    end_states = {str(s).strip() for s in (ctx.get("workflow_end_states") or ("closed", "done", "rejected"))}
    allowed_transitions = ctx.get("allowed_transitions")
    allowed_set = (
        {str(s).strip() for s in allowed_transitions if str(s).strip()}
        if isinstance(allowed_transitions, list)
        else None
    )

    suggested_status = current_status
    suggested_assignee: str | None = None
    proposed_updates: dict[str, Any] = {}
    status_reason = "No TAPD status change needed; post update comment."

    if ctx.get("nothing_to_do") and not ctx.get("test_deployed") and event in (
        "work_item.mr_ready", "work_item.accepted", "work_item.done"
    ):
        status_reason = (
            "Run found nothing to do and work is not yet deployed to test environment; "
            "post status update only and wait for deployment."
        )
    elif etype == "bug":
        if event in ("work_item.released", "work_item.completed") and ctx.get("verified") is True:
            suggested_status = "closed"
            if current_status != "closed":
                proposed_updates["status"] = "closed"
                status_reason = "Bug fix released and verified; propose closing TAPD bug."
            else:
                status_reason = "TAPD bug is already closed; post completion comment only."
        elif event in ("work_item.done", "work_item.accepted", "work_item.merged", "work_item.test_deployed", "work_item.released", "work_item.completed"):
            suggested_status = "resolved"
            suggested_assignee = tester
            if current_status not in ("resolved", "verified", "closed"):
                proposed_updates["status"] = "resolved"
            if tester:
                proposed_updates["current_owner"] = tester
            status_reason = "Bug fix is ready for verification; propose marking TAPD bug `resolved` and assigning tester."
        elif event == "work_item.mr_ready":
            suggested_status = "in_progress"
            if current_status in ("new", "reopened"):
                proposed_updates["status"] = "in_progress"
            status_reason = "MR is ready for review; keep TAPD bug in progress until merged and verified."

    elif etype == "task":
        # TAPD tasks use open / progressing / done (adapters/tapd/requirements/provider.md).
        if event in ("work_item.done", "work_item.accepted", "work_item.merged", "work_item.released", "work_item.completed"):
            suggested_status = "done"
            if current_status != "done":
                proposed_updates["status"] = "done"
                status_reason = f"Task work verified on `{event}`; propose marking TAPD task `done`."
            else:
                status_reason = "TAPD task is already `done`; post completion comment only."
        elif event in ("work_item.mr_ready", "work_item.test_deployed"):
            suggested_status = "progressing"
            if current_status == "open":
                proposed_updates["status"] = "progressing"
            status_reason = "Task work is in review/test; keep TAPD task `progressing` until accepted."

    else:  # story
        explicit_target = str(ctx.get("target_status")).strip() if ctx.get("target_status") else None
        if event in ("work_item.done", "work_item.released", "work_item.completed"):
            suggested_status = explicit_target or ("done" if ctx.get("verified") is True else "resolved")
            if current_status not in end_states and current_status != suggested_status:
                proposed_updates["status"] = suggested_status
                status_reason = f"Story reached `{event}`; propose transitioning TAPD story from `{current_status}` to `{suggested_status}` (verify workflow transitions)."
            else:
                status_reason = f"TAPD story is already `{current_status}`; post completion comment only."
        elif event == "work_item.test_deployed":
            suggested_status = explicit_target or "testing"
            suggested_assignee = tester
            if current_status not in end_states and current_status != suggested_status:
                proposed_updates["status"] = suggested_status
            if tester:
                proposed_updates["owner"] = tester
            status_reason = "Deployed to test; propose moving TAPD story to `testing` and assigning tester."
        elif event == "work_item.merged":
            suggested_status = explicit_target or "resolved"
            suggested_assignee = tester
            if current_status not in end_states and current_status != suggested_status:
                proposed_updates["status"] = suggested_status
            if tester:
                proposed_updates["owner"] = tester
            status_reason = "MR merged; propose moving TAPD story to `resolved` for verification."
        elif event in ("work_item.mr_ready", "work_item.accepted"):
            suggested_status = explicit_target or "developing"
            if current_status not in end_states and current_status != suggested_status:
                proposed_updates["status"] = suggested_status
            status_reason = f"Work reached `{event}`; verify TAPD story status (`{current_status}` -> `{suggested_status}`) before moving to test/done."

    # Respect explicit workflow transition list when supplied.
    if allowed_set is not None and "status" in proposed_updates and proposed_updates["status"] not in allowed_set:
        blocked_target = proposed_updates.pop("status")
        status_reason = (
            f"Suggested status `{blocked_target}` is not in allowed workflow transitions "
            f"({', '.join(sorted(allowed_set))}); review manually."
        )

    return {
        "entity_type": etype,
        "current_status": current_status,
        "suggested_status": suggested_status,
        "suggested_assignee": suggested_assignee,
        "status_reason": status_reason,
        "needs_status_change": bool(proposed_updates),
        "proposed_updates": proposed_updates,
    }


def _normalize_home_paths(text: str) -> str:
    """Replace local and Unix home directory paths with `~` to avoid false G1 home path blocks."""
    s = str(text)
    if not s:
        return s
    homes = {str(Path.home()), str(Path.home().resolve())}
    for home in sorted((h for h in homes if h and h != "/"), key=len, reverse=True):
        s = re.sub(re.escape(home) + r"(?=[/'\"`\s),.;:\]]|$)", "~", s)
    # Also normalize Unix home paths from other users/hosts or fake-HOME runs so G1 passes,
    # stopping before sentence/Markdown delimiters so closing backticks/parens stay intact.
    s = re.sub(r"/(?:Users|home)/[^/\s\"'`(),;\]]+", "~", s)
    return signals_mod._HOME_UNIX_RE.sub("~", s)


def _normalize_value(value: Any) -> Any:
    if isinstance(value, str):
        return _normalize_home_paths(value)
    if isinstance(value, list):
        return [_normalize_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _normalize_value(v) for k, v in value.items()}
    return value


def render_comment(
    payload: dict[str, Any],
    status_check: dict[str, Any],
    target_meta: dict[str, Any],
) -> tuple[str, str]:
    """Render the TAPD completion comment body and title."""
    event = str(payload.get("event") or "completed")
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    wi_info = payload.get("work_item") if isinstance(payload.get("work_item"), dict) else None
    links = payload.get("links") if isinstance(payload.get("links"), dict) else {}
    raw_verification = payload.get("verification") if isinstance(payload.get("verification"), list) else []
    verification = [_normalize_home_paths(str(v)) for v in raw_verification]

    ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    etype = target_meta.get("entity_type") or "story"
    eid = target_meta.get("entity_id") or ""
    ws = target_meta.get("workspace_id")
    ref_display = f"{ws}:{etype}:{eid}" if ws else f"{etype}:{eid}"
    title = f"[{event}] TAPD {ref_display}: {item.get('title') or ''}".strip()

    summary = _normalize_home_paths(str(payload.get("summary") or "Completed."))
    lines = [
        f"### Completion Update (`{event}`)",
        "",
        f"- **Work Item**: {item.get('label') or ''} — {item.get('title') or ''}".strip(),
        f"- **TAPD Entity**: `{ref_display}`",
        f"- **Summary**: {summary}",
    ]
    evidence = _normalize_home_paths(str(ctx.get("evidence") or "").strip())
    if evidence and not any(evidence in v for v in verification):
        lines.append(f"- **Evidence**: {evidence}")
    if wi_info:
        lines.append(f"- **Work Item Ref**: {wi_info.get('label') or wi_info.get('id')} (phase: {wi_info.get('phase') or '-'})")

    link_lines: list[str] = []
    for mr in links.get("mr_urls") or []:
        link_lines.append(f"- MR: {mr}")
    if links.get("branch"):
        branch_str = f"`{links['branch']}`"
        if links.get("base"):
            branch_str += f" (base: `{links['base']}`)"
        link_lines.append(f"- Branch: {branch_str}")
    if links.get("commit"):
        link_lines.append(f"- Commit: `{links['commit']}`")
    if link_lines:
        lines.extend(["", "#### References", *link_lines])

    lines.extend(["", "#### Verification"])
    if verification:
        lines.extend(f"- {v}" for v in verification)
    else:
        lines.append("- No automated verification log attached in callback context.")

    lines.extend([
        "",
        "#### Status & Owner Check",
        f"- Current status: `{status_check.get('current_status') or '-'}`",
        f"- Suggested status: `{status_check.get('suggested_status') or '-'}`",
        f"- Suggested owner: `{status_check.get('suggested_assignee') or '(unchanged)'}`",
        f"- Reason: {status_check.get('status_reason') or ''}",
    ])
    proposed = status_check.get("proposed_updates") or {}
    if proposed:
        parts = [f"`{k}={v}`" for k, v in proposed.items()]
        lines.append(f"- Proposed updates (requires confirmation): {', '.join(parts)}")
    else:
        lines.append("- Proposed updates: comment only (no status/owner change).")

    return title, "\n".join(lines)


_COMMENT_ENTRY_TYPES = {
    "bug": "bug",
    "story": "stories",
    "task": "tasks",
}


def _parse_workspace_id(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str) and val.strip().isdigit():
        num = int(val.strip())
        return num if num > 0 else None
    return None


def _parse_entity_id(val: Any) -> str:
    if isinstance(val, bool) or val is None or isinstance(val, (dict, list)):
        return ""
    if isinstance(val, int):
        return str(val) if val > 0 else ""
    if isinstance(val, str):
        return val.strip()
    return ""


def prepare_completion(
    payload: dict[str, Any],
    *,
    callback: dict[str, Any] | None = None,
    item: dict[str, Any] | None = None,
    parent_rec: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve TAPD target metadata, evaluate status/owner check, and render a reviewable draft."""
    cb = callback if isinstance(callback, dict) else {}
    src_item = item if isinstance(item, dict) else (payload.get("item") if isinstance(payload.get("item"), dict) else {})
    ctx = context if isinstance(context, dict) else (payload.get("context") if isinstance(payload.get("context"), dict) else {})
    it_data = parent_rec.get("data") if isinstance(parent_rec, dict) and isinstance(parent_rec.get("data"), dict) else {}
    ext_refs = list(it_data.get("external_refs") or [])

    raw_tm = cb.get("target_meta")
    target_meta = dict(raw_tm) if isinstance(raw_tm, dict) else {}
    parsed = parse_tapd_ref(src_item.get("ref") or cb.get("target"), src_item.get("links"), external_refs=ext_refs)
    if parsed is not None:
        if not isinstance(target_meta.get("entity_type"), str) or target_meta.get("entity_type", "").strip().lower() not in _COMMENT_ENTRY_TYPES:
            target_meta["entity_type"] = parsed["entity_type"]
        if not _parse_entity_id(target_meta.get("entity_id")):
            target_meta["entity_id"] = parsed["entity_id"]
        if parsed.get("workspace_id") and _parse_workspace_id(target_meta.get("workspace_id")) is None:
            target_meta["workspace_id"] = parsed["workspace_id"]
        if parsed.get("url") and not target_meta.get("url"):
            target_meta["url"] = parsed["url"]

    ws_int = _parse_workspace_id(target_meta.get("workspace_id"))
    if ws_int is None:
        ws_int = _parse_workspace_id(ctx.get("workspace_id"))
    if ws_int is not None:
        target_meta["workspace_id"] = str(ws_int)
    else:
        target_meta.pop("workspace_id", None)

    raw_etype = target_meta.get("entity_type")
    etype = raw_etype.strip().lower() if isinstance(raw_etype, str) else ""
    eid = _parse_entity_id(target_meta.get("entity_id"))
    if etype not in _COMMENT_ENTRY_TYPES or not eid:
        return None
    target_meta["entity_type"] = etype
    target_meta["entity_id"] = eid

    ws = target_meta.get("workspace_id")
    canonical_target = f"{ws}:{etype}:{eid}" if ws else f"{etype}:{eid}"

    current_entity = ctx.get("current_entity") if isinstance(ctx.get("current_entity"), dict) else None
    status_check = evaluate_status_check(payload, entity_type=etype, current_entity=current_entity)
    title, body = render_comment(payload, status_check, target_meta)

    mentions: list[str] = []
    for candidate in (status_check.get("suggested_assignee"), _owner_name(src_item.get("requester"))):
        if candidate and candidate not in mentions:
            mentions.append(candidate)

    raw_verification = payload.get("verification") if isinstance(payload.get("verification"), list) else []
    norm_completion_payload = {
        "event": payload.get("event"),
        "summary": _normalize_home_paths(str(payload.get("summary") or "")),
        "verification": [_normalize_home_paths(str(v)) for v in raw_verification],
        "links": _normalize_value(payload.get("links") if isinstance(payload.get("links"), dict) else {}),
    }

    return {
        "adapter": "tapd",
        "target_kind": cb.get("target_kind") or "issue",
        "target": canonical_target,
        "trust_zone": cb.get("trust_zone") or "internal_git",
        "title": title,
        "body": body,
        "mention": mentions,
        "target_meta": target_meta,
        "status_check": status_check,
        "completion_payload": norm_completion_payload,
    }


def _validate_client_tools(client: Any, operations: list[dict[str, Any]]) -> None:
    if callable(client):
        return
    missing = [
        tool
        for tool in dict.fromkeys(op["tool"] for op in operations)
        if not callable(getattr(client, tool, None))
    ]
    if missing:
        tools_str = ", ".join(f"`{t}`" for t in missing)
        raise HandoffError(
            f"TAPD client does not support required tool(s): {tools_str}",
            "client_invalid",
        )


def _invoke_client(client: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
    if callable(client):
        return client(tool_name, arguments)
    method = getattr(client, tool_name, None)
    if callable(method):
        return method(**arguments)
    raise HandoffError(f"TAPD client does not support `{tool_name}`", "client_invalid")


def _resolve_and_upload_media(
    draft: dict[str, Any],
    ws_int: int,
    client: Any,
    *,
    state_root: str | Path | None = None,
    relay_id: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Resolve and upload verification screenshots via TAPD MCP `upload_image`.

    Returns `(html_tags, uploaded_names, failed_names)`. Never raises on per-image failure.
    """
    raw_media = draft.get("media")
    if not isinstance(raw_media, list) or not raw_media:
        return [], [], []
    dw_dir = str(LOOME_ROOT / "core" / "delivery-workflow")
    if dw_dir not in sys.path:
        sys.path.append(dw_dir)
    import media as media_mod  # noqa: PLC0415

    html_tags: list[str] = []
    uploaded: list[str] = []
    failed: list[str] = []
    eff_relay_id = relay_id or draft.get("relay_id")
    for desc in raw_media[:media_mod.MAX_CALLBACK_MEDIA_COUNT]:
        if not isinstance(desc, dict):
            continue
        name = str(desc.get("name") or "image")
        path = media_mod.resolve_media_file(state_root, desc, relay_id=eff_relay_id)
        if path is None:
            failed.append(name)
            continue
        try:
            res = _invoke_client(client, "upload_image", {
                "workspace_id": ws_int,
                "options": {"file_path": str(path)},
            })
        except Exception:  # noqa: BLE001 - per-image failure degrades gracefully
            failed.append(name)
            continue
        if isinstance(res, dict) and str(res.get("status")) == "1":
            data = res.get("data")
            html_code = data.get("html_code") if isinstance(data, dict) else None
            if isinstance(html_code, str) and re.fullmatch(r"\s*<img\b[^<>]*?/?>\s*", html_code, re.IGNORECASE):
                import html as html_mod  # noqa: PLC0415
                from html.parser import HTMLParser  # noqa: PLC0415

                class _ImgSrcParser(HTMLParser):
                    def __init__(self) -> None:
                        super().__init__(convert_charrefs=True)
                        self.src: str | None = None
                        self.tag_count = 0

                    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                        self.tag_count += 1
                        if tag.lower() == "img" and self.tag_count == 1:
                            for k, v in attrs:
                                if k.lower() == "src" and isinstance(v, str):
                                    self.src = v
                                    break

                    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                        self.handle_starttag(tag, attrs)

                parser = _ImgSrcParser()
                parser.feed(html_code)
                parser.close()
                unescaped_src = (parser.src or "").strip() if parser.tag_count == 1 else ""
                is_safe_src = (
                    bool(unescaped_src)
                    and not any(ch.isspace() or ch in "\"'<>" or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in unescaped_src)
                    and (
                        (unescaped_src.startswith("/") and not unescaped_src.startswith("//"))
                        or unescaped_src.lower().startswith("https://")
                        or unescaped_src.lower().startswith("http://")
                    )
                )
                if is_safe_src:
                    html_tags.append(f'<img src="{html_mod.escape(unescaped_src, quote=True)}" />')
                    uploaded.append(name)
                    continue
        failed.append(name)
    return html_tags, uploaded, failed


def deliver(
    draft: dict[str, Any],
    *,
    client: Any = None,
    dry_run: bool = False,
    apply_updates: bool | None = None,
    workspace_id: str | int | None = None,
    author: str | None = None,
    state_root: str | Path | None = None,
    relay_id: str | None = None,
) -> dict[str, Any]:
    """Deliver a human-confirmed TAPD completion draft (comment + optional status/owner update)."""
    body = str(draft.get("body") or "").strip()
    if not body:
        raise HandoffError("TAPD completion draft has empty body", "usage")

    meta = draft.get("metadata") if isinstance(draft.get("metadata"), dict) else {}
    raw_tm = meta.get("target_meta")
    target_meta = dict(raw_tm) if isinstance(raw_tm, dict) else {}

    raw_etype = target_meta.get("entity_type")
    etype = raw_etype.strip().lower() if isinstance(raw_etype, str) else ""
    eid = _parse_entity_id(target_meta.get("entity_id"))
    if etype not in _COMMENT_ENTRY_TYPES or not eid:
        parsed = parse_tapd_ref(draft.get("target"))
        if parsed is None:
            raise HandoffError(f"cannot resolve TAPD entity from target {draft.get('target')!r}", "usage")
        etype = etype if etype in _COMMENT_ENTRY_TYPES else parsed["entity_type"]
        eid = eid or parsed["entity_id"]
        if parsed.get("workspace_id") and target_meta.get("workspace_id") is None:
            target_meta["workspace_id"] = parsed["workspace_id"]

    if etype not in _COMMENT_ENTRY_TYPES or not eid:
        raise HandoffError(f"invalid TAPD target metadata: {target_meta!r}", "usage")

    raw_ws = workspace_id if workspace_id is not None else target_meta.get("workspace_id")
    ws_int: int | None = None
    if raw_ws is not None and raw_ws != "":
        ws_int = _parse_workspace_id(raw_ws)
        if ws_int is None:
            raise HandoffError(f"invalid TAPD workspace_id: {raw_ws!r}", "usage")

    resolved_author = next(
        (
            str(cand).strip()
            for cand in (author, meta.get("author"), draft.get("sent_by"), draft.get("created_by"), "loome")
            if isinstance(cand, str) and cand.strip()
        ),
        "loome",
    )

    status_check = meta.get("status_check") if isinstance(meta.get("status_check"), dict) else {}
    proposed = status_check.get("proposed_updates") if isinstance(status_check.get("proposed_updates"), dict) else {}
    should_update = bool(proposed) if apply_updates is None else (bool(apply_updates) and bool(proposed))

    # Align with mcp-server-tapd schemas: `(workspace_id: int, options: {...})`.
    comment_options: dict[str, Any] = {
        "entry_type": _COMMENT_ENTRY_TYPES[etype],
        "entry_id": eid,
        "author": resolved_author,
        "description": body,
    }
    comment_args: dict[str, Any] = {"options": comment_options}
    if ws_int is not None:
        comment_args["workspace_id"] = ws_int

    operations: list[dict[str, Any]] = [{"tool": "create_comments", "arguments": comment_args}]
    update_tool: str | None = None
    update_args: dict[str, Any] | None = None
    if should_update:
        if etype == "bug":
            update_tool = "update_bug"
            update_options: dict[str, Any] = {"id": eid}
            for key in ("status", "v_status", "current_owner", "resolution"):
                if key in proposed and proposed[key] not in (None, ""):
                    update_options[key] = proposed[key]
            if len(update_options) > 1:
                update_args = {"options": update_options}
                if ws_int is not None:
                    update_args["workspace_id"] = ws_int
        else:
            update_tool = "update_story_or_task"
            update_options = {
                "entity_type": "stories" if etype == "story" else "tasks",
                "id": eid,
            }
            for key in ("status", "v_status", "owner"):
                if key in proposed and proposed[key] not in (None, ""):
                    update_options[key] = proposed[key]
            if len(update_options) > 2:
                update_args = {"options": update_options}
                if ws_int is not None:
                    update_args["workspace_id"] = ws_int
        if update_args is not None and update_tool is not None:
            operations.append({"tool": update_tool, "arguments": update_args})
        else:
            update_tool = None
            update_args = None

    target_str = f"{ws_int}:{etype}:{eid}" if ws_int is not None else f"{etype}:{eid}"
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "adapter": "tapd",
            "target": target_str,
            "operations": operations,
            "comment_body": body,
            "proposed_updates": proposed,
        }

    if ws_int is None:
        raise HandoffError(
            f"TAPD delivery for {target_str} requires workspace_id (set in target_meta, external_refs, or workspace_id=...)",
            "usage",
        )
    if client is None:
        raise HandoffError(
            "TAPD callback delivery requires an explicit confirmed client (use TAPD MCP tools or pass client=...)",
            "client_missing",
        )

    # Preflight-validate all required tools before executing any external write.
    _validate_client_tools(client, operations)

    media_html, media_uploaded, media_failed = _resolve_and_upload_media(
        draft, ws_int, client, state_root=state_root, relay_id=relay_id,
    )
    if media_html or media_failed:
        import html  # noqa: PLC0415

        extra_parts = ["<p><b>Verification Screenshots</b></p>"]
        extra_parts.extend(media_html)
        if media_failed:
            escaped_failed = ", ".join(html.escape(n, quote=True) for n in media_failed)
            extra_parts.append(f"<p><i>Failed to attach screenshot(s): {escaped_failed}</i></p>")
        body = f"{body}\n\n" + "\n".join(extra_parts)
        comment_options["description"] = body

    comment_res = _invoke_client(client, "create_comments", comment_args)
    update_res = (
        _invoke_client(client, update_tool, update_args)
        if (update_tool is not None and update_args is not None)
        else None
    )

    external_ref = None
    if isinstance(comment_res, dict):
        external_ref = comment_res.get("id") or comment_res.get("comment_id") or comment_res.get("url")
        if external_ref is not None:
            external_ref = str(external_ref)

    out: dict[str, Any] = {
        "ok": True,
        "dry_run": False,
        "adapter": "tapd",
        "target": target_str,
        "operations": operations,
        "comment_result": comment_res,
        "update_result": update_res,
        "external_ref": external_ref or target_str,
    }
    if media_uploaded or media_failed:
        out["media_sent"] = media_uploaded
        out["media_failed"] = media_failed
    return out
