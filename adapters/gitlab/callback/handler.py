"""GitLab completion callback handler (comment rendering, status/assignee check, delivery).

By default, completion callbacks use `mode: "auto"` (configurable to `"draft"`): a G1/G2-checked
`core/handoff` draft is always created first, and external writes run via
`core/handoff/drafts.py:send_draft` (recording a G4 idempotent receipt) once G1 secret scan,
G2 allowlist/verified-origin, and non-`public_oss` checks pass and a live client/REST token is
configured. Explicit `mode: "draft"` callbacks remain human-gated.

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
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from core.handoff.drafts import HandoffError  # noqa: E402

_HOME_UNIX_RE = re.compile(r"(?<![A-Za-z0-9._:-])/(?:Users|home)/[^/\s\"'`),;\]]+")


def _normalize_home_paths(text: Any) -> str:
    """Replace local Unix home directory prefixes with `~` so build/test logs do not trip G1 home-path blocks."""
    s = str(text or "")
    if not s:
        return s
    homes = sorted({str(Path.home()), str(Path.home().resolve())}, key=len, reverse=True)
    for home in homes:
        if home and home != "/":
            s = re.sub(re.escape(home) + r"(?=[/'\"\s]|$)", "~", s)
    return _HOME_UNIX_RE.sub("~", s)


def _load_intake_hooks():
    hooks_path = HERE.parent / "intake" / "hooks.py"
    spec = importlib.util.spec_from_file_location("loome_gitlab_intake_hooks", hooks_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {hooks_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOKS = _load_intake_hooks()
CALLBACK_ID = _HOOKS.CALLBACK_ID
COMPLETION_EVENTS = _HOOKS.COMPLETION_EVENTS
parse_issue_ref = _HOOKS.parse_issue_ref
default_callbacks = _HOOKS.default_callbacks


def _username(val: Any) -> str | None:
    if isinstance(val, dict):
        u = val.get("username") or val.get("name")
        return str(u).strip() if isinstance(u, str) and u.strip() else None
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _current_assignees(cur: dict[str, Any], item: dict[str, Any]) -> list[str]:
    out: list[str] = []
    raw = cur.get("assignees")
    if isinstance(raw, list):
        for entry in raw:
            u = _username(entry)
            if u and u not in out:
                out.append(u)
    elif cur.get("assignee"):
        u = _username(cur["assignee"])
        if u:
            out.append(u)
    if not out and item.get("assignee"):
        u = _username(item["assignee"])
        if u:
            out.append(u)
    return out


def evaluate_status_check(
    payload: dict[str, Any],
    *,
    current_issue: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate GitLab issue state, label, and assignee updates for a lifecycle milestone."""
    event = str(payload.get("event") or "")
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    cur = current_issue if isinstance(current_issue, dict) else (
        ctx.get("current_issue") if isinstance(ctx.get("current_issue"), dict) else {}
    )

    current_status = str(cur.get("state") or ctx.get("current_status") or "opened").strip()
    current_labels = [str(lb).strip() for lb in (cur.get("labels") or ctx.get("current_labels") or []) if str(lb).strip()]
    assignees = _current_assignees(cur, item)
    requester = _username(cur.get("author")) or _username(item.get("requester"))
    tester = _username(ctx.get("tester")) or _username(ctx.get("reviewer")) or requester

    suggested_status = current_status
    suggested_assignee: str | None = None
    proposed_updates: dict[str, Any] = {}
    status_reason = "No issue status change needed; post update comment."

    if event in ("work_item.done", "work_item.released", "work_item.completed"):
        if event == "work_item.done" and ctx.get("nothing_to_do") and not ctx.get("test_deployed"):
            suggested_status = current_status
            status_reason = (
                "Run found nothing to do and work is not yet deployed to test environment; "
                "post status update only and wait for deployment."
            )
        else:
            suggested_status = "closed"
            if current_status != "closed":
                proposed_updates["state_event"] = "close"
                status_reason = f"Work reached `{event}`; propose closing the GitLab issue."
            else:
                status_reason = f"Issue is already closed on `{event}`; post completion summary only."
    elif event == "work_item.merged":
        if ctx.get("verified") is True and not ctx.get("needs_regression"):
            suggested_status = "closed"
            if current_status != "closed":
                proposed_updates["state_event"] = "close"
            status_reason = "MR merged and verified; propose closing the GitLab issue."
        else:
            suggested_status = "opened"
            suggested_assignee = tester
            if "待回测" not in current_labels:
                proposed_updates["add_labels"] = ["待回测"]
            if tester and tester not in assignees:
                proposed_updates["assignee_usernames"] = [tester]
            status_reason = "MR merged; keep issue open with label `待回测` for verification."
    elif event == "work_item.test_deployed":
        suggested_status = "opened"
        suggested_assignee = tester
        if "待回测" not in current_labels:
            proposed_updates["add_labels"] = ["待回测"]
        if tester and tester not in assignees:
            proposed_updates["assignee_usernames"] = [tester]
        status_reason = "Deployed to test environment; keep issue open with `待回测` and assign verifier."
    elif event in ("work_item.mr_ready", "work_item.accepted"):
        if ctx.get("nothing_to_do") and not ctx.get("test_deployed"):
            suggested_status = current_status
            suggested_assignee = None
            status_reason = (
                "Run found nothing to do and work is not yet deployed to test environment; "
                "post status update only and wait for deployment."
            )
        else:
            suggested_status = "opened"
            reviewer = _username(ctx.get("reviewer")) or tester
            suggested_assignee = reviewer
            target_label = "待评审" if event == "work_item.mr_ready" else "待回测"
            if target_label not in current_labels:
                proposed_updates["add_labels"] = [target_label]
            if reviewer and reviewer not in assignees:
                proposed_updates["assignee_usernames"] = [reviewer]
            if event == "work_item.mr_ready":
                status_reason = "MR is ready for review; keep issue open until merged and verified."
            else:
                status_reason = "Implementation verified and accepted; keep issue open until merged/released or close after confirmation."

    extra_add = [str(x).strip() for x in (ctx.get("add_labels") or []) if str(x).strip()]
    if extra_add:
        merged_add = list(dict.fromkeys([*(proposed_updates.get("add_labels") or []), *extra_add]))
        proposed_updates["add_labels"] = merged_add
    extra_rem = [str(x).strip() for x in (ctx.get("remove_labels") or []) if str(x).strip()]
    if extra_rem:
        proposed_updates["remove_labels"] = list(dict.fromkeys(extra_rem))

    return {
        "current_status": current_status,
        "suggested_status": suggested_status,
        "suggested_assignee": suggested_assignee,
        "status_reason": status_reason,
        "needs_status_change": bool(proposed_updates),
        "proposed_updates": proposed_updates,
    }


