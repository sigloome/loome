"""Read-only GitLab intake collector using `glab api` (Python stdlib only, zero LLM tokens)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

DEFAULT_PER_PAGE = 100
DEFAULT_MAX_PAGES = 10
DEFAULT_TIMEOUT_S = 30
MAX_SUMMARY_CHARS = 500
MAX_NOTE_PAGES = 5
RECONCILE_OPEN_STATUSES = frozenset({"intake", "ready"})
DEFAULT_DONE_LABELS = ("已提测待回测", "已上线")

_PRIORITY_LABELS: tuple[tuple[str, frozenset[str]], ...] = (
    ("P0", frozenset({"优先级：紧急", "p0", "urgent"})),
    ("P1", frozenset({"优先级：高", "p1", "high"})),
    ("P2", frozenset({"优先级：中", "p2", "medium"})),
    ("P3", frozenset({"优先级：低", "p3", "low"})),
)


def _load_hooks():
    hooks_path = Path(__file__).resolve().with_name("hooks.py")
    spec = importlib.util.spec_from_file_location("loome_gitlab_intake_hooks", hooks_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {hooks_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_media():
    media_path = Path(__file__).resolve().with_name("media.py")
    if not media_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("loome_gitlab_intake_media", media_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOKS = _load_hooks()
_MEDIA = _load_media()
parse_issue_ref = _HOOKS.parse_issue_ref


def _extract_labels(raw: Any) -> list[str]:
    out: list[str] = []
    for entry in raw if isinstance(raw, list) else []:
        if isinstance(entry, str) and entry.strip():
            out.append(entry.strip())
        elif isinstance(entry, dict):
            name = entry.get("name")
            if isinstance(name, str) and name.strip():
                out.append(name.strip())
    return out


def _map_kind(labels: list[str]) -> str:
    lower = {lb.lower() for lb in labels}
    if "bug" in lower:
        return "bug"
    if "improvement" in lower or "enhancement" in lower:
        return "improvement"
    return "feature"


def _map_priority(labels: list[str]) -> str | None:
    lower = {lb.lower() for lb in labels}
    for priority, aliases in _PRIORITY_LABELS:
        if lower & aliases:
            return priority
    return None


def _trim_summary(raw: Any, limit: int = MAX_SUMMARY_CHARS) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _confirmed_assignee(issue: dict[str, Any], owner: str) -> str | None:
    owner_clean = owner.strip()
    owner_lower = owner_clean.lower()
    assignees = issue.get("assignees")
    if isinstance(assignees, list):
        for entry in assignees:
            if isinstance(entry, dict):
                uname = entry.get("username")
                if isinstance(uname, str) and uname.strip().lower() == owner_lower:
                    return owner_clean
        return None
    assignee = issue.get("assignee")
    if isinstance(assignee, dict):
        uname = assignee.get("username")
        if isinstance(uname, str) and uname.strip().lower() == owner_lower:
            return owner_clean
    return None


def _fetch_note_attachments(
    project_path: str,
    iid: int,
    *,
    web_url: str | None,
    run_fn: Callable[..., subprocess.CompletedProcess],
    env: dict[str, str],
    timeout: int,
) -> list[dict[str, Any]]:
    """Best-effort fetch of non-system issue notes to extract attached media references."""
    if _MEDIA is None:
        return []
    enc_proj = quote(project_path, safe="")
    found: list[dict[str, Any]] = []
    for page in range(1, MAX_NOTE_PAGES + 1):
        endpoint = f"projects/{enc_proj}/issues/{iid}/notes?per_page={DEFAULT_PER_PAGE}&page={page}"
        try:
            proc = run_fn(
                ["glab", "api", endpoint],
                capture_output=True,
                text=True,
                check=False,
                env=env,
                timeout=timeout,
            )
        except Exception:  # noqa: BLE001 - note fetch is best-effort
            break
        if getattr(proc, "returncode", 1) != 0:
            break
        try:
            payload = json.loads(proc.stdout or "")
        except ValueError:
            break
        if not isinstance(payload, list) or not payload:
            break
        for note in payload:
            if not isinstance(note, dict) or note.get("system") is True:
                continue
            body = note.get("body")
            if not isinstance(body, str) or not body.strip():
                continue
            note_id = note.get("id")
            origin = f"gitlab:note:{note_id}" if note_id is not None else "gitlab:note"
            found.extend(
                _MEDIA.extract_gitlab_media(
                    body,
                    web_url=web_url,
                    project_path=project_path,
                    origin=origin,
                )
            )
        if len(payload) < DEFAULT_PER_PAGE:
            break
    return _MEDIA.media_mod.merge_attachments([], found)


def _map_issue(
    issue: dict[str, Any],
    owner: str,
    *,
    note_attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(issue, dict):
        return None
    assignee = _confirmed_assignee(issue, owner)
    if assignee is None:
        return None
    raw_title = issue.get("title")
    if not isinstance(raw_title, str) or not raw_title.strip():
        return None
    title = raw_title.strip()

    raw_url = issue.get("web_url")
    web_url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None
    refs = issue.get("references")
    full_ref = refs.get("full") if isinstance(refs, dict) else None
    parsed = parse_issue_ref(full_ref, [web_url] if web_url else None)
    if parsed is None:
        return None

    labels = _extract_labels(issue.get("labels"))
    mapped: dict[str, Any] = {
        "source": "gitlab",
        "ref": parsed["target"],
        "title": title,
        "assignee": assignee,
        "kind": _map_kind(labels),
    }

    raw_desc = issue.get("description")
    desc_attachments: list[dict[str, Any]] = []
    if _MEDIA is not None and isinstance(raw_desc, str) and raw_desc.strip():
        desc_attachments = _MEDIA.extract_gitlab_media(
            raw_desc,
            web_url=web_url,
            project_path=parsed["project"],
            origin="gitlab:description",
        )
    all_attachments = (
        _MEDIA.media_mod.merge_attachments(desc_attachments, note_attachments or ())
        if _MEDIA is not None
        else list(note_attachments or ())
    )

    was_truncated = isinstance(raw_desc, str) and len(raw_desc.strip()) > MAX_SUMMARY_CHARS
    summary = _trim_summary(raw_desc)
    if all_attachments:
        mapped["attachments"] = all_attachments
        if was_truncated or note_attachments or not summary:
            suffix = f"[attachments: {len(all_attachments)}]"
            if not summary:
                summary = suffix
            elif suffix not in summary:
                budget = MAX_SUMMARY_CHARS - len(suffix) - 1
                if len(summary) > budget:
                    summary = summary[: max(0, budget - 1)].rstrip() + "…"
                summary = f"{summary} {suffix}"
    if summary:
        mapped["summary"] = summary
    author = issue.get("author")
    if isinstance(author, dict):
        req = author.get("username")
        if isinstance(req, str) and req.strip():
            mapped["requester"] = req.strip()
    priority = _map_priority(labels)
    if priority is not None:
        mapped["priority"] = priority
    created_at = issue.get("created_at")
    if isinstance(created_at, str) and created_at.strip():
        mapped["received_at"] = created_at.strip()
    due_date = issue.get("due_date")
    if isinstance(due_date, str) and due_date.strip():
        mapped["due"] = due_date.strip()
    if web_url:
        mapped["links"] = [web_url]
    return mapped


def _classify_glab_failure(returncode: int, stderr: str, stdout: str) -> tuple[str, str]:
    detail = (stderr or stdout or "").strip()
    lower = detail.lower()
    if re.search(r"\b401\b", lower) or any(
        tok in lower
        for tok in (
            "unauth",
            "not logged",
            "auth login",
            "authentication",
            "invalid token",
            "token expired",
            "token is required",
            "no token found",
        )
    ):
        code = "glab_unauthenticated"
    else:
        code = "glab_error"
    msg = f"glab api failed (exit {returncode}): {detail[:200]}" if detail else f"glab api failed (exit {returncode})"
    return code, msg


def _extract_assignee_usernames(issue: dict[str, Any]) -> list[str]:
    out: list[str] = []
    assignees = issue.get("assignees")
    if isinstance(assignees, list):
        for entry in assignees:
            if isinstance(entry, dict):
                uname = entry.get("username")
                if isinstance(uname, str) and uname.strip() and uname.strip() not in out:
                    out.append(uname.strip())
        return out
    assignee = issue.get("assignee")
    if isinstance(assignee, dict):
        uname = assignee.get("username")
        if isinstance(uname, str) and uname.strip():
            out.append(uname.strip())
    return out


def _classify_reconcile_reason(
    issue: dict[str, Any],
    owner_clean: str,
    done_labels: frozenset[str],
) -> tuple[str, str] | None:
    """Return `(reason_code, reason)` if a remote GitLab issue should close/archive its local item."""
    state = str(issue.get("state") or "").strip().lower()
    if state == "closed":
        return "remote_closed", "GitLab issue is closed"

    labels = _extract_labels(issue.get("labels"))
    matched_done = [lb for lb in labels if lb in done_labels]
    if matched_done:
        return "remote_label", f"GitLab issue labeled {', '.join(matched_done)}"

    assignees = _extract_assignee_usernames(issue)
    owner_lower = owner_clean.lower()
    if not any(u.lower() == owner_lower for u in assignees):
        target = ", ".join(assignees) if assignees else "unassigned"
        return "remote_reassigned", f"GitLab issue reassigned to {target}"

    return None


def _reconcile_entry(
    local_item: dict[str, Any],
    issue: dict[str, Any],
    reason_code: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "source": "gitlab",
        "id": local_item.get("id"),
        "alias": local_item.get("alias"),
        "ref": local_item["ref"],
        "status": local_item.get("status"),
        "action": "archive",
        "reason_code": reason_code,
        "reason": reason,
        "remote_state": str(issue.get("state") or "").strip().lower() or None,
        "remote_assignees": _extract_assignee_usernames(issue),
        "remote_labels": _extract_labels(issue.get("labels")),
    }


def _reconcile_open_items(
    open_items: list[dict[str, Any]],
    owner_clean: str,
    fetched_by_ref: dict[str, dict[str, Any]],
    done_labels: frozenset[str],
    run_fn: Callable[..., subprocess.CompletedProcess],
    env: dict[str, str],
    timeout: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Compare local open GitLab items against remote state and emit archive instructions."""
    reconcile: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()

    for local_item in open_items:
        if not isinstance(local_item, dict):
            continue
        if local_item.get("status") not in RECONCILE_OPEN_STATUSES:
            continue
        ref = local_item.get("ref")
        if not isinstance(ref, str) or not ref.strip():
            continue
        ref_clean = ref.strip()
        item_key = str(local_item.get("id") or ref_clean)
        if item_key in seen_ids:
            continue
        seen_ids.add(item_key)

        raw_issue = fetched_by_ref.get(ref_clean)
        if raw_issue is None:
            parsed = parse_issue_ref(ref_clean)
            if parsed is None:
                continue
            project_enc = quote(parsed["project"], safe="")
            endpoint = f"projects/{project_enc}/issues/{parsed['iid']}"
            try:
                proc = run_fn(
                    ["glab", "api", endpoint],
                    capture_output=True,
                    text=True,
                    check=False,
                    env=env,
                    timeout=timeout,
                )
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
                warnings.append(f"reconcile {ref_clean}: glab call failed ({type(exc).__name__})")
                continue
            if proc.returncode != 0:
                _code, msg = _classify_glab_failure(proc.returncode, proc.stderr or "", proc.stdout or "")
                warnings.append(f"reconcile {ref_clean}: {msg}")
                continue
            try:
                payload = json.loads(proc.stdout or "")
            except ValueError as exc:
                warnings.append(f"reconcile {ref_clean}: invalid JSON ({exc})")
                continue
            if not isinstance(payload, dict):
                warnings.append(f"reconcile {ref_clean}: unexpected {type(payload).__name__} payload")
                continue
            if payload.get("state") not in ("opened", "closed"):
                warnings.append(f"reconcile {ref_clean}: invalid issue state {payload.get('state')!r}")
                continue
            raw_issue = payload
            fetched_by_ref[ref_clean] = raw_issue

        classified = _classify_reconcile_reason(raw_issue, owner_clean, done_labels)
        if classified is None:
            continue
        reason_code, reason = classified
        reconcile.append(_reconcile_entry(
            {**local_item, "ref": ref_clean},
            raw_issue,
            reason_code,
            reason,
        ))

    return reconcile, warnings


def collect(
    owner: str,
    *,
    per_page: int = DEFAULT_PER_PAGE,
    max_pages: int = DEFAULT_MAX_PAGES,
    timeout: int = DEFAULT_TIMEOUT_S,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    fetch_notes: bool | None = None,
    open_items: list[dict[str, Any]] | None = None,
    done_labels: tuple[str, ...] | list[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Collect open GitLab issues assigned to `owner` and reconcile local open items via `glab api`."""
    if not isinstance(owner, str) or not owner.strip():
        return {"items": [], "reconcile": [], "skipped": "no_owner", "warning": "no intake owner configured"}
    owner_clean = owner.strip()
    run_fn = runner or subprocess.run
    env = dict(os.environ)
    env["GLAB_CHECK_UPDATE"] = "false"
    env["GLAB_SEND_TELEMETRY"] = "false"
    env["GLAB_DEBUG_HTTP"] = "false"
    eff_done_labels = frozenset(
        str(lb).strip()
        for lb in (DEFAULT_DONE_LABELS if done_labels is None else done_labels)
        if isinstance(lb, str) and lb.strip()
    )

    items: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    fetched_by_ref: dict[str, dict[str, Any]] = {}
    pages_fetched = 0

    for page in range(1, max_pages + 1):
        endpoint = (
            f"issues?assignee_username={quote(owner_clean, safe='')}"
            f"&scope=all&state=opened&per_page={per_page}&page={page}"
        )
        try:
            proc = run_fn(
                ["glab", "api", endpoint],
                capture_output=True,
                text=True,
                check=False,
                env=env,
                timeout=timeout,
            )
        except FileNotFoundError:
            msg = "glab CLI not found in PATH"
            return {"items": items, "reconcile": [], **({"skipped": "glab_unavailable"} if page == 1 else {}), "warning": msg}
        except subprocess.TimeoutExpired:
            msg = f"glab api timed out after {timeout}s"
            return {"items": items, "reconcile": [], **({"skipped": "glab_timeout"} if page == 1 else {}), "warning": msg}
        except OSError as exc:
            msg = f"failed to run glab: {exc}"
            return {"items": items, "reconcile": [], **({"skipped": "glab_unavailable"} if page == 1 else {}), "warning": msg}

        if proc.returncode != 0:
            code, msg = _classify_glab_failure(proc.returncode, proc.stderr or "", proc.stdout or "")
            return {"items": items, "reconcile": [], **({"skipped": code} if page == 1 else {}), "warning": msg}

        try:
            payload = json.loads(proc.stdout or "")
        except ValueError as exc:
            msg = f"glab api returned invalid JSON: {exc}"
            return {"items": items, "reconcile": [], **({"skipped": "glab_invalid_response"} if page == 1 else {}), "warning": msg}

        if not isinstance(payload, list):
            msg = f"glab api returned unexpected {type(payload).__name__} payload"
            return {"items": items, "reconcile": [], **({"skipped": "glab_invalid_response"} if page == 1 else {}), "warning": msg}

        pages_fetched = page
        if not payload:
            break

        for raw_issue in payload:
            if not isinstance(raw_issue, dict):
                continue
            raw_url = raw_issue.get("web_url")
            web_url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None
            refs = raw_issue.get("references")
            full_ref = refs.get("full") if isinstance(refs, dict) else None
            parsed_ref = parse_issue_ref(full_ref, [web_url] if web_url else None)
            if parsed_ref is not None and parsed_ref["target"] not in fetched_by_ref:
                fetched_by_ref[parsed_ref["target"]] = raw_issue
            prelim = _map_issue(raw_issue, owner_clean)
            if prelim is None or prelim["ref"] in seen_refs:
                continue
            if _classify_reconcile_reason(raw_issue, owner_clean, eff_done_labels) is not None:
                continue
            seen_refs.add(prelim["ref"])
            notes_count = raw_issue.get("user_notes_count") if isinstance(raw_issue, dict) else None
            should_fetch_notes = (
                fetch_notes is True
                or (
                    fetch_notes is None
                    and (
                        (isinstance(notes_count, int) and notes_count > 0)
                        or (runner is None and notes_count != 0)
                    )
                )
            )
            if should_fetch_notes and parsed_ref is not None:
                note_atts = _fetch_note_attachments(
                    parsed_ref["project"],
                    parsed_ref["iid"],
                    web_url=web_url,
                    run_fn=run_fn,
                    env=env,
                    timeout=timeout,
                )
                if note_atts:
                    prelim = _map_issue(raw_issue, owner_clean, note_attachments=note_atts) or prelim
            items.append(prelim)

        if len(payload) < per_page:
            break

    reconcile: list[dict[str, Any]] = []
    reconcile_warnings: list[str] = []
    if open_items:
        reconcile, reconcile_warnings = _reconcile_open_items(
            open_items, owner_clean, fetched_by_ref, eff_done_labels, run_fn, env, timeout,
        )

    out: dict[str, Any] = {"items": items, "reconcile": reconcile, "pages": pages_fetched}
    if reconcile_warnings:
        out["warning"] = "; ".join(reconcile_warnings)
    return out