def render_comment(
    payload: dict[str, Any],
    status_check: dict[str, Any],
    target_meta: dict[str, Any],
) -> tuple[str, str]:
    """Render the Markdown issue comment and title for a GitLab issue."""
    event = str(payload.get("event") or "completed")
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    wi_info = payload.get("work_item") if isinstance(payload.get("work_item"), dict) else None
    links = payload.get("links") if isinstance(payload.get("links"), dict) else {}
    verification = payload.get("verification") if isinstance(payload.get("verification"), list) else []

    ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    project = target_meta.get("project") or ""
    iid = target_meta.get("iid")
    ref_display = f"{project}#{iid}" if project and iid is not None else (item.get("ref") or item.get("label") or "")
    title = f"[{event}] {ref_display}: {item.get('title') or ''}".strip()

    summary_text = _normalize_home_paths(payload.get("summary") or "Completed.")
    lines = [
        f"### Completion Update (`{event}`)",
        "",
        f"- **Work Item**: {item.get('label') or ''} — {item.get('title') or ''}".strip(),
        f"- **Summary**: {summary_text}",
    ]
    norm_verification = [_normalize_home_paths(v) for v in verification]
    evidence = _normalize_home_paths(str(ctx.get("evidence") or "").strip())
    if evidence and not any(evidence in v for v in norm_verification):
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
    if norm_verification:
        lines.extend(f"- {v}" for v in norm_verification)
    else:
        lines.append("- No automated verification log attached in callback context.")

    lines.extend([
        "",
        "#### Status & Assignee Check",
        f"- Current status: `{status_check.get('current_status') or 'opened'}`",
        f"- Suggested status: `{status_check.get('suggested_status') or 'opened'}`",
        f"- Suggested assignee: `{status_check.get('suggested_assignee') or '(unchanged)'}`",
        f"- Reason: {status_check.get('status_reason') or ''}",
    ])
    proposed = status_check.get("proposed_updates") or {}
    if proposed:
        parts = [f"`{k}={v}`" for k, v in proposed.items()]
        lines.append(f"- Proposed updates (requires confirmation): {', '.join(parts)}")
    else:
        lines.append("- Proposed updates: comment only (no state/label/assignee change).")

    return title, "\n".join(lines)


_SUPPORTED_UPDATE_FIELDS = (
    "state_event",
    "labels",
    "assignee_ids",
    "title",
    "description",
    "confidential",
    "discussion_locked",
    "due_date",
    "issue_type",
    "milestone_id",
    "weight",
)


def _parse_positive_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str) and val.strip().isdigit():
        num = int(val.strip())
        return num if num > 0 else None
    return None


def prepare_completion(
    payload: dict[str, Any],
    *,
    callback: dict[str, Any] | None = None,
    item: dict[str, Any] | None = None,
    parent_rec: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve target metadata, evaluate status/assignee check, and render a reviewable GitLab draft."""
    cb = callback if isinstance(callback, dict) else {}
    src_item = item if isinstance(item, dict) else (payload.get("item") if isinstance(payload.get("item"), dict) else {})
    ctx = context if isinstance(context, dict) else (payload.get("context") if isinstance(payload.get("context"), dict) else {})

    raw_tm = cb.get("target_meta")
    target_meta = dict(raw_tm) if isinstance(raw_tm, dict) else {}
    raw_project = target_meta.get("project")
    project = raw_project.strip() if isinstance(raw_project, str) and raw_project.strip() else ""
    iid = _parse_positive_int(target_meta.get("iid"))

    if not (project and iid is not None):
        parsed = parse_issue_ref(src_item.get("ref") or cb.get("target"), src_item.get("links"))
        if parsed is None:
            return None
        project = project or parsed["project"]
        iid = iid if iid is not None else parsed["iid"]
        if parsed.get("url"):
            target_meta.setdefault("url", parsed["url"])

    if not project or iid is None:
        return None
    canonical_target = f"{project}#{iid}"
    target_meta["project"] = project
    target_meta["iid"] = iid

    current_issue = ctx.get("current_issue") if isinstance(ctx.get("current_issue"), dict) else None
    status_check = evaluate_status_check(payload, current_issue=current_issue)
    title, body = render_comment(payload, status_check, target_meta)

    mentions: list[str] = []
    for candidate in (status_check.get("suggested_assignee"), _username(src_item.get("requester"))):
        if candidate and candidate not in mentions:
            mentions.append(candidate)

    return {
        "adapter": "gitlab",
        "target_kind": cb.get("target_kind") or "issue",
        "target": canonical_target,
        "trust_zone": cb.get("trust_zone") or "internal_git",
        "title": title,
        "body": body,
        "mention": mentions,
        "target_meta": target_meta,
        "status_check": status_check,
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
            f"GitLab client does not support required tool(s): {tools_str}",
            "client_invalid",
        )


def _invoke_client(client: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
    if callable(client):
        return client(tool_name, arguments)
    method = getattr(client, tool_name, None)
    if callable(method):
        return method(**arguments)
    raise HandoffError(f"GitLab client does not support `{tool_name}`", "client_invalid")


def _build_mcp_update_args(project: str, iid: int, proposed: dict[str, Any]) -> dict[str, Any] | None:
    """Build GitLab MCP `update_issue` arguments using strictly schema-supported fields."""
    args: dict[str, Any] = {"project_id": project, "issue_iid": str(iid)}
    for key in _SUPPORTED_UPDATE_FIELDS:
        if key not in proposed:
            continue
        val = proposed[key]
        if val in (None, "", []):
            continue
        if key == "state_event":
            if val in ("close", "reopen"):
                args[key] = val
        elif key == "labels":
            if isinstance(val, list):
                cleaned = [str(x).strip() for x in val if isinstance(x, str) and x.strip()]
                if cleaned:
                    args[key] = cleaned
        elif key == "assignee_ids":
            if isinstance(val, list):
                ids = [x for x in val if not isinstance(x, bool) and isinstance(x, (int, float))]
                if ids:
                    args[key] = ids
        elif key in ("confidential", "discussion_locked"):
            if isinstance(val, bool):
                args[key] = val
        elif key == "weight":
            if not isinstance(val, bool) and isinstance(val, (int, float)):
                args[key] = val
        elif key == "issue_type":
            if val in ("issue", "incident", "test_case", "task"):
                args[key] = val
        elif isinstance(val, str) and val.strip():
            args[key] = val.strip()
    return args if len(args) > 2 else None


def _sanitize_md_alt(text: str) -> str:
    return "".join(ch for ch in str(text or "") if ch not in "[]\r\n" and ord(ch) >= 0x20 and ord(ch) != 0x7F).strip() or "Verification screenshot"


def _is_safe_gitlab_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    if any(ch.isspace() or ch in "()<>" or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    return (
        (url.startswith("/") and not url.startswith("//"))
        or url.startswith("https://")
        or url.startswith("http://")
    )


def _safe_gitlab_markdown(res: Any, desc: dict[str, Any], name: str) -> str | None:
    import re  # noqa: PLC0415

    alt = _sanitize_md_alt(str(desc.get("alt") or name))
    md = res.get("markdown") if isinstance(res, dict) else (res if isinstance(res, str) else None)
    if isinstance(md, str) and "\n" not in md and "\r" not in md:
        m = re.fullmatch(r"!\[([^\]]*)\]\(([^)\s]+)\)", md.strip())
        if m and _is_safe_gitlab_url(m.group(2)):
            return f"![{_sanitize_md_alt(m.group(1) or alt)}]({m.group(2)})"
    if isinstance(res, dict) and isinstance(res.get("url"), str) and _is_safe_gitlab_url(res["url"].strip()):
        return f"![{alt}]({res['url'].strip()})"
    return None


def _resolve_and_upload_media(
    draft: dict[str, Any],
    project: str,
    client: Any,
    *,
    state_root: str | Path | None = None,
    relay_id: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Resolve and upload verification screenshots for a GitLab note.

    Returns `(markdown_lines, uploaded_names, failed_names)`. Never raises on per-image failure.
    """
    raw_media = draft.get("media")
    if not isinstance(raw_media, list) or not raw_media:
        return [], [], []
    dw_dir = str(LOOME_ROOT / "core" / "delivery-workflow")
    if dw_dir not in sys.path:
        sys.path.append(dw_dir)
    import media as media_mod  # noqa: PLC0415

    md_lines: list[str] = []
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
            if callable(getattr(client, "upload_markdown", None)):
                res = client.upload_markdown(project_id=project, file_path=str(path))
            elif callable(getattr(client, "upload_file", None)):
                res = client.upload_file(project_id=project, file_path=str(path))
            elif callable(client):
                res = client("upload_file", {"project_id": project, "file_path": str(path)})
            else:
                failed.append(name)
                continue
        except Exception:  # noqa: BLE001 - per-image failure degrades gracefully
            failed.append(name)
            continue
        safe_md = _safe_gitlab_markdown(res, desc, name)
        if safe_md is not None:
            md_lines.append(safe_md)
            uploaded.append(name)
        else:
            failed.append(name)
    return md_lines, uploaded, failed


def deliver(
    draft: dict[str, Any],
    *,
    client: Any = None,
    dry_run: bool = False,
    apply_updates: bool | None = None,
    state_root: str | Path | None = None,
    relay_id: str | None = None,
) -> dict[str, Any]:
    """Deliver a human-confirmed GitLab completion draft (comment + optional schema-supported issue update)."""
    body = str(draft.get("body") or "").strip()
    if not body:
        raise HandoffError("GitLab completion draft has empty body", "usage")

    meta = draft.get("metadata") if isinstance(draft.get("metadata"), dict) else {}
    raw_tm = meta.get("target_meta")
    target_meta = dict(raw_tm) if isinstance(raw_tm, dict) else {}

    raw_project = target_meta.get("project")
    project = raw_project.strip() if isinstance(raw_project, str) and raw_project.strip() else ""
    raw_iid = target_meta.get("iid")
    iid = _parse_positive_int(raw_iid)
    if raw_iid is not None and iid is None:
        raise HandoffError(f"invalid GitLab issue iid: {raw_iid!r}", "usage")

    if not (project and iid is not None):
        parsed = parse_issue_ref(draft.get("target"))
        if parsed is None:
            raise HandoffError(f"cannot resolve GitLab project/iid from target {draft.get('target')!r}", "usage")
        project = project or parsed["project"]
        iid = iid if iid is not None else parsed["iid"]

    if not project or iid is None:
        raise HandoffError(f"invalid GitLab target metadata: {target_meta!r}", "usage")

    status_check = meta.get("status_check") if isinstance(meta.get("status_check"), dict) else {}
    proposed = status_check.get("proposed_updates") if isinstance(status_check.get("proposed_updates"), dict) else {}
    should_update = bool(proposed) if apply_updates is None else (bool(apply_updates) and bool(proposed))

    # GitLab MCP schemas require `issue_iid` as a string.
    comment_args = {"project_id": project, "issue_iid": str(iid), "body": body}
    operations: list[dict[str, Any]] = [{"tool": "create_issue_note", "arguments": comment_args}]
    update_args: dict[str, Any] | None = None
    if should_update:
        update_args = _build_mcp_update_args(project, iid, proposed)
        if update_args is not None:
            operations.append({"tool": "update_issue", "arguments": update_args})

    target_str = f"{project}#{iid}"
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "adapter": "gitlab",
            "target": target_str,
            "operations": operations,
            "comment_body": body,
            "proposed_updates": proposed,
        }

    if client is None:
        raise HandoffError(
            "GitLab callback delivery requires an explicit confirmed client (use GitLab MCP tools or pass client=...)",
            "client_missing",
        )

    # Preflight-validate all required tools before executing any external write.
    _validate_client_tools(client, operations)

    media_md, media_uploaded, media_failed = _resolve_and_upload_media(
        draft, project, client, state_root=state_root, relay_id=relay_id,
    )
    if media_md or media_failed:
        extra_lines = ["", "#### Verification Screenshots"]
        extra_lines.extend(media_md)
        if media_failed:
            safe_failed = ", ".join(_sanitize_md_alt(n) for n in media_failed)
            extra_lines.append(f"_Failed to attach screenshot(s): {safe_failed}_")
        body = f"{body}\n" + "\n".join(extra_lines)
        comment_args["body"] = body

    comment_res = _invoke_client(client, "create_issue_note", comment_args)
    update_res = _invoke_client(client, "update_issue", update_args) if update_args is not None else None

    external_ref = None
    if isinstance(comment_res, dict):
        external_ref = comment_res.get("web_url") or comment_res.get("url") or comment_res.get("id")
        if external_ref is not None:
            external_ref = str(external_ref)

    out: dict[str, Any] = {
        "ok": True,
        "dry_run": False,
        "adapter": "gitlab",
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
